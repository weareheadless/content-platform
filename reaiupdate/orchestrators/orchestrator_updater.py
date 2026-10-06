import os
import subprocess
import time
from datetime import datetime, timezone
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
import logging

# --- Shared Global Configuration ---
# The primary collection where processing state is stored
QDRANT_MAIN_COLLECTION = "rivieramaya-reai"
# The collection we check to see WHICH developments are eligible for this update
QDRANT_SEO_COLLECTION = "seo_optimized_listings"
LOG_DIRECTORY = "reai_updater_logs"

# --- The specific pipeline for this updater script ---
UPDATER_PIPELINE_SCRIPTS = [
    "seo_listings_sync.py",
    "webflow_sync.py",
]

def print_orchestrator_log(message):
    """Prints a timestamped message from the orchestrator, flushing immediately."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [UPDATER ORCHESTRATOR] {message}", flush=True)

def get_qdrant_client():
    """Initializes and returns a Qdrant client using credentials from .env."""
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print_orchestrator_log("CRITICAL ERROR: QDRANT_URL or QDRANT_API_KEY is not set.")
        return None

    print_orchestrator_log("Attempting to connect to Qdrant...")
    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        # Verify connection by checking for the main collection
        client.get_collection(collection_name=QDRANT_MAIN_COLLECTION)
        print_orchestrator_log("Successfully connected to Qdrant.")
        return client
    except Exception as e:
        print_orchestrator_log(f"CRITICAL ERROR: Failed to connect to Qdrant: {e}")
        return None

def get_eligible_developments(client):
    """
    Fetches ALL eligible developments from the SEO collection.
    An eligible development must have a 'development_name' and a valid 'webflow_item_id'.
    """
    if not client:
        return set()

    QDRANT_SEO_COLLECTION = "seo_optimized_listings"

    print_orchestrator_log(f"Finding eligible developments from '{QDRANT_SEO_COLLECTION}'...")
    eligible_dev_names = set()
    try:
        # Scroll through all points in the collection using a high limit to ensure we get everything.
        all_points, _ = client.scroll(
            collection_name=QDRANT_SEO_COLLECTION,
            limit=10000,  # Use a high limit to fetch all documents
            with_payload=True
        )

        for point in all_points:
            payload = point.payload
            if payload:
                dev_name = payload.get("development_name")
                webflow_id = payload.get("webflow_item_id")

                # The core eligibility check
                if dev_name and isinstance(webflow_id, str) and webflow_id.strip():
                    eligible_dev_names.add(dev_name)

        print_orchestrator_log(f"Found {len(eligible_dev_names)} unique developments eligible for update.")
        return eligible_dev_names

    except Exception as e:
        print_orchestrator_log(f"ERROR: Could not fetch eligible developments: {e}")
        return set()






def get_next_development_to_update(client, eligible_dev_names):
    """
    Finds the oldest-processed development from within the eligible set.
    This reuses the exact same logic as the original orchestrator.
    """
    if not client or not eligible_dev_names:
        return None, None

    print_orchestrator_log("Searching for the least-recently updated development from the eligible pool...")
    try:
        # Fetch all points from the main collection that are in our eligible list
        eligible_points, _ = client.scroll(
            collection_name=QDRANT_MAIN_COLLECTION,
            limit=10000,
            with_payload=True,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="development_name",
                        match=models.MatchAny(any=list(eligible_dev_names))
                    )
                ]
            )
        )

        if not eligible_points:
            return None, None

        oldest_point = None
        oldest_timestamp = datetime.now(timezone.utc).replace(year=3000)
        unprocessed_candidate = None

        # --- This logic block is identical to the original orchestrator ---
        for point in eligible_points:
            point_payload = point.payload or {}
            dev_name = point_payload.get("development_name", f"ID_{point.id}")

            if "last_processed_timestamp" not in point_payload or point_payload.get("last_processed_timestamp") is None:
                print_orchestrator_log(f"High Priority: Found '{dev_name}' with NO timestamp. Selecting it.")
                unprocessed_candidate = point
                break

            try:
                ts_str = point_payload["last_processed_timestamp"]
                if ts_str.endswith('Z'):
                    ts_str = ts_str[:-1] + '+00:00'
                current_timestamp = datetime.fromisoformat(ts_str)

                if current_timestamp.tzinfo is None:
                    current_timestamp = current_timestamp.replace(tzinfo=timezone.utc)

                if current_timestamp < oldest_timestamp:
                    oldest_timestamp = current_timestamp
                    oldest_point = point
            except (ValueError, TypeError) as e:
                print_orchestrator_log(f"High Priority: Found '{dev_name}' with an INVALID timestamp. Selecting it. Error: {e}")
                unprocessed_candidate = point
                break
        # --- End of identical logic block ---

        final_point = unprocessed_candidate or oldest_point

        if final_point:
            dev_name = final_point.payload.get("development_name", "Unknown Dev")
            point_id = final_point.id
            timestamp_str = final_point.payload.get("last_processed_timestamp", "NULL / Not Set")
            print_orchestrator_log(f"Selected for update: '{dev_name}' (Last Processed: {timestamp_str})")
            return point_id, dev_name

    except Exception as e:
        print_orchestrator_log(f"ERROR: A critical error occurred while finding the next development: {e}")

    return None, None


def run_update_pipeline(development_name):
    """
    Runs the streamlined update pipeline.
    """
    print_orchestrator_log(f"\n--- Starting update pipeline for: {development_name} ---")
    os.makedirs(LOG_DIRECTORY, exist_ok=True)

    for script_name in UPDATER_PIPELINE_SCRIPTS:
        safe_dev_name = "".join(c if c.isalnum() else "_" for c in development_name)
        timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        log_filename = f"{script_name.replace('.py', '')}_{safe_dev_name}_{timestamp_str}.log"
        log_filepath = os.path.join(LOG_DIRECTORY, log_filename)
        command_list = ["python3", "-u", script_name, "--development", development_name]

        print_orchestrator_log(f"Executing: {' '.join(command_list)}")
        try:
            with open(log_filepath, 'w') as log_file:
                process = subprocess.Popen(
                    command_list,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    env=os.environ
                )
            process.wait()
            if process.returncode != 0:
                print_orchestrator_log(f"ERROR: Script {script_name} failed for '{development_name}'. See log: {log_filepath}")
                return False
            print_orchestrator_log(f"Success: {script_name} for '{development_name}'.")
        except Exception as e:
            print_orchestrator_log(f"CRITICAL ERROR running {script_name}: {e}")
            return False

    print_orchestrator_log(f"--- Update pipeline completed successfully for: {development_name} ---")
    return True

def update_timestamp_by_id(client, point_id, development_name):
    """
    Updates the 'last_processed_timestamp' for a specific point using its ID.
    This is identical to the original function.
    """
    if not client: return

    current_timestamp = datetime.now(timezone.utc).isoformat()
    print_orchestrator_log(f"Updating '{development_name}' (ID: {point_id}) with timestamp {current_timestamp}...")
    try:
        client.set_payload(
            collection_name=QDRANT_MAIN_COLLECTION,
            payload={"last_processed_timestamp": current_timestamp},
            points=[point_id],
            wait=True
        )
        print_orchestrator_log("Qdrant: Successfully updated timestamp.")
    except Exception as e:
        print_orchestrator_log(f"ERROR: Failed to update timestamp for point ID '{point_id}': {e}")


def main():
    """Main updater orchestrator logic."""
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    print_orchestrator_log("REAI Updater Orchestrator starting up...")
    load_dotenv()
    print_orchestrator_log("Environment variables loaded.")

    qdrant_client = get_qdrant_client()
    if not qdrant_client:
        return

    print_orchestrator_log("CONTINUOUS MODE: Starting main update loop.")
    while True:
        # Step 1: Get the fresh list of all developments that can be updated.
        eligible_devs = get_eligible_developments(qdrant_client)

        if eligible_devs:
            # Step 2: Find the single next development to process from the eligible pool.
            point_id, development_name = get_next_development_to_update(qdrant_client, eligible_devs)

            if development_name and point_id:
                # Step 3: Run the pipeline for that development.
                pipeline_successful = run_update_pipeline(development_name)

                if pipeline_successful:
                    # Step 4: Update its timestamp so it becomes the most recently processed.
                    update_timestamp_by_id(qdrant_client, point_id, development_name)
                else:
                    print_orchestrator_log(f"Pipeline failed for '{development_name}'. It will be retried in a future cycle. Moving on.")
                
                print_orchestrator_log("Pausing briefly before checking for the next development.")
                time.sleep(10) # Pause between updates
            else:
                # This case means all eligible developments have been processed recently.
                wait_minutes = 60
                print_orchestrator_log(f"\nAll eligible developments are up-to-date. Waiting for {wait_minutes} minutes.")
                time.sleep(wait_minutes * 60)
        else:
            # This case means no developments with a webflow_item_id were found at all.
            wait_minutes = 60
            print_orchestrator_log(f"\nNo eligible developments found. Waiting for {wait_minutes} minutes.")
            time.sleep(wait_minutes * 60)

if __name__ == "__main__":
    main()
