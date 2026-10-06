import os
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from collections import defaultdict
import argparse

# --- Configuration ---
# The collection to scan for duplicates.
QDRANT_COLLECTION_NAME = "rivieramaya-reai"
# The field that, if present, marks a point for deletion.
DELETION_MARKER_FIELD = "price_category_estimate"

def print_message(message, level="INFO"):
    """Prints a formatted message."""
    print(f"[{level}] {message}")

def main():
    """
    Finds duplicate development points and removes the one containing the DELETION_MARKER_FIELD.
    """
    parser = argparse.ArgumentParser(
        description="A script to clean up duplicate records in Qdrant based on a specific field.",
        formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="""CRITICAL: If this flag is provided, the script will permanently delete the identified old records.
Without this flag, it will only perform a 'dry run' and report its plan."""
    )
    args = parser.parse_args()

    print_message("--- Qdrant Duplicate Cleanup Tool (by Field Marker) ---")
    print_message(f"Field Marker for Deletion: '{DELETION_MARKER_FIELD}'")
    if not args.confirm:
        print_message("RUNNING IN DRY RUN MODE. No data will be deleted.", "WARNING")
    else:
        print_message("CONFIRMATION FLAG DETECTED. The script is armed to delete data.", "DANGER")

    # --- Load Environment & Connect to Qdrant ---
    load_dotenv()
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")

    if not qdrant_url or not qdrant_api_key:
        print_message("QDRANT_URL or QDRANT_API_KEY is not set.", "ERROR")
        return

    try:
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        print_message("Successfully connected to Qdrant.")
    except Exception as e:
        print_message(f"Failed to connect to Qdrant: {e}", "ERROR")
        return

    # --- 1. Fetch all points and group them by name ---
    try:
        print_message("Fetching all points from the collection...")
        all_points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION_NAME,
            limit=50000,
            with_payload=["development_name", DELETION_MARKER_FIELD]
        )
        print_message(f"Successfully fetched {len(all_points)} total points.")

        points_by_name = defaultdict(list)
        for point in all_points:
            if point.payload and point.payload.get("development_name"):
                points_by_name[point.payload.get("development_name")].append(point)

    except Exception as e:
        print_message(f"An error occurred while fetching points: {e}", "ERROR")
        return

    # --- 2. Analyze groups to identify points to keep and delete ---
    ids_to_delete = []
    detailed_report_data = []

    print_message("Analyzing points to find duplicates and identify old records...")
    for name, points_in_group in points_by_name.items():
        if len(points_in_group) <= 1:
            continue

        points_with_field = []
        points_without_field = []

        for point in points_in_group:
            if DELETION_MARKER_FIELD in point.payload:
                points_with_field.append(point)
            else:
                points_without_field.append(point)
        
        # --- Apply Safety Logic ---
        # Ideal case: one "new" point and one or more "old" points.
        if len(points_without_field) == 1 and len(points_with_field) >= 1:
            point_to_keep = points_without_field[0]
            group_report = {
                "name": name,
                "kept_id": point_to_keep.id,
                "to_delete": []
            }
            for point_to_remove in points_with_field:
                ids_to_delete.append(point_to_remove.id)
                group_report["to_delete"].append({"id": point_to_remove.id})
            detailed_report_data.append(group_report)
        else:
            # Any other case is ambiguous and requires manual review.
            print_message(f"Skipping group '{name}' due to ambiguous state. (Found {len(points_with_field)} old records and {len(points_without_field)} new records). Manual review required.", "WARNING")

    # --- 3. Report findings ---
    print_message("\n--- Analysis Complete ---")

    if not ids_to_delete:
        print_message("✅ No duplicate records fitting the cleanup criteria were found.", "INFO")
        return

    print_message("\n--- Detailed Deletion Plan ---")
    for report in sorted(detailed_report_data, key=lambda x: x['name']):
        print(f"\nDevelopment: '{report['name']}'")
        print(f"  [KEEPING]  Point ID: {report['kept_id']} (This point does NOT have the '{DELETION_MARKER_FIELD}' field)")
        for item in report['to_delete']:
            print(f"  [DELETING] Point ID: {item['id']} (This point HAS the '{DELETION_MARKER_FIELD}' field)")
    print("\n----------------------------------")

    print_message(f"Found {len(detailed_report_data)} development(s) with a clear old/new duplicate pair.", "RESULT")
    print_message(f"A total of {len(ids_to_delete)} old records have been marked for deletion.", "RESULT")
    
    if not args.confirm:
        print_message("\nThis was a dry run. To permanently delete these records, run the script again with the --confirm flag:", "ACTION")
        print_message("python3 cleanup_by_field.py --confirm", "ACTION") # <-- Remember to use your actual filename
        return

    # --- 4. Execute deletion if confirmed ---
    print_message("\nFinal confirmation required before permanent deletion.", "DANGER")
    user_input = input(f"Type 'DELETE' to permanently remove {len(ids_to_delete)} records: ")

    if user_input == "DELETE":
        print_message("User confirmed. Proceeding with deletion...", "INFO")
        try:
            client.delete(
                collection_name=QDRANT_COLLECTION_NAME,
                points_selector=models.PointIdsList(points=ids_to_delete),
                wait=True
            )
            print_message(f"✅ Successfully deleted {len(ids_to_delete)} old records.", "SUCCESS")
        except Exception as e:
            print_message(f"An error occurred during deletion: {e}", "ERROR")
    else:
        print_message("Deletion cancelled. No changes were made.", "INFO")

if __name__ == "__main__":
    main()
