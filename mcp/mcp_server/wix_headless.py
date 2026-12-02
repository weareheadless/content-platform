# -*- coding: utf-8 -*-
"""Publish catalog developments to the susimacdonald Headless Wix `Listings`.

This is the susimacdonald publication adapter, and it is the reference for the
others: one consumer, one projection of the catalog, no per-site pipeline.

Why it is a separate module from `wix_service`:

`wix_service` writes the **Editor** project's `Recipes` collection, whose fields
are the template's (`title1`, `introduction2`, `link-recipes-title`). The Editor
project is legacy: www.susimacdonald.com now renders the **Headless** project,
which has a purpose-built typed `Listings` collection (`priceFrom`, `bedsFrom`,
`heroImage`, `published`). Writing to `Recipes` publishes into a page nothing
renders.

So the two are different destinations with different shapes, not two settings of
one adapter. Keeping them apart means the legacy path can be deleted without
touching this one.

What this module does not do: it does not extract, classify or generate prose. It
reads what the catalog already holds (`catalog.build_payload`) and maps it onto
the Headless schema. A development with no facts is skipped, not invented.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import catalog, config, db, normalize

log = logging.getLogger("wix_headless")

WIX_API = "https://www.wixapis.com"
USER_AGENT = "Casamigo-Catalog/1.0"


class HeadlessSyncError(RuntimeError):
    """A safe, operator-displayable Headless publication error."""


def configured() -> bool:
    return bool(config.WIX_API_KEY and config.WIX_HEADLESS_SITE_ID)


def missing_configuration() -> list[str]:
    missing = []
    if not config.WIX_HEADLESS_ENABLED:
        missing.append("MCP_WIX_HEADLESS_ENABLED=true")
    if not config.WIX_API_KEY:
        missing.append("MCP_WIX_API_KEY or WIX_API_KEY")
    if not config.WIX_HEADLESS_SITE_ID:
        missing.append("MCP_WIX_HEADLESS_SITE_ID or WIX_CMS_SITE_ID")
    return missing


def _headers() -> dict[str, str]:
    return {
        "Authorization": config.WIX_API_KEY,
        "wix-site-id": config.WIX_HEADLESS_SITE_ID,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }


def _request(path: str, *, method: str = "GET", body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"{WIX_API}{path}", data=data, method=method, headers=_headers(),
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise HeadlessSyncError(
            f"Wix {method} {path} failed ({exc.code}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise HeadlessSyncError(f"Wix {method} {path} unreachable: {exc.reason}") from exc


# ── identity ───────────────────────────────────────────────────────────────

def legacy_slug(name: str, location: str | None) -> str:
    """The URL shape susimacdonald already uses (`name---city`).

    The live site's routes are `/<name>---<city>`, so this must not invent a new
    canonical path: a changed slug creates a second item and orphans the first.
    """
    slug = f"{name} - {location}" if location else str(name or "")
    slug = slug.lower().replace(" - ", "---").replace(" ", "-")
    return re.sub(r"[^a-z0-9-]", "", slug)


# ── the mapping: catalog facts -> Headless `Listings` ──────────────────────

def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _text(value: Any) -> str:
    return str(value or "").strip()


def _city_slug(value: Any) -> str:
    """The live collection stores cities as kebab slugs (`playa-del-carmen`)."""
    return re.sub(r"[^a-z0-9]+", "-", _text(value).casefold()).strip("-")


def _is_rental(dev: dict, structured: dict) -> bool:
    from . import wix_content

    return wix_content.is_rental_listing(dev, structured)


# Fields the adapter is authoritative about: the catalog holds the fact, so it
# may overwrite whatever Wix currently has.
#
# Everything else in the collection (saleStatus, availability, featured,
# pricePeriod for a rental) is either a classification the catalog cannot derive
# reliably or an editorial decision, so it is preserved from the existing item.
# That is deliberate: overwriting `saleStatus` from `delivery_status` would flip
# hundreds of live listings on a guess.
AUTHORITATIVE_FIELDS = (
    "title", "slug", "city", "neighbourhood", "propertyTypes",
    "currency", "priceFrom", "priceTo", "priceOnRequest",
    "bedsFrom", "bedsTo", "baths", "builtArea",
    "latitude", "longitude",
)

# `summary` and `metaDescription` are **generated prose**, not extracted facts:
# the live collection holds copy a writer produced, while the catalog holds the
# developer's raw description. Writing the raw text over it would replace a
# written summary with a brochure sentence. They are therefore set only for a new
# item, as a starting point the writer replaces. Same for `description`.


def listing_data(dev: dict, payload: dict) -> dict:
    """One development, as the Headless `Listings` collection wants it.

    Every value is a fact the catalog holds. Nothing is inferred from prose: a
    missing bedroom count stays `None` rather than being guessed.
    """
    structured = payload.get("structured") or {}
    price = normalize.parse_price_range(structured.get("price_range")) or {}
    rental = _is_rental(dev, structured)

    source_currency = _text(price.get("currency") or structured.get("currency") or "").upper()
    low = _number(price.get("min"))
    high = _number(price.get("max"))

    # The live collection states sale prices in USD and rentals in MXN per month.
    # Converting here keeps that convention; the catalog keeps the source value.
    if rental:
        currency = source_currency or "MXN"
    else:
        currency = "USD"
        if source_currency and source_currency != "USD":
            low = _usd(low, source_currency)
            high = _usd(high, source_currency)

    slug = legacy_slug(dev.get("name") or dev["slug"], dev.get("location"))

    # The live collection stores these as lowercase tokens (`villa`), so a
    # differently-cased value would look like a new type in filters.
    #
    # Only the property type belongs here. `unit_types` ("4-Bedroom Villas") is a
    # typology, not a property type; mixing them makes the filter list grow with
    # marketing copy.
    property_types: list[str] = []
    if _text(dev.get("property_type")):
        property_types.append(_text(dev["property_type"]).casefold())

    return {
        "title": _text(dev.get("name")) or dev["slug"],
        "slug": slug,
        "city": _city_slug(dev.get("location")),
        "neighbourhood": _text(dev.get("zone")),
        "propertyTypes": property_types[:6],
        "currency": currency,
        "priceFrom": low,
        "priceTo": high,
        "priceOnRequest": not bool(price.get("has_price")),
        "bedsFrom": _number(structured.get("bedrooms_min")),
        "bedsTo": _number(structured.get("bedrooms_max")),
        "baths": _number(structured.get("bathrooms")),
        "builtArea": _number(payload.get("size_m2_max")) or _number(payload.get("size_m2_min")),
        "latitude": _number(dev.get("gmaps_lat")),
        "longitude": _number(dev.get("gmaps_lng")),
    }


def _usd(amount: float | None, source_currency: str) -> float | None:
    if amount is None:
        return None
    if source_currency == "USD":
        return amount
    from . import currency as currency_module

    converted = currency_module.convert(amount, source_currency, "USD")
    return round(converted, 2) if converted is not None else None


def new_item_defaults(rental: bool, structured: dict | None = None) -> dict:
    """What a brand-new listing needs beyond the facts.

    Only used when no item exists. An existing item keeps its own classification,
    and its generated prose, because neither is something the catalog owns.
    """
    description = _text((structured or {}).get("description"))
    if rental:
        return {
            "saleStatus": "for-rent", "pricePeriod": "month",
            "published": True, "featured": False,
            "summary": description[:600], "metaDescription": description[:160],
        }
    return {
        "saleStatus": "presale", "pricePeriod": "total",
        "published": True, "featured": False,
        "summary": description[:600], "metaDescription": description[:160],
    }



# ── read / write ───────────────────────────────────────────────────────────

def find_by_slug(slug: str) -> dict | None:
    body = {
        "dataCollectionId": config.WIX_HEADLESS_LISTINGS_COLLECTION,
        "query": {
            "filter": {"slug": {"$eq": slug}},
            "paging": {"limit": 1},
        },
    }
    result = _request("/wix-data/v2/items/query", method="POST", body=body)
    items = result.get("dataItems") or []
    return items[0] if items else None


def upsert(data: dict) -> dict:
    """Create or update the listing with this slug. Returns what happened."""
    existing = find_by_slug(data["slug"])
    collection = config.WIX_HEADLESS_LISTINGS_COLLECTION
    if existing:
        item_id = existing.get("id")
        merged = {**(existing.get("data") or {}), **data}
        body = {
            "dataCollectionId": collection,
            "dataItem": {"id": item_id, "data": merged},
        }
        _request("/wix-data/v2/items/update", method="PUT", body=body)
        return {"action": "updated", "id": item_id, "slug": data["slug"]}
    body = {"dataCollectionId": collection, "dataItem": {"data": data}}
    result = _request("/wix-data/v2/items", method="POST", body=body)
    item = (result.get("dataItem") or {})
    return {"action": "created", "id": item.get("id"), "slug": data["slug"]}


def preview(dev_slug: str) -> dict:
    """What would be written, without writing it.

    Returns the authoritative facts, the merged item that would be sent, and a
    `diff` against what Wix currently holds. The diff is the point: it makes a
    disagreement visible before anything is published, instead of after.
    """
    dev = db.get_development(dev_slug)
    if not dev:
        raise HeadlessSyncError(f"unknown development: {dev_slug}")
    payload = catalog.build_payload(dev)
    facts = listing_data(dev, payload)
    existing = find_by_slug(facts["slug"])

    if existing:
        live = existing.get("data") or {}
        merged = {**live, **facts}
        diff = {
            key: {"live": live.get(key), "catalog": value}
            for key, value in facts.items()
            if key in live and live.get(key) != value
        }
        action = "update"
        item_id = existing.get("id")
    else:
        structured = payload.get("structured") or {}
        merged = {**new_item_defaults(_is_rental(dev, structured), structured), **facts}
        diff = {}
        action = "create"
        item_id = None

    return {
        "slug": dev_slug,
        "wix_slug": facts["slug"],
        "action": action,
        "existing_id": item_id,
        "facts": facts,
        "merged": merged,
        "diff": diff,
    }


def sync_development(dev_slug: str, *, dry_run: bool = True) -> dict:
    if not configured():
        raise HeadlessSyncError(
            "Headless sync is not configured: " + "; ".join(missing_configuration())
        )
    result = preview(dev_slug)
    if dry_run:
        return {**result, "written": False}
    written = upsert(result["merged"])
    return {**result, "written": True, "result": written}
