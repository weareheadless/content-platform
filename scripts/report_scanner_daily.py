#!/usr/bin/env python3
"""Print the MCP scanner's read-only daily operational/action summary."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, scanner_report  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Report daily MCP scanner actions")
    parser.add_argument("--date", help="UTC report date in YYYY-MM-DD form; defaults to today")
    parser.add_argument("--text", action="store_true", help="Render a compact operator-readable summary")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()
    report = scanner_report.daily_summary(report_date=args.date)
    if args.text:
        print(scanner_report.render_text(report))
    else:
        print(json.dumps(report, indent=2 if args.pretty else None, sort_keys=args.pretty))


if __name__ == "__main__":
    main()
