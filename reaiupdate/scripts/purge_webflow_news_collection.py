#!/usr/bin/env python3
"""
Delete ALL items from the Webflow Marketing/Pulse CMS collection.
WARNING: This permanently removes all /property-news/* pages.

Usage:
    cd /REAIupdate
    reai-venv/bin/python scripts/purge_webflow_news_collection.py --dry-run
    reai-venv/bin/python scripts/purge_webflow_news_collection.py    # actually delete
"""
import os, sys, logging, requests
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dotenv import load_dotenv
load_dotenv()

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
COLLECTION_ID = os.getenv("WEBFLOW_MARKETING_COLLECTION_ID")
BASE = "https://api.webflow.com/v2"
HEADERS = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}

def fetch_all_ids():
    ids = []
    offset = 0
    while True:
        r = requests.get(f"{BASE}/collections/{COLLECTION_ID}/items",
                        headers=HEADERS, params={"offset": offset, "limit": 100})
        r.raise_for_status()
        items = r.json().get("items", [])
        if not items: break
        ids.extend(i["id"] for i in items)
        logging.info(f"  Fetched {len(ids)} IDs so far...")
        if len(items) < 100: break
        offset += 100
    return ids

def delete_items(ids, dry_run=True):
    # Webflow API: can delete one at a time, so we loop
    deleted = 0
    for item_id in ids:
        if dry_run:
            deleted += 1
        else:
            try:
                r = requests.delete(f"{BASE}/collections/{COLLECTION_ID}/items/{item_id}", headers=HEADERS)
                if r.status_code in (200, 204):
                    deleted += 1
                else:
                    logging.warning(f"Failed to delete {item_id}: {r.status_code}")
            except Exception as e:
                logging.error(f"Error deleting {item_id}: {e}")
        if deleted % 50 == 0:
            logging.info(f"  {'[DRY RUN] Would delete' if dry_run else 'Deleted'} {deleted}/{len(ids)}...")
    return deleted

if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    if dry:
        logging.info("DRY RUN — no items will actually be deleted")

    logging.info(f"Fetching all items from collection {COLLECTION_ID}...")
    ids = fetch_all_ids()
    logging.info(f"Found {len(ids)} items to {'simulate deleting' if dry else 'DELETE'}.")

    if not ids:
        logging.info("Collection is already empty.")
        sys.exit(0)

    deleted = delete_items(ids, dry_run=dry)
    logging.info(f"Done. {'Would delete' if dry else 'Deleted'} {deleted} items.")
