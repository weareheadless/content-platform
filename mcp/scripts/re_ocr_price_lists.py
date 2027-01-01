# -*- coding: utf-8 -*-
"""
Re-OCR only price_list PDFs with the new forced-OCR pipeline.

After the price/sqm changes (doc_type-aware extract_text, higher token
budget, dedicated prompt), price lists that were previously fitz-extracted
need re-OCR to get markdown tables. This script does ONLY that — no LLM
extraction, no brochure re-processing.

Usage:
  python scripts/re_ocr_price_lists.py [--dev SLUG] [--limit N] [--dry-run]
"""
import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, extractor  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("re_ocr_pl")

# Seconds to sleep between OCR calls (rate-limit politeness).
OCR_DELAY = float(config.__dict__.get("RE_OCR_DELAY", "0.5"))


def re_ocr_price_lists(dev_slug: str | None = None, limit: int = 0,
                       dry_run: bool = False) -> int:
    """Re-OCR price_list PDFs that were fitz-extracted.

    Args:
        dev_slug: If set, only process this dev.
        limit: Max docs to process (0 = all).
        dry_run: If True, just log what would be done.

    Returns:
        Number of docs re-OCR'd.
    """
    db.init_db()
    done = 0

    if dev_slug:
        devs = [db.get_development(dev_slug)] if db.get_development(dev_slug) else []
        if not devs:
            log.error(f"Development '{dev_slug}' not found")
            return 0
    else:
        devs = db.list_developments(limit=500)

    for dev in devs:
        if limit and done >= limit:
            break
        slug = dev["slug"]
        docs = db.get_documents(slug)

        for doc in docs:
            if limit and done >= limit:
                break
            if doc.get("doc_type") != "price_list":
                continue
            if doc.get("ocr_engine") == "zerox":
                continue  # Already OCR'd

            local_path = doc.get("local_path")
            if not local_path or not Path(local_path).exists():
                continue

            if dry_run:
                log.info(f"[{slug}] WOULD re-OCR: {doc.get('drive_name')} "
                         f"({doc.get('text_chars', 0)} chars, {doc.get('ocr_engine', '?')})")
                done += 1
                continue

            # Re-extract with forced OCR (doc_type='price_list').
            text, engine = extractor.extract_text(
                Path(local_path), doc_type="price_list", local_only=True,
            )
            if not text:
                log.warning(f"[{slug}] OCR returned no text for {doc.get('drive_name')}")
                continue

            # Save text.
            text_path = config.STORAGE_DIR / slug / config.TEXT_DIR_NAME / f"{doc['drive_file_id']}.txt"
            extractor.save_text(text, text_path)

            # Update DB.
            db.upsert_document({
                "dev_slug": slug,
                "drive_file_id": doc["drive_file_id"],
                "drive_name": doc.get("drive_name"),
                "drive_path": doc.get("drive_path"),
                "doc_type": doc.get("doc_type"),
                "mime_type": doc.get("mime_type"),
                "size_bytes": doc.get("size_bytes"),
                "md5": doc.get("md5"),
                "modified_time": doc.get("modified_time"),
                "local_path": doc.get("local_path"),
                "text_path": str(text_path),
                "text_chars": len(text),
                "ocr_engine": engine,
                "extracted_at": doc.get("extracted_at"),
            })

            done += 1
            log.info(f"[{slug}] re-OCR'd ({len(text)} chars, {engine}): {doc.get('drive_name')}")
            time.sleep(OCR_DELAY)

    return done


def main():
    parser = argparse.ArgumentParser(description="Re-OCR price_list PDFs")
    parser.add_argument("--dev", type=str, default=None, help="Single dev slug")
    parser.add_argument("--limit", type=int, default=0, help="Max docs to process")
    parser.add_argument("--dry-run", action="store_true", help="Just log what would be done")
    args = parser.parse_args()

    config.ensure_dirs()
    done = re_ocr_price_lists(
        dev_slug=args.dev, limit=args.limit, dry_run=args.dry_run,
    )
    log.info(f"Done: {done} price lists re-OCR'd" + (" (dry run)" if args.dry_run else ""))


if __name__ == "__main__":
    main()
