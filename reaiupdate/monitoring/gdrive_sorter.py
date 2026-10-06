# -*- coding: utf-8 -*-
# Filename: sorter.py
# Description: Sorts index.txt and intelligently syncs the 'last_gdrive_update'
# date to Qdrant and Webflow, using the correct variable loading patterns.

from dotenv import load_dotenv
load_dotenv() # Load environment variables from .env file FIRST

import os
import re
import sys
import logging
import argparse
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from datetime import datetime, timezone
from pathlib import Path
from googleapiclient.errors import HttpError
from qdrant_client import models

# Use the established services module for Qdrant/Google, as in dev_processor.py
from core import services

# --- Configuration (Webflow part adapted EXACTLY from webflow_sync.py) ---
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
# The specific field label in your Webflow CMS for the last update date.
WEBFLOW_DATE_FIELD_LABEL = "last_gdrive_update"

# --- Webflow API Helper Functions ---

def create_session_with_retries(retries=3, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504)):
    """Creates a requests session with a robust retry mechanism."""
    session = requests.Session()
    retry = Retry(
        total=retries, read=retries, connect=retries,
        backoff_factor=backoff_factor, status_forcelist=status_forcelist,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session

def get_webflow_field_details_map(session: requests.Session, collection_id: str) -> dict | None:
    """Fetches the Webflow collection schema to map display names to API slugs."""
    url = f"https://api.webflow.com/v2/collections/{collection_id}"
    try:
        response = session.get(url)
        response.raise_for_status()
        return {f['displayName']: {'slug': f['slug'], 'type': f['type']} for f in response.json().get('fields', [])}
    except Exception as e:
        logging.error(f"FATAL: Could not fetch Webflow schema for collection {collection_id}: {e}")
        return None

# --- Core Logic ---

def get_latest_modification_date(gdrive_service, folder_id: str, dev_name: str) -> datetime | None:
    """Recursively finds the most recent FILE modification date, ignoring future timestamps."""
    latest_date = None
    page_token = None
    now = datetime.now(timezone.utc)
    try:
        while True:
            response = gdrive_service.files().list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(id, name, modifiedTime, mimeType)",
                pageSize=1000, pageToken=page_token
            ).execute()
            for item in response.get('files', []):
                if item.get('mimeType') == 'application/vnd.google-apps.folder':
                    subfolder_date = get_latest_modification_date(gdrive_service, item['id'], dev_name)
                    if subfolder_date and (latest_date is None or subfolder_date > latest_date):
                        latest_date = subfolder_date
                else:
                    mod_time_str = item.get('modifiedTime')
                    if mod_time_str:
                        mod_time = datetime.fromisoformat(mod_time_str.replace('Z', '+00:00'))
                        if mod_time > now: continue
                        if latest_date is None or mod_time > latest_date:
                            latest_date = mod_time
            page_token = response.get('nextPageToken')
            if not page_token: break
        return latest_date
    except HttpError as e:
        logging.error(f"[{dev_name}] GDrive API error: {e.reason}. Archiving.")
        return None
    except Exception as e:
        logging.error(f"[{dev_name}] Unexpected error during GDrive scan: {e}", exc_info=True)
        return None

def sync_date_to_webflow(session: requests.Session, collection_id: str, webflow_item_id: str, field_slug: str, new_date: datetime):
    """Sends a PATCH request to update the date field for a specific item in Webflow."""
    if not webflow_item_id or not field_slug:
        logging.error("Missing Webflow Item ID or Field Slug. Cannot sync.")
        return

    webflow_datetime_format = new_date.isoformat()
    url = f"https://api.webflow.com/v2/collections/{collection_id}/items/{webflow_item_id}"
    payload = {"fieldData": {field_slug: webflow_datetime_format}}
    try:
        logging.info(f"Syncing date to Webflow item '{webflow_item_id}'...")
        response = session.patch(url, json=payload)
        response.raise_for_status()
        logging.info("  - SUCCESS: Webflow item updated.")
        
        publish_url = f"https://api.webflow.com/v2/collections/{collection_id}/items/publish"
        publish_payload = {"itemIds": [webflow_item_id]}
        pub_response = session.post(publish_url, json=publish_payload)
        pub_response.raise_for_status()
        logging.info("  - SUCCESS: Webflow item published.")
    except requests.exceptions.HTTPError as e:
        logging.error(f"  - FAILED to sync/publish to Webflow. Reason: {e.response.text if e.response else e}")

def run_sorting_and_sync_process(qc, gdrive_service):
    """Main process flow with integrated Qdrant/Webflow sync logic."""
    session = create_session_with_retries()
    # CORRECTED: Use the WEBFLOW_API_KEY variable loaded directly from the environment.
    session.headers.update({"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}", "content-type": "application/json"})
    
    logging.info("Fetching Webflow collection schema...")
    # CORRECTED: Use the WEBFLOW_COLLECTION_ID variable loaded directly from the environment.
    webflow_field_map = get_webflow_field_details_map(session, WEBFLOW_COLLECTION_ID)
    if not webflow_field_map:
        sys.exit(1)

    date_field_info = webflow_field_map.get(WEBFLOW_DATE_FIELD_LABEL)
    if not date_field_info:
        logging.critical(f"The field '{WEBFLOW_DATE_FIELD_LABEL}' was not found in your Webflow Collection. Exiting.")
        sys.exit(1)
    date_field_slug = date_field_info['slug']
    
    if not Path(services.INDEX_FILE).exists():
        logging.critical(f"Index file not found at '{services.INDEX_FILE}'. Cannot proceed.")
        return

    with open(services.INDEX_FILE, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]

    active_developments, archived_developments = [], []
    ARCHIVE_FILE = "archive.txt"

    for i, line in enumerate(lines):
        if '|' not in line:
            archived_developments.append(line); continue

        name_part, url_part = line.split('|', 1)
        dev_name = name_part.strip()
        match = re.search(r"/folders/([^/?]+)", url_part.strip())
        if not dev_name or not match:
            archived_developments.append(line); continue

        folder_id = match.group(1)
        logging.info(f"--- [{i+1}/{len(lines)}] Processing: {dev_name} ---")

        new_date_from_gdrive = get_latest_modification_date(gdrive_service, folder_id, dev_name)
        if new_date_from_gdrive:
            active_developments.append({"line": line, "name": dev_name, "last_update": new_date_from_gdrive})
            try:
                # Note: We must use the variable defined in services.py for the collection name
                qdrant_points, _ = qc.scroll(
                    collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
                    scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))]),
                    limit=1
                )
                if not qdrant_points:
                    logging.warning(f"  - No Qdrant record found. Skipping sync.")
                    continue
                point = qdrant_points[0]
                qdrant_payload = point.payload
                existing_date_str = qdrant_payload.get('last_gdrive_update')
                
                update_needed = True
                if existing_date_str:
                    existing_date = datetime.fromisoformat(existing_date_str)
                    if new_date_from_gdrive <= existing_date:
                        logging.info(f"  - GDrive date ({new_date_from_gdrive.date()}) is not newer than Qdrant ({existing_date.date()}). No update needed.")
                        update_needed = False

                if update_needed:
                    logging.info(f"  - New date found: {new_date_from_gdrive.isoformat()}. Update required.")
                    new_payload = {"last_gdrive_update": new_date_from_gdrive.isoformat()}
                    qc.set_payload(collection_name=services.DEVELOPMENTS_COLLECTION, payload=new_payload, points=[point.id], wait=True)
                    qc.set_payload(collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION, payload=new_payload, points=[point.id], wait=True)
                    logging.info("  - Qdrant records updated.")

                    webflow_item_id = qdrant_payload.get('webflow_item_id')
                    if webflow_item_id:
                        # CORRECTED: Pass the WEBFLOW_COLLECTION_ID variable to the sync function.
                        sync_date_to_webflow(session, WEBFLOW_COLLECTION_ID, webflow_item_id, date_field_slug, new_date_from_gdrive)
                    else:
                        logging.warning("  - No 'webflow_item_id' in Qdrant payload. Cannot sync to Webflow.")
            except Exception as e:
                logging.error(f"  - An error occurred during the sync process: {e}")
        else:
            logging.warning(f"[{dev_name}] Archiving, no valid files or folder inaccessible.")
            archived_developments.append(line)

    active_developments.sort(key=lambda x: x['last_update'], reverse=True)
    with open(services.INDEX_FILE, "w", encoding="utf-8") as f:
        for dev in active_developments: f.write(dev['line'] + '\n')
    logging.info(f"Successfully rewrote '{services.INDEX_FILE}' with {len(active_developments)} sorted entries.")

    if archived_developments:
        with open(ARCHIVE_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n--- Archived by sorter.py on {datetime.now(timezone.utc).isoformat()} ---\n")
            for line in archived_developments: f.write(line + '\n')
        logging.info(f"Appended {len(archived_developments)} entries to '{ARCHIVE_FILE}'.")
    logging.info("--- Sorting and Sync Process Complete ---")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Sorts index.txt and syncs new GDrive dates to Qdrant and Webflow.")
    parser.add_argument('--log-level', type=str, default='INFO', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
    args = parser.parse_args()

    log_level = getattr(logging, args.log_level.upper())
    logging.basicConfig(level=log_level, format='%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')

    # This check now correctly verifies the environment variables needed for this script.
    missing_vars = [v for v in ["QDRANT_URL", "QDRANT_API_KEY", "WEBFLOW_API_KEY", "WEBFLOW_COLLECTION_ID"] if not os.getenv(v)]
    if not os.path.exists(services.SERVICE_ACCOUNT_FILE):
         missing_vars.append(f'service account file ({services.SERVICE_ACCOUNT_FILE})')

    if missing_vars:
        logging.critical(f"Missing critical configuration: {', '.join(missing_vars)}")
        sys.exit(1)

    gdrive_service = services.authenticate_gdrive()
    if not gdrive_service:
        logging.critical("Failed to authenticate Google Drive. Exiting.")
        sys.exit(1)

    try:
        qc = services.QdrantClient(url=services.QDRANT_URL, api_key=services.QDRANT_API_KEY, timeout=60)
        qc.get_collection(collection_name=services.DEVELOPMENTS_COLLECTION)
        logging.info("Successfully connected to Qdrant.")
    except Exception as e:
        logging.critical(f"Failed to connect to Qdrant. Error: {e}", exc_info=True)
        sys.exit(1)

    run_sorting_and_sync_process(qc, gdrive_service)
