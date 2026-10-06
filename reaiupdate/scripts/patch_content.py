#!/usr/bin/env python3
"""
Bulk Content Patcher for Qdrant → WebFlow pipeline.

Applies named HTML transformations to fields across matching Qdrant records,
then optionally triggers Webflow sync for each changed record.

Usage:
    # Preview what would change (dry run)
    python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --dry-run

    # Apply the fix to Qdrant only (no sync)
    python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3

    # Apply + sync to Webflow for ALL records
    python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --sync

    # Only touch records with active/published Webflow items (recommended for bulk)
    python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --sync --published-only

    # Test on a few first
    python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --sync --published-only --limit 3 --dry-run

    # Filter by name
    python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --sync --published-only --filter-name "Petrus"

Available transforms:
    h1_to_h3              — Rename all <h1> tags to <h3>, preserving attributes and styles
    strip_empty_paragraphs — Remove <p> tags that contain only whitespace
    (extend TRANSFORMS dict below to add more)
"""

import os
import sys
import argparse
import logging
import subprocess
from typing import Callable, Optional

import requests
from dotenv import load_dotenv
from qdrant_client import QdrantClient
from bs4 import BeautifulSoup

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("patch_content")

# ── Configuration ──────────────────────────────────────────────────────────

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
COLLECTION = "seo_optimized_listings"
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

# Absolute paths so the script works regardless of cwd
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV_PYTHON = os.path.join(PROJECT_ROOT, "reai-venv", "bin", "python")
WEBFLOW_SYNC_SCRIPT = os.path.join(PROJECT_ROOT, "webflow", "webflow_sync.py")
WEBFLOW_TRANSLATION_SYNC_SCRIPT = os.path.join(PROJECT_ROOT, "webflow", "webflow_translation_sync.py")

# ── Transform Registry ─────────────────────────────────────────────────────


def _transform_h1_to_h3(html: str) -> tuple[str, bool]:
    """Rename all <h1> tags to <h3>, preserving all attributes and children."""
    soup = BeautifulSoup(html, "html.parser")
    h1_tags = soup.find_all("h1")
    if not h1_tags:
        return html, False
    for tag in h1_tags:
        tag.name = "h3"
    return str(soup), True


def _transform_strip_empty_paragraphs(html: str) -> tuple[str, bool]:
    """Remove <p> tags that contain only whitespace or &nbsp;."""
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for p in soup.find_all("p"):
        text = p.get_text(strip=True)
        if not text or text == "\xa0":
            p.decompose()
            changed = True
    return str(soup), changed


TRANSFORMS: dict[str, Callable[[str], tuple[str, bool]]] = {
    "h1_to_h3": _transform_h1_to_h3,
    "strip_empty_paragraphs": _transform_strip_empty_paragraphs,
}

# ── Helpers ─────────────────────────────────────────────────────────────────


def get_client() -> QdrantClient:
    if not QDRANT_URL or not QDRANT_API_KEY:
        logger.critical("QDRANT_URL or QDRANT_API_KEY not set in .env")
        sys.exit(1)
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def get_webflow_session() -> requests.Session:
    """Create a requests session with Webflow auth headers."""
    session = requests.Session()
    session.headers.update({
        "accept": "application/json",
        "authorization": f"Bearer {WEBFLOW_API_KEY}",
    })
    return session


def fetch_published_webflow_ids() -> dict[str, dict]:
    """
    Fetch all Webflow items and return a dict of {webflow_item_id: item_data}
    for items that are NOT archived and NOT drafts.
    Also builds a name→id fallback map stored under '__by_name__'.
    """
    if not WEBFLOW_API_KEY or not WEBFLOW_COLLECTION_ID:
        logger.warning("Webflow API credentials not set — cannot filter by published status.")
        return {}

    session = get_webflow_session()
    url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
    items = {}
    by_name = {}
    offset = 0

    logger.info("Fetching Webflow items to cross-reference published status…")
    while True:
        try:
            res = session.get(url, params={"offset": offset, "limit": 100})
            res.raise_for_status()
            data = res.json()
            for item in data.get("items", []):
                item_id = item["id"]
                is_archived = item.get("isArchived", False)
                is_draft = item.get("isDraft", False)

                if not is_archived and not is_draft:
                    items[item_id] = item
                    name = (item.get("fieldData", {}) or {}).get("name", "").strip().lower()
                    if name:
                        by_name[name] = item_id

            pagination = data.get("pagination", {})
            total = pagination.get("total", 0)
            if total <= offset + len(data.get("items", [])):
                break
            offset += len(data.get("items", []))
        except Exception as e:
            logger.error(f"Error fetching Webflow items: {e}")
            break

    items["__by_name__"] = by_name
    logger.info(f"Found {len(items) - 1} active (published) Webflow items.")
    return items


def resolve_webflow_id(qdrant_payload: dict, webflow_items: dict) -> str | None:
    """
    Try to find the Webflow item ID for a Qdrant record.
    Returns the ID if found and the item is active, or None otherwise.
    """
    w_id = qdrant_payload.get("webflow_item_id")
    by_name = webflow_items.get("__by_name__", {})

    if w_id and w_id in webflow_items:
        return w_id

    dev_name = (qdrant_payload.get("development_name") or "").strip().lower()
    if dev_name and dev_name in by_name:
        return by_name[dev_name]

    return None


def trigger_sync(dev_name: str, skip_translation: bool = False) -> bool:
    """Run webflow_sync.py, then webflow_translation_sync.py for a single development."""
    logger.info(f"  ⤷ Syncing '{dev_name}' to Webflow…")
    try:
        subprocess.run(
            [VENV_PYTHON, WEBFLOW_SYNC_SCRIPT, "--development", dev_name],
            check=True,
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        logger.info(f"  ✓ Synced '{dev_name}' (primary locale)")

        if not skip_translation and os.path.exists(WEBFLOW_TRANSLATION_SYNC_SCRIPT):
            logger.info(f"  ⤷ Translating '{dev_name}' to Spanish…")
            subprocess.run(
                [VENV_PYTHON, WEBFLOW_TRANSLATION_SYNC_SCRIPT, "--development", dev_name],
                check=True,
                capture_output=True,
                text=True,
                cwd=PROJECT_ROOT,
            )
            logger.info(f"  ✓ Translated '{dev_name}' (Spanish locale)")

        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"  ✗ Sync failed for '{dev_name}': {e.stderr.strip()[-200:]}")
        return False


def scroll_records(
    client: QdrantClient,
    limit: Optional[int] = None,
    name_filter: Optional[str] = None,
) -> list:
    """Fetch records from the collection, optionally filtering by name substring."""
    all_records = []
    offset = None

    while True:
        batch, next_offset = client.scroll(
            collection_name=COLLECTION,
            limit=100,
            offset=offset,
            with_payload=True,
        )
        if not batch:
            break

        for record in batch:
            payload = record.payload or {}
            if name_filter:
                dev_name = payload.get("development_name", "")
                if name_filter.lower() not in dev_name.lower():
                    continue
            all_records.append(record)

        if limit and len(all_records) >= limit:
            all_records = all_records[:limit]
            break

        if next_offset is None:
            break
        offset = next_offset

    return all_records


# ── Main ────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="Bulk patch HTML content in Qdrant records."
    )
    parser.add_argument("--field", required=True,
                        help="Payload field to transform (e.g. investment_thesis_html)")
    parser.add_argument("--transform", required=True, choices=list(TRANSFORMS.keys()),
                        help="Named transform to apply")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview changes without writing to Qdrant or syncing")
    parser.add_argument("--sync", action="store_true",
                        help="Trigger webflow_sync.py AND translation_sync.py for each changed record")
    parser.add_argument("--skip-translation", action="store_true",
                        help="When --sync is used, skip Spanish translation sync")
    parser.add_argument("--translate-only", action="store_true",
                        help="Skip patching — just run translation_sync.py for matching records")
    parser.add_argument("--published-only", action="store_true",
                        help="Only process records linked to an active Webflow item")
    parser.add_argument("--limit", type=int, default=None,
                        help="Max records to process (for testing)")
    parser.add_argument("--filter-name", type=str, default=None,
                        help="Only process records whose development_name contains this string")
    args = parser.parse_args()

    transform_fn = TRANSFORMS[args.transform]
    client = get_client()

    # ── Optional: fetch Webflow published items ──────────────────────────
    webflow_items = {}
    if args.published_only:
        webflow_items = fetch_published_webflow_ids()
        if not webflow_items or len(webflow_items) <= 1:
            logger.warning("No published Webflow items found — nothing will match.")
            if not args.dry_run:
                logger.error("Aborting to avoid accidental bulk changes.")
                sys.exit(1)

    # ── Fetch Qdrant records ─────────────────────────────────────────────
    desc = f"Fetching records from '{COLLECTION}'"
    if args.limit: desc += f" (limit={args.limit})"
    if args.filter_name: desc += f" (name filter='{args.filter_name}')"
    if args.published_only: desc += " (published Webflow items only)"
    logger.info(desc + "…")

    records = scroll_records(client, limit=args.limit, name_filter=args.filter_name)
    logger.info(f"Found {len(records)} record(s) to inspect.")

    # ── Translate-only mode ───────────────────────────────────────────────
    if args.translate_only:
        logger.info(f"Translate-only mode: running translation_sync for {len(records)} record(s)…")
        translated = 0
        failed = 0
        for record in records:
            payload = record.payload or {}
            dev_name = payload.get("development_name", f"id:{record.id}")
            if args.published_only:
                if not resolve_webflow_id(payload, webflow_items):
                    logger.debug(f"  - '{dev_name}': no active Webflow item, skipping")
                    continue
            logger.info(f"  ⤷ Translating '{dev_name}' to Spanish…")
            try:
                subprocess.run(
                    [VENV_PYTHON, WEBFLOW_TRANSLATION_SYNC_SCRIPT, "--development", dev_name],
                    check=True, capture_output=True, text=True, cwd=PROJECT_ROOT,
                )
                logger.info(f"  ✓ Translated '{dev_name}'")
                translated += 1
            except subprocess.CalledProcessError as e:
                logger.error(f"  ✗ Translation failed for '{dev_name}': {e.stderr.strip()[-200:]}")
                failed += 1
        logger.info(f"\nDone. Translated: {translated}" +
                    (f" | Failed: {failed}" if failed else ""))
        return

    # ── Inspect, filter & transform ───────────────────────────────────────
    to_patch = []  # (point_id, dev_name, old_val, new_val)
    unchanged = 0
    missing_field = 0
    skipped_not_published = 0

    for record in records:
        payload = record.payload or {}
        dev_name = payload.get("development_name", f"id:{record.id}")

        if args.published_only:
            wf_id = resolve_webflow_id(payload, webflow_items)
            if not wf_id:
                skipped_not_published += 1
                logger.debug(f"  - '{dev_name}': no active Webflow item, skipping")
                continue

        html = payload.get(args.field)
        if not html or not isinstance(html, str) or not html.strip():
            missing_field += 1
            logger.debug(f"  - '{dev_name}': field '{args.field}' missing or empty, skipping")
            continue

        new_html, changed = transform_fn(html)
        if changed:
            to_patch.append((record.id, dev_name, html, new_html))
            logger.info(f"  ✓ '{dev_name}': will patch '{args.field}' ({len(html)} → {len(new_html)} chars)")
        else:
            unchanged += 1

    # ── Summary ──────────────────────────────────────────────────────────
    print()
    logger.info(f"{'DRY RUN — ' if args.dry_run else ''}Summary:")
    logger.info(f"  Total inspected        : {len(records)}")
    logger.info(f"  To patch               : {len(to_patch)}")
    logger.info(f"  No change needed       : {unchanged}")
    logger.info(f"  Missing field          : {missing_field}")
    if args.published_only:
        logger.info(f"  Skipped (not published): {skipped_not_published}")

    if not to_patch:
        logger.info("Nothing to do.")
        return

    if args.dry_run:
        sample_id, sample_name, old_val, new_val = to_patch[0]
        print(f"\n── Preview (first of {len(to_patch)}) ── {sample_name} ──")
        print(f"BEFORE ({len(old_val)} chars):")
        print(old_val[:600] + ("…" if len(old_val) > 600 else ""))
        print(f"\nAFTER ({len(new_val)} chars):")
        print(new_val[:600] + ("…" if len(new_val) > 600 else ""))
        print("── End preview ──\n")
        return

    # ── Apply ────────────────────────────────────────────────────────────
    logger.info(f"\nApplying patches to {len(to_patch)} record(s)…")
    synced = 0
    sync_failed = 0

    for point_id, dev_name, old_html, new_html in to_patch:
        try:
            client.set_payload(
                collection_name=COLLECTION,
                payload={args.field: new_html},
                points=[point_id],
            )
            logger.info(f"  ✓ Patched '{dev_name}'")

            if args.sync:
                if trigger_sync(dev_name, skip_translation=args.skip_translation):
                    synced += 1
                else:
                    sync_failed += 1

        except Exception as e:
            logger.error(f"  ✗ Failed to patch '{dev_name}': {e}")

    logger.info(f"\nDone. Patched: {len(to_patch)} | Synced: {synced}" +
                (f" | Sync failed: {sync_failed}" if sync_failed else ""))


if __name__ == "__main__":
    main()
