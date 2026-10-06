# verify_qdrant_payload.py
import os
import json
from qdrant_client import QdrantClient, models
from dotenv import load_dotenv

# --- CONFIGURATION ---
load_dotenv()
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

COLLECTION_NAME = "seo_optimized_listings"
DEVELOPMENT_NAME = "BuonGiorno"
# ---------------------

def check_payload():
    """A minimal script to fetch a specific payload and check for a key."""
    
    print("--- Starting Qdrant Payload Verifier ---")
    
    # 1. Connect to Qdrant
    try:
        client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60)
        print(f"✅ Connected to Qdrant at {QDRANT_URL}")
    except Exception as e:
        print(f"❌ FATAL ERROR: Could not connect to Qdrant. Error: {e}")
        return

    # 2. Fetch the specific point for the development
    print(f"🔍 Fetching record for '{DEVELOPMENT_NAME}' from collection '{COLLECTION_NAME}'...")
    try:
        records, _ = client.scroll(
            collection_name=COLLECTION_NAME,
            scroll_filter=models.Filter(must=[
                models.FieldCondition(key="development_name", match=models.MatchValue(value=DEVELOPMENT_NAME))
            ]),
            limit=1,
            with_payload=True  # Ensure we get the full payload
        )
    except Exception as e:
        print(f"❌ FATAL ERROR: An error occurred during the scroll request: {e}")
        return
    
    if not records:
        print(f"❌ FATAL ERROR: No record found for '{DEVELOPMENT_NAME}'. Please check the development name for typos.")
        return

    # 3. Analyze the retrieved payload
    payload = records[0].payload
    print("✅ Successfully retrieved a payload.")
    
    print("\n--- Verifying Payload Content ---")
    
    if 'images' in payload and payload['images']:
        print("✅ SUCCESS: The 'images' key was found in the retrieved payload.")
        print(f"   - Type of 'images' field: {type(payload['images'])}")
        if isinstance(payload['images'], list):
            print(f"   - Number of items in 'images' list: {len(payload['images'])}")
    else:
        print("❌ PROBLEM: The 'images' key is MISSING or EMPTY in the payload retrieved by the client.")
        print("   - This is the root cause of the issue.")

    print("\n--- Full list of keys found in the payload ---")
    print(list(payload.keys()))
    
    print("\n--- Verifier Finished ---")


if __name__ == '__main__':
    check_payload()
