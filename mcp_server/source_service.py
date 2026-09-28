# -*- coding: utf-8 -*-
"""Read-only source observation and protected canonical reconciliation."""
from __future__ import annotations

from . import db
from . import drive


_OBSERVED_FIELDS = {
    "name", "location", "property_type", "delivery", "zone", "marketer", "summary",
    "price_range", "unit_configs", "status", "last_verified",
}


def _meaningful(value) -> bool:
    return value not in (None, "", [], {})


def _canonical_fields(observation: dict) -> dict:
    fields = {key: observation.get(key) for key in _OBSERVED_FIELDS}
    if not _meaningful(fields.get("location")) and _meaningful(observation.get("city")):
        fields["location"] = observation["city"]
    return {key: value for key, value in fields.items() if _meaningful(value)}


def record_observation(source: str, source_key: str, observation: dict) -> dict:
    return db.record_source_observation(
        source, source_key, observation["slug"], observation,
        observed_name=observation.get("name"),
        observed_folder_id=observation.get("drive_folder_id"),
    )


def _save_proposed_folder(dev_slug: str, observation: dict, source: str) -> dict | None:
    folder_id = observation.get("drive_folder_id")
    if not folder_id:
        return None
    existing = db.list_drive_mappings(dev_slug)
    if any(row.get("folder_id") == folder_id for row in existing):
        return None
    url = observation.get("drive_url") or f"https://drive.google.com/drive/folders/{folder_id}"
    return db.add_drive_mapping(
        dev_slug, folder_id, url, mapping_state="proposed", folder_kind="unknown",
        source=source,
    )


def _record_differences(existing: dict, observation: dict, source: str) -> list[dict]:
    differences = []
    for field, observed in _canonical_fields(observation).items():
        current = existing.get(field)
        if _meaningful(current) and str(current) != str(observed):
            case = db.open_review_case(
                "seed_difference", "medium",
                f"{source} observation differs from canonical {field} for {existing['slug']}",
                dev_slug=existing["slug"],
                evidence={"field": field, "canonical": current, "observed": observed,
                          "source": source},
                dedupe_key=f"seed_difference:{source}:{existing['slug']}:{field}",
            )
            differences.append(case)
    observed_folder = observation.get("drive_folder_id")
    current_folder = existing.get("drive_folder_id")
    if _meaningful(observed_folder) and _meaningful(current_folder) and observed_folder != current_folder:
        differences.append(db.open_review_case(
            "seed_difference", "high",
            f"{source} observation proposes a different Drive folder for {existing['slug']}",
            dev_slug=existing["slug"],
            evidence={"field": "drive_folder_id", "canonical": current_folder,
                      "observed": observed_folder, "source": source},
            dedupe_key=f"seed_difference:{source}:{existing['slug']}:drive_folder_id",
        ))
    return differences


def reconcile_observation(observation: dict, *, source: str,
                          source_key: str | None = None) -> dict:
    """Record one observation and reconcile it without overwriting protection."""
    slug = observation.get("slug") or db.slugify(observation.get("name", ""))
    if not slug:
        raise ValueError("source observation needs a slug or name")
    normalized = dict(observation)
    normalized["slug"] = slug
    source_key = source_key or slug
    record = record_observation(source, source_key, normalized)

    if db.is_source_suppressed(source, source_key):
        return {"action": "suppressed", "observation": record, "slug": slug}

    existing = db.get_development(slug)
    if existing is None:
        values = dict(normalized)
        values["source"] = source
        inserted = db.insert_development(
            values, lifecycle_state="candidate", seed_policy="bootstrap",
            canonical_source=source,
        )
        mapping = _save_proposed_folder(slug, normalized, source)
        return {"action": "candidate_created" if inserted else "unchanged",
                "observation": record, "mapping": mapping,
                "slug": slug, "development": db.get_development(slug)}

    differences = _record_differences(existing, normalized, source)
    if existing.get("lifecycle_state") == "archived":
        return {"action": "archived_ignored", "observation": record,
                "differences": differences, "slug": slug,
                "development": existing}

    policy = existing.get("seed_policy") or "protected"
    filled = {}
    if policy == "bootstrap":
        filled = {key: value for key, value in _canonical_fields(normalized).items()
                  if not _meaningful(existing.get(key))}
        if filled:
            db.update_development_fields(slug, filled, allow_empty=False)
    mapping = _save_proposed_folder(slug, normalized, source)
    return {
        "action": "filled" if filled else "observed",
        "observation": record,
        "differences": differences,
        "filled": filled,
        "mapping": mapping,
        "slug": slug,
        "development": db.get_development(slug),
    }


def reconcile_sources(observations: dict[str, dict], *, source: str) -> dict:
    results = []
    for slug, observation in observations.items():
        item = dict(observation)
        item.setdefault("slug", slug)
        results.append(reconcile_observation(item, source=source, source_key=slug))
    return {
        "total": len(results),
        "candidates": sum(row["action"] == "candidate_created" for row in results),
        "filled": sum(row["action"] == "filled" for row in results),
        "suppressed": sum(row["action"] == "suppressed" for row in results),
        "differences": sum(len(row.get("differences", [])) for row in results),
        "results": results,
    }


def suppress_source(source: str, source_key: str, reason: str, *, actor: str | None = None) -> None:
    db.set_source_suppression(source, source_key, reason, created_by=actor)


def protect_development(slug: str) -> dict:
    if not db.get_development(slug):
        raise ValueError(f"unknown development: {slug}")
    db.update_development_fields(slug, {"seed_policy": "protected"})
    return db.get_development(slug) or {}
