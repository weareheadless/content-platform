#!/usr/bin/env python3
"""Print a read-only weekly price/sqm trend report.

This does not call an LLM, alter the catalog, or publish to MCP/Webflow.  It is
intended for a cron job, dashboard probe, or an operator wanting a reproducible
JSON snapshot of the current trend calculation.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, price_trends  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Report weekly price/sqm deltas")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--as-of", help="ISO timestamp used as the report endpoint")
    parser.add_argument(
        "--group-by", choices=sorted(price_trends.GROUPINGS), default="location_zone",
    )
    parser.add_argument("--unit-type", choices=["all", *price_trends.ALL_UNIT_TYPES], default="all")
    parser.add_argument("--currency", choices=["all", *sorted(price_trends.KNOWN_CURRENCIES)], default="all")
    parser.add_argument("--min-observations", type=int, default=1)
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()
    report = price_trends.weekly_price_deltas(
        days=args.days,
        as_of=args.as_of,
        group_by=args.group_by,
        unit_type=None if args.unit_type == "all" else args.unit_type,
        currency=None if args.currency == "all" else args.currency,
        min_observations=args.min_observations,
    )
    print(json.dumps(report, indent=2 if args.pretty else None, sort_keys=args.pretty))


if __name__ == "__main__":
    main()
