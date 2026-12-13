#!/usr/bin/env python3
"""Sync catalog developments to the susimacdonald Wix site, from the catalog.

Why this exists: `sync_wix_listing` could only be enqueued after a **Webflow**
publication (`wix-after-webflow`). Webflow publishing stopped on 2026-09-07, so
the Wix listing sync was never triggered again — it was starved, not retired.

This is the catalog-driven trigger. It selects developments that are eligible for
a Wix sync, enqueues one durable `sync_wix_listing` job per development, and lets
the existing worker (`scripts/run_catalog_jobs.py`) do the work. It does not write
to Wix itself, so a failure leaves the previous listing untouched.

Eligibility is not re-implemented here: it is `wix_service.sync_blockers`, the
same predicate the job uses. If this script says a development is eligible, the
job will accept it.

Usage:
    # what would happen, changing nothing
    python scripts/sync_wix_catalog.py --dry-run

    # one development
    python scripts/sync_wix_catalog.py --dev maia

    # everything eligible, capped
    python scripts/sync_wix_catalog.py --all --limit 25

    # only developments that have never been written to Wix
    python scripts/sync_wix_catalog.py --all --never-synced

Notes:
- Enqueueing is idempotent per development (`wix-sync:<slug>`): running twice
  while a job is pending does not create a second one.
- `--dry-run` reports blockers rather than failing, so a batch run can be planned
  from the output.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, job_service, wix_service  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sync_wix_catalog")


def eligible(slug: str) -> tuple[bool, list[str]]:
    """Whether the catalog would accept a Wix sync for this development.

    Includes the publication gate: a sync reads approved facts, so a development
    whose facts were never published cannot be synced (§5.7).
    """
    blockers = wix_service.sync_blockers(slug)
    if not blockers and db.get_latest_publication_revision(slug, "mcp") is None:
        blockers = ["no approved MCP publication; run scripts/publish_mcp_facts.py"]
    return (not blockers), blockers


def has_wix_link(slug: str) -> bool:
    try:
        return db.get_wix_link(slug) is not None
    except Exception:
        return False


def select(args: argparse.Namespace) -> list[dict]:
    if args.dev:
        rows = []
        for slug in args.dev:
            dev = db.get_development(slug)
            if not dev:
                raise SystemExit(f"unknown development: {slug}")
            rows.append(dev)
    else:
        rows = db.list_developments(limit=args.limit or 10_000, include_inactive=False)

    if args.never_synced:
        rows = [row for row in rows if not has_wix_link(row["slug"])]

    if args.limit:
        rows = rows[: args.limit]
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG",
                        help="a development to sync (repeatable)")
    parser.add_argument("--all", action="store_true",
                        help="every eligible development")
    parser.add_argument("--never-synced", action="store_true",
                        help="only developments with no Wix item yet")
    parser.add_argument("--limit", type=int, default=0,
                        help="cap the number of developments considered")
    parser.add_argument("--dry-run", action="store_true",
                        help="report eligibility without enqueueing")
    args = parser.parse_args()

    if not args.dev and not args.all:
        parser.error("pass --dev SLUG (repeatable) or --all")

    if not wix_service.configured():
        missing = wix_service.missing_configuration()
        log.error("Wix sync is not configured: %s", "; ".join(missing))
        return 2
    # A hold is on the consumer, not on one listing, so a catalogue-wide batch
    # cannot be "just queued" while it stands: every job would be refused at the
    # write and report a failure. Refuse once, here, and let the release dispatch
    # what is owed.
    hold = wix_service.delivery_hold()
    if hold and not args.dry_run:
        log.error(wix_service.delivery_hold_error(hold))
        return 2

    rows = select(args)
    if not rows:
        log.info("nothing selected")
        return 0

    enqueued = skipped = 0
    for dev in rows:
        slug = dev["slug"]
        ok, blockers = eligible(slug)
        if not ok:
            skipped += 1
            log.info("skip %-32s %s", slug, "; ".join(blockers))
            continue
        if args.dry_run:
            log.info("would sync %-28s %s", slug, dev.get("name") or "")
            continue
        try:
            job = job_service.enqueue(
                "sync_wix_listing", slug,
                requested_by="catalog-sync",
                progress={"confirmation": wix_service.confirmation_token(slug)},
                idempotency_key=f"wix-sync:{slug}",
            )
        except Exception as exc:  # noqa: BLE001 - report and continue the batch
            skipped += 1
            log.error("enqueue failed for %s: %s", slug, exc)
            continue
        enqueued += 1
        log.info("queued %-30s job=%s status=%s",
                 slug, job.get("id"), job.get("status"))

    if args.dry_run:
        log.info("dry run: %d eligible, %d blocked", len(rows) - skipped, skipped)
    else:
        log.info("queued %d, skipped %d, considered %d", enqueued, skipped, len(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
