import os
import requests
import logging
from datetime import datetime
import statistics

# --- 1. SETUP ---
try:
    from dotenv import load_dotenv
    load_dotenv()
    from qdrant_client import QdrantClient
except ImportError:
    print("❌ Missing libraries. Run: pip install python-dotenv qdrant-client requests")
    exit(1)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_WIDGETS_COLLECTION_ID") 
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

SOURCE_COLLECTION = "city_investment_briefs"
WIDGET_ITEM_NAME = "Investor Toolbar" # New Name

# --- 2. DATA PROCESSING ---
def calculate_regional_stats(points):
    """Aggregates data from all cities into a single 'Regional' view."""
    total_units = 0
    total_sold_units = 0 # inferred from absorption
    pps_values = []
    undervalued_opportunities = []

    for p in points:
        stats = p.payload.get('market_stats', {})
        city_name = p.payload.get('city_name', 'Unknown')
        
        # 1. Inventory Logic
        units = stats.get('total_units', 0)
        rate = stats.get('city_absorption_rate', 0)
        total_units += units
        # Reverse calc: how many sold?
        sold = int(units * (rate / 100))
        total_sold_units += sold

        # 2. Price Logic
        avg_pps = stats.get('city_avg_pps', 0)
        if avg_pps > 0: pps_values.append(avg_pps)

        # 3. Opportunity Logic (Collect all 'Undervalued' neighborhoods)
        for nh in stats.get('top_value', []):
            if nh.get('delta', 0) < -5: # Only show significant deals (>5% discount)
                undervalued_opportunities.append({
                    "city": city_name,
                    "name": nh['name'],
                    "delta": nh['delta'],
                    "price": nh['avg_pps']
                })

    # Global Calculations
    regional_avg_pps = statistics.mean(pps_values) if pps_values else 0
    regional_absorption = (total_sold_units / total_units * 100) if total_units > 0 else 0
    
    # Sort opportunities by best discount
    undervalued_opportunities.sort(key=lambda x: x['delta'])

    return {
        "avg_pps": regional_avg_pps,
        "absorption": regional_absorption,
        "total_active": total_units - total_sold_units,
        "opportunities": undervalued_opportunities
    }

# --- 3. HTML GENERATOR (THE TOOLBAR) ---
def generate_toolbar_html(stats):
    colors = {
        "bg": "#18181b",       # Dark Zinc (Pro Look)
        "text": "#ffffff",
        "accent": "#ff6314",   # Orange
        "border": "#27272a",
        "green": "#22c55e",
        "sub": "#a1a1aa"
    }

    # Generate Scrolling Ticker Items
    ticker_items = ""
    for op in stats['opportunities']:
        ticker_items += f"""
        <div style="display: inline-flex; align-items: center; margin-right: 32px; font-size: 13px;">
            <span style="color: {colors['sub']}; margin-right: 6px;">{op['city']} › {op['name']}</span>
            <span style="color: {colors['green']}; font-weight: 700;">{op['delta']:.1f}% Below Mkt</span>
        </div>
        """

    return f"""
    <div style="width: 100%; background: {colors['bg']}; border-bottom: 1px solid {colors['accent']}; font-family: system-ui, -apple-system, sans-serif; color: {colors['text']}; box-shadow: 0 4px 12px rgba(0,0,0,0.15);">
        <div style="max-width: 1400px; margin: 0 auto; display: flex; flex-wrap: wrap; align-items: center; height: 50px;">
            
            <div style="display: flex; align-items: center; padding: 0 24px; height: 100%; border-right: 1px solid {colors['border']}; min-width: 200px;">
                <div style="margin-right: 12px;">
                    <div style="font-size: 10px; color: {colors['sub']}; text-transform: uppercase; font-weight: 700; letter-spacing: 0.5px;">Market Velocity</div>
                    <div style="font-size: 14px; font-weight: 800; color: {colors['accent']};">{stats['absorption']:.1f}% Sold</div>
                </div>
                <div style="width: 60px; height: 4px; background: #3f3f46; border-radius: 2px;">
                    <div style="width: {stats['absorption']}%; background: {colors['accent']}; height: 100%; border-radius: 2px;"></div>
                </div>
            </div>

            <div style="display: flex; align-items: center; padding: 0 24px; height: 100%; border-right: 1px solid {colors['border']};">
                <div>
                    <div style="font-size: 10px; color: {colors['sub']}; text-transform: uppercase; font-weight: 700; letter-spacing: 0.5px;">Avg Benchmark</div>
                    <div style="font-size: 14px; font-weight: 700;">${stats['avg_pps']:,.0f}<span style="font-size: 11px; color: {colors['sub']}; font-weight: 400;">/m²</span></div>
                </div>
            </div>

            <div style="flex-grow: 1; overflow: hidden; white-space: nowrap; position: relative; display: flex; align-items: center; height: 100%; mask-image: linear-gradient(90deg, transparent, black 20px, black 95%, transparent);">
                <div style="display: inline-block; padding-left: 24px; animation: marquee 30s linear infinite;">
                    {ticker_items} {ticker_items} </div>
            </div>

            <div style="padding: 0 24px; display: none; @media (min-width: 768px) {{ display: block; }}">
                <div style="display: flex; align-items: center; gap: 6px;">
                    <div style="width: 8px; height: 8px; background: {colors['green']}; border-radius: 50%; box-shadow: 0 0 8px {colors['green']};"></div>
                    <span style="font-size: 11px; font-weight: 600; color: {colors['sub']};">LIVE DATA</span>
                </div>
            </div>

        </div>
        
        <style>
            @keyframes marquee {{
                0% {{ transform: translateX(0); }}
                100% {{ transform: translateX(-50%); }}
            }}
        </style>
    </div>
    """

# --- 4. EXECUTION ---
def run():
    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    points, _ = client.scroll(collection_name=SOURCE_COLLECTION, limit=100, with_payload=True)
    
    if not points:
        logger.error("❌ No data found.")
        return

    # Process Data
    regional_stats = calculate_regional_stats(points)
    
    # Generate HTML
    html_content = generate_toolbar_html(regional_stats)

    # Webflow Update Logic (Same as before)
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json", "content-type": "application/json"}
    
    # 1. Get Field Slug
    field_slug = None
    r = requests.get(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}", headers=headers)
    for f in r.json().get('fields', []):
        if f['type'] == 'RichText': field_slug = f['slug']
    
    if not field_slug: return

    # 2. Update Item
    items = requests.get(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items", headers=headers).json().get('items', [])
    item_id = next((i['id'] for i in items if i['fieldData'].get('name') == WIDGET_ITEM_NAME), None)

    payload = {
        "isArchived": False, "isDraft": False,
        "fieldData": {
            "name": WIDGET_ITEM_NAME,
            "slug": "investor-toolbar", # Unique slug
            field_slug: html_content
        }
    }

    if item_id:
        requests.patch(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{item_id}/live", json=payload, headers=headers)
        logger.info(f"✅ Toolbar UPDATED")
    else:
        requests.post(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/live", json=payload, headers=headers)
        logger.info(f"✅ Toolbar CREATED")

if __name__ == "__main__":
    run()

