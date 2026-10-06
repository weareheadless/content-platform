import os
import requests
import logging
import re
import random
from datetime import datetime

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
WIDGET_ITEM_NAME = "Sidebar Market Depth"
CITY_PAGE_PREFIX = "/cities" 

# --- 2. DATA PROCESSING ---
def create_slug(text):
    text = text.lower()
    text = re.sub(r'[^a-z0-9\s-]', '', text) 
    text = re.sub(r'\s+', '-', text) 
    return text

def format_currency(value):
    return f"${value:,.0f}"

def get_market_intelligence(client):
    """
    1. Harvests ALL valid insights from ALL cities.
    2. Mixes them into a single global deck.
    3. Chunks them into fully populated slides.
    """
    try:
        points, _ = client.scroll(collection_name=SOURCE_COLLECTION, limit=100, with_payload=True)
    except Exception as e:
        logger.error(f"Error fetching data: {e}")
        return []

    # Pools for Global Mixing
    pool_value = []
    pool_volume = []
    pool_premium = []
    pool_benchmarks = []

    processed_cities = set()

    # --- STEP 1: HARVEST DATA ---
    for p in points:
        city = p.payload.get('city_name', 'Unknown').strip()
        if city in processed_cities: continue
        processed_cities.add(city)

        stats = p.payload.get('market_stats', {})
        city_slug = create_slug(city)
        city_url = f"{CITY_PAGE_PREFIX}/{city_slug}"

        # Helper to create Item Object
        def make_item(name, badge, bg, col, meta, icon):
            return {
                "title": name,
                "subtitle": city,
                "url": city_url,
                "icon": icon,
                "badge_text": badge,
                "badge_bg": bg, "badge_color": col,
                "meta": meta
            }

        # A. Value Picks
        for r in stats.get('top_value', []):
            if r.get('delta', 0) <= -1 and r.get('avg_pps', 0) > 100:
                pool_value.append(make_item(
                    r['name'], 
                    f"{abs(r['delta']):.0f}% Under", 
                    "#ecfccb", "#3f6212", 
                    "vs City Avg", "💎"
                ))

        # B. Volume Picks (Sell-Through)
        for r in stats.get('top_volume', []):
            st = r.get('sell_through', 0) or r.get('absorption', 0)
            if st > 0:
                val_disp = st * 100 if st < 1 else st
                if val_disp > 1: # Filter tiny numbers
                    pool_volume.append(make_item(
                        r['name'], 
                        f"{val_disp:.0f}% Sold", 
                        "#fff7ed", "#c2410c", 
                        "Sell-Through", "🔥"
                    ))

        # C. Premium Picks
        for r in stats.get('top_premium', []):
            if r.get('delta', 0) >= 5 and r.get('avg_pps', 0) > 100:
                pool_premium.append(make_item(
                    r['name'], 
                    f"+{r['delta']:.0f}% Prem.", 
                    "#f3e8ff", "#6b21a8", 
                    "vs City Avg", "🏆"
                ))

        # D. City Benchmark (1 per city)
        studio_data = stats.get('type_stats', {}).get('Studio')
        city_avg = stats.get('city_avg_pps', 0)
        
        if studio_data and studio_data.get('avg_pps', 0) > 100:
            pool_benchmarks.append(make_item(
                "Studio Avg", 
                format_currency(studio_data.get('avg_pps', 0)), 
                "#f4f4f5", "#52525b", 
                "Avg $/m²", "🏙️"
            ))
        elif city_avg > 100:
            pool_benchmarks.append(make_item(
                "Market Avg", 
                format_currency(city_avg), 
                "#f4f4f5", "#52525b", 
                "Avg $/m²", "📊"
            ))

    # --- STEP 2: BUILD MIXED DECK ---
    # Interleave lists to ensure variety in every slide
    deck = []
    
    # Sort pools by quality (Value: lowest delta, Volume: highest sell-through) - Optional but good
    # For now, we assume Qdrant returned sorted lists or we just shuffle for discovery
    random.shuffle(pool_value)
    random.shuffle(pool_volume)
    random.shuffle(pool_benchmarks)
    random.shuffle(pool_premium)

    max_len = max(len(pool_value), len(pool_volume), len(pool_benchmarks))
    
    for i in range(max_len):
        # 1. Value (Deal)
        if i < len(pool_value): deck.append(pool_value[i])
        # 2. Volume (Hot)
        if i < len(pool_volume): deck.append(pool_volume[i])
        # 3. Benchmark (Context)
        if i < len(pool_benchmarks): deck.append(pool_benchmarks[i])
        # 4. Premium (Occasional)
        if i < len(pool_premium): deck.append(pool_premium[i])

    if not deck: return []

    # --- STEP 3: CREATE FULL SLIDES ---
    all_slides = []
    chunk_size = 3
    
    for i in range(0, len(deck), chunk_size):
        slide = deck[i:i + chunk_size]
        
        # If slide is incomplete, fill it from the start of the deck
        fill_idx = 0
        while len(slide) < 3:
            slide.append(deck[fill_idx])
            fill_idx = (fill_idx + 1) % len(deck)
            
        all_slides.append(slide)

    # Limit total slides to keep cycle reasonable (e.g., max 10 slides = 50 seconds)
    return all_slides[:12]

# --- 3. HTML GENERATION ---
def generate_sidebar_widget(slides_data):
    if not slides_data: return ""
    
    slide_duration = 5 
    total_slides = len(slides_data)
    cycle_duration = total_slides * slide_duration
    
    pct_per_slide = 100 / total_slides
    fade_pct = (0.5 / cycle_duration) * 100 
    
    kf_in = f"{fade_pct:.2f}%"
    kf_hold = f"{(pct_per_slide - fade_pct):.2f}%"
    kf_out = f"{pct_per_slide:.2f}%"

    slides_html = ""
    for i, slide_items in enumerate(slides_data):
        delay = i * slide_duration
        
        rows_html = ""
        for item in slide_items:
            rows_html += f"""
            <a href="{item['url']}" class="market-row">
                <!-- Left: Info -->
                <div class="row-left">
                    <div class="icon-box">{item['icon']}</div>
                    <div class="text-group">
                        <span class="main-title">{item['title']}</span>
                        <span class="sub-title">{item['subtitle']}</span>
                    </div>
                </div>
                
                <!-- Right: Data -->
                <div class="row-right">
                    <div class="static-data">
                        <span class="badge" style="color: {item['badge_color']}; background: {item['badge_bg']};">
                            {item['badge_text']}
                        </span>
                        <span class="meta-label">{item['meta']}</span>
                    </div>
                    <!-- Hover Layer -->
                    <div class="hover-cta">
                        View Analysis &rarr;
                    </div>
                </div>
            </a>
            """
            
        slides_html += f"""
        <div class="slide-group" style="animation-duration: {cycle_duration}s; animation-delay: {delay}s;">
            {rows_html}
        </div>
        """

    return f"""
    <div class="market-depth-widget">
        <!-- HEADER -->
        <div class="widget-header">
            <div class="header-left">
                <div class="live-dot"></div>
                <span class="header-text">Live Market Depth</span>
            </div>
            <div class="header-right">
               <span class="pulse-text">UPDATED</span>
            </div>
        </div>

        <!-- CONTENT -->
        <div class="slides-viewport">
            {slides_html}
        </div>

        <!-- PROGRESS -->
        <div class="progress-track">
            <div class="progress-fill" style="animation-duration: {cycle_duration}s;"></div>
        </div>
    </div>

    <style>
        /* CONTAINER */
        .market-depth-widget {{
            width: 100%;
            height: 180px; 
            background: #ffffff;
            border: 1px solid #e4e4e7;
            border-radius: 12px;
            overflow: hidden;
            position: relative;
            font-family: 'Inter', -apple-system, sans-serif;
            box-shadow: 0 1px 2px rgba(0,0,0,0.04);
            display: flex; flex-direction: column;
            cursor: default;
        }}

        /* HEADER */
        .widget-header {{
            height: 28px; flex-shrink: 0;
            padding: 0 12px;
            background: #fafafa;
            border-bottom: 1px solid #f4f4f5;
            display: flex; justify-content: space-between; align-items: center;
        }}
        .header-left {{ display: flex; align-items: center; gap: 6px; }}
        .header-text {{ font-size: 10px; font-weight: 700; color: #52525b; text-transform: uppercase; letter-spacing: 0.5px; }}
        .live-dot {{ width: 6px; height: 6px; background: #22c55e; border-radius: 50%; animation: blink-dot 2s infinite; }}
        .pulse-text {{ font-size: 8px; font-weight: 700; color: #ff6314; opacity: 0.8; }}

        /* VIEWPORT */
        .slides-viewport {{ position: relative; flex-grow: 1; width: 100%; overflow: hidden; }}

        /* SLIDE GROUP */
        .slide-group {{
            position: absolute; top: 0; left: 0; width: 100%; height: 100%;
            display: flex; flex-direction: column; 
            justify-content: center;
            gap: 0;
            padding: 0;
            background: white;
            opacity: 0; pointer-events: none; z-index: 0;
            animation-name: slide-sequence;
            animation-iteration-count: infinite;
            animation-timing-function: linear; 
        }}

        /* ROW STYLING */
        .market-row {{
            display: flex; justify-content: space-between; align-items: center;
            padding: 0 12px;
            height: 48px; 
            text-decoration: none;
            border-left: 3px solid transparent; 
            transition: background 0.1s ease, border-color 0.1s ease;
            position: relative;
            cursor: pointer;
            border-bottom: 1px dashed #f4f4f5; 
        }}
        .market-row:last-child {{ border-bottom: none; }}
        .market-row:hover {{ background: #f9fafb; border-left-color: #ff6314; }}

        /* LEFT */
        .row-left {{ 
            display: flex; align-items: center; gap: 10px; 
            overflow: hidden; 
            flex: 1; 
            min-width: 0; 
            margin-right: 8px; 
        }}
        .icon-box {{ font-size: 16px; flex-shrink: 0; width: 20px; text-align: center; }}
        .text-group {{ 
            display: flex; flex-direction: column; 
            justify-content: center; 
            overflow: hidden; 
            min-width: 0; 
        }}
        .main-title {{ 
            font-size: 12px; font-weight: 700; color: #18181b; 
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis; 
            line-height: 1.25; 
        }}
        .sub-title {{ 
            font-size: 10px; font-weight: 600; color: #ff6314; 
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis; 
        }}

        /* RIGHT */
        .row-right {{ 
            position: relative; 
            width: 95px; 
            height: 38px;
            flex-shrink: 0;
        }}
        
        /* DATA STACK */
        .static-data {{
            position: absolute; top: 0; right: 0; width: 100%; height: 100%;
            display: flex; flex-direction: column; align-items: flex-end; justify-content: center;
            transition: transform 0.2s cubic-bezier(0.175, 0.885, 0.32, 1.275), opacity 0.2s ease;
            opacity: 1; transform: translateY(0);
        }}
        
        .hover-cta {{
            position: absolute; top: 0; right: 0; width: 100%; height: 100%;
            display: flex; align-items: center; justify-content: flex-end;
            color: #ff6314; font-size: 11px; font-weight: 700;
            opacity: 0; transform: translateY(10px);
            transition: transform 0.2s cubic-bezier(0.175, 0.885, 0.32, 1.275), opacity 0.2s ease;
            background: #f9fafb;
        }}

        .market-row:hover .static-data {{ opacity: 0; transform: translateY(-8px); }}
        .market-row:hover .hover-cta {{ opacity: 1; transform: translateY(0); }}

        /* BADGES */
        .badge {{ 
            font-size: 10px; font-weight: 700; 
            padding: 3px 6px; border-radius: 4px; 
            white-space: nowrap; 
            text-align: right;
            max-width: 100%;
        }}
        .meta-label {{ 
            font-size: 9px; font-weight: 500; color: #a1a1aa; 
            text-transform: uppercase; margin-top: 3px; 
            white-space: nowrap;
            text-align: right;
            width: 100%;
            overflow: hidden; text-overflow: ellipsis;
        }}

        /* PROGRESS BAR */
        .progress-track {{ height: 2px; width: 100%; background: #f4f4f5; }}
        .progress-fill {{ height: 100%; background: #ff6314; width: 0; animation: progress-linear linear infinite; }}

        /* KEYFRAMES */
        @keyframes slide-sequence {{
            0% {{ opacity: 0; transform: translateY(2px); z-index: 0; }}
            {kf_in} {{ opacity: 1; transform: translateY(0); z-index: 10; pointer-events: auto; }}
            {kf_hold} {{ opacity: 1; transform: translateY(0); z-index: 10; pointer-events: auto; }}
            {kf_out} {{ opacity: 0; transform: translateY(-2px); z-index: 0; pointer-events: none; }}
            100% {{ opacity: 0; }}
        }}
        @keyframes blink-dot {{ 0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.4; }} }}
        @keyframes progress-linear {{ 0% {{ width: 0; }} 100% {{ width: 100%; }} }}

        /* PAUSE ANIMATIONS */
        .market-depth-widget:hover .slide-group,
        .market-depth-widget:hover .progress-fill,
        .market-depth-widget:hover .live-dot {{
            animation-play-state: paused !important;
        }}
        .market-depth-widget:hover {{ border-color: #d4d4d8; }}
    </style>
    """

# --- 4. EXECUTION ---
def get_webflow_field_slug(collection_id, api_key):
    try:
        r = requests.get(f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}", headers={"Authorization": f"Bearer {api_key}"})
        for f in r.json().get('fields', []):
            if f['type'] == 'RichText': return f['slug']
    except: return None
    return None

def run_sync():
    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    slides_data = get_market_intelligence(client)
    
    if not slides_data:
        logger.warning("No data found.")
        return

    html = generate_sidebar_widget(slides_data)
    
    field_slug = get_webflow_field_slug(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not field_slug: return

    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json", "content-type": "application/json"}
    list_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
    
    items_resp = requests.get(list_url, headers=headers).json().get('items', [])
    item_id = next((i['id'] for i in items_resp if i['fieldData'].get('name') == WIDGET_ITEM_NAME), None)

    payload = {
        "isArchived": False, "isDraft": False,
        "fieldData": {
            "name": WIDGET_ITEM_NAME,
            "slug": "sidebar-market-depth",
            field_slug: html
        }
    }

    if item_id:
        requests.patch(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{item_id}/live", json=payload, headers=headers)
        logger.info(f"✅ Widget Updated: {WIDGET_ITEM_NAME}")
    else:
        requests.post(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/live", json=payload, headers=headers)
        logger.info(f"✅ Widget Created: {WIDGET_ITEM_NAME}")

if __name__ == "__main__":
    run_sync()
