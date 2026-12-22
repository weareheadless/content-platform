#!/usr/bin/env python3
"""Read-only baseline census of the listings pipeline.

One timestamp, one snapshot, explicit population definitions. This replaces the
habit of comparing counts taken from different queries at different moments:
every number below is read inside a single SQLite read transaction, so a running
scanner cannot move the ground between two statements.

The output is a report, not a certification. It names what is measurable
locally; a `linked` row is not proof that a public page currently serves the
item, and a `price_sqm` row is not a usable price.

Usage:
    python scripts/pipeline_census.py
    python scripts/pipeline_census.py --json /tmp/census.json --markdown /tmp/census.md

Read-only: the script refuses to write to the catalog and never imports the
scanner, extraction or publication code paths.
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, facts, normalize, places  # noqa: E402

QUERY_VERSION = "pipeline-census-1"
PRICE_COLUMNS = (
    "studio", "price_1_bed", "price_2_bed", "price_3_bed",
    "price_4_bed", "penthouse", "villa", "general",
)


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _count(con: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    row = con.execute(sql, params).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _latest_publications(con: sqlite3.Connection) -> dict[str, dict]:
    """Latest succeeded MCP revision per development, with its payload."""
    latest = {}
    for row in con.execute(
        """SELECT r.dev_slug, r.payload_json, r.created_at
             FROM publication_revisions r
             JOIN (SELECT dev_slug, MAX(created_at) AS newest
                     FROM publication_revisions
                    WHERE target='mcp' AND status='succeeded'
                    GROUP BY dev_slug) m
               ON m.dev_slug = r.dev_slug AND m.newest = r.created_at
            WHERE r.target='mcp' AND r.status='succeeded'"""
    ):
        try:
            payload = json.loads(row[1])
        except (TypeError, ValueError):
            continue
        latest[row[0]] = {"payload": payload, "created_at": row[2]}
    return latest


def build_census(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN")  # one snapshot for every query below
        now = datetime.now(timezone.utc)
        since = (now - timedelta(days=7)).isoformat()

        population = {
            "developments": _count(con, "SELECT COUNT(*) FROM developments"),
            "active": _count(con, "SELECT COUNT(*) FROM developments WHERE lifecycle_state='active'"),
            "data_current": _count(con, "SELECT COUNT(*) FROM developments WHERE data_state='current'"),
            "with_documents": _count(con, "SELECT COUNT(DISTINCT dev_slug) FROM documents"),
            "with_extracted": _count(con, "SELECT COUNT(DISTINCT dev_slug) FROM extracted"),
        }
        population["by_lifecycle"] = {
            row[0]: row[1] for row in con.execute(
                "SELECT lifecycle_state, COUNT(*) FROM developments GROUP BY 1 ORDER BY 2 DESC"
            )
        }
        population["by_data_state"] = {
            row[0]: row[1] for row in con.execute(
                "SELECT data_state, COUNT(*) FROM developments GROUP BY 1 ORDER BY 2 DESC"
            )
        }

        mapping = {
            "current_verified_development_root": _count(
                con,
                """SELECT COUNT(DISTINCT dev_slug) FROM development_drive_mappings
                    WHERE is_current=1 AND mapping_state='verified'
                      AND folder_kind='development_root'""",
            ),
            "current_unreachable": _count(
                con,
                """SELECT COUNT(DISTINCT dev_slug) FROM development_drive_mappings
                    WHERE is_current=1 AND mapping_state='unreachable'""",
            ),
            "mapped_but_no_documents": _count(
                con,
                """SELECT COUNT(DISTINCT m.dev_slug) FROM development_drive_mappings m
                    WHERE m.is_current=1 AND m.mapping_state='verified'
                      AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.dev_slug=m.dev_slug)""",
            ),
        }

        documents = {
            "documents": _count(con, "SELECT COUNT(*) FROM documents"),
            "images": _count(
                con, "SELECT COUNT(*) FROM documents WHERE doc_type='image'"
            ),
            "extracted_readings": _count(con, "SELECT COUNT(*) FROM extracted"),
        }

        facts = {
            "developments_with_price_sqm_row": _count(
                con, "SELECT COUNT(DISTINCT dev_slug) FROM price_sqm"
            ),
            "developments_with_priced_column": _count(
                con,
                "SELECT COUNT(DISTINCT dev_slug) FROM price_sqm WHERE "
                + " OR ".join(f"{column} IS NOT NULL" for column in PRICE_COLUMNS),
            ),
            "developments_with_size": _count(
                con,
                """SELECT COUNT(DISTINCT dev_slug) FROM price_sqm
                    WHERE size_m2_min IS NOT NULL OR size_m2_max IS NOT NULL""",
            ),
            "fact_overrides": _count(con, "SELECT COUNT(*) FROM development_fact_overrides"),
        }

        published = _latest_publications(con)
        publication = {
            "developments_with_approved_mcp_revision": len(published),
            "newest_revision": max(
                (item["created_at"] for item in published.values()), default=None
            ),
        }

        linked = {
            row[0] for row in con.execute(
                "SELECT dev_slug FROM wix_links WHERE link_state='linked'"
            )
        }
        published_slugs = set(published)
        active_current = {
            row[0] for row in con.execute(
                "SELECT slug FROM developments WHERE lifecycle_state='active' AND data_state='current'"
            )
        }
        verified_mapping = {
            row[0] for row in con.execute(
                """SELECT DISTINCT dev_slug FROM development_drive_mappings
                    WHERE is_current=1 AND mapping_state='verified'
                      AND folder_kind='development_root'"""
            )
        }
        updatable = linked & published_slugs & active_current & verified_mapping
        eligible = published_slugs & active_current & verified_mapping

        consumers = {
            "susi_linked": len(linked),
            "susi_updatable": len(updatable),
            "susi_linked_without_mcp_revision": len(linked - published_slugs),
            "susi_eligible_not_linked": len(eligible - linked),
            "casamigo_linked": _count(
                con,
                """SELECT COUNT(*) FROM webflow_development_links
                    WHERE collection_kind='property_listings' AND link_state='linked'""",
            ) if _table_exists(con, "webflow_development_links") else 0,
            "atlas_receipts": _count(con, "SELECT COUNT(*) FROM emdash_receipts")
            if _table_exists(con, "emdash_receipts") else None,
        }

        review = {
            "open_cases": _count(
                con, "SELECT COUNT(*) FROM catalog_review_cases WHERE status='open'"
            ),
            "by_type": {
                row[0]: row[1] for row in con.execute(
                    """SELECT case_type, COUNT(*) FROM catalog_review_cases
                        WHERE status='open' GROUP BY 1 ORDER BY 2 DESC"""
                )
            },
            "listing_decisions": {
                row[0]: row[1] for row in con.execute(
                    """SELECT decision, COUNT(*) FROM listing_review_decisions
                        GROUP BY 1 ORDER BY 2 DESC"""
                )
            } if _table_exists(con, "listing_review_decisions") else {},
        }

        jobs = {
            "queued": _count(con, "SELECT COUNT(*) FROM pipeline_jobs WHERE status='queued'"),
            "running": _count(con, "SELECT COUNT(*) FROM pipeline_jobs WHERE status='running'"),
            "last_7_days": {
                f"{row[0]}:{row[1]}": row[2] for row in con.execute(
                    """SELECT job_type, status, COUNT(*) FROM pipeline_jobs
                        WHERE created_at >= ? GROUP BY 1,2 ORDER BY 3 DESC""",
                    (since,),
                )
            },
        }

        coverage = _payload_coverage(published)
        con.rollback()
    finally:
        con.close()

    return {
        "query_version": QUERY_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "database": str(path),
        "population_definitions": {
            "susi_updatable": "linked AND approved MCP revision AND active AND data_state=current AND current verified development_root mapping",
            "susi_eligible_not_linked": "approved MCP revision AND active AND data_state=current AND current verified development_root mapping, minus linked",
            "published": "a succeeded publication_revisions row with target='mcp'; not proof the public page is live",
            "priced": "a price_sqm row with at least one non-null priced column; not a parsed price range",
        },
        "population": population,
        "mapping": mapping,
        "documents": documents,
        "facts": facts,
        "publication": publication,
        "consumers": consumers,
        "review": review,
        "jobs": jobs,
        "payload_coverage": coverage,
    }


def _payload_coverage(published: dict[str, dict]) -> dict:
    coverage = collections.Counter()
    description_lengths = []
    geography = collections.Counter()
    geography_issues = collections.Counter()
    property_types = collections.Counter()
    unmapped_types = collections.Counter()
    typed = collections.Counter()
    typed_issues = collections.Counter()
    unpriced = []
    for slug, item in published.items():
        payload = item["payload"]
        structured = payload.get("structured") or {}
        development = payload.get("development") or {}
        price = structured.get("price_range") or development.get("price_range")
        parsed = normalize.parse_price_range(price) if price else {}
        if parsed.get("min") is None:
            coverage["price_missing_or_unparsed"] += 1
            unpriced.append(slug)
        else:
            coverage["price_parsed"] += 1
        if structured.get("currency"):
            coverage["currency_present"] += 1
        if structured.get("bedrooms_min") is not None or structured.get("bedrooms_max") is not None:
            coverage["bedrooms_present"] += 1
        if structured.get("size_m2_min") is not None or structured.get("size_m2_max") is not None:
            coverage["size_present"] += 1
        if structured.get("developer_name") or development.get("developer"):
            coverage["developer_present"] += 1
        if structured.get("amenities"):
            coverage["amenities_present"] += 1
        description = str(structured.get("description") or "").strip()
        description_lengths.append(len(description))
        if len(description) < 120:
            coverage["description_short"] += 1

        geo = places.geography(development, structured)
        geography[geo["city"]["status"]] += 1
        geography[f"neighbourhood:{geo['neighbourhood']['status']}"] += 1
        for issue in geo["issues"]:
            geography_issues[issue] += 1
        canonical_type = normalize.canonical_property_type(development.get("property_type"))
        if canonical_type:
            property_types[canonical_type] += 1
        else:
            unmapped_types[str(development.get("property_type"))] += 1

        typed_facts = facts.typed_facts(structured, development)
        typed[f"price:{typed_facts['price_status']}"] += 1
        typed[f"price_basis:{typed_facts['price']['basis']}"] += 1
        if (typed_facts.get("delivery") or {}).get("planned_in_past"):
            typed["delivery:planned_in_past"] += 1
        for issue in typed_facts["area_issues"]:
            typed_issues[f"area:{issue['code']}"] += 1
        for conflict in typed_facts["conflicts"]:
            typed_issues[f"conflict:{conflict['status']}"] += 1

    description_lengths.sort()
    return {
        "published": len(published),
        "fields": dict(coverage),
        "description_chars": {
            "min": description_lengths[0] if description_lengths else None,
            "median": description_lengths[len(description_lengths) // 2]
            if description_lengths else None,
            "max": description_lengths[-1] if description_lengths else None,
        },
        "geography": dict(geography),
        "geography_issues": dict(geography_issues.most_common()),
        "property_type": dict(property_types.most_common()),
        "property_type_unmapped": dict(unmapped_types.most_common()),
        "typed_facts": dict(typed.most_common()),
        "typed_issues": dict(typed_issues.most_common()),
        "unpriced_examples": unpriced[:20],
    }


def render_markdown(census: dict) -> str:
    lines = [
        "# Pipeline census",
        "",
        f"- query: `{census['query_version']}`",
        f"- generated: {census['generated_at']}",
        f"- database: `{census['database']}`",
        "",
        "## Population",
        "",
    ]
    for key, value in census["population"].items():
        if isinstance(value, dict):
            continue
        lines.append(f"- {key}: {value}")
    lines += ["", "### By lifecycle", ""]
    for key, value in census["population"]["by_lifecycle"].items():
        lines.append(f"- `{key}`: {value}")
    lines += ["", "### By data state", ""]
    for key, value in census["population"]["by_data_state"].items():
        lines.append(f"- `{key}`: {value}")

    for section in ("mapping", "documents", "facts", "publication", "consumers"):
        lines += ["", f"## {section.title()}", ""]
        for key, value in census[section].items():
            lines.append(f"- {key}: {value}")

    lines += ["", "## Review", ""]
    lines.append(f"- open cases: {census['review']['open_cases']}")
    for key, value in census["review"]["by_type"].items():
        lines.append(f"- `{key}`: {value}")
    for key, value in census["review"].get("listing_decisions", {}).items():
        lines.append(f"- listing review `{key}`: {value}")

    lines += ["", "## Jobs", ""]
    lines.append(f"- queued: {census['jobs']['queued']}")
    lines.append(f"- running: {census['jobs']['running']}")
    for key, value in census["jobs"]["last_7_days"].items():
        lines.append(f"- `{key}`: {value}")

    coverage = census["payload_coverage"]
    lines += ["", "## Published payload coverage", ""]
    lines.append(f"- published: {coverage['published']}")
    for key, value in coverage["fields"].items():
        lines.append(f"- {key}: {value}")
    lines.append(
        f"- description chars min/median/max: {coverage['description_chars']['min']}"
        f" / {coverage['description_chars']['median']}"
        f" / {coverage['description_chars']['max']}"
    )
    lines += ["", "### Geography", ""]
    for key, value in coverage["geography"].items():
        lines.append(f"- `{key}`: {value}")
    for key, value in coverage["geography_issues"].items():
        lines.append(f"- issue `{key}`: {value}")
    lines += ["", "### Property type", ""]
    for key, value in coverage["property_type"].items():
        lines.append(f"- `{key}`: {value}")
    for key, value in coverage["property_type_unmapped"].items():
        lines.append(f"- unmapped {key!r}: {value}")
    lines += ["", "### Typed facts", ""]
    for key, value in coverage["typed_facts"].items():
        lines.append(f"- `{key}`: {value}")
    for key, value in coverage["typed_issues"].items():
        lines.append(f"- issue `{key}`: {value}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(config.CATALOG_DB))
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)

    path = Path(args.db)
    if not path.exists():
        parser.error(f"catalog not found: {path}")
    census = build_census(path)
    if args.json:
        args.json.write_text(json.dumps(census, indent=2, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    markdown = render_markdown(census)
    if args.markdown:
        args.markdown.write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
