import requests
import os
import logging
import uuid
from datetime import datetime
from typing import List, Dict, Any

try:
    from dotenv import load_dotenv
    load_dotenv()
    from qdrant_client import QdrantClient
except ImportError as e:
    print(f"❌ Missing libraries: {e}")
    exit(1)

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_WIDGETS_COLLECTION_ID") 
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

SOURCE_COLLECTION = "city_investment_briefs" 
WIDGET_ITEM_NAME = "Homepage Market Ticker"

def get_qdrant_client():
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set in .env file.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

# --- 1. DATA AGGREGATION ---
def extract_data_from_payload(payload, city_name):
    macro = {}
    regions = []
    
    if 'macro' in payload and 'regions' in payload:
        return payload['macro'], payload['regions']

    if 'market_stats' in payload:
        ms = payload['market_stats']
        if isinstance(ms, dict):
            if 'macro' in ms: macro = ms['macro']
            elif 'city_median_pps' in ms: macro = ms
            if 'regions' in ms: regions = ms['regions']
    
    return macro, regions

def fetch_market_data(client: QdrantClient) -> Dict[str, Any]:
    logger.info(f"📊 Pulling Market Data from {SOURCE_COLLECTION}...")
    try:
        records, _ = client.scroll(collection_name=SOURCE_COLLECTION, limit=100, with_payload=True)
    except Exception as e:
        logger.error(f"❌ Qdrant Error: {e}")
        return {"items": [], "total_units": 0}

    all_regions = []
    total_market_units = 0
    seen_fingerprints = set()

    for record in records:
        p = record.payload
        city_name = p.get('city_name', 'Unknown')
        macro, regions_list = extract_data_from_payload(p, city_name)
        
        city_median = macro.get('city_median_pps')
        total_inv = macro.get('total_inventory', 0)
        if total_inv: total_market_units += total_inv

        if not city_median or not regions_list: continue

        for r in regions_list:
            r_name = r.get('name', '').strip()
            if not r_name or r_name.lower() == "unknown": continue 

            r_pps = r.get('median_pps', 0)
            r_st = r.get('sell_through', 0) 
            r_inv = r.get('inventory', 0)

            if r_inv < 3 or r_pps == 0: continue

            fingerprint = f"{city_name.lower()}|{r_name.lower()}"
            if fingerprint in seen_fingerprints: continue
            seen_fingerprints.add(fingerprint)

            delta_pct = 0
            if city_median > 0:
                delta_pct = ((r_pps - city_median) / city_median) * 100

            all_regions.append({
                "city": city_name,
                "region": r_name,
                "url": f"/cities/{city_name.lower().replace(' ', '-')}", 
                "pps": r_pps,
                "delta": delta_pct,
                "sell_through": r_st * 100,
                "inventory": r_inv
            })

    all_regions.sort(key=lambda x: x['sell_through'], reverse=True)
    return {"items": all_regions[:30], "total_units": total_market_units}

# --- 2. HTML GENERATION (Height Increased to 120px) ---
def generate_ticker_html(data: Dict[str, Any]) -> str:
    logger.info("🎨 Designing Ticker (Height 120px)...")
    
    regions_data = data['items']
    if not regions_data: return ""

    ticker_items = regions_data + regions_data 
    timestamp = datetime.now().strftime("%H:%M")
    unique_id = str(uuid.uuid4())[:6]

    cards_html = ""
    for item in ticker_items:
        if item['delta'] > 2:
            trend_col = "#ef4444"
            trend_txt = f"+{item['delta']:.0f}% vs City"
            trend_bg = "rgba(239, 68, 68, 0.15)"
        elif item['delta'] < -2:
            trend_col = "#22c55e"
            trend_txt = f"{item['delta']:.0f}% vs City"
            trend_bg = "rgba(34, 197, 94, 0.15)"
        else:
            trend_col = "#d4d4d8"
            trend_txt = "Avg Rate"
            trend_bg = "rgba(255, 255, 255, 0.1)"

        st_val = item['sell_through']
        st_color = "#ff6314" if st_val > 50 else "#3b82f6"
        region_display = item['region'] if item['region'] else "Market Area"

        cards_html += f"""
        <a href="{item['url']}" class="bz-card">
            <!-- HEADER -->
            <div class="bz-head">
                <span class="bz-city">{item['city'].upper()}</span>
                <span class="bz-badge" style="color: {trend_col}; background: {trend_bg};">
                    {trend_txt}
                </span>
            </div>
            
            <!-- REGION (Grows to fill space) -->
            <div class="bz-region">
                {region_display}
            </div>
            
            <!-- STATS (Fixed Bottom) -->
            <div class="bz-stats">
                <div class="bz-col">
                    <div class="bz-val">${item['pps']:,.0f}</div>
                    <div class="bz-lbl">Median Price</div>
                </div>
                <div class="bz-col" style="text-align: right;">
                    <div class="bz-val" style="color: {st_color};">{st_val:.0f}%</div>
                    <div class="bz-lbl">Sell-Through</div>
                </div>
            </div>
        </a>
        """

    # NEW PREFIX 'bz-' (Big Zone) to flush cache
    return f"""
    <div id="bz-{unique_id}" class="bz-container">
        <style>
            .bz-container * {{ box-sizing: border-box; }}
            .bz-container {{
                width: 100%; overflow: hidden; background: #ffffff; 
                padding: 10px 0;
                font-family: 'Segoe UI', system-ui, sans-serif; position: relative;
                border-top: 1px solid #e4e4e7; border-bottom: 1px solid #e4e4e7;
            }}
            .bz-container::before {{ content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 40px; z-index: 2; pointer-events: none; background: linear-gradient(to right, #ffffff, transparent); }}
            .bz-container::after {{ content: ""; position: absolute; right: 0; top: 0; bottom: 0; width: 40px; z-index: 2; pointer-events: none; background: linear-gradient(to left, #ffffff, transparent); }}
            
            .bz-track {{ display: flex; gap: 12px; width: max-content; animation: bz-scroll 60s linear infinite; padding: 0 20px; will-change: transform; }}
            .bz-track:hover {{ animation-play-state: paused; }}
            @keyframes bz-scroll {{ 0% {{ transform: translateX(0); }} 100% {{ transform: translateX(-50%); }} }}

            /* CARD: 190x120px (Increased Height) */
            .bz-card {{
                display: flex; flex-direction: column; 
                width: 190px; min-width: 190px; 
                height: 120px; /* INCREASED from 105px */
                background: #18181b; 
                border: 1px solid #27272a; border-radius: 8px; padding: 12px;
                text-decoration: none; transition: transform 0.15s ease; flex-shrink: 0;
            }}
            .bz-card:hover {{ transform: translateY(-2px); border-color: #ff6314; }}

            /* HEADER - Fixed */
            .bz-head {{ 
                flex: 0 0 auto; 
                display: flex; justify-content: space-between; align-items: center; 
                margin-bottom: 4px;
            }}
            .bz-city {{ font-size: 8px; font-weight: 700; color: #e4e4e7; text-transform: uppercase; letter-spacing: 0.5px; opacity: 0.9; }}
            .bz-badge {{ font-size: 8px; font-weight: 600; padding: 2px 5px; border-radius: 3px; white-space: nowrap; }}
            
            /* REGION - Grow */
            .bz-region {{ 
                flex: 1 1 auto; /* Grow to fill the new extra space */
                display: flex; align-items: center; 
                min-height: 30px; 
                font-size: 15px; font-weight: 800; color: #ffffff; 
                line-height: 1.1; 
                overflow: hidden; white-space: nowrap; text-overflow: ellipsis;
            }}
            
            /* STATS - Fixed */
            .bz-stats {{ 
                flex: 0 0 auto; 
                display: flex; justify-content: space-between; align-items: flex-end; 
                border-top: 1px solid #3f3f46; 
                padding-top: 8px; /* Slightly more breathing room */
            }}
            .bz-col {{ width: 48%; }}
            .bz-val {{ font-size: 12px; font-weight: 700; color: #ffffff; line-height: 1; margin-bottom: 2px; }}
            .bz-lbl {{ font-size: 8px; color: #d4d4d8; text-transform: uppercase; font-weight: 500; white-space: nowrap; }}
            
            .bz-footer {{ text-align: center; margin-top: 6px; font-size: 8px; color: #a1a1aa; }}
        </style>

        <div class="bz-track">
            {cards_html}
        </div>
        
        <div class="bz-footer">
            UPDATED: {timestamp} • Tracking {data['total_units']:,} Listings
        </div>
    </div>
    """

# --- 3. WEBFLOW SYNC ---
def get_target_field_slug(collection_id, api_key):
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    headers = {"Authorization": f"Bearer {api_key}", "accept": "application/json"}
    try:
        r = requests.get(url, headers=headers)
        rich_text_fields = [f for f in r.json().get('fields', []) if f['type'] == 'RichText']
        if not rich_text_fields: return None
        for p in ['html', 'code', 'widget', 'embed', 'body']:
            for f in rich_text_fields:
                if p in f['slug'].lower(): return f['slug']
        return rich_text_fields[0]['slug']
    except: return None

def run_sync():
    client = get_qdrant_client()
    data = fetch_market_data(client)
    if not data['items']: return
    
    html = generate_ticker_html(data)
    field_slug = get_target_field_slug(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json", "content-type": "application/json"}
    list_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
    
    try:
        r = requests.get(list_url, headers=headers)
        items = r.json().get('items', [])
        target_item = next((i for i in items if i.get('fieldData', {}).get('name') == WIDGET_ITEM_NAME), None)
        
        payload = {
            "isArchived": False, "isDraft": False,
            "fieldData": {
                "name": WIDGET_ITEM_NAME,
                "slug": "homepage-market-ticker",
                field_slug: html 
            }
        }

        if target_item:
            requests.patch(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{target_item['id']}/live", json=payload, headers=headers)
            logger.info(f"✅ Widget Updated")
        else:
            requests.post(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/live", json=payload, headers=headers)
            logger.info(f"✅ Widget Created")

    except Exception as e:
        logger.error(f"❌ Sync Error: {e}")

if __name__ == "__main__":
    run_sync()
