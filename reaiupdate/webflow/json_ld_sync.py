# json_ld_sync.py - v1.4 (Link to Parent Development & Remove Typology Gallery)
import os
import logging
import argparse
import requests
import time
import json
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from urllib.parse import urlparse
from pathlib import Path

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- Qdrant Configuration ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"

# --- Webflow Configuration ---
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
WEBFLOW_SCHEMA_DATA_COLLECTION_ID = os.getenv("WEBFLOW_SCHEMA_DATA_COLLECTION_ID")
WEBFLOW_FLOOR_PLANS_COLLECTION_ID = os.getenv("WEBFLOW_FLOOR_PLANS_COLLECTION_ID")
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

# --- Global Caches ---
collection_schema_cache = {}

# --- Helper Functions ---

def get_webflow_field_details_map(collection_id: str, session: requests.Session) -> dict | None:
    if collection_id in collection_schema_cache:
        return collection_schema_cache[collection_id]
    
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    try:
        response = session.get(url)
        response.raise_for_status()
        schema = {f['displayName']: {'id': f['id'], 'slug': f['slug'], 'type': f['type']} for f in response.json().get('fields', [])}
        collection_schema_cache[collection_id] = schema
        logging.info(f"Successfully fetched and cached schema for collection {collection_id}")
        return schema
    except requests.exceptions.HTTPError as e:
        logging.error(f"FATAL: Could not fetch Webflow schema for collection {collection_id}: {e.response.text}")
        return None

def publish_webflow_items(session: requests.Session, item_ids: list[str], collection_id: str):
    if not item_ids: return
    logging.info(f"Publishing {len(item_ids)} items for collection {collection_id}...")
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/publish"
    try:
        res = session.post(url, json={"itemIds": item_ids})
        res.raise_for_status()
        logging.info(f"  - Successfully published batch.")
    except requests.exceptions.HTTPError as e:
        logging.error(f"Failed to publish items for collection {collection_id}. Reason: {e.response.text}")
        raise e

def delete_webflow_items(session: requests.Session, item_ids: list[str], collection_id: str):
    if not item_ids: return
    logging.info(f"Deleting {len(item_ids)} surplus items from collection {collection_id}...")
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"
    try:
        res = session.delete(url, json={"items": item_ids})
        res.raise_for_status()
        logging.info(f"  - Successfully deleted batch of surplus items.")
    except requests.exceptions.HTTPError as e:
        logging.error(f"Failed to delete surplus items. Reason: {e.response.text}")

# --- Core Sync Functions ---

def sync_floor_plans(session: requests.Session, dev_name: str, floor_plan_data_list: list, existing_fp_ids: list[str]) -> list[str]:
    logging.info(f"Syncing {len(floor_plan_data_list)} floor plan items for '{dev_name}'. Found {len(existing_fp_ids)} existing items.")
    
    final_item_ids = []
    floor_plans_schema = get_webflow_field_details_map(WEBFLOW_FLOOR_PLANS_COLLECTION_ID, session)
    if not floor_plans_schema:
        raise Exception("Could not get Floor Plans schema.")
    
    items_to_update = min(len(floor_plan_data_list), len(existing_fp_ids))
    
    for i in range(items_to_update):
        fp_data = floor_plan_data_list[i]
        item_id = existing_fp_ids[i]
        field_data = build_floor_plan_payload(dev_name, fp_data, floor_plans_schema)
        try:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_FLOOR_PLANS_COLLECTION_ID}/items/{item_id}"
            res = session.patch(url, json={"fieldData": field_data})
            res.raise_for_status()
            final_item_ids.append(item_id)
            logging.info(f"  - Updated floor plan item: {field_data.get('name', 'N/A')} (ID: {item_id})")
        except requests.HTTPError as e:
            logging.error(f"  - Failed to update floor plan {item_id}: {e.response.text}")

    for i in range(items_to_update, len(floor_plan_data_list)):
        fp_data = floor_plan_data_list[i]
        field_data = build_floor_plan_payload(dev_name, fp_data, floor_plans_schema)
        try:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_FLOOR_PLANS_COLLECTION_ID}/items"
            res = session.post(url, json={"fieldData": field_data})
            res.raise_for_status()
            new_id = res.json()["id"]
            final_item_ids.append(new_id)
            logging.info(f"  - Created new floor plan item: {field_data.get('name', 'N/A')} (ID: {new_id})")
        except requests.HTTPError as e:
            logging.error(f"  - Failed to create floor plan: {e.response.text}")

    surplus_ids = [item_id for item_id in existing_fp_ids if item_id not in final_item_ids]
    if surplus_ids:
        delete_webflow_items(session, surplus_ids, WEBFLOW_FLOOR_PLANS_COLLECTION_ID)
        
    return final_item_ids


def build_floor_plan_payload(dev_name: str, place_data: dict, schema: dict) -> dict:
    """
    Builds the Webflow payload for a single floor plan item.
    Expects `place_data` to be the full 'Apartment' or 'Residence' object from the 'containsPlace' array.
    """
    # Extract the nested floor plan details and the top-level offers
    floor_plan_details = place_data.get("floorPlan", {})
    offers_data = place_data.get("offers", {})

    # Use the apartment/residence name as the primary name for the floor plan
    fp_name = place_data.get("name", "Unnamed Floor Plan")
    unique_name = f"{dev_name} - {fp_name}"
    payload = {"name": unique_name, "_archived": False, "_draft": False}
    
    # --- Populate fields from the nested 'floorPlan' object ---
    if (s := schema.get("Bedrooms")) and (v := floor_plan_details.get("numberOfBedrooms")): 
        payload[s['slug']] = v
    if (s := schema.get("Floor Size (m²)")) and (v := floor_plan_details.get("floorSize", {}).get("value")): 
        payload[s['slug']] = float(v)
    if (s := schema.get("Layout Image")) and (url := floor_plan_details.get("layoutImage")):
        payload[s['slug']] = {"url": url}

    # --- Populate fields from the 'offers' object ---
    if (s := schema.get("Offer: Anchor URL")) and (v := offers_data.get("url")): 
        payload[s['slug']] = v
    
    price_spec = offers_data.get("priceSpecification", {})
    if (s := schema.get("Offer: Min Price")) and (v := price_spec.get("minPrice")): 
        payload[s['slug']] = float(v)
    if (s := schema.get("Offer: Max Price")) and (v := price_spec.get("maxPrice")): 
        payload[s['slug']] = float(v)
        
    # This field was present in the original function but is not in your per-floor-plan JSON data.
    # It has been left out, but you can add it back if needed.
    # if (s := schema.get("Available Units")) and (v := place_data.get("numberOfAvailableAccommodationUnits", {}).get("value")): 
    #     payload[s['slug']] = int(v)

    # --- CHANGE (v1.4): Removed the Typology Gallery field ---
            
    return payload


# --- CHANGE (v1.4): Added webflow_dev_id to the function signature ---
def sync_schema_data_item(session: requests.Session, dev_name: str, webflow_dev_id: str, json_ld: dict, existing_schema_id: str | None) -> str | None:
    logging.info("Syncing 'Schema Data' item...")
    schema = get_webflow_field_details_map(WEBFLOW_SCHEMA_DATA_COLLECTION_ID, session)
    if not schema: raise Exception("Could not get Schema Data collection schema.")

    existing_schema_details = {}
    if existing_schema_id:
        try:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_SCHEMA_DATA_COLLECTION_ID}/items/{existing_schema_id}"
            res = session.get(url)
            if res.status_code == 200:
                existing_schema_details = res.json()
            else:
                logging.warning(f"Could not fetch existing schema item {existing_schema_id}. Will create a new one.")
                existing_schema_id = None
        except requests.RequestException:
            logging.warning(f"Network error fetching existing schema item {existing_schema_id}.")
            existing_schema_id = None

    floor_plans_ref_slug = schema.get("Floor Plans", {}).get('slug')
    if not floor_plans_ref_slug:
        raise Exception("Could not find 'Floor Plans' reference field in the 'Schema Data' collection.")

    existing_fp_ids = existing_schema_details.get("fieldData", {}).get(floor_plans_ref_slug, [])
    floor_plans_data = [place for place in json_ld.get("containsPlace", []) if place.get("floorPlan")]
    floor_plan_ids = sync_floor_plans(session, dev_name, floor_plans_data, existing_fp_ids)
    field_data = {"name": f"{json_ld.get('name')} - Schema", "_archived": False, "_draft": False}
    # --- CHANGE (v1.4): Add the Parent Development reference field ---
    if s := schema.get("Parent Development"): field_data[s['slug']] = webflow_dev_id
    if s := schema.get("Meta Description"): field_data[s['slug']] = json_ld.get("description")
    if s := schema.get("Property URL"): field_data[s['slug']] = json_ld.get("mainEntityOfPage", {}).get("@id")
    if s := schema.get("Address: Street"): field_data[s['slug']] = json_ld.get("address", {}).get("streetAddress")
    if s := schema.get("Address: City"): field_data[s['slug']] = json_ld.get("address", {}).get("addressLocality")
    if s := schema.get("Address: Region"): field_data[s['slug']] = json_ld.get("address", {}).get("addressRegion")
    if s := schema.get("Address: Postal Code"): field_data[s['slug']] = json_ld.get("address", {}).get("postalCode")
    if s := schema.get("Address: Country"): field_data[s['slug']] = json_ld.get("address", {}).get("addressCountry")
    if (s := schema.get("Geo: Latitude")) and (v := json_ld.get("geo", {}).get("latitude")): field_data[s['slug']] = str(v)
    if (s := schema.get("Geo: Longitude")) and (v := json_ld.get("geo", {}).get("longitude")): field_data[s['slug']] = str(v)
    if s := schema.get("Developer Name"): field_data[s['slug']] = json_ld.get("offeredBy", {}).get("name")
    if s := schema.get("Total Available Units"): field_data[s['slug']] = int(json_ld.get("numberOfAvailableAccommodationUnits", {}).get("value", 0))
    if s := schema.get("Offer: Availability"): field_data[s['slug']] = json_ld.get("offers", {}).get("availability")
    price_spec = json_ld.get("offers", {}).get("priceSpecification", {})
    if s := schema.get("Offer: Min Price"): field_data[s['slug']] = float(price_spec.get("minPrice", 0))
    if s := schema.get("Offer: Max Price"): field_data[s['slug']] = float(price_spec.get("maxPrice", 0))
    
    if s := schema.get("Amenities List"):
        amenities = [item.get("name") for item in json_ld.get("amenityFeature", [])]
        field_data[s['slug']] = ", ".join(amenities) if amenities else ""
        
    if (s := schema.get("Image Gallery")) and (urls := json_ld.get("image", [])):
        field_data[s['slug']] = [{"url": url} for url in urls]
            
    if floor_plan_ids:
        field_data[floor_plans_ref_slug] = floor_plan_ids

    try:
        if existing_schema_id:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_SCHEMA_DATA_COLLECTION_ID}/items/{existing_schema_id}"
            res = session.patch(url, json={"fieldData": field_data})
            res.raise_for_status()
            logging.info(f"  - Updated Schema Data item (ID: {existing_schema_id})")
            return existing_schema_id
        else:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_SCHEMA_DATA_COLLECTION_ID}/items"
            res = session.post(url, json={"fieldData": field_data})
            res.raise_for_status()
            new_id = res.json()["id"]
            logging.info(f"  - Created new Schema Data item (ID: {new_id})")
            return new_id
    except requests.HTTPError as e:
        logging.error(f"Failed to sync Schema Data item: {e.response.text}")
        return None

# --- Main Execution ---

def main(args):
    logging.info("--- Starting JSON-LD Synchronizer ---")
    
    if not all([QDRANT_URL, WEBFLOW_API_KEY, WEBFLOW_COLLECTION_ID, WEBFLOW_SCHEMA_DATA_COLLECTION_ID, WEBFLOW_FLOOR_PLANS_COLLECTION_ID]):
        logging.error("Missing one or more critical environment variables. Check .env file.")
        return

    session = requests.Session()
    session.headers.update({"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}", "content-type": "application/json"})
    
    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    q_filter = None
    if args.development:
        logging.info(f"Filtering for development: '{args.development}'.")
        q_filter = models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development))])
    
    points, _ = qc.scroll(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, scroll_filter=q_filter, limit=args.limit or 1000, with_payload=True)
    if not points: logging.info("No listings found in Qdrant to synchronize."); return

    devs_schema = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, session)
    if not devs_schema: return

    schema_data_ref_slug = devs_schema.get("Schema Data", {}).get('slug')
    if not schema_data_ref_slug:
        logging.error("FATAL: Could not find 'Schema Data' reference field in the Developments collection.")
        return

    success, failed = 0, 0
    for point in points:
        dev_name = point.payload.get("development_name", "Unknown")
        webflow_dev_id = point.payload.get("webflow_item_id")
        
        logging.info(f"\n--- Processing: {dev_name} (Main Webflow ID: {webflow_dev_id or 'N/A'}) ---")

        if not webflow_dev_id:
            logging.warning(f"Skipping '{dev_name}': Missing 'webflow_item_id'. Run the main sync script first.")
            failed += 1
            continue
            
        json_ld_str = point.payload.get("json_ld_data")
        if not json_ld_str:
            logging.warning(f"Skipping '{dev_name}': No 'json_ld_data' found in payload.")
            failed += 1
            continue

        try:
            json_ld = json.loads(json_ld_str)

            dev_item_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{webflow_dev_id}"
            dev_res = session.get(dev_item_url)
            dev_res.raise_for_status()
            dev_details = dev_res.json()
            existing_schema_id = dev_details.get("fieldData", {}).get(schema_data_ref_slug)

            # --- CHANGE (v1.4): Pass webflow_dev_id to sync_schema_data_item ---
            schema_item_id = sync_schema_data_item(session, dev_name, webflow_dev_id, json_ld, existing_schema_id)
            if not schema_item_id: raise Exception("Failed to sync Schema Data item.")

            if not existing_schema_id or existing_schema_id != schema_item_id:
                logging.info(f"Linking new/updated Schema Data item {schema_item_id} to Development {webflow_dev_id}...")
                res = session.patch(dev_item_url, json={"fieldData": {schema_data_ref_slug: schema_item_id}})
                res.raise_for_status()

            schema_item_res = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_SCHEMA_DATA_COLLECTION_ID}/items/{schema_item_id}")
            schema_item_details = schema_item_res.json()
            
            schema_data_collection_schema = get_webflow_field_details_map(WEBFLOW_SCHEMA_DATA_COLLECTION_ID, session)
            floor_plans_ref_slug = schema_data_collection_schema.get("Floor Plans", {}).get('slug')
            floor_plan_ids_to_publish = schema_item_details.get("fieldData", {}).get(floor_plans_ref_slug, [])

            logging.info("--- Starting publishing sequence ---")
            if floor_plan_ids_to_publish:
                publish_webflow_items(session, floor_plan_ids_to_publish, WEBFLOW_FLOOR_PLANS_COLLECTION_ID)
            
            publish_webflow_items(session, [schema_item_id], WEBFLOW_SCHEMA_DATA_COLLECTION_ID)
            
            logging.info(f"Successfully synced JSON-LD for '{dev_name}'.")
            success += 1

        except Exception as e:
            failed += 1
            logging.error(f"An unexpected error occurred while syncing '{dev_name}': {e}", exc_info=True)

    logging.info(f"\n--- JSON-LD Sync Complete --- Success: {success}, Failed: {failed}")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Sync JSON-LD data from Qdrant to linked Webflow collections.")
    parser.add_argument('--limit', type=int, help="Limit number of listings to process.")
    parser.add_argument('--development', type=str, help="Sync only a single development by name.")
    main(parser.parse_args())
