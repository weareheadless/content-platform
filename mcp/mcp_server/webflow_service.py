# -*- coding: utf-8 -*-
"""Webflow links, explicit Property Listings sync, and publication gates."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import requests

from . import catalog, config, currency, db, developer, normalize, price_sqm, publication_snapshot, validation, webflow
from .html_utils import escape_markdown_text, unescape_html_entities

log = logging.getLogger(__name__)

MCP_COLLECTION = "mcp_developments"
PROPERTY_COLLECTION = "property_listings"
PROPERTY_LISTING_PIPELINE_JOB = "property_listing_pipeline"
PROPERTY_LISTING_PIPELINE_TIMEOUT = int(
    os.getenv("MCP_PROPERTY_LISTING_PIPELINE_TIMEOUT", "1800")
)
PROPERTY_LISTING_PIPELINE_STAGES = (
    "create_listing_from_mcp.py",
    "sync_webflow_price_docs.py",
    "complete_listing_from_mcp.py",
)
DOCUMENTATION_FIELD_BY_TYPE = {
    "brochure": "brochure-url",
    "price_list": "price-list-url",
    "financing_plan": "financing-plan-url",
    "developer_profile": "developer-profile-url",
    "technical_specs": "technical-specs-url",
    "finishes_list": "finishes-list-url",
    "master_plan": "master-plan-url",
    "availability_map": "availability-map-url",
}
SOURCE_HEALTH_FIELDS = (
    "mcp-source-health", "mcp-data-state", "mcp-last-source-verified", "mcp-source-warning",
)
REVIEWED_LINK_STATES = {"verified", "sync_error"}

_PROPERTY_FIELD_FALLBACKS = {
    "name": "name",
    "slug": "slug",
    "region": "region",
    "developer": "developer",
    "delivery": "delivery",
    "delivery_status": "delivery-status-text",
    "delivery_sort_date": "delivery-sort-date",
    "default_price_min": "default-price-min",
    "default_price_max": "default-price-max",
    "price_per_sqm": "price-per-sqm-2",
    "size_m2_min": "size-m2-min-2",
    "size_m2_max": "size-m2-max-2",
    "bedrooms_min": "bedrooms-min",
    "bedrooms_max": "bedrooms-max",
    "amenities_search": "amenities-search-field",
    "latitude": "latitude",
    "longitude": "longitude",
    "introduction": "introduction",
    "investment_summary": "investment-summary-html",
    "financing_plans": "financing-plans",
    "financing_html": "financing-plans-html",
    "seo_title": "seo-title-2",
    "meta_description": "meta-description-2",
    "json_ld": "json-ld-data-9",
    "last_gdrive_update": "last-gdrive-update",
}
_PROPERTY_FIELD_ALIASES = {
    "name": ("name", "development_name"),
    "slug": ("slug",),
    "region": ("region",),
    "developer": ("developer", "developer_name"),
    "delivery": ("delivery", "delivery_date"),
    "delivery_status": ("delivery-status-text", "delivery_status_text"),
    "delivery_sort_date": ("delivery-sort-date", "delivery_sort_date"),
    "default_price_min": ("default-price-min", "default_price_min"),
    "default_price_max": ("default-price-max", "default_price_max"),
    "price_per_sqm": ("price-per-sqm-2", "price-per-sqm", "Price Per Sqm"),
    "size_m2_min": ("size-m2-min-2", "size_m2_min"),
    "size_m2_max": ("size-m2-max-2", "size_m2_max"),
    "bedrooms_min": ("bedrooms-min", "bedrooms_min"),
    "bedrooms_max": ("bedrooms-max", "bedrooms_max"),
    "amenities_search": ("amenities-search-field", "Amenities Search Text"),
    "latitude": ("latitude",),
    "longitude": ("longitude",),
    "introduction": ("introduction", "introduction_html"),
    "investment_summary": ("investment-summary-html", "investment_summary_html"),
    "financing_plans": ("financing-plans", "financing_plans"),
    "financing_html": ("financing-plans-html", "financing_plans_html"),
    "seo_title": ("seo-title-2", "seo_title"),
    "meta_description": ("meta-description-2", "meta_description"),
    "json_ld": ("json-ld-data-9", "json_ld_data"),
    "last_gdrive_update": ("last-gdrive-update", "last_gdrive_update"),
}
_PROPERTY_FIELD_ROLES = {
    "name": ("required", "Listing identity"),
    "slug": ("required", "Stable public URL identity"),
    "region": ("optional", "Development region"),
    "developer": ("optional", "Developer name"),
    "delivery": ("optional", "Promised delivery value"),
    "delivery_status": ("optional", "Normalized delivery status"),
    "delivery_sort_date": ("derived", "Normalized delivery date for sorting"),
    "default_price_min": ("derived", "Converted minimum price"),
    "default_price_max": ("derived", "Converted maximum price"),
    "price_per_sqm": ("derived", "Converted price per square meter"),
    "size_m2_min": ("optional", "Minimum unit surface"),
    "size_m2_max": ("optional", "Maximum unit surface"),
    "bedrooms_min": ("optional", "Minimum bedrooms"),
    "bedrooms_max": ("optional", "Maximum bedrooms"),
    "amenities_search": ("optional", "Searchable amenities"),
    "latitude": ("required", "Confirmed map latitude"),
    "longitude": ("required", "Confirmed map longitude"),
    "introduction": ("preserved-historical", "Local introduction; omit to preserve remote value"),
    "investment_summary": ("preserved-historical", "Local investment summary; omit to preserve remote value"),
    "financing_plans": ("optional", "Financing availability flag"),
    "financing_html": ("preserved-historical", "Local financing content; omit to preserve remote value"),
    "seo_title": ("derived", "Generated search title"),
    "meta_description": ("derived", "Generated search description"),
    "json_ld": ("derived", "Generated structured data"),
    "last_gdrive_update": ("derived", "Latest successful source observation"),
}
_property_fields_cache: dict[str, str] | None = None
_property_fields_cache_collection = ""
_property_fields_cache_ts = 0.0

# These are deliberately small, deterministic rules rather than fuzzy matching.
# They cover common marketing suffixes and location labels without silently
# choosing a listing when two cities share the same development name.
_PROPERTY_NAME_NOISE = frozenset({
    "the", "home", "homes", "residential", "residence", "residences",
    "development", "developments", "project", "projects", "condo",
    "condos", "condominium", "condominiums", "apartment", "apartments",
    "villa", "villas", "townhome", "townhomes", "pdc", "tulum",
    "country", "playa", "del", "carmen", "cancun", "morelos",
    "aventuras", "tankah", "bacalar", "cozumel", "soliman", "holbox",
    "mahahual", "isla", "mujeres", "chemuyil",
})
_PROPERTY_LOCATION_ALIASES = {
    "pdc": "playa del carmen",
    "playa del carmen": "playa del carmen",
    "tulum": "tulum",
    "tulum country": "tulum country",
    "cancun": "cancun",
    "puerto morelos": "puerto morelos",
    "puerto aventuras": "puerto aventuras",
    "tankah": "tankah",
    "bacalar": "bacalar",
    "cozumel": "cozumel",
    "soliman": "soliman",
    "holbox": "holbox",
    "mahahual": "mahahual",
    "isla mujeres": "isla mujeres",
    "chemuyil": "chemuyil",
}
_PROPERTY_LOCATION_LABELS = {
    "playa del carmen": "Playa del Carmen",
    "tulum": "Tulum",
    "tulum country": "Tulum Country",
    "cancun": "Cancun",
    "puerto morelos": "Puerto Morelos",
    "puerto aventuras": "Puerto Aventuras",
    "tankah": "Tankah",
    "bacalar": "Bacalar",
    "cozumel": "Cozumel",
    "soliman": "Soliman",
    "holbox": "Holbox",
    "mahahual": "Mahahual",
    "isla mujeres": "Isla Mujeres",
    "chemuyil": "Chemuyil",
}


def property_configured() -> bool:
    """True when the Property Listings collection can receive explicit writes."""
    return bool(config.WEBFLOW_ENABLED and config.WEBFLOW_API_KEY
                and config.WEBFLOW_PROPERTY_COLLECTION_ID)


def _normalized_field_name(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _property_field_map(force: bool = False) -> dict[str, str]:
    """Resolve logical Property Listing fields to the live Webflow slugs."""
    global _property_fields_cache, _property_fields_cache_collection, _property_fields_cache_ts
    collection_id = config.WEBFLOW_PROPERTY_COLLECTION_ID
    now = time.monotonic()
    if (not force and _property_fields_cache is not None
            and _property_fields_cache_collection == collection_id
            and now - _property_fields_cache_ts < 300):
        return _property_fields_cache

    resolved = dict(_PROPERTY_FIELD_FALLBACKS)
    try:
        response = _request_with_retry(
            requests.get,
            f"{webflow.API_BASE}/collections/{collection_id}",
            headers=webflow._headers(), timeout=30,
        )
        response.raise_for_status()
        available = {}
        for field in response.json().get("fields", []):
            slug = field.get("slug") or field.get("key")
            if not slug:
                continue
            available[_normalized_field_name(slug)] = slug
            available[_normalized_field_name(field.get("displayName") or field.get("name"))] = slug
        for logical, aliases in _PROPERTY_FIELD_ALIASES.items():
            for alias in aliases:
                actual = available.get(_normalized_field_name(alias))
                if actual:
                    resolved[logical] = actual
                    break
    except Exception as exc:
        log.warning("webflow: could not resolve Property Listings fields: %s", exc)

    _property_fields_cache = resolved
    _property_fields_cache_collection = collection_id
    _property_fields_cache_ts = now
    return resolved


def property_field_manifest(field_map: dict[str, str] | None = None) -> list[dict]:
    """Describe every Property Listing field and its empty-value behavior."""
    field_map = field_map or _property_field_map()
    manifest = []
    for logical, fallback in _PROPERTY_FIELD_FALLBACKS.items():
        kind, description = _PROPERTY_FIELD_ROLES.get(
            logical, ("optional", "Current Property Listing field"),
        )
        manifest.append({
            "logical_name": logical,
            "field_name": field_map.get(logical, fallback),
            "kind": kind,
            "description": description,
        })
    return manifest


def _request_with_retry(method, url, **kwargs):
    """Retry one Webflow request after a rate-limit response."""
    response = method(url, **kwargs)
    if response.status_code == 429:
        headers = getattr(response, "headers", {}) or {}
        try:
            delay = min(float(headers.get("Retry-After", 1)), 5.0)
        except (TypeError, ValueError):
            delay = 1.0
        time.sleep(max(delay, 0.1))
        response = method(url, **kwargs)
    return response


def _fetch_property_items() -> list[dict]:
    """Fetch all staged Property Listings items, including drafts."""
    return _fetch_collection_items(config.WEBFLOW_PROPERTY_COLLECTION_ID)


def _fetch_collection_items(collection_id: str) -> list[dict]:
    """Fetch all staged items for a configured Webflow collection."""
    items = []
    offset = 0
    while True:
        response = _request_with_retry(
            requests.get,
            f"{webflow.API_BASE}/collections/{collection_id}/items",
            headers=webflow._headers(),
            params={"limit": 100, "offset": offset}, timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        batch = data.get("items") or []
        items.extend(batch)
        offset += len(batch)
        total = (data.get("pagination") or {}).get("total") or 0
        if not batch or offset >= total:
            break
    return items


def _reference_id(value) -> str | None:
    """Normalize Webflow reference values returned as ids or small objects."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("id") or value.get("itemId") or value.get("_id")
    return None


def _has_value(value) -> bool:
    return value not in (None, "", [], {})


def _required_documentation_fields(
    dev_slug: str, mcp_payload: dict | None = None,
) -> set[str]:
    """Return Webflow documentation fields represented by current MCP sources."""
    required = set()
    documents = db.get_documents(dev_slug)
    documents = publication_snapshot.filter_documents(documents, mcp_payload, "documents")
    for document in documents:
        if document.get("relevance") == "mismatch":
            continue
        source = document.get("local_path") or document.get("public_url")
        if document.get("local_path") and not Path(source).exists():
            continue
        doc_type = catalog.effective_document_type(dev_slug, document)
        field = DOCUMENTATION_FIELD_BY_TYPE.get(doc_type)
        if field and source:
            required.add(field)

    # A pinned payload can carry the source manifest while the local row is
    # temporarily unavailable. It is still unsafe to report the pipeline as
    # complete without the corresponding Webflow file field.
    if isinstance(mcp_payload, dict) and "documents" in mcp_payload:
        for entry in publication_snapshot.document_entries(mcp_payload, "price_list"):
            if entry.get("url"):
                required.add(DOCUMENTATION_FIELD_BY_TYPE["price_list"])
        for doc_type, field in DOCUMENTATION_FIELD_BY_TYPE.items():
            if publication_snapshot.document_entries(mcp_payload, doc_type):
                required.add(field)

    # Keep the legacy price-list check for direct script runs whose test or
    # caller supplies a freshest source without a populated document row.
    if mcp_payload is None and not required \
            and catalog.freshest_document(dev_slug, "price_list"):
        required.add(DOCUMENTATION_FIELD_BY_TYPE["price_list"])
    return required


def _property_listing_reference_requirements(
    dev_slug: str, *, dev: dict | None = None,
    psqm_rows: list[dict] | None = None,
) -> list[tuple[str, str]]:
    """Return configured reference fields required by the full listing template."""
    dev = dev if dev is not None else (db.get_development(dev_slug) or {})
    psqm_rows = psqm_rows if psqm_rows is not None else db.get_price_sqm_for_dev(dev_slug)
    requirements = []
    if dev.get("location") and os.getenv("WEBFLOW_CITIES_COLLECTION_ID"):
        requirements.append(("city-2", "city"))
    if dev.get("property_type") and os.getenv("WEBFLOW_PROPERTY_TYPES_COLLECTION_ID"):
        requirements.append(("available-property-types", "property type"))
    if os.getenv("WEBFLOW_LISTING_TYPES_COLLECTION_ID"):
        requirements.append(("listing-type", "listing type"))

    if os.getenv("WEBFLOW_BEDROOMS_COLLECTION_ID"):
        # Penthouse and villa are unit/property types, not numeric bedroom
        # values. The Bedrooms collection only contains numeric references.
        bedroom_columns = (
            "studio", "price_1_bed", "price_2_bed", "price_3_bed",
            "price_4_bed",
        )
        if any(row.get(column) is not None
               for row in psqm_rows
               for column in bedroom_columns):
            requirements.append(("bedrooms", "bedrooms"))
    return requirements


def _verify_property_listing_pipeline_output(
    dev_slug: str, structured: dict, item: dict,
    *, mcp_payload: dict | None = None,
) -> dict:
    """Verify the cross-collection outputs before marking a full run successful."""
    field_data = item.get("fieldData") or {}
    errors: list[str] = []
    source_dev = dict(db.get_development(dev_slug) or {})
    if isinstance(mcp_payload, dict):
        source_dev.update({
            key: value for key, value in (mcp_payload.get("development") or {}).items()
            if value is not None
        })
    psqm_rows = publication_snapshot.price_sqm_rows(
        mcp_payload, db.get_price_sqm_for_dev(dev_slug),
    )

    for field_name, label in _property_listing_reference_requirements(
        dev_slug, dev=source_dev, psqm_rows=psqm_rows,
    ):
        if not _has_value(field_data.get(field_name)):
            errors.append(f"missing {label} reference ({field_name})")

    image_docs = [
        doc for doc in publication_snapshot.filter_documents(
            db.get_documents(dev_slug), mcp_payload, "gallery",
        )
        if (doc.get("mime_type") or "").startswith("image")
        and doc.get("local_path")
        and Path(doc["local_path"]).exists()
        and catalog.is_marketing_image(doc)
    ]
    if image_docs:
        image_fields = ["thumbnail-image"] + [f"square-image-{i}" for i in range(1, 6)]
        required_fields = image_fields[:1 + min(5, min(10, len(image_docs)))]
        required_fields.append("slider-images")
        if any(doc.get("caption_category") == "amenity" for doc in image_docs):
            required_fields.append("amenity-slider")
        missing_images = [field for field in required_fields
                         if not _has_value(field_data.get(field))]
        if missing_images:
            errors.append("missing image fields: " + ", ".join(missing_images))

    if structured.get("price_range"):
        price_id = _reference_id(field_data.get("prices"))
        prices_collection_id = os.getenv("WEBFLOW_PRICES_COLLECTION_ID")
        if not price_id:
            errors.append("missing Prices reference")
        elif not prices_collection_id:
            errors.append("missing WEBFLOW_PRICES_COLLECTION_ID")
        else:
            prices = _fetch_collection_items(prices_collection_id)
            price_item = next((candidate for candidate in prices
                               if candidate.get("id") == price_id
                               and not candidate.get("isArchived")), None)
            if not price_item:
                errors.append(f"Prices item {price_id} was not found")
            else:
                price_fields = price_item.get("fieldData") or {}
                if not (_has_value(price_fields.get("q-price-usd-min"))
                        and _has_value(price_fields.get("q-price-usd-max"))):
                    errors.append(f"Prices item {price_id} has no USD range")

    documentation_fields = _required_documentation_fields(dev_slug, mcp_payload)
    if documentation_fields:
        if "price-list-url" in documentation_fields \
                and not _has_value(field_data.get("price-list-url")):
            errors.append("missing price-list URL")
        doc_id = _reference_id(field_data.get("listing-documentation"))
        docs_collection_id = os.getenv("WEBFLOW_DOCS_COLLECTION_ID")
        if not doc_id:
            errors.append("missing Listing Documentation reference")
        elif not docs_collection_id:
            errors.append("missing WEBFLOW_DOCS_COLLECTION_ID")
        else:
            docs = _fetch_collection_items(docs_collection_id)
            doc_item = next((candidate for candidate in docs
                             if candidate.get("id") == doc_id
                              and not candidate.get("isArchived")), None)
            doc_fields = (doc_item or {}).get("fieldData", {})
            if not doc_item:
                errors.append(f"Documentation item {doc_id} was not found")
            else:
                missing_fields = [
                    field for field in sorted(documentation_fields)
                    if not isinstance(doc_fields.get(field), dict)
                    or not doc_fields[field].get("fileId")
                ]
                if missing_fields:
                    errors.append(
                        f"Documentation item {doc_id} is missing "
                        + ", ".join(missing_fields)
                    )

    if errors:
        raise RuntimeError("full listing pipeline output incomplete: " + "; ".join(errors))

    return {
        "image_count": len(image_docs),
        "prices_item_id": _reference_id(field_data.get("prices")),
        "documentation_item_id": _reference_id(field_data.get("listing-documentation")),
    }


def _as_text(value) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value if item not in (None, ""))
    return str(value or "")


def _rich_text(value: str | None) -> str:
    value = (value or "").strip()
    return f"<p>{escape_markdown_text(value)}</p>" if value else ""


def property_listing_fields(dev: dict, *, structured: dict | None = None,
                            psqm_rows: list[dict] | None = None,
                            field_map: dict[str, str] | None = None,
                            mcp_payload: dict | None = None) -> dict:
    """Build the deterministic MCP-owned fields for a Property Listing.

    This intentionally avoids LLM generation, asset uploads, and related
    collection creation so a bulk action remains predictable and repeatable.
    Rich marketing sections can still be enriched by the existing dedicated
    listing scripts.
    """
    field_map = field_map or _property_field_map()
    source_dev = dict(dev)
    payload_structured = None
    if isinstance(mcp_payload, dict):
        payload_development = mcp_payload.get("development") or {}
        if isinstance(payload_development, dict):
            source_dev.update({
                key: value for key, value in payload_development.items()
                if value is not None
            })
        payload_structured = mcp_payload.get("structured")
    if payload_structured is not None:
        structured = payload_structured
    elif structured is None:
        structured = catalog._build_structured(
            dev["slug"], db.get_documents(dev["slug"]),
        )
    structured = structured or {}
    psqm_rows = psqm_rows if psqm_rows is not None else db.get_price_sqm_for_dev(dev["slug"])
    fields = {}

    def add(logical: str, value) -> None:
        if value is None or value == "" or value == [] or value == {}:
            return
        fields[field_map[logical]] = value

    name = source_dev.get("name") or source_dev["slug"]
    add("name", name)
    add("slug", webflow.public_slug(source_dev))
    add("region", source_dev.get("zone"))
    add("developer", developer.explicit_developer_name(source_dev))

    price_range = structured.get("price_range") or source_dev.get("price_range")
    parsed = normalize.parse_price_range(price_range) if price_range else {}
    source_currency = (structured.get("currency") or parsed.get("currency") or "MXN").upper()
    price_min = price_max = None
    if parsed.get("min") is not None:
        price_min = currency.convert(parsed["min"], source_currency, "USD")
        price_max = currency.convert(parsed.get("max") or parsed["min"], source_currency, "USD")
    add("default_price_min", round(price_min) if price_min is not None else None)
    add("default_price_max", round(price_max or price_min) if price_min is not None else None)

    merged_psqm = price_sqm.merge_rows(psqm_rows)
    psqm_value = None
    psqm_currency = merged_psqm.get("currency")
    for column in ("general", "villa", "penthouse", "price_4_bed",
                   "price_3_bed", "price_2_bed", "price_1_bed", "studio"):
        if merged_psqm.get(column) is not None:
            psqm_value = merged_psqm[column]
            break
    if psqm_value is not None:
        psqm_usd = currency.convert(psqm_value, (psqm_currency or "MXN").upper(), "USD")
        add("price_per_sqm", round(psqm_usd, 2) if psqm_usd is not None else None)
    size_range = price_sqm.latest_size_range(psqm_rows)
    if size_range["min"] is None:
        size_range = {
            "min": price_sqm._coerce_size(structured.get("size_m2_min")),
            "max": price_sqm._coerce_size(structured.get("size_m2_max")),
        }
        if size_range["min"] is None and size_range["max"] is not None:
            size_range["min"] = size_range["max"]
        if size_range["max"] is None and size_range["min"] is not None:
            size_range["max"] = size_range["min"]
    add("size_m2_min", size_range["min"])
    add("size_m2_max", size_range["max"])
    bedrooms_min, bedrooms_max = structured.get("bedrooms_min"), structured.get("bedrooms_max")
    try:
        bedrooms_min = int(bedrooms_min) if bedrooms_min is not None else None
        bedrooms_max = int(bedrooms_max) if bedrooms_max is not None else None
    except (TypeError, ValueError):
        bedrooms_min = bedrooms_max = None
    if bedrooms_min is not None and bedrooms_max is None:
        bedrooms_max = bedrooms_min
    if bedrooms_max is not None and bedrooms_min is None:
        bedrooms_min = bedrooms_max
    if bedrooms_min is not None and bedrooms_max is not None \
            and 0 <= bedrooms_min <= bedrooms_max <= 20:
        add("bedrooms_min", bedrooms_min)
        add("bedrooms_max", bedrooms_max)

    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenity_text = amenities
    else:
        canonical = normalize.normalize_amenities(amenities)
        amenity_text = ", ".join(canonical or [str(item) for item in amenities])
    add("amenities_search", amenity_text)

    delivery = source_dev.get("delivery")
    add("delivery", delivery)
    delivery_iso, delivery_status = normalize.parse_delivery(delivery)
    status = source_dev.get("delivery_status") or delivery_status
    add("delivery_status", {
        "ready": "Ready",
        "under_construction": "Under Construction",
        "pre_sale": "Pre-Sale",
    }.get(status, status))
    if delivery_iso:
        add("delivery_sort_date", f"{delivery_iso}T00:00:00.000Z")

    if source_dev.get("gmaps_lat") is not None and source_dev.get("gmaps_lng") is not None:
        add("latitude", str(source_dev["gmaps_lat"]))
        add("longitude", str(source_dev["gmaps_lng"]))

    # The full Property Listing pipeline owns rich marketing content. These
    # fields are deliberately omitted so the operations publication cannot
    # replace enriched remote values with the deterministic MCP description.
    description = unescape_html_entities(
        structured.get("description") or source_dev.get("summary")
    )
    financing = structured.get("financing_plan")
    if financing:
        add("financing_plans", True)

    title = f"{name}: {source_dev.get('property_type') or 'Properties'} in {source_dev.get('location') or 'Riviera Maya'}"
    add("seo_title", title[:256])
    add("meta_description", (description or title)[:160])
    json_ld = {
        "@context": "https://schema.org",
        "@type": "ApartmentComplex",
        "name": name,
    }
    if description:
        json_ld["description"] = description
    if source_dev.get("location"):
        json_ld["address"] = {"@type": "PostalAddress", "addressLocality": source_dev["location"]}
    if price_min is not None:
        json_ld["offers"] = {
            "@type": "AggregateOffer", "priceCurrency": "USD",
            "lowPrice": str(round(price_min)),
            "highPrice": str(round(price_max or price_min)),
        }
    add("json_ld", json.dumps(json_ld, ensure_ascii=True))

    scan_state = db.get_drive_scan_state(dev["slug"]) or {}
    add("last_gdrive_update", scan_state.get("last_success_at"))
    if isinstance(mcp_payload, dict):
        if mcp_payload.get("size_m2_min") is not None:
            add("size_m2_min", mcp_payload.get("size_m2_min"))
        if mcp_payload.get("size_m2_max") is not None:
            add("size_m2_max", mcp_payload.get("size_m2_max"))
    return fields


def _fold_property_match_text(value) -> str:
    """Make a human-entered name comparable without changing its meaning."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(value or ""))
    folded = unicodedata.normalize("NFKD", text)
    folded = folded.encode("ascii", "ignore").decode("ascii")
    return " ".join(re.findall(r"[a-z0-9]+", folded.casefold()))


def _property_match_tokens(value) -> tuple[str, ...]:
    return tuple(
        token for token in _fold_property_match_text(value).split()
        if token not in _PROPERTY_NAME_NOISE
    )


def _property_location_key(value) -> str | None:
    """Resolve a city name or a public listing slug to a comparable key."""
    text = _fold_property_match_text(value)
    if not text:
        return None
    padded = f" {text} "
    for alias, canonical in sorted(
        _PROPERTY_LOCATION_ALIASES.items(),
        key=lambda entry: len(entry[0].split()),
        reverse=True,
    ):
        phrase = f" {_fold_property_match_text(alias)} "
        if phrase in padded:
            return canonical
    return None


def _development_property_location(dev: dict) -> str | None:
    for value in (dev.get("location"), dev.get("gmaps_formatted_address")):
        location = _property_location_key(value)
        if location:
            return location
    return None


def _property_item_location(item: dict) -> str | None:
    fields = item.get("fieldData") or {}
    for key in ("location", "city", "city-name", "location-name", "slug"):
        location = _property_location_key(fields.get(key))
        if location:
            return location
    return None


def _property_item_summary(item: dict, *, link_state: str | None = None) -> dict:
    fields = item.get("fieldData") or {}
    location = _property_item_location(item)
    result = {
        "item_id": item.get("id"),
        "name": fields.get("name") or fields.get("slug") or item.get("id"),
        "slug": fields.get("slug") or "",
        "location": _PROPERTY_LOCATION_LABELS.get(location, location or ""),
        "developer": fields.get("developer") or "",
    }
    if link_state:
        result["link_state"] = link_state
    return result


def _property_listing_owner_map(links: list[dict] | None = None) -> dict:
    links = links if links is not None else db.list_webflow_links(
        collection_kind=PROPERTY_COLLECTION, limit=100000,
    )
    owners = {}
    for owner_link in links:
        if owner_link.get("link_state") not in REVIEWED_LINK_STATES:
            continue
        owner_slug = owner_link.get("dev_slug")
        item_id = owner_link.get("item_id")
        if not owner_slug or not item_id:
            continue
        owner = db.get_development(owner_slug) or {}
        owners[item_id] = {
            "dev_slug": owner_slug,
            "dev_name": owner.get("name") or owner_slug,
        }
    return owners


def _property_name_score(dev: dict, item: dict) -> tuple[float, str] | None:
    dev_tokens = set(_property_match_tokens(dev.get("name") or dev.get("slug")))
    fields = item.get("fieldData") or {}
    item_tokens = set(_property_match_tokens(fields.get("name") or fields.get("slug")))
    if not dev_tokens or not item_tokens:
        return None

    shared = dev_tokens & item_tokens
    if not shared:
        return None
    if dev_tokens == item_tokens:
        return 0.90, "exact normalized name"
    if dev_tokens <= item_tokens or item_tokens <= dev_tokens:
        return 0.82, "normalized name contained"
    overlap = len(shared) / max(len(dev_tokens), len(item_tokens))
    if overlap < 0.5:
        return None
    return 0.70 + (0.10 * overlap), "shared normalized name tokens"


def property_listing_candidates(
    dev: dict, *, items: list[dict] | None = None, link: dict | None = None,
    links: list[dict] | None = None, owner_map: dict | None = None,
    limit: int = 10, include_excluded: bool = False,
) -> list[dict]:
    """Return ranked, human-reviewable Property Listing candidates.

    Matching is intentionally conservative: names are normalized with regex
    tokens, generic marketing/location suffixes are ignored, and known city
    mismatches are rejected before candidates are returned.
    """
    items = items if items is not None else _fetch_property_items()
    link = link if link is not None else db.get_webflow_link(
        dev["slug"], PROPERTY_COLLECTION,
    )
    current_id = None
    if link and link.get("link_state") in REVIEWED_LINK_STATES:
        current_id = link.get("item_id")
    dev_location = _development_property_location(dev)
    decisions = {
        row["item_id"]: row
        for row in db.list_webflow_property_match_decisions(
            dev_slug=dev["slug"],
            collection_id=config.WEBFLOW_PROPERTY_COLLECTION_ID,
            decision="distinct",
        )
    }

    owners = owner_map if owner_map is not None else _property_listing_owner_map(links)
    owners = {
        item_id: owner for item_id, owner in owners.items()
        if owner.get("dev_slug") != dev.get("slug")
    }

    candidates = []
    for item in items:
        if item.get("isArchived"):
            continue
        name_score = _property_name_score(dev, item)
        if not name_score:
            continue
        item_location = _property_item_location(item)
        if dev_location and item_location and dev_location != item_location:
            continue

        score, name_reason = name_score
        reasons = [
            f"{name_reason}: "
            f"{' '.join(_property_match_tokens(dev.get('name') or dev.get('slug')))}"
        ]
        if dev_location and item_location:
            score = min(score + 0.09, 0.99)
            reasons.append(
                f"same location: {_PROPERTY_LOCATION_LABELS.get(item_location, item_location)}"
            )
        else:
            reasons.append("location needs confirmation")

        summary = _property_item_summary(item)
        owner = owners.get(item.get("id"))
        decision = decisions.get(item.get("id"))
        summary.update({
            "score": round(score, 2),
            "confidence": (
                "high" if dev_location and item_location and score >= 0.95
                else "medium" if score >= 0.80 else "low"
            ),
            "match_method": (
                "normalized_name_and_location"
                if dev_location and item_location else "normalized_name"
            ),
            "match_reason": "; ".join(reasons),
            "is_current": item.get("id") == current_id,
            "linked_to_dev_slug": owner["dev_slug"] if owner else None,
            "linked_to_dev_name": owner["dev_name"] if owner else None,
            "is_excluded": bool(decision),
            "decision": decision.get("decision") if decision else None,
            "decision_reason": decision.get("reason") if decision else None,
            "decided_by": decision.get("decided_by") if decision else None,
        })
        if decision and not include_excluded:
            continue
        candidates.append(summary)

    candidates.sort(key=lambda candidate: (
        -candidate["score"], (candidate.get("name") or "").casefold(),
        candidate["item_id"] or "",
    ))
    return candidates[:max(1, min(int(limit), 50))]


def property_listing_match_data(
    dev_slug: str, *, property_items: list[dict] | None = None,
    property_links: list[dict] | None = None, owner_map: dict | None = None,
    limit: int = 10,
) -> dict:
    """Return safe UI data for reviewing and remapping Property Listings."""
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not property_configured():
        return {
            "status": "disabled", "dev_slug": dev_slug,
            "current": None, "candidates": [],
        }
    try:
        items = property_items if property_items is not None else _fetch_property_items()
        link = (
            next((row for row in property_links if row.get("dev_slug") == dev_slug), None)
            if property_links is not None
            else db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
        )
        current_item = next(
            (item for item in items if link and item.get("id") == link.get("item_id")),
            None,
        )
        current = (
            _property_item_summary(current_item, link_state=link.get("link_state"))
            if current_item and link else None
        )
        if link and not current:
            current = {
                "item_id": link.get("item_id"),
                "name": "Missing Property Listing",
                "slug": "",
                "location": "",
                "developer": "",
                "link_state": link.get("link_state"),
            }
        all_candidates = property_listing_candidates(
            dev, items=items, link=link, links=property_links,
            owner_map=owner_map, limit=50, include_excluded=True,
        )
        return {
            "status": "ok", "dev_slug": dev_slug,
            "current": current,
            "candidates": [
                row for row in all_candidates
                if not row["is_excluded"] and not row["is_current"]
            ][:max(1, min(int(limit), 50))],
            "excluded_candidates": [
                row for row in all_candidates if row["is_excluded"]
            ][:max(1, min(int(limit), 50))],
            "property_items": len(items),
        }
    except Exception as exc:
        log.warning("webflow: could not build Property Listing candidates for %s: %s", dev_slug, exc)
        return {
            "status": "error", "dev_slug": dev_slug,
            "current": None, "candidates": [],
            "reason": "Property Listings could not be loaded right now.",
        }


def remap_property_listing(
    dev_slug: str, item_id: str, *, replace: bool = False,
    actor: str = "admin", property_items: list[dict] | None = None,
) -> dict:
    """Attach an existing reviewed candidate instead of creating a listing."""
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not property_configured():
        raise ValueError("Property Listings integration is not configured")
    item_id = (item_id or "").strip()
    if not item_id:
        raise ValueError("a Property Listing item is required")

    items = property_items if property_items is not None else _fetch_property_items()
    item = next(
        (candidate for candidate in items
         if candidate.get("id") == item_id and not candidate.get("isArchived")),
        None,
    )
    if not item:
        raise ValueError("the selected Property Listing does not exist or is archived")
    candidate = next(
        (row for row in property_listing_candidates(dev, items=items)
         if row.get("item_id") == item_id),
        None,
    )
    if not candidate:
        raise ValueError("the selected Property Listing is not a name/location candidate")

    current = db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    previous_item_id = current.get("item_id") if current else None
    link = db.reassign_webflow_link(
        dev_slug, PROPERTY_COLLECTION, config.WEBFLOW_PROPERTY_COLLECTION_ID,
        item_id, replace_existing=replace, match_method="property_remap",
        verified_by=actor,
    )
    return {
        "status": "remapped", "dev_slug": dev_slug, "item_id": item_id,
        "previous_item_id": previous_item_id,
        "reassigned_from": candidate.get("linked_to_dev_slug") if replace else None,
        "link": link,
    }


def set_property_listing_match_decision(
    dev_slug: str, item_id: str, decision: str, *, actor: str = "admin",
    property_items: list[dict] | None = None,
) -> dict:
    """Remember that a candidate is distinct, or make it reviewable again."""
    if decision not in {"distinct", "restore"}:
        raise ValueError("decision must be distinct or restore")
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not property_configured():
        raise ValueError("Property Listings integration is not configured")
    item_id = (item_id or "").strip()
    items = property_items if property_items is not None else _fetch_property_items()
    candidates = property_listing_candidates(
        dev, items=items, include_excluded=True, limit=50,
    )
    candidate = next((row for row in candidates if row.get("item_id") == item_id), None)
    if not candidate:
        raise ValueError("the selected Property Listing is not a name/location candidate")
    if candidate.get("is_current"):
        raise ValueError("the current Property Listing cannot be marked distinct")

    collection_id = config.WEBFLOW_PROPERTY_COLLECTION_ID
    if decision == "distinct":
        stored = db.save_webflow_property_match_decision(
            dev_slug, collection_id, item_id, "distinct",
            reason="operator marked the records as separate listings",
            decided_by=actor,
        )
        remaining_candidates = [
            row for row in candidates
            if row.get("item_id") != item_id and not row.get("is_excluded")
        ]
        return {
            "status": "excluded", "dev_slug": dev_slug, "item_id": item_id,
            "decision": stored,
            "remaining_candidates": remaining_candidates,
            "match_review_ready": not remaining_candidates and len(candidates) < 50,
        }
    cleared = db.clear_webflow_property_match_decision(
        dev_slug, collection_id, item_id,
    )
    return {
        "status": "restored", "dev_slug": dev_slug, "item_id": item_id,
        "cleared": cleared,
    }


def _property_item_match(dev: dict, items: list[dict], link: dict | None) -> tuple[dict | None, str | None]:
    """Resolve a reviewed link or a unique exact Property Listing identity."""
    if link and link.get("link_state") in REVIEWED_LINK_STATES:
        linked = next((item for item in items if item.get("id") == link.get("item_id")), None)
        if linked and not linked.get("isArchived"):
            return linked, None
        return None, "the reviewed Property Listing link is stale; review the remote identity"

    active_items = [item for item in items if not item.get("isArchived")]
    reviewed_candidates = property_listing_candidates(
        dev, items=active_items, link=link, limit=50, include_excluded=True,
    )
    excluded_item_ids = {
        candidate["item_id"] for candidate in reviewed_candidates
        if candidate.get("is_excluded")
    }
    owners = _property_listing_owner_map()

    def owned_by_other(item: dict) -> bool:
        owner = owners.get(item.get("id"))
        return bool(owner and owner.get("dev_slug") != dev.get("slug"))

    target_slug = webflow.public_slug(dev)
    exact_slug = [
        item for item in active_items
        if item.get("id") not in excluded_item_ids
         and (item.get("fieldData") or {}).get("slug") in {target_slug, dev["slug"]}
    ]
    if len(exact_slug) > 1:
        return None, "multiple Property Listings share the exact development slug"

    target_name = (dev.get("name") or "").strip().casefold()
    exact_name = [
        item for item in active_items
        if item.get("id") not in excluded_item_ids
         if target_name and ((item.get("fieldData") or {}).get("name") or "").strip().casefold() == target_name
    ]
    if len(exact_name) > 1:
        return None, "multiple Property Listings share the exact development name"

    candidate_ids = {
        candidate["item_id"] for candidate in reviewed_candidates
        if not candidate.get("is_excluded")
    }
    exact_identity_ids = {
        item.get("id") for item in (*exact_slug, *exact_name) if item.get("id")
    }
    if candidate_ids and (
        len(candidate_ids) > 1
        or any(item_id not in exact_identity_ids for item_id in candidate_ids)
    ):
        return None, "potential Property Listing duplicate; review candidates in the admin UI"

    if len(exact_slug) == 1:
        if owned_by_other(exact_slug[0]):
            return None, "the exact Property Listing is already linked to another development"
        return exact_slug[0], None
    if len(exact_name) == 1:
        if owned_by_other(exact_name[0]):
            return None, "the exact-name Property Listing is already linked to another development"
        return exact_name[0], None
    if candidate_ids:
        return None, "potential Property Listing duplicate; review candidates in the admin UI"
    return None, None


def _property_sync_block_reason(dev: dict) -> str | None:
    lifecycle = dev.get("lifecycle_state") or "active"
    if lifecycle in {"archived", "quarantined"}:
        return f"lifecycle state is {lifecycle}"
    if dev.get("data_state") != "current":
        return "MCP data is not current"
    if (db.get_drive_scan_state(dev["slug"]) or {}).get("source_health") != "healthy":
        return "Drive source is not healthy"
    if not db.get_documents(dev["slug"]):
        return "no ingested MCP documents"
    return None


def property_listing_pipeline_block_reason(
    dev_slug: str, *, structured: dict | None = None,
) -> str | None:
    """Return the safety reason that prevents the complete listing pipeline."""
    dev = db.get_development(dev_slug)
    if not dev:
        return f"unknown development: {dev_slug}"
    if not property_configured():
        return "Property Listings integration is not configured"

    reason = _property_sync_block_reason(dev)
    if reason:
        return reason

    mapping = db.get_current_drive_mapping(dev_slug)
    if not mapping or mapping.get("mapping_state") != "verified":
        return "Drive source is not verified"
    if mapping.get("folder_kind") != "development_root":
        return "Drive source is not a verified development root"

    structured = structured if structured is not None else catalog._build_structured(
        dev_slug, db.get_documents(dev_slug),
    ) or {}
    validation_result = validation.validate_development(dev, structured)
    if not validation_result.get("valid"):
        return validation_result.get("reason") or "MCP data is incomplete"
    if dev.get("gmaps_lat") is None or dev.get("gmaps_lng") is None:
        return "Google Maps coordinates are required"

    missing_config = [
        name for name in (
            "WEBFLOW_SITE_ID", "WEBFLOW_PRICES_COLLECTION_ID",
            "WEBFLOW_DOCS_COLLECTION_ID", "WEBFLOW_CITIES_COLLECTION_ID",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID", "WEBFLOW_BEDROOMS_COLLECTION_ID",
        ) if not os.getenv(name)
    ]
    if missing_config:
        return "Missing full listing configuration: " + ", ".join(missing_config)
    return None


def _run_property_listing_stage(script_name: str, dev_slug: str,
                                *, mcp_payload: dict | None = None,
                                force_full: bool = False,
                                refresh_overview: bool = False,
                                refresh_neighborhood: bool = False,
                                refresh_brochure: bool = False,
                                analysis_only: bool = False,
                                force_analysis: bool = False,
                                refresh_images: bool = False,
                                dry_run: bool = False) -> None:
    """Run one proven full-pipeline script in an isolated process."""
    script = Path(__file__).resolve().parent.parent / "scripts" / script_name
    command = [sys.executable, str(script), "--dev", dev_slug]
    if analysis_only:
        command.append("--analysis-only")
    else:
        command.append("--no-publish")
    if force_analysis:
        command.append("--force-analysis")
    if force_full and script_name == "create_listing_from_mcp.py":
        command.append("--force-full")
    if refresh_overview and script_name == "create_listing_from_mcp.py":
        command.append("--refresh-overview")
    if refresh_neighborhood and script_name == "complete_listing_from_mcp.py":
        command.append("--refresh-neighborhood")
    if refresh_brochure and script_name == "complete_listing_from_mcp.py":
        command.append("--refresh-brochure")
    if refresh_images and script_name == "create_listing_from_mcp.py":
        command.append("--refresh-images")
    if dry_run:
        command.append("--dry-run")
    environment = os.environ.copy()
    # Do not let a stale process-level value influence ordinary/manual runs.
    environment.pop(publication_snapshot.PAYLOAD_ENV, None)
    if isinstance(mcp_payload, dict):
        environment[publication_snapshot.PAYLOAD_ENV] = json.dumps(
            mcp_payload, sort_keys=True, ensure_ascii=True,
        )
    result = subprocess.run(
        command,
        cwd=str(script.parent.parent),
        env=environment,
        capture_output=True,
        text=True,
        timeout=PROPERTY_LISTING_PIPELINE_TIMEOUT,
        check=False,
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    if output:
        log.info("Property Listing %s output for %s:\n%s", script_name, dev_slug, output[-4000:])
    if result.returncode:
        detail = output[-2000:] if output else f"exit code {result.returncode}"
        raise RuntimeError(f"{script_name} failed for {dev_slug}: {detail}")


def run_investment_analysis_stage(dev_slug: str, *,
                                  mcp_payload: dict | None = None,
                                  force: bool = True) -> dict:
    """Generate/review a researched investment brief without writing to Webflow."""
    _run_property_listing_stage(
        "complete_listing_from_mcp.py", dev_slug, mcp_payload=mcp_payload,
        analysis_only=True, force_analysis=force,
    )
    from . import investment_analysis_service

    status = investment_analysis_service.latest_status(dev_slug)
    if not status or status.get("status") != "succeeded":
        reason = (status or {}).get("error") or "investment analysis did not produce a successful result"
        raise RuntimeError(reason)
    return status


def _mark_property_pipeline_error(dev_slug: str, error: str) -> None:
    """Leave a failed draft/link retryable instead of reporting it as verified."""
    link = db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    if not link:
        return
    try:
        db.set_webflow_link_state(
            dev_slug, PROPERTY_COLLECTION, "sync_error",
            last_sync_status="pipeline_failed", last_error=error[-1000:],
        )
    except Exception:
        log.exception("Could not mark Property Listing pipeline failure for %s", dev_slug)


def run_property_listing_pipeline(
    dev_slug: str, *, dry_run: bool = False, actor: str = "admin",
    mcp_payload: dict | None = None, force_full: bool = False,
    refresh_overview: bool = False, refresh_neighborhood: bool = False,
    refresh_brochure: bool = False,
) -> dict:
    """Create or complete a Property Listing through the full proven pipeline.

    The creator and completer are intentionally isolated because they reuse the
    original image, reference, financial-analysis, and neighborhood builders.
    ``--no-publish`` leaves the resulting item staged/draft; publication remains
    a separate, explicitly confirmed operation.

    ``force_full`` is reserved for an explicit full republish and forces the
    creator to regenerate its rich sections even when an item already exists.
    ``refresh_overview`` updates only the source-grounded Overview on an
    existing sale listing; it does not refresh images or other rich sections.
    """
    if force_full and refresh_overview:
        raise ValueError("overview-only refresh cannot be combined with full republish")
    if force_full and refresh_neighborhood:
        raise ValueError("neighborhood-only refresh cannot be combined with full republish")
    if refresh_overview and refresh_neighborhood:
        raise ValueError("only one section can be refreshed at a time")
    if refresh_brochure and (refresh_overview or refresh_neighborhood or force_full):
        raise ValueError("brochure formatting cannot be combined with another refresh")
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    structured = publication_snapshot.structured(
        mcp_payload,
        catalog._build_structured(dev_slug, db.get_documents(dev_slug)),
    )
    source_mismatch = publication_snapshot.source_manifest_mismatch(
        mcp_payload, db.get_documents(dev_slug),
    )
    if source_mismatch:
        return {
            "dev_slug": dev_slug, "status": "blocked", "reason": source_mismatch,
        }
    reason = property_listing_pipeline_block_reason(dev_slug, structured=structured)
    if reason:
        return {"dev_slug": dev_slug, "status": "blocked", "reason": reason}

    items = _fetch_property_items()
    link = db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    identity_dev = dict(dev)
    if isinstance(mcp_payload, dict):
        identity_dev.update({
            key: value for key, value in (mcp_payload.get("development") or {}).items()
            if value is not None
        })
    existing, match_error = _property_item_match(identity_dev, items, link)
    if match_error:
        return {"dev_slug": dev_slug, "status": "ambiguous", "reason": match_error}
    if refresh_overview and not existing:
        return {
            "dev_slug": dev_slug, "status": "blocked",
            "reason": "an existing Property Listing is required for an Overview-only refresh",
        }
    if refresh_neighborhood and not existing:
        return {
            "dev_slug": dev_slug, "status": "blocked",
            "reason": "an existing Property Listing is required for a neighborhood-only refresh",
        }
    if refresh_brochure and not existing:
        return {
            "dev_slug": dev_slug, "status": "blocked",
            "reason": "an existing Property Listing is required for brochure formatting",
        }

    if dry_run:
        if refresh_overview:
            return {
                "dev_slug": dev_slug, "status": "planned_update",
                "item_id": existing.get("id"), "changed": ["introduction"],
                "pipeline": ["refresh_overview"], "published": False,
                "overview_refresh": True,
            }
        if refresh_neighborhood:
            return {
                "dev_slug": dev_slug, "status": "planned_update",
                "item_id": existing.get("id"), "changed": ["neighborhood-html"],
                "pipeline": ["refresh_neighborhood"], "published": False,
                "neighborhood_refresh": True,
            }
        if refresh_brochure:
            return {
                "dev_slug": dev_slug, "status": "planned_update",
                "item_id": existing.get("id"),
                "changed": [
                    "introduction", "vision-and-land",
                    "wellness-and-recreation-html", "services-and-comfort-html",
                    "amenities", "neighborhood-html",
                ],
                "pipeline": ["refresh_brochure"], "published": False,
                "brochure_refresh": True,
            }
        fields = property_listing_fields(
            dev, structured=structured, mcp_payload=mcp_payload,
        )
        return {
            "dev_slug": dev_slug,
            "status": "planned_update" if existing else "planned_create",
            "item_id": existing.get("id") if existing else None,
            "changed": list(fields),
            "pipeline": ["investment_analysis"] + [
                stage.removesuffix(".py") for stage in PROPERTY_LISTING_PIPELINE_STAGES
            ],
            "published": False,
            "full_republish": bool(force_full),
        }

    # Run the research/brief generator before any Webflow CMS write. The final
    # completion stage consumes this exact-source cached result and blocks if it
    # is missing, source-only, or otherwise not a qualified researched brief.
    before_fields = (existing or {}).get("fieldData") or {}
    try:
        if refresh_overview:
            _run_property_listing_stage(
                "create_listing_from_mcp.py", dev_slug,
                mcp_payload=mcp_payload, refresh_overview=True,
            )
            investment_analysis = {
                "status": "skipped", "reason": "overview-only refresh",
            }
            pipeline_stages = ["refresh_overview"]
        elif refresh_neighborhood:
            _run_property_listing_stage(
                "complete_listing_from_mcp.py", dev_slug,
                mcp_payload=mcp_payload, refresh_neighborhood=True,
            )
            investment_analysis = {
                "status": "skipped", "reason": "neighborhood-only refresh",
            }
            pipeline_stages = ["refresh_neighborhood"]
        elif refresh_brochure:
            _run_property_listing_stage(
                "complete_listing_from_mcp.py", dev_slug,
                mcp_payload=mcp_payload, refresh_brochure=True,
            )
            investment_analysis = {
                "status": "skipped", "reason": "brochure formatting only",
            }
            pipeline_stages = ["refresh_brochure"]
        else:
            investment_analysis = run_investment_analysis_stage(
                dev_slug, mcp_payload=mcp_payload, force=force_full,
            )
            for stage in PROPERTY_LISTING_PIPELINE_STAGES:
                _run_property_listing_stage(
                    stage, dev_slug, mcp_payload=mcp_payload,
                    force_full=force_full,
                )
            pipeline_stages = ["investment_analysis"] + [
                stage.removesuffix(".py") for stage in PROPERTY_LISTING_PIPELINE_STAGES
            ]
    except Exception as exc:
        _mark_property_pipeline_error(dev_slug, str(exc))
        raise

    final_items = _fetch_property_items()
    final_item, match_error = _property_item_match(
        identity_dev, final_items, db.get_webflow_link(dev_slug, PROPERTY_COLLECTION),
    )
    if match_error:
        _mark_property_pipeline_error(dev_slug, match_error)
        return {"dev_slug": dev_slug, "status": "ambiguous", "reason": match_error}
    if not final_item:
        _mark_property_pipeline_error(
            dev_slug, "full listing pipeline completed without a Property Listing item",
        )
        raise RuntimeError("full listing pipeline completed without a Property Listing item")

    try:
        verification = _verify_property_listing_pipeline_output(
            dev_slug, structured, final_item, mcp_payload=mcp_payload,
        )
    except Exception as exc:
        _mark_property_pipeline_error(dev_slug, str(exc))
        raise

    webflow_link = link_existing(
        dev_slug, PROPERTY_COLLECTION, config.WEBFLOW_PROPERTY_COLLECTION_ID,
        final_item["id"],
        match_method="property_pipeline_update" if existing else "property_pipeline_create",
        actor=actor,
    )
    final_fields = final_item.get("fieldData") or {}
    changed = sorted({
        key for key in set(before_fields) | set(final_fields)
        if before_fields.get(key) != final_fields.get(key)
    })
    return {
        "dev_slug": dev_slug,
        "status": "updated" if existing else "created",
        "item_id": final_item["id"],
        "changed": changed,
        "pipeline": pipeline_stages,
        "investment_analysis": investment_analysis,
        "published": False,
        "full_republish": bool(force_full),
        "overview_refresh": bool(refresh_overview),
        "neighborhood_refresh": bool(refresh_neighborhood),
        "brochure_refresh": bool(refresh_brochure),
        "draft": bool(final_item.get("isDraft")),
        "link": webflow_link,
        "verification": verification,
    }


def refresh_property_listing_images(dev_slug: str, *, actor: str = "admin",
                                    dry_run: bool = False, publish: bool = False,
                                    confirmation: str | None = None) -> dict:
    """Update only source-backed gallery fields, optionally publishing them.

    Publishing is a separate, explicit operation from staging the image-only
    update. It requires a slug-scoped confirmation token and never rewrites
    listing copy, investment fields, or other CMS content.
    """
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not property_configured():
        return {"dev_slug": dev_slug, "status": "disabled",
                "reason": "Property Listings integration is not configured"}
    reason = _property_sync_block_reason(dev)
    if reason:
        return {"dev_slug": dev_slug, "status": "blocked", "reason": reason}

    link = db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    if not link or not link.get("item_id"):
        return {"dev_slug": dev_slug, "status": "blocked",
                "reason": "a reviewed Property Listing link is required for image-only refresh"}
    if publish and confirmation != f"refresh-images:{dev_slug}":
        raise ValueError("image refresh publication confirmation is required")
    if dry_run and publish:
        raise ValueError("a dry-run image refresh cannot publish")

    before = _fetch_property_items()
    item = next((row for row in before if row.get("id") == link.get("item_id")), None)
    if item is None:
        return {"dev_slug": dev_slug, "status": "blocked",
                "reason": "the reviewed Property Listing item could not be found"}

    _run_property_listing_stage(
        "create_listing_from_mcp.py", dev_slug, refresh_images=True,
        dry_run=dry_run,
    )
    if dry_run:
        return {
            "dev_slug": dev_slug, "status": "planned_update",
            "item_id": link["item_id"], "changed": [
                "thumbnail-image", "square-image-1..5", "slider-images", "amenity-slider",
            ], "draft": bool(item.get("isDraft")), "published": False,
        }
    after = _fetch_property_items()
    final = next((row for row in after if row.get("id") == link.get("item_id")), None)
    if final is None:
        raise RuntimeError("image-only refresh completed but the linked Property Listing disappeared")
    published = False
    if publish:
        publish_response = _request_with_retry(
            requests.post,
            f"{webflow.API_BASE}/collections/{link['collection_id']}/items/publish",
            headers=webflow._headers(),
            json={"items": [{"id": link["item_id"]}]}, timeout=30,
        )
        publish_response.raise_for_status()
        verified_items = _fetch_property_items()
        final = next((row for row in verified_items if row.get("id") == link.get("item_id")), None)
        if final is None or final.get("isDraft"):
            raise RuntimeError("Webflow image refresh publish could not be verified")
        before_published = item.get("lastPublished")
        if before_published and final.get("lastPublished") == before_published:
            raise RuntimeError("Webflow accepted image publish but lastPublished did not advance")
        published = True
    before_fields = item.get("fieldData") or {}
    after_fields = final.get("fieldData") or {}
    changed = sorted(
        field for field in set(before_fields) | set(after_fields)
        if before_fields.get(field) != after_fields.get(field)
        and (field in {
            "thumbnail-image", "square-image-1", "square-image-2", "square-image-3",
            "square-image-4", "square-image-5", "slider-images", "amenity-slider",
        })
    )
    db.set_webflow_link_state(
        dev_slug, PROPERTY_COLLECTION, "verified",
        last_sync_status="images_refreshed" if changed else "images_unchanged",
        last_error=None,
    )
    return {
        "dev_slug": dev_slug,
        "status": "updated",
        "item_id": link["item_id"],
        "changed": changed,
        "draft": bool(final.get("isDraft")),
        "published": published,
    }


def sync_property_listing(dev_slug: str, *, dry_run: bool = False,
                          actor: str = "admin", property_items: list[dict] | None = None,
                          field_map: dict[str, str] | None = None) -> dict:
    """Create or update one Property Listings item from current MCP data.

    This is an explicit Admin action. It does not publish the site or mutate
    the MCP collection; it only writes the Property Listings CMS item and the
    local durable link after a successful create/update.
    """
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not property_configured():
        return {"dev_slug": dev_slug, "status": "disabled", "reason": "Property Listings integration is not configured"}
    reason = _property_sync_block_reason(dev)
    if reason:
        return {"dev_slug": dev_slug, "status": "blocked", "reason": reason}

    items = property_items if property_items is not None else _fetch_property_items()
    field_map = field_map or _property_field_map()
    fields = property_listing_fields(dev, field_map=field_map)
    link = db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    item, match_error = _property_item_match(dev, items, link)
    if match_error:
        return {"dev_slug": dev_slug, "status": "ambiguous", "reason": match_error}

    if item:
        existing_fields = item.get("fieldData") or {}
        changed = {
            key: value for key, value in fields.items()
            if existing_fields.get(key) != value
        }
        # Older Property Listings may contain a marketer copied into the
        # developer field. Clear only that exact alias; never erase a real
        # developer name just because the current MCP row lacks one.
        developer_field = field_map.get("developer", "developer")
        changed.update(developer.clear_legacy_marketer_developer(
            dev, existing_fields, developer_field=developer_field,
        ))
        status = "planned_update" if dry_run else "updated"
        if not changed:
            status = "planned_update" if dry_run else "unchanged"
        if dry_run:
            return {"dev_slug": dev_slug, "status": status, "item_id": item["id"], "changed": list(changed)}
        if changed:
            try:
                response = _request_with_retry(
                    requests.patch,
                    f"{webflow.API_BASE}/collections/{config.WEBFLOW_PROPERTY_COLLECTION_ID}/items/{item['id']}",
                    headers=webflow._headers(), json={"fieldData": changed}, timeout=30,
                )
                response.raise_for_status()
            except Exception as exc:
                if link:
                    db.set_webflow_link_state(
                        dev_slug, PROPERTY_COLLECTION, "sync_error",
                        last_sync_status="content_failed", last_error=str(exc),
                    )
                raise
        webflow_link = link
        if not webflow_link or webflow_link.get("item_id") != item["id"]:
            webflow_link = link_existing(
                dev_slug, PROPERTY_COLLECTION, config.WEBFLOW_PROPERTY_COLLECTION_ID,
                item["id"], match_method="property_exact" if not link else "property_reviewed",
                actor=actor,
            )
        else:
            db.set_webflow_link_state(
                dev_slug, PROPERTY_COLLECTION, "verified",
                last_sync_status="content_updated" if changed else "unchanged",
                last_error=None,
            )
        return {
            "dev_slug": dev_slug, "status": status, "item_id": item["id"],
            "changed": list(changed), "link": webflow_link,
        }

    if dry_run:
        return {"dev_slug": dev_slug, "status": "planned_create", "changed": list(fields)}

    response = _request_with_retry(
        requests.post,
        f"{webflow.API_BASE}/collections/{config.WEBFLOW_PROPERTY_COLLECTION_ID}/items/bulk",
        headers=webflow._headers(),
        json={"isArchived": False, "isDraft": False, "fieldData": fields},
        timeout=30,
    )
    response.raise_for_status()
    body = response.json()
    variants = body.get("items") or []
    created = variants[0] if variants and isinstance(variants[0], dict) else body
    item_id = created.get("id")
    if not item_id:
        raise RuntimeError("Webflow created a Property Listing without returning an item id")
    webflow_link = link_existing(
        dev_slug, PROPERTY_COLLECTION, config.WEBFLOW_PROPERTY_COLLECTION_ID,
        item_id, match_method="property_created", actor=actor,
    )
    return {
        "dev_slug": dev_slug, "status": "created", "item_id": item_id,
        "changed": list(fields),
        "match_fields": {
            field_map["name"]: fields.get(field_map["name"]),
            field_map["slug"]: fields.get(field_map["slug"]),
        },
        "link": webflow_link,
    }


def sync_property_listings(dev_slugs: list[str], *, dry_run: bool = False,
                           actor: str = "admin") -> dict:
    """Bulk create/update selected Property Listings with per-item results."""
    selected = list(dict.fromkeys(slug.strip() for slug in dev_slugs if slug and slug.strip()))
    if not selected:
        raise ValueError("select at least one development")
    items = _fetch_property_items() if property_configured() else []
    field_map = _property_field_map() if property_configured() else None
    summary = {
        "selected": len(selected), "created": 0, "updated": 0,
        "unchanged": 0, "planned": 0, "blocked": 0, "ambiguous": 0,
        "failed": 0, "disabled": 0, "results": [],
    }
    for slug in selected:
        try:
            result = sync_property_listing(
                slug, dry_run=dry_run, actor=actor,
                property_items=items, field_map=field_map,
            )
        except Exception as exc:
            log.exception("Property Listing sync failed for %s", slug)
            result = {"dev_slug": slug, "status": "failed", "reason": str(exc)}
        status = result.get("status") or "failed"
        if status in {"planned_create", "planned_update"}:
            summary["planned"] += 1
        elif status in summary:
            summary[status] += 1
        elif status == "disabled":
            summary["disabled"] += 1
        else:
            summary["failed"] += 1
        summary["results"].append(result)
        if status == "created":
            items.append({
                "id": result.get("item_id"),
                "fieldData": result.get("match_fields") or {},
            })
    return summary


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def link_existing(dev_slug: str, collection_kind: str, collection_id: str,
                  item_id: str, *, match_method: str = "reviewed",
                  actor: str = "admin") -> dict:
    if collection_kind not in {MCP_COLLECTION, PROPERTY_COLLECTION}:
        raise ValueError(f"invalid Webflow collection kind: {collection_kind}")
    if not db.get_development(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    return db.save_webflow_link(
        dev_slug, collection_kind, collection_id, item_id,
        link_state="verified", match_method=match_method, verified_by=actor,
    )


def unlink(dev_slug: str, collection_kind: str) -> bool:
    return db.unlink_webflow_link(dev_slug, collection_kind)


def _warning(health: str, data_state: str, has_prior_data: bool) -> str:
    if health in {"unreachable", "empty"} and has_prior_data:
        return "Temporarily unavailable"
    if data_state in {"absent", "frozen"}:
        return "Current source status is unknown. Information shown may be historical."
    return ""


def source_health_fields(dev: dict, scan_state: dict | None = None) -> dict:
    scan_state = scan_state or db.get_drive_scan_state(dev["slug"]) or {}
    health = scan_state.get("source_health") or "never_scanned"
    data_state = dev.get("data_state") or "absent"
    last_verified = scan_state.get("last_success_at") or dev.get("last_verified") or ""
    has_prior_data = data_state in {"current", "frozen"} or bool(db.get_documents(dev["slug"]))
    return {
        "mcp-source-health": health,
        "mcp-data-state": data_state,
        "mcp-last-source-verified": last_verified,
        "mcp-source-warning": _warning(health, data_state, has_prior_data),
    }


def _link_target(link: dict) -> tuple[str, str]:
    return link["collection_id"], link["item_id"]


def patch_source_health(dev_slug: str, *, collection_kind: str = PROPERTY_COLLECTION,
                        dry_run: bool = False) -> dict:
    """Patch only the four source-health fields on an already-linked item."""
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not webflow.configured():
        return {"status": "disabled", "fields": {}, "changed": []}
    link = db.get_webflow_link(dev_slug, collection_kind)
    if not link or link.get("link_state") not in REVIEWED_LINK_STATES:
        return {"status": "unlinked", "fields": {}, "changed": []}
    fields = source_health_fields(dev)
    if dry_run:
        return {"status": "planned", "fields": fields, "changed": list(fields)}
    collection_id, item_id = _link_target(link)
    try:
        response = requests.patch(
            f"{webflow.API_BASE}/collections/{collection_id}/items/{item_id}",
            headers=webflow._headers(),
            json={"fieldData": fields}, timeout=30,
        )
        response.raise_for_status()
        db.set_webflow_link_state(
            dev_slug, collection_kind, "verified",
            last_sync_status="source_health_updated", last_error=None,
        )
        return {"status": "updated", "fields": fields, "changed": list(fields)}
    except Exception as exc:
        db.set_webflow_link_state(
            dev_slug, collection_kind, "sync_error",
            last_sync_status="source_health_failed", last_error=str(exc),
        )
        raise


def owned_field_diff(dev: dict, existing_fields: dict | None = None) -> dict:
    """Return only meaningful MCP-owned fields that differ from Webflow."""
    fields = webflow._nonempty_fields(webflow._item_fields(dev))
    if existing_fields is None:
        return fields
    return {
        key: value for key, value in fields.items()
        if existing_fields.get(webflow._field_key(key), existing_fields.get(key)) != value
    }


def patch_linked_content(dev_slug: str, *, existing_fields: dict | None = None,
                         dry_run: bool = False) -> dict:
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if not webflow.configured():
        return {"status": "disabled", "fields": {}, "changed": []}
    if (dev.get("lifecycle_state") or "active") in {"archived", "quarantined"}:
        return {"status": "lifecycle_blocked", "fields": {}, "changed": []}
    scan_state = db.get_drive_scan_state(dev_slug) or {}
    if scan_state.get("source_health") != "healthy" or dev.get("data_state") != "current":
        return patch_source_health(dev_slug, dry_run=dry_run)
    link = db.get_webflow_link(dev_slug, MCP_COLLECTION)
    if not link or link.get("link_state") not in REVIEWED_LINK_STATES:
        return {"status": "unlinked", "fields": {}, "changed": []}
    fields = owned_field_diff(dev, existing_fields)
    if dry_run:
        return {"status": "planned", "fields": fields, "changed": list(fields)}
    if not fields:
        return {"status": "unchanged", "fields": {}, "changed": []}
    collection_id, item_id = _link_target(link)
    try:
        response = requests.patch(
            f"{webflow.API_BASE}/collections/{collection_id}/items/{item_id}",
            headers=webflow._headers(),
            json={"fieldData": {webflow._field_key(k): v for k, v in fields.items()}}, timeout=30,
        )
        response.raise_for_status()
        db.set_webflow_link_state(
            dev_slug, MCP_COLLECTION, "verified",
            last_sync_status="content_updated", last_error=None,
        )
        return {"status": "updated", "fields": fields, "changed": list(fields)}
    except Exception as exc:
        db.set_webflow_link_state(
            dev_slug, MCP_COLLECTION, "sync_error",
            last_sync_status="content_failed", last_error=str(exc),
        )
        raise


def sync_linked_catalog(*, dry_run: bool = False) -> dict:
    """Backfill only verified MCP Webflow links; never create or publish items."""
    if not webflow.configured():
        return {"created": 0, "updated": 0, "skipped": 0}

    stats = {"created": 0, "updated": 0, "skipped": 0}
    for dev in db.list_developments(limit=100000):
        if not db.get_documents(dev["slug"]):
            continue
        link = db.get_webflow_link(dev["slug"], MCP_COLLECTION)
        if not link or link.get("link_state") not in REVIEWED_LINK_STATES:
            stats["skipped"] += 1
            continue
        scan_state = db.get_drive_scan_state(dev["slug"]) or {}
        if (scan_state.get("source_health") != "healthy"
                or dev.get("data_state") != "current"):
            stats["skipped"] += 1
            continue
        try:
            result = patch_linked_content(dev["slug"], dry_run=dry_run)
            if result.get("status") in {"planned", "updated", "unchanged"}:
                stats["updated"] += 1
            else:
                stats["skipped"] += 1
        except Exception as exc:
            stats["skipped"] += 1
            log.warning("webflow linked sync failed for %s: %s", dev["slug"], exc)
    return stats


def publish_preflight(dev_slug: str, *, confirmation: str | bool | None = None) -> dict:
    """Validate the explicit publish gate without performing a Webflow write."""
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    if confirmation not in (True, f"publish:{dev_slug}", f"confirm:{dev_slug}"):
        raise ValueError("Webflow publication confirmation is required")
    if (dev.get("lifecycle_state") or "active") not in {"candidate", "active"}:
        raise ValueError("only candidate or active developments may be published")
    if dev.get("data_state") != "current":
        raise ValueError("current validated MCP data is required before publication")
    if not db.get_documents(dev_slug):
        raise ValueError("at least one ingested document is required before publication")
    return {
        "dev_slug": dev_slug,
        "ready": True,
        "existing_mcp_link": db.get_webflow_link(dev_slug, MCP_COLLECTION),
        "existing_property_link": db.get_webflow_link(dev_slug, PROPERTY_COLLECTION),
    }
