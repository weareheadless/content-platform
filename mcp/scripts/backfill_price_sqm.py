# -*- coding: utf-8 -*-
"""
Backfill price/sqm extraction for existing price lists.

Runs the sampled price/sqm extraction (mcp_server.price_sqm) on every
existing price_list document that has text but no price_sqm extraction yet.
This lets us compare price/sqm across devs for market stats.

Usage:
  python scripts/backfill_price_sqm.py [--dev SLUG] [--all] [--force]
  python scripts/backfill_price_sqm.py [--dev SLUG] [--all] --sizes-only
"""
import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, price_sqm  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("backfill_psqm")

# Seconds to sleep between LLM calls (rate-limit politeness).
CALL_DELAY = float(config.__dict__.get("BACKFILL_CALL_DELAY", 1.0))


def backfill_dev(dev: dict, force: bool = False) -> int:
    """Run price/sqm extraction on a dev's price lists. Returns count."""
    slug = dev["slug"]
    done = 0
    docs = db.get_documents(slug)
    # Extra docs that may carry unit sizes (m²) when the price list does not.
    extra_docs = [
        (d.get("doc_type"), d.get("text_path"))
        for d in docs
        if d.get("doc_type") in price_sqm.EXTRA_SIZE_DOC_TYPES
        and d.get("text_path") and Path(d["text_path"]).exists()
    ]
    for doc in docs:
        if doc.get("doc_type") != "price_list":
            continue
        text_path = doc.get("text_path")
        if not text_path or not Path(text_path).exists():
            continue

        # Skip if already extracted (unless force).
        if not force:
            existing = db.get_price_sqm(slug, doc["drive_file_id"])
            has_price = any(existing.get(col) is not None
                            for col in db.PRICE_SQM_COLUMNS) if existing else False
            has_surface = bool(existing and (
                existing.get("size_m2_min") is not None
                or existing.get("size_m2_max") is not None
            ))
            if existing and has_price and has_surface:
                continue
            if existing and not has_price and price_sqm.NO_PRICE_SIZE_MARKER in (
                    existing.get("notes") or ""):
                continue

        result = price_sqm._extract_price_sqm_with_fallback(
            dev.get("name") or slug, slug, text_path, extra_docs,
            pdf_path=doc.get("local_path"),
            drive_file_id=doc.get("drive_file_id"),
        )
        if result:
            # Reuse the currency already detected by the main extraction for
            # this same document (authoritative), with a magnitude post-check.
            currency, warning = price_sqm.resolve_currency(
                slug, doc["drive_file_id"],
                result.get("currency"), result.get("price_per_sqm") or {},
            )
            result["currency"] = currency
            if warning:
                log.warning(f"[{slug}] {warning}")
            price_sqm.store_price_sqm(
                slug, doc["drive_file_id"], result,
                source_md5=doc.get("md5"),
            )
            # Backfill = first capture: record the initial snapshot so charts
            # have a baseline even before the update loop sees a change.
            price_sqm.capture_history(
                slug, dev.get("name"), doc["drive_file_id"],
                zone=dev.get("zone"), location=dev.get("location"),
                currency=currency, pps=result.get("price_per_sqm") or {},
                notes=result.get("notes"), source_md5=doc.get("md5"),
                size_m2_min=result.get("size_m2_min"),
                size_m2_max=result.get("size_m2_max"),
                type_ranges_json=price_sqm.encode_type_ranges(result),
                units_json=price_sqm.encode_units(result),
            )
            done += 1
            log.info(f"[{slug}] price/sqm: {result.get('price_per_sqm')}")
        time.sleep(CALL_DELAY)
    return done


def backfill_sizes_dev(dev: dict, force: bool = False) -> int:
    """Fill only missing unit surface ranges for a development.

    Markdown tables cost no LLM calls. Non-table text uses the small
    size-only extractor; existing price/sqm values are carried forward intact.
    """
    slug = dev["slug"]
    done = 0
    docs = db.get_documents(slug)
    extra_texts = []
    extra_priority = {"brochure": 0, "availability_map": 1, "technical_specs": 2}
    extra_docs = sorted(
        (extra for extra in docs
         if extra.get("doc_type") in extra_priority
         and extra.get("text_path")
         and Path(extra["text_path"]).exists()),
        key=lambda extra: extra_priority[extra["doc_type"]],
    )
    for extra in extra_docs:
        try:
            extra_texts.append(Path(extra["text_path"]).read_text(
                encoding="utf-8", errors="ignore"))
        except OSError:
            continue

    for doc in docs:
        if doc.get("doc_type") != "price_list":
            continue
        text_path = doc.get("text_path")
        if not text_path or not Path(text_path).exists():
            continue
        existing = db.get_price_sqm(slug, doc["drive_file_id"])
        if (not force and existing and (
                existing.get("size_m2_min") is not None
                or existing.get("size_m2_max") is not None)):
            continue
        text = Path(text_path).read_text(encoding="utf-8", errors="ignore")
        has_table_range = any(
            price_sqm.extract_size_range_from_markdown(source)
            for source in [text, *extra_texts]
        )
        result = price_sqm.extract_size_range_only(
            dev.get("name") or slug, text, extra_texts,
        )
        if not result:
            continue

        old_min = existing.get("size_m2_min") if existing else None
        old_max = existing.get("size_m2_max") if existing else None
        if (old_min, old_max) == (
                result["size_m2_min"], result["size_m2_max"]):
            continue

        values = {}
        if existing:
            values = {
                key: existing.get(column)
                for key, column in db.UNIT_TYPE_TO_COL.items()
            }
        notes = (existing or {}).get("notes") or ""
        marker = "size range from size-only backfill"
        if marker not in notes:
            notes = f"{notes} | {marker}".strip(" |")
        data = {
            "price_per_sqm": values,
            "currency": (existing or {}).get("currency"),
            "notes": notes,
            "size_m2_min": result["size_m2_min"],
            "size_m2_max": result["size_m2_max"],
        }
        price_sqm.store_price_sqm(
            slug, doc["drive_file_id"], data, source_md5=doc.get("md5"),
        )
        price_sqm.capture_history(
            slug, dev.get("name"), doc["drive_file_id"],
            zone=dev.get("zone"), location=dev.get("location"),
            currency=data.get("currency"), pps=values, notes=notes,
            source_md5=doc.get("md5"),
            size_m2_min=data["size_m2_min"], size_m2_max=data["size_m2_max"],
            type_ranges_json=price_sqm.encode_type_ranges(data),
            units_json=price_sqm.encode_units(data),
        )
        done += 1
        log.info(
            f"[{slug}] size range: {data['size_m2_min']}-"
            f"{data['size_m2_max']} m2",
        )
        if not has_table_range:
            time.sleep(CALL_DELAY)
    return done


def main():
    parser = argparse.ArgumentParser(
        description="Backfill price/sqm extraction or unit surface ranges",
    )
    parser.add_argument("--dev", type=str, default=None, help="Backfill a single dev")
    parser.add_argument("--all", action="store_true", help="Backfill all devs with price lists")
    parser.add_argument("--force", action="store_true", help="Re-extract even if already done")
    parser.add_argument(
        "--sizes-only", action="store_true",
        help="Fill only missing min/max unit surface; skip full price extraction",
    )
    args = parser.parse_args()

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

    label = "unit surface ranges" if args.sizes_only else "price/sqm"
    log.info(f"Backfilling {label} for {len(targets)} devs")
    total = 0
    for dev in targets:
        try:
            n = (backfill_sizes_dev(dev, force=args.force)
                 if args.sizes_only else backfill_dev(dev, force=args.force))
            total += n
        except Exception as e:
            log.exception(f"[{dev['slug']}] backfill failed: {e}")
    log.info(f"Backfill done: {total} {label} stored")


if __name__ == "__main__":
    main()
