# -*- coding: utf-8 -*-
# Filename: check_status.py
# Description: Generates a master status report from index.txt, stagnant.txt, and Webflow.
# Sorting Order: Missing/Draft (Top) -> Published -> Stagnant/Archived (Bottom)

import os
import sys
import logging
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")

INDEX_FILE = "index.txt"
STAGNANT_FILE = "stagnant_developments.txt"
REPORT_FILE = "status_report.txt"

# Setup Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(message)s')

def create_session():
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504))
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('https://', adapter)
    session.headers.update({
        "accept": "application/json", 
        "authorization": f"Bearer {WEBFLOW_API_KEY}", 
        "content-type": "application/json"
    })
    return session

def get_clean_name(line):
    """Extracts name from 'Name|URL|Extra' format."""
    if '|' in line:
        return line.split('|')[0].strip()
    return line.strip()

def load_file_set(filename):
    """Reads a file and returns a set of normalized names."""
    names = set()
    if os.path.exists(filename):
        with open(filename, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip(): continue
                name = get_clean_name(line)
                if name: names.add(name)
    return names

def fetch_webflow_map(session, collection_id):
    """Fetches all Webflow items and maps normalized names to their status."""
    logging.info("Fetching Webflow data...")
    url = f"https://api.webflow.com/v2/collections/{collection_id}/items"
    items_map = {}
    offset, limit, total = 0, 100, None

    try:
        while total is None or offset < total:
            response = session.get(url, params={"limit": limit, "offset": offset})
            response.raise_for_status()
            data = response.json()
            total = data.get('pagination', {}).get('total', 0)
            
            for item in data.get('items', []):
                fd = item.get('fieldData', {})
                name = fd.get('name') or fd.get('development-name')
                if not name: continue
                
                status = "PUBLISHED"
                if item.get('isArchived'): status = "ARCHIVED (Webflow)"
                elif item.get('isDraft'): status = "DRAFT/STAGED"
                
                items_map[name.strip().lower()] = {
                    "original_name": name,
                    "status": status,
                    "last_pub": item.get('lastPublished')
                }
            offset += limit
            print(f"\r   - Fetched {min(offset, total)} / {total} items...", end="")
        print("\n")
        return items_map
    except Exception as e:
        logging.critical(f"Webflow Fetch Error: {e}")
        sys.exit(1)

def determine_sort_priority(status, source):
    """
    Returns an integer for sorting. Lower number = Higher on the list.
    1. Active Source + Missing in Webflow (Needs Upload)
    2. Active Source + Draft (Needs Publish)
    3. Active Source + Published (All Good)
    4. Stagnant Source (Ignored)
    5. Archived in Webflow (Dead)
    """
    if source == "STAGNANT FILE":
        return 4
    
    if status == "MISSING IN WEBFLOW": return 1
    if status == "DRAFT/STAGED": return 2
    if status == "PUBLISHED": return 3
    if "ARCHIVED" in status: return 5
    return 6

def generate_report():
    session = create_session()
    webflow_map = fetch_webflow_map(session, WEBFLOW_COLLECTION_ID)
    
    # 1. Load Local Files
    stagnant_names = load_file_set(STAGNANT_FILE)
    active_names = load_file_set(INDEX_FILE)
    
    # Combine all unique names found in both files
    all_names = active_names.union(stagnant_names)
    
    report_data = []

    for name in all_names:
        norm_name = name.lower()
        wf_entry = webflow_map.get(norm_name)
        
        # Determine Source
        source = "INDEX"
        if name in stagnant_names:
            source = "STAGNANT FILE"
            # Logic: If it's in index AND stagnant, treat as stagnant for this report
        
        # Determine Webflow Status
        if wf_entry:
            wf_status = wf_entry['status']
            wf_info = wf_entry['last_pub'][:10] if wf_entry['last_pub'] else "Never"
        else:
            wf_status = "MISSING IN WEBFLOW"
            wf_info = "---"

        # Calculate Priority
        priority = determine_sort_priority(wf_status, source)
        
        report_data.append({
            "name": name,
            "source": source,
            "status": wf_status,
            "info": wf_info,
            "priority": priority
        })

    # 2. Sort Data
    # Sort by Priority (asc), then by Name (asc)
    report_data.sort(key=lambda x: (x['priority'], x['name']))

    # 3. Write Report
    header = f"{'DEVELOPMENT NAME':<40} | {'SOURCE':<15} | {'STATUS':<20} | {'LAST PUB':<12}"
    
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(f"GENERATED: {os.popen('date').read().strip()}\n")
        f.write(f"NOTE: Sorted by Action Required (Missing/Drafts on top)\n\n")
        f.write(header + "\n")
        f.write("-" * len(header) + "\n")
        
        current_priority = -1
        
        for row in report_data:
            # Add a visual break between priority groups
            if row['priority'] != current_priority:
                if current_priority != -1: f.write(f"{'-'*len(header)}\n")
                current_priority = row['priority']

            line = f"{row['name']:<40} | {row['source']:<15} | {row['status']:<20} | {row['info']:<12}"
            f.write(line + "\n")

    logging.info(f"Report generated: {REPORT_FILE}")

if __name__ == '__main__':
    if not WEBFLOW_API_KEY or not WEBFLOW_COLLECTION_ID:
        logging.critical("Missing .env variables.")
        sys.exit(1)
    generate_report()
