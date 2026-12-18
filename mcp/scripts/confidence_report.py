# -*- coding: utf-8 -*-
"""Operator report: code-computed confidence of every published listing.

Shows the latest READ -> WRITE -> CHECK revision per development with its
confidence level, the code reasons, the fields rendered N/A and the checker's
audit items (fact suspicions). Read-only and model-free.

Usage:
    python scripts/confidence_report.py
    python scripts/confidence_report.py --level low
    python scripts/confidence_report.py --json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import operations_service  # noqa: E402


def _availability_text(row: dict) -> str:
    availability = row.get("availability")
    if isinstance(availability, dict):
        parts = []
        basis = str(availability.get("status_basis") or "").strip()
        if basis:
            parts.append(f"basis={basis}")
        as_of = str(availability.get("as_of") or "").strip()
        if as_of:
            parts.append(f"as_of={as_of}")
        if parts:
            return " ".join(parts)
        return json.dumps(availability, ensure_ascii=False, sort_keys=True)
    return str(availability or "")


def _table(rows: list[dict]) -> str:
    headers = ["Slug", "Level", "Availability", "Availability confidence",
               "Sources newest", "N/A fields", "Reasons", "Audit"]
    body = []
    for row in rows:
        audit = row.get("audit") or []
        audit_text = "; ".join(
            " ".join(str(part) for part in (
                item.get("field") or item.get("block") or "",
                item.get("problem") or "",
            )).strip()
            for item in audit
            if isinstance(item, dict)
        )
        body.append([
            str(row.get("slug") or ""),
            str(row.get("level") or ""),
            _availability_text(row),
            str(row.get("availability_confidence") or ""),
            str(row.get("sources_newest") or ""),
            ", ".join(row.get("na_fields") or []),
            "; ".join(row.get("reasons") or []),
            audit_text,
        ])
    widths = [
        max([len(headers[index])] + [len(line[index]) for line in body])
        for index in range(len(headers))
    ]
    lines = ["  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for line in body:
        lines.append("  ".join(line[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--level", choices=("high", "medium", "low"),
        help="Only show listings with this confidence level (e.g. --level low)",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON rows")
    args = parser.parse_args(argv)
    rows = operations_service.listing_confidence_report(level=args.level)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(_table(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
