# populate_webflow_references.py - v1 (Populates Webflow Reference Collections)
import os
import logging
import argparse
import requests
import time
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
import json

load_dotenv()

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- Environment Variables ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

# --- Webflow Collection IDs for Referenced Data (from your .env) ---
WEBFLOW_CITIES_COLLECTION_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")
WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID = os.getenv("WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID")

# --- Qdrant Source Collection ---
QDRANT_SOURCE_COLLECTION = "rivieramaya-reai" # As specified by you

# --- Helper Functions ---

# Global cache for Webflow Item IDs to prevent redundant API calls
item_id_cache = {}

def get_webflow_item_id_by_field(collection_id: str, field_slug: str, value: str, session: requests.Session) -> str | None:
    """
    Finds a single Webflow Item ID by matching a field's value.
    Caches results to avoid redundant API calls.
    """
    cache_key = f"{collection_id}:{value.lower()}"
    if cache_key in item_id_cache:
        return item_id_cache[cache_key]

    logging.debug(f"Cache miss for '{value}'. Querying Webflow for its Item ID in collection {collection_id}...")
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"
    offset = 0
    while True:
        try:
            response = session.get(url, params={'offset': offset})
            response.raise_for_status()
            data = response.json()
            items = data.get('items', [])

            for item in items:
                # Check if the field exists and if its value matches (case-insensitive)
                if item.get('fieldData', {}).get(field_slug, '').lower() == value.lower():
                    item_id = item['id']
                    logging.debug(f"Found Item ID '{item_id}' for '{value}'. Caching result.")
                    item_id_cache[cache_key] = item_id
                    return item_id
            
            # Check for pagination
            if 'pagination' in data and data['pagination']['total'] > offset + len(items):
                offset += len(items)
            else:
                break # Exit loop if no more pages or no pagination info
        except Exception as e:
            logging.error(f"Error fetching item ID for '{value}' from collection {collection_id}: {e}"); return None
    logging.debug(f"Could not find Webflow Item ID for '{value}' in collection {collection_id}."); return None


def create_webflow_item(collection_id: str, item_name: str, session: requests.Session) -> str | None:
    """
    Creates a new item in a specified Webflow collection.
    
    Args:
        collection_id: The ID of the Webflow collection where the item will be created.
        item_name: The 'Name' for the new item.
        session: The requests.Session object for making API calls.
        
    Returns:
        The ID of the newly created item, or None on failure.
    """
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"
    payload = {
        "fieldData": {
            "name": item_name,
            "_archived": False,
            "_draft": False
        }
    }
    
    try:
        logging.info(f"Attempting to create item '{item_name}' in collection {collection_id}...")
        response = session.post(url, json=payload)
        response.raise_for_status()
        new_item_id = response.json().get("id")
        logging.info(f"Successfully created item '{item_name}' (ID: {new_item_id}) in collection {collection_id}.")
        return new_item_id
    except requests.exceptions.HTTPError as e:
        logging.error(f"Failed to create item '{item_name}' in collection {collection_id}: {e}")
        if e.response:
            try:
                error_details = e.response.json()
                logging.error(f"Webflow API Response: {json.dumps(error_details, indent=2)}")
            except json.JSONDecodeError:
                logging.error(f"Webflow API Raw Response: {e.response.text}")
        return None
    except Exception as e:
        logging.error(f"An unexpected error occurred while creating item '{item_name}': {e}", exc_info=True)
        return None


def main(args):
    logging.info(f"--- Starting Webflow Reference Collection Populator (v1) ---")
    
    # --- Check for critical environment variables ---
    if not all([QDRANT_URL, QDRANT_API_KEY, WEBFLOW_API_KEY, 
                WEBFLOW_CITIES_COLLECTION_ID, WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID]):
        logging.error("Missing critical environment variables. Ensure QDRANT_URL, QDRANT_API_KEY, WEBFLOW_API_KEY, WEBFLOW_CITIES_COLLECTION_ID, and WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID are set. Exiting."); return

    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60)
    webflow_session = requests.Session()
    webflow_session.headers.update({"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}", "content-type": "application/json"})

    unique_cities = set()
    unique_property_types = set()

    logging.info(f"Fetching unique 'city' and 'property_type' values from Qdrant collection '{QDRANT_SOURCE_COLLECTION}'...")
    try:
        # Scroll through all points to collect unique values
        offset = None
        while True:
            scroll_result, next_page_offset = qc.scroll(
                collection_name=QDRANT_SOURCE_COLLECTION,
                limit=100, # Fetch in batches
                offset=offset,
                with_payload=True,
                with_vectors=False
            )

            if not scroll_result:
                break # No more points

            for point in scroll_result:
                city = point.payload.get("city")
                property_type = point.payload.get("property_type")
                
                if city and isinstance(city, str) and city.strip():
                    unique_cities.add(city.strip())
                
                if property_type and isinstance(property_type, str) and property_type.strip():
                    unique_property_types.add(property_type.strip())
            
            if next_page_offset is None:
                break # No more pages
            offset = next_page_offset

        logging.info(f"Found {len(unique_cities)} unique cities and {len(unique_property_types)} unique property types in Qdrant.")

    except Exception as e:
        logging.error(f"Could not fetch data from Qdrant collection '{QDRANT_SOURCE_COLLECTION}': {e}"); return

    # --- Process Cities ---
    logging.info("\n--- Processing Unique Cities ---")
    city_creation_count = 0
    for city_name in sorted(list(unique_cities)): # Sort for consistent logging
        existing_id = get_webflow_item_id_by_field(WEBFLOW_CITIES_COLLECTION_ID, "name", city_name, webflow_session)
        if not existing_id:
            logging.info(f"City '{city_name}' does not exist in Webflow. Attempting to create it...")
            if create_webflow_item(WEBFLOW_CITIES_COLLECTION_ID, city_name, webflow_session):
                city_creation_count += 1
                # Add to cache immediately after creation
                item_id_cache[f"{WEBFLOW_CITIES_COLLECTION_ID}:{city_name.lower()}"] = get_webflow_item_id_by_field(WEBFLOW_CITIES_COLLECTION_ID, "name", city_name, webflow_session)
            time.sleep(0.5) # Small delay
        else:
            logging.info(f"City '{city_name}' already exists in Webflow (ID: {existing_id}). Skipping creation.")
            # Ensure it's in cache if it was found
            item_id_cache[f"{WEBFLOW_CITIES_COLLECTION_ID}:{city_name.lower()}"] = existing_id

    logging.info(f"Finished processing cities. Created {city_creation_count} new city items.")

    # --- Process Property Types ---
    logging.info("\n--- Processing Unique Property Structure Types ---")
    property_type_creation_count = 0
    for prop_type_name in sorted(list(unique_property_types)): # Sort for consistent logging
        existing_id = get_webflow_item_id_by_field(WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID, "name", prop_type_name, webflow_session)
        if not existing_id:
            logging.info(f"Property Structure Type '{prop_type_name}' does not exist in Webflow. Attempting to create it...")
            if create_webflow_item(WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID, prop_type_name, webflow_session):
                property_type_creation_count += 1
                # Add to cache immediately after creation
                item_id_cache[f"{WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID}:{prop_type_name.lower()}"] = get_webflow_item_id_by_field(WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID, "name", prop_type_name, webflow_session)
            time.sleep(0.5) # Small delay
        else:
            logging.info(f"Property Structure Type '{prop_type_name}' already exists in Webflow (ID: {existing_id}). Skipping creation.")
            # Ensure it's in cache if it was found
            item_id_cache[f"{WEBFLOW_PROPERTY_STRUCTURE_TYPES_COLLECTION_ID}:{prop_type_name.lower()}"] = existing_id
            
    logging.info(f"Finished processing property structure types. Created {property_type_creation_count} new property structure type items.")

    logging.info(f"\n--- Webflow Reference Population Complete ---")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Populate Webflow reference collections based on Qdrant data.")
    # No specific arguments needed for this initial version, but leaving parser for consistency
    main(parser.parse_args())
