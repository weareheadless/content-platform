# -*- coding: utf-8 -*-
"""
Crawl BaseTotal Drive folders — INGEST-ONLY stage of the MCP catalog.

For each development with an accessible Drive folder:
  1. List all files recursively (PDFs + images).
  2. Design the structure (LLM sub-development detection) + classify each
     file (brochure / price_list / ... / other).
  3. Download to storage/{dev_slug}/docs|images/{file_id}.{ext}.
  4. Extract text (fitz, then Zerox OCR fallback) for PDFs.
  5. Compress PDFs (Ghostscript, keep-original guard).
  6. Record everything in the SQLite catalog.

The crawl does NOT run LLM extraction (price/amenities/description/captions).
That is the job of the scanner (re-extract on new/changed files) and
smart_re_extract (gap-only sweep). Keeping extraction out of the crawl
prevents it from blindly overwriting good values on every run.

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

from mcp_server import change_events, config, db  # noqa: E402
from mcp_server import drive, classifier, extractor, compressor, seeds  # noqa: E402
from mcp_server import image_compressor  # noqa: E402
from mcp_server import structure_classifier, job_service  # noqa: E402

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


def _process_sub_development(parent_slug: str, sub: dict, all_files: list[dict]) -> None:
    """Process a detected sub-development.

    Uses the shared structure-classifier logic to decide whether the
    sub-development should become its own development (skips parent content
    folders, incomplete folders, known devs, and existing devs), then creates
    it and queues its initial ingest. The worker owns ingestion so structure
    discovery cannot become an untracked crawl.
    """
    path = sub.get("path") or ""
    slug = structure_classifier.create_sub_development(parent_slug, sub)
    if slug is None:
        return
    try:
        job_service.enqueue(
            "initial_ingest", slug, requested_by="crawl",
            progress={"parent_slug": parent_slug, "folder_path": path},
        )
    except Exception:
        log.exception(f"[{parent_slug}] could not queue initial ingest for {slug}")


def _crawl_files(slug: str, files: list[dict]) -> int:
    """Download + process a set of files for a development. Returns count."""
    files = classifier.classify_documents(files)
    files = [f for f in files if f.get("doc_type") != "skip"]
    files = classifier.select_files_for_download(
        files,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )

    downloaded = 0
    for f in files:
        file_id = f["id"]
        doc_type = f["doc_type"]
        mime = f.get("mimeType", "")

        existing = db.get_document_by_drive_id(slug, file_id)
        if existing and existing.get("doc_type_override"):
            doc_type = existing["doc_type_override"]
        if (existing and existing.get("md5") == f.get("md5Checksum")
                and existing.get("doc_type") == doc_type):
            continue

        if mime == "application/pdf" or mime in drive.EXPORTABLE_MIMES:
            subdir, ext = config.DOCS_DIR_NAME, ".pdf"
        elif mime in drive.IMAGE_MIMES:
            subdir, ext = config.IMAGES_DIR_NAME, Path(f.get("name", "img.jpg")).suffix.lower() or ".jpg"
        elif mime in drive.VIDEO_MIMES:
            subdir, ext = config.VIDEOS_DIR_NAME, Path(f.get("name", "video.mp4")).suffix.lower() or ".mp4"
        else:
            continue

        local_dir = dev_storage_dir(slug) / subdir / doc_type
        local_path = local_dir / f"{file_id}{ext}"
        result = drive.download_file(f, local_path)
        if result is None:
            log.warning(f"[{slug}] Download failed for {file_id}")
            continue

        if result.suffix.lower() == ".pdf":
            compressed = compressor.compress_pdf(result, result)
            if compressed is not None:
                result = compressed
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
            text, engine = extractor.extract_text(result, doc_type=doc_type)
            if text:
                text_path = dev_storage_dir(slug) / config.TEXT_DIR_NAME / f"{file_id}.txt"
                extractor.save_text(text, text_path)
                text_chars = len(text)
                ocr_engine = engine

        fresh_tag = classifier.detect_image_tag(f) if mime in drive.IMAGE_MIMES else None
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
            "fresh_tag": fresh_tag,
            "is_real_estate": 1,
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        persisted = db.get_document_by_drive_id(slug, file_id)
        if persisted:
            change_events.record_ingested_file(
                slug, f, persisted, previous=existing,
            )
        downloaded += 1
        time.sleep(config.DOWNLOAD_DELAY)

    return downloaded


def process_development(
    dev: dict, snapshot: drive.DriveSnapshot | None = None, *,
    max_files: int | None = None, max_images: int | None = None,
    deduplicate_images: bool = False,
) -> dict:
    """Crawl a single development. Returns a summary dict."""
    slug = dev["slug"]
    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return {"slug": slug, "status": "no_drive", "files": 0, "downloaded": 0}

    db.set_crawl_state(slug, "scanning")
    log.info(f"[{slug}] Listing Drive folder {folder_id} ...")
    snapshot = snapshot or drive.list_folder_snapshot(folder_id)
    if snapshot.status != "complete":
        error = snapshot.error or f"Drive snapshot status: {snapshot.status}"
        db.set_crawl_state(slug, "failed", error=error[:500])
        log.warning(f"[{slug}] Crawl stopped before ingest: {error}")
        return {"slug": slug, "status": snapshot.status, "files": 0,
                "downloaded": 0, "error": error[:200]}

    files = snapshot.files
    log.info(f"[{slug}] Found {len(files)} relevant files")

    # Detect sub-developments (properties, not developers). If the folder
    # contains complete sub-developments, we process them separately and only
    # crawl the parent's root-level files here.
    plan = structure_classifier.resolve_sub_developments(files, slug)
    if plan["sub_developments"]:
        log.info(f"[{slug}] Detected {len(plan['sub_developments'])} sub-developments: "
                 f"{[s.get('name') for s in plan['sub_developments']]}")
        # Process each sub-development (skip if it already exists).
        for sub in plan["sub_developments"]:
            _process_sub_development(slug, sub, files)
        # Complete/new child developments are routed separately. Incomplete or
        # parent-content folders remain in parent_files and must still be
        # ingested instead of disappearing with a non-empty subfolder plan.
        files = plan.get("parent_files") or plan["root_files"]
        if not files:
            log.info(f"[{slug}] No root-level files for parent; only sub-developments processed")
            db.set_crawl_state(slug, "done", files_found=0, files_downloaded=0)
            return {"slug": slug, "status": "done", "files": 0, "downloaded": 0,
                    "sub_developments": len(plan["sub_developments"])}

    # Classify.
    files = classifier.classify_documents(files)
    files = [f for f in files if f.get("doc_type") != "skip"]

    # LLM main-document override: the structure classifier browses the folder
    # and can identify the key documents (brochure/presentation, price list)
    # even when their filenames don't match regex keywords (e.g. a presentation
    # named 'Preventa Escritorio' in a 'Presentaciones' folder). Override the
    # regex classification for those files so they're downloaded and extracted
    # as the key docs.
    for md in plan.get("main_documents") or []:
        target_name = (md.get("file") or "").strip()
        target_path = (md.get("path") or "").strip().strip("/")
        doc_type = (md.get("doc_type") or "").strip()
        if not target_name or doc_type not in config.DOC_TYPES:
            continue
        for f in files:
            if (f.get("name") or "").strip() != target_name:
                continue
            # Match path if provided ('' = root-level file).
            f_path = (f.get("path") or "").strip("/")
            if target_path and target_path not in f_path:
                continue
            if f.get("doc_type") != doc_type:
                log.info(f"[{slug}] LLM override: '{target_name}' ({f_path}) {f.get('doc_type')} -> {doc_type}")
                f["doc_type"] = doc_type
            break

    # Select a bounded, prioritized subset to download (key docs first, then
    # a small gallery + a few "other" docs). Never download everything.
    selection_args = {
        "max_files": max_files or config.MAX_FILES_PER_DEV,
        "max_images": max_images or config.MAX_IMAGES_PER_DEV,
        "max_other": config.MAX_OTHER_DOCS_PER_DEV,
        "max_per_type": config.MAX_DOCS_PER_TYPE,
    }
    if deduplicate_images:
        selection_args["deduplicate_images"] = True
    files = classifier.select_files_for_download(files, **selection_args)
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
            # Preserve a content-aware financing classification when the
            # filename/path fallback still calls the unchanged file a price_list.
            if existing.get("doc_type_override"):
                doc_type = existing["doc_type_override"]
            elif (existing.get("doc_type") == "financing_plan"
                    and doc_type == "price_list"):
                doc_type = existing["doc_type"]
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

        if existing and existing.get("doc_type_override"):
            doc_type = existing["doc_type_override"]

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
            text, engine = extractor.extract_text(result, doc_type=doc_type)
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

    # The crawl is INGEST-ONLY: it syncs the catalog, designs the structure,
    # classifies, downloads, and records files. It does NOT run LLM extraction
    # (price/amenities/description/captions) — that is the job of the scanner
    # (re-extract on new/changed files) and smart_re_extract (gap-only sweep).
    # Keeping extraction out of the crawl prevents it from blindly overwriting
    # good values on every run.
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
        # Batch selection: only genuinely new devs (with a Drive folder, no
        # documents, and not yet attempted). This stops empty folders from
        # reappearing in every batch.
        # NOTE: limit=0 means "all" (no cap). `0 or 20` would wrongly turn 0
        # into 20, so pass the raw limit and let list_crawl_targets treat 0
        # as unlimited.
        targets = db.list_crawl_targets(limit=args.limit)
        if not targets:
            log.info("No new developments to crawl (all with folders already attempted or have docs)")
            return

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
