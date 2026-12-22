# -*- coding: utf-8 -*-
"""Historical fact-dispute outcomes that still shape the record.

The listing reviewer and copy gate that produced `listing_disputes` rows were
retired by the owner decision of 2026-12-18 (READ -> WRITE -> CHECK). Their
recorded outcomes are still evidence: a `corrected` dispute supplies a
source-quoted value, and a `needs_evidence` / `resolved_unknown` dispute
withholds a field, but only while the documents and mapping it was decided
against are unchanged (`source_manifest_hash`). Nothing here calls a model or
writes a dispute.
"""
from __future__ import annotations

import hashlib
import json

from . import db

# Consumer identity fields an update never writes (docs/ARCHITECTURE.md §5.3).
IDENTITY_FIELDS = {"slug", "city", "sale_status", "currency"}

# Structured payload fields a recorded correction is applied to while the same
# documents and mapping stand. `zone` is the display neighbourhood, not a pinned
# identity field.
STRUCTURED_DISPUTE_FIELDS = ("unit_types", "delivery", "zone")
# Structured lists whose entries are evidence facts, corrected as one value.
STRUCTURED_LIST_DISPUTE_FIELDS = ("amenities",)
# Counts that can be a range per layout; the correction is stored as bounds.
STRUCTURED_RANGE_CORRECTION_FIELDS = {
    "bathrooms": ("bathrooms_min", "bathrooms_max"),
    "garage_spaces": ("garage_spaces_min", "garage_spaces_max"),
    "parking": ("garage_spaces_min", "garage_spaces_max"),
}

_PROTECTED_DISPUTE_FIELDS = IDENTITY_FIELDS | {
    "subject", "parent", "subject_kind", "listing_type",
}
# Identity and hard-gate facts: an unknown outcome never withholds them.
_DISPUTE_BLOCKING_FIELDS = frozenset(
    _PROTECTED_DISPUTE_FIELDS
    | {"price", "price_range", "price_currency", "currency", "location",
       "pricerange", "pricecurrency", "salestatus", "listingtype"}
)
# Dispute field -> the payload fields an unknown outcome withholds.
_DISPUTE_WITHHOLD_FIELDS = {
    "size_m2": ("size_m2_min", "size_m2_max", "size_m2"),
    "lot_area_m2": ("lot_area_m2_min", "lot_area_m2_max", "lot_area_m2",
                    "lot_area"),
    "bedrooms": ("bedrooms_min", "bedrooms_max", "bedrooms", "unit_types"),
    "bathrooms": ("bathrooms", "bathrooms_min", "bathrooms_max"),
    "parking": ("garage_spaces", "garage_spaces_min", "garage_spaces_max"),
    "garage_spaces": ("garage_spaces", "garage_spaces_min",
                      "garage_spaces_max"),
    "unit_types": ("unit_types", "bedrooms_min", "bedrooms_max", "bedrooms"),
    "delivery": ("delivery", "delivery.planned"),
    "amenities": ("amenities",),
}


def source_manifest_hash(dev_slug: str, docs: list[dict] | None = None) -> str:
    """Identity of the evidence a fact decision was made from.

    A correction or dispute verdict is remembered only while the documents and
    the verified mapping are the ones it was adjudicated against. A changed
    document, a remap or a newly ingested file changes this hash and reopens it.
    """
    docs = db.get_documents(dev_slug) if docs is None else docs
    manifest = {
        "documents": [{"document_id": d.get("drive_file_id"), "md5": d.get("md5"),
                       "modified": d.get("modified_time"),
                       "shareable": d.get("publicly_shareable", 1)} for d in docs],
        "mapping": db.get_current_drive_mapping(dev_slug),
    }
    return hashlib.sha256(json.dumps(
        manifest, sort_keys=True, ensure_ascii=False, default=str
    ).encode()).hexdigest()


def canonical_field_name(name) -> str:
    """A field name without an addressing prefix (`structured.`, `payload.`)."""
    value = str(name or "").strip().casefold()
    changed = True
    while changed:
        changed = False
        for prefix in ("structured.", "development.", "payload."):
            if value.startswith(prefix):
                value = value[len(prefix):]
                changed = True
    return value.strip()


def _withheld_fields_for_dispute(field: str) -> list[str]:
    """Concrete payload fields one unknown dispute outcome withholds."""
    from . import facts

    key = canonical_field_name(field).replace(" ", "_")
    if not key or key in _DISPUTE_BLOCKING_FIELDS:
        return []
    if key in _DISPUTE_WITHHOLD_FIELDS:
        return list(_DISPUTE_WITHHOLD_FIELDS[key])
    if key in facts.RESOLVED_FIELDS:
        names = [key]
        companion = facts.BOUND_COMPANIONS.get(key)
        if companion:
            names.append(companion)
        return names
    return [key]


def withheld_dispute_fields(dev_slug: str) -> set[str]:
    """Payload fields withheld because a fact dispute ended unknown.

    `needs_evidence` and `resolved_unknown` both mean "the evidence cannot
    establish the fact": the field is not published (the specs render N/A /
    N/D). A missing table (a legacy process) withholds nothing.
    """
    slug = str(dev_slug or "").strip()
    if not slug:
        return set()
    try:
        rows = db.list_listing_disputes(
            slug, statuses=["needs_evidence", "resolved_unknown"])
    except Exception:  # noqa: BLE001 - additive table; never block on absence
        return set()
    names: set[str] = set()
    for row in rows or []:
        names.update(_withheld_fields_for_dispute(row.get("field")))
    return names
