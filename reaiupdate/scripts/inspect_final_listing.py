import os
import json
import uuid
from dotenv import load_dotenv
from qdrant_client import QdrantClient

# --- Load Environment Variables ---
load_dotenv()
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

# --- Configuration ---
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"
DEVELOPMENT_NAME_TO_INSPECT = "Nodo"
SEO_LISTING_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.seolisting')

# --- Main Inspection Logic ---
def inspect_final_record(dev_name: str):
    """Fetches and prints the final generated listing."""
    point_id = str(uuid.uuid5(SEO_LISTING_NAMESPACE_UUID, dev_name.lower().strip()))
    print(f"--- Inspecting final record for '{dev_name}' (ID: {point_id}) in collection '{SEO_OPTIMIZED_LISTINGS_COLLECTION}' ---")

    try:
        client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=30)
        
        # Retrieve the point by its specific ID
        record = client.retrieve(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            ids=[point_id],
            with_payload=True
        )

        if not record:
            print(f"\nERROR: No record found with the ID '{point_id}'. The script may not have saved it correctly.")
            return

        payload = record[0].payload
        print("\n--- Found Final Record! Displaying Payload: ---")
        print(json.dumps(payload, indent=2))
        
        # --- Automated Sanity Check on Key Fields ---
        print("\n--- Running Automated Sanity Check on Final Data: ---")
        key_fields = ["q_price_usd_min", "bedrooms_min", "size_m2_min", "total_units_available"]
        errors_found = 0
        for field in key_fields:
            value = payload.get(field)
            if value is None:
                print(f"FAILED: Field '{field}' is missing.")
                errors_found += 1
            elif value == 0 or value == "N/A":
                 print(f"FAILED: Field '{field}' has a zero or N/A value ({value}).")
                 errors_found += 1
            else:
                 print(f"PASSED: Field '{field}' has a valid value: {value}")
        
        if errors_found == 0:
            print("\nSUCCESS: All key fields appear to be correct. The data in Qdrant is valid.")
        else:
            print("\nFAILURE: Key fields are incorrect in the final database record.")


    except Exception as e:
        print(f"\nAn error occurred: {e}")

if __name__ == '__main__':
    inspect_final_record(DEVELOPMENT_NAME_TO_INSPECT)
