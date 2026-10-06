# -*- coding: utf-8 -*-
"""
Price & Availability Monitor for Real Estate
--------------------------------------------
FINAL VERSION - BATCHED UPDATES + FUZZY DATE MATCHING
"""

import os
import sys
import re
import json
import time
import uuid
import logging
import argparse
import difflib
import requests
import subprocess
from urllib.parse import urlparse, unquote
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

from qdrant_client import QdrantClient, models
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from core import services

# --- IMPORT EMAILER DIRECTLY ---
try:
    from lib.send_email import send_email
except ImportError:
    logging.warning("⚠️ send_email.py not found. Emails will be skipped.")
    def send_email(subject, message):
        logging.error("Email module missing. Cannot send: " + subject)

# --- Configuration ---
load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Environment Variables
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_DEV_COLLECTION = os.getenv("QDRANT_DEV_COLLECTION", "rivieramaya-reai")
QDRANT_SEO_COLLECTION = os.getenv("QDRANT_SEO_COLLECTION", "seo_optimized_listings")
FILE_STATE_COLLECTION = "file_processing_state"
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
# --- NAMESPACE ISOLATION ---
PRICING_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.pricing_monitor')

# SETTINGS
MAX_FRESHNESS_DAYS = 30 # Only trigger on cold start if file is newer than this

TARGET_FIELDS = ["price_list_url", "availability_map_url", "brochure_pricelist_url"]
RELEVANT_MIME_TYPES = [
    'application/pdf', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 
    'application/vnd.google-apps.spreadsheet', 'image/jpeg', 'image/png', 'image/webp',
    'application/msword', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
]

# --- Google API & Auth (delegates to core.services) ---

# --- Webflow Integration ---
def normalize_text(text: str) -> str:
    if not text: return ""
    return re.sub(r'[^a-z0-9]', '', text.lower())

def build_webflow_lookup_map(collection_id):
    if not collection_id or not WEBFLOW_API_KEY: 
        logging.warning("⚠️ Webflow credentials missing. Skipping Webflow validation.")
        return None
    url = f"https://api.webflow.com/v2/collections/{collection_id}/items"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    lookup_map = {}
    offset = 0
    logging.info(f"Fetching published items from Webflow...")
    while True:
        try:
            r = requests.get(url, headers=headers, params={"offset": offset, "limit": 100})
            r.raise_for_status()
            data = r.json()
            items = data.get('items', [])
            if not items: break
            for item in items:
                if not item.get('isArchived') and not item.get('isDraft'):
                    name = item.get('fieldData', {}).get('name', item.get('name'))
                    if name: lookup_map[normalize_text(name)] = item.get('id')
            if len(items) < 100: break
            offset += 100
        except Exception as e:
            logging.error(f"Error fetching Webflow items: {e}"); break
    return lookup_map

# --- Qdrant Helpers ---
def get_all_qdrant_metadata(qc: QdrantClient):
    logging.info(f"Fetching metadata from {QDRANT_DEV_COLLECTION}...")
    dev_map = []
    try:
        results, _ = qc.scroll(collection_name=QDRANT_DEV_COLLECTION, limit=10000, with_payload=True)
        for point in results:
            p = point.payload
            drive_id = None
            if p.get('drive_url'):
                m = re.search(r"/folders/([^/?]+)", p.get('drive_url'))
                if m: drive_id = m.group(1)
            
            dev_map.append({
                "id": point.id, 
                "name": p.get('development_name', 'Unknown Dev'), 
                "drive_id": drive_id, 
                "payload": p
            })
    except Exception as e:
        logging.error(f"Failed to fetch Qdrant metadata: {e}")
    return dev_map

def generate_pricing_state_id(gdrive_file_id: str):
    return str(uuid.uuid5(PRICING_NAMESPACE_UUID, gdrive_file_id))



def get_stored_state(qc: QdrantClient, gdrive_file_id: str):
    """
    Retrieves the stored processing state for a given Google Drive file ID.
    Includes robust error logging AND prints the exact ID being queried.
    """
    q_id = generate_pricing_state_id(gdrive_file_id)
    # --- ADD THIS LINE ---
    logging.info(f"   [STATE CHECK] Querying for Qdrant point ID: {q_id}")
    try:
        res = qc.retrieve(
            collection_name=FILE_STATE_COLLECTION,
            ids=[q_id],
            with_payload=True
        )
        if res:
            return res[0].payload
    except Exception as e:
        logging.error(f"❌ FAILED TO RETRIEVE STATE for GDrive ID '{gdrive_file_id}' (Qdrant ID: {q_id}). Error: {e}")

    return None



def update_stored_state(qc: QdrantClient, file_meta: dict):
    """
    Upserts the processing state for a file.
    Includes logging of the exact ID being saved.
    """
    q_id = generate_pricing_state_id(file_meta['id'])
    # --- ADD THIS LINE ---
    logging.info(f"   [STATE SAVE] Upserting Qdrant point ID: {q_id}")
    payload = {
        "file_id": file_meta['id'],
        "file_name": file_meta.get('name'), 
        "md5_hash": file_meta.get('md5Checksum'),
        "modified_time": file_meta.get('modifiedTime'),
        "last_checked": datetime.now().isoformat()
    }
    qc.upsert(collection_name=FILE_STATE_COLLECTION, points=[models.PointStruct(id=q_id, payload=payload, vector={"default": [0.0]*1024})])



# --- Robust Filename Matching ---
def clean_filename_strict(text):
    """
    Aggressively cleans filenames to find the 'core identity'.
    Removes: Dates, Numbers, Extensions, 'USD', 'MXN', 'V1', 'FINAL'
    """
    if not text: return ""
    
    # 1. Lowercase and strip extension
    text = text.lower().rsplit('.', 1)[0]
    
    # 2. Remove common noise words (currency, versioning)
    noise_words = ['usd', 'mxn', 'copy', 'final', 'v1', 'v2', 'version']
    for word in noise_words:
        text = text.replace(word, '')
        
    # 3. Remove ALL digits (dates, prices, years)
    text = re.sub(r'\d+', '', text)
    
    # 4. Remove all non-letters (dashes, spaces, underscores)
    # This leaves only the core alphabetic name, e.g., "listapreciosbeutiful"
    text = re.sub(r'[^a-z]', '', text)
    
    return text

def get_seo_filename(qc: QdrantClient, dev_name: str, field_key: str):
    try:
        seo_filter = models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))])
        res, _ = qc.scroll(collection_name=QDRANT_SEO_COLLECTION, scroll_filter=seo_filter, limit=1, with_payload=True)
        
        if res and res[0].payload.get(field_key):
            url = res[0].payload.get(field_key)
            path = urlparse(url).path
            return unquote(os.path.basename(path))
    except Exception as e:
        logging.warning(f"Failed to lookup SEO filename for {dev_name}: {e}")
    return None

def is_filename_match(drive_name, seo_name):
    """Fuzzy compare using the strict cleaner."""
    if not drive_name or not seo_name: return False
    
    clean_drive = clean_filename_strict(drive_name)
    clean_seo = clean_filename_strict(seo_name)
    
    if not clean_drive or not clean_seo: return False

    if clean_drive == clean_seo: return True
    
    ratio = difflib.SequenceMatcher(None, clean_drive, clean_seo).ratio()
    return ratio > 0.85 # Slightly lower threshold since we stripped so much

# --- Logic Helpers ---
def extract_id_from_url(url: str):
    if not url: return None
    m = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
    if m: return m.group(1)
    m = re.search(r'id=([a-zA-Z0-9_-]+)', url)
    if m: return m.group(1)
    return None

def get_file_metadata(drive_service, file_id):
    try:
        meta = drive_service.files().get(
            fileId=file_id, 
            fields="id, name, mimeType, modifiedTime, md5Checksum, webViewLink, shortcutDetails, parents"
        ).execute()
        if meta.get('mimeType') == 'application/vnd.google-apps.shortcut':
            target_id = meta.get('shortcutDetails', {}).get('targetId')
            if target_id: return get_file_metadata(drive_service, target_id)
            else: return None 
        return meta
    except HttpError as e:
        if e.resp.status == 404: return None 
        raise e

def send_email_notification(subject, message):
    try:
        send_email(subject, message)
        logging.info(f"📧 Email sent: {subject}")
    except Exception as e:
        logging.error(f"❌ Failed to send email: {e}")

# --- External Trigger with Subprocess ---
def trigger_external_update(file_id, dev_name, is_test_mode):
    msg = f"TRIGGER: External Price Update Script for '{dev_name}' (First detected ID: {file_id})"
    logging.info(msg)
    
    if is_test_mode:
        logging.info("   [TEST MODE] Skipping actual script execution.")
        return True

    try:
        cmd = [
            sys.executable, "lite_orchestrator.py",
            "--development", dev_name,
        ]
        logging.info(f"   🚀 Launching: {' '.join(cmd)}")
        subprocess.run(cmd, check=True)
        return True
    except subprocess.CalledProcessError as e:
        logging.error(f"   ❌ Orchestrator failed: {e}")
        return False
    except Exception as e:
        logging.error(f"   ❌ Failed to launch script: {e}")
        return False

# --- SHADOW SCAN (Alert Only) ---
def check_for_newer_candidate(drive_service, folder_id, current_file_time, url_key):
    if not folder_id: return None
    keywords = []
    if "price" in url_key: keywords = ["Price", "Lista", "Precio", "Cost", "Inventory", "Inventario"]
    elif "availability" in url_key: keywords = ["Availability", "Disponibilidad", "Map", "Mapa", "Inventory", "Inventario"]
    else: return None

    try:
        query = f"'{folder_id}' in parents and trashed=false"
        results = drive_service.files().list(
            q=query, fields="files(id, name, mimeType, modifiedTime, webViewLink)", orderBy="modifiedTime desc", pageSize=10
        ).execute()
        files = results.get('files', [])
    except: return None

    current_dt = datetime.fromisoformat(current_file_time.replace('Z', '+00:00'))
    for f in files:
        if f['mimeType'] not in RELEVANT_MIME_TYPES: continue
        f_dt = datetime.fromisoformat(f['modifiedTime'].replace('Z', '+00:00'))
        if f_dt > current_dt:
            f_name_lower = f['name'].lower()
            if any(k.lower() in f_name_lower for k in keywords):
                return f
    return None

# --- SAFE RECOVERY LOGIC ---
def attempt_recovery(drive_service, qc, dev_name, folder_id, missing_file_id, url_key):
    logging.warning(f"⚠️  404 Detected for {dev_name} (ID: {missing_file_id}). Checking for renamed file...")
    if not folder_id: 
        logging.error("   [Recovery Failed] No Folder ID available in Qdrant.")
        return None

    # 1. Get Old Name
    old_name = None
    stored_state = get_stored_state(qc, missing_file_id)
    if stored_state: old_name = stored_state.get('file_name')
    if not old_name: old_name = get_seo_filename(qc, dev_name, url_key)

    if not old_name:
        logging.info("   [Recovery] No previous filename known. Cannot safely recover.")
        return None
        
    base_old = clean_filename_strict(old_name)
    logging.info(f"   [Recovery] Looking for match to: '{base_old}' (Original: {old_name})")
    
    if not base_old: return None

    # 2. Define Helper for Scanning a Specific Folder ID
    def scan_folder(target_folder_id, depth=0):
        if depth > 1: return None # Limit recursion to 1 level deep
        
        try:
            logging.info(f"   [Scan Level {depth}] Scanning Folder ID: {target_folder_id}")
            results = drive_service.files().list(
                q=f"'{target_folder_id}' in parents and trashed=false", 
                fields="files(id, name, mimeType, modifiedTime, webViewLink, shortcutDetails)", 
                orderBy="modifiedTime desc", pageSize=50
            ).execute()
            items = results.get('files', [])
        except Exception as e:
            logging.error(f"   [Scan Error] {e}")
            return None

        # A. Look for File Match in Current Folder
        potential_subfolders = []
        
        ALLOWED_TYPES = RELEVANT_MIME_TYPES + ['application/vnd.google-apps.shortcut']
        
        for f in items:
            # Detect Promising Subfolders
            if f['mimeType'] == 'application/vnd.google-apps.folder':
                f_name_lower = f['name'].lower()
                if any(k in f_name_lower for k in ['precio', 'price', 'disponibilidad', 'availability', 'inventario', 'inventory']):
                    potential_subfolders.append(f)
                continue

            if f['mimeType'] not in ALLOWED_TYPES: continue

            # Check Match
            base_new = clean_filename_strict(f['name'])
            is_match = False
            
            if base_old == base_new: is_match = True
            elif difflib.SequenceMatcher(None, base_old, base_new).ratio() > 0.85: is_match = True

            if is_match:
                # Resolve Shortcut if needed
                if f['mimeType'] == 'application/vnd.google-apps.shortcut':
                    target_id = f.get('shortcutDetails', {}).get('targetId')
                    if target_id:
                        try:
                            return get_file_metadata(drive_service, target_id)
                        except: pass
                else:
                    return f

        # B. If no file match, check Promising Subfolders
        if depth == 0 and potential_subfolders:
            logging.info(f"   [Smart Scan] No match in root. Checking {len(potential_subfolders)} subfolders...")
            for sub in potential_subfolders:
                logging.info(f"   >>> Diving into: {sub['name']}")
                found = scan_folder(sub['id'], depth=1)
                if found: return found
        
        return None

    # 3. Start Scan
    return scan_folder(folder_id)

# --- FORCE SYNC FUNCTION ---
def update_qdrant_urls(qc, dev_name, dev_id, updates_dict):
    if not updates_dict: return
    try:
        # 1. Update Source
        if dev_id:
            qc.set_payload(collection_name=QDRANT_DEV_COLLECTION, points=[dev_id], payload=updates_dict)
        
        # 2. Update Destination (SEO)
        seo_filter = models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))])
        seo_res, _ = qc.scroll(collection_name=QDRANT_SEO_COLLECTION, scroll_filter=seo_filter, limit=1)
        if seo_res:
            qc.set_payload(collection_name=QDRANT_SEO_COLLECTION, points=[seo_res[0].id], payload=updates_dict)
            logging.info(f"     [SYNC] Updated DB URLs for {dev_name}: {list(updates_dict.keys())}")
        else:
            logging.warning(f"     [SYNC] Could not find SEO record for {dev_name} to update URLs.")
    except Exception as e:
        logging.error(f"     [SYNC ERROR] {e}")

# --- SEO SYNC FUNCTION (Manual Tool) ---
def run_seo_sync(target_dev=None):
    logging.info("\n=== 🔄 FORCE SYNC: RIVIERAMAYA-REAI -> SEO_OPTIMIZED_LISTINGS ===")
    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    sources = get_all_qdrant_metadata(qc)
    logging.info(f"Loaded {len(sources)} source developments.")
    updated_count = 0
    for dev in sources:
        name = dev['name']
        if target_dev and normalize_text(target_dev) not in normalize_text(name): continue
        payload = dev['payload']
        updates = {}
        for key in TARGET_FIELDS:
            if payload.get(key): updates[key] = payload.get(key)
        if not updates: continue
        try:
            update_qdrant_urls(qc, name, dev['id'], updates)
            updated_count += 1
        except Exception as e:
            logging.error(f"❌ Error syncing {name}: {e}")
    logging.info(f"=== SYNC COMPLETE. Updated {updated_count} records. ===")

# --- MAIN LOGIC ---
def run_monitor(test_mode=False, verbose=False, force_update=False, target_dev=None):
    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    drive_service = services.authenticate_gdrive()
    wf_map = build_webflow_lookup_map(WEBFLOW_COLLECTION_ID)
    developments = get_all_qdrant_metadata(qc)
    
    logging.info(f"Scanning {len(developments)} developments...")
    
    stats = {
        "total": len(developments),
        "skipped_webflow": 0,
        "skipped_no_urls": 0,
        "skipped_invalid_id": 0,
        "checked_ok": 0,
        "updates_found": 0,
        "silent_saves": 0,
        "recovered_404": 0,
        "failed_404": 0,
        "stale_warnings": 0,
        "errors": 0
    }

    current_utc = datetime.now(timezone.utc)

    for dev in developments:
        try:
            dev_name = dev['name']
            
            # -- TARGET FILTER --
            is_target = False
            if target_dev:
                if normalize_text(target_dev) in normalize_text(dev_name):
                    is_target = True
                    logging.info(f"\n--- 🔍 DEBUGGING TARGET: '{dev_name}' ---")
                else:
                    continue 

            if wf_map is not None:
                norm_name = normalize_text(dev_name)
                if norm_name not in wf_map:
                    if is_target: logging.error(f"[FAIL] Webflow Match Failed.")
                    elif verbose: logging.info(f"[Skip] {dev_name} (Not published in Webflow)")
                    stats["skipped_webflow"] += 1
                    continue
                elif is_target:
                    logging.info(f"[PASS] Webflow Match: Found ID {wf_map[norm_name]}")

            payload = dev['payload']
            drive_folder_id = dev['drive_id']

            urls_to_check = []
            
            for key, value in payload.items():
                if any(t in key for t in TARGET_FIELDS):
                    if isinstance(value, str) and value.strip():
                        urls_to_check.append((key, value))

            if not urls_to_check:
                if is_target: logging.error(f"[FAIL] No valid Target URLs found.")
                stats["skipped_no_urls"] += 1
                continue

            pending_updates = [] 
            needs_trigger = False 

            for key, url in urls_to_check:
                file_id = extract_id_from_url(url)
                if is_target: logging.info(f"   - Processing Key: {key} | ID: {file_id}")
                
                if not file_id: 
                    stats["skipped_invalid_id"] += 1
                    continue 

                file_meta = get_file_metadata(drive_service, file_id)
                
                # --- 404 RECOVERY ---
                if file_meta is None:
                    if is_target: logging.warning("     [STATUS] 404 Not Found. Attempting Safe Recovery...")
                    # Pass the NEW strict matching logic via attempt_recovery
                    replacement = attempt_recovery(drive_service, qc, dev_name, drive_folder_id, file_id, key)
                    
                    if replacement:
                        stats["recovered_404"] += 1
                        msg = (f"Price Monitor: Auto-Recovered link for {dev_name}.\nField: {key}\nNew File: {replacement['name']}")
                        logging.info(msg)
                        send_email_notification(f"⚠️ Auto-Recovered: {dev_name}", msg)
                        
                        if not test_mode:
                            needs_trigger = True
                            pending_updates.append(replacement)
                            update_qdrant_urls(qc, dev_name, dev['id'], {key: replacement['webViewLink']})

                    else:
                        stats["failed_404"] += 1
                        msg = (f"CRITICAL: Price file missing for {dev_name}.\nField: {key}\nOriginal ID: {file_id}\nAction: Manual check required.")
                        logging.error(msg)
                    continue
                
                if is_target: logging.info(f"     [STATUS] File Found: {file_meta['name']}")

# --- SHADOW SCAN & AUTO-SWITCH ---
                
                if is_target or verbose:
                    logging.info(f"   [SHADOW SCAN] Checking folder for files newer than '{file_meta['name']}' (ModTime: {file_meta['modifiedTime']})")

                newer_file = check_for_newer_candidate(drive_service, drive_folder_id, file_meta['modifiedTime'], key)
                
                # Check if we found a newer file AND it's not the one we are currently looking at
                if newer_file and newer_file['id'] != file_meta['id']:
                    logging.warning(f"   [SHADOW SCAN] ✨ FOUND a different, newer file candidate. Swapping TO '{newer_file['name']}' FROM '{file_meta['name']}'")
                    
                    # 1. SWAP the metadata to the new file
                    file_meta = newer_file 
                    
                    # 2. Force the update flags
                    is_changed = True 
                    needs_trigger = True
                    
                    # 3. Queue the URL update immediately so Qdrant points to the new file next time
                    if not test_mode:
                        update_qdrant_urls(qc, dev_name, dev['id'], {key: file_meta['webViewLink']})
                    
                    # 4. Add to pending updates so the external script runs on the NEW file
                    pending_updates.append(file_meta)
                    
                    stats["updates_found"] += 1
                    
                    # This lets the logic fall through to the state check, which will now be for the NEW file
                elif is_target or verbose:
                    logging.info("   [SHADOW SCAN] No newer candidate found. Proceeding with original file.")
                
                # --- CHANGE DETECTION ---
                if is_target:
                    logging.info(f"   [STATE CHECK] Getting stored state for file: '{file_meta['name']}' (ID: {file_meta['id']})")
                
                stored_state = get_stored_state(qc, file_meta['id'])
                is_changed = False
                is_google_sheet = 'application/vnd.google-apps' in file_meta['mimeType']
                file_dt = datetime.fromisoformat(file_meta['modifiedTime'].replace('Z', '+00:00'))
                days_old = (current_utc - file_dt).days

                if force_update:
                    is_changed = True
                    logging.info(f"[FORCE] Update flag set for {dev_name}")
                elif not stored_state:
                    # 1. Freshness Check
                    if days_old < MAX_FRESHNESS_DAYS:
                        is_changed = True
                        logging.info(f"New tracking (FRESH: {days_old} days): {dev_name}")
                    else:
                        # 2. SMART COLD START (with strict cleaning)
                        seo_filename = get_seo_filename(qc, dev_name, key)
                        if seo_filename and is_filename_match(file_meta['name'], seo_filename):
                            # Names match significantly (Core match)
                            # NOW: Check if they differ in details (dates/versions) to decide Trigger vs Silent Save
                            clean_drive_simple = normalize_text(file_meta['name'])
                            clean_seo_simple = normalize_text(seo_filename)

                            if clean_drive_simple == clean_seo_simple:
                                # Identical filenames (dates and all) -> Already Processed
                                stats["silent_saves"] += 1
                                logging.info(f"Smart Start: Exact filename match for {dev_name}. Silent Save.")
                                if not test_mode: update_stored_state(qc, file_meta)
                                continue
                            else:
                                # Fuzzy match YES, Exact match NO -> It's a New Version (e.g. Oct vs Dec)
                                logging.info(f"Smart Start: Detected updated version (Date/Number change) for {dev_name}. Triggering Update.")
                                is_changed = True
                        else:
                            # Old file, no SEO match. Silent save default.
                            stats["silent_saves"] += 1
                            logging.info(f"New tracking (OLD: {days_old} days): {dev_name} - Silent Save.")
                            if not test_mode: update_stored_state(qc, file_meta)
                            continue 
                else:
                    if is_google_sheet:
                        if file_meta['modifiedTime'] != stored_state.get('modified_time'): is_changed = True
                    else:
                        if file_meta.get('md5Checksum') != stored_state.get('md5_hash'): is_changed = True

                if is_changed:
                    stats["updates_found"] += 1
                    logging.info(f"UPDATE DETECTED: {dev_name} - {file_meta['name']}")
                    send_email_notification(f"🔔 Price Update: {dev_name}", f"Update detected.\nFile: {file_meta['name']}\nType: {key}")
                    
                    if not test_mode:
                        needs_trigger = True
                        pending_updates.append(file_meta)
                        update_qdrant_urls(qc, dev_name, dev['id'], {key: file_meta['webViewLink']})

                else:
                    stats["checked_ok"] += 1
                    if stored_state and not stored_state.get('file_name') and not test_mode:
                        update_stored_state(qc, file_meta)

            # --- EXECUTE BATCHED UPDATES ---
            if needs_trigger and not test_mode:
                trigger_id = pending_updates[0]['id'] if pending_updates else "unknown"
                success = trigger_external_update(trigger_id, dev_name, test_mode)
                
                if success:
                    logging.info(f"   [STATE] Updating processing state for {len(pending_updates)} files...")
                    for f_meta in pending_updates:
                        update_stored_state(qc, f_meta)

        except Exception as e:
            stats["errors"] += 1
            logging.error(f"💥 CRASH PROCESSING '{dev['name']}': {e}", exc_info=True)

    logging.info("=========================================")
    logging.info(f" CYCLE COMPLETE: {stats}")
    logging.info("=========================================")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="Test mode (no updates)")
    parser.add_argument("--verbose", action="store_true", help="Show skipped items")
    parser.add_argument("--force", action="store_true", help="Ignore state and force trigger")
    parser.add_argument("--target", type=str, help="Debug specific development")
    parser.add_argument("--development", type=str, help="Run monitor for a specific development only")
    parser.add_argument("--sync-seo", action="store_true", help="Force push URLs from Source to SEO Collection")

    args = parser.parse_args()
    if args.test: logging.info("--- TEST MODE ---")
    
    target = args.development if args.development else args.target
    
    if args.sync_seo:
        run_seo_sync(target_dev=target)
    else:
        run_monitor(test_mode=args.test, verbose=args.verbose, force_update=args.force, target_dev=target)
