# migrate_qdrant_ids.py
import logging
import os
import uuid
import sys
from pathlib import Path

from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from qdrant_client.http.models import Distance, VectorParams, PointStruct

# --- Configuration ---
# Source collection containing potentially mixed IDs
SOURCE_COLLECTION_NAME = "rivieramaya-db"
# New collection where all points will have UUIDs generated from development_name
TARGET_COLLECTION_NAME = "rivieramaya-reai" # <<< CHOOSE YOUR NEW COLLECTION NAME

# Qdrant connection details come from the repository .env, never from source.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
QDRANT_URL = os.getenv("QDRANT_URL", "")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", "")
if not QDRANT_URL or not QDRANT_API_KEY:
    raise SystemExit("QDRANT_URL and QDRANT_API_KEY must be set (see reaiupdate/.env)")


# Vector Parameters (MUST match your source collection)
VECTOR_SIZE = 1024
VECTOR_DISTANCE = Distance.COSINE

BATCH_SIZE = 100 # How many points to process and upsert at a time

# Setup Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# --- Main Migration Logic ---
def migrate_collection():
    """Scrolls source collection, generates UUIDs, and upserts to target collection."""

    if not QDRANT_URL or not QDRANT_API_KEY:
        logging.error("QDRANT_URL and QDRANT_API_KEY must be configured.")
        sys.exit(1)

    if SOURCE_COLLECTION_NAME == TARGET_COLLECTION_NAME:
        logging.error("Source and Target collection names cannot be the same!")
        sys.exit(1)

    try:
        client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=120) # Increased timeout
        client.get_collections() # Test connection
        logging.info(f"Connected to Qdrant at {QDRANT_URL}.")
    except Exception as e:
        logging.error(f"Failed to connect to Qdrant: {e}", exc_info=True)
        sys.exit(1)

    # --- Ensure Source Collection Exists ---
    try:
        client.get_collection(collection_name=SOURCE_COLLECTION_NAME)
        logging.info(f"Source collection '{SOURCE_COLLECTION_NAME}' found.")
    except Exception as e:
        logging.error(f"Source collection '{SOURCE_COLLECTION_NAME}' not found or inaccessible: {e}")
        sys.exit(1)

    # --- Create/Recreate Target Collection ---
    try:
        logging.info(f"Attempting to create/recreate target collection: '{TARGET_COLLECTION_NAME}'")
        # Recreate ensures a clean slate for the migration
        client.recreate_collection(
            collection_name=TARGET_COLLECTION_NAME,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=VECTOR_DISTANCE),
            # Add other config like hnsw_config, optimizers_config if needed
            # Example: from qdrant_client.http.models import HnswConfigDiff
            # hnsw_config=HnswConfigDiff(m=16, ef_construct=100),
            timeout=60 # Timeout for collection creation
        )
        logging.info(f"Target collection '{TARGET_COLLECTION_NAME}' created/recreated successfully.")
    except Exception as e:
         logging.error(f"Failed to create/recreate target collection '{TARGET_COLLECTION_NAME}': {e}", exc_info=True)
         sys.exit(1) # Stop if we can't prepare the target collection

    # --- Scroll Source and Upsert to Target ---
    points_to_upsert = []
    total_processed = 0
    total_skipped = 0
    next_offset = None # Start scrolling from the beginning

    logging.info(f"Starting migration from '{SOURCE_COLLECTION_NAME}' to '{TARGET_COLLECTION_NAME}'...")

    while True:
        try:
            logging.debug(f"Scrolling source collection '{SOURCE_COLLECTION_NAME}' with offset: {next_offset}")
            records, next_offset = client.scroll(
                collection_name=SOURCE_COLLECTION_NAME,
                offset=next_offset,
                limit=BATCH_SIZE, # Process in batches
                with_payload=True,
                with_vectors=True,
            )
            logging.debug(f"Fetched {len(records)} records from source.")

            if not records:
                logging.info("Scroll finished. No more records found in source collection.")
                break # Exit the loop

            batch_skipped_now = 0
            for record in records:
                total_processed += 1
                try:
                    payload = record.payload
                    vector = record.vector

                    # Validate essential data
                    if not payload or not vector:
                         logging.warning(f"Record with source ID {record.id} missing payload or vector. Skipping.")
                         total_skipped += 1
                         batch_skipped_now += 1
                         continue

                    dev_name = payload.get("development_name")
                    if not dev_name or not isinstance(dev_name, str) or not dev_name.strip():
                        logging.warning(f"Record with source ID {record.id} missing valid 'development_name' in payload. Skipping. Payload keys: {list(payload.keys()) if payload else 'None'}")
                        total_skipped += 1
                        batch_skipped_now += 1
                        continue

                    # Generate the consistent UUID
                    dev_name_normalized = dev_name.lower().strip()
                    expected_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, dev_name_normalized))

                    # Basic payload cleaning (remove None values just in case)
                    cleaned_payload = {k: v for k, v in payload.items() if v is not None}

                    # Create the new PointStruct using the generated UUID
                    new_point = PointStruct(
                        id=expected_uuid,
                        vector=vector,
                        payload=cleaned_payload
                    )
                    points_to_upsert.append(new_point)

                    if record.id != expected_uuid:
                         logging.debug(f"Remapping ID for '{dev_name}': Old='{record.id}' -> New='{expected_uuid}'")

                except Exception as point_err:
                     logging.error(f"Error processing point with source ID {record.id} ('{payload.get('development_name', 'N/A')}'): {point_err}", exc_info=True)
                     total_skipped += 1
                     batch_skipped_now += 1

            # Upsert the accumulated batch to the target collection
            if points_to_upsert:
                logging.info(f"Processed batch: {len(records)} records fetched, {batch_skipped_now} skipped. Upserting {len(points_to_upsert)} points to '{TARGET_COLLECTION_NAME}'...")
                try:
                    client.upsert(
                        collection_name=TARGET_COLLECTION_NAME,
                        points=points_to_upsert,
                        wait=True # Wait for operation to complete
                    )
                    logging.info(f"Successfully upserted batch. Total processed so far: {total_processed}")
                except Exception as upsert_err:
                    logging.error(f"Failed to upsert batch to '{TARGET_COLLECTION_NAME}': {upsert_err}", exc_info=True)
                    # Decide whether to stop or continue on batch failure
                    # For robustness, maybe log failed IDs and continue? For now, we stop.
                    logging.error("Stopping migration due to upsert error.")
                    break # Stop migration

                points_to_upsert = [] # Clear the batch for the next iteration

            # Check if scrolling is finished
            if next_offset is None:
                logging.info("Scroll finished (next_offset is None).")
                break

        except Exception as scroll_err:
             logging.error(f"Error during scrolling source collection '{SOURCE_COLLECTION_NAME}': {scroll_err}", exc_info=True)
             break # Stop migration on scroll error

    # --- Final Summary ---
    logging.info(f"--- Migration Summary ---")
    logging.info(f"Total points processed from '{SOURCE_COLLECTION_NAME}': {total_processed}")
    logging.info(f"Total points skipped due to errors/missing data: {total_skipped}")
    try:
        final_target_count = client.count(collection_name=TARGET_COLLECTION_NAME).count
        final_source_count = client.count(collection_name=SOURCE_COLLECTION_NAME).count
        logging.info(f"Final point count in '{SOURCE_COLLECTION_NAME}': {final_source_count}")
        logging.info(f"Final point count in '{TARGET_COLLECTION_NAME}': {final_target_count}")
        if final_target_count == total_processed - total_skipped:
             logging.info("Verification: Target count matches processed/non-skipped count.")
        else:
             logging.warning("Verification Warning: Target count does NOT match processed/non-skipped count!")
    except Exception as count_e:
         logging.error(f"Could not get final counts for collections: {count_e}")
    logging.info("Migration script finished.")


if __name__ == "__main__":
    migrate_collection()
