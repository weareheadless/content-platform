# -*- coding: utf-8 -*-
"""The pipeline funnel: where developments actually die.

The Operations view answers "what is the state of this development". It does not
answer the question an owner asks first: *of everything we know about, how many
become a live listing, and where do the rest stop?* That answer is a funnel, and
it is the only honest way to describe this pipeline's progress.

The shape is a **trunk with three projections**, not a chain:

    known → active → mapped → scanned → documents → extracted → facts
                                                          │
                                        ┌─────────────────┼─────────────────┐
                                        ▼                 ▼                 ▼
                                   MCP published     Wix listing      Casamigo product

Wix and Casamigo are two consumers of the same facts, so they are parallel legs.
Chaining them would report "not on Casamigo" as a Wix loss and make the larger
consumer look like a failure of the smaller one.

Steps count what the catalog **holds**, not present-day health. A development
whose folder stopped answering still holds its documents; folding "is it
answering now" into the trunk makes counts jump for reasons unrelated to
progress. Health is reported beside the funnel, where it belongs.

Every drop names a reason, and the reasons are specific to that transition.
A generic reason list attributes "no drive mapping" to a documents → extraction
drop, which is true of the row but not of the drop.
"""
from __future__ import annotations

from . import db

TRUNK = [
    ("known", "Known", "1=1"),
    ("active", "Active", "d.lifecycle_state = 'active'"),
    ("mapped", "Drive mapped",
     "EXISTS (SELECT 1 FROM development_drive_mappings m "
     "WHERE m.dev_slug=d.slug AND m.is_current=1)"),
    ("scanned", "Folder scanned",
     "EXISTS (SELECT 1 FROM drive_scan_attempts a "
     "WHERE a.dev_slug=d.slug AND a.snapshot_status='complete')"),
    ("documents", "Documents",
     "EXISTS (SELECT 1 FROM documents x WHERE x.dev_slug=d.slug)"),
    ("extracted", "Extracted",
     "EXISTS (SELECT 1 FROM extracted e WHERE e.dev_slug=d.slug)"),
    ("facts", "Facts",
     "EXISTS (SELECT 1 FROM price_sqm p WHERE p.dev_slug=d.slug)"),
]

# Consumers project the same facts. Each leg starts at `facts`.
LEGS = [
    ("mcp", "MCP published",
     "EXISTS (SELECT 1 FROM publication_revisions r WHERE r.dev_slug=d.slug "
     "AND r.target='mcp' AND r.status='succeeded')"),
    ("wix", "Wix listing",
     "EXISTS (SELECT 1 FROM wix_links w WHERE w.dev_slug=d.slug AND w.link_state='linked')"),
    ("casamigo", "Casamigo product",
     "EXISTS (SELECT 1 FROM publication_revisions r WHERE r.dev_slug=d.slug "
     "AND r.target='casamigo')"),
]

# Why a row is missing from the *next* step, per transition, most-specific first.
# A row is attributed to the first reason that applies so the reasons sum to the
# drop rather than overlapping.
DROP_REASONS = {
    ("known", "active"): [
        ("archived", "Archived by an owner", "d.lifecycle_state = 'archived'"),
        ("candidate", "Never promoted from candidate", "d.lifecycle_state = 'candidate'"),
    ],
    ("active", "mapped"): [
        ("no_mapping", "No drive folder to scan",
         "NOT EXISTS (SELECT 1 FROM development_drive_mappings m "
         "WHERE m.dev_slug=d.slug AND m.is_current=1)"),
    ],
    ("mapped", "scanned"): [
        ("unreachable", "Folder does not answer",
         "EXISTS (SELECT 1 FROM drive_scan_state s WHERE s.dev_slug=d.slug "
         "AND s.source_health='unreachable')"),
        ("empty", "Folder is empty",
         "EXISTS (SELECT 1 FROM drive_scan_state s WHERE s.dev_slug=d.slug "
         "AND s.source_health='empty')"),
        ("never_scanned", "Never scanned",
         "NOT EXISTS (SELECT 1 FROM drive_scan_state s WHERE s.dev_slug=d.slug)"),
    ],
    ("scanned", "documents"): [
        ("no_files", "Drive returned zero files",
         "NOT EXISTS (SELECT 1 FROM documents x WHERE x.dev_slug=d.slug)"),
    ],
    ("documents", "extracted"): [
        ("no_text", "Documents produced no text",
         "NOT EXISTS (SELECT 1 FROM extracted e WHERE e.dev_slug=d.slug)"),
    ],
    ("extracted", "facts"): [
        ("no_price", "No price or size in the text",
         "NOT EXISTS (SELECT 1 FROM price_sqm p WHERE p.dev_slug=d.slug)"),
    ],
    ("facts", "mcp"): [
        ("no_publication", "No MCP publication yet",
         "NOT EXISTS (SELECT 1 FROM publication_revisions r "
         "WHERE r.dev_slug=d.slug AND r.target='mcp')"),
    ],
    ("facts", "wix"): [
        ("not_linked", "Not linked to a Wix item",
         "NOT EXISTS (SELECT 1 FROM wix_links w WHERE w.dev_slug=d.slug)"),
        ("draft_only", "Linked but never published",
         "EXISTS (SELECT 1 FROM wix_links w WHERE w.dev_slug=d.slug "
         "AND w.link_state != 'linked')"),
    ],
    ("facts", "casamigo"): [
        ("no_product", "No Casamigo product",
         "NOT EXISTS (SELECT 1 FROM publication_revisions r "
         "WHERE r.dev_slug=d.slug AND r.target='casamigo')"),
    ],
}

# Present-day source health for active developments, beside the funnel.
HEALTH_KEYS = ["healthy", "empty", "unreachable", "transient_error", "never_scanned"]
HEALTH_LABELS = {
    "healthy": "Answering", "empty": "Empty folder", "unreachable": "Does not answer",
    "transient_error": "Intermittent", "never_scanned": "Never scanned",
}


def funnel() -> dict:
    """Count the trunk and the consumer legs, attributing every drop."""
    conn = db.get_conn()
    steps = [{"key": key, "label": label,
              "count": conn.execute(
                  f"SELECT COUNT(*) FROM developments d WHERE {_predicate(key)}"
              ).fetchone()[0]}
             for key, label, _ in TRUNK]

    drops = []
    for previous, current in zip(steps, steps[1:]):
        lost = previous["count"] - current["count"]
        drops.append({
            "from": previous["key"], "to": current["key"], "lost": lost,
            "reasons": _attribute(previous["key"], current["key"], max(lost, 0)),
        })

    facts_count = steps[-1]["count"]
    consumers = []
    for key, label, predicate in LEGS:
        count = conn.execute(
            f"SELECT COUNT(*) FROM developments d WHERE ({predicate}) AND "
            f"({_predicate('facts')})").fetchone()[0]
        consumers.append({
            "key": key, "label": label, "count": count,
            "of": facts_count, "lost": facts_count - count,
            "reasons": _attribute("facts", key, max(facts_count - count, 0)),
        })

    return {
        "steps": steps,
        "drops": drops,
        "consumers": consumers,
        "health": _health(),
        "total": steps[0]["count"] if steps else 0,
        "facts": facts_count,
    }


def _predicate(stage: str) -> str:
    # Imported documents and old readings can outlive a mapping or predate
    # complete scans. Count a row only if it reached every preceding step.
    conditions = []
    for key, _label, predicate in TRUNK:
        conditions.append(f"({predicate})")
        if key == stage:
            return " AND ".join(conditions)
    for key, _label, predicate in LEGS:
        if key == stage:
            return predicate
    raise ValueError(f"unknown funnel stage: {stage}")


def _health() -> dict:
    rows = db.get_conn().execute(
        """SELECT COALESCE(s.source_health,'never_scanned'), COUNT(*)
             FROM developments d
             LEFT JOIN drive_scan_state s ON s.dev_slug=d.slug
            WHERE d.lifecycle_state='active'
            GROUP BY 1"""
    ).fetchall()
    counts = {row[0]: row[1] for row in rows}
    return {key: {"label": HEALTH_LABELS[key], "count": counts.get(key, 0)}
            for key in HEALTH_KEYS}


def _attribute(stage: str, next_stage: str, limit: int) -> list[dict]:
    """Explain the loss between two steps, most-specific reason first.

    The population is rows *at* `stage` that are not at `next_stage`, so the
    reasons always describe the step being explained rather than the whole
    catalog.
    """
    if limit <= 0:
        return []
    conn = db.get_conn()
    stage_predicate = _predicate(stage)
    next_predicate = _predicate(next_stage)
    rules = DROP_REASONS[stage, next_stage]
    # Count each development under its first matching reason, even if
    # multiple predicates apply to it.
    cases = " ".join(f"WHEN ({predicate}) THEN {i}"
                     for i, (_, _, predicate) in enumerate(rules))
    rows = conn.execute(
        f"""SELECT CASE {cases} ELSE {len(rules)} END, COUNT(*)
              FROM developments d
             WHERE ({stage_predicate}) AND ({next_predicate}) IS NOT TRUE
             GROUP BY 1 ORDER BY 1"""
    )
    labels = [(key, label) for key, label, _ in rules] + [("other", "Other")]
    return [{"key": labels[i][0], "label": labels[i][1], "count": count}
            for i, count in rows]


def monotonic_problems() -> list[str]:
    """Trunk stages whose count exceeds the previous one, which would be a broken funnel."""
    problems = []
    previous = None
    for step in funnel()["steps"]:
        if previous and step["count"] > previous["count"]:
            problems.append(
                f"{step['key']} ({step['count']}) exceeds {previous['key']} "
                f"({previous['count']}): the stages are not nested"
            )
        previous = step
    return problems
