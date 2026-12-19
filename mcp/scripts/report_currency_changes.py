#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only: stored price rows whose currency the reader's own quote contradicts.

The store path used to let the older extract_info currency win over the new
reader's, so a row can say ``currency_basis: "printed"`` with the quote
``PRICE USD`` and store MXN. Under the fix a printed currency always wins.
The reader's own currency field is not stored, only its verbatim quote, so
this report reads the quote: the currency the quote states (USD / MXN) is
compared with the stored currency. No model call, no write (the catalog is
opened ``mode=ro``).

Rows are classified as:

* ``would_change``  — the quote states one currency and the stored one differs;
* ``unresolved``    — printed, but the quote names no currency, or both (a
                      dual-currency list): needs the reader, not this report;
* ``unchanged``     — printed and the stored currency matches the quote;
* inferred rows are not touched by the fix (the old extraction still fills in).

Usage: report_currency_changes.py [--db PATH] [--out FILE] [--list N]
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import config  # noqa: E402

_USD = re.compile(r"\bUSD\b|\bUS\s?\$|\bU\.S\.|d[oó]lar|dollar|\bDLLS?\b|\bUSDT?\b",
                  re.I)
_MXN = re.compile(r"\bMXN\b|\bMXP\b|\bM\.\s?N\.|\bMN\b|\bpesos?\b|\bMX\s?\$",
                  re.I)


def quote_currency(quote) -> str | None:
    """The one currency a printed quote names, or None (none or both)."""
    text = str(quote or "")
    usd, mxn = bool(_USD.search(text)), bool(_MXN.search(text))
    if usd == mxn:
        return None
    return "USD" if usd else "MXN"


def classify_rows(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        """SELECT dev_slug, drive_file_id, currency, type_ranges_json
             FROM price_sqm WHERE type_ranges_json IS NOT NULL"""
    ).fetchall()
    counts: Counter = Counter()
    changes: list[dict] = []
    unresolved: list[dict] = []
    for slug, file_id, stored, raw in rows:
        try:
            envelope = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(envelope, dict) or not envelope.get("reader"):
            counts["no_reader_envelope"] += 1
            continue
        counts["reader_rows"] += 1
        if envelope.get("currency_basis") != "printed":
            counts["inferred_unchanged_by_fix"] += 1
            continue
        counts["printed"] += 1
        stated = quote_currency(envelope.get("currency_quote"))
        stored_code = str(stored or envelope.get("currency") or "").upper()
        item = {"dev_slug": slug, "drive_file_id": file_id,
                "stored": stored_code or None,
                "envelope_currency": envelope.get("currency"),
                "quote": envelope.get("currency_quote"), "quote_says": stated}
        if stated is None:
            counts["unresolved"] += 1
            unresolved.append(item)
        elif stated != stored_code:
            counts["would_change"] += 1
            changes.append(item)
        else:
            counts["unchanged"] += 1
        if str(envelope.get("currency") or "").upper() != stored_code:
            counts["column_envelope_disagree"] += 1
    return {"counts": dict(counts), "would_change": changes,
            "unresolved": unresolved}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(config.CATALOG_DB))
    parser.add_argument("--out", default=None, help="write the full report here")
    parser.add_argument("--list", type=int, default=30,
                        help="rows to print per class (default 30)")
    args = parser.parse_args(argv)
    conn = sqlite3.connect(f"file:{Path(args.db).resolve().as_posix()}?mode=ro",
                           uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        report = classify_rows(conn)
    finally:
        conn.close()
    print("counts:", json.dumps(report["counts"], sort_keys=True))
    for label in ("would_change", "unresolved"):
        print(f"\n{label} ({len(report[label])}):")
        for item in report[label][:args.list]:
            print(f"  {item['dev_slug']} {item['drive_file_id'][:8]} "
                  f"stored={item['stored']} quote={item['quote']!r} "
                  f"quote_says={item['quote_says']}")
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
