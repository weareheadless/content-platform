# related_properties_updater.py - v1
import os
import logging
import argparse
import requests
import json
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- Qdrant / Webflow Configurations ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")

# --- Specific Collection Name for SEO and Vector Data ---
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"
WEBFLOW_ID_PAYLOAD_KEY = "webflow_item_id"
QDRANT_VECTOR_COLLECTION = os.getenv("QDRANT_VECTOR_COLLECTION") # IMPORTANT: Add to your .env

# --- Webflow API ---
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
RELATED_PROPERTIES_FIELD_LABEL = "Related Properties" # The display name in Webflow

# --- Helper Functions ---

def get_webflow_field_slug(collection_id: str, api_key: str, field_label: str) -> str | None:
    """Fetches the Webflow schema to find the slug for a given field label."""
    logging.info(f"Fetching Webflow schema to find slug for '{field_label}'...")
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    headers = {"accept": "application/json", "authorization": f"Bearer {api_key}"}
    try:
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        fields = response.json().get('fields', [])
        for field in fields:
            if field['displayName'] == field_label:
                logging.info(f"Found slug '{field['slug']}' for field '{field_label}'.")
                return field['slug']
        logging.error(f"FATAL: Could not find a field with the label '{field_label}' in the Webflow collection.")
        return None
    except Exception as e:
        logging.error(f"FATAL: Could not fetch Webflow schema: {e}")
        return None

def find_similar_property_ids(qc: QdrantClient, current_dev_name: str, vector_collection: str, seo_collection: str, limit: int = 5) -> list[str]:
    """Finds similar properties using a vector DB and returns their Webflow Item IDs from the SEO DB."""
    logging.info(f"Finding similar properties for '{current_dev_name}'...")
    candidate_limit = limit * 5

    try:
        source_points, _ = qc.scroll(
            collection_name=vector_collection,
            scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=current_dev_name))]),
            limit=1, with_vectors=True
        )
        if not source_points or not source_points[0].vector:
            logging.warning(f"Could not find a vector for '{current_dev_name}' in '{vector_collection}'.")
            return []
        source_vector = source_points[0].vector
    except Exception as e:
        logging.error(f"Error fetching source vector for '{current_dev_name}': {e}")
        return []

    try:
        similar_points = qc.search(
            collection_name=vector_collection, query_vector=source_vector,
            query_filter=models.Filter(must_not=[models.FieldCondition(key="development_name", match=models.MatchValue(value=current_dev_name))]),
            limit=candidate_limit, with_payload=["development_name"]
        )
        similar_dev_names = [point.payload['development_name'] for point in similar_points]
        if not similar_dev_names: return []
    except Exception as e:
        logging.error(f"Error during similarity search for '{current_dev_name}': {e}")
        return []

    try:
        webflow_id_points, _ = qc.scroll(
            collection_name=seo_collection,
            scroll_filter=models.Filter(must=[
                models.FieldCondition(key="development_name", match=models.MatchAny(any=similar_dev_names)),
                models.FieldCondition(key=WEBFLOW_ID_PAYLOAD_KEY, range=models.Range(gte=1))
            ]),
            limit=len(similar_dev_names),
            with_payload=[WEBFLOW_ID_PAYLOAD_KEY, "development_name"]
        )
        id_map = {point.payload["development_name"]: point.payload[WEBFLOW_ID_PAYLOAD_KEY] for point in webflow_id_points}
        ordered_webflow_ids = [id_map[name] for name in similar_dev_names if name in id_map]
        logging.info(f"Resolved {len(ordered_webflow_ids)} available Webflow IDs from {len(similar_dev_names)} candidates.")
        return ordered_webflow_ids[:limit]
    except Exception as e:
        logging.error(f"Error resolving Webflow IDs for similar properties: {e}")
        return []

def main(args):
    logging.info("--- Starting Related Properties Updater ---")
    if not all([QDRANT_URL, WEBFLOW_API_KEY, WEBFLOW_COLLECTION_ID, QDRANT_VECTOR_COLLECTION]):
        logging.error("Missing critical environment variables (QDRANT_URL, WEBFLOW_API_KEY, WEBFLOW_COLLECTION_ID, QDRANT_VECTOR_COLLECTION). Exiting."); return

    related_properties_slug = get_webflow_field_slug(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY, RELATED_PROPERTIES_FIELD_LABEL)
    if not related_properties_slug: return

    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60)
    webflow_session = requests.Session()
    webflow_session.headers.update({"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}", "content-type": "application/json"})
    
    # Filter for items in Qdrant that have successfully been synced and have a Webflow ID
    qdrant_filter = models.Filter(must=[
        # A trick to check for a non-empty string field
        models.FieldCondition(key=WEBFLOW_ID_PAYLOAD_KEY, range=models.Range(gte=1))
    ])
    if args.development:
        qdrant_filter.must.append(models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development)))

    try:
        points_to_update, _ = qc.scroll(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, scroll_filter=qdrant_filter, limit=args.limit or 5000, with_payload=True)
    except Exception as e:
        logging.error(f"Could not fetch data from Qdrant: {e}"); return

    if not points_to_update: logging.info("No listings found with Webflow IDs to update."); return

    logging.info(f"Found {len(points_to_update)} listings in Webflow to process for relationship updates.")
    success_count, no_change_count, failure_count = 0, 0, 0

    for point in points_to_update:
        dev_name = point.payload.get("development_name")
        webflow_id = point.payload.get(WEBFLOW_ID_PAYLOAD_KEY)
        
        logging.info(f"\n--- Processing: {dev_name} (Webflow ID: {webflow_id}) ---")

        try:
            # Find the Webflow IDs of the most similar properties that are available in Webflow
            related_ids = find_similar_property_ids(qc, dev_name, QDRANT_VECTOR_COLLECTION, SEO_OPTIMIZED_LISTINGS_COLLECTION, limit=6)
            
            # OPTIMIZATION: Check if the relationships have changed before making an API call
            current_related_ids = set(point.payload.get(related_properties_slug, []))
            if set(related_ids) == current_related_ids:
                logging.info(f"No change in related properties for '{dev_name}'. Skipping.")
                no_change_count += 1
                continue

            # Prepare the PATCH request to update only the related properties field
            item_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{webflow_id}"
            payload = {"fieldData": {related_properties_slug: related_ids}}

            logging.info(f"Updating '{dev_name}' with {len(related_ids)} related properties: {related_ids}")
            response = webflow_session.patch(item_url, json=payload, params={"live": True})
            response.raise_for_status()

            # Update Qdrant with the new state to prevent redundant updates next time
            qc.set_payload(
                collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                payload={related_properties_slug: related_ids},
                points=[point.id]
            )

            logging.info(f"Successfully updated related properties for '{dev_name}'.")
            success_count += 1

        except requests.exceptions.HTTPError as e:
            error_msg = f"({e.response.status_code}) {e.response.text}" if e.response else str(e)
            logging.error(f"Webflow API Error for '{dev_name}': {error_msg}")
            failure_count += 1
        except Exception as e:
            logging.error(f"An unexpected error occurred for '{dev_name}': {e}", exc_info=True)
            failure_count += 1
            
    logging.info(f"--- Relationship Update Complete --- Success: {success_count}, No Change: {no_change_count}, Failed: {failure_count}")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Update 'Related Properties' in Webflow using a vector similarity search.")
    parser.add_argument('--limit', type=int, default=None, help="Limit the number of listings to process.")
    parser.add-argument('--development', type=str, default=None, help="Process only a single development by name for testing.")
    main(parser.parse_args())
