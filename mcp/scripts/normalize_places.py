#!/usr/bin/env python3
"""Compute and report canonical geography for the catalogue.

`mcp_server.places` resolves the observed `location`, `zone` and
`structured.region` against the versioned vocabulary in `mcp_server/places_vocabulary.json`.
This script runs that resolver over the catalogue so the result can be reviewed
before anything is stored, and records it per development with `--apply`.

What it does not do: it never rewrites `developments.location` or
`developments.zone`. Those are source observations. The canonical answer lives
in `development_place_assignments` and in the payload's `geography` block.

Usage:
    # report only, reading the live catalog without a write transaction
    python scripts/normalize_places.py

    # one development, with its resolutions
    python scripts/normalize_places.py --dev tringulo

    # persist the assignments (per-development transaction)
    python scripts/normalize_places.py --apply --confirm normalize-places

    # machine-readable report
    python scripts/normalize_places.py --json /tmp/places.json --markdown /tmp/places.md
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, normalize, places  # noqa: E402

QUERY_VERSION = "places-report-1"


def _read_snapshot(path: Path, *, include_inactive: bool) -> tuple[list[dict], dict]:
    """Read developments and their latest published region in one snapshot."""
    uri = f"file:{path}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN")
        clause = "" if include_inactive else " WHERE lifecycle_state='active'"
        developments = [
            dict(row) for row in con.execute(
                "SELECT slug, name, location, zone, property_type, lifecycle_state,"
                f" data_state FROM developments{clause} ORDER BY slug"
            )
        ]
        regions = {}
        for row in con.execute(
            """SELECT r.dev_slug, r.payload_json
                 FROM publication_revisions r
                 JOIN (SELECT dev_slug, MAX(created_at) AS newest
                         FROM publication_revisions
                        WHERE target='mcp' AND status='succeeded'
                        GROUP BY dev_slug) m
                   ON m.dev_slug = r.dev_slug AND m.newest = r.created_at
                WHERE r.target='mcp' AND r.status='succeeded'"""
        ):
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            structured = payload.get("structured") or {}
            regions[row["dev_slug"]] = structured.get("region")
        con.rollback()
        return developments, regions
    finally:
        con.close()


def _assignment(geography: dict, place_type: str) -> dict | None:
    item = geography.get(place_type)
    if not item or item.get("status") == "empty":
        return None
    return {
        "raw_value": item.get("raw"),
        "place_id": item.get("place_id"),
        "status": item.get("status"),
        "method": item.get("method"),
        "reason": item.get("reason"),
        "vocabulary_version": geography["vocabulary_version"],
        "evidence": {
            "raw": geography.get("raw"),
            "issues": geography.get("issues"),
            "sources": item.get("sources"),
            "candidates": item.get("candidates"),
        },
        "as_of": datetime.now(timezone.utc).isoformat(),
    }


def build_report(developments: list[dict], regions: dict) -> dict:
    city = collections.Counter()
    neighbourhood = collections.Counter()
    issues = collections.Counter()
    property_types = collections.Counter()
    unmapped_property_types = collections.Counter()
    unresolved_neighbourhoods = collections.Counter()
    conflict_examples = []
    rows = []

    for dev in developments:
        structured = {"region": regions.get(dev["slug"])}
        geo = places.geography(dev, structured)
        city[geo["city"]["status"]] += 1
        neighbourhood[geo["neighbourhood"]["status"]] += 1
        for issue in geo["issues"]:
            issues[issue] += 1
        if geo["neighbourhood"]["status"] == "unresolved":
            raw = geo["raw"].get("zone") or geo["raw"].get("region")
            if raw:
                unresolved_neighbourhoods[raw] += 1
        if geo["neighbourhood"]["status"] == "conflict" and len(conflict_examples) < 20:
            conflict_examples.append({
                "dev_slug": dev["slug"],
                "zone": geo["raw"].get("zone"),
                "region": geo["raw"].get("region"),
                "candidates": geo["neighbourhood"].get("candidates"),
            })
        canonical_type = normalize.canonical_property_type(dev.get("property_type"))
        if canonical_type:
            property_types[canonical_type] += 1
        else:
            unmapped_property_types[str(dev.get("property_type"))] += 1
        rows.append({
            "dev_slug": dev["slug"],
            "name": dev.get("name"),
            "raw": geo["raw"],
            "city": geo["city"],
            "neighbourhood": geo["neighbourhood"],
            "community": geo["community"],
            "street": geo["street"],
            "issues": geo["issues"],
            "property_type": {
                "raw": dev.get("property_type"),
                "canonical": canonical_type,
            },
        })

    return {
        "query_version": QUERY_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "vocabulary_version": places.vocabulary_version(),
        "population": {
            "developments": len(developments),
            "with_publication": sum(1 for dev in developments if dev["slug"] in regions),
            "with_region": sum(1 for dev in developments
                               if (regions.get(dev["slug"]) or "").strip()),
        },
        "city": dict(city),
        "neighbourhood": dict(neighbourhood),
        "issues": dict(issues.most_common()),
        "unresolved_neighbourhoods": [
            {"value": value, "developments": count}
            for value, count in unresolved_neighbourhoods.most_common(40)
        ],
        "conflict_examples": conflict_examples,
        "property_type": {
            "canonical": dict(property_types.most_common()),
            "unmapped": dict(unmapped_property_types.most_common()),
        },
        "rows": rows,
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# Canonical geography report",
        "",
        f"- query: `{report['query_version']}`",
        f"- generated: {report['generated_at']}",
        f"- vocabulary: `{report['vocabulary_version']}`",
        f"- developments: {report['population']['developments']}",
        "",
        "## City",
        "",
    ]
    for status, count in sorted(report["city"].items()):
        lines.append(f"- `{status}`: {count}")
    lines += ["", "## Neighbourhood", ""]
    for status, count in sorted(report["neighbourhood"].items()):
        lines.append(f"- `{status}`: {count}")
    lines += ["", "## Issues", ""]
    for issue, count in report["issues"].items():
        lines.append(f"- `{issue}`: {count}")
    lines += ["", "## Unresolved neighbourhood values", ""]
    if not report["unresolved_neighbourhoods"]:
        lines.append("None.")
    for item in report["unresolved_neighbourhoods"]:
        lines.append(f"- {item['value']!r}: {item['developments']}")
    lines += ["", "## Property type", ""]
    for canonical, count in report["property_type"]["canonical"].items():
        lines.append(f"- `{canonical}`: {count}")
    for raw, count in report["property_type"]["unmapped"].items():
        lines.append(f"- unmapped {raw!r}: {count}")
    if report["conflict_examples"]:
        lines += ["", "## Zone/region conflicts", ""]
        for item in report["conflict_examples"]:
            lines.append(
                f"- `{item['dev_slug']}`: zone={item['zone']!r} "
                f"region={item['region']!r} candidates={item['candidates']}"
            )
    return "\n".join(lines) + "\n"


def apply_assignments(rows: list[dict]) -> dict:
    """Persist every development's assignment in its own transaction."""
    written = 0
    skipped = 0
    for row in rows:
        slug = row["dev_slug"]
        geography = {
            "vocabulary_version": places.vocabulary_version(),
            "city": row["city"],
            "neighbourhood": row["neighbourhood"],
            "community": row["community"],
            "street": row["street"],
            "raw": row["raw"],
            "issues": row["issues"],
        }
        assignments = {}
        for place_type in ("city", "neighbourhood", "community", "street"):
            item = _assignment(geography, place_type)
            if item:
                assignments[place_type] = item
        if not assignments:
            skipped += 1
            continue
        db.save_development_place_assignments(slug, assignments)
        written += 1
    return {"written": written, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=None,
                        help="catalog path (default: configured catalog)")
    parser.add_argument("--dev", action="append", default=[],
                        help="limit the report to these slugs")
    parser.add_argument("--include-inactive", action="store_true")
    parser.add_argument("--apply", action="store_true",
                        help="store the assignments in the catalog")
    parser.add_argument("--confirm", default=None,
                        help="required with --apply: normalize-places")
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.apply and args.confirm != "normalize-places":
        parser.error("--apply requires --confirm normalize-places")

    db_path = Path(args.db or config.CATALOG_DB)
    if args.apply and db_path.resolve() != Path(config.CATALOG_DB).resolve():
        parser.error("--apply writes only to the configured catalog")

    developments, regions = _read_snapshot(db_path, include_inactive=args.include_inactive)
    if args.dev:
        wanted = set(args.dev)
        developments = [dev for dev in developments if dev["slug"] in wanted]
        missing = wanted - {dev["slug"] for dev in developments}
        if missing:
            parser.error(f"unknown or inactive development(s): {', '.join(sorted(missing))}")

    report = build_report(developments, regions)
    report["database"] = str(db_path)

    if args.json:
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    markdown = render_markdown(report)
    if args.markdown:
        args.markdown.write_text(markdown, encoding="utf-8")

    print(markdown)

    if args.apply:
        result = apply_assignments(report["rows"])
        print(f"assignments written: {result['written']}, skipped: {result['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
