# -*- coding: utf-8 -*-
"""Daily improvement drip (plan §7 Phase 1): fill missing facts, capped.

Usage:
  python scripts/improve_drip.py --dry-run        # backlog and today's plan
  python scripts/improve_drip.py                  # read within today's budget
  python scripts/improve_drip.py --budget 2 --limit 10
"""
import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, improve_drip  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--budget", type=float, default=None,
                        help="USD for today, default IMPROVE_DAILY_BUDGET_USD ($2)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    if not args.dry_run:
        db.init_db()
    try:
        report = improve_drip.run(budget=args.budget, dry_run=args.dry_run,
                                  limit=args.limit)
    except improve_drip.LedgerError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:  # another run or a price backfill holds the lock
        print(f"skipped: {exc}")
        return 0
    if args.dry_run:
        print(json.dumps(report, indent=1, default=str))
    else:
        outcomes = {}
        for item in report["items"]:
            outcomes[item["outcome"]] = outcomes.get(item["outcome"], 0) + 1
        print(json.dumps({"day": report["day"], "spent": report.get("spent"),
                          "stopped": report["stopped"], "outcomes": outcomes,
                          "remaining": report.get("remaining"),
                          "developments_with_detail_gaps":
                              report["detail_coverage_after"]["developments_with_gaps"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
