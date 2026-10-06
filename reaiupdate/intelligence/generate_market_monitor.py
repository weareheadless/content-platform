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
    else:
        try:
            points, _ = client.scroll(collection_name=SOURCE_COLLECTION, limit=100, with_payload=True)
        except Exception as e:
            logger.error(f"Failed to scroll Qdrant: {e}")
            return None
        payloads = [p.payload for p in points]

    if not payloads:
        logger.warning("No city briefs returned.")
        return None

    # DEBUG: Print structure of the first record to help diagnosis
    logger.info(f"🔍 DEBUG: Payload Keys found in first record: {list(payloads[0].keys())}")

    cities = []
    
    # Track the 'Velocity Peak' (Highest Sell-Through) for the static box
    velocity_leader = None
    max_sell_through = -1.0

    for payload in payloads:
        name = payload.get('city_name', 'Unknown')
        
        # Extract Macro Stats
        macro = find_macro_stats(payload)
        
        if not macro:
            logger.warning(f"Skipping {name}: Could not find 'macro' block in payload.")
            continue

        # Extract Metrics (Safe Get)
        sell_through = macro.get('city_sell_through') # Float 0.0 - 1.0
        median_pps = macro.get('city_median_pps')
        inventory = macro.get('total_inventory', 0)

        # Validation: Skip incomplete records
        if sell_through is None or median_pps is None:
            logger.warning(f"Skipping {name}: Incomplete stats (ST: {sell_through}, PPS: {median_pps})")
            continue

        # Normalize Data
        st_percent = sell_through * 100
        
        city_data = {
            "name": name,
            "sell_through": st_percent,
            "median_pps": median_pps,
            "inventory": inventory
        }
        cities.append(city_data)

        # Update Leader (Highest Sell-Through)
        if st_percent > max_sell_through:
            max_sell_through = st_percent
            velocity_leader = city_data

    # Sort Ticker by Sell-Through (High to Low)
    cities.sort(key=lambda x: x['sell_through'], reverse=True)

    return {
        "leader": velocity_leader,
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
        st_val = city['sell_through']
        
        # Logic: Status Colors & Icons
        if st_val > 60: 
            val_color = colors['success'] # Hot
            trend_icon = "🔥" 
        elif st_val < 20: 
            val_color = colors['blue']    # Cold/Opportunity
            trend_icon = "❄️"
        else: 
            val_color = colors['text_main']
            trend_icon = ""

        # Formatting: No decimals for price, 1 decimal for %
        price_fmt = f"${city['median_pps']:,.0f}" 
        st_fmt = f"{st_val:.1f}%"

        ticker_content += f"""
        <div style="display: inline-flex; align-items: center; margin-right: 48px; height: 100%;">
            <!-- City Name -->
            <div style="font-weight: 800; color: {colors['text_main']}; margin-right: 16px; font-size: 14px; letter-spacing: 0.5px;">
                {city['name'].upper()}
            </div>
            
            <!-- Metric 1: Sell-Through -->
            <div style="display: flex; flex-direction: column; justify-content: center; margin-right: 20px;">
                <div style="font-size: 9px; font-weight: 600; color: {colors['text_sub']}; letter-spacing: 0.5px; text-transform: uppercase;">Sell-Through</div>
                <div style="font-size: 14px; font-weight: 700; color: {val_color}; line-height: 1.2;">
                    {st_fmt} <span style="font-size:10px;">{trend_icon}</span>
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

    # 2. Build Static "Leader" Box (No Averages)
    leader = data['leader']
    if leader:
        leader_st = leader['sell_through']
        leader_name = leader['name']
        bar_width = min(leader_st, 100) # Cap visual bar at 100%
    else:
        # Fallback if no leader found
        leader_st = 0
        leader_name = "N/A"
        bar_width = 0

    return f"""
    <div style="width: 100%; background: {colors['bg']}; border-bottom: 1px solid {colors['border']}; font-family: 'Segoe UI', system-ui, sans-serif; color: {colors['text_main']}; height: 60px; display: flex; overflow: hidden; user-select: none;">
        
        <!-- Static Box: Market Leader -->
        <div style="flex-shrink: 0; display: flex; align-items: center; padding: 0 24px; background: {colors['surface']}; border-right: 1px solid {colors['border']}; z-index: 10; box-shadow: 4px 0 12px rgba(0,0,0,0.3);">
            <div style="margin-right: 16px;">
                <div style="font-size: 9px; font-weight: 700; color: {colors['accent']}; letter-spacing: 1px; text-transform: uppercase; margin-bottom: 3px;">
                    VELOCITY PEAK: {leader_name.upper()}
                </div>
                <div style="display: flex; align-items: baseline; gap: 6px;">
                    <span style="font-size: 18px; font-weight: 800; color: #fff; line-height: 1;">{leader_st:.0f}%</span>
                    <span style="font-size: 10px; font-weight: 600; color: {colors['text_sub']}; text-transform: uppercase;">Sold</span>
                </div>
            </div>
            <!-- Visual Bar -->
            <div style="width: 40px; height: 4px; background: {colors['border']}; border-radius: 2px; overflow: hidden;">
                <div style="width: {bar_width}%; background: linear-gradient(90deg, {colors['accent']}, #f59e0b); height: 100%; border-radius: 2px;"></div>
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

    field_slug = get_webflow_field_slug(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not field_slug:
        logger.error("Could not find Rich Text field in Webflow Collection.")
        return

    # Update Webflow Item
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json", "content-type": "application/json"}
    list_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
    
    try:
        r = requests.get(list_url, headers=headers)
        r.raise_for_status()
        items = r.json().get('items', [])
        item_id = next((i['id'] for i in items if i['fieldData'].get('name') == WIDGET_ITEM_NAME), None)

        payload = {
            "isArchived": False, "isDraft": False,
            "fieldData": {
                "name": WIDGET_ITEM_NAME,
                "slug": "investor-toolbar", 
                field_slug: html
            }
        }

        if item_id:
            requests.patch(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{item_id}/live", json=payload, headers=headers)
            logger.info(f"✅ Market Monitor Updated (Live)")
        else:
            requests.post(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/live", json=payload, headers=headers)
            logger.info(f"✅ Market Monitor Created (Live)")
            
    except Exception as e:
        logger.error(f"Webflow Sync Failed: {e}")

if __name__ == "__main__":
    run_sync()
