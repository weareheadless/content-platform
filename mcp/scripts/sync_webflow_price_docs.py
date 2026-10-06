# -*- coding: utf-8 -*-
"""
Keep the Webflow "Listing Documentations" items in sync with the MCP's
current source documents, creating a staged item when one does not exist.

The collection has one File field for each supported listing-document type.
This script uploads the exact MCP source asset and attaches the freshest
source for each type instead of treating the price list as the only document.

Webflow notes (verified live):
  * Asset uploads are deduplicated by MD5 — re-uploading an unchanged file
    returns the existing asset id, so repeated runs converge to no-ops.
  * File fields always materialize into a hosted asset snapshot; external
    URLs cannot be stored as-is. Hence upload-then-attach.
  * A local state file (/MCP/data/webflow_docs_state.json) remembers which
    md5/fileId each dev was last synced with; unchanged devs are skipped
    without any API write.

Run it after scanner cycles (when new/updated documents are ingested):

    python scripts/sync_webflow_price_docs.py --dry-run
    python scripts/sync_webflow_price_docs.py                # all devs
    python scripts/sync_webflow_price_docs.py --dev maia     # one dev
"""
import argparse
import hashlib
import json
import logging
import mimetypes
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from dotenv import load_dotenv

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)  # WEBFLOW_* = casamigo.net site

import os  # noqa: E402  (after dotenv)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("sync_webflow_price_docs")

API_BASE = "https://api.webflow.com/v2"
STATE_PATH = Path(os.getenv("MCP_DATA_DIR", "/MCP/data")) / "webflow_docs_state.json"
UPLOAD_CACHE_DIR = Path(os.getenv("MCP_DATA_DIR", "/MCP/data")) / "webflow_upload_cache"
# Webflow's CMS file importer caps documents at 10 MB. Keep a small margin so
# both decimal and binary interpretations of that limit remain safe.
WEBFLOW_DOCUMENT_MAX_BYTES = int(os.getenv("WEBFLOW_DOCUMENT_MAX_BYTES", "10000000"))
WEBFLOW_IMAGE_MAX_BYTES = int(os.getenv("WEBFLOW_IMAGE_MAX_BYTES", "4000000"))

DOCUMENT_FIELD_BY_TYPE = {
    "brochure": "brochure-url",
    "price_list": "price-list-url",
    "financing_plan": "financing-plan-url",
    "developer_profile": "developer-profile-url",
    "technical_specs": "technical-specs-url",
    "finishes_list": "finishes-list-url",
    "master_plan": "master-plan-url",
    "availability_map": "availability-map-url",
}
DOCUMENT_FIELDS = tuple(DOCUMENT_FIELD_BY_TYPE.values())


def _headers(json_body: bool = True) -> dict:
    h = {"Authorization": f"Bearer {os.getenv('WEBFLOW_API_KEY')}",
         "api-version": "2.0.0", "accept": "application/json"}
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _with_retry(method, url, **kw):
    resp = method(url, **kw)
    if resp.status_code == 429:
        time.sleep(1.5)
        resp = method(url, **kw)
    return resp


def _norm(name: str | None) -> str:
    """Normalize '<Dev> - Documentation' names for matching."""
    s = (name or "").lower().replace("- documentation", "").replace("-documentation", "")
    return re.sub(r"[^a-z0-9]+", "", s)


def _slugify(value: str | None) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return value or "development"


def build_documentation_item_payload(target: dict, file_refs: dict[str, dict | None]) -> dict:
    """Build a Documentation item with every supported source-document field."""
    name = target["name"]
    payload = {
        "name": f"{name} - Documentation",
        "slug": f"{_slugify(name)}-documentation",
    }
    payload.update({field: file_refs.get(field) for field in DOCUMENT_FIELDS})
    return payload


def _file_field(value) -> tuple[str | None, str | None]:
    """File fields read back as {'fileId','url'} / plain URL / None."""
    if isinstance(value, dict):
        return value.get("fileId"), value.get("url")
    return None, (value if isinstance(value, str) else None)


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True))


def fetch_all_items(cid: str) -> list[dict]:
    items, offset = [], 0
    while True:
        r = _with_retry(requests.get,
                        f"{API_BASE}/collections/{cid}/items",
                        headers=_headers(), params={"limit": 100, "offset": offset},
                        timeout=30)
        r.raise_for_status()
        data = r.json()
        batch = data.get("items") or []
        items += batch
        offset += len(batch)
        if not batch or offset >= ((data.get("pagination") or {}).get("total") or 0):
            break
    return items


def upload_asset(file_path: Path, file_name: str, mime_type: str | None = None) -> tuple[str, str]:
    """Announce + S3-upload a source asset. Returns (asset_id, hosted_url).

    Deduped by hash: unchanged files return the EXISTING asset id.
    """
    data = file_path.read_bytes()
    md5 = hashlib.md5(data).hexdigest()
    site = os.getenv("WEBFLOW_SITE_ID")
    r = _with_retry(requests.post, f"{API_BASE}/sites/{site}/assets",
                    headers=_headers(),
                    json={"fileName": file_name, "fileHash": md5}, timeout=30)
    r.raise_for_status()
    asset = r.json()
    details = dict(asset.get("uploadDetails") or {})
    if details:
        form = {k: (None, v) for k, v in details.items()}
        content_type = mime_type or mimetypes.guess_type(file_name)[0] \
            or "application/octet-stream"
        form["file"] = (file_name, data, content_type)
        up = requests.post(asset["uploadUrl"], files=form, timeout=120)
        up.raise_for_status()
    # Use the S3 asset URL for CMS import. The hosted CDN URL is not guaranteed
    # to be readable by Webflow's importer while the asset is being indexed.
    asset_url = asset.get("assetUrl") or asset.get("hostedUrl")
    if asset_url:
        return asset["id"], asset_url

    # Resolve a hosted URL from the asset record if the announce response did
    # not include one (the CDN URL can lag a few seconds behind).
    for _ in range(6):
        lr = requests.get(f"{API_BASE}/sites/{site}/assets", headers=_headers(False),
                          timeout=30)
        lr.raise_for_status()
        mine = next((a for a in lr.json().get("assets", [])
                     if a.get("id") == asset["id"]), None)
        if mine and (mine.get("cdnUrl") or mine.get("hostedUrl")
                     or mine.get("assetUrl")):
            return asset["id"], (mine.get("cdnUrl") or mine.get("hostedUrl")
                                 or mine.get("assetUrl"))
        time.sleep(5)
    return asset["id"], asset.get("hostedUrl") or ""


def _prepare_upload(document: dict) -> tuple[Path, str | None]:
    """Return a CMS-compatible derivative without modifying the source file."""
    source = Path(document["path"])
    mime_type = document.get("mime_type") or mimetypes.guess_type(source.name)[0]
    max_bytes = WEBFLOW_IMAGE_MAX_BYTES if (
        (mime_type or "").startswith("image")
        or source.suffix.lower() in {".gif", ".jpeg", ".jpg", ".png", ".webp", ".avif"}
    ) else WEBFLOW_DOCUMENT_MAX_BYTES
    if source.stat().st_size <= max_bytes:
        return source, mime_type

    if source.suffix.lower() != ".pdf":
        raise ValueError(
            f"{source.name} is {source.stat().st_size} bytes, above Webflow's "
            f"{max_bytes}-byte upload limit; only PDF size reduction is supported"
        )

    from mcp_server import compressor

    cached = UPLOAD_CACHE_DIR / f"{document['md5']}.pdf"
    if cached.exists() and cached.stat().st_size <= WEBFLOW_DOCUMENT_MAX_BYTES:
        return cached, "application/pdf"
    compressed = compressor.compress_pdf_to_limit(
        source, cached, WEBFLOW_DOCUMENT_MAX_BYTES,
    )
    if compressed is None or compressed.stat().st_size > WEBFLOW_DOCUMENT_MAX_BYTES:
        raise ValueError(
            f"{source.name} could not be reduced below Webflow's "
            f"{WEBFLOW_DOCUMENT_MAX_BYTES}-byte document limit"
        )
    return compressed, "application/pdf"


def upload_document(document: dict) -> tuple[str, str]:
    """Prepare and upload one selected MCP source document."""
    path, mime_type = _prepare_upload(document)
    return upload_asset(path, _asset_name(document), mime_type)


def _update_items_payload(item_id: str, field_data: dict) -> dict:
    """Build the collection-level CMS Update Items request body."""
    return {"items": [{"id": item_id, "fieldData": field_data}]}


def _read_item(cid: str, item_id: str) -> dict:
    response = _with_retry(
        requests.get,
        f"{API_BASE}/collections/{cid}/items/{item_id}",
        headers=_headers(False), timeout=30,
    )
    response.raise_for_status()
    return response.json()


def _state_refs_from_readback(actual_fields: dict,
                              documents: dict[str, dict]) -> dict:
    """Persist only file references Webflow actually retained."""
    state_refs = {}
    for field, document in documents.items():
        real_fid, real_url = _file_ref_key(actual_fields.get(field))
        if not real_fid or not real_url:
            raise RuntimeError(
                f"Webflow did not retain {field} for {document['doc_name']}"
            )
        state_refs[field] = {
            "md5": document["md5"], "file_id": real_fid, "url": real_url,
        }
    return state_refs


def _document_timestamp(document: dict) -> str:
    return (document.get("modified_time") or document.get("extracted_at")
            or document.get("created_at") or "")


def _asset_name(document: dict) -> str:
    path = Path(document["path"])
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem)[:40]
    suffix = path.suffix.lower() or ".bin"
    return f"{safe}-{document['md5'][:8]}{suffix}"


def _snapshot_matches_dev(snapshot: dict | None, dev: dict) -> bool:
    """Do not let a one-development pinned payload affect --all runs."""
    if snapshot is None:
        return True
    snapshot_dev = snapshot.get("development") or {}
    snapshot_slug = snapshot_dev.get("slug")
    if snapshot_slug and snapshot_slug != dev.get("slug"):
        return False
    snapshot_name = snapshot_dev.get("name")
    return not snapshot_name or _norm(snapshot_name) == _norm(dev.get("name"))


def _selected_documents(slug: str, documents: list[dict], snapshot: dict | None) -> dict[str, dict]:
    """Select one current, non-mismatched local source for each Webflow field."""
    from mcp_server import catalog, publication_snapshot

    documents = publication_snapshot.filter_documents(documents, snapshot, "documents")
    selected: dict[str, dict] = {}
    for document in documents:
        if document.get("relevance") == "mismatch":
            continue
        path = document.get("local_path")
        if not path or not Path(path).exists():
            continue
        doc_type = catalog.effective_document_type(slug, document)
        field = DOCUMENT_FIELD_BY_TYPE.get(doc_type)
        if not field:
            continue
        candidate = {
            "path": path,
            "md5": hashlib.md5(Path(path).read_bytes()).hexdigest(),
            "doc_name": document.get("drive_name") or Path(path).name,
            "mime_type": document.get("mime_type"),
            "modified_time": _document_timestamp(document),
        }
        current = selected.get(field)
        if current is None or (
                candidate["modified_time"], candidate["doc_name"]
        ) > (current["modified_time"], current["doc_name"]):
            selected[field] = candidate
    return selected


def _state_document_refs(entry: dict | None) -> dict:
    """Read per-field state and migrate the old price-only shape."""
    if not isinstance(entry, dict):
        return {}
    documents = entry.get("documents")
    if isinstance(documents, dict):
        return documents
    if entry.get("md5") and entry.get("file_id"):
        return {"price-list-url": {
            "md5": entry["md5"], "file_id": entry["file_id"],
            "url": entry.get("url") or "",
        }}
    return {}


def _state_entry(document_refs: dict) -> dict:
    """Persist per-field state while retaining legacy price-list keys."""
    entry = {"documents": document_refs}
    price = document_refs.get("price-list-url")
    if price:
        entry.update({
            "md5": price.get("md5"),
            "file_id": price.get("file_id"),
            "url": price.get("url") or "",
        })
    return entry


def _file_ref_key(value) -> tuple[str | None, str | None]:
    return _file_field(value)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync MCP source documents into Webflow Listing Documentations")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report only — no uploads/writes")
    parser.add_argument("--dev", action="append", default=[],
                        help="Limit to dev slug(s); repeatable")
    publish_group = parser.add_mutually_exclusive_group()
    publish_group.add_argument("--confirm-publish", action="store_true",
                               help="Explicitly publish changed documentation items")
    publish_group.add_argument("--no-publish", action="store_true",
                               help="Write staged documentation items without publishing")
    args = parser.parse_args()

    cid = os.getenv("WEBFLOW_DOCS_COLLECTION_ID")
    if not cid or not os.getenv("WEBFLOW_API_KEY"):
        log.error("Need WEBFLOW_API_KEY and WEBFLOW_DOCS_COLLECTION_ID "
                  "(in /REAIupdate/.env)")
        sys.exit(1)

    # ── MCP side: freshest supported source document per field ───────────
    from mcp_server import catalog, config, db  # noqa: E402
    from mcp_server import publication_snapshot  # noqa: E402
    config.ensure_dirs()
    db.init_db()

    snapshot = publication_snapshot.load_payload()
    wanted = set(args.dev) or None
    targets: dict[str, dict] = {}   # norm(dev name) -> target info
    for dev in db.list_developments(limit=100000):
        slug = dev["slug"]
        if wanted and slug not in wanted:
            continue
        if not _snapshot_matches_dev(snapshot, dev):
            continue
        selected = _selected_documents(slug, db.get_documents(slug), snapshot)
        if not selected:
            continue
        target_name = (
            ((snapshot or {}).get("development") or {}).get("name")
            if snapshot is not None else None
        ) or dev.get("name") or slug
        targets[_norm(target_name)] = {
            "slug": slug,
            "name": target_name,
            "documents": selected,
        }
    if not targets:
        log.info("No matching developments with supported documents - nothing to do.")
        return

    # ── Webflow side ────────────────────────────────────────────────────
    by_name: dict[str, list[dict]] = {}
    for it in fetch_all_items(cid):
        fd = it.get("fieldData") or {}
        if not it.get("isArchived"):
            by_name.setdefault(_norm(fd.get("name")), []).append(it)

    state = load_state()
    stats = {"current": 0, "updated": 0, "created": 0,
             "unmatched": 0, "failed": 0}
    to_publish: list[str] = []
    unmatched: list[str] = []

    for key, t in sorted(targets.items()):
        matches = by_name.get(key)
        if not matches:
            stats["unmatched"] += 1
            unmatched.append(f"{t['name']} ({t['slug']})")
            if args.dry_run:
                stats["updated"] += 1
                log.info(f"[dry-run] would create Documentation item for {t['name']}: "
                         f"{', '.join(d['doc_name'] for d in t['documents'].values())}")
                continue
            try:
                refs = {}
                for field, document in t["documents"].items():
                    fid, furl = upload_document(document)
                    refs[field] = {"fileId": fid, "url": furl}
                payload = build_documentation_item_payload(t, refs)
                pr = _with_retry(
                    requests.post,
                    f"{API_BASE}/collections/{cid}/items/bulk",
                    headers=_headers(),
                    json={"isArchived": False,
                          "isDraft": not args.confirm_publish,
                          "fieldData": payload},
                    timeout=30,
                )
                pr.raise_for_status()
                created = (pr.json().get("items") or [{}])[0]
                item_id = created.get("id")
                if not item_id:
                    raise RuntimeError("Documentation create succeeded without an item id")
                actual = _read_item(cid, item_id)
                state_refs = _state_refs_from_readback(
                    actual.get("fieldData") or {}, t["documents"],
                )
                stats["created"] += 1
                state[t["slug"]] = _state_entry(state_refs)
                if args.confirm_publish:
                    to_publish.append(item_id)
                log.info(f"created {t['name']} ({t['slug']}) -> item {item_id} "
                         f"({len(refs)} document fields)")
            except Exception as e:
                stats["failed"] += 1
                log.warning(f"sync failed for {t['name']}: {e}")
            continue
        if len(matches) > 1:
            log.warning(f"{t['name']}: {len(matches)} '... - Documentation' items "
                        "(duplicates) — updating all")
        prev = _state_document_refs(state.get(t["slug"]))
        for it in matches:
            current_fields = it.get("fieldData") or {}
            needs_sync = False
            for field in DOCUMENT_FIELDS:
                document = t["documents"].get(field)
                cur_fid, _cur_url = _file_ref_key(current_fields.get(field))
                saved = prev.get(field) or {}
                if document:
                    if saved.get("md5") != document["md5"] or cur_fid != saved.get("file_id"):
                        needs_sync = True
                elif cur_fid:
                    needs_sync = True
            if not needs_sync:
                if args.confirm_publish and it.get("isDraft"):
                    to_publish.append(it["id"])
                    stats["updated"] += 1
                    log.info(f"publishing unchanged draft {t['name']} ({it['id']})")
                else:
                    stats["current"] += 1
                continue
            if args.dry_run:
                stats["updated"] += 1
                log.info(f"[dry-run] would sync {t['name']}: "
                         f"{', '.join(d['doc_name'] for d in t['documents'].values())}")
                continue
            try:
                refs = {}
                state_refs = {}
                for field in DOCUMENT_FIELDS:
                    document = t["documents"].get(field)
                    current = current_fields.get(field)
                    cur_fid, cur_url = _file_ref_key(current)
                    saved = prev.get(field) or {}
                    if not document:
                        refs[field] = None
                        continue
                    if saved.get("md5") == document["md5"] and cur_fid == saved.get("file_id"):
                        refs[field] = {"fileId": cur_fid, "url": cur_url or saved.get("url") or ""}
                    else:
                        fid, furl = upload_document(document)
                        refs[field] = {"fileId": fid, "url": furl}
                changed = {
                    field: refs[field]
                    for field in DOCUMENT_FIELDS
                    if _file_ref_key(current_fields.get(field)) != _file_ref_key(refs[field])
                }
                if not changed:
                    state_refs = _state_refs_from_readback(
                        current_fields, t["documents"],
                    )
                    stats["current"] += 1
                    state[t["slug"]] = _state_entry(state_refs)
                    continue
                pr = _with_retry(requests.patch,
                                 f"{API_BASE}/collections/{cid}/items?skipInvalidFiles=false",
                                 headers=_headers(),
                                 json=_update_items_payload(it["id"], changed),
                                 timeout=30)
                pr.raise_for_status()
                # Webflow may canonicalize a deduped asset reference; read back
                # what it actually keeps so future runs compare like with like.
                time.sleep(1)
                actual = _read_item(cid, it["id"])
                state_refs = _state_refs_from_readback(
                    actual.get("fieldData") or {}, t["documents"],
                )
                stats["updated"] += 1
                state[t["slug"]] = _state_entry(state_refs)
                if args.confirm_publish:
                    to_publish.append(it["id"])
                log.info(f"updated {t['name']} ({t['slug']}) -> "
                         f"{len(changed)} document fields")
            except Exception as e:
                stats["failed"] += 1
                log.warning(f"sync failed for {t['name']}: {e}")

    if not args.dry_run:
        save_state(state)

    # ── Publish requested documentation items (batches of 100) ──────────
    if not args.confirm_publish:
        to_publish = []
    for i in range(0, len(to_publish), 100):
        batch = to_publish[i:i + 100]
        try:
            r = _with_retry(requests.post,
                            f"{API_BASE}/collections/{cid}/items/publish",
                            headers=_headers(), json={"itemIds": batch}, timeout=30)
            r.raise_for_status()
        except Exception as e:
            stats["failed"] += len(batch)
            log.warning(f"publish failed for batch of {len(batch)}: {e}")

    log.info(f"Done{'' if not args.dry_run else ' (DRY-RUN)'}: {stats}")
    if unmatched:
        log.info(f"Documentation items created or pending for {len(unmatched)} previously "
                 "unmatched devs: " + ", ".join(unmatched[:10])
                 + (" …" if len(unmatched) > 10 else ""))


if __name__ == "__main__":
    main()
