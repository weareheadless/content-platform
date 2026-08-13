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
from mcp_server import extract_info, normalize, sync, webflow  # noqa: E402
from mcp_server import structure_classifier  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("scanner")

CYCLE_SLEEP_SECONDS = int(config.__dict__.get("SCAN_CYCLE_SECONDS", 3600))

# detect_fresh_tag is now classifier.detect_image_tag() — shared logic
# to avoid duplication between the scanner and the classifier.


def should_process(existing_md5: str | None, new_md5: str | None) -> bool:
    """Decide whether a file needs reprocessing.

    A file is processed when it is new (no existing md5) or its content
    changed (md5 differs). Unchanged files are skipped.
    """
    if existing_md5 is None:
        return True
    return existing_md5 != new_md5


def detect_fresh_tag(filename: str | None) -> str | None:
    """Tag a fresh image filename as 'construction' or 'showroom'.

    Delegates to classifier.detect_image_tag() — the authoritative source.
    This wrapper exists so the scanner doesn't need to build a full file dict.
    """
    if not filename:
        return None
    return classifier.detect_image_tag({"name": filename, "path": ""})


def recompute_delivery_statuses() -> int:
    """Recompute delivery_date / delivery_status for every development.

    For each development with a raw `delivery` value, parse it via
    normalize.parse_delivery and store the derived fields back on the row.
    Returns the number of developments updated.
    """
    updated = 0
    for dev in db.list_developments(limit=100000):
        raw = dev.get("delivery")
        if not raw:
            continue
        delivery_date, delivery_status = normalize.parse_delivery(raw)
        db.update_development_delivery(dev["slug"], delivery_date, delivery_status)
        updated += 1
    return updated


def _process_sub_development(parent_slug: str, sub: dict, all_files: list[dict]) -> None:
    """Process a detected sub-development (a separate property inside a
    developer/aggregate folder).

    Uses the shared structure-classifier logic to decide whether the
    sub-development should become its own development (skips parent content
    folders, incomplete folders, known devs, and existing devs), then creates
    it and crawls its files. Same single source of truth as the crawl.
    """
    name = sub.get("name") or ""
    path = sub.get("path") or ""
    slug = structure_classifier.create_sub_development(parent_slug, sub)
    if slug is None:
        return
    # Crawl the sub-development's files (those under its folder path).
    sub_files = [f for f in all_files if (f.get("path") or "").startswith(path)]
    _crawl_sub_files(slug, sub_files)


def _crawl_sub_files(slug: str, files: list[dict]) -> int:
    """Download + record files for a newly-created sub-development.

    Mirrors the parent's ingest loop (classify -> select -> download ->
    compress -> extract text -> record) but for the sub-development's own
    file set. Returns the number of files recorded.
    """
    files = classifier.classify_documents(files)
    files = [f for f in files if f.get("doc_type") != "skip"]
    files = classifier.select_files_for_download(
        files,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )
    count = 0
    for f in files:
        file_id = f["id"]
        if db.get_document_by_drive_id(slug, file_id):
            continue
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
        try:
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
                text, engine = extractor.extract_text(result, doc_type=f.get("doc_type", "other"))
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
                "fresh_tag": None,
                "caption": None,
                "caption_category": None,
                "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            count += 1
        except Exception as e:
            log.warning(f"[{slug}] failed to ingest {f.get('name')}: {e}")
    return count


def process_new_files(dev: dict) -> int:
    """Process new/changed files for one development. Returns count."""
    slug = dev["slug"]
    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return 0

    files = drive.list_folder_files(folder_id)

    # ── Sub-development detection ─────────────────────────────────────────
    # A developer/aggregate folder can contain MULTIPLE complete developments
    # (e.g. agualuna's folder holds Selva Alegría, Nativo, Hideaways, Bahia).
    # Detect them and process each as its OWN development, so the parent only
    # keeps its root-level files. Without this, all projects get lumped under
    # the parent slug and its page shows the wrong brochures/price lists.
    plan = structure_classifier.resolve_sub_developments(files, slug)
    if plan.get("sub_developments"):
        log.info(f"[{slug}] Detected {len(plan['sub_developments'])} sub-developments: "
                 f"{[s.get('name') for s in plan['sub_developments']]}")
        for sub in plan["sub_developments"]:
            _process_sub_development(slug, sub, files)
        files = plan.get("root_files") or []
        if not files:
            log.info(f"[{slug}] No root-level files for parent; only sub-developments processed")
            return 0

    files = classifier.classify_documents(files)
    files = [f for f in files if f.get("doc_type") != "skip"]

    # Select a bounded, prioritized subset (key docs first, then gallery +
    # a few "other" docs). Never download everything.
    files = classifier.select_files_for_download(
        files,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )

    # ── Vision classification budget per folder ──────────────────────────
    # Track how many images we've classified per folder path. We cap at 5
    # per folder to save API costs — same-folder images are typically about
    # the same subject, so classifying a sample is enough. Past the cap,
    # we fall back to keyword-based tagging.
    from collections import defaultdict
    folder_vision_count: dict[str, int] = defaultdict(int)

    new_count = 0
    for f in files:
        file_id = f["id"]
        existing = db.get_document_by_drive_id(slug, file_id)
        if not should_process(existing.get("md5") if existing else None, f.get("md5Checksum")):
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
            text, engine = extractor.extract_text(result, doc_type=f.get("doc_type", "other"))
            if text:
                text_path = config.STORAGE_DIR / slug / config.TEXT_DIR_NAME / f"{file_id}.txt"
                extractor.save_text(text, text_path)
                text_chars = len(text)
                ocr_engine = engine

        # ── Image classification (vision model, not just keywords) ──────
        # For new images, we use the vision model to determine what they
        # actually show (construction, showroom, interior, etc.). This is
        # more reliable than keyword matching on filenames.
        #
        # To save costs, we only classify up to 5 images per folder. Within
        # the same folder, images are typically about the same subject, so
        # the result is propagated to all images in that folder.
        fresh_tag = None
        caption = None
        caption_category = None
        is_real_estate = 1
        if mime in drive.IMAGE_MIMES:
            # Determine the folder path for budget tracking.
            full_path = f.get("path", "")
            folder_key = str(Path(full_path).parent) if full_path else "/"

            # Try vision classification if we have budget left for this folder.
            if folder_vision_count[folder_key] < 5 and config.VISION_API_KEY:
                folder_vision_count[folder_key] += 1
                from mcp_server import image_caption
                vision_result = image_caption.classify_image(result)
                if vision_result:
                    # Vision result tells us the real category.
                    if vision_result["is_construction"]:
                        fresh_tag = "construction"
                    elif vision_result["is_showroom"]:
                        fresh_tag = "showroom"
                    caption = vision_result.get("caption")
                    caption_category = vision_result.get("category")
                    is_real_estate = vision_result.get("is_real_estate", True)
                    log.info(
                        f"[{slug}] vision classified {f.get('name')}: "
                        f"{vision_result['category']} "
                        f"(construction={vision_result['is_construction']}, "
                        f"real_estate={is_real_estate})"
                    )
                else:
                    log.warning(
                        f"[{slug}] vision classify failed for {f.get('name')}; "
                        "falling back to keyword tag"
                    )
                    fresh_tag = detect_fresh_tag(f.get("name"))
            else:
                # Fall back to keyword-based tagging (no vision cost).
                if folder_vision_count[folder_key] >= 5:
                    log.debug(
                        f"[{slug}] folder '{folder_key}' hit 5-image cap; "
                        f"using keyword tag for {f.get('name')}"
                    )
                fresh_tag = detect_fresh_tag(f.get("name"))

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
            "fresh_tag": fresh_tag,
            "caption": caption,
            "caption_category": caption_category,
            "is_real_estate": is_real_estate if mime in drive.IMAGE_MIMES else 1,
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        new_count += 1

        # Phase 2: re-run structured extraction when a primary doc
        # (price_list / brochure) is new or changed, so price ranges update
        # automatically (e.g. cheap units sell out). Any delivery stated in
        # the doc is also written back to the developments row via the shared
        # sync core (fills devs whose seed delivery was empty). Runs even for
        # image-only PDFs — extract_document_info falls back to the vision
        # model when there's no usable text.
        doc_type = f.get("doc_type", "other")
        if doc_type in extract_info.EXTRACT_TYPES:
            doc = {
                "doc_type": doc_type,
                "text_path": str(text_path) if text_path else None,
                "local_path": str(result),
            }
            llm_result = extract_info.extract_document_info(dev.get("name") or slug, doc)
            if llm_result:
                extract_info.store_extraction(
                    slug, file_id, doc_type, llm_result, config.LLM_TEXT_MODEL
                )
                sync._apply_delivery(dev, llm_result)
                log.info(f"[{slug}] re-extracted {doc_type} ({file_id})")

        # Phase 3: price/sqm — re-extract on a changed price_list using the
        # shared sync core (same marker/currency/history logic as the smart
        # scan, so the event path can't drift from the gap path). Image-only
        # price lists fall back to the vision model via the PDF path.
        if doc_type == "price_list":
            sync._do_price_data(
                dev,
                {
                    "drive_file_id": file_id,
                    "doc_type": "price_list",
                    "text_path": str(text_path) if text_path else None,
                    "local_path": str(result),
                    "md5": f.get("md5Checksum"),
                },
                force_sqm=True,
            )

        time.sleep(config.DOWNLOAD_DELAY)

    return new_count


def remove_stale_documents(dev: dict) -> int:
    """Remove catalog documents whose Drive file no longer exists.

    When a developer deletes a file from Drive (e.g. removes an old price
    list), the catalog should drop it too — otherwise stale price lists linger
    and could be picked as the "primary" price. Returns the number removed.
    """
    slug = dev["slug"]
    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return 0

    # Current files in Drive (by id).
    try:
        files = drive.list_folder_files(folder_id)
    except Exception as e:
        log.warning(f"[{slug}] stale-scan listing failed: {e}")
        return 0
    drive_ids = {f["id"] for f in files}

    # Catalog documents for this dev.
    removed = 0
    for doc in db.get_documents(slug):
        fid = doc.get("drive_file_id")
        if fid and fid not in drive_ids:
            db.remove_document(slug, fid)
            removed += 1
            log.info(f"[{slug}] removed stale document {doc.get('drive_name')} ({fid})")
    return removed


def run_cycle() -> dict:
    """One scan cycle. Returns summary."""
    # 1. Re-seed (picks up new developments from BaseTotal/dev_data).
    seed_summary = seeds.seed_catalog()

    # 2. Scan all devs with drive folders.
    devs = db.list_developments(limit=100000)
    devs = [d for d in devs if d.get("drive_folder_id")]

    total_new = 0
    total_removed = 0
    scanned = 0
    webflow_created = 0
    webflow_updated = 0
    for dev in devs:
        try:
            n = process_new_files(dev)
            total_new += n
            # Remove docs whose Drive file no longer exists (stale price lists).
            r = remove_stale_documents(dev)
            total_removed += r
            scanned += 1
            if n or r:
                log.info(f"[{dev['slug']}] {n} new/changed, {r} stale removed")
            # A Drive change now triggers a FULL sync through the unified core:
            # fills delivery (extracted from docs), captions, and any other gaps
            # the event-driven ingest pass left open (same logic as the smart
            # scan, so the two paths can't drift).
            if n:
                try:
                    synced = sync.sync_development(dev)
                    if any(synced.values()):
                        log.info(f"[{dev['slug']}] sync: {synced}")
                except Exception as e:
                    log.exception(f"[{dev['slug']}] sync failed: {e}")
            # Webflow CMS item — reconcile every dev as the loop reaches it.
            # The scanner is naturally rate-limited per dev (Drive listing,
            # OCR, extraction API calls), so each dev's Webflow item is
            # created/updated inline with the same cadence — no artificial cap
            # or batch needed. upsert_development_item creates a new item
            # (with the city-suffixed slug) when mcp-slug is absent, or
            # updates the existing one.
            #
            # Only push devs that actually have documents (were crawled). A
            # dev with no documents has no data to show — creating an empty
            # Webflow item pollutes the CMS with blank listings (and, if
            # localization isn't enabled, non-localized items that can't be
            # fixed later).
            if webflow.configured() and db.get_documents(dev["slug"]):
                try:
                    wf = webflow.upsert_development_item(dev)
                    if wf == "created":
                        webflow_created += 1
                        log.info(f"[{dev['slug']}] webflow: created")
                    elif wf == "updated":
                        webflow_updated += 1
                        log.info(f"[{dev['slug']}] webflow: updated")
                    elif wf == "skipped":
                        log.info(f"[{dev['slug']}] webflow: skipped")
                except Exception as e:
                    log.exception(f"[{dev['slug']}] webflow sync failed: {e}")
        except Exception as e:
            log.exception(f"[{dev['slug']}] scan failed: {e}")

    # 3. Recompute delivery status against "today" each cycle.
    delivery_updated = recompute_delivery_statuses()

    log.info(f"Cycle done: scanned {scanned} devs, {total_new} new files, "
             f"{total_removed} stale removed, {webflow_created} webflow created, "
             f"{webflow_updated} webflow updated, "
             f"{delivery_updated} delivery statuses recomputed, "
             f"{db.count_documents()} total documents")
    return {"scanned": scanned, "new_files": total_new, "stale_removed": total_removed,
            "webflow_created": webflow_created, "webflow_updated": webflow_updated,
            "delivery_updated": delivery_updated, "seed": seed_summary}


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
        # Bound the WAL and release this daemon's persistent connection so
        # writes from OTHER processes (backfill scripts, one-off crawls) can
        # checkpoint cleanly instead of accumulating in the WAL. Committed
        # transactions are durable in WAL mode, so closing between cycles is
        # safe.
        try:
            if db.get_conn():
                db.wal_checkpoint("TRUNCATE")
        except Exception as e:
            log.debug(f"WAL checkpoint skipped: {e}")
        db.close_conn()
        time.sleep(args.cycle_seconds)


if __name__ == "__main__":
    main()