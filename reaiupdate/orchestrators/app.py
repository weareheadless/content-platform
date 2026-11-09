"""
REAI Admin App — FastAPI dashboard for managing real estate listings
synced between Qdrant and Webflow CMS.

See /REAIupdate/docs/app-architecture.md for the full architecture.
"""

import glob
import json
import logging
import os
import subprocess
import sys
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from qdrant_client import QdrantClient, models

from lib.table_builder import group_inventory, build_inventory_table, build_json_ld

# ── Shared Webflow client (imports from webflow.webflow_sync internally) ──
from lib.change_tracker import ChangeEvent, detect_changes, append_audit_log, get_recent_log
from lib.task_queue import (
    create_task, list_tasks, get_task, update_task_status, get_task_stats,
    make_slug,
)
from lib.webflow_client import (
    create_session_with_retries,
    delete_item as wf_delete_item,
    get_all_items,
    get_item,
    get_locales_automatically,
    get_webflow_field_details_map,
    map_qdrant_key_to_webflow_slug,
    patch_item,
)

# Public Pulse analytics are served from the MCP catalog.  Keep this import
# deliberately narrow: mcp_server.pulse is read-only, standard-library-only,
# and does not load Drive credentials, Qdrant, or the legacy news pipeline.
MCP_ROOT = "/MCP"
if MCP_ROOT not in sys.path:
    sys.path.insert(0, MCP_ROOT)
from mcp_server import pulse as mcp_pulse
from mcp_server import wire as mcp_wire
from webflow.home_market_desk import (
    HOME_CITIES,
    attach_spanish_translations,
    build_home_market_desk,
    home_desk_source_hash,
)

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

app = FastAPI(title="REAI Admin App")
templates = Jinja2Templates(directory="templates")


@app.middleware("http")
async def _retire_legacy_qdrant_admin(request, call_next):
    """Block the retired Qdrant-backed admin surfaces with a clear pointer."""
    if not LEGACY_ADMIN_ENABLED:
        path = request.url.path
        if path.startswith("/api/listings") or path.startswith("/api/orchestrator"):
            return JSONResponse(
                status_code=410,
                content={
                    "error": "legacy Qdrant admin endpoint retired",
                    "use": "MCP admin at http://127.0.0.1:8767/",
                    "rollback": "LEGACY_ADMIN_ENABLED=true + restart admin_app",
                },
            )
    return await call_next(request)

# ── Auth ───────────────────────────────────────────────────────────────────
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS")

security = HTTPBasic()


def require_auth(credentials: HTTPBasicCredentials = Depends(security)):
    if credentials.username != ADMIN_USER or credentials.password != ADMIN_PASS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


# ── Configuration ──────────────────────────────────────────────────────────
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"
DEV_DATA_DIR = "dev_data"

# Global session for Webflow API calls
session = create_session_with_retries()
session.headers.update({"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}"})

qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=120)

# ── Public news feed cache ────────────────────────────────────────────────
# The /api/news/feed endpoint is public and identical for all visitors, so we
# serve it from an in-memory TTL cache instead of hitting (slow) Qdrant Cloud
# on every page load. Bumped automatically via FEED_CACHE_TTL env (seconds).
FEED_CACHE_TTL = max(5, min(30, int(os.getenv("FEED_CACHE_TTL", "15"))))
_feed_cache: dict = {}
_feed_cache_lock = threading.Lock()

# The public Pulse snapshot is deterministic and catalog-wide.  Cache it in
# the web process so visitors do not each open a SQLite read transaction.
PULSE_CACHE_TTL = int(os.getenv("PULSE_CACHE_TTL", "900"))
PULSE_DB = "/MCP/data/mcp_catalog.db"
_pulse_cache: dict = {}
_pulse_cache_lock = threading.Lock()

# Pulse is MCP-catalog-backed after the Qdrant migration. Keep an explicit
# WIRE_SOURCE=qdrant override only for rollback; new deployments must not
# silently fall back to stale legacy news when the environment variable is absent.
WIRE_SOURCE = os.getenv("WIRE_SOURCE", "mcp").strip().lower()

# Legacy Qdrant admin endpoints (/api/listings/*, /api/orchestrator/*) are
# retired now that the MCP admin owns catalog editing. Set
# LEGACY_ADMIN_ENABLED=true to re-enable them during rollback.
LEGACY_ADMIN_ENABLED = os.getenv("LEGACY_ADMIN_ENABLED", "false").strip().lower() == "true"

# Homepage city briefs are weekly package snapshots. Keep this projection
# short-lived in memory so a successful weekly refresh appears without a
# process restart while readers still get bounded disk and SQLite work.
HOME_CITY_DATA_DIR = Path("/REAIupdate/data")
HOME_DESK_CACHE_TTL = 60
_home_desk_cache: dict = {}
_home_desk_cache_lock = threading.Lock()
_home_desk_translations_cache: dict = {}
_home_desk_translations_lock = threading.Lock()


# ── Helpers ────────────────────────────────────────────────────────────────
PYTHON_BIN = "/REAIupdate/reai-venv/bin/python"


def trigger_webflow_sync(dev_name: str):
    """Runs webflow_sync.py subprocess for a single property (heavy sync)."""
    logging.info(f"--- BACKGROUND TASK: Starting Webflow Sync for '{dev_name}' ---")
    try:
        subprocess.run(
            [PYTHON_BIN, "webflow/webflow_sync.py", "--development", dev_name],
            cwd="/REAIupdate",
            check=True,
        )
        logging.info(f"--- BACKGROUND TASK: Successfully synced '{dev_name}' ---")
    except subprocess.CalledProcessError as e:
        logging.error(f"--- BACKGROUND TASK: Sync failed for '{dev_name}'. Error: {e} ---")


def trigger_webflow_translation(dev_name: str):
    """Runs webflow_translation_sync.py for ES translation of HTML fields."""
    logging.info(f"--- BACKGROUND TASK: Starting Webflow Translation Sync for '{dev_name}' ---")
    try:
        subprocess.run(
            [PYTHON_BIN, "webflow/webflow_translation_sync.py", "--development", dev_name],
            cwd="/REAIupdate",
            check=True,
        )
        logging.info(f"--- BACKGROUND TASK: Translation sync completed for '{dev_name}' ---")
    except subprocess.CalledProcessError as e:
        logging.error(f"--- BACKGROUND TASK: Translation sync failed for '{dev_name}'. Error: {e} ---")


# Fields that CANNOT be light-synced (require heavy sync)
SKIP_LIGHT_SYNC = {
    "images", "thumbnail_url", "slider_images",
    "square_image_1", "square_image_2", "square_image_3",
    "square_image_4", "square_image_5", "amenity_showcase_images",
    "video_tour_url", "related_properties",
    "city", "property_type", "bedrooms", "listing_type",
    "available_property_types",
}

# Fields that trigger a heavy sync if changed
HTML_FIELDS = {"description", "location_description"}


def light_sync(payload: dict, changes: list[ChangeEvent]):
    """Light sync: PATCH only changed fields (non-skip) directly to Webflow API."""
    webflow_id = payload.get("webflow_item_id")
    if not webflow_id:
        logging.warning("light_sync: no webflow_item_id in payload, skipping")
        return

    s = create_session_with_retries()
    s.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"
    locales = get_locales_automatically(s, WEBFLOW_COLLECTION_ID)
    schema = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not schema:
        logging.error("light_sync: could not fetch Webflow schema, aborting")
        return

    field_data = {}
    for change in changes:
        if change.field in SKIP_LIGHT_SYNC:
            continue
        wf_slug = map_qdrant_key_to_webflow_slug(change.field, schema)
        if wf_slug:
            field_data[wf_slug] = change.new_value

    if field_data:
        patch_item(s, WEBFLOW_COLLECTION_ID, webflow_id, field_data, locales)
    else:
        logging.info("light_sync: no light-syncable fields changed")


def heavy_sync(dev_name: str):
    """Heavy sync: run full webflow_sync.py subprocess + ES translation."""
    trigger_webflow_sync(dev_name)
    trigger_webflow_translation(dev_name)


def light_sync_single_field(qdrant_id, field_key, new_value):
    """Light sync a single field to Webflow."""
    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points:
        return
    webflow_id = points[0].payload.get("webflow_item_id")
    if not webflow_id:
        return

    if field_key in SKIP_LIGHT_SYNC:
        return  # Need heavy sync

    s = create_session_with_retries()
    s.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"
    locales = get_locales_automatically(s, WEBFLOW_COLLECTION_ID)
    schema = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not schema:
        return

    wf_slug = map_qdrant_key_to_webflow_slug(field_key, schema)
    if wf_slug:
        patch_item(s, WEBFLOW_COLLECTION_ID, webflow_id, {wf_slug: new_value}, locales)


# ── Price-table helper ─────────────────────────────────────────────────────

PRICE_FIELDS = {
    "q_price_usd_min", "q_price_usd_max",
    "q_price_mxn_min", "q_price_mxn_max",
    "q_price_cad_min", "q_price_cad_max",
    "q_price_eur_min", "q_price_eur_max",
    "default_price_min", "default_price_max",
    "price_usd_range_display", "price_mxn_range_display",
    "price_cad_range_display", "price_eur_range_display",
    "unit_prices",
}


def rebuild_inventory_on_price_change(qdrant_id: str, changes: list) -> None:
    """
    If any price-related field changed, rebuild residences_html and json_ld_data
    from unit_prices and write them back to Qdrant in a single set_payload call.
    """
    changed_fields = {c.field for c in changes} if changes else set()
    # Also check if the function is called without a changeset (e.g. from the new endpoint)
    price_changed = bool(changed_fields & PRICE_FIELDS) or not changes

    if not price_changed:
        return

    # Fetch current payload
    points = qc.retrieve(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id]
    )
    if not points:
        logging.warning(f"rebuild_inventory_on_price_change: point {qdrant_id} not found")
        return
    payload = points[0].payload
    unit_prices = payload.get("unit_prices", [])
    if not unit_prices:
        logging.info(f"rebuild_inventory_on_price_change: no unit_prices for {qdrant_id}")
        return

    dev_name = payload.get("development_name", "Unknown")

    # Group & build table
    processed_inventory = group_inventory(unit_prices)
    exchange_rates = _get_exchange_rates_safe()
    mxn_rate = exchange_rates.get("MXN", 0) if exchange_rates else 0
    residences_html = build_inventory_table(processed_inventory, mxn_rate)

    # Build JSON-LD
    json_ld_dict = build_json_ld(processed_inventory, payload, dev_name)
    json_ld_data = json.dumps(json_ld_dict)

    # Single set_payload call
    qc.set_payload(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
        payload={
            "residences_html": residences_html,
            "inventory_table_html": residences_html,
            "json_ld_data": json_ld_data,
        },
        points=[qdrant_id],
    )
    logging.info(
        f"rebuild_inventory_on_price_change: updated residences_html & json_ld_data "
        f"for {dev_name} ({qdrant_id})"
    )


def _get_exchange_rates_safe() -> dict | None:
    """Get exchange rates with a safe import fallback."""
    try:
        from lib.exchange_rate_manager import get_exchange_rate
        return get_exchange_rate()
    except Exception as exc:
        logging.warning(f"Could not fetch exchange rates: {exc}")
        return None


# ── Routes ─────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, _=Depends(require_auth)):
    return templates.TemplateResponse(request, "index.html", {"request": request})


# ── Schema & Status ────────────────────────────────────────────────────────

@app.get("/api/schema")
async def get_schema(_=Depends(require_auth)):
    """Fetches the live collection schema from Webflow."""
    schema = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not schema:
        raise HTTPException(status_code=500, detail="Could not fetch Webflow schema")
    return {"schema": schema}


@app.get("/api/status")
async def get_sync_status(
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    _=Depends(require_auth),
):
    """Merges Qdrant points and Webflow items to show sync status.

    Supports server-side search (?search=), status filter (?status_filter=),
    and pagination (?limit=&offset=).
    """
    qdrant_points, _ = qc.scroll(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
        limit=1000,
        # Payloads in this collection are ~230KB each (full_page_html etc.) —
        # fetch ONLY the fields this view needs, or every status load drags
        # tens of MB of HTML across the network and times out.
        with_payload=[
            "development_name",
            "webflow_item_id",
            "q_price_usd_min",
            "delivery",
        ],
    )

    webflow_items = get_all_items(session, WEBFLOW_COLLECTION_ID)

    # Fallback map to match by Name if IDs fail
    webflow_items_by_name = {
        v.get("fieldData", {}).get("name", "").strip().lower(): k
        for k, v in webflow_items.items()
    }

    merged_data = []
    processed_webflow_ids = set()

    for point in qdrant_points:
        payload = point.payload
        dev_name = payload.get("development_name", "Unknown")
        clean_dev_name = dev_name.strip().lower()
        w_id = payload.get("webflow_item_id")

        w_item = None
        status_text = ""
        needs_healing = False

        # 1. Try matching by ID directly
        if w_id and w_id in webflow_items:
            w_item = webflow_items[w_id]
        # 2. Try matching by Name (Fallback)
        elif clean_dev_name in webflow_items_by_name:
            w_id = webflow_items_by_name[clean_dev_name]
            w_item = webflow_items[w_id]
            status_text = "Broken Link (Matched by Name)"
            needs_healing = True

        if w_item:
            processed_webflow_ids.add(w_id)
            is_archived = w_item.get("isArchived", False)
            is_draft = w_item.get("isDraft", False)

            if not needs_healing:
                if is_archived:
                    status_text = "Archived in Webflow"
                elif is_draft:
                    status_text = "Draft in Webflow"
                else:
                    status_text = "Active Sync"
        else:
            if w_id:
                status_text = "Missing in Webflow (Deleted?)"
            else:
                status_text = "Orphaned in Qdrant (No Webflow ID)"

        merged_data.append({
            "qdrant_id": point.id,
            "development_name": dev_name,
            "webflow_id": w_id,
            "status": status_text,
            "q_price_usd_min": payload.get("q_price_usd_min"),
            "delivery": payload.get("delivery"),
            "needs_healing": needs_healing,
        })

    # Find remaining Webflow items not in Qdrant
    for wid, w_item in webflow_items.items():
        if wid not in processed_webflow_ids:
            merged_data.append({
                "qdrant_id": None,
                "development_name": w_item.get("fieldData", {}).get("name", "Unknown"),
                "webflow_id": wid,
                "status": "Orphaned in Webflow",
                "q_price_usd_min": None,
                "delivery": None,
                "needs_healing": False,
            })

    # Server-side filtering
    if search:
        search_lower = search.lower()
        merged_data = [
            d for d in merged_data
            if search_lower in d["development_name"].lower()
        ]
    if status_filter:
        merged_data = [
            d for d in merged_data
            if status_filter.lower() in d["status"].lower()
        ]

    total = len(merged_data)
    paginated = merged_data[offset : offset + limit]

    return {"data": paginated, "total": total, "offset": offset, "limit": limit}


# ── CRUD ───────────────────────────────────────────────────────────────────

@app.get("/api/listings/{qdrant_id}")
async def get_listing(qdrant_id: str, _=Depends(require_auth)):
    """Fetch single Qdrant payload."""
    try:
        points = qc.retrieve(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id]
        )
        if not points:
            raise HTTPException(status_code=404, detail="Not found")
        return {"payload": points[0].payload}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/listings/{qdrant_id}/price-table")
async def get_price_table(qdrant_id: str, _=Depends(require_auth)):
    """Parse HTML table from payload -> JSON grid for Tab 3."""
    try:
        points = qc.retrieve(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id]
        )
        if not points:
            raise HTTPException(status_code=404, detail="Not found")
        payload = points[0].payload

        for field_key in ["residences_html", "price_table_html", "inventory_html"]:
            html = payload.get(field_key, "")
            if "<table" in html:
                soup = BeautifulSoup(html, "html.parser")
                table = soup.find("table")
                if table:
                    headers = [
                        th.get_text(strip=True) for th in table.find_all("th")
                    ]
                    rows = [
                        [td.get_text(strip=True) for td in tr.find_all("td")]
                        for tr in table.find_all("tr")
                        if tr.find("td")
                    ]
                    return {"field_key": field_key, "headers": headers, "rows": rows}

        return {"field_key": None, "headers": [], "rows": []}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/listings/{qdrant_id}/inventory")
async def get_inventory(qdrant_id: str, _=Depends(require_auth)):
    """Return structured inventory data from unit_prices."""
    try:
        points = qc.retrieve(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id]
        )
        if not points:
            raise HTTPException(status_code=404, detail="Not found")
        payload = points[0].payload
        unit_prices = payload.get("unit_prices", [])
        if not unit_prices:
            return {"groups": [], "aggregates": {}}

        processed_inventory = group_inventory(unit_prices)

        # Build aggregates
        total_units = sum(g["total_count"] for g in processed_inventory)
        available_count = sum(g["available_count"] for g in processed_inventory)
        sold_count = total_units - available_count
        sold_percentage = round((sold_count / total_units) * 100) if total_units > 0 else 0

        all_prices = [
            g["starting_price_usd"] for g in processed_inventory if g["starting_price_usd"] > 0
        ]

        groups = []
        for g in processed_inventory:
            groups.append({
                "name": g["name"],
                "anchor_slug": g["anchor_slug"],
                "property_type": g["property_type"],
                "bedrooms": g["bedrooms"],
                "available_count": g["available_count"],
                "total_count": g["total_count"],
                "sold_count": g["sold_count"],
                "size_m2_min": g["size_m2_range"]["min"],
                "size_m2_max": g["size_m2_range"]["max"],
                "starting_price_usd": g["starting_price_usd"],
                "max_price_usd": g["max_price_usd"],
                "sold_percentage": g["sale_velocity"]["sold_percentage"],
            })

        return {
            "groups": groups,
            "aggregates": {
                "total_units": total_units,
                "available_count": available_count,
                "sold_count": sold_count,
                "sold_percentage": sold_percentage,
                "price_usd_min": min(all_prices) if all_prices else 0,
                "price_usd_max": max(all_prices) if all_prices else 0,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/listings/{qdrant_id}")
async def update_listing(
    qdrant_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    _=Depends(require_auth),
):
    """Update Qdrant -> detect changes -> log -> light/heavy sync."""
    new_payload = await request.json()

    try:
        # 1. Fetch old payload BEFORE update (for diff)
        old_points = qc.retrieve(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id]
        )
        if not old_points:
            raise HTTPException(status_code=404, detail="Item not found in Qdrant")
        old_payload = old_points[0].payload

        # 2. Update Qdrant
        qc.set_payload(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            payload=new_payload,
            points=[qdrant_id],
        )

        # 3. Detect & dispatch changes (only compare fields in the new payload)
        dev_name = new_payload.get("development_name") or old_payload.get(
            "development_name", "Unknown"
        )
        comparison_old = {k: old_payload.get(k) for k in new_payload}
        comparison_new = {k: new_payload.get(k) for k in new_payload}
        changes = detect_changes(comparison_old, comparison_new, dev_name)
        if changes:
            append_audit_log(changes)

        # 4. Rebuild inventory table + JSON-LD if price fields changed
        rebuild_inventory_on_price_change(qdrant_id, changes)

        # 5. Classify: HTML changed or not?
        all_html_fields = HTML_FIELDS | {
            f for f in new_payload if f.endswith("_html")
        }
        html_changed = any(c.field in all_html_fields for c in changes)

        # 6. Always run light sync (skips image/reference fields)
        background_tasks.add_task(light_sync, new_payload, changes)

        # 7. Heavy sync + ES translation only if HTML fields changed
        if html_changed:
            background_tasks.add_task(heavy_sync, dev_name)

        return {
            "status": "ok",
            "changes_detected": len(changes),
            "html_sync_queued": html_changed,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/listings/{qdrant_id}/field/{field_key}")
async def update_single_field(
    qdrant_id: str,
    field_key: str,
    request: Request,
    background_tasks: BackgroundTasks,
    _=Depends(require_auth),
):
    """Update a single field in Qdrant and sync to Webflow."""
    body = await request.json()
    new_value = body.get("value")

    # 1. Fetch old payload
    old_points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not old_points:
        raise HTTPException(status_code=404, detail="Not found")
    old_payload = old_points[0].payload
    dev_name = old_payload.get("development_name", "Unknown")

    # 2. Update only this field in Qdrant
    qc.set_payload(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
        payload={field_key: new_value},
        points=[qdrant_id],
    )

    # 3. Detect single change and log
    old_val = old_payload.get(field_key)
    changes = []
    if str(old_val) != str(new_value):
        from datetime import datetime, timezone
        evt = ChangeEvent(field=field_key, old_value=old_val, new_value=new_value, listing=dev_name, timestamp=datetime.now(timezone.utc).isoformat())
        changes = [evt]
        append_audit_log(changes)

    # 3b. Rebuild inventory table + JSON-LD if price field changed
    rebuild_inventory_on_price_change(qdrant_id, changes)

    # 4. Sync based on field type
    html_changed = field_key.endswith("_html") or field_key in HTML_FIELDS
    if html_changed:
        background_tasks.add_task(heavy_sync, dev_name)
    else:
        if field_key not in SKIP_LIGHT_SYNC:
            webflow_id = old_payload.get("webflow_item_id")
            if webflow_id:
                background_tasks.add_task(light_sync_single_field, qdrant_id, field_key, new_value)

    return {"status": "ok", "field": field_key, "html_sync_queued": html_changed}


class HealPayload(BaseModel):
    webflow_item_id: str


@app.put("/api/heal/{qdrant_id}")
async def heal_link(qdrant_id: str, data: HealPayload, _=Depends(require_auth)):
    """Repairs the connection by saving the Webflow ID back into Qdrant."""
    try:
        qc.set_payload(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            payload={"webflow_item_id": data.webflow_item_id},
            points=[qdrant_id],
        )
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/listings/{qdrant_id}")
async def delete_qdrant_listing(qdrant_id: str, _=Depends(require_auth)):
    """Deletes a point from Qdrant."""
    try:
        qc.delete(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            points_selector=models.PointIdsList(points=[qdrant_id]),
        )
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/webflow/{webflow_id}")
async def delete_webflow_listing(webflow_id: str, _=Depends(require_auth)):
    """Deletes/Archives item in Webflow via lib/webflow_client."""
    success = wf_delete_item(session, WEBFLOW_COLLECTION_ID, webflow_id)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to delete Webflow item")
    return {"status": "success"}


# ── Edit Log ────────────────────────────────────────────────────────────────

@app.get("/api/log")
async def get_log(_=Depends(require_auth)):
    """Returns last 50 edit log entries as JSON array."""
    return {"entries": get_recent_log()}


# ── Listing Changes ───────────────────────────────────────────────────

@app.get("/api/listings/{qdrant_id}/changes")
async def get_listing_changes(qdrant_id: str, _=Depends(require_auth)):
    """Return audit log entries for a specific development, filtered by listing name."""
    try:
        points = qc.retrieve(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id]
        )
        if not points:
            return {"changes": []}
        dev_name = points[0].payload.get("development_name", "")
        if not dev_name:
            return {"changes": []}

        all_entries = get_recent_log(limit=200)
        filtered = [
            e for e in all_entries
            if e.get("listing", "").lower() == dev_name.lower()
        ]
        return {"changes": filtered, "development_name": dev_name}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── News Alerts ────────────────────────────────────────────────────────────

@app.get("/api/news")
async def get_news(_=Depends(require_auth)):
    """Returns last 50 news alerts, merging JSONL (legacy) + tasks.db."""
    alerts = []

    # 1. Read from legacy JSONL
    try:
        log_path = "data/news_alerts.jsonl"
        if os.path.exists(log_path):
            with open(log_path, encoding="utf-8") as f:
                for line in f.readlines()[-50:]:
                    try:
                        alerts.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    except Exception:
        pass

    # 2. Read from task queue (news_alert tasks)
    try:
        task_alerts, _ = list_tasks(
            task_type="news_alert",
            limit=50,
            offset=0,
        )
        for t in task_alerts:
            alerts.append({
                "listing": t["listing"],
                "category": (t.get("details") or {}).get("category", "News") if isinstance(t.get("details"), dict) else "News",
                "summary": t["summary"],
                "files": (t.get("details") or {}).get("files", 1) if isinstance(t.get("details"), dict) else 1,
                "timestamp": t["created_at"],
                "task_id": t["id"],
                "status": t["status"],
            })
    except Exception:
        pass

    # Deduplicate by listing+summary, keep latest
    seen = {}
    deduped = []
    for a in sorted(alerts, key=lambda x: x.get("timestamp", ""), reverse=True):
        key = (a.get("listing", ""), a.get("summary", ""))
        if key in seen:
            continue
        seen[key] = True
        deduped.append(a)

    return {"alerts": deduped[:50]}


@app.get("/api/news/feed")
async def get_news_feed(days: int = 30, limit: int = 50, category: str = None):
    """Public endpoint: returns paginated news feed (used by Pulse page on Webflow).

    Cached for FEED_CACHE_TTL seconds: the feed is public and identical for
    everyone, so repeat page loads hit the in-memory cache instead of a slow
    Qdrant Cloud scroll (which was taking ~13s cold).
    """
    days = max(1, min(days, 365))
    limit = max(1, min(limit, 100))
    cache_key = (days, limit, category)

    now = time.time()
    with _feed_cache_lock:
        hit = _feed_cache.get(cache_key)
        if hit and now - hit[0] < FEED_CACHE_TTL:
            data = hit[1]
        else:
            data = None

    if data is None:
        if WIRE_SOURCE == "mcp":
            data = mcp_wire.fetch_feed(days=days, limit=limit, category=category)
        else:
            from lib.news_store import build_feed_html, fetch_recent_news

            # Pull one extra item so callers can tell whether the public page is
            # looking at the complete window or a capped slice. The endpoint
            # remains bounded for predictable cold-cache latency.
            raw_items = fetch_recent_news(qc, limit=min(limit + 1, 101), days=days)
            has_more = len(raw_items) > limit
            items = raw_items[:limit]
            if category:
                items = [i for i in items if (i.get('category') or '').lower() == category.lower()]

            category_counts = {}
            for item in items:
                category_key = (item.get("category") or "Update").strip() or "Update"
                category_counts[category_key] = category_counts.get(category_key, 0) + 1

            data = {
                "count": len(items),
                "development_count": len({i.get("development_name") for i in items if i.get("development_name")}),
                "days": days,
                "limit": limit,
                "has_more": has_more,
                "category_counts": category_counts,
                "items": [
                    {
                        "short_title": i.get("short_title", ""),
                        "development_name": i.get("development_name", ""),
                        "city": i.get("city", ""),
                        "category": i.get("category", ""),
                        "twitter_summary": i.get("twitter_summary", ""),
                        "html_body": build_feed_html(i),
                        "main_image": i.get("main_image", ""),
                        "image_alt": i.get("image_alt", ""),
                        "gallery": i.get("gallery", []),
                        "pdf_url": i.get("pdf_url", ""),
                        "property_url": i.get("property_url", ""),
                        "slug": i.get("slug", ""),
                        "timestamp": i.get("timestamp", ""),
                    }
                    for i in items
                ],
            }
        with _feed_cache_lock:
            _feed_cache[cache_key] = (now, data)

    return JSONResponse(
        content=data,
        headers={"Cache-Control": f"public, max-age={FEED_CACHE_TTL}"},
    )


@app.get("/api/wire")
@app.get("/api/wire.json")
async def get_wire_feed(days: int = 30, limit: int = 50, category: str = None):
    """MCP-native Pulse wire (catalog wire_items).

    Same response shape as /api/news/feed so the two can be compared
    side-by-side before WIRE_SOURCE=mcp is flipped.
    """
    days = max(1, min(days, 365))
    limit = max(1, min(limit, 100))
    data = mcp_wire.fetch_feed(days=days, limit=limit, category=category)
    return JSONResponse(
        content=data,
        headers={"Cache-Control": f"public, max-age={FEED_CACHE_TTL}"},
    )


def _get_public_pulse(days: int, freshness_days: int, min_observations: int, weeks: int):
    """Return the cached aggregate Pulse payload or build it read-only."""
    key = (days, freshness_days, min_observations, weeks)
    now = time.time()
    with _pulse_cache_lock:
        hit = _pulse_cache.get(key)
        if hit and now - hit[0] < PULSE_CACHE_TTL:
            data = hit[1]
        else:
            data = None

    if data is None:
        try:
            data = mcp_pulse.build_pulse(
                PULSE_DB,
                days=days,
                freshness_days=freshness_days,
                min_observations=min_observations,
                weeks=weeks,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            logging.exception("MCP Pulse snapshot failed")
            raise HTTPException(status_code=503, detail="Pulse data is temporarily unavailable") from exc
        with _pulse_cache_lock:
            _pulse_cache[key] = (now, data)
    return data


def _pulse_query(days: int = 7, freshness_days: int = 90,
                 min_observations: int = 3, weeks: int = 12):
    return _get_public_pulse(days, freshness_days, min_observations, weeks)


@app.get("/api/pulse")
@app.get("/api/pulse.json")
async def get_public_pulse(days: int = 7, freshness_days: int = 90,
                           min_observations: int = 3, weeks: int = 12):
    """Public aggregate-only MCP-backed market snapshot for Pulse."""
    data = _pulse_query(days, freshness_days, min_observations, weeks)

    return JSONResponse(
        content=data,
        headers={"Cache-Control": f"public, max-age={PULSE_CACHE_TTL}"},
    )


@app.get("/api/pulse.csv")
async def get_public_pulse_csv(days: int = 7, freshness_days: int = 90,
                               min_observations: int = 3, weeks: int = 12):
    """CSV companion for the public Pulse snapshot."""
    data = _pulse_query(days, freshness_days, min_observations, weeks)
    return Response(
        content=mcp_pulse.to_csv(data),
        media_type="text/csv",
        headers={
            "Cache-Control": f"public, max-age={PULSE_CACHE_TTL}",
            "Content-Disposition": "attachment; filename=casamigo-pulse.csv",
        },
    )


def _public_news_item(item: dict) -> dict:
    """Fields needed to read a complete development update on Pulse/listings."""
    from lib.news_store import build_feed_html
    from webflow.home_market_desk import self_hosted_gallery, self_hosted_html, self_hosted_image
    gallery = self_hosted_gallery(item.get("gallery", []))
    return {
        "short_title": item.get("short_title", ""),
        "development_name": item.get("development_name", ""),
        "city": item.get("city", ""),
        "category": item.get("category", ""),
        "twitter_summary": item.get("twitter_summary", ""),
        "html_body": self_hosted_html(build_feed_html(item)),
        "main_image": self_hosted_image(str(item.get("main_image", ""))),
        "image_alt": item.get("image_alt", ""),
        "gallery": gallery,
        "pdf_url": item.get("pdf_url", ""),
        "property_url": item.get("property_url", ""),
        "slug": item.get("slug", ""),
        "timestamp": item.get("timestamp", ""),
    }


def _home_desk_translations() -> dict | None:
    """Read the cached Spanish desk copy when it matches the current brief.

    The translation is produced by ``scripts/translate_home_market_desk.py``
    after the weekly city refresh. A missing or stale file is not an error: the
    public endpoint simply serves the English payload and the page falls back.
    """
    path = HOME_CITY_DATA_DIR / "home_market_desk_es.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _home_desk_translations_lock:
        cached = _home_desk_translations_cache.get("home")
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logging.warning("Homepage Spanish translation unavailable: %s", exc)
            return None
        _home_desk_translations_cache["home"] = (mtime, data)
        return data


@app.get("/api/news/home-market-desk")
async def get_home_market_desk(request: Request):
    """Public, buyer-focused projection of Pulse metrics + grounded city briefs.

    The city inputs are the already-published weekly city-brochure packages;
    raw research blobs, source IDs, and the old partial availability wording
    are deliberately not exposed. Pulse remains the canonical price/coverage
    source, while the city package contributes grounded context and eligible
    published-listing links.
    """
    now = time.time()
    refresh = request.query_params.get("refresh") == "1"
    with _home_desk_cache_lock:
        cached = _home_desk_cache.get("home")
        if not refresh and cached and now - cached[0] < HOME_DESK_CACHE_TTL:
            data = cached[1]
        else:
            data = None

    if data is None:
        packages: dict[str, dict] = {}
        for _city, slug in HOME_CITIES:
            package_path = HOME_CITY_DATA_DIR / f"{slug}_city_brochure_package.json"
            try:
                with package_path.open("r", encoding="utf-8") as handle:
                    package = json.load(handle)
                if isinstance(package, dict):
                    packages[slug] = package
            except FileNotFoundError:
                continue
            except (OSError, json.JSONDecodeError) as exc:
                logging.warning("Homepage city package unavailable (%s): %s", slug, exc)

        try:
            with (HOME_CITY_DATA_DIR / "city_brochure_weekly_run.json").open("r", encoding="utf-8") as handle:
                run_summary = json.load(handle)
            if not isinstance(run_summary, dict):
                run_summary = {}
        except (OSError, json.JSONDecodeError):
            run_summary = {}

        try:
            pulse = _pulse_query(days=7, freshness_days=90, min_observations=3, weeks=12)
        except Exception:
            logging.exception("Homepage market desk could not refresh the Pulse snapshot")
            pulse = {}

        english = build_home_market_desk(packages, run_summary, pulse)
        translations = _home_desk_translations()
        if translations and translations.get("source_hash") == home_desk_source_hash(english):
            data = attach_spanish_translations(english, translations)
        else:
            data = english
        with _home_desk_cache_lock:
            _home_desk_cache["home"] = (now, data)

    headers = {"Cache-Control": f"public, max-age={HOME_DESK_CACHE_TTL}"}
    if refresh:
        headers["Cache-Control"] = "no-store"
    return JSONResponse(content=data, headers=headers)


@app.get("/api/news/listing/{listing_slug}")
async def get_listing_news(listing_slug: str, limit: int = 20):
    """Public, exact listing-to-news feed for property detail pages."""
    if WIRE_SOURCE == "mcp":
        from lib import sql_source
        items = sql_source.news_for_listing(listing_slug, limit=limit)
    else:
        from lib.news_store import fetch_news_for_listing
        items = fetch_news_for_listing(qc, listing_slug=listing_slug, limit=limit)
    return JSONResponse(
        content={"listing": listing_slug, "count": len(items), "items": [_public_news_item(item) for item in items]},
        headers={"Cache-Control": "public, max-age=30"},
    )


@app.get("/api/news/{dev_name}")
async def get_dev_news(dev_name: str, limit: int = 20):
    """Public: latest readable news documents for a development name."""
    if WIRE_SOURCE == "mcp":
        from lib import sql_source
        items = sql_source.news_for_development(dev_name, limit=limit)
    else:
        from lib.news_store import fetch_news_by_development
        items = fetch_news_by_development(qc, dev_name=dev_name, limit=limit)
    return {
        "development": dev_name,
        "count": len(items),
        "items": [_public_news_item(item) for item in items],
    }


# ── News → Development / File lookup ─────────────────────────────────────
# Used by the admin News tab: lets you click a news alert and jump straight
# into the Edit window (Qdrant) and/or open the dev_data JSON file in the
# VS Code editor (optionally in a split editor group via the REAI Open File
# extension — URI scheme vscode.reai.reai-open-file://).

def _resolve_qdrant_id(dev_name: str) -> Optional[str]:
    """Find the Qdrant point id for a development by name (case-insensitive)."""
    try:
        points, _ = qc.scroll(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            limit=1000,
            with_payload=["development_name"],
        )
        needle = (dev_name or "").strip().lower()
        for p in points:
            if (p.payload.get("development_name") or "").strip().lower() == needle:
                return p.id
    except Exception as e:
        logging.warning("News lookup: Qdrant resolve failed for %r: %s", dev_name, e)
    return None


def _resolve_dev_data_file(dev_name: str) -> Optional[str]:
    """Find the dev_data JSON file for a development.

    Tries the exact slug first (spaces -> underscores, matching the create
    convention in api_create_dev_data), then a case-insensitive scan of
    dev_data/ as a fallback.
    """
    if not dev_name:
        return None
    # Absolute path: the vscode://file URIs require an absolute filesystem path.
    data_dir = os.path.abspath(DEV_DATA_DIR)
    slug = dev_name.strip().replace(" ", "_")
    filepath = os.path.join(data_dir, f"{slug}.json")
    if os.path.isfile(filepath):
        return filepath
    needle = slug.lower()
    if os.path.isdir(data_dir):
        for fname in os.listdir(data_dir):
            if fname.endswith(".json") and fname[:-5].lower() == needle:
                return os.path.join(data_dir, fname)
    return None


@app.get("/api/news/lookup/{dev_name}")
async def news_lookup(dev_name: str, _=Depends(require_auth)):
    """Resolve a news listing to its Qdrant point (for editing) and dev_data file.

    Returns:
      - qdrant_id: point id in seo_optimized_listings (null if not found)
      - file_path: absolute dev_data JSON path (null if not found)
      - file_exists
      - file_uri:  vscode://file/... URI to open the file in VS Code
      - split_uri: extension URI (vscode.reai.reai-open-file://) that opens the
                   file in a split editor group beside the current editor
    """
    qdrant_id = _resolve_qdrant_id(dev_name)
    filepath = _resolve_dev_data_file(dev_name)
    file_exists = bool(filepath)

    file_uri = None
    split_uri = None
    if filepath:
        encoded = urllib.parse.quote(filepath)
        file_uri = f"vscode://file{encoded}"
        split_uri = f"vscode.reai.reai-open-file://open?path={encoded}"

    return {
        "development_name": dev_name,
        "qdrant_id": qdrant_id,
        "in_qdrant": qdrant_id is not None,
        "file_path": filepath,
        "file_exists": file_exists,
        "file_uri": file_uri,
        "split_uri": split_uri,
    }


# Marker file the REAI Open File extension watches. When ?split=1 is used the
# backend writes this marker before running the `code` CLI; the extension then
# moves the opened file into a split editor group beside the current one.
SPLIT_REQUEST_MARKER = "/tmp/reai_split_request.json"


def _find_code_cli() -> Optional[str]:
    """Locate the VS Code remote CLI binary (its path changes across updates)."""
    patterns = [
        os.path.expanduser("~/.vscode-server/cli/servers/*/server/bin/remote-cli/code"),
        os.path.expanduser("~/.vscode-server/cli/servers/*/server/bin/code"),
        os.path.expanduser("~/.vscode-server/bin/*/bin/remote-cli/code"),
    ]
    best: Optional[str] = None
    best_mtime = 0
    for pat in patterns:
        for p in glob.glob(pat):
            if not os.path.isfile(p):
                continue
            try:
                m = os.path.getmtime(p)
            except OSError:
                m = 0
            if m >= best_mtime:
                best_mtime = m
                best = p
    return best


def _open_in_vscode(filepath: str, split: bool = False) -> tuple:
    """Open a file in the connected VS Code client via the remote CLI.

    With split=True a marker is written first; the REAI Open File extension
    uses it to move the file into a split editor group (ViewColumn.Beside).
    Returns (ok, message).
    """
    code_bin = _find_code_cli()
    if not code_bin:
        return False, "VS Code CLI not found on this server"
    if not os.path.isfile(filepath):
        return False, f"File not found: {filepath}"
    try:
        if split:
            try:
                with open(SPLIT_REQUEST_MARKER, "w", encoding="utf-8") as f:
                    json.dump({"path": filepath}, f)
            except Exception as e:
                logging.warning("open-file: could not write split marker: %s", e)
        # pm2 injects Node IPC channel vars into child processes; they make the
        # VS Code CLI's bundled node binary abort with SIGABRT ("core dumped").
        # Strip them (and any other pm2 runtime vars) before spawning.
        safe_env = dict(os.environ)
        for k in (
            "NODE_CHANNEL_FD",
            "NODE_CHANNEL_SERIALIZATION_MODE",
            "NODE_APP_INSTANCE",
            "NODE_OPTIONS",
        ):
            safe_env.pop(k, None)
        result = subprocess.run(
            [code_bin, "--reuse-window", filepath],
            capture_output=True,
            text=True,
            timeout=20,
            env=safe_env,
            cwd="/REAIupdate",
        )
        return result.returncode == 0, (result.stderr or result.stdout or "ok").strip()[:300]
    except subprocess.TimeoutExpired:
        return False, "Timed out waiting for the VS Code CLI"
    except Exception as e:
        return False, str(e)


@app.post("/api/news/open-file/{dev_name}")
async def news_open_file(dev_name: str, split: bool = False, _=Depends(require_auth)):
    """Open a news listing's dev_data JSON file in the VS Code editor.

    - Default: opens in the current editor group (via the remote `code` CLI,
      so it works from the integrated browser too).
    - ``?split=1``: opens it in a split editor group beside the current editor
      (uses the REAI Open File extension marker; falls back to a normal open
      if the extension is not installed).
    """
    filepath = _resolve_dev_data_file(dev_name)
    if not filepath:
        raise HTTPException(status_code=404, detail=f"No dev_data file found for '{dev_name}'")
    ok, msg = _open_in_vscode(filepath, split=split)
    if not ok:
        raise HTTPException(status_code=500, detail=f"Failed to open file in VS Code: {msg}")
    return {"ok": True, "file": filepath, "split": split, "message": msg}


# ── Spanish Locale ─────────────────────────────────────────────────────────

@app.get("/api/listings/{qdrant_id}/es")
async def get_spanish_locale(qdrant_id: str, _=Depends(require_auth)):
    """Fetch Spanish locale field data from Webflow for this listing."""
    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points:
        raise HTTPException(status_code=404, detail="Not found")

    webflow_id = points[0].payload.get("webflow_item_id")
    if not webflow_id:
        return {"es_fields": {}}  # No Webflow ID, no Spanish data

    s = create_session_with_retries()
    s.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"

    es_locale_id = os.getenv("WEBFLOW_LOCALE_ID_ES")
    if not es_locale_id:
        return {"es_fields": {}}

    try:
        url = f"https://api.webflow.com/v2/collections/{WEBFLOW_COLLECTION_ID}/items/{webflow_id}"
        res = s.get(url, params={"cmsLocaleId": es_locale_id})
        res.raise_for_status()
        es_data = res.json().get("fieldData", {})
        return {"es_fields": es_data}
    except Exception as e:
        logging.warning(f"Could not fetch ES locale for {webflow_id}: {e}")
        return {"es_fields": {}}


@app.put("/api/listings/{qdrant_id}/es")
async def save_spanish_locale(qdrant_id: str, request: Request, _=Depends(require_auth)):
    """Save Spanish locale fields directly to Webflow ES locale (NOT Qdrant)."""
    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points:
        raise HTTPException(status_code=404, detail="Not found")

    webflow_id = points[0].payload.get("webflow_item_id")
    if not webflow_id:
        raise HTTPException(status_code=400, detail="No Webflow ID for this listing")

    es_locale_id = os.getenv("WEBFLOW_LOCALE_ID_ES")
    if not es_locale_id:
        raise HTTPException(status_code=400, detail="WEBFLOW_LOCALE_ID_ES not configured")

    body = await request.json()
    field_data = body.get("field_data", {})

    s = create_session_with_retries()
    s.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"

    # PATCH only the ES locale — do NOT touch Qdrant or the primary locale
    result = patch_item(s, WEBFLOW_COLLECTION_ID, webflow_id, field_data, cms_locale_ids=[es_locale_id])

    return {"status": "ok", "fields_updated": list(field_data.keys())}


# ── Task Queue ─────────────────────────────────────────────────────────────

class CreateTaskPayload(BaseModel):
    source: str
    task_type: str
    listing: str
    summary: str
    details: dict | None = None
    priority: int = 0


class UpdateTaskPayload(BaseModel):
    status: str
    notes: str | None = None


class RunOrchestratorPayload(BaseModel):
    dev_name: str


class RegistryPutPayload(BaseModel):
    listing_name: str
    drive_url: str
    status: str = "pending"


class RegistryPatchPayload(BaseModel):
    drive_url: str | None = None
    status: str | None = None


# ── Development Registry ─────────────────────────────────────────────────

@app.get("/api/registry")
async def list_registry_endpoint(
    status: Optional[str] = None,
    _=Depends(require_auth),
):
    """List all entries in the development registry (drive URL catalog)."""
    from lib.registry import list_registry
    return {"entries": list_registry(status=status)}


@app.post("/api/registry")
async def create_registry_endpoint(
    payload: RegistryPutPayload,
    _=Depends(require_auth),
):
    """Add a new entry to the registry (e.g. a development not on BaseTotal)."""
    from lib.registry import set_registry
    set_registry(payload.listing_name, payload.drive_url, status=payload.status)
    return {"status": "ok", "listing_name": payload.listing_name, "drive_url": payload.drive_url}


@app.patch("/api/registry/{slug}")
async def patch_registry_endpoint(
    slug: str,
    payload: RegistryPatchPayload,
    _=Depends(require_auth),
):
    """Update drive_url and/or status for an existing registry entry."""
    from lib.registry import get_registry, set_registry

    entry = get_registry(slug)
    if not entry:
        raise HTTPException(status_code=404, detail="Not found in registry")

    new_url = payload.drive_url if payload.drive_url is not None else entry["drive_url"]
    new_status = payload.status if payload.status is not None else entry["status"]
    set_registry(entry["listing_name"], new_url, status=new_status)
    return {"status": "ok", "slug": slug, "drive_url": new_url, "status": new_status}


@app.get("/api/tasks")
async def api_list_tasks(
    id: Optional[str] = None,
    status: Optional[str] = None,
    source: Optional[str] = None,
    task_type: Optional[str] = None,
    listing: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    _=Depends(require_auth),
):
    """List tasks with optional filters, or fetch a single task by ``?id=``.

    Returns ``{"tasks": [...], "total": N, "limit": N, "offset": N}``.
    When ``?id=`` is provided, ``total`` is 0 or 1 and ``tasks`` contains
    a single element (or an empty list if not found).
    """
    try:
        if id:
            task = get_task(id)
            return {
                "tasks": [task] if task else [],
                "total": 1 if task else 0,
                "limit": 1,
                "offset": 0,
            }

        tasks, total = list_tasks(
            status=status,
            source=source,
            task_type=task_type,
            listing=listing,
            limit=limit,
            offset=offset,
        )
        return {
            "tasks": tasks,
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/tasks", status_code=status.HTTP_201_CREATED)
async def api_create_task(payload: CreateTaskPayload, _=Depends(require_auth)):
    """Create a manual task. Pipeline scripts should call
    ``lib.task_queue.create_task()`` directly instead.
    """
    try:
        task_id = create_task(
            source=payload.source,
            task_type=payload.task_type,
            listing=payload.listing,
            summary=payload.summary,
            details=payload.details,
            priority=payload.priority,
        )
        return {"task_id": task_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.patch("/api/tasks/{task_id}")
async def api_update_task(task_id: str, payload: UpdateTaskPayload, _=Depends(require_auth)):
    """Update a task's status and optionally add notes."""
    try:
        ok = update_task_status(task_id, payload.status, notes=payload.notes)
        if not ok:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"status": "ok"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/tasks/stats")
async def api_task_stats(_=Depends(require_auth)):
    """Return counts by status for the notification bell.

    Returns ``{"pending": N, "in_progress": N, "completed": N, "dismissed": N}``.
    """
    try:
        stats = get_task_stats()
        return stats
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/orchestrator/run")
async def api_run_orchestrator(
    payload: RunOrchestratorPayload,
    _=Depends(require_auth),
):
    """Run the ingestion pipeline for a single development.

    Creates an ``in_progress`` task, spawns the orchestrator as a background
    subprocess, and returns the task ID immediately. Poll
    ``GET /api/tasks?id={task_id}`` for completion status.
    """
    dev_name = payload.dev_name.strip()
    if not dev_name:
        raise HTTPException(status_code=400, detail="dev_name is required")

    try:
        # ── Concurrency check ──
        in_progress_tasks, _ = list_tasks(
            status="in_progress",
            listing=dev_name,
            limit=1,
            offset=0,
        )
        if in_progress_tasks:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Orchestrator already running for '{dev_name}' (task {in_progress_tasks[0]['id']})",
            )

        # ── Create in_progress task ──
        task_id = create_task(
            source="orchestrator",
            task_type="ingestion_complete",
            listing=dev_name,
            summary=f"{dev_name}: ingestion in progress\u2026",
            priority=1,
        )
        update_task_status(task_id, "in_progress")

        # ── Spawn subprocess with log capture ──
        env = os.environ.copy()
        env["REAI_TASK_ID"] = task_id
        safe_name = "".join(c if c.isalnum() else "_" for c in dev_name)
        timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        orch_log_filename = f"orchestrator_{safe_name}_{timestamp_str}.log"
        orch_log_dir = "reai_orchestrator_logs"
        os.makedirs(orch_log_dir, exist_ok=True)
        orch_log_path = os.path.join(orch_log_dir, orch_log_filename)
        with open(orch_log_path, "w") as orch_log:
            subprocess.Popen(
                [PYTHON_BIN, "orchestrators/orchestrator.py", "--development", dev_name],
                cwd="/REAIupdate",
                env=env,
                stdout=orch_log,
                stderr=subprocess.STDOUT,
            )

        return {"task_id": task_id}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Orchestrator Logs ─────────────────────────────────────────────────────

@app.get("/api/orchestrator/logs")
async def get_orchestrator_logs(
    listing: Optional[str] = None,
    file: Optional[str] = None,
    lines: int = 50,
    _=Depends(require_auth),
):
    """List or read orchestrator log files.

    Without ``?file=``, lists log files for a development (``?listing=``).
    With ``?file=``, returns the last N lines of a specific log file.
    """
    log_dir = "reai_orchestrator_logs"
    if not os.path.isdir(log_dir):
        return {"files": []} if not file else {"content": ""}

    if file:
        # Sanitize: prevent directory traversal
        safe_name = os.path.basename(file)
        filepath = os.path.join(log_dir, safe_name)
        if not os.path.exists(filepath):
            raise HTTPException(status_code=404, detail="Log file not found")
        try:
            with open(filepath, encoding="utf-8", errors="replace") as f:
                all_lines = f.readlines()
            tail = all_lines[-lines:]
            return {
                "filename": safe_name,
                "total_lines": len(all_lines),
                "lines": tail,
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    # List log files filtered by development name, sorted newest first
    files = []
    if listing:
        safe_name = "".join(c if c.isalnum() else "_" for c in listing)
        for fname in os.listdir(log_dir):
            if fname.endswith(".log") and safe_name.lower() in fname.lower():
                fpath = os.path.join(log_dir, fname)
                files.append((fname, os.path.getmtime(fpath)))
        files.sort(key=lambda x: x[1], reverse=True)
        files = [f[0] for f in files]
    else:
        all_files = []
        for fname in os.listdir(log_dir):
            if fname.endswith(".log"):
                fpath = os.path.join(log_dir, fname)
                all_files.append((fname, os.path.getmtime(fpath)))
        all_files.sort(key=lambda x: x[1], reverse=True)
        files = [f[0] for f in all_files][:100]

    return {"files": files}


@app.post("/api/orchestrator/check-locked")
async def api_check_locked_drives(_=Depends(require_auth)):
    """Check pending basetotal tasks for locked Google Drive folders and archive them."""
    try:
        proc = subprocess.Popen(
            ["python3", "scripts/check_locked_drives.py"],
            cwd="/REAIupdate",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        stdout, _ = proc.communicate(timeout=300)
        output = stdout.decode("utf-8") if stdout else ""
        return {"status": "ok" if proc.returncode == 0 else "error", "output": output}
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="Locked drive check timed out")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Basetotal Sync ─────────────────────────────────────────────────────────

@app.post("/api/basetotal/sync")
async def api_basetotal_sync(_=Depends(require_auth)):
    """Run the basetotal sync script in a subprocess."""
    try:
        proc = subprocess.Popen(
            ["python3", "scripts/sync_basetotal.py"],
            cwd="/REAIupdate",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        stdout, _ = proc.communicate(timeout=120)
        output = stdout.decode("utf-8") if stdout else ""
        return {"status": "ok" if proc.returncode == 0 else "error", "output": output}
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="basetotal sync timed out")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── dev_data CRUD ─────────────────────────────────────────────────────────

@app.get("/api/dev-data")
async def api_list_dev_data(
    name: Optional[str] = None,
    uningested: Optional[bool] = False,
    _=Depends(require_auth),
):
    """List dev_data JSON files.

    If ``?name=`` is given, returns the single file content.
    If ``?uningested=true``, filters to files without a Qdrant entry.
    """
    if name:
        filepath = os.path.join(DEV_DATA_DIR, name if name.endswith(".json") else f"{name}.json")
        if not os.path.exists(filepath):
            raise HTTPException(status_code=404, detail=f"dev_data/{name}.json not found")
        with open(filepath, encoding="utf-8") as f:
            return {"payload": json.load(f)}

    files: list[str] = []
    if os.path.isdir(DEV_DATA_DIR):
        for fname in sorted(os.listdir(DEV_DATA_DIR)):
            if fname.endswith(".json") and not fname.startswith("template") and not fname.startswith("backup"):
                files.append(fname)

    if uningested:
        qdrant_names: set[str] = set()
        try:
            points, _ = qc.scroll(
                collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                limit=10000,
                with_payload=True,
            )
            for p in points:
                dn = p.payload.get("development_name", "")
                if dn:
                    qdrant_names.add(make_slug(dn))
        except Exception:
            pass

        filtered: list[str] = []
        for fname in files:
            slug = make_slug(fname[:-5])
            if slug not in qdrant_names:
                filtered.append(fname)
        files = filtered

    return {"files": files, "count": len(files)}


class DevDataPayload(BaseModel):
    development_name: str
    city: str = ""
    region: str = ""
    property_type: str = ""
    brochure_url: str = ""
    price_list_url: str = ""
    availability_map_url: str = ""
    financing_plan_url: str = ""
    developer_profile_url: str = ""
    technical_specs_url: str = ""
    finishes_list_url: str = ""
    master_plan_url: str = ""
    video_tour_url: str = ""
    gmaps_url: str = ""
    delivery_date: str = ""
    marketer: str = ""
    drive_url: str = ""


@app.post("/api/dev-data", status_code=status.HTTP_201_CREATED)
async def api_create_dev_data(payload: DevDataPayload, _=Depends(require_auth)):
    """Create a new dev_data JSON file. Filename derived from development_name."""
    if not payload.development_name:
        raise HTTPException(status_code=400, detail="development_name is required")

    filename_slug = payload.development_name.strip().replace(" ", "_")
    filepath = os.path.join(DEV_DATA_DIR, f"{filename_slug}.json")

    if os.path.exists(filepath):
        raise HTTPException(status_code=409, detail=f"dev_data/{filename_slug}.json already exists")

    data = {
        "development_name": payload.development_name,
        "city": payload.city,
        "region": payload.region,
        "property_type": payload.property_type,
        "brochure_url": payload.brochure_url,
        "price_list_url": payload.price_list_url,
        "availability_map_url": payload.availability_map_url,
        "financing_plan_url": payload.financing_plan_url,
        "developer_profile_url": payload.developer_profile_url,
        "technical_specs_url": payload.technical_specs_url,
        "finishes_list_url": payload.finishes_list_url,
        "master_plan_url": payload.master_plan_url,
        "video_tour_url": payload.video_tour_url,
        "gmaps_url": payload.gmaps_url,
        "delivery_date": payload.delivery_date,
        "marketer": payload.marketer,
        "drive_url": payload.drive_url,
    }

    os.makedirs(DEV_DATA_DIR, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    logging.info("Created dev_data/%s.json", filename_slug)
    return {"status": "created", "file": f"{filename_slug}.json"}


@app.put("/api/dev-data/{name}")
async def api_update_dev_data(name: str, payload: DevDataPayload, _=Depends(require_auth)):
    """Update an existing dev_data JSON file."""
    filename = name if name.endswith(".json") else f"{name}.json"
    filepath = os.path.join(DEV_DATA_DIR, filename)

    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail=f"dev_data/{filename} not found")

    data = {
        "development_name": payload.development_name,
        "city": payload.city,
        "region": payload.region,
        "property_type": payload.property_type,
        "brochure_url": payload.brochure_url,
        "price_list_url": payload.price_list_url,
        "availability_map_url": payload.availability_map_url,
        "financing_plan_url": payload.financing_plan_url,
        "developer_profile_url": payload.developer_profile_url,
        "technical_specs_url": payload.technical_specs_url,
        "finishes_list_url": payload.finishes_list_url,
        "master_plan_url": payload.master_plan_url,
        "video_tour_url": payload.video_tour_url,
        "gmaps_url": payload.gmaps_url,
        "delivery_date": payload.delivery_date,
        "marketer": payload.marketer,
        "drive_url": payload.drive_url,
    }

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    logging.info("Updated dev_data/%s", filename)
    return {"status": "updated", "file": filename}


@app.delete("/api/dev-data/{name}")
async def api_delete_dev_data(name: str, _=Depends(require_auth)):
    """Delete a dev_data JSON file."""
    filename = name if name.endswith(".json") else f"{name}.json"
    filepath = os.path.join(DEV_DATA_DIR, filename)

    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail=f"dev_data/{filename} not found")

    os.remove(filepath)
    logging.info("Deleted dev_data/%s", filename)
    return {"status": "deleted", "file": filename}


# ── Entry point ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8002)
