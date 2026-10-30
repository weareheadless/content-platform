# -*- coding: utf-8 -*-
"""Application rules for catalog development identity and lifecycle."""
from __future__ import annotations

import re
from urllib.parse import urlparse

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


_DRIVE_FOLDER_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


def _normalize_drive_folder(value: str | None) -> tuple[str, str]:
    """Accept a Drive folder URL or a plausible folder ID, never arbitrary URLs."""
    value = (value or "").strip()
    if not value:
        raise ValueError("a Google Drive folder URL or ID is required")
    if "://" in value:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in {"drive.google.com", "docs.google.com"}:
            raise ValueError("use an HTTPS Google Drive folder URL")
        folder_id = drive.extract_folder_id(parsed.path)
        if not folder_id:
            raise ValueError("the Google Drive URL must point to a folder, not a file")
    else:
        folder_id = value
    if not _DRIVE_FOLDER_ID.fullmatch(folder_id):
        raise ValueError("the Drive folder ID is malformed; paste its folder URL")
    return folder_id, f"https://drive.google.com/drive/folders/{folder_id}"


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
    folder_id, folder_url = _normalize_drive_folder(drive_url)
    slug = db.slugify(slug or name)
    if not slug:
        raise ValueError("a valid development slug is required")

    existing = db.get_development(slug)
    same_dev_mappings = [row for row in db.find_mappings_by_folder(folder_id)
                         if row.get("dev_slug") == slug]
    existing_folder_id = None
    if existing:
        existing_folder_id = existing.get("drive_folder_id")
        if not existing_folder_id and existing.get("drive_url"):
            try:
                existing_folder_id, _ = _normalize_drive_folder(existing.get("drive_url"))
            except ValueError:
                existing_folder_id = None
    if existing and not (
        existing.get("lifecycle_state") == "candidate"
        and (existing_folder_id == folder_id or same_dev_mappings)
    ):
        raise ValueError(f"development slug already exists: {slug}")
    claimed = db.find_mappings_by_folder(folder_id, exclude_slug=slug)
    if claimed:
        owners = ", ".join(sorted({row["dev_slug"] for row in claimed}))
        raise ValueError(f"Drive folder is already claimed by another development: {owners}")
    legacy_owners = db.find_developments_by_drive_folder(folder_id, exclude_slug=slug)
    if legacy_owners:
        owners = ", ".join(sorted({row["slug"] for row in legacy_owners}))
        raise ValueError(f"Drive folder is already assigned to another development: {owners}")

    values = {key: value for key, value in (metadata or {}).items() if key in _SOURCE_FIELDS}
    # Keep the legacy drive_folder_id column empty until promotion. db.init_db
    # backfills any populated legacy column as a second current mapping, which
    # would otherwise duplicate this proposed revision on the next request.
    values.update({"slug": slug, "name": name, "drive_url": folder_url, "drive_folder_id": None,
                   "source": source})
    inserted = False
    if not existing:
        inserted = db.insert_development(
            values, lifecycle_state="candidate", seed_policy="protected",
            canonical_source=source,
        )
        if not inserted:
            # A competing request may have inserted the same slug. Re-read it
            # and accept only an exact retry of this same manual intake.
            existing = db.get_development(slug)
            if not existing or existing.get("lifecycle_state") != "candidate":
                raise ValueError(f"development slug already exists: {slug}")
            race_mapping = [row for row in db.find_mappings_by_folder(folder_id)
                            if row.get("dev_slug") == slug]
            race_folder_id = existing.get("drive_folder_id")
            if not race_folder_id and existing.get("drive_url"):
                try:
                    race_folder_id, _ = _normalize_drive_folder(existing.get("drive_url"))
                except ValueError:
                    race_folder_id = None
            if race_folder_id != folder_id and not race_mapping:
                raise ValueError(f"development slug already exists: {slug}")

    mappings = [row for row in db.find_mappings_by_folder(folder_id)
                if row.get("dev_slug") == slug]
    mapping = mappings[0] if mappings else db.add_drive_mapping(
        slug, folder_id, folder_url, mapping_state="proposed", folder_kind="unknown",
        source=source,
    )

    job = db.get_active_job("verify_mapping", slug)
    if not job and mapping.get("mapping_state") not in {"verified", "retired"}:
        job = job_service.enqueue(
            "verify_mapping", slug, requested_by=actor,
            progress={"mapping_id": mapping["id"]},
            idempotency_key=f"manual-drive-intake:{slug}:{folder_id}",
        )
    return {
        "development": db.get_development(slug), "mapping": mapping, "job": job,
        "created": bool(inserted), "reused": not bool(inserted),
    }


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
