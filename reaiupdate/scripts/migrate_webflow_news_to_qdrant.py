#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
One-time migration: Webflow Marketing/Pulse collection → Qdrant development_events

Reads ALL existing news items from the Webflow Marketing collection and writes
them into Qdrant's development_events collection using the same schema as
lib/news_store.py.

Usage:
    cd /REAIupdate
    reai-venv/bin/python scripts/migrate_webflow_news_to_qdrant.py
"""

import os
import sys
import json
import logging
import re
import uuid
import requests
from datetime import datetime, timezone
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from lib.qdrant_utils import setup_all_collections
from lib.news_store import ensure_timestamp_index

load_dotenv()

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger("migrate_news")

# ── Config ──────────────────────────────────────────────────────────────────
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_MARKETING_COLLECTION_ID = os.getenv("WEBFLOW_MARKETING_COLLECTION_ID")
WEBFLOW_CITIES_COLLECTION_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
EVENTS_COLLECTION = os.getenv("EVENTS_COLLECTION", "development_events")
DUMMY_VECTOR = [0.0] * 1024

WEBFLOW_API_BASE = "https://api.webflow.com/v2"


def fetch_all_webflow_items(collection_id: str) -> list:
    """Fetch ALL items from a Webflow collection (paginated)."""
    headers = {
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept-version": "1.0.0",
    }
    all_items = []
    offset = 0
    page = 1

    while True:
        url = f"{WEBFLOW_API_BASE}/collections/{collection_id}/items"
        logger.info(f"  Fetching page {page} (offset={offset})...")
        try:
            r = requests.get(url, headers=headers, params={"offset": offset, "limit": 100})
            r.raise_for_status()
            data = r.json()
            items = data.get("items", [])
            if not items:
                break
            all_items.extend(items)
            logger.info(f"  → Got {len(items)} items (total: {len(all_items)})")
            if len(items) < 100:
                break
            offset += 100
            page += 1
        except Exception as e:
            logger.error(f"Failed to fetch page {page}: {e}")
            break

    return all_items


def build_name_lookup(items: list) -> dict:
    """Build item_id → name mapping from a Webflow collection."""
    lookup = {}
    for item in items:
        item_id = item.get("id")
        field_data = item.get("fieldData", {})
        name = field_data.get("name", "")
        if item_id and name:
            lookup[item_id] = name.strip()
    return lookup


def extract_dev_name_from_title(name: str) -> str:
    """Extract development name from a news item title like 'Maia: Construction Update (Jul 23)'."""
    if not name:
        return ""
    # Try to split on colon
    parts = name.split(":")
    if len(parts) >= 1:
        return parts[0].strip()
    return name.strip()


def extract_date_from_slug_or_title(slug: str, name: str, fallback_date: str) -> str:
    """Extract real news date from slug (YYYY-MM-DD) or title (Mon DD), fallback to Webflow date."""
    # Try slug: "maia-construction-update-2026-07-23" → 2026-07-23
    m = re.search(r'(\d{4}-\d{2}-\d{2})', slug)
    if m:
        return m.group(1) + "T12:00:00+00:00"

    # Try title: "Ikuku Inventory Update: May 08" → May 08, 2026
    months = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,
              "jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12}
    m = re.search(r'(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{2})', name, re.IGNORECASE)
    if m:
        month = months[m.group(1).lower()]
        day = int(m.group(2))
        return f"2026-{month:02d}-{day:02d}T12:00:00+00:00"

    # Fallback to Webflow date
    if fallback_date and fallback_date != "1970-01-01T00:00:00Z":
        return fallback_date
    return datetime.now(timezone.utc).isoformat()
    """Extract category from a news item title."""
    if not name:
        return "General"
    parts = name.split(":")
    if len(parts) >= 2:
        cat_part = parts[1].strip()
        # Remove date suffix like "(Jul 23)"
        cat_part = re.sub(r'\s*\([^)]*\)\s*', '', cat_part).strip()
        return cat_part
    return "General"


def migrate_webflow_to_qdrant(dry_run: bool = False, limit: int = 0):
    """Main migration function."""
    logger.info("=" * 60)
    logger.info("Webflow Marketing → Qdrant development_events Migration")
    logger.info("=" * 60)

    # 1. Connect to Qdrant
    if not QDRANT_URL:
        logger.error("QDRANT_URL not set. Check your .env file.")
        sys.exit(1)

    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    setup_all_collections(qc)
    ensure_timestamp_index(qc)

    # 2. Fetch all items from Webflow
    logger.info(f"\n📥 Fetching all items from Webflow collection {WEBFLOW_MARKETING_COLLECTION_ID}...")
    pulse_items = fetch_all_webflow_items(WEBFLOW_MARKETING_COLLECTION_ID)
    if limit and limit > 0:
        pulse_items = pulse_items[:limit]
        logger.info(f"Limited to {limit} items (--limit flag)")
    logger.info(f"Total Webflow pulse items to migrate: {len(pulse_items)}")

    if not pulse_items:
        logger.warning("No items found in Webflow. Nothing to migrate.")
        return

    # 3. Build lookups from Webflow reference collections
    logger.info(f"\n🏙️  Building city lookup from Webflow Cities collection...")
    city_lookup = build_name_lookup(fetch_all_webflow_items(WEBFLOW_CITIES_COLLECTION_ID))
    logger.info(f"  → {len(city_lookup)} cities")

    logger.info(f"\n🏗️  Building dev lookup from Webflow Developments collection...")
    dev_collection_id = os.getenv("WEBFLOW_COLLECTION_ID")
    dev_lookup = build_name_lookup(fetch_all_webflow_items(dev_collection_id))
    logger.info(f"  → {len(dev_lookup)} developments")

    # 4. Transform and upsert
    logger.info(f"\n📤 Migrating items to Qdrant {EVENTS_COLLECTION}...")
    migrated = 0
    skipped = 0
    errors = 0

    for item in pulse_items:
        try:
            field_data = item.get("fieldData", {})
            name = field_data.get("name", "")
            slug = field_data.get("slug", "")
            twitter_summary = field_data.get("twitter-summary", "") or ""
            html_body = field_data.get("post-content", "") or ""
            main_image = field_data.get("main-image", "") or ""
            image_alt = field_data.get("image-alt-text", "") or ""
            category = field_data.get("category", "") or extract_category_from_title(name)
            pdf_url = field_data.get("document-link", "") or ""
            gallery = field_data.get("gallery", []) or []

            # City resolution
            city_ref = field_data.get("city", "")
            city_name = "Riviera Maya"
            if city_ref and city_ref in city_lookup:
                city_name = city_lookup[city_ref]
            elif isinstance(city_ref, str) and city_ref and not city_ref.startswith("6"):
                # Might be a plain string city name
                city_name = city_ref

            # Development: resolve from Webflow ItemRef (accurate) or fall back to title
            dev_ref = field_data.get("development", "")
            dev_name = dev_lookup.get(dev_ref, "") if dev_ref else ""
            if not dev_name:
                dev_name = extract_dev_name_from_title(name)  # fallback for items without reference

            # Date: extract real date from slug/title
            raw_date = item.get("lastPublished") or item.get("createdOn") or ""
            date_str = extract_date_from_slug_or_title(slug, name, raw_date)

            property_url = ""

            if dry_run:
                logger.info(f"  [DRY RUN] Would migrate: {name[:80]}")
            else:
                point_id = str(uuid.uuid4())
                payload = {
                    "development_name": dev_name,
                    "city": city_name,
                    "category": category,
                    "short_title": name,
                    "twitter_summary": twitter_summary,
                    "html_body": html_body,
                    "main_image": main_image,
                    "image_alt": image_alt,
                    "gallery": gallery,
                    "pdf_url": pdf_url,
                    "property_url": property_url,
                    "slug": slug,
                    "timestamp": date_str,
                    "_migrated_from_webflow": True,
                }

                qc.upsert(
                    collection_name=EVENTS_COLLECTION,
                    points=[
                        models.PointStruct(
                            id=point_id,
                            vector={"default": DUMMY_VECTOR},
                            payload=payload,
                        )
                    ],
                )
                migrated += 1

        except Exception as e:
            logger.error(f"Failed to migrate item '{item.get('id', '?')}': {e}")
            errors += 1

    # 5. Summary
    logger.info("\n" + "=" * 60)
    logger.info(f"Migration complete!")
    logger.info(f"  ✅ Migrated:  {migrated}")
    logger.info(f"  ⏭️  Skipped:  {skipped}")
    logger.info(f"  ❌ Errors:   {errors}")
    logger.info(f"  📦 Total:    {len(pulse_items)}")
    logger.info("=" * 60)

    if dry_run:
        logger.info("DRY RUN — no data was written. Remove --dry-run to actually migrate.")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Migrate Webflow Pulse news to Qdrant")
    parser.add_argument("--dry-run", action="store_true", help="Preview only, don't write")
    parser.add_argument("--limit", type=int, default=0, help="Limit items to migrate (0 = all)")
    args = parser.parse_args()

    # Validate required env vars
    required = ["WEBFLOW_API_KEY", "WEBFLOW_MARKETING_COLLECTION_ID", "QDRANT_URL"]
    missing = [v for v in required if not os.getenv(v)]
    if missing:
        logger.error(f"Missing required environment variables: {missing}")
        sys.exit(1)

    migrate_webflow_to_qdrant(dry_run=args.dry_run, limit=args.limit)
