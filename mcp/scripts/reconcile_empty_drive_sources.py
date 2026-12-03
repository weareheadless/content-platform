# -*- coding: utf-8 -*-
"""Re-check the Drive sources recorded as "empty" and correct the state.

A `'<id>' in parents` query returns zero results and no error for a folder that
was deleted or had its sharing revoked, so the scanner wrote `complete, 0 files`
and the development looked empty. Measured 2026-12-03: 195 of the 202 developments
carrying that label point at folders that answer HTTP 404.

This re-probes each one through the corrected snapshot path, which checks the
folder exists before listing it, and records the result through the normal state
machine — so an unreachable source becomes `unreachable` and the development is
marked `frozen` with a review case opened, which is what the state machine was
already designed to do.

    python scripts/reconcile_empty_drive_sources.py            # report
    python scripts/reconcile_empty_drive_sources.py --apply

Never deletes a document and never re-ingests anything: it only corrects health.
"""
from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import db, drive, scan_service  # noqa: E402


def empty_sources(limit: int | None = None) -> list[dict]:
    rows = db.get_conn().execute(
        """SELECT s.dev_slug, m.folder_id, m.revision
           FROM drive_scan_state s
           JOIN development_drive_mappings m ON m.dev_slug = s.dev_slug AND m.is_current = 1
           WHERE s.source_health = 'empty'
           ORDER BY s.dev_slug""",
    ).fetchall()
    result = [dict(row) for row in rows]
    return result[:limit] if limit else result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="record the corrected state; without it, report only")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    db.init_db()
    sources = empty_sources(limit=args.limit)
    outcomes: collections.Counter = collections.Counter()
    detail: list[dict] = []

    for source in sources:
        slug = str(source["dev_slug"])
        folder_id = str(source["folder_id"])
        development = db.get_development(slug)
        if not development:
            outcomes["unknown_development"] += 1
            continue
        try:
            snapshot = drive.list_folder_snapshot(folder_id)
        except Exception as error:  # noqa: BLE001 - one folder must not stop the run
            outcomes["probe_failed"] += 1
            print(f"  probe failed {slug:34s} {type(error).__name__}: {str(error)[:70]}",
                  file=sys.stderr)
            continue
        outcomes[snapshot.status] += 1
        detail.append({"dev_slug": slug, "status": snapshot.status,
                       "files": len(snapshot.files), "error_code": snapshot.error_code})
        if args.apply:
            scan_service.record_snapshot(development, snapshot,
                                        mapping_revision=source["revision"])

    print()
    print(f"sources re-probed : {len(sources)}")
    for outcome in ("complete", "partial", "unreachable", "failed",
                    "probe_failed", "unknown_development"):
        print(f"  {outcome:20s}: {outcomes.get(outcome, 0)}")
    if args.apply:
        states = dict(db.get_conn().execute(
            """SELECT COALESCE(d.data_state,'(none)'), COUNT(*)
               FROM developments d
               WHERE d.slug IN (SELECT dev_slug FROM drive_scan_state)
               GROUP BY 1"""))
        print(f"  development states : {states}")
    else:
        dead = [row for row in detail if row["status"] == "unreachable"]
        print(f"  would mark frozen  : {len(dead)} (unreachable)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
