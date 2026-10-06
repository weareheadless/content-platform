
import os
import json
import logging
import statistics
import time
import requests
import math
import random
import sys
from datetime import datetime, timedelta
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from qdrant_client.http import models
import google.generativeai as genai
import pprint

try:
    from lib import sql_source
except ImportError:  # legacy Qdrant path remains usable
    sql_source = None

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger("AnalystAlphaPick")

# API Keys
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_LISTINGS_COL_ID = os.getenv("WEBFLOW_COLLECTION_ID")
WF_SPOTLIGHT_COLLECTION_ID = os.getenv("WF_SPOTLIGHT_COLLECTION_ID")

TARGET_LOCALE_CODE = "es" 

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# Collections
COL_LISTINGS = "seo_optimized_listings"
COL_TRENDS = "market_trends_history"

# Anchor data files to the repo root so the script works from any CWD
# (it was crashing with FileNotFoundError when launched from /intelligence).
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HISTORY_FILE = os.path.join(BASE_DIR, "data", "pick_history.json")
EXCHANGE_RATES_FILE = os.path.join(BASE_DIR, "data", "exchange_rates.json")

# seo_optimized_listings payloads carry ~200KB of HTML per point; this script
# only needs the fields below. Whitelisting avoids dragging the HTML across the
# (slow) Qdrant Cloud connection, which used to time out the strategy scrolls.
PICK_PAYLOAD_FIELDS = [
    "webflow_item_id",
    "development_name",
    "name",
    "city",
    "region",
    "unit_prices",
    "currency",
    "summary",
    "summary_description",
    "description",
    "market_stats",
    "property_url",
    "images",
]

# 🎚️ Filtering & Rotation Settings
ROTATION_DAYS = 30

STRATEGIES = {
    "DEEP_VALUE_ARBITRAGE": {
        "description": "High equity gap. Significant discount to neighborhood average.",
        "criteria": {
            "max_price": 600000,
            "max_delta": -10.0,
            "min_delta": -65.0,
            "primary_categories": ["Value Opportunity", "High Liquidity", "Distressed"]
        },
        "sort_metric": "equity_gap_desc"
    },
    "BLUE_CHIP_UNDERPRICED": {
        "description": "Luxury assets trading slightly below market value.",
        "criteria": {
            "min_price": 450000,
            "max_price": 2500000,
            "min_delta": -10.0,
            "max_delta": -2.0,
            "primary_categories": ["Prime Collection", "Emerging Market"]
        },
        "sort_metric": "prestige_score"
    }
}

# --- Infrastructure ---

def get_qdrant_client():
    # timeout=120: the old 60s default was too short for scrolling the large
    # seo_optimized_listings payloads on the (slow) Qdrant Cloud instance.
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=120)

def configure_gemini():
    genai.configure(api_key=GEMINI_API_KEY)

def load_exchange_rates():
    try:
        if os.path.exists(EXCHANGE_RATES_FILE):
            with open(EXCHANGE_RATES_FILE, 'r') as f:
                data = json.load(f)
                return data.get('rates', {}).get('MXN', 18.0)
    except:
        pass
    return 18.0

def safe_float(val):
    if val is None: return 0.0
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0

def ensure_listing_indices(client):
    try:
        client.create_payload_index(
            collection_name=COL_LISTINGS,
            field_name="market_stats.primary_category",
            field_schema=models.PayloadSchemaType.KEYWORD
        )
    except:
        pass

# --- 🧠 History Management ---

def load_history():
    if not os.path.exists(HISTORY_FILE): return {}
    try:
        with open(HISTORY_FILE, 'r') as f:
            return json.load(f)
    except:
        return {}

def save_history(history_dict, dev_name):
    cutoff = datetime.now() - timedelta(days=ROTATION_DAYS)
    clean_history = {k: v for k, v in history_dict.items() if datetime.fromisoformat(v) > cutoff}
    clean_history[dev_name] = datetime.now().isoformat()
    with open(HISTORY_FILE, 'w') as f:
        json.dump(clean_history, f)

def is_development_blocked(history, dev_name):
    return dev_name in history

# --- 📊 Market Data Integration ---

def load_market_trends(client):
    logger.info("📊 Loading latest Market Trends from Qdrant...")
    benchmarks = {}

    try:
        res = client.scroll(
            collection_name=COL_TRENDS,
            limit=100,
            with_payload=True
        )[0]

        res.sort(key=lambda x: x.payload.get('timestamp', 0), reverse=True)

        for record in res:
            p = record.payload
            city = str(p.get('city_name', '')).strip().title()
            if not city or city in benchmarks: continue

            city_data = {"_global": {}, "regions": {}}

            global_classes = p.get('asset_classes', {})
            for ac, data in global_classes.items():
                if isinstance(data, dict):
                    city_data["_global"][ac] = safe_float(data.get('avg_pps') or data.get('median_pps'))

            regions = p.get('regions', [])
            for r in regions:
                r_name = str(r.get('name', '')).strip().title()
                city_data["regions"][r_name] = {}

                ac_breakdown = r.get('asset_classes_breakdown', {})
                for ac, data in ac_breakdown.items():
                     if isinstance(data, dict):
                        city_data["regions"][r_name][ac] = safe_float(data.get('median_pps'))

            benchmarks[city] = city_data

    except Exception as e:
        logger.error(f"❌ Failed to load market trends: {e}")

    return benchmarks

def get_benchmark_price(benchmarks, city, region, unit_type):
    city = str(city).strip().title()
    region = str(region).strip().title()

    if city not in benchmarks: return None

    if region in benchmarks[city]["regions"]:
        if unit_type in benchmarks[city]["regions"][region]:
            val = benchmarks[city]["regions"][region][unit_type]
            if val > 0: return val

    if unit_type in benchmarks[city]["_global"]:
        return benchmarks[city]["_global"][unit_type]

    return None

# --- 📊 SQL data path (price_sqm; Qdrant replaced 2026-10-06) ---

PPS_COLUMNS = {
    "studio": "Studio",
    "price_1_bed": "1 Bed",
    "price_2_bed": "2 Bed",
    "price_3_bed": "3 Bed",
    "price_4_bed": "4+ Bed",
    "penthouse": "Penthouse",
    "villa": "Villa",
}


def build_sql_benchmarks(mxn_rate):
    """City/region median price/m² per typology, computed from price_sqm.

    Same shape load_market_trends produced from Qdrant: values are USD/m².
    """
    logger.info("📊 Building Market Benchmarks from MCP SQLite (price_sqm)...")
    city_values: dict[str, dict[str, list]] = {}
    region_values: dict[str, dict[str, dict[str, list]]] = {}
    for entry in sql_source.development_index().values():
        city = str(entry.get("city") or "").strip().title()
        region = str(entry.get("region") or "").strip().title()
        if not city:
            continue
        price = entry.get("price") or {}
        currency = price.get("currency") or "USD"
        for column, unit_type in PPS_COLUMNS.items():
            value = safe_float(price.get(column))
            if value <= 0:
                continue
            pps_usd = normalize_price(value, currency, mxn_rate)
            city_values.setdefault(city, {}).setdefault(unit_type, []).append(pps_usd)
            if region:
                region_values.setdefault(city, {}).setdefault(region, {}).setdefault(unit_type, []).append(pps_usd)

    benchmarks = {}
    for city, types in city_values.items():
        benchmarks[city] = {
            "_global": {unit: statistics.median(vals) for unit, vals in types.items()},
            "regions": {
                region: {unit: statistics.median(vals) for unit, vals in rtypes.items()}
                for region, rtypes in region_values.get(city, {}).items()
            },
        }
    logger.info("📊 Benchmarks built for %d cities", len(benchmarks))
    return benchmarks


def scan_sql_developments(mxn_rate, history, strategy, benchmarks):
    """Development-level candidates from price_sqm (unit inventory dropped)."""
    candidates = []
    index = sql_source.development_index()
    for entry in index.values():
        if str(entry.get("lifecycle_state") or "active") != "active":
            continue
        webflow_id = entry.get("webflow_item_id")
        if not webflow_id:
            continue
        dev_name = str(entry.get("name") or entry.get("slug") or "Development").split("|")[0].strip()
        if is_development_blocked(history, dev_name):
            continue
        city = str(entry.get("city") or "Riviera Maya").title()
        region = str(entry.get("region") or "").title()
        price = entry.get("price") or {}
        currency = price.get("currency") or "USD"
        size_min = safe_float(price.get("size_m2_min"))
        size_max = safe_float(price.get("size_m2_max"))
        sizes = [s for s in (size_min, size_max) if s > 0]
        size_m2 = sum(sizes) / len(sizes) if sizes else 0.0
        picked = None
        for column, unit_type in PPS_COLUMNS.items():
            value = safe_float(price.get(column))
            if value <= 0:
                continue
            price_m2 = normalize_price(value, currency, mxn_rate)
            market_m2 = get_benchmark_price(benchmarks, city, region, unit_type)
            if not market_m2:
                continue
            delta_pct = ((price_m2 - market_m2) / market_m2) * 100.0
            if "min_delta" in strategy["criteria"] and delta_pct < strategy["criteria"]["min_delta"]:
                continue
            if "max_delta" in strategy["criteria"] and delta_pct > strategy["criteria"]["max_delta"]:
                continue
            candidate = {
                "unit_price_usd": price_m2 * size_m2 if size_m2 else 0.0,
                "size_m2": size_m2,
                "size_range": (size_min, size_max),
                "price_m2": price_m2,
                "market_m2": market_m2,
                "delta_pct": delta_pct,
                "u_type": unit_type,
                "unit_label": unit_type,
                "city": city,
                "region": region,
                "dev_name": dev_name,
                "prop_summary": "",
                "images": [image] if (image := (
                    entry.get("image_url")
                    or sql_source.dev_image(entry.get("slug") or "")
                )) else [],
                "webflow_id": webflow_id,
                "property_url": entry.get("property_url") or "#",
            }
            if picked is None or candidate["delta_pct"] < picked["delta_pct"]:
                picked = candidate
        if picked:
            candidates.append(picked)
    return candidates

# --- 🛠️ Webflow Core Helpers (Updated for Localization) ---

def log_api_debug(response, label="API Call"):
    """Detailed logging for API debugging"""
    try:
        logger.info(f"--- DEBUG: {label} ---")
        logger.info(f"Status: {response.status_code}")
        logger.info(f"URL: {response.url}")
        
        try:
            resp_json = response.json()
            # Truncate overly long fields for cleaner logs
            if 'items' in resp_json and isinstance(resp_json['items'], list):
                for item in resp_json['items']:
                    if 'fieldData' in item and 'custom-html-embed' in item['fieldData']:
                         item['fieldData']['custom-html-embed'] = "(HTML Content Truncated)"
            logger.info(f"Response: {json.dumps(resp_json, indent=2)}")
        except:
            logger.info(f"Response (Raw): {response.text}")
            
        if response.status_code >= 400:
            logger.error(f"❌ API REQUEST FAILED: {label}")
    except Exception as e:
        logger.error(f"Error during debug logging: {e}")

def get_site_locales():
    url = f"{WEBFLOW_API_BASE_URL}/sites"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    
    try:
        logger.info("🌍 Fetching Site Locales...")
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        
        sites = r.json().get('sites', [])
        if not sites:
            logger.error("❌ No sites found.")
            return None, None

        site_id = sites[0]['id']
        logger.info(f"📍 Using Site ID: {site_id}")

        r_site = requests.get(f"{WEBFLOW_API_BASE_URL}/sites/{site_id}", headers=headers)
        r_site.raise_for_status()
        site_data = r_site.json()

        locales_map = {}
        
        primary_obj = site_data.get('locales', {}).get('primary') or site_data.get('locale')
        if primary_obj:
            locales_map['primary'] = primary_obj.get('cmsLocaleId')
            logger.info(f"✅ Found Primary Locale (cmsLocaleId): {locales_map['primary']}")

        secondary_list = site_data.get('locales', {}).get('secondary', [])
        for loc in secondary_list:
            tag = loc.get('tag', '').lower()
            if tag.startswith(TARGET_LOCALE_CODE):
                locales_map['secondary_es'] = loc.get('cmsLocaleId')
                logger.info(f"✅ Found Secondary Locale '{tag}' (cmsLocaleId): {locales_map['secondary_es']}")

        return locales_map, site_id

    except Exception as e:
        logger.error(f"❌ Error fetching Site Locales: {e}")
        if 'r_site' in locals(): log_api_debug(r_site, "Get Site Details")
        return None, None

def force_field_localization():
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WF_SPOTLIGHT_COLLECTION_ID}"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    
    logger.info("🔧 Verifying Schema Localization Settings...")
    
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        col_data = r.json()
        
        fields = col_data.get('fields', [])
        target_field_slug = "custom-html-embed"
        field_found = False
        needs_update = False
        
        for field in fields:
            if field.get('slug') == target_field_slug:
                field_found = True
                if not field.get('isLocalized', False):
                    logger.warning(f"⚠️ Field '{target_field_slug}' is GLOBAL. Fixing now via API...")
                    field['isLocalized'] = True
                    needs_update = True
                else:
                    logger.info(f"✅ Field '{target_field_slug}' is correctly set to Localized.")
                break
        
        if not field_found:
            logger.error(f"❌ Field '{target_field_slug}' not found in collection!")
            return False

        if needs_update:
            patch_payload = {"fields": fields}
            r_patch = requests.patch(url, json=patch_payload, headers=headers)
            log_api_debug(r_patch, "Update Collection Schema")
            r_patch.raise_for_status()
            logger.info(f"🛠️ SUCCESS: Schema updated. '{target_field_slug}' is now Localized.")
            return True
        
        return False
        
    except Exception as e:
        logger.error(f"❌ Failed to force localize field: {e}")
        return False

# --- 🔍 DEBUG HELPERS ---

def debug_print_collection_state():
    """
    Fetches and prints the current state of ALL items in the collection.
    """
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WF_SPOTLIGHT_COLLECTION_ID}/items"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    
    logger.info("🕵️ --- DEBUG: CURRENT COLLECTION STATE ---")
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        data = r.json()
        items = data.get('items', [])
        
        if not items:
            logger.info("   [Empty Collection]")
            return

        for item in items:
            i_id = item['id']
            slug = item['fieldData'].get('slug', 'NO_SLUG')
            name = item['fieldData'].get('name', 'NO_NAME')
            logger.info(f"   🆔 {i_id} | 🐌 {slug} | 📛 {name}")
            
    except Exception as e:
        logger.error(f"❌ Failed to fetch debug info: {e}")
    logger.info("------------------------------------------")

# --- 🚀 GLOBAL PUBLISH FIX ---

def get_publish_domains(site_id):
    """
    Fetches the custom domains for the site.
    Required for V2 Global Publish.
    """
    url = f"{WEBFLOW_API_BASE_URL}/sites/{site_id}/custom_domains"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        data = r.json()
        
        domains = []
        if 'customDomains' in data:
            domains = [d['id'] for d in data['customDomains']]
        
        return domains
    except Exception as e:
        logger.error(f"❌ Failed to fetch custom domains: {e}")
        return []

def publish_site(site_id):
    """
    Triggers a site-wide publish using Explicit Domain IDs.
    Fixes the 400 Bad Request error.
    """
    if not site_id: return
    
    domains = get_publish_domains(site_id)
    
    url = f"{WEBFLOW_API_BASE_URL}/sites/{site_id}/publish"
    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}", 
        "accept": "application/json", 
        "content-type": "application/json"
    }
    
    # Payload must specify domains OR webflowSubdomain
    payload = {
        "publishToWebflowSubdomain": True, # Always publish to staging
        "customDomains": domains # Publish to live domains found
    }
    
    logger.info(f"🌍 TRIGGERING GLOBAL SITE PUBLISH to {len(domains)} custom domains...")
    try:
        r = requests.post(url, json=payload, headers=headers)
        log_api_debug(r, "Global Site Publish")
        r.raise_for_status()
        logger.info("✅ Global Publish Initiated Successfully.")
    except Exception as e:
        logger.error(f"❌ Global Publish Failed: {e}")


# --- 🛠️ WEBFLOW ITEM LOGIC ---

def check_webflow_listing_active(item_id):
    if not item_id or not WEBFLOW_LISTINGS_COL_ID: return False
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_LISTINGS_COL_ID}/items/{item_id}"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    try:
        r = requests.get(url, headers=headers)
        if r.status_code == 404: return False
        r.raise_for_status()
        data = r.json()
        item = data.get('items', [{}])[0] if 'items' in data else data
        if item.get('isArchived', False) or item.get('isDraft', False): return False
        return True
    except:
        return False

def update_webflow_item_content_with_retry(spotlight_id, listing_wf_id, html_content, plain_name, target_cms_locale_id):
    """
    Patches content and EXPLICITLY forces isDraft: False to ensure the item 
    is ready for publishing in this locale.
    """
    if not target_cms_locale_id: return False
    clean_locale_id = str(target_cms_locale_id).strip()
    
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WF_SPOTLIGHT_COLLECTION_ID}/items/{spotlight_id}"
    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept": "application/json",
        "content-type": "application/json"
    }

    payload = {
        "cmsLocaleId": clean_locale_id, 
        "fieldData": {
            "name": plain_name,
            "listing-reference": listing_wf_id,
            "custom-html-embed": html_content
        },
        "isDraft": False,
        "isArchived": False
    }
    
    logger.info(f"📝 Patching Content for Locale: {clean_locale_id}...")
    
    max_retries = 3
    for attempt in range(max_retries):
        try:
            r = requests.patch(url, json=payload, headers=headers)
            
            if r.status_code in [404, 400]:
                logger.warning(f"⏳ Attempt {attempt+1}/{max_retries}: Locale node not ready ({r.status_code}). Retrying in 5s...")
                time.sleep(5)
                continue
            
            r.raise_for_status()
            logger.info(f"✅ Success: Patch applied for {clean_locale_id} (Draft: False)")
            return True
            
        except Exception as e:
            logger.error(f"❌ Patch Attempt {attempt+1} Failed: {e}")
            if attempt < max_retries - 1:
                time.sleep(3)
            else:
                return False

    return False

def find_or_create_golden_record(target_locales):
    """
    Locates the 'Permanent' item using FUZZY SLUG MATCHING.
    
    CRITICAL FIXES:
    1. Does NOT check 'cmsLocaleIds' from list view (False Negative source).
    2. Deletes ALL duplicate items to stop the "Old items stay in collection" bug.
    3. Reuses the newest item found.
    """
    BASE_SLUG = "analyst-daily-pick" 
    
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WF_SPOTLIGHT_COLLECTION_ID}/items"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept": "application/json"}
    
    candidates = []
    
    # 1. Search for ANY item that looks like our pick
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        data = r.json()
        items = data.get('items', [])
        
        for item in items:
            slug = item.get('fieldData', {}).get('slug', '')
            if slug.startswith(BASE_SLUG):
                candidates.append(item)
    except Exception as e:
        logger.error(f"⚠️ Error searching for items: {e}")

    # 2. Handle Candidates
    if candidates:
        # Sort by creation date (newest first)
        # We rely on 'lastUpdated' or 'createdOn'
        candidates.sort(key=lambda x: x.get('createdOn', ''), reverse=True)
        
        golden_item = candidates[0]
        golden_id = golden_item['id']
        logger.info(f"📍 Identified Primary Candidate: {golden_id} (Slug: {golden_item.get('fieldData', {}).get('slug')})")
        
        # 3. AGGRESSIVE CLEANUP: Delete ALL other candidates
        if len(candidates) > 1:
            logger.warning(f"🧹 Found {len(candidates)-1} duplicate/old items. DELETING THEM NOW...")
            for dup in candidates[1:]:
                try:
                    logger.info(f"   🗑️ Deleting duplicate: {dup['id']}")
                    del_url = f"{url}/{dup['id']}"
                    requests.delete(del_url, headers=headers)
                    time.sleep(0.5) # Rate limit nice
                except Exception as e:
                    logger.error(f"   ❌ Failed to delete duplicate {dup['id']}: {e}")

        # 4. We simply RETURN this ID. We do NOT check locales here.
        # If the locales are broken, the subsequent PATCH request will fail or 404.
        # But we stop the premature "Delete & Recreate" loop based on the empty list data.
        return golden_id, False

    # 3. Create NEW if absolutely zero candidates found
    logger.info("☢️ No candidates found. Creating New Golden Record...")
    
    payload = {
        "cmsLocaleIds": target_locales,
        "fieldData": {
            "name": "Analyst Pick Placeholder",
            "slug": BASE_SLUG 
        },
        "isArchived": False,
        "isDraft": False
    }
    
    create_url = f"{WEBFLOW_API_BASE_URL}/collections/{WF_SPOTLIGHT_COLLECTION_ID}/items/bulk"
    try:
        r = requests.post(create_url, json=payload, headers={**headers, "content-type": "application/json"})
        r.raise_for_status()
        resp = r.json()
        
        new_id = None
        if 'items' in resp and resp['items']:
            new_id = resp['items'][0]['id']
        elif 'id' in resp:
            new_id = resp['id']
            
        if new_id:
            logger.info(f"✅ Created New Golden Record: {new_id}")
            return new_id, True 
    except Exception as e:
        logger.error(f"❌ Failed to create Golden Record: {e}")
    
    return None, False

# --- 🔎 Scanning & Logic (Unchanged) ---

def normalize_price(val, currency, mxn_rate):
    val = safe_float(val)
    if val <= 0: return 0.0
    if str(currency).upper() == 'MXN':
        return val / mxn_rate
    return val

def determine_unit_type(u_obj):
    try:
        prop_types = u_obj.get('property_type') or []
        if isinstance(prop_types, list):
            pt_upper = [str(x).upper() for x in prop_types]
            if "LAND" in pt_upper or "LOT" in pt_upper or "TERRENO" in pt_upper:
                return "Land / Lot"

        label = str(u_obj.get('unit') or "").upper()
        if "LOTE" in label or "TERRENO" in label:
            return "Land / Lot"

        beds = u_obj.get('bedrooms')
        if beds is None or beds == "":
            return "Studio"

        try:
            b_int = int(float(beds))
            if b_int == 0: return "Studio"
            if b_int > 4: return "4+ Bed"
            if b_int == 4: return "4+ Bed"
            return f"{b_int} Bed"
        except:
            return "Studio"
    except:
        return "Studio"

def calculate_analyst_score(candidate, strategy):
    equity_per_m2 = candidate['market_m2'] - candidate['price_m2']
    total_equity = equity_per_m2 * (candidate['size_m2'] or 1.0)

    if strategy['sort_metric'] == 'equity_gap_desc':
        return total_equity
    elif strategy['sort_metric'] == 'prestige_score':
        return math.log(max(candidate['unit_price_usd'], 1)) * 10 + (total_equity / 2000)
    return total_equity

def scan_listing_units(record, mxn_rate, history, strategy, benchmarks):
    p = record.payload

    if not p.get('webflow_item_id'): return None

    dev_name_raw = p.get('development_name') or p.get('name') or "Development"
    dev_name = str(dev_name_raw).split('|')[0].strip()
    if is_development_blocked(history, dev_name): return None

    city = str(p.get('city') or "Riviera Maya").title()
    region = str(p.get('region') or "").title()

    units = p.get('unit_prices', [])
    available_units = [u for u in units if str(u.get('availability')).lower() == "available"]

    if not available_units: return None

    scarcity_count = len(available_units)
    listing_curr = p.get('currency', 'USD')

    prop_summary = p.get('summary') or p.get('summary_description') or p.get('description') or ""

    for u in available_units:
        types = u.get('property_type') or []
        if isinstance(types, list) and "Commercial" in types: continue

        raw_price = safe_float(u.get('price'))
        pricing_opts = u.get('pricing_options')
        if isinstance(pricing_opts, list) and len(pricing_opts) > 0:
             opt_price = safe_float(pricing_opts[0].get('price'))
             if opt_price > 0: raw_price = opt_price

        if raw_price <= 0: continue

        size_m2 = safe_float(u.get('total_m2'))
        if size_m2 <= 10: size_m2 = safe_float(u.get('int_m2'))
        if size_m2 <= 5: continue

        u_curr = u.get('currency') or listing_curr
        price_usd = normalize_price(raw_price, u_curr, mxn_rate)

        if 'min_price' in strategy['criteria'] and price_usd < strategy['criteria']['min_price']: continue
        if 'max_price' in strategy['criteria'] and price_usd > strategy['criteria']['max_price']: continue

        u_type = determine_unit_type(u)
        unit_label = str(u.get('unit') or "Unit")

        price_m2 = price_usd / size_m2
        market_m2 = get_benchmark_price(benchmarks, city, region, u_type)

        if not market_m2:
             old_delta = safe_float(p.get('market_stats', {}).get('delta_pct', 0))
             if old_delta != 0 and old_delta != -100:
                  market_m2 = price_m2 / (1 + (old_delta/100.0))
             else:
                  continue

        delta_pct = ((price_m2 - market_m2) / market_m2) * 100.0

        if 'min_delta' in strategy['criteria'] and delta_pct < strategy['criteria']['min_delta']: continue
        if 'max_delta' in strategy['criteria'] and delta_pct > strategy['criteria']['max_delta']: continue

        candidate = {
            'record': record,
            'unit_price_usd': price_usd,
            'size_m2': size_m2,
            'price_m2': price_m2,
            'market_m2': market_m2,
            'delta_pct': delta_pct,
            'u_type': u_type,
            'unit_label': unit_label,
            'city': city,
            'region': region,
            'dev_name': dev_name,
            'prop_summary': prop_summary[:800],
            'scarcity_count': scarcity_count,
            'webflow_id': p.get('webflow_item_id'),
            'property_url': p.get('property_url') or '#'
        }
        return candidate

    return None

# --- AI & HTML Content ---

def generate_analyst_content_multilingual(winner):
    from lib.llm_utils import call_llm_with_retry

    price_str = f"${int(winner['unit_price_usd']):,}" if winner.get('unit_price_usd') else "—"
    pm2_str = f"${int(winner['price_m2']):,}"
    avg_pm2_str = f"${int(winner['market_m2']):,}"
    size_text = f"{winner['size_m2']:.0f} m²" if winner.get('size_m2') else "surface on request"

    prompt = f"""
    ROLE: You are a Quantitative Real Estate Analyst for the Riviera Maya.
    TASK: Write the text for the "Analyst's Alpha Pick" widget in BOTH English (en) and Spanish (es).
    
    --- DATA FEED ---
    Asset: {winner['dev_name']}
    Typology: {winner['u_type']} in {winner['city']}
    Surface: {size_text}
    
    METRICS (The Alpha):
    - Price/m²: {pm2_str} USD/m²
    - Market Avg: {avg_pm2_str} USD/m²
    - Delta: {winner['delta_pct']:.1f}% vs Market
    
    PROPERTY CONTEXT:
    "{winner['prop_summary']}"

    --- INSTRUCTIONS ---
    1. **Format**: Single JSON object with keys "en" and "es".
    2. **English**:
       - Title: Punchy. E.g. "{winner['dev_name']}: Value Play".
       - Body: 45 words max. Structure: "Trading at {pm2_str}/m² (vs avg {avg_pm2_str}). [SURFACE/FEATURES]." Do NOT claim unit counts or availability.
       - CTA: "View Full Analysis"
    3. **Spanish**:
       - Title: Translated and punchy.
       - Body: 45 words max. Professional Real Estate tone. Structure: "Cotizando a {pm2_str}/m² (vs prom {avg_pm2_str}). [SUPERFICIE/CARACTERÍSTICAS]." No claims about units remaining.
       - CTA: "Ver Análisis Completo"
    
    OUTPUT JSON:
    {{
        "en": {{ "title": "...", "body": "...", "cta": "..." }},
        "es": {{ "title": "...", "body": "...", "cta": "..." }}
    }}
    """

    default_en = {
        "title": f"Alpha Pick: {winner['dev_name']}",
        "body": f"Trading at {pm2_str}/m² versus the local average of {avg_pm2_str}/m². {winner['u_type']} typology, {size_text}.",
        "cta": "View Full Analysis"
    }

    default_es = {
        "title": f"Selección Alpha: {winner['dev_name']}",
        "body": f"Cotizando a {pm2_str}/m² contra el promedio local de {avg_pm2_str}/m². Tipología {winner['u_type']}, {size_text}.",
        "cta": "Ver Análisis Completo"
    }

    try:
        result = call_llm_with_retry(prompt=prompt, max_tokens=2048, json_mode=True)
        content = json.loads(result) if result else None

        if isinstance(content, list): content = content[0]
        if 'en' not in content: content['en'] = default_en
        if 'es' not in content: content['es'] = default_es

        return content
    except Exception as e:
        logger.error(f"❌ OpenRouter Error: {e}")
        return {"en": default_en, "es": default_es}

def generate_html_widget(winner, ai_content, lang="en"):

    # Language Dictionaries
    labels = {
        "en": {
            "badge": "Analyst's Alpha Pick",
            "entry": "Entry Price",
            "market": "Neighborhood Avg",
            "total": "Est. Total",
            "surface": "Surface",
            "sqm": "USD / m²",
            "m2": "m²"
        },
        "es": {
            "badge": "Selección del Analista",
            "entry": "Precio Entrada",
            "market": "Promedio Zona",
            "total": "Total Est.",
            "surface": "Superficie",
            "sqm": "USD / m²",
            "m2": "m²"
        }
    }

    L = labels.get(lang, labels['en'])
    T = ai_content.get(lang, ai_content['en'])

    raw_images = winner.get('images', [])
    image_urls = []
    for img_obj in raw_images:
        if isinstance(img_obj, dict):
            if 'srcset' in img_obj and '800w' in img_obj['srcset']:
                image_urls.append(img_obj['srcset']['800w'])
            elif 'url' in img_obj:
                image_urls.append(img_obj['url'])
        elif isinstance(img_obj, str):
            image_urls.append(img_obj)
    image_urls = image_urls[:4]
    if not image_urls:
        # Always-render placeholder (via.placeholder.com is unreliable/blocked).
        image_urls = ["data:image/svg+xml;utf8,"
                      "<svg xmlns='http://www.w3.org/2000/svg' width='800' height='600'>"
                      "<rect width='100%' height='100%' fill='%2309090b'/>"
                      "<text x='50%' y='50%' fill='%23ff6314' font-family='sans-serif' "
                      "font-size='42' text-anchor='middle'>Casamigo</text></svg>"]

    slides_html = "".join([f'<div class="swiper-slide"><img src="{url}" loading="lazy"></div>' for url in image_urls])

    price_fmt = f"${int(winner['unit_price_usd']):,} USD" if winner.get('unit_price_usd') else "—"
    pm2_fmt = f"${int(winner['price_m2']):,}"
    avg_pm2_fmt = f"${int(winner['market_m2']):,}"
    size_fmt = f"{winner['size_m2']:.0f}" if winner.get('size_m2') else "—"

    is_deal = winner['delta_pct'] < 0
    comp_color = "#ff6314" if is_deal else "#FFAB00"

    html_blob = f"""
    <!-- START: Analyst's Alpha Pick ({lang.upper()}) -->
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swiper@11/swiper-bundle.min.css" />
    <style>
        .alpha-wrapper {{ width: 100%; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
        .alpha-container {{
            background: #000000;
            color: #ffffff;
            border-radius: 6px;
            overflow: hidden;
            display: flex;
            flex-direction: column;
            border: 1px solid #444444;
        }}
        @media (min-width: 991px) {{ .alpha-container {{ flex-direction: row; }} }}
        
        .alpha-visual {{
            width: 100%;
            position: relative;
            flex-shrink: 0;
            height: 250px; /* Base height for mobile */
        }}
        @media (min-width: 991px) {{
            .alpha-visual {{
                width: 45%;
                height: auto; /* Let it grow vertically with the container */
            }}
        }}
        
        .swiper-alpha {{ width: 100%; height: 100%; position: absolute; top: 0; left: 0; }}
        .swiper-slide img {{ width: 100%; height: 100%; object-fit: cover; }}
        
        .alpha-content {{
            padding: 20px;
            flex: 1;
            display: flex;
            flex-direction: column;
            justify-content: space-between; /* Creates natural spacing */
            gap: 15px;
        }}
        
        .alpha-badge {{
            background: rgba(255, 99, 20, 0.15);
            color: #ff6314;
            font-size: 0.75rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 1px;
            padding: 6px 12px;
            border-radius: 4px;
            width: fit-content;
            border: 1px solid rgba(255, 99, 20, 0.3);
        }}
        
        h2.alpha-title {{
            font-size: 1.5rem;
            font-weight: 700;
            line-height: 1.2;
            margin: 0;
            color: #ffffff;
        }}
        
        .alpha-body {{
            font-size: 0.95rem;
            color: #cccccc;
            line-height: 1.5;
            margin: 0;
        }}
        
        .data-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 15px;
            padding: 15px 0;
            border-top: 1px solid #444444;
            border-bottom: 1px solid #444444;
            margin: 0;
        }}
        
        .data-point label {{ display: block; font-size: 0.7rem; color: #999999; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 2px; }}
        .data-point .value {{ font-size: 1.1rem; font-weight: 700; color: #ffffff; }}
        .data-point .sub-value {{ font-size: 0.75rem; color: #ff6314; }}
        
        .alpha-cta {{
            background: #ff6314;
            color: #ffffff;
            text-align: center;
            padding: 12px;
            border-radius: 4px;
            font-weight: 700;
            text-decoration: none;
            transition: background 0.2s;
        }}
        .alpha-cta:hover {{ background: #e0540f; }}
        
    </style>

    <div class="alpha-wrapper">
        <div class="alpha-container">
            <div class="alpha-visual">
                <div class="swiper swiper-alpha">
                    <div class="swiper-wrapper">{slides_html}</div>
                    <div class="swiper-button-next"></div>
                    <div class="swiper-button-prev"></div>
                </div>
            </div>
            <div class="alpha-content">
                <div> <!-- Group top content together -->
                    <div class="alpha-badge">{L['badge']}</div>
                    <h2 class="alpha-title">{T['title']}</h2>
                    <div class="alpha-body">{T['body']}</div>
                </div>
                
                <div class="data-grid">
                    <div class="data-point">
                        <label>{L['entry']}</label>
                        <div class="value">{pm2_fmt}</div>
                        <div class="sub-value" style="color:#888;">{L['sqm']}</div>
                    </div>
                    <div class="data-point">
                        <label>{L['market']}</label>
                        <div class="value" style="color: {comp_color};">{avg_pm2_fmt}</div>
                         <div class="sub-value" style="color:#888;">{L['sqm']}</div>
                    </div>
                    <div class="data-point">
                        <label>{L['total']}</label>
                        <div class="value">{price_fmt}</div>
                    </div>
                    <div class="data-point">
                        <label>{L['surface']}</label>
                        <div class="value">{size_fmt} <span style="font-size:0.8rem;">{L['m2']}</span></div>
                    </div>
                </div>
                
                <a href="{winner['property_url']}" target="_blank" class="alpha-cta">{T['cta']}</a>
            </div>
        </div>
    </div>
    <script src="https://cdn.jsdelivr.net/npm/swiper@11/swiper-bundle.min.js"></script>
    <script>
        var swiperCheck = setInterval(function() {{
            if (typeof Swiper !== 'undefined') {{
                clearInterval(swiperCheck);
                new Swiper(".swiper-alpha", {{
                    loop: true,
                    autoplay: {{ delay: 5000 }},
                    navigation: {{ nextEl: ".swiper-button-next", prevEl: ".swiper-button-prev" }}
                }});
            }}
        }}, 200);
    </script>
    <!-- END: Analyst's Alpha Pick -->
    """
    return html_blob


def publish_webflow_items(item_id, locale_ids):
    """
    Publishes the item to specific locales.
    """
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WF_SPOTLIGHT_COLLECTION_ID}/items/publish"
    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept": "application/json",
        "content-type": "application/json"
    }
    
    clean_locale_ids = [str(lid).strip() for lid in locale_ids if lid]

    payload = {
        "items": [
            {
                "id": item_id,
                "localeIds": clean_locale_ids
            }
        ]
    }
    
    logger.info(f"🚀 Publishing Item {item_id} to Locales: {clean_locale_ids}...")
    
    try:
        r = requests.post(url, json=payload, headers=headers)
        # log_api_debug(r, "Publish Request") # Uncomment if you need raw debug
        r.raise_for_status()
        
        resp = r.json()
        if 'errors' in resp and resp['errors']:
            logger.error(f"❌ Publish returned errors: {resp['errors']}")
            return False
            
        logger.info(f"✅ Publish Request Accepted (202).")
        return True
    except Exception as e:
        logger.error(f"❌ Publish Failed: {e}")
        return False


def run_daily_pick():
    logger.info("🕵️ Starting Analyst's Scan...")
    
    # 0. DEBUG: Print current state
    debug_print_collection_state()

    # 1. FIX SCHEMA
    schema_updated = force_field_localization()
    if schema_updated:
        logger.info("⏳ Waiting 5 seconds for Schema changes to propagate...")
        time.sleep(5)

    configure_gemini()
    use_sql = sql_source is not None and sql_source.source() == "sql"
    client = None
    if use_sql:
        client = None
    else:
        client = get_qdrant_client()
        ensure_listing_indices(client)

    # Load Data
    mxn_rate = load_exchange_rates()
    history = load_history()
    if use_sql:
        benchmarks = build_sql_benchmarks(mxn_rate)
    else:
        benchmarks = load_market_trends(client)
    
    # Identify Locales
    locales_map, site_id = get_site_locales()
    if not locales_map or 'primary' not in locales_map:
        logger.error("❌ Critical: Could not detect Primary Locale ID. Aborting.")
        return
    
    cms_id_primary = locales_map['primary']
    cms_id_secondary = locales_map.get('secondary_es')
    
    logger.info(f"🌍 Configured Locales - Primary: {cms_id_primary} | Secondary: {cms_id_secondary}")

    # --- STRATEGY EXECUTION ---
    strategy_keys = list(STRATEGIES.keys())
    random.shuffle(strategy_keys)

    winner = None

    for strat_key in strategy_keys:
        active_strategy = STRATEGIES[strat_key]
        logger.info(f"🎰 Trying Strategy: {strat_key}")

        candidates = []
        if use_sql:
            candidates = scan_sql_developments(
                mxn_rate, history, active_strategy, benchmarks)
        else:
            scroll_filter = models.Filter(
                should=[
                    models.FieldCondition(key="market_stats.primary_category", match=models.MatchValue(value=cat))
                    for cat in active_strategy['criteria']['primary_categories']
                ]
            )
            offset = None

            while True:
                try:
                    res, offset = client.scroll(COL_LISTINGS, scroll_filter=scroll_filter, limit=100, offset=offset, with_payload=PICK_PAYLOAD_FIELDS)
                except Exception as e:
                    logger.error(f"Qdrant Error: {e}")
                    break

                for record in res:
                    unit_deal = scan_listing_units(record, mxn_rate, history, active_strategy, benchmarks)
                    if unit_deal:
                        candidates.append(unit_deal)

                if offset is None: break

        if not candidates:
            logger.warning(f"⚠️ No candidates found for {strat_key}. Trying next strategy...")
            continue

        random.shuffle(candidates)
        candidates.sort(key=lambda x: calculate_analyst_score(x, active_strategy), reverse=True)

        for cand in candidates:
            if check_webflow_listing_active(cand['webflow_id']):
                winner = cand
                break
            time.sleep(0.1)

        if winner:
            break 
        
        logger.warning(f"⚠️ Strategy {strat_key} yielded candidates, but none were Active in Webflow.")

    if not winner: 
        logger.error("❌ All strategies exhausted. No active candidates found.")
        return

    logger.info(f"🏆 WINNER: {winner['dev_name']} | Price/m2: ${winner['price_m2']:,.0f}")

    # Generate Content
    ai_content = generate_analyst_content_multilingual(winner)
    
    # -----------------------------------------------------------
    # WEBFLOW UPDATE LOGIC (FIXED)
    # -----------------------------------------------------------
    
    target_locales = [cms_id_primary]
    if cms_id_secondary: 
        target_locales.append(cms_id_secondary)

    # 1. FIND OR CREATE (With Cleanup & False Negative Fix)
    spotlight_id, is_newly_created = find_or_create_golden_record(target_locales)
    
    if not spotlight_id:
        logger.error("❌ Critical Failure: Could not establish a valid Item ID. Aborting.")
        return

    if is_newly_created:
        logger.info("⏳ New item created. Waiting 10s for propagation...")
        time.sleep(10)

    # 2. PATCH CONTENT (Force Draft: False)
    
    # Primary (EN)
    html_en = generate_html_widget(winner, ai_content, lang="en")
    name_en = f"Analyst Pick - {winner['dev_name']}"
    update_webflow_item_content_with_retry(spotlight_id, winner['webflow_id'], html_en, name_en, cms_id_primary)

    # Secondary (ES)
    if cms_id_secondary:
        logger.info("⏳ Pausing 2s before patching Secondary Locale...")
        time.sleep(2) 
        html_es = generate_html_widget(winner, ai_content, lang="es")
        name_es = f"Selección del Analista - {winner['dev_name']}"
        update_webflow_item_content_with_retry(spotlight_id, winner['webflow_id'], html_es, name_es, cms_id_secondary)
    
    # 3. PUBLISH ITEM (For CMS Cache)
    # Note: We do NOT publish blindly here, we wait for the Global Publish to handle the heavy lifting
    # BUT we still do it to ensure the item state is "Published" in the dashboard.
    logger.info("🚀 Publishing Item...")
    publish_webflow_items(spotlight_id, target_locales)

    # 4. GLOBAL PUBLISH (The FIX for Ghost Content & Staged ES)
    logger.info("⏳ Waiting 5s before Global Publish...")
    time.sleep(5)
    publish_site(site_id)

    save_history(history, winner['dev_name'])
    logger.info("🏁 Workflow Complete.")

if __name__ == "__main__":
    run_daily_pick()
