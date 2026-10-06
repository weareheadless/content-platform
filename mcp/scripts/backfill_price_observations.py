#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Backfill price_observations from the wide price_sqm tables.

Examples:
  python scripts/backfill_price_observations.py --dry-run
  python scripts/backfill_price_observations.py
  python scripts/backfill_price_observations.py --limit 100
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp_server import config, db, market_data  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Count what would be written; no inserts")
    parser.add_argument("--limit", type=int,
                        help="Cap rows scanned per source table (debug)")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()
    result = market_data.backfill_price_observations(
        dry_run=args.dry_run, limit=args.limit)
    if not args.dry_run:
        result["summary"] = market_data.observation_summary()
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
