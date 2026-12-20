#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Recover the layout text layer of price-list / availability-map PDFs.

For documents whose stored text is missing or shorter than 300 chars, or whose
stored OCR text has 30% fewer printed characters than the PDF's own layout text
layer (an older OCR that lost pages), and whose local file is a PDF with a
layout-preserved text layer of at least 300 chars, write the text file where the scanner writes it and set
``documents.text_path`` / ``text_chars`` / ``ocr_engine='layout'``.

Default is a read-only dry run; pass ``--apply`` to write.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import config, db, extractor  # noqa: E402

MIN_LAYOUT_CHARS = 300
# Stored text from an older OCR pass can lose pages (baikal, 2026-12-20: 4,717
# OCR chars against a 7,589-char text layer, page 7 missing). The PDF's own text
# layer replaces it when it is clearly longer.
LONGER_RATIO = 1.3
DOC_TYPES = ("price_list", "availability_map")


def _readonly_conn() -> sqlite3.Connection:
    path = Path(config.CATALOG_DB)
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _ink(text: str) -> int:
    """Printed characters, whitespace excluded."""
    return sum(1 for ch in text if not ch.isspace())


def find_recovery_candidates(conn: sqlite3.Connection) -> list[dict]:
    """Rows whose PDF has a recoverable layout text layer."""
    rows = conn.execute(
        """SELECT dev_slug, drive_file_id, drive_name, doc_type, local_path,
                  text_path, text_chars, ocr_engine
             FROM documents
            WHERE COALESCE(doc_type_override, doc_type) IN (?, ?)
              AND COALESCE(ocr_engine, '') != 'layout'
            ORDER BY dev_slug, drive_file_id""",
        DOC_TYPES,
    ).fetchall()
    candidates: list[dict] = []
    for row in rows:
        doc = dict(row)
        local_path = doc.get("local_path")
        if not local_path:
            continue
        path = Path(local_path)
        if path.suffix.lower() != ".pdf" or not path.exists():
            continue
        stored = int(doc.get("text_chars") or 0)
        missing = not doc.get("text_path") or stored < MIN_LAYOUT_CHARS
        text = extractor.extract_text_layout(path)
        if len(text.strip()) < MIN_LAYOUT_CHARS:
            continue
        if not missing:
            # Layout text pads with spaces: compare the printed characters only.
            try:
                old = Path(doc["text_path"]).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                old = ""
            if not old or _ink(text) < _ink(old) * LONGER_RATIO:
                continue
        doc["layout_text"] = text
        doc["layout_chars"] = len(text)
        candidates.append(doc)
    return candidates


def recover_price_text(*, apply: bool = False, conn: sqlite3.Connection | None = None,
                       storage_dir: Path | None = None) -> dict:
    """Find and optionally apply layout-text recovery.

    Returns ``{"candidates": [...], "recovered": n, "applied": bool}``.
    """
    own_conn = conn is None
    if conn is None:
        if apply:
            db.init_db()
            conn = db.get_conn()
            conn.row_factory = sqlite3.Row
        else:
            conn = _readonly_conn()
    try:
        candidates = find_recovery_candidates(conn)
        recovered = 0
        storage = Path(storage_dir) if storage_dir is not None else Path(config.STORAGE_DIR)
        if apply:
            for candidate in candidates:
                text = candidate["layout_text"]
                slug = candidate["dev_slug"]
                file_id = candidate["drive_file_id"]
                text_path = storage / slug / config.TEXT_DIR_NAME / f"{file_id}.txt"
                extractor.save_text(text, text_path)
                conn.execute(
                    """UPDATE documents
                          SET text_path = ?, text_chars = ?, ocr_engine = 'layout'
                        WHERE dev_slug = ? AND drive_file_id = ?""",
                    (str(text_path), len(text), slug, file_id),
                )
                recovered += 1
            conn.commit()
        return {
            "applied": bool(apply),
            "recovered": recovered if apply else len(candidates),
            "candidates": candidates,
        }
    finally:
        if own_conn:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="list candidates without writing (default)")
    parser.add_argument("--apply", action="store_true",
                        help="write text files and update documents")
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    apply = bool(args.apply)
    config.ensure_dirs()
    result = recover_price_text(apply=apply)
    for candidate in result["candidates"]:
        action = "RECOVER" if apply else "WOULD RECOVER"
        print(f"{action} {candidate['dev_slug']} {candidate['drive_file_id']} "
              f"{candidate.get('doc_type')} layout_chars={candidate['layout_chars']} "
              f"{candidate.get('drive_name') or ''}".rstrip())
    label = "recovered" if apply else "would recover"
    print(f"recover_price_text: {label} {result['recovered']} documents")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
