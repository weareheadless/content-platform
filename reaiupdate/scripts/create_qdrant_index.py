import os
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

# --- Configuration ---
# IMPORTANT: Make sure this is your correct collection name
QDRANT_SEO_COLLECTION = "seo_optimized_listings" 
# The field that needs the index
FIELD_TO_INDEX = "webflow_item_id"

def main():
    """Connects to Qdrant and creates a payload index."""
    print("--- Qdrant Index Creator ---")
    load_dotenv()

    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print("CRITICAL ERROR: QDRANT_URL or QDRANT_API_KEY is not set.")
        return

    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        print(f"Successfully connected to Qdrant.")
        
        print(f"Attempting to create a keyword index on the field '{FIELD_TO_INDEX}' in collection '{QDRANT_SEO_COLLECTION}'...")
        
        client.create_payload_index(
            collection_name=QDRANT_SEO_COLLECTION,
            field_name=FIELD_TO_INDEX,
            field_schema=models.PayloadSchemaType.KEYWORD,
            wait=True
        )
        
        print("\nSUCCESS: The payload index was created successfully.")
        print("You can now run the orchestrator_updater.py script without any changes.")

    except Exception as e:
        print(f"\nERROR: An error occurred. It's possible the index already exists or another issue occurred.")
        print(f"Details: {e}")

if __name__ == "__main__":
    main()
