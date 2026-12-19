# -*- coding: utf-8 -*-
"""Market-data ETL: wide price tables -> long, historised observations.

The legacy ``price_sqm`` / ``price_sqm_history`` tables store one typology per
column (a Qdrant-era shape). ``price_observations`` is the long-format fact
table the market-data model builds on; this module unpivots the wide rows into
it without touching the originals (consumers can migrate at their own pace).
"""
from __future__ import annotations

import logging

from . import db

log = logging.getLogger(__name__)

UNIT_TYPE_BY_COLUMN = {
    "studio": "studio",
    "price_1_bed": "1_bed",
    "price_2_bed": "2_bed",
    "price_3_bed": "3_bed",
    "price_4_bed": "4_plus",
    "penthouse": "penthouse",
    "villa": "villa",
    "general": "general",
}


def _valid_dev_slugs(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT slug FROM developments")}


def _observed_at_map(conn) -> dict[tuple[str, str], str]:
    """Document modified_time per (dev_slug, drive_file_id), when known."""
    return {
        (row["dev_slug"], row["drive_file_id"]): row["modified_time"]
        for row in conn.execute(
            """SELECT dev_slug, drive_file_id, MAX(modified_time) AS modified_time
               FROM documents
               WHERE modified_time IS NOT NULL AND modified_time != ''
               GROUP BY dev_slug, drive_file_id"""
        )
    }


def backfill_price_observations(*, dry_run: bool = False,
                                limit: int | None = None) -> dict:
    """Unpivot ``price_sqm_history`` + missing ``price_sqm`` rows.

    History is the primary source; current rows without a history baseline are
    added so no live value is lost. Idempotent via the UNIQUE key on
    (dev_slug, unit_type, source_drive_file_id, captured_at).
    """
    conn = db.get_conn()
    valid = _valid_dev_slugs(conn)
    observed = _observed_at_map(conn)

    history_pairs = {
        (row["dev_slug"], row["drive_file_id"])
        for row in conn.execute(
            "SELECT DISTINCT dev_slug, drive_file_id FROM price_sqm_history"
        )
    }

    created = inserted = skipped_dup = skipped_invalid = 0
    by_unit: dict[str, int] = {}
    by_source: dict[str, int] = {}

    sources = (
        ("price_sqm_history", "captured_at"),
        ("price_sqm", "updated_at"),
    )
    scanned_per_source: dict[str, int] = {}
    for table, captured_column in sources:
        source_inserted = 0
        scanned = 0
        # A removed document's history rows are marked `expired_at`: history
        # keeps them, but they are not unpivoted into market observations.
        where = (" WHERE " + db.history_live_clause(conn)
                 if table == "price_sqm_history" else "")
        for row in conn.execute(f"SELECT * FROM {table}{where}"):
            if limit is not None and scanned >= limit:
                break
            scanned += 1
            record = dict(row)
            dev_slug = record.get("dev_slug")
            captured_at = record.get(captured_column)
            file_id = record.get("drive_file_id")
            if table == "price_sqm" and (dev_slug, file_id) in history_pairs:
                continue  # already represented by its history baseline
            if not dev_slug or dev_slug not in valid or not captured_at:
                skipped_invalid += 1
                continue
            currency = str(record.get("currency") or "USD").strip().upper()
            if currency in ("", "UNKNOWN", "NONE"):
                currency = "USD"
            for column, unit_type in UNIT_TYPE_BY_COLUMN.items():
                try:
                    pps = float(record.get(column))
                except (TypeError, ValueError):
                    continue
                if pps <= 0:
                    continue
                created += 1
                item = {
                    "dev_slug": dev_slug,
                    "unit_type": unit_type,
                    "currency": currency,
                    "price_per_m2": pps,
                    "size_m2_min": record.get("size_m2_min"),
                    "size_m2_max": record.get("size_m2_max"),
                    "observed_at": observed.get((dev_slug, file_id)),
                    "captured_at": captured_at,
                    "source_drive_file_id": file_id,
                }
                if dry_run:
                    by_unit[unit_type] = by_unit.get(unit_type, 0) + 1
                    source_inserted += 1
                    continue
                if db.insert_price_observation(item):
                    inserted += 1
                    source_inserted += 1
                    by_unit[unit_type] = by_unit.get(unit_type, 0) + 1
                else:
                    skipped_dup += 1
        by_source[table] = source_inserted
        scanned_per_source[table] = scanned

    return {
        "status": "dry_run" if dry_run else "ok",
        "created": created,
        "inserted": inserted,
        "skipped_duplicate": skipped_dup,
        "skipped_invalid": skipped_invalid,
        "by_unit_type": by_unit,
        "by_source": by_source,
        "scanned": scanned_per_source,
    }


def observation_summary() -> dict:
    """Counts per unit type / currency, for CLI output and sanity checks."""
    rows = db.get_conn().execute(
        """SELECT unit_type, currency, COUNT(*) AS n,
                  MIN(captured_at) AS first_at, MAX(captured_at) AS last_at
           FROM price_observations
           GROUP BY unit_type, currency
           ORDER BY unit_type, currency"""
    ).fetchall()
    return {"groups": [dict(row) for row in rows],
            "total": sum(row["n"] for row in rows)}
