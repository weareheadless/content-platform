# -*- coding: utf-8 -*-
"""
Crawl BaseTotal Drive folders — Stage 1 of the MCP catalog.

For each development with an accessible Drive folder:
  1. List all files recursively (PDFs + images).
  2. Classify each file (brochure / price_list / ... / other).
  3. Download to storage/{dev_slug}/docs|images/{file_id}.{ext}.
  4. Extract text (fitz, then Zerox OCR fallback) for PDFs.
  5. Compress PDFs (Ghostscript, keep-original guard).
  6. Record everything in the SQLite catalog.

Incremental: files already in the catalog with the same md5 are skipped.

Usage:
  python scripts/crawl_basetotal_pdfs.py [--limit N] [--slug NAME] [--reset]
"""
import argparse
import hashlib
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402
from mcp_server import drive, classifier, extractor, compressor, seeds  # noqa: E402
from mcp_server import image_compressor  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("crawl")


def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def dev_storage_dir(slug: str) -> Path:
    return config.STORAGE_DIR / slug


def process_development(dev: dict) -> dict:
    """Crawl a single development. Returns a summary dict."""
    slug = dev["slug"]
    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return {"slug": slug, "status": "no_drive", "files": 0, "downloaded": 0}

    db.set_crawl_state(slug, "scanning")
    log.info(f"[{slug}] Listing Drive folder {folder_id} ...")

    files = drive.list_folder_files(folder_id)
    log.info(f"[{slug}] Found {len(files)} relevant files")

    # Classify.
    files = classifier.classify_documents(files)
    files = [f for f in files if f.get("doc_type") != "skip"]

    # Select a bounded, prioritized subset to download (key docs first, then
    # a small gallery + a few "other" docs). Never download everything.
    files = classifier.select_files_for_download(
        files,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )
    log.info(f"[{slug}] Selected {len(files)} files to download (budget "
             f"{config.MAX_FILES_PER_DEV})")

    db.set_crawl_state(slug, "scanning", files_found=len(files))

    downloaded = 0
    for f in files:
        file_id = f["id"]
        doc_type = f["doc_type"]
        mime = f.get("mimeType", "")

        # Skip already-processed files (md5 match) — but still propagate
        # classification improvements.
        existing = db.get_document_by_drive_id(slug, file_id)
        if existing and existing.get("md5") == f.get("md5Checksum"):
            if existing.get("doc_type") != doc_type:
                db.upsert_document({
                    "dev_slug": slug,
                    "drive_file_id": file_id,
                    "drive_name": f.get("name"),
                    "drive_path": f.get("path"),
                    "doc_type": doc_type,
                    "mime_type": mime,
                    "size_bytes": existing.get("size_bytes"),
                    "md5": f.get("md5Checksum"),
                    "modified_time": f.get("modifiedTime"),
                    "local_path": existing.get("local_path"),
                    "text_path": existing.get("text_path"),
                    "text_chars": existing.get("text_chars"),
                    "ocr_engine": existing.get("ocr_engine"),
                    "extracted_at": existing.get("extracted_at"),
                })
            continue

        # Determine storage subdir + extension.
        if mime == "application/pdf" or mime in drive.EXPORTABLE_MIMES:
            subdir = config.DOCS_DIR_NAME
            ext = ".pdf"
        elif mime in drive.IMAGE_MIMES:
            subdir = config.IMAGES_DIR_NAME
            ext = Path(f.get("name", "img.jpg")).suffix.lower() or ".jpg"
        elif mime in drive.VIDEO_MIMES:
            subdir = config.VIDEOS_DIR_NAME
            ext = Path(f.get("name", "video.mp4")).suffix.lower() or ".mp4"
        else:
            continue

        local_dir = dev_storage_dir(slug) / subdir / doc_type
        local_path = local_dir / f"{file_id}{ext}"

        log.info(f"[{slug}] Downloading {f.get('name')} ({doc_type}) ...")
        result = drive.download_file(f, local_path)
        if result is None:
            log.warning(f"[{slug}] Download failed for {file_id}")
            continue

        # Compress PDFs.
        if result.suffix.lower() == ".pdf":
            compressed = compressor.compress_pdf(result, result)
            if compressed is not None:
                result = compressed

        # Compress images to webp.
        elif mime in drive.IMAGE_MIMES:
            webp_path = result.with_suffix(".webp")
            compressed = image_compressor.compress_image(result, webp_path)
            if compressed is not None:
                # Remove the original (we keep only the webp).
                if compressed != result and result.exists():
                    result.unlink()
                result = compressed

        # Extract text.
        text_path = None
        text_chars = 0
        ocr_engine = None
        if result.suffix.lower() == ".pdf":
            text, engine = extractor.extract_text(result)
            if text:
                text_path = dev_storage_dir(slug) / config.TEXT_DIR_NAME / f"{file_id}.txt"
                extractor.save_text(text, text_path)
                text_chars = len(text)
                ocr_engine = engine

        # Record in catalog.
        db.upsert_document({
            "dev_slug": slug,
            "drive_file_id": file_id,
            "drive_name": f.get("name"),
            "drive_path": f.get("path"),
            "doc_type": doc_type,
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
        downloaded += 1
        time.sleep(config.DOWNLOAD_DELAY)

    db.set_crawl_state(
        slug, "done",
        files_downloaded=downloaded,
        error=None,
        finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    log.info(f"[{slug}] Done: {downloaded} new files downloaded")
    return {"slug": slug, "status": "done", "files": len(files), "downloaded": downloaded}


def main():
    parser = argparse.ArgumentParser(description="Crawl BaseTotal Drive folders into the MCP catalog")
    parser.add_argument("--limit", type=int, default=config.CRAWL_LIMIT,
                        help="Max developments to crawl (0 = all)")
    parser.add_argument("--slug", type=str, default=None,
                        help="Crawl a single development by slug")
    parser.add_argument("--reset", action="store_true",
                        help="Reset crawl state before starting")
    parser.add_argument("--seed-only", action="store_true",
                        help="Only seed the catalog from BaseTotal + dev_data, no crawling")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    # Seed catalog from BaseTotal + dev_data.
    summary = seeds.seed_catalog()
    log.info(f"Seeded catalog: {summary}")

    if args.seed_only:
        seeds.build_seed_index()
        log.info("Seed index written. Exiting (--seed-only).")
        return

    if args.reset:
        for row in db.list_crawl_state():
            db.set_crawl_state(row["dev_slug"], "pending")

    # Determine crawl targets.
    if args.slug:
        dev = db.get_development(args.slug)
        targets = [dev] if dev else []
        if not targets:
            log.error(f"Development '{args.slug}' not found in catalog")
            sys.exit(1)
    else:
        targets = db.list_developments(limit=args.limit or 100000)
        # Only crawl devs with a drive folder.
        targets = [d for d in targets if d.get("drive_folder_id")]

    log.info(f"Crawling {len(targets)} developments (limit={args.limit})")

    results = []
    for dev in targets:
        try:
            results.append(process_development(dev))
        except Exception as e:
            log.exception(f"[{dev['slug']}] Crawl failed: {e}")
            db.set_crawl_state(dev["slug"], "failed", error=str(e)[:500])
            results.append({"slug": dev["slug"], "status": "failed", "error": str(e)[:200]})

    ok = sum(1 for r in results if r.get("status") == "done")
    failed = sum(1 for r in results if r.get("status") == "failed")
    no_drive = sum(1 for r in results if r.get("status") == "no_drive")
    log.info(f"Crawl finished: {ok} done, {failed} failed, {no_drive} no drive folder")
    log.info(f"Total documents in catalog: {db.count_documents()}")


if __name__ == "__main__":
    main()