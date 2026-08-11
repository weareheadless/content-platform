# -*- coding: utf-8 -*-
"""Webflow CMS sync — keeps the "Developments" collection in sync with the MCP
catalog AS PART OF the ingestion pipeline.

Every scanner cycle upserts a Webflow CMS item for each development whose data
changed (create when the MCP slug is new, patch the text fields when data
changes). `scripts/sync_webflow.py --all` is the one-time/scheduled backfill
that creates every missing item.

Only TEXT fields are synced (the SEO/marketing shell). Gallery images stay in
the dynamic iframe — they are served via signed, expiring URLs, so they must
not be stored as Webflow CMS images.

No-op unless WEBFLOW_ENABLED=true and WEBFLOW_API_KEY / WEBFLOW_COLLECTION_ID
are set.

Expected Webflow collection fields (name — used for the API key lookup):
  Name, MCP Slug, Location, Zone, Property Type, Delivery, Delivery Status,
  Marketer, Price Range, Price Sqm, Unit Types, Amenities, Description,
  Listing URL, Last Verified
"""
import logging
import time

import requests

from . import catalog, config, db

log = logging.getLogger(__name__)

API_BASE = "https://api.webflow.com/v2"
INDEX_TTL_SECONDS = 300

_collection_fields_cache: dict | None = None
_collection_fields_ts = 0.0
_items_cache: dict[str, str] | None = None  # mcp-slug -> item_id
_items_cache_ts = 0.0


def configured() -> bool:
    """True when the Webflow CMS sync is enabled and wired up."""
    return bool(config.WEBFLOW_ENABLED and config.WEBFLOW_API_KEY
                and config.WEBFLOW_COLLECTION_ID)


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {config.WEBFLOW_API_KEY}",
        "api-version": "2.0.0",
        "Content-Type": "application/json",
        "accept": "application/json",
    }


def _collection_fields() -> dict:
    """Map friendly collection field name (lowercased) -> Webflow field key.

    Fetched once per TTL. On failure we fall back to using the friendly name
    itself (which matches the slugified field key), so sync still works.
    """
    global _collection_fields_cache, _collection_fields_ts
    now = time.monotonic()
    if _collection_fields_cache is not None and now - _collection_fields_ts < INDEX_TTL_SECONDS:
        return _collection_fields_cache
    fields: dict[str, str] = {}
    try:
        resp = requests.get(
            f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}",
            headers=_headers(), timeout=30)
        resp.raise_for_status()
        for f in resp.json().get("fields", []):
            key = f.get("key") or f.get("slug") or ""
            if key:
                fields[(f.get("name") or "").lower()] = key
    except Exception as e:
        log.warning(f"webflow: could not fetch collection fields: {e}")
    _collection_fields_cache = fields
    _collection_fields_ts = now
    return fields


def _field_key(friendly: str) -> str:
    fields = _collection_fields()
    return fields.get(friendly.lower()) or friendly


def _items_index(force: bool = False) -> dict[str, str]:
    """Fetch the collection's items once per TTL -> {mcp-slug: item_id}."""
    global _items_cache, _items_cache_ts
    now = time.monotonic()
    if not force and _items_cache is not None and now - _items_cache_ts < INDEX_TTL_SECONDS:
        return _items_cache
    index: dict[str, str] = {}
    offset = 0
    try:
        while True:
            resp = requests.get(
                f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items",
                headers=_headers(),
                params={"limit": 100, "offset": offset},
                timeout=30)
            resp.raise_for_status()
            data = resp.json()
            for it in data.get("items", []):
                fd = it.get("fieldData") or {}
                key = fd.get("mcp-slug") or fd.get("slug") or ""
                if key:
                    index[key] = it["id"]
            items = data.get("items") or []
            offset += len(items)
            total = (data.get("pagination") or {}).get("total") or 0
            if not items or offset >= total:
                break
    except Exception as e:
        log.warning(f"webflow: could not list items: {e}")
    _items_cache = index
    _items_cache_ts = now
    return index


def _price_sqm_text(dev: dict) -> str:
    """Inline price/sqm per unit type, e.g. 'Studio ~65,000 | 1 Bed ~70,000'."""
    seen: dict[str, float] = {}
    try:
        for r in db.get_price_sqm_for_dev(dev["slug"]):
            for col in db.PRICE_SQM_COLUMNS:
                if r.get(col) is not None:
                    seen[col] = r[col]
    except Exception:
        pass
    parts = []
    for col in db.PRICE_SQM_COLUMNS:
        if col in seen:
            label = catalog._PRICE_SQM_LABELS.get(col, col)
            parts.append(f"{label} ~{seen[col]:,.0f}")
    return " | ".join(parts)


def _item_fields(dev: dict) -> dict:
    """Build the friendly field payload for a development (friendly keys)."""
    slug = dev["slug"]
    payload = catalog.build_payload(dev)
    structured = payload.get("structured") or {}
    return {
        "name": dev.get("name") or slug,
        "slug": slug,
        "mcp-slug": slug,
        "location": dev.get("location") or "",
        "zone": dev.get("zone") or "",
        "property-type": dev.get("property_type") or "",
        "delivery": dev.get("delivery") or "",
        "delivery-status": dev.get("delivery_status") or "",
        "marketer": dev.get("marketer") or "",
        "price-range": structured.get("price_range") or "",
        "price-sqm": _price_sqm_text(dev),
        "unit-types": structured.get("unit_types") or "",
        "amenities": ", ".join(structured.get("amenities") or []),
        "description": structured.get("description") or "",
        "listing-url": f"https://static.casamigo.net/listing/{slug}",
        "last-verified": dev.get("last_verified") or "",
    }


def upsert_development_item(dev: dict, dry_run: bool = False) -> str:
    """Create or update the Webflow CMS item for a development.

    Returns 'created' | 'updated' | 'skipped' (skipped when not configured).
    """
    global _items_cache_ts
    if not configured():
        return "skipped"
    slug = dev["slug"]
    index = _items_index()
    existing = index.get(slug)
    fields = {_field_key(k): v for k, v in _item_fields(dev).items()}
    if dry_run:
        return "created" if existing is None else "updated"
    try:
        if existing:
            requests.patch(
                f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items/{existing}",
                headers=_headers(), json={"fieldData": fields}, timeout=30).raise_for_status()
            return "updated"
        requests.post(
            f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items",
            headers=_headers(),
            json={"isArchived": False, "isDraft": False, "fieldData": fields},
            timeout=30).raise_for_status()
        # The index is now stale — refresh on next lookup.
        _items_cache_ts = 0.0
        return "created"
    except Exception as e:
        log.warning(f"webflow: upsert failed for {slug}: {e}")
        raise


def sync_catalog(dry_run: bool = False) -> dict:
    """Backfill: create/update Webflow items for every dev with documents.

    Returns counts {created, updated, skipped}. With dry_run=True it only
    reports what would happen (no API writes).
    """
    if not configured():
        return {"created": 0, "updated": 0, "skipped": 0}
    stats = {"created": 0, "updated": 0, "skipped": 0}
    for dev in db.list_developments(limit=100000):
        docs = db.get_documents(dev["slug"])
        if not docs:
            continue  # nothing to show yet — will be created when ingested
        try:
            stats[upsert_development_item(dev, dry_run=dry_run)] += 1
        except Exception as e:
            log.warning(f"webflow: {dev['slug']} failed: {e}")
    return stats
