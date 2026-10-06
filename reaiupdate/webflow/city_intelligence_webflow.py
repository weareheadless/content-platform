"""Plan-only Webflow boundary for City Intelligence snapshots.

This module deliberately does not import the existing live Webflow clients and
does not make HTTP requests.  It converts a validated package into an
explicit, field-level synchronization plan for the five new collections.

The plan is intentionally not executable until real Webflow collection IDs
and field slugs have been resolved from the live schema.  It never includes
legacy Cities ``html-content`` or Property Listings/Prices fields.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .city_intelligence_fragments import render_semantic_claim_list
from .city_intelligence_package import (
    SCHEMA_VERSION,
    CityPackageValidationError,
    validate_city_intelligence_package,
)


SYNC_SCHEMA_VERSION = "city-intelligence-sync.v3"
NEW_COLLECTIONS = (
    "snapshots",
    "unit_economics",
    "neighborhood_signals",
    "opportunities",
    "evidence",
)
LEGACY_COLLECTIONS = frozenset(
    {"cities", "property_listings", "prices", "listing_documentation"}
)
LEGACY_FIELD_SLUGS = frozenset(
    {
        "html-content",
        "html_content",
    }
)
REFERENCE_LOGICAL_FIELDS = {
    "city_key": "cities",
    "snapshot_id": "snapshots",
    "property_listing_id": "property_listings",
    "neighborhood_slug": "neighborhood_signals",
}
REQUIRED_LOGICAL_FIELDS = {
    "snapshots": frozenset(
        {
            "external_key",
            "name",
            "slug",
            "city_key",
            "snapshot_id",
            "snapshot_timestamp",
            "freshness_state",
            "current",
        }
    ),
    "unit_economics": frozenset(
        {
            "external_key",
            "name",
            "slug",
            "snapshot_id",
            "city_key",
            "unit_type",
            "current",
        }
    ),
    "neighborhood_signals": frozenset(
        {"external_key", "name", "slug", "snapshot_id", "city_key", "current"}
    ),
    "opportunities": frozenset(
        {
            "external_key",
            "name",
            "slug",
            "snapshot_id",
            "city_key",
            "property_listing_id",
            "opportunity_category",
            "rank",
            "current",
        }
    ),
    "evidence": frozenset(
        {"external_key", "name", "slug", "snapshot_id", "title", "current"}
    ),
}


@dataclass(frozen=True)
class CityIntelligenceCollections:
    """Resolved IDs for newly created collections only."""

    snapshots: str | None = None
    unit_economics: str | None = None
    neighborhood_signals: str | None = None
    opportunities: str | None = None
    evidence: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {name: getattr(self, name) for name in NEW_COLLECTIONS}


@dataclass(frozen=True)
class CityIntelligenceSchema:
    """Resolved live field slugs for the new collections.

    The implementation must populate this object from Webflow schema reads;
    the defaults are logical names used only to describe a missing schema.
    """

    fields: Mapping[str, Mapping[str, str]]

    def missing(self) -> list[str]:
        missing: list[str] = []
        for collection in NEW_COLLECTIONS:
            field_map = self.fields.get(collection) or {}
            if not field_map:
                missing.append(collection)
                continue
            missing.extend(
                f"{collection}.{logical_name}"
                for logical_name in sorted(REQUIRED_LOGICAL_FIELDS[collection])
                if not field_map.get(logical_name)
            )
        return missing


# Resolved from the live Webflow CMS on 2026-09-09.  Keeping these identifiers
# here makes the dry-run CLI useful against the actual additive schema while
# still leaving the writer disabled.  The legacy collections are intentionally
# absent from this map.
LIVE_COLLECTIONS = CityIntelligenceCollections(
    snapshots="6aa0a82fa8e0b25e9c9c72d0",
    unit_economics="6aa0a8fcad0397a0d4d08d37",
    neighborhood_signals="6aa0a8fead0397a0d4d08e74",
    opportunities="6aa0a8ff8d655adbebd14046",
    evidence="6aa0a900ad0397a0d4d0908e",
)


LIVE_SCHEMA = CityIntelligenceSchema(
    fields={
        "snapshots": {
            "external_key": "external-key",
            "name": "name",
            "slug": "slug",
            "city_key": "city",
            "snapshot_id": "snapshot-id",
            "snapshot_timestamp": "snapshot-timestamp",
            "source_cutoff_timestamp": "source-cutoff",
            "freshness_state": "freshness-state",
            "market_state": "market-state",
            "confidence_score": "confidence-score",
            "market_thesis_html": "market-summary",
            "investment_position_html": "investment-position",
            "deep_market_context_html": "deep-market-context",
            "regulatory_outlook_html": "regulatory-outlook",
            "methodology_html": "methodology",
            "source_health": "source-health",
            "known_gap_summary": "known-gap-summary",
            "schema_version": "schema-version",
            "source_payload_checksum": "source-payload-checksum",
            "generated_content_checksum": "generated-content-checksum",
            "median_price_sqm": "median-price-per-sqm",
            "total_tracked_units": "total-units",
            "active_developments": "active-developments",
            "observed_developments": "observed-developments",
            "observed_market_value_usd": "observed-market-value",
            "sold_volume_observed_usd": "sold-volume-observed",
            "average_listing_price_usd": "average-listing-price",
            "price_sqm_currency": "price-sqm-currency",
            "price_range_summary": "price-range-summary",
            "availability_state": "availability-state",
            "sold_out_developments": "sold-out-developments",
            "limited_developments": "limited-developments",
            "weekly_price_sqm": "weekly-price-sqm",
            "weekly_previous_price_sqm": "weekly-previous-price-sqm",
            "weekly_change_percent": "weekly-change-percent",
            "weekly_change_label": "weekly-change-label",
            "weekly_change_week": "weekly-change-week",
            "weekly_as_of": "weekly-as-of",
            "tailwinds": "tailwinds",
            "headwinds": "headwinds",
            "current": "is-current",
        },
        "unit_economics": {
            "external_key": "external-key",
            "name": "name",
            "slug": "slug",
            "snapshot_id": "snapshot",
            "city_key": "city",
            "unit_type": "unit-type",
            "unit_type_label": "unit-type-label",
            "price_per_sqm": "median-price-per-sqm",
            "average_size_m2": "average-unit-size-sqm",
            "observation_count": "observation-count",
            "confidence_score": "confidence-score",
            "coverage_state": "coverage-state",
            "sort_order": "display-order",
            "source_cutoff_timestamp": "source-cutoff",
            "current": "is-current",
        },
        "neighborhood_signals": {
            "external_key": "external-key",
            "name": "name",
            "slug": "slug",
            "snapshot_id": "snapshot",
            "city_key": "city",
            "signal": "signal-type",
            "signal_label": "signal-label",
            "median_price_sqm": "median-price-per-sqm",
            "observation_count": "observation-count",
            "coverage_state": "coverage-state",
            "interpretation_html": "interpretation",
            "latitude": "latitude",
            "longitude": "longitude",
            "display_priority": "display-order",
            "price_sqm_currency": "price-sqm-currency",
            "price_range_summary": "price-range-summary",
            "availability_state": "availability-state",
            "sold_out_developments": "sold-out-developments",
            "limited_developments": "limited-developments",
            "weekly_price_sqm": "weekly-price-sqm",
            "weekly_previous_price_sqm": "weekly-previous-price-sqm",
            "weekly_change_percent": "weekly-change-percent",
            "weekly_change_label": "weekly-change-label",
            "weekly_change_week": "weekly-change-week",
            "weekly_as_of": "weekly-as-of",
            "current": "is-current",
        },
        "opportunities": {
            "external_key": "external-key",
            "name": "name",
            "slug": "slug",
            "snapshot_id": "snapshot",
            "city_key": "city",
            "property_listing_id": "property-listing",
            "neighborhood_slug": "neighborhood",
            "opportunity_category": "category",
            "opportunity_label": "opportunity-label",
            "rank": "rank",
            "featured": "is-featured",
            "why_it_qualifies": "why-it-qualifies",
            "selection_evidence_html": "selection-evidence",
            "confidence_score": "confidence-score",
            "property_data_as_of": "property-data-as-of",
            "selection_timestamp": "selection-timestamp",
            "display_order": "display-order",
            "price_usd_min": "price-usd-min",
            "price_usd_max": "price-usd-max",
            "price_per_sqm": "price-per-sqm",
            "bedrooms": "bedrooms",
            "size_m2_min": "size-m2-min",
            "size_m2_max": "size-m2-max",
            "analyst_rating": "analyst-rating",
            "data_freshness": "data-freshness",
            "current": "is-current",
        },
        "evidence": {
            "external_key": "external-key",
            "name": "name",
            "slug": "slug",
            "snapshot_id": "snapshot",
            "title": "name",
            "source_type": "source-type",
            "source_type_label": "source-type-label",
            "publisher": "publisher",
            "public_url": "source-url",
            "internal_id": "source-id",
            "observed_at": "observation-date",
            "last_verified": "last-verified",
            "relevance_note": "relevance-note",
            "confidence": "confidence",
            "display_order": "display-order",
            "current": "is-current",
        },
    }
)

CITIES_COLLECTION_ID = "686dd0050aa32faae1548387"
CITIES_CURRENT_SNAPSHOT_FIELD_ID = "3cca249d815b95f292c9251484548215"
CITIES_PROJECTION_FIELDS = {
    "market_state": "ci-market-state",
    "freshness_state": "ci-freshness-state",
    "snapshot_timestamp": "ci-snapshot-timestamp",
    "source_cutoff_timestamp": "ci-source-cutoff",
    "confidence_score": "ci-confidence-score",
    "median_price_sqm": "ci-median-price-per-sqm",
    "active_developments": "ci-active-developments",
    "market_thesis_html": "ci-market-summary",
    "investment_position_html": "ci-investment-position",
    "deep_market_context_html": "ci-deep-market-context",
    "regulatory_outlook_html": "ci-regulatory-outlook",
    "methodology_html": "ci-methodology",
    "tailwinds": "ci-tailwinds",
    "headwinds": "ci-headwinds",
    "source_health": "ci-source-health",
}


def _slug(value: Any) -> str:
    text = str(value or "").strip().lower()
    out = []
    previous_dash = False
    for char in text:
        if char.isalnum():
            out.append(char)
            previous_dash = False
        elif not previous_dash:
            out.append("-")
            previous_dash = True
    return "".join(out).strip("-") or "unknown"


def _value(source: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in source and source[key] is not None:
            return source[key]
    return None


def _normalized_option(logical_name: str, value: Any) -> Any:
    """Map package labels to the finite option values in the live CMS schema."""
    if value is None:
        return None
    text = str(value).strip()
    lowered = text.lower()

    if logical_name == "freshness_state":
        return {
            "current": "Current",
            "recent": "Recent",
            "aging": "Aging",
            "stale": "Stale",
            "partial": "Partial",
            "unverified": "Unverified",
        }.get(lowered, "Unverified")
    if logical_name == "unit_type":
        return {
            "studio": "Studio",
            "1 bed": "1 Bedroom",
            "1 bedroom": "1 Bedroom",
            "2 bed": "2 Bedroom",
            "2 bedroom": "2 Bedroom",
            "3 bed": "3 Bedroom",
            "3 bedroom": "3 Bedroom",
            "4+ bed": "4+ Bedroom",
            "4+ bedroom": "4+ Bedroom",
            "mixed": "Mixed",
        }.get(lowered, "Mixed")
    if logical_name == "opportunity_category":
        return {
            "value opportunity": "Value",
            "prime collection": "Scarcity",
            "emerging market": "Development",
            "high liquidity": "Liquidity",
        }.get(lowered, "Value")
    if logical_name == "signal":
        if "value" in lowered:
            return "Value"
        if "supply" in lowered:
            return "Supply"
        if "liquid" in lowered:
            return "Liquidity"
        if "infrastructure" in lowered:
            return "Infrastructure"
        if "tourism" in lowered:
            return "Tourism"
        if "regulat" in lowered:
            return "Regulatory"
        return "Momentum"
    if logical_name == "coverage_state":
        return {
            "observed": "Observed",
            "partial": "Partial",
            "unverified": "No Data",
            "no data": "No Data",
        }.get(lowered, "No Data")
    if logical_name == "source_type":
        for allowed in (
            "Market Data",
            "Regulatory",
            "Infrastructure",
            "News",
            "Listing",
            "Research",
        ):
            if lowered == allowed.lower():
                return allowed
        return "Other"
    if logical_name == "confidence":
        if lowered in {"high", "medium", "low", "unverified"}:
            return lowered.title()
        return "Unverified"
    return value


def _rich_list(value: Any) -> str | None:
    return render_semantic_claim_list(value)


def _webflow_value(logical_name: str, value: Any) -> Any:
    """Convert package values to the scalar/HTML values accepted by CMS fields."""
    if logical_name in {"tailwinds", "headwinds"}:
        if isinstance(value, str):
            return value or None
        return _rich_list(value)

    if isinstance(value, Mapping):
        if "display_percent" in value:
            value = value["display_percent"]
        elif "value" in value:
            value = value["value"]

    return _normalized_option(logical_name, value)


def _mapped_fields(
    collection: str,
    logical_values: Mapping[str, Any],
    schema: CityIntelligenceSchema,
) -> dict[str, Any]:
    field_map = schema.fields.get(collection) or {}
    result: dict[str, Any] = {}
    for logical_name, value in logical_values.items():
        if logical_name in REFERENCE_LOGICAL_FIELDS:
            continue
        if value is None:
            continue
        actual_name = field_map.get(logical_name)
        if actual_name:
            mapped_value = _webflow_value(logical_name, value)
            if mapped_value is None or mapped_value == "":
                continue
            result[actual_name] = mapped_value
    return result


def _reference_fields(
    collection: str,
    logical_values: Mapping[str, Any],
    schema: CityIntelligenceSchema,
) -> list[dict[str, Any]]:
    """Describe references without pretending stable keys are Webflow IDs."""
    field_map = schema.fields.get(collection) or {}
    references: list[dict[str, Any]] = []
    for logical_name, target_collection in REFERENCE_LOGICAL_FIELDS.items():
        if collection == "snapshots" and logical_name == "snapshot_id":
            # The snapshot row owns its immutable scalar id.  Child rows use
            # the same logical name as a reference back to that row.
            continue
        target_key = logical_values.get(logical_name)
        if target_key is None:
            continue
        references.append(
            {
                "logical_field": logical_name,
                "field_name": field_map.get(logical_name),
                "target_collection": target_collection,
                "target_key": target_key,
                "resolved": bool(field_map.get(logical_name)),
            }
        )
    return references


def _snapshot_fields(package: Mapping[str, Any]) -> dict[str, Any]:
    availability = package.get("availability") or {}
    city_update = package.get("city_weekly_update") or {}
    median_metric = (package.get("metrics") or {}).get("median_price_sqm") or {}
    fields = {
        "name": f"{package['city']['name']} — {package['snapshot_id']}",
        "slug": f"{_slug(package['city']['slug'])}-{_slug(package['snapshot_id'])}",
        "city_key": package["city"]["slug"],
        "snapshot_id": package["snapshot_id"],
        "snapshot_timestamp": package.get("as_of"),
        "source_cutoff_timestamp": package.get("source_cutoff"),
        "freshness_state": (package.get("freshness") or {}).get("state"),
        "market_state": package.get("market_state"),
        "market_thesis_html": (package.get("fragments") or {}).get("market_thesis_html"),
        "investment_position_html": (package.get("fragments") or {}).get("investment_position_html"),
        "deep_market_context_html": (package.get("fragments") or {}).get("deep_market_context_html"),
        "regulatory_outlook_html": (package.get("fragments") or {}).get("regulatory_outlook_html"),
        "methodology_html": (package.get("fragments") or {}).get("methodology_html"),
        "source_health": _value(package.get("metadata") or {}, "source_health"),
        "known_gap_summary": _value(package.get("metadata") or {}, "known_gap_summary"),
        "schema_version": package.get("schema_version"),
        "source_payload_checksum": _value(
            package.get("metadata") or {}, "source_payload_checksum"
        ),
        "generated_content_checksum": _value(
            package.get("metadata") or {}, "generated_content_checksum"
        ),
        "price_sqm_currency": median_metric.get("currency"),
        "price_range_summary": package.get("price_range_summary"),
        "availability_state": availability.get("state"),
        "sold_out_developments": availability.get("sold_out_developments"),
        "limited_developments": availability.get("limited_developments"),
        "weekly_price_sqm": city_update.get("current_price_sqm"),
        "weekly_previous_price_sqm": city_update.get("previous_price_sqm"),
        "weekly_change_percent": city_update.get("change_percent"),
        "weekly_change_label": city_update.get("change_label"),
        "weekly_change_week": city_update.get("week"),
        "weekly_as_of": city_update.get("as_of"),
        "current": False,
    }
    for metric_name, metric in (package.get("metrics") or {}).items():
        if isinstance(metric, Mapping) and metric.get("value") is not None:
            fields[metric_name] = metric["value"]
    forces = package.get("forces") or {}
    if isinstance(forces, Mapping):
        force_fragments = package.get("force_fragments") or {}
        fields["tailwinds"] = force_fragments.get("tailwinds") or list(
            forces.get("tailwinds") or []
        )
        fields["headwinds"] = force_fragments.get("headwinds") or list(
            forces.get("headwinds") or []
        )
    return fields


def _cities_projection_fields(package: Mapping[str, Any]) -> dict[str, Any]:
    """Build the explicitly approved presentation projection on Cities."""
    logical_fields: dict[str, Any] = {
        "market_state": package.get("market_state"),
        "freshness_state": (package.get("freshness") or {}).get("state"),
        "snapshot_timestamp": package.get("as_of"),
        "source_cutoff_timestamp": package.get("source_cutoff"),
        "market_thesis_html": (package.get("fragments") or {}).get("market_thesis_html"),
        "investment_position_html": (package.get("fragments") or {}).get("investment_position_html"),
        "deep_market_context_html": (package.get("fragments") or {}).get("deep_market_context_html"),
        "regulatory_outlook_html": (package.get("fragments") or {}).get("regulatory_outlook_html"),
        "methodology_html": (package.get("fragments") or {}).get("methodology_html"),
        "source_health": _value(package.get("metadata") or {}, "source_health"),
    }
    for metric_name, metric in (package.get("metrics") or {}).items():
        if isinstance(metric, Mapping) and metric.get("value") is not None:
            logical_fields[metric_name] = metric["value"]
    forces = package.get("forces") or {}
    if isinstance(forces, Mapping):
        force_fragments = package.get("force_fragments") or {}
        logical_fields["tailwinds"] = force_fragments.get("tailwinds") or list(
            forces.get("tailwinds") or []
        )
        logical_fields["headwinds"] = force_fragments.get("headwinds") or list(
            forces.get("headwinds") or []
        )

    result: dict[str, Any] = {}
    for logical_name, value in logical_fields.items():
        if value is None:
            continue
        actual_name = CITIES_PROJECTION_FIELDS.get(logical_name)
        if not actual_name:
            continue
        mapped_value = _webflow_value(logical_name, value)
        if mapped_value is not None and mapped_value != "":
            result[actual_name] = mapped_value
    return result


def _child_base(package: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "snapshot_id": package["snapshot_id"],
        "city_key": package["city"]["slug"],
        "current": False,
    }


def _child_actions(package: Mapping[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for index, row in enumerate(package.get("unit_economics") or []):
        unit_label = row.get("unit_type")
        actions.append(
            {
                "collection": "unit_economics",
                "external_key": f"{package['snapshot_id']}:unit:{_slug(row.get('unit_type'))}",
                "ordinal": index,
                "logical_fields": {
                    **_child_base(package),
                    "name": unit_label,
                    "slug": f"unit-{_slug(unit_label)}",
                    "unit_type_label": unit_label,
                    **dict(row),
                },
            }
        )
    for index, row in enumerate(package.get("neighborhoods") or []):
        weekly = row.get("weekly_update") if isinstance(row, Mapping) else None
        weekly = weekly if isinstance(weekly, Mapping) else {}
        neighborhood_fields = dict(row)
        neighborhood_fields.pop("weekly_update", None)
        neighborhood_fields.update(
            {
                "weekly_price_sqm": weekly.get("current_price_sqm"),
                "weekly_previous_price_sqm": weekly.get("previous_price_sqm"),
                "weekly_change_percent": weekly.get("change_percent"),
                "weekly_change_label": weekly.get("change_label"),
                "weekly_change_week": weekly.get("week"),
                "weekly_as_of": weekly.get("as_of"),
            }
        )
        actions.append(
            {
                "collection": "neighborhood_signals",
                "external_key": f"{package['snapshot_id']}:neighborhood:{_slug(row.get('slug') or row.get('name'))}",
                "ordinal": index,
                "logical_fields": {
                    **_child_base(package),
                    "signal_label": row.get("signal"),
                    **neighborhood_fields,
                    "slug": f"{_slug(row.get('slug') or row.get('name'))}-{_slug(package['snapshot_id'])}",
                },
            }
        )
    for index, row in enumerate(package.get("opportunities") or []):
        actions.append(
            {
                "collection": "opportunities",
                "external_key": f"{package['snapshot_id']}:opportunity:{_slug(row.get('property_slug') or row.get('property_listing_id') or row.get('development_name'))}",
                "ordinal": index,
                "logical_fields": {
                    **_child_base(package),
                    "name": row.get("development_name") or row.get("property_slug") or row.get("property_listing_id"),
                    "slug": row.get("property_slug") or f"opportunity-{_slug(row.get('property_listing_id'))}",
                    "opportunity_label": row.get("opportunity_category"),
                    "selection_score": row.get("selection_score"),
                    "featured": row.get("featured"),
                    "display_order": row.get("rank", index + 1),
                    **dict(row),
                },
            }
        )
    for index, row in enumerate(package.get("evidence") or []):
        source_key = row.get("internal_id") or row.get("public_url") or row.get("title")
        actions.append(
            {
                "collection": "evidence",
                "external_key": f"{package['snapshot_id']}:evidence:{_slug(source_key)}",
                "ordinal": index,
                "logical_fields": {
                    **_child_base(package),
                    "name": row.get("title"),
                    "slug": f"evidence-{_slug(source_key)}",
                    "title": row.get("title"),
                    "source_type_label": row.get("source_type"),
                    **dict(row),
                },
            }
        )
    return actions


def _field_diff(before: Mapping[str, Any] | None, after: Mapping[str, Any]) -> dict[str, Any]:
    before = before or {}
    added = {key: value for key, value in after.items() if key not in before}
    changed = {
        key: {"before": before[key], "after": value}
        for key, value in after.items()
        if key in before and before[key] != value
    }
    return {
        "changed": bool(added or changed),
        "added": added,
        "changed_fields": changed,
    }


def _existing_by_key(existing_items: Any) -> dict[tuple[str, str], Mapping[str, Any]]:
    if not isinstance(existing_items, Mapping):
        return {}
    result: dict[tuple[str, str], Mapping[str, Any]] = {}
    for collection, items in existing_items.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            key = item.get("external_key") or item.get("fieldData", {}).get("external_key")
            if key:
                result[(str(collection), str(key))] = item
    return result


def _guard_plan(plan: Mapping[str, Any]) -> None:
    touched_collections = set(plan.get("collections", {}))
    if touched_collections & LEGACY_COLLECTIONS:
        raise CityPackageValidationError(
            [
                {
                    "code": "legacy_collection_write",
                    "message": "city intelligence plan touches a legacy collection",
                }
            ]
        )
    for action in plan.get("actions", []):
        if action.get("collection") not in NEW_COLLECTIONS:
            raise CityPackageValidationError(
                [
                    {
                        "code": "unknown_collection_write",
                        "message": "plan contains a collection outside the new city collections",
                    }
                ]
            )
        field_data = action.get("field_data") or {}
        forbidden = set(field_data) & LEGACY_FIELD_SLUGS
        if forbidden:
            raise CityPackageValidationError(
                [
                    {
                        "code": "legacy_field_write",
                        "message": f"plan contains legacy fields: {sorted(forbidden)}",
                    }
                ]
            )
    projection = plan.get("cities_projection") or {}
    projection_fields = projection.get("field_data") or {}
    forbidden_projection = set(projection_fields) & LEGACY_FIELD_SLUGS
    if forbidden_projection:
        raise CityPackageValidationError(
            [
                {
                    "code": "legacy_projection_write",
                    "message": f"Cities projection contains legacy fields: {sorted(forbidden_projection)}",
                }
            ]
        )


def build_sync_plan(
    package: Mapping[str, Any],
    *,
    collections: CityIntelligenceCollections | Mapping[str, str | None] | None = None,
    schema: CityIntelligenceSchema | None = None,
    existing_items: Mapping[str, list[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Create an isolated, non-publishing field-level Webflow sync plan.

    ``existing_items`` is optional and is only used to calculate a diff.  The
    function does not fetch it and does not perform any network operation.
    A future executor can consume this plan after live schema resolution and
    explicit approval; this first implementation intentionally has no writer.
    """
    package_issues = validate_city_intelligence_package(package)
    if package_issues:
        raise CityPackageValidationError(package_issues)
    if package.get("schema_version") != SCHEMA_VERSION:
        raise CityPackageValidationError(
            [{"code": "schema_version", "message": "unsupported package schema"}]
        )

    if collections is None:
        collection_ids = CityIntelligenceCollections().as_dict()
    elif isinstance(collections, CityIntelligenceCollections):
        collection_ids = collections.as_dict()
    else:
        collection_ids = {
            name: collections.get(name) for name in NEW_COLLECTIONS
        }
    resolved_schema = schema or CityIntelligenceSchema(fields={})
    existing = _existing_by_key(existing_items)
    actions: list[dict[str, Any]] = []

    logical_actions = [
        {
            "collection": "snapshots",
            "external_key": f"{package['city']['slug']}:snapshot:{package['snapshot_id']}",
            "ordinal": 0,
            "logical_fields": _snapshot_fields(package),
        },
        *_child_actions(package),
    ]
    for logical_action in logical_actions:
        collection = logical_action["collection"]
        external_key = logical_action["external_key"]
        logical_fields = dict(logical_action["logical_fields"])
        logical_fields["external_key"] = external_key
        field_data = _mapped_fields(collection, logical_fields, resolved_schema)
        references = _reference_fields(collection, logical_fields, resolved_schema)
        before = existing.get((collection, external_key))
        before_fields = before.get("fieldData", before) if before else None
        diff = _field_diff(before_fields, field_data)
        actions.append(
            {
                "operation": "update" if before else "create",
                "collection": collection,
                "collection_id": collection_ids.get(collection),
                "external_key": external_key,
                "ordinal": logical_action.get("ordinal", 0),
                "logical_fields": logical_fields,
                "field_data": field_data,
                "references": references,
                "diff": diff,
                "requires_resolved_schema": True,
            }
        )

    schema_ready = all(collection_ids.get(name) for name in NEW_COLLECTIONS) and not resolved_schema.missing()
    research_manifest = package.get("research") or {}
    research_ready = (
        isinstance(research_manifest, Mapping)
        and research_manifest.get("status") == "grounded"
        and int(research_manifest.get("source_count") or 0) > 0
        and int(research_manifest.get("grounding_source_count") or 0) > 0
    )
    promotion_blockers = []
    if not schema_ready:
        promotion_blockers.append("live Webflow collection schema is incomplete")
    if not research_ready:
        promotion_blockers.append("grounded Gemini city-market research is missing")
    plan: dict[str, Any] = {
        "schema_version": SYNC_SCHEMA_VERSION,
        "package_schema_version": package.get("schema_version"),
        "dry_run": True,
        "writes_enabled": False,
        "publish": False,
        "requires_user_confirmation": True,
        "schema_ready": schema_ready,
        "schema_missing": resolved_schema.missing(),
        "research_ready": research_ready,
        "promotion_ready": schema_ready and research_ready,
        "promotion_blockers": promotion_blockers,
        "collections": {name: collection_ids.get(name) for name in NEW_COLLECTIONS},
        "actions": actions,
        "cities_projection": {
            "collection_id": CITIES_COLLECTION_ID,
            "city_key": package["city"]["slug"],
            "field_data": _cities_projection_fields(package),
            "current_snapshot_reference": {
                "field_id": CITIES_CURRENT_SNAPSHOT_FIELD_ID,
                "target_collection": "snapshots",
                "target_key": package["snapshot_id"],
                "resolved": True,
            },
            "preserve_feature_gate": "city-page-enabled",
            "atomic_with_current_switch": True,
            "performed": False,
        },
        "current_snapshot_switch": {
            "city_key": package["city"]["slug"],
            "snapshot_id": package["snapshot_id"],
            "requires_approval": True,
            "performed": False,
        },
        "legacy_writes": [],
        "unexpected_existing_field_changes": [],
        "notes": [
            "This plan is non-executing and does not call Webflow.",
            "Resolve live collection IDs and field slugs before implementing an executor.",
            "The legacy Cities html-content field remains untouched during shadow deployment.",
            "Cities ci-* fields are a minimal presentation projection required when nested reference bindings are unavailable.",
        ],
    }
    _guard_plan(plan)
    return plan
