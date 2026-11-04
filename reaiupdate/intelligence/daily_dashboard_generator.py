# -*- coding: utf-8 -*-
"""
High-Density Institutional Dashboard Generator
1. Fetches Webflow Pulses (last 14 days), filtering STRICTLY for Promos.
2. Fetches published properties from Webflow (Strict Archive/Draft enforcement).
3. Directly maps Qdrant -> Webflow using exact names to extract explicit price ranges.
4. Calculates mutually exclusive Arbitrage, Value Opps, and Promo cards (Institutional Tear-Sheet Layout).
5. Uses Gemini to write an ungated, institutional Market Brief and map the UI carousels.
6. Pushes to Webflow.
"""

import os
import re
import sys
import json
import time
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
import requests
from qdrant_client import QdrantClient

from webflow.blog_article_surface import public_source_url

from lib import site_publish

try:
    from lib import sql_source
except ImportError:  # legacy Qdrant path remains usable
    sql_source = None

load_dotenv()
import logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- Configuration ---
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
WEBFLOW_PULSE_COLLECTION_ID = os.getenv("WEBFLOW_MARKETING_COLLECTION_ID")
WEBFLOW_DASHBOARD_COLLECTION_ID = os.getenv("WEBFLOW_DASHBOARD_COLLECTION_ID")
WEBFLOW_PROPERTIES_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

GOOGLE_VISION_MODEL = os.getenv("LLM_VISION_MODEL", "qwen/qwen3.7-plus")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_DEV_COLLECTION = os.getenv("QDRANT_DEV_COLLECTION", "seo_optimized_listings")

# Math Constants
MIN_DISCOUNT_THRESHOLD = 12.0
MXN_RATE = 18.0 

# --- UI Assets (Injected post-generation) ---
DASHBOARD_ASSETS = """
<style>
  .reai-terminal { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #ffffff; border: 1px solid #eaeaea; border-radius: 8px; overflow: hidden; color: #111; line-height: 1.5; }
  
  /* Ticker & Ungated Intro */
  .reai-ticker { background: #111; color: #fff; display: flex; justify-content: space-between; align-items: center; padding: 12px 24px; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 1px; border-bottom: 2px solid #ff6314; white-space: nowrap; overflow: hidden; }
  .reai-ticker-news-wrapper { flex: 1; margin: 0 24px; overflow: hidden; white-space: nowrap; position: relative; display: flex; align-items: center; }
  .reai-ticker-news { display: inline-block; white-space: nowrap; padding-left: 100%; animation: ticker-marquee 25s linear infinite; }
  .reai-ticker-news:hover { animation-play-state: paused; }
  .reai-ticker-news a { color: #ff6314; font-weight: 600; text-decoration: none; transition: opacity 0.2s; }
  .reai-ticker-news a:hover { opacity: 0.8; text-decoration: underline; }
  .reai-ticker span { display: flex; align-items: center; gap: 8px; }
  .reai-ticker .hl { color: #ff6314; }
  @keyframes ticker-marquee {
    0% { transform: translateX(0); }
    100% { transform: translateX(-100%); }
  }
  
  .reai-intro { padding: 32px; background: #fafafa; border-bottom: 1px solid #eaeaea; }
  .reai-intro-title { margin: 0 0 16px 0; font-size: 20px; font-weight: 800; color: #111; display: flex; align-items: center; gap: 8px; }
  .reai-intro-text { margin: 0; font-size: 15px; color: #333; line-height: 1.7; }
  .reai-intro-text p { margin-top: 0; margin-bottom: 16px; }
  .reai-intro-text p:last-child { margin-bottom: 0; }

  /* Market State Overview (Bull/Bear) */
  .reai-market-state { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 24px; margin-bottom: 8px; }
  @media (max-width: 768px) { .reai-market-state { grid-template-columns: 1fr; } }
  .reai-market-box { padding: 20px; border-radius: 8px; font-size: 14px; line-height: 1.6; border: 1px solid #eaeaea; }
  .reai-box-bull { background: rgba(40,167,69,0.05); border-color: rgba(40,167,69,0.2); }
  .reai-box-bull .box-title { color: #28a745; font-weight: 800; margin-bottom: 12px; display: flex; align-items: center; gap: 8px; text-transform: uppercase; font-size: 13px; }
  .reai-box-bear { background: rgba(217,48,37,0.05); border-color: rgba(217,48,37,0.2); }
  .reai-box-bear .box-title { color: #d93025; font-weight: 800; margin-bottom: 12px; display: flex; align-items: center; gap: 8px; text-transform: uppercase; font-size: 13px; }
  .reai-market-box ul { margin: 0; padding-left: 20px; color: #333; }
  .reai-market-box li { margin-bottom: 8px; }
  .reai-market-box li:last-child { margin-bottom: 0; }

  /* 30/70 Grid */
  .reai-grid { display: grid; grid-template-columns: 320px 1fr; }
  @media (max-width: 900px) { .reai-grid { grid-template-columns: 1fr; } }
  
  /* Left Rail: Promo Intelligence Feed */
  .reai-rail { background: #fff; border-right: 1px solid #eaeaea; padding: 24px; }
  .reai-rail-title { font-size: 12px; color: #888; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 24px; font-weight: 700; border-bottom: 1px solid #ddd; padding-bottom: 8px; }
  .reai-pulse { margin-bottom: 24px; position: relative; padding-left: 16px; border-left: 2px solid #ff6314; }
  .reai-pulse-title { font-size: 14px; font-weight: 700; margin-bottom: 4px; display: block; color: #111; line-height: 1.3;}
  .reai-pulse-meta { font-size: 11px; color: #888; margin-bottom: 8px; display: block; text-transform: uppercase; font-weight: 600; }
  .reai-pulse-text { font-size: 13px; color: #555; margin: 0 0 12px 0; line-height: 1.5; }
  .reai-pulse-link { font-size: 11px; color: #fff; background: #111; text-decoration: none; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; display: inline-block; padding: 6px 12px; border-radius: 4px; transition: background 0.2s; }
  .reai-pulse-link:hover { background: #ff6314; }

  /* Main Stage: Card Carousels (Horizontal Slider) */
  .reai-stage { padding: 32px; background: #f9f9fc; position: relative; overflow: hidden; }
  .reai-section-header { font-size: 18px; font-weight: 800; color: #111; margin: 0 0 6px 0; }
  .reai-section-sub { font-size: 13px; color: #666; margin: 0 0 24px 0; line-height: 1.5;}
  
  .reai-cards-grid { display: flex; overflow-x: auto; gap: 20px; margin-bottom: 48px; padding-bottom: 16px; scroll-snap-type: x mandatory; }
  .reai-cards-grid::-webkit-scrollbar { height: 8px; }
  .reai-cards-grid::-webkit-scrollbar-track { background: #eaeaea; border-radius: 4px; }
  .reai-cards-grid::-webkit-scrollbar-thumb { background: #bbb; border-radius: 4px; }
  .reai-cards-grid::-webkit-scrollbar-thumb:hover { background: #999; }
  
  .reai-card { min-width: 280px; max-width: 300px; flex: 0 0 auto; scroll-snap-align: start; background: #fff; border: 1px solid #eaeaea; border-radius: 8px; overflow: hidden; box-shadow: 0 4px 15px rgba(0,0,0,0.03); transition: transform 0.2s; display: flex; flex-direction: column; }
  .reai-card:hover { transform: translateY(-3px); box-shadow: 0 8px 25px rgba(0,0,0,0.08); }
  .reai-card-img { width: 100%; height: 160px; background: #eee; object-fit: cover; }
  .reai-card-body { padding: 16px; display: flex; flex-direction: column; flex-grow: 1; }
  .reai-card-title { font-size: 15px; font-weight: 800; margin: 0 0 4px 0; text-transform: uppercase; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .reai-card-loc { font-size: 12px; color: #888; margin: 0 0 12px 0; display: block; }
  .reai-card-price-range { font-size: 15px; color: #111; margin-bottom: 16px; display: block; font-weight: 800; }
  
  /* Tear-Sheet Math Boxes */
  .reai-math-box { background: #f8f9fa; border: 1px solid #eaeaea; border-radius: 6px; padding: 12px; margin-bottom: 16px; }
  .reai-math-row { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px; color: #555; }
  .reai-math-row:last-child { margin-bottom: 0; padding-top: 6px; border-top: 1px dashed #ddd; font-weight: 800; color: #111; }
  .reai-math-val { font-weight: 700; color: #111; }
  .reai-math-highlight { color: #28a745; }
  
  .reai-catalyst-box { background: rgba(255,99,20,0.05); border: 1px solid rgba(255,99,20,0.2); border-radius: 6px; padding: 12px; margin-bottom: 16px; }
  .reai-catalyst-title { font-size: 11px; font-weight: 800; color: #ff6314; text-transform: uppercase; margin: 0 0 6px 0; display: block;}
  .reai-catalyst-text { font-size: 12px; color: #d93025; font-weight: 600; line-height: 1.4; margin: 0; }
  
  .reai-card-btn { margin-top: auto; display: block; text-align: center; background: #f5f5f5; color: #111; text-decoration: none; font-size: 12px; font-weight: 700; padding: 12px; border-radius: 6px; transition: background 0.2s; text-transform: uppercase; }
  .reai-card-btn:hover { background: #e0e0e0; }

  /* Gating Logic - ULTRA SUBTLE BLUR */
  .reai-locked-wrapper { position: relative; }
  .reai-locked .reai-blur-target { filter: blur(3px); opacity: 0.95; pointer-events: none; user-select: none; transition: filter 0.4s ease, opacity 0.4s ease; }
  .reai-lock-overlay { display: none; }
  .reai-locked .reai-lock-overlay { display: flex; position: absolute; top: 15%; left: 50%; transform: translate(-50%, 0); background: rgba(17,17,17,0.95); color: #fff; padding: 16px 32px; border-radius: 8px; font-size: 14px; font-weight: 700; letter-spacing: 1px; gap: 10px; z-index: 10; box-shadow: 0 10px 40px rgba(0,0,0,0.4); text-transform: uppercase; border: 1px solid #333; }
  
  .reai-test-unlock-box { text-align: center; margin-top: 24px; padding-top: 24px; border-top: 1px dashed #ccc; }
  .reai-test-unlock-btn { padding: 14px 32px; background: #ff6314; color: #fff; border: none; border-radius: 6px; font-weight: bold; font-size: 13px; cursor: pointer; transition: background 0.2s; text-transform: uppercase; letter-spacing: 1px; box-shadow: 0 4px 12px rgba(255,99,20,0.3); }
  .reai-test-unlock-btn:hover { background: #e55610; transform: translateY(-1px); }
</style>
<script>
  function reaiUnlockTerminal() {
    document.getElementById('reai-locked-wrapper').classList.remove('reai-locked');
    document.getElementById('reai-unlock-box').style.display = 'none';
  }
</script>
"""

# --- Deep Math Helpers ---
def clean_float(val):
    if val is None: return 0.0
    try:
        if isinstance(val, str): val = val.replace('%', '').replace(',', '').replace('$', '').strip()
        return float(val)
    except (ValueError, TypeError): return 0.0

def normalize_price_to_usd(raw_price, currency):
    if str(currency).upper().strip() == 'MXN': return raw_price / MXN_RATE
    return raw_price

def call_llm(prompt: str, temperature: float = 0.2):
    from lib.llm_utils import call_llm_with_retry
    return call_llm_with_retry(prompt=prompt, max_tokens=4096, json_mode=False)

def call_gemini(prompt: str) -> str:
    """Text response for the dashboard prompt; the model wrapper returns an object."""
    response = call_llm(prompt)
    text = getattr(response, "text", response)
    if not text:
        raise RuntimeError("the dashboard model returned no text")
    return text

def clean_json_response(raw_text: str) -> str:
    cleaned = re.sub(r'^```json\s*', '', raw_text.strip(), flags=re.IGNORECASE)
    return re.sub(r'```$', '', cleaned.strip())

# --- Intelligence Fetching ---

def get_published_properties():
    """Active developments with explicit price ranges, from the canonical source.

    Webflow mode reads the CMS records the site publishes from. Site mode reads
    the same catalog facts from the SQL development index, so the dashboard is
    gated by active developments rather than by a Webflow collection.
    """
    if not site_publish.webflow_configured():
        if sql_source is None or sql_source.source() != "sql":
            logging.error("Site publication mode needs the SQL development index; none is available.")
            return None
        published_properties = {}
        for entry in sql_source.development_index().values():
            if str(entry.get("lifecycle_state") or "active") != "active":
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            price = entry.get("price") or {}
            published_properties[name.lower()] = {
                "min": price.get("price_min") or price.get("general"),
                "max": price.get("price_max") or price.get("general"),
            }
        logging.info("Loaded %d active developments from the SQL catalog.", len(published_properties))
        return published_properties

    logging.info("Fetching published properties from Webflow for strict cross-reference...")
    url = f"https://api.webflow.com/v2/collections/{WEBFLOW_PROPERTIES_COLLECTION_ID}/items"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    published_properties = {}
    
    try:
        offset = 0
        while True:
            r = requests.get(url, headers=headers, params={"limit": 100, "offset": offset})
            r.raise_for_status()
            items = r.json().get('items',[])
            if not items:
                break
            
            for item in items:
                fd = item.get('fieldData', {})
                
                # Strict check for archived or draft states
                is_archived = str(item.get('isArchived', 'false')).lower() in ['true', '1'] or str(fd.get('isArchived', 'false')).lower() in ['true', '1']
                is_draft = str(item.get('isDraft', 'false')).lower() in ['true', '1'] or str(fd.get('isDraft', 'false')).lower() in ['true', '1']
                
                if is_archived or is_draft:
                    continue
                
                # Extract exact name
                name = fd.get('development_name') or fd.get('name')
                if not name: 
                    continue
                    
                norm_name = str(name).strip().lower()
                
                # Extract explicit prices
                published_properties[norm_name] = {
                    "min": fd.get("default_price_min"),
                    "max": fd.get("default_price_max")
                }
            
            offset += len(items)
            if len(items) < 100:
                break
    except Exception as e:
        logging.error(f"Failed to fetch Webflow properties: {e}")
        return None
        
    logging.info(f"Loaded {len(published_properties)} safely verified active properties.")
    return published_properties


def fetch_recent_promo_pulses_sql() -> list:
    """Promo feed from the SQL wire store; the shape matches the Qdrant branch."""
    if sql_source is None or sql_source.source() != "sql":
        logging.error("Site publication mode needs the SQL wire store; none is available.")
        return []
    pulses = []
    for item in sql_source.recent_news(days=14, limit=8)[:4]:
        text = str(item.get("twitter_summary") or "")
        timestamp = str(item.get("timestamp") or "")
        try:
            days_ago = (datetime.now(timezone.utc)
                        - datetime.fromisoformat(timestamp.replace("Z", "+00:00"))).days
        except (TypeError, ValueError):
            days_ago = 0
        pulses.append({
            "title": item.get("short_title") or "Promo Update",
            "city": item.get("city") or "Riviera Maya",
            "text": text[:150] + "..." if len(text) > 150 else text,
            "days_ago": "Today" if days_ago == 0 else f"{days_ago} days ago",
            "news_url": item.get("property_url") or "",
        })
    logging.info("Loaded %d promo items from the SQL wire store.", len(pulses))
    return pulses


def fetch_recent_promo_pulses() -> list:
    if not site_publish.webflow_configured():
        return fetch_recent_promo_pulses_sql()
    logging.info("Fetching Promo Intelligence Feed (Last 14 Days) from Qdrant...")
    from lib.news_store import fetch_promo_pulses

    promo_pulses = []
    try:
        from qdrant_client import QdrantClient
        qc = QdrantClient(url=os.getenv("QDRANT_URL"), api_key=os.getenv("QDRANT_API_KEY"))
        raw_items = fetch_promo_pulses(qc, days=14, max_items=4)

        for item in raw_items:
            ts_str = item.get('timestamp', '')
            try:
                item_date = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
                days_ago = (datetime.now(timezone.utc) - item_date).days
            except Exception:
                days_ago = 0

            text = item.get('twitter_summary', '')
            promo_pulses.append({
                "title": item.get('short_title', 'Promo Update'),
                "city": item.get('city', 'Riviera Maya'),
                "text": text[:150] + "..." if len(text) > 150 else text,
                "days_ago": "Today" if days_ago == 0 else f"{days_ago} days ago",
                "news_url": public_source_url(item)
            })

    except Exception as e:
        logging.error(f"Pulse Fetch Failed: {e}")
    return promo_pulses

# --- Deep Math Qdrant Engine ---

def calculate_strict_qdrant_math(qc: QdrantClient, promo_pulses: list, published_properties: dict) -> dict:
    if not published_properties:
        logging.error("Webflow verification failed or returned 0 items. Aborting to prevent data leaks.")
        return {"ticker": {}, "arbitrage": [], "value": [], "promos":[]}

    logging.info("Running PASS 1 & PASS 2 Qdrant Math Engine for Mutually Exclusive Cards...")
    try:
        results, _ = qc.scroll(collection_name=QDRANT_DEV_COLLECTION, limit=5000, with_payload=True)
    except Exception as e:
        logging.error(f"Qdrant Query Failed: {e}")
        return {}

    region_data = defaultdict(lambda: {"pps":[], "total_units": 0.0, "sold_units": 0.0})
    properties = []
    global_pps =[]
    
    # PASS 1: Aggregation
    for point in results:
        p = point.payload
        if not p: continue

        prop_name = p.get('development_name', 'Unknown Listing')
        norm_name = str(prop_name).strip().lower()
        
        # STRICT CROSS-REFERENCE: Discard if not verified as Active in Webflow.
        if norm_name not in published_properties:
            continue
            
        # Extact the explicit Webflow Min/Max prices
        wf_data = published_properties[norm_name]
        p_min = clean_float(wf_data["min"])
        p_max = clean_float(wf_data["max"])
        
        if p_min > 0 and p_max > 0 and p_max > p_min:
            prop_price_range = f"${int(p_min):,} - ${int(p_max):,} USD"
        elif p_min > 0:
            prop_price_range = f"From ${int(p_min):,} USD"
        else:
            prop_price_range = "Price on Request"

        region = str(p.get('neighborhood', p.get('region', 'Other'))).strip().title()
        city = str(p.get('city', 'Riviera Maya')).strip().title()
        
        # Calculate Price Per Sqm (for Math Engine Arbitrage)
        best_pps = None
        unit_prices = p.get('unit_prices',[])
        
        if isinstance(unit_prices, list):
            for unit in unit_prices:
                price_opts = unit.get('pricing_options',[])
                raw_p = clean_float(price_opts[0].get('price', 0)) if price_opts else clean_float(unit.get('price', 0))
                if raw_p > 0:
                    p_usd = normalize_price_to_usd(raw_p, unit.get('currency', 'USD'))
                    m2 = clean_float(unit.get('total_m2', 0))
                    if m2 > 10:
                        val = p_usd / m2
                        if 500 < val < 20000:
                            if best_pps is None or val < best_pps:
                                best_pps = val

        if best_pps:
            region_data[region]["pps"].append(best_pps)
            global_pps.append(best_pps)
            
        total_units = clean_float(p.get('total_units', 0))
        sold_pct = clean_float(p.get('sold_percentage') or p.get('percent_sold', 0))
        
        if total_units > 0:
            region_data[region]["total_units"] += total_units
            region_data[region]["sold_units"] += total_units * (sold_pct / 100.0)

        images = p.get('images',[])
        img_url = images[0].get('url') if images else "https://via.placeholder.com/400x300?text=Listing"

        properties.append({
            "name": prop_name,
            "city": city,
            "region": region,
            "pps": best_pps,
            "sold_pct": sold_pct,
            "discount": p.get('discount_incentive'),
            "url": p.get('property_url', '#'),
            "image": img_url,
            "price_range": prop_price_range
        })

    # Calculate Medians
    region_stats_map = {}
    for r, data in region_data.items():
        inv = data["total_units"]
        sold = data["sold_units"]
        str_rate = (sold / inv * 100) if inv > 0 else 0
        if data["pps"] and len(data["pps"]) >= 2:
            region_stats_map[r] = {"median_pps": statistics.median(data["pps"]), "sell_through": str_rate}

    promo_pulse_texts = [f"{p['title']} {p['text']}".lower() for p in promo_pulses]

    # PASS 2: Arrays for Card Grids
    arbitrage_cards = []
    value_cards = []
    promo_cards =[]
    
    for prop in properties:
        r_name = prop["region"]
        if prop["pps"]:
            loc_str = f"{prop['city']}, {r_name}"
            asset_pps_str = f"${int(prop['pps']):,}/m²"
            
            if r_name in region_stats_map:
                reg_median = region_stats_map[r_name]["median_pps"]
                reg_str = region_stats_map[r_name]["sell_through"]
                delta_pct = ((prop["pps"] - reg_median) / reg_median) * 100
                market_avg_str = f"${int(reg_median):,}/m²"
                
                is_value_opp = (delta_pct < -MIN_DISCOUNT_THRESHOLD) and (reg_str > 30)
                spread_pct_str = f"{abs(delta_pct):.1f}% Below Market"
                
                # MUTUALLY EXCLUSIVE LOGIC
                if is_value_opp:
                    value_cards.append({
                        "name": prop["name"], "location": loc_str,
                        "price_range": prop["price_range"],
                        "url": prop["url"], "image": prop["image"],
                        "asset_pps": asset_pps_str,
                        "market_avg": market_avg_str,
                        "spread_pct": spread_pct_str,
                        "sort_val": delta_pct
                    })
                elif delta_pct < -5.0:
                    arbitrage_cards.append({
                        "name": prop["name"], "location": loc_str,
                        "price_range": prop["price_range"],
                        "url": prop["url"], "image": prop["image"],
                        "asset_pps": asset_pps_str,
                        "market_avg": market_avg_str,
                        "spread_pct": spread_pct_str,
                        "sort_val": delta_pct
                    })

        # Promo Card Logic 
        discount_val = prop.get("discount")
        discount_str = str(discount_val).strip() if discount_val else ""
        if discount_str.lower() in ["none", "null", "n/a", ""]: discount_str = ""

        is_in_promo_news = any(prop["name"].lower() in pt for pt in promo_pulse_texts)

        if len(discount_str) > 2 or is_in_promo_news:
            reg_median_promo = region_stats_map.get(r_name, {}).get("median_pps", 0)
            
            promo_cards.append({
                "name": prop["name"], "location": f"{prop['city']}, {prop['region']}",
                "price_range": prop["price_range"],
                "url": prop["url"], "image": prop["image"],
                "asset_pps": f"${int(prop['pps']):,}/m²" if prop['pps'] else "N/A",
                "market_avg": f"${int(reg_median_promo):,}/m²" if reg_median_promo else "N/A",
                "catalyst": discount_str if discount_str else "Active developer promo applied. View data room for details.",
                "sort_val": prop["sold_pct"] 
            })

    # Sort & Trim to 6 items per horizontal grid for sliding view
    arbitrage_cards = sorted(arbitrage_cards, key=lambda x: x["sort_val"])[:6]
    value_cards = sorted(value_cards, key=lambda x: x["sort_val"])[:6]
    promo_cards = sorted(promo_cards, key=lambda x: x["sort_val"], reverse=True)[:6]
    
    coastal_avg = statistics.median(global_pps) if global_pps else 0
    
    # Generate Marquee Promo Links for Bloomberg-style Ticker
    promo_links = [f"<a href='{p['news_url']}'>🔥 {p['title'].upper()}</a>" for p in promo_pulses[:5]]
    latest_promos_str = " &nbsp;&nbsp;&bull;&nbsp;&nbsp; ".join(promo_links)
    if not latest_promos_str:
        latest_promos_str = "MONITORING FOR NEW DEVELOPER PROMOTIONS..."

    return {
        "ticker": {
            "coastal_avg": f"${int(coastal_avg):,}/m²" if coastal_avg else "N/A",
            "latest_promos": latest_promos_str
        },
        "arbitrage": arbitrage_cards,
        "value": value_cards,
        "promos": promo_cards
    }

# --- AI Dashboard Mapping ---
def generate_terminal_html(pulses: list, qdrant_data: dict) -> dict:
    logging.info("Pushing data to Gemini for the Ungated Brief & UI Mapping...")
    today_date = datetime.now().strftime("%B %d, %Y")

    prompt = f"""
You are mapping strict JSON data into a highly dense HTML layout.

CRITICAL INSTRUCTION REGARDING DATES: 
The current year is 2026. DO NOT write about "Q2 2027" or hallucinate any future dates. Base your writing entirely on the present reality of 2026.

PROMO NEWS FEED (Left Rail):
{json.dumps(pulses, indent=2)}

QDRANT MATH LISTINGS (Main Stage Cards):
{json.dumps(qdrant_data, indent=2)}

CRITICAL INSTRUCTIONS:
1. Write a highly sophisticated, institutional `Market State Overview` using the Bull/Bear matrix. 
   - TONE: Think Bloomberg Terminal macro bulletin, Goldman Sachs real estate desk note, or Howard Marks memo. Use professional terminology (e.g., 'liquidity events', 'yield compression', 'capital deployment', 'asymmetric upside'). 
   - DO NOT invent percentages or data points not in the JSON. Ground the brief entirely in reality. Ensure it sounds extremely professional and urgent for high-net-worth investors.
   - Format EXACTLY using this HTML structure (DO NOT INVENT NEW CLASSES):
   <div class="reai-intro-text">
     <p>[1-2 paragraphs of highly institutional FOMO intro]</p>
     <div class="reai-market-state">
       <div class="reai-market-box reai-box-bull">
         <div class="box-title">📈 Bull Case / Catalysts</div>
         <ul>
           <li>[Data-backed Point 1]</li>
           <li>[Data-backed Point 2]</li>
           <li>[Data-backed Point 3]</li>
         </ul>
       </div>
       <div class="reai-market-box reai-box-bear">
         <div class="box-title">📉 Bear Case / Risks</div>
         <ul>
           <li>[Data-backed Point 1]</li>
           <li>[Data-backed Point 2]</li>
           <li>[Data-backed Point 3]</li>
         </ul>
       </div>
     </div>
   </div>
2. Map the Ticker data exactly.
3. Map the Left Rail Promo News exactly. DO NOT INVENT NEWS. If the array is empty, output `<p style='color:#888; font-size:13px;'>No promo updates tracked in the last 14 days.</p>`.
4. Keep the HTML link exactly as `<a href="[news_url]" class="reai-pulse-link">Read News &rarr;</a>`.
5. Map the 3 arrays of Card Data (`arbitrage`, `value`, `promos`) into their respective Grids. Loop up to 6 items per array.
6. DO NOT INVENT LISTINGS. If any card array is empty, output `<p style='grid-column: 1/-1; padding: 16px; color:#888;'>No active listings meet this criteria today.</p>` inside its respective `.reai-cards-grid`.
7. Return ONLY a JSON object.

OUTPUT FORMAT:
{{
  "title": "Institutional Promo Screener: {today_date}",
  "html_body": "[INSERT POPULATED HTML HERE]"
}}

HTML SKELETON TO POPULATE:
<div class="reai-terminal" id="reai-terminal">
  
  <div class="reai-ticker">
    <span>LIVE TICKER</span>
    <div class="reai-ticker-news-wrapper">
      <span class="reai-ticker-news">[ticker.latest_promos]</span>
    </div>
    <span>COASTAL AVG: <span class="hl">[ticker.coastal_avg]</span></span>
  </div>

  <!-- UNGATED INTRO -->
  <div class="reai-intro">
    <h3 class="reai-intro-title">📍 Market State Overview</h3>[AI: Insert exactly the institutional FOMO paragraphs and Bull/Bear matrix here as instructed. Output ONLY the raw HTML elements, no markdown wrappers.]
  </div>

  <div class="reai-grid">
    
    <!-- LEFT RAIL: PROMO FEED -->
    <div class="reai-rail">
      <div class="reai-rail-title">Developer Promos & News</div>
      
      <!-- LOOP PULSES HERE (Or show empty state) -->
      <div class="reai-pulse">
        <span class="reai-pulse-title">[title]</span>
        <span class="reai-pulse-meta">[city] &bull;[days_ago]</span>
        <p class="reai-pulse-text">[text]</p>
        <a href="[news_url]" class="reai-pulse-link">Read News &rarr;</a>
      </div>
      <!-- END LOOP -->
    </div>

    <!-- MAIN STAGE: CARD CAROUSELS (GATED) -->
    <div class="reai-stage">
      
      <!-- The Wrapper holding the CSS Lock Logic -->
      <div class="reai-locked-wrapper reai-locked" id="reai-locked-wrapper">
        <div class="reai-lock-overlay">🔒 UNLOCK LIVE MATRIX</div>
        
        <!-- The Target that receives the subtle blur -->
        <div class="reai-blur-target">
          
          <!-- GRID 1: ARBITRAGE (Horizontal Slider) -->
          <h4 class="reai-section-header">The Arbitrage Matrix</h4>
          <p class="reai-section-sub">Assets currently priced below their immediate neighborhood average, offering immediate upside on a price-per-square-meter basis.</p>
          <div class="reai-cards-grid">
            <!-- LOOP ARBITRAGE CARDS (Or show empty state) -->
            <div class="reai-card">
              <img src="[image]" class="reai-card-img" alt="[name]" />
              <div class="reai-card-body">
                <h5 class="reai-card-title">[name]</h5>
                <span class="reai-card-loc">[location]</span>
                <span class="reai-card-price-range">[price_range]</span>
                
                <div class="reai-math-box">
                  <div class="reai-math-row"><span>Asset Price:</span> <span class="reai-math-val">[asset_pps]</span></div>
                  <div class="reai-math-row"><span>Market Avg:</span> <span class="reai-math-val">[market_avg]</span></div>
                  <div class="reai-math-row"><span>Spread:</span> <span class="reai-math-val reai-math-highlight">[spread_pct]</span></div>
                </div>

                <a href="[url]" class="reai-card-btn">View Data Room &rarr;</a>
              </div>
            </div>
            <!-- END LOOP -->
          </div>

          <!-- GRID 2: VALUE OPPS (Horizontal Slider) -->
          <h4 class="reai-section-header">Value Opportunities</h4>
          <p class="reai-section-sub">Derisked assets. These listings have achieved over 30% sell-through (market validation) but are still priced at a minimum 12% discount to the regional average.</p>
          <div class="reai-cards-grid">
            <!-- LOOP VALUE CARDS (Or show empty state) -->
            <div class="reai-card">
              <img src="[image]" class="reai-card-img" alt="[name]" />
              <div class="reai-card-body">
                <h5 class="reai-card-title">[name]</h5>
                <span class="reai-card-loc">[location]</span>
                <span class="reai-card-price-range">[price_range]</span>
                
                <div class="reai-math-box">
                  <div class="reai-math-row"><span>Asset Price:</span> <span class="reai-math-val">[asset_pps]</span></div>
                  <div class="reai-math-row"><span>Market Avg:</span> <span class="reai-math-val">[market_avg]</span></div>
                  <div class="reai-math-row"><span>Spread:</span> <span class="reai-math-val reai-math-highlight">[spread_pct]</span></div>
                </div>

                <a href="[url]" class="reai-card-btn">View Data Room &rarr;</a>
              </div>
            </div>
            <!-- END LOOP -->
          </div>

          <!-- GRID 3: DEVELOPER PROMOS (Horizontal Slider) -->
          <h4 class="reai-section-header">Active Developer Promos</h4>
          <p class="reai-section-sub">Time-sensitive capital events. Direct developer cash discounts, fee waivers, or guaranteed yield incentives.</p>
          <div class="reai-cards-grid">
            <!-- LOOP PROMO CARDS (Or show empty state) -->
            <div class="reai-card">
              <img src="[image]" class="reai-card-img" alt="[name]" />
              <div class="reai-card-body">
                <h5 class="reai-card-title">[name]</h5>
                <span class="reai-card-loc">[location]</span>
                <span class="reai-card-price-range">[price_range]</span>
                
                <div class="reai-catalyst-box">
                  <span class="reai-catalyst-title">⚡ Developer Catalyst</span>
                  <p class="reai-catalyst-text">[catalyst]</p>
                </div>

                <div class="reai-math-box" style="margin-bottom: 16px;">
                  <div class="reai-math-row"><span>Asset Price:</span> <span class="reai-math-val">[asset_pps]</span></div>
                  <div class="reai-math-row"><span>Market Avg:</span> <span class="reai-math-val">[market_avg]</span></div>
                </div>

                <a href="[url]" class="reai-card-btn">View Data Room &rarr;</a>
              </div>
            </div>
            <!-- END LOOP -->
          </div>

        </div> <!-- End Blur Target -->
        
        <div class="reai-test-unlock-box" id="reai-unlock-box">
          <button class="reai-test-unlock-btn" onclick="reaiUnlockTerminal()">Unlock Terminal Data (Test Mode)</button>
        </div>

      </div> <!-- End Locked Wrapper -->
      
    </div>
  </div>
</div>
"""
    try:
        response_text = call_gemini(prompt)
        parsed_data = json.loads(clean_json_response(response_text))
        
        if parsed_data and 'html_body' in parsed_data:
            parsed_data['html_body'] = DASHBOARD_ASSETS + "\n" + parsed_data['html_body']
            
        return parsed_data
    except Exception as e:
        logging.error(f"Failed to parse Gemini output: {e}")
        return None

# --- Publication ---
def push_dashboard_to_webflow(dashboard_data: dict):
    if not dashboard_data: return False
    title = dashboard_data.get('title')
    html_body = dashboard_data.get('html_body')
    slug = f"live-screener-{int(time.time())}"

    if not site_publish.webflow_configured():
        path = site_publish.write_dataset("daily-dashboard", {
            "title": title,
            "slug": slug,
            "html": html_body,
            "generatedFor": datetime.now(timezone.utc).isoformat(),
        })
        stored = (site_publish.read_dataset("daily-dashboard") or {})
        if stored.get("html") != html_body:
            logging.error("Dashboard dataset did not persist exactly; treating the run as failed.")
            return False
        logging.info("Webflow mirror retired; dashboard written to %s", path)
        return True

    logging.info(f"Pushing '{title}' to Webflow...")
    url = f"https://api.webflow.com/v2/collections/{WEBFLOW_DASHBOARD_COLLECTION_ID}/items/live"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0", "content-type": "application/json"}
    
    payload = {
        "fieldData": {"name": title, "slug": slug, "post-body": html_body},
        "isArchived": False, "isDraft": False
    }
    
    try:
        r = requests.post(url, json=payload, headers=headers)
        r.raise_for_status()
        logging.info(f"✅ Dashboard published successfully!")
        return True
    except Exception as e:
        logging.error(f"❌ Webflow push failed: {e}")
        return False

if __name__ == '__main__':
    if site_publish.webflow_configured():
        if not WEBFLOW_DASHBOARD_COLLECTION_ID:
            logging.critical("Missing WEBFLOW_DASHBOARD_COLLECTION_ID.")
            sys.exit(1)

        if not WEBFLOW_PROPERTIES_COLLECTION_ID:
            logging.critical("CRITICAL: Missing WEBFLOW_PROPERTIES_COLLECTION_ID in environment variables. Cannot fetch prices or verify active items.")
            sys.exit(1)
        
    try:
        qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    except Exception as e:
        logging.critical(f"Failed to connect to Qdrant: {e}")
        sys.exit(1)
        
    published_properties = get_published_properties()
    pulses = fetch_recent_promo_pulses()
    qdrant_math = calculate_strict_qdrant_math(qc, pulses, published_properties)
    if not qdrant_math or not any(qdrant_math.get(key) for key in ("arbitrage", "value", "promos")):
        logging.critical("No dashboard data was computed; refusing to publish an empty terminal.")
        sys.exit(1)
    dashboard_data = generate_terminal_html(pulses, qdrant_math)
    if not dashboard_data or not dashboard_data.get("html_body"):
        logging.critical("The dashboard model returned no usable body; refusing to publish.")
        sys.exit(1)

    if not push_dashboard_to_webflow(dashboard_data):
        logging.critical("Dashboard publication failed.")
        sys.exit(1)
