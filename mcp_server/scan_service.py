# -*- coding: utf-8 -*-
"""Drive scan selection and source-health state transitions."""
from __future__ import annotations

from . import db, drive


FAILURE_THRESHOLD = 3
EMPTY_THRESHOLD = 2


def mapping_for_scan(dev: dict) -> dict | None:
    mapping = db.get_current_drive_mapping(dev["slug"])
    if mapping:
        if mapping.get("mapping_state") in {"retired", "suspicious_shared_parent",
                                            "suspicious_identity", "suspicious_duplicate",
                                            "unreachable"}:
            return None
        if mapping.get("folder_kind") in {"aggregate_parent", "content_folder", "archive_folder"}:
            return None
        return mapping
    # Compatibility during the revisioned-mapping rollout. Legacy mappings are
    # scan candidates but cannot be promoted or considered verified implicitly.
    if dev.get("drive_folder_id"):
        return {
            "dev_slug": dev["slug"], "folder_id": dev["drive_folder_id"],
            "revision": 0, "mapping_state": "proposed", "folder_kind": "unknown",
        }
    return None


def periodic_targets(limit: int = 100000) -> list[dict]:
    targets = []
    for dev in db.list_developments(limit=limit, include_inactive=True):
        if (dev.get("lifecycle_state") or "active") != "active":
            continue
        if mapping_for_scan(dev):
            targets.append(dev)
    return targets


def record_snapshot(dev: dict, snapshot: drive.DriveSnapshot, *,
                    mapping_revision: int | None = None,
                    failure_threshold: int = FAILURE_THRESHOLD,
                    empty_threshold: int = EMPTY_THRESHOLD) -> dict:
    mapping = mapping_for_scan(dev)
    revision = mapping_revision if mapping_revision is not None else (mapping or {}).get("revision", 0)
    previous = db.get_drive_scan_state(dev["slug"])
    state = db.record_drive_scan_result(
        dev["slug"], snapshot.status, len(snapshot.files),
        mapping_revision=revision,
        error_code=snapshot.error_code, error=snapshot.error,
        failure_threshold=failure_threshold, empty_threshold=empty_threshold,
    )
    previous_health = (previous or {}).get("source_health", "never_scanned")
    health = state["source_health"]
    if health in {"unreachable", "empty"}:
        case_type = "unreachable_source" if health == "unreachable" else "empty_source"
        db.open_review_case(
            case_type, "high",
            f"Drive source is {health} for {dev['slug']}",
            dev_slug=dev["slug"],
            evidence={"health": health, "snapshot_status": snapshot.status,
                      "file_count": len(snapshot.files), "error": snapshot.error},
            dedupe_key=f"{case_type}:{dev['slug']}:{revision}",
        )
    if health == "healthy" and previous_health in {"unreachable", "empty", "transient_error", "partial"}:
        for case in db.list_review_cases(dev_slug=dev["slug"], status="open", limit=100):
            if case["case_type"] in {"unreachable_source", "empty_source"}:
                db.resolve_review_case(case["id"], {"event": "recovered"}, resolved_by="scanner")
    return state


def should_ingest(snapshot: drive.DriveSnapshot) -> bool:
    return snapshot.status == "complete" and bool(snapshot.files)


def should_reconcile_stale(snapshot: drive.DriveSnapshot) -> bool:
    return should_ingest(snapshot)


def mark_ingestion_complete(dev_slug: str) -> bool:
    return db.mark_data_current(dev_slug)
