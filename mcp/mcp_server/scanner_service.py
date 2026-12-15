# -*- coding: utf-8 -*-
"""Durable, observable scanner cycle used by the dedicated scanner worker."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import socket
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import change_detection, classifier, config, db, drive, scan_service, seeds

SOURCE_KIND = "basetotal_drive"
_LEGACY_SCANNER = None
log = logging.getLogger(__name__)


@contextmanager
def _heartbeat_loop(run_id: int, *, stage: str, interval_seconds: float = 30.0):
    """Keep a scanner run alive while a legacy extraction call is running.

    ``process_new_files`` can spend minutes downloading, OCRing, or calling a
    vision provider.  A heartbeat only before/after that call makes a healthy
    worker look stale to the Operations view.  Use a separate thread so the
    legacy helper does not need to know about scanner persistence.  Its DB
    connection is thread-local, and is explicitly closed when the loop stops.
    """
    stop = threading.Event()

    def pulse() -> None:
        try:
            while not stop.wait(max(1.0, float(interval_seconds))):
                try:
                    db.heartbeat_scanner_run(run_id, stage=stage)
                except Exception:
                    log.exception("scanner heartbeat failed for run %s", run_id)
        finally:
            db.close_conn()

    thread = threading.Thread(
        target=pulse,
        name=f"mcp-scanner-heartbeat-{run_id}",
        daemon=True,
    )
    thread.start()
    try:
        # Make the current stage visible immediately, rather than waiting for
        # the first interval tick.
        db.heartbeat_scanner_run(run_id, stage=stage)
        yield
    finally:
        stop.set()
        thread.join(timeout=max(2.0, float(interval_seconds) / 2))


def _worker_id() -> str:
    return os.getenv("MCP_SCANNER_WORKER_ID") or f"{socket.gethostname()}:{os.getpid()}"


def _legacy_scanner():
    global _LEGACY_SCANNER
    if _LEGACY_SCANNER is not None:
        return _LEGACY_SCANNER
    path = Path(__file__).resolve().parent.parent / "scripts" / "scan_mcp_updates.py"
    spec = importlib.util.spec_from_file_location("mcp_incremental_scanner", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load incremental scanner")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    _LEGACY_SCANNER = module
    return module


def _hash(value: dict) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _source_memberships(run_id: int) -> list[dict]:
    """Observe the configured read-only seed index without creating records."""
    source_index = seeds.load_basetotal_snapshot()
    # An unavailable/empty seed artifact is not proof that every previously
    # observed source disappeared. Never turn a failed source observation into
    # mass ``absent`` transitions.
    if not source_index:
        return []
    observed = []
    seen_keys = set()
    existing_memberships = db.list_source_memberships(
        source_kind=SOURCE_KIND, limit=10000,
    )
    for fallback_key, source in source_index.items():
        folder_id = source.get("drive_folder_id")
        source_key = folder_id or fallback_key
        seen_keys.add(source_key)
        existing = next((row for row in existing_memberships if row["source_key"] == source_key), None)
        local = db.get_development(source.get("slug") or fallback_key)
        mapping = db.get_current_drive_mapping(local["slug"]) if local else None
        mapped = bool(mapping and mapping.get("folder_id") == folder_id)
        changed = bool(existing and existing.get("payload_hash")
                       and existing["payload_hash"] != _hash(source))
        if existing and existing.get("status") == "ignored":
            # Ignore is an operator decision, not a transient source state.
            status = "ignored"
        else:
            status = "changed" if changed and mapped else "mapped" if mapped else "new_upstream"
        membership = db.upsert_source_membership(
            SOURCE_KIND, source_key, folder_id=folder_id,
            observed_name=source.get("name"),
            mapped_dev_slug=local["slug"] if mapped else (existing or {}).get("mapped_dev_slug"),
            payload_hash=_hash(source), status=status, run_id=run_id,
        )
        observed.append(membership)
        if status == "new_upstream" and not (existing and existing.get("status") == "new_upstream"):
            db.record_change_event(
                "source_development_discovered", "info", "scanner",
                f"BaseTotal source discovered: {source.get('name') or source_key}",
                dev_slug=(local or {}).get("slug"), run_id=run_id,
                details={"source_key": source_key, "folder_id": folder_id},
                dedupe_key=f"source_discovered:{source_key}:{run_id}",
            )
        elif status == "changed":
            db.record_change_event(
                "source_changes_available", "warning", "scanner",
                f"BaseTotal metadata changed for {source.get('name') or source_key}",
                dev_slug=(local or {}).get("slug"), run_id=run_id,
                details={"source_key": source_key},
                dedupe_key=f"source_changed:{source_key}:{run_id}",
            )
    db.mark_source_memberships_absent(SOURCE_KIND, seen_keys, run_id=run_id)
    return observed


def _file_changes(dev_slug: str, snapshot, run_id: int) -> dict:
    before = {row["drive_file_id"]: row for row in db.get_documents(dev_slug)}
    added = []
    changed = []
    # ``documents`` is intentionally a bounded ingestion catalogue, not a
    # complete mirror of every Drive file.  Comparing every snapshot file to
    # that table would call hundreds of deliberately un-downloaded images
    # "new" on every scan.  Use the same deterministic selection budget as the
    # ingestion path so events describe files we actually intend to process.
    candidates = classifier.classify_documents([
        dict(file) for file in snapshot.files
    ])
    candidates = [file for file in candidates if file.get("doc_type") != "skip"]
    candidates = classifier.select_files_for_download(
        candidates,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )
    current_ids = {file.get("id") for file in snapshot.files}
    for file in candidates:
        previous = before.get(file.get("id"))
        if previous and previous.get("doc_type_override"):
            file["doc_type"] = previous["doc_type_override"]
        if not previous:
            added.append(file)
        elif change_detection.file_needs_processing(previous, file):
            changed.append(file)
    removed = len(set(before) - current_ids) if snapshot.status == "complete" and snapshot.files else 0
    # Do not emit change_events from this metadata-only diff. Files under a
    # non-development folder may be rerouted or skipped by process_new_files;
    # its post-upsert callback is the only point that knows which development
    # actually owns a successfully persisted source file.
    return {"added": added, "changed": changed, "removed": removed}


def run_cycle(run_id: int | None = None, *, max_targets: int | None = None,
              only_slug: str | None = None) -> dict:
    """Run one tracked cycle; all Drive work happens in this worker process."""
    if max_targets is not None:
        if isinstance(max_targets, bool) or int(max_targets) != max_targets or int(max_targets) < 1:
            raise ValueError("max_targets must be a positive integer")
        max_targets = int(max_targets)
    only_slug = str(only_slug or "").strip() or None
    config.ensure_dirs()
    db.init_db()
    if run_id is None:
        active = db.get_active_scanner_run()
        if active and active.get("status") == "queued":
            run_id = active["id"]
        elif active:
            return {"run_id": active["id"], "status": "already_active"}
        else:
            run = db.create_scanner_run("scheduled", requested_by="scanner")
            if run.get("already_active"):
                return {"run_id": run["id"], "status": "already_active"}
            run_id = run["id"]
    run = db.get_scanner_run(run_id)
    if not run:
        raise ValueError(f"unknown scanner run: {run_id}")
    worker_id = _worker_id()
    if run.get("status") == "queued":
        if not db.claim_scanner_run(run_id, worker_id):
            return {"run_id": run_id, "status": "already_active"}
    elif run.get("status") == "running":
        return {"run_id": run_id, "status": "already_active"}
    else:
        raise ValueError(f"scanner run is not runnable: {run.get('status')}")
    drive_ok, drive_error = drive.check_access()
    if not drive_ok:
        db.record_change_event(
            "drive_unavailable", "error", "scanner", "Global Drive preflight failed",
            run_id=run_id, details={"error": drive_error},
            dedupe_key=f"drive_unavailable:{run_id}",
        )
        db.update_scanner_run(
            run_id, status="failed", stage="drive_preflight", error_code="drive_unavailable",
            error=drive_error, files_failed=0,
        )
        return {"run_id": run_id, "status": "failed", "drive_error": drive_error}

    db.record_change_event(
        "drive_recovered", "info", "scanner", "Global Drive preflight passed",
        run_id=run_id, dedupe_key=f"drive_recovered:{run_id}",
    )
    scoped_scan = bool(only_slug or max_targets is not None)
    if scoped_scan:
        # A one-shot pilot is deliberately isolated.  Seeding and observing
        # the whole upstream index here would create unrelated source events
        # even though only one target is being evaluated.
        seed_summary = {"status": "skipped", "reason": "scoped_scan"}
        memberships = []
    else:
        try:
            # Seed observation is intentionally after the global preflight. It
            # is the tracked worker's discovery step for new BaseTotal/dev_data
            # developments; the old PM2 scanner used to do this implicitly.
            seed_summary = seeds.seed_catalog()
            db.record_change_event(
                "scanner_seeded", "info", "scanner", "Source seed observation completed",
                run_id=run_id, details=seed_summary,
                dedupe_key=f"scanner_seeded:{run_id}",
            )
        except Exception as exc:
            db.record_change_event(
                "scanner_seed_failed", "error", "scanner", "Source seed observation failed",
                run_id=run_id, details={"error": str(exc)},
                dedupe_key=f"scanner_seed_failed:{run_id}",
            )
            db.update_scanner_run(
                run_id, status="failed", stage="seed", error_code="seed_failed",
                error=str(exc)[:1000],
            )
            return {"run_id": run_id, "status": "failed", "error_code": "seed_failed",
                    "error": str(exc)}
        memberships = _source_memberships(run_id)
    targets = scan_service.periodic_targets()
    if only_slug:
        targets = [dev for dev in targets if dev.get("slug") == only_slug]
        if not targets:
            message = f"No active, mapped scan target matched {only_slug}"
            db.record_change_event(
                "scanner_target_filter_empty", "error", "scanner", message,
                run_id=run_id, details={"only_slug": only_slug},
                dedupe_key=f"scanner_target_filter_empty:{run_id}",
            )
            db.update_scanner_run(
                run_id, status="failed", stage="target_selection",
                error_code="target_not_scanable", error=message,
            )
            return {"run_id": run_id, "status": "failed",
                    "error_code": "target_not_scanable", "error": message}
    if max_targets is not None:
        targets = targets[:max_targets]
    db.update_scanner_run(
        run_id, stage="scan_developments", roots_total=len(targets),
        developments_observed=len(memberships), new_developments=sum(
            row.get("status") == "new_upstream" for row in memberships
        ),
    )
    scanner = _legacy_scanner()
    totals = {"files_observed": 0, "files_added": 0, "files_changed": 0,
              "files_removed": 0, "files_failed": 0, "roots_completed": 0}
    listing_totals = {"images_added": 0, "price_lists_added": 0,
                      "price_lists_changed": 0}
    auto_updates_queued = 0
    automatic_reviews_queued = 0
    for index, dev in enumerate(targets, start=1):
        mapping = scan_service.mapping_for_scan(dev)
        folder_id = (mapping or {}).get("folder_id") or dev.get("drive_folder_id")
        source_key = folder_id or dev["slug"]
        db.upsert_scanner_target(
            run_id, source_key, dev_slug=dev["slug"],
            mapping_revision=(mapping or {}).get("revision", 0), status="running",
            stage="snapshot",
        )
        try:
            if not folder_id:
                raise RuntimeError("development has no Drive folder")
            snapshot = drive.list_folder_snapshot(folder_id)
            state = scan_service.record_snapshot(dev, snapshot,
                                                 mapping_revision=(mapping or {}).get("revision", 0))
            if snapshot.status == "complete":
                from . import wire
                resolved_wire_events = wire.reconcile_missing_sources_from_snapshot(
                    dev["slug"], snapshot, run_id=run_id,
                )
                if resolved_wire_events:
                    log.info(
                        "[%s] excluded %d pending Pulse event(s) whose source files "
                        "are absent from the complete Drive snapshot",
                        dev["slug"], len(resolved_wire_events),
                    )
            changes = _file_changes(dev["slug"], snapshot, run_id) if snapshot.status == "complete" else {"added": [], "changed": [], "removed": 0}
            counts = {
                "files_observed": len(snapshot.files),
                # These counters are filled from successful document upserts
                # below, not from the pre-ingest Drive diff.
                "files_added": 0,
                "files_changed": 0,
                "files_removed": changes["removed"],
                "images_added": 0,
                "price_lists_added": 0,
                "price_lists_changed": 0,
            }
            files_processed = 0
            file_failures = 0
            if snapshot.status == "complete" and snapshot.files:
                scan_dev = dict(dev, drive_folder_id=folder_id)
                if mapping and mapping.get("folder_url"):
                    scan_dev["drive_url"] = mapping["folder_url"]
                with _heartbeat_loop(
                    run_id,
                    stage=f"scan_development:{dev['slug']}",
                ):
                    ingest = scanner.process_new_files(
                        scan_dev, snapshot, run_id=run_id, return_details=True,
                    )
                if isinstance(ingest, dict):
                    files_processed = int(ingest.get("processed") or 0)
                    # scan_mcp_updates.process_new_files uses the concise
                    # `added`/`changed` names; accept both that contract and
                    # legacy adapters that already return `files_*`.
                    counts["files_added"] = int(
                        ingest.get("files_added", ingest.get("added")) or 0
                    )
                    counts["files_changed"] = int(
                        ingest.get("files_changed", ingest.get("changed")) or 0
                    )
                    for key in ("images_added", "price_lists_added", "price_lists_changed"):
                        counts[key] = int(ingest.get(key) or 0)
                    file_failures = int(ingest.get("failed") or 0)
                else:
                    # Compatibility with scanner adapters that still return
                    # only an integer count.
                    files_processed = int(ingest or 0)
                    counts["files_added"] = min(len(changes["added"]), files_processed)
                    counts["files_changed"] = max(0, files_processed - counts["files_added"])
                for key in listing_totals:
                    listing_totals[key] += counts[key]
                scanner.remove_stale_documents(scan_dev, snapshot)
                # process_new_files already performs the event-path extraction
                # for files it actually ingested. Do not run a full sync merely
                # because an aggregate folder contains child-development files
                # that are not parent documents.
                if files_processed:
                    from . import sync
                    with _heartbeat_loop(
                        run_id,
                        stage=f"sync_development:{dev['slug']}",
                    ):
                        sync.sync_development(dev)
                    # Mark the local catalog current before preflighting the
                    # automatic Property Listing update. The publication
                    # worker should consume the completed source snapshot.
                    scan_service.mark_ingestion_complete(dev["slug"])
                    # Queue the durable automatic publication: an update for a
                    # live listing, or — once its review approves — the first
                    # publication of a non-rental listing (owner decision
                    # 2026-12-15). Delivery holds still apply.
                    try:
                        from . import operations_service
                        auto_result = operations_service.queue_automatic_listing_update(
                            dev["slug"], actor="scanner",
                        )
                        if auto_result.get("status") in {"queued", "already_active"}:
                            auto_updates_queued += 1
                        elif auto_result.get("status") == "review_queued":
                            # The source change reached the review stage; its
                            # approving decision re-drives the update itself.
                            automatic_reviews_queued += 1
                        elif auto_result.get("status") != "unchanged":
                            reason = auto_result.get("reason") or auto_result.get("status") or "unknown"
                            log.warning(
                                "automatic Property Listing update not queued for %s: %s",
                                dev["slug"], reason,
                            )
                            db.record_change_event(
                                "listing_auto_update_not_queued", "warning", "scanner",
                                f"Automatic Property Listing update not queued for {dev['slug']}: {reason}",
                                dev_slug=dev["slug"], run_id=run_id,
                                details={"status": auto_result.get("status"), "reason": reason},
                                dedupe_key=(
                                    f"listing_auto_update_not_queued:{dev['slug']}:"
                                    f"{run_id}:{auto_result.get('status')}"
                                ),
                            )
                    except Exception:
                        # Automatic publication is durable and retryable; it
                        # must not mark the source ingestion itself as failed.
                        log.exception("automatic listing update queue failed for %s", dev["slug"])
                scan_service.mark_ingestion_complete(dev["slug"])
            totals = {key: totals[key] + counts.get(key, 0) for key in totals}
            totals["files_failed"] += file_failures
            db.upsert_scanner_target(
                run_id, source_key, dev_slug=dev["slug"],
                mapping_revision=(mapping or {}).get("revision", 0),
                status="failed" if file_failures else "succeeded",
                stage="ingest_errors" if file_failures else "complete",
                error_code="file_ingest_failures" if file_failures else None,
                error=f"{file_failures} file(s) failed to ingest" if file_failures else None,
                **counts,
            )
        except Exception as exc:
            totals["files_failed"] += 1
            db.record_change_event(
                "scanner_target_failed", "error", "scanner", f"Scanner failed for {dev['slug']}",
                dev_slug=dev["slug"], run_id=run_id, details={"error": str(exc)},
                dedupe_key=f"scanner_target_failed:{dev['slug']}:{run_id}",
            )
            db.upsert_scanner_target(
                run_id, source_key, dev_slug=dev["slug"],
                mapping_revision=(mapping or {}).get("revision", 0), status="failed",
                stage="failed", error_code=exc.__class__.__name__, error=str(exc)[:1000],
            )
        finally:
            totals["roots_completed"] += 1
            db.heartbeat_scanner_run(run_id, stage="scan_developments", **totals)

    scanner.recompute_delivery_statuses()
    # Scheduled freshness (S7): one bounded pass over live listings whose only
    # change is the evidence age. It reuses this scanner as the scheduler — no
    # second loop. When the scheduler is disabled (the default) the call returns
    # `{"skipped": "disabled"}` immediately: it classifies nothing and writes
    # nothing, so the hourly cycle pays no cost for a feature nobody enabled. A
    # failure here is reported, never fatal to the source scan, and never turns a
    # successful scan into a failed run.
    freshness_pass = None
    try:
        from . import freshness_schedule
        freshness_pass = freshness_schedule.run_pass()
        if freshness_pass.get("queued"):
            db.record_change_event(
                "freshness_schedule_pass", "info", "scanner",
                f"Scheduled freshness queued {freshness_pass['queued']} update(s)",
                run_id=run_id, details={"counts": freshness_pass["counts"]},
                dedupe_key=f"freshness_schedule_pass:{run_id}",
            )
    except Exception:
        log.exception("scheduled freshness pass failed after scanner run %s", run_id)
    # Keep the canonical Operations inventory synchronized with the source
    # observation that just completed.  The rebuild is isolated from scanner
    # success: a projection problem must not turn a successful Drive scan into
    # a failed source run.
    try:
        from . import operations_service
        operations_service.rebuild_pipeline_state()
    except Exception:
        log.exception("operations projection rebuild failed after scanner run %s", run_id)
    run_status = "failed" if totals["files_failed"] else "succeeded"
    db.update_scanner_run(
        run_id, status=run_status,
        stage="complete" if run_status == "succeeded" else "complete_with_file_errors",
        error_code="file_ingest_failures" if run_status == "failed" else None,
        error=f"{totals['files_failed']} file(s) failed to ingest" if run_status == "failed" else None,
        **totals,
    )
    return {"run_id": run_id, "status": run_status, **totals,
            **listing_totals,
            "auto_updates_queued": auto_updates_queued,
            "automatic_reviews_queued": automatic_reviews_queued,
            "freshness": freshness_pass,
            "developments_observed": len(memberships),
            "seed": seed_summary}
