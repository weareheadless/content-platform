# -*- coding: utf-8 -*-
"""
Re-read every current price list and store the repaired price/sqm result.

Runs the repaired reader (mcp_server.price_sqm) on every ``price_list``
document that has an existing ``local_path`` (PDFs, scans and image files).
Results are stored through the normal price/sqm path (current row + history,
including ``type_ranges_json`` and ``units_json``). The stored envelope carries
``"reader": "<reader>@<PRICE_READER_VERSION>"`` so a later run can resume.

Usage:
  python scripts/backfill_price_sqm.py --all [--reader text|image_checked]
  python scripts/backfill_price_sqm.py --dev SLUG [--force] [--limit N]
  python scripts/backfill_price_sqm.py --all --reader image_checked --estimate
  python scripts/backfill_price_sqm.py [--dev SLUG] [--all] --sizes-only
"""
import argparse
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, document_reads, extractor, price_sqm, sync  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("backfill_psqm")

# Seconds to sleep between LLM calls (rate-limit politeness).
MAX_CONSECUTIVE_PROVIDER_FAILURES = 5
CALL_DELAY = float(config.__dict__.get("BACKFILL_CALL_DELAY", 1.0))

# Readers supported by the full re-read runner.
READERS = ("text", "image_checked")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
ESTIMATED_COST_PER_CALL_USD = 0.0032

# Document types the re-read covers. Both state unit prices: a price list in the
# ordinary sense, and an availability map that prints the price of each unit
# (and the status of the ones that no longer have one).
DEFAULT_DOC_TYPES = ("price_list", "availability_map")


def reader_label(reader: str) -> str:
    """Envelope label stored in type_ranges_json for this reader/version."""
    return f"{reader}@{price_sqm.PRICE_READER_VERSION}"


def _is_image_path(path) -> bool:
    return Path(str(path)).suffix.lower() in IMAGE_SUFFIXES


def layout_text_for_doc(doc: dict) -> str:
    """Layout text of the document's local PDF (or its stored text file).

    Same rule as ``scripts/score_price_reader.py:layout_text_for_doc``: use
    ``extractor.extract_text_layout`` for PDFs, otherwise the stored text file.
    """
    raw = doc.get("local_path")
    path = Path(raw) if raw and Path(raw).exists() else None
    if path is not None and path.suffix.lower() == ".pdf":
        return extractor.extract_text_layout(path)
    text_path = doc.get("text_path")
    if text_path and Path(text_path).exists():
        return Path(text_path).read_text(encoding="utf-8", errors="ignore")
    if path is not None and path.suffix.lower() in (".txt", ".md"):
        return path.read_text(encoding="utf-8", errors="ignore")
    return ""


def _pdf_page_count(path) -> int:
    """Page count from ``pdfinfo`` (PyMuPDF fallback), at least 1."""
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            completed = subprocess.run(
                [pdfinfo, str(path)], capture_output=True, text=True,
                timeout=15,
            )
            match = re.search(r"^Pages:\s+(\d+)", completed.stdout or "", re.M)
            if match:
                return max(1, int(match.group(1)))
        except Exception:
            pass
    try:
        import fitz
        doc = fitz.open(str(path))
        try:
            return max(1, int(doc.page_count))
        finally:
            doc.close()
    except Exception:
        return 1


def parse_doc_types(raw) -> tuple[str, ...]:
    """Parse ``--doc-types`` into the types the re-read covers.

    ``None`` (or an empty value) means the default: price lists and the
    availability maps that print unit prices. Order is preserved but does not
    matter; the selection always reads a ``price_list`` document before an
    availability map.
    """
    if raw is None:
        return DEFAULT_DOC_TYPES
    if isinstance(raw, (list, tuple)):
        items = [str(item) for item in raw]
    else:
        items = str(raw).split(",")
    parsed = tuple(item.strip() for item in items if item and item.strip())
    return parsed or DEFAULT_DOC_TYPES


def list_price_documents(dev_slug: str | None = None,
                         doc_types: tuple[str, ...] = DEFAULT_DOC_TYPES, *,
                         include_missing: bool = False) -> list[dict]:
    """Eligible pricing documents, optionally including cache misses for replay.

    Eligibility uses ``COALESCE(doc_type_override, doc_type) IN (...)`` and does
    not require ``text_path`` (image files and scans are included). By default
    that is ``price_list`` and ``availability_map``; price lists come first so a
    run that is stopped by ``--limit`` has stored the ordinary price lists
    before the maps that only refine them.
    """
    types = tuple(doc_types) or DEFAULT_DOC_TYPES
    placeholders = ", ".join("?" for _ in types)
    sql = f"""
        SELECT d.*, dev.name AS dev_name, dev.zone AS dev_zone,
               dev.location AS dev_location
          FROM documents d
          LEFT JOIN developments dev ON dev.slug = d.dev_slug
         WHERE COALESCE(d.doc_type_override, d.doc_type) IN ({placeholders})
           AND d.publicly_shareable=1 AND coalesce(d.relevance,'listing') NOT IN ('mismatch','review')
           AND coalesce(dev.lifecycle_state,'active')='active'
    """
    args: list = list(types)
    if dev_slug:
        sql += " AND d.dev_slug = ?"
        args.append(dev_slug)
    sql += (
        " ORDER BY CASE COALESCE(d.doc_type_override, d.doc_type)"
        " WHEN 'price_list' THEN 0 WHEN 'availability_map' THEN 1 ELSE 2 END,"
        " d.dev_slug, d.drive_file_id"
    )
    rows = db.get_conn().execute(sql, args).fetchall()
    docs: list[dict] = []
    for row in rows:
        doc = dict(row)
        local_path = doc.get("local_path")
        if not include_missing and (not local_path or not Path(local_path).exists()):
            continue
        docs.append(doc)
    return docs


def _is_already_read(doc: dict, reader: str, force: bool) -> bool:
    """The same gate applies across readers, restored versions and file IDs."""
    if force:
        raise ValueError("Use Operations force extraction for an approved development")
    return document_reads.known(db.get_conn(), doc)


def read_document(doc: dict, reader: str,
                  extra_docs_cache: dict | None = None) -> dict | None:
    """Run the selected reader for one document."""
    slug = doc["dev_slug"]
    dev_name = doc.get("dev_name") or slug
    drive_file_id = doc.get("drive_file_id")
    local_path = doc.get("local_path")

    # Image-only price lists have nothing to render: the vision reader reads
    # the file directly, on both reader paths.
    if _is_image_path(local_path):
        return price_sqm._extract_price_data_via_vision(
            dev_name, local_path, dev_slug=slug,
            drive_file_id=drive_file_id,
        )

    if reader == "image_checked":
        source_text = layout_text_for_doc(doc)
        return price_sqm.extract_price_data_image_checked(
            dev_name, local_path, source_text=source_text,
            dev_slug=slug, drive_file_id=drive_file_id,
        )

    # Default text path: text first, page images when the text yields no
    # priced units (fallback is inside _extract_price_sqm_with_fallback).
    text_path = doc.get("text_path")
    if not text_path or not Path(text_path).exists():
        text_path = ""
    # One reading per document: sibling documents are not passed to the reader.
    return price_sqm._extract_price_sqm_with_fallback(
        dev_name, slug, text_path, [],
        pdf_path=local_path, drive_file_id=drive_file_id,
    )


def _spend_since(started_iso: str) -> float:
    row = db.get_conn().execute(
        """SELECT coalesce(sum(list_cost),0), count(*) FILTER (WHERE ok AND list_cost IS NULL)
           FROM model_calls WHERE called_at>=?""", (started_iso,)).fetchone()
    if row[1]:
        raise RuntimeError("Unknown model spend; reconcile before continuing")
    return float(row[0])


def _store_result(dev: dict, doc: dict, result: dict, reader: str) -> None:
    """Store through the normal price/sqm path (current row + history)."""
    if not document_reads.current(doc):
        raise RuntimeError("Source changed during price reading")
    result = dict(result)
    warning = price_sqm.apply_reader_currency(result, doc["dev_slug"],
                                               doc["drive_file_id"])
    result["reader"] = reader_label(reader)
    if warning:
        log.warning(f"[{doc['dev_slug']}] {warning}")
    sync.store_price_reading(dev, doc, result)


def _store_pending_result(dev: dict, doc: dict, result: dict,
                          reader: str) -> dict | None:
    """Persist a parsed result before atomically applying its catalog view."""
    prepared = dict(result, reader=reader_label(reader))
    if not document_reads.save_pending(doc, prepared):
        raise RuntimeError("Could not persist pending price reading")
    return sync._consume_read_receipt(dev, doc)


def run_backfill(
        *, reader: str = "text", dev_slug: str | None = None,
        limit: int | None = None, max_cost: float | None = None,
        force: bool = False,
        doc_types: tuple[str, ...] = DEFAULT_DOC_TYPES) -> dict:
    """Read each previously unrequested version once. Resumable."""
    if reader not in READERS:
        raise ValueError(f"unsupported reader: {reader}")
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    started_iso = datetime.now(timezone.utc).isoformat()
    docs = [] if limit == 0 else list_price_documents(dev_slug, doc_types, include_missing=True)
    selected: list[dict] = []
    seen = set()
    skipped_resume = 0
    for doc in docs:
        if _is_already_read(doc, reader, force) or document_reads.key(doc) in seen:
            dev = {
                "slug": doc["dev_slug"],
                "name": doc.get("dev_name") or doc["dev_slug"],
                "zone": doc.get("dev_zone"),
                "location": doc.get("dev_location"),
            }
            sync._replay_document(dev, doc)
            skipped_resume += 1
            continue
        if not doc.get("local_path") or not Path(doc["local_path"]).is_file():
            continue
        seen.add(document_reads.key(doc))
        selected.append(doc)
        if limit is not None and len(selected) >= limit:
            break

    stats = {
        "documents_found": len(docs),
        "skipped_resume": skipped_resume,
        "selected": len(selected),
        "read": 0,
        "stored": 0,
        "pending": 0,
        "with_priced_units": 0,
        "no_prices": 0,
        "provider_failures": 0,
        "truncated": 0,
        "no_result": 0,
        "errors": 0,
        "cost_stopped": False,
        "spend": 0.0,
    }
    extra_docs_cache: dict[str, list[tuple[str, str]]] = {}
    consecutive_failures = 0
    stats["provider_stopped"] = False
    for doc in selected:
        current_spend = _spend_since(started_iso)
        if max_cost is not None:
            if current_spend >= max_cost:
                log.warning(
                    "stopping before next document: spend $%.4f exceeds "
                    "--max-cost $%.4f", current_spend, max_cost,
                )
                stats["cost_stopped"] = True
                break
        slug = doc["dev_slug"]
        drive_file_id = doc["drive_file_id"]
        if not document_reads.claim(doc):
            stats["skipped_resume"] += 1
            continue
        stats["read"] += 1
        try:
            result = read_document(doc, reader, extra_docs_cache)
        except extractor.ProviderUnavailable as exc:
            stats["provider_failures"] += 1
            consecutive_failures += 1
            if consecutive_failures >= MAX_CONSECUTIVE_PROVIDER_FAILURES:
                log.warning(
                    "stopping: %d documents in a row got no model answer "
                    "(providers out of credit or down); resume later",
                    consecutive_failures)
                stats["provider_stopped"] = True
                break
            log.warning(
                f"[{slug}] {drive_file_id} provider unavailable — not stored: "
                f"{exc}"
            )
            time.sleep(CALL_DELAY)
            continue
        except Exception as exc:
            stats["errors"] += 1
            log.exception(
                f"[{slug}] {drive_file_id} price re-read failed: {exc}"
            )
            time.sleep(CALL_DELAY)
            continue
        consecutive_failures = 0
        if result and price_sqm.UNITS_TRUNCATED_MARKER in (
                result.get("notes") or ""):
            stats["provider_failures"] += 1
            stats["truncated"] += 1
            log.warning(
                f"[{slug}] {drive_file_id} truncated answer — not stored"
            )
            time.sleep(CALL_DELAY)
            continue
        if not result:
            stats["no_result"] += 1
            log.warning(f"[{slug}] {drive_file_id} reader returned no result")
            time.sleep(CALL_DELAY)
            continue

        dev = {
            "slug": slug,
            "name": doc.get("dev_name") or slug,
            "zone": doc.get("dev_zone"),
            "location": doc.get("dev_location"),
        }
        if _store_pending_result(dev, doc, result, reader) is None:
            stats["pending"] += 1
            log.info("[%s] %s price receipt saved; projection held", slug, drive_file_id)
            time.sleep(CALL_DELAY)
            continue
        stats["stored"] += 1
        if price_sqm._has_any_value(result.get("price_per_sqm") or {}):
            stats["with_priced_units"] += 1
        else:
            stats["no_prices"] += 1
        log.info(
            f"[{slug}] {drive_file_id} price/sqm ({reader}): "
            f"{result.get('price_per_sqm')}"
        )
        time.sleep(CALL_DELAY)

    if limit != 0:
        stats["spend"] = _spend_since(started_iso)
    log.info(
        "Price re-read summary: reader=%s read=%d stored=%d pending=%d "
        "with_priced_units=%d no_prices=%d provider_failures=%d "
        "truncated=%d no_result=%d errors=%d skipped_resume=%d spend=$%.4f",
        reader, stats["read"], stats["stored"], stats["pending"], stats["with_priced_units"],
        stats["no_prices"], stats["provider_failures"], stats["truncated"],
        stats["no_result"], stats["errors"], stats["skipped_resume"],
        stats["spend"],
    )
    return stats


def _estimate_calls(doc: dict, reader: str) -> int:
    if reader == "text":
        return 1
    local_path = doc.get("local_path")
    if _is_image_path(local_path):
        return 1
    if str(local_path).lower().endswith(".pdf"):
        pages = min(_pdf_page_count(local_path), 20)
        return math.ceil(pages / 4)
    return 1


def estimate_run(*, reader: str = "text", dev_slug: str | None = None,
                 limit: int | None = None, force: bool = False,
                 doc_types: tuple[str, ...] = DEFAULT_DOC_TYPES) -> dict:
    """Estimate documents and model calls without calling any model."""
    if reader not in READERS:
        raise ValueError(f"unsupported reader: {reader}")
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    docs = [] if limit == 0 else list_price_documents(dev_slug, doc_types)
    selected: list[dict] = []
    seen = set()
    skipped_resume = 0
    for doc in docs:
        if _is_already_read(doc, reader, force) or document_reads.key(doc) in seen:
            skipped_resume += 1
            continue
        seen.add(document_reads.key(doc))
        selected.append(doc)
        if limit is not None and len(selected) >= limit:
            break
    pdf_count = sum(1 for d in selected
                    if str(d.get("local_path")).lower().endswith(".pdf"))
    image_count = sum(1 for d in selected if _is_image_path(d.get("local_path")))
    other_count = len(selected) - pdf_count - image_count
    calls = sum(_estimate_calls(doc, reader) for doc in selected)
    cost = calls * ESTIMATED_COST_PER_CALL_USD
    return {
        "documents": len(selected),
        "pdfs": pdf_count,
        "images": image_count,
        "other": other_count,
        "skipped_resume": skipped_resume,
        "reader": reader,
        "doc_types": list(tuple(doc_types) or DEFAULT_DOC_TYPES),
        "estimated_calls": calls,
        "estimated_cost_usd": round(cost, 4),
    }


def print_estimate(estimate: dict) -> None:
    print(
        f"Documents to read: {estimate['documents']} "
        f"({estimate['pdfs']} PDFs, {estimate['images']} image files)"
    )
    if estimate.get("doc_types"):
        print(f"Document types: {', '.join(estimate['doc_types'])}")
    print(f"Reader: {estimate['reader']}")
    print(f"Estimated model calls: {estimate['estimated_calls']}")
    print(
        f"Estimated cost: ${estimate['estimated_cost_usd']:.4f} "
        f"(at ${ESTIMATED_COST_PER_CALL_USD} per call)"
    )


def backfill_dev(dev: dict, force: bool = False, reader: str = "text") -> int:
    """Compatibility wrapper: re-read one development's price lists."""
    stats = run_backfill(reader=reader, dev_slug=dev["slug"], force=force)
    return stats["stored"]


def backfill_sizes_dev(dev: dict, force: bool = False) -> int:
    """Fill missing sizes from already transcribed units without another read."""
    slug = dev["slug"]
    done = 0
    docs = db.get_documents(slug)
    for doc in docs:
        if doc.get("doc_type") != "price_list" or not document_reads.current(doc):
            continue
        existing = db.get_price_sqm(slug, doc["drive_file_id"])
        if not existing or existing["source_md5"] != document_reads.version(doc):
            continue
        units = price_sqm._decode_units(existing["units_json"])
        sizes = [value for row in price_sqm.pricing_rows(units)
                 if (value := price_sqm._coerce_size(row.get("area_m2")))]
        if sizes:
            with db.transaction() as conn:
                done += conn.execute(
                    """UPDATE price_sqm SET size_m2_min=?, size_m2_max=?
                       WHERE dev_slug=? AND drive_file_id=? AND source_md5=? AND units_json=?
                       AND size_m2_min IS NULL AND size_m2_max IS NULL""",
                    (min(sizes), max(sizes), slug, doc["drive_file_id"],
                     existing["source_md5"], existing["units_json"])).rowcount
    return done


def main():
    parser = argparse.ArgumentParser(
        description="Re-read price/sqm extraction or backfill unit surface ranges",
    )
    parser.add_argument("--dev", type=str, default=None, help="Restrict to a single dev")
    parser.add_argument("--all", action="store_true",
                        help="Run across all devs with price lists (default)")
    parser.add_argument("--force", action="store_true",
                        help="Re-read even if the stored envelope has this reader")
    parser.add_argument(
        "--reader", choices=READERS, default="text",
        help="Reader path: text (default) or image_checked",
    )
    parser.add_argument(
        "--doc-types", default=",".join(DEFAULT_DOC_TYPES),
        help="Comma-separated document types to re-read "
             f"(default: {','.join(DEFAULT_DOC_TYPES)}); price lists are read "
             "before availability maps",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Maximum number of documents to read in this run",
    )
    parser.add_argument(
        "--max-cost", type=float, default=None,
        help="Stop before the next document once model spend exceeds USD",
    )
    parser.add_argument(
        "--estimate", action="store_true",
        help="Print document/call/cost estimate without calling any model",
    )
    parser.add_argument(
        "--sizes-only", action="store_true",
        help="Fill only missing min/max unit surface; skip full price extraction",
    )
    args = parser.parse_args()
    if args.force:
        parser.error("Use Operations force extraction for an approved development")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be non-negative")
    if args.limit == 0:
        if args.estimate:
            print_estimate(estimate_run(reader=args.reader, limit=0,
                                        doc_types=parse_doc_types(args.doc_types)))
        return

    if args.sizes_only:
        config.ensure_dirs()
        db.init_db()
        if args.dev:
            dev = db.get_development(args.dev) or db.get_development_by_name(args.dev)
            targets = [dev] if dev else []
            if not targets:
                log.error(f"Development '{args.dev}' not found")
                sys.exit(1)
        else:
            targets = []
            for d in db.list_developments(limit=100000):
                pls = [x for x in db.get_documents(d["slug"])
                       if x["doc_type"] == "price_list" and x.get("text_path")]
                if pls:
                    targets.append(d)
        log.info(f"Backfilling unit surface ranges for {len(targets)} devs")
        total = 0
        for dev in targets:
            try:
                total += backfill_sizes_dev(dev, force=args.force)
            except Exception as e:
                log.exception(f"[{dev['slug']}] backfill failed: {e}")
        log.info(f"Backfill done: {total} unit surface ranges stored")
        return

    if args.dev:
        # Keep the old friendly error when the dev slug/name is unknown.
        if not (db.get_development(args.dev)
                or db.get_development_by_name(args.dev)):
            log.error(f"Development '{args.dev}' not found")
            sys.exit(1)

    if args.estimate:
        estimate = estimate_run(
            reader=args.reader, dev_slug=args.dev, limit=args.limit,
            force=args.force, doc_types=parse_doc_types(args.doc_types),
        )
        print_estimate(estimate)
        return

    config.ensure_dirs()
    db.init_db()
    stats = run_backfill(
        reader=args.reader, dev_slug=args.dev, limit=args.limit,
        max_cost=args.max_cost, force=args.force,
        doc_types=parse_doc_types(args.doc_types),
    )
    log.info(
        "Done: read=%d stored=%d pending=%d with_priced_units=%d no_prices=%d "
        "provider_failures=%d spend=$%.4f",
        stats["read"], stats["stored"], stats["pending"], stats["with_priced_units"],
        stats["no_prices"], stats["provider_failures"], stats["spend"],
    )


if __name__ == "__main__":
    main()
