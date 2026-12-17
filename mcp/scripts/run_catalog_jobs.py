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
from mcp_server import sync, validation  # noqa: E402
from mcp_server import investment_analysis_service  # noqa: E402
from mcp_server import operations_service, wix_service  # noqa: E402


logging.basicConfig(
    level=getattr(config, "LOG_LEVEL", logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("catalog-jobs")

# Keep the worker lease longer than the longest single job. It used to cover
# two Webflow pipeline stages (`PROPERTY_LISTING_PIPELINE_TIMEOUT * 2 + 300`
# with a 1800s stage = 3900s); the retired pipeline is gone and this literal
# preserves the same lease.
WORKER_LEASE_SECONDS = 3900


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
    investment_analysis = investment_analysis_service.run_stage(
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


def _run_publish_mcp(job: dict) -> dict:
    progress = _job_progress(job)
    result = operations_service.complete_mcp_publication(job)
    return _with_progress(job, stage="mcp_publish_complete", publication=result)


def _run_publish_listing(job: dict) -> dict:
    return operations_service.complete_listing_publication(job)


def _run_auto_update_listing(job: dict) -> dict:
    """Apply and publish a source-driven update to an existing live listing."""
    progress = _job_progress(job)
    if progress.get("trigger") == "freshness_ageing":
        # A freshness-only update must never overwrite newer facts with the older
        # payload it was classified from. If a newer approved revision exists, the
        # decision is stale: record it and write nothing.
        source_revision = progress.get("source_revision")
        latest = db.get_latest_publication_revision(job.get("dev_slug"), "mcp")
        if (latest is not None and source_revision is not None
                and int(latest["id"]) != int(source_revision)):
            return _with_progress(
                job, stage="freshness_superseded",
                freshness={"status": "superseded",
                           "reason": "a newer approved revision exists",
                           "source_revision": source_revision,
                           "latest_revision": latest["id"]},
            )
    try:
        return operations_service.complete_listing_publication(job)
    except operations_service.PublicationReviewBlocked as exc:
        # The candidate may have moved after this automatic job was queued, so
        # the worker can reach the boundary with no decision for its input. A
        # missing decision is a missing step in the chain, not a human refusal:
        # hand off to the durable review job (one per candidate) and finish as a
        # non-failure outcome recording where the chain went. Refusals and
        # needs_evidence keep their existing blocked/failed behaviour.
        if exc.decision is not None:
            raise
        dev_slug = str(job.get("dev_slug") or "").strip()
        if not dev_slug:
            raise
        handoff = operations_service.queue_automatic_listing_review(
            dev_slug, input_hash=exc.input_hash, reason=exc.reason,
            actor=job.get("requested_by") or "scanner",
        )
        latest = db.get_job(job["id"]) if job.get("id") else None
        base = latest or job
        return _with_progress(
            base,
            stage=handoff.get("status") or "review_queued",
            handoff={
                "status": handoff.get("status"),
                "reason": handoff.get("reason") or exc.reason,
                "input_hash": handoff.get("input_hash") or exc.input_hash,
                "job_id": (handoff.get("job") or {}).get("id"),
                "review_case_id": handoff.get("review_case_id"),
                "already_active": bool(handoff.get("already_active")),
            },
            listing_review={
                "decision": None,
                "input_hash": exc.input_hash,
                "review_version": None,
                "reused": False,
            },
        )


def _run_listing_review(job: dict) -> dict:
    """Run the evidence-backed reviewer, store its adjudication, hand it on.

    The reviewer never publishes; it writes one append-only decision keyed by
    the candidate's input fingerprint, which the approval path reads later. The
    decision and its eligible readings commit atomically (`apply_readings=True`),
    so a correction becomes part of the next candidate; a replay of a stored
    decision repairs the readings without a model call.

    The decision then goes back to the delivery it governs: an approval re-drives
    the automatic listing update for a live listing, and a refusal or an unmet
    evidence request records a durable blocked state. The review job is therefore
    the closing half of the hand-off, not a terminal stage.
    """
    from mcp_server import listing_review

    dev = _development(job)
    result = listing_review.review_listing(dev["slug"], apply_readings=True)
    decision_payload = result.get("payload") or {}
    handoff = operations_service.resume_automatic_after_review(
        dev["slug"],
        decision=result.get("decision"),
        input_hash=result.get("input_hash"),
        reason=decision_payload.get("reason"),
        fields=list(decision_payload.get("fields") or []),
        evidence_requests=list(decision_payload.get("evidence_requests") or []),
        actor="listing-review",
    )
    return _with_progress(
        job, stage="listing_review_complete",
        listing_review={
            "decision": result.get("decision"),
            "input_hash": result.get("input_hash"),
            "review_version": result.get("review_version"),
            "reused": bool(result.get("reused")),
        },
        # Where the chain went next: the update job an approval queued, the
        # blocked state a refusal recorded, or the first-publication gate.
        handoff={
            "status": handoff.get("status"),
            "reason": handoff.get("reason"),
            "decision": handoff.get("decision"),
            "input_hash": handoff.get("input_hash"),
            "fields": handoff.get("fields"),
            "job_id": (handoff.get("job") or {}).get("id"),
            "review_case_id": handoff.get("review_case_id"),
        },
    )


def _automatic_wix_sync(job: dict, progress: dict) -> bool:
    """True when the job came from a delivery obligation, not an operator."""
    return (
        str(job.get("idempotency_key") or "").startswith(
            wix_service.AUTOMATIC_SYNC_IDEMPOTENCY_PREFIX)
        or progress.get("trigger") in {"mcp_publication", "delivery_obligation"}
    )


def _delivery_confirmation_error(result: dict,
                                 expected_item_id: str | None) -> str | None:
    """Why the adapter's readback does not confirm a live write, or None.

    `sync_development` only returns `status="succeeded"` after it re-read the
    item and its fields matched (it raises `WixSyncError` otherwise), so its
    result is the verification — this is not a second verifier. The pinned item
    id must be the one written, and the readback must be a *live* item: an item
    stored as a draft has not been published, so it is not delivery-verified
    (INV-10).
    """
    if str(result.get("status") or "") != "succeeded":
        return f"Wix sync did not confirm the write (status={result.get('status')!r})"
    item_id = str(result.get("item_id") or "").strip()
    if expected_item_id and item_id != str(expected_item_id):
        return (f"Wix sync wrote {item_id or 'no item'}, not the pinned "
                f"{expected_item_id}")
    if result.get("published") is not True:
        return "Wix item is a draft, not live after sync"
    return None


def _delivery_confirms_write(result: dict, expected_item_id: str | None) -> bool:
    return _delivery_confirmation_error(result, expected_item_id) is None


def _run_wix_sync(job: dict) -> dict:
    dev = _development(job)
    progress = _job_progress(job)
    confirmation = progress.get("confirmation")
    if confirmation != wix_service.confirmation_token(dev["slug"]):
        raise JobExecutionError("Wix sync confirmation is missing or invalid")
    expected_item_id = str(progress.get("wix_item_id") or "").strip() or None
    first_publication = bool(progress.get("first_publication"))
    if first_publication and expected_item_id:
        raise JobExecutionError(
            "first-publication Wix sync cannot pin an existing item ID")
    if first_publication and not expected_item_id:
        # A first publication starts with no local link. If a prior attempt
        # already pinned a live item (a crash between the pin and delivery
        # verification), resume the normal pinned update path. Any other
        # existing link is an operator decision, not an automatic target.
        link = db.get_wix_link(dev["slug"])
        if link:
            if (str(link.get("item_id") or "").strip()
                    and wix_service.is_listing_target(link)
                    and str(link.get("link_state") or "") == "linked"):
                expected_item_id = str(link["item_id"]).strip()
                first_publication = False
            elif (str(link.get("link_state") or "") == "retired"
                  or not wix_service.is_listing_target(link)):
                # A retired Editor row or a link outside the Headless Listings
                # target is treated as no link for a first publication: the
                # create path writes a new Headless item (slug lookup guards a
                # retry) and replaces the stale row with the new pinned link.
                pass
            else:
                raise JobExecutionError(
                    "first-publication Wix sync found an existing Wix link that "
                    "is not live on the listings target; refusing to write")
    if (_automatic_wix_sync(job, progress) and not expected_item_id
            and not first_publication):
        # An automatic update must rewrite the item the publication saw. Without
        # the queued ID there is nothing to verify, and the operator upsert could
        # adopt a candidate by slug/title or create a second listing. The one
        # exception is the explicit first-publication delivery created by
        # dispatch_deliveries when the development has no Wix link yet.
        raise JobExecutionError(
            "automatic Wix sync has no pinned Wix item ID; refusing to guess a target"
        )

    # A delivery obligation pins the exact revision to write. A job without one
    # (an operator sync, or scripts/sync_wix_catalog.py) keeps its old behaviour
    # and creates no obligation.
    revision = None
    revision_id = progress.get("mcp_publication_revision_id")
    if revision_id:
        revision_id = int(revision_id)
        revision = db.get_publication_revision_by_id(revision_id)
        if not revision or revision.get("dev_slug") != dev["slug"]:
            raise JobExecutionError(
                f"delivery obligation revision {revision_id} is unavailable")
    # A held consumer is never written, including by a job that was already
    # queued when the hold was set. The obligation goes back to `held` (never
    # `failed`) and no attempt is consumed, so releasing the hold dispatches the
    # newest eligible revision once instead of the worker retrying a refusal.
    # This is read before the write for the same reason it is read at dispatch:
    # `sync_development` refuses too, and a refusal that looks like a crash would
    # hide the hold in a failure log.
    hold = wix_service.delivery_hold(dev["slug"])
    if hold:
        reason = wix_service.delivery_hold_error(hold)
        if revision_id:
            db.mark_delivery(dev["slug"], revision_id, "wix", state="held",
                             last_error=reason[:500])
            return _with_progress(
                job, stage="delivery_held",
                delivery={"status": "held", "revision_id": revision_id,
                          "reason": reason[:500]},
                blockers=[reason],
            )
        # An operator or catalogue sync has no obligation to park, so it fails
        # visibly: the job's error names the hold instead of a write attempt.
        raise JobExecutionError(reason)
    if revision_id:
        latest = db.get_latest_publication_revision(dev["slug"], "mcp")
        if latest and latest.get("id") != revision_id:
            db.mark_delivery(dev["slug"], revision_id, "wix", state="superseded")
            return _with_progress(
                job, stage="delivery_superseded",
                delivery={"status": "superseded", "revision_id": revision_id},
            )
    if revision_id:
        dispute = db.open_listing_dispute(dev["slug"])
        if dispute:
            error = (f"fact_dispute: {dispute.get('field')}: "
                     f"{dispute.get('claim')}; status={dispute.get('status')}")
            db.mark_delivery(dev["slug"], revision_id, "wix", state="failed",
                             last_error=error[:500])
            raise JobExecutionError(error)
        # One attempt per job run, recorded on the obligation.
        db.mark_delivery(dev["slug"], revision_id, "wix", attempt=True)

    # The copy gate, before any write. A delivery reviews (and freezes) the copy
    # of the revision its obligation pins — never the latest one — and reuses a
    # freeze a previous attempt stored, so a retry costs no model call. An
    # operator or catalogue sync pins no revision, so it gates the latest
    # approved revision: the same freeze and the same refusal.
    reference = revision if revision is not None else db.get_latest_publication_revision(
        dev["slug"], "mcp")
    approved_copy = None
    if reference is not None:
        job_service.update(job["id"], stage="copy_review",
                           progress=_with_progress(job, stage="copy_review"))
        try:
            approved_copy = operations_service.ensure_approved_copy(
                dev["slug"], revision=reference)
        except operations_service.PublicationCopyBlocked as exc:
            # A retryable failure (for example an exhausted dispute budget) keeps
            # its retry marker so the worker defers it with backoff instead of
            # failing it permanently.
            if bool(getattr(exc, "retryable", False)):
                raise
            # A content decision, not a transient failure: record why on the
            # obligation and fail the job. The worker does not retry a failed
            # job by itself, so this cannot become a retry storm.
            if revision_id:
                db.mark_delivery(dev["slug"], revision_id, "wix", state="failed",
                                 last_error=str(exc)[:500])
            raise JobExecutionError(str(exc)) from exc
        except Exception as exc:
            if revision_id and not job_service.is_provider_unavailable(exc):
                db.mark_delivery(dev["slug"], revision_id, "wix", state="failed",
                                 last_error=str(exc)[:500])
            raise
    stage = "wix_sync"
    job_service.update(job["id"], stage=stage,
                       progress=_with_progress(job, stage=stage))
    sync_kwargs = {"confirmation": confirmation, "expected_item_id": expected_item_id}
    if revision is not None:
        # Pin the exact approved revision's payload, never the latest one. Its
        # recorded omissions travel with it: delivery is a projection of what
        # the review authorised, not only of the payload it reduced.
        sync_kwargs.update(payload_override=revision.get("payload") or {},
                           payload_approved=True,
                           omitted=revision.get("review_omitted_fields") or None)
    if approved_copy is not None:
        # Write exactly the copy the gate approved, not a fresh generation.
        sync_kwargs["generated_content_override"] = approved_copy
    try:
        result = wix_service.sync_development(dev["slug"], **sync_kwargs)
    except wix_service.WixSyncError as exc:
        if revision_id:
            db.mark_delivery(dev["slug"], revision_id, "wix", state="failed",
                             last_error=str(exc)[:500])
            raise
        # "Not published" is a state, not a crash: the development's facts have
        # not been published from ingestion yet, so the sync has nothing approved
        # to read. Reported as a stage the operator can act on.
        if "no approved MCP publication" in str(exc):
            return _with_progress(job, stage="awaiting_publication",
                                  blockers=[str(exc)])
        raise
    except Exception as exc:
        if revision_id and not job_service.is_provider_unavailable(exc):
            db.mark_delivery(dev["slug"], revision_id, "wix", state="failed",
                             last_error=str(exc)[:500])
        raise

    if revision_id:
        # Delivered is the write; verified is the adapter's own readback. Both
        # are recorded, and only a confirmed *live* write reaches `verified`.
        db.mark_delivery(dev["slug"], revision_id, "wix", state="delivered",
                         applied_revision=revision_id, clear_error=True)
        confirmation_error = _delivery_confirmation_error(result, expected_item_id)
        if confirmation_error is None:
            db.mark_delivery(dev["slug"], revision_id, "wix", state="verified",
                             verified_at=db._now())
        else:
            # The write landed but is not a verified live delivery (a draft, or
            # a different item). Record why and fail the job so it stays
            # retryable; never claim `verified`.
            db.mark_delivery(dev["slug"], revision_id, "wix", state="failed",
                             last_error=confirmation_error)
            raise JobExecutionError(confirmation_error)
    return _with_progress(job, stage="wix_sync_complete", wix_sync=result)


def execute(job: dict) -> dict:
    job_type = job["job_type"]
    if job_type in db.RETIRED_JOB_TYPES:
        raise JobExecutionError(f"{job_type} is retired: Webflow is disengaged")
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
    if job_type == "publish_mcp":
        return _run_publish_mcp(job)
    if job_type == "publish_listing":
        return _run_publish_listing(job)
    if job_type == "auto_update_listing":
        return _run_auto_update_listing(job)
    if job_type == "listing_review":
        return _run_listing_review(job)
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
        if job_service.is_provider_unavailable(exc):
            outcome = job_service.defer_provider_unavailable(job, exc)
            if outcome["status"] == "queued":
                log.warning(
                    "Catalog job %s deferred after provider outage "
                    "(retry %s/%s in %ss): %s",
                    job["id"], outcome["retries"],
                    job_service.MAX_PROVIDER_RETRIES,
                    outcome["delay_seconds"], str(exc)[:300],
                )
                return outcome
            log.error("Catalog job %s failed after provider outage: %s",
                      job["id"], outcome["error"])
            error = outcome["error"]
        else:
            log.exception("Catalog job %s failed", job["id"])
            latest = db.get_job(job["id"]) or job
            error = str(exc)
            job_service.fail(
                job["id"], error[:1000],
                progress=_with_progress(latest, stage="failed"),
            )
        if job.get("dev_slug"):
            try:
                operations_service.rebuild_pipeline_state(job["dev_slug"])
            except Exception:
                log.exception("Could not refresh failed operations state for %s", job["dev_slug"])
        return {"id": job["id"], "status": "failed", "error": error}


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
