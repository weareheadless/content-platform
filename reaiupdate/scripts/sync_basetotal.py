"""
scripts/sync_basetotal.py — Scrape https://brokercenter.net/basetotal/ and create
tasks for new/changed developments.

Usage:
    python scripts/sync_basetotal.py          # normal run
    python scripts/sync_basetotal.py --dry-run  # preview only, no tasks created

Scheduled: weekly via cron (Monday 6 AM) or on-demand from app.py.
"""

import argparse
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# Add project root to path so we can import lib modules
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.task_queue import create_task, update_task_status, cleanup_old_tasks, make_slug, task_exists
from lib.registry import set_registry

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

BASE_URL = "https://brokercenter.net/basetotal/"
SNAPSHOT_PATH = "data/basetotal_snapshot.json"
DEV_DATA_DIR = "dev_data"
QDRANT_COLLECTION = "seo_optimized_listings"

# ── Delivery date parsing for priority ─────────────────────────────────────
# Spanish month abbreviations
MONTHS = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12,
}


def delivery_priority(delivery: str) -> int:
    """Return a priority score for a delivery date string.

    Higher = more urgent (newer developments to process first).
    - Future dates beyond current month → priority 5-10 (further out = higher)
    - Current month / Inmediata → priority 3
    - Past dates → priority 0 (lowest)
    """
    if not delivery:
        return 0

    d = delivery.strip().lower()
    if d == "inmediata":
        return 3

    now = datetime.now(timezone.utc)
    current_year = now.year
    current_month = now.month

    # Try "mmm-yyyy" format (e.g. "dic-2025", "ene-2027")
    m = re.match(r"([a-z]{3})-(\d{4})", d)
    if m:
        month_abbr, year_str = m.group(1), m.group(2)
        year = int(year_str)
        month = MONTHS.get(month_abbr, 1)
        if year > current_year or (year == current_year and month >= current_month):
            # Future or current month: higher dates = higher priority
            delta_months = (year - current_year) * 12 + (month - current_month)
            return min(10, 5 + delta_months // 3)  # every 3 months = +1 priority, cap at 10
        else:
            return 0  # past date

    # Try "yyyy" only (e.g. "2025", "2026")
    m = re.match(r"(\d{4})", d)
    if m:
        year = int(m.group(1))
        if year > current_year:
            delta_years = year - current_year
            return min(10, 5 + delta_years * 4)
        elif year == current_year:
            return 5
        else:
            return 0

    return 0


@dataclass
class BasetotalRow:
    location: str
    property_type: str
    name: str
    delivery: str
    zone: str
    marketer: str
    drive_url: str


def scrape_basetotal() -> list[BasetotalRow]:
    """Fetch the basetotal page and parse all rows from the HTML table."""
    logger.info("Fetching %s ...", BASE_URL)
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        }
        resp = requests.get(BASE_URL, headers=headers, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as e:
        logger.error("Failed to fetch basetotal page: %s", e)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table")
    if not table:
        logger.error("Could not find <table> on basetotal page")
        return []

    tbody = table.find("tbody")
    if not tbody:
        logger.error("Could not find <tbody> in basetotal table")
        return []

    rows: list[BasetotalRow] = []
    for tr in tbody.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 9:
            continue

        location = cells[0].get_text(strip=True)
        property_type = cells[1].get_text(strip=True)
        name = cells[2].get_text(strip=True)
        delivery = cells[3].get_text(strip=True)
        zone = cells[4].get_text(strip=True)
        marketer = cells[6].get_text(strip=True)
        drive_cell = cells[7]
        drive_link = drive_cell.find("a")
        raw_url = drive_link["href"].strip() if drive_link and drive_link.get("href") else ""
        # Only accept actual Google Drive links — skip WhatsApp, email, etc.
        drive_url = raw_url if raw_url.startswith("https://drive.google.com/") else ""

        rows.append(BasetotalRow(
            location=location,
            property_type=property_type,
            name=name,
            delivery=delivery,
            zone=zone,
            marketer=marketer,
            drive_url=drive_url,
        ))

    logger.info("Parsed %d rows from basetotal", len(rows))
    return rows


def load_snapshot() -> dict:
    """Load the previous basetotal snapshot, or return empty dict."""
    if os.path.exists(SNAPSHOT_PATH):
        try:
            with open(SNAPSHOT_PATH, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Could not load snapshot, starting fresh: %s", e)
    return {}


def save_snapshot(developments: dict):
    """Save the current scrape as a snapshot for next diff."""
    os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
    payload = {
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "total_rows": len(developments),
        "developments": developments,
    }
    with open(SNAPSHOT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    logger.info("Snapshot saved to %s (%d developments)", SNAPSHOT_PATH, len(developments))


def get_existing_dev_data_slugs() -> set[str]:
    """Return set of slugs from dev_data/*.json filenames."""
    slugs: set[str] = set()
    if not os.path.isdir(DEV_DATA_DIR):
        return slugs
    for fname in os.listdir(DEV_DATA_DIR):
        if fname.endswith(".json"):
            name = fname[:-5]  # strip .json
            slugs.add(make_slug(name))
    return slugs


def get_catalog_dev_names() -> set[str]:
    """Normalized names of developments known to the MCP catalog.

    Replaces the legacy Qdrant membership check (2026-10-06). The catalog is
    the same data source the MCP pipeline maintains, so this also removes the
    circular dependency on seo_optimized_listings.
    """
    if os.getenv("REAI_SOURCE", "sql").strip().lower() == "qdrant":
        return get_qdrant_dev_names()
    try:
        from lib.sql_source import catalog_dev_names
        names = {make_slug(name) for name in catalog_dev_names()}
        logger.info("Found %d development names in MCP catalog", len(names))
        return names
    except Exception as e:
        logger.warning("Could not read MCP catalog dev names (%s); falling back to Qdrant", e)
        return get_qdrant_dev_names()


def get_qdrant_dev_names() -> set[str]:
    """Legacy rollback path: names from Qdrant seo_optimized_listings."""
    names: set[str] = set()
    qdrant_url = os.getenv("QDRANT_URL")
    qdrant_api_key = os.getenv("QDRANT_API_KEY")
    if not qdrant_url or not qdrant_api_key:
        logger.warning("QDRANT_URL or QDRANT_API_KEY not set, skipping Qdrant check")
        return names

    try:
        from qdrant_client import QdrantClient
        client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
        points, _ = client.scroll(
            collection_name=QDRANT_COLLECTION,
            limit=10000,
            with_payload=True,
        )
        for p in points:
            dev_name = p.payload.get("development_name", "")
            if dev_name:
                names.add(make_slug(dev_name))
        logger.info("Found %d development names in Qdrant", len(names))
    except Exception as e:
        logger.warning("Could not fetch Qdrant dev names: %s", e)

    return names


def classify_and_create_tasks(
    rows: list[BasetotalRow],
    previous_snapshot: dict,
    existing_dev_data_slugs: set[str],
    qdrant_dev_names: set[str],
    dry_run: bool = False,
) -> tuple[dict, dict]:
    """Classify each basetotal row and create/update tasks.

    Returns (stats_dict, dev_dict_for_snapshot).
    """
    stats: dict[str, int] = {"new": 0, "update": 0, "current": 0, "pending": 0, "removed": 0, "first_seen": 0}
    previous_devs = previous_snapshot.get("developments", {})
    dev_dict: dict[str, dict] = {}

    for row in rows:
        slug = make_slug(row.name)
        is_first_seen = slug not in previous_devs and bool(previous_devs)  # only if we have a prior snapshot
        dev_dict[slug] = {
            "name": row.name,
            "location": row.location,
            "type": row.property_type,
            "delivery": row.delivery,
            "zone": row.zone,
            "marketer": row.marketer,
            "drive_url": row.drive_url,
        }

        # Write every discovered development to the registry (the new index.txt)
        if not dry_run:
            set_registry(row.name, row.drive_url)

        in_dev_data = slug in existing_dev_data_slugs
        in_qdrant = slug in qdrant_dev_names

        if not in_dev_data and not in_qdrant:
            # 🆕 Missing
            stats["new"] += 1
            if is_first_seen:
                stats["first_seen"] += 1

            # Priority: first-seen gets +5 boost, plus delivery-based priority
            base_prio = delivery_priority(row.delivery)
            prio = min(10, base_prio + (5 if is_first_seen else 0))

            if not dry_run:
                # Don't re-create tasks for already-processed/archived devs
                if task_exists("basetotal", "new_development", row.name):
                    logger.info("Task already exists for '%s' (any status). Skipping.", row.name)
                    stats["current"] += 1
                else:
                    create_task(
                        source="basetotal",
                        task_type="new_development",
                        listing=row.name,
                        summary=f"New on basetotal \u2014 {row.property_type} in {row.location}",
                        priority=prio,
                        details={
                            "basetotal_row": {
                                "location": row.location,
                                "type": row.property_type,
                                "name": row.name,
                                "delivery": row.delivery,
                                "zone": row.zone,
                                "marketer": row.marketer,
                            },
                            "drive_url": row.drive_url,
                            "existing_dev_data": False,
                            "in_qdrant": False,
                        },
                    )
        elif in_dev_data and not in_qdrant:
            # ⏳ Pending: dev_data ready, not yet ingested — no task needed
            stats["pending"] += 1
        elif in_dev_data and in_qdrant:
            # Compare with previous snapshot for changes
            old = previous_devs.get(slug)
            if old and (
                old.get("delivery") != row.delivery
                or old.get("zone") != row.zone
            ):
                # 🔄 Outdated
                stats["update"] += 1
                changes: dict[str, dict] = {}
                if old.get("delivery") != row.delivery:
                    changes["delivery"] = {"old": old.get("delivery"), "new": row.delivery}
                if old.get("zone") != row.zone:
                    changes["zone"] = {"old": old.get("zone"), "new": row.zone}
                if not dry_run:
                    if task_exists("basetotal", "update_development", row.name):
                        logger.info("Update task already exists for '%s'. Skipping.", row.name)
                    else:
                        create_task(
                            source="basetotal",
                            task_type="update_development",
                            listing=row.name,
                            summary=f"{row.name}: delivery/zone changed \u2014 review",
                            priority=delivery_priority(row.delivery),
                            details={
                                "changes": changes,
                                "drive_url": row.drive_url,
                                "dev_data_file": f"dev_data/{row.name.replace(' ', '_')}.json",
                            },
                        )
            else:
                # ✅ Current
                stats["current"] += 1
        else:
            # in_dev_data but slug not in basetotal rows → ⚠️ Removed (no task, manual)
            stats["removed"] += 1

    return stats, dev_dict


def main():
    parser = argparse.ArgumentParser(description="Sync developments from basetotal")
    parser.add_argument("--dry-run", action="store_true", help="Only print what would be done")
    args = parser.parse_args()

    load_dotenv()
    logger.info("Starting basetotal sync (dry_run=%s)", args.dry_run)

    rows = scrape_basetotal()
    if not rows:
        logger.error("No rows scraped, aborting")
        return

    previous_snapshot = load_snapshot()
    existing_slugs = get_existing_dev_data_slugs()
    catalog_names = get_catalog_dev_names()

    logger.info("Existing dev_data slugs: %d", len(existing_slugs))
    logger.info("MCP catalog dev names: %d", len(catalog_names))

    stats, dev_dict = classify_and_create_tasks(
        rows, previous_snapshot, existing_slugs, catalog_names,
        dry_run=args.dry_run,
    )

    logger.info("Classification results: %s", stats)

    if not args.dry_run:
        save_snapshot(dev_dict)
        # Maintenance: clean up old tasks
        deleted = cleanup_old_tasks(retention_days=90)
        logger.info("Cleanup: deleted %d old tasks", deleted)
    else:
        logger.info("Dry-run mode — no tasks created, no snapshot saved")

    # Print summary
    run_mode = "DRY RUN" if args.dry_run else "LIVE"
    print(f"\nBasetotal Sync Summary ({run_mode}):")
    print(f"  🆕  New (missing from dev_data):       {stats['new']}")
    if stats['first_seen']:
        print(f"  ✨  First seen (new to basetotal):     {stats['first_seen']}")
    print(f"  \U0001f504  Updated (delivery/zone changed):    {stats['update']}")
    print(f"  \u2705  Current (up-to-date):               {stats['current']}")
    print(f"  \u23f3  Pending (dev_data ready, no Qdrant): {stats['pending']}")
    print(f"  \u26a0\ufe0f  Removed (not on basetotal):         {stats['removed']}")


if __name__ == "__main__":
    main()
