# -*- coding: utf-8 -*-
"""
Incremental scanner — keeps the MCP catalog fresh.

Runs as a daemon (PM2). Each cycle:
  1. Re-seeds the catalog from BaseTotal + dev_data (picks up new devs).
  2. For every development with a Drive folder, lists files and processes
     only NEW or CHANGED ones (md5 comparison against the catalog).
  3. New/changed files flow through the same pipeline as the initial crawl:
     classify -> download -> compress -> extract text -> record.

This mirrors news_processor's incremental pattern but for the whole catalog
(no 31-day recency filter — everything is kept fresh).

Usage:
  python scripts/scan_mcp_updates.py [--once] [--cycle-seconds N]
"""
import argparse
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402
from mcp_server import drive, classifier, compressor, extractor, seeds  # noqa: E402
from mcp_server import image_compressor  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("scanner")

CYCLE_SLEEP_SECONDS = int(config.__dict__.get("SCAN_CYCLE_SECONDS", 3600))


def process_new_files(dev: dict) -> int:
    """Process new/changed files for one development. Returns count."""
    slug = dev["slug"]
    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return 0

    files = drive.list_folder_files(folder_id)
    files = classifier.classify_documents(files)
    files = [f for f in files if f.get("doc_type") != "skip"]

    new_count = 0
    for f in files:
        file_id = f["id"]
        existing = db.get_document_by_drive_id(slug, file_id)
        if existing and existing.get("md5") == f.get("md5Checksum"):
            continue  # unchanged

        mime = f.get("mimeType", "")
        if mime == "application/pdf" or mime in drive.EXPORTABLE_MIMES:
            subdir, ext = config.DOCS_DIR_NAME, ".pdf"
        elif mime in drive.IMAGE_MIMES:
            subdir, ext = config.IMAGES_DIR_NAME, Path(f.get("name", "img.jpg")).suffix.lower() or ".jpg"
        elif mime in drive.VIDEO_MIMES:
            subdir, ext = config.VIDEOS_DIR_NAME, Path(f.get("name", "video.mp4")).suffix.lower() or ".mp4"
        else:
            continue

        local_dir = config.STORAGE_DIR / slug / subdir / f.get("doc_type", "other")
        local_path = local_dir / f"{file_id}{ext}"
        result = drive.download_file(f, local_path)
        if result is None:
            log.warning(f"[{slug}] download failed for {file_id}")
            continue

        if result.suffix.lower() == ".pdf":
            compressor.compress_pdf(result, result)
        elif mime in drive.IMAGE_MIMES:
            webp_path = result.with_suffix(".webp")
            compressed = image_compressor.compress_image(result, webp_path)
            if compressed is not None:
                if compressed != result and result.exists():
                    result.unlink()
                result = compressed

        text_path = None
        text_chars = 0
        ocr_engine = None
        if result.suffix.lower() == ".pdf":
            text, engine = extractor.extract_text(result)
            if text:
                text_path = config.STORAGE_DIR / slug / config.TEXT_DIR_NAME / f"{file_id}.txt"
                extractor.save_text(text, text_path)
                text_chars = len(text)
                ocr_engine = engine

        db.upsert_document({
            "dev_slug": slug,
            "drive_file_id": file_id,
            "drive_name": f.get("name"),
            "drive_path": f.get("path"),
            "doc_type": f.get("doc_type", "other"),
            "mime_type": mime,
            "size_bytes": result.stat().st_size,
            "md5": f.get("md5Checksum"),
            "modified_time": f.get("modifiedTime"),
            "local_path": str(result),
            "text_path": str(text_path) if text_path else None,
            "text_chars": text_chars,
            "ocr_engine": ocr_engine,
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        new_count += 1
        time.sleep(config.DOWNLOAD_DELAY)

    return new_count


def run_cycle() -> dict:
    """One scan cycle. Returns summary."""
    # 1. Re-seed (picks up new developments from BaseTotal/dev_data).
    seed_summary = seeds.seed_catalog()

    # 2. Scan all devs with drive folders.
    devs = db.list_developments(limit=100000)
    devs = [d for d in devs if d.get("drive_folder_id")]

    total_new = 0
    scanned = 0
    for dev in devs:
        try:
            n = process_new_files(dev)
            total_new += n
            scanned += 1
            if n:
                log.info(f"[{dev['slug']}] {n} new/changed files processed")
        except Exception as e:
            log.exception(f"[{dev['slug']}] scan failed: {e}")

    log.info(f"Cycle done: scanned {scanned} devs, {total_new} new files, "
             f"{db.count_documents()} total documents")
    return {"scanned": scanned, "new_files": total_new, "seed": seed_summary}


def main():
    parser = argparse.ArgumentParser(description="Incremental MCP catalog scanner")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--cycle-seconds", type=int, default=CYCLE_SLEEP_SECONDS)
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    if args.once:
        run_cycle()
        return

    log.info(f"Scanner daemon started (cycle every {args.cycle_seconds}s)")
    while True:
        try:
            run_cycle()
        except Exception as e:
            log.exception(f"Cycle failed: {e}")
        time.sleep(args.cycle_seconds)


if __name__ == "__main__":
    main()