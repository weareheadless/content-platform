import os
import requests
import logging
from datetime import datetime

# --- 1. SETUP ---
try:
    from dotenv import load_dotenv
    load_dotenv()
    from qdrant_client import QdrantClient
except ImportError:
    print("❌ Missing libraries. Run: pip install python-dotenv qdrant-client requests")
    exit(1)

try:
    from lib import sql_source
except ImportError:  # legacy Qdrant-only environments
    sql_source = None

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_WIDGETS_COLLECTION_ID") 
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

SOURCE_COLLECTION = "city_investment_briefs"
WIDGET_ITEM_NAME = "Properties Market Intelligence"

# --- 2. DATA PROCESSING (Strict Read-Only) ---

def find_macro_stats(payload):
    """
    Locates the 'macro' stats dictionary regardless of nesting.
    Prioritizes the User's new JSON structure.
    """
    # 1. Direct Root Access (Target Structure)
    if 'macro' in payload:
        return payload['macro']
    
    # 2. Nested in market_stats (Migration/Legacy Support)
    if 'market_stats' in payload:
        ms = payload['market_stats']
        # Case A: market_stats contains macro
        if isinstance(ms, dict) and 'macro' in ms:
            return ms['macro']
        # Case B: market_stats IS the stats object (Old Schema)
        if isinstance(ms, dict) and 'city_sell_through' in ms:
            return ms
            
    return None

def get_data_stats(client=None):
    """
    Fetches data and identifies the Market Leader (Highest Sell-Through)
    instead of calculating averages (No Math Rule).
    """
    if sql_source is not None and sql_source.source() == "sql":
        payloads = sql_source.city_brief_payloads()
        coverage = sql_source.city_coverage()
    else:
        try:
            points, _ = client.scroll(collection_name=SOURCE_COLLECTION, limit=100, with_payload=True)
        except Exception as e:
            logger.error(f"Failed to scroll Qdrant: {e}")
            return None
        payloads = [p.payload for p in points]
        coverage = {}

    if not payloads:
        logger.warning("No city briefs returned.")
        return None

    # DEBUG: Print structure of the first record to help diagnosis
    logger.info(f"🔍 DEBUG: Payload Keys found in first record: {list(payloads[0].keys())}")

    cities = []
    
    # Track the highest median $/m² for the static box. Sell-through died with
    # the Qdrant inventory data; MCP has no sold/availability source, so the
    # real SQL metrics are median price and tracked-development coverage.
    median_leader = None
    max_median = -1.0

    for payload in payloads:
        name = payload.get('city_name', 'Unknown')
        
        # Extract Macro Stats
        macro = find_macro_stats(payload)
        
        if not macro:
            logger.warning(f"Skipping {name}: Could not find 'macro' block in payload.")
            continue

        # Extract Metrics (Safe Get)
        median_pps = macro.get('city_median_pps')

        if median_pps is None or median_pps <= 0:
            logger.warning(f"Skipping {name}: no median price (PPS: {median_pps})")
            continue

        tracked = coverage.get(sql_source.city_key(name), 0) if coverage else 0
        city_data = {
            "name": name,
            "median_pps": median_pps,
            "tracked": tracked
        }
        cities.append(city_data)

        if median_pps > max_median:
            max_median = median_pps
            median_leader = city_data

    # Sort ticker by median price (high to low)
    cities.sort(key=lambda x: x['median_pps'], reverse=True)

    return {
        "leader": median_leader,
        "cities": cities
    }

# --- 3. HTML GENERATION (The "Pro" Monitor) ---
def generate_monitor_html(data):
    if not data or not data['cities']: return ""

    # Investor Dark Mode Palette
    colors = {
        "bg": "#09090b",       # Zinc-950
        "surface": "#18181b",  # Zinc-900
        "border": "#27272a",   # Zinc-800
        "text_main": "#e4e4e7", # Zinc-200
        "text_sub": "#a1a1aa",  # Zinc-400
        "accent": "#ff6314",    # Brand Orange
        "success": "#22c55e",   # Green
        "blue": "#3b82f6",      # Blue
        "red": "#ef4444"        # Red
    }

    # 1. Build Ticker Items
    ticker_content = ""
    for city in data['cities']:
        tracked = city['tracked']
        val_color = colors['success'] if tracked >= 8 else (
            colors['text_main'] if tracked >= 3 else colors['text_sub'])

        # Formatting: no decimals for price
        price_fmt = f"${city['median_pps']:,.0f}"
        tracked_fmt = f"{tracked}"

        ticker_content += f"""
        <div style="display: inline-flex; align-items: center; margin-right: 48px; height: 100%;">
            <!-- City Name -->
            <div style="font-weight: 800; color: {colors['text_main']}; margin-right: 16px; font-size: 14px; letter-spacing: 0.5px;">
                {city['name'].upper()}
            </div>
            
            <!-- Metric 1: Tracked developments -->
            <div style="display: flex; flex-direction: column; justify-content: center; margin-right: 20px;">
                <div style="font-size: 9px; font-weight: 600; color: {colors['text_sub']}; letter-spacing: 0.5px; text-transform: uppercase;">Tracked</div>
                <div style="font-size: 14px; font-weight: 700; color: {val_color}; line-height: 1.2;">
                    {tracked_fmt} <span style="font-size:10px;">devs</span>
                </div>
            </div>

            <!-- Metric 2: Median Price -->
            <div style="display: flex; flex-direction: column; justify-content: center; border-left: 1px solid {colors['border']}; padding-left: 16px;">
                <div style="font-size: 9px; font-weight: 600; color: {colors['text_sub']}; letter-spacing: 0.5px; text-transform: uppercase;">Median Price</div>
                <div style="font-size: 14px; font-weight: 600; color: {colors['text_main']}; line-height: 1.2;">
                    {price_fmt}<span style="font-size: 10px; color: {colors['text_sub']};">/m²</span>
                </div>
            </div>
        </div>
        """

    # 2. Build Static Leader Box (highest median $/m²)
    leader = data['leader']
    if leader:
        leader_name = leader['name']
        leader_pps = leader['median_pps']
    else:
        leader_name = "N/A"
        leader_pps = 0

    return f"""
    <div data-market-monitor style="width: 100%; background: {colors['bg']}; border-bottom: 1px solid {colors['border']}; font-family: 'Segoe UI', system-ui, sans-serif; color: {colors['text_main']}; height: 60px; display: flex; overflow: hidden; user-select: none;">
        
        <!-- Static Box: Top median market -->
        <div style="flex-shrink: 0; display: flex; align-items: center; padding: 0 24px; background: {colors['surface']}; border-right: 1px solid {colors['border']}; z-index: 10; box-shadow: 4px 0 12px rgba(0,0,0,0.3);">
            <div style="margin-right: 16px;">
                <div style="font-size: 9px; font-weight: 700; color: {colors['accent']}; letter-spacing: 1px; text-transform: uppercase; margin-bottom: 3px;">
                    TOP MEDIAN: {leader_name.upper()}
                </div>
                <div style="display: flex; align-items: baseline; gap: 6px;">
                    <span style="font-size: 18px; font-weight: 800; color: #fff; line-height: 1;">${leader_pps:,.0f}</span>
                    <span style="font-size: 10px; font-weight: 600; color: {colors['text_sub']}; text-transform: uppercase;">USD/m²</span>
                </div>
            </div>
        </div>

        <!-- Scrolling Ticker -->
        <div style="flex-grow: 1; display: flex; align-items: center; overflow: hidden; position: relative;">
            <!-- Fade Gradients -->
            <div style="position: absolute; left: 0; top: 0; bottom: 0; width: 40px; background: linear-gradient(to right, {colors['bg']}, transparent); z-index: 5;"></div>
            <div style="position: absolute; right: 0; top: 0; bottom: 0; width: 40px; background: linear-gradient(to left, {colors['bg']}, transparent); z-index: 5;"></div>
            
            <!-- Animation Loop -->
            <div style="display: inline-block; white-space: nowrap; animation: marquee 60s linear infinite; padding-left: 20px; will-change: transform;">
                {ticker_content} {ticker_content} {ticker_content}
            </div>
        </div>

        <style>
            @keyframes marquee {{
                0% {{ transform: translateX(0); }}
                100% {{ transform: translateX(-33.33%); }}
            }}
        </style>
    </div>
    """

# --- 4. WEBFLOW SYNC ---
def get_webflow_field_slug(collection_id, api_key):
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    headers = {"Authorization": f"Bearer {api_key}", "accept": "application/json"}
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        for f in r.json().get('fields', []):
            if f['type'] == 'RichText': return f['slug']
    except Exception as e:
        logger.error(f"Error fetching schema: {e}")
    return None

def run_sync():
    if sql_source is not None and sql_source.source() == "sql":
        client = None
        logger.info("SQL mode: reading city briefs from the MCP catalog")
    else:
        logger.info("Initializing Qdrant Client...")
        client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    logger.info("Fetching Data...")
    data = get_data_stats(client)
    
    if not data or not data['cities']: 
        logger.warning("No valid city data found. Aborting.")
        return

    logger.info(f"Generating HTML for {len(data['cities'])} cities...")
    html = generate_monitor_html(data)

    try:
        from lib import site_publish
    except ImportError:  # legacy environments without the site publisher
        site_publish = None

    # The site is the destination: the properties page reads this dataset and
    # swaps the exported snapshot. This is the same contract as the market
    # ticker, daily pick and weekly report datasets.
    if site_publish is not None:
        path = site_publish.write_dataset("market-monitor", {"en": html, "es": html})
        logger.info("📤 Market monitor dataset published: %s", path)
        if not site_publish.webflow_configured():
            logger.info("Webflow mirror retired; skipping the CMS widget sync.")
            return

    field_slug = get_webflow_field_slug(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not field_slug:
        logger.error("Could not find Rich Text field in Webflow Collection.")
        return

    # Update Webflow Item in every locale (primary + ES), then publish.
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json", "content-type": "application/json"}
    list_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"

    locales = {"primary": None, "es": None}
    site_id = os.getenv("WEBFLOW_SITE_ID")
    if site_id:
        try:
            res = requests.get(f"{WEBFLOW_API_BASE_URL}/sites/{site_id}", headers=headers)
            data = res.json().get('locales', {})
            locales["primary"] = data.get('primary', {}).get('cmsLocaleId')
            locales["es"] = next(
                (loc.get('cmsLocaleId') for loc in data.get('secondary', [])
                 if str(loc.get('tag', '')).lower().startswith('es')),
                None,
            )
        except Exception as e:
            logger.warning(f"Locale lookup failed (primary only): {e}")

    try:
        r = requests.get(list_url, headers=headers)
        r.raise_for_status()
        items = r.json().get('items', [])
        item_id = next((i['id'] for i in items if i['fieldData'].get('name') == WIDGET_ITEM_NAME), None)

        for locale_id, label in ((locales["primary"], "primary"), (locales["es"], "es")):
            if locale_id is None and label == "es":
                continue
            payload = {
                "isArchived": False, "isDraft": False,
                "fieldData": {
                    "name": WIDGET_ITEM_NAME,
                    "slug": "investor-toolbar",
                    field_slug: html
                }
            }
            if locale_id:
                payload["cmsLocaleId"] = locale_id
            if item_id:
                requests.patch(f"{list_url}/{item_id}", json=payload, headers=headers)
                logger.info(f"✅ Market Monitor patched ({label})")
            else:
                created = requests.post(list_url, json=payload, headers=headers)
                item_id = created.json().get('id')
                logger.info(f"✅ Market Monitor created ({label})")

        if item_id:
            locale_ids = [lid for lid in (locales["primary"], locales["es"]) if lid]
            publish_item = {"id": item_id}
            if locale_ids:
                publish_item["localeIds"] = locale_ids
            requests.post(f"{list_url}/publish", json={"items": [publish_item]}, headers=headers)
            logger.info(f"🚀 Market Monitor published live (locales: {len(locale_ids) or 'all'})")

        # Localized pages (ES) only pick up CMS changes after a site publish.
        if site_id and os.getenv("WEBFLOW_PUBLISH_SITE", "true").lower() == "true":
            try:
                domains = requests.get(
                    f"{WEBFLOW_API_BASE_URL}/sites/{site_id}/custom_domains",
                    headers=headers, timeout=30).json()
                domain_ids = [d['id'] for d in domains.get('customDomains', [])]
                requests.post(
                    f"{WEBFLOW_API_BASE_URL}/sites/{site_id}/publish",
                    json={"publishToWebflowSubdomain": True, "customDomains": domain_ids},
                    headers=headers, timeout=60)
                logger.info("🌍 Site published (localized pages refreshed)")
            except Exception as e:
                logger.warning(f"Site publish failed (item is still live): {e}")

    except Exception as e:
        logger.error(f"Webflow Sync Failed: {e}")

if __name__ == "__main__":
    run_sync()
