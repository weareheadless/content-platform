# -*- coding: utf-8 -*-
"""
Webflow CMS backfill — keeps the "Developments" collection in sync with the
catalog. The scanner upserts per change during its cycle; this script is the
one-time / scheduled catch-up (creates every missing item, updates the rest).

Only TEXT fields are synced; gallery images stay in the dynamic iframe.

Usage:
  python scripts/sync_webflow.py --dry-run   # report only, no API writes
  python scripts/sync_webflow.py --all       # create/update every dev with docs
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, webflow  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("sync_webflow")


def main():
    parser = argparse.ArgumentParser(description="Webflow CMS backfill")
    parser.add_argument("--dry-run", action="store_true", help="Report only — no API writes")
    # --all is the default behaviour (every dev with documents); kept as an
    # explicit flag for symmetry with the other backfill scripts.
    parser.add_argument("--all", action="store_true", help="Process every dev with documents")
    args = parser.parse_args()

    config.ensure_dirs()
    if not webflow.configured():
        log.error(
            "Webflow sync not configured — set MCP_WEBFLOW_ENABLED=true, "
            "WEBFLOW_API_KEY and WEBFLOW_COLLECTION_ID in .env"
        )
        sys.exit(1)

    stats = webflow.sync_catalog(dry_run=args.dry_run)
    mode = "DRY-RUN (no writes)" if args.dry_run else "done"
    log.info(f"Webflow backfill {mode}: {stats}")


if __name__ == "__main__":
    main()
