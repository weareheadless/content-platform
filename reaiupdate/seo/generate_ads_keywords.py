import os
import sys
import csv
import logging
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
WEBFLOW_CITIES_COLLECTION_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")

# Google Ads Specifics
GOOGLE_ADS_CAMPAIGN = os.getenv("GOOGLE_ADS_CAMPAIGN", "Your Campaign Name")
GOOGLE_ADS_ADGROUP = os.getenv("GOOGLE_ADS_ADGROUP", "Your Ad Group Name")

OUTPUT_FILE = "google_ads_bulk_upload.csv"

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(message)s')

def create_session():
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504))
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('https://', adapter)
    session.headers.update({
        "accept": "application/json", 
        "authorization": f"Bearer {WEBFLOW_API_KEY}", 
        "content-type": "application/json"
    })
    return session

def get_all_items(session, collection_id, label="items"):
    url = f"https://api.webflow.com/v2/collections/{collection_id}/items"
    items = []
    offset, limit, total = 0, 100, None
    try:
        while total is None or offset < total:
            response = session.get(url, params={"limit": limit, "offset": offset})
            response.raise_for_status()
            data = response.json()
            total = data.get('pagination', {}).get('total', 0)
            items.extend(data.get('items', []))
            offset += limit
            sys.stdout.write(f"\r   - Fetching {label}... {min(offset, total)}/{total}")
            sys.stdout.flush()
        print("") 
        return items
    except Exception as e:
        logging.error(f"Error fetching {label}: {e}")
        return []

def build_city_map(session, cities_collection_id):
    if not cities_collection_id: return {}
    items = get_all_items(session, cities_collection_id, "Cities")
    city_map = {}
    for item in items:
        fd = item.get('fieldData', {})
        name = fd.get('name') or fd.get('city') or fd.get('location')
        if item.get('id') and name:
            city_map[item.get('id')] = name
    return city_map

def detect_city_field_slug(items, city_map):
    possible_slugs = {} 
    for item in items[:50]:
        fd = item.get('fieldData', {})
        for key, value in fd.items():
            if isinstance(value, str) and value in city_map:
                possible_slugs[key] = possible_slugs.get(key, 0) + 1
    if possible_slugs:
        return max(possible_slugs, key=possible_slugs.get)
    return "city"

# --- HELPER: Format Price ---
def format_price_string(min_p, max_p):
    try:
        min_p = float(min_p) if min_p else 0
        max_p = float(max_p) if max_p else 0
    except ValueError:
        return "Call for Price"

    if min_p == 0: return "Call for Price"

    def shorten(num):
        if num >= 1_000_000:
            val = round(num / 1_000_000, 2)
            return f"${val}M".replace(".0M", "M")
        elif num >= 1_000:
            val = int(num / 1_000)
            return f"${val}k"
        return f"${int(num)}"

    if max_p == 0 or min_p == max_p:
        return shorten(min_p)
    else:
        return f"From {shorten(min_p)}"

# --- HELPER: Status from Percentage ---
def get_status_text(sold_percentage):
    try:
        pct = float(sold_percentage) if sold_percentage else 0
    except ValueError:
        pct = 0

    if pct >= 90:
        return "Last Units Remaining"
    elif pct >= 60:
        return f"Over {int(pct)}% Sold"
    elif pct >= 10:
        return "Selling Fast"
    else:
        return "Pre-Construction"

def generate_csv():
    session = create_session()
    
    if not WEBFLOW_CITIES_COLLECTION_ID:
        logging.critical("WEBFLOW_CITIES_COLLECTION_ID missing")
        sys.exit(1)

    city_lookup = build_city_map(session, WEBFLOW_CITIES_COLLECTION_ID)
    developments = get_all_items(session, WEBFLOW_COLLECTION_ID, "Developments")
    city_field_slug = detect_city_field_slug(developments, city_lookup)

    unique_rows = {}

    for item in developments:
        if item.get('isArchived') or item.get('isDraft'): continue
        
        fd = item.get('fieldData', {})
        name = fd.get('name') or fd.get('development-name')
        if not name: continue
        
        slug = fd.get('slug')
        city_ref = fd.get(city_field_slug)
        city_name = city_lookup.get(city_ref, "")
        
        clean_name = name.strip()
        clean_city = city_name.strip()
        
        if clean_city:
            keyword = f"{clean_name} {clean_city}"
        else:
            keyword = clean_name

        # --- EXTRACT FIELDS ---
        price_min = fd.get('default-price-min') or fd.get('default_price_min') or fd.get('price')
        price_max = fd.get('default-price-max') or fd.get('default_price_max')
        sold_pct = fd.get('sold-percentage') or fd.get('sold_percentage')

        # --- FORMAT DATA ---
        customizer_price = format_price_string(price_min, price_max)
        customizer_status = get_status_text(sold_pct)
        
        final_url = f"https://www.casamigo.net/property/{slug}"
        
        if keyword not in unique_rows:
            unique_rows[keyword] = {
                "Campaign": GOOGLE_ADS_CAMPAIGN,
                "Ad group": GOOGLE_ADS_ADGROUP,
                "Keyword": keyword,
                "Customizer:ListingPrice": customizer_price,
                "Customizer:Status": customizer_status,
                "Final URL": final_url
            }

    sorted_keywords = sorted(unique_rows.keys())

    try:
        with open(OUTPUT_FILE, mode='w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            # REMOVED AMENITIES FROM HEADER
            headers = ["Campaign", "Ad group", "Keyword", "Customizer:ListingPrice", "Customizer:Status", "Final URL"]
            writer.writerow(headers)
            
            for kw in sorted_keywords:
                data = unique_rows[kw]
                writer.writerow([
                    data["Campaign"],
                    data["Ad group"],
                    data["Keyword"],
                    data["Customizer:ListingPrice"],
                    data["Customizer:Status"],
                    data["Final URL"]
                ])
                
        logging.info(f"Generated {len(sorted_keywords)} rows in '{OUTPUT_FILE}' ready for Bulk Upload.")
        
    except IOError as e:
        logging.error(f"File Write Error: {e}")

if __name__ == '__main__':
    generate_csv()
