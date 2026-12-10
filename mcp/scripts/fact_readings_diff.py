#!/usr/bin/env python3
"""Show which published listings a settled fact reading would change.

Read-only. For every development with an active reading, compare the last
approved MCP payload with the payload composed with the reading applied. Nothing
is republished and nothing is written; this is the diff to review before a
revision is approved.

Usage:
    python scripts/fact_readings_diff.py
    python scripts/fact_readings_diff.py --dev maia
    python scripts/fact_readings_diff.py --json /tmp/readings.json --markdown /tmp/readings.md

The comparison is field-level: `23.4` and `23.40` are the same, `23.4` and
`23.5` are not. A typology reading is reported but does not change the
development field.
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import catalog, db, facts  # noqa: E402

QUERY_VERSION = "fact-readings-diff-1"


def _same(left, right) -> bool:
    if facts.values_equal(left, right):
        return True
    return left == right


def build_diff(dev_slugs: list[str] | None = None) -> dict:
    try:
        readings = db.list_fact_readings(active_only=True)
    except Exception as exc:  # additive table; the live catalog may predate it
        if "no such table" not in str(exc).casefold():
            raise
        return {
            "query_version": QUERY_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "developments": 0,
            "readings": 0,
            "changed": 0,
            "unpublished": 0,
            "rows": [],
            "missing": [],
            "note": "fact_readings table not found; the additive schema has not run yet",
        }
    if dev_slugs:
        wanted = set(dev_slugs)
        readings = [item for item in readings if item["dev_slug"] in wanted]

    by_dev = collections.defaultdict(list)
    for reading in readings:
        by_dev[reading["dev_slug"]].append(reading)

    rows = []
    missing = []
    for slug in sorted(by_dev):
        dev = db.get_development(slug)
        if not dev:
            missing.append({"dev_slug": slug, "reason": "development not found"})
            continue
        published = db.get_latest_publication_revision(slug, "mcp")
        approved = (published or {}).get("payload") or {}
        approved_structured = approved.get("structured") or {}
        current = catalog.build_payload(dev, include_published=False)
        current_structured = current.get("structured") or {}
        for reading in by_dev[slug]:
            field = reading["field_name"]
            scope = reading["scope"]
            applied = scope == "development" and field in facts.READABLE_FIELDS
            old = approved_structured.get(field) if approved else None
            new = current_structured.get(field) if applied else old
            rows.append({
                "dev_slug": slug,
                "name": dev.get("name"),
                "field": field,
                "scope": scope,
                "approved": old,
                "resolved": new,
                "changed": bool(published) and not _same(old, new),
                "published": bool(published),
                "applied": applied,
                "source": reading.get("source_label"),
                "quote": reading.get("source_quote"),
                "reading_version": reading.get("reading_version"),
                "created_at": reading.get("created_at"),
            })

    return {
        "query_version": QUERY_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "developments": len(by_dev),
        "readings": len(readings),
        "changed": sum(1 for row in rows if row["changed"]),
        "unpublished": sum(1 for row in rows if not row["published"]),
        "rows": rows,
        "missing": missing,
    }


def render_markdown(diff: dict) -> str:
    lines = [
        "# Fact readings diff",
        "",
        f"- query: `{diff['query_version']}`",
        f"- generated: {diff['generated_at']}",
        f"- developments with readings: {diff['developments']}",
        f"- readings: {diff['readings']}",
        f"- published fields that would change: {diff['changed']}",
        f"- readings on unpublished developments: {diff['unpublished']}",
        "",
    ]
    if diff.get("note"):
        lines.append(f"**Note:** {diff['note']}")
        lines.append("")
    if not diff["rows"]:
        lines.append("No active readings.")
        return "\n".join(lines) + "\n"
    lines += [
        "| Development | Field | Scope | Approved | Resolved | Source |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in diff["rows"]:
        marker = " **changed**" if row["changed"] else ""
        lines.append(
            f"| {row['dev_slug']} | {row['field']} | {row['scope']} | "
            f"{row['approved']!r} | {row['resolved']!r}{marker} | {row['source']} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="append", default=[])
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)

    diff = build_diff(args.dev or None)
    if args.json:
        args.json.write_text(
            json.dumps(diff, indent=2, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8",
        )
    markdown = render_markdown(diff)
    if args.markdown:
        args.markdown.write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
