# -*- coding: utf-8 -*-
"""
Smart re-extraction — only re-runs extraction for missing data.

Thin trigger over the unified sync core (mcp_server.sync). All gap-detection
and fill logic lives in sync.sync_development / sync.sync_catalog — this
script is just the CLI.

Usage:
  python scripts/smart_re_extract.py [--dev SLUG] [--all] [--dry-run]
  python scripts/smart_re_extract.py --all --dry-run
  python scripts/smart_re_extract.py --dev olaya
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, sync  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("smart_rex")


def main():
    parser = argparse.ArgumentParser(description="Smart re-extraction")
    parser.add_argument("--dev", type=str, default=None, help="Single dev slug")
    parser.add_argument("--all", action="store_true", help="Process all devs")
    parser.add_argument("--limit", type=int, default=None,
                        help="Max devs to process (with --all); for test batches, e.g. --limit 20")
    parser.add_argument("--start", type=str, default=None,
                        help="With --all, start from this development slug (inclusive) instead of the top of the list")
    parser.add_argument("--dry-run", action="store_true", help="Just log what would be done")
    parser.add_argument("--force", action="store_true",
                        help="Force re-extract the full doc (amenities/description/unit_types/delivery) even when already present")
    args = parser.parse_args()

    if not args.dev and not args.all:
        parser.print_help()
        return

    config.ensure_dirs()
    dev_slug = args.dev
    if args.dev is None and args.limit:
        dev_slug = None  # --limit only meaningful with --all
    stats = sync.sync_catalog(dev_slug=dev_slug, dry_run=args.dry_run, limit=args.limit,
                              force_full=args.force, start=args.start)
    log.info(f"Done: {stats}")


if __name__ == "__main__":
    main()
