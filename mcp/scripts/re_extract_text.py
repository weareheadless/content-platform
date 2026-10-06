# -*- coding: utf-8 -*-
"""
Re-extract text for documents with sparse text layers (image-heavy PDFs).

After raising TEXT_MIN_CHARS, brochures with thin text layers (Issuu links,
titles) that previously skipped OCR now get OCR'd with the vision model
(qwen) to capture the real content (amenities, descriptions) from images.

This re-runs text extraction on documents whose stored text is below the
threshold, then re-runs the LLM structured extraction so amenities/descriptions
are filled from the OCR'd text.

Usage:
  python scripts/re_extract_text.py [--dev SLUG] [--all] [--force]
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, extractor, extract_info  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("re_extract")


def re_extract_dev(dev: dict, force: bool = False, re_extract_llm: bool = False) -> dict:
    """Re-extract text + structured info for a development's sparse docs."""
    slug = dev["slug"]
    docs = db.get_documents(slug)
    re_extracted = 0
    re_extracted_llm = 0

    for doc in docs:
        # Only PDFs with a local file.
        local_path = doc.get("local_path")
        if not local_path or not Path(local_path).exists():
            continue
        if not local_path.lower().endswith(".pdf"):
            continue

        # Check current text length.
        text_path = doc.get("text_path")
        current_chars = doc.get("text_chars") or 0
        needs_ocr = current_chars < config.TEXT_MIN_CHARS

        # In re-extract-LLM mode we skip text re-extraction entirely and just
        # re-run the LLM extraction with the current prompt/logic.
        if re_extract_llm:
            if doc.get("doc_type") in extract_info.EXTRACT_TYPES and text_path and Path(text_path).exists():
                doc_dict = {"doc_type": doc.get("doc_type"), "text_path": text_path, "local_path": doc.get("local_path")}
                result = extract_info.extract_document_info(dev.get("name") or slug, doc_dict)
                if result:
                    extract_info.store_extraction(
                        slug, doc["drive_file_id"], doc.get("doc_type"), result, config.LLM_TEXT_MODEL
                    )
                    re_extracted_llm += 1
                    log.info(f"[{slug}] re-extracted LLM for {doc['drive_name']}")
            continue

        if not needs_ocr and not force:
            continue

        # Re-extract text (will OCR if below threshold).
        text, engine = extractor.extract_text(Path(local_path), doc_type=doc.get("doc_type"))
        if text:
            tp = config.STORAGE_DIR / slug / config.TEXT_DIR_NAME / f"{doc['drive_file_id']}.txt"
            extractor.save_text(text, tp)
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
                "text_path": str(tp),
                "text_chars": len(text),
                "ocr_engine": engine,
                "extracted_at": doc.get("extracted_at"),
            })
            re_extracted += 1
            log.info(f"[{slug}] re-extracted text ({len(text)} chars, {engine}) for {doc['drive_name']}")

            # Re-run LLM extraction for primary docs.
            if doc.get("doc_type") in extract_info.EXTRACT_TYPES:
                doc_dict = {"doc_type": doc.get("doc_type"), "text_path": str(tp), "local_path": doc.get("local_path")}
                result = extract_info.extract_document_info(dev.get("name") or slug, doc_dict)
                if result:
                    extract_info.store_extraction(
                        slug, doc["drive_file_id"], doc.get("doc_type"), result, config.LLM_TEXT_MODEL
                    )
                    re_extracted_llm += 1
                    log.info(f"[{slug}] re-extracted LLM for {doc['drive_name']}")

    return {"slug": slug, "re_extracted": re_extracted, "re_extracted_llm": re_extracted_llm}


def main():
    parser = argparse.ArgumentParser(description="Re-extract text for sparse (image-heavy) documents")
    parser.add_argument("--dev", type=str, default=None, help="Re-extract a single development")
    parser.add_argument("--all", action="store_true", help="Re-extract all developments with docs")
    parser.add_argument("--force", action="store_true", help="Re-extract even if text is sufficient")
    parser.add_argument("--re-extract-llm", action="store_true",
                        help="Re-run LLM extraction on all primary docs (no text re-OCR)")
    parser.add_argument("--start", type=str, default=None,
                        help="With --all, resume the run starting from this development slug (inclusive)")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    if args.dev:
        dev = db.get_development(args.dev) or db.get_development_by_name(args.dev)
        targets = [dev] if dev else []
    else:
        targets = db.list_developments(limit=100000)
        targets = [d for d in targets if db.get_documents(d["slug"])]
        if args.start:
            start = db.get_development(args.start) or db.get_development_by_name(args.start)
            if not start:
                parser.error(f"Unknown development: {args.start}")
            started = False
            targets = [d for d in targets if (started := started or d["slug"] == start["slug"])]

    total_re = 0
    total_llm = 0
    for dev in targets:
        try:
            r = re_extract_dev(dev, args.force, args.re_extract_llm)
            total_re += r["re_extracted"]
            total_llm += r["re_extracted_llm"]
        except Exception as e:
            log.exception(f"[{dev['slug']}] re-extract failed: {e}")

    log.info(f"Done: {total_re} docs re-extracted, {total_llm} LLM extractions re-run")


if __name__ == "__main__":
    main()
