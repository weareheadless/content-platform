"""
lib/change_tracker.py — Diff engine + edit log.

Provides:
    ChangeEvent       — dataclass for a single field change
    detect_changes    — compare old/new payloads, return ChangeEvent list
    append_audit_log  — write one JSON line per save to data/audit_log.jsonl
    get_recent_log    — read last N lines from audit log
"""

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

# Keys to skip during change detection (internal / image fields)
INTERNAL_KEYS = {
    "last_processed_timestamp",
    "processing_status",
    "images",
    "slider_images",
    "square_image_1",
    "square_image_2",
    "square_image_3",
    "square_image_4",
    "square_image_5",
    "amenity_showcase_images",
    "thumbnail_url",
}


@dataclass
class ChangeEvent:
    field: str
    old_value: Any
    new_value: Any
    listing: str
    timestamp: str


def detect_changes(old: dict, new: dict, dev_name: str) -> list[ChangeEvent]:
    """Compare old and new payloads. Return ChangeEvent for every differing field.

    Skips INTERNAL_KEYS and any key starting with '_'.
    """
    changes: list[ChangeEvent] = []
    now = datetime.now(timezone.utc).isoformat()
    all_keys = set(old.keys()) | set(new.keys())
    for key in all_keys:
        if key in INTERNAL_KEYS or key.startswith("_"):
            continue
        old_val = old.get(key)
        new_val = new.get(key)
        if old_val != new_val:
            changes.append(
                ChangeEvent(
                    field=key,
                    old_value=old_val,
                    new_value=new_val,
                    listing=dev_name,
                    timestamp=now,
                )
            )
    return changes


def append_audit_log(changes: list[ChangeEvent], log_path: str = "data/audit_log.jsonl"):
    """Write ONE JSON line per save with all changes inside."""
    if not changes:
        return
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    record = {
        "listing": changes[0].listing,
        "timestamp": changes[0].timestamp,
        "changes": [{"field": c.field, "old": repr(c.old_value), "new": repr(c.new_value)} for c in changes]
    }
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def get_recent_log(log_path: str = "data/audit_log.jsonl", limit: int = 50) -> list[dict]:
    """Read last N lines from audit log, return as list of dicts."""
    if not os.path.exists(log_path):
        return []
    with open(log_path, encoding="utf-8") as f:
        lines = f.readlines()
    return [json.loads(l) for l in lines[-limit:]]
