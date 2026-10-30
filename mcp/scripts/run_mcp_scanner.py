#!/usr/bin/env python3
"""Run tracked incremental MCP scanner cycles in the dedicated process."""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp_server import config, db, scanner_service


logging.basicConfig(
    level=getattr(config, "LOG_LEVEL", logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("mcp-scanner")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run observable MCP scanner cycles")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--cycle-seconds", type=int, default=3600)
    parser.add_argument("--poll-seconds", type=float, default=2.0,
                        help="How often to check for a manually queued run")
    parser.add_argument("--limit", type=int,
                        help="Limit a one-shot run to this many active mapped developments")
    parser.add_argument("--development",
                        help="Limit a one-shot run to one development slug")
    args = parser.parse_args()
    if (args.limit is not None or args.development) and not args.once:
        parser.error("--limit and --development require --once")
    config.ensure_dirs()
    db.init_db()
    if args.once:
        scanner_service.run_cycle(max_targets=args.limit, only_slug=args.development)
        return
    next_scheduled = 0.0
    while True:
        try:
            # A killed/restarted worker can leave a scanner run marked running.
            # Recover expired heartbeats on every poll so the next cycle can
            # start instead of waiting forever on a dead worker's lease.
            db.recover_stale_scanner_runs()
            active = db.get_active_scanner_run()
            now = time.time()
            if active and active.get("status") == "queued":
                # Manual requests should be picked up promptly even when the
                # regular hourly cadence is waiting.
                scanner_service.run_cycle(active["id"])
                next_scheduled = time.time() + max(1, args.cycle_seconds)
            elif not active and now >= next_scheduled:
                scanner_service.run_cycle()
                next_scheduled = time.time() + max(1, args.cycle_seconds)
        except Exception:
            log.exception("tracked scanner cycle failed")
        try:
            db.wal_checkpoint("TRUNCATE")
        except Exception:
            log.exception("WAL checkpoint failed")
        db.close_conn()
        time.sleep(max(0.1, min(args.poll_seconds, max(0.1, next_scheduled - time.time()))))


if __name__ == "__main__":
    main()
