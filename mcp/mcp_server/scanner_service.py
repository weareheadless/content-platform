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

from . import change_detection, classifier, config, db, drive, scan_service, seeds, webflow_service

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
        if not previous:
            added.append(file)
        elif change_detection.file_needs_processing(previous, file):
            changed.append(file)
    removed = len(set(before) - current_ids) if snapshot.status == "complete" and snapshot.files else 0
    for file in added:
        mime_type = str(file.get("mimeType") or "")
        doc_type = classifier.classify_file(
            file.get("name") or "", file.get("path") or "", mime_type,
        )
        event_type = "price_list_added" if doc_type == "price_list" else (
            "images_added" if mime_type.startswith("image") else "file_added"
        )
        fresh_tag = classifier.detect_image_tag(file) if mime_type.startswith("image") else None
        db.record_change_event(
            event_type, "info", "scanner", f"File added to {dev_slug}: {file.get('name') or file.get('id')}",
            dev_slug=dev_slug, run_id=run_id,
            details={"file_id": file.get("id"), "name": file.get("name"),
                     "doc_type": doc_type, "fresh_tag": fresh_tag},
            dedupe_key=f"{event_type}:{dev_slug}:{file.get('id')}:{file.get('md5Checksum') or ''}:{run_id}",
        )
    for file in changed:
        previous = before.get(file.get("id")) or {}
        doc_type = previous.get("doc_type") or classifier.classify_file(
            file.get("name") or "", file.get("path") or "", file.get("mimeType") or "",
        )
        event_type = "price_list_changed" if doc_type == "price_list" else "file_changed"
        mime_type = str(file.get("mimeType") or "")
        fresh_tag = classifier.detect_image_tag(file) if mime_type.startswith("image") else None
        db.record_change_event(
            event_type, "warning" if event_type == "price_list_changed" else "info", "scanner",
            f"File changed in {dev_slug}: {file.get('name') or file.get('id')}",
            dev_slug=dev_slug, run_id=run_id,
            details={"file_id": file.get("id"), "name": file.get("name"),
                     "doc_type": doc_type, "fresh_tag": fresh_tag},
            dedupe_key=f"{event_type}:{dev_slug}:{file.get('id')}:{file.get('md5Checksum') or ''}:{run_id}",
        )
    if removed:
        db.record_change_event(
            "file_removed", "warning", "scanner", f"{removed} file(s) removed from {dev_slug}",
            dev_slug=dev_slug, run_id=run_id, details={"count": removed},
            dedupe_key=f"file_removed:{dev_slug}:{run_id}",
        )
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
    webflow_updated = 0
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
            changes = _file_changes(dev["slug"], snapshot, run_id) if snapshot.status == "complete" else {"added": [], "changed": [], "removed": 0}
            counts = {
                "files_observed": len(snapshot.files),
                "files_added": len(changes["added"]),
                "files_changed": len(changes["changed"]),
                "files_removed": changes["removed"],
                "images_added": sum(
                    str(file.get("mimeType") or "").startswith("image")
                    for file in changes["added"]
                ),
                "price_lists_added": sum(
                    classifier.classify_file(
                        file.get("name") or "", file.get("path") or "",
                        file.get("mimeType") or "",
                    ) == "price_list"
                    for file in changes["added"]
                ),
                "price_lists_changed": sum(
                    ((db.get_document_by_drive_id(dev["slug"], file.get("id")) or {}).get("doc_type") == "price_list")
                    or classifier.classify_file(
                        file.get("name") or "", file.get("path") or "",
                        file.get("mimeType") or "",
                    ) == "price_list"
                    for file in changes["changed"]
                ),
            }
            for key in listing_totals:
                listing_totals[key] += counts[key]
            files_processed = 0
            if snapshot.status == "complete" and snapshot.files:
                scan_dev = dict(dev, drive_folder_id=folder_id)
                if mapping and mapping.get("folder_url"):
                    scan_dev["drive_url"] = mapping["folder_url"]
                with _heartbeat_loop(
                    run_id,
                    stage=f"scan_development:{dev['slug']}",
                ):
                    files_processed = scanner.process_new_files(scan_dev, snapshot)
                counts["files_added"] = max(counts["files_added"], files_processed)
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
                    # Keep the MCP collection current, then queue a durable
                    # update for an already-live Property Listing. The helper
                    # refuses to create or first-publish an item; that remains
                    # behind the explicit Operations publication gate.
                    try:
                        webflow_result = webflow_service.patch_linked_content(dev["slug"])
                        if webflow_result.get("status") == "updated":
                            webflow_updated += 1
                    except Exception:
                        # A Webflow failure must not turn a successful Drive
                        # ingestion into a failed scanner target.
                        log.exception("linked Webflow sync failed for %s", dev["slug"])
                    try:
                        from . import operations_service
                        auto_result = operations_service.queue_automatic_listing_update(
                            dev["slug"], actor="scanner",
                        )
                        if auto_result.get("status") in {"queued", "already_active"}:
                            webflow_updated += 1
                    except Exception:
                        # Automatic publication is durable and retryable; it
                        # must not mark the source ingestion itself as failed.
                        log.exception("automatic listing update queue failed for %s", dev["slug"])
                scan_service.mark_ingestion_complete(dev["slug"])
            totals = {key: totals[key] + counts.get(key, 0) for key in totals}
            db.upsert_scanner_target(
                run_id, source_key, dev_slug=dev["slug"],
                mapping_revision=(mapping or {}).get("revision", 0), status="succeeded",
                stage="complete", **counts,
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
    # Keep the canonical Operations inventory synchronized with the source
    # observation that just completed.  The rebuild is isolated from scanner
    # success: a projection problem must not turn a successful Drive scan into
    # a failed source run.
    try:
        from . import operations_service
        operations_service.rebuild_pipeline_state()
    except Exception:
        log.exception("operations projection rebuild failed after scanner run %s", run_id)
    db.update_scanner_run(run_id, status="succeeded", stage="complete", **totals)
    return {"run_id": run_id, "status": "succeeded", **totals,
            **listing_totals,
            "webflow_updated": webflow_updated,
            "developments_observed": len(memberships),
            "seed": seed_summary}
