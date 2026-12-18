# -*- coding: utf-8 -*-
"""Read-only goal checks for the MCP development catalog.

The checks read the raw catalog tables only (no resolver, no model, no network)
and implement the five goals in ``docs/listing-pipeline-implementation.md``:
coverage, current sources, follows the documents, prices and nothing invented.
``check_spend`` reports the model-call log added in step 1.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

RELEVANT_EXCLUDE = ("other", "video_tour")
PRICE_TYPES = ("price_list", "availability_map")
EFFECTIVE_TYPE = "COALESCE(d.doc_type_override, d.doc_type)"
DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{15,}$")
NUM_TOKEN_RE = re.compile(
    r"(?<![\d])(\d{1,3}(?:[.,\u00a0 ]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)(?![\d])"
)
DEFAULT_DAILY_CAP = 2.0
PER_TYPE_MINMAX_REASON = (
    "No table stores per-type min/max prices: price_sqm holds one median/price "
    "column per type and extracted holds one price_range string per document."
)


def _now(value=None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        dt = value
    else:
        dt = _parse_dt(value)
        if dt is None:
            raise ValueError(f"invalid timestamp: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_dt(value) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _rows(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    columns = [item[0] for item in (cur.description or [])]
    out = []
    for row in cur.fetchall():
        if isinstance(row, sqlite3.Row):
            out.append(dict(row))
        else:
            out.append(dict(zip(columns, row)))
    return out


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _cost(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ── C1: coverage ───────────────────────────────────────────────────────────

def check_coverage(conn: sqlite3.Connection) -> dict:
    status_rows = _rows(
        conn,
        """SELECT status, COUNT(*) AS n
             FROM source_memberships
            WHERE source_kind = 'basetotal_drive'
            GROUP BY status ORDER BY status""",
    )
    status_counts = {str(r["status"]): int(r["n"]) for r in status_rows}
    total = sum(status_counts.values())

    new_rows = _rows(
        conn,
        """SELECT source_key, observed_name, folder_id, mapped_dev_slug,
                  first_seen_at, last_seen_at
             FROM source_memberships
            WHERE source_kind = 'basetotal_drive' AND status = 'new_upstream'
            ORDER BY observed_name, source_key""",
    )
    new_upstream = [
        {
            "source_key": r.get("source_key"),
            "name": r.get("observed_name") or r.get("source_key"),
            "folder_id": r.get("folder_id"),
            "mapped_dev_slug": r.get("mapped_dev_slug"),
            "first_seen_at": r.get("first_seen_at"),
            "last_seen_at": r.get("last_seen_at"),
        }
        for r in new_rows
    ]

    failing_rows = _rows(
        conn,
        """SELECT sm.source_key, sm.status, sm.observed_name, sm.mapped_dev_slug,
                  sm.folder_id, COALESCE(m.mapping_state, 'unmapped') AS mapping_state
             FROM source_memberships sm
             LEFT JOIN development_drive_mappings m
               ON m.dev_slug = sm.mapped_dev_slug AND m.is_current = 1
            WHERE sm.source_kind = 'basetotal_drive'
              AND NOT EXISTS (
                  SELECT 1 FROM development_drive_mappings v
                   WHERE v.dev_slug = sm.mapped_dev_slug
                     AND v.is_current = 1 AND v.mapping_state = 'verified'
              )
            ORDER BY sm.status, sm.observed_name, sm.source_key""",
    )
    failures = [
        {
            "source_key": r.get("source_key"),
            "name": r.get("observed_name") or r.get("source_key"),
            "status": r.get("status"),
            "mapped_dev_slug": r.get("mapped_dev_slug"),
            "mapping_state": r.get("mapping_state"),
            "folder_id": r.get("folder_id"),
        }
        for r in failing_rows
    ]

    mapping_state_rows = _rows(
        conn,
        """SELECT mapping_state, is_current, COUNT(*) AS n
             FROM development_drive_mappings
            GROUP BY mapping_state, is_current ORDER BY n DESC""",
    )
    mapping_states: dict[str, int] = {}
    for row in mapping_state_rows:
        key = str(row.get("mapping_state"))
        mapping_states[key] = mapping_states.get(key, 0) + int(row.get("n") or 0)
    proposed_mappings = mapping_states.get("proposed", 0)
    proposed_current = sum(
        int(r.get("n") or 0) for r in mapping_state_rows
        if r.get("mapping_state") == "proposed" and int(r.get("is_current") or 0) == 1
    )

    unverified_devs = _rows(
        conn,
        """SELECT d.slug, COALESCE(m.mapping_state, 'unmapped') AS mapping_state
             FROM developments d
             LEFT JOIN development_drive_mappings m
               ON m.dev_slug = d.slug AND m.is_current = 1
            WHERE m.mapping_state IS NULL OR m.mapping_state != 'verified'
            ORDER BY d.slug""",
    )
    unverified = [
        {"dev_slug": r.get("slug"), "mapping_state": r.get("mapping_state")}
        for r in unverified_devs
    ]

    failed = len(failures)
    passed = total - failed
    worst = failures[:20]
    return {
        "name": "C1 coverage",
        "passed": passed,
        "total": total,
        "failed": failed,
        "status_counts": status_counts,
        "new_upstream_count": len(new_upstream),
        "new_upstream": new_upstream,
        "developments_not_verified": len(unverified),
        "unverified_developments": unverified,
        "mapping_states": mapping_states,
        "proposed_mappings": proposed_mappings,
        "proposed_current_mappings": proposed_current,
        "failures": failures,
        "worst": worst,
    }


# ── C2: current sources only ───────────────────────────────────────────────

def check_current_sources(conn: sqlite3.Connection) -> dict:
    orphan_price = _rows(
        conn,
        """SELECT p.dev_slug, p.drive_file_id, p.updated_at
             FROM price_sqm p
            WHERE NOT EXISTS (
                SELECT 1 FROM documents d
                 WHERE d.dev_slug = p.dev_slug
                   AND d.drive_file_id = p.drive_file_id
            )
            ORDER BY p.dev_slug, p.drive_file_id""",
    )
    orphan_extracted = _rows(
        conn,
        """SELECT e.dev_slug, e.drive_file_id, e.doc_type, e.created_at
             FROM extracted e
            WHERE NOT EXISTS (
                SELECT 1 FROM documents d
                 WHERE d.dev_slug = e.dev_slug
                   AND d.drive_file_id = e.drive_file_id
            )
            ORDER BY e.dev_slug, e.drive_file_id""",
    )
    active_readings = _rows(
        conn,
        """SELECT fr.id, fr.dev_slug, fr.field_name, fr.source_id, fr.source_label
             FROM fact_readings fr
            WHERE fr.status = 'active'
              AND fr.superseded_at IS NULL
              AND fr.invalidated_at IS NULL
              AND fr.source_id IS NOT NULL AND fr.source_id != ''
              AND NOT EXISTS (
                  SELECT 1 FROM documents d
                   WHERE d.dev_slug = fr.dev_slug
                     AND d.drive_file_id = fr.source_id
              )
            ORDER BY fr.dev_slug, fr.id""",
    )
    orphan_readings = [
        {
            "id": r.get("id"),
            "dev_slug": r.get("dev_slug"),
            "field_name": r.get("field_name"),
            "source_id": r.get("source_id"),
            "source_label": r.get("source_label"),
        }
        for r in active_readings
        if DRIVE_ID_RE.match(str(r.get("source_id") or ""))
    ]

    violations: dict[str, dict] = {}

    def _viol(slug: str) -> dict:
        return violations.setdefault(slug, {
            "dev_slug": slug,
            "orphan_price_sqm_rows": 0,
            "orphan_extracted_rows": 0,
            "orphan_fact_readings": 0,
            "price_sqm_examples": [],
            "extracted_examples": [],
            "fact_reading_examples": [],
        })

    for row in orphan_price:
        slug = str(row.get("dev_slug") or "")
        item = _viol(slug)
        item["orphan_price_sqm_rows"] += 1
        if len(item["price_sqm_examples"]) < 5:
            item["price_sqm_examples"].append(row.get("drive_file_id"))
    for row in orphan_extracted:
        slug = str(row.get("dev_slug") or "")
        item = _viol(slug)
        item["orphan_extracted_rows"] += 1
        if len(item["extracted_examples"]) < 5:
            item["extracted_examples"].append(row.get("drive_file_id"))
    for row in orphan_readings:
        slug = str(row.get("dev_slug") or "")
        item = _viol(slug)
        item["orphan_fact_readings"] += 1
        if len(item["fact_reading_examples"]) < 5:
            item["fact_reading_examples"].append(row.get("source_id"))

    dev_slugs = {str(r["slug"]) for r in _rows(conn, "SELECT slug FROM developments")}
    all_slugs = dev_slugs | set(violations)
    for slug, item in violations.items():
        item["total_violations"] = (
            item["orphan_price_sqm_rows"] + item["orphan_extracted_rows"]
            + item["orphan_fact_readings"]
        )
    failing = sorted(
        violations.values(),
        key=lambda v: (-v["total_violations"], v["dev_slug"]),
    )
    total = len(all_slugs)
    failed = len(violations)
    return {
        "name": "C2 current-sources",
        "passed": total - failed,
        "total": total,
        "failed": failed,
        "orphan_price_sqm_rows": len(orphan_price),
        "orphan_extracted_rows": len(orphan_extracted),
        "orphan_fact_readings": len(orphan_readings),
        "developments_with_violations": len(violations),
        "violations": failing,
        "worst": failing[:20],
    }


# ── C3: follows the documents ──────────────────────────────────────────────

def check_follows_documents(conn: sqlite3.Connection, *, now=None) -> dict:
    current = _now(now)
    cutoff = current - timedelta(days=7)
    rows = _rows(
        conn,
        f"""SELECT d.dev_slug, d.drive_file_id, d.drive_name, d.md5,
                   d.created_at, d.modified_time, d.text_path, d.text_chars,
                   e.dev_slug AS extracted_slug,
                   e.document_hash AS extracted_hash
              FROM documents d
              LEFT JOIN extracted e
                ON e.dev_slug = d.dev_slug
               AND e.drive_file_id = d.drive_file_id
             WHERE {EFFECTIVE_TYPE} NOT IN ('other', 'video_tour')
             ORDER BY d.dev_slug, d.drive_file_id""",
    )

    total_docs = 0
    with_extracted = 0
    stale = 0
    current_readings = 0
    recent_docs = 0
    recent_with_extracted = 0
    recent_current = 0
    recent_missing = 0
    violations: dict[str, dict] = {}

    for row in rows:
        total_docs += 1
        slug = str(row.get("dev_slug") or "")
        has_extracted = row.get("extracted_slug") is not None
        stored_hash = row.get("extracted_hash")
        doc_hash = row.get("md5")
        is_stale = bool(
            has_extracted and stored_hash and doc_hash
            and str(stored_hash) != str(doc_hash)
        )
        has_current = bool(has_extracted and not is_stale)
        if has_extracted:
            with_extracted += 1
        if is_stale:
            stale += 1
        if has_current:
            current_readings += 1

        created = _parse_dt(row.get("created_at"))
        modified = _parse_dt(row.get("modified_time"))
        is_recent = any(dt is not None and dt >= cutoff for dt in (created, modified))
        if is_recent:
            recent_docs += 1
            if has_extracted:
                recent_with_extracted += 1
            if has_current:
                recent_current += 1
            else:
                recent_missing += 1

        if not has_current:
            reason = "stale_hash" if is_stale else "no_extracted"
            item = violations.setdefault(slug, {
                "dev_slug": slug,
                "failing_documents": 0,
                "no_extracted": 0,
                "stale_hash_mismatch": 0,
                "recent_failing_documents": 0,
                "examples": [],
            })
            item["failing_documents"] += 1
            item["stale_hash_mismatch" if is_stale else "no_extracted"] += 1
            if is_recent:
                item["recent_failing_documents"] += 1
            if len(item["examples"]) < 5:
                item["examples"].append({
                    "drive_file_id": row.get("drive_file_id"),
                    "drive_name": row.get("drive_name"),
                    "reason": reason,
                })

    dev_slugs = {str(r["slug"]) for r in _rows(conn, "SELECT slug FROM developments")}
    all_slugs = dev_slugs | set(violations)
    failing_devs = sorted(
        violations.values(),
        key=lambda v: (-v["failing_documents"], v["dev_slug"]),
    )
    total = len(all_slugs)
    failed = len(violations)
    return {
        "name": "C3 follows",
        "passed": total - failed,
        "total": total,
        "failed": failed,
        "relevant_documents": total_docs,
        "with_extracted_row": with_extracted,
        "stale_hash_mismatch_documents": stale,
        "current_readings": current_readings,
        "missing_current_readings": total_docs - current_readings,
        "recent_documents_7d": recent_docs,
        "recent_with_extracted_row_7d": recent_with_extracted,
        "recent_current_readings_7d": recent_current,
        "recent_missing_current_readings_7d": recent_missing,
        "failing_developments": failing_devs,
        "worst": failing_devs[:20],
    }


# ── C4: prices ─────────────────────────────────────────────────────────────

def check_prices(conn: sqlite3.Connection, *, now=None) -> dict:
    current = _now(now)
    docs = _rows(
        conn,
        f"""SELECT d.dev_slug, d.drive_file_id, d.drive_name, d.doc_type,
                   d.doc_type_override, d.modified_time, d.text_path, d.text_chars
              FROM documents d
             WHERE {EFFECTIVE_TYPE} IN ('price_list', 'availability_map')
             ORDER BY d.dev_slug, d.drive_file_id""",
    )
    psqm_rows = _rows(
        conn, "SELECT dev_slug, drive_file_id FROM price_sqm"
    )
    psqm_by_dev: dict[str, set] = {}
    psqm_pairs: set[tuple[str, str]] = set()
    for row in psqm_rows:
        slug = str(row.get("dev_slug") or "")
        file_id = str(row.get("drive_file_id") or "")
        psqm_by_dev.setdefault(slug, set()).add(file_id)
        psqm_pairs.add((slug, file_id))

    ext_rows = _rows(
        conn,
        f"""SELECT e.dev_slug, e.drive_file_id, e.data
              FROM extracted e
              JOIN documents d
                ON d.dev_slug = e.dev_slug
               AND d.drive_file_id = e.drive_file_id
             WHERE {EFFECTIVE_TYPE} IN ('price_list', 'availability_map')""",
    )
    ext_pairs: set[tuple[str, str]] = set()
    for row in ext_rows:
        try:
            data = json.loads(row.get("data") or "{}")
        except (TypeError, ValueError):
            continue
        price_range = data.get("price_range") if isinstance(data, dict) else None
        if isinstance(price_range, str) and price_range.strip():
            ext_pairs.add((str(row.get("dev_slug") or ""),
                           str(row.get("drive_file_id") or "")))

    by_dev: dict[str, list[dict]] = {}
    for row in docs:
        by_dev.setdefault(str(row.get("dev_slug") or ""), []).append(row)

    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    details: list[dict] = []
    no_text_path = 0
    image_only = 0
    older90 = 0
    has_psqm = 0
    has_ext = 0
    has_any = 0

    for slug in sorted(by_dev):
        rows = by_dev[slug]
        newest = max(
            rows,
            key=lambda r: (
                _parse_dt(r.get("modified_time")) or min_dt,
                str(r.get("drive_file_id") or ""),
            ),
        )
        modified_dt = _parse_dt(newest.get("modified_time"))
        age_days = None
        if modified_dt is not None:
            age_days = round((current - modified_dt).total_seconds() / 86400.0, 2)
        is_no_text_path = not bool(newest.get("text_path"))
        try:
            text_chars = int(newest.get("text_chars") or 0)
        except (TypeError, ValueError):
            text_chars = 0
        is_image_only = is_no_text_path or text_chars < 300
        is_older90 = age_days is not None and age_days > 90
        file_id = str(newest.get("drive_file_id") or "")
        pair = (slug, file_id)
        newest_psqm = pair in psqm_pairs
        newest_ext = pair in ext_pairs
        newest_any = newest_psqm or newest_ext
        if is_no_text_path:
            no_text_path += 1
        if is_image_only:
            image_only += 1
        if is_older90:
            older90 += 1
        if newest_psqm:
            has_psqm += 1
        if newest_ext:
            has_ext += 1
        if newest_any:
            has_any += 1

        # No table stores per-type min/max prices yet (see reason above).
        has_per_type_minmax = False
        details.append({
            "dev_slug": slug,
            "price_document_count": len(rows),
            "newest_list_id": file_id,
            "newest_list_name": newest.get("drive_name"),
            "modified_time": newest.get("modified_time"),
            "age_days": age_days,
            "no_text_path": is_no_text_path,
            "image_only": is_image_only,
            "text_chars": text_chars,
            "has_price_sqm_reading": newest_psqm,
            "has_extracted_price_range": newest_ext,
            "has_price_reading": newest_any,
            "has_per_type_min_max": has_per_type_minmax,
            "older_than_90_days": is_older90,
            "passed": has_per_type_minmax,
            "fail_reason": (
                None if has_per_type_minmax else "no per-type min/max price"
            ),
        })

    multi = sum(1 for files in psqm_by_dev.values() if len(files) > 1)
    failed = sum(1 for row in details if not row["passed"])
    details_sorted = sorted(
        details,
        key=lambda r: (
            0 if r["older_than_90_days"] else 1,
            0 if r["no_text_path"] else 1,
            -(r["age_days"] if r["age_days"] is not None else -1),
            r["dev_slug"],
        ),
    )
    return {
        "name": "C4 prices",
        "passed": len(details) - failed,
        "total": len(details),
        "failed": failed,
        "developments_with_price_documents": len(details),
        "newest_lists_no_text_path": no_text_path,
        "newest_lists_image_only": image_only,
        "newest_lists_older_than_90_days": older90,
        "newest_lists_with_price_sqm_reading": has_psqm,
        "newest_lists_with_extracted_price_range": has_ext,
        "newest_lists_with_any_price_reading": has_any,
        "newest_lists_with_per_type_min_max": 0,
        "per_type_min_max_reason": PER_TYPE_MINMAX_REASON,
        "developments_with_multiple_price_sqm_documents": multi,
        "developments": details,
        "worst": details_sorted[:20],
    }


# ── C5: nothing invented ───────────────────────────────────────────────────

def _parse_number(token: str) -> Decimal | None:
    text = str(token or "").strip().replace("\u00a0", " ").replace(" ", "")
    if not text:
        return None
    try:
        if "," in text and "." in text:
            if text.rfind(",") > text.rfind("."):
                return Decimal(text.replace(".", "").replace(",", "."))
            return Decimal(text.replace(",", ""))
        if "," in text:
            parts = text.split(",")
            if len(parts) > 2 or (
                len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3
            ):
                return Decimal("".join(parts))
            return Decimal(text.replace(",", "."))
        if "." in text:
            parts = text.split(".")
            if len(parts) > 2 or (
                len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3
            ):
                return Decimal("".join(parts))
            return Decimal(text)
        return Decimal(text)
    except (InvalidOperation, ValueError):
        return None


def _numbers_in_text(text: str) -> list[Decimal]:
    numbers: list[Decimal] = []
    for match in NUM_TOKEN_RE.finditer(str(text or "")):
        value = _parse_number(match.group(1))
        if value is not None:
            numbers.append(value)
    return numbers


def _verify_range_text(price_range: str, text: str) -> tuple[str, dict]:
    wanted = _numbers_in_text(price_range)
    if not wanted:
        return "unverifiable", {
            "reason": "no numbers in price_range",
            "numbers": [],
            "min": None,
            "max": None,
            "missing": [],
        }
    unique_wanted = sorted(set(wanted))
    found_values = set(_numbers_in_text(text))
    missing = [n for n in unique_wanted if n not in found_values]
    info = {
        "numbers": [str(n) for n in unique_wanted],
        "min": str(unique_wanted[0]),
        "max": str(unique_wanted[-1]),
        "missing": [str(n) for n in missing],
    }
    if missing:
        info["reason"] = "number not found in document text"
        return "not_found", info
    info["reason"] = "all numbers found in document text"
    return "found", info


def check_nothing_invented(conn: sqlite3.Connection) -> dict:
    rows = _rows(
        conn,
        f"""SELECT d.dev_slug, d.drive_file_id, d.drive_name, d.modified_time,
                   d.text_path, d.text_chars, e.data
              FROM documents d
              JOIN extracted e
                ON e.dev_slug = d.dev_slug
               AND e.drive_file_id = d.drive_file_id
             WHERE {EFFECTIVE_TYPE} IN ('price_list', 'availability_map')
             ORDER BY d.dev_slug, d.drive_file_id""",
    )
    details: list[dict] = []
    found = not_found = unverifiable = 0

    for row in rows:
        try:
            data = json.loads(row.get("data") or "{}")
        except (TypeError, ValueError):
            continue
        price_range = data.get("price_range") if isinstance(data, dict) else None
        if not isinstance(price_range, str) or not price_range.strip():
            continue
        price_range = price_range.strip()
        text_path = row.get("text_path")
        text = None
        result = "unverifiable"
        info: dict = {"reason": "", "numbers": [], "min": None, "max": None,
                      "missing": []}
        if not text_path:
            info["reason"] = "no text_path"
        else:
            try:
                text = Path(str(text_path)).read_text(encoding="utf-8", errors="ignore")
            except OSError as exc:
                info["reason"] = f"text unreadable: {type(exc).__name__}"
            else:
                if not text.strip():
                    info["reason"] = "empty document text"
                    text = None
        if text is not None:
            result, info = _verify_range_text(price_range, text)
        if result == "found":
            found += 1
        elif result == "not_found":
            not_found += 1
        else:
            unverifiable += 1
        details.append({
            "dev_slug": row.get("dev_slug"),
            "drive_file_id": row.get("drive_file_id"),
            "drive_name": row.get("drive_name"),
            "modified_time": row.get("modified_time"),
            "price_range": price_range,
            "text_path": text_path,
            "text_chars": row.get("text_chars"),
            "result": result,
            "reason": info.get("reason"),
            "numbers": info.get("numbers", []),
            "min": info.get("min"),
            "max": info.get("max"),
            "missing": info.get("missing", []),
        })

    total = len(details)
    failed = not_found
    order = {"not_found": 0, "unverifiable": 1, "found": 2}
    sorted_details = sorted(
        details,
        key=lambda r: (order.get(r["result"], 3), str(r["dev_slug"] or ""),
                       str(r["drive_file_id"] or "")),
    )
    notable = [r for r in details if r.get("dev_slug") == "woha"]
    return {
        "name": "C5 invented",
        "passed": total - failed,
        "total": total,
        "failed": failed,
        "checked_rows": total,
        "found": found,
        "not_found": not_found,
        "unverifiable": unverifiable,
        "readings": details,
        "notable_woha": notable,
        "worst": sorted_details[:20],
    }


# ── model-call spend ───────────────────────────────────────────────────────

def _daily_cap(cap=None) -> float:
    if cap is not None:
        try:
            return float(cap)
        except (TypeError, ValueError):
            return DEFAULT_DAILY_CAP
    raw = os.getenv("MCP_DAILY_MODEL_CAP_USD", "")
    if not raw.strip():
        return DEFAULT_DAILY_CAP
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_DAILY_CAP


def _aggregate_calls(rows: list[dict]) -> dict:
    total_cost = 0.0
    by_purpose: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    for row in rows:
        cost = _cost(row.get("list_cost"))
        total_cost += cost
        purpose = row.get("purpose") if row.get("purpose") is not None else "(none)"
        model = row.get("model") if row.get("model") is not None else "(none)"
        for bucket, key in ((by_purpose, str(purpose)), (by_model, str(model))):
            item = bucket.setdefault(key, {"list_cost": 0.0, "calls": 0})
            item["list_cost"] += cost
            item["calls"] += 1
    for bucket in (by_purpose, by_model):
        for item in bucket.values():
            item["list_cost"] = round(item["list_cost"], 8)
    return {
        "list_cost": round(total_cost, 8),
        "calls": len(rows),
        "by_purpose": by_purpose,
        "by_model": by_model,
    }


def check_spend(conn: sqlite3.Connection, *, now=None, cap=None) -> dict:
    current = _now(now)
    cap_usd = _daily_cap(cap)
    empty_agg = {"list_cost": 0.0, "calls": 0, "by_purpose": {}, "by_model": {}}
    if not _table_exists(conn, "model_calls"):
        return {
            "name": "spend",
            "available": False,
            "note": "no call log yet",
            "cap_usd": cap_usd,
            "today_date": current.date().isoformat(),
            "today": empty_agg,
            "last_7_days": empty_agg,
            "daily_totals": [],
            "over_cap_days": [],
            "over_cap": False,
            "worst": [],
        }

    since = current - timedelta(days=7)
    rows = _rows(
        conn,
        """SELECT called_at, provider, model, purpose, dev_slug, ref,
                  prompt_tokens, completion_tokens, list_cost, ok, error
             FROM model_calls
            ORDER BY called_at""",
    )
    today_rows: list[dict] = []
    recent_rows: list[dict] = []
    daily: dict[str, dict] = {}
    for row in rows:
        dt = _parse_dt(row.get("called_at"))
        if dt is None or dt < since:
            continue
        recent_rows.append(row)
        day = dt.date().isoformat()
        if day == current.date().isoformat():
            today_rows.append(row)
        item = daily.setdefault(day, {"date": day, "list_cost": 0.0, "calls": 0})
        item["list_cost"] += _cost(row.get("list_cost"))
        item["calls"] += 1

    daily_totals = sorted(
        ({**item, "list_cost": round(item["list_cost"], 8)}
         for item in daily.values()),
        key=lambda item: item["date"],
    )
    over_cap_days = [
        item for item in daily_totals if item["list_cost"] > cap_usd
    ]
    today = _aggregate_calls(today_rows)
    last7 = _aggregate_calls(recent_rows)
    # Report actual purpose/model pairs from the rows, sorted by cost.
    pair_map: dict[tuple[str, str], dict] = {}
    for row in recent_rows:
        key = (
            str(row.get("purpose") if row.get("purpose") is not None else "(none)"),
            str(row.get("model") if row.get("model") is not None else "(none)"),
        )
        item = pair_map.setdefault(key, {
            "purpose": key[0], "model": key[1], "list_cost": 0.0, "calls": 0,
        })
        item["list_cost"] += _cost(row.get("list_cost"))
        item["calls"] += 1
    worst = sorted(
        ({**item, "list_cost": round(item["list_cost"], 8)}
         for item in pair_map.values()),
        key=lambda r: (-r["list_cost"], -r["calls"], r["purpose"], r["model"]),
    )[:20]
    return {
        "name": "spend",
        "available": True,
        "note": None,
        "cap_usd": cap_usd,
        "today_date": current.date().isoformat(),
        "today": today,
        "last_7_days": last7,
        "daily_totals": daily_totals,
        "over_cap_days": over_cap_days,
        "over_cap": bool(today["list_cost"] > cap_usd or over_cap_days),
        "worst": worst,
    }


# ── run / render ───────────────────────────────────────────────────────────

def run_checks(conn: sqlite3.Connection, *, now=None, cap=None) -> dict:
    current = _now(now)
    checks = {
        "coverage": check_coverage(conn),
        "current_sources": check_current_sources(conn),
        "follows_documents": check_follows_documents(conn, now=current),
        "prices": check_prices(conn, now=current),
        "nothing_invented": check_nothing_invented(conn),
        "spend": check_spend(conn, now=current, cap=cap),
    }
    report = {
        "date": current.date().isoformat(),
        "generated_at": current.isoformat(),
        "checks": checks,
        "totals": {
            "developments_with_price_documents":
                checks["prices"]["developments_with_price_documents"],
            "price_sqm_rows_from_removed_documents":
                checks["current_sources"]["orphan_price_sqm_rows"],
            "relevant_documents": checks["follows_documents"]["relevant_documents"],
            "relevant_documents_with_extracted_row":
                checks["follows_documents"]["with_extracted_row"],
            "new_upstream": checks["coverage"]["status_counts"].get("new_upstream", 0),
            "proposed_mappings": checks["coverage"]["proposed_mappings"],
            "newest_lists_no_text_path":
                checks["prices"]["newest_lists_no_text_path"],
            "newest_lists_older_than_90_days":
                checks["prices"]["newest_lists_older_than_90_days"],
        },
    }
    report["summary_line"] = summary_line(report)
    return report


def summary_line(report: dict) -> str:
    checks = report["checks"]

    def ratio(key: str) -> str:
        item = checks[key]
        return f"{item['passed']}/{item['total']}"

    spend = checks["spend"]
    today_cost = _cost((spend.get("today") or {}).get("list_cost"))
    return (
        f"C1 coverage {ratio('coverage')} | "
        f"C2 current-sources {ratio('current_sources')} | "
        f"C3 follows {ratio('follows_documents')} | "
        f"C4 prices {ratio('prices')} | "
        f"C5 invented {ratio('nothing_invented')} | "
        f"spend today ${today_cost:.2f}"
    )


def _metric_table(rows: list[tuple[str, object]]) -> list[str]:
    lines = ["| Metric | Value |", "| --- | --- |"]
    for key, value in rows:
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        lines.append(f"| {key} | {value} |")
    return lines


def _md_table(headers: list[str], rows: list[list[object]]) -> list[str]:
    if not rows:
        return ["_none._"]
    def cell(value):
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(cell(v) for v in row) + " |")
    return lines


def render_markdown(report: dict) -> str:
    checks = report["checks"]
    lines: list[str] = [
        f"# Catalog checks — {report['date']}",
        "",
        f"`{report['summary_line']}`",
        "",
    ]

    c1 = checks["coverage"]
    lines += ["## C1 — Coverage", ""]
    lines += _metric_table([
        ("passed / total", f"{c1['passed']}/{c1['total']}"),
        ("failed BrokerCenter rows", c1["failed"]),
        ("status counts", c1["status_counts"]),
        ("developments not verified", c1["developments_not_verified"]),
        ("proposed mappings (all / current)",
         f"{c1['proposed_mappings']} / {c1['proposed_current_mappings']}"),
        ("new_upstream rows", c1["new_upstream_count"]),
        ("new_upstream names",
         ", ".join(str(r["name"]) for r in c1["new_upstream"]) or "(none)"),
    ])
    lines += ["", "### Worst 20 — failing BrokerCenter rows", ""]
    lines += _md_table(
        ["Source key", "Name", "Status", "Mapped dev", "Mapping"],
        [[r["source_key"], r["name"], r["status"], r["mapped_dev_slug"],
          r["mapping_state"]] for r in c1["worst"]],
    )
    lines.append("")

    c2 = checks["current_sources"]
    lines += ["## C2 — Current sources only", ""]
    lines += _metric_table([
        ("passed / total", f"{c2['passed']}/{c2['total']}"),
        ("failed developments", c2["failed"]),
        ("price_sqm rows from removed documents", c2["orphan_price_sqm_rows"]),
        ("extracted rows from removed documents", c2["orphan_extracted_rows"]),
        ("active fact_readings with removed drive source",
         c2["orphan_fact_readings"]),
    ])
    lines += ["", "### Worst 20 — developments with removed sources", ""]
    lines += _md_table(
        ["Dev", "price_sqm rows", "extracted rows", "fact readings", "examples"],
        [[v["dev_slug"], v["orphan_price_sqm_rows"], v["orphan_extracted_rows"],
          v["orphan_fact_readings"],
          v.get("price_sqm_examples", []) or v.get("fact_reading_examples", [])]
         for v in c2["worst"]],
    )
    lines.append("")

    c3 = checks["follows_documents"]
    lines += ["## C3 — Follows the documents", ""]
    lines += _metric_table([
        ("passed / total", f"{c3['passed']}/{c3['total']}"),
        ("failed developments", c3["failed"]),
        ("relevant documents", c3["relevant_documents"]),
        ("with extracted row", c3["with_extracted_row"]),
        ("stale hash mismatch documents", c3["stale_hash_mismatch_documents"]),
        ("current readings", c3["current_readings"]),
        ("missing current readings", c3["missing_current_readings"]),
        ("last 7 days documents", c3["recent_documents_7d"]),
        ("last 7 days with extracted row", c3["recent_with_extracted_row_7d"]),
        ("last 7 days current readings", c3["recent_current_readings_7d"]),
        ("last 7 days missing readings", c3["recent_missing_current_readings_7d"]),
    ])
    lines += ["", "### Worst 20 — developments lacking current readings", ""]
    lines += _md_table(
        ["Dev", "Failing docs", "No extracted", "Stale hash", "Recent failing"],
        [[v["dev_slug"], v["failing_documents"], v["no_extracted"],
          v["stale_hash_mismatch"], v["recent_failing_documents"]]
         for v in c3["worst"]],
    )
    lines.append("")

    c4 = checks["prices"]
    lines += ["## C4 — Prices", ""]
    lines += _metric_table([
        ("passed / total", f"{c4['passed']}/{c4['total']}"),
        ("developments with price documents",
         c4["developments_with_price_documents"]),
        ("newest lists without text_path", c4["newest_lists_no_text_path"]),
        ("newest lists image-only", c4["newest_lists_image_only"]),
        ("newest lists older than 90 days",
         c4["newest_lists_older_than_90_days"]),
        ("newest lists with price_sqm reading",
         c4["newest_lists_with_price_sqm_reading"]),
        ("newest lists with extracted price_range",
         c4["newest_lists_with_extracted_price_range"]),
        ("newest lists with per-type min/max",
         c4["newest_lists_with_per_type_min_max"]),
        ("per-type min/max note", c4["per_type_min_max_reason"]),
        ("developments with multiple price_sqm documents",
         c4["developments_with_multiple_price_sqm_documents"]),
    ])
    lines += ["", "### Worst 20 — developments without per-type min/max", ""]
    lines += _md_table(
        ["Dev", "Newest list", "Modified", "Age days", "No text", "Image-only"],
        [[r["dev_slug"], r["newest_list_name"] or r["newest_list_id"],
          r["modified_time"], r["age_days"], r["no_text_path"], r["image_only"]]
         for r in c4["worst"]],
    )
    lines.append("")

    c5 = checks["nothing_invented"]
    lines += ["## C5 — Nothing invented", ""]
    lines += _metric_table([
        ("passed / total", f"{c5['passed']}/{c5['total']}"),
        ("checked extracted price_range rows", c5["checked_rows"]),
        ("found", c5["found"]),
        ("not found (FAIL)", c5["not_found"]),
        ("unverifiable", c5["unverifiable"]),
    ])
    if c5.get("notable_woha"):
        for row in c5["notable_woha"]:
            lines += [
                "",
                f"**woha newest list:** {row['result']} — price_range "
                f"`{row['price_range']}`, reason: {row['reason']}",
            ]
    lines += ["", "### Worst 20 — price ranges not backed by document text", ""]
    lines += _md_table(
        ["Dev", "File", "Price range", "Result", "Reason"],
        [[r["dev_slug"], r["drive_file_id"], r["price_range"], r["result"],
          r["reason"]] for r in c5["worst"]],
    )
    lines.append("")

    spend = checks["spend"]
    lines += ["## Spend — model call log", ""]
    if not spend["available"]:
        lines += [f"_{spend['note']}._", ""]
    today = spend["today"]
    last7 = spend["last_7_days"]
    lines += _metric_table([
        ("available", spend["available"]),
        ("daily cap USD", spend["cap_usd"]),
        ("today date", spend["today_date"]),
        ("today list cost USD", today["list_cost"]),
        ("today calls", today["calls"]),
        ("today by purpose", today["by_purpose"]),
        ("today by model", today["by_model"]),
        ("last 7 days list cost USD", last7["list_cost"]),
        ("last 7 days calls", last7["calls"]),
        ("last 7 days by purpose", last7["by_purpose"]),
        ("last 7 days by model", last7["by_model"]),
        ("days over cap", spend["over_cap_days"]),
        ("over cap", spend["over_cap"]),
    ])
    lines += ["", "### Top purpose/model spend (last 7 days)", ""]
    lines += _md_table(
        ["Purpose", "Model", "List cost USD", "Calls"],
        [[r["purpose"], r["model"], r["list_cost"], r["calls"]]
         for r in spend["worst"]],
    )
    lines.append("")
    return "\n".join(lines)
