# -*- coding: utf-8 -*-
"""
Structured extraction — Stage 2 of the MCP catalog.

Runs the cheap LLM (deepseek-v4-flash) over the extracted text of primary
documents (price_list, brochure, availability_map, financing_plan, promo)
and stores clean JSON in the `extracted` table.

This is what makes the catalog usable by an MCP server: instead of raw OCR
text, the payload gets a proper units table, price range, amenities, etc.

Usage:
  python scripts/extract_basetotal_text.py [--dev SLUG] [--all] [--force]
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402
from mcp_server import extract_info  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("extract")


def extract_dev(dev: dict, force: bool = False) -> dict:
    """Extract structured info for all primary docs of one development."""
    slug = dev["slug"]
    docs = db.get_documents(slug)
    primary = [d for d in docs if d.get("doc_type") in extract_info.EXTRACT_TYPES]

    done, skipped, failed = 0, 0, 0
    for doc in primary:
        # Skip already-extracted unless --force.
        if not force and extract_info.get_extraction(slug, doc["drive_file_id"]):
            skipped += 1
            continue

        result = extract_info.extract_document_info(dev.get("name") or slug, doc)
        if result is None:
            failed += 1
            continue

        extract_info.store_extraction(
            slug, doc["drive_file_id"], doc["doc_type"], result, config.LLM_TEXT_MODEL
        )
        done += 1
        log.info(f"[{slug}] {doc['doc_type']}: {_summarize(result)}")

    return {"slug": slug, "done": done, "skipped": skipped, "failed": failed}


def _summarize(data: dict) -> str:
    parts = []
    if data.get("starting_price"):
        parts.append(f"from {data['starting_price']}")
    if data.get("price_range"):
        parts.append(data["price_range"])
    if data.get("units"):
        parts.append(f"{len(data['units'])} units")
    if data.get("bedrooms"):
        parts.append(f"{data['bedrooms']} beds")
    if data.get("amenities"):
        parts.append(f"{len(data['amenities'])} amenities")
    if data.get("payment_plans"):
        parts.append(f"{len(data['payment_plans'])} plans")
    return ", ".join(parts) if parts else "(no data)"


def main():
    parser = argparse.ArgumentParser(description="Extract structured info from catalog documents")
    parser.add_argument("--dev", type=str, default=None, help="Extract a single development (slug or name)")
    parser.add_argument("--all", action="store_true", help="Extract all developments with documents")
    parser.add_argument("--force", action="store_true", help="Re-extract even if already done")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    if args.dev:
        dev = db.get_development_by_name(args.dev) or db.get_development(args.dev)
        if not dev:
            log.error(f"Development '{args.dev}' not found")
            sys.exit(1)
        targets = [dev]
    elif args.all:
        targets = db.list_developments(limit=100000)
        targets = [d for d in targets if db.get_documents(d["slug"])]
    else:
        # Default: devs that have documents (crawled ones).
        conn = db.get_conn()
        rows = conn.execute(
            "SELECT DISTINCT dev_slug FROM documents"
        ).fetchall()
        targets = [db.get_development(r["dev_slug"]) for r in rows]
        targets = [d for d in targets if d]

    log.info(f"Extracting structured info for {len(targets)} developments")

    totals = {"done": 0, "skipped": 0, "failed": 0}
    for dev in targets:
        try:
            r = extract_dev(dev, force=args.force)
            for k in totals:
                totals[k] += r[k]
        except Exception as e:
            log.exception(f"[{dev['slug']}] extraction failed: {e}")
            totals["failed"] += 1

    log.info(f"Extraction finished: {totals}")


if __name__ == "__main__":
    main()