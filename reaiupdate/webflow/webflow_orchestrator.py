# -*- coding: utf-8 -*-
"""
Webflow Development Orchestrator
--------------------------------
1. Fetches published developments from Webflow.
2. Checks a local state file to see if they have been processed.
3. Runs a sequence of Python scripts for each new development.
"""

import os
import sys
import json
import logging
import argparse
import subprocess
import requests
import re
from datetime import datetime
from dotenv import load_dotenv

# --- Configuration ---
load_dotenv()

# Setup Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - [ORCHESTRATOR] - %(levelname)s - %(message)s',
    datefmt='%H:%M:%S'
)

# Constants
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
STATE_FILE = "data/orchestrator_state.json"

if not WEBFLOW_API_KEY or not WEBFLOW_COLLECTION_ID:
    logging.critical("❌ Missing WEBFLOW_API_KEY or WEBFLOW_COLLECTION_ID in .env file.")
    sys.exit(1)


# --- Helper Functions ---

def normalize_text(text: str) -> str:
    """Standardizes text for comparison (same as price_monitor.py)."""
    if not text: return ""
    return re.sub(r'[^a-z0-9]', '', text.lower())

def load_processed_state():
    """Loads the list of already processed developments."""
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logging.error(f"⚠️ Could not load state file: {e}. Starting fresh.")
        return {}

def save_processed_state(state):
    """Saves the processed list to disk."""
    try:
        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logging.error(f"❌ Failed to save state file: {e}")

def fetch_published_webflow_items():
    """
    Fetches all items from Webflow.
    Returns a list of dicts: [{'name': 'Real Name', 'id': 'wf_id'}]
    """
    url = f"https://api.webflow.com/v2/collections/{WEBFLOW_COLLECTION_ID}/items"
    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept-version": "1.0.0"
    }
    
    published_items = []
    offset = 0
    logging.info("🌍 Fetching published items from Webflow...")

    while True:
        try:
            r = requests.get(url, headers=headers, params={"offset": offset, "limit": 100})
            r.raise_for_status()
            data = r.json()
            items = data.get('items', [])
            
            if not items: 
                break
            
            for item in items:
                # Logic: Must not be archived and not be draft
                if not item.get('isArchived') and not item.get('isDraft'):
                    # Get the actual display name
                    name = item.get('fieldData', {}).get('name', item.get('name'))
                    if name:
                        published_items.append({
                            "name": name,
                            "id": item.get('id'),
                            "slug": item.get('fieldData', {}).get('slug', '')
                        })
            
            if len(items) < 100: 
                break
            offset += 100
            
        except requests.exceptions.RequestException as e:
            logging.error(f"❌ Webflow API Error: {e}")
            sys.exit(1)
            
    logging.info(f"✅ Found {len(published_items)} published developments.")
    return published_items

def run_subprocess(script_path, dev_name):
    """
    Runs a python script as a subprocess.
    Returns True if successful (exit code 0), False otherwise.
    """
    if not os.path.exists(script_path):
        logging.error(f"   ❌ Script not found: {script_path}")
        return False

    cmd = [sys.executable, script_path, "--development", dev_name]
    
    try:
        logging.info(f"   🚀 Running: {script_path} --development \"{dev_name}\"")
        
        # Run process and stream output so we see it in real-time
        process = subprocess.Popen(
            cmd, 
            stdout=subprocess.PIPE, 
            stderr=subprocess.PIPE,
            text=True
        )
        
        # Read output line by line (optional: simply use subprocess.run if you don't want real-time logs)
        stdout, stderr = process.communicate()
        
        if process.returncode == 0:
            logging.info(f"   ✅ Finished: {script_path}")
            return True
        else:
            logging.error(f"   ❌ Failed: {script_path}")
            logging.error(f"      Error Log: {stderr.strip()}")
            return False
            
    except Exception as e:
        logging.error(f"   ❌ Execution Error: {e}")
        return False

# --- Main Execution ---

def main():
    parser = argparse.ArgumentParser(description="Webflow Orchestrator")
    parser.add_argument(
        "--scripts", 
        nargs='+', 
        required=True, 
        help="List of python scripts to run sequentially (e.g., --scripts script_a.py script_b.py)"
    )
    parser.add_argument(
        "--reset", 
        action="store_true", 
        help="Clear the processed history and run on ALL published items."
    )
    parser.add_argument(
        "--filter", 
        type=str,
        help="Only run for developments matching this name (case-insensitive partial match)."
    )
    
    args = parser.parse_args()

    # 1. Manage State
    if args.reset:
        logging.warning("⚠️  Reset flag detected. Clearing history.")
        processed_state = {}
    else:
        processed_state = load_processed_state()

    # 2. Get Targets
    all_devs = fetch_published_webflow_items()
    
    # 3. Processing Loop
    processed_count = 0
    skipped_count = 0
    error_count = 0

    logging.info(f"🏁 Starting orchestration sequence for {len(args.scripts)} scripts.")

    for dev in all_devs:
        dev_name = dev['name']
        dev_id = dev['id']
        
        # -- Filter Logic --
        if args.filter:
            if args.filter.lower() not in dev_name.lower():
                continue

        # -- Check History --
        # We use ID as key in case names change slightly, but name is safer for reading
        if dev_id in processed_state:
            # You can add logic here to expire cache (e.g. check processed_state[dev_id]['timestamp'])
            logging.debug(f"⏭️  Skipping {dev_name} (Already processed).")
            skipped_count += 1
            continue

        logging.info(f"\n🔹 Processing: {dev_name}")

        # -- Run Sequence --
        all_scripts_passed = True
        
        for script in args.scripts:
            success = run_subprocess(script, dev_name)
            if not success:
                all_scripts_passed = False
                break # Stop processing this dev if one script fails
        
        # -- Update State --
        if all_scripts_passed:
            processed_state[dev_id] = {
                "name": dev_name,
                "timestamp": datetime.now().isoformat(),
                "scripts_ran": args.scripts
            }
            save_processed_state(processed_state) # Save immediately to prevent data loss on crash
            processed_count += 1
        else:
            error_count += 1
            logging.warning(f"⚠️  Skipping state save for '{dev_name}' due to script failure.")

    # 4. Final Summary
    logging.info("\n=========================================")
    logging.info(" ORCHESTRATION COMPLETE")
    logging.info(f" ✅ Successfully Processed: {processed_count}")
    logging.info(f" ⏭️  Skipped (Previously done): {skipped_count}")
    logging.info(f" ❌ Failed/Incomplete: {error_count}")
    logging.info("=========================================")

if __name__ == "__main__":
    main()
