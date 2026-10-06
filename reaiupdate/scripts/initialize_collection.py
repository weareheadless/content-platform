import os
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from datetime import datetime
import uuid

# Load environment variables
load_dotenv()

# --- Configuration ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_COLLECTION_NAME = "rivieramaya-reai"
FIELD_TO_INDEX = "last_processed_timestamp"
FIELD_SCHEMA_TYPE = "datetime" 

def initialize_collection_field_and_index():
    """
    Ensures a field exists by upserting a dummy point, then creates an index on it.
    """
    if not QDRANT_URL or not QDRANT_API_KEY:
        print("Error: QDRANT_URL and QDRANT_API_KEY must be set in your .env file.")
        return

    try:
        # Initialize the client
        client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
        print(f"Successfully connected to Qdrant at {QDRANT_URL}")

        # --- Step 1: Upsert a dummy point to ensure the field exists ---
        dummy_point_id = str(uuid.uuid4()) # Use a random UUID for the dummy point ID
        dummy_timestamp = datetime.utcnow().isoformat()
        
        print(f"\n--- Step 1: Upserting dummy point to guarantee '{FIELD_TO_INDEX}' exists ---")
        print(f"Dummy Point ID: {dummy_point_id}")
        print(f"Dummy Timestamp: {dummy_timestamp}")

        client.upsert(
            collection_name=QDRANT_COLLECTION_NAME,
            points=[
                models.PointStruct(
                    id=dummy_point_id,
                    # We need a vector, even if it's just zeros, as it's required by most collections.
                    # The size of the vector should match your collection's configuration.
                    # If you don't know the size, you can check your collection info. Let's assume a common size like 1.
                    # You might need to adjust this size based on your collection's vector params.
                    vector=[0.0] * 1024, 
                    payload={
                        "development_name": "DUMMY_POINT_FOR_INDEXING",
                        FIELD_TO_INDEX: dummy_timestamp
                    }
                )
            ],
            wait=True # Wait for the operation to complete
        )
        print("Dummy point upserted successfully.")

        # --- Step 2: Create the payload index ---
        print(f"\n--- Step 2: Attempting to create a '{FIELD_SCHEMA_TYPE}' index on field '{FIELD_TO_INDEX}' ---")
        
        client.create_payload_index(
            collection_name=QDRANT_COLLECTION_NAME,
            field_name=FIELD_TO_INDEX,
            field_schema=FIELD_SCHEMA_TYPE
        )
        
        print("\nSUCCESS! The index was created successfully.")
        print("The collection is now initialized for the orchestrator.")
        print("You can optionally delete the dummy point later if you wish, but it's harmless.")

    except Exception as e:
        # Provide more specific feedback if possible
        error_str = str(e)
        if "already exists" in error_str.lower():
            print(f"\nNOTE: The index on '{FIELD_TO_INDEX}' appears to already exist, which is great.")
            print("No further action is needed. Your collection is ready.")
        else:
            print(f"\nAn error occurred: {e}")
            print("Please check your vector size if you saw an error during the dummy point upsert.")


if __name__ == "__main__":
    initialize_collection_field_and_index()
