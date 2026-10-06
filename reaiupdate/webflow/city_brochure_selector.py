"""Deterministic Property Listing eligibility and shortlist selection.

The brochure job may use grounded research to explain a selection, but it must
never delegate the identity of the selected listings to an LLM.  This module is
deliberately side-effect free: it normalizes the live Webflow shape (or a flat
database export), applies hard gates, scores eligible rows, and returns a
stable manifest that can be persisted outside Webflow.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
import unicodedata
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse


SELECTOR_VERSION = "city-brochure-selector.v2-no-individual-inventory"
# Property Listings currently exposes a collection slug but not a canonical
# public item URL field. Do not invent a detail route by default; callers may
# opt into a verified base URL after checking the live template.
DEFAULT_PUBLIC_URL_BASE: str | None = None
DEFAULT_CITY_REFERENCE_IDS = {
    "playa del carmen": "687fb1c1cf874c5eb88b8d2f",
}


@dataclass(frozen=True)
class SelectionPolicy:
    """Rules for the canary shortlist.

    ``max_age_days`` is intentionally explicit.  A caller can tighten it for
    a production run without changing the selector algorithm or version.
    """

    min_items: int = 6
    max_items: int = 8
    max_age_days: int = 30
    max_per_neighborhood: int = 2
    public_url_base: str | None = DEFAULT_PUBLIC_URL_BASE
    city_reference_ids: Mapping[str, str] = field(
        default_factory=lambda: dict(DEFAULT_CITY_REFERENCE_IDS)
    )
    require_published_state: bool = True

    def __post_init__(self) -> None:
        if self.min_items < 1:
            raise ValueError("min_items must be positive")
        if self.max_items < self.min_items:
            raise ValueError("max_items must be >= min_items")
        if self.max_age_days <= 0:
            raise ValueError("max_age_days must be positive")
        if self.max_per_neighborhood < 1:
            raise ValueError("max_per_neighborhood must be positive")
        if self.public_url_base is not None:
            parsed = urlparse(self.public_url_base)
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("public_url_base must be an https URL")


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def _slug(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text or "unknown"


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").replace("$", "").strip()
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _ratio(value: Any) -> float | None:
    number = _number(value)
    if number is None:
        return None
    if 0 <= number <= 1:
        return number
    if 0 <= number <= 100:
        return number / 100.0
    return None


def _datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            text += "T00:00:00+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(value: Any) -> str | None:
    parsed = _datetime(value)
    return parsed.isoformat().replace("+00:00", "Z") if parsed else None


def _reference_id(value: Any) -> str | None:
    if isinstance(value, Mapping):
        return _clean_text(_first(value, "id", "itemId", "_id", "slug", "name"))
    return _clean_text(value)


def _reference_names(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple)) else [value]
    result: list[str] = []
    for entry in values:
        if isinstance(entry, Mapping):
            for key in ("name", "label", "slug", "displayName"):
                text = _clean_text(entry.get(key))
                if text:
                    result.append(text)
        else:
            text = _clean_text(entry)
            if text:
                result.append(text)
    return result


def _image(value: Any) -> dict[str, Any] | None:
    """Normalize common Webflow image field shapes."""
    if isinstance(value, (list, tuple)):
        for entry in value:
            found = _image(entry)
            if found:
                return found
        return None
    if isinstance(value, Mapping):
        url = _clean_text(_first(value, "url", "src", "hostedUrl", "fileUrl"))
        if not url:
            nested = _first(value, "image", "asset", "file")
            return _image(nested)
        return {
            "url": url,
            "alt": _clean_text(_first(value, "alt", "altText", "description")),
            "width": int(_number(value.get("width")) or 0) or None,
            "height": int(_number(value.get("height")) or 0) or None,
        }
    text = _clean_text(value)
    return {"url": text, "alt": None, "width": None, "height": None} if text else None


def _field_data(raw: Mapping[str, Any]) -> dict[str, Any]:
    fields = raw.get("fieldData")
    result = dict(fields) if isinstance(fields, Mapping) else dict(raw)
    for key in ("id", "slug", "name", "isDraft", "isArchived", "createdOn", "lastUpdated"):
        if raw.get(key) is not None:
            result.setdefault(key, raw[key])
    return result


def _city_matches(
    source: Mapping[str, Any],
    city_name: str,
    city_reference_ids: Mapping[str, str],
) -> bool:
    target_slug = _slug(city_name)
    expected_id = city_reference_ids.get(city_name.strip().lower())
    values: list[Any] = []
    for key in ("city", "city_name", "location_city", "city-2", "city_2", "location"):
        if key in source:
            values.append(source[key])
    for value in values:
        reference = _reference_id(value)
        if reference and expected_id and reference == expected_id:
            return True
        for name in _reference_names(value):
            if _slug(name) == target_slug:
                return True
    return False


def _category(value: Any) -> str | None:
    text = _clean_text(value)
    if not text:
        return None
    option_ids = {
        "c1f97752919bf8a09dddb6bf9a4bde99": "Value Opportunity",
        "f853334e82cfd7485ab435e96309ac31": "Prime Collection",
        "cee11d900cb5c80c472bf1aa8a015669": "Emerging Market",
        "508c538f99946bf9201354eb40bf2dc0": "High Liquidity",
    }
    if text.lower() in option_ids:
        return option_ids[text.lower()]
    normalized = re.sub(r"[^a-z]+", " ", text.lower()).strip()
    aliases = {
        "value": "Value Opportunity",
        "value opportunity": "Value Opportunity",
        "premium": "Prime Collection",
        "prime collection": "Prime Collection",
        "emerging": "Emerging Market",
        "emerging market": "Emerging Market",
        "emerging zone": "Emerging Market",
        "liquidity": "High Liquidity",
        "high liquidity": "High Liquidity",
        "market mover": "High Liquidity",
    }
    return aliases.get(normalized)


def _explicit_inventory_gate(source: Mapping[str, Any]) -> tuple[str | None, bool]:
    """Apply only an explicit exclusion gate; never infer per-listing stock.

    The MCP city snapshot owns development-level availability observations.
    Individual Property Listings no longer provide a reliable unit count or
    velocity measure, so those fields must not influence shortlist selection or
    appear in generated listing content.
    """
    if source.get("sold_out") is True or source.get("is_sold_out") is True:
        return "sold out", False
    if source.get("available") is False or source.get("is_available") is False:
        return "unavailable", False
    raw = _first(
        source,
        "availability",
        "availability-state",
        "availability_state",
        "listing-status",
        "listing_status",
        "delivery-status-text",
        "delivery_status_text",
        "status",
    )
    if isinstance(raw, Mapping):
        raw = _first(raw, "state", "status", "label", "value")
    text = _clean_text(raw)
    if not text:
        return None, True
    normalized = re.sub(r"[^a-z]+", " ", text.lower()).strip()
    unavailable = {
        "sold",
        "sold out",
        "soldout",
        "unavailable",
        "off market",
        "archived",
        "not available",
    }
    return text, normalized not in unavailable


def _price(source: Mapping[str, Any]) -> tuple[float | None, float | None, bool, str]:
    # The live site can expose a formatted/display price that differs from
    # Webflow's API values.  The approved brochure policy treats the API
    # default-price fields as canonical whenever they are present.
    api_min_present = any(
        key in source and source[key] is not None
        for key in ("default-price-min", "default_price_min")
    )
    api_max_present = any(
        key in source and source[key] is not None
        for key in ("default-price-max", "default_price_max")
    )
    if api_min_present or api_max_present:
        minimum = _positive(_first(source, "default-price-min", "default_price_min"))
        maximum = _positive(_first(source, "default-price-max", "default_price_max"))
        price_source = "webflow_api_default_price"
    else:
        minimum = _positive(_first(source, "price_usd_min", "price_min", "price"))
        maximum = _positive(_first(source, "price_usd_max", "price_max", "price"))
        price_source = "fallback_listing_price"
    on_request = source.get("pricing_on_request") is True or source.get("price-on-request") is True
    state = _clean_text(_first(source, "price_state", "pricing_state", "price-status"))
    if state and "request" in state.lower():
        on_request = True
    if minimum is not None and maximum is None:
        maximum = minimum
    if maximum is not None and minimum is None:
        minimum = maximum
    return minimum, maximum, on_request, price_source


def _material_hash(listing: Mapping[str, Any]) -> str:
    material = {
        key: listing.get(key)
        for key in (
            "price_usd_min",
            "price_usd_max",
            "price_per_sqm",
            "image_url",
            "public_url",
            "last_updated",
            "neighborhood",
            "selection_score",
        )
    }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _rating_score(source: Mapping[str, Any]) -> float:
    raw = _number(_first(source, "property_quality_score", "quality_score", "analyst_rating_score"))
    if raw is not None:
        return _clamp(raw, 0, 15)
    text = _clean_text(_first(source, "analyst-rating", "analyst_rating", "rating", "quality"))
    if not text:
        return 0.0
    lowered = text.lower()
    if any(token in lowered for token in ("high", "excellent", "strong", "premium")):
        return 15.0
    if any(token in lowered for token in ("medium", "good", "balanced")):
        return 10.0
    if any(token in lowered for token in ("low", "weak")):
        return 5.0
    return 0.0


def _score(
    source: Mapping[str, Any],
    *,
    now: datetime,
    max_age_days: int,
    city_price_per_sqm: float | None,
) -> tuple[float, dict[str, float]]:
    category = _category(_first(source, "opportunity_category", "category", "investment-tag", "investment_tag"))
    explicit_thesis = _number(_first(source, "thesis_fit_score", "current_thesis_fit"))
    thesis = _clamp(explicit_thesis, 0, 25) if explicit_thesis is not None else {
        "Value Opportunity": 22.0,
        "Prime Collection": 20.0,
        "Emerging Market": 20.0,
        "High Liquidity": 18.0,
    }.get(category, 12.0)

    price = 0.0
    listing_pps = _positive(_first(source, "price_per_sqm", "price-per-sqm-2", "price-per-sqm"))
    if city_price_per_sqm and listing_pps:
        delta = abs(listing_pps - city_price_per_sqm) / city_price_per_sqm
        price = _clamp(20.0 * (1.0 - delta), 0.0, 20.0)

    neighborhood = _number(_first(source, "neighborhood_score", "neighborhood_signal_score"))
    neighborhood_score = _clamp(neighborhood, 0, 15) if neighborhood is not None else 0.0
    quality = _rating_score(source)

    updated = _datetime(_first(source, "last_updated", "last-updated", "lastUpdated", "last_verified", "last-verified"))
    age_days = max(0.0, (now - updated).total_seconds() / 86400) if updated else float(max_age_days)
    freshness = _clamp(10.0 * (1.0 - age_days / max_age_days), 0.0, 10.0)

    completeness_fields = (
        "neighborhood",
        "price_per_sqm",
        "bedrooms",
        "size_m2_min",
        "size_m2_max",
        "analyst_rating",
        "amenities",
        "developer",
    )
    completeness = 10.0 * sum(source.get(key) not in (None, "", [], {}) for key in completeness_fields) / len(completeness_fields)
    breakdown = {
        "thesis_fit": round(thesis, 4),
        "price_position": round(price, 4),
        "neighborhood_signal": round(neighborhood_score, 4),
        "property_quality": round(quality, 4),
        "data_freshness": round(freshness, 4),
        "data_completeness": round(completeness, 4),
        "portfolio_diversity": 0.0,
    }
    return round(sum(breakdown.values()), 4), breakdown


def normalize_listing(
    raw: Mapping[str, Any],
    *,
    city_name: str,
    policy: SelectionPolicy,
    now: Any = None,
    city_price_per_sqm: float | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return a normalized candidate and deterministic exclusion reasons."""
    if not isinstance(raw, Mapping):
        return None, [{"code": "listing_shape", "message": "listing must be an object"}]
    source = _field_data(raw)
    reasons: list[dict[str, Any]] = []
    listing_id = _clean_text(raw.get("id") or source.get("id"))
    slug = _clean_text(_first(source, "slug", "property_slug", "property-slug"))
    name = _clean_text(_first(source, "name", "development_name", "title"))
    if not listing_id and not slug:
        reasons.append({"code": "identity_missing", "message": "stable listing identity is required"})
    if not name:
        reasons.append({"code": "name_missing", "message": "listing name is required"})
    if not _city_matches(source, city_name, policy.city_reference_ids):
        reasons.append({"code": "city_mismatch", "message": "listing is not explicitly associated with the target city"})

    url = _clean_text(_first(source, "listing-url", "listing_url", "property-url", "property_url", "public_url", "url"))
    if not url and slug and policy.public_url_base:
        url = policy.public_url_base.rstrip("/") + "/" + slug
    parsed_url = urlparse(url or "")
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        reasons.append({"code": "public_url_missing", "message": "a canonical https listing URL is required"})
    elif parsed_url.netloc.lower().removeprefix("www.") != "casamigo.net":
        reasons.append({"code": "public_url_host", "message": "listing URL must resolve to casamigo.net"})

    image = _image(
        _first(source, "main-image", "main_image", "featured-image", "featured_image", "thumbnail-image", "thumbnail_image", "image", "image-url", "image_url", "thumbnail", "gallery")
    )
    if not image or urlparse(str(image.get("url") or "")).scheme != "https":
        reasons.append({"code": "image_missing", "message": "at least one https listing image is required"})

    minimum, maximum, pricing_on_request, price_source = _price(source)
    if minimum is None and maximum is None and not pricing_on_request:
        reasons.append({"code": "price_missing", "message": "current pricing or pricing on request is required"})

    explicit_inventory_state, available = _explicit_inventory_gate(source)
    if not available:
        reasons.append(
            {
                "code": "unavailable",
                "message": f"listing has an explicit unavailable state: {explicit_inventory_state or 'unavailable'}",
            }
        )

    archived = source.get("isArchived") is True or source.get("is_archived") is True or source.get("archived") is True
    draft = source.get("isDraft") is True or source.get("is_draft") is True or source.get("draft") is True
    explicit_published = _first(source, "published", "is_published")
    if explicit_published is False:
        reasons.append({"code": "not_published", "message": "listing is not published"})
    if archived:
        reasons.append({"code": "archived", "message": "listing is archived"})
    if draft:
        reasons.append({"code": "draft", "message": "listing is still a draft"})
    if policy.require_published_state and explicit_published is None and "isDraft" not in source and "is_draft" not in source and "lastPublished" not in source and "last_published" not in source and "publishedAt" not in source and "published_at" not in source:
        reasons.append({"code": "publication_state_missing", "message": "published listing state is not verifiable"})

    updated = _iso(_first(source, "last_updated", "last-updated", "lastUpdated", "last_verified", "last-verified"))
    if not updated:
        reasons.append({"code": "freshness_missing", "message": "listing freshness timestamp is required"})
    else:
        reference_now = _datetime(now) or datetime.now(timezone.utc)
        age = (reference_now - _datetime(updated)).total_seconds() / 86400
        if age < -1:
            reasons.append({"code": "freshness_future", "message": "listing timestamp is in the future"})
        elif age > policy.max_age_days:
            reasons.append({"code": "freshness_expired", "message": f"listing facts are older than {policy.max_age_days} days"})

    neighborhood = _clean_text(_first(source, "neighborhood", "zone", "region", "location", "area")) or "Unspecified"
    development = _clean_text(_first(source, "development_name", "development", "project", "name")) or name
    category = _category(_first(source, "opportunity_category", "category", "investment-tag", "investment_tag"))
    reference_now = _datetime(now) or datetime.now(timezone.utc)
    score, breakdown = _score(source, now=reference_now, max_age_days=policy.max_age_days, city_price_per_sqm=city_price_per_sqm)
    normalized: dict[str, Any] = {
        "property_listing_id": listing_id or slug,
        "property_slug": slug,
        "development_name": name,
        "public_url": url,
        "image_url": image.get("url") if image else None,
        "image_alt": (image.get("alt") if image else None) or f"{name or 'Property'} in {city_name}",
        "image_width": image.get("width") if image else None,
        "image_height": image.get("height") if image else None,
        "neighborhood": neighborhood,
        "development_key": _slug(development),
        "opportunity_category": category,
        "price_usd_min": minimum,
        "price_usd_max": maximum,
        "pricing_on_request": pricing_on_request,
        "price_source": price_source,
        "price_per_sqm": _positive(_first(source, "price_per_sqm", "price-per-sqm-2", "price-per-sqm")),
        "bedrooms": _positive(_first(source, "bedrooms", "bedroom_count")),
        "size_m2_min": _positive(_first(source, "size_m2_min", "size-m2-min-2", "size-m2-min")),
        "size_m2_max": _positive(_first(source, "size_m2_max", "size-m2-max-2", "size-m2-max")),
        "last_updated": updated,
        "selection_score": score,
        "score_breakdown": breakdown,
        "why_it_qualifies": _clean_text(_first(source, "why_it_qualifies", "selection_reason", "rationale")),
        "analyst_rating": _clean_text(_first(source, "analyst-rating", "analyst_rating", "rating", "quality")),
        "source_index": raw.get("source_index"),
    }
    normalized = {key: value for key, value in normalized.items() if value not in (None, "")}
    normalized["material_fingerprint"] = _material_hash(normalized)
    return (normalized if not reasons else None), reasons


def _diversity_bonus(candidate: Mapping[str, Any], selected: list[Mapping[str, Any]]) -> float:
    if not selected:
        return 0.0
    dimensions = (
        candidate.get("neighborhood") not in {item.get("neighborhood") for item in selected},
        candidate.get("opportunity_category") not in {item.get("opportunity_category") for item in selected},
        _price_band(candidate) not in {_price_band(item) for item in selected},
    )
    return 5.0 if any(dimensions) else 0.0


def _price_band(candidate: Mapping[str, Any]) -> str:
    value = candidate.get("price_usd_min") or candidate.get("price_usd_max")
    if value is None:
        return "on-request"
    amount = float(value)
    if amount < 250_000:
        return "entry"
    if amount < 500_000:
        return "mid"
    return "upper"


def classify_changes(
    shortlist: Iterable[Mapping[str, Any]],
    previous_shortlist: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Label additions and material changes against the last success."""
    previous = {
        str(item.get("property_listing_id") or item.get("id") or item.get("property_slug")): item
        for item in previous_shortlist or []
        if isinstance(item, Mapping)
        and (item.get("property_listing_id") or item.get("id") or item.get("property_slug"))
    }
    added: list[str] = []
    removed: list[str] = []
    updated: list[str] = []
    current_ids: list[str] = []
    result: list[dict[str, Any]] = []
    for item in shortlist:
        row = dict(item)
        key = str(row.get("property_listing_id") or row.get("property_slug"))
        current_ids.append(key)
        old = previous.get(key)
        if old is None:
            label = "New this week"
            added.append(key)
        else:
            old_fingerprint = old.get("material_fingerprint")
            changed = old_fingerprint and old_fingerprint != row.get("material_fingerprint")
            if not changed:
                for field_name in ("price_usd_min", "price_usd_max", "image_url", "last_updated", "selection_score"):
                    if old.get(field_name) != row.get(field_name):
                        changed = True
                        break
            label = "Updated" if changed else None
            if changed:
                updated.append(key)
        if label:
            row["change_label"] = label
        result.append(row)
    for key in previous:
        if key not in current_ids:
            removed.append(key)
    return {
        "shortlist": result,
        "added": added,
        "removed": removed,
        "updated": updated,
        "carried": [key for key in current_ids if key in previous and key not in updated],
    }


def select_shortlist(
    listings: Iterable[Mapping[str, Any]],
    *,
    city_name: str,
    previous_shortlist: Iterable[Mapping[str, Any]] | None = None,
    policy: SelectionPolicy = SelectionPolicy(),
    now: Any = None,
    city_price_per_sqm: float | None = None,
) -> dict[str, Any]:
    """Return a stable shortlist, rejection manifest, and change set."""
    eligible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, raw in enumerate(listings):
        candidate, reasons = normalize_listing(
            raw,
            city_name=city_name,
            policy=policy,
            now=now,
            city_price_per_sqm=city_price_per_sqm,
        )
        if candidate:
            candidate["source_index"] = index
            eligible.append(candidate)
        else:
            rejected.append({
                "property_listing_id": _clean_text(raw.get("id")) if isinstance(raw, Mapping) else None,
                "source_index": index,
                "reasons": reasons,
            })

    remaining = sorted(
        eligible,
        key=lambda item: (
            -float(item.get("selection_score") or 0),
            str(item.get("opportunity_category") or ""),
            str(item.get("development_name") or ""),
            str(item.get("property_listing_id") or ""),
        ),
    )
    selected: list[dict[str, Any]] = []
    development_keys: set[str] = set()
    neighborhood_counts: dict[str, int] = {}
    while remaining and len(selected) < policy.max_items:
        ranked: list[tuple[float, tuple[str, str, str], dict[str, Any]]] = []
        for item in remaining:
            development_key = str(item.get("development_key") or "")
            neighborhood = str(item.get("neighborhood") or "Unspecified")
            if development_key in development_keys:
                continue
            if neighborhood_counts.get(neighborhood, 0) >= policy.max_per_neighborhood:
                continue
            total = float(item.get("selection_score") or 0) + _diversity_bonus(item, selected)
            tie = (
                str(item.get("opportunity_category") or ""),
                str(item.get("development_name") or ""),
                str(item.get("property_listing_id") or ""),
            )
            ranked.append((total, tie, item))
        if not ranked:
            break
        _, _, chosen = max(ranked, key=lambda row: (row[0], tuple(reversed(row[1]))))
        chosen = dict(chosen)
        chosen["score_breakdown"] = dict(chosen.get("score_breakdown") or {})
        diversity = _diversity_bonus(chosen, selected)
        chosen["score_breakdown"]["portfolio_diversity"] = diversity
        chosen["selection_score"] = round(min(100.0, float(chosen.get("selection_score") or 0) + diversity), 4)
        chosen["selection_rank"] = len(selected) + 1
        selected.append(chosen)
        development_keys.add(str(chosen.get("development_key") or ""))
        neighborhood = str(chosen.get("neighborhood") or "Unspecified")
        neighborhood_counts[neighborhood] = neighborhood_counts.get(neighborhood, 0) + 1
        remaining.remove(next(item for item in remaining if item.get("property_listing_id") == chosen.get("property_listing_id")))

    # If diversity constraints prevent the minimum, fill honestly from the
    # remaining eligible rows while still avoiding duplicate developments.
    if len(selected) < policy.min_items:
        for item in sorted(remaining, key=lambda row: (-float(row.get("selection_score") or 0), str(row.get("property_listing_id") or ""))):
            if len(selected) >= policy.max_items:
                break
            if str(item.get("development_key") or "") in development_keys:
                continue
            chosen = dict(item)
            chosen["score_breakdown"] = dict(chosen.get("score_breakdown") or {})
            chosen["score_breakdown"]["portfolio_diversity"] = 0.0
            chosen["selection_rank"] = len(selected) + 1
            selected.append(chosen)
            development_keys.add(str(chosen.get("development_key") or ""))

    selected.sort(key=lambda item: (-float(item.get("selection_score") or 0), str(item.get("property_listing_id") or "")))
    for rank, item in enumerate(selected, start=1):
        item["selection_rank"] = rank
        item["featured"] = rank == 1
    change_set = classify_changes(selected, previous_shortlist)
    return {
        "selector_version": SELECTOR_VERSION,
        "policy": {
            "min_items": policy.min_items,
            "max_items": policy.max_items,
            "max_age_days": policy.max_age_days,
            "max_per_neighborhood": policy.max_per_neighborhood,
        },
        "eligible_count": len(eligible),
        "rejected_count": len(rejected),
        "eligible": eligible,
        "rejected": rejected,
        "shortlist": change_set["shortlist"],
        "shortlist_state": "complete" if len(selected) >= policy.min_items else "reduced",
        "change_set": {key: value for key, value in change_set.items() if key != "shortlist"},
    }
