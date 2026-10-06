import os
from dotenv import load_dotenv
from qdrant_client import QdrantClient
import time

# --- Configuration ---
# The collection to scan for discrepancies.
QDRANT_COLLECTION_NAME = "rivieramaya-reai"
INDEX_FILE_PATH = "index.txt"

def load_source_of_truth(file_path):
    """
    Loads the development names and their Google Drive URLs from the index.txt file.

    Args:
        file_path (str): The path to the index.txt file.

    Returns:
        dict: A dictionary where keys are development names and values are their drive URLs.
              Returns an empty dictionary if the file is not found or is empty.
    """
    if not os.path.exists(file_path):
        print(f"CRITICAL ERROR: The file '{file_path}' was not found.")
        return {}

    source_data = {}
    with open(file_path, 'r') as f:
        for line in f:
            line = line.strip()
            if '|' in line:
                name, url = line.split('|', 1)
                source_data[name.strip()] = url.strip()
    
    if not source_data:
        print(f"WARNING: No data was loaded from '{file_path}'. The file might be empty.")
    
    return source_data

def main():
    """
    Scans a Qdrant collection and compares its development names and drive URLs
    against a source of truth file (index.txt).
    """
    print("--- Qdrant Discrepancy Check ---")
    print(f"Source of Truth File: '{INDEX_FILE_PATH}'")
    print(f"Target Collection: '{QDRANT_COLLECTION_NAME}'\n")

    # --- Load Source of Truth ---
    source_of_truth = load_source_of_truth(INDEX_FILE_PATH)
    if not source_of_truth:
        return
    print(f"Successfully loaded {len(source_of_truth)} developments from '{INDEX_FILE_PATH}'.")

    # --- Load Environment & Connect to Qdrant ---
    load_dotenv()
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print("\nCRITICAL ERROR: QDRANT_URL or QDRANT_API_KEY is not set in your .env file.")
        return

    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        print("Successfully connected to Qdrant.")
    except Exception as e:
        print(f"An error occurred during connection: {e}")
        return

    # --- Fetch All Points from Qdrant ---
    try:
        print("Starting to fetch all points from the collection. This may take a moment...")
        start_time = time.time()

        all_points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION_NAME,
            limit=50000,
            with_payload=["development_name", "drive_url"]
        )
        
        end_time = time.time()
        total_points = len(all_points)
        print(f"Fetch complete. Found {total_points} total points in {end_time - start_time:.2f} seconds.")

        if not all_points:
            print("The collection is empty. No comparison can be done.")
            return

        # --- Process Qdrant Data ---
        qdrant_data = {}
        for point in all_points:
            if point.payload:
                dev_name = point.payload.get("development_name")
                drive_url = point.payload.get("drive_url")
                if dev_name:
                    # We only care about the first URL found for a given development
                    if dev_name not in qdrant_data:
                        qdrant_data[dev_name] = drive_url

        # --- Compare and Find Discrepancies ---
        mismatched_urls = []
        
        print("\n--- Starting Comparison ---")

        for name, correct_url in source_of_truth.items():
            if name in qdrant_data:
                qdrant_url = qdrant_data.get(name)
                if correct_url != qdrant_url:
                    mismatched_urls.append({
                        "name": name,
                        "expected_url": correct_url,
                        "actual_url": qdrant_url
                    })
        
        # Find names in Qdrant that are not in our source of truth file
        source_names = set(source_of_truth.keys())
        qdrant_names = set(qdrant_data.keys())
        missing_in_source = list(qdrant_names - source_names)
        
        # --- Report Findings ---
        print("\n--- COMPARISON COMPLETE ---")
        
        if not mismatched_urls and not missing_in_source:
            print("✅ No discrepancies found between index.txt and Qdrant for the checked items.")
            return

        if mismatched_urls:
            print(f"\n🔥 Found {len(mismatched_urls)} developments with MISMATCHED drive URLs:")
            print("--------------------------------------------------")
            for item in mismatched_urls:
                print(f"- Development: {item['name']}")
                print(f"  - Expected URL: {item['expected_url']}")
                print(f"  - Actual URL in Qdrant: {item['actual_url']}")
            print("--------------------------------------------------")
            
        if missing_in_source:
            print(f"\n🔥 Found {len(missing_in_source)} developments in Qdrant that are NOT in index.txt:")
            print("--------------------------------------------------")
            for name in sorted(missing_in_source):
                print(f"- {name}")
            print("--------------------------------------------------")

    except Exception as e:
        print(f"\nAn unexpected error occurred during the scan: {e}")

if __name__ == "__main__":
    main()
