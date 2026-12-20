#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Score the repaired price-list reader on the hand-checked reference set.

Reads ``tests/reference/price_lists/*.json``, finds each document in the
catalog (read-only), obtains its layout text with ``extractor.extract_text``
(or uses page images for image inputs) and runs the repaired reader
(``price_sqm``). Scores per-type min/max price (1% and exact), sizes, missing
and extra types, printed date (``as_of``), optional ``scope``, currency and
reports cost and seconds. Writes ``data/reports/price_reader_score_<ts>.*``.

``--dry-run`` prints which documents and inputs it would use and whether a
layout text is available, without calling any model.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import config, extractor, llm_chain, price_sqm  # noqa: E402

REFERENCE_DIR = ROOT / "tests" / "reference" / "price_lists"
PRICE_TOLERANCE = 0.01
SIZE_ABS_TOL = 0.01
SIZE_REL_TOL = 0.001

_MODEL_OVERRIDE: dict[str, str | None] = {"model": None}
_ORIGINAL_CHAIN = llm_chain.chain


def _patched_chain(*args, **kwargs):
    providers = _ORIGINAL_CHAIN(*args, **kwargs)
    model = _MODEL_OVERRIDE.get("model")
    if not model:
        return providers
    # A gateway route id (custom-opencode-go/...) is only valid on the
    # OpenCode provider; sending it to another provider gets a 400 that stops
    # the chain. Keep only the provider the id belongs to.
    if model.startswith("custom-opencode-go/"):
        providers = [p for p in providers if p.name == "opencode"] or providers
    return [dataclasses.replace(provider, model=model) for provider in providers]


def install_model_override() -> None:
    """Let --model / --vision-model select the provider model in this process."""
    if llm_chain.chain is not _patched_chain:
        llm_chain.chain = _patched_chain


def set_model(model: str | None) -> None:
    _MODEL_OVERRIDE["model"] = model or None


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
        """SELECT d.dev_slug, d.drive_file_id, d.drive_name, d.doc_type,
                  d.local_path, d.text_path, d.text_chars,
                  dev.name AS dev_name
             FROM documents d
             LEFT JOIN developments dev ON dev.slug = d.dev_slug
            WHERE d.dev_slug = ? AND d.drive_file_id = ?""",
        (dev_slug, drive_file_id),
    ).fetchone()
    return dict(row) if row else None


def _local_path(doc: dict) -> Path | None:
    raw = doc.get("local_path")
    if not raw:
        return None
    path = Path(raw)
    return path if path.exists() else None


def layout_text_for_doc(doc: dict) -> str:
    """Layout text of the document's local PDF (or its stored text file)."""
    path = _local_path(doc)
    if path is not None and path.suffix.lower() == ".pdf":
        return extractor.extract_text_layout(path)
    text_path = doc.get("text_path")
    if text_path and Path(text_path).exists():
        return Path(text_path).read_text(encoding="utf-8", errors="ignore")
    if path is not None and path.suffix.lower() in (".txt", ".md"):
        return path.read_text(encoding="utf-8", errors="ignore")
    return ""


def document_text_for_reader(doc: dict) -> tuple[str, Path | None]:
    """Text the repaired reader reads for a text-input document."""
    path = _local_path(doc)
    if path is not None and path.suffix.lower() == ".pdf":
        text, _engine = extractor.extract_text(path, doc_type=doc.get("doc_type"))
        if text and text.strip():
            return text, path
        return "", path
    text = layout_text_for_doc(doc)
    return text, path


def _max_model_call_id(cost_db: Path) -> int:
    try:
        conn = _readonly_conn(cost_db)
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM model_calls"
            ).fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()
    except Exception:
        return 0


def _model_call_totals(cost_db: Path, after_id: int) -> tuple[int, float]:
    try:
        conn = _readonly_conn(cost_db)
        try:
            row = conn.execute(
                """SELECT COUNT(*) AS calls, COALESCE(SUM(list_cost), 0.0) AS cost
                     FROM model_calls WHERE id > ?""",
                (after_id,),
            ).fetchone()
            return int(row["calls"] or 0), float(row["cost"] or 0.0)
        finally:
            conn.close()
    except Exception:
        return 0, 0.0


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


def run_document(ref: dict, doc: dict | None, *, model: str | None,
                 vision_model: str | None, cost_db: Path,
                 mode: str = "text") -> dict:
    """Run the repaired reader for one reference document."""
    entry: dict = {
        "dev_slug": ref.get("dev_slug"),
        "drive_file_id": ref.get("drive_file_id"),
        "input": ref.get("input", "text"),
        "model": model,
        "vision_model": vision_model,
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
    after_id = _max_model_call_id(cost_db)
    try:
        local = _local_path(doc)
        dev_name = doc.get("dev_name") or doc.get("drive_slug") or ref.get("dev_slug")
        slug = doc["dev_slug"]
        file_id = doc["drive_file_id"]
        # Route the way the pipeline does: an image file goes to the vision
        # reader; a PDF is read from its text first and falls back to page
        # images only when the text read finds no priced unit rows. In
        # image_checked mode every PDF is read from its page images and checked
        # against the layout text. The reference's own "input" is what we
        # expect, not what we choose.
        result = None
        if local is not None and local.suffix.lower() != ".pdf":
            if local is None:
                raise FileNotFoundError(f"local file missing: {doc.get('local_path')}")
            set_model(vision_model or model)
            result = price_sqm._extract_price_data_via_vision(
                dev_name, str(local), dev_slug=slug, drive_file_id=file_id)
            if result is not None and not result.get("input"):
                result["input"] = "image"
        elif mode == "image_checked":
            if local is None:
                raise FileNotFoundError(f"local file missing: {doc.get('local_path')}")
            layout = layout_text_for_doc(doc)
            set_model(vision_model or model)
            result = price_sqm.extract_price_data_image_checked(
                dev_name, str(local), source_text=layout,
                dev_slug=slug, drive_file_id=file_id)
        else:
            text, pdf_path = document_text_for_reader(doc)
            set_model(model)
            text_path_arg = ""
            if text.strip():
                with tempfile.NamedTemporaryFile(
                        "w", suffix=".txt", delete=False, encoding="utf-8"
                ) as handle:
                    handle.write(text)
                    text_path_arg = handle.name
            if text_path_arg:
                try:
                    result = price_sqm.extract_price_data(
                        dev_name, text_path_arg, [],
                        dev_slug=slug, drive_file_id=file_id)
                finally:
                    try:
                        Path(text_path_arg).unlink()
                    except OSError:
                        pass
            if result and price_sqm.UNITS_TRUNCATED_MARKER in (result.get("notes") or ""):
                pass
            elif result and price_sqm._has_priced_unit_rows(result):
                result["input"] = "text"
            elif pdf_path is not None and pdf_path.exists():
                set_model(vision_model or model)
                vision = price_sqm._extract_price_data_via_vision(
                    dev_name, str(pdf_path), dev_slug=slug,
                    drive_file_id=file_id)
                if vision is not None:
                    vision["input"] = "text_then_image"
                result = vision
            elif result is not None:
                result.setdefault("input", "text")
        score = score_result(ref, result)
        entry["score"] = score
        entry["input_used"] = score["input_used"]
        entry["raw_result"] = result
    except Exception as exc:  # keep scoring the remaining documents
        entry["error"] = f"{type(exc).__name__}: {exc}"
        entry["score"] = score_result(ref, None)
    entry["seconds"] = round(time.monotonic() - started, 3)
    calls, cost = _model_call_totals(cost_db, after_id)
    entry["calls"] = calls
    entry["cost"] = round(cost, 8)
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


def dry_run(refs: list[dict], conn: sqlite3.Connection, model: str | None,
            vision_model: str | None, mode: str = "text") -> int:
    print(f"score_price_reader dry-run (no model calls) mode={mode}")
    for ref in refs:
        doc = find_document(conn, ref.get("dev_slug", ""),
                            ref.get("drive_file_id", ""))
        if doc is None:
            print(f"{ref.get('dev_slug')} drive_file_id={ref.get('drive_file_id')} "
                  f"input={ref.get('input', 'text')} DOCUMENT_MISSING")
            continue
        ref_input = ref.get("input", "text")
        local = _local_path(doc)
        if ref_input == "image":
            kind = local.suffix.lower() if local else "missing"
            print(f"{doc['dev_slug']} drive_file_id={doc['drive_file_id']} "
                  f"input=image file={kind} page_images=renderable "
                  f"model={vision_model or model or '(reader default)'}")
        elif mode == "image_checked":
            layout = layout_text_for_doc(doc)
            chars = len(layout.strip())
            print(f"{doc['dev_slug']} drive_file_id={doc['drive_file_id']} "
                  f"input=image_checked layout_chars={chars} "
                  f"layout_text={'non-empty' if chars else 'EMPTY'} "
                  f"model={vision_model or model or '(reader default)'}")
        else:
            layout = layout_text_for_doc(doc)
            chars = len(layout.strip())
            shown = ref_input if ref_input == "text_then_image" else "text"
            print(f"{doc['dev_slug']} drive_file_id={doc['drive_file_id']} "
                  f"input={shown} layout_chars={chars} "
                  f"layout_text={'non-empty' if chars else 'EMPTY'} "
                  f"model={model or '(reader default)'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="print documents/inputs/layout text; no model calls")
    parser.add_argument("--model", default=None,
                        help="gateway model for the text reader (default: reader's)")
    parser.add_argument("--vision-model", default=None,
                        help="gateway model for image inputs (default: --model/reader)")
    parser.add_argument("--mode", choices=("text", "image_checked"), default="text",
                        help="reader mode: text (default) or image_checked "
                             "(every PDF page image, checked against layout text)")
    parser.add_argument("--db", default=str(config.CATALOG_DB),
                        help="catalog sqlite path (opened read-only)")
    parser.add_argument("--reference-dir", default=str(REFERENCE_DIR))
    args = parser.parse_args(argv)

    refs = load_references(Path(args.reference_dir))
    db_path = Path(args.db).resolve()
    conn = _readonly_conn(db_path)
    try:
        if args.dry_run:
            return dry_run(refs, conn, args.model, args.vision_model,
                           mode=args.mode)
        install_model_override()
        cost_db = Path(config.CATALOG_DB)
        entries = []
        for ref in refs:
            doc = find_document(conn, ref.get("dev_slug", ""),
                                ref.get("drive_file_id", ""))
            entries.append(run_document(
                ref, doc, model=args.model,
                vision_model=args.vision_model, cost_db=cost_db,
                mode=args.mode))
            set_model(None)
    finally:
        conn.close()

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {
        "timestamp": timestamp,
        "model": args.model,
        "vision_model": args.vision_model,
        "mode": args.mode,
        "summary": summarize(entries),
        "documents": entries,
    }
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
