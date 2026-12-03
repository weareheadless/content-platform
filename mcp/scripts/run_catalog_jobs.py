# -*- coding: utf-8 -*-
"""Execute durable MCP catalog jobs one at a time.

The worker is intentionally conservative: Drive work uses a typed snapshot,
new records stop at ingestion/readiness, and first Webflow publication remains
an explicit action. Later updates to an already-live listing are durable,
source-driven jobs.

Usage:
  python scripts/run_catalog_jobs.py --once
  python scripts/run_catalog_jobs.py --poll-seconds 5
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp_server import catalog, config, db, development_service  # noqa: E402
from mcp_server import change_detection, change_events, drive, job_service, mapping_service, scan_service  # noqa: E402
from mcp_server import sync, validation, webflow_service  # noqa: E402
from mcp_server import operations_service, wix_service  # noqa: E402


logging.basicConfig(
    level=getattr(config, "LOG_LEVEL", logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("catalog-jobs")

# The complete listing pipeline runs two subprocesses, each of which can invoke
# several LLM and Webflow calls. Keep its worker lease longer than both stages.
WORKER_LEASE_SECONDS = max(
    1800, webflow_service.PROPERTY_LISTING_PIPELINE_TIMEOUT * 2 + 300,
)


class JobExecutionError(RuntimeError):
    """A job was safely rejected or could not complete."""


def _job_progress(job: dict) -> dict:
    raw = job.get("progress_json")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _with_progress(job: dict, **updates) -> dict:
    progress = _job_progress(job)
    progress.update(updates)
    return progress


def _development(job: dict) -> dict:
    slug = job.get("dev_slug")
    if not slug:
        raise JobExecutionError(f"{job['job_type']} requires a development")
    dev = db.get_development(slug)
    if not dev:
        raise JobExecutionError(f"unknown development: {slug}")
    return dev


def _verified_root_mapping(dev: dict) -> dict:
    mapping = db.get_current_drive_mapping(dev["slug"])
    if not mapping:
        raise JobExecutionError(f"{dev['slug']} has no current Drive mapping")
    if mapping.get("mapping_state") != "verified":
        raise JobExecutionError(
            f"{dev['slug']} mapping is not verified: {mapping.get('mapping_state')}"
        )
    if mapping.get("folder_kind") != "development_root":
        raise JobExecutionError(
            f"{dev['slug']} mapping is not a development root: {mapping.get('folder_kind')}"
        )
    return mapping


def _snapshot(dev: dict, mapping: dict) -> tuple[drive.DriveSnapshot, dict]:
    snapshot = drive.list_folder_snapshot(mapping["folder_id"])
    state = scan_service.record_snapshot(
        dev, snapshot, mapping_revision=mapping["revision"],
    )
    return snapshot, state


def _run_initial_ingest(job: dict, *, remap: bool = False) -> dict:
    dev = _development(job)
    mapping = _verified_root_mapping(dev)
    requested = _job_progress(job)
    max_files = requested.get("max_files")
    max_images = requested.get("max_images")
    if max_images is None:
        max_images = min(120, max(
            config.MAX_IMAGES_PER_DEV, config.LISTING_GALLERY_IMAGE_LIMIT,
        ))
    if max_files is None:
        # Preserve the key-document budget in addition to the listing gallery.
        max_files = min(120, max(config.MAX_FILES_PER_DEV, int(max_images) + 10))
    try:
        max_files = int(max_files) if max_files is not None else None
        max_images = int(max_images) if max_images is not None else None
    except (TypeError, ValueError) as exc:
        raise JobExecutionError("initial-ingest file limits must be integers") from exc
    if ((max_files is not None and not 1 <= max_files <= 120)
            or (max_images is not None and not 1 <= max_images <= 120)):
        raise JobExecutionError("initial-ingest file limits must be between 1 and 120")
    progress = _with_progress(
        job, stage="snapshot", mapping_id=mapping["id"],
        mapping_revision=mapping["revision"],
    )
    job_service.update(job["id"], stage="snapshot", progress=progress)

    snapshot, scan_state = _snapshot(dev, mapping)
    progress.update({
        "snapshot_status": snapshot.status,
        "file_count": len(snapshot.files),
        "source_health": scan_state["source_health"],
    })
    if snapshot.status != "complete":
        error = snapshot.error or f"Drive snapshot status: {snapshot.status}"
        db.set_crawl_state(dev["slug"], "failed", error=error[:500])
        raise JobExecutionError(error)

    # Pass the same snapshot through the ingest path so ingestion and any
    # future stale reconciliation cannot observe different Drive states.
    scan_dev = dict(dev, drive_folder_id=mapping["folder_id"], drive_url=mapping["folder_url"])
    before_docs = {
        doc.get("drive_file_id"): doc
        for doc in db.get_documents(dev["slug"])
        if doc.get("drive_file_id")
    }
    from crawl_basetotal_pdfs import process_development

    job_service.update(job["id"], stage="ingest", progress=progress)
    if max_files is None and max_images is None and not requested.get("deduplicate_images"):
        result = process_development(scan_dev, snapshot=snapshot)
    else:
        result = process_development(
            scan_dev, snapshot=snapshot,
            max_files=max_files, max_images=max_images,
            deduplicate_images=bool(requested.get("deduplicate_images")),
        )
    if result.get("status") != "done":
        raise JobExecutionError(result.get("error") or "initial ingest did not finish")

    # Initial ingests use crawl_basetotal_pdfs.py rather than the incremental
    # scanner. Emit wire events from documents it actually persisted, not from
    # the Drive snapshot, so Pulse never consumes a dangling file ID.
    after_docs = {
        doc.get("drive_file_id"): doc
        for doc in db.get_documents(dev["slug"])
        if doc.get("drive_file_id")
    }
    for file_meta in snapshot.files:
        file_id = file_meta.get("id")
        document = after_docs.get(file_id)
        if not file_id or not document:
            continue
        previous = before_docs.get(file_id)
        current_meta = dict(file_meta)
        if previous and previous.get("doc_type_override"):
            current_meta["doc_type"] = previous["doc_type_override"]
        if not change_detection.file_needs_processing(previous, current_meta):
            continue
        change_events.record_ingested_file(
            dev["slug"], current_meta, document, previous=previous,
            job_id=job.get("id"),
        )

    current = scan_service.mark_ingestion_complete(dev["slug"])
    progress.update({
        "stage": "ingest_complete",
        "downloaded": result.get("downloaded", 0),
        "crawl_status": result.get("status"),
        "data_current": current,
        "remap": remap,
    })
    return progress


def _run_extract(job: dict) -> dict:
    dev = _development(job)
    requested = _job_progress(job)
    force_price = bool(requested.get("force_price"))
    force_full = bool(requested.get("force_full"))
    job_service.update(
        job["id"], stage="extract",
        progress=_with_progress(
            job, stage="extract", force_price=force_price, force_full=force_full,
        ),
    )
    stats = sync.sync_development(
        dev, force_price=force_price, force_full=force_full,
    )
    investment_analysis = webflow_service.run_investment_analysis_stage(
        dev["slug"], force=True,
    )
    return _with_progress(
        job, stage="extract_complete", extraction=stats,
        investment_analysis=investment_analysis,
        force_price=force_price, force_full=force_full,
    )


def _run_validate(job: dict) -> dict:
    dev = _development(job)
    docs = db.get_documents(dev["slug"])
    structured = catalog._build_structured(dev["slug"], docs)
    result = validation.validate_development(dev, structured)
    if not result["valid"]:
        db.open_review_case(
            "validation_failure", "medium",
            f"{dev['slug']} is not ready: {result['reason']}",
            dev_slug=dev["slug"], evidence=result,
            dedupe_key=f"validation_failure:{dev['slug']}",
        )
    return _with_progress(job, stage="validation_complete", ready=result["valid"], validation=result)


def _run_sync_webflow(job: dict) -> dict:
    dev = _development(job)
    result = webflow_service.patch_linked_content(dev["slug"])
    return _with_progress(job, stage="webflow_sync_complete", webflow=result)


def _run_property_listing_pipeline(job: dict) -> dict:
    """Run the complete staged Property Listings create/update pipeline."""
    dev = _development(job)
    requested = _job_progress(job)
    if requested.get("images_only") is True:
        result = webflow_service.refresh_property_listing_images(
            dev["slug"], actor=job.get("requested_by") or "worker",
            publish=bool(requested.get("publish")),
            confirmation=requested.get("confirmation"),
        )
        if result.get("status") in {"blocked", "ambiguous"}:
            raise JobExecutionError(result.get("reason") or result["status"])
        return _with_progress(
            job, stage="property_listing_images_complete", property_listing=result,
        )
    progress = _with_progress(job, stage="property_listing_create")
    job_service.update(job["id"], stage="property_listing_create", progress=progress)
    options = {"actor": job.get("requested_by") or "worker"}
    if requested.get("force_full") is True:
        options["force_full"] = True
    result = webflow_service.run_property_listing_pipeline(
        dev["slug"], **options,
    )
    if result.get("status") in {"blocked", "ambiguous"}:
        raise JobExecutionError(result.get("reason") or result["status"])
    return _with_progress(
        job, stage="property_listing_complete", property_listing=result,
    )


def _run_verify_mapping(job: dict) -> dict:
    progress = _job_progress(job)
    mapping_id = progress.get("mapping_id")
    if mapping_id is None:
        raise JobExecutionError("verify_mapping requires progress.mapping_id")
    mapping = mapping_service.verify_mapping(
        int(mapping_id), actor=job.get("requested_by") or "worker",
    )
    return _with_progress(job, stage="mapping_verified", mapping=mapping)


def _run_archive(job: dict) -> dict:
    dev = _development(job)
    progress = _job_progress(job)
    confirmation = progress.get("confirmation")
    reason = progress.get("reason")
    if not reason:
        raise JobExecutionError("archive_development requires progress.reason")
    archived = development_service.archive_development(
        dev["slug"], reason=reason, actor=job.get("requested_by"),
        confirmation=confirmation, replacements=progress.get("replacements") or [],
    )
    return _with_progress(job, stage="archived", development=archived)


def _run_audit(job: dict) -> dict:
    script = Path(__file__).with_name("audit_drive_folders.py")
    command = [sys.executable, str(script), "--force"]
    if job.get("dev_slug"):
        command.extend(["--dev", job["dev_slug"]])
    subprocess.run(command, check=True, timeout=1800)
    return _with_progress(job, stage="audit_complete", command=command)


def _run_publish_preflight(job: dict) -> dict:
    """Run the legacy preflight or an approved operations draft publication."""
    dev = _development(job)
    progress = _job_progress(job)
    if progress.get("draft_id") is not None:
        return _with_progress(
            job, stage="webflow_publish_complete",
            publication=operations_service.complete_webflow_publication(job),
        )
    confirmation = _job_progress(job).get("confirmation")
    result = webflow_service.publish_preflight(dev["slug"], confirmation=confirmation)
    result["publication"] = "preflight_passed"
    result["note"] = "No Webflow publication was performed by this worker."
    return _with_progress(job, stage="publish_preflight_complete", **result)


def _run_publish_mcp(job: dict) -> dict:
    progress = _job_progress(job)
    result = operations_service.complete_mcp_publication(job)
    return _with_progress(job, stage="mcp_publish_complete", publication=result)


def _run_publish_listing(job: dict) -> dict:
    return operations_service.complete_listing_publication(job)


def _run_auto_update_listing(job: dict) -> dict:
    """Apply and publish a source-driven update to an existing live listing."""
    return operations_service.complete_listing_publication(job)


def _run_wix_sync(job: dict) -> dict:
    dev = _development(job)
    progress = _job_progress(job)
    confirmation = progress.get("confirmation")
    if confirmation != wix_service.confirmation_token(dev["slug"]):
        raise JobExecutionError("Wix sync confirmation is missing or invalid")
    stage = "wix_sync"
    job_service.update(job["id"], stage=stage,
                       progress=_with_progress(job, stage=stage))
    try:
        result = wix_service.sync_development(dev["slug"], confirmation=confirmation)
    except wix_service.WixSyncError as exc:
        # "Not published" is a state, not a crash: the development's facts have
        # not been published from ingestion yet, so the sync has nothing approved
        # to read. Reported as a stage the operator can act on.
        if "no approved MCP publication" in str(exc):
            return _with_progress(job, stage="awaiting_publication",
                                  blockers=[str(exc)])
        raise
    return _with_progress(job, stage="wix_sync_complete", wix_sync=result)


def execute(job: dict) -> dict:
    job_type = job["job_type"]
    if job_type == "verify_mapping":
        return _run_verify_mapping(job)
    if job_type == "initial_ingest":
        return _run_initial_ingest(job)
    if job_type == "remap_and_reingest":
        return _run_initial_ingest(job, remap=True)
    if job_type == "extract":
        return _run_extract(job)
    if job_type == "validate_ready":
        return _run_validate(job)
    if job_type == "sync_webflow_status":
        return _run_sync_webflow(job)
    if job_type == "property_listing_pipeline":
        return _run_property_listing_pipeline(job)
    if job_type == "publish_webflow":
        return _run_publish_preflight(job)
    if job_type == "publish_mcp":
        return _run_publish_mcp(job)
    if job_type == "publish_listing":
        return _run_publish_listing(job)
    if job_type == "auto_update_listing":
        return _run_auto_update_listing(job)
    if job_type == "sync_wix_listing":
        return _run_wix_sync(job)
    if job_type == "archive_development":
        return _run_archive(job)
    if job_type == "full_drive_audit":
        return _run_audit(job)
    raise JobExecutionError(f"unsupported job type: {job_type}")


def run_once() -> dict | None:
    job = job_service.claim(stale_after_seconds=WORKER_LEASE_SECONDS)
    if not job:
        return None
    log.info("Running catalog job %s (%s, %s)", job["id"], job["job_type"], job.get("dev_slug"))
    try:
        progress = execute(job)
        job_service.succeed(job["id"], progress=progress)
        if job.get("dev_slug"):
            try:
                operations_service.rebuild_pipeline_state(job["dev_slug"])
            except Exception:
                log.exception("Could not refresh operations state for %s", job["dev_slug"])
        return {"id": job["id"], "status": "succeeded", "progress": progress}
    except operations_service.PublicationReviewRequired as exc:
        progress = dict(exc.progress or _job_progress(job))
        progress["stage"] = "review_required"
        if exc.review_case:
            progress["review_case"] = exc.review_case
        job_service.review_required(
            job["id"], exc.summary, progress=progress,
        )
        if job.get("dev_slug"):
            try:
                operations_service.rebuild_pipeline_state(job["dev_slug"])
            except Exception:
                log.exception("Could not refresh review state for %s", job["dev_slug"])
        return {
            "id": job["id"], "status": "review_required",
            "error": exc.summary, "progress": progress,
        }
    except Exception as exc:
        log.exception("Catalog job %s failed", job["id"])
        latest = db.get_job(job["id"]) or job
        job_service.fail(
            job["id"], str(exc)[:1000],
            progress=_with_progress(latest, stage="failed"),
        )
        if job.get("dev_slug"):
            try:
                operations_service.rebuild_pipeline_state(job["dev_slug"])
            except Exception:
                log.exception("Could not refresh failed operations state for %s", job["dev_slug"])
        return {"id": job["id"], "status": "failed", "error": str(exc)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run durable MCP catalog jobs")
    parser.add_argument("--once", action="store_true", help="Claim and run one job")
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()
    if args.once:
        run_once()
        return
    while True:
        run_once()
        time.sleep(max(0.1, args.poll_seconds))


if __name__ == "__main__":
    main()
