# -*- coding: utf-8 -*-
"""
Incremental ingestion helpers for the tracked MCP scanner.

``scanner_service.run_cycle`` loads this module and drives the per-development
work: list a Drive folder, process only NEW or CHANGED files, and reconcile
documents whose Drive file disappeared. The cycle itself (seeding, target
selection, delivery recomputation, job queueing) lives in
``mcp_server.scanner_service``.
"""
import hashlib
import json
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, change_events  # noqa: E402
from mcp_server import drive, classifier, compressor, extractor  # noqa: E402
from mcp_server import image_compressor  # noqa: E402
from mcp_server import extract_info, normalize, sync  # noqa: E402
from mcp_server import structure_classifier  # noqa: E402
from mcp_server import change_detection  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("scanner")

# detect_fresh_tag is now classifier.detect_image_tag() — shared logic
# to avoid duplication between the scanner and the classifier.


def should_process(existing_md5: str | None, new_md5: str | None,
                   existing_modified_time: str | None = None,
                   new_modified_time: str | None = None) -> bool:
    """Decide whether a file needs reprocessing.

    Compatibility wrapper for older callers/tests. The scanner itself passes
    complete Drive/catalog rows to ``change_detection.file_needs_processing``
    so an existing null-MD5 row can fall back to modified time.
    """
    if existing_md5 is None and existing_modified_time is None:
        return True
    # Preserve the historical two-argument helper contract. The production
    # path uses complete rows below, so it still gets the modified-time
    # fallback instead of this ambiguous legacy case.
    if (existing_md5 is not None and new_md5 is None
            and existing_modified_time is None and new_modified_time is None):
        return True
    return change_detection.file_needs_processing(
        {"md5": existing_md5, "modified_time": existing_modified_time},
        {"md5Checksum": new_md5, "modifiedTime": new_modified_time},
    )


def _structure_plan(slug: str, files: list[dict]) -> dict:
    """Resolve folder structure once per unchanged Drive tree.

    Structure classification is an LLM call. It used to run for every
    development on every hourly scan, even when no file or folder changed.
    Cache the compact plan alongside the fingerprint so unchanged aggregate
    folders do not spend tokens repeatedly.
    """
    fingerprint = change_detection.structure_fingerprint(files)
    state = db.get_drive_scan_state(slug) or {}
    if state.get("last_structure_hash") == fingerprint:
        raw_plan = state.get("last_structure_plan")
        try:
            cached = json.loads(raw_plan) if raw_plan else None
        except (TypeError, ValueError):
            cached = None
        if isinstance(cached, dict) and isinstance(cached.get("sub_developments"), list):
            log.debug("[%s] folder structure unchanged; skipped LLM classification", slug)
            return {
                "sub_developments": cached["sub_developments"],
                "root_files": [
                    f for f in files
                    if "/" not in (f.get("path") or "").strip("/")
                ],
                "parent_files": structure_classifier.parent_content_files(
                    files, slug, cached["sub_developments"],
                ),
                "flagged": [],
                "main_documents": [],
                "fallback": cached.get("fallback", False),
            }

    log.info("[%s] resolving changed/new folder structure", slug)
    plan = structure_classifier.resolve_sub_developments(files, slug)
    db.update_drive_structure_state(
        slug,
        fingerprint,
        {"sub_developments": plan.get("sub_developments") or [],
         "fallback": bool(plan.get("fallback"))},
    )
    plan["parent_files"] = structure_classifier.parent_content_files(
        files, slug, plan.get("sub_developments") or [],
    )
    return plan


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
        if (dev.get("lifecycle_state") or "active") != "active":
            continue
        raw = dev.get("delivery")
        if not raw:
            continue
        delivery_date, delivery_status = normalize.parse_delivery(raw)
        db.update_development_delivery(dev["slug"], delivery_date, delivery_status)
        updated += 1
    return updated


def _process_sub_development(parent_slug: str, sub: dict, all_files: list[dict]) -> bool:
    """Process a detected sub-development (a separate property inside a
    developer/aggregate folder).

    Uses the shared structure-classifier logic to decide whether the
    sub-development should become its own development (skips parent content
    folders, incomplete folders, known devs, and existing devs), then creates
    it and crawls its files. Same single source of truth as the crawl.
    """
    name = sub.get("name") or ""
    path = sub.get("path") or ""
    should_create, reason = structure_classifier.should_create_sub_development(
        parent_slug, sub,
    )
    if not should_create:
        # A named but incomplete folder is often just the parent's document
        # organizer (e.g. "SHANGRI-LA PROYECTO COMPLETO"). Its files must flow
        # through the parent scanner instead of disappearing when root_files
        # is empty. A known/existing child is handled by its own mapped scan.
        if (reason.startswith("matches known") or reason.startswith("already exists")
                or reason.startswith("slug '")):
            log.info(f"[{parent_slug}] sub-folder '{name}' already belongs to a known development; not re-ingesting under parent")
            return True
        log.info(f"[{parent_slug}] treating non-development sub-folder '{name}' as parent content: {reason}")
        return False

    slug = structure_classifier.create_sub_development(parent_slug, sub)
    if slug is None:
        existing = db.get_development_by_name(name)
        return bool(existing)
    # Candidate creation is deliberately separated from ingestion. The worker
    # owns initial-ingest jobs so a scanner pass cannot publish or make a new
    # development public as a side effect of structure discovery.
    try:
        db.enqueue_job("initial_ingest", slug, requested_by="scanner",
                       progress={"parent_slug": parent_slug, "folder_path": path})
    except Exception:
        log.exception(f"[{parent_slug}] could not queue initial ingest for {slug}")
    return True


def _repair_flat_pdf(doc: dict, meta: dict) -> None:
    """Restore lost page boundaries without replacing media or invoking a reader."""
    import fitz

    md5 = doc.get("md5")
    if (not md5 or md5 != meta.get("md5Checksum")
            or meta.get("mimeType") != "application/pdf"
            or not doc.get("text_path") or not doc.get("local_path")
            or not db.public_source(doc)):
        return
    old = Path(doc["text_path"])
    media = Path(doc["local_path"])
    if not old.is_file() or not media.is_file():
        return
    flat = old.read_text(encoding="utf-8", errors="replace")
    if "\f" in flat or not flat.strip():
        return
    # The derivative can signal missing pages, never prove their contents.
    with fitz.open(str(media)) as pdf:
        if pdf.page_count < 2:
            return
    folder = config.STORAGE_DIR / doc["dev_slug"] / config.TEXT_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        original = media
        if hashlib.md5(media.read_bytes()).hexdigest() != md5:
            original = drive.download_file(meta, Path(tmp) / "original.pdf")
        if not original or hashlib.md5(original.read_bytes()).hexdigest() != md5:
            return
        text, engine = extractor.extract_text(original, doc_type=doc["doc_type"], local_only=True)
        with fitz.open(str(original)) as pdf:
            # pdftotext terminates every page; fitz and local OCR join pages.
            # Removing all trailing separators would erase blank back covers.
            if engine == "layout" and shutil.which("pdftotext"):
                text = text.removesuffix("\f")
            if pdf.page_count < 2 or len(text.split("\f")) != pdf.page_count:
                return
        # Repair pagination only. Never replace richer OCR or a differently
        # ordered table with a truncated or rearranged text layer.
        if "".join(text.split()) != "".join(flat.split()):
            return
        target = folder / f"{doc['drive_file_id']}.{md5}.txt"
        staged = Path(tmp) / "pages.txt"
        extractor.save_text(text, staged)
        staged.replace(target)
    conn = db.get_conn()
    conn.execute("""UPDATE documents SET text_path=?, text_chars=?, ocr_engine=?
                    WHERE dev_slug=? AND drive_file_id=? AND md5=? AND text_path=?""",
                 (str(target), len(text), engine, doc["dev_slug"], doc["drive_file_id"],
                  md5, doc["text_path"]))
    conn.commit()


def process_new_files(dev: dict, snapshot: drive.DriveSnapshot | None = None, *,
                      run_id: int | None = None,
                      mapping_revision: int | None = None,
                      return_details: bool = False) -> int | dict:
    """Ingest new/changed files and return the number actually persisted.

    Change events are emitted only after ``upsert_document`` succeeds. This is
    important: the wire generator must never advance past an event for a file
    that was only observed in Drive but was not ingested.
    """
    slug = dev["slug"]
    stats = {"processed": 0, "added": 0, "changed": 0, "failed": 0,
             "images_added": 0, "price_lists_added": 0,
             "price_lists_changed": 0, "subdevelopments_queued": 0}

    def output():
        return dict(stats) if return_details else stats["processed"]

    def observe_image(document, file):
        from mcp_server import drip_vision
        try:
            drip_vision.observe(document, file)
        except Exception:
            stats["failed"] += 1
            log.exception("[%s] image review deferred: %s", slug, file["id"])
            return False
        return True

    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return output()
    delivery_mapping = sync.delivery_mapping_snapshot(dev, expected_revision=mapping_revision)

    snapshot = snapshot or drive.list_folder_snapshot(folder_id)
    if snapshot.status != "complete":
        log.warning(f"[{slug}] skipping incomplete Drive snapshot ({snapshot.status})")
        return output()
    files = snapshot.files

    # ── Sub-development detection ─────────────────────────────────────────
    # A developer/aggregate folder can contain MULTIPLE complete developments
    # (e.g. agualuna's folder holds Selva Alegría, Nativo, Hideaways, Bahia).
    # Detect them and process each as its OWN development, so the parent only
    # keeps its root-level files. Without this, all projects get lumped under
    # the parent slug and its page shows the wrong brochures/price lists.
    plan = _structure_plan(slug, files)
    if plan.get("sub_developments"):
        log.info(f"[{slug}] Detected {len(plan['sub_developments'])} sub-developments: "
                 f"{[s.get('name') for s in plan['sub_developments']]}")
        for sub in plan["sub_developments"]:
            if _process_sub_development(slug, sub, files):
                stats["subdevelopments_queued"] += 1
        files = plan.get("parent_files") or plan.get("root_files") or []
        if not files:
            log.info(f"[{slug}] No parent files remain; eligible complete sub-developments were routed separately")
            return output()

    files = classifier.classify_documents(files)
    images = [f for f in files if f.get("mimeType") in drive.IMAGE_MIMES]
    files = [f for f in files if f.get("doc_type") != "skip"
             and f.get("mimeType") not in drive.IMAGE_MIMES]

    # Select a bounded, prioritized subset (key docs first, then gallery +
    # a few "other" docs). Never download everything.
    files = classifier.select_files_for_download(
        files,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )

    # Only documents are sampled. Changed photos are reviewed individually.
    files.extend(images)
    stats["non_image_processed"] = 0

    processed_count = 0
    for f in files:
        file_id = f["id"]
        existing = db.get_document_by_drive_id(slug, file_id)
        relevance_disputed = False
        if existing and existing.get("relevance") not in (None, "review"):
            relevance_disputed = db.review_document_relevance_if_source_unconfirmed(
                slug, file_id,
                md5=existing.get("md5"),
                modified_time=existing.get("modified_time"),
                relevance=existing.get("relevance"),
                current_md5=f.get("md5Checksum"),
                current_modified_time=f.get("modifiedTime"),
            )
        if existing and existing.get("doc_type_override"):
            f["doc_type"] = existing["doc_type_override"]
        if not change_detection.file_needs_processing(existing, f):
            if (existing and f.get("mimeType") in drive.IMAGE_MIMES
                    and not relevance_disputed and db.public_source(existing)):
                observe_image(existing, f)
            elif existing and not relevance_disputed and f.get("mimeType") == "application/pdf":
                try:
                    _repair_flat_pdf(existing, f)
                except Exception:
                    stats["failed"] += 1
                    log.exception("[%s] page repair failed for %s", slug, file_id)
            continue  # unchanged

        mime = f.get("mimeType", "")
        if (mime == "application/pdf" or mime in drive.EXPORTABLE_MIMES) and not (
                change_detection.content_changed(existing, f)):
            # A classifier change is metadata, never permission to buy a read.
            if not (existing["doc_type"] == "financing_plan" and f["doc_type"] == "price_list"):
                db.update_document_type(slug, file_id, f["doc_type"], source=existing)
            continue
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
        except Exception:
            stats["failed"] += 1
            log.exception(f"[{slug}] download failed for {f.get('name')}")
            continue
        if result is None:
            stats["failed"] += 1
            log.warning(f"[{slug}] download failed for {file_id}")
            continue

        if mime in drive.IMAGE_MIMES:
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
            text, engine = extractor.extract_text(result, doc_type=f.get("doc_type", "other"),
                                                  local_only=True)
            if text:
                text_path = config.STORAGE_DIR / slug / config.TEXT_DIR_NAME / f"{file_id}.txt"
                extractor.save_text(text, text_path)
                text_chars = len(text)
                ocr_engine = engine
            # Extract from the verified download, not the compressed derivative.
            compressor.compress_pdf(result, result)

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
            "is_real_estate": int(mime not in drive.IMAGE_MIMES),
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })

        updated_document = db.get_document_by_drive_id(slug, file_id)
        if not updated_document:
            stats["failed"] += 1
            log.error("[%s] file %s was downloaded but not persisted in documents", slug, file_id)
            continue
        eligible = not relevance_disputed and db.public_source(updated_document)
        if eligible and updated_document["doc_type"] in extract_info.EXTRACT_TYPES:
            _, answer = sync.read_new_document(dev, updated_document)
            if answer:
                sync._apply_delivery(dev, answer, updated_document, delivery_mapping)
                updated_document = db.get_document_by_drive_id(slug, file_id)
        if mime in drive.IMAGE_MIMES and eligible and db.public_source(updated_document):
            if observe_image(updated_document, f):
                updated_document = db.get_document_by_drive_id(slug, file_id)
        elif mime not in drive.IMAGE_MIMES:
            stats["non_image_processed"] += 1
        change_events.record_ingested_file(
            slug, f, updated_document, previous=existing, run_id=run_id,
        )
        processed_count += 1
        if existing is None:
            stats["added"] += 1
            if str(updated_document.get("mime_type") or "").startswith("image/"):
                stats["images_added"] += 1
            if updated_document.get("doc_type") == "price_list":
                stats["price_lists_added"] += 1
        else:
            stats["changed"] += 1
            if (existing.get("doc_type") == "price_list"
                    or updated_document.get("doc_type") == "price_list"):
                stats["price_lists_changed"] += 1

        time.sleep(config.DOWNLOAD_DELAY)

    stats["processed"] = processed_count
    return output()


def remove_stale_documents(
    dev: dict, snapshot: drive.DriveSnapshot | None = None
) -> int:
    """Remove catalog documents whose Drive file no longer exists.

    When a developer deletes a file from Drive (e.g. removes an old price
    list), the catalog should drop it too — otherwise stale price lists linger
    and could be picked as the "primary" price. Returns the number removed.
    """
    slug = dev["slug"]
    folder_id = dev.get("drive_folder_id")
    if not folder_id:
        return 0

    snapshot = snapshot or drive.list_folder_snapshot(folder_id)
    if snapshot.status != "complete":
        log.warning(
            f"[{slug}] stale reconciliation skipped for {snapshot.status} snapshot"
        )
        return 0
    if not snapshot.files:
        log.warning(f"[{slug}] stale reconciliation skipped for empty snapshot")
        return 0
    drive_ids = {f["id"] for f in snapshot.files}

    # Catalog documents for this dev.
    removed = 0
    for doc in db.get_documents(slug):
        fid = doc.get("drive_file_id")
        if fid and fid not in drive_ids:
            db.remove_document(slug, fid)
            removed += 1
            log.info(f"[{slug}] removed stale document {doc.get('drive_name')} ({fid})")
    return removed

