#!/usr/bin/env python3
"""Daily per-site drip job: select, dry-run, optionally live-send, report."""
import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_server import db, drip_job, drip_preview, ingestion_client


def live_env_name(site_id):
    return "DRIP_LIVE_" + re.sub(r"[^A-Za-z0-9]+", "_", site_id).upper()


def live_enabled(site_id, environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get(live_env_name(site_id))
    if value is None:
        return False
    try:
        return int(str(value).strip()) >= 1
    except ValueError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True, help="Ingestion site id")
    parser.add_argument("--live", action="store_true",
                        help="Send clean items after a second dry run")
    parser.add_argument(
        "--limit-new", type=int, default=2,
        help="New items per day (default 2, the Susi cadence; Atlas's 20 comes "
             "from launch_drip_live.sh)")
    parser.add_argument("--limit-change", type=int, default=3)
    parser.add_argument("--limit-recovery", type=int, default=5)
    parser.add_argument("--no-text", action="store_true",
                        help="Do not write missing per-site listing text")
    args = parser.parse_args(argv)

    if args.live and not live_enabled(args.site):
        print(
            f"--live requires {live_env_name(args.site)}=1 in the environment; "
            f"refusing live send for {args.site}",
            file=sys.stderr)
        return 2
    for name in ("limit_new", "limit_change", "limit_recovery"):
        if getattr(args, name) < 0:
            print(f"--{name.replace('_', '-')} must be >= 0", file=sys.stderr)
            return 2

    db.init_db()
    limits = {
        "recovery": args.limit_recovery,
        "change": args.limit_change,
        "new": args.limit_new,
    }
    if args.site == drip_job.SUSI_SITE_ID:
        report = drip_job.run_susi(
            args.site, live=bool(args.live), limits=limits,
            write_text=not args.no_text)
    else:
        conn = db.get_conn()
        ledger = ingestion_client.RevisionLedger(conn, site_id=args.site)
        client = drip_preview.configured_client(site_id=args.site)
        client.ledger = ledger
        report = drip_job.run(
            args.site, client=client, live=bool(args.live), limits=limits,
            write_text=not args.no_text)
    print(json.dumps({
        "site_id": report["site_id"],
        "date": report["date"],
        "live": report["live"],
        "counts": report["counts"],
        "receipt_body_hash": report["receipt_body_hash"],
        "report_paths": report.get("report_paths"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
