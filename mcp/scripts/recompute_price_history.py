#!/usr/bin/env python3
"""Recompute listing price history points from surviving price lists.

Points written before price per m² was computed from transcribed unit rows
were the model's own "typical unit" estimate, and they carry noise. For every
estimate point whose source price list can still be read — its text, or its
PDF through the vision fallback, exactly as the scanner reads it — re-extract
the figures (now computed from the sheet's own unit rows) and append a computed
sibling with the same development, approval time, revision and source
documents. The estimate rows stay exactly as they are, flagged, and are never
displayed.

Dry run by default; ``--apply`` writes. The backfill writes history only and
never calls ``store_price_sqm``.

Usage:
  python scripts/recompute_price_history.py [--apply] [--dev SLUG] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, extractor, llm_chain, price_history, price_sqm  # noqa: E402

TABLE = price_history.TABLE

log = logging.getLogger(__name__)


def _split_source(entry: str) -> tuple[str, str]:
    """Split a source_documents entry into its drive name and stated date."""
    name, separator, date = str(entry).rpartition(" | ")
    if not separator:
        return " ".join(str(entry).split()), ""
    return " ".join(name.split()), date.strip()[:10]


def _document_for(docs: list[dict], name: str, date: str) -> dict | None:
    """The development's document for a price list name and stated date."""
    matches = [doc for doc in docs
               if " ".join(str(doc.get("drive_name") or "").split()) == name]
    if len(matches) > 1 and date:
        matches = [doc for doc in matches
                   if str(doc.get("modified_time") or "")[:10] == date]
    return matches[0] if len(matches) == 1 else None


def _source_figures(dev: dict, docs: list[dict], entry: str) -> tuple[dict, dict | None, str]:
    """Extract one source's computed figures, or the reason it cannot be used.

    Read the source the way the scanner does: the text file when it survives,
    otherwise the local PDF through the vision fallback. A document is only
    ``missing_text`` when neither file exists on disk.
    """
    name, date = _split_source(entry)
    doc = _document_for(docs, name, date)
    if doc is None:
        return {}, None, "no_document"
    text_path = doc.get("text_path")
    has_text = bool(text_path) and Path(text_path).exists()
    pdf_path = doc.get("local_path")
    has_pdf = bool(pdf_path) and Path(pdf_path).exists()
    if not has_text and not has_pdf:
        return {}, None, "missing_text"
    # With no text file the fallback expects an empty path (it returns None for
    # one) and reaches the PDF through pdf_path.
    try:
        result = price_sqm._extract_price_sqm_with_fallback(
            dev.get("name") or dev["slug"], dev["slug"],
            str(text_path) if has_text else "",
            [],
            pdf_path=str(pdf_path) if has_pdf else None,
        )
    except (extractor.ProviderUnavailable, llm_chain.LLMUnavailable) as exc:
        # No model answered: this sheet was not read, which is not the same as a
        # sheet with no price. Skip this point and keep the run going.
        log.warning("[%s] %s unread — %s", dev.get("slug"), name, exc)
        return {}, None, "unread"
    if not isinstance(result, dict):
        return {}, None, "no_result"
    if price_sqm.UNITS_TRUNCATED_MARKER in (result.get("notes") or ""):
        # The model never finished inside the output budget: the sheet was not
        # read, so this is never a computed figure.
        return {}, None, "truncated"
    if not price_history.is_computed_notes(result.get("notes")):
        return {}, None, "not_computed"
    figures = result.get("price_per_sqm") or {}
    if not figures:
        return {}, None, "no_figures"
    counts = price_history.unit_counts_from_notes(result.get("notes"))
    if counts is None:
        # A deterministic markdown figure states no counts in its note; the
        # table rows it used can still be counted from the same text.
        text = (Path(text_path).read_text(encoding="utf-8", errors="ignore")
                if has_text else "")
        markdown_counts = price_sqm.markdown_unit_counts(text) or {}
        counts = {db.UNIT_TYPE_TO_COL.get(key, key): number
                  for key, number in markdown_counts.items()} or None
    return figures, counts, "ok"


def _has_computed_sibling(conn, row: dict) -> bool:
    """Whether this estimate point was already recomputed (idempotent re-run)."""
    if row.get("revision_id") is None:
        sql = (f"SELECT 1 FROM {TABLE} WHERE dev_slug=? AND approved_at=? "
               "AND method='computed'")
        params = (row["dev_slug"], row["approved_at"])
    else:
        sql = (f"SELECT 1 FROM {TABLE} WHERE dev_slug=? AND revision_id=? "
               "AND method='computed'")
        params = (row["dev_slug"], row["revision_id"])
    return conn.execute(sql, params).fetchone() is not None


def _insert_computed(conn, old: dict, points: dict, unit_counts: dict | None) -> int:
    """Append a computed sibling, copying the estimate's identity and range."""
    cursor = conn.execute(
        f"""INSERT INTO {TABLE}
              (dev_slug, approved_at, revision_id, price_range, currency,
               price_min, price_max, price_min_usd, price_max_usd, exchange_rate,
               price_per_sqm, size_m2_min, size_m2_max,
               change_pct, change_pct_usd, compared_typologies, suspect_typologies,
               source_documents, method, unit_counts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,0,'[]',?,'computed',?)""",
        (old["dev_slug"], old["approved_at"], old["revision_id"],
         old["price_range"], old["currency"], old["price_min"], old["price_max"],
         old["price_min_usd"], old["price_max_usd"], old["exchange_rate"],
         json.dumps(points, sort_keys=True), old["size_m2_min"], old["size_m2_max"],
         old["source_documents"],
         json.dumps(unit_counts, sort_keys=True) if unit_counts else None),
    )
    return cursor.lastrowid


def recompute(*, apply: bool = False, dev: str | None = None,
              limit: int | None = None, progress: bool = False) -> dict:
    """Recompute estimate points whose source survives; return the counts.

    ``progress`` prints one flushed line per examined point to stdout, so a
    long backfill shows what it is doing as it goes.
    """
    conn = db.get_conn()
    sql = (f"SELECT * FROM {TABLE} WHERE method='estimate'")
    params: list = []
    if dev:
        sql += " AND dev_slug=?"
        params.append(dev)
    sql += " ORDER BY dev_slug, approved_at, id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    estimates = [dict(row) for row in conn.execute(sql, params).fetchall()]

    examined = 0
    sources_with_text = 0
    recomputed = 0
    skipped: Counter = Counter()
    docs_cache: dict[str, list[dict]] = {}
    recomputed_by_dev: Counter = Counter()
    total = len(estimates)

    def _report(old: dict, outcome: str) -> None:
        if not progress:
            return
        stamp = str(old.get("approved_at") or "")[:10]
        print(f"[{examined}/{total}] {old['dev_slug']} {stamp} → {outcome}",
              flush=True)

    def _finish_development(dev_slug: str | None) -> None:
        """Recompute change fields once a development's points are all done.

        Called on leaving a development and at the end of the run, so an
        interrupted backfill leaves consistent change fields for every
        development it finished. ``recompute_computed_changes`` commits its own
        updates.
        """
        if apply and dev_slug is not None and recomputed_by_dev[dev_slug]:
            price_history.recompute_computed_changes(dev_slug)

    current_dev: str | None = None

    for old in estimates:
        examined += 1
        if old["dev_slug"] != current_dev:
            _finish_development(current_dev)
            current_dev = old["dev_slug"]
        if _has_computed_sibling(conn, old):
            skipped["has_computed_sibling"] += 1
            _report(old, "skipped:has_computed_sibling")
            continue
        try:
            sources = json.loads(old.get("source_documents") or "[]")
        except ValueError:
            sources = []
        if not sources:
            skipped["no_sources"] += 1
            _report(old, "skipped:no_sources")
            continue
        docs = docs_cache.get(old["dev_slug"])
        if docs is None:
            docs = docs_cache[old["dev_slug"]] = db.get_documents(old["dev_slug"])
        development = db.get_development(old["dev_slug"]) or {"slug": old["dev_slug"]}

        figures: dict[str, float] = {}
        unit_counts: dict[str, int] = {}
        reason = "ok"
        for entry in sources:
            name, date = _split_source(entry)
            doc = _document_for(docs, name, date)
            if doc is not None and doc.get("text_path") and Path(doc["text_path"]).exists():
                sources_with_text += 1
            source_figures, source_counts, reason = _source_figures(development, docs, entry)
            if reason != "ok":
                break
            # The extractor names canonical types ("2_bed"); history stores the
            # price_sqm column ("price_2_bed"), like the approval writer.
            figures.update({db.UNIT_TYPE_TO_COL.get(key, key): value
                            for key, value in source_figures.items()})
            unit_counts.update(source_counts or {})
        if reason != "ok":
            skipped[reason] += 1
            _report(old, f"skipped:{reason}")
            continue
        points = price_history.per_sqm_points(
            {"price_per_sqm": {"values": figures, "currency": None}})
        if not points:
            skipped["no_banded_figures"] += 1
            _report(old, "skipped:no_banded_figures")
            continue
        if apply:
            _insert_computed(conn, old, points, unit_counts or None)
            # Commit this one insert now. Each point costs minutes of model
            # calls, so an uncommitted INSERT would hold SQLite's write lock for
            # the whole run and starve every other writer (the live job worker
            # crash-loops on 'database is locked'). The reads above are plain
            # SELECTs, which start no transaction under this connection's
            # default isolation mode, so no lock is open while a source is read.
            conn.commit()
        recomputed += 1
        recomputed_by_dev[old["dev_slug"]] += 1
        _report(old, "recomputed")

    _finish_development(current_dev)

    # Developments whose computed series (existing + newly inserted) has at
    # least two points, i.e. one that can show a change.
    computed_counts = {
        row["dev_slug"]: row["n"] for row in conn.execute(
            f"SELECT dev_slug, COUNT(*) AS n FROM {TABLE} WHERE method='computed' "
            "GROUP BY dev_slug").fetchall()
    }
    if not apply:
        for dev_slug, number in recomputed_by_dev.items():
            computed_counts[dev_slug] = computed_counts.get(dev_slug, 0) + number
    developments_ready = sum(
        1 for slug, number in computed_counts.items()
        if number >= 2 and (not dev or slug == dev))

    return {
        "examined": examined,
        "sources_with_text": sources_with_text,
        "recomputed": recomputed,
        "skipped": dict(skipped),
        "skipped_total": sum(skipped.values()),
        "developments_with_two_computed": developments_ready,
        "applied": apply,
    }


def _history_has_method() -> bool:
    columns = {row[1] for row in db.get_conn().execute(
        "PRAGMA table_info(listing_price_history)").fetchall()}
    return "method" in columns


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Recompute listing price history points from surviving price lists")
    parser.add_argument("--apply", action="store_true",
                        help="write the computed points (default: dry run)")
    parser.add_argument("--dev", metavar="SLUG",
                        help="limit the backfill to one development")
    parser.add_argument("--limit", type=int, metavar="N",
                        help="cap the number of estimate points examined")
    args = parser.parse_args(argv)

    config.ensure_dirs()
    if args.apply:
        db.init_db()
    elif not _history_has_method():
        # A dry run writes nothing, including the additive schema migration.
        print("listing_price_history has no method column yet; restart the "
              "service once to apply the migration, or run with --apply")
        return 2
    result = recompute(apply=args.apply, dev=args.dev, limit=args.limit,
                       progress=True)

    print(f"points examined: {result['examined']}")
    print(f"sources with text: {result['sources_with_text']}")
    print(f"points recomputed: {result['recomputed']}"
          f"{'' if args.apply else ' (dry run)'}")
    reasons = ", ".join(f"{reason}={count}"
                        for reason, count in sorted(result["skipped"].items()))
    print(f"points skipped: {result['skipped_total']}"
          f"{f' ({reasons})' if reasons else ''}")
    print("developments with >=2 computed points: "
          f"{result['developments_with_two_computed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
