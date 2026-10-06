# -*- coding: utf-8 -*-
"""
Qdrant Index Fixer Utility (v2 - Correct Index Type)

This is a one-time-use script to fix a state issue where the `marketing_content`
collection was created without the necessary payload index for sorting by timestamp.

This script will:
1. DELETE the existing `marketing_content` collection.
2. Re-create the collection with the correct vector configuration.
3. Create the required DATETIME (range) payload index on the `creation_timestamp` field.
"""
import os
import logging
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Load environment variables
load_dotenv()

# --- Configuration ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
MARKETING_CONTENT_COLLECTION = os.getenv("MARKETING_CONTENT_COLLECTION", "marketing_content")
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", 1024))

def main():
    """
    This script forcefully deletes and recreates the marketing_content collection
    to ensure the `creation_timestamp` payload index is correctly applied.
    """
    if not all([QDRANT_URL, QDRANT_API_KEY]):
        logging.critical("QDRANT_URL and QDRANT_API_KEY must be set in your .env file. Exiting.")
        return

    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60)

    logging.warning(f"--- Attempting to fix index for collection: {MARKETING_CONTENT_COLLECTION} ---")

    # Step 1: Delete the existing collection to ensure a clean slate.
    try:
        logging.info(f"Attempting to delete collection '{MARKETING_CONTENT_COLLECTION}'...")
        client.delete_collection(collection_name=MARKETING_CONTENT_COLLECTION)
        logging.info(f"Collection '{MARKETING_CONTENT_COLLECTION}' deleted successfully.")
    except Exception as e:
        logging.warning(f"Could not delete collection (it may not exist, which is fine): {e}")

    # Step 2: Recreate the collection with the correct configuration.
    try:
        logging.info(f"Recreating collection '{MARKETING_CONTENT_COLLECTION}' with correct schema...")
        client.create_collection(
            collection_name=MARKETING_CONTENT_COLLECTION,
            vectors_config={
                "default": models.VectorParams(
                    size=EMBEDDING_DIM,
                    distance=models.Distance.COSINE
                )
            }
        )
        logging.info(f"Collection '{MARKETING_CONTENT_COLLECTION}' created.")

        # Step 3: Create the CRITICAL payload index for sorting with the CORRECT TYPE.
        logging.info("Creating 'creation_timestamp' payload index as DATETIME...")
        client.create_payload_index(
            collection_name=MARKETING_CONTENT_COLLECTION,
            field_name="creation_timestamp",
            field_schema=models.PayloadSchemaType.DATETIME, # <--- THIS IS THE CRITICAL FIX
            wait=True,
        )
        logging.info("Payload index for 'creation_timestamp' created successfully.")
        logging.warning("--- FIX APPLIED SUCCESSFULLY ---")
        logging.info("You can now run your main scripts again.")

    except Exception as e:
        logging.critical(f"Failed to recreate the collection or its index: {e}", exc_info=True)
        logging.error("--- FIX FAILED ---")

if __name__ == "__main__":
    main()
