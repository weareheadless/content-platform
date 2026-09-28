# -*- coding: utf-8 -*-
"""
Unified price-data extraction for ALL developments.

Thin trigger over the unified sync core (mcp_server.sync). For every dev's
price lists, sync's 3-question call fills price range + price/sqm + unit surface
(each only
when missing, or --force). All marker/currency/history logic lives in the
core — this script is just the CLI over sync.sync_development.

Usage:
  python scripts/extract_price_data.py --dev SLUG [--force]
  python scripts/extract_price_data.py --all  [--force]
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, sync  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("extract_price_data")


def main():
    parser = argparse.ArgumentParser(
        description="Extract price range, price/sqm, and unit surface for all devs",
    )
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
    totals = {"price_sqm": 0, "price_range": 0, "delivery": 0, "captions": 0}
    for dev in targets:
        try:
            # Full sync through the shared core (force_price re-extracts both
            # price fields even when already present).
            s = sync.sync_development(dev, force_price=args.force)
            totals["price_sqm"] += s["price_sqm"]
            totals["price_range"] += s["price_range"]
            totals["delivery"] += s["delivery"]
            totals["captions"] += s["captions"]
            log.info(f"[{dev['slug']}] price/sqm={s['price_sqm']} "
                     f"price_range={s['price_range']} delivery={s['delivery']} "
                     f"captions={s['captions']}")
        except Exception as e:
            log.exception(f"[{dev['slug']}] failed: {e}")
    log.info(f"Done: {totals['price_sqm']} price/sqm, {totals['price_range']} price ranges")


if __name__ == "__main__":
    main()
