"""Cheap, provider-independent change detection for Drive scans.

Google Workspace files do not expose ``md5Checksum``. The scanner must use
Drive's ``modifiedTime`` for those files instead of treating a missing MD5 as
an update on every pass. This module is shared by the legacy scanner and the
tracked scanner so their event counts and ingest decisions cannot diverge.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def _text(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def file_needs_processing(existing: Mapping[str, Any] | None,
                          current: Mapping[str, Any]) -> bool:
    """Return whether ``current`` needs expensive ingest work.

    MD5 is authoritative when both rows have one. If either side lacks an
    MD5 (the normal Google Docs/Sheets/Slides case), Drive's modified time is
    the stable fallback. An existing row with no comparable fingerprint is
    conservatively skipped: repeatedly spending LLM budget is worse than
    waiting for the next observable Drive change.
    """
    if existing is None:
        return True

    # Reclassify unchanged Drive files when the filename/folder classifier has
    # improved (e.g. a Spanish price-list token was added). Manual overrides
    # are applied by the caller before this comparison, so they do not trigger
    # repeated downloads.
    old_type = _text(existing.get("doc_type"))
    new_type = _text(current.get("doc_type"))
    if old_type and new_type and old_type != new_type:
        return True

    return content_changed(existing, current)


def content_changed(existing: Mapping[str, Any] | None,
                    current: Mapping[str, Any]) -> bool:
    """Only new source bytes (or a changed Workspace revision) justify a read."""
    if existing is None:
        return True
    old_md5 = _text(existing.get("md5"))
    new_md5 = _text(current.get("md5Checksum") or current.get("md5"))
    if old_md5 and new_md5:
        return old_md5 != new_md5

    old_modified = _text(existing.get("modified_time") or existing.get("modifiedTime"))
    new_modified = _text(current.get("modifiedTime") or current.get("modified_time"))
    if old_modified and new_modified:
        return old_modified != new_modified

    # Do not turn missing optional Drive metadata into an hourly LLM retry
    # loop. A new file was handled by the first branch above.
    return False


def structure_fingerprint(files: list[Mapping[str, Any]]) -> str:
    """Hash only metadata that can change the folder-structure decision."""
    entries = sorted(
        (
            _text(file.get("path")) or "",
            _text(file.get("name")) or "",
            _text(file.get("mimeType") or file.get("mime_type")) or "",
        )
        for file in files
    )
    payload = json.dumps(entries, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
