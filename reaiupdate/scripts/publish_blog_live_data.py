#!/usr/bin/env python3
"""Publish a public, source-labelled market context snapshot for editorial pages."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from qdrant_client import QdrantClient

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEST = Path("/mnt/storage/reai_assets/blog-data")
FILENAME = "live-market.json"

load_dotenv(REPO_ROOT / ".env")

try:
    sys.path.insert(0, str(REPO_ROOT))
    from lib import sql_source
except ImportError:  # legacy path remains usable without the SQL helpers
    sql_source = None


def _sql_listing_index() -> dict[str, str]:
    """Development name -> individual listing URL from the MCP catalog."""
    from webflow.blog_article_surface import public_listing_url

    index: dict[str, str] = {}
    for entry in sql_source.development_index().values():
        name = str(entry.get("name") or "").strip()
        listing_url = public_listing_url({"property_url": entry.get("property_url")})
        if name and listing_url:
            index[name] = listing_url
    return index


def fetch_listing_index(client: QdrantClient) -> dict[str, str]:
    """Return a compact development-name -> individual listing URL catalog."""

    collection = os.getenv("QDRANT_DEV_COLLECTION", "seo_optimized_listings")
    index: dict[str, str] = {}
    try:
        points, _ = client.scroll(
            collection_name=collection,
            limit=5000,
            with_payload=["development_name", "property_url"],
        )
        from webflow.blog_article_surface import public_listing_url

        for point in points:
            payload = point.payload or {}
            name = str(payload.get("development_name") or "").strip()
            listing_url = public_listing_url(payload)
            if name and listing_url:
                index[name] = listing_url
    except Exception as exc:
        logging.warning("Listing catalog lookup failed: %s", exc)
    return index


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()

    use_sql = sql_source is not None and sql_source.source() == "sql"
    if use_sql:
        from webflow.blog_article_surface import build_live_snapshot

        items = sql_source.recent_news(days=max(args.days, 1), limit=max(args.limit, 8))
        listing_index = _sql_listing_index()
    else:
        qdrant_url = os.getenv("QDRANT_URL")
        qdrant_key = os.getenv("QDRANT_API_KEY")
        if not qdrant_url or not qdrant_key:
            raise SystemExit("QDRANT_URL and QDRANT_API_KEY are required")

        from lib.news_store import fetch_recent_news
        from webflow.blog_article_surface import build_live_snapshot

        client = QdrantClient(url=qdrant_url, api_key=qdrant_key)
        items = fetch_recent_news(client, limit=max(args.limit, 8), days=max(args.days, 1))
        listing_index = fetch_listing_index(client)
    snapshot = build_live_snapshot(
        items,
        generated_at=datetime.now(timezone.utc),
        window_days=max(args.days, 1),
        limit=max(args.limit, 1),
        listing_index=listing_index,
    )
    payload = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]
    args.dest.mkdir(parents=True, exist_ok=True)
    stable = args.dest / FILENAME
    versioned = args.dest / f"live-market.{digest}.json"
    stable.write_text(payload, encoding="utf-8")
    versioned.write_text(payload, encoding="utf-8")
    print(
        f"published {stable} and {versioned.name} "
        f"({snapshot['item_count']} items, {digest})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
