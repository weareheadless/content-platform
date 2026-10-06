import os
import logging
import requests
import statistics
import math
import time
from collections import defaultdict
from dotenv import load_dotenv
from qdrant_client import QdrantClient

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
COL_LISTINGS = "seo_optimized_listings"

WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
WF_LABEL_TAG = "Investment Tag"

# --- Exact Constants from Backup ---
MIN_DISCOUNT_THRESHOLD = 12.0
MXN_RATE = 18.0 

# --- Helpers ---

def get_qdrant_client():
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

def clean_float(val):
    try:
        if isinstance(val, str):
            val = val.replace('%', '').replace(',', '').replace('$', '').strip()
        return float(val)
    except (ValueError, TypeError):
        return 0.0

def normalize_price_to_usd(raw_price, currency):
    if str(currency).upper().strip() == 'MXN':
        return raw_price / MXN_RATE
    return raw_price

def get_percentile(data, percentile):
    if not data: return 0
    data.sort()
    index = (percentile / 100) * (len(data) - 1)
    lower = int(math.floor(index))
    upper = int(math.ceil(index))
    if lower == upper:
        return data[int(index)]
    return data[lower] * (upper - index) + data[upper] * (index - lower)

# --- Webflow V2 API Helpers ---

def get_webflow_locales(session):
    """Dynamically fetches the Primary (EN) and Secondary (ES) Locale IDs."""
    if not WEBFLOW_SITE_ID:
        logger.error("WEBFLOW_SITE_ID is missing from .env")
        return[]
        
    try:
        s_res = session.get(f"{WEBFLOW_API_BASE_URL}/sites/{WEBFLOW_SITE_ID}")
        s_res.raise_for_status()
        locales = s_res.json().get("locales", {})
        
        primary_id = locales.get("primary", {}).get("cmsLocaleId")
        es_id = next((l["cmsLocaleId"] for l in locales.get("secondary",[]) if l.get("tag", "").startswith("es")), None)
        
        return [loc for loc in [primary_id, es_id] if loc]
    except Exception as e:
        logger.error(f"Failed to fetch Webflow locales: {e}")
        return

def get_webflow_schema(session):
    """Fetches the Webflow schema and extracts Universal Option IDs for the Investment Tag."""
    try:
        url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}"
        r = session.get(url)
        r.raise_for_status()
        fields = r.json().get('fields',[])
        
        for f in fields:
            if f.get('displayName') == WF_LABEL_TAG or f.get('label') == WF_LABEL_TAG:
                slug = f.get('slug')
                options = f.get('validations', {}).get('options',[])
                # Map option strings (lowercased) to their universal 32-char ID
                opt_map = {opt['name'].strip().lower(): opt['id'] for opt in options}
                return slug, opt_map
        return None, {}
    except Exception as e:
        logger.error(f"Failed to fetch Webflow schema: {e}")
        return None, {}

def update_webflow(session, item_id, slug, option_id, locales):
    """Patches both the English and Spanish locales with the Universal Option ID."""
    if not item_id or not slug: return
    
    for loc_id in locales:
        url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{item_id}"
        # If option_id is empty, it clears the badge in Webflow
        payload = {
            "isArchived": False,
            "isDraft": False,
            "fieldData": {slug: option_id if option_id else ""},
            "cmsLocaleId": loc_id
        }
        try:
            time.sleep(0.5) # CRITICAL: Prevents 429 Too Many Requests
            session.patch(url, json=payload).raise_for_status()
        except requests.exceptions.HTTPError as e:
            logger.warning(f"Failed to patch Webflow item {item_id} for locale {loc_id}: {e.response.text}")

# --- 🧠 The Calculation Engine (Isolated) ---

def process_city_group(client, session, city_name, records, wf_slug, wf_opt_map, locales):
    logger.info(f"🏗️ Processing {city_name} ({len(records)} listings)...")

    # --- PASS 1: Aggregation & Benchmarking ---
    region_data = defaultdict(lambda: {"pps": [], "prices":[], "total_units": 0.0, "sold_units": 0.0})
    city_pps_values, city_price_values = [],[]
    city_total_inv, city_total_sold = 0.0, 0.0

    for record in records:
        p = record.payload
        region = str(p.get('region', 'Other')).strip().title()
        
        best_pps, best_price = None, None
        unit_prices = p.get('unit_prices',[])
        
        if isinstance(unit_prices, list):
            for unit in unit_prices:
                price_opts = unit.get('pricing_options',[])
                if price_opts and isinstance(price_opts, list):
                    raw_p = clean_float(price_opts[0].get('price', 0))
                else:
                    raw_p = clean_float(unit.get('price', 0))
                
                if raw_p > 0:
                    curr = unit.get('currency', 'USD')
                    p_usd = normalize_price_to_usd(raw_p, curr)
                    m2 = clean_float(unit.get('total_m2', 0))
                    
                    if m2 > 10:
                        val = p_usd / m2
                        if 500 < val < 20000:
                            if best_pps is None or val < best_pps:
                                best_pps = val
                                best_price = p_usd
        
        if best_pps:
            region_data[region]["pps"].append(best_pps)
            city_pps_values.append(best_pps)
            city_price_values.append(best_price)
            
        sold_pct = clean_float(p.get('sold_percentage', 0))
        total_units = clean_float(p.get('total_units', 0))
        
        if total_units > 0:
            s_units = total_units * (sold_pct / 100.0)
            region_data[region]["total_units"] += total_units
            region_data[region]["sold_units"] += s_units
            city_total_inv += total_units
            city_total_sold += s_units

    if not city_pps_values:
        logger.warning(f"⚠️ No valid price data for {city_name}. Skipping.")
        return

    city_median_pps = statistics.median(city_pps_values)
    city_sell_through = (city_total_sold / city_total_inv * 100) if city_total_inv > 0 else 0
    
    prime_price_threshold = get_percentile(city_price_values, 80)
    prime_pps_threshold = get_percentile(city_pps_values, 80)

    region_stats_map = {}
    for r, data in region_data.items():
        inv = data["total_units"]
        sold = data["sold_units"]
        str_rate = (sold / inv * 100) if inv > 0 else 0
        median = statistics.median(data["pps"]) if data["pps"] else 0
        region_stats_map[r] = {"median_pps": median, "sell_through": str_rate}

    # --- PASS 2: Categorization ---
    updated_count = 0
    
    for record in records:
        p = record.payload
        region = str(p.get('region', 'Other')).strip().title()
        
        l_pps, l_price = 0, 0
        unit_prices = p.get('unit_prices',[])
        for unit in unit_prices:
            price_opts = unit.get('pricing_options',[])
            raw_p = clean_float(price_opts[0].get('price', 0)) if price_opts else clean_float(unit.get('price', 0))
            if raw_p > 0:
                p_usd = normalize_price_to_usd(raw_p, unit.get('currency', 'USD'))
                m2 = clean_float(unit.get('total_m2', 0))
                if m2 > 10:
                    val = p_usd / m2
                    if l_pps == 0 or val < l_pps:
                        l_pps = val
                        l_price = p_usd

        sold_pct = clean_float(p.get('sold_percentage', 0))
        
        reg_stat = region_stats_map.get(region, {"median_pps": 0, "sell_through": 0})
        reg_median = reg_stat["median_pps"]
        reg_str = reg_stat["sell_through"]

        delta_pct = 0.0
        if reg_median > 0 and l_pps > 0:
            delta_pct = ((l_pps - reg_median) / reg_median) * 100
        
        is_value = (delta_pct < -MIN_DISCOUNT_THRESHOLD) and (reg_str > 30)
        is_prime = (l_price > prime_price_threshold) or (l_pps > prime_pps_threshold)
        is_emerging = (reg_median < city_median_pps) and (reg_str > city_sell_through)

        # --- STRICT PRIORITY ASSIGNMENT ---
        # Guarantees output is ONLY one of the 4 valid Webflow Options
        if is_prime:
            primary_category = "Prime Collection"
            reason = "Top Tier Pricing"
        elif is_emerging:
            primary_category = "Emerging Market"
            reason = "High Growth Area"
        elif is_value:
            primary_category = "Value Opportunity"
            reason = f"Discount {delta_pct:.1f}%"
        else:
            primary_category = "High Liquidity"
            reason = f"Standard / Sold {sold_pct:.0f}%"

# --- UPDATE ---
        curr_stats = p.get('market_stats', {})
        old_cat = curr_stats.get('primary_category')

        # 1. ALWAYS update Webflow to force the Spanish locale to repair itself
        opt_id = wf_opt_map.get(primary_category.lower())
        target_id = opt_id if opt_id else "" # Clears tag if it's "Market Price"
        update_webflow(session, p.get('webflow_item_id'), wf_slug, target_id, locales)

        # 2. Update Qdrant and log ONLY if the category math actually shifted
        if primary_category != old_cat:
            curr_stats['primary_category'] = primary_category
            curr_stats['category_reason'] = reason
            client.set_payload(COL_LISTINGS, {"market_stats": curr_stats}, points=[record.id])
            t = p.get('title') or p.get('development_name') or "Unknown"
            logger.info(f"✅ {str(t)[:25]:<25} | {old_cat or 'None':<15} -> {primary_category:<15}")
            
        updated_count += 1

    logger.info(f"💾 {city_name} Complete. Updated {updated_count} listings.")

def run_pipeline():
    client = get_qdrant_client()
    
    # Establish persistent API Session
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"})
    
    logger.info("🔐 Fetching Webflow V2 Context...")
    locales = get_webflow_locales(session)
    wf_slug, wf_opt_map = get_webflow_schema(session)
    
    if not wf_slug or not wf_opt_map:
        logger.error("Failed to map Webflow Options. Exiting.")
        return
        
    logger.info(f"📍 Found {len(locales)} Locales. Ready to sync.")
    logger.info("📥 Fetching ALL listings to rebuild memory benchmarks...")
    
    all_records =[]
    offset = None
    while True:
        try:
            res, offset = client.scroll(COL_LISTINGS, limit=500, offset=offset, with_payload=True)
            all_records.extend(res)
            if offset is None: break
        except Exception as e:
            logger.error(f"Scroll Error: {e}")
            break
            
    # Group by City
    cities = defaultdict(list)
    for r in all_records:
        raw = r.payload.get('city')
        c_name = str(raw).strip().title() if raw else "Unknown"
        if c_name.lower() in ['cancun', 'cancún']: c_name = "Cancún"
        if c_name.lower() in ['merida', 'mérida']: c_name = "Mérida"
        cities[c_name].append(r)
        
    # Process
    for city, recs in cities.items():
        if city == "Unknown": continue
        process_city_group(client, session, city, recs, wf_slug, wf_opt_map, locales)

if __name__ == "__main__":
    run_pipeline()
