#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Operate the MCP-native Pulse wire.

Examples:
  # One-time: copy the existing Qdrant feed into the MCP catalog (no LLM calls)
  python scripts/generate_wire.py --backfill-qdrant

  # See what would be generated without calling the LLM
  python scripts/generate_wire.py --dry-run --limit 10

  # Generate for real (capped; enabled via MCP_WIRE_ENABLED=true)
  python scripts/generate_wire.py --limit 4

  # Inspect the feed the endpoint will serve
  python scripts/generate_wire.py --print-feed --days 30 --limit 10
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp_server import config, db, wire, wire_health  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP Pulse wire tooling")
    parser.add_argument("--limit", type=int, help="Max development groups per run")
    parser.add_argument("--dev", help="Only process one development slug")
    parser.add_argument("--dry-run", action="store_true",
                        help="Plan only: no LLM calls, no writes, no cursor move")
    parser.add_argument("--backfill-qdrant", action="store_true",
                        help="Copy legacy Qdrant development_events into wire_items")
    parser.add_argument("--repair-docs", "--repair-media", action="store_true",
                        dest="repair_docs",
                        help="Repair missing source PDFs, listing links, and photo galleries")
    parser.add_argument("--max-items", type=int, help="Backfill cap (safety valve)")
    parser.add_argument("--print-feed", action="store_true",
                        help="Print the public wire payload and exit")
    parser.add_argument("--init-cursor", action="store_true",
                        help="Advance the watermark to the newest change event "
                             "(use after the Qdrant backfill so generation only "
                             "covers FUTURE events)")
    parser.add_argument("--set-cursor", type=int,
                        help="Force the watermark to this change-event id")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--category")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    if args.set_cursor is not None:
        db.set_wire_state(wire.CURSOR_KEY, args.set_cursor)
        result = {"status": "cursor_set", "cursor": args.set_cursor}
    elif args.repair_docs:
        result = wire.repair_generated_pdfs(dry_run=args.dry_run)
    elif args.init_cursor:
        latest = db.get_latest_change_event() or {}
        cursor = int(latest.get("id") or 0)
        db.set_wire_state(wire.CURSOR_KEY, cursor)
        result = {"status": "cursor_initialized", "cursor": cursor}
    elif args.backfill_qdrant:
        result = wire.backfill_from_qdrant(max_items=args.max_items)
    elif args.print_feed:
        result = wire.fetch_feed(days=args.days, limit=args.limit or 50,
                                 category=args.category)
    else:
        result = wire.generate_pending(max_devs=args.limit, only_dev=args.dev,
                                       dry_run=args.dry_run)
        if not args.dry_run:
            try:
                result["wire_health"] = wire_health.check_and_alert()
            except Exception as exc:
                # Health reporting must not retroactively fail a generation
                # batch that may already have safely published cards.
                result["wire_health"] = {
                    "status": "monitor_error",
                    "error": type(exc).__name__,
                }
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
