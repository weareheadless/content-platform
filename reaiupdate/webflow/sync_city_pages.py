import os
import requests
import logging
import unicodedata
import re
from dotenv import load_dotenv
from qdrant_client import QdrantClient

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
TARGET_COLLECTION = "city_investment_briefs"
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_CITIES_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")

def get_qdrant_client():
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT credentials missing.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

def get_webflow_field_details_map(collection_id: str, api_key: str) -> dict:
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    headers = {
        "accept": "application/json", 
        "authorization": f"Bearer {api_key}"
    }
    try:
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        return {
            f['displayName']: {'id': f['id'], 'slug': f['slug'], 'type': f['type']} 
            for f in response.json().get('fields', [])
        }
    except Exception as e:
        logger.error(f"❌ Could not fetch Webflow schema: {e}")
        return {}

def publish_report(city_name: str, html_body: str):
    if not WEBFLOW_API_KEY or not WEBFLOW_CITIES_ID:
        logger.error("❌ Webflow credentials missing.")
        return

    # Slug Generation
    normalized_name = unicodedata.normalize('NFKD', city_name).encode('ascii', 'ignore').decode('utf-8')
    clean_slug = re.sub(r'[^a-z0-9]+', '-', normalized_name.lower()).strip('-')

    # Schema Mapping
    field_map = get_webflow_field_details_map(WEBFLOW_CITIES_ID, WEBFLOW_API_KEY)
    content_slug = None
    for target_name in ["HTML Content", "Html Content", "Body", "Content", "Rich Text"]:
        if target_name in field_map:
            content_slug = field_map[target_name]['slug']
            break
            
    if not content_slug:
        existing_slugs = [v['slug'] for v in field_map.values()]
        if "html_content" in existing_slugs: content_slug = "html_content"
        elif "html-content" in existing_slugs: content_slug = "html-content"

    if not content_slug:
        logger.error("❌ Could not find Rich Text field slug.")
        return

    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept": "application/json",
        "content-type": "application/json"
    }

    try:
        # Check existing items
        list_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_CITIES_ID}/items"
        response = requests.get(list_url, headers=headers)
        response.raise_for_status()
        
        items = response.json().get('items', [])
        item_id = None
        for item in items:
            if item.get('fieldData', {}).get('name') == city_name:
                item_id = item.get('id')
                break

        field_data = {
            "name": city_name,
            "slug": clean_slug,
            content_slug: html_body 
        }
        
        payload = {
            "isArchived": False,
            "isDraft": False,
            "fieldData": field_data
        }

        if item_id:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_CITIES_ID}/items/{item_id}/live"
            resp = requests.patch(url, json=payload, headers=headers)
            action = "Updated"
        else:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_CITIES_ID}/items/live"
            resp = requests.post(url, json=payload, headers=headers)
            action = "Created"

        resp.raise_for_status()
        logger.info(f"✅ Webflow: {action} {city_name}")

    except requests.exceptions.HTTPError as e:
        logger.error(f"❌ Webflow Sync Error for {city_name}: {e}")

def run_sync():
    client = get_qdrant_client()
    logger.info("📡 Starting CMS Sync...")

    next_offset = None
    while True:
        records, next_offset = client.scroll(
            collection_name=TARGET_COLLECTION,
            limit=50,
            offset=next_offset,
            with_payload=True
        )
        
        for record in records:
            p = record.payload
            city_name = p.get('city_name')
            html_content = p.get('html_content')
            
            if city_name and html_content:
                publish_report(city_name, html_content)

        if next_offset is None: break

    logger.info("🎉 Sync Complete.")

if __name__ == "__main__":
    run_sync()
