# -*- coding: utf-8 -*-
"""Reviewed, idempotent synchronization from the MCP catalog to Wix.

Wix is a separate publication destination from Webflow. Nothing in ingestion
or the scanner calls this module: an operator must review the local preview and
explicitly queue a sync for an active, verified development.
"""
from __future__ import annotations

import html
import hashlib
import json
import logging
import re
import shutil
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from . import (catalog, config, currency as currency_module, db, facts,
               freshness as freshness_module, links, normalize, rental_listing,
               wix_content)

log = logging.getLogger(__name__)

_LEGACY_FIELD_MAPPING = wix_content.legacy_field_mapping()
WIX_FIELD_BY_KEY = {
    "name": _LEGACY_FIELD_MAPPING["title_primary"],
    "long_title": _LEGACY_FIELD_MAPPING["title_long"],
    "seo_title": _LEGACY_FIELD_MAPPING["title_seo"],
    "title_html": _LEGACY_FIELD_MAPPING["title_html"],
    "relative_url": _LEGACY_FIELD_MAPPING["url_slug"],
    "absolute_url": _LEGACY_FIELD_MAPPING["url_absolute"],
    "short_description": _LEGACY_FIELD_MAPPING["short_intro_html"],
    "meta_text_1": _LEGACY_FIELD_MAPPING["meta_text_1"],
    "meta_description": _LEGACY_FIELD_MAPPING["meta_text_2"],
    "description_html": _LEGACY_FIELD_MAPPING["description_html"],
    "amenities_html": _LEGACY_FIELD_MAPPING["amenities_html"],
    "price": _LEGACY_FIELD_MAPPING["price_text"],
    "price_range": _LEGACY_FIELD_MAPPING["price_range"],
    "location": _LEGACY_FIELD_MAPPING["location"],
    "zone": _LEGACY_FIELD_MAPPING["zone"],
    "listing_type": _LEGACY_FIELD_MAPPING["type"],
    "housing_type": _LEGACY_FIELD_MAPPING["housing_type"],
    "bedrooms": _LEGACY_FIELD_MAPPING["bed"],
    "bathrooms": _LEGACY_FIELD_MAPPING["bath"],
    "main_image": _LEGACY_FIELD_MAPPING["main_image"],
    "gallery_top": _LEGACY_FIELD_MAPPING["media_gallery"],
    "gallery_bottom": _LEGACY_FIELD_MAPPING["media_gallery_bottom"],
    "address": _LEGACY_FIELD_MAPPING["address"],
}


class WixSyncError(RuntimeError):
    """A safe, operator-displayable Wix synchronization error."""

    def __init__(self, message: str, *, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(message)


def _rental_payload(dev: dict, payload: dict) -> dict:
    """Ensure a rental payload carries only a verified monthly rent, never sale price."""
    if not wix_content.is_rental_listing(dev, payload.get("structured") or {}):
        return payload
    result = dict(payload)
    structured = dict(result.get("structured") or {})
    documents = db.get_documents(dev["slug"])
    rent = structured.get("rental_price")
    if not isinstance(rent, dict) or rent.get("status") != "found":
        rent = rental_listing.extract_monthly_rent(documents)
    if rent.get("status") != "found" or not rental_listing.format_monthly_rent(rent):
        reason = (
            "monthly rent sources conflict" if rent.get("status") == "conflicting"
            else "no source-backed monthly rent with explicit currency was found"
        )
        raise WixSyncError(f"Wix rental sync blocked: {reason}")
    source_facts = rental_listing.extract_rental_source_facts(dev["slug"], rent)
    for key, value in source_facts.items():
        if structured.get(key) in (None, "", []):
            structured[key] = value
    if not structured.get("description") and source_facts.get("description"):
        structured["description"] = source_facts["description"]
    structured.update({
        "listing_type": "Rental", "rental_price": rent,
        "monthly_rent_display": rental_listing.format_monthly_rent(rent),
        "rental_terms": structured.get("rental_terms") or rental_listing.extract_rental_terms(documents),
        "price_range": None, "currency": rent["currency"],
    })
    result["structured"] = structured
    development = dict(result.get("development") or {})
    development.update({"status": "Rental", "price_range": None})
    region = dev.get("zone") or development.get("zone") or structured.get("region")
    if region:
        development["zone"] = region
    property_type = rental_listing.extract_rental_property_type(dev, documents)
    if property_type:
        development["property_type"] = property_type
    city = dev.get("location") or rental_listing.extract_listing_city(dev, documents)
    if city:
        development["location"] = city
    result["development"] = development
    return result


def missing_configuration() -> list[str]:
    missing = []
    if not config.WIX_SYNC_ENABLED:
        missing.append("MCP_WIX_SYNC_ENABLED=true")
    missing.extend(name for name, value in (
        ("MCP_WIX_API_KEY or WIX_API_KEY", config.WIX_API_KEY),
        ("MCP_WIX_SITE_ID or WIX_SITE_ID", config.WIX_LISTINGS_SITE_ID),
        ("MCP_WIX_COLLECTION_ID or legacy collection setting", config.WIX_LISTINGS_COLLECTION),
    ) if not str(value or "").strip())
    return missing


def configured() -> bool:
    return not missing_configuration()


def is_listing_target(link: dict | None) -> bool:
    """True when the stored link points at the configured live listings target.

    `wix_links` still holds rows from before the Editor `Recipes` collection was
    retired. Such a row names an item the site does not render, so treating it as
    a live listing lets a write fall through to a create and put a second item in
    `Listings` — the one thing an automatic update must never do.
    """
    return bool(
        link
        and link.get("site_id") == config.WIX_LISTINGS_SITE_ID
        and link.get("collection_id") == config.WIX_LISTINGS_COLLECTION
    )


# Automatic updates are queued from a delivery obligation with this idempotency
# key prefix (operations_service.dispatch_deliveries). Operator syncs use other
# keys. db._AUTOMATIC_WIX_JOB_SQL encodes the same predicate in SQL.
AUTOMATIC_SYNC_IDEMPOTENCY_PREFIX = "delivery:"


def confirmation_token(dev_slug: str) -> str:
    return f"sync-wix:{dev_slug}"


# The consumer a Wix sync writes. A release hold is recorded against the
# consumer, not against one development or one revision (`db.delivery_holds`).
DELIVERY_TARGET = "wix"


def delivery_hold(dev_slug: str | None = None) -> dict | None:
    """The active release hold on the Wix consumer, if any.

    Read here as well as at dispatch, because a hold has to stop the write and
    not merely the queue: an obligation queued before the hold, a retried job, a
    scheduled pass or an operator calling ``sync_development`` directly all reach
    this module. A hold names a consumer, so every Wix development (and every
    rental) is held by it; ``dev_slug`` is accepted for call-site clarity only.
    """
    return db.get_delivery_hold(DELIVERY_TARGET)


def delivery_hold_error(hold: dict) -> str:
    """The refusal message: what is held, since when, and why."""
    hold = hold or {}
    reason = str(hold.get("reason") or "release hold").strip() or "release hold"
    created = str(hold.get("created_at") or "").strip()[:10]
    actor = str(hold.get("created_by") or "").strip()
    detail = ", ".join(part for part in (created and f"since {created}",
                                         actor and f"by {actor}") if part)
    suffix = f" ({detail})" if detail else ""
    return (
        f"Wix delivery is on hold: {reason}{suffix}. Nothing was written; "
        "release the hold before syncing (operations release_delivery_hold)."
    )


def _html_block(tag: str, text: str) -> str:
    value = html.escape(str(text or "").strip())
    return f"<{tag}>{value}</{tag}>" if value else ""


def _unit_type_values(value) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


# The collection's `propertyTypes` vocabulary, measured from the 214 live items:
# condo 157, penthouse 50, beachfront 35, villa 23, house 23, studio 6, loft 5,
# commercial 5, land 4, townhouse 3. A catalog value outside it (the CRM says
# "Casas", "Town", "Apartment") is not a new category — the site has no page for
# it, so writing it would quietly move 66 listings out of every filter.
_PROPERTY_TYPE_ALIASES = {
    "casa": "house", "casas": "house", "house": "house", "houses": "house",
    "town": "townhouse", "townhouse": "townhouse", "townhouses": "townhouse",
    "apartment": "condo", "apartments": "condo", "departamento": "condo",
    "departamentos": "condo", "condo": "condo", "condominio": "condo",
    "villa": "villa", "villas": "villa", "studio": "studio", "estudio": "studio",
    "loft": "loft", "penthouse": "penthouse", "ph": "penthouse",
    "commercial": "commercial", "local": "commercial",
    "land": "land", "terreno": "land", "lot": "land", "lote": "land",
    "beachfront": "beachfront", "frente al mar": "beachfront",
}


def _property_types(value: object) -> list[str]:
    """Map a source property type onto the collection's own vocabulary."""
    raw = _unit_type_values(value)
    resolved: list[str] = []
    for item in raw:
        key = re.sub(r"[^a-z ]", "", str(item).casefold()).strip()
        mapped = _PROPERTY_TYPE_ALIASES.get(key)
        if mapped and mapped not in resolved:
            resolved.append(mapped)
    return resolved


# Only a brochure is ever linked from a listing. A price list and a developer
# profile are evidence: we extract the facts and publish those, so the source
# file never needs to be reachable. Price lists routinely carry an explicit
# "information is confidential, distribution prohibited" clause — NAMAS Tulum's
# says exactly that — and a CV is the developer's own material, not ours to
# redistribute. The lead magnet is the brochure, which the developer writes to be
# handed out.
PUBLISHABLE_DOCUMENT_TYPES = frozenset({"brochure"})


def _public_document_links(dev: dict, payload: dict) -> list[dict]:
    """Brochures a buyer may ask for, as expiring signed URLs.

    Deliberately *not* a static copy under a permanent public directory: a link
    anyone can forward is not a lead magnet, and it never expires. The signed URL
    comes from the store's own signer, the same one the gallery uses, so the file
    stays behind the storage perimeter and the owner can revoke it by rotating
    the key. `links.make_document_url` also accepts a `lead_id`, which is how a
    delivered brochure ties back to the form submission that earned it.
    """
    source_docs = payload.get("documents") or {}
    names = {
        str(row.get("name") or "").strip()
        for category in ("primary", "secondary")
        for row in (source_docs.get(category) or [])
        if row.get("name")
    }
    brochures: list[dict] = []
    for document in db.get_documents(dev["slug"]):
        if len(brochures) >= 3:
            break
        if catalog.effective_document_type(dev["slug"], document) not in PUBLISHABLE_DOCUMENT_TYPES:
            continue
        # Default-deny: the column defaults to 1, so an unset flag is not consent.
        if document.get("publicly_shareable") in (0, "0", False):
            continue
        local = Path(document.get("local_path") or "")
        name = str(document.get("drive_name") or local.name)
        if name not in names or local.suffix.lower() != ".pdf" or not local.is_file():
            continue
        url = links.make_document_url(local)
        if not url.startswith("http"):
            # No signer configured means no safe public URL; a listing must not
            # fall back to serving the file from a permanent path.
            continue
        brochures.append({"name": name, "url": url})
    return brochures


def build_fields(dev: dict, payload: dict | None = None, *,
                 generated_content: dict | None = None,
                 omitted=None) -> dict:
    """Map supported current-catalog fields to the legacy Wix collection.

    Missing facts are omitted instead of being replaced with made-up defaults;
    updates can therefore preserve Wix-only content and unknown fields.
    """
    payload = payload if isinstance(payload, dict) else catalog.build_payload(dev)
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = wix_content.is_rental_listing(dev, structured)
    generated_content = generated_content or {}
    canonical_name = str(dev.get("name") or dev.get("slug") or "").strip()
    location = str(dev.get("location") or development.get("location") or "").strip()
    slug = str(dev.get("slug") or "").strip()
    if not canonical_name or not slug:
        raise ValueError("development name and slug are required for Wix sync")
    name = (rental_listing.extract_rental_property_name(
        dev, db.get_documents(slug),
    ) if rental else canonical_name)
    omitted = omitted if omitted is not None else (payload or {}).get("_review_omitted_fields")
    withheld = _omitted_wix_fields(omitted, legacy=True)

    # Preserve the URL shape produced by the legacy Wix writer so a sync does
    # not invent a new canonical path from the SQLite slug.
    legacy_slug = f"{canonical_name} - {location}" if location else canonical_name
    legacy_slug = legacy_slug.lower().replace(" - ", "---").replace(" ", "-")
    legacy_slug = re.sub(r"[^a-z0-9-]", "", legacy_slug)
    if rental:
        legacy_slug = f"{legacy_slug}-rental"
    base_path = f"/real-estate-listings/{quote(legacy_slug, safe='-')}"
    long_title = f"{name} for Rent" if rental else (f"{name} - {location}" if location else name)
    source_facts = wix_content.legacy_source_payload(dev, payload)
    fields = {
        WIX_FIELD_BY_KEY["name"]: name,
        WIX_FIELD_BY_KEY["long_title"]: long_title,
        WIX_FIELD_BY_KEY["seo_title"]: (
            generated_content.get("seo_title") or wix_content._seo_title(dev, source_facts)
        ),
        WIX_FIELD_BY_KEY["title_html"]: (
            '<p class="font_8"><strong>'
            + html.escape(name)
            + "</strong></p>"
        ),
        WIX_FIELD_BY_KEY["relative_url"]: base_path,
        WIX_FIELD_BY_KEY["absolute_url"]: f"{config.WIX_SITE_BASE_URL}{base_path}",
    }

    summary = str(structured.get("description") or development.get("summary") or "").strip()
    if summary or any(generated_content.get(key) for key in (
        "intro_html", "meta_description", "description_html",
    )):
        fields[WIX_FIELD_BY_KEY["short_description"]] = (
            generated_content.get("intro_html") or
            ('<div style="text-align: center;">'
             f"<h2>{html.escape(f'{name} in {location}' if location else name)}</h2>"
             f"<p>{html.escape(summary)}</p></div>")
        )
        meta = generated_content.get("meta_description") or wix_content._seo_meta(
            dev, source_facts,
        )
        fields[WIX_FIELD_BY_KEY["meta_description"]] = meta
        fields[WIX_FIELD_BY_KEY["meta_text_1"]] = meta
        fields[WIX_FIELD_BY_KEY["description_html"]] = (
            generated_content.get("description_html") or
            f"<h2>{html.escape(name)} Property Overview</h2><p>{html.escape(summary)}</p>"
        )

    if withheld.intersection(_PRICE_WIX_FIELDS):
        # A withheld amount is not stated in the price fields or in a section.
        price_range = ""
    elif rental:
        price_range = wix_content.rental_listing.format_monthly_rent(
            structured.get("rental_price"),
        ) or ""
    else:
        price_range = str(
            wix_content.listed_price_display(structured)
            or structured.get("price_range")
            or development.get("price_range")
            or ""
        ).strip()
    if price_range:
        fields[WIX_FIELD_BY_KEY["price"]] = price_range
        fields[WIX_FIELD_BY_KEY["price_range"]] = price_range

    for key, value in (
        ("location", location),
        ("zone", dev.get("zone") or development.get("zone")),
    ):
        if value not in (None, ""):
            fields[WIX_FIELD_BY_KEY[key]] = str(value).strip()

    raw_type = "Rental" if rental else (dev.get("listing_type") or structured.get("listing_type"))
    if not raw_type:
        raw_status = str(dev.get("status") or development.get("status") or "").strip()
        raw_type = raw_status if raw_status.casefold() in {
            "resale", "re-sale", "presale", "pre-sale", "pre sale", "rental", "rent",
        } else None
    # A listing with no presale/resale/rental category is a presale by house
    # convention, so the CMS item always carries a usable type.
    resolved_type = normalize.resolve_listing_type(
        raw_type, default=config.DEFAULT_LISTING_TYPE)
    if resolved_type:
        fields[WIX_FIELD_BY_KEY["listing_type"]] = resolved_type

    housing_type = dev.get("property_type") or development.get("property_type")
    if not housing_type and rental:
        housing_type = rental_listing.extract_rental_property_type(dev, db.get_documents(slug))
    if housing_type:
        fields[WIX_FIELD_BY_KEY["housing_type"]] = [str(housing_type).strip()]

    unit_types = _unit_type_values(structured.get("unit_types"))
    bedrooms = []
    typed_bedrooms = False
    for key in ("bedrooms_min", "bedrooms_max"):
        try:
            count = int(structured.get(key))
        except (TypeError, ValueError):
            continue
        if 0 <= count <= 20:
            bedrooms.append(count)
            typed_bedrooms = True
    if not typed_bedrooms:
        for unit_type in unit_types:
            bedrooms.extend(int(match) for match in re.findall(
                r"(?i)\b(\d+)\s*[- ]?\s*(?:bed(?:room)?s?|rec[aá]maras?)\b", unit_type,
            ))
            bedrooms.extend(int(match) for match in re.findall(
                r"(?i)\bconvertible\s+(?:to|into)\s+(\d+)\b", unit_type,
            ))
    has_studio_layout = rental and any(
        re.search(r"(?i)\bstudios?\b", value) for value in unit_types
    )
    if has_studio_layout and "bed" not in withheld:
        fields[WIX_FIELD_BY_KEY["bedrooms"]] = "Studio"
    elif bedrooms and "bed" not in withheld:
        low, high = min(bedrooms), max(bedrooms)
        fields[WIX_FIELD_BY_KEY["bedrooms"]] = str(low) if low == high else f"{low}-{high}"
    else:
        fields[WIX_FIELD_BY_KEY["bedrooms"]] = None

    bathrooms = structured.get("bathrooms")
    if bathrooms is None:
        bathrooms = dev.get("bathrooms")
    detail_text = str(structured.get("description") or development.get("summary") or "")
    if bathrooms is None and "bath" not in withheld:
        match = re.search(r"(?i)\b(\d+(?:\.\d+)?)\s*(?:full\s*)?(?:bathrooms?|baths?)\b", detail_text)
        bathrooms = match.group(1) if match else None
    fields[WIX_FIELD_BY_KEY["bathrooms"]] = (
        str(bathrooms) if bathrooms is not None and "bath" not in withheld else None
    )

    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenities = [item.strip() for item in amenities.split(",") if item.strip()]
    rich_sections = []
    if generated_content.get("amenities_html"):
        rich_sections.append(generated_content["amenities_html"])
    elif isinstance(amenities, list) and amenities:
        rich_sections.append("<h2>Amenities</h2><ul>" + "".join(
            f"<li>{html.escape(str(item))}</li>" for item in amenities if str(item).strip()
        ) + "</ul>")
    if not generated_content.get("amenities_html"):
        if unit_types:
            rich_sections.append("<h2>Available layouts</h2>" + "".join(
                _html_block("p", value) for value in unit_types
            ))
        min_size = structured.get("size_m2_min", payload.get("size_m2_min"))
        max_size = structured.get("size_m2_max", payload.get("size_m2_max"))
        if "builtArea" not in withheld and (min_size is not None or max_size is not None):
            size_text = (f"{min_size}–{max_size} m²" if min_size is not None and max_size is not None
                         and min_size != max_size else f"{min_size if min_size is not None else max_size} m²")
            rich_sections.append("<h2>Built area</h2>" + _html_block("p", size_text))
        min_lot = structured.get("lot_area_m2_min", payload.get("lot_area_m2_min"))
        max_lot = structured.get("lot_area_m2_max", payload.get("lot_area_m2_max"))
        if "lotArea" not in withheld and (min_lot is not None or max_lot is not None):
            lot_text = (f"{min_lot}–{max_lot} m²" if min_lot is not None and max_lot is not None
                        and min_lot != max_lot else f"{min_lot if min_lot is not None else max_lot} m²")
            rich_sections.append("<h2>Lot area</h2>" + _html_block("p", lot_text))
        if price_range:
            price_heading = "Monthly rent" if rental else "Current price range"
            rich_sections.append(f"<h2>{price_heading}</h2>" + _html_block("p", price_range))
    financing = structured.get("financing_plan")
    if financing:
        rich_sections.append("<h2>Financing</h2>" + _html_block("p", financing))
    source_links = [] if rental else _public_document_links(dev, payload)
    # The brochure is a call to action, not a source citation: it is appended to
    # whatever body the writer produced, so it survives when `amenities_html` is
    # supplied. The previous version built the links into `rich_sections` and then
    # discarded the whole list whenever generated content existed, which is why a
    # listing with six PDFs in its payload published none of them.
    amenities_html = generated_content.get("amenities_html") or "".join(rich_sections)
    if source_links:
        amenities_html += "<h2>Brochure</h2><ul>" + "".join(
            f'<li><a href="{html.escape(item["url"], quote=True)}" target="_blank" rel="noopener">'
            f'{html.escape(item["name"])}</a></li>' for item in source_links
        ) + "</ul>"
    fact_structured = dict(structured)
    for key in (
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "bedrooms_min", "bedrooms_max", "bathrooms", "garage_spaces",
    ):
        if fact_structured.get(key) is None and payload.get(key) is not None:
            fact_structured[key] = payload[key]
    # The fact bullets are a second route to the same number, so a withheld fact
    # is removed from them too (`unit_types` is the studio-layout claim, i.e. a
    # bedroom count of zero).
    for keys, withheld_key in (
        (("size_m2_min", "size_m2_max"), "builtArea"),
        (("lot_area_m2_min", "lot_area_m2_max"), "lotArea"),
        (("bedrooms_min", "bedrooms_max", "unit_types"), "bed"),
        (("bathrooms",), "bath"),
    ):
        if withheld_key in withheld:
            for key in keys:
                fact_structured.pop(key, None)
    # Investment/ROI analysis belongs to CasaMigo, not the Wix listing.
    amenities_html = wix_content.ensure_property_fact_bullets(
        amenities_html, fact_structured, include_financial=False,
    )
    if amenities_html:
        fields[WIX_FIELD_BY_KEY["amenities_html"]] = amenities_html

    lat, lng = dev.get("gmaps_lat"), dev.get("gmaps_lng")
    address = dev.get("gmaps_formatted_address")
    if address or (lat is not None and lng is not None):
        address_data = {}
        if address:
            address_data["formatted"] = str(address)
        if lat is not None and lng is not None:
            address_data["location"] = {"latitude": lat, "longitude": lng}
        fields[WIX_FIELD_BY_KEY["address"]] = address_data

    clearable_property_facts = {
        WIX_FIELD_BY_KEY["bedrooms"], WIX_FIELD_BY_KEY["bathrooms"],
    }
    return _without_omitted({
        key: value for key, value in fields.items()
        if value not in (None, "", [], {}) or key in clearable_property_facts
    }, omitted, legacy=True)


def _city_slug(value: object) -> str:
    """The Headless collection stores cities as kebab slugs (`playa-del-carmen`)."""
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").casefold()).strip("-")


# A fact the review withheld must not reach the item by any route. The field map
# derives some values from a second source — bedroom counts out of unit-type
# prose, a neighbourhood out of the row's zone — so suppression has to happen on
# the produced fields, not only on the payload.
_PRICE_WIX_FIELDS = (
    "priceFrom", "priceTo", "priceNote", "priceShape", "price", "priceRange",
    "priceHistory", "priceOnRequest",
)
_OMITTED_WIX_FIELDS = {
    "bedrooms_min": ("bedsFrom", "bedsTo"),
    "bedrooms_max": ("bedsFrom", "bedsTo"),
    "bathrooms": ("baths",),
    "size_m2_min": ("builtArea",),
    "size_m2_max": ("builtArea",),
    "lot_area_m2_min": ("lotArea",),
    "lot_area_m2_max": ("lotArea",),
    # The reviewer's own names for a range it cannot address bound by bound. The
    # review expands them before it records an omission; a caller that passes the
    # decision's spelling straight through is answered the same way here.
    "area": ("builtArea", "lotArea"),
    "areas": ("builtArea", "lotArea"),
    "lot_area": ("lotArea",),
    "lot_area_m2": ("lotArea",),
    "zone": ("neighbourhood",),
    "region": ("neighbourhood", "city"),
    "neighbourhood": ("neighbourhood",),
    "location": ("neighbourhood", "city"),
    # No listing field carries the delivery state today; naming it keeps a future
    # one from delivering what the review withheld.
    "delivery": ("delivery",),
    "price": _PRICE_WIX_FIELDS,
    "price_range": _PRICE_WIX_FIELDS,
    "currency": _PRICE_WIX_FIELDS,
}
# The retired Editor collection names the same facts differently. Its keys are
# added only for that target, because writing `bed` or `location1` to the
# Headless `Listings` collection names columns it does not have.
_OMITTED_LEGACY_FIELDS = {
    "bedrooms_min": ("bed",),
    "bedrooms_max": ("bed",),
    "bathrooms": ("bath",),
    "zone": ("location1",),
    "region": ("location1",),
    "neighbourhood": ("location1",),
    "location": ("location",),
}


def _canonical_omitted(name: object) -> str:
    """A review field name in the vocabulary this map answers.

    Mirrors `dispute_corrections.canonical_field_name` — an adapter does not import
    the reviewer — so `structured.zone`, `development.zone` and `payload.zone`
    are one name here exactly as they are there.
    """
    text = str(name or "").strip().casefold()
    changed = True
    while changed:
        changed = False
        for prefix in ("structured.", "development.", "payload."):
            if text.startswith(prefix):
                text = text[len(prefix):]
                changed = True
    return text.strip().replace(" ", "_")


def _omitted_wix_fields(omitted, *, legacy: bool = False) -> set[str]:
    """The delivered fields a set of review omissions suppresses."""
    if isinstance(omitted, str):
        omitted = [omitted]
    names = {_canonical_omitted(name) for name in (omitted or ())}
    names.discard("")
    suppressed: set[str] = set()
    for name in names:
        suppressed.update(_OMITTED_WIX_FIELDS.get(name, ()))
        if legacy:
            suppressed.update(_OMITTED_LEGACY_FIELDS.get(name, ()))
    return suppressed


def _without_omitted(fields: dict, omitted, *, legacy: bool = False) -> dict:
    """Drop every field a review withheld, including a re-derived one.

    An explicit `None` on a withheld field is kept: that is the clear the legacy
    map sends for a property fact it no longer states, and dropping the key would
    leave the previous value on the item instead.
    """
    suppressed = _omitted_wix_fields(omitted, legacy=legacy)
    if not suppressed:
        return fields
    result = {key: value for key, value in fields.items()
              if key not in suppressed or value is None}
    if suppressed.intersection(_PRICE_WIX_FIELDS):
        # A withheld amount is price-on-request, never the previous figure.
        result["priceOnRequest"] = True
    return result


# The recorded per-m² series and unit counts are keyed by DB column
# (`price_2_bed`); the page reads the canonical unit type (`2_bed`).
_UNIT_TYPE_BY_COLUMN = {column: unit for unit, column in db.UNIT_TYPE_TO_COL.items()}


def _unit_type_key(key: object) -> str:
    return _UNIT_TYPE_BY_COLUMN.get(str(key), str(key))


def _per_sqm_in_currency(point: dict, display_currency: str) -> float | None:
    """A per-m² figure expressed in the currency the listing shows its price in."""
    if display_currency == "USD":
        value = point.get("usd")
    elif str(point.get("currency") or "").upper() == display_currency:
        value = point.get("value")
    else:
        value = None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _point_day(entry: dict) -> str:
    """The day a history point is dated by: its sheet, else its approval."""
    return str(entry.get("date") or entry.get("sheet_date")
               or entry.get("approved_at") or "")[:10]


def _price_history_field(history: dict, display_currency: str) -> str:
    """Compact JSON for the `priceHistory` TEXT field, or "" when not eligible.

    Only computed points are charted, and a chart needs at least two points that
    can actually be compared: `displayable_points` counts the points sharing a
    typology that rests on enough units in both. Each point is dated by its
    price list, carries the per-m² figure for each qualifying typology (whole
    units, in the listing's display currency) and the unit counts the sheet
    stated for those typologies. No prose: the page decides how to label it.
    """
    if (history.get("displayable_points") or 0) < 2:
        return ""
    currency = str(display_currency or "USD").upper()
    # The per-typology series is the only place the per-m² values survive; the
    # point list carries the dates and unit counts. summary() already keeps only
    # typologies resting on enough units in at least two points.
    per_point: dict[str, dict[str, int]] = {}
    for typology, entries in (history.get("per_sqm") or {}).items():
        for entry in entries or []:
            date = _point_day(entry)
            value = _per_sqm_in_currency(entry, currency)
            if not date or value is None:
                continue
            per_point.setdefault(date, {})[_unit_type_key(typology)] = int(round(value))
    points: dict[str, dict] = {}
    for row in history.get("history") or []:
        date = _point_day(row)
        per_sqm = per_point.get(date) or {}
        if not date or not per_sqm:
            continue
        units = {
            _unit_type_key(key): int(count)
            for key, count in (row.get("unit_counts") or {}).items()
            if isinstance(count, (int, float))
            and _unit_type_key(key) in per_sqm
        }
        points[date] = {
            "date": date,
            "perSqm": dict(sorted(per_sqm.items())),
            "units": dict(sorted(units.items())),
        }
    if len(points) < 2:
        return ""
    field = {
        "currency": currency,
        "points": [points[date] for date in sorted(points)],
        "changePct": history.get("change_pct"),
        "comparedTypologies": int(history.get("compared_typologies") or 0),
    }
    return json.dumps(field, separators=(",", ":"), sort_keys=True)


def _delivered_price(price: dict) -> dict:
    """The amounts and note text a listing delivers, from the typed fact alone.

    ``exact`` → one `priceFrom`; ``from`` → `priceFrom` plus a qualifier;
    ``range`` → `priceFrom` + `priceTo`; ``on_request`` → no amount and the
    reason. The qualifier is produced in both languages (`note_en`/`note_es`)
    from the delivered amounts, so a translator never has to re-derive them. A
    `unit` subject keeps the currency its asking price states (the
    price is the contract); a development keeps the collection's USD display
    convention and is converted, so a numeric field never contradicts the note's
    currency. An amount that cannot be delivered in a stated currency is
    withheld rather than guessed.
    """
    price = price if isinstance(price, dict) else {}
    shape = str(price.get("shape") or "unknown")
    currency = str(price.get("currency") or "").strip().upper() or None
    delivered = {
        "shape": shape, "currency": None, "amount_min": None, "amount_max": None,
        "note_en": "", "note_es": "", "reason": price.get("reason"),
    }
    if shape in {"on_request", "unknown"}:
        delivered["reason"] = price.get("reason") or (
            "the source does not state a price for this listing")
        return delivered
    low = price.get("amount_min", price.get("min"))
    high = price.get("amount_max", price.get("max"))
    try:
        low = float(low) if low is not None else None
        high = float(high) if high is not None else None
    except (TypeError, ValueError):
        low = high = None
    if low is None:
        delivered["shape"] = "on_request"
        delivered["reason"] = "the price observation carries no amount"
        return delivered
    if high is None:
        high = low
    # Owner D1 (2026-12-22): currency is never a blocker. A unit and a
    # development alike are shown in the collection's USD convention, converted
    # with the daily fx-rates Worker rate; the record keeps the stated currency.
    if not currency:
        delivered["shape"] = "on_request"
        delivered["reason"] = "the stated price does not name its currency"
        return delivered
    converted_low = currency_module.convert(low, currency, "USD")
    converted_high = currency_module.convert(high, currency, "USD")
    if converted_low is None or converted_high is None:
        delivered["shape"] = "on_request"
        delivered["reason"] = "the price could not be converted to USD"
        return delivered
    # Whole dollars: a converted figure carries cents that read as false
    # precision on a listing page and in the card price string.
    low, high = round(float(converted_low)), round(float(converted_high))
    delivered["currency"] = "USD"
    # A `from` price has one amount and a qualifier; a range that collapsed to
    # one amount is exact, not a range with equal bounds.
    delivered["shape"] = ("exact" if shape == "range" and low == high else shape)
    if delivered["shape"] == "exact":
        high = low
    delivered["amount_min"] = float(low)
    delivered["amount_max"] = float(high)
    delivered["note_en"] = facts.price_note(
        {**price, "shape": delivered["shape"]}, low, high,
        delivered["currency"], locale="en",
    ) or ""
    delivered["note_es"] = facts.price_note(
        {**price, "shape": delivered["shape"]}, low, high,
        delivered["currency"], locale="es",
    ) or ""
    return delivered


def _payload_subject_kind(payload: dict) -> str:
    """What the payload's listing is selling: a development or one unit."""
    structured = (payload or {}).get("structured") or {}
    kind = str(structured.get("subject_kind")
               or (structured.get("price") or {}).get("subject_kind")
               or "development").strip().casefold()
    return kind if kind in {"development", "unit"} else "development"


def _price_currency_pin(payload: dict, fields: dict) -> dict:
    """The currency a unit's asking price states, which the pin must follow.

    Identity pinning deliberately keeps the currency a live item already has
    (`_pinned_identity`), because deriving it from a *converted* catalogue value
    rewrote 128 prices (§5.6). A unit's price is not converted: it is the amount
    its operator stated, in the currency they stated, so the pin follows it.
    """
    # Owner D1 (2026-12-22): a unit's price is converted like any other, so
    # the row's pinned currency never moves.
    return {}


def _freshness_for(slug: str, price: dict, *, subject_kind: str) -> dict:
    """The freshness state, dated by the fact the page states.

    The documents decide the state. A *unit's* asking price is itself dated
    evidence — its operator stated it on a date — so when that date is newer than
    the newest document the state moves with it: an AAK G01 page must not keep
    quoting the project's April price-list date beside its October price. An
    expired source stays expired: a newer price never revives a listing whose
    source stopped being shared.
    """
    state = freshness_module.state_for(slug)
    if subject_kind != "unit" or state.get("state") == freshness_module.EXPIRED:
        return state
    fact_date = str((price or {}).get("observed_at") or "")[:10]
    if not fact_date or (state.get("as_of") or "") >= fact_date:
        return state
    return {**state, "state": freshness_module.state_from_date(fact_date),
            "as_of": fact_date}


_NOT_GIVEN = object()


def _listing_confidence_fields(slug: str, *, today=None, shown_price=_NOT_GIVEN) -> dict:
    """The code-computed confidence columns for one listing row.

    The facts are the projection's (`ingestion_projection.project_listing`), so
    the level and reasons are the same D2 score the Atlas item carries. This is
    an ordinary fact map field: written on create and update, never identity or
    prose. A rental or a development whose projection fails simply has no badge.
    """
    from . import ingestion_projection

    try:
        projected = ingestion_projection.project_listing(slug, 1, today=today)
    except Exception:  # noqa: BLE001 - a failure here must not break the map
        log.debug("listing confidence unavailable for %s", slug, exc_info=True)
        return {}
    item = projected.get("item") if isinstance(projected, dict) else {}
    facts = item.get("facts") if isinstance(item, dict) else {}
    if not isinstance(facts, dict) or not facts:
        return {}
    if shown_price is not _NOT_GIVEN:
        # The badge judges the price this row shows (a unit's stated asking
        # price, or price on request), not only the project's price list.
        price = dict(facts.get("price") or {})
        price["from"] = shown_price
        facts = {**facts, "price": price}
    confidence = ingestion_projection.listing_confidence(facts, today=today)
    projected_reasons = (facts.get("confidence") or {}).get("reasons") or []
    if projected_reasons[:1] == [ingestion_projection.SOURCE_EXPIRED_REASON]:
        confidence = ingestion_projection.expired_confidence(confidence)
    out: dict = {}
    level = str(confidence.get("level") or "").strip()
    if level:
        out["confidence"] = level
    reasons = [str(reason).strip() for reason in (confidence.get("reasons") or [])
               if str(reason).strip()]
    reasons_es = [str(reason).strip() for reason in (confidence.get("reasonsEs") or [])
                  if str(reason).strip()]
    if reasons:
        out["confidenceReasons"] = reasons
    if reasons_es:
        out["confidenceReasonsEs"] = reasons_es
    return out


def build_listings_fields(dev: dict, payload: dict | None = None, *,
                 generated_content: dict | None = None,
                 omitted=None) -> dict:
    """Map the canonical MCP payload to the Headless `Listings` collection.

    This is the Wix adapter's field map and it is a shape change only: every
    value comes from `structured` or `price_per_sqm` as given, through the
    documented helpers (`usd_price` for the number, `usd_price_display` for the
    display form). Nothing is re-derived here.

    Missing facts are omitted rather than guessed, so an update preserves Wix-only
    content and a thin listing renders an empty state instead of a wrong value.
    """
    payload = payload if isinstance(payload, dict) else catalog.build_payload(dev)
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = wix_content.is_rental_listing(dev, structured)
    generated_content = generated_content or {}
    canonical_name = str(dev.get("name") or dev.get("slug") or "").strip()
    location = str(dev.get("location") or development.get("location") or "").strip()
    slug = str(dev.get("slug") or "").strip()
    if not canonical_name or not slug:
        raise ValueError("development name and slug are required for Wix sync")
    name = (rental_listing.extract_rental_property_name(
        dev, db.get_documents(slug),
    ) if rental else canonical_name)

    # The live route is `/<name>---<city>`; a changed slug creates a second item
    # and orphans the first.
    wix_slug = f"{canonical_name} - {location}" if location else canonical_name
    wix_slug = wix_slug.lower().replace(" - ", "---").replace(" ", "-")
    wix_slug = re.sub(r"[^a-z0-9-]", "", wix_slug)
    if rental:
        wix_slug = f"{wix_slug}-rental"

    fields: dict = {
        "title": name,
        "slug": wix_slug,
        "city": _city_slug(location),
        # Owner D3 (2026-12-22): a row created by the drip stays hidden until
        # go-live. An update keeps the live row's own publish state, pinned in
        # `resolve_update`, so this default never publishes an existing draft
        # and never hides a live row.
        "published": False,
    }
    if dev.get("zone") or development.get("zone"):
        fields["neighbourhood"] = str(dev.get("zone") or development.get("zone")).strip()

    # ── price ────────────────────────────────────────────────────────────────
    # Every price field is projected from the one typed fact (S11): its amount,
    # its currency, its shape. Nothing here re-reads `price_range`. Sale prices
    # are stated in USD by this collection, so a development is converted; a
    # unit's asking price is a contract and keeps the currency it states.
    # Rentals stay in their own currency per month.
    subject_kind = str(structured.get("subject_kind")
                       or (structured.get("price") or {}).get("subject_kind")
                       or db.subject_identity(dev).get("subject_kind")
                       or "development")
    price_fact = facts.structured_price(structured, subject_kind=subject_kind)
    delivered_price: dict = {}
    price_display = ""
    if rental:
        rent = structured.get("rental_price")
        fields["currency"] = str(
            (rent or {}).get("currency") or structured.get("currency") or "MXN"
        ).upper() if isinstance(rent, dict) else str(structured.get("currency") or "MXN").upper()
        if isinstance(rent, dict):
            if rent.get("amount") is not None:
                fields["priceFrom"] = float(rent["amount"])
            if rent.get("amount_max") is not None and rent.get("amount_max") != rent.get("amount"):
                fields["priceTo"] = float(rent["amount_max"])
        fields["pricePeriod"] = "month"
        price_display = (
            wix_content.rental_listing.format_monthly_rent(structured.get("rental_price"))
        ) or ""
    else:
        delivered_price = _delivered_price(price_fact)
        fields["currency"] = delivered_price.get("currency") or "USD"
        fields["pricePeriod"] = "total"
        if delivered_price.get("amount_min") is not None:
            fields["priceFrom"] = float(delivered_price["amount_min"])
        if (delivered_price.get("amount_max") is not None
                and delivered_price["amount_max"] != delivered_price["amount_min"]):
            fields["priceTo"] = float(delivered_price["amount_max"])
        # The shape travels as data beside the amounts, so the site can say
        # "From"/"Desde" from the typed fact instead of re-reading prose. Without
        # it a `from` price reads as one exact asking price (`acacia`).
        if delivered_price.get("shape"):
            fields["priceShape"] = str(delivered_price["shape"])
        price_display = delivered_price.get("note_en") or ""
    # ── freshness ────────────────────────────────────────────────────────────
    # A price is a present-tense claim (docs/ARCHITECTURE.md §4.2).
    # When the evidence is expired the listing says so instead of asserting a
    # figure nobody can stand behind, and the reason is never guessed: we can
    # prove a source stopped being shared, not why.
    #
    # The freshness statement is its own pair of fields, `notice` / `noticeEs`,
    # rendered as a call to action ("no recent information, contact us for an
    # update"). It used to be appended to `priceNote`, which is English-only and
    # printed under the price on the Spanish page too, and it was never the
    # `warning` band: that band is titled "Buyer beware", and an old price list is
    # not a reason to warn anyone about a developer.
    freshness = _freshness_for(slug, price_fact, subject_kind=subject_kind)
    notice = freshness_module.notice(freshness)
    fields["notice"] = notice.get("en", "")
    fields["noticeEs"] = notice.get("es", "")
    if freshness["state"] == freshness_module.EXPIRED:
        fields["priceOnRequest"] = True
        # A withdrawn amount is not an exact asking price: the shape states what
        # the item now delivers, so nothing renders a qualifier for no figure.
        fields["priceShape"] = "on_request"
        for stale in ("priceFrom", "priceTo"):
            fields.pop(stale, None)
        fields["priceNote"] = ""
    else:
        fields["priceOnRequest"] = "priceFrom" not in fields
        # The qualifier is delivered with the amount it qualifies: both come
        # from the same fact, so a note can never state a different currency or
        # shape than the numeric fields.
        if price_display:
            fields["priceNote"] = price_display

    # ── price history ────────────────────────────────────────────────────────
    # History is a reading of approvals, so it stays current without republishing
    # (catalog `_apply_price_history`). It is charted only when two computed points
    # exist to compare, and never when freshness has withdrawn the price: the last
    # point is the same figure the listing just refused to state.
    history = development.get("price_history") or {}
    if freshness["state"] != freshness_module.EXPIRED:
        encoded_history = _price_history_field(history, fields.get("currency") or "USD")
        if encoded_history:
            fields["priceHistory"] = encoded_history

    # ── classification ───────────────────────────────────────────────────────
    raw_type = "Rental" if rental else (dev.get("listing_type") or structured.get("listing_type"))
    if not raw_type:
        raw_status = str(dev.get("status") or development.get("status") or "").strip()
        raw_type = raw_status if raw_status.casefold() in {
            "resale", "re-sale", "presale", "pre-sale", "pre sale", "rental", "rent",
            "for-sale", "forsale", "completed",
        } else None
    resolved_type = normalize.resolve_listing_type(
        raw_type, default=config.DEFAULT_LISTING_TYPE) or ""
    # House convention: a listing with no presale/resale/rental category is a
    # presale. A resale is the exception and is stated.
    # Compare the resolved category exactly: "presale" contains "resale" as a
    # substring, which quietly labelled every presale as a resale.
    #
    # `ForSale` is a real third class, not a synonym for presale: the building is
    # finished and the developer is selling its own unsold units. The site already
    # renders that state (`for-sale`), so collapsing it into `presale` loses the
    # one distinction a buyer of a completed unit cares about.
    category = resolved_type.casefold().replace("-", "").replace(" ", "")
    fields["saleStatus"] = (
        "for-rent" if rental else
        "resale" if category == "resale" else
        "for-sale" if category in {"forsale", "completed"} else
        "presale"
    )

    housing_type = dev.get("property_type") or development.get("property_type")
    if not housing_type and rental:
        housing_type = rental_listing.extract_rental_property_type(dev, db.get_documents(slug))
    if housing_type:
        types = _property_types(housing_type)
        if types:
            fields["propertyTypes"] = types

    # ── dimensions ───────────────────────────────────────────────────────────
    unit_types = _unit_type_values(structured.get("unit_types"))
    bedrooms: list[int] = []
    typed_bedrooms = False
    for key in ("bedrooms_min", "bedrooms_max"):
        try:
            count = int(structured.get(key))
        except (TypeError, ValueError):
            continue
        if 0 <= count <= 20:
            bedrooms.append(count)
            typed_bedrooms = True
    if not typed_bedrooms:
        for unit_type in unit_types:
            bedrooms.extend(int(match) for match in re.findall(
                r"(?i)\b(\d+)\s*[- ]?\s*(?:bed(?:room)?s?|rec[aá]maras?)\b", unit_type,
            ))
            bedrooms.extend(int(match) for match in re.findall(
                r"(?i)\bconvertible\s+(?:to|into)\s+(\d+)\b", unit_type,
            ))
    has_studio_layout = rental and any(
        re.search(r"(?i)\bstudios?\b", value) for value in unit_types
    )
    if has_studio_layout and not bedrooms:
        fields["bedsFrom"] = 0
    elif bedrooms:
        fields["bedsFrom"] = min(bedrooms)
        if max(bedrooms) != min(bedrooms):
            fields["bedsTo"] = max(bedrooms)

    bathrooms = structured.get("bathrooms")
    if bathrooms is None:
        bathrooms = dev.get("bathrooms")
    if bathrooms is None:
        detail_text = str(structured.get("description") or development.get("summary") or "")
        match = re.search(r"(?i)\b(\d+(?:\.\d+)?)\s*(?:full\s*)?(?:bathrooms?|baths?)\b", detail_text)
        bathrooms = match.group(1) if match else None
    if bathrooms is not None:
        try:
            fields["baths"] = float(bathrooms)
        except (TypeError, ValueError):
            pass

    min_size = structured.get("size_m2_min", payload.get("size_m2_min"))
    max_size = structured.get("size_m2_max", payload.get("size_m2_max"))
    built_area = max_size if max_size is not None else min_size
    if built_area is not None:
        fields["builtArea"] = float(built_area)

    # ── copy ─────────────────────────────────────────────────────────────────
    summary = str(structured.get("description") or development.get("summary") or "").strip()
    intro_html = generated_content.get("intro_html") or ""
    if intro_html:
        fields["summary"] = _plain_text(intro_html)[:600]
    elif summary:
        fields["summary"] = summary[:600]

    description_html = generated_content.get("description_html") or (
        f"<h2>{html.escape(name)} Property Overview</h2><p>{html.escape(summary)}</p>"
        if summary else ""
    )
    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenities = [item.strip() for item in amenities.split(",") if item.strip()]
    amenities_html = generated_content.get("amenities_html") or ""
    if not amenities_html and isinstance(amenities, list) and amenities:
        amenities_html = "<h2>Amenities</h2><ul>" + "".join(
            f"<li>{html.escape(str(item))}</li>" for item in amenities if str(item).strip()
        ) + "</ul>"
    body = "".join(part for part in (description_html, amenities_html) if part)
    if body:
        fields["description"] = body
    meta = generated_content.get("meta_description") or wix_content._seo_meta(
        dev, wix_content.legacy_source_payload(dev, payload),
    )
    if meta:
        fields["metaDescription"] = str(meta)[:160]

    # ── Spanish copy, on the row ─────────────────────────────────────────────
    # The Headless `Listings` collection carries row-level Spanish twins beside
    # the English columns — `titleEs`, `summaryEs`, `descriptionEs` (RICH_TEXT)
    # and `metaDescriptionEs`, alongside the `noticeEs`/`warningEs` pair — and
    # the site reads them straight off the collection. The Translation Manager
    # path cannot work on this project (no Multilingual schema; config.py), so
    # the frozen `es` bundle would otherwise be approved and then reach nothing.
    #
    # Only what the bundle carries is written. A block the copy gate withheld is
    # absent from the frozen bundle, and English is never substituted into a
    # `*Es` column: a Spanish field holding English words looks translated and
    # is worse than one that is empty. With no `es` at all this writes nothing,
    # so the field map is byte-identical to the English-only one.
    spanish = generated_content.get("es")
    if isinstance(spanish, dict) and any(
        str(spanish.get(key) or "").strip()
        for key in ("seo_title", "intro_html", "description_html",
                    "amenities_html", "meta_description")
    ):
        spanish_title = str(spanish.get("seo_title") or "").strip()
        # The listing name is the same noun in both languages; the English
        # marketing title is not, which is why it is never the fallback.
        fields["titleEs"] = spanish_title or name
        spanish_intro = spanish.get("intro_html") or ""
        if spanish_intro:
            # TEXT column: the same plain-text projection and cap as `summary`.
            fields["summaryEs"] = _plain_text(spanish_intro)[:600]
        spanish_description = spanish.get("description_html") or ""
        if spanish_description:
            # RICH_TEXT: the same composition as `description`, description then
            # amenities. An amenities list alone is not the Spanish overview, so
            # a withheld description is omitted rather than half-written.
            fields["descriptionEs"] = "".join(
                part for part in (spanish_description,
                                  spanish.get("amenities_html") or "")
                if part
            )
        spanish_meta = spanish.get("meta_description") or ""
        if spanish_meta:
            fields["metaDescriptionEs"] = str(spanish_meta)[:160]

    videos = payload.get("videos") or []
    if videos and isinstance(videos[0], dict) and videos[0].get("url"):
        fields["videoUrl"] = str(videos[0]["url"])

    # ── location ─────────────────────────────────────────────────────────────
    lat, lng = dev.get("gmaps_lat"), dev.get("gmaps_lng")
    if lat is not None and lng is not None:
        fields["latitude"] = float(lat)
        fields["longitude"] = float(lng)
    if dev.get("gmaps_formatted_address"):
        fields["address"] = str(dev["gmaps_formatted_address"])

    # ── developer ────────────────────────────────────────────────────────────
    # The collection had no developer field, so the one fact a buyer uses to judge
    # a building's track record never reached the site — even though 173
    # developments have a developer proven from a CV. `developer` is the display
    # name; `developerSlug` is the catalogue identity a future developer page can
    # link to without matching on a name.
    developer_name = str(
        development.get("developer")
        or structured.get("developer_name")
        or ""
    ).strip()
    if developer_name:
        fields["developer"] = developer_name
        evidence = development.get("developer_evidence") or {}
        if evidence.get("slug"):
            fields["developerSlug"] = str(evidence["slug"])

    # Source-stated delivery (`immediate` or a planned `YYYY-MM`); the site
    # words it per locale. A review that withheld `delivery` drops it below.
    from . import ingestion_projection
    if not rental:
        delivery = ingestion_projection.delivery_display(dev)
        if delivery:
            fields["delivery"] = delivery

    confidence_fields = _listing_confidence_fields(
        slug, shown_price=None if fields.get("priceOnRequest") else fields.get("priceFrom"))
    if confidence_fields:
        fields.update(confidence_fields)

    return _without_omitted(
        {key: value for key, value in fields.items()
         if value not in (None, "", [], {})},
        omitted if omitted is not None
        else (payload or {}).get("_review_omitted_fields"),
    )


def _field_mismatches(remote_item: dict, fields: dict) -> list[str]:
    """Stable fields Wix accepted but did not store as written.

    A 200 from the Data API is not proof that a field changed: measured
    2026-12-09, `one-laguna` and `suutuk` reported `updated`/`published` while
    their `metaDescription` still held the previous value. Compare the facts a
    buyer reads, not the HTTP status. Generated prose is deliberately excluded:
    a writer run can legitimately rewrite a sentence, and comparing it would turn
    a fresh page into a failed sync.
    """
    data = _item_data(remote_item or {})
    mismatched = []
    for key in ("title",):
        if key not in fields:
            continue
        if str(data.get(key) or "").strip() != str(fields[key] or "").strip():
            mismatched.append(key)
    # `builtArea` is a stable fact. `priceFrom`/`priceTo` are deliberately
    # frozen until the source price moves, and `metaDescription` is an SEO field
    # Wix does not always store on update; neither is a delivery gate.
    for key in ("builtArea", "bedrooms", "bathrooms"):
        if key not in fields:
            continue
        try:
            if float(data.get(key)) != float(fields[key]):
                mismatched.append(key)
        except (TypeError, ValueError):
            if str(data.get(key) or "") != str(fields[key] or ""):
                mismatched.append(key)
    return mismatched


def _plain_text(value: object) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def listing_field_map():
    """The field map for the configured listing target.

    The Editor project's `Recipes` collection is retired: the site renders the
    Headless project's typed `Listings` collection. `build_fields` stays as the
    legacy map so the Editor contract keeps its tests, and it is used only when no
    Headless project is configured.
    """
    return build_listings_fields if config.WIX_HEADLESS_ENABLED else build_fields


def sync_blockers(dev_slug: str) -> list[str]:
    blockers = [f"{key} is not configured" for key in missing_configuration()]
    dev = db.get_development(dev_slug)
    if not dev:
        return blockers + ["development does not exist"]
    if dev.get("lifecycle_state") != "active":
        blockers.append("development must be active before Wix sync")
    if expired_source_update(dev_slug):
        # The source stopped sharing (owner D4, 2026-12-22): the update that
        # says so must reach the live row, and it cannot wait for a source that
        # will not come back. A create stays blocked.
        return blockers
    if dev.get("data_state") != "current":
        blockers.append("current ingested catalog data is required")
    mapping = db.get_current_drive_mapping(dev_slug)
    if not mapping or mapping.get("mapping_state") != "verified" or mapping.get("folder_kind") != "development_root":
        blockers.append("a verified current Drive development-root mapping is required")
    return blockers


def expired_source_update(dev_slug: str) -> bool:
    """An existing live listing whose source has expired (`freshness`, D4).

    Any expiry counts, not only a folder that 404s: a source that no longer
    shares its documents, or one that never gave us a dated price list, is a
    listing the site must call expired, and that statement cannot wait for a
    mapping or a publication that will not come (owner, 2026-12-23).
    """
    state = freshness_module.state_for(dev_slug)
    if state.get("state") != freshness_module.EXPIRED:
        return False
    link = db.get_wix_link(dev_slug)
    return bool(link and is_listing_target(link)
                and str(link.get("link_state") or "") != "retired")


def preview(dev_slug: str) -> dict:
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    payload = _rental_payload(dev, catalog.build_payload(dev))
    generated_content = wix_content.get_or_generate(dev, payload)
    fields = listing_field_map()(dev, payload, generated_content=generated_content)
    link = db.get_wix_link(dev_slug)
    return {
        "dev_slug": dev_slug,
        "development_name": dev.get("name"),
        "configured": configured(),
        "configuration_missing": missing_configuration(),
        "can_sync": not sync_blockers(dev_slug),
        "blockers": sync_blockers(dev_slug),
        "action": "update" if is_listing_target(link) else "upsert",
        "linked_item_id": link.get("item_id") if link else None,
        "link_state": link.get("link_state") if link else None,
        "last_sync_status": link.get("last_sync_status") if link else None,
        "last_sync_error": link.get("last_sync_error") if link else None,
        "field_count": len(fields),
        "fields": fields,
        "content_generation": "legacy_writer_mcp_source_adapter",
        "media_images_available": len(payload.get("gallery") or []),
        "document_links_available": sum(
            len((payload.get("documents") or {}).get(kind) or [])
            for kind in ("primary", "secondary")
        ),
        "notes": [
            "Wix sync writes only supported non-empty fields; omitted data is preserved.",
            "The brochure is linked as an expiring signed URL; price lists and developer profiles are never linked because their facts are already extracted.",
            "Wix writes require Wix confirmation, or are queued after a verified "
            "Webflow listing publication; rentals are excluded from automatic sync.",
        ],
    }


def _headers() -> dict:
    if missing_configuration():
        raise WixSyncError("Wix sync is not configured: " + ", ".join(missing_configuration()))
    return {
        "Authorization": config.WIX_API_KEY,
        "wix-site-id": config.WIX_LISTINGS_SITE_ID,
        "Content-Type": "application/json",
    }


def _request(method, url: str, *, headers: dict, **kwargs) -> dict:
    try:
        response = method(url, headers=headers, timeout=30, **kwargs)
    except requests.RequestException as exc:
        raise WixSyncError(f"Wix request failed ({exc.__class__.__name__})") from exc
    if response.status_code >= 400:
        # Avoid echoing Wix response bodies: error payloads can contain account
        # or item details and are not needed for operator remediation.
        raise WixSyncError(
            f"Wix API returned HTTP {response.status_code}",
            status_code=response.status_code,
        )
    try:
        return response.json() if response.content else {}
    except (TypeError, ValueError) as exc:
        raise WixSyncError("Wix returned an unreadable response") from exc


def _image_uri(file_data: dict, title: str) -> str:
    media = file_data.get("media") or {}
    width = media.get("width") or file_data.get("width") or 1000
    height = media.get("height") or file_data.get("height") or 1000
    public_url = str(file_data.get("url") or "")
    system_filename = None
    if "media/" in public_url:
        system_filename = public_url.split("media/", 1)[1].split("/", 1)[0]
    if not system_filename:
        system_filename = file_data.get("id") if "." in str(file_data.get("id") or "") else file_data.get("fileName")
    if not system_filename:
        raise WixSyncError("Wix media import returned no usable file identifier")
    safe_title = quote(title.replace(" ", "_"), safe="-_.")
    if not re.search(r"\.[a-zA-Z0-9]{3,4}$", safe_title):
        extension = str(system_filename).rsplit(".", 1)[-1]
        safe_title += f".{extension}"
    return f"wix:image://v1/{system_filename}/{safe_title}#originWidth={width}&originHeight={height}"


def _fresh_media_url(image: dict, source_doc: dict | None) -> str:
    """Build a source URL that Wix can fetch right now.

    Payload gallery URLs are signed with a 24-hour expiry. Jobs may reuse a
    pinned payload days later, so importing its URL produces a failed media
    file (HTTP 410) and a broken image. Prefer a freshly signed URL for the
    local file; only fall back to the payload URL while its signature is valid.
    """
    local_path = str((source_doc or {}).get("local_path") or "").strip()
    if local_path:
        signed = links.make_document_url(local_path)
        if signed.startswith("http"):
            return signed
    url = str((image or {}).get("url") or "").strip()
    if not url:
        return ""
    expiry = re.search(r"[?&]exp=(\d+)", url)
    if expiry and int(expiry.group(1)) <= time.time() + 60:
        return ""
    return url


def _wait_for_wix_media(file_id: str, headers: dict,
                        timeout_seconds: int = 90) -> dict:
    """Wait until Wix has fetched and processed an imported image."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        response = _request(
            requests.get,
            f"{config.WIX_API_BASE}/site-media/v1/files/{file_id}",
            headers=headers,
        )
        file_data = response.get("file") or {}
        status = str(file_data.get("operationStatus") or "").upper()
        try:
            size = int(file_data.get("sizeInBytes") or 0)
        except (TypeError, ValueError):
            size = 0
        if status in {"READY", "COMPLETED"} and size > 0:
            return file_data
        if status in {"FAILED", "ERROR"}:
            raise WixSyncError(
                "Wix could not fetch or process a listing photo; refusing to write a broken image"
            )
        if time.monotonic() >= deadline:
            raise WixSyncError(
                "Wix did not finish importing a listing photo in time; refusing to write a broken image"
            )
        time.sleep(2)


def _import_wix_media(url: str, alt: str, folder_id: str,
                      headers: dict, *, attempts: int = 3) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        response = _request(
            requests.post,
            f"{config.WIX_API_BASE}/site-media/v1/files/import",
            headers=headers,
            json={"url": url, "displayName": alt[:100],
                  "parentFolderId": folder_id, "private": False},
        )
        file_data = response.get("file") or {}
        file_id = str(file_data.get("id") or "")
        if not file_data or not file_id:
            raise WixSyncError("Wix media import did not return a file")
        try:
            return _wait_for_wix_media(file_id, headers)
        except WixSyncError as exc:
            last_error = exc
            log.warning(
                "Wix media import attempt %d/%d failed for %r", attempt, attempts, alt,
            )
            if attempt < attempts:
                time.sleep(3)
    raise WixSyncError(
        f"Wix could not import listing photo {alt!r} after {attempts} attempts: {last_error}"
    )


def _wix_media_folder_name(dev: dict) -> str:
    """Use a verified/known parent project name for unit media when available."""
    explicit = str(dev.get("wix_media_folder_name") or "").strip()
    if explicit:
        return explicit[:1000]
    name = str(dev.get("name") or dev.get("slug") or "").strip()
    slug_parts = str(dev.get("slug") or "").split("-")
    # AAK G01 is a separate MCP unit, but its media belongs in the existing AAK
    # project folder. Resolve only an actual MCP parent whose name is a leading
    # word-boundary prefix of the unit name; otherwise use the development name.
    for end in range(len(slug_parts) - 1, 0, -1):
        parent = db.get_development("-".join(slug_parts[:end]))
        parent_name = str((parent or {}).get("name") or "").strip()
        if parent_name and name.casefold().startswith(parent_name.casefold() + " "):
            return parent_name[:1000]
    if not name:
        raise WixSyncError("a development name is required to create its Wix media folder")
    return name[:1000]


def _ensure_wix_media_folder(dev: dict, headers: dict) -> str:
    """Find or create one project folder under the site's Media Manager root.

    Finding and creating are one critical section across processes: two syncs
    of the same development used to both see no folder and both create one
    (Petrus, 2026-12-04), after which every later sync refused the duplicate.
    The catalog row lock serializes only these two Wix calls — never the
    uploads or generation that follow.
    """
    folder_name = _wix_media_folder_name(dev)
    try:
        with db.media_folder_lock(
            config.WIX_LISTINGS_SITE_ID, folder_name,
            wait_seconds=config.WIX_MEDIA_FOLDER_LOCK_WAIT_SECONDS,
        ):
            return _find_or_create_wix_media_folder(dev, headers, folder_name)
    except db.LockUnavailable as exc:
        raise WixSyncError(
            f"could not take the shared lock for Wix Media Manager folder "
            f"{folder_name!r}; nothing was created, try the sync again ({exc})"
        ) from exc


def _find_or_create_wix_media_folder(dev: dict, headers: dict,
                                     folder_name: str) -> str:
    response = _request(
        requests.post,
        f"{config.WIX_API_BASE}/site-media/v1/folders/search",
        headers=headers,
        json={"rootFolder": "MEDIA_ROOT", "search": folder_name,
              "paging": {"limit": 100}},
    )
    matches = _unique_media_folders([
        folder for folder in (response.get("folders") or [])
        if str(folder.get("displayName") or "").strip().casefold() == folder_name.casefold()
        and str(folder.get("parentFolderId") or "media-root") == "media-root"
        and str(folder.get("state") or "OK").upper() != "DELETED"
    ])
    if len(matches) > 1:
        matches = [_resolve_duplicate_media_folders(
            matches, headers,
            folder_name=folder_name,
            cached_file_ids=_cached_wix_media_file_ids(dev),
        )]
    if matches:
        folder_id = matches[0].get("id") or matches[0].get("_id")
        if folder_id:
            return str(folder_id)

    created = _request(
        requests.post,
        f"{config.WIX_API_BASE}/site-media/v1/folders",
        headers=headers,
        json={"displayName": folder_name, "parentFolderId": "media-root"},
    )
    folder = created.get("folder") or {}
    folder_id = folder.get("id") or folder.get("_id")
    if not folder_id:
        raise WixSyncError("Wix accepted the media-folder request without returning a folder ID")
    if str(folder.get("displayName") or folder_name).strip().casefold() != folder_name.casefold():
        raise WixSyncError("Wix returned an unexpected Media Manager folder name")
    return str(folder_id)


def _unique_media_folders(folders: list[dict]) -> list[dict]:
    """Drop repeated search hits, keeping the first appearance of each id."""
    seen: set[str] = set()
    result = []
    for folder in folders:
        folder_id = str(folder.get("id") or folder.get("_id") or "")
        if not folder_id or folder_id in seen:
            continue
        seen.add(folder_id)
        result.append(folder)
    return result


def _cached_wix_media_file_ids(dev: dict) -> set[str]:
    """Media file IDs this development's sync is about to reuse."""
    dev_slug = str(dev.get("slug") or "").strip()
    if not dev_slug:
        return set()
    result = set()
    for cached in db.list_wix_media_cache(
        dev_slug, site_id=config.WIX_LISTINGS_SITE_ID,
    ):
        file_data = cached.get("file") or {}
        file_id = file_data.get("id") or file_data.get("_id")
        if file_id:
            result.add(str(file_id))
    return result


def _list_wix_folder_files(folder_id: str, headers: dict) -> list[dict]:
    """Read every file directly inside one Media Manager folder."""
    files: list[dict] = []
    cursor = ""
    while True:
        params = {"parentFolderId": folder_id, "paging.limit": 100}
        if cursor:
            params["cursor"] = cursor
        response = _request(
            requests.get,
            f"{config.WIX_API_BASE}/site-media/v1/files",
            headers=headers,
            params=params,
        )
        batch = response.get("files") or []
        files.extend(batch)
        cursor = str(
            ((response.get("nextCursor") or {}).get("cursors") or {}).get("next") or ""
        )
        if not cursor or not batch:
            return files
        if len(files) > 10000:
            raise WixSyncError(
                "Wix returned too many files in one Media Manager folder to compare"
            )


def _media_folder_created_key(folder: dict) -> tuple:
    """Sort key for a folder's createdDate, oldest first; undated sorts last."""
    raw = str(folder.get("createdDate") or "").strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return (1, 0.0, raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (0, parsed.timestamp(), raw)


def _same_media_folder_created(left: dict, right: dict) -> bool:
    left_key = _media_folder_created_key(left)
    right_key = _media_folder_created_key(right)
    if left_key[0] != right_key[0]:
        return False
    if left_key[0] == 0:
        return left_key[1] == right_key[1]
    return left_key[2] == right_key[2]


def _resolve_duplicate_media_folders(matches: list[dict], headers: dict, *,
                                     folder_name: str,
                                     cached_file_ids: set[str] | None = None) -> dict:
    """Choose one of several root folders with the same display name.

    The code can decide this honestly without a human:
    1. the folder that already holds the cached files this sync will reuse, if
       exactly one does;
    2. otherwise the folder with the most files, ties broken by the oldest
       createdDate.
    Every duplicate id and the chosen id are logged once. Only two folders with
    the same file count and the same createdDate are genuinely
    indistinguishable, and only then does the sync raise. Nothing in Wix is
    renamed or deleted here.
    """
    cached = {str(file_id) for file_id in (cached_file_ids or set()) if file_id}
    inventories: dict[str, list[dict]] = {}
    for folder in matches:
        folder_id = str(folder.get("id") or folder.get("_id") or "")
        if folder_id:
            inventories[folder_id] = _list_wix_folder_files(folder_id, headers)
    duplicate_ids = [str(folder.get("id") or folder.get("_id") or "") for folder in matches]

    if cached:
        holding = [
            folder for folder in matches
            if cached & {
                str(file.get("id") or file.get("_id") or "")
                for file in inventories.get(
                    str(folder.get("id") or folder.get("_id") or ""), [],
                )
            }
        ]
        if len(holding) == 1:
            chosen = holding[0]
            chosen_id = str(chosen.get("id") or chosen.get("_id") or "")
            log.warning(
                "Multiple root Media Manager folders are named %r (ids: %s); "
                "using %s because it holds this sync's cached files",
                folder_name, ", ".join(duplicate_ids), chosen_id,
            )
            return chosen

    ranked = sorted(
        matches,
        key=lambda folder: (
            -len(inventories.get(str(folder.get("id") or folder.get("_id") or ""), [])),
            _media_folder_created_key(folder),
        ),
    )
    chosen = ranked[0]
    chosen_id = str(chosen.get("id") or chosen.get("_id") or "")
    chosen_files = inventories.get(chosen_id, [])
    indistinguishable = [
        folder for folder in matches
        if str(folder.get("id") or folder.get("_id") or "") != chosen_id
        and len(inventories.get(str(folder.get("id") or folder.get("_id") or ""), []))
        == len(chosen_files)
        and _same_media_folder_created(folder, chosen)
    ]
    if indistinguishable:
        log.warning(
            "Multiple root Media Manager folders are named %r and cannot be "
            "told apart (ids: %s; %d files each, created %s)",
            folder_name, ", ".join(duplicate_ids), len(chosen_files),
            str(chosen.get("createdDate") or "unknown"),
        )
        raise WixSyncError(
            f"multiple root Media Manager folders are named {folder_name!r} and "
            f"are indistinguishable ({', '.join(duplicate_ids)}); review Wix folders"
        )
    log.warning(
        "Multiple root Media Manager folders are named %r (ids: %s); using %s "
        "(%d files, created %s)",
        folder_name, ", ".join(duplicate_ids), chosen_id, len(chosen_files),
        str(chosen.get("createdDate") or "unknown"),
    )
    return chosen


def _move_wix_media_file(file_data: dict, folder_id: str, headers: dict) -> dict:
    """Move cached Media Manager files into the selected project folder."""
    if str(file_data.get("parentFolderId") or "media-root") == folder_id:
        return file_data
    file_id = file_data.get("id") or file_data.get("_id")
    if not file_id:
        raise WixSyncError("cached Wix media has no file ID and cannot be moved to its project folder")
    response = _request(
        requests.patch,
        f"{config.WIX_API_BASE}/site-media/v1/files/update-file-descriptor",
        headers=headers,
        json={
            "file": {"id": str(file_id), "parentFolderId": folder_id},
            "fieldMask": "parentFolderId",
        },
    )
    updated = response.get("file") or {}
    if str(updated.get("parentFolderId") or "") != folder_id:
        raise WixSyncError("Wix did not verify the media file's project-folder move")
    return {**file_data, **updated}


def _move_cached_project_media(dev_slug: str, folder_id: str, headers: dict) -> int:
    """Organize both selected and legacy cached listing photos under the project."""
    moved_count = 0
    for cached in db.list_wix_media_cache(dev_slug, site_id=config.WIX_LISTINGS_SITE_ID):
        file_data = cached.get("file") or {}
        if str(file_data.get("operationStatus") or "").upper() == "FAILED":
            continue
        moved = _move_wix_media_file(file_data, folder_id, headers)
        if moved == file_data:
            continue
        db.save_wix_media_cache(
            dev_slug, cached["source_key"], site_id=config.WIX_LISTINGS_SITE_ID,
            wix_image_uri=cached["wix_image_uri"], file_data=moved,
        )
        moved_count += 1
    return moved_count


def _gallery_items(dev: dict, payload: dict, headers: dict) -> list[dict]:
    images = payload.get("gallery") or []
    if not images:
        return []
    folder_id = _ensure_wix_media_folder(dev, headers)
    # Older syncs imported photos into media-root. Move every cached asset for
    # this development, not just today's curated selection, so the project
    # folder remains the durable home for the listing's complete photo set.
    _move_cached_project_media(dev["slug"], folder_id, headers)
    documents = db.get_documents(dev["slug"])
    by_name = {str(doc.get("drive_name") or ""): doc for doc in documents if doc.get("local_path")}
    result = []
    failed_media: list[str] = []
    for index, image in enumerate(images[:config.LISTING_GALLERY_IMAGE_LIMIT]):
        name = str(image.get("name") or "").strip()
        url = str(image.get("url") or "").strip()
        source_doc = by_name.get(name)
        source_key = str((source_doc or {}).get("drive_file_id") or (source_doc or {}).get("local_path") or "")
        if not url or not source_key:
            continue
        alt = str(image.get("caption") or name or f"{dev['name']} photo")
        cached = db.get_wix_media_cache(dev["slug"], source_key, site_id=config.WIX_LISTINGS_SITE_ID)
        file_data = {}
        image_uri = ""
        if cached and (cached.get("file") or {}).get("id"):
            try:
                file_data = _wait_for_wix_media(
                    str(cached["file"]["id"]), headers, timeout_seconds=20,
                )
                image_uri = str(cached.get("wix_image_uri") or "")
            except WixSyncError:
                log.warning(
                    "Discarding failed cached Wix media for %s (%s)", dev["slug"], name,
                )
                cached = None
        if not cached or not image_uri:
            source_url = _fresh_media_url(image, source_doc)
            if not source_url:
                log.warning(
                    "Skipping Wix photo %s for %s: source URL expired and no local file is available",
                    name, dev["slug"],
                )
                continue
            file_data = {}
            try:
                file_data = _import_wix_media(source_url, alt, folder_id, headers)
            except WixSyncError as exc:
                # One unimportable photo must not block a listing that has others.
                # The gallery is a selection, and a listing with nine good images
                # is publishable; refusing it leaves the page worse than a partial
                # gallery, and the failure is reported instead of hidden.
                log.warning("Skipping Wix photo %r for %s: %s", alt, dev["slug"], exc)
                failed_media.append(alt)
                continue
            image_uri = _image_uri(file_data, f"{dev['slug']}-{index + 1}")
            db.save_wix_media_cache(
                dev["slug"], source_key, site_id=config.WIX_LISTINGS_SITE_ID,
                wix_image_uri=image_uri, file_data=file_data,
            )
        else:
            moved = _move_wix_media_file(file_data, folder_id, headers)
            if moved != file_data:
                db.save_wix_media_cache(
                    dev["slug"], source_key, site_id=config.WIX_LISTINGS_SITE_ID,
                    wix_image_uri=image_uri, file_data=moved,
                )
        result.append({
            "type": "image", "src": image_uri, "title": "",
            "description": alt, "alt": alt,
            "slug": re.sub(r"[^a-zA-Z0-9]+", "-", f"{dev['slug']}-{index + 1}").strip("-").lower(),
            "settings": {},
        })
    if failed_media:
        log.warning(
            "%s: %d of %d Wix photos could not be imported (%s)",
            dev["slug"], len(failed_media), len(result) + len(failed_media),
            "; ".join(failed_media[:3]),
        )
    return result


def _split_wix_gallery(gallery: list[dict]) -> tuple[list[dict], list[dict]]:
    """Reserve the final three selected photos for Wix's lower gallery field.

    This mirrors the legacy Wix gallery layout: with ten photos the primary
    gallery receives seven and the bottom gallery receives three; with thirty,
    it receives twenty-seven and the bottom gallery still receives three.
    Short galleries of three or fewer remain wholly in the primary field.
    """
    if len(gallery) <= 3:
        return list(gallery), []
    return list(gallery[:-3]), list(gallery[-3:])


def _item_id(data: dict) -> str | None:
    for container in (data, data.get("dataItem") or {}, data.get("item") or {}):
        value = container.get("id") or container.get("_id")
        if value:
            return str(value)
    return None


def _item_data(data: dict) -> dict:
    item = data.get("dataItem") or data.get("item") or data
    return item.get("data") if isinstance(item.get("data"), dict) else {}


def _query_candidates(name: str, headers: dict, *, include_drafts: bool = True) -> list[dict]:
    request_body = {
        "dataCollectionId": config.WIX_LISTINGS_COLLECTION,
        "consistentRead": True,
        "query": {"filter": {"title": name}, "paging": {"limit": 100}},
    }
    if include_drafts:
        request_body["publishPluginOptions"] = {"includeDraftItems": True}
    response = _request(
        requests.post,
        f"{config.WIX_API_BASE}/wix-data/v2/items/query",
        headers=headers,
        json=request_body,
    )
    items = response.get("dataItems") or []
    exact = [
        item for item in items
        if str((_item_data(item)).get("title") or "").casefold() == name.casefold()
    ]
    deduped = {}
    for item in exact:
        item_id = _item_id(item)
        current = deduped.get(item_id)
        is_draft = str(_item_data(item).get("_publishStatus") or "").upper() == "DRAFT"
        current_is_draft = str(_item_data(current or {}).get("_publishStatus") or "").upper() == "DRAFT"
        if item_id and (current is None or (is_draft and not current_is_draft)):
            deduped[item_id] = item
    return list(deduped.values()) if deduped else exact


def _media_descriptor(uri: str, alt: str) -> dict | None:
    """A Headless media field value from a `wix:image://` URI.

    The collection's image fields hold objects, not URLs. The site's reader says
    so explicitly: a gallery is a list of objects because the detail view reads
    `src`, `alt` and `description` off each entry, and handing it bare strings
    made every entry resolve to nothing.
    """
    text = str(uri or "")
    if not text.startswith("wix:image://"):
        return None
    rest = text[len("wix:image://"):]
    head, _, fragment = rest.partition("#")
    parts = head.split("/")
    # v1/<id>/<name>
    if len(parts) < 3 or parts[0] != "v1":
        return None
    file_id, name = parts[1], "/".join(parts[2:])
    width = height = 0
    for pair in fragment.split("&"):
        key, _, value = pair.partition("=")
        if key == "originWidth":
            width = int(value or 0) if str(value).isdigit() else 0
        elif key == "originHeight":
            height = int(value or 0) if str(value).isdigit() else 0
    return {
        "id": file_id,
        "url": f"https://static.wixstatic.com/media/{file_id}",
        "uri": text,
        "filename": name,
        "width": width,
        "height": height,
        "altText": str(alt or name or "")[:1000],
    }


def _find_listings_item_by_slug(slug_value: str, headers: dict) -> dict | None:
    """Find a Headless listing by its slug.

    The typed collection carries a slug and the site routes on it, so it is the
    stable identity (docs/ARCHITECTURE.md §5.1). The Editor path had no such field and
    matched on a display title plus location, which cannot work against this
    schema.
    """
    response = _request(
        requests.post, f"{config.WIX_API_BASE}/wix-data/v2/items/query",
        headers=headers,
        json={
            "dataCollectionId": config.WIX_LISTINGS_COLLECTION,
            "query": {"filter": {"slug": {"$eq": slug_value}}, "paging": {"limit": 1}},
        },
    )
    items = response.get("dataItems") or []
    return items[0] if items else None


def _query_dev_candidates(dev: dict, headers: dict) -> list[dict]:
    """Find a rental by its original canonical title or the current display title."""
    names = [str(dev.get("name") or "").strip()]
    if wix_content.is_rental_listing(dev, {}):
        names.append(rental_listing.extract_rental_property_name(
            dev, db.get_documents(str(dev.get("slug") or "")),
        ))
    candidates, seen = [], set()
    for name in dict.fromkeys(value for value in names if value):
        for item in _query_candidates(name, headers):
            item_id = _item_id(item)
            identity = item_id or id(item)
            if identity not in seen:
                seen.add(identity)
                candidates.append(item)
    return candidates


def _select_candidate(items: list[dict], dev: dict) -> dict | None:
    if not items:
        return None
    rental = wix_content.is_rental_listing(dev, {})
    if rental:
        display_name = rental_listing.extract_rental_property_name(
            dev, db.get_documents(str(dev.get("slug") or "")),
        )
        expected = f"{display_name} for Rent"
    else:
        expected = f"{dev['name']} - {dev.get('location')}" if dev.get("location") else dev["name"]
    matches = [item for item in items if str(_item_data(item).get("title12") or "").casefold() == expected.casefold()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        location_matches = [item for item in matches
                            if str(_item_data(item).get("location") or "").strip().casefold()
                            == str(dev.get("location") or "").strip().casefold()]
        if len(location_matches) == 1:
            return location_matches[0]
        raise WixSyncError("multiple Wix items match this development; link the intended item for review")
    if len(items) == 1:
        item = items[0]
        if not dev.get("location"):
            return item
        remote_location = _item_data(item).get("location")
        if isinstance(remote_location, dict):
            remote_location = remote_location.get("formatted") or remote_location.get("city")
        if str(remote_location or "").strip().casefold() == str(dev["location"]).strip().casefold():
            return item
        raise WixSyncError(
            "a Wix item has the same title but its location cannot be safely matched; link it for review"
        )
    raise WixSyncError("multiple Wix items match this development; link the intended item for review")


def _find_item_by_id(item_id: str, headers: dict) -> dict | None:
    """Find a stored link across the collection's published and draft items."""
    url = f"{config.WIX_API_BASE}/wix-data/v2/items/query"
    offset = 0
    for _ in range(40):
        response = _request(
            requests.post, url, headers=headers,
            json={
                "dataCollectionId": config.WIX_LISTINGS_COLLECTION,
                "consistentRead": True,
                "publishPluginOptions": {"includeDraftItems": True},
                "query": {"paging": {"limit": 50, "offset": offset}},
            },
        )
        items = response.get("dataItems") or []
        for item in items:
            if _item_id(item) == item_id:
                return item
        if len(items) < 50:
            break
        offset += len(items)
    return None


def _read_linked_item(item_id: str, headers: dict, *,
                      require_identity: bool = False) -> dict:
    """Read exactly the linked item, never a candidate found by slug or title.

    The direct read is the identity check: the caller knows which item a live
    listing is, and a sync must not silently retarget another one. A 404 is
    recovered by the same-ID scan because Wix reports a draft item that way on
    some collections; anything else is a hard error.

    ``require_identity`` is the automatic-update rule: a response that does not
    carry the item's id is not proof this is the pinned item, so it fails closed
    instead of trusting the requested URL. The operator path keeps the older
    synthetic-id fallback.
    """
    try:
        response = _request(
            requests.get,
            f"{config.WIX_API_BASE}/wix-data/v2/items/{quote(item_id, safe='')}",
            headers=headers,
            params={"dataCollectionId": config.WIX_LISTINGS_COLLECTION,
                    "consistentRead": True},
        )
    except WixSyncError as exc:
        if exc.status_code != 404:
            raise
        item = _find_item_by_id(item_id, headers)
        if item is None:
            raise WixSyncError(
                "linked Wix item was not found; review the link before creating another"
            ) from exc
        return item
    item = response.get("dataItem") or response.get("item") or response
    if not _item_id(response):
        if require_identity:
            raise WixSyncError(
                "Wix did not identify the pinned item; refusing to update"
            )
        item = {"id": item_id, "data": _item_data(response)}
    return item


IDENTITY_FIELDS = ("slug", "city", "saleStatus", "currency")


def _fields_hash(fields: dict) -> str:
    """Hash of exactly what was sent, for the publication receipt."""
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# Which public field a frozen content bundle owns. `_pinned_copy` protects prose
# a writer produced for the live item from being replaced by a facts refresh; it
# must not protect it from the copy that was explicitly reviewed and approved for
# this revision. A key the bundle supplies is written; a key it does not supply
# stays pinned.
_CONTENT_OWNED_FIELDS = {
    "summary": ("intro_html", "description_html"),
    "description": ("description_html",),
    "metaDescription": ("meta_description",),
}


def _content_owned(pin: dict, generated_content: dict | None) -> dict:
    if not isinstance(generated_content, dict):
        return pin
    owned = set()
    for field, keys in _CONTENT_OWNED_FIELDS.items():
        if any(str(generated_content.get(key) or "").strip() for key in keys):
            owned.add(field)
    if not owned:
        return pin
    return {key: value for key, value in pin.items() if key not in owned}


def _pinned_copy(live_data: dict, fields: dict) -> dict:
    """Copy that is written by a writer, not by the facts.

    `summary`, `description` and `metaDescription` are sentences. The live item
    holds prose a writer produced for this listing; the catalog holds the
    developer's raw description and a generated fallback. Measured 2026-12-02:
    writing the catalog's version would replace the copy on 89 of the 138 live
    items a sync can match. So on update the live prose stands, exactly as it does
    for identity — a refresh may not silently rewrite what a reader is reading.
    """
    kept: dict = {}
    for key in ("summary", "description", "metaDescription"):
        live_value = live_data.get(key)
        if isinstance(live_value, str) and live_value.strip():
            kept[key] = live_value
    return kept


def _pinned_classification(live_data: dict) -> dict:
    """Which property-type pages the listing belongs to.

    `propertyTypes` is navigation, not a measurement: it decides which filters a
    listing appears in. The collection has its own vocabulary (condo, penthouse,
    beachfront, villa, house, studio, loft, commercial, land, townhouse) and the
    CRM speaks another ("Casas", "Town", "Apartment"). Aliasing across the two is a
    guess, and measured 2026-12-02 it would have moved 66 live items between
    filters — Akasha's live `condo` would have become `house` although its own
    summary calls it a condo development.
    """
    live_types = live_data.get("propertyTypes")
    if isinstance(live_types, list) and live_types:
        return {"propertyTypes": live_types}
    return {}


def _price_source_range(structured: dict, dev: dict) -> str:
    """The source-stated range a published USD price was derived from.

    Not the converted figure: that moves with the exchange rate. This is the
    developer's own words, so it only changes when the sheet changes.
    """
    return " ".join(str(
        structured.get("price_range") or dev.get("price_range") or ""
    ).split())


# Fields the catalogue facts own outright. When the facts omit one, the live
# value is cleared rather than kept (see the merge in `sync_development`).
# What an expired source's update writes when it has no approved publication
# (D4): the price it can no longer stand behind, the notice and the confidence.
EXPIRY_FIELDS = frozenset({
    "notice", "noticeEs", "priceOnRequest", "priceShape", "priceFrom", "priceTo",
    "priceNote", "priceHistory", "confidence", "confidenceReasons",
    "confidenceReasonsEs",
})

_FACT_OWNED_CLEARABLE = (
    "notice", "noticeEs", "priceNote", "priceFrom", "priceTo", "priceHistory",
    "priceShape",
    # A range that collapses to one value must clear its old upper bound;
    # otherwise a live item keeps `bedsTo=3` beside `bedsFrom=5` and the page
    # title reads "5-3 BR" (measured `baay`, `singular-dream`).
    "bedsFrom", "bedsTo", "baths",
    # The Spanish twins are written from the approved `es` bundle, so a revision
    # whose copy gate withheld a Spanish block must clear the value the previous
    # one wrote: a stale approved sentence is still not the current one.
    "titleEs", "summaryEs", "descriptionEs", "metaDescriptionEs",
)

# The Spanish twins exist on the Headless `Listings` collection only. The legacy
# Editor map keeps its own field names, so clearing by these would name a column
# the Editor collection may not have.
_SPANISH_TWIN_FIELDS = frozenset(
    {"titleEs", "summaryEs", "descriptionEs", "metaDescriptionEs"})


def _fact_owned_clearable() -> tuple:
    """The fields this target's write clears when the facts no longer carry them."""
    if config.WIX_HEADLESS_ENABLED:
        return _FACT_OWNED_CLEARABLE
    return tuple(key for key in _FACT_OWNED_CLEARABLE
                 if key not in _SPANISH_TWIN_FIELDS)


# How far a frozen live price may sit from today's figure before it is
# rewritten; the same tolerance `susi_validate` checks a row against.
PRICE_FREEZE_TOLERANCE = 0.05


def _price_is_frozen(live_data: dict, pinned_source: str, source_range: str,
                     resolved: dict | None = None) -> bool:
    """Whether the live price must be kept rather than recomputed.

    A price follows its source sheet, not the currency market. While the source
    range is the one that produced the published figure, the published figure
    stands — otherwise every sync rewrites 128 live prices as the rate drifts
    (`docs/ARCHITECTURE.md` §5.3). The freeze absorbs drift, not error: a live
    figure further than `PRICE_FREEZE_TOLERANCE` from today's price (a large
    rate move, or a new sheet the range text does not show) is rewritten.
    """
    if live_data.get("priceFrom") in (None, ""):
        return False
    if not (bool(pinned_source) and pinned_source == source_range):
        return False
    if resolved is None:
        return True
    if str(live_data.get("currency") or "USD").upper() != str(
            resolved.get("currency") or "USD").upper():
        return False
    for key in ("priceFrom", "priceTo"):
        live, want = live_data.get(key), resolved.get(key)
        if live in (None, "") and want in (None, ""):
            continue
        try:
            live, want = float(live), float(want)
        except (TypeError, ValueError):
            return False
        if want <= 0 or abs(live - want) > PRICE_FREEZE_TOLERANCE * want:
            return False
    return True


def _differs(live: object, candidate: object) -> bool:
    """Whether writing ``candidate`` would visibly change ``live``.

    Numbers are compared with a tolerance so a stored 168644.05 is not a change
    against a recomputed 168644.0499; media objects and lists are compared by
    content, not identity, because the API returns fresh dicts on every read.
    """
    if isinstance(live, (int, float)) and isinstance(candidate, (int, float)):
        return abs(float(live) - float(candidate)) > 0.5
    if isinstance(live, (dict, list)) or isinstance(candidate, (dict, list)):
        return _slim(live) != _slim(candidate)
    return live != candidate


def _slim(value: object) -> object:
    """A comparable form of a media field or gallery."""
    if isinstance(value, list):
        return [_slim(item) for item in value]
    if isinstance(value, dict):
        # `uri` and `altText` are what the site reads; ids and dimensions are
        # derivable, and the API fills them in, so they are not a content change.
        return {key: value.get(key) for key in ("uri", "altText", "url") if value.get(key)}
    return value


def _pinned_identity(item: dict | None, fields: dict, *,
                     pinned: dict | None = None) -> dict:
    """The identity/classification values an update must not recompute.

    Measured 2026-12-02, against the 214 live Susi items: deriving these from the
    catalog would have moved 9 URLs, flipped 13 categories, blanked 28 cities and
    rewritten the price currency on every run (`docs/ARCHITECTURE.md`
    §5.3). They are the target's decisions, not the catalog's facts, so an update
    reads them from the remote item and a create writes them once.

    Precedence: what the remote item already holds, then the pin recorded when the
    link was created, then the catalog's value. A pin outranks the catalog so a
    catalog edit cannot move a live URL; the remote item outranks both because it
    is what the page is actually serving.
    """
    pinned = pinned or {}
    remote = _item_data(item or {})
    resolved: dict = {}
    for field in IDENTITY_FIELDS:
        remote_value = remote.get(field)
        if remote_value not in (None, "", []):
            resolved[field] = remote_value
            continue
        key = "sale_status" if field == "saleStatus" else field
        pin = pinned.get(key) or pinned.get(field)
        if pin not in (None, "", []):
            resolved[field] = pin
            continue
        if fields.get(field) not in (None, "", []):
            resolved[field] = fields[field]
    return resolved


def _pin_link_values(resolved: dict) -> dict:
    """The subset of identity values a link stores, so the next sync reuses them."""
    return {
        "slug": resolved.get("slug"),
        "city": resolved.get("city"),
        "sale_status": resolved.get("saleStatus"),
        "currency": resolved.get("currency"),
    }


def _require_update_target(link: dict | None, expected_item_id: str) -> None:
    """Fail closed unless the stored link is the live item the job pinned.

    An automatic update may only rewrite an item that was already linked and is
    still the same item on the configured listings target. A missing, held,
    retired, draft, moved or re-targeted link is an operator decision, not
    something the worker may resolve by slug/title or by creating a new item.
    """
    if not link:
        raise WixSyncError(
            "automatic Wix update is blocked: no linked Wix item"
        )
    if not is_listing_target(link):
        raise WixSyncError(
            "automatic Wix update is blocked: the link is not the configured "
            "listings target"
        )
    if str(link.get("link_state") or "") != "linked":
        raise WixSyncError(
            "automatic Wix update is blocked: the linked item is not live "
            f"(link_state={link.get('link_state') or 'unknown'})"
        )
    if str(link.get("item_id") or "") != expected_item_id:
        raise WixSyncError(
            "automatic Wix update is blocked: the linked item changed since the "
            "job was queued"
        )


def _require_pinned_remote_item(item: dict, expected_item_id: str) -> None:
    """Fail closed unless the read item is the pinned item and is live.

    A same-ID 404 recovery can return a draft or an unpublished item, and an
    automatic update must not make that item live. The check reads the envelope
    the same way the rest of the service does (`_item_id`/`_item_data`) so a
    response that merely omits its id cannot be mistaken for the target.
    """
    if _item_id(item) != expected_item_id:
        raise WixSyncError(
            "automatic Wix update read a different item than the queued target; "
            "refusing to write"
        )
    envelope = item.get("dataItem") or item.get("item") or item
    data = _item_data(item)
    status = str(
        data.get("_publishStatus") or envelope.get("_publishStatus")
        or envelope.get("publishStatus") or ""
    ).strip().upper()
    published = data.get("published")
    if published is None:
        published = envelope.get("published")
    if published is False or status == "DRAFT":
        raise WixSyncError(
            "automatic Wix update is blocked: the pinned Wix item is not live"
        )


def resolve_update(item, fields, payload, dev, stored, subject_kind,
                   generated_content_override=None):
    """Apply the non-catalog overrides to a proposed update and return the pair.

    Identity and classification are the target's decisions, not the catalog's:
    the live item's values outrank the stored link pin, which outranks the
    catalog. A unit's currency follows its own asking price, the live title and
    protected copy are kept, and a frozen price is kept only while its source
    range is unchanged. This is the exact resolution ``sync_development`` uses
    on update, shared with the read-only Susi preview.
    """
    resolved_fields = dict(fields)
    identity = _pinned_identity(item, resolved_fields, pinned=stored or {})
    # A unit's asking price is a statement in the currency it names, not a
    # converted catalogue figure: the price is the contract, so the pinned
    # currency follows the price the row states.
    identity.update(_price_currency_pin(payload, resolved_fields))
    if item is not None:
        remote_title = str(_item_data(item).get("title") or "").strip()
        if remote_title:
            identity["title"] = remote_title
            # The live title is authoritative for a linked item (a legacy
            # display name like "Namaste Bacalar" vs the catalog's "Namaste").
            resolved_fields["title"] = remote_title

    live_data = _item_data(item or {})
    # The publish state is the target's decision: an update must not publish a
    # draft row the catalogue map defaults to hidden.
    if item is not None and isinstance(live_data.get("published"), bool):
        identity["published"] = live_data["published"]
    elif item is not None:
        # `published: false` is a create-only default; an update never hides
        # a row whose publish state it cannot read.
        resolved_fields.pop("published", None)
    source_range = _price_source_range(payload.get("structured") or {}, dev)
    # A freeze protects a price from exchange-rate drift; it never protects a
    # price that freshness has withdrawn. Expired removes `priceFrom` from the
    # fields, and an expired listing must not get its old figure back from the
    # live item. A unit states its price in its own currency, so there is no
    # rate to drift and nothing to freeze.
    frozen = (subject_kind != "unit" and "priceFrom" in resolved_fields
              and _price_is_frozen(
                  live_data, str((stored or {}).get("pinned_price_source") or ""),
                  source_range, resolved_fields,
              ))
    if frozen:
        for key in ("priceFrom", "priceTo", "priceNote", "priceOnRequest"):
            if key in live_data:
                identity[key] = live_data[key]
            else:
                resolved_fields.pop(key, None)
    if item is not None:
        identity.update(_content_owned(_pinned_copy(live_data, resolved_fields),
                                      generated_content_override))
        identity.update(_pinned_classification(live_data))
    return resolved_fields, identity


def set_listing_published(dev_slug: str, item_id: str, published: bool, *,
                          confirmation: str) -> dict:
    """Show or hide one linked Susi row, changing nothing else on it.

    `published` is the row's own visibility flag (the site renders a row unless
    it is `false`). A create writes it `false` and an update keeps whatever the
    live row says, so this is the only path that changes it: the Susi drip calls
    it after the row has been read back and validated against the record
    (`susi_validate`). The item must be the one the local link pins; the write
    is the live data with only the flag changed, and the readback must show it.
    """
    if confirmation != confirmation_token(dev_slug):
        raise WixSyncError("confirmation token does not match the development")
    link = db.get_wix_link(dev_slug) or {}
    if str(link.get("item_id") or "") != str(item_id or "") or not item_id:
        raise WixSyncError(
            "the local Wix link does not pin this item; refusing to change its visibility")
    headers = _headers()
    item = _read_linked_item(item_id, headers, require_identity=True)
    data = dict(_item_data(item))
    if data.get("published") is bool(published):
        return {"status": "unchanged", "item_id": item_id, "published": bool(published)}
    for system_key in ("_id", "_createdDate", "_updatedDate", "_owner",
                       "_publishStatus", "_draftDate"):
        data.pop(system_key, None)
    data["published"] = bool(published)
    _request(
        requests.put,
        f"{config.WIX_API_BASE}/wix-data/v2/items/{quote(item_id, safe='')}",
        headers=headers,
        json={"dataCollectionId": config.WIX_LISTINGS_COLLECTION,
              "dataItem": {"id": item_id, "data": data},
              "publishPluginOptions": {"includeDraftItems": True}},
    )
    after = _item_data(_read_linked_item(item_id, headers, require_identity=True))
    if after.get("published") is not bool(published):
        raise WixSyncError(
            f"Wix did not store published={bool(published)} for {dev_slug}")
    changed = sorted(
        key for key in data
        if key != "published" and after.get(key) != data.get(key)
    )
    if changed:
        raise WixSyncError(
            "changing visibility also changed " + ", ".join(changed[:5]))
    return {"status": "succeeded", "item_id": item_id, "published": bool(published)}


def sync_development(dev_slug: str, *, confirmation: str,
                     payload_override: dict | None = None,
                     generated_content_override: dict | None = None,
                     dry_run: bool = False,
                     payload_approved: bool = False,
                     expected_item_id: str | None = None,
                     omitted: Iterable[str] | None = None,
                     drip_lane: bool = False) -> dict:
    """Create or update one Wix CMS item after explicit operator confirmation.

    ``drip_lane`` is passed only by ``drip_job.run_susi`` (owner D3,
    2026-12-22): the gated daily drip is the one Susi delivery path, so it
    writes through the 2026-12-13 hold, which keeps holding the automatic
    publication path and its queued obligations.

    ``payload_approved`` marks a payload read from an approved MCP publication.
    Without it the payload is extracted on read, which is what ``dry_run`` exists
    to reveal before anything is written.

    ``expected_item_id`` makes the call an update-only automatic sync: the stored
    link must be the same live item on the configured target, only that exact
    item is read, and a create or a candidate adopted by slug/title is refused.
    An operator sync omits it and keeps the reviewed upsert behavior.

    ``omitted`` names the facts the publication review withheld. Delivery is a
    projection of the approved payload, so each of them is suppressed on the item
    even where the field map could derive it from a second input (a bedroom count
    read out of unit-type prose). A caller pinning an exact revision passes that
    revision's ``review_omitted_fields``; without it the latest approved
    revision's record is read, so neither route delivers a withheld fact.
    """
    if confirmation != confirmation_token(dev_slug):
        raise WixSyncError("Wix sync confirmation is required")
    blockers = sync_blockers(dev_slug)
    if blockers:
        raise WixSyncError("Wix sync is blocked: " + "; ".join(blockers))
    # A release hold is a property of the consumer, and it is checked here — at
    # the write — not only where an obligation is created or dispatched: a job
    # queued before the hold, a retried job, a scheduled pass or a caller that
    # passes an approved payload straight in all land on this line. It sits
    # before payload extraction, copy generation, media import and the Spanish
    # write, so a refusal leaves no side effect behind on a held consumer.
    # `dry_run` writes nothing (it reviews the mapping against the live item), so
    # an operator can still read what a release would change.
    hold = delivery_hold(dev_slug)
    if hold and not dry_run and not drip_lane:
        raise WixSyncError(delivery_hold_error(hold))
    dev = db.get_development(dev_slug)
    # A sync is a consumer: it reads approved facts, or it refuses — checked before
    # the read, because the read is what extracts. Extracting here made the same
    # development produce a different listing depending on when the job ran
    # (§5.7). The exception names the development so the caller publishes it from
    # ingestion instead of guessing.
    # An expired source with no approved publication can still say it expired
    # (D4): the write is then limited to the fields the expiry owns, merged over
    # the live row, so no unapproved fact reaches the site.
    expiry_only = False
    if not payload_approved and payload_override is None:
        if (db.get_latest_publication_revision(dev_slug, "mcp") is None
                and expired_source_update(dev_slug)):
            expiry_only = True
        elif db.get_latest_publication_revision(dev_slug, "mcp") is None:
            raise WixSyncError(
                f"{dev_slug} has no approved MCP publication; publish its facts "
                "before syncing it to Wix (scripts/publish_mcp_facts.py)"
            )
        else:
            payload_approved = True
    expected_item_id = str(expected_item_id).strip() if expected_item_id else None
    pinned_item = None
    pinned_link = None
    if expected_item_id:
        # Automatic preflight. Copy generation and gallery import can take
        # minutes and upload media, so the local link and the exact remote item
        # are verified before either starts. A moved, unidentified, draft or
        # unpublished target fails closed here, before anything is generated,
        # uploaded, or written.
        pinned_link = db.get_wix_link(dev_slug)
        _require_update_target(pinned_link, expected_item_id)
        pinned_item = _read_linked_item(
            expected_item_id, _headers(), require_identity=True,
        )
        _require_pinned_remote_item(pinned_item, expected_item_id)
    if isinstance(payload_override, dict):
        # A caller's payload (the publication job's freshly approved record)
        # already carries the price it was composed with today.
        payload = payload_override
    else:
        # The stored publication freezes its price; the row states today's
        # (`catalog.with_current_price`, the same price the preview checks).
        payload = catalog.with_current_price(dev, catalog.build_payload(dev))
    payload = _rental_payload(dev, payload)
    generated_content = (
        generated_content_override if isinstance(generated_content_override, dict)
        else {} if expiry_only
        else wix_content.get_or_generate(dev, payload)
    )
    # Delivery is the projection of the payload the review authorised: a fact it
    # withheld is suppressed on the item too, even where the field map could
    # derive it from a second source. A caller pinning an exact revision names
    # its record; otherwise the latest approved revision's record is the one this
    # payload was published under.
    approved_revision = db.get_latest_publication_revision(dev_slug, "mcp") or {}
    if isinstance(omitted, str):
        omitted = [omitted]
    omitted_fields = (list(omitted) if omitted is not None
                      else approved_revision.get("review_omitted_fields") or None)
    fields = listing_field_map()(
        dev, payload, generated_content=generated_content,
        omitted=omitted_fields,
    )
    headers = _headers()
    # Importing a photo uploads it to the consumer's media manager, which is a
    # write. A dry-run mapping of a held target therefore reports the source
    # gallery instead of uploading it: the refusal must leave the held consumer
    # untouched, and a preview is still readable.
    held_dry_run = bool(hold) and dry_run
    # An expired source cannot supply photos (its folder is gone); the write is
    # a merge over the live item, so sending no gallery keeps the live one.
    gallery = ([] if held_dry_run or expired_source_update(dev_slug)
               else _gallery_items(dev, payload, headers))
    if gallery:
        gallery_top, gallery_bottom = _split_wix_gallery(gallery)
        if config.WIX_HEADLESS_ENABLED:
            # The Listings collection holds one image and one gallery, both as
            # media objects (see `_media_descriptor`).
            hero = _media_descriptor(gallery[0]["src"], gallery[0].get("description") or "")
            if hero:
                fields["heroImage"] = hero
            descriptors = [
                _media_descriptor(item["src"], item.get("description") or "")
                for item in (gallery_top + gallery_bottom)
            ]
            descriptors = [item for item in descriptors if item]
            if descriptors:
                fields["gallery"] = descriptors
        else:
            fields[WIX_FIELD_BY_KEY["main_image"]] = gallery[0]["src"]
            fields[WIX_FIELD_BY_KEY["gallery_top"]] = gallery_top
            fields[WIX_FIELD_BY_KEY["gallery_bottom"]] = gallery_bottom

    if expected_item_id:
        # Already validated before generation; reuse that exact read and the
        # link it was validated against. The link is re-checked before the PUT.
        stored = pinned_link
        item = pinned_item
    else:
        stored = db.get_wix_link(dev_slug)
        if stored and (
            str(stored.get("link_state") or "") == "retired"
            or not is_listing_target(stored)
        ):
            # A retired Editor row or a foreign link is treated like no link:
            # neither its item id nor its pins may steer a create or a write.
            stored = None
        item = None
        if stored and is_listing_target(stored):
            item = _read_linked_item(str(stored["item_id"]), headers)

    rental = wix_content.is_rental_listing(dev, payload.get("structured") or {})
    if item is not None and rental:
        # On the Headless collection the category is `saleStatus`, not the Editor
        # map's `type`. Reading the Editor key found nothing and refused every
        # rental sync against its own live item.
        if config.WIX_HEADLESS_ENABLED:
            current_type = str(_item_data(item).get("saleStatus") or "").strip()
            is_rental_item = current_type.casefold() in {"for-rent", "rental", "rent"}
        else:
            current_type = str(_item_data(item).get(WIX_FIELD_BY_KEY["listing_type"]) or "").strip()
            is_rental_item = current_type.casefold() == "rental"
        if not is_rental_item:
            raise WixSyncError(
                "the linked Wix item is not a Rental; refusing to overwrite a sale listing"
            )

    if item is None and expected_item_id:
        # Unreachable while _read_linked_item raises, but this is the boundary
        # that stops a future edit from falling through to slug/title adoption
        # or a create for an automatic update.
        raise WixSyncError(
            "automatic Wix update could not read its pinned item; refusing to "
            "search for another"
        )

    if item is None and config.WIX_HEADLESS_ENABLED:
        # A linked item is authoritative even when its slug differs from the
        # catalog's: the live slug is the URL, and nine developments are live
        # under a city the catalog disagrees with. Creating a second page would
        # orphan the indexed one. A lookup by slug also makes a first-publication
        # create idempotent when a retry follows a crash between the remote
        # create and the local pin.
        if stored and stored.get("item_id"):
            item = _find_item_by_id(str(stored["item_id"]), headers)
        if item is None:
            item = _find_listings_item_by_slug(str(fields.get("slug") or ""), headers)

    if item is None:
        candidates = _query_dev_candidates(dev, headers)
        if rental:
            # A rental with the same property name as a sale listing gets its
            # own Wix item and Rental-specific slug; never repurpose the sale.
            candidates = [candidate for candidate in candidates
                          if str(_item_data(candidate).get(WIX_FIELD_BY_KEY["listing_type"])
                                 or "").strip().casefold() == "rental"]
        item = _select_candidate(candidates, dev)

    existing_id = _item_id(item or {})
    if expected_item_id and existing_id != expected_item_id:
        # The direct read returned another item (or no id). Nothing is written:
        # a pinned automatic update has exactly one legal target.
        raise WixSyncError(
            "automatic Wix update read a different item than the queued target; "
            "refusing to write"
        )
    subject_kind = _payload_subject_kind(payload)
    fields, identity = resolve_update(
        item, fields, payload, dev, stored, subject_kind,
        generated_content_override,
    )
    if expiry_only:
        if item is None:
            raise WixSyncError(
                f"{dev_slug}: an expiry-only update needs the live item; refusing to create")
        fields = {key: value for key, value in fields.items() if key in EXPIRY_FIELDS}
        identity = {}
    live_data = _item_data(item or {})
    source_range = _price_source_range(payload.get("structured") or {}, dev)
    if dry_run:
        # Report what the facts would write, and separately what identity is
        # deliberately kept, so neither hides the other.
        changes = {
            key: {"live": live_data.get(key), "would_write": value}
            for key, value in fields.items()
            if key not in identity and _differs(live_data.get(key), value)
        }
        kept = {
            key: {"live": live_data.get(key), "kept": value}
            for key, value in identity.items()
            if _differs(live_data.get(key), value)
        }
        return {
            "status": "dry_run",
            "action": "update" if item is not None else "create",
            "item_id": _item_id(item or {}),
            "changes": changes,
            "kept": kept,
            "fields_written": len(fields),
            "identity_pinned": identity,
            "images_available": (len(payload.get("gallery") or [])
                                 if held_dry_run else len(gallery)),
            "payload_source": ("expiry_only" if expiry_only else
                               "approved_publication" if payload_approved
                               else "extracted_on_read"),
        }

    merged_fields = dict(live_data)
    for system_key in ("_id", "_createdDate", "_updatedDate", "_owner", "_publishStatus", "_draftDate"):
        merged_fields.pop(system_key, None)
    merged_fields.update(fields)
    # The write is a merge over the live item, so a field the facts no longer
    # carry would keep its old value: a listing back to fresh would keep its
    # notice, and an expired one its old `priceFrom` — which the site's price
    # filters read. These are owned by the facts; absent means empty.
    #
    # A Spanish twin is cleared only when the live item actually carries one.
    # There is nothing to clear otherwise, and a create must not send a null for
    # a column it has no value for: `descriptionEs` is rich text, unlike the
    # nullable English fields this loop already writes that way.
    for owned in _fact_owned_clearable():
        if owned in fields or (expiry_only and owned not in EXPIRY_FIELDS):
            continue
        if owned in _SPANISH_TWIN_FIELDS and not str(live_data.get(owned) or "").strip():
            continue
        merged_fields[owned] = None
    # A field the review withheld is cleared like any other fact-owned field, even
    # where it is not in the list above: a suppressed `builtArea` must not survive
    # from the previous write because the map simply stopped emitting it.
    for owned in _omitted_wix_fields(
        omitted_fields, legacy=not config.WIX_HEADLESS_ENABLED,
    ):
        if owned not in fields and not expiry_only:
            merged_fields[owned] = None
    merged_fields.update(identity)
    body = {"dataCollectionId": config.WIX_LISTINGS_COLLECTION, "dataItem": {"data": merged_fields}}

    if expected_item_id:
        # Copy generation and gallery import above can take minutes. Re-check
        # the local pin immediately before the listing write so a link moved
        # during that work is never knowingly written through.
        _require_update_target(db.get_wix_link(dev_slug), expected_item_id)

    if existing_id:
        body["dataItem"]["id"] = existing_id
        # The legacy Wix collection defaults new items to DRAFT. Include drafts
        # on update so a rerun edits the existing CMS draft instead of creating
        # a duplicate or falsely claiming it is live.
        body["publishPluginOptions"] = {"includeDraftItems": True}
        response = _request(
            requests.put,
            f"{config.WIX_API_BASE}/wix-data/v2/items/{quote(existing_id, safe='')}",
            headers=headers,
            json=body,
        )
        item_id = _item_id(response) or existing_id
        action = "updated"
    else:
        if expected_item_id:
            raise WixSyncError(
                "automatic Wix update will not create an item; review the link"
            )
        response = _request(
            requests.post,
            f"{config.WIX_API_BASE}/wix-data/v2/items",
            headers=headers,
            json=body,
        )
        item_id = _item_id(response)
        if not item_id:
            raise WixSyncError("Wix accepted the create request but returned no item ID")
        action = "created"

    verified_items = _query_dev_candidates(dev, headers)
    remote_item = next((candidate for candidate in verified_items
                        if _item_id(candidate) == item_id), None)
    if remote_item is None:
        returned_item = response.get("dataItem") or response.get("item") or response
        if _item_id(returned_item) != item_id:
            raise WixSyncError("Wix accepted the write but the item could not be verified")
        remote_item = returned_item

    mismatched = _field_mismatches(remote_item, fields)
    if mismatched and existing_id:
        log.warning(
            "Wix accepted the update for %s but did not store %s; writing again",
            dev_slug, ", ".join(mismatched),
        )
        _request(
            requests.put,
            f"{config.WIX_API_BASE}/wix-data/v2/items/{quote(existing_id, safe='')}",
            headers=headers,
            json=body,
        )
        verified_items = _query_dev_candidates(dev, headers)
        remote_item = next((candidate for candidate in verified_items
                            if _item_id(candidate) == item_id), remote_item)
        mismatched = _field_mismatches(remote_item, fields)
    if mismatched:
        raise WixSyncError(
            "Wix did not store the synced field(s): " + ", ".join(mismatched)
        )
    remote_data = _item_data(remote_item)
    if "description" in fields and (
        _plain_text(remote_data.get("description")) != _plain_text(fields["description"])
    ):
        log.warning(
            "Wix description for %s differs from the generated copy; the page "
            "may show the previous text while the stable fields are current",
            dev_slug,
        )
    if "metaDescription" in fields and (
        str(remote_data.get("metaDescription") or "").strip()
        != str(fields["metaDescription"] or "").strip()
    ):
        log.warning(
            "Wix meta description for %s was not updated; the page's SEO text "
            "may be stale",
            dev_slug,
        )
    is_draft = str(remote_data.get("_publishStatus") or "").upper() == "DRAFT"

    now = datetime.now(timezone.utc).isoformat()
    db.save_wix_link(
        dev_slug, site_id=config.WIX_LISTINGS_SITE_ID,
        collection_id=config.WIX_LISTINGS_COLLECTION, item_id=item_id,
        link_state="draft" if is_draft else "linked",
        last_sync_status="draft_saved" if is_draft else "succeeded",
        last_sync_error=None, last_synced_at=now,
        pinned={**_pin_link_values(identity), "price_source": source_range},
    )
    # The receipt is what makes "what is Susi serving, and from which facts"
    # answerable without asking Wix (docs/ARCHITECTURE.md §5.1).
    receipt = None
    if config.WIX_HEADLESS_ENABLED:
        try:
            receipt = db.record_publication(
                dev_slug, "wix", payload=fields,
                content_hash=_fields_hash(fields), remote_item_id=item_id,
                remote_revision=str(_item_data(remote_item).get("_updatedDate") or "") or None,
                status="succeeded", requested_by="wix-service",
            )
        except Exception:  # noqa: BLE001 - a receipt must not fail a live write
            log.warning("Wix receipt not recorded for %s", dev_slug, exc_info=True)

    return {"status": "succeeded", "action": action, "item_id": item_id,
            "published": not is_draft, "draft": is_draft,
            "fields_written": len(fields), "images_imported_or_reused": len(gallery),
            "identity_pinned": _pin_link_values(identity),
            "receipt_id": (receipt or {}).get("id"),
            "payload_source": "approved_publication" if payload_approved else "extracted_on_read"}
