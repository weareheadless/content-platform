#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Score stored price readings against the hand checks. Never call a reader."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import config, document_reads, price_sqm  # noqa: E402

REFERENCE_DIR = ROOT / "tests" / "reference" / "price_lists"
PRICE_TOLERANCE = 0.01
SIZE_ABS_TOL = 0.01
SIZE_REL_TOL = 0.001

def _readonly_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def load_references(directory: Path = REFERENCE_DIR) -> list[dict]:
    refs = []
    for path in sorted(Path(directory).glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_reference_path"] = str(path)
        refs.append(data)
    return refs


def find_document(conn: sqlite3.Connection, dev_slug: str,
                  drive_file_id: str) -> dict | None:
    row = conn.execute(
        """SELECT * FROM documents WHERE dev_slug = ? AND drive_file_id = ?
             AND publicly_shareable=1 AND coalesce(relevance,'')!='mismatch'""",
        (dev_slug, drive_file_id),
    ).fetchone()
    return dict(row) if row else None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _within_1pct(actual, expected) -> bool:
    a, e = _number(actual), _number(expected)
    if a is None or e is None:
        return False
    return abs(a - e) <= max(abs(e) * PRICE_TOLERANCE, 0.005)


def _exact(actual, expected, tolerance: float = 0.005) -> bool:
    a, e = _number(actual), _number(expected)
    if a is None or e is None:
        return False
    return abs(a - e) <= tolerance


def _size_close(actual, expected) -> bool:
    a, e = _number(actual), _number(expected)
    if a is None and e is None:
        # The document prints no area for this unit (the reference says null)
        # and the reader supplied none: that is the correct answer.
        return True
    if a is None or e is None:
        return False
    return abs(a - e) <= max(SIZE_ABS_TOL, abs(e) * SIZE_REL_TOL)


def _norm_whitespace(value) -> str:
    return " ".join(str(value or "").split())


def _norm_currency(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in ("unknown", "none", "null", "n/a"):
        return None
    return text.upper()


def _norm_scope(value):
    if value is None:
        return None
    text = _norm_whitespace(value)
    return text.casefold() if text else None


_EXTRA_UNIT_KEYS = ("interior_m2", "terrace_m2", "land_m2", "private_features",
                    "hoa_amount", "hoa_currency", "hoa_period")
_EXTRA_PLAN_KEYS = ("down_payment_pct", "installments",
                    "balance_on_delivery_pct", "discount_pct")
_EXTRA_COST_KEYS = ("amount", "pct", "currency")


def _extra_equal(actual, expected) -> bool:
    if isinstance(expected, (list, tuple)):
        return (isinstance(actual, (list, tuple))
                and sorted(str(v) for v in actual) == sorted(str(v) for v in expected))
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return _exact(actual, expected, tolerance=0.005)
    return _norm_whitespace(actual).casefold() == _norm_whitespace(expected).casefold()


def _unit_label(value) -> str:
    """Unit label key: spaces and footnote asterisks ("102 *") ignored."""
    return "".join(str(value or "").split()).casefold().rstrip("*")


def _scored_stages(plan) -> list[dict]:
    """A plan's stages for comparison: zero-percent stages (a printed "0%") and
    stages with neither percentage nor count are not payments."""
    out = []
    for stage in price_sqm.plan_stages(plan):
        pct, count = stage.get("pct"), stage.get("count")
        if (pct is None and count is None) or (pct == 0 and count is None):
            continue
        out.append(stage)
    return out


def _plan_matches(expected: dict, plan: dict) -> bool:
    """Same ordered stages (percentage and ``when``; ``count`` and ``pct`` only
    where the reference states them) and the same discount when the reference
    states one."""
    want, got = _scored_stages(expected), _scored_stages(plan)
    if len(want) != len(got):
        return False
    for w, g in zip(want, got):
        if str(w.get("when")) != str(g.get("when")):
            return False
        if "pct" in w and not _exact(g.get("pct"), w.get("pct")):
            return False
        if "count" in w and not _exact(g.get("count"), w.get("count")):
            return False
    if "discount_pct" in expected:
        wanted, read = expected["discount_pct"], plan.get("discount_pct")
        if not wanted:  # no discount, or a printed 0%: both mean none
            return not read
        return _exact(read, wanted)
    return True


def score_extras(ref: dict, result: dict | None) -> dict | None:
    """Score the printed extras only where the reference states them.

    A reference opts in with ``units_extra`` (per unit: the keys it states from
    interior_m2, terrace_m2, land_m2, private_features, hoa_*), ``payment_plans``
    and/or ``other_costs``. Only the keys a reference entry states are compared;
    returns None when the reference states none, so old scores are unchanged.
    """
    result = result if isinstance(result, dict) else {}
    checks: list[dict] = []
    read_units = [u for u in price_sqm.normalize_unit_rows(result.get("units"))
                  if isinstance(u, dict)]
    loose = [d for d in (result.get("type_extras") or []) if isinstance(d, dict)]
    for expected in ref.get("units_extra") or []:
        label = _unit_label(expected.get("unit"))
        if label:
            pool = [u for u in read_units if _unit_label(u.get("unit")) == label]
            pool += [d for d in loose if _unit_label(d.get("unit")) == label]
        else:
            # A type-level entry ({"type": "3_bed", ...}, no unit): the reader's
            # type entry, else any row of that type that carries the keys.
            wanted = expected.get("type")
            pool = [d for d in loose if not _unit_label(d.get("unit"))
                    and d.get("type") == wanted]
            pool += [u for u in read_units if u.get("type") == wanted]
        everyone = [d for d in loose if d.get("applies_to") == "all"]
        for key in _EXTRA_UNIT_KEYS:
            if key not in expected:
                continue
            # What the unit's own row/entry says; a statement for every unit
            # ("applies_to": "all") covers a unit that has no value of its own.
            own = next((p.get(key) for p in pool if p.get(key) is not None), None)
            general = next((d.get(key) for d in everyone
                            if d.get(key) is not None), None)
            if key == "private_features" and (own or general):
                value = sorted(set(own or []) | set(general or []))
            else:
                value = own if own is not None else general
            checks.append({
                "what": f"unit {expected.get('unit') or expected.get('type')} {key}",
                "expected": expected[key], "actual": value,
                "match": _extra_equal(value, expected[key])
                if expected[key] is not None else value is None,
            })
    for expected in ref.get("payment_plans") or []:
        if "stages" in expected:
            found = any(_plan_matches(expected, plan)
                        for plan in (result.get("payment_plans") or [])
                        if isinstance(plan, dict))
            checks.append({"what": f"payment plan {expected.get('name')}",
                           "expected": {"stages": expected["stages"],
                                        "discount_pct": expected.get("discount_pct")},
                           "match": found})
            continue
        keys = [k for k in _EXTRA_PLAN_KEYS if k in expected]
        found = any(
            all(_extra_equal(p.get(k), expected[k]) for k in keys)
            for p in (result.get("payment_plans") or []) if isinstance(p, dict))
        checks.append({"what": f"payment plan {expected.get('name')}",
                       "expected": {k: expected[k] for k in keys}, "match": found})
    for expected in ref.get("other_costs") or []:
        keys = [k for k in _EXTRA_COST_KEYS if k in expected]
        found = any(
            _norm_whitespace(c.get("kind")).casefold()
            == _norm_whitespace(expected.get("kind")).casefold()
            and all(_extra_equal(c.get(k), expected[k]) for k in keys)
            for c in (result.get("other_costs") or []) if isinstance(c, dict))
        checks.append({"what": f"other cost {expected.get('kind')}",
                       "expected": {k: expected[k] for k in keys}, "match": found})
    if not checks:
        return None
    return {"checked": len(checks),
            "matched": sum(1 for c in checks if c["match"]), "checks": checks}


def score_result(ref: dict, result: dict | None) -> dict:
    """Compare one reader result with its reference answer.

    A reference may list ``alternates``: other complete answers that are equally
    right (a list printing every price in both MXN and USD). The alternate whose
    currency matches the reader's is used.
    """
    result = result if isinstance(result, dict) else {}
    read_currency = str(result.get("currency") or "").upper()
    for alternate in ref.get("alternates") or []:
        if str(alternate.get("currency") or "").upper() == read_currency \
                and read_currency != str(ref.get("currency") or "").upper():
            ref = {**ref, **alternate}
            break
    cand_types = result.get("type_ranges")
    if not isinstance(cand_types, dict):
        cand_types = {}
    ref_types = {entry.get("type"): entry for entry in (ref.get("types") or [])
                 if entry.get("type")}
    missing = sorted(set(ref_types) - set(cand_types))
    extra = sorted(set(cand_types) - set(ref_types))

    per_type = []
    for unit_type in sorted(ref_types):
        expected = ref_types[unit_type]
        actual = cand_types.get(unit_type)
        if not isinstance(actual, dict):
            per_type.append({
                "type": unit_type, "present": False,
                "min_price_1pct": False, "max_price_1pct": False,
                "min_price_exact": False, "max_price_exact": False,
                "sizes_match": False, "units_priced_match": False,
            })
            continue
        min_1pct = _within_1pct(actual.get("min_price"), expected.get("min_price"))
        max_1pct = _within_1pct(actual.get("max_price"), expected.get("max_price"))
        min_exact = _exact(actual.get("min_price"), expected.get("min_price"))
        max_exact = _exact(actual.get("max_price"), expected.get("max_price"))
        size_checks = [
            _size_close(actual.get("min_price_size_m2"),
                        expected.get("min_price_size_m2")),
            _size_close(actual.get("max_price_size_m2"),
                        expected.get("max_price_size_m2")),
            _size_close(actual.get("size_min_m2"), expected.get("size_min_m2")),
            _size_close(actual.get("size_max_m2"), expected.get("size_max_m2")),
        ]
        units_match = (actual.get("units_priced") == expected.get("units_priced"))
        per_type.append({
            "type": unit_type, "present": True,
            "min_price_1pct": min_1pct, "max_price_1pct": max_1pct,
            "min_price_exact": min_exact, "max_price_exact": max_exact,
            "sizes_match": all(size_checks),
            "size_fields_matched": sum(1 for item in size_checks if item),
            "units_priced_match": units_match,
            "actual": {key: actual.get(key) for key in (
                "min_price", "max_price", "min_price_size_m2",
                "max_price_size_m2", "size_min_m2", "size_max_m2",
                "units_priced")},
            "expected": {key: expected.get(key) for key in (
                "min_price", "max_price", "min_price_size_m2",
                "max_price_size_m2", "size_min_m2", "size_max_m2",
                "units_priced")},
        })

    expected_as_of = (ref.get("printed_date") or {}).get("value") \
        if isinstance(ref.get("printed_date"), dict) else None
    actual_as_of = result.get("as_of")
    as_of_ok = (actual_as_of or None) == (expected_as_of or None)
    currency_ok = _norm_currency(result.get("currency")) == _norm_currency(
        ref.get("currency"))
    scope_checked = "scope" in ref
    scope_ok = (_norm_scope(result.get("scope")) == _norm_scope(ref.get("scope"))
                if scope_checked else None)

    extras = score_extras(ref, result)
    scored = {
        "dev_slug": ref.get("dev_slug"),
        "drive_file_id": ref.get("drive_file_id"),
        "reference_input": ref.get("input", "text"),
        "input_used": result.get("input") or ref.get("input", "text"),
        "types": per_type,
        "missing_types": missing,
        "extra_types": extra,
        "as_of": {"expected": expected_as_of, "actual": actual_as_of,
                  "match": as_of_ok},
        "currency": {"expected": _norm_currency(ref.get("currency")),
                     "actual": _norm_currency(result.get("currency")),
                     "match": currency_ok},
        "scope": ({"expected": ref.get("scope"),
                   "actual": result.get("scope"), "match": scope_ok}
                  if scope_checked else None),
        "result_notes": result.get("notes"),
    }
    if extras is not None:
        scored["extras"] = extras
    return scored


def run_document(ref: dict, doc: dict | None, conn: sqlite3.Connection) -> dict:
    """Keep missing readings in the denominator, including suppressed sheets."""
    entry: dict = {
        "dev_slug": ref.get("dev_slug"),
        "drive_file_id": ref.get("drive_file_id"),
        "input": ref.get("input", "text"),
        "seconds": 0.0,
        "cost": 0.0,
        "calls": 0,
        "error": None,
    }
    if doc is None:
        entry["error"] = "document not found in catalog"
        entry["score"] = score_result(ref, None)
        return entry
    started = time.monotonic()
    try:
        row = document_reads.cached_price(conn, doc)
        result = price_sqm.decode_type_ranges(row["type_ranges_json"]) if row else None
        if not result:
            raise ValueError("no matching stored reading")
        result["type_ranges"] = result.pop("types", {})
        result["units"] = price_sqm._decode_units(row["units_json"])
        entry["source_version"] = row["source_md5"]
        score = score_result(ref, result)
        entry["score"] = score
        entry["input_used"] = score["input_used"]
        entry["raw_result"] = result
    except Exception as exc:  # keep scoring the remaining documents
        entry["error"] = f"{type(exc).__name__}: {exc}"
        entry["score"] = score_result(ref, None)
    entry["seconds"] = round(time.monotonic() - started, 3)
    return entry


def summarize(entries: list[dict]) -> dict:
    total_types = sum(len(entry["score"]["types"]) for entry in entries)
    types_present = sum(1 for entry in entries for item in entry["score"]["types"]
                        if item["present"])
    min_pct = sum(1 for entry in entries for item in entry["score"]["types"]
                  if item.get("min_price_1pct"))
    max_pct = sum(1 for entry in entries for item in entry["score"]["types"]
                  if item.get("max_price_1pct"))
    both_pct = sum(1 for entry in entries for item in entry["score"]["types"]
                   if item.get("min_price_1pct") and item.get("max_price_1pct"))
    min_exact = sum(1 for entry in entries for item in entry["score"]["types"]
                    if item.get("min_price_exact"))
    max_exact = sum(1 for entry in entries for item in entry["score"]["types"]
                    if item.get("max_price_exact"))
    both_exact = sum(1 for entry in entries for item in entry["score"]["types"]
                     if item.get("min_price_exact") and item.get("max_price_exact"))
    sizes = sum(1 for entry in entries for item in entry["score"]["types"]
                if item.get("sizes_match"))
    counts = sum(1 for entry in entries for item in entry["score"]["types"]
                 if item.get("units_priced_match"))
    missing = sum(len(entry["score"]["missing_types"]) for entry in entries)
    extra = sum(len(entry["score"]["extra_types"]) for entry in entries)
    as_of = sum(1 for entry in entries if entry["score"]["as_of"]["match"])
    currency = sum(1 for entry in entries if entry["score"]["currency"]["match"])
    scope_entries = [entry for entry in entries if entry["score"]["scope"] is not None]
    scope_ok = sum(1 for entry in scope_entries
                   if entry["score"]["scope"]["match"])
    types_all_ok = sum(
        1 for entry in entries
        if not entry["score"]["missing_types"]
        and not entry["score"]["extra_types"]
        and all(item.get("min_price_1pct") and item.get("max_price_1pct")
                and item.get("min_price_exact") and item.get("max_price_exact")
                and item.get("sizes_match") and item.get("units_priced_match")
                for item in entry["score"]["types"])
    )
    return {
        "documents": len(entries),
        "errors": sum(1 for entry in entries if entry.get("error")),
        "documents_all_types_ok": types_all_ok,
        "reference_types": total_types,
        "types_present": types_present,
        "missing_types": missing,
        "extra_types": extra,
        "min_price_within_1pct": min_pct,
        "max_price_within_1pct": max_pct,
        "min_max_within_1pct": both_pct,
        "min_price_exact": min_exact,
        "max_price_exact": max_exact,
        "min_max_exact": both_exact,
        "sizes_match": sizes,
        "units_priced_match": counts,
        "as_of_match": as_of,
        "currency_match": currency,
        "scope_checked": len(scope_entries),
        "scope_match": scope_ok,
        "extras_checked": sum(
            entry["score"].get("extras", {}).get("checked", 0) for entry in entries),
        "extras_matched": sum(
            entry["score"].get("extras", {}).get("matched", 0) for entry in entries),
        "total_cost_usd": round(sum(entry["cost"] for entry in entries), 8),
        "total_calls": sum(entry["calls"] for entry in entries),
        "total_seconds": round(sum(entry["seconds"] for entry in entries), 3),
        "inputs_used": {
            kind: sum(1 for entry in entries if entry.get("input_used") == kind)
            for kind in ("text", "image", "text_then_image", "image_checked")
        },
    }


def render_markdown(report: dict) -> str:
    summary = report["summary"]
    lines = [
        f"# Price reader score — {report['timestamp']}",
        "",
        f"- model: `{report.get('model') or '(reader default)'}`",
        f"- mode: `{report.get('mode') or 'text'}`",
        f"- vision model: `{report.get('vision_model') or '(reader default)'}`",
        f"- documents: {summary['documents']} "
        f"(errors {summary['errors']})",
        f"- types fully correct (both min/max 1%, exact, sizes, count): "
        f"{summary['documents_all_types_ok']}/{summary['documents']} docs",
        f"- per-type min/max within 1%: {summary['min_max_within_1pct']}/"
        f"{summary['reference_types']} (min {summary['min_price_within_1pct']}, "
        f"max {summary['max_price_within_1pct']})",
        f"- per-type min/max exact: {summary['min_max_exact']}/"
        f"{summary['reference_types']} (min {summary['min_price_exact']}, "
        f"max {summary['max_price_exact']})",
        f"- sizes match: {summary['sizes_match']}/{summary['reference_types']}",
        f"- units_priced match: {summary['units_priced_match']}/"
        f"{summary['reference_types']}",
        f"- missing types: {summary['missing_types']}; "
        f"extra types: {summary['extra_types']}",
        f"- as_of match: {summary['as_of_match']}/{summary['documents']}",
        f"- scope match: {summary['scope_match']}/{summary['scope_checked']}",
        f"- currency match: {summary['currency_match']}/{summary['documents']}",
        *([f"- printed extras match: {summary['extras_matched']}/"
           f"{summary['extras_checked']}"] if summary.get("extras_checked") else []),
        f"- inputs used: {summary['inputs_used']}",
        f"- cost: ${summary['total_cost_usd']:.6f} "
        f"({summary['total_calls']} calls)",
        f"- seconds: {summary['total_seconds']}",
        "",
        "| document | input ref | input used | min/max 1% | exact | sizes | "
        "count | missing | extra | as_of | scope | currency | cost | s |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in report["documents"]:
        score = entry["score"]
        types = score["types"]
        n = len(types)
        both_pct = sum(1 for item in types
                       if item.get("min_price_1pct") and item.get("max_price_1pct"))
        both_exact = sum(1 for item in types
                         if item.get("min_price_exact") and item.get("max_price_exact"))
        sizes = sum(1 for item in types if item.get("sizes_match"))
        counts = sum(1 for item in types if item.get("units_priced_match"))
        scope = score.get("scope")
        scope_cell = "n/a" if scope is None else ("yes" if scope["match"] else "no")
        lines.append(
            f"| {entry['dev_slug']} | {score['reference_input']} | "
            f"{score['input_used']} | {both_pct}/{n} | {both_exact}/{n} | "
            f"{sizes}/{n} | {counts}/{n} | {len(score['missing_types'])} | "
            f"{len(score['extra_types'])} | "
            f"{'yes' if score['as_of']['match'] else 'no'} | {scope_cell} | "
            f"{'yes' if score['currency']['match'] else 'no'} | "
            f"{entry['cost']:.6f} | {entry['seconds']} |"
        )
        if entry.get("error"):
            lines.append(f"| ↳ error | {entry['error']} | | | | | | | | | | | | |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="show stored reading coverage without writing reports")
    parser.add_argument("--db", default=str(config.CATALOG_DB),
                        help="catalog sqlite path (opened read-only)")
    parser.add_argument("--reference-dir", default=str(REFERENCE_DIR))
    args = parser.parse_args(argv)

    refs = load_references(Path(args.reference_dir))
    db_path = Path(args.db).resolve()
    conn = _readonly_conn(db_path)
    try:
        entries = []
        for ref in refs:
            doc = find_document(conn, ref.get("dev_slug", ""),
                                ref.get("drive_file_id", ""))
            entries.append(run_document(ref, doc, conn))
    finally:
        conn.close()

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {
        "timestamp": timestamp,
        "model": "stored",
        "vision_model": "stored",
        "mode": "stored",
        "summary": summarize(entries),
        "documents": entries,
    }
    if args.dry_run:
        for entry in entries:
            print(entry["dev_slug"], entry["drive_file_id"], entry["error"] or entry["source_version"])
        print(json.dumps(report["summary"]))
        return 0
    reports_dir = Path(config.DATA_DIR) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    stem = f"price_reader_score_{timestamp}"
    json_path = reports_dir / f"{stem}.json"
    md_path = reports_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    summary = report["summary"]
    print(f"score_price_reader: {summary['documents']} docs, "
          f"min/max 1% {summary['min_max_within_1pct']}/"
          f"{summary['reference_types']}, "
          f"cost ${summary['total_cost_usd']:.6f}, "
          f"{summary['total_seconds']}s")
    print(f"wrote {md_path} / {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
