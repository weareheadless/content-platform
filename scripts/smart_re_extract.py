# -*- coding: utf-8 -*-
"""
Smart re-extraction — only re-runs extraction for missing data.

Instead of blindly re-running LLM extraction on all docs (which costs $),
this script checks what data is MISSING and only fills the gaps.

Usage:
  python scripts/smart_re_extract.py [--dev SLUG] [--all] [--dry-run]
  python scripts/smart_re_extract.py --all --dry-run
  python scripts/smart_re_extract.py --dev olaya
"""
import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, extract_info, extractor, image_caption, price_sqm  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("smart_rex")

DELAY = float(config.__dict__.get("SMART_REX_DELAY", "0.5"))


def _needs_price_range(slug: str, doc: dict) -> bool:
    """Check if a price_list doc is missing price_range."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    if ext and ext.get("data"):
        pr = ext["data"].get("price_range")
        if pr and pr != "null" and pr != "None" and pr.strip():
            return False
    return True


def _needs_price_sqm(slug: str, doc: dict) -> bool:
    """Check if a price_list doc is missing price/sqm values."""
    sqm = db.get_price_sqm(slug, doc["drive_file_id"])
    if sqm:
        for col in ["studio", "price_1_bed", "price_2_bed", "price_3_bed",
                     "price_4_bed", "penthouse", "villa"]:
            if sqm.get(col) is not None:
                return False
    return True


def _needs_amenities(slug: str, doc: dict) -> bool:
    """Check if a doc is missing amenities (brochure/price_list only)."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    if ext and ext.get("data"):
        am = ext["data"].get("amenities")
        if am and len(am) > 0:
            return False
    return True


def _needs_description(slug: str, doc: dict) -> bool:
    """Check if a doc is missing description."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    if ext and ext.get("data"):
        desc = ext["data"].get("description")
        if desc and len(desc) > 20:
            return False
    return True


def _needs_image_caption(doc: dict) -> bool:
    """Check if an image doc is missing its caption."""
    if not doc.get("mime_type", "").startswith("image/"):
        return False
    caption = doc.get("caption")
    return not caption or not caption.strip()


def smart_re_extract(dev_slug: str | None = None, full: bool = False,
                     caption: bool = False, dry_run: bool = False) -> dict:
    """Smart re-extraction — only fills missing data.

    Args:
        dev_slug: Single dev slug, or None for all.
        full: Also re-run deepseek LLM for amenities/description.
        caption: Also caption images missing metadata.
        dry_run: Just log what would be done.

    Returns a dict with counts of what was done.
    """
    db.init_db()
    stats = {"price_range": 0, "price_sqm": 0, "amenities": 0, "description": 0, "captions": 0}

    if dev_slug:
        devs = [db.get_development(dev_slug)] if db.get_development(dev_slug) else []
        if not devs:
            log.error(f"Development '{dev_slug}' not found")
            return stats
    else:
        devs = db.list_developments(limit=500)

    for dev in devs:
        slug = dev["slug"]
        docs = db.get_documents(slug)
        if not docs:
            continue

        for doc in docs:
            doc_type = doc.get("doc_type", "")
            text_path = doc.get("text_path")
            local_path = doc.get("local_path")

            # ── Price range (price_list only) ──
            if doc_type == "price_list" and _needs_price_range(slug, doc):
                if dry_run:
                    log.info(f"[{slug}] WOULD fill price_range: {doc.get('drive_name')}")
                    stats["price_range"] += 1
                else:
                    _do_price_range(slug, dev, doc, text_path, local_path)
                    if not _needs_price_range(slug, doc):
                        stats["price_range"] += 1

            # ── Price/sqm (price_list only) ──
            if doc_type == "price_list" and _needs_price_sqm(slug, doc):
                if dry_run:
                    log.info(f"[{slug}] WOULD fill price/sqm: {doc.get('drive_name')}")
                    stats["price_sqm"] += 1
                else:
                    _do_price_sqm(slug, dev, doc, text_path)
                    if not _needs_price_sqm(slug, doc):
                        stats["price_sqm"] += 1

            # ── Amenities (brochure/price_list) ──
            if doc_type in ("brochure", "price_list") and _needs_amenities(slug, doc):
                if dry_run:
                    log.info(f"[{slug}] WOULD fill amenities: {doc.get('drive_name')}")
                    stats["amenities"] += 1
                elif full:
                    _do_llm_extraction(slug, dev, doc, text_path)
                    if not _needs_amenities(slug, doc):
                        stats["amenities"] += 1

            # ── Description (brochure/price_list, short only) ──
            if doc_type in ("brochure", "price_list") and _needs_description(slug, doc):
                if dry_run:
                    stats["description"] += 1
                elif full:
                    _do_llm_extraction(slug, dev, doc, text_path)

            # ── Image captions (uses existing caption_development_images
            #    which handles the IMAGE_CAPTION_MAX cap, skips already-captioned,
            #    and only processes image files).
            if caption and not dry_run:
                n = image_caption.caption_development_images(slug)
                if n > 0:
                    stats["captions"] += n
                    log.info(f"[{slug}] captioned {n} images")
            elif caption and dry_run:
                # Dry-run: count how many need captions.
                for doc in docs:
                    if doc.get("mime_type", "").startswith("image/") and _needs_image_caption(doc):
                        stats["captions"] += 1
                        log.info(f"[{slug}] WOULD caption: {doc.get('drive_name')}")

            time.sleep(DELAY)

    return stats


def _do_price_range(slug: str, dev: dict, doc: dict,
                    text_path: str | None, local_path: str | None) -> None:
    """Run price_range extraction with fallback chain."""
    from mcp_server import extract_info

    # Build a minimal doc dict for extract_document_info.
    doc_dict = {
        "doc_type": doc.get("doc_type"),
        "text_path": text_path,
        "local_path": local_path,
    }
    result = extract_info.extract_document_info(
        dev.get("name") or slug, doc_dict,
    )
    if result:
        extract_info.store_extraction(
            slug, doc["drive_file_id"], doc.get("doc_type"),
            result, config.LLM_TEXT_MODEL,
        )
        pr = result.get("price_range", "null")
        log.info(f"[{slug}] price_range: {pr}")


def _do_price_sqm(slug: str, dev: dict, doc: dict, text_path: str | None) -> None:
    """Run price/sqm extraction with full fallback chain."""
    if not text_path or not Path(text_path).exists():
        return
    extra_docs = [
        (d.get("doc_type"), d.get("text_path"))
        for d in db.get_documents(slug)
        if d.get("doc_type") in price_sqm.EXTRA_SIZE_DOC_TYPES
        and d.get("text_path") and Path(d["text_path"]).exists()
    ]
    result = price_sqm._extract_price_sqm_with_fallback(
        dev.get("name") or slug, slug, text_path, extra_docs,
        pdf_path=doc.get("local_path"),
    )
    if result:
        price_sqm.store_price_sqm(
            slug, doc["drive_file_id"], result,
            source_md5=doc.get("md5"),
        )
        pps = {k: v for k, v in result.get("price_per_sqm", {}).items()
               if v and v > 0}
        log.info(f"[{slug}] price/sqm: {pps}")


def _do_llm_extraction(slug: str, dev: dict, doc: dict,
                       text_path: str | None) -> None:
    """Run full LLM extraction (deepseek) for amenities/description."""
    from mcp_server import extract_info

    if not text_path or not Path(text_path).exists():
        return
    doc_dict = {
        "doc_type": doc.get("doc_type"),
        "text_path": text_path,
        "local_path": doc.get("local_path"),
    }
    result = extract_info.extract_document_info(
        dev.get("name") or slug, doc_dict,
    )
    if result:
        extract_info.store_extraction(
            slug, doc["drive_file_id"], doc.get("doc_type"),
            result, config.LLM_TEXT_MODEL,
        )


def main():
    parser = argparse.ArgumentParser(description="Smart re-extraction")
    parser.add_argument("--dev", type=str, default=None, help="Single dev slug")
    parser.add_argument("--all", action="store_true", help="Process all devs")
    parser.add_argument("--dry-run", action="store_true", help="Just log what would be done")
    parser.add_argument("--full", action="store_true",
                        help="Also re-run deepseek LLM for amenities/description")
    parser.add_argument("--caption", action="store_true",
                        help="Also caption images missing metadata")
    args = parser.parse_args()

    if not args.dev and not args.all:
        parser.print_help()
        return

    config.ensure_dirs()
    stats = smart_re_extract(
        dev_slug=args.dev, full=args.full, caption=args.caption, dry_run=args.dry_run,
    )
    log.info(f"Done: {stats}")


if __name__ == "__main__":
    main()