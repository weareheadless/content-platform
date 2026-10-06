# -*- coding: utf-8 -*-
"""
Qdrant Utility Functions

This module centralizes the setup and management of Qdrant collections
for the Real Estate AI pipeline.
"""
import logging
import os
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

# Load environment variables, especially when this module is used standalone
load_dotenv()

# --- Constants derived from environment variables ---
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", 1024))
EVENTS_COLLECTION = os.getenv("EVENTS_COLLECTION", "development_events")
FILE_STATE_COLLECTION = os.getenv("FILE_STATE_COLLECTION", "file_processing_state")
MARKETING_CONTENT_COLLECTION = os.getenv("MARKETING_CONTENT_COLLECTION", "marketing_content")
EDITORIAL_STATE_COLLECTION = os.getenv("EDITORIAL_STATE_COLLECTION", "development_editorial_state")


def setup_all_collections(client: QdrantClient):
    """
    Ensures that all required Qdrant collections exist with the correct vector configuration.
    If a collection does not exist, it will be created.

    Args:
        client (QdrantClient): An initialized Qdrant client instance.
    """
    DEFAULT_VECTOR_NAME = "default"
    
    # A dictionary mapping collection names to their descriptions for logging.
    collections_to_ensure = {
        EVENTS_COLLECTION: "Extracted news and events",
        FILE_STATE_COLLECTION: "Processing state of Google Drive files",
        MARKETING_CONTENT_COLLECTION: "Generated marketing content",
        EDITORIAL_STATE_COLLECTION: "Editorial state for developments"
    }

    for name, description in collections_to_ensure.items():
        try:
            # Check if the collection already exists
            client.get_collection(collection_name=name)
            logging.info(f"Qdrant collection '{name}' ({description}) already exists.")
        except Exception:
            # If it doesn't exist, create it
            logging.warning(f"Creating Qdrant collection '{name}' ({description})...")
            client.create_collection(
                collection_name=name,
                vectors_config={
                    DEFAULT_VECTOR_NAME: models.VectorParams(
                        size=EMBEDDING_DIM,
                        distance=models.Distance.COSINE
                    )
                }
            )
            logging.info(f"Collection '{name}' created successfully.")

            # --- FIX: Add necessary payload indexes after creation ---
            # This is critical for sorting by timestamp in the marketing collection.
            if name == MARKETING_CONTENT_COLLECTION:
                logging.warning(f"Creating 'creation_timestamp' payload index for collection '{name}' to enable sorting.")
                client.create_payload_index(
                    collection_name=name,
                    field_name="creation_timestamp",
                    field_schema=models.PayloadSchemaType.DATETIME, # <--- THIS IS THE CRITICAL FIX
                    wait=True,
                )
                logging.info("Timestamp payload index created successfully.")

            # Add timestamp index for development_events to enable date-based sorting
            if name == EVENTS_COLLECTION:
                logging.warning(f"Creating 'timestamp' payload index for collection '{name}' to enable sorting.")
                client.create_payload_index(
                    collection_name=name,
                    field_name="timestamp",
                    field_schema=models.PayloadSchemaType.DATETIME,
                    wait=True,
                )
                logging.info("Events timestamp payload index created successfully.")
