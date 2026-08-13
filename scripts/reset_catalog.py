# -*- coding: utf-8 -*-
"""
Reset the MCP catalog for a clean first ingestion.

Wipes all DERIVED data (documents, extractions, price data, crawl state,
review queue) so the next crawl starts from a clean slate. PRESERVES the seed
source (`developments`) and real user data (`leads`).

Why preserve `developments`:
  - It is the source of truth for which developments exist, and is re-seeded
    from BaseTotal + dev_data by `seed_catalog()` on every crawl anyway.
  - Wiping it would lose any manual metadata edits (location, zone, etc.).

Why preserve `leads`:
  - These are real captured emails from users — never delete them.

Usage:
  python scripts/reset_catalog.py            # dry-run (shows what would be wiped)
  python scripts/reset_catalog.py --yes      # actually wipe derived tables
  python scripts/reset_catalog.py --yes --keep-developments  # also wipe developments
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("reset")

# Derived tables — safe to wipe for a clean first ingestion.
DERIVED_TABLES = [
    "documents",
    "extracted",
    "price_sqm",
    "price_sqm_history",
    "crawl_state",
    "review_queue",
]

# Seed/user tables — preserved by default.
PRESERVED_TABLES = ["developments", "leads"]


def _count(table: str) -> int:
    try:
        return db.get_conn().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except Exception:
        return 0


def main():
    parser = argparse.ArgumentParser(description="Reset the MCP catalog for clean first ingestion")
    parser.add_argument("--yes", action="store_true",
                        help="Actually wipe derived tables (default is dry-run)")
    parser.add_argument("--keep-developments", action="store_true",
                        help="Also wipe the developments table (NOT recommended — it is the seed source)")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    tables = list(DERIVED_TABLES)
    if args.keep_developments:
        tables.append("developments")

    log.info("Reset plan:")
    for t in tables:
        log.info(f"  - {t}: {_count(t)} rows")
    log.info("Preserved:")
    for t in PRESERVED_TABLES:
        log.info(f"  - {t}: {_count(t)} rows")

    if not args.yes:
        log.info("Dry-run — nothing wiped. Re-run with --yes to actually reset.")
        return

    conn = db.get_conn()
    for t in tables:
        n = _count(t)
        conn.execute(f"DELETE FROM {t}")
        log.info(f"Wiped {t}: {n} rows")
    conn.commit()
    db.wal_checkpoint()
    log.info("Catalog reset complete. Run the crawl to re-ingest.")


if __name__ == "__main__":
    main()