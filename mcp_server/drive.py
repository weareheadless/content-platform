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
import io
import logging
import re
import time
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


def list_folder_files(folder_id: str) -> list[dict]:
    """Recursively list all relevant files under a Drive folder.

    Returns a flat list of file dicts with keys:
      id, name, mimeType, modifiedTime, md5Checksum, size, parents, path
    where ``path`` is the human-readable folder path (e.g. "Brochures/2026").
    """
    service = get_drive_service()
    found: list[dict] = []
    folders_to_scan = [(folder_id, "")]
    seen_folders = set()

    while folders_to_scan:
        current_id, current_path = folders_to_scan.pop()
        if current_id in seen_folders:
            continue
        seen_folders.add(current_id)

        q = f"'{current_id}' in parents and trashed=false"
        page_token = None
        try:
            while True:
                resp = service.files().list(
                    q=q,
                    fields="nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, size, parents)",
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).execute()
                for f in resp.get("files", []):
                    mime = f.get("mimeType", "")
                    if mime == FOLDER_MIME:
                        folders_to_scan.append((f["id"], f"{current_path}/{f['name']}"))
                    elif mime in RELEVANT_MIMES or mime in EXPORTABLE_MIMES:
                        # Google Workspace files (Docs/Sheets/Slides) report a
                        # nominal size of 1024 bytes regardless of actual
                        # content, so the size filter would wrongly drop them.
                        # Skip the size check for exportable Workspace files.
                        if mime not in EXPORTABLE_MIMES:
                            size = int(f.get("size") or 0)
                            if size < config.MIN_FILE_SIZE_BYTES:
                                continue
                            if size > config.MAX_FILE_SIZE_BYTES:
                                continue
                        f["path"] = f"{current_path}/{f['name']}".strip("/")
                        found.append(f)
                page_token = resp.get("nextPageToken")
                if page_token is None:
                    break
                time.sleep(config.DRIVE_API_DELAY)
        except Exception as e:
            log.warning(f"Failed listing folder {current_id}: {e}")
            continue
        time.sleep(config.DRIVE_API_DELAY)

    return found


def download_file(file_meta: dict, local_path: Path) -> Path | None:
    """Download a Drive file to local_path.

    Tries the Drive API first (handles Google Workspace export), then falls
    back to the public direct-download URL for files the API can't reach.
    """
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
    return download_public(file_id, local_path)


def download_public(file_id: str, local_path: Path) -> Path | None:
    """Download a publicly-shared file via the direct URL (no API)."""
    url = f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t"
    for attempt in range(config.DOWNLOAD_RETRIES):
        try:
            r = requests.get(url, stream=True, timeout=120)
            if r.status_code == 200:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                with open(local_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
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