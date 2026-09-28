# -*- coding: utf-8 -*-
"""Verified, revisioned Drive-root mapping workflows."""
from __future__ import annotations

from . import db, drive


def _folder_id(value: str | None) -> str | None:
    value = (value or "").strip()
    return drive.extract_folder_id(value) or value or None


def _classify(snapshot: drive.DriveSnapshot, folder_name: str | None,
              folder_id: str, dev_slug: str) -> tuple[str, str]:
    if snapshot.status == "unreachable":
        return "unreachable", "unknown"
    if snapshot.status == "failed":
        return "unreachable", "unknown"
    if db.find_current_mapping_by_folder(folder_id, exclude_slug=dev_slug):
        return "suspicious_duplicate", "unknown"
    # A complete parent with only child folders is a navigation/container root,
    # not a project root. Mixed content remains eligible for manual review.
    if snapshot.status == "complete" and snapshot.subfolders and not snapshot.files:
        return "suspicious_shared_parent", "aggregate_parent"
    if folder_name and any(token in folder_name.casefold() for token in ("archive", "archived")):
        return "suspicious_identity", "archive_folder"
    if snapshot.status == "partial":
        return "proposed", "unknown"
    return "proposed", "development_root"


def propose_mapping(dev_slug: str, folder_url_or_id: str, *, source: str = "admin",
                    actor: str | None = None) -> dict:
    folder_id = _folder_id(folder_url_or_id)
    if not folder_id:
        raise ValueError("a Drive folder URL or ID is required")
    if not db.get_development(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    snapshot = drive.list_folder_snapshot(folder_id)
    folder_name = drive.get_folder_name(folder_id)
    state, kind = _classify(snapshot, folder_name, folder_id, dev_slug)
    evidence = {
        "snapshot_status": snapshot.status,
        "file_count": len(snapshot.files),
        "subfolder_count": len(snapshot.subfolders),
        "subfolders": snapshot.subfolders[:100],
        "error_code": snapshot.error_code,
        "error": snapshot.error,
    }
    url = folder_url_or_id if "/" in folder_url_or_id else f"https://drive.google.com/drive/folders/{folder_id}"
    mapping = db.add_drive_mapping(
        dev_slug, folder_id, url, folder_name=folder_name, mapping_state=state,
        folder_kind=kind, source=source,
        confidence=1.0 if state == "proposed" and kind == "development_root" else 0.0,
        evidence=evidence,
    )
    if state in {"suspicious_duplicate", "suspicious_shared_parent", "suspicious_identity", "unreachable"}:
        case_type = {
            "suspicious_duplicate": "duplicate_root",
            "suspicious_shared_parent": "shared_parent",
            "suspicious_identity": "identity_mismatch",
            "unreachable": "unreachable_source",
        }[state]
        db.open_review_case(
            case_type, "high", f"Drive mapping requires review for {dev_slug}",
            dev_slug=dev_slug, mapping_id=mapping["id"], evidence=evidence,
            dedupe_key=f"{case_type}:{dev_slug}:{folder_id}",
        )
    return mapping


def verify_mapping(mapping_id: int, *, actor: str = "admin") -> dict:
    mapping = db.get_drive_mapping(mapping_id)
    if not mapping:
        raise ValueError(f"unknown mapping: {mapping_id}")
    snapshot = drive.list_folder_snapshot(mapping["folder_id"])
    folder_name = drive.get_folder_name(mapping["folder_id"]) or mapping.get("folder_name")
    state, kind = _classify(snapshot, folder_name, mapping["folder_id"], mapping["dev_slug"])
    evidence = {
        "snapshot_status": snapshot.status,
        "file_count": len(snapshot.files),
        "subfolder_count": len(snapshot.subfolders),
        "subfolders": snapshot.subfolders[:100],
        "error_code": snapshot.error_code,
        "error": snapshot.error,
    }
    db.update_drive_mapping(mapping_id, mapping_state=state, folder_kind=kind,
                            folder_name=folder_name, confidence=1.0 if state == "proposed" and kind == "development_root" else 0.0,
                            evidence=evidence)
    if state != "proposed" or kind != "development_root":
        raise ValueError(f"mapping cannot be verified: {state}/{kind}")
    db.update_drive_mapping(mapping_id, mapping_state="verified", folder_kind="development_root",
                            verified_by=actor, confidence=1.0, evidence=evidence)
    return db.get_drive_mapping(mapping_id) or {}


def promote_mapping(mapping_id: int, *, actor: str = "admin") -> dict:
    mapping = db.get_drive_mapping(mapping_id)
    if not mapping or mapping.get("mapping_state") != "verified":
        raise ValueError("mapping must be verified before promotion")
    return db.promote_drive_mapping(mapping_id, verified_by=actor)


def reconcile_legacy_crawl_mapping(mapping_id: int, *, evidence: dict,
                                   actor: str = "legacy-reconciliation") -> dict:
    """Promote a legacy mapping when a completed crawl proves it is usable.

    The migration that introduced revisioned mappings intentionally left legacy
    rows as ``proposed``. This path consumes existing crawler evidence without
    pretending that an ambiguous or empty folder is safe. Callers must do the
    duplicate/ambiguity checks before invoking it.
    """
    mapping = db.get_drive_mapping(mapping_id)
    if not mapping:
        raise ValueError(f"unknown mapping: {mapping_id}")
    if mapping.get("mapping_state") == "verified" and mapping.get("folder_kind") == "development_root":
        return mapping
    if mapping.get("mapping_state") not in {"proposed", "unmapped"}:
        raise ValueError(
            f"legacy mapping cannot be reconciled: {mapping.get('mapping_state')}"
        )
    db.update_drive_mapping(
        mapping_id,
        mapping_state="verified",
        folder_kind="development_root",
        confidence=0.95,
        evidence=evidence,
        verified_by=actor,
    )
    return promote_mapping(mapping_id, actor=actor)


def retire_mapping(mapping_id: int) -> bool:
    return db.retire_drive_mapping(mapping_id)
