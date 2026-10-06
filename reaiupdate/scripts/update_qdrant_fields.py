import os
import logging
from qdrant_client import QdrantClient
from qdrant_client.models import PointStruct

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    print("Warning: python-dotenv library not found. Assuming environment variables are set.")

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# --- QDRANT CONNECTION DETAILS ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

# --- SCRIPT SETTINGS ---
COLLECTIONS_TO_PROCESS = ["rivieramaya-reai", "seo_optimized_listings"]

# -----------------------------------------------------------------------------
# RULES CONFIGURATION
# -----------------------------------------------------------------------------
# Format:
# {
#     "filters": { "FIELD_TO_CHECK": "VALUE_TO_MATCH", ... },
#     "updates": { "FIELD_TO_UPDATE": "NEW_VALUE", ... }
# }
# -----------------------------------------------------------------------------
RULES = [
    # --- RULE SET 1: Cozumel Region Fixes ---
#    {
 #       "filters": {"city": "Bacalar", "region": "Beachfront"},
 #       "updates": {"region": "South Hotel Zone"}
 #   },
 #   {
 #       "filters": {"city": "Cozumel", "region": "Hotel Zone"},
 #       "updates": {"region": "North Hotel Zone"}
 #   },

    # --- RULE SET 2: Development Name Specific (Examples) ---
    
    # Example: If development is "Amora", force the region to "Region 15"
     {
         "filters": {"development_name": "Ceiba"},
         "updates": {"region": "Centro"}
     },
     {
         "filters": {"development_name": "Namaste"},
         "updates": {"region": "Centro"}
     },
     {
         "filters": {"development_name": "Aldea Mayab"},
         "updates": {"region": "Bacalar South"}
     },
     {
         "filters": {"development_name": "Blue Water"},
         "updates": {"region": "Bacalar North"}
     },
     {
         "filters": {"development_name": "Aldea Kalan"},
         "updates": {"region": "Bacalar South"}
     }

    # Example: If development is "Mayakoba", ensure City is Playa del Carmen and Region is Correct
    # {
    #     "filters": {"development_name": "Mayakoba"},
    #     "updates": {"city": "Playa del Carmen", "region": "Mayakoba Country Club"}
    # },

    # --- RULE SET 3: Fix Typos or Renaming ---
    
    # Example: Fix a typo in a city name
    # {
    #     "filters": {"city": "Cancunn"},
    #     "updates": {"city": "Cancun"}
    # },
]
# -----------------------------------------------------------------------------

def get_qdrant_client():
    """Establishes a connection to the Qdrant database."""
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set in your .env file.")
    logger.info("Connecting to Qdrant...")
    client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    logger.info("✅ Connection successful.")
    return client

def update_collection_fields(client: QdrantClient, collection_name: str):
    """
    Scans a collection and applies generic updates based on RULES.
    """
    logger.info(f"--- Starting process for collection: '{collection_name}' ---")
    
    updated_count = 0
    next_page_offset = None
    
    while True:
        try:
            # Scroll through points (limit increased for speed)
            records, next_page_offset = client.scroll(
                collection_name=collection_name,
                limit=300, 
                offset=next_page_offset,
                with_payload=True,
            )
            
            # Dictionary to group updates. 
            # Key: A tuple representation of the updates dict (so it's hashable).
            # Value: List of Point IDs.
            # Example: {(('region', 'NewRegion'),): ['id1', 'id2']}
            updates_to_batch = {}
            
            for record in records:
                payload = record.payload or {}
                
                for rule in RULES:
                    filters = rule.get("filters", {})
                    updates = rule.get("updates", {})

                    if not filters or not updates:
                        continue

                    # Check if the record matches ALL filters in this rule
                    is_match = True
                    for f_key, f_val in filters.items():
                        # Get value from payload, convert to string for safe comparison
                        payload_val = str(payload.get(f_key, "")).strip()
                        target_val = str(f_val).strip()
                        
                        if payload_val != target_val:
                            is_match = False
                            break
                    
                    if is_match:
                        # Create a hashable key from the updates dictionary
                        # We sort items to ensure {'a':1, 'b':2} matches {'b':2, 'a':1}
                        update_key = tuple(sorted(updates.items()))
                        
                        if update_key not in updates_to_batch:
                            updates_to_batch[update_key] = []
                        
                        updates_to_batch[update_key].append(record.id)
                        
                        logger.info(f"  ➡️  Match: ID {record.id} | Filters: {filters} -> Updating: {updates}")
                        
                        # Stop checking other rules for this specific point to avoid conflict? 
                        # Usually generic 'break' here is safer so we don't try to update the same point twice in one batch loop.
                        break 
            
            # Execute Batched Updates
            if updates_to_batch:
                total_in_batch = 0
                for update_items_tuple, point_ids in updates_to_batch.items():
                    # Convert tuple back to dictionary
                    payload_data = dict(update_items_tuple)
                    
                    client.set_payload(
                        collection_name=collection_name,
                        payload=payload_data,
                        points=point_ids,
                        wait=True # Wait ensures data consistency before next scroll
                    )
                    total_in_batch += len(point_ids)
                
                updated_count += total_in_batch
                logger.info(f"  ✅  Batch committed: {total_in_batch} points updated.")
            
            if next_page_offset is None:
                break
                
        except Exception as e:
            logger.error(f"❌ An error occurred while processing '{collection_name}': {e}")
            break
            
    logger.info(f"--- Finished '{collection_name}'. Total points updated: {updated_count} ---")


def main():
    """Main function to run the update script."""
    try:
        client = get_qdrant_client()
        for collection in COLLECTIONS_TO_PROCESS:
            update_collection_fields(client, collection)
        logger.info("\n🎉 All collections processed successfully!")
    except Exception as e:
        logger.error(f"❌ Script failed to run. Error: {e}")

if __name__ == "__main__":
    main()
