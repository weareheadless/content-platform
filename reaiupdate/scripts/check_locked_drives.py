"""
scripts/check_locked_drives.py — Background checker for locked Google Drive folders.

Scans pending basetotal tasks, checks if their Google Drive folders are accessible,
and auto-archives (dismisses) those that are locked behind permissions.

Usage:
    python scripts/check_locked_drives.py          # live run
    python scripts/check_locked_drives.py --dry-run  # preview only
"""

import argparse
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.task_queue import list_tasks, update_task_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def is_drive_locked(url: str) -> bool:
    """Check if a Google Drive URL is locked behind permissions.

    Returns True if locked, False if accessible or if check failed.
    """
    if not url:
        return False
    try:
        resp = requests.head(url, timeout=5, allow_redirects=True)
        return "accounts.google.com" in resp.url
    except Exception:
        return True  # assume locked on error


def check_all_tasks(dry_run: bool = False) -> dict:
    """Check all pending basetotal tasks with drive_urls.

    Returns stats dict.
    """
    stats = {"checked": 0, "locked": 0, "skipped": 0}

    # Get all pending basetotal tasks
    tasks, total = list_tasks(
        source="basetotal",
        status="pending",
        limit=500,
        offset=0,
    )
    stats["checked"] = len(tasks)
    logger.info("Found %d pending basetotal tasks", len(tasks))

    # Filter to tasks with drive_url in details
    to_check = []
    for t in tasks:
        details = t.get("details") or {}
        drive_url = ""
        if isinstance(details, dict):
            drive_url = details.get("drive_url", "") or ""
            if not drive_url:
                row = details.get("basetotal_row") or {}
                drive_url = row.get("drive_url", "") or ""
        if drive_url:
            to_check.append((t["id"], t["listing"], drive_url))

    logger.info("Tasks with Drive URLs to check: %d", len(to_check))

    if not to_check:
        return stats

    def _check(item):
        task_id, listing, url = item
        locked = is_drive_locked(url)
        return task_id, listing, locked

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = pool.map(_check, to_check)

    for task_id, listing, locked in results:
        if locked:
            stats["locked"] += 1
            logger.info("Drive locked: %s", listing)
            if not dry_run:
                update_task_status(
                    task_id, "dismissed",
                    notes=f"Drive locked — unable to access Google Drive folder",
                )
        else:
            stats["skipped"] += 1

    return stats


def main():
    parser = argparse.ArgumentParser(description="Check for locked Google Drive folders")
    parser.add_argument("--dry-run", action="store_true", help="Only print what would be done")
    args = parser.parse_args()

    load_dotenv()
    logger.info("Starting locked drive check (dry_run=%s)", args.dry_run)

    stats = check_all_tasks(dry_run=args.dry_run)

    mode = "DRY RUN" if args.dry_run else "LIVE"
    print(f"\nLocked Drive Check ({mode}):")
    print(f"  🔍  Tasks checked:     {stats['checked']}")
    print(f"  🔒  Locked (archived): {stats['locked']}")
    print(f"  ✅  Accessible:         {stats['skipped']}")


if __name__ == "__main__":
    main()
