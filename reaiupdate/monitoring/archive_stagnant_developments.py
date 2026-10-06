# -*- coding: utf-8 -*-
# Filename: archive_stagnant_developments.py
# Description: Reads 'stagnant_developments.txt', archives the items in Webflow
# (sets to Draft/Archived), and deletes them from Qdrant.

from dotenv import load_dotenv
load_dotenv()

import os
import sys
import logging
import argparse
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from qdrant_client import models

# Import shared services
from core import services

# --- Configuration ---
INPUT_FILE = "stagnant_developments.txt"
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")

# --- Helper Functions ---

def create_session():
    """Creates a requests session for Webflow."""
    session = requests.Session()
    retries = Retry(total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
    session.mount('https://', HTTPAdapter(max_retries=retries))
    session.headers.update({
        "accept": "application/json",
        "authorization": f"Bearer {WEBFLOW_API_KEY}",
        "content-type": "application/json"
    })
    return session

def archive_in_webflow(session, collection_id, item_id, dry_run=False):
    """
    Sets a Webflow item to 'Archived' and 'Draft' status. 
    This effectively unpublishes it and hides it in the CMS.
    """
    if dry_run:
        logging.info(f"  [DRY-RUN] Would archive Webflow Item ID: {item_id}")
        return True

    url = f"https://api.webflow.com/v2/collections/{collection_id}/items/{item_id}"
    
    # Setting isArchived and isDraft to true removes it from the live site
    payload = {
        "isArchived": True,
        "isDraft": True
    }
    
    try:
        response = session.patch(url, json=payload)
        response.raise_for_status()
        logging.info(f"  - SUCCESS: Webflow item {item_id} set to Archived/Draft.")
        return True
    except requests.exceptions.HTTPError as e:
        logging.error(f"  - FAILED to archive Webflow item {item_id}: {e.response.text if e.response else e}")
        return False

def delete_from_qdrant(qc, point_id, name, dry_run=False):
    """Deletes the point from both Qdrant collections."""
    if dry_run:
        logging.info(f"  [DRY-RUN] Would delete Qdrant Point ID: {point_id} ({name})")
        return True

    try:
        # Delete from Developments Collection
        qc.delete(
            collection_name=services.DEVELOPMENTS_COLLECTION,
            points_selector=models.PointIdsList(points=[point_id]),
            wait=True
        )
        # Delete from SEO Listings Collection
        qc.delete(
            collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
            points_selector=models.PointIdsList(points=[point_id]),
            wait=True
        )
        logging.info(f"  - SUCCESS: Deleted '{name}' from Qdrant.")
        return True
    except Exception as e:
        logging.error(f"  - FAILED to delete from Qdrant: {e}")
        return False

def run_archive_process(dry_run=False):
    if not os.path.exists(INPUT_FILE):
        logging.critical(f"Input file '{INPUT_FILE}' not found. Run find_stagnant_folders.py first.")
        sys.exit(1)

    # Validate Environment
    if not WEBFLOW_API_KEY or not WEBFLOW_COLLECTION_ID:
        logging.critical("Missing Webflow configuration (API Key or Collection ID).")
        sys.exit(1)

    # Initialize Services
    try:
        qc = services.QdrantClient(url=services.QDRANT_URL, api_key=services.QDRANT_API_KEY)
        wf_session = create_session()
        logging.info("Connected to Qdrant and prepared Webflow session.")
    except Exception as e:
        logging.critical(f"Connection failed: {e}")
        sys.exit(1)

    # Read Input File
    with open(INPUT_FILE, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]

    logging.info(f"Processing {len(lines)} lines from {INPUT_FILE}...")
    if dry_run:
        logging.info("--- DRY RUN MODE ENABLED: NO DATA WILL BE CHANGED ---")

    for line in lines:
        if line.startswith("---") or "|" not in line:
            continue

        # Extract Development Name (Format: Name | URL | [OLD...])
        parts = line.split('|')
        dev_name = parts[0].strip()

        logging.info(f"Processing: {dev_name}")

        # 1. Find in Qdrant
        try:
            # Search in the SEO collection as it usually maps the Names clearly
            points, _ = qc.scroll(
                collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
                scroll_filter=models.Filter(
                    must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))]
                ),
                limit=1
            )
        except Exception as e:
            logging.error(f"  - Error querying Qdrant: {e}")
            continue

        if not points:
            logging.warning(f"  - Not found in Qdrant. Skipping.")
            continue

        point = points[0]
        qdrant_id = point.id
        webflow_item_id = point.payload.get('webflow_item_id')

        # 2. Archive in Webflow
        wf_success = False
        if webflow_item_id:
            wf_success = archive_in_webflow(wf_session, WEBFLOW_COLLECTION_ID, webflow_item_id, dry_run)
        else:
            logging.warning("  - No 'webflow_item_id' found in Qdrant record. Skipping Webflow step.")
            # We assume if it's not in Webflow, we might still want to clean Qdrant, 
            # but let's be safe and set success to True to proceed to Qdrant deletion 
            # only if you consider that safe. Here we proceed.
            wf_success = True 

        # 3. Delete from Qdrant (Only if Webflow step didn't fail hard)
        if wf_success:
            delete_from_qdrant(qc, qdrant_id, dev_name, dry_run)

    logging.info("--- Archive Process Complete ---")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Archive stagnant developments in Webflow and remove from Qdrant.")
    parser.add_argument('--dry-run', action='store_true', help="Simulate the process without making changes.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    
    run_archive_process(dry_run=args.dry_run)
