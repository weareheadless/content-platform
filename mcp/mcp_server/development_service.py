# -*- coding: utf-8 -*-
"""Application rules for catalog development identity and lifecycle."""
from __future__ import annotations

from . import db, drive, job_service


_ALLOWED_TRANSITIONS = {
    "candidate": {"candidate", "active", "quarantined", "archived"},
    "active": {"active", "quarantined", "archived"},
    "quarantined": {"quarantined", "candidate", "active", "archived"},
    "archived": {"archived", "candidate"},
}

_SOURCE_FIELDS = {
    "location", "property_type", "delivery", "zone", "marketer", "summary",
    "price_range", "unit_configs", "status", "last_verified",
}


def _folder_id(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    return drive.extract_folder_id(value) or value


def confirmation_is_valid(slug: str, token: str | bool | None) -> bool:
    """Accept the server-generated archive token used by local admin forms."""
    return token is True or token in {f"confirm:{slug}", f"archive:{slug}"}


def create_candidate(name: str, drive_url: str, *, slug: str | None = None,
                     source: str = "manual", metadata: dict | None = None,
                     actor: str | None = None) -> dict:
    """Create a protected candidate mapped to an existing Drive folder.

    This function never creates or changes anything in Drive. Verification and
    ingestion are queued separately so the request cannot publish content.
    """
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("development name is required")
    folder_id = _folder_id(drive_url)
    if not folder_id:
        raise ValueError("an existing Drive folder URL or ID is required")
    slug = db.slugify(slug or name)
    if not slug:
        raise ValueError("a valid development slug is required")
    if db.get_development(slug):
        raise ValueError(f"development slug already exists: {slug}")
    if db.find_current_mapping_by_folder(folder_id):
        raise ValueError(f"Drive folder is already verified for another development: {folder_id}")

    values = {key: value for key, value in (metadata or {}).items() if key in _SOURCE_FIELDS}
    values.update({"slug": slug, "name": name, "drive_url": drive_url, "drive_folder_id": folder_id,
                   "source": source})
    inserted = db.insert_development(
        values, lifecycle_state="candidate", seed_policy="protected",
        canonical_source=source,
    )
    if not inserted:
        raise ValueError(f"development slug already exists: {slug}")
    mapping = db.add_drive_mapping(
        slug, folder_id, drive_url, mapping_state="proposed", folder_kind="unknown",
        source=source,
    )
    job = job_service.enqueue(
        "verify_mapping", slug, requested_by=actor,
        progress={"mapping_id": mapping["id"]},
    )
    return {"development": db.get_development(slug), "mapping": mapping, "job": job}


def set_seed_policy(slug: str, policy: str, *, actor: str | None = None) -> dict:
    if policy not in db.SEED_POLICIES:
        raise ValueError(f"invalid seed policy: {policy}")
    if not db.get_development(slug):
        raise ValueError(f"unknown development: {slug}")
    db.update_development_fields(slug, {"seed_policy": policy})
    return db.get_development(slug) or {}


def change_lifecycle(slug: str, target: str, *, actor: str | None = None,
                     reason: str | None = None, confirmation: str | bool | None = None,
                     replacements: list[str] | None = None) -> dict:
    """Apply a reviewed lifecycle transition without deleting catalog data."""
    db._require(target, db.LIFECYCLE_STATES, "lifecycle state")
    current = db.get_development(slug)
    if not current:
        raise ValueError(f"unknown development: {slug}")
    old = current.get("lifecycle_state") or "active"
    if target not in _ALLOWED_TRANSITIONS.get(old, set()):
        raise ValueError(f"invalid lifecycle transition: {old} -> {target}")
    if target == "archived":
        if not confirmation_is_valid(slug, confirmation):
            raise ValueError("archive confirmation is required")
        if not reason:
            raise ValueError("archive reason is required")
        db.archive_development_record(slug, reason, archived_by=actor)
        for replacement in replacements or []:
            db.add_development_replacement(slug, replacement, reason)
        source = current.get("canonical_source") or current.get("source")
        if source:
            db.set_source_suppression(source, slug, reason, created_by=actor)
    elif target == "active":
        mapping = db.get_current_drive_mapping(slug)
        if not mapping or mapping.get("mapping_state") != "verified" or mapping.get("folder_kind") != "development_root":
            raise ValueError("an active development requires a verified development-root mapping")
        db.update_development_fields(slug, {
            "lifecycle_state": "active", "archive_reason": None,
            "archived_at": None, "seed_policy": "protected",
        })
    elif target == "candidate" and old == "archived":
        if not confirmation_is_valid(slug, confirmation):
            raise ValueError("restore confirmation is required")
        db.restore_development_record(slug)
    else:
        db.update_development_fields(slug, {"lifecycle_state": target})
    return db.get_development(slug) or {}


def archive_development(slug: str, *, reason: str, actor: str | None = None,
                        confirmation: str | bool | None = None,
                        replacements: list[str] | None = None) -> dict:
    return change_lifecycle(
        slug, "archived", actor=actor, reason=reason,
        confirmation=confirmation, replacements=replacements,
    )


def activate_development(slug: str, *, actor: str | None = None) -> dict:
    return change_lifecycle(slug, "active", actor=actor)
