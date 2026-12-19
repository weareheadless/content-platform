# -*- coding: utf-8 -*-
"""Read helpers that feed the legacy REAI jobs from the MCP SQLite catalog.

Companion to the Qdrant -> SQL migration (2026-10-06). Consumers should prefer
these readers and keep a ``qdrant`` fallback only while the migration is in
flight. ``REAI_SOURCE`` selects the backend for callers that keep both paths
(default ``sql``).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

MCP_DB = Path(os.getenv("MCP_CATALOG_DB", "/MCP/data/mcp_catalog.db"))
PROPERTY_BASE_URL = os.getenv(
    "MCP_WIRE_PROPERTY_BASE_URL", "https://www.casamigo.net/property"
).rstrip("/")
WIRE_IMAGE_DIR = Path(os.getenv(
    "MCP_WIRE_IMAGE_DIR", "/mnt/storage/reai_images_webp/wire"))
WIRE_IMAGE_BASE_URL = os.getenv(
    "MCP_WIRE_IMAGE_BASE_URL", "https://static.casamigo.net/property-images/wire"
).rstrip("/")


def city_key(value: str) -> str:
    """Accent-insensitive city key ('Cancún' == 'Cancun')."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).strip().lower()


def source() -> str:
    """'sql' (default) or 'qdrant' for callers keeping a legacy path."""
    return os.getenv("REAI_SOURCE", "sql").strip().lower()


def connect() -> sqlite3.Connection:
    """Open the catalog read-only so this can never write from a job."""
    conn = sqlite3.connect(f"file:{MCP_DB}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()


# ── news (wire_items) ──────────────────────────────────────────────────────

def _news_item(row: sqlite3.Row) -> dict:
    gallery = []
    if row["gallery_json"]:
        try:
            gallery = json.loads(row["gallery_json"]) or []
        except (TypeError, ValueError):
            gallery = []
    return {
        "short_title": row["short_title"] or "",
        "development_name": row["development_name"] or "",
        "city": row["city"] or "",
        "category": row["category"] or "",
        "twitter_summary": row["twitter_summary"] or "",
        "html_body": row["html_body"] or "",
        "main_image": row["main_image"] or "",
        "image_alt": row["image_alt"] or "",
        "gallery": gallery,
        "pdf_url": row["pdf_url"] or "",
        "document_url": row["pdf_url"] or "",
        "property_url": row["property_url"] or "",
        "listing_url": row["property_url"] or "",
        "slug": row["slug"] or row["dev_slug"] or "",
        "timestamp": row["published_at"] or "",
    }


def recent_news(days: int = 30, limit: int = 50) -> list[dict]:
    """Newest wire items in the window (replaces news_store.fetch_recent_news)."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM wire_items WHERE published_at >= ?
               ORDER BY published_at DESC, id DESC LIMIT ?""",
            (_cutoff(days), max(1, min(int(limit), 500))),
        ).fetchall()
    return [_news_item(row) for row in rows]


def news_for_development(dev_name: str, limit: int = 20) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM wire_items WHERE LOWER(development_name)=LOWER(?)
               ORDER BY published_at DESC, id DESC LIMIT ?""",
            (dev_name, max(1, min(int(limit), 200))),
        ).fetchall()
    return [_news_item(row) for row in rows]


def news_for_listing(dev_slug: str, limit: int = 20) -> list[dict]:
    """News for a development; accepts the dev slug or the Webflow listing slug."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM wire_items WHERE dev_slug=?
               ORDER BY published_at DESC, id DESC LIMIT ?""",
            (dev_slug, max(1, min(int(limit), 200))),
        ).fetchall()
        if not rows:
            resolved = conn.execute(
                """SELECT dev_slug FROM publication_drafts
                   WHERE target='webflow'
                     AND json_extract(effective_payload_json, '$.fields.slug')=?
                   ORDER BY revision DESC LIMIT 1""",
                (dev_slug,),
            ).fetchone()
            if resolved:
                rows = conn.execute(
                    """SELECT * FROM wire_items WHERE dev_slug=?
                       ORDER BY published_at DESC, id DESC LIMIT ?""",
                    (resolved["dev_slug"], max(1, min(int(limit), 200))),
                ).fetchall()
    return [_news_item(row) for row in rows]


# ── development index (developments + price_sqm + drafts + wire images) ────

def _served_prices():
    try:
        from reaiupdate.lib import served_price
    except ImportError:
        from lib import served_price
    return served_price


def _latest_price_rows(conn) -> dict[str, dict]:
    """The served price per development, in the flat price_sqm column shape.

    Plan §3 / step 4: one decision (`price_sqm.current_prices`) — the newest
    current list of the repaired reader, never a removed list and never a
    column-by-column mix of several lists. A development with no current priced
    list is absent (no price).
    """
    merged: dict[str, dict] = {}
    for slug, row in _served_prices().served_rows(conn).items():
        merged[slug] = {key: value for key, value in row.items()
                        if key != "dev_slug" and value not in (None, "")}
    return merged


def _draft_slugs(conn) -> dict[str, str]:
    rows = conn.execute(
        """SELECT p.dev_slug, p.effective_payload_json FROM publication_drafts p
           WHERE p.target='webflow' AND p.revision=(
               SELECT MAX(q.revision) FROM publication_drafts q
               WHERE q.dev_slug=p.dev_slug AND q.target='webflow')"""
    ).fetchall()
    out = {}
    for row in rows:
        try:
            slug = ((json.loads(row["effective_payload_json"]) or {}).get("fields") or {}).get("slug")
        except (TypeError, ValueError):
            slug = None
        if slug:
            out[row["dev_slug"]] = str(slug)
    return out


def _wire_images(conn) -> dict[str, str]:
    rows = conn.execute(
        """SELECT w.dev_slug, w.main_image FROM wire_items w
           JOIN (SELECT dev_slug, MAX(id) AS max_id FROM wire_items
                 WHERE main_image IS NOT NULL AND main_image != ''
                 GROUP BY dev_slug) latest
             ON latest.max_id = w.id"""
    ).fetchall()
    return {row["dev_slug"]: row["main_image"] for row in rows}


def development_index() -> dict[str, dict]:
    """Same lookup shape the ticker used on the seo collection.

    Key: normalized development name (lower/strip). Values carry city, region,
    property URL, representative image and merged price/sqm columns.
    """
    index: dict[str, dict] = {}
    with connect() as conn:
        prices = _latest_price_rows(conn)
        slugs = _draft_slugs(conn)
        images = _wire_images(conn)
        links = {
            row["dev_slug"]: row["item_id"]
            for row in conn.execute(
                """SELECT dev_slug, item_id FROM webflow_development_links
                   WHERE collection_kind='property_listings'
                     AND link_state IN ('verified', 'sync_error')"""
            )
        }
        developments = conn.execute(
            """SELECT slug, name, location, zone, property_type, lifecycle_state,
                      data_state FROM developments"""
        ).fetchall()
    for dev in developments:
        name = dev["name"] or dev["slug"]
        price = prices.get(dev["slug"]) or {}
        slug = slugs.get(dev["slug"])
        index[name.lower().strip()] = {
            "slug": dev["slug"],
            "name": name,
            "city": dev["location"] or "",
            "region": dev["zone"] or "",
            "property_type": dev["property_type"] or "",
            "lifecycle_state": dev["lifecycle_state"],
            "data_state": dev["data_state"],
            "webflow_item_id": links.get(dev["slug"]) or "",
            "property_url": f"{PROPERTY_BASE_URL}/{slug}" if slug else "",
            "image_url": images.get(dev["slug"]) or "",
            "image_alt": name,
            "price": price,
        }
    return index


def dev_image(dev_slug: str) -> str:
    """First permanent public image for a development, or '' if unavailable."""
    images = dev_images(dev_slug, limit=1)
    return images[0] if images else ""


def dev_images(dev_slug: str, limit: int = 4) -> list[str]:
    """Return several permanent public development photos for carousel use.

    Prefer real-estate image documents already stored in the catalog; append
    wire-item photos only when needed. Local images are copied into the public
    wire-images directory using stable names. Signed /mcp/ URLs are never
    returned because they expire before scheduled widget refreshes.
    """
    max_images = max(1, min(int(limit), 12))
    local_paths = []
    wire_urls = []
    with connect() as conn:
        wire_rows = conn.execute(
            """SELECT main_image, gallery_json FROM wire_items
               WHERE dev_slug=? AND (main_image IS NOT NULL OR gallery_json IS NOT NULL)
               ORDER BY id DESC LIMIT 12""",
            (dev_slug,),
        ).fetchall()
        for row in wire_rows:
            if row["main_image"]:
                wire_urls.append(str(row["main_image"]))
            try:
                gallery = json.loads(row["gallery_json"] or "[]")
            except (TypeError, ValueError):
                gallery = []
            if isinstance(gallery, list):
                for image in gallery:
                    if isinstance(image, str):
                        wire_urls.append(image)
                    elif isinstance(image, dict):
                        url = image.get("url") or image.get("src") or image.get("image_url")
                        if url:
                            wire_urls.append(str(url))
        docs = conn.execute(
            """SELECT local_path FROM documents
               WHERE dev_slug=? AND mime_type LIKE 'image/%'
                 AND local_path IS NOT NULL AND local_path != ''
                 AND COALESCE(is_real_estate, 1) = 1
                 AND COALESCE(relevance, '') != 'mismatch'
               ORDER BY CASE WHEN COALESCE(caption, '') != '' THEN 0 ELSE 1 END,
                        id ASC""",
            (dev_slug,),
        ).fetchall()
        local_paths = [str(doc["local_path"]) for doc in docs]

    out = []
    seen = set()
    for local_path in local_paths:
        path = _resolve_storage_path(local_path)
        if not path:
            continue
        try:
            WIRE_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
            target = WIRE_IMAGE_DIR / f"{dev_slug}-{digest}{path.suffix or '.webp'}"
            if not target.exists():
                shutil.copyfile(path, target)
            url = f"{WIRE_IMAGE_BASE_URL}/{target.name}"
            if url not in seen:
                out.append(url)
                seen.add(url)
            if len(out) >= max_images:
                return out
        except OSError:
            continue

    for url in wire_urls:
        if not url.startswith("https://") or url in seen or "/mcp/" in url:
            continue
        out.append(url)
        seen.add(url)
        if len(out) >= max_images:
            break
    return out


def _resolve_storage_path(local_path: str) -> Path | None:
    """Resolve catalog local_path values that may use either storage root."""
    path = Path(local_path)
    if path.exists():
        return path
    markers = ("/mnt/storage/mcp_storage/", "/MCP/storage/")
    relative = None
    for marker in markers:
        if str(local_path).startswith(marker):
            relative = str(local_path)[len(marker):]
            break
    if not relative:
        return None
    for root in (Path("/mnt/storage/mcp_storage"), Path("/MCP/storage")):
        candidate = root / relative
        if candidate.exists():
            return candidate
    return None


def property_url(dev_slug: str) -> str:
    with connect() as conn:
        row = conn.execute(
            """SELECT effective_payload_json FROM publication_drafts
               WHERE dev_slug=? AND target='webflow'
               ORDER BY revision DESC LIMIT 1""",
            (dev_slug,),
        ).fetchone()
    if not row:
        return ""
    try:
        slug = ((json.loads(row["effective_payload_json"]) or {}).get("fields") or {}).get("slug")
    except (TypeError, ValueError):
        slug = None
    return f"{PROPERTY_BASE_URL}/{slug}" if slug else ""


# ── market analytics (city briefs written by the Monday benchmark) ─────────

def _extract_macro(payload: dict) -> dict:
    """Mirror the ticker's legacy macro extraction from a brief payload."""
    if not isinstance(payload, dict):
        return {}
    if isinstance(payload.get("macro"), dict):
        return payload["macro"]
    market_stats = payload.get("market_stats")
    if isinstance(market_stats, dict):
        if isinstance(market_stats.get("macro"), dict):
            return market_stats["macro"]
        if "city_median_pps" in market_stats:
            return market_stats
    return {}


def _stats_from_macro(macro: dict) -> dict:
    pps = macro.get("city_median_pps")
    sell_through = macro.get("sell_through") or macro.get("city_sell_through")
    return {
        "pps": float(pps) if isinstance(pps, (int, float)) else 0,
        "st": float(sell_through) if isinstance(sell_through, (int, float)) else 0,
    }


def city_metrics(city_name: str) -> dict:
    """Return {'pps', 'st'} for a city from the SQL city briefs."""
    with connect() as conn:
        row = conn.execute(
            "SELECT payload_json FROM city_briefs WHERE LOWER(city_name)=LOWER(?)",
            (city_name,),
        ).fetchone()
    if not row:
        return {"pps": None, "st": None}
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return {"pps": None, "st": None}
    return _stats_from_macro(_extract_macro(payload))


def city_metrics_map() -> dict[str, dict]:
    """{city_lower: {'pps','st'}} for every city.

    Prefers the benchmark's long-format snapshots (scope='city',
    unit_type='all'); falls back to the legacy SQL city_briefs blob so the
    ticker keeps working while the benchmark migrates.
    """
    out: dict[str, dict] = {}
    with connect() as conn:
        rows = conn.execute(
            """SELECT scope_key, median_pps, observations FROM (
                   SELECT s.*, ROW_NUMBER() OVER (
                       PARTITION BY scope_key ORDER BY captured_at DESC, id DESC) AS rn
                   FROM market_snapshots s
                   WHERE scope='city' AND unit_type='all'
               ) WHERE rn = 1"""
        ).fetchall()
        for row in rows:
            city = str(row["scope_key"] or "").strip()
            if city:
                out[city_key(city)] = {"pps": float(row["median_pps"] or 0), "st": 0}
        # Fill cities the benchmark has not snapshotted yet from the legacy
        # SQL brief blob (transition only; safe to keep as a fallback).
        briefs = conn.execute(
            "SELECT city_name, payload_json FROM city_briefs"
        ).fetchall()
    for row in briefs:
        city = str(row["city_name"] or "").strip()
        if not city or city_key(city) in out:
            continue
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        macro = _extract_macro(payload)
        if macro:
            out[city_key(city)] = _stats_from_macro(macro)
    return out


def city_brief_payloads() -> list[dict]:
    """All SQL city-brief payloads (same shape the benchmark writes)."""
    with connect() as conn:
        rows = conn.execute("SELECT payload_json FROM city_briefs").fetchall()
    out = []
    for row in rows:
        try:
            out.append(json.loads(row["payload_json"]))
        except (TypeError, ValueError):
            continue
    return out


def city_coverage() -> dict[str, int]:
    """Number of developments with current price data per city (accent-insensitive)."""
    with connect() as conn:
        served = set(_latest_price_rows(conn))
        rows = conn.execute(
            """SELECT slug, location FROM developments
               WHERE location IS NOT NULL AND location != ''"""
        ).fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        if row["slug"] in served:
            key = city_key(row["location"])
            counts[key] = counts.get(key, 0) + 1
    return counts


def catalog_dev_names() -> set[str]:
    """Normalized names of every non-archived catalog development."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT name FROM developments WHERE lifecycle_state != 'archived'"
        ).fetchall()
    return {str(row["name"]) for row in rows if row["name"]}
