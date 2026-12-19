#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only: which already-read price documents the 2026-12-19 fixes affect.

PRICE_READER_VERSION is not bumped yet, so a resume would skip every document
the current reader already wrote. This lists, by ``drive_file_id``, the read
documents whose stored result could change under fixes 2-7, so only those are
re-read later. No model call and no write (the catalog is opened ``mode=ro``).

Reasons (a document can have several; the list is their union):

* ``colour_status``  — the reader's notes talk about colour/legend statuses, or a
                       unit it stored as sold/reserved has no status word on
                       its own text line (fix 2: colour-only status goes to
                       the image path);
* ``untyped_units``  — priced unit rows with no bedroom type (fix 3);
* ``number_format``  — the source text prints amounts with space, dot or
                       mixed thousands separators (fix 4);
* ``area_column``    — the text redefines an area column (patio/terrace/
                       exterior measures) or prints no area words at all while
                       rows carry areas (fixes 5-6);
* ``ph_label``       — the text prints PH / penthouse labels but the stored
                       result has no penthouse type (fix 7).

The signals are over-inclusive on purpose: a re-read of an unaffected document
costs a call; a missed one keeps a wrong figure.

Usage: list_price_reread_affected.py [--db PATH] [--out FILE] [--detail FILE]
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import config  # noqa: E402

CANONICAL = {"studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "villa"}

_COLOUR_NOTE = re.compile(
    r"colou?r|legend|leyenda|\bred\b|\bgreen\b|\byellow\b|\bwhite\b|\bblue\b|"
    r"\brojo|\bverde|amarill|blanco|\bazul|shaded|highlight", re.I)
_SPACED = re.compile(r"(?<![\d.,])\d{1,3}(?:[   ']\d{3}){2,}(?![\d])")
_DOTTED = re.compile(r"(?<![\d.,])\d{1,3}(?:\.\d{3}){2,}(?![\d.,])")
_MIXED = re.compile(r"(?<![\d.,])\d{1,3},\d{3}\.\d{3}(?![\d])")
_REDEFINED = re.compile(
    r"\(?m2?\)?\*\s*=|medidas? aproximadas?|patios? exteriores?|"
    r"exterior (?:area|measure)|approximate (?:measure|area)|\*\s*(?:m2|m²)",
    re.I)
_AREA_WORD = re.compile(r"m2|m²|mts|sqm|sq\.?\s?ft|superficie|area|área", re.I)
_STATUS_WORD = re.compile(
    r"vendid|sold|reserv|apartad|bloquead|blocked|locked|disponib|available|libre",
    re.I)
_PH = re.compile(r"\bPH\b|\bPH[-\s]?\d|pent\s?house", re.I)


def _read_text(path) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def affected(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute(
        """SELECT p.dev_slug, p.drive_file_id, p.notes, p.type_ranges_json,
                  p.units_json, d.text_path
             FROM price_sqm p
             LEFT JOIN documents d
               ON d.dev_slug = p.dev_slug AND d.drive_file_id = p.drive_file_id
            WHERE p.type_ranges_json IS NOT NULL"""
    ).fetchall()
    found: dict[str, dict] = defaultdict(lambda: {"slugs": set(), "reasons": set()})
    for slug, file_id, notes, raw_env, raw_units, text_path in rows:
        try:
            envelope = json.loads(raw_env)
        except (TypeError, ValueError):
            continue
        if not isinstance(envelope, dict) or not envelope.get("reader"):
            continue
        try:
            units = json.loads(raw_units) if raw_units else []
        except ValueError:
            units = []
        text = _read_text(text_path)
        reasons: set[str] = set()
        if _COLOUR_NOTE.search(notes or ""):
            reasons.add("colour_status")
        priced = 0
        sold_labels: list[str] = []
        for unit in units:
            if isinstance(unit, (list, tuple)):
                unit = dict(zip(("unit", "type", "price", "area_m2", "status"),
                                unit))
            if not isinstance(unit, dict):
                continue
            if unit.get("price") and unit.get("type") not in CANONICAL:
                reasons.add("untyped_units")
            if unit.get("price"):
                priced += 1
            if (str(unit.get("status") or "").lower() in ("sold", "reserved")
                    and unit.get("unit")):
                sold_labels.append(str(unit["unit"]))
        if text and sold_labels:
            # A sold/reserved unit whose own line in the text carries no
            # status word got that status from a colour, not from text.
            lines = text.splitlines()
            for label in sold_labels:
                pattern = re.compile(r"(?<![\w.])" + re.escape(label) + r"(?![\w.])")
                own = [line for line in lines if pattern.search(line)]
                if own and not any(_STATUS_WORD.search(line) for line in own):
                    reasons.add("colour_status")
                    break
        if text:
            if _SPACED.search(text) or _DOTTED.search(text) or _MIXED.search(text):
                reasons.add("number_format")
            if _REDEFINED.search(text):
                reasons.add("area_column")
            if priced and not _AREA_WORD.search(text):
                reasons.add("area_column")
            if _PH.search(text) and "penthouse" not in (envelope.get("types") or {}):
                # A PH label in the text and no penthouse in the stored result:
                # the unit was typed otherwise or dropped.
                reasons.add("ph_label")
        if reasons:
            found[file_id]["slugs"].add(slug)
            found[file_id]["reasons"].update(reasons)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(config.CATALOG_DB))
    parser.add_argument("--out", default=None,
                        help="one drive_file_id per line")
    parser.add_argument("--detail", default=None,
                        help="JSON with slugs and reasons per drive_file_id")
    args = parser.parse_args(argv)
    conn = sqlite3.connect(f"file:{Path(args.db).resolve().as_posix()}?mode=ro",
                           uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        found = affected(conn)
        total = conn.execute(
            "SELECT COUNT(DISTINCT drive_file_id) FROM price_sqm "
            "WHERE type_ranges_json LIKE '%\"reader\"%'").fetchone()[0]
    finally:
        conn.close()
    by_reason = Counter(r for item in found.values() for r in item["reasons"])
    print(f"read documents (distinct drive_file_id): {total}")
    print(f"affected: {len(found)}")
    print("by reason:", dict(sorted(by_reason.items())))
    if args.out:
        Path(args.out).write_text(
            "\n".join(sorted(found)) + ("\n" if found else ""), encoding="utf-8")
        print(f"wrote {args.out}")
    if args.detail:
        Path(args.detail).write_text(json.dumps(
            {fid: {"slugs": sorted(v["slugs"]), "reasons": sorted(v["reasons"])}
             for fid, v in sorted(found.items())},
            indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
