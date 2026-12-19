import os
import json
import logging
import statistics
import requests
import hashlib
import time
import math
import re
import argparse
import sqlite3
import unicodedata
from types import SimpleNamespace
from datetime import datetime, timedelta
from collections import defaultdict
from pathlib import Path
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.http import models

try:
    from lib import sql_market
except ImportError:  # legacy Qdrant-only environments
    sql_market = None

try:
    from lib import site_publish
except ImportError:  # legacy Qdrant-only environments
    site_publish = None

try:
    from mcp_city_source import public_slugs as mcp_public_slugs
except ImportError:  # the module is optional outside the MCP checkout
    mcp_public_slugs = None

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

# SQL mode (default since 2026-10-06): records come from the MCP catalog and
# results are written to the MCP market-data tables. REAI_SOURCE=qdrant keeps
# the legacy path for rollback while the migration is verified.
USE_SQL = os.getenv("REAI_SOURCE", "sql").strip().lower() == "sql"

# Benchmark asset labels -> unit_types.code
TYPE_TO_CODE = {
    "Studio": "studio",
    "1 Bed": "1_bed",
    "2 Bed": "2_bed",
    "3 Bed": "3_bed",
    "4+ Bed": "4_plus",
    "Penthouse": "penthouse",
    "Villa": "villa",
    "General": "general",
}


def _dev_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9\s-]", "", str(value or "").lower())
    return re.sub(r"[\s-]+", "-", slug).strip("-")

# Collections
COL_LISTINGS = "seo_optimized_listings"  # SOURCE (Read Only / Safe Update)
COL_BRIEFS = "city_investment_briefs"    # TARGET (Overwrite)
COL_HISTORY = "market_trends_history"    # TARGET (Append)

# Webflow
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")

# The MCP pipeline deliberately does not write its catalog to Qdrant.  These
# values let the market benchmark consume its serving-layer listings without
# making the legacy Qdrant pipeline the source of truth for MCP data.
MCP_CATALOG_DB = os.getenv("MCP_CATALOG_DB", "/MCP/data/mcp_catalog.db")
MCP_PROPERTY_COLLECTION_ID = os.getenv(
    "MCP_PROPERTY_COLLECTION_ID",
    os.getenv("WEBFLOW_PROPERTY_COLLECTION_ID")
    or WEBFLOW_COLLECTION_ID
    or "686dd0050aa32faae154834b",
)
MCP_MARKET_SOURCE_ENABLED = os.getenv("MCP_MARKET_SOURCE_ENABLED", "true").lower() == "true"
# Start with the audited MCP developments only.  Set MCP_MARKET_DEVELOPMENTS=*
# deliberately when a later rollout is ready to include every eligible catalog
# row in the benchmark.
MCP_MARKET_DEVELOPMENTS = tuple(
    value.strip()
    for value in os.getenv(
        "MCP_MARKET_DEVELOPMENTS", "Ixuh,Palma y Arco,Mayan View"
    ).split(",")
    if value.strip()
)

# Field Labels
WF_LABEL_TAG = "Investment Tag"
WF_LABEL_DELTA = "Delta Perc"

# MCP's dedicated catalog is read-only from this pipeline.  These names mirror
# the MCP catalog's stable schema instead of importing the MCP application
# package (which would make the legacy website job depend on its runtime).
MCP_PROPERTY_LINK_KIND = "property_listings"
MCP_VERIFIED_LINK_STATES = {"verified", "sync_error"}
MCP_PRICE_COLUMNS = (
    ("studio", "Studio"),
    ("price_1_bed", "1 Bed"),
    ("price_2_bed", "2 Bed"),
    ("price_3_bed", "3 Bed"),
    ("price_4_bed", "4 Bed"),
    ("penthouse", "Penthouse"),
    ("villa", "Villa"),
    ("general", "General"),
)
MCP_SUPPORTED_CURRENCIES = {"USD", "MXN", "CAD", "EUR"}

# Governance Thresholds
MIN_PRICE_USD = 40000
MIN_SIZE_M2 = 15
MAX_PPS_USD = 15000
MIN_PPS_USD = 500
SQFT_TO_M2 = 0.092903

EXCHANGE_RATES_FILE = "data/exchange_rates.json"

# --- 1. Infrastructure & Helpers ---

def get_qdrant_client():
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT credentials missing.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

def ensure_infrastructure(client):
    logger.info("🛠️ Verifying Qdrant Infrastructure...")
    if not client.collection_exists(COL_HISTORY):
        client.create_collection(COL_HISTORY, vectors_config={})
    
    try:
        client.create_payload_index(COL_HISTORY, "city_name", models.PayloadSchemaType.KEYWORD)
        client.create_payload_index(COL_HISTORY, "timestamp", models.PayloadSchemaType.INTEGER)
    except Exception:
        pass

    if not client.collection_exists(COL_BRIEFS):
        client.create_collection(COL_BRIEFS, vectors_config={})

def load_exchange_rates():
    try:
        if os.path.exists(EXCHANGE_RATES_FILE):
            with open(EXCHANGE_RATES_FILE, 'r') as f:
                data = json.load(f)
                return data.get('rates', {}).get('MXN', 18.0)
    except Exception:
        pass
    return 18.0

def clean_float(val):
    try:
        if isinstance(val, str):
            val = val.replace('%', '').replace(',', '').replace('$', '').strip()
        return float(val)
    except (ValueError, TypeError):
        return 0.0

def remove_outliers(data):
    """
    Removes extreme outliers using the IQR (Interquartile Range) method.
    Keeps data within 1.5 * IQR.
    """
    if len(data) < 4: return data
    sorted_data = sorted(data)
    q1 = get_percentile(sorted_data, 25)
    q3 = get_percentile(sorted_data, 75)
    iqr = q3 - q1
    lower_bound = q1 - (1.5 * iqr)
    upper_bound = q3 + (1.5 * iqr)
    
    # Ensure we don't drop valid cheap units below our hard floor
    lower_bound = max(lower_bound, MIN_PPS_USD) 
    
    return [x for x in data if lower_bound <= x <= upper_bound]



def normalize_price(raw_price: float, currency_code: str, mxn_rate: float) -> float:
    if not currency_code: return raw_price
    code = str(currency_code).upper().strip()
    if code == 'MXN' and mxn_rate > 0: return raw_price / mxn_rate
    return raw_price


def get_unit_price(unit):
    """Return the lowest positive price available for a unit."""
    if not isinstance(unit, dict):
        return 0.0

    pricing_options = unit.get('pricing_options')
    if isinstance(pricing_options, list):
        option_prices = [
            clean_float(option.get('price'))
            for option in pricing_options
            if isinstance(option, dict) and clean_float(option.get('price')) > 0
        ]
        if option_prices:
            return min(option_prices)

    # Support the older nested pricing shape as well as the legacy flat price.
    pricing = unit.get('pricing')
    if isinstance(pricing, dict):
        nested_prices = [
            clean_float(value)
            for key, value in pricing.items()
            if key != 'currency' and clean_float(value) > 0
        ]
        if nested_prices:
            return min(nested_prices)

    return clean_float(unit.get('price', 0))


def get_unit_size_m2(unit, listing_payload=None):
    """Return a unit's area in square metres, with safe listing-level fallbacks."""
    if not isinstance(unit, dict):
        return 0.0

    size_m2 = clean_float(unit.get('total_m2'))
    if size_m2 > 0:
        return size_m2

    size_sqft = clean_float(unit.get('total_sqft'))
    if size_sqft > 0:
        return size_sqft * SQFT_TO_M2

    # A single-residence listing may only expose its construction area in the
    # narrative fields. Only use this fallback when the listing has one unit;
    # applying it to a multi-unit development would give every unit the same
    # potentially unrelated area.
    if isinstance(listing_payload, dict) and clean_float(listing_payload.get('total_units')) <= 1:
        for field in ('size_m2', 'size_m2_min', 'size_m2_max'):
            listing_size = clean_float(listing_payload.get(field))
            if listing_size > 0:
                return listing_size

        details = ' '.join(
            str(listing_payload.get(field) or '')
            for field in ('typology_details', 'details', 'summary')
        )
        match = re.search(r'(?<![\d.])(\d+(?:[.,]\d+)?)\s*m(?:2|²)\b', details, re.IGNORECASE)
        if match:
            return clean_float(match.group(1).replace(',', '.'))

    return 0.0

def get_percentile(data, percentile):
    if not data: return 0
    data.sort()
    index = (percentile / 100) * (len(data) - 1)
    lower = int(math.floor(index))
    upper = int(math.ceil(index))
    if lower == upper: return data[int(index)]
    return data[lower] * (upper - index) + data[upper] * (index - lower)


def get_webflow_field_slugs(collection_id=None):
    """Resolve the Delta/Investment fields for a Webflow collection.

    The legacy and MCP pipelines currently share the Property Listings
    collection, but keeping the collection argument explicit prevents a
    future MCP collection from accidentally receiving a legacy write.
    """
    collection_id = collection_id or WEBFLOW_COLLECTION_ID or MCP_PROPERTY_COLLECTION_ID
    if not WEBFLOW_API_KEY or not collection_id: return {}
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    try:
        r = requests.get(url, headers=headers, timeout=30)
        r.raise_for_status()
        data = r.json()
        fields = data.get('fields') or data.get('collection', {}).get('fields', [])
        slug_map = {}
        for field in fields:
            label = field.get('displayName') or field.get('label')
            if label == WF_LABEL_TAG:
                slug_map['tag'] = field.get('slug')
                options = ((field.get('validations') or {}).get('options')
                           or (field.get('metadata') or {}).get('options') or [])
                slug_map['tag_options'] = {
                    str(option.get('name')).strip().casefold(): option.get('id')
                    for option in options
                    if isinstance(option, dict) and option.get('name') and option.get('id')
                }
            elif label == WF_LABEL_DELTA: slug_map['delta'] = field.get('slug')
        return slug_map
    except Exception as e:
        logger.error(f"❌ Webflow Schema Error: {e}")
        return {}

def get_webflow_item_id_by_name(development_name, collection_id=None):
    """Resolve a current Webflow item ID when Qdrant contains a stale ID."""
    collection_id = collection_id or WEBFLOW_COLLECTION_ID or MCP_PROPERTY_COLLECTION_ID
    if not WEBFLOW_API_KEY or not collection_id or not development_name:
        return None

    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept": "application/json",
    }
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"
    offset = 0
    target_name = str(development_name).strip().casefold()

    try:
        while True:
            response = requests.get(url, headers=headers, params={"offset": offset}, timeout=30)
            response.raise_for_status()
            data = response.json()
            items = data.get('items', [])

            for item in items:
                field_data = item.get('fieldData', {})
                item_name = field_data.get('name') or item.get('name')
                if str(item_name or '').strip().casefold() == target_name:
                    return item.get('id')

            pagination = data.get('pagination') or {}
            total = pagination.get('total')
            if not items or total is None or offset + len(items) >= total:
                break
            offset += len(items)
    except requests.RequestException as exc:
        logger.error(f"❌ Webflow item lookup failed for '{development_name}': {exc}")

    return None


def _webflow_response_detail(response):
    """Return a compact API error body for logs without exposing request headers."""
    if response is None:
        return ""
    try:
        data = response.json()
        if isinstance(data, dict):
            return str(data.get("message") or data.get("error") or data)
        return str(data)
    except (ValueError, TypeError):
        return str(getattr(response, "text", "") or "").strip()[:500]


def _is_unpublished_webflow_conflict(response):
    """Webflow's live endpoint rejects drafts that have never been published."""
    if getattr(response, "status_code", None) != 409:
        return False
    return "never been published" in _webflow_response_detail(response).casefold()


def update_webflow_item(item_id, delta, tag, slugs, development_name=None,
                        collection_id=None):
    """Patch the live Webflow item, recovering from stale Qdrant IDs by name."""
    if not slugs:
        return None

    collection_id = collection_id or WEBFLOW_COLLECTION_ID or MCP_PROPERTY_COLLECTION_ID

    field_data = {}
    if slugs.get('tag') and tag is not None:
        tag_options = slugs.get('tag_options') or {}
        tag_key = str(tag).strip().casefold()
        # Older benchmark runs called this category "Premium Collection";
        # Webflow's current Option field calls the same category "Prime
        # Collection".  Resolve the compatibility alias before falling back
        # to the supplied value so the API never receives an invalid option.
        tag_key = {"premium collection": "prime collection"}.get(tag_key, tag_key)
        field_data[slugs['tag']] = tag_options.get(tag_key, tag)
    if slugs.get('delta'):
        # A null number is the Webflow API's clear operation.  This is
        # distinct from zero: zero is a real calculated delta, while null
        # means governance found no trustworthy metric to publish.
        field_data[slugs['delta']] = None if delta is None else round(delta, 1)

    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept": "application/json",
        "content-type": "application/json"
    }

    resolved_item_id = item_id
    for attempt in range(2):
        if not resolved_item_id:
            resolved_item_id = get_webflow_item_id_by_name(
                development_name, collection_id=collection_id,
            )
        if not resolved_item_id:
            logger.warning(f"⚠️ No Webflow item found for '{development_name}'.")
            return None

        url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{resolved_item_id}/live"
        response = None
        try:
            response = requests.patch(url, json={"fieldData": field_data}, headers=headers, timeout=30)
            if response.status_code == 404 and attempt == 0 and development_name:
                logger.warning(
                    f"⚠️ Stale Webflow ID '{resolved_item_id}' for '{development_name}'. Resolving by name."
                )
                resolved_item_id = None
                continue
            if _is_unpublished_webflow_conflict(response):
                # Keep an item that has never been published as a draft.  It
                # is unsafe for a weekly data job to publish a new property
                # merely because its benchmark was recalculated.
                staged_url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{resolved_item_id}"
                response = requests.patch(
                    staged_url,
                    json={"fieldData": field_data},
                    headers=headers,
                    timeout=30,
                )
                response.raise_for_status()
                logger.info(
                    "📝 Updated unpublished Webflow draft for '%s' (left unpublished).",
                    development_name or resolved_item_id,
                )
                return resolved_item_id
            response.raise_for_status()
            return resolved_item_id
        except requests.RequestException as exc:
            detail = _webflow_response_detail(response)
            suffix = f" Response: {detail}" if detail else ""
            logger.error(
                f"❌ Webflow update failed for '{development_name or resolved_item_id}': {exc}{suffix}"
            )
            return None

    return None


def _development_identity_key(value):
    """Return a stable comparison key for names and slugs from either source."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def _served_prices():
    try:
        from reaiupdate.lib import served_price
    except ImportError:
        from lib import served_price
    return served_price


def _mcp_number(value):
    """Coerce an MCP numeric value without accepting booleans or infinities."""
    if isinstance(value, bool):
        return None
    number = clean_float(value)
    if number <= 0 or not math.isfinite(number):
        return None
    return number


def _mcp_ordered_price_rows(rows):
    """Order candidate rows oldest to newest (the last one is the newest)."""
    usable = [
        row for row in (rows or [])
        if isinstance(row, dict)
        and str(row.get("source_relevance") or "").casefold() != "mismatch"
    ]

    def recency(entry):
        index, row = entry
        source_time = str(
            row.get("source_modified_time")
            or row.get("modified_time")
            or ""
        )
        updated_time = str(row.get("updated_at") or "")
        return (
            1 if source_time else 0,
            source_time or updated_time,
            updated_time,
            index,
        )

    return [row for _index, row in sorted(enumerate(usable), key=recency)]


def _merge_mcp_price_rows(rows):
    """The usable MCP price/sqm figures of the newest row, never mixed.

    The loader passes exactly one row: the served price. If more than one is
    given only the newest is used; an older list's types are not carried over
    (plan §3: no column-by-column mix of several lists).
    """
    merged = {}
    ordered = _mcp_ordered_price_rows(rows)[-1:]
    for row in ordered:
        for column, _label in MCP_PRICE_COLUMNS:
            value = _mcp_number(row.get(column))
            if value is not None:
                merged[column] = value
        currency = str(row.get("currency") or "").strip()
        if currency:
            merged["currency"] = currency

        for key in ("size_m2_min", "size_m2_max"):
            value = _mcp_number(row.get(key))
            if value is not None and value <= 10000:
                merged[key] = value

    minimum = merged.get("size_m2_min")
    maximum = merged.get("size_m2_max")
    if minimum is None and maximum is None:
        return merged
    if minimum is None:
        minimum = maximum
    if maximum is None:
        maximum = minimum
    if minimum > maximum:
        minimum, maximum = maximum, minimum
    merged["size_m2_min"] = minimum
    merged["size_m2_max"] = maximum
    return merged


def _mcp_currency(merged, development):
    """Resolve only currencies that the market governance layer can convert."""
    currency = str(merged.get("currency") or "").upper().strip()
    if currency in MCP_SUPPORTED_CURRENCIES:
        return currency

    price_range = str(development.get("price_range") or "").upper()
    match = re.search(r"\b(USD|MXN|CAD|EUR)\b", price_range)
    return match.group(1) if match else None


def _build_mcp_market_record(development, price_rows, property_link=None):
    """Create a market-only record from one current MCP development.

    MCP's price_sqm table is intentionally representative rather than a
    per-unit inventory feed.  The synthetic units below therefore contribute
    price/sqm observations to benchmarks, but are marked so inventory,
    sell-through, and observed market value are not fabricated.
    """
    merged = _merge_mcp_price_rows(price_rows)
    currency = _mcp_currency(merged, development)
    minimum = merged.get("size_m2_min")
    maximum = merged.get("size_m2_max")
    if not currency or minimum is None or maximum is None:
        return None

    representative_size = (minimum + maximum) / 2.0
    if representative_size < MIN_SIZE_M2:
        return None

    unit_prices = []
    for column, unit_type in MCP_PRICE_COLUMNS:
        price_per_sqm = _mcp_number(merged.get(column))
        if price_per_sqm is None:
            continue
        unit_prices.append({
            "unit": f"{development.get('slug')}-{column}",
            "bedrooms": unit_type,
            "price": round(price_per_sqm * representative_size, 2),
            "currency": currency,
            "total_m2": representative_size,
            "availability": None,
        })

    if not unit_prices:
        return None

    link = property_link or {}
    webflow_item_id = link.get("item_id")
    if link.get("link_state") not in MCP_VERIFIED_LINK_STATES:
        webflow_item_id = None

    payload = {
        "development_name": development.get("name") or development.get("slug"),
        "city": development.get("location"),
        "region": development.get("zone") or development.get("location"),
        "property_type": development.get("property_type"),
        "currency": currency,
        "unit_prices": unit_prices,
        # No inventory/sell-through values are inferred from representative
        # price/sqm observations; process_city_governance handles this marker.
        "_mcp_source": True,
        "_market_observation_only": True,
        "_mcp_dev_slug": development.get("slug"),
        "_mcp_source_health": development.get("source_health"),
        "_mcp_data_state": development.get("data_state"),
        "_webflow_item_id": webflow_item_id,
        "_webflow_collection_id": (
            link.get("collection_id") or MCP_PROPERTY_COLLECTION_ID
        ),
    }
    return SimpleNamespace(
        id=f"mcp:{development.get('slug')}",
        payload=payload,
    )


def load_mcp_market_records(db_path=None):
    """Read eligible MCP developments as benchmark observations.

    This function is deliberately read-only and uses the catalog's current
    state plus verified Drive/source gates.  Prices come from the MCP served
    price (``price_sqm.current_prices``) read through this connection.  It does
    not write anything to SQLite, Qdrant, or Webflow.
    """
    if not MCP_MARKET_SOURCE_ENABLED:
        return []

    catalog_path = Path(db_path or MCP_CATALOG_DB)
    if not catalog_path.is_file():
        logger.warning("⚠️ MCP catalog not found: %s", catalog_path)
        return []

    try:
        conn = sqlite3.connect(str(catalog_path))
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        logger.warning("⚠️ MCP catalog could not be opened: %s", exc)
        return []

    try:
        developments = conn.execute(
            """
            SELECT d.*, s.source_health, s.last_success_at,
                   m.mapping_state, m.folder_kind, m.is_current,
                   w.collection_id AS property_collection_id,
                   w.item_id AS property_item_id,
                   w.link_state AS property_link_state
              FROM developments d
              JOIN drive_scan_state s ON s.dev_slug = d.slug
              JOIN development_drive_mappings m
                ON m.dev_slug = d.slug AND m.is_current = 1
              LEFT JOIN webflow_development_links w
                ON w.dev_slug = d.slug
               AND w.collection_kind = ?
             WHERE lower(COALESCE(d.lifecycle_state, '')) = 'active'
               AND lower(COALESCE(d.data_state, '')) = 'current'
               AND lower(COALESCE(s.source_health, '')) = 'healthy'
               AND lower(COALESCE(m.mapping_state, '')) = 'verified'
               AND lower(COALESCE(m.folder_kind, '')) = 'development_root'
            ORDER BY d.slug
            """,
            (MCP_PROPERTY_LINK_KIND,),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("⚠️ MCP catalog schema query failed: %s", exc)
        conn.close()
        return []

    records = []
    allowed_development_keys = {
        _development_identity_key(value) for value in MCP_MARKET_DEVELOPMENTS
    }
    include_all_developments = "*" in MCP_MARKET_DEVELOPMENTS
    try:
        for row in developments:
            development = dict(row)
            allowed = include_all_developments or (
                _development_identity_key(development.get("name"))
                in allowed_development_keys
                or _development_identity_key(development.get("slug"))
                in allowed_development_keys
            )
            if not allowed:
                continue
            # Plan §3 / step 4: only the served price (newest current list of
            # the repaired reader) feeds a market statistic; a development with
            # no current priced list contributes nothing.
            served = _served_prices().served_row(conn, development["slug"])
            price_rows = [served] if served else []
            link = {
                "collection_id": development.get("property_collection_id"),
                "item_id": development.get("property_item_id"),
                "link_state": development.get("property_link_state"),
            }
            record = _build_mcp_market_record(
                development, price_rows, link,
            )
            if record:
                records.append(record)
    except sqlite3.Error as exc:
        logger.warning("⚠️ MCP price/sqm query failed: %s", exc)
    finally:
        conn.close()

    logger.info("📥 Loaded %d MCP market observations.", len(records))
    return records


def merge_market_records(legacy_records, mcp_records):
    """Prefer one current MCP observation over a duplicate legacy listing."""
    mcp_records = list(mcp_records or [])
    if not mcp_records:
        return list(legacy_records or [])

    mcp_names = {
        _development_identity_key(record.payload.get("development_name"))
        for record in mcp_records
        if getattr(record, "payload", None)
    }
    merged = []
    replaced = 0
    for record in legacy_records or []:
        key = _development_identity_key(
            (record.payload or {}).get("development_name")
        )
        if key and key in mcp_names:
            replaced += 1
            continue
        merged.append(record)

    if replaced:
        logger.info("🔁 MCP replaced %d duplicate legacy market records.", replaced)
    return merged + mcp_records

# --- 2. Normalization & Safety Logic ---

def normalize_city_name(raw_name):
    """
    Standardizes city names using a strict dictionary.
    """
    if not raw_name: return "Unknown"
    
    clean = str(raw_name).strip().lower()
    
    mapping = {
        "cancun": "Cancún",
        "cancún": "Cancún",
        "merida": "Mérida",
        "mérida": "Mérida",
        "playa del carmen": "Playa del Carmen",
        "playa del  carmen": "Playa del Carmen",
        "playadelcarmen": "Playa del Carmen",
        "tulum": "Tulum",
        "puerto morelos": "Puerto Morelos",
        "akumal": "Akumal",
        "bacalar": "Bacalar",
        "mahakual": "Mahahual",
        "mahahual": "Mahahual"
    }
    
    if clean in mapping:
        return mapping[clean]
    
    return clean.title()

def cleanup_ghost_records(client):
    """
    🛡️ TARGET DB CLEANER
    Scans Briefs and History for records with 'bad' city names (e.g., 'Cancun')
    and deletes them so only the normalized versions (e.g., 'Cancún') remain.
    """
    logger.info("🧹 Scanning Target Collections for duplicates/ghosts...")
    
    collections_to_clean = [COL_BRIEFS, COL_HISTORY]
    deleted_count = 0

    for col in collections_to_clean:
        if not client.collection_exists(col): continue
        
        offset = None
        while True:
            try:
                # Scroll strictly asking for 'city_name' to be efficient
                res, offset = client.scroll(col, limit=200, offset=offset, with_payload=True)
                
                points_to_delete = []
                for record in res:
                    payload = record.payload
                    current_city = payload.get('city_name')
                    
                    if current_city:
                        norm_city = normalize_city_name(current_city)
                        # If the record in DB is "Cancun" but normalization says "Cancún"
                        # Then "Cancun" is a ghost duplicate. Delete it.
                        if current_city != norm_city and norm_city != "Unknown":
                            points_to_delete.append(record.id)
                
                if points_to_delete:
                    client.delete(col, points_selector=models.PointIdsList(points=points_to_delete))
                    deleted_count += len(points_to_delete)
                    logger.info(f"🗑️ Deleted {len(points_to_delete)} ghost records from {col}")

                if offset is None: break
            except Exception as e:
                logger.error(f"⚠️ Cleanup error on {col}: {e}")
                break
    
    if deleted_count > 0:
        logger.info(f"✨ Cleanup Complete. Removed {deleted_count} duplicate records.")
    else:
        logger.info("✨ Target collections are clean.")

# --- 3. Data Governance & Computation ---

def standardize_unit_type(val):
    """Normalizes bedroom counts into categories like 'Studio', '1 Bed', etc."""
    try:
        if val is None or val == "": return "Studio"
        s_val = str(val).lower().strip()
        if 'studio' in s_val: return "Studio"
        if 'penthouse' in s_val or 'pent house' in s_val: return "Penthouse"
        if 'villa' in s_val: return "Villa"
        if 'general' in s_val: return "General"
        matches = re.findall(r"[-+]?\d*\.\d+|\d+", s_val)
        if not matches: return "Studio"
        b = int(float(matches[0]))
        if b <= 0: return "Studio"
        if b == 1: return "1 Bed"
        if b == 2: return "2 Bed"
        if b == 3: return "3 Bed"
        return "4+ Bed"
    except:
        return "Studio"



# --- REPLACEMENT FUNCTION FOR process_market_data.py ---

def process_city_governance(
    client,
    city_name,
    records,
    mxn_rate,
    wf_slugs,
    target_development_name=None,
    dry_run=False,
    signals=None,
    public_slug_by_dev=None,
):
    logger.info(f"🏗️ Processing {city_name} with Value & Absolute Price Logic...")

    # Targeted runs still need every listing in the city to calculate a fair
    # benchmark, but must not rewrite unrelated Qdrant/Webflow records.
    target_development_key = (
        _development_identity_key(target_development_name)
        if target_development_name
        else None
    )
    
    # --- 1. SETUP AGGREGATORS ---
    # We add fields for value (USD), absolute prices, and sizes
    region_stats = defaultdict(lambda: {
        "pps_list": [],
        "prices_usd_list": [],  # Store absolute prices for median/sum
        "sizes_list": [],       # Store sizes for avg
        "total_inv": 0.0,
        "sold_inv": 0.0,
        "active_inv": 0.0,
        "total_value_usd": 0.0, # SUM of all unit prices
        "sold_value_usd": 0.0,  # SUM of sold unit prices
        "count": 0,
        "types": defaultdict(lambda: {
            "pps_list": [], 
            "prices_usd_list": [], 
            "sizes_list": [],
            "count": 0
        }) 
    })

    type_stats = defaultdict(lambda: {
        "pps_list": [], 
        "prices_usd_list": [],
        "sizes_list": [],
        "count": 0, 
        "inventory": 0.0
    })
    
    city_pps_values = []
    city_abs_prices = [] # For city-wide min/max
    valid_listings = []

    for record in records:
        p = record.payload or {}
        is_market_observation = bool(p.get("_market_observation_only"))
        
        # --- A. METADATA ---
        region_raw = p.get('region')
        if not region_raw: continue
        region = str(region_raw).strip().title()
        
        meta_total = clean_float(p.get('total_units', 0))
        meta_sold_pct = clean_float(p.get('sold_percentage', 0))
        
        listing_curr = p.get('currency') or 'USD'
        unit_prices = p.get('unit_prices', [])
        
        # --- B. GRANULAR SCAN ---
        array_total_count = 0
        array_sold_count = 0
        
        best_listing_pps = None
        best_listing_bed = None
        
        if isinstance(unit_prices, list):
            array_total_count = len(unit_prices)
            
            for u in unit_prices:
                # B1. Status Check
                status = str(u.get('availability') or u.get('status') or '').lower()
                is_sold = status in ['sold', 'sold out', 'vendido']
                if is_sold:
                    array_sold_count += 1

                # B2. Price Extraction
                raw_p = get_unit_price(u)
                m2 = get_unit_size_m2(u, p)
                beds_raw = u.get('bedrooms')
                u_curr = u.get('currency') or listing_curr

                # Basic Sanity Checks
                if raw_p <= 0 or m2 <= 0: continue

                price_usd = normalize_price(raw_p, u_curr, mxn_rate)
                pps_usd = price_usd / m2

                # --- 🛑 HARD GOVERNANCE FILTERS ---
                if price_usd < MIN_PRICE_USD: continue     
                if m2 < MIN_SIZE_M2: continue              
                if pps_usd > MAX_PPS_USD: continue         
                if pps_usd < MIN_PPS_USD: continue         

                u_type = standardize_unit_type(beds_raw)

                # --- NEW: Value Aggregation ---
                # Add to Type Stats
                type_stats[u_type]["pps_list"].append(pps_usd)
                if not is_market_observation:
                    type_stats[u_type]["prices_usd_list"].append(price_usd)
                type_stats[u_type]["sizes_list"].append(m2)
                type_stats[u_type]["count"] += 1
                if not is_market_observation:
                    type_stats[u_type]["inventory"] += 1
                
                # Add to Region Stats
                region_stats[region]["pps_list"].append(pps_usd)
                if not is_market_observation:
                    region_stats[region]["prices_usd_list"].append(price_usd)
                region_stats[region]["sizes_list"].append(m2)
                if not is_market_observation:
                    region_stats[region]["total_value_usd"] += price_usd
                
                if is_sold and not is_market_observation:
                    region_stats[region]["sold_value_usd"] += price_usd

                # Add to Region-Type Sub-stats
                region_stats[region]["types"][u_type]["pps_list"].append(pps_usd)
                if not is_market_observation:
                    region_stats[region]["types"][u_type]["prices_usd_list"].append(price_usd)
                region_stats[region]["types"][u_type]["count"] += 1

                # Add to City Stats
                city_pps_values.append(pps_usd)
                if not is_market_observation:
                    city_abs_prices.append(price_usd)

                # Track Best Representative for this Listing (for benchmarking later)
                if best_listing_pps is None or pps_usd < best_listing_pps:
                    best_listing_pps = pps_usd
                    best_listing_bed = beds_raw

        # --- C. HYBRID CALCULATION (Volume Logic) ---
        final_total = max(meta_total, array_total_count)
        if final_total == 0: continue 
        
        final_sold = 0.0
        if meta_sold_pct > 0:
            final_sold = final_total * (meta_sold_pct / 100.0)
        elif array_sold_count > 0:
            final_sold = float(array_sold_count)
            
        final_active = final_total - final_sold
        if final_active < 0: final_active = 0
        
        if not is_market_observation:
            region_stats[region]["total_inv"] += final_total
            region_stats[region]["sold_inv"] += final_sold
            region_stats[region]["active_inv"] += final_active
        region_stats[region]["count"] += 1

        if best_listing_pps is not None:
            valid_listings.append({
                "record": record,
                "pps": best_listing_pps,
                "region": region,
                "u_type": standardize_unit_type(best_listing_bed)
            })

    if not valid_listings:
        logger.warning("No valid listings found.")
        return

    # --- 4. COMPILE FINAL STATS ---
    final_regions = []
    region_benchmarks = {}

    # City Level Aggregates
    clean_city_pps = remove_outliers(city_pps_values)
    city_median_pps = statistics.median(clean_city_pps) if clean_city_pps else 0
    
    # Calculate City Total Values
    city_total_inv = 0.0
    city_total_sold = 0.0
    city_market_value_usd = 0.0
    city_sold_volume_usd = 0.0

    asset_sort_order = {
        "Studio": 0, "1 Bed": 1, "2 Bed": 2, "3 Bed": 3, "4+ Bed": 4,
        "Penthouse": 5, "Villa": 6, "General": 7,
    }

    for reg, stats in region_stats.items():
        r_total = stats["total_inv"]
        r_sold = stats["sold_inv"]
        r_str = (r_sold / r_total) if r_total > 0 else 0
        
        # Roll up to city totals
        city_total_inv += r_total
        city_total_sold += r_sold
        city_market_value_usd += stats["total_value_usd"]
        city_sold_volume_usd += stats["sold_value_usd"]

        # 🛡️ Clean Region Data
        clean_reg_pps = remove_outliers(stats["pps_list"])
        r_median_pps = statistics.median(clean_reg_pps) if clean_reg_pps else 0
        
        # Calculate Absolute Prices (Cleaned)
        clean_reg_prices = remove_outliers(stats["prices_usd_list"])
        r_min_price = min(clean_reg_prices) if clean_reg_prices else 0
        r_max_price = max(clean_reg_prices) if clean_reg_prices else 0
        
        # Process Regional Asset Classes
        regional_assets = {}
        sorted_types = sorted(stats["types"].keys(), key=lambda k: asset_sort_order.get(k, 99))
        
        for t in sorted_types:
            t_data = stats["types"][t]
            if t_data["count"] > 0:
                clean_type_pps = remove_outliers(t_data["pps_list"])
                clean_type_prices = remove_outliers(t_data["prices_usd_list"])
                
                if clean_type_pps:
                    regional_assets[t] = {
                        "median_pps": round(statistics.median(clean_type_pps), 2),
                        "visible_units": int(t_data["count"]),
                        # NEW: Absolute min/max for this unit type in this region
                        "min_price": round(min(clean_type_prices), 0) if clean_type_prices else 0,
                        "max_price": round(max(clean_type_prices), 0) if clean_type_prices else 0
                    }

        # Keep the regional type breakdown alongside the headline region
        # benchmark so listing deltas can use the most accurate comparator.
        region_benchmarks[reg] = {
            "median_pps": r_median_pps,
            "sell_through": r_str,
            "asset_classes_breakdown": regional_assets,
        }

        final_regions.append({
            "name": reg,
            "inventory": int(r_total),
            "sold": int(r_sold),
            "active": int(r_total - r_sold),
            "sell_through": round(r_str, 4),
            "median_pps": round(r_median_pps, 2),
            # NEW: Financial Metrics
            "total_observed_value": round(stats["total_value_usd"], 0),
            "sold_observed_volume": round(stats["sold_value_usd"], 0),
            "price_min": round(r_min_price, 0),
            "price_max": round(r_max_price, 0),
            "count": stats["count"],
            "asset_classes_breakdown": regional_assets
        })

    # Global Asset Class Stats
    sorted_asset_keys = sorted(type_stats.keys(), key=lambda k: asset_sort_order.get(k, 99))
    final_types = {}
    type_benchmarks = {}

    for t in sorted_asset_keys:
        stats = type_stats[t]
        n = stats["count"]
        
        clean_global_pps = remove_outliers(stats["pps_list"])
        if not clean_global_pps: continue
        
        # Calculate Avg Size
        clean_sizes = remove_outliers(stats["sizes_list"])
        avg_size = statistics.mean(clean_sizes) if clean_sizes else 0
            
        avg_pps = statistics.mean(clean_global_pps) if len(clean_global_pps) > 3 else statistics.median(clean_global_pps)

        final_types[t] = {
            "avg_pps": round(avg_pps, 2),
            "avg_size_m2": round(avg_size, 1), # NEW
            "count": int(n),       
            "inventory": int(stats["inventory"])  
        }
        type_benchmarks[t] = avg_pps

    # City Sell Through
    city_str = (city_total_sold / city_total_inv) if city_total_inv > 0 else 0
    city_active_inv = city_total_inv - city_total_sold

    # Price Buckets & Absolute Limits
    try:
        clean_city_pps.sort()
        city_abs_prices = remove_outliers(city_abs_prices) # Clean absolute prices too
        idx_10 = int(len(clean_city_pps) * 0.1)
        idx_90 = int(len(clean_city_pps) * 0.9)
        price_buckets = {
            "low": round(clean_city_pps[idx_10], 2),
            "median": round(city_median_pps, 2),
            "high": round(clean_city_pps[idx_90], 2)
        }
        # NEW: City Wide Limits
        absolute_limits = {
            "min_entry_price": round(min(city_abs_prices), 0) if city_abs_prices else 0,
            "max_luxury_price": round(max(city_abs_prices), 0) if city_abs_prices else 0
        }
    except:
         price_buckets = {"low": 0, "median": 0, "high": 0}
         absolute_limits = {"min_entry_price": 0, "max_luxury_price": 0}

    # Store Snapshot
    today_str = datetime.now().strftime("%Y-%m-%d")
    now_ts = int(datetime.now().timestamp())
    snapshot_id = hashlib.md5(f"{city_name}_{today_str}".encode()).hexdigest()

    cube_payload = {
        "city_name": city_name,
        "snapshot_date": today_str,
        "timestamp": now_ts,
        "macro": {
            "total_inventory": int(city_total_inv),
            "active_inventory": int(city_active_inv),
            "sold_inventory": int(city_total_sold),
            "city_median_pps": round(city_median_pps, 2),
            "city_sell_through": round(city_str, 4),
            # NEW MACRO METRICS
            "market_value_observed_usd": round(city_market_value_usd, 0),
            "sold_volume_observed_usd": round(city_sold_volume_usd, 0),
            "avg_listing_price_usd": round(city_market_value_usd / city_total_inv, 0) if city_total_inv else 0
        },
        "price_stats": {
            "pps_buckets": price_buckets,
            "absolute_limits": absolute_limits # NEW
        },
        "regions": final_regions,
        "asset_classes": final_types,
    }

    if USE_SQL and sql_market is not None:
        if not dry_run:
            sql_market.insert_market_trend(
                city_name, cube_payload, timestamp=now_ts,
                snapshot_date=today_str)
    else:
        try:
            client.upsert("market_trends_history", points=[models.PointStruct(id=snapshot_id, vector={}, payload=cube_payload)])
        except Exception as e:
            logger.error(f"❌ History Upsert Failed: {e}")

    # Long-format snapshots power charts and the ticker's SQL macro path.
    if USE_SQL and sql_market is not None:
        captured_at = datetime.now().isoformat()
        snapshot_rows = [{
            "scope": "city", "scope_key": city_name, "unit_type": "all",
            "currency": "USD", "captured_at": captured_at,
            "median_pps": cube_payload["macro"].get("city_median_pps"),
            "min_pps": price_buckets.get("low"),
            "max_pps": price_buckets.get("high"),
            "observations": int(city_total_inv),
            "source": "benchmark",
        }]
        for label, data in final_types.items():
            code = TYPE_TO_CODE.get(label)
            if not code:
                continue
            snapshot_rows.append({
                "scope": "city", "scope_key": city_name, "unit_type": code,
                "currency": "USD", "captured_at": captured_at,
                "median_pps": data.get("avg_pps"),
                "observations": int(data.get("count") or 0),
                "source": "benchmark",
            })
        for region in final_regions:
            snapshot_rows.append({
                "scope": "zone", "scope_key": region["name"], "unit_type": "all",
                "currency": "USD", "captured_at": captured_at,
                "median_pps": region.get("median_pps"),
                "observations": int(region.get("inventory") or 0),
                "source": "benchmark",
            })
            for label, data in region.get("asset_classes_breakdown", {}).items():
                code = TYPE_TO_CODE.get(label)
                if not code:
                    continue
                snapshot_rows.append({
                    "scope": "zone", "scope_key": region["name"], "unit_type": code,
                    "currency": "USD", "captured_at": captured_at,
                    "median_pps": data.get("median_pps"),
                    "observations": int(data.get("visible_units") or 0),
                    "source": "benchmark",
                })
        if not dry_run:
            written = sql_market.insert_market_snapshots(snapshot_rows)
            logger.info("📈 Stored %d market snapshot rows for %s", written, city_name)

    # Note: Passed updated cube_payload["macro"] to trends
    trends = calculate_trends(client, city_name, cube_payload["macro"], final_regions)

    # ... (Rest of the function: Listing Benchmarks & Webflow update remains the same) ...
    # Listings Update (Benchmarks)
    updates_count = 0
    for item in valid_listings:
        record = item["record"]
        if target_development_key is not None:
            record_development_key = _development_identity_key(
                (record.payload or {}).get("development_name")
            )
            if record_development_key != target_development_key:
                continue

        l_pps = item["pps"]
        l_type = item["u_type"]
        l_region = item["region"]
        record_payload = record.payload or {}
        wf_id = record_payload.get('webflow_item_id') or record_payload.get(
            '_webflow_item_id'
        )

        # Use regional breakdown if available (highest accuracy)
        regional_type_bench = region_benchmarks.get(l_region, {}).get("asset_classes_breakdown", {}).get(l_type, {}).get("median_pps", 0)
        
        baseline_pps = 0
        used_benchmark = "None"

        if regional_type_bench > 0:
            baseline_pps = regional_type_bench
            used_benchmark = "Regional Type Median"
        elif l_type in type_benchmarks:
            baseline_pps = type_benchmarks[l_type]
            used_benchmark = "City Type Avg"
        elif l_region in region_benchmarks:
            baseline_pps = region_benchmarks[l_region]["median_pps"]
            used_benchmark = "Region Median"

        delta_pct = None
        if baseline_pps > 0:
            delta_pct = ((l_pps - baseline_pps) / baseline_pps) * 100

        primary_category = None
        if delta_pct is not None:
            primary_category = "Market Price"
            if delta_pct < -10: primary_category = "Value Opportunity"
            elif delta_pct > 25: primary_category = "Prime Collection"

        reg_str = region_benchmarks.get(l_region, {}).get('sell_through', 0)

        if (delta_pct is not None
                and reg_str > (city_str * 1.2)
                and -5 < delta_pct < 5):
            primary_category = "High Liquidity"

        qdrant_stats = {
            "calculated_pps": round(l_pps, 2),
            "delta_pct": round(delta_pct, 2) if delta_pct is not None else None,
            "benchmark_used": used_benchmark,
            "primary_category": primary_category,
            "region_str": round(reg_str, 2)
        }
        if USE_SQL and sql_market is not None:
            if delta_pct is not None and not dry_run:
                sql_market.record_development_market_stats(
                    _dev_slug(record_payload.get("development_name")),
                    datetime.now().isoformat(),
                    price_pps=round(l_pps, 2),
                    benchmark_pps=round(baseline_pps, 2) if baseline_pps > 0 else None,
                    benchmark_scope=used_benchmark,
                    delta_pct=round(delta_pct, 2),
                    category=primary_category,
                )
        elif not record_payload.get("_mcp_source") and client is not None:
            client.set_payload(
                COL_LISTINGS, {"market_stats": qdrant_stats}, points=[record.id]
            )

        # The site reads the same benchmark as a dataset keyed by its public
        # route slug.  This replaces the Webflow CMS item write; the MCP tables
        # above remain the provider record.
        if signals is not None and delta_pct is not None and not dry_run:
            dev_slug = (
                record_payload.get("_mcp_dev_slug")
                or _dev_slug(record_payload.get("development_name"))
            )
            key = (public_slug_by_dev or {}).get(dev_slug) or dev_slug
            signals[key] = {
                "dev_slug": dev_slug,
                "category": primary_category,
                "delta_pct": round(delta_pct, 1),
                "price_pps": round(l_pps, 2),
                "benchmark_pps": round(baseline_pps, 2) if baseline_pps > 0 else None,
                "benchmark_scope": used_benchmark,
                "captured_at": datetime.now().isoformat(),
            }

        webflow_collection_id = (
            record_payload.get("_webflow_collection_id")
            or WEBFLOW_COLLECTION_ID
            or MCP_PROPERTY_COLLECTION_ID
        )
        # Legacy records may recover a stale/missing ID by exact Webflow name.
        # MCP records must use their reviewed catalog link; never guess an
        # unlinked or ambiguous catalog development by name.
        can_update_webflow = (
            not record_payload.get("_mcp_source")
            or bool(wf_id)
        )
        if wf_slugs and can_update_webflow and not dry_run and (
                wf_id or record_payload.get('development_name')):
            resolved_wf_id = update_webflow_item(
                wf_id,
                delta_pct,
                primary_category,
                wf_slugs,
                record_payload.get('development_name'),
                collection_id=webflow_collection_id,
            )
            if (resolved_wf_id and resolved_wf_id != wf_id
                    and not record_payload.get("_mcp_source")
                    and client is not None):
                client.set_payload(
                    COL_LISTINGS,
                    {"webflow_item_id": resolved_wf_id},
                    points=[record.id],
                )
        updates_count += 1

    brief_id = hashlib.md5(city_name.encode()).hexdigest()
    brief_payload = {
        "city_name": city_name,
        "type": "city_brief",
        "last_updated": datetime.now().isoformat(),
        "market_stats": cube_payload,
        "trends": trends
    }

    if USE_SQL and sql_market is not None:
        if not dry_run:
            sql_market.upsert_city_brief(city_name, brief_payload)
        logger.info(f"📊 Brief Updated for {city_name}. Processed {updates_count} listings.")
    else:
        try:
            client.upsert("city_investment_briefs", points=[models.PointStruct(id=brief_id, vector={}, payload=brief_payload)])
            logger.info(f"📊 Brief Updated for {city_name}. Processed {updates_count} listings.")
        except Exception as e:
            logger.error(f"❌ Brief Upsert Failed: {e}")



def calculate_trends(client, city_name, current_macro, current_regions):
    """Compares current data against history in Qdrant to find trends."""
    trends = {
        "price_trend_pct": 0.0,
        "velocity_trend_diff": 0.0,
        "top_appreciating_region": None
    }
    
    try:
        # Look back 30 days (+/- 5 days buffer)
        target_ts = (datetime.now() - timedelta(days=30)).timestamp()
        min_ts = target_ts - (86400 * 5)
        max_ts = target_ts + (86400 * 5)
        
        # Ensure COL_HISTORY is defined in your config
        if USE_SQL and sql_market is not None:
            past_payload = sql_market.latest_market_trend(
                city_name, min_ts=int(min_ts), max_ts=int(max_ts))
        else:
            hist_filter = models.Filter(
                must=[
                    models.FieldCondition(key="city_name", match=models.MatchValue(value=city_name)),
                    models.FieldCondition(key="timestamp", range=models.Range(gte=min_ts, lte=max_ts))
                ]
            )
            res = client.scroll("market_trends_history", scroll_filter=hist_filter, limit=1, with_payload=True)
            past_record = res[0][0] if res and res[0] else None
            past_payload = past_record.payload if past_record else None

        if past_payload:
            past_macro = past_payload.get("macro", {})
            
            past_median = past_macro.get("city_median_pps", 0)
            curr_median = current_macro.get("city_median_pps", 0)
            if past_median > 0:
                trends["price_trend_pct"] = round(((curr_median - past_median) / past_median) * 100, 2)
                
            past_str = past_macro.get("city_sell_through", 0)
            curr_str = current_macro.get("city_sell_through", 0)
            trends["velocity_trend_diff"] = round(curr_str - past_str, 4)
            
            past_regions = {r["name"]: r["median_pps"] for r in past_payload.get("regions", [])}
            best_reg = None
            best_gain = -999.0
            
            for cr in current_regions:
                r_name = cr["name"]
                if r_name in past_regions and past_regions[r_name] > 0:
                    c_pps = cr["median_pps"]
                    p_pps = past_regions[r_name]
                    gain = ((c_pps - p_pps) / p_pps) * 100
                    if gain > best_gain:
                        best_gain = gain
                        best_reg = r_name
            
            if best_reg:
                trends["top_appreciating_region"] = {"name": best_reg, "gain_pct": round(best_gain, 2)}
                
    except Exception as e:
        print(f"Trend calculation warning: {e}")
        pass
        
    return trends

def run_pipeline(development_name=None, dry_run=False):
    logger.info("🚀 Starting Advanced Market Analysis Pipeline (SAFE MODE)...")
    mxn_rate = load_exchange_rates()
    if USE_SQL:
        client = None
        logger.info("📦 SQL mode: records from the MCP catalog, results to MCP market tables")
    else:
        client = get_qdrant_client()
        ensure_infrastructure(client)

        # 🧹 Step 1: Clean Target DBs (Ghost Records)
        # A targeted repair must not delete or rewrite unrelated listings.
        if development_name:
            logger.info("🎯 Targeted mode: skipping global ghost-record cleanup.")
        else:
            cleanup_ghost_records(client)
    
    webflow_collection_id = WEBFLOW_COLLECTION_ID or MCP_PROPERTY_COLLECTION_ID
    # The Webflow mirror is retired: in site mode the benchmark publishes a
    # dataset and never reads or writes the CMS.
    webflow_active = bool(site_publish and site_publish.webflow_configured())
    wf_slugs = get_webflow_field_slugs(webflow_collection_id) if webflow_active else {}
    signals: dict[str, dict] = {}
    public_slug_by_dev = {}
    if mcp_public_slugs is not None:
        try:
            public_slug_by_dev = mcp_public_slugs()
        except Exception as exc:  # a missing catalog must not stop the benchmark
            logger.warning("⚠️ Could not read public slugs from the MCP catalog: %s", exc)

    # 📥 Step 2: Load Source Data
    if USE_SQL:
        all_points = merge_market_records([], load_mcp_market_records())
    else:
        all_points = []
        offset = None
        while True:
            try:
                res, offset = client.scroll(COL_LISTINGS, limit=500, offset=offset, with_payload=True)
                all_points.extend(res)
                if offset is None: break
            except Exception as e:
                logger.error(f"❌ Qdrant Scroll Error: {e}")
                break

        # MCP observations are read directly from its catalog and never inserted
        # into Qdrant.  If a legacy record has the same development identity, the
        # current MCP observation wins so the benchmark cannot double-count it.
        mcp_records = load_mcp_market_records()
        all_points = merge_market_records(all_points, mcp_records)

    if not all_points:
        logger.warning("No listings found.")
        return

    cities_data = defaultdict(list)
    cleaned_count = 0
    
    # 🏥 Step 3: Safe Self-Healing (Source Data)
    for p in all_points:
        payload = p.payload or {}
        raw_city = payload.get('city')
        # Normalize
        norm_city = normalize_city_name(raw_city)
        is_target_record = (
            not development_name
            or _development_identity_key(payload.get('development_name'))
            == _development_identity_key(development_name)
        )

        # ⚠️ SAFETY CHECK: Only update if valid and different
        if (is_target_record and not payload.get("_mcp_source") and raw_city
                and norm_city != "Unknown" and raw_city != norm_city):
            try:
                # 🔒 ATOMIC UPDATE: Only touches 'city' field. 
                # Does NOT delete point. Does NOT overwrite other fields.
                client.set_payload(COL_LISTINGS, {"city": norm_city}, points=[p.id])
                cleaned_count += 1
            except Exception as e:
                logger.warning(f"⚠️ Failed to normalize city for {p.id}: {e}")
        
        cities_data[norm_city].append(p)

    if cleaned_count > 0:
        logger.info(f"✨ Self-Healing: Safely updated {cleaned_count} city names in Source DB.")

    # 🚀 Step 4: Process Groups
    if development_name:
        target_cities = {
            city
            for city, records in cities_data.items()
            if any(
                _development_identity_key(
                    (record.payload or {}).get('development_name')
                ) == _development_identity_key(development_name)
                for record in records
            )
        }
        if not target_cities:
            logger.warning(f"No listing found for development '{development_name}'.")
            return
        logger.info(
            f"🎯 Targeted mode: processing {', '.join(sorted(target_cities))} "
            f"for '{development_name}'."
        )
    else:
        target_cities = set(cities_data)

    for city, records in cities_data.items():
        if city == "Unknown" or city not in target_cities: continue
        process_city_governance(
            client,
            city,
            records,
            mxn_rate,
            wf_slugs,
            target_development_name=development_name,
            dry_run=dry_run,
            signals=signals,
            public_slug_by_dev=public_slug_by_dev,
        )

    if signals and not dry_run and site_publish is not None:
        # A targeted run publishes only the development it processed, so keep
        # the other cities' current signals instead of dropping them.
        existing = site_publish.read_dataset("listing-signals")
        if isinstance(existing, dict):
            existing.update(signals)
            signals = existing
        path = site_publish.write_dataset("listing-signals", signals)
        logger.info("📤 Listing signals dataset published: %s (%d developments)", path, len(signals))

    logger.info("✅ Pipeline Complete.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process market benchmarks and sync Delta Perc to Webflow.")
    parser.add_argument("--development", type=str, help="Process the city containing one development.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Compute results without writing SQL or Webflow.")
    args = parser.parse_args()
    run_pipeline(args.development, dry_run=args.dry_run)
