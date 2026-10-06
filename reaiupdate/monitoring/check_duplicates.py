import os
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from collections import Counter
import time

# --- Configuration ---
# The collection to scan for duplicates.
QDRANT_COLLECTION_NAME = "rivieramaya-reai"

def main():
    """
    Scans the entire Qdrant collection to find and report all development
    names that appear in more than one point (i.e., duplicates).
    """
    print("--- Qdrant Full Duplicate Scan ---")
    print(f"Target Collection: '{QDRANT_COLLECTION_NAME}'\n")

    # --- Load Environment & Connect to Qdrant ---
    load_dotenv()
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print("CRITICAL ERROR: QDRANT_URL or QDRANT_API_KEY is not set in your .env file.")
        return

    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        print("Successfully connected to Qdrant.")
    except Exception as e:
        print(f"An error occurred during connection: {e}")
        return

    # --- Fetch All Points ---
    try:
        print("Starting to fetch all points from the collection. This may take a moment...")
        start_time = time.time()

        # We use scroll with a very high limit to get all points.
        # We only fetch the 'development_name' payload to keep this fast and memory-efficient.
        all_points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION_NAME,
            limit=50000,  # Set a high limit to ensure all points are retrieved
            with_payload=["development_name"]
        )
        
        end_time = time.time()
        total_points = len(all_points)
        print(f"Fetch complete. Found {total_points} total points in {end_time - start_time:.2f} seconds.")

        if not all_points:
            print("The collection is empty. No duplicates found.")
            return

        # --- Count Occurrences ---
        print("Processing points to count occurrences of each development name...")
        
        # Use collections.Counter for an efficient way to count hashable objects
        dev_names = [
            point.payload.get("development_name") 
            for point in all_points 
            if point.payload and point.payload.get("development_name")
        ]
        name_counts = Counter(dev_names)

        # --- Find and Report Duplicates ---
        # Filter the counter to find items with a count greater than 1
        duplicates = {name: count for name, count in name_counts.items() if count > 1}

        print("\n--- SCAN COMPLETE ---")
        if not duplicates:
            print("✅ No duplicate development names were found in the collection.")
            return
        
        print(f"🔥 Found {len(duplicates)} development names with duplicate records.")
        print("--------------------------------------------------")
        
        # Sort the results alphabetically for a clean report
        for name, count in sorted(duplicates.items()):
            print(f"- {name}: {count} records")
            
        print("--------------------------------------------------")
        
        total_duplicate_records = sum(duplicates.values())
        print(f"\nSummary:")
        print(f" - Total points scanned: {total_points}")
        print(f" - Unique development names: {len(name_counts)}")
        print(f" - Number of names with duplicates: {len(duplicates)}")
        print(f" - Total records that are part of a duplicate set: {total_duplicate_records}")


    except Exception as e:
        print(f"\nAn unexpected error occurred during the scan: {e}")

if __name__ == "__main__":
    main()

