#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only market-position report for every active non-rental development.

Opens the live catalog with ``mode=ro``, computes sales progress and served
price/m² positions with ``mcp_server.market_position`` and writes JSON plus a
markdown summary under ``data/reports/``. Nothing is written to the database.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import date
from pathlib import Path

from mcp_server.market_position import build_all

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "mcp_catalog.db"
REPORTS_DIR = ROOT / "data" / "reports"


def _summary(rows: list[dict]) -> dict:
    with_sales = [row for row in rows if row.get("sales_progress")]
    with_change = [
        row for row in with_sales
        if row["sales_progress"].get("change") is not None
    ]
    null_reasons = Counter(
        row["sales_progress"].get("changeNullReason")
        for row in with_sales
        if row["sales_progress"].get("change") is None
        and row["sales_progress"].get("changeNullReason")
    )
    position_rows = [
        row for row in rows
        if row.get("price_position")
        and row["price_position"].get("types")
    ]
    type_count = sum(len(row["price_position"]["types"]) for row in position_rows)
    skipped = Counter()
    for row in rows:
        position = row.get("price_position") or {}
        for item in position.get("skipped") or []:
            skipped[item.get("reason") or "unknown"] += 1
    return {
        "developments": len(rows),
        "withSalesProgress": len(with_sales),
        "salesProgressStale": sum(1 for row in with_sales if row["sales_progress"].get("stale")),
        "withPublishedChange": len(with_change),
        "changeNullReasons": dict(sorted(null_reasons.items())),
        "typesWithPosition": type_count,
        "developmentsWithPosition": len(position_rows),
        "skippedByReason": dict(sorted(skipped.items())),
    }


def _markdown(day: str, rows: list[dict], summary: dict) -> str:
    lines = [f"# Market position — {day}", ""]
    lines.append(f"- Developments: {summary['developments']}")
    lines.append(f"- With sales progress: {summary['withSalesProgress']} "
                 f"(stale over 180 days, not sent: {summary['salesProgressStale']})")
    lines.append(f"- With published change: {summary['withPublishedChange']}")
    reasons = ", ".join(
        f"{reason}: {count}"
        for reason, count in summary["changeNullReasons"].items()
    ) or "none"
    lines.append(f"- Change null reasons: {reasons}")
    lines.append(
        f"- Types with position: {summary['typesWithPosition']} "
        f"(in {summary['developmentsWithPosition']} developments)"
    )
    skipped = ", ".join(
        f"{reason}: {count}"
        for reason, count in summary["skippedByReason"].items()
    ) or "none"
    lines.append(f"- Skipped types by reason: {skipped}")
    lines.append("")

    lines += [
        "## Top 20 by sold share",
        "",
        "| Development | Town | Sold | Units | Sold share | As of | Published change |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    sales_rows = [row for row in rows if row.get("sales_progress")]
    sales_rows.sort(
        key=lambda row: (-row["sales_progress"]["soldShare"], row["slug"])
    )
    for row in sales_rows[:20]:
        sales = row["sales_progress"]
        change = sales.get("change")
        if change:
            change_text = (
                f"{change['fromDate']} → {change['fromSoldShare']:.3f}, "
                f"+{change['soldDelta']} units, "
                f"+{change['shareDeltaPts']} pts, {change['months']} mo"
            )
        else:
            change_text = sales.get("changeNullReason") or "—"
        lines.append(
            f"| {row['slug']} | {row.get('townSlug') or '—'} "
            f"| {sales['sold']} | {sales['unitsPrinted']} "
            f"| {sales['soldShare']:.3f} | {sales['asOf']} | {change_text} |"
        )
    lines.append("")

    lines += [
        "## Published changes",
        "",
        "| Development | Town | From | To | From share | Sold delta | Share delta (pts) | Months |",
        "|---|---|---|---|---:|---:|---:|---:|",
    ]
    change_rows = [
        row for row in rows
        if (row.get("sales_progress") or {}).get("change")
    ]
    change_rows.sort(
        key=lambda row: (
            row["sales_progress"]["change"]["fromDate"],
            row["slug"],
        )
    )
    for row in change_rows:
        sales = row["sales_progress"]
        change = sales["change"]
        lines.append(
            f"| {row['slug']} | {row.get('townSlug') or '—'} "
            f"| {change['fromDate']} | {sales['asOf']} "
            f"| {change['fromSoldShare']:.3f} "
            f"| +{change['soldDelta']} "
            f"| +{change['shareDeltaPts']} "
            f"| {change['months']} |"
        )
    if not change_rows:
        lines.append("| — | — | — | — | — | — | — | — |")
    lines.append("")
    return "\n".join(lines)


def run(day: date, *, db_path: Path = DB_PATH,
        reports_dir: Path = REPORTS_DIR) -> tuple[dict, Path, Path]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        rows = build_all(conn, today=day)
    finally:
        conn.close()
    summary = _summary(rows)
    payload = {
        "date": day.isoformat(),
        "summary": summary,
        "developments": rows,
    }
    reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = reports_dir / f"market-position-{day.isoformat()}.json"
    md_path = reports_dir / f"market-position-{day.isoformat()}.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    md_path.write_text(_markdown(day.isoformat(), rows, summary))
    return payload, json_path, md_path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--today", help="ISO date to use (default: today)")
    args = parser.parse_args()
    day = date.fromisoformat(args.today) if args.today else date.today()
    _payload, json_path, md_path = run(day)
    print(json_path)
    print(md_path)


if __name__ == "__main__":
    main()
