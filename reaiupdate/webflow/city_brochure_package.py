"""Build the versioned, one-City-item brochure package.

This boundary combines the existing structured city normalizer with the new
deterministic shortlist and controlled renderer.  It never calls Webflow and
never creates CMS records, which makes the package safe to use in dry runs and
unit tests.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import copy
import hashlib
import json
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

from .city_intelligence_package import (
    CityPackageValidationError,
    build_city_intelligence_package,
    validate_city_intelligence_package,
)
from .city_research_gemini import (
    DEFAULT_NEWS_DAYS,
    MAX_NEWS_DAYS,
    RESEARCH_PACKET_VERSION,
    normalize_city_research,
    revalidate_recent_news,
)
from .city_brochure_renderer import (
    BROCHURE_FRAGMENT_KEYS,
    render_brochure_fragments,
    validate_html_contract,
)
from .city_brochure_presentation import build_presentation_model
from .city_brochure_selector import (
    SELECTOR_VERSION,
    SelectionPolicy,
    select_shortlist,
)


SCHEMA_VERSION = "city-brochure.v1"
DEFAULT_VIEW_ALL_URL = "https://www.casamigo.net/properties"


@dataclass(frozen=True)
class BrochurePolicy:
    """Publication-relevant policy that is persisted with each package."""

    view_all_url: str = DEFAULT_VIEW_ALL_URL
    view_all_url_verified: bool = False
    view_all_url_scope: str = "city_filtered"
    selector: SelectionPolicy = SelectionPolicy()
    require_grounded_research: bool = True
    allow_reduced_shortlist: bool = False

    def __post_init__(self) -> None:
        parsed = urlparse(self.view_all_url)
        if parsed.scheme != "https" or parsed.netloc.lower().removeprefix("www.") != "casamigo.net":
            raise ValueError("view_all_url must be an https Casamigo URL")
        if self.view_all_url_scope not in {"city_filtered", "unfiltered"}:
            raise ValueError("view_all_url_scope must be city_filtered or unfiltered")


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _metric_value(package: Mapping[str, Any], name: str) -> float | None:
    metric = (package.get("metrics") or {}).get(name)
    if isinstance(metric, Mapping) and metric.get("value") is not None:
        try:
            return float(metric["value"])
        except (TypeError, ValueError):
            return None
    return None


def _research_packet(
    research_data: Mapping[str, Any] | None,
    city_name: str,
    *,
    reference_at: Any = None,
    news_days: int = DEFAULT_NEWS_DAYS,
) -> dict[str, Any]:
    raw = dict(research_data or {})
    window = min(MAX_NEWS_DAYS, max(1, int(news_days)))
    if raw.get("research_packet_version") == RESEARCH_PACKET_VERSION:
        return revalidate_recent_news(raw, reference_at=reference_at, news_days=window)
    return normalize_city_research(
        raw,
        city_name=city_name,
        generated_at=reference_at,
        news_days=window,
    )


def _validation_issue(code: str, message: str, *, severity: str = "error", **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "severity": severity, **extra}


def validate_brochure_package(
    package: Mapping[str, Any],
    *,
    policy: BrochurePolicy | None = None,
) -> list[dict[str, Any]]:
    """Return release-gate issues without performing any external reads."""
    policy = policy or BrochurePolicy()
    issues: list[dict[str, Any]] = []
    if package.get("schema_version") != SCHEMA_VERSION:
        issues.append(_validation_issue("schema_version", "unsupported brochure schema"))

    base_package = dict(package)
    # The existing validator is intentionally scoped to the v3 structured
    # package.  The brochure wraps that package with its own version marker.
    base_package["schema_version"] = "city-intelligence.v3"
    # The brochure keeps the complete research packet for rendering and audit,
    # while the v3 validator consumes its bounded provenance manifest.
    base_package["research"] = package.get("research_manifest") or package.get("research")
    issues.extend(validate_city_intelligence_package(base_package))
    research = package.get("research") or {}
    grounded = (
        isinstance(research, Mapping)
        and research.get("research_status") == "grounded"
        and int(research.get("source_count") or 0) > 0
        and int(research.get("grounding_source_count") or 0) > 0
    )
    if policy.require_grounded_research and not grounded:
        issues.append(_validation_issue("research_not_grounded", "grounded Google Search research is required before publication"))

    shortlist = package.get("shortlist") or []
    if not policy.allow_reduced_shortlist and len(shortlist) < policy.selector.min_items:
        issues.append(
            _validation_issue(
                "shortlist_minimum",
                f"only {len(shortlist)} eligible listings selected; at least {policy.selector.min_items} are required",
                selected=len(shortlist),
                required=policy.selector.min_items,
            )
        )
    if len(shortlist) > policy.selector.max_items:
        issues.append(_validation_issue("shortlist_maximum", "shortlist exceeds configured maximum"))
    ids: set[str] = set()
    for index, item in enumerate(shortlist):
        if not isinstance(item, Mapping):
            issues.append(_validation_issue("shortlist_shape", f"shortlist item {index} must be an object"))
            continue
        item_id = str(item.get("property_listing_id") or "").strip()
        if not item_id:
            issues.append(_validation_issue("shortlist_identity", f"shortlist item {index} has no stable identity"))
        if item_id in ids:
            issues.append(_validation_issue("shortlist_duplicate", f"shortlist contains duplicate listing {item_id}"))
        ids.add(item_id)
        url = str(item.get("public_url") or "")
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower().removeprefix("www.") != "casamigo.net":
            issues.append(_validation_issue("shortlist_url", f"shortlist listing {item_id} has an invalid canonical URL"))
        if not item.get("image_url") or not item.get("image_alt"):
            issues.append(_validation_issue("shortlist_image", f"shortlist listing {item_id} requires an image and alt text"))

    view_all_url = str(package.get("view_all_url") or "")
    parsed_view_all = urlparse(view_all_url)
    if parsed_view_all.scheme != "https" or parsed_view_all.netloc.lower().removeprefix("www.") != "casamigo.net":
        issues.append(_validation_issue("view_all_url", "view-all URL is not a canonical Casamigo URL"))
    view_all_scope = str(package.get("view_all_url_scope") or "city_filtered")
    if view_all_scope not in {"city_filtered", "unfiltered"}:
        issues.append(_validation_issue("view_all_scope", "view-all URL scope is invalid"))
    if not package.get("view_all_url_verified"):
        issues.append(
            _validation_issue(
                "view_all_filter_unverified",
                "the configured view-all discovery URL has not been explicitly verified",
            )
        )

    brochure_fragments = package.get("brochure_fragments") or {}
    if not isinstance(brochure_fragments, Mapping):
        issues.append(_validation_issue("brochure_fragments_shape", "brochure_fragments must be an object"))
    else:
        issues.extend(validate_html_contract(brochure_fragments))

    # A brochure must not silently replace legacy fields or non-CI identity.
    approved_fields = set(package.get("approved_field_slugs") or ())
    forbidden = {field for field in approved_fields if field in {"html-content", "html_content", "name", "slug"}}
    if forbidden:
        issues.append(_validation_issue("forbidden_field", f"approved field set contains protected fields: {sorted(forbidden)}"))
    return issues


def _normalize_related_collections(rows: Any, *, limit: int = 4) -> list[dict[str, Any]]:
    """Keep only city-matched guide records that can render as real links.

    The Collections collection is the only editorial surface with an explicit
    city reference. Records without a usable title or an https destination are
    dropped rather than guessed at.
    """
    result: list[dict[str, Any]] = []
    if not isinstance(rows, (list, tuple)):
        return result
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        title = row.get("title") if isinstance(row.get("title"), Mapping) else {}
        urls = row.get("url") if isinstance(row.get("url"), Mapping) else {}
        if not any(str(title.get(locale) or "").strip() for locale in ("en", "es")):
            continue
        if not any(str(urls.get(locale) or "").startswith("https://") for locale in ("en", "es")):
            continue
        entry: dict[str, Any] = {
            "id": str(row.get("id") or ""),
            "slug": str(row.get("slug") or ""),
            "title": {locale: str(title.get(locale) or "").strip() for locale in ("en", "es")},
            "url": {locale: str(urls.get(locale) or "").strip() for locale in ("en", "es")},
        }
        for key in ("summary", "image_alt"):
            value = row.get(key) if isinstance(row.get(key), Mapping) else {}
            entry[key] = {locale: str(value.get(locale) or "").strip() for locale in ("en", "es")}
        for key in ("region", "image_url", "published_at"):
            value = str(row.get(key) or "").strip()
            if value:
                entry[key] = value
        price = row.get("price_min")
        if price is not None:
            entry["price_min"] = price
        result.append(entry)
        if len(result) >= limit:
            break
    return result


def build_city_brochure_package(
    payload: Mapping[str, Any],
    research_data: Mapping[str, Any] | None,
    property_listings: Iterable[Mapping[str, Any]],
    *,
    city_name: str | None = None,
    previous_shortlist: Iterable[Mapping[str, Any]] | None = None,
    snapshot_id: str | None = None,
    as_of: Any = None,
    source_cutoff: Any = None,
    generated_at: Any = None,
    now: Any = None,
    policy: BrochurePolicy | None = None,
    metadata: Mapping[str, Any] | None = None,
    news_days: int = DEFAULT_NEWS_DAYS,
    related_collections: Any = None,
) -> dict[str, Any]:
    """Build a complete brochure package without external side effects."""
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    listings = list(property_listings)
    policy = policy or BrochurePolicy()
    resolved_city = str(city_name or payload.get("city_name") or payload.get("city") or "").strip()
    if not resolved_city:
        raise CityPackageValidationError([{"code": "city_missing", "message": "city_name is required"}])
    news_days = min(MAX_NEWS_DAYS, max(1, int(news_days)))
    research = _research_packet(
        research_data,
        resolved_city,
        reference_at=generated_at or now or datetime.now(timezone.utc),
        news_days=news_days,
    )

    # Reuse only the structured normalizer and existing grounded fragment
    # boundary.  Supplying an empty opportunity list prevents the legacy v3
    # selector from creating the old 12-item opportunity contract.
    facts_payload = copy.deepcopy(dict(payload))
    facts_payload["opportunities"] = []
    facts = build_city_intelligence_package(
        facts_payload,
        research,
        city_name=resolved_city,
        property_listings=[],
        snapshot_id=snapshot_id,
        as_of=as_of,
        source_cutoff=source_cutoff,
        generated_at=generated_at,
        now=now,
        metadata=metadata,
    )
    median_price = _metric_value(facts, "median_price_sqm")
    selection = select_shortlist(
        listings,
        city_name=resolved_city,
        previous_shortlist=previous_shortlist,
        policy=policy.selector,
        now=now or generated_at or facts.get("as_of"),
        city_price_per_sqm=median_price,
    )
    view_all_url = policy.view_all_url
    presentation = build_presentation_model(
        {
            **facts,
            "city": facts.get("city") or {"name": resolved_city},
            "research": research,
            "generated_at": generated_at or now or research.get("generated_at"),
        }
    )
    brochure_fragments = render_brochure_fragments(
        {
            **facts,
            "shortlist": selection["shortlist"],
            "research": research,
            "presentation": presentation,
            "generated_at": generated_at or now or research.get("generated_at"),
        },
        city_name=resolved_city,
        view_all_url=view_all_url,
    )

    related_reading = _normalize_related_collections(related_collections)
    content = {
        "schema_version": SCHEMA_VERSION,
        "selector_version": SELECTOR_VERSION,
        "snapshot_id": facts["snapshot_id"],
        "city": facts["city"],
        "as_of": facts.get("as_of"),
        "source_cutoff": facts.get("source_cutoff"),
        "freshness": facts.get("freshness"),
        "market_state": facts.get("market_state"),
        "metrics": facts.get("metrics"),
        "neighborhoods": facts.get("neighborhoods"),
        "shortlist": selection["shortlist"],
        "change_set": selection["change_set"],
        "brochure_fragments": brochure_fragments,
        "presentation": presentation,
        "related_collections": related_reading,
        "evidence": facts.get("evidence"),
        "view_all_url": view_all_url,
        "view_all_url_verified": policy.view_all_url_verified,
        "view_all_url_scope": policy.view_all_url_scope,
        "research": research,
        "research_manifest": facts.get("research"),
    }
    content_checksum = _hash(content)
    input_checksum = _hash({
        "payload": payload,
        "research": research,
        "property_listings": listings,
        "policy": {
            "selector": policy.selector.__dict__,
            "view_all_url": view_all_url,
            "view_all_url_verified": policy.view_all_url_verified,
            "view_all_url_scope": policy.view_all_url_scope,
        },
    })
    package = {
        **facts,
        "schema_version": SCHEMA_VERSION,
        "selector_version": SELECTOR_VERSION,
        "research": research,
        "shortlist": selection["shortlist"],
        "shortlist_state": selection["shortlist_state"],
        "selection": {
            key: value
            for key, value in selection.items()
            if key not in {"eligible"}
        },
        "change_set": selection["change_set"],
        "brochure_fragments": brochure_fragments,
        "presentation": presentation,
        "related_collections": related_reading,
        "research_manifest": facts.get("research"),
        "view_all_url": view_all_url,
        "view_all_url_verified": policy.view_all_url_verified,
        "view_all_url_scope": policy.view_all_url_scope,
        "approved_field_slugs": [],
        "metadata": {
            **(facts.get("metadata") or {}),
            "input_snapshot_checksum": input_checksum,
            "generated_content_checksum": content_checksum,
            "selector_version": SELECTOR_VERSION,
            "shortlist_ids": [item.get("property_listing_id") for item in selection["shortlist"]],
            "research_source_count": len(research.get("sources") or []),
        },
    }
    issues = validate_brochure_package(package, policy=policy)
    package["validation"] = {
        "state": "valid" if not issues else "blocked",
        "publication_ready": not issues,
        "issues": issues,
    }
    return package
