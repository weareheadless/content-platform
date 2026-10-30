"""Change-event helpers for successfully persisted Drive documents."""
from __future__ import annotations

from . import db


def record_ingested_file(dev_slug: str, file_meta: dict, document: dict, *,
                         previous: dict | None = None,
                         run_id: int | None = None,
                         job_id: int | None = None) -> dict:
    """Record a document/image event only after its catalog row exists.

    The event carries the final classification from the persisted row (including
    vision tags). Wire generation can therefore attach the right PDF/images and
    never consume a pre-ingestion event that points at a missing document.
    """
    drive_file_id = str(document.get("drive_file_id") or file_meta.get("id") or "")
    if not drive_file_id:
        raise ValueError("an ingested Drive file ID is required")
    if not str(document.get("local_path") or "").strip():
        raise ValueError("an ingested local source path is required")
    mime = str(document.get("mime_type") or file_meta.get("mimeType") or "")
    doc_type = str(document.get("doc_type") or file_meta.get("doc_type") or "other")
    previous_type = str((previous or {}).get("doc_type") or "")
    is_image = mime.lower().startswith("image/")
    changed = previous is not None

    if is_image:
        event_type = "images_changed" if changed else "images_added"
    elif doc_type == "price_list" or previous_type == "price_list":
        event_type = "price_list_changed" if changed else "price_list_added"
    else:
        event_type = "file_changed" if changed else "file_added"

    name = str(document.get("drive_name") or file_meta.get("name") or drive_file_id)
    version = (document.get("md5") or document.get("modified_time")
               or file_meta.get("md5Checksum") or file_meta.get("modifiedTime")
               or drive_file_id)
    severity = "warning" if event_type == "price_list_changed" else "info"
    return db.record_change_event(
        event_type,
        severity,
        "scanner",
        f"{'Updated' if changed else 'Added'} source file for {dev_slug}: {name}",
        dev_slug=dev_slug,
        run_id=run_id,
        job_id=job_id,
        details={
            "file_id": drive_file_id,
            "name": name,
            "doc_type": doc_type,
            "mime_type": mime,
            "fresh_tag": document.get("fresh_tag"),
            "is_real_estate": document.get("is_real_estate", 1),
            "caption_category": document.get("caption_category"),
        },
        dedupe_key=f"{event_type}:{dev_slug}:{drive_file_id}:{version}",
    )
