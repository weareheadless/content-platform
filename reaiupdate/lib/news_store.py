# -*- coding: utf-8 -*-
"""
Shared Qdrant News Store — Single Source of Truth for News/Events

Replaces direct Webflow CMS writes/reads for the Marketing/Pulse collection.
All consumers (ticker, dashboard, weekly brief, property pages) read from here.

Usage:
    from lib.news_store import store_news, fetch_recent_news, fetch_news_by_development

    # Writer (news_processor.py):
    store_news(qc, dev_name="Maia", city="Playa del Carmen", category="Construction",
               short_title="Maia Structure Topped Out",
               twitter_summary="🏗️ Major progress at Maia! ...",
               html_body="<div>...</div>", main_image="https://...",
               image_alt="Aerial view...", gallery=["..."], pdf_url="...",
               property_url="/property/maia-playa-del-carmen",
               slug="maia-construction-update-2026-07-23")

    # Reader (consumers):
    items = fetch_recent_news(qc, limit=15, days=30)
    dev_items = fetch_news_by_development(qc, "Maia", limit=5)
"""
import logging
import os
import uuid
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

from dotenv import load_dotenv
from qdrant_client import QdrantClient, models

load_dotenv()

EVENTS_COLLECTION = os.getenv("EVENTS_COLLECTION", "development_events")
DUMMY_VECTOR = [0.0] * 1024

logger = logging.getLogger(__name__)


def ensure_timestamp_index(qc: QdrantClient):
    """Ensure the development_events collection has a datetime index for sorting."""
    try:
        qc.create_payload_index(
            collection_name=EVENTS_COLLECTION,
            field_name="timestamp",
            field_schema=models.PayloadSchemaType.DATETIME,
            wait=True,
        )
    except Exception:
        pass  # Index likely already exists


# ── WRITE ──────────────────────────────────────────────────────────────────

def store_news(
    qc: QdrantClient,
    dev_name: str,
    city: str,
    category: str,
    short_title: str,
    twitter_summary: str,
    html_body: str = "",
    main_image: Optional[str] = None,
    image_alt: Optional[str] = None,
    gallery: Optional[list] = None,
    pdf_url: Optional[str] = None,
    property_url: Optional[str] = None,
    slug: Optional[str] = None,
) -> bool:
    """
    Store a single news/event item in Qdrant development_events.
    Returns True on success, False on failure.
    """
    try:
        point_id = str(uuid.uuid4())
        payload = {
            "development_name": dev_name,
            "city": city or "Riviera Maya",
            "category": category,
            "short_title": short_title,
            "twitter_summary": twitter_summary,
            "html_body": html_body,
            "main_image": main_image or "",
            "image_alt": image_alt or "",
            "gallery": gallery or [],
            "pdf_url": pdf_url or "",
            "property_url": property_url or "",
            "slug": slug or "",
            "timestamp": datetime.now(timezone.utc).isoformat(),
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
        logger.debug(f"Stored news for '{dev_name}': {short_title}")
        return True
    except Exception as e:
        logger.error(f"Failed to store news for '{dev_name}': {e}")
        return False


# ── READ ───────────────────────────────────────────────────────────────────

def _scroll_event_records(
    qc: QdrantClient,
    limit: int = 100,
    fields=None,
) -> list[tuple[str, dict]]:
    """
    Scroll development_events newest-first; return [(point_id, payload)].

    `fields` whitelists payload keys (e.g. ["timestamp"]) so we don't drag
    every html_body across the (slow) Qdrant Cloud connection just to filter.
    """
    try:
        records, _ = qc.scroll(
            collection_name=EVENTS_COLLECTION,
            limit=limit,
            with_payload=fields if fields is not None else True,
            # Return the NEWEST points (ordered by the timestamp DATETIME index)
            # instead of the first N in insertion order — otherwise updates
            # past the first `limit` points never appear in the feed.
            order_by=models.OrderBy(key="timestamp", direction=models.Direction.DESC),
        )
        return [(str(r.id), r.payload or {}) for r in records]
    except Exception as e:
        logger.error(f"Failed to scroll events: {e}")
        return []


def _scroll_events(
    qc: QdrantClient,
    limit: int = 100,
) -> list[dict]:
    """Internal: scroll development_events newest-first, then sort client-side by timestamp DESC."""
    items = [payload for _, payload in _scroll_event_records(qc, limit=limit)]
    # Sort client-side by parsed timestamp (most recent first)
    items.sort(key=_parse_ts, reverse=True)
    return items


def _parse_ts(item: dict) -> float:
    """Parse timestamp to a sortable float (epoch seconds). Falls back to 0."""
    ts_str = (item or {}).get("timestamp", "")
    if not ts_str:
        return 0
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0


def _filter_by_date(items: list[dict], days: int) -> list[dict]:
    """Client-side date filter: keep only items within the last N days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    filtered = []
    for item in items:
        ts_str = item.get("timestamp", "")
        if not ts_str:
            continue
        try:
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if ts >= cutoff:
                filtered.append(item)
        except (ValueError, TypeError):
            continue
    return filtered


def _filter_by_keywords(items: list[dict], search_text_fn, keywords: list, max_items: int) -> list[dict]:
    """Client-side keyword filter."""
    result = []
    for item in items:
        text = search_text_fn(item).lower()
        if any(kw in text for kw in keywords):
            result.append(item)
            if len(result) >= max_items:
                break
    return result


def fetch_recent_news(
    qc: QdrantClient,
    limit: int = 15,
    days: int = 30,
) -> list[dict]:
    """
    Fetch most recent news items (used by homepage ticker / pulse feed).
    Returns list of payload dicts sorted by timestamp DESC.

    Two-step for speed on slow Qdrant Cloud: first scroll only the timestamps
    (tiny payload) to pick the newest IDs, then retrieve full payloads for
    just those winners — instead of dragging every html_body across the wire.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_ts = cutoff.timestamp()

    candidates = []
    for pid, payload in _scroll_event_records(qc, limit=200, fields=["timestamp"]):
        ts = _parse_ts(payload)
        if ts and ts >= cutoff_ts:
            candidates.append((pid, ts))
    candidates.sort(key=lambda x: x[1], reverse=True)
    candidates = candidates[:limit]

    if not candidates:
        return []

    try:
        full = qc.retrieve(
            collection_name=EVENTS_COLLECTION,
            ids=[pid for pid, _ in candidates],
            with_payload=True,
        )
        items = [r.payload for r in full if r.payload]
        items.sort(key=_parse_ts, reverse=True)
        return items
    except Exception as e:
        logger.error(f"Failed to retrieve news items: {e}")
        return []


def build_feed_html(item: dict) -> str:
    """
    Return an html_body guaranteed to include the item's images and document link.

    New posts (pipeline/news_processor.py) already embed images and the
    "View Document" button directly in html_body. But migrated/legacy items keep
    them in SEPARATE payload fields (main_image, gallery, pdf_url) which the
    Webflow Pulse embed ignores (it only renders html_body) — so we splice them
    in when missing. This restores pictures + document links for old posts.
    """
    html = (item.get("html_body") or "").strip()
    has_img = "<img" in html or "<video" in html

    # Collect image URLs: gallery (list of dicts or strings) + main_image
    urls = []
    gallery = item.get("gallery") or []
    if isinstance(gallery, list):
        for g in gallery:
            if isinstance(g, dict):
                u = (g.get("url") or g.get("src") or "").strip()
            elif isinstance(g, str):
                u = g.strip()
            else:
                u = ""
            if u and u not in urls:
                urls.append(u)
    main_image = (item.get("main_image") or "").strip()
    if main_image and main_image not in urls:
        urls.insert(0, main_image)

    if urls and not has_img:
        alt = (item.get("image_alt") or item.get("short_title") or "Update").replace('"', "&quot;")
        slides = "".join(
            '<div style="flex: 0 0 92%; margin-right: 12px; scroll-snap-align: center;">'
            f'<img src="{u}" alt="{alt}" style="width: 100%; height: 320px; '
            'object-fit: cover; border-radius: 8px; background: #f0f0f0;" loading="lazy" /></div>'
            for u in urls
        )
        html += (
            '<div style="position: relative; margin: 16px 0;">'
            '<div style="display: flex; flex-wrap: nowrap; overflow-x: auto; '
            'scroll-snap-type: x mandatory; padding-bottom: 10px;">'
            f"{slides}</div></div>"
        )

    pdf_url = (item.get("pdf_url") or "").strip()
    if pdf_url and ".pdf" not in html.lower() and "View Document" not in html:
        html += (
            '<div style="margin-top: 16px;">'
            f'<a href="{pdf_url}" target="_blank" rel="noopener" '
            'style="display: inline-block; background: #f7f9fa; color: #536471; '
            'padding: 10px 18px; border-radius: 8px; text-decoration: none; '
            'font-weight: 600; font-size: 14px; border: 1px solid #e1e8ed;">'
            '📄 View Document</a></div>'
        )

    return html


def fetch_news_by_development(
    qc: QdrantClient,
    dev_name: str,
    limit: int = 5,
) -> list[dict]:
    """
    Fetch news for a specific development (used by property pages).
    Uses substring matching so "Petrus Condos" matches items stored as
    "Petrus Condos Inventory Update" or "Petrus Condos: Price Update".
    """
    items = _scroll_events(qc, limit=500)  # grab enough for filtering
    search = dev_name.lower().strip()
    result = []
    for i in items:
        stored = (i.get("development_name") or "").lower()
        # Match if search term appears anywhere in stored name, or vice versa
        if search in stored or stored in search:
            result.append(i)
            if len(result) >= limit:
                break
    return result


def _news_key(value: str) -> str:
    """Normalize a listing name or URL path for exact news association."""
    value = (value or "").strip()
    if not value:
        return ""
    path = urlparse(value).path if "://" in value else value
    value = path.rstrip("/").split("/")[-1]
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def fetch_news_for_listing(
    qc: QdrantClient,
    listing_slug: str,
    limit: int = 20,
) -> list[dict]:
    """Return recent news belonging to exactly one property listing.

    Prefer the property URL saved by ``news_processor``; use an exact normalized
    development-name match only for older records without a property URL. Avoid
    the previous substring match, which could leak similarly named projects.
    """
    wanted = _news_key(listing_slug)
    if not wanted:
        return []
    items = _scroll_events(qc, limit=1000)
    matched = []
    for item in items:
        property_key = _news_key(item.get("property_url", ""))
        development_key = _news_key(item.get("development_name", ""))
        if (property_key and property_key == wanted) or (not property_key and development_key == wanted):
            matched.append(item)
            if len(matched) >= max(1, min(int(limit), 100)):
                break
    return matched


def fetch_promo_pulses(
    qc: QdrantClient,
    days: int = 14,
    max_items: int = 4,
) -> list[dict]:
    """
    Fetch promo-related news (used by daily dashboard).
    """
    items = _scroll_events(qc, limit=200)
    items = _filter_by_date(items, days)

    promo_keywords = [
        "discount", "promo", "promos", "% off", "incentive", "bonus",
        "price drop", "reduced", "rebate", "special offer", "friends & family",
    ]

    def search_text(item):
        return (item.get("short_title", "") or "") + " " + (item.get("twitter_summary", "") or "")

    return _filter_by_keywords(items, search_text, promo_keywords, max_items)


def fetch_weekly_pulses(
    qc: QdrantClient,
    days: int = 7,
) -> list[dict]:
    """
    Fetch all news items from the last N days (used by weekly brief).
    No keyword filter — takes everything.
    """
    items = _scroll_events(qc, limit=500)
    items = _filter_by_date(items, days)
    return items


def count_events_since(qc: QdrantClient, days: int = 7) -> int:
    """Count how many events were stored in the last N days."""
    items = fetch_weekly_pulses(qc, days=days)
    return len(items)
