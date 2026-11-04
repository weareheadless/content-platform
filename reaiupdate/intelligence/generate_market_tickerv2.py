import requests
import os
import logging
import uuid
import re
import copy
from datetime import datetime
from typing import List, Dict, Any

try:
    from dotenv import load_dotenv
    load_dotenv()
    from qdrant_client import QdrantClient
except ImportError as e:
    print(f"❌ Missing libraries: {e}")
    exit(1)

try:
    from lib import sql_source
except ImportError:  # keeps the legacy path usable if lib is missing
    sql_source = None

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

from lib import site_publish

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_DEV_COLLECTION = os.getenv("QDRANT_DEV_COLLECTION", "seo_optimized_listings")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_WIDGETS_COLLECTION_ID") 
WEBFLOW_MARKETING_COLLECTION_ID = os.getenv("WEBFLOW_MARKETING_COLLECTION_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

SOURCE_COLLECTION = "city_investment_briefs" 
WIDGET_ITEM_NAME = "Homepage Market Ticker"

def get_qdrant_client():
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set in .env file.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

# --- 1. DATA AGGREGATION (MARKET DATA) ---
def extract_data_from_payload(payload):
    macro = {}
    if 'macro' in payload:
        return payload['macro']
    if 'market_stats' in payload:
        ms = payload['market_stats']
        if isinstance(ms, dict):
            if 'macro' in ms: return ms['macro']
            elif 'city_median_pps' in ms: return ms
    return macro

def _qdrant_client_safe():
    if not QDRANT_URL or not QDRANT_API_KEY:
        return None
    try:
        return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    except Exception as e:
        logger.warning("Qdrant fallback unavailable: %s", e)
        return None


def get_city_stats(client: QdrantClient = None) -> Dict[str, Any]:
    if sql_source is not None and sql_source.source() == "sql":
        logger.info("📊 Pulling City Macro Data from MCP SQLite (market_snapshots)...")
        stats = sql_source.city_metrics_map()
        if stats:
            return stats
        # Transition fallback: briefs move to SQL with the Monday benchmark.
        logger.warning("No SQL city briefs yet; falling back to Qdrant macro data.")
        client = client or _qdrant_client_safe()
        if client is None:
            return {}
    logger.info(f"📊 Pulling City Macro Data from {SOURCE_COLLECTION}...")
    stats = {}
    try:
        records, _ = client.scroll(collection_name=SOURCE_COLLECTION, limit=100, with_payload=True)
        for record in records:
            p = record.payload
            city = p.get('city_name', 'Unknown').strip().title()
            macro = extract_data_from_payload(p)
            
            if macro:
                stats[city.lower()] = {
                    "pps": macro.get('city_median_pps', 0),
                    "st": macro.get('sell_through', 0)
                }
    except Exception as e:
        logger.error(f"❌ Qdrant Error fetching macro: {e}")
    return stats

# --- 2. PULSE NEWS EXTRACTION (VISUALS & UPDATES) ---
def get_qdrant_developments(qc: QdrantClient = None) -> dict:
    if sql_source is not None and sql_source.source() == "sql":
        index = sql_source.development_index()
        return {
            key: {
                "property_url": value.get("property_url") or "#",
                "city": (value.get("city") or "Riviera Maya").title(),
                "image_url": value.get("image_url") or None,
            }
            for key, value in index.items()
        }
    meta_map = {}
    try:
        results, _ = qc.scroll(collection_name=QDRANT_DEV_COLLECTION, limit=5000, with_payload=True)
        for point in results:
            p = point.payload
            name = p.get('development_name')
            if not name: continue
            
            best_image = None
            images = p.get('images',[])
            if images:
                images.sort(key=lambda x: x.get("quality_score", 0), reverse=True)
                best_image = images[0]

            meta_map[name.lower().strip()] = {
                "property_url": p.get('property_url', '#'),
                "city": p.get('city', 'Riviera Maya').title(),
                "image_url": best_image.get('url') if best_image else None,
            }
    except Exception as e:
        logger.error(f"Qdrant DEV fetch failed: {e}")
    return meta_map

def extract_dev_name_from_pulse(pulse_name: str, qdrant_meta: dict) -> tuple:
    if not pulse_name: return "", {}
    lower_title = pulse_name.lower()
    known_names = sorted(qdrant_meta.keys(), key=len, reverse=True)
    for known_name in known_names:
        if known_name in lower_title:
            return known_name.title(), qdrant_meta[known_name]
    return pulse_name.split(':')[0].strip(), {}

def fetch_recent_news(qc: QdrantClient = None) -> list:
    if sql_source is not None and sql_source.source() == "sql":
        logger.info("📡 Fetching Latest Pulse News from MCP SQLite (wire_items)...")
        dev_meta = get_qdrant_developments()
        raw_items = sql_source.recent_news(days=30, limit=15)
    else:
        logger.info("📡 Fetching Latest Pulse News from Qdrant...")
        from lib.news_store import fetch_recent_news as qdrant_fetch_recent

        dev_meta = get_qdrant_developments(qc)
        raw_items = qdrant_fetch_recent(qc, limit=15, days=30)
    recent_items = []

    for item in raw_items:
        pulse_name = item.get('short_title', 'Update')
        raw_summary = item.get('twitter_summary', '')
        summary = re.sub(r'<[^>]+>', '', raw_summary).strip()
        if len(summary) > 105:
            summary = summary[:102] + "..."

        dev_name, enrichment = extract_dev_name_from_pulse(pulse_name, dev_meta)
        city = item.get('city') or enrichment.get('city', 'Riviera Maya')
        property_url = enrichment.get('property_url') or item.get('property_url') or "#"

        recent_items.append({
            "title": pulse_name,
            "summary": summary,
            "city": city,
            "image_url": enrichment.get('image_url') or item.get('main_image'),
            "property_url": property_url
        })

    logger.info(f"Loaded {len(recent_items)} news items.")
    return recent_items

def generate_ticker_data(qc: QdrantClient = None):
    city_stats = get_city_stats(qc)
    news_items = fetch_recent_news(qc)
    
    for news in news_items:
        c_key = sql_source.city_key(news['city']) if sql_source is not None \
            else news['city'].lower()
        stats = city_stats.get(c_key, {})
        news['pps'] = stats.get('pps', 0)
        st_val = stats.get('st', 0)
        news['st'] = st_val * 100 if st_val <= 1 else st_val
        
    return news_items

# --- 3. TRANSLATION (GEMINI) ---
def localize_url(url):
    if not url or url == '#': return url
    if url.startswith('/'): 
        return f"/es{url}" if not url.startswith('/es') else url
    if "casamigo.net" in url:
        if "/es/" in url or url.endswith("/es"): return url
        return url.replace("casamigo.net", "casamigo.net/es")
    return url

def translate_data_to_es(data_en):
    logger.info("🌍 Translating Data to Spanish via OpenRouter...")
    from lib.llm_utils import call_llm_with_retry

    data_es = copy.deepcopy(data_en)
    texts =[]
    for d in data_es:
        texts.extend([d['title'], d['summary']])

    prompt = "Translate the following real estate news segments from English to Spanish (Mexico). Use professional institutional real estate terminology. Return ONLY the translations separated by '|||'. Do not add formatting or brackets.\n\n" + " ||| ".join(texts)
    
    try:
        # lib.llm_utils.call_llm_with_retry has no temperature kwarg
        text = call_llm_with_retry(prompt, max_tokens=4096)
        if not text:
            return data_es
        
        text = re.sub(r'^(Translation|Traducción):\s*', '', text, flags=re.IGNORECASE)
        parts = [p.strip() for p in text.split('|||')]
        
        if len(parts) == len(texts):
            for i, d in enumerate(data_es):
                d['title'] = parts[i*2]
                d['summary'] = parts[i*2 + 1]
        else:
            logger.warning("Gemini translation count mismatch, using English fallback for some items.")
    except Exception as e:
        logger.error(f"Gemini API translation failed: {e}")

    for d in data_es:
        d['property_url'] = localize_url(d['property_url'])

    return data_es

# --- 4. HTML GENERATION (MULTI-LOCALE) ---
def generate_ticker_html(data: List[Dict[str, Any]], locale: str = "en") -> str:
    if not data: return ""

    # Locale Strings
    if locale == "es":
        btn_view = "VER PROPIEDAD ↗"
        btn_news = "LEER NOTICIA"
        lbl_avg = "Prom"
        lbl_sold = "Vendido"
        lbl_active = "Activo"
        lbl_meta = "INTELIGENCIA DE MERCADO EN VIVO • ACTUALIZADO:"
        lbl_fallback = "NOTICIA"
    else:
        btn_view = "VIEW LISTING ↗"
        btn_news = "READ NEWS"
        lbl_avg = "Avg"
        lbl_sold = "Sold"
        lbl_active = "Active"
        lbl_meta = "LIVE MARKET INTELLIGENCE • LAST UPDATED:"
        lbl_fallback = "NEWS"

    ticker_items = data + data 
    timestamp = datetime.now().strftime("%H:%M")
    unique_id = str(uuid.uuid4())[:6]

    cards_html = ""
    for item in ticker_items:
        img_html = f'<img src="{item["image_url"]}" class="bz-img" loading="lazy" />' if item.get('image_url') else f'<div class="bz-img-fallback">{lbl_fallback}</div>'
        
        st_val = item.get('st', 0)
        pps_val = item.get('pps', 0)
        
        city_display = item['city'].upper()
        pps_display = f"${pps_val:,.0f}/m²" if pps_val > 0 else "N/A"
        st_display = f"{st_val:.0f}% {lbl_sold}" if st_val > 0 else lbl_active
        
        cards_html += f"""
        <div class="bz-card">
            <!-- ZONE 1: IMAGE (LINKS TO PROPERTY) -->
            <a href="{item['property_url']}" class="bz-img-wrap">
                {img_html}
                <div class="bz-prop-btn">{btn_view}</div>
            </a>
            
            <!-- ZONE 2: TEXT (LINKS TO PROPERTY) -->
            <a href="{item['property_url']}" class="bz-content">
                <div class="bz-title">{item['title']}</div>
                <div class="bz-summary">{item['summary']}</div>
                
                <div class="bz-footer">
                    <div class="bz-stats">
                        <div style="color: #e4e4e7; font-weight:700; margin-bottom:2px;">
                            <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="#ff6314" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right:3px; vertical-align:-1px;"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path><circle cx="12" cy="10" r="3"></circle></svg>
                            {city_display}
                        </div>
                        <div>{lbl_avg} {pps_display} • <span style="color:#22c55e; font-weight:600;">{st_display}</span></div>
                    </div>
                    <div class="bz-news-btn">{btn_news} <span class="bz-arrow">→</span></div>
                </div>
            </a>
        </div>
        """

    return f"""
    <div id="bz-{unique_id}" class="bz-container">
        <style>
            .bz-container * {{ box-sizing: border-box; }}
            .bz-container {{ width: 100%; overflow: hidden; background: #ffffff; padding: 16px 0; font-family: 'Segoe UI', system-ui, sans-serif; position: relative; border-top: 1px solid #e4e4e7; border-bottom: 1px solid #e4e4e7; }}
            .bz-container::before {{ content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 60px; z-index: 2; pointer-events: none; background: linear-gradient(to right, #ffffff, transparent); }}
            .bz-container::after {{ content: ""; position: absolute; right: 0; top: 0; bottom: 0; width: 60px; z-index: 2; pointer-events: none; background: linear-gradient(to left, #ffffff, transparent); }}
            .bz-track {{ display: flex; gap: 16px; width: max-content; animation: bz-scroll 90s linear infinite; padding: 0 20px; will-change: transform; }}
            .bz-track:hover {{ animation-play-state: paused; }}
            @keyframes bz-scroll {{ 0% {{ transform: translateX(0); }} 100% {{ transform: translateX(-50%); }} }}

            /* SPLIT-ACTION CARD */
            .bz-card {{ display: flex; flex-direction: row; width: 380px; min-width: 380px; height: 135px; background: #111111; border: 1px solid #27272a; border-radius: 10px; overflow: hidden; flex-shrink: 0; transition: border-color 0.2s ease, box-shadow 0.2s ease; }}
            .bz-card:hover {{ border-color: #3f3f46; box-shadow: 0 10px 25px rgba(0,0,0,0.15); }}
            .bz-img-wrap {{ width: 125px; height: 100%; position: relative; display: block; flex-shrink: 0; background: #18181b; text-decoration: none; overflow: hidden; }}
            .bz-img {{ width: 100%; height: 100%; object-fit: cover; transition: transform 0.3s ease; }}
            .bz-img-fallback {{ width: 100%; height: 100%; background: linear-gradient(135deg, #3f3f46, #18181b); display: flex; align-items: center; justify-content: center; color: #52525b; font-size: 15px; font-weight: 800; }}
            .bz-prop-btn {{ position: absolute; bottom: 8px; left: 8px; right: 8px; background: rgba(0, 0, 0, 0.65); backdrop-filter: blur(4px); -webkit-backdrop-filter: blur(4px); color: #ffffff; font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; text-align: center; padding: 5px 0; border-radius: 4px; border: 1px solid rgba(255, 255, 255, 0.15); transition: background 0.2s ease, border-color 0.2s ease; }}
            .bz-img-wrap:hover .bz-img {{ transform: scale(1.05); }}
            .bz-img-wrap:hover .bz-prop-btn {{ background: #ff6314; border-color: #ff6314; }}
            .bz-content {{ display: flex; flex-direction: column; flex-grow: 1; padding: 12px 14px; text-decoration: none; transition: background 0.2s ease; }}
            .bz-content:hover {{ background: #18181b; }}
            .bz-title {{ font-size: 13px; font-weight: 700; color: #ffffff; line-height: 1.3; margin-bottom: 6px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
            .bz-summary {{ font-size: 11px; color: #a1a1aa; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
            .bz-footer {{ margin-top: auto; border-top: 1px solid #27272a; padding-top: 8px; display: flex; justify-content: space-between; align-items: flex-end; }}
            .bz-stats {{ font-size: 10px; color: #a1a1aa; display: flex; flex-direction: column; }}
            .bz-news-btn {{ font-size: 10px; font-weight: 700; color: #ff6314; text-transform: uppercase; display: flex; align-items: center; gap: 4px; letter-spacing: 0.5px; }}
            .bz-arrow {{ transition: transform 0.2s ease; }}
            .bz-content:hover .bz-arrow {{ transform: translateX(3px); }}
            .bz-meta-footer {{ text-align: center; margin-top: 12px; font-size: 9px; color: #a1a1aa; font-weight: 600; text-transform: uppercase; letter-spacing: 1.5px; }}
        </style>
        <div class="bz-track">{cards_html}</div>
        <div class="bz-meta-footer">{lbl_meta} {timestamp}</div>
    </div>
    """

# --- 5. WEBFLOW SYNC (MULTI-LOCALE PATCH & PUBLISH) ---
def get_site_locales():
    locales = {}
    if not WEBFLOW_SITE_ID: return locales
    url = f"{WEBFLOW_API_BASE_URL}/sites/{WEBFLOW_SITE_ID}"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        data = r.json().get('locales', {})
        locales['primary'] = data.get('primary', {}).get('cmsLocaleId')
        locales['secondary'] = next((loc.get('cmsLocaleId') for loc in data.get('secondary',[]) if loc.get('tag', '').lower().startswith('es')), None)
    except Exception as e:
        logger.error(f"Failed to fetch Webflow Locales: {e}")
    return locales

def get_target_field_slug(collection_id, api_key):
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    headers = {"Authorization": f"Bearer {api_key}", "accept": "application/json"}
    try:
        r = requests.get(url, headers=headers)
        rich_text_fields = [f for f in r.json().get('fields', []) if f['type'] == 'RichText']
        for p in['html', 'code', 'widget', 'embed', 'body']:
            for f in rich_text_fields:
                if p in f['slug'].lower(): return f['slug']
        return rich_text_fields[0]['slug'] if rich_text_fields else None
    except: return None

def run_sync():
    if sql_source is not None and sql_source.source() == "sql":
        client = None
    else:
        client = get_qdrant_client()
    data_en = generate_ticker_data(client)
    if not data_en: 
        logger.warning("No data generated. Exiting.")
        return

    if not site_publish.webflow_configured():
        html_en = generate_ticker_html(data_en, locale="en")
        html_es = generate_ticker_html(translate_data_to_es(data_en), locale="es")
        path = site_publish.write_dataset("market-ticker", {"en": html_en, "es": html_es})
        logger.info("Webflow mirror retired; ticker written to %s", path)
        return

    field_slug = get_target_field_slug(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    locales = get_site_locales()
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0", "content-type": "application/json"}
    
    # Get existing item
    list_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
    try:
        r = requests.get(list_url, headers=headers)
        items = r.json().get('items',[])
        target_item = next((i for i in items if i.get('fieldData', {}).get('name') == WIDGET_ITEM_NAME), None)
        item_id = target_item['id'] if target_item else None
        
        # 1. Create Shell if it doesn't exist
        if not item_id:
            payload = {"isArchived": False, "isDraft": False, "fieldData": {"name": WIDGET_ITEM_NAME, "slug": "homepage-market-ticker"}}
            if locales.get('primary'): payload['cmsLocaleId'] = locales['primary']
            r_create = requests.post(list_url, json=payload, headers=headers)
            r_create.raise_for_status()
            item_id = r_create.json().get('id')
            logger.info("🆕 Created new Widget Item Shell")

        # 2. Patch Primary Locale (English)
        html_en = generate_ticker_html(data_en, locale="en")
        payload_en = {"isArchived": False, "isDraft": False, "fieldData": {"name": WIDGET_ITEM_NAME, field_slug: html_en}}
        if locales.get('primary'): payload_en['cmsLocaleId'] = locales['primary']
        
        requests.patch(f"{list_url}/{item_id}", json=payload_en, headers=headers)
        logger.info("✅ Primary Locale (EN) Patched")

        # 3. Patch Secondary Locale (Spanish)
        es_locale_id = locales.get('secondary')
        if es_locale_id:
            data_es = translate_data_to_es(data_en)
            html_es = generate_ticker_html(data_es, locale="es")
            
            payload_es = {"isArchived": False, "isDraft": False, "fieldData": {"name": WIDGET_ITEM_NAME, field_slug: html_es}, "cmsLocaleId": es_locale_id}
            requests.patch(f"{list_url}/{item_id}", json=payload_es, headers=headers)
            logger.info("✅ Secondary Locale (ES) Patched")

        # 4. Final Publish
        pub_url = f"{list_url}/publish"
        requests.post(pub_url, json={"items":[{"id": item_id}]}, headers=headers)
        logger.info("🚀 Market Intelligence Ticker Published Live on all Locales!")

    except Exception as e:
        logger.error(f"❌ Webflow Sync Error: {e}")

if __name__ == "__main__":
    run_sync()
