# -*- coding: utf-8 -*-
"""
Unified price-data extraction for ALL developments.

Runs the SAME pipeline for every dev's price lists:
  1. price/sqm  -> LLM (bounded stratified sample) -> markdown table ->
                   structured table -> vision (skip if deterministic hit)
  2. price range -> LLM -> markdown table -> generic `$`-range -> vision

This is the single entry point for extracting price range + price/sqm across
the whole catalog, replacing the old Zonna-specific test script.

Usage:
  python scripts/extract_price_data.py --dev SLUG [--force]
  python scripts/extract_price_data.py --all  [--force]
"""
import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, extract_info, price_sqm  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("extract_price_data")

CALL_DELAY = float(config.__dict__.get("BACKFILL_CALL_DELAY", 1.0))


def _price_sqm_for_doc(dev: dict, doc: dict, extra_docs: list) -> dict | None:
    """Run the full price/sqm fallback chain for one price_list doc."""
    return price_sqm._extract_price_sqm_with_fallback(
        dev.get("name") or dev["slug"], dev["slug"],
        doc["text_path"], extra_docs,
        pdf_path=doc.get("local_path"),
    )


def _price_range_for_doc(dev_name: str, doc: dict) -> tuple[str | None, str | None]:
    """Extract price_range for a price_list doc using the extract_info chain.

    Reuses extract_document_info's fallback chain (markdown -> `$`-range ->
    vision) but skips the full LLM doc summary if one already exists, to keep
    this fast. Returns (price_range_str, currency).
    """
    existing = extract_info.get_extraction(doc["dev_slug"], doc["drive_file_id"])
    if existing and existing.get("data", {}).get("price_range"):
        data = existing["data"]
        return data.get("price_range"), data.get("currency")

    # Otherwise run a lightweight extraction just for price_range.
    result = extract_info.extract_document_info(dev_name, doc)
    if result:
        return result.get("price_range"), result.get("currency")
    return None, None


def process_dev(dev: dict, force: bool = False) -> dict:
    """Extract price range + price/sqm for one dev's price lists."""
    slug = dev["slug"]
    stats = {"price_sqm": 0, "price_range": 0, "docs": 0}
    docs = db.get_documents(slug)
    extra_docs = [
        (d.get("doc_type"), d.get("text_path"))
        for d in docs
        if d.get("doc_type") in price_sqm.EXTRA_SIZE_DOC_TYPES
        and d.get("text_path") and Path(d["text_path"]).exists()
    ]

    for doc in docs:
        if doc.get("doc_type") != "price_list":
            continue
        text_path = doc.get("text_path")
        if not text_path or not Path(text_path).exists():
            continue
        stats["docs"] += 1

        # 1. price/sqm
        if force or not db.get_price_sqm(slug, doc["drive_file_id"]):
            try:
                psqm = _price_sqm_for_doc(dev, doc, extra_docs)
                if psqm and price_sqm._has_any_value(psqm.get("price_per_sqm")):
                    currency, warning = price_sqm.resolve_currency(
                        slug, doc["drive_file_id"],
                        psqm.get("currency"), psqm.get("price_per_sqm") or {},
                    )
                    if warning:
                        log.warning(f"[{slug}] {warning}")
                    psqm["currency"] = currency
                    price_sqm.store_price_sqm(
                        slug, doc["drive_file_id"], psqm, source_md5=doc.get("md5"))
                    price_sqm.capture_history(
                        slug, dev.get("name"), doc["drive_file_id"],
                        zone=dev.get("zone"), location=dev.get("location"),
                        currency=currency, pps=psqm.get("price_per_sqm") or {},
                        notes=psqm.get("notes"), source_md5=doc.get("md5"))
                    stats["price_sqm"] += 1
                    log.info(f"[{slug}] price/sqm: {psqm.get('price_per_sqm')}")
            except Exception as e:
                log.warning(f"[{slug}] price/sqm failed: {e}")

        # 2. price range
        try:
            pr, cur = _price_range_for_doc(dev, doc)
            if pr:
                stats["price_range"] += 1
                log.info(f"[{slug}] price_range: {pr} ({cur})")
        except Exception as e:
            log.warning(f"[{slug}] price_range failed: {e}")

        time.sleep(CALL_DELAY)
    return stats


def main():
    parser = argparse.ArgumentParser(description="Extract price range + price/sqm for all devs")
    parser.add_argument("--dev", type=str, default=None, help="Process a single dev slug")
    parser.add_argument("--all", action="store_true", help="Process all devs with price lists")
    parser.add_argument("--force", action="store_true", help="Re-extract even if already done")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    if args.dev:
        dev = db.get_development(args.dev) or db.get_development_by_name(args.dev)
        targets = [dev] if dev else []
        if not targets:
            log.error(f"Development '{args.dev}' not found")
            sys.exit(1)
    else:
        targets = []
        for d in db.list_developments(limit=100000):
            pls = [x for x in db.get_documents(d["slug"])
                   if x["doc_type"] == "price_list" and x.get("text_path")]
            if pls:
                targets.append(d)

    log.info(f"Extracting price data for {len(targets)} devs")
    totals = {"price_sqm": 0, "price_range": 0}
    for dev in targets:
        try:
            s = process_dev(dev, force=args.force)
            totals["price_sqm"] += s["price_sqm"]
            totals["price_range"] += s["price_range"]
            log.info(f"[{dev['slug']}] docs={s['docs']} price/sqm={s['price_sqm']} "
                     f"price_range={s['price_range']}")
        except Exception as e:
            log.exception(f"[{dev['slug']}] failed: {e}")
    log.info(f"Done: {totals['price_sqm']} price/sqm, {totals['price_range']} price ranges")


if __name__ == "__main__":
    main()