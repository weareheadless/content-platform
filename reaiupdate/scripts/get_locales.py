import os
import json
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("WEBFLOW_API_KEY")
HEADERS = {"Authorization": f"Bearer {API_KEY}", "accept": "application/json"}

def print_locale_info(loc_obj, label):
    """Helper to print locale details cleanly"""
    print(f"--- {label} ---")
    print(f"Name:        {loc_obj.get('displayName')}")
    print(f"Tag (ISO):   {loc_obj.get('tag') or loc_obj.get('shortName')}")
    print(f"CMS ID:      {loc_obj.get('cmsLocaleId')}")  # <--- THIS IS THE ONE YOU NEED
    print(f"Site ID:     {loc_obj.get('id')}")

def run():
    # 1. Get List of Sites
    print("📡 Fetching Sites...")
    r = requests.get("https://api.webflow.com/v2/sites", headers=HEADERS)
    r.raise_for_status()
    sites_data = r.json()
    
    # Handle if 'sites' key exists or it's a list
    sites = sites_data.get('sites', []) if 'sites' in sites_data else sites_data
    
    if not sites:
        print("❌ No sites found.")
        return

    # 2. Inspect the first site found
    target_site = sites[0]
    site_id = target_site.get('id')
    site_name = target_site.get('displayName')
    print(f"✅ Analyzing Site: {site_name} (ID: {site_id})")

    # 3. Get Full Site Details (Locales are often hidden in the list view, so we fetch details)
    r_detail = requests.get(f"https://api.webflow.com/v2/sites/{site_id}", headers=HEADERS)
    site_detail = r_detail.json()

    # 4. Extract Locales
    # Webflow v2 usually puts them under 'locales' object with 'primary' and 'secondary' keys
    locales_container = site_detail.get('locales') or site_detail.get('locale')

    if not locales_container:
        print("\n⚠️ No 'locales' field found in site object. Dumping keys for debugging:")
        print(site_detail.keys())
        return

    print("\n🌍 LOCALE DATA FOUND")
    print("====================")

    # Check Primary
    if 'primary' in locales_container:
        print_locale_info(locales_container['primary'], "PRIMARY LOCALE")

    # Check Secondary (Array)
    if 'secondary' in locales_container:
        secondaries = locales_container['secondary']
        for idx, loc in enumerate(secondaries):
            print_locale_info(loc, f"SECONDARY LOCALE #{idx+1}")

if __name__ == "__main__":
    run()
