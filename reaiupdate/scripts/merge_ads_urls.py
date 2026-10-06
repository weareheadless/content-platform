# -*- coding: utf-8 -*-
# Filename: generate_upload_with_id.py
# Description: Merges URLs and hardcodes the Campaign ID for Google Ads.

import csv
import os
import sys

# --- CONFIGURATION ---
CAMPAIGN_ID = "23494890145"  # Your specific ID
SOURCE_URLS = "google_ads_keywords.csv"      # Webflow URL List
GOOGLE_EXPORT = "Search keyword report.csv"  # Your Google Ads Export
OUTPUT_FILE = "final_upload_with_id.csv"     # Result file

def load_generated_urls(filename):
    """Loads the Webflow generated URLs."""
    url_map = {}
    if not os.path.exists(filename):
        print(f"Error: '{filename}' not found.")
        sys.exit(1)

    with open(filename, mode='r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        for row in reader:
            if 'Keyword' in row and 'Final URL' in row:
                key = row['Keyword'].strip().lower()
                url = row['Final URL'].strip()
                url_map[key] = url
    return url_map

def clean_keyword(raw):
    """Cleans google formatting."""
    if not raw: return ""
    return raw.replace('"""', '').replace('"', '').strip().lower()

def create_file():
    # 1. Load URLs
    url_map = load_generated_urls(SOURCE_URLS)
    print(f"Loaded {len(url_map)} URLs.")

    # 2. Open Google Export
    if not os.path.exists(GOOGLE_EXPORT):
        print(f"Error: '{GOOGLE_EXPORT}' not found.")
        sys.exit(1)

    with open(GOOGLE_EXPORT, mode='r', encoding='utf-8') as f:
        lines = f.readlines()

    # 3. Find Header Row
    header_index = 0
    for i, line in enumerate(lines):
        if "Ad group" in line and "Keyword" in line:
            header_index = i
            break
            
    # Read CSV
    headers = lines[header_index].strip().split(',')
    reader = csv.DictReader(lines[header_index+1:], fieldnames=headers)
    
    final_rows = []

    # 4. Process Rows
    for row in reader:
        ad_group = row.get('Ad group')
        keyword = row.get('Keyword')
        kw_status = row.get('Keyword status', '')

        # Skip summary lines
        if not ad_group or not keyword: continue
        if "Total" in str(row.values()) or "Total" in kw_status: continue
        
        # Clean keyword
        simple_kw = clean_keyword(keyword)
        
        # Find URL (or keep existing one if we don't have a match)
        final_url = row.get('Final URL', '')
        if simple_kw in url_map:
            final_url = url_map[simple_kw]
        
        # Create row with MANUAL Campaign ID
        final_rows.append({
            "Campaign ID": CAMPAIGN_ID,
            "Ad group": ad_group,
            "Keyword": keyword,
            "Final URL": final_url
        })

    # 5. Write Output
    output_headers = ["Campaign ID", "Ad group", "Keyword", "Final URL"]
    
    with open(OUTPUT_FILE, mode='w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=output_headers)
        writer.writeheader()
        writer.writerows(final_rows)

    print(f"------------------------------------------------")
    print(f"Success! Created '{OUTPUT_FILE}'")
    print(f"Total Rows: {len(final_rows)}")
    print(f"Campaign ID used: {CAMPAIGN_ID}")
    print(f"------------------------------------------------")

if __name__ == "__main__":
    create_file()
