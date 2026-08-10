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
from mcp_server import structure_classifier  # noqa: E402
from mcp_server import extract_info  # noqa: E402
from mcp_server import image_caption  # noqa: E402
from mcp_server import price_sqm  # noqa: E402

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


def _names_match(name: str, slug: str) -> bool:
    """Heuristic: does a sub-development name refer to the parent dev?

    Compares the normalized name against the parent slug. A doc-type folder
    like 'BROCHURE BAIKAL' or 'PRECIOS Y DISPONIBILIDAD BAIKAL' contains the
    parent's name ('baikal') and should be treated as the parent's content
    folder, not a separate sub-development.
    """
    if not name or not slug:
        return False
    n = name.lower().replace("-", " ").replace("_", " ").strip()
    s = slug.lower().replace("-", " ").replace("_", " ").strip()
    # Match if the slug's words appear in the name (e.g. 'baikal' in
    # 'brochure baikal'), or the name is essentially the slug.
    slug_words = [w for w in s.split() if len(w) > 2]
    if not slug_words:
        return False
    return all(w in n for w in slug_words)


def _process_sub_development(parent_slug: str, sub: dict, all_files: list[dict]) -> None:
    """Process a detected sub-development.

    - If it matches a known development (has its own folder), skip it.
    - If it's new, create a development entry and crawl its files.
    - If it's flagged for review, hold it (don't crawl).
    """
    name = sub.get("name") or ""
    path = sub.get("path") or ""
    matches_known = sub.get("matches_known")
    is_complete = sub.get("is_complete", False)

    # Defensive guard: a sub-development whose name matches the parent dev is
    # almost certainly a doc-type organization folder (e.g. 'BROCHURE BAIKAL'
    # inside the 'Baikal' dev), NOT a separate property. Treating it as a
    # sub-development would strip the parent of its key documents. Skip it so
    # the parent keeps its own content folders.
    if name and parent_slug and _names_match(name, parent_slug):
        log.info(f"[{parent_slug}] Sub-folder '{name}' matches parent name — treating as parent's content folder, skipping")
        return

    if not is_complete:
        log.info(f"[{parent_slug}] Sub-folder '{name}' not a complete development — skipping")
        return

    # If it matches a known development, skip (its own folder is the source).
    if matches_known:
        log.info(f"[{parent_slug}] Sub-development '{name}' matches known '{matches_known}' — skipping (already has its own folder)")
        return

    # Check if a development with this name already exists.
    existing = db.get_development_by_name(name)
    if existing:
        log.info(f"[{parent_slug}] Sub-development '{name}' already exists as '{existing['slug']}' — skipping")
        return

    # Create a new development entry.
    slug = db.slugify(name)
    if db.get_development(slug):
        log.info(f"[{parent_slug}] Sub-development '{name}' slug '{slug}' already exists — skipping")
        return

    log.info(f"[{parent_slug}] Creating new development '{name}' (slug={slug}) from sub-folder '{path}'")
    db.upsert_development({
        "slug": slug,
        "name": name,
        "location": None,
        "property_type": None,
        "delivery": None,
        "zone": None,
        "marketer": None,
        "drive_url": None,
        "drive_folder_id": None,
        "summary": f"Sub-development of {parent_slug} (folder: {path})",
        "price_range": None,
        "unit_configs": None,
        "status": None,
        "last_verified": None,
        "source": "sub_development",
    })

    # Crawl the sub-development's files (those under its folder path).
    sub_files = [f for f in all_files if (f.get("path") or "").startswith(path)]
    _crawl_files(slug, sub_files)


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
        if existing and existing.get("md5") == f.get("md5Checksum"):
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

    # Run LLM structured extraction inline for sub-developments too.
    _run_extraction(slug, slug)
    return downloaded


def _run_extraction(slug: str, dev_name: str) -> int:
    """Run LLM structured extraction on a development's primary docs.

    Extracts price range, currency, unit types, amenities, region, and a
    fact-dense description from the brochure/price_list docs that were just
    crawled. This is the accuracy signal — it runs inline so we don't need a
    separate re-extract pass. Returns the number of extractions stored.
    """
    count = 0
    for doc in db.get_documents(slug):
        if doc.get("doc_type") not in extract_info.EXTRACT_TYPES:
            continue
        text_path = doc.get("text_path")
        if not text_path or not Path(text_path).exists():
            continue
        result = extract_info.extract_document_info(dev_name or slug, {
            "doc_type": doc.get("doc_type"),
            "text_path": text_path,
            "local_path": doc.get("local_path"),
        })
        if result:
            extract_info.store_extraction(
                slug, doc["drive_file_id"], doc.get("doc_type"),
                result, config.LLM_TEXT_MODEL,
            )
            count += 1
            log.info(f"[{slug}] extracted {doc.get('doc_type')} ({doc.get('drive_name')})")

        # Sampled price/sqm per unit type (price lists only) — a representative
        # market signal, NOT a full per-unit extraction. Uses the 3-tier
        # fallback (markdown table parser, cross-doc mapping, regex).
        if doc.get("doc_type") == "price_list":
            extra_docs = [
                (d.get("doc_type"), d.get("text_path"))
                for d in db.get_documents(slug)
                if d.get("doc_type") in price_sqm.EXTRA_SIZE_DOC_TYPES
                and d.get("text_path") and Path(d["text_path"]).exists()
            ]
            psqm = price_sqm._extract_price_sqm_with_fallback(
                dev_name or slug, slug, text_path, extra_docs,
                pdf_path=doc.get("local_path"),
            )
            if psqm:
                # Resolve currency from extract_info for consistency.
                currency, _ = price_sqm.resolve_currency(
                    slug, doc["drive_file_id"], psqm.get("currency"),
                    psqm.get("price_per_sqm") or {},
                )
                psqm["currency"] = currency
                price_sqm.store_price_sqm(slug, doc["drive_file_id"], psqm)
                log.info(f"[{slug}] price/sqm for {doc.get('drive_name')}: {psqm.get('price_per_sqm')}")
    return count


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

    # Transient Drive listing failures can return a suspiciously small subset
    # (e.g. Alux 33 returned only 2 registration forms on first pass, but a
    # re-list found 19 real docs). If we found very few files, re-list once to
    # confirm before treating the folder as (nearly) empty.
    if 0 < len(files) < config.MIN_FILES_RETRY_THRESHOLD:
        log.warning(f"[{slug}] Only {len(files)} files found — re-listing to rule out a transient failure")
        retry_files = drive.list_folder_files(folder_id)
        if len(retry_files) > len(files):
            log.info(f"[{slug}] Re-list found {len(retry_files)} files (was {len(files)}) — using re-listed set")
            files = retry_files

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
        # Only crawl the parent's root-level files.
        files = plan["root_files"]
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

    # Run LLM structured extraction inline (price, currency, amenities,
    # location, description) so accuracy is available immediately after the
    # crawl — no separate re-extract pass needed.
    extracted = _run_extraction(slug, dev.get("name") or slug)
    log.info(f"[{slug}] LLM extraction: {extracted} primary docs extracted")

    # Caption gallery images with the vision model (descriptive metadata).
    captioned = image_caption.caption_development_images(slug)
    if captioned:
        log.info(f"[{slug}] Captioned {captioned} gallery images")

    return {"slug": slug, "status": "done", "files": len(files), "downloaded": downloaded,
            "extracted": extracted, "captioned": captioned}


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
        targets = db.list_crawl_targets(limit=args.limit or 20)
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