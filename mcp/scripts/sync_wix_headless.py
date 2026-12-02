#!/usr/bin/env python3
"""Publish catalog developments to the susimacdonald Headless Wix site.

This is the MVP path of the rebuild: one consumer, one projection of the catalog,
no per-site pipeline and no legacy tree.

    catalog (mcp_catalog.db) -> Headless `Listings` -> www.susimacdonald.com

What it replaces:

- `wix_service`, which writes the **Editor** project's `Recipes` collection. The
  Editor project is legacy; the site renders the Headless project, so those
  writes publish into a page nothing renders.
- `migrate-payload-to-wix.mjs` in the headless site repo, which is a manual,
  one-off migration through a per-site Payload. This reads the catalog directly.

Safety:

- `--dry-run` is the default. It prints a diff of what differs from the live
  item, so a disagreement is visible before anything is written.
- Only facts the catalog owns are written. Generated prose (`summary`,
  `description`) and classification (`saleStatus`, `featured`) are preserved on
  an existing item.
- Items are matched on `slug`, because Wix's data API always creates new ids.

Usage:
    python scripts/sync_wix_headless.py --dev canopia-villa
    python scripts/sync_wix_headless.py --dev canopia-villa --apply
    python scripts/sync_wix_headless.py --all --limit 20
    python scripts/sync_wix_headless.py --all --limit 20 --apply
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import db, wix_headless  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sync_wix_headless")


def report(result: dict) -> None:
    slug = result["wix_slug"]
    action = result["action"]
    diff = result.get("diff") or {}
    if not diff:
        log.info("%-44s %-7s no changes", slug, action)
        return
    log.info("%-44s %-7s %d field(s) differ", slug, action, len(diff))
    for field, change in diff.items():
        log.info("    %-16s live=%s catalog=%s",
                 field, _short(change["live"]), _short(change["catalog"]))


def _short(value) -> str:
    text = str(value)
    return text if len(text) <= 30 else text[:29] + "…"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG",
                        help="a development to publish (repeatable)")
    parser.add_argument("--all", action="store_true", help="every active development")
    parser.add_argument("--limit", type=int, default=0, help="cap the selection")
    parser.add_argument("--apply", action="store_true",
                        help="write to Wix (default is a dry run)")
    args = parser.parse_args()

    if not args.dev and not args.all:
        parser.error("pass --dev SLUG (repeatable) or --all")

    if not wix_headless.configured():
        log.error("Headless sync is not configured: %s",
                  "; ".join(wix_headless.missing_configuration()))
        return 2

    if args.dev:
        slugs = args.dev
    else:
        rows = db.list_developments(limit=args.limit or 10_000, include_inactive=False)
        slugs = [row["slug"] for row in rows]

    written = failed = unchanged = 0
    for slug in slugs:
        try:
            result = wix_headless.sync_development(slug, dry_run=not args.apply)
        except Exception as exc:  # noqa: BLE001 - report and continue the batch
            failed += 1
            log.error("%-44s failed: %s", slug, exc)
            continue
        report(result)
        if not args.apply:
            continue
        if (result.get("result") or {}).get("action"):
            written += 1
        else:
            unchanged += 1

    if args.apply:
        log.info("applied: %d written, %d failed, %d considered",
                 written, failed, len(slugs))
    else:
        log.info("dry run: %d considered, %d failed (pass --apply to write)",
                 len(slugs), failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
