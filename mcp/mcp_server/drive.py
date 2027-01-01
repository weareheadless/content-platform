# -*- coding: utf-8 -*-
"""
MCP Catalog — Google Drive helpers.

Auth strategy (mirrors core/services.py in REAIupdate):
  1. OAuth 2.0 token.json (user delegation) — can access public "Anyone with
     the link" folders. Preferred.
  2. Service account — fallback (cannot list public folders it doesn't own).
  3. Public direct-download URL — last resort for individual files.

Listing walks folders recursively (subfolders included), mirroring
news_processor.list_recent_files() but without the 31-day recency filter.
"""
import hashlib
import io
import logging
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from . import config

log = logging.getLogger(__name__)

# MIME types we care about.
PDF_MIME = "application/pdf"
IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
VIDEO_MIMES = {"video/mp4", "video/quicktime", "video/webm", "video/x-msvideo", "video/mpeg"}
FOLDER_MIME = "application/vnd.google-apps.folder"
RELEVANT_MIMES = {PDF_MIME} | IMAGE_MIMES | VIDEO_MIMES

# Google Workspace files that can be exported as PDF.
EXPORTABLE_MIMES = {
    "application/vnd.google-apps.document",
    "application/vnd.google-apps.spreadsheet",
    "application/vnd.google-apps.presentation",
}

_drive_service = None


@dataclass
class DriveSnapshot:
    """Result of one recursive Drive folder listing.

    Callers that reconcile stored state must require ``status == "complete"``.
    Files collected by a partial listing are evidence only and cannot prove
    that a previously known file was deleted.
    """

    status: str  # complete | partial | unreachable | failed
    folder_id: str
    folder_name: str | None
    files: list[dict]
    subfolders: list[dict]
    error_code: str | None = None
    error: str | None = None


def get_drive_service():
    """Lazily build and cache the Drive API service."""
    global _drive_service
    if _drive_service is not None:
        return _drive_service

    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    # 1. OAuth token.json (preferred)
    if config.DRIVE_TOKEN_FILE.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(config.DRIVE_TOKEN_FILE), config.DRIVE_SCOPES)
            if not creds.valid:
                if creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                    with open(config.DRIVE_TOKEN_FILE, "w") as f:
                        f.write(creds.to_json())
                    log.info("OAuth token refreshed.")
                else:
                    raise RuntimeError("OAuth token invalid")
            _drive_service = build("drive", "v3", credentials=creds)
            log.info("Drive authenticated via OAuth 2.0 (user delegation).")
            return _drive_service
        except Exception as e:
            log.warning(f"OAuth auth failed ({e}); falling back to service account.")

    # 2. Service account
    if config.SERVICE_ACCOUNT_FILE.exists():
        try:
            creds = service_account.Credentials.from_service_account_file(
                str(config.SERVICE_ACCOUNT_FILE), scopes=config.DRIVE_SCOPES
            )
            _drive_service = build("drive", "v3", credentials=creds)
            log.info("Drive authenticated via service account.")
            return _drive_service
        except Exception as e:
            log.warning(f"Service account auth failed ({e}).")

    raise RuntimeError("No usable Google Drive credentials found.")


def check_access() -> tuple[bool, str | None]:
    """Verify cycle-level Drive credentials without touching a project folder."""
    try:
        service = get_drive_service()
        service.about().get(fields="user(permissionId)").execute()
        return True, None
    except Exception as e:
        log.error(f"Drive access preflight failed: {e}")
        return False, str(e)


def extract_folder_id(drive_url: str) -> str | None:
    """Extract the folder ID from a Google Drive folder URL."""
    if not drive_url:
        return None
    m = re.search(r"/folders/([^/?]+)", drive_url)
    return m.group(1) if m else None


def extract_file_id(drive_url: str) -> str | None:
    """Extract the file ID from a Google Drive file URL."""
    if not drive_url:
        return None
    m = re.search(r"/file/d/([^/?]+)", drive_url)
    return m.group(1) if m else None


def _error_code(exc: Exception) -> str | None:
    """The HTTP status of a Drive error, from wherever the client put it.

    `googleapiclient` returns `e.resp` as a dict-like with `status`, and a bare
    `AttributeError` on `.status` silently degraded every unreachable folder to
    `failed` — which is why the state machine never reached `unreachable` for a
    404 and the development was never frozen.
    """
    resp = getattr(exc, "resp", None)
    status = None
    if isinstance(resp, dict):
        status = resp.get("status")
    elif resp is not None:
        status = getattr(resp, "status", None)
    if status is None:
        match = re.search(r"\b(4\d\d|5\d\d)\b", str(exc))
        status = match.group(1) if match else None
    return str(status) if status is not None else exc.__class__.__name__


def list_folder_snapshot(folder_id: str) -> DriveSnapshot:
    """Recursively list a folder without hiding incomplete results.

    File dicts include keys:
      id, name, mimeType, modifiedTime, md5Checksum, size, parents, path
    plus ``parent_folder_id`` and ``folder_lineage``. A descendant failure
    returns a partial snapshot with any files collected before the failure.
    """
    try:
        service = get_drive_service()
    except Exception as e:
        return DriveSnapshot(
            status="failed",
            folder_id=folder_id,
            folder_name=None,
            files=[],
            subfolders=[],
            error_code=_error_code(e),
            error=str(e),
        )

    found: list[dict] = []
    subfolders: list[dict] = []
    folders_to_scan = [(folder_id, "", [folder_id])]
    seen_folders = set()
    errors: list[tuple[str, Exception]] = []

    # Prove the root exists before listing by parent. A deleted or unshared
    # folder returns **zero results and no error** from a `'<id>' in parents`
    # query, so the snapshot used to report `complete` with no files: a revoked
    # share was indistinguishable from an empty folder. 195 of 202 developments
    # marked "empty" are 404s because of this.
    try:
        service.files().get(
            fileId=folder_id, fields="id,name,mimeType,trashed", supportsAllDrives=True,
        ).execute()
    except Exception as error:  # noqa: BLE001 - classified below
        code = _error_code(error)
        status = "unreachable" if code in {"403", "404"} else "failed"
        return DriveSnapshot(
            status=status,
            folder_id=folder_id,
            folder_name=None,
            files=[],
            subfolders=[],
            error_code=code,
            error=f"root folder is not reachable ({code})",
        )

    while folders_to_scan:
        current_id, current_path, lineage = folders_to_scan.pop()
        if current_id in seen_folders:
            continue
        seen_folders.add(current_id)

        q = f"'{current_id}' in parents and trashed=false"
        page_token = None
        try:
            while True:
                resp = service.files().list(
                    q=q,
                    fields="nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, size, parents, imageMediaMetadata(time))",
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).execute()
                for f in resp.get("files", []):
                    mime = f.get("mimeType", "")
                    if mime == FOLDER_MIME:
                        child_path = f"{current_path}/{f['name']}".strip("/")
                        child = {
                            "id": f["id"],
                            "name": f.get("name"),
                            "parent_folder_id": current_id,
                            "path": child_path,
                        }
                        subfolders.append(child)
                        folders_to_scan.append(
                            (f["id"], child_path, [*lineage, f["id"]])
                        )
                    elif mime in RELEVANT_MIMES or mime in EXPORTABLE_MIMES:
                        # Google Workspace files (Docs/Sheets/Slides) report a
                        # nominal size of 1024 bytes regardless of actual
                        # content, so the size filter would wrongly drop them.
                        # Skip the size check for exportable Workspace files.
                        if mime not in EXPORTABLE_MIMES:
                            size = int(f.get("size") or 0)
                            if size < config.MIN_FILE_SIZE_BYTES and mime not in IMAGE_MIMES:
                                continue
                            if size > config.MAX_FILE_SIZE_BYTES:
                                continue
                        f["path"] = f"{current_path}/{f['name']}".strip("/")
                        f["parent_folder_id"] = current_id
                        f["folder_lineage"] = list(lineage)
                        found.append(f)
                page_token = resp.get("nextPageToken")
                if page_token is None:
                    break
                time.sleep(config.DRIVE_API_DELAY)
        except Exception as e:
            log.warning(f"Failed listing folder {current_id}: {e}")
            errors.append((current_id, e))
            continue
        time.sleep(config.DRIVE_API_DELAY)

    if not errors:
        status = "complete"
    elif errors[0][0] != folder_id or found or subfolders:
        status = "partial"
    else:
        code = _error_code(errors[0][1])
        status = "unreachable" if code in {"403", "404"} else "failed"

    first_error = errors[0][1] if errors else None
    return DriveSnapshot(
        status=status,
        folder_id=folder_id,
        folder_name=None,
        files=found,
        subfolders=subfolders,
        error_code=_error_code(first_error) if first_error else None,
        error=str(first_error) if first_error else None,
    )


def list_folder_files(folder_id: str) -> list[dict]:
    """Compatibility wrapper returning files from a recursive snapshot.

    New reconciliation code must call :func:`list_folder_snapshot` so it can
    distinguish complete, partial, and failed listings.
    """
    return list_folder_snapshot(folder_id).files


def download_file(file_meta: dict, local_path: Path) -> Path | None:
    """Download a Drive file to local_path.

    Tries the Drive API first (handles Google Workspace export), then falls
    back to the public direct-download URL for files the API can't reach.
    """
    # Validate the original, before the caller creates a compressed derivative.
    # A Drive change between listing and download must not replace cached bytes.
    expected = file_meta.get("md5Checksum")
    is_workspace = file_meta.get("mimeType", "") in EXPORTABLE_MIMES
    if is_workspace:
        expected_version = file_meta.get("modifiedTime")
        if not expected_version:
            log.warning("Workspace version missing before export: %s", file_meta.get("id"))
            return None
        local_path.parent.mkdir(parents=True, exist_ok=True)
        destination = local_path.with_suffix(".pdf")
        with tempfile.TemporaryDirectory(dir=local_path.parent) as tmp:
            path = _download(file_meta, Path(tmp) / local_path.name)
            if path is None:
                return None
            try:
                current = get_drive_service().files().get(
                    fileId=file_meta["id"], fields="id,modifiedTime",
                    supportsAllDrives=True,
                ).execute()
            except Exception as exc:
                log.warning("Could not verify Workspace export version for %s: %s",
                            file_meta["id"], exc)
                return None
            if (current.get("id") != file_meta["id"]
                    or current.get("modifiedTime") != expected_version):
                log.warning("Workspace file changed during export: %s", file_meta["id"])
                return None
            return path.replace(destination)
    if expected:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=local_path.parent) as tmp:
            path = _download(file_meta, Path(tmp) / local_path.name)
            if path is None:
                return None
            digest = hashlib.md5()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                log.warning("Drive content changed during download: %s", file_meta["id"])
                return None
            return path.replace(local_path)
    return _download(file_meta, local_path)


def _download(file_meta: dict, local_path: Path) -> Path | None:
    service = get_drive_service()
    file_id = file_meta["id"]
    mime = file_meta.get("mimeType", "")

    # Google Workspace files need export.
    if mime in EXPORTABLE_MIMES:
        export_mime = "application/pdf"
        try:
            request = service.files().export_media(fileId=file_id, mimeType=export_mime)
            _write_media(request, local_path.with_suffix(".pdf"))
            return local_path.with_suffix(".pdf")
        except Exception as e:
            log.warning(f"Export failed for {file_id}: {e}")
            return None

    # Regular files via API.
    try:
        request = service.files().get_media(fileId=file_id)
        _write_media(request, local_path)
        return local_path
    except Exception as e:
        log.warning(f"API download failed for {file_id} ({e}); trying public URL.")

    # Public direct-download fallback.
    return download_public(file_id, local_path, expected_mime=mime)


def is_html_page(head: bytes) -> bool:
    """True when bytes start like an HTML document (a Drive sign-in, quota or
    warning page served with 200 in place of the file)."""
    start = head.lstrip()[:15].lower()
    return start.startswith((b"<!doctype html", b"<html"))


def download_public(file_id: str, local_path: Path,
                    expected_mime: str | None = None) -> Path | None:
    """Download a publicly-shared file via the direct URL (no API).

    Drive answers a private or quota-limited file with an HTML page and status
    200. That page is not the document: it is refused, never written under the
    document's name, so the file stays missing with a logged reason instead of
    being read as an empty price list.
    """
    url = f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t"
    wants_html = "html" in str(expected_mime or "").lower()
    for attempt in range(config.DOWNLOAD_RETRIES):
        try:
            r = requests.get(url, stream=True, timeout=120)
            if r.status_code == 200:
                chunks = r.iter_content(chunk_size=8192)
                first = next(chunks, b"")
                content_type = str(r.headers.get("Content-Type") or "").lower()
                if not wants_html and (is_html_page(first)
                                       or content_type.startswith("text/html")):
                    log.warning(
                        f"Public download for {file_id} returned an HTML page, "
                        "not the file (not shared publicly or quota); not stored")
                    return None
                local_path.parent.mkdir(parents=True, exist_ok=True)
                with open(local_path, "wb") as f:
                    f.write(first)
                    for chunk in chunks:
                        f.write(chunk)
                return local_path
            log.warning(f"Public download HTTP {r.status_code} for {file_id}")
        except Exception as e:
            log.warning(f"Public download attempt {attempt + 1} failed: {e}")
        time.sleep(config.DOWNLOAD_DELAY * (attempt + 1))
    return None


def _write_media(request, local_path: Path) -> None:
    from googleapiclient.http import MediaIoBaseDownload

    local_path.parent.mkdir(parents=True, exist_ok=True)
    with io.FileIO(local_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def get_folder_name(folder_id: str) -> str | None:
    """Fetch a folder's display name (best-effort)."""
    try:
        service = get_drive_service()
        meta = service.files().get(fileId=folder_id, fields="name").execute()
        return meta.get("name")
    except Exception:
        return None


def list_direct_subfolders(folder_id: str) -> list[dict]:
    """List ONLY the immediate subfolders of a Drive folder (cheap, single
    page). Unlike list_folder_files (which recurses through every descendant
    file and times out on huge city/aggregate roots), this lists just the
    child folders — enough to map a shared parent to its per-development
    subfolders.

    Returns [{id, name}].
    """
    service = get_drive_service()
    q = f"'{folder_id}' in parents and mimeType='{FOLDER_MIME}' and trashed=false"
    folders = []
    try:
        resp = service.files().list(
            q=q,
            fields="files(id, name)",
            pageSize=500,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        for f in resp.get("files", []):
            folders.append({"id": f.get("id"), "name": f.get("name")})
    except Exception as e:
        log.error(f"list_direct_subfolders failed for {folder_id}: {e}")
    return folders
