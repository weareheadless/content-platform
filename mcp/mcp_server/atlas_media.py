# -*- coding: utf-8 -*-
"""Pure source-side Step 11 media selector/manifest.

Builds the neutral ingestion contract manifest from classified source rows:
marketing property media, typed floor plans outside the marketing gallery,
separate ordered construction updates, and the cover index for the best
cover-eligible (showroom/render/exterior) image.

No database, storage, network or model calls happen here.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit


_MARKETING_CATEGORIES = (
    "showroom", "render", "interior", "exterior", "amenity",
)
_COVER_CATEGORIES = {"showroom", "render", "exterior"}
_FALLBACK_COVER_CATEGORIES = {"interior", "amenity"}
_NON_REAL_ESTATE_CATEGORIES = {
    "document", "other", "other_non_real_estate", "unknown",
}
_ALLOWED_KINDS = {"property", "floor_plan"}
_CAPTURE_BASES = {"camera", "source_modified", "first_seen"}
_USAGE_BASES = {"developer_public", "developer_shared", "licensed", "own"}
_PROVENANCE_KEYS = {
    "basis", "reviewed_mapping_ref", "shareability", "reviewed_at",
}
_DEFAULT_SCORES = {
    "showroom": 50,
    "render": 50,
    "interior": 30,
    "exterior": 15,
    "amenity": 15,
    "construction": 10,
    "floor_plan": 5,
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_CREDENTIAL_QUERY_TOKENS = {
    "token", "signature", "sig", "expires", "expire", "credential",
    "credentials", "secret", "password", "passwd", "auth", "authorization",
    "apikey", "accesskey", "key",
}
_BLOCKED_SOURCE_HOSTS = {"drive.google.com", "docs.google.com"}


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _flag(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _optional_number(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = float(value.strip())
        except ValueError:
            return value
        return int(parsed) if parsed.is_integer() else parsed
    return value


def _positive_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _parse_timestamp(value):
    """Parse a UTC RFC 3339 timestamp, or return None if invalid."""
    if not isinstance(value, str) or not _TIMESTAMP_RE.match(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        return None
    return parsed


def _valid_sha256(value) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _valid_source_page(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    host = (parts.hostname or "").casefold()
    if host in _BLOCKED_SOURCE_HOSTS:
        return False
    if not host and any(blocked in text.casefold() for blocked in _BLOCKED_SOURCE_HOSTS):
        return False
    for key, _ in parse_qsl(parts.query, keep_blank_values=True):
        key_lower = key.casefold()
        tokens = [token for token in re.split(r"[^a-z0-9]+", key_lower) if token]
        if any(token in _CREDENTIAL_QUERY_TOKENS for token in tokens):
            return False
        if key_lower.startswith(("x-amz-", "x-goog-")):
            return False
    return True


def _valid_provenance(value):
    """Return the normalized structured provenance, or None if invalid."""
    if not isinstance(value, dict):
        return None
    if set(value) != _PROVENANCE_KEYS:
        return None
    basis = value.get("basis")
    if not isinstance(basis, str) or basis not in _USAGE_BASES:
        return None
    reviewed_ref = value.get("reviewed_mapping_ref")
    if reviewed_ref is not None:
        if not isinstance(reviewed_ref, str) or not reviewed_ref.strip():
            return None
    shareability = value.get("shareability")
    if shareability is not None:
        if not isinstance(shareability, str) or not shareability.strip():
            return None
    reviewed_at = value.get("reviewed_at")
    if reviewed_at is not None:
        if not isinstance(reviewed_at, str) or _parse_timestamp(reviewed_at) is None:
            return None
    return {
        "basis": basis,
        "reviewed_mapping_ref": reviewed_ref,
        "shareability": shareability,
        "reviewed_at": reviewed_at,
    }


def _default_score(category: str):
    return _DEFAULT_SCORES[category]


def _resolve_score(value, category: str):
    if value is None or isinstance(value, bool):
        return _default_score(category)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = float(value.strip())
        except ValueError:
            return _default_score(category)
        return int(parsed) if parsed.is_integer() else parsed
    return _default_score(category)


def _bilingual(value) -> dict:
    """Keep the contract's en/es keys; never infer or translate a language."""
    if isinstance(value, dict):
        en = _text(value.get("en")) or None
        es = _text(value.get("es")) or None
        return {"en": en, "es": es}
    if isinstance(value, str):
        # Legacy single-string metadata is English source text only; no
        # Spanish is inferred from it.
        return {"en": _text(value) or None, "es": None}
    return {"en": None, "es": None}


def _classify(row: dict):
    """Return (category, kind) for an accepted row, or None to omit it."""
    if "is_real_estate" not in row:
        return None
    if not _flag(row.get("is_real_estate")):
        return None

    kind_raw = _text(row.get("kind")).casefold()
    if kind_raw and kind_raw not in _ALLOWED_KINDS:
        return None

    raw_category = _text(row.get("category")).casefold()
    caption_category = _text(row.get("caption_category")).casefold()

    if (raw_category in _NON_REAL_ESTATE_CATEGORIES
            or caption_category in _NON_REAL_ESTATE_CATEGORIES):
        return None

    is_construction = _flag(row.get("is_construction"))
    is_showroom = _flag(row.get("is_showroom"))

    if (is_construction or raw_category == "construction"
            or caption_category == "construction"):
        return "construction", "property"
    if (kind_raw == "floor_plan" or raw_category == "floor_plan"
            or caption_category == "floor_plan"):
        return "floor_plan", "floor_plan"
    if is_showroom or raw_category == "showroom" or caption_category == "showroom":
        return "showroom", "property"
    if raw_category in _MARKETING_CATEGORIES:
        return raw_category, "property"
    if caption_category in _MARKETING_CATEGORIES:
        return caption_category, "property"
    return None


def _prepare_row(row: dict, index: int):
    if not isinstance(row, dict):
        return None
    classified = _classify(row)
    if classified is None:
        return None
    if not _valid_sha256(row.get("sha256")):
        return None
    if not _valid_source_page(row.get("source_page")):
        return None
    captured = _parse_timestamp(row.get("captured_at"))
    if captured is None:
        return None
    captured_basis = _text(row.get("captured_at_basis"))
    if captured_basis not in _CAPTURE_BASES:
        return None
    provenance = _valid_provenance(row.get("usage_provenance"))
    if provenance is None:
        return None

    category, kind = classified
    return {
        "row": row,
        "category": category,
        "kind": kind,
        "index": index,
        "sha256": row.get("sha256"),
        "source_page": _text(row.get("source_page")),
        "captured_at": row.get("captured_at"),
        "captured_at_basis": captured_basis,
        "captured_timestamp": captured.timestamp(),
        "usage_provenance": provenance,
        "score": _resolve_score(row.get("score"), category),
        "rank_hint": _positive_int(row.get("rank")),
        "order_hint": _positive_int(row.get("order")),
    }


def _media_sort_key(item: dict):
    rank_hint = item["rank_hint"]
    order_hint = item["order_hint"]
    return (
        -float(item["score"]),
        (0, rank_hint) if rank_hint is not None else (1, 0),
        (0, order_hint) if order_hint is not None else (1, 0),
        item["index"],
    )


MAX_GALLERY = 60
MAX_FLOOR_PLANS = 10
MAX_CONSTRUCTION = 30  # 60 + 10 + 30 = the contract's 100 references per item


def _construction_sort_key(item: dict):
    return (item["captured_timestamp"], item["index"])


def _dedupe_by_hash(items: list[dict]) -> list[dict]:
    seen = set()
    unique = []
    for item in items:
        if item["sha256"] in seen:
            continue
        seen.add(item["sha256"])
        unique.append(item)
    return unique


def _entry(item: dict, order: int) -> dict:
    row = item["row"]
    return {
        "sha256": item["sha256"],
        "url": _text(row.get("url")) or None,
        "kind": item["kind"],
        "category": item["category"],
        "is_real_estate": True,
        # Rank locally in catalog points; the ingest API accepts only [0, 1].
        "score": max(0.0, min(1.0, item["score"] / 100)),
        "rank": order + 1,
        "width": _optional_number(row.get("width")),
        "height": _optional_number(row.get("height")),
        "mime": _text(row.get("mime")) or None,
        "order": order,
        "caption": _bilingual(row.get("caption")),
        "alt": _bilingual(row.get("alt")),
        "source_page": item["source_page"],
        "captured_at": item["captured_at"],
        "captured_at_basis": item["captured_at_basis"],
        "usage_provenance": item["usage_provenance"],
    }


def build_media(rows) -> dict:
    """Select and order Step 11 media from classified source rows.

    Args:
        rows: iterable of dicts carrying the contract media keys plus
            ``is_construction``, ``is_showroom`` and ``caption_category``.

    Returns:
        {"media": [...], "cover_index": int | None, "constructionUpdates": [...]}
        with marketing gallery entries first, typed floor plans after them,
        construction updates in their separate ordered array, and the cover
        pointing at a showroom/render/exterior entry, else an interior or
        amenity entry, never a floor plan or construction (or null).
    """
    selected = []
    for index, row in enumerate(rows or []):
        item = _prepare_row(row, index)
        if item is not None:
            selected.append(item)

    marketing = [item for item in selected
                 if item["category"] in _MARKETING_CATEGORIES]
    floor_plans = [item for item in selected
                   if item["category"] == "floor_plan"]
    construction = [item for item in selected
                    if item["category"] == "construction"]

    marketing.sort(key=_media_sort_key)
    floor_plans.sort(key=_media_sort_key)
    construction.sort(key=_construction_sort_key)

    # Contract §8: at most 100 media references per item, media and
    # construction together. Keep the best-ranked gallery, the floor plans
    # and the newest construction captures (still oldest first on the wire).
    marketing = _dedupe_by_hash(marketing)[:MAX_GALLERY]
    floor_plans = _dedupe_by_hash(floor_plans)[:MAX_FLOOR_PLANS]
    media_items = _dedupe_by_hash(marketing + floor_plans)
    media_hashes = {item["sha256"] for item in media_items}
    construction_items = _dedupe_by_hash(
        [item for item in construction if item["sha256"] not in media_hashes]
    )[-MAX_CONSTRUCTION:]

    media = [_entry(item, order) for order, item in enumerate(media_items)]
    # Owner 2026-12-25: with no showroom/render/exterior, the best interior
    # or amenity photo is the cover. Floor plans, logos and construction never.
    cover_index = next((
        order for order, item in enumerate(media_items)
        if item["category"] in _COVER_CATEGORIES
    ), None)
    if cover_index is None:
        cover_index = next((
            order for order, item in enumerate(media_items)
            if item["category"] in _FALLBACK_COVER_CATEGORIES
        ), None)
    construction_updates = [
        _entry(item, order) for order, item in enumerate(construction_items)
    ]
    return {
        "media": media,
        "cover_index": cover_index,
        "constructionUpdates": construction_updates,
    }
