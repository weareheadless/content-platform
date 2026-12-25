#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reconcile the catalog against BrokerCenter, and say what changed.

`sync_basetotal.py` fetches `brokercenter.net/basetotal/` weekly and writes
`data/basetotal_snapshot.json`. Nothing then compares that snapshot to what the
catalog holds, so a development that leaves the page, or whose Drive folder moves,
was invisible — the pipeline kept scanning a stored folder id until it 404'd, and
the only trace was a counter in the sync log (`Removed (not on basetotal): 421`).

This is that missing step, and it is deliberately separate from the scraper: the
scraper owns the page, this owns the catalog's reading of it.

Default is a report. `--apply` writes source presence (present / stale) through
`source_presence`, which can mark a development stale and unfreeze it but can
never archive, unpublish or delete one.

What it will not do, and why:

- **Re-point a moved folder.** 3 developments have a different Drive link than the
  one stored. Changing the mapping is what the scanner reads, so it is a reviewed
  decision, not a crawl side effect.
- **Apply a shared-folder "move".** `akua`, `akua-reserve`, `amaru` and
  `rio-tulum` all point at RAISE GROUP's whole drive. Re-pointing them would make
  four listings read one source. 24 such cases exist and are reported.
- **Archive an absent development.** `calypso` and `cosmos-by-amari` are no longer
  listed; they stay published with a stale notice, because a page that stopped
  listing a building is not evidence the building does not exist.

Usage:
    python scripts/reconcile_brokercenter.py                  # report from the snapshot
    python scripts/reconcile_brokercenter.py --fetch           # fresh page, report only
    python scripts/reconcile_brokercenter.py --fetch --apply   # fresh page, write presence
    python scripts/reconcile_brokercenter.py --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import brokercenter_root as bc  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fetch", action="store_true",
                        help="crawl the live page instead of reading the weekly snapshot")
    parser.add_argument("--apply", action="store_true",
                        help="write source presence (never archives or re-points)")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--as-of", help="date recorded with the presence change")
    args = parser.parse_args()

    try:
        crawl = bc.fetch() if args.fetch else bc.load_snapshot()
    except Exception as exc:  # noqa: BLE001 - a failed crawl is an operator message
        print(f"crawl failed: {exc}", file=sys.stderr)
        return 2

    report = bc.reconcile(crawl)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(bc.summary_text(report))
        if report["absent"]:
            print("\nno longer listed (stays published, marked stale):")
            for slug in report["absent"]:
                print(f"  {slug}")
        if report["moved"]:
            print("\nfolder changed (reported only; re-pointing is a reviewed decision):")
            for item in report["moved"]:
                print(f"  {item['slug']:<24s} {item['stored'][:12]} -> {item['listed'][:12]}")
        if report["shared_folder_conflicts"]:
            print("\nshared developer drive (never re-pointed):")
            for item in report["shared_folder_conflicts"][:8]:
                others = ", ".join(item["shared_with"][:3])
                print(f"  {item['slug']:<24s} folder also claimed by {others}")
            if len(report["shared_folder_conflicts"]) > 8:
                print(f"  … and {len(report['shared_folder_conflicts']) - 8} more")
        if report["new"]:
            print("\nlisted by BrokerCenter, unknown to the catalog:")
            for item in report["new"]:
                print(f"  {item['name']}")

    if not args.apply:
        print("\nreport only; re-run with --apply to record source presence")
        return 0

    try:
        result = bc.apply(report, as_of=args.as_of)
    except Exception as exc:  # noqa: BLE001 - refusal is a safe outcome, surface it
        print(f"apply refused: {exc}", file=sys.stderr)
        return 3
    print(f"\nrecorded: {result['counts']['present']} present, "
          f"{result['counts']['stale']} stale, {result['counts']['untouched']} untouched "
          f"({result['coverage']:.0%} coverage)")
    admitted = bc.admit_new(report)
    print(f"new candidates: {len(admitted['admitted'])} queued for verification, "
          f"{len(admitted['skipped'])} without an own folder, "
          f"{len(admitted['failed'])} refused")
    for item in admitted["failed"]:
        print(f"  {item['name']}: {item['error']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
