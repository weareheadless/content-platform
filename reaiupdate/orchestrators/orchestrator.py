import os
import sys
import subprocess
import time
from datetime import datetime, timezone
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
import argparse
import logging

# --- Import from shared_quota.py ---

# ── Task queue reporting (used when triggered from app.py) ──
TASK_ID_ENV = "REAI_TASK_ID"
try:
    from lib.task_queue import update_task_status
except ImportError:
    def update_task_status(task_id, status, notes=None): return False  # fallback if task queue not available

# --- Shared Global Configuration ---
QDRANT_COLLECTION_NAME = "rivieramaya-reai"
LOG_DIRECTORY = "reai_orchestrator_logs"

PIPELINE_SCRIPTS = [
    "pipeline/dev_processor.py",
    "pipeline/price_updater.py",
    "pipeline/floorplan_mapper.py",
    "pipeline/standalone_enricher.py",
    "pipeline/image_processor.py",
    "seo/seo_listings_sync.py",
    "intelligence/generate_investment_brief.py",
    "webflow/webflow_sync.py",
    "intelligence/process_market_data.py",
    "webflow/wix_update.py",
    "webflow/webflow_translation_sync.py",
    "webflow/webflow_seo_fix.py",
]

def print_orchestrator_log(message):
    """Prints a timestamped message from the orchestrator, flushing immediately."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [ORCHESTRATOR] {message}", flush=True)

def get_qdrant_client():
    """Initializes and returns a Qdrant client using credentials from .env."""
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print_orchestrator_log("CRITICAL ERROR: QDRANT_URL or QDRANT_API_KEY is not set. Check .env file.")
        return None

    print_orchestrator_log("Attempting to connect to Qdrant...")
    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        client.get_collection(collection_name=QDRANT_COLLECTION_NAME)
        print_orchestrator_log("Successfully connected to Qdrant.")
        return client
    except Exception as e:
        print_orchestrator_log(f"CRITICAL ERROR: Failed to connect to Qdrant: {e}")
        return None

def get_next_development(client):
    """
    Fetches ALL points, ignoring quarantined ones, and finds the oldest one locally.
    This version corrects the timezone comparison error.
    """
    if not client:
        return None, None

    print_orchestrator_log("WORKAROUND: Fetching all points to sort locally...")
    try:
        all_points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION_NAME,
            limit=10000,
            with_payload=True,
        )
        print_orchestrator_log(f"Fetched {len(all_points)} points from the collection.")

        if not all_points:
            return None, None

        oldest_point = None
        oldest_timestamp = datetime.now(timezone.utc).replace(year=3000)
        unprocessed_candidate = None

        for point in all_points:
            point_payload = point.payload or {}
            dev_name = point_payload.get("development_name", f"ID_{point.id}")

            if point_payload.get("processing_status") == "quarantined_inconsistent_data":
                continue

            if "last_processed_timestamp" not in point_payload or point_payload.get("last_processed_timestamp") is None:
                print_orchestrator_log(f"High Priority: Found point '{dev_name}' with NO timestamp. Selecting it.")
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
                print_orchestrator_log(f"High Priority: Found point '{dev_name}' with an INVALID timestamp format ('{point_payload.get('last_processed_timestamp')}'). Selecting it to be fixed. Error: {e}")
                unprocessed_candidate = point
                break

        if unprocessed_candidate:
            oldest_point = unprocessed_candidate

        if oldest_point:
            development_name = oldest_point.payload.get("development_name", "Unknown Dev")
            point_id = oldest_point.id
            timestamp_str = oldest_point.payload.get("last_processed_timestamp", "NULL / Not Set")

            print_orchestrator_log(f"\n--- Local selection for next point ---")
            print_orchestrator_log(f"  Development Name: {development_name}")
            print_orchestrator_log(f"  Point ID: {point_id}")
            print_orchestrator_log(f"  Last Processed Timestamp: {timestamp_str}")
            print_orchestrator_log(f"----------------------------------------")
            return point_id, development_name

    except Exception as e:
        print_orchestrator_log(f"ERROR: A critical error occurred while fetching or sorting points: {e}")

    return None, None

def run_pipeline(development_name):
    """
    Runs the pipeline, redirecting each script's output to a unique log file.
    Reports progress via the task queue if triggered from app.py.
    """
    print_orchestrator_log(f"\n--- Starting pipeline for: {development_name} ---")

    os.makedirs(LOG_DIRECTORY, exist_ok=True)

    for i, script_name in enumerate(PIPELINE_SCRIPTS):
        safe_dev_name = "".join(c if c.isalnum() else "_" for c in development_name)
        timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        script_base = os.path.splitext(os.path.basename(script_name))[0]
        log_filename = f"{script_base}_{safe_dev_name}_{timestamp_str}.log"
        log_filepath = os.path.join(LOG_DIRECTORY, log_filename)

        # Report current step to task queue
        reai_task_id = os.environ.get(TASK_ID_ENV)
        step_num = i + 1
        total_steps = len(PIPELINE_SCRIPTS)
        if reai_task_id:
            update_task_status(reai_task_id, "in_progress",
                notes=f"Step {step_num}/{total_steps}: {script_name}")

        command_list = [
            sys.executable,
            "-u",
            script_name,
            "--development",
            development_name
        ]

        print_orchestrator_log(f"Executing script: {' '.join(command_list)}")
        print_orchestrator_log(f"Logging output to: {log_filepath}")
        print_orchestrator_log(f"To monitor live, run: tail -f {log_filepath}")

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
                print_orchestrator_log(f"ERROR: Script {script_name} exited with non-zero status code: {process.returncode}")
                print_orchestrator_log(f"Check the log file for details: {log_filepath}")
                if reai_task_id:
                    update_task_status(reai_task_id, "in_progress",
                        notes=f"FAILED at step {step_num}/{total_steps}: {script_name} \u2014 check log: {log_filename}")
                return False

            print_orchestrator_log(f"Successfully completed {script_name}. Log available at: {log_filepath}")

        except BaseException as e:
            # Catch BaseException (not just Exception) so that KeyboardInterrupt /
            # SystemExit — e.g. the process being killed mid-run — also clears the
            # task instead of leaving it stuck in "in_progress" forever.
            print_orchestrator_log(f"CRITICAL ERROR: An exception occurred while trying to run {script_name}: {e}")
            if reai_task_id:
                update_task_status(reai_task_id, "pending",
                    notes=f"INTERRUPTED at step {step_num}/{total_steps}: {script_name} \u2014 {e}")
            return False

    print_orchestrator_log(f"--- Pipeline completed successfully for: {development_name} ---")
    return True

def update_timestamp_by_id(client, point_id, development_name):
    """
    Updates the timestamp and status for a specific point using its ID.
    """
    if not client: return

    current_timestamp = datetime.now(timezone.utc).isoformat()
    print_orchestrator_log(f"Updating Point ID: {point_id} ({development_name}) with timestamp {current_timestamp}...")

    try:
        client.set_payload(
            collection_name=QDRANT_COLLECTION_NAME,
            payload={
                "last_processed_timestamp": current_timestamp,
                "processing_status": "processed_ok"
            },
            points=[point_id],
            wait=True
        )
        print_orchestrator_log(f"Qdrant: Successfully updated timestamp for point {point_id} ({development_name}).")
    except Exception as e:
        print_orchestrator_log(f"ERROR: An exception occurred during the timestamp update for point ID '{point_id}': {e}")

def quarantine_point_by_id(client, point_id, development_name):
    """
    Updates the payload for a specific point ID to mark it as quarantined.
    """
    if not client: return

    current_timestamp = datetime.now(timezone.utc).isoformat()
    print_orchestrator_log(f"QUARANTINE: Marking point ID {point_id} ({development_name}) as failed.")

    try:
        client.set_payload(
            collection_name=QDRANT_COLLECTION_NAME,
            payload={
                "last_processed_timestamp": current_timestamp,
                "processing_status": "quarantined_inconsistent_data"
            },
            points=[point_id],
            wait=True
        )
        print_orchestrator_log(f"Qdrant: Successfully quarantined point {point_id} ({development_name}). It will be skipped in future runs.")
    except Exception as e:
        print_orchestrator_log(f"ERROR: An exception occurred during the quarantine process for point ID '{point_id}': {e}")


def main():
    """Main orchestrator logic, now with argument parsing."""

    parser = argparse.ArgumentParser(description="REAI Update Orchestrator: runs continuously or for a single development.")
    parser.add_argument(
        "--development",
        type=str,
        help="Run the pipeline for a single specified development and then exit."
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

    print_orchestrator_log("REAI Update Orchestrator starting up...")
    load_dotenv()
    print_orchestrator_log("Environment variables loaded.")

    qdrant_client = get_qdrant_client()
    if not qdrant_client:
        return

    if args.development:
        # --- SINGLE-RUN MODE ---
        development_name = args.development
        print_orchestrator_log(f"SINGLE-RUN MODE: Targeting specific development: '{development_name}'")
        
        print_orchestrator_log("Checking for pre-existing point ID for the specified development...")
        original_point_id = None
        try:
            # Attempt to find the point before the run
            found_points, _ = qdrant_client.scroll(
                collection_name=QDRANT_COLLECTION_NAME,
                scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=development_name))]),
                limit=1
            )
            if found_points:
                original_point_id = found_points[0].id
                print_orchestrator_log(f"Found pre-existing Point ID: {original_point_id} for '{development_name}'.")
            else:
                # This is NOT an error. It just means the development is new.
                print_orchestrator_log(f"No pre-existing point found for '{development_name}'. Proceeding to create it.")

        except Exception as e:
            print_orchestrator_log(f"WARNING: An error occurred while searching for pre-existing point ID for '{development_name}': {e}")
            # We can still proceed, but we won't be able to clean up orphans if any exist.
            pass


        pipeline_successful = run_pipeline(development_name)

        # The rest of the logic remains the same...
        if pipeline_successful:
            print_orchestrator_log(f"Re-fetching point for '{development_name}' to get the current ID before updating.")
            try:
                found_points, _ = qdrant_client.scroll(
                    collection_name=QDRANT_COLLECTION_NAME,
                    scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=development_name))]),
                    limit=1,
                    with_payload=False
                )
                if found_points:
                    latest_point_id = found_points[0].id
                    print_orchestrator_log(f"Found latest Point ID: {latest_point_id}. Updating timestamp.")
                    update_timestamp_by_id(qdrant_client, latest_point_id, development_name)

                    # This orphan deletion logic now works correctly for both updated and new items
                    if original_point_id and original_point_id != latest_point_id:
                        print_orchestrator_log(f"New Point ID ({latest_point_id}) detected. Deleting original orphaned point: {original_point_id}")
                        try:
                            qdrant_client.delete(
                                collection_name=QDRANT_COLLECTION_NAME,
                                points_selector=models.PointIdsList(points=[original_point_id]),
                                wait=True
                            )
                            print_orchestrator_log(f"Successfully deleted orphaned point {original_point_id}.")
                        except Exception as delete_e:
                            print_orchestrator_log(f"ERROR: Failed to delete orphaned point {original_point_id}: {delete_e}")
                    
                else:
                    print_orchestrator_log(f"CRITICAL ERROR: Point for '{development_name}' disappeared after pipeline run. Cannot update timestamp.")
            except Exception as e:
                print_orchestrator_log(f"ERROR: Failed to re-fetch point ID for '{development_name}' after pipeline run: {e}")
        else:
            print_orchestrator_log(f"Pipeline for '{development_name}' reported a failure.")
            # Only quarantine if it existed before and failed.
            if original_point_id:
                quarantine_point_by_id(qdrant_client, original_point_id, development_name)
            else:
                print_orchestrator_log(f"Failure occurred on a new development '{development_name}'. Nothing to quarantine.")

        # ── Report back to task queue if triggered from app.py ──
        reai_task_id = os.environ.get(TASK_ID_ENV)
        if reai_task_id:
            if pipeline_successful:
                update_task_status(reai_task_id, "completed",
                    notes=f"{development_name}: ingestion complete \u2014 review before publishing")
            else:
                update_task_status(reai_task_id, "pending",
                    notes=f"{development_name}: ingestion failed \u2014 check logs for details")

        print_orchestrator_log("Single run complete. Orchestrator shutting down.")

    else:
        # --- CONTINUOUS MODE ---
        print_orchestrator_log("CONTINUOUS MODE: No specific development targeted. Starting main loop.")
        while True:

            point_id, development_name = get_next_development(qdrant_client)

            if development_name and point_id:
                pipeline_successful = run_pipeline(development_name)

                if pipeline_successful:
                    print_orchestrator_log(f"Re-fetching point for '{development_name}' to get the current ID before updating.")
                    try:
                        found_points, _ = qdrant_client.scroll(
                            collection_name=QDRANT_COLLECTION_NAME,
                            scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=development_name))]),
                            limit=1,
                            with_payload=False
                        )
                        if found_points:
                            latest_point_id = found_points[0].id
                            print_orchestrator_log(f"Found latest Point ID: {latest_point_id}. Updating timestamp.")
                            update_timestamp_by_id(qdrant_client, latest_point_id, development_name)

                            # --- FIX START: EXPLICITLY DELETE THE OLD POINT IF ID CHANGED ---
                            if point_id != latest_point_id:
                                print_orchestrator_log(f"New Point ID ({latest_point_id}) detected. Deleting original orphaned point: {point_id}")
                                try:
                                    qdrant_client.delete(
                                        collection_name=QDRANT_COLLECTION_NAME,
                                        points_selector=models.PointIdsList(points=[point_id]),
                                        wait=True
                                    )
                                    print_orchestrator_log(f"Successfully deleted orphaned point {point_id}.")
                                except Exception as delete_e:
                                    print_orchestrator_log(f"ERROR: Failed to delete orphaned point {point_id}: {delete_e}")
                            # --- FIX END ---
                                    
                        else:
                            print_orchestrator_log(f"CRITICAL ERROR: Point for '{development_name}' disappeared after pipeline run. Cannot update timestamp.")
                    except Exception as e:
                        print_orchestrator_log(f"ERROR: Failed to re-fetch point ID for '{development_name}' after pipeline run: {e}")

                    print_orchestrator_log("Moving to the next development after a brief pause.")
                    time.sleep(5)
                else:
                    print_orchestrator_log(f"Pipeline for '{development_name}' reported a failure due to inconsistent data.")
                    print_orchestrator_log("Quarantining this development and moving immediately to the next one.")
                    quarantine_point_by_id(qdrant_client, point_id, development_name)
                    time.sleep(5)
            else:
                print_orchestrator_log("\nNo processable developments found. Waiting for 1 hour.")
                time.sleep(3600)

if __name__ == "__main__":
    main()
