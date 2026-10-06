# -*- coding: utf-8 -*-
# Filename: find_stagnant_folders.py
# Description: Scans index.txt, checks GDrive folder modification dates, 
# and exports a list of developments not modified in over 1 year.

from dotenv import load_dotenv
load_dotenv() 

import os
import re
import sys
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
from googleapiclient.errors import HttpError

# Import authentication logic from your existing core module
from core import services

# --- Configuration ---
INPUT_FILE = "index.txt"
OUTPUT_FILE = "stagnant_developments-6months.txt"
DAYS_THRESHOLD = 180  # 1 Year

# --- Core Logic ---

def get_latest_modification_date(gdrive_service, folder_id: str, dev_name: str) -> datetime | None:
    """
    Recursively finds the most recent FILE modification date.
    Returns None if the folder is empty or inaccessible.
    """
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
                # If it's a subfolder, recurse into it
                if item.get('mimeType') == 'application/vnd.google-apps.folder':
                    subfolder_date = get_latest_modification_date(gdrive_service, item['id'], dev_name)
                    if subfolder_date and (latest_date is None or subfolder_date > latest_date):
                        latest_date = subfolder_date
                else:
                    # It's a file, check the date
                    mod_time_str = item.get('modifiedTime')
                    if mod_time_str:
                        # Handle Google's ISO formatting
                        mod_time = datetime.fromisoformat(mod_time_str.replace('Z', '+00:00'))
                        
                        # Ignore future dates (sanity check)
                        if mod_time > now: continue
                        
                        if latest_date is None or mod_time > latest_date:
                            latest_date = mod_time
            
            page_token = response.get('nextPageToken')
            if not page_token: break
            
        return latest_date

    except HttpError as e:
        logging.error(f"[{dev_name}] GDrive API error: {e.reason}.")
        return None
    except Exception as e:
        logging.error(f"[{dev_name}] Unexpected error during scan: {e}")
        return None

def run_stagnant_scan(gdrive_service):
    if not Path(INPUT_FILE).exists():
        logging.critical(f"Input file '{INPUT_FILE}' not found.")
        sys.exit(1)

    logging.info(f"Starting scan. Looking for folders older than {DAYS_THRESHOLD} days.")
    
    # Calculate the cutoff date (Current time - 365 days)
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=DAYS_THRESHOLD)
    
    stagnant_entries = []
    
    with open(INPUT_FILE, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f if line.strip()]

    total_lines = len(lines)

    for i, line in enumerate(lines):
        # Basic validation of the line format
        if '|' not in line:
            continue

        name_part, url_part = line.split('|', 1)
        dev_name = name_part.strip()
        
        # Extract Folder ID
        match = re.search(r"/folders/([^/?]+)", url_part.strip())
        if not dev_name or not match:
            logging.warning(f"Skipping invalid line: {line}")
            continue

        folder_id = match.group(1)
        
        logging.info(f"[{i+1}/{total_lines}] Checking: {dev_name}...")

        last_mod_date = get_latest_modification_date(gdrive_service, folder_id, dev_name)

        is_stagnant = False
        reason = ""

        if last_mod_date:
            # Check if the last modification is OLDER than the cutoff
            if last_mod_date < cutoff_date:
                is_stagnant = True
                reason = f"Last Modified: {last_mod_date.strftime('%Y-%m-%d')}"
                logging.info(f"  -> FOUND STAGNANT: Last update was {reason}")
            else:
                logging.info(f"  -> Active. Last update: {last_mod_date.strftime('%Y-%m-%d')}")
        else:
            # If date is None, it usually means empty folder or permission issue. 
            # We treat this as stagnant/needs attention.
            is_stagnant = True
            reason = "No files found (Empty or Error)"
            logging.warning(f"  -> FOUND STAGNANT: {reason}")

        if is_stagnant:
            # Format: Name | URL | Reason/Date
            entry = f"{line} | [OLD: {reason}]"
            stagnant_entries.append(entry)

    # --- Write Results ---
    if stagnant_entries:
        logging.info(f"Writing {len(stagnant_entries)} stagnant developments to '{OUTPUT_FILE}'...")
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write(f"--- Stagnant Developments (Older than {DAYS_THRESHOLD} days) ---\n")
            f.write(f"--- Generated on {datetime.now().strftime('%Y-%m-%d')} ---\n\n")
            for entry in stagnant_entries:
                f.write(entry + "\n")
        logging.info("Done.")
    else:
        logging.info("Great news! No stagnant developments found.")

if __name__ == '__main__':
    # Setup Logging
    logging.basicConfig(
        level=logging.INFO, 
        format='%(asctime)s - %(levelname)s - %(message)s',
        datefmt='%H:%M:%S'
    )

    # Authenticate
    if not os.path.exists(services.SERVICE_ACCOUNT_FILE):
        logging.critical(f"Service account file missing: {services.SERVICE_ACCOUNT_FILE}")
        sys.exit(1)

    gdrive_service = services.authenticate_gdrive()
    if not gdrive_service:
        logging.critical("Failed to authenticate Google Drive.")
        sys.exit(1)

    run_stagnant_scan(gdrive_service)
