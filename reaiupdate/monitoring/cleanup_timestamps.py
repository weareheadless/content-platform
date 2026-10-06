import os
from datetime import datetime, timezone
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

# --- Configuration ---
QDRANT_COLLECTION_NAME = "rivieramaya-reai" # Use the same collection name

def print_cleanup_log(message):
    """Prints a timestamped message for the cleanup script."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [CLEANUP] {message}", flush=True)

def get_qdrant_client():
    """Initializes and returns a Qdrant client using credentials from .env."""
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print_cleanup_log("CRITICAL ERROR: QDRANT_URL or QDRANT_API_KEY is not set. Check .env file.")
        return None

    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        client.get_collection(collection_name=QDRANT_COLLECTION_NAME)
        print_cleanup_log("Successfully connected to Qdrant.")
        return client
    except Exception as e:
        print_cleanup_log(f"CRITICAL ERROR: Failed to connect to Qdrant: {e}")
        return None

def main():
    """Main cleanup script logic."""
    print_cleanup_log("Starting timestamp cleanup process...")
    load_dotenv()
    print_cleanup_log("Environment variables loaded.")

    client = get_qdrant_client()
    if not client:
        return

    points_to_fix = []
    
    print_cleanup_log(f"Fetching all points from collection '{QDRANT_COLLECTION_NAME}'...")
    try:
        all_points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION_NAME,
            limit=10000, # Adjust if you have more than 10,000 points
            with_payload=True,
        )
    except Exception as e:
        print_cleanup_log(f"ERROR: Could not fetch points from Qdrant: {e}")
        return

    print_cleanup_log(f"Found {len(all_points)} total points. Analyzing timestamps...")

    for point in all_points:
        payload = point.payload or {}
        ts_str = payload.get("last_processed_timestamp")

        if isinstance(ts_str, str) and len(ts_str) > 0:
            # Check if the timestamp is naive (lacks 'Z' or a timezone offset like +XX:XX)
            if not ts_str.endswith('Z') and '+' not in ts_str[-6:] and '-' not in ts_str[-6:]:
                dev_name = payload.get("development_name", f"ID_{point.id}")
                print_cleanup_log(f"  -> Found naive timestamp for '{dev_name}': {ts_str}")
                points_to_fix.append(point.id)
    
    if not points_to_fix:
        print_cleanup_log("\nAnalysis complete. No naive timestamps found. Your database is clean!")
        return

    print_cleanup_log(f"\nFound {len(points_to_fix)} points with naive timestamps that need to be fixed.")
    
    # IMPORTANT: We set a NEW, CURRENT timestamp for all of them.
    # This ensures they will be re-processed by the orchestrator in due course,
    # but without causing the timezone comparison error.
    new_timestamp = datetime.now(timezone.utc).isoformat()
    
    print_cleanup_log(f"Updating all {len(points_to_fix)} points with the new timestamp: {new_timestamp}")
    
    try:
        client.set_payload(
            collection_name=QDRANT_COLLECTION_NAME,
            payload={"last_processed_timestamp": new_timestamp},
            points=points_to_fix,
            wait=True
        )
        print_cleanup_log("Successfully updated all identified points!")
        print_cleanup_log("The main orchestrator should now function correctly.")
    except Exception as e:
        print_cleanup_log(f"CRITICAL ERROR: Failed to update payloads in Qdrant: {e}")

if __name__ == "__main__":
    # --- SAFETY WARNING ---
    # It is highly recommended to take a snapshot or backup of your Qdrant collection
    # before running a bulk update script like this.
    print("-----------------------------------------------------------------")
    print("WARNING: This script will modify data in your Qdrant database.")
    print(f"It will update the 'last_processed_timestamp' for points in the '{QDRANT_COLLECTION_NAME}' collection.")
    print("It is strongly advised to backup your collection first.")
    print("-----------------------------------------------------------------")
    
    # Uncomment the line below to run the script
    # main()
    
    # Or provide user confirmation
    user_input = input("Type 'yes' to proceed with the cleanup: ")
    if user_input.lower() == 'yes':
        main()
    else:
        print("Cleanup cancelled by user.")
