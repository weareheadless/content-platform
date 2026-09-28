"""Read-only daily operational summaries for the MCP scanner.

The scanner already persists the facts needed for an operator-facing report:
scanner runs and targets, source observations, Drive attempts, change events,
pipeline jobs, and Webflow link state.  This module is deliberately a
projection over those tables.  It does not enqueue work, call Drive, call an
LLM, or publish anything.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
import json

from . import db


SCHEMA_VERSION = "scanner.daily.v1"


def _parse_timestamp(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _period(report_date: str | date | None = None, *, now: datetime | None = None) -> dict:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if report_date is None:
        selected = current.date()
        start = datetime.combine(selected, time.min, tzinfo=timezone.utc)
        end = current
        complete = False
    else:
        if isinstance(report_date, date) and not isinstance(report_date, datetime):
            selected = report_date
        else:
            try:
                selected = date.fromisoformat(str(report_date))
            except ValueError as exc:
                raise ValueError("date must use YYYY-MM-DD") from exc
        start = datetime.combine(selected, time.min, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        complete = end <= current
    return {
        "date": selected.isoformat(),
        "start": _iso(start),
        "end": _iso(end),
        "complete": complete,
    }


def _in_period(value, start: datetime, end: datetime) -> bool:
    parsed = _parse_timestamp(value)
    return parsed is not None and start <= parsed < end


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    return [dict(row) for row in db.get_conn().execute(sql, params).fetchall()]


def _counts(values) -> dict[str, int]:
    return dict(sorted(Counter(str(value or "unknown") for value in values).items()))


def _decode_details(row: dict) -> dict | list | None:
    raw = row.pop("details_json", None)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _run_summary(runs: list[dict], targets: list[dict]) -> dict:
    totals = {
        key: sum(int(row.get(key) or 0) for row in runs)
        for key in (
            "roots_total", "roots_completed", "developments_observed",
            "new_developments", "files_observed", "files_added",
            "files_changed", "files_removed", "files_failed",
        )
    }
    return {
        "total": len(runs),
        "by_status": _counts(row.get("status") for row in runs),
        "by_trigger": _counts(row.get("trigger") for row in runs),
        "successful": sum(row.get("status") == "succeeded" for row in runs),
        "failed": sum(row.get("status") == "failed" for row in runs),
        "active": sum(row.get("status") in {"queued", "running"} for row in runs),
        "totals": totals,
        "targets": {
            "total": len(targets),
            "by_status": _counts(row.get("status") for row in targets),
            "files_added": sum(int(row.get("files_added") or 0) for row in targets),
            "files_changed": sum(int(row.get("files_changed") or 0) for row in targets),
            "files_removed": sum(int(row.get("files_removed") or 0) for row in targets),
            "images_added": sum(int(row.get("images_added") or 0) for row in targets),
            "price_lists_added": sum(int(row.get("price_lists_added") or 0) for row in targets),
            "price_lists_changed": sum(int(row.get("price_lists_changed") or 0) for row in targets),
            "failed": sum(row.get("status") == "failed" for row in targets),
        },
        "latest": runs[-1] if runs else None,
    }


def _action_for_event(event: dict) -> dict:
    event_type = event.get("event_type") or "event"
    severity = event.get("severity") or "info"
    if event_type in {
        "drive_unavailable", "scanner_target_failed", "scanner_stale_recovered",
        "scanner_seed_failed",
    }:
        category = "scanner"
        action = "Investigate the scanner failure before trusting source freshness."
    elif event_type in {"source_development_discovered", "source_changes_available"}:
        category = "source"
        action = "Review the upstream source in the Operations inbox."
    elif event_type in {"price_list_added", "price_list_changed"}:
        category = "market"
        action = "Review the price-list change and refresh the linked listing if approved."
    elif event_type in {"images_added", "file_added", "file_changed", "file_removed"}:
        category = "listing"
        action = "Review the listing document/media change."
    else:
        category = "operations"
        action = "Review this unresolved operational event."
    return {
        "priority": "high" if severity == "error" else "medium" if severity == "warning" else "low",
        "category": category,
        "action": action,
        "event_id": event.get("id"),
        "event_type": event_type,
        "dev_slug": event.get("dev_slug"),
        "summary": event.get("summary"),
    }


def _add_action(actions: list[dict], seen: set[tuple], action: dict) -> None:
    key = (action.get("category"), action.get("event_id"), action.get("dev_slug"), action.get("summary"))
    if key not in seen:
        seen.add(key)
        actions.append(action)


def daily_summary(*, report_date: str | date | None = None,
                  now: datetime | None = None) -> dict:
    """Build a deterministic, read-only daily scanner/action summary."""
    period = _period(report_date, now=now)
    start = _parse_timestamp(period["start"])
    end = _parse_timestamp(period["end"])
    assert start is not None and end is not None

    all_runs = _rows("SELECT * FROM scanner_runs ORDER BY id")
    runs = [
        row for row in all_runs
        if _in_period(row.get("created_at"), start, end)
        or _in_period(row.get("finished_at"), start, end)
        or (_in_period(row.get("updated_at"), start, end)
            and row.get("status") in {"queued", "running"})
    ]
    run_ids = [row["id"] for row in runs if row.get("id") is not None]
    targets = []
    if run_ids:
        placeholders = ",".join("?" for _ in run_ids)
        targets = _rows(
            f"SELECT * FROM scanner_run_targets WHERE run_id IN ({placeholders}) ORDER BY run_id, source_key",
            tuple(run_ids),
        )

    event_rows = _rows("SELECT * FROM change_events ORDER BY id")
    run_status = {
        row.get("id"): row.get("status")
        for row in all_runs
        if row.get("id") is not None
    }
    events = []
    for row in event_rows:
        if not _in_period(row.get("occurred_at"), start, end):
            continue
        row["details"] = _decode_details(row)
        event_run_id = row.get("run_id")
        row["run_status"] = run_status.get(event_run_id) if event_run_id else None
        # A killed/failed scanner can emit partial observations before it
        # stops.  Keep those rows for audit, but never present them as trusted
        # listing or market updates.
        row["trusted"] = not event_run_id or row["run_status"] == "succeeded"
        events.append(row)
    trusted_events = [row for row in events if row.get("trusted")]
    unverified_events = [row for row in events if not row.get("trusted")]

    attempts = _rows("SELECT * FROM drive_scan_attempts ORDER BY id")
    period_attempts = [row for row in attempts if _in_period(row.get("attempted_at"), start, end)]

    jobs = _rows("SELECT * FROM pipeline_jobs ORDER BY id")
    period_jobs = [
        row for row in jobs
        if _in_period(row.get("created_at"), start, end)
        or _in_period(row.get("finished_at"), start, end)
        or (_in_period(row.get("updated_at"), start, end)
            and row.get("status") in {"queued", "running"})
    ]

    memberships = db.list_source_memberships(source_kind="basetotal_drive", limit=10000)
    health_rows = _rows("SELECT source_health FROM drive_scan_state")
    links = _rows("SELECT * FROM webflow_development_links ORDER BY dev_slug, collection_kind")

    unresolved_events = [
        event for event in events
        if not event.get("acknowledged_at") and event.get("severity") in {"error", "warning"}
    ]
    operational_failure_types = {
        "drive_unavailable", "scanner_target_failed", "scanner_stale_recovered",
        "scanner_seed_failed", "scanner_target_filter_empty",
    }
    action_events = [
        event for event in unresolved_events
        if event.get("trusted") or event.get("event_type") in operational_failure_types
    ]
    actions: list[dict] = []
    seen_actions: set[tuple] = set()
    for event in action_events:
        _add_action(actions, seen_actions, _action_for_event(event))

    new_sources = [row for row in memberships if row.get("status") == "new_upstream"]
    for source in new_sources[:25]:
        _add_action(actions, seen_actions, {
            "priority": "medium",
            "category": "source",
            "action": "Map, add, or explicitly ignore this upstream development.",
            "source_key": source.get("source_key"),
            "observed_name": source.get("observed_name"),
        })

    for job in period_jobs:
        if job.get("status") in {"failed", "review_required"}:
            _add_action(actions, seen_actions, {
                "priority": "high" if job.get("status") == "failed" else "medium",
                "category": "job",
                "action": "Retry or review the pipeline job before publication.",
                "job_id": job.get("id"),
                "job_type": job.get("job_type"),
                "dev_slug": job.get("dev_slug"),
                "status": job.get("status"),
                "error": job.get("error"),
            })

    if not runs:
        _add_action(actions, seen_actions, {
            "priority": "high",
            "category": "scanner",
            "action": "Start or restore the tracked scanner; no run was recorded for this period.",
        })
    elif not any(row.get("status") == "succeeded" for row in runs):
        _add_action(actions, seen_actions, {
            "priority": "high",
            "category": "scanner",
            "action": "Investigate why the tracked scanner did not complete successfully.",
        })

    priority_order = {"high": 0, "medium": 1, "low": 2}
    actions.sort(key=lambda item: (priority_order.get(item.get("priority"), 9),
                                   str(item.get("category") or ""),
                                   str(item.get("event_id") or item.get("job_id") or "")))
    actions = actions[:100]

    attempt_by_status = _counts(row.get("snapshot_status") for row in period_attempts)
    event_by_type = _counts(row.get("event_type") for row in trusted_events)
    event_by_severity = _counts(row.get("severity") for row in trusted_events)
    event_by_source = _counts(row.get("source") for row in trusted_events)
    event_dev_slugs = sorted({row.get("dev_slug") for row in trusted_events if row.get("dev_slug")})
    construction_updates = sum(
        1 for row in trusted_events
        if row.get("event_type") in {"images_added", "file_changed"}
        and isinstance(row.get("details"), dict)
        and row["details"].get("fresh_tag") == "construction"
    )

    status = "healthy"
    if any(action.get("priority") == "high" for action in actions):
        status = "blocked"
    elif actions:
        status = "attention"

    return {
        "schema_version": SCHEMA_VERSION,
        "as_of": _iso(now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)),
        "period": period,
        "status": status,
        "headline": (
            f"{len(trusted_events)} trusted event(s), {len(unverified_events)} unverified event(s), "
            f"{sum(row.get('status') == 'succeeded' for row in runs)} "
            f"successful scanner run(s), {len(actions)} action(s)."
        ),
        "scanner": {
            **_run_summary(runs, targets),
            "drive_attempts": {
                "total": len(period_attempts),
                "by_snapshot_status": attempt_by_status,
                "failed": sum(row.get("snapshot_status") in {"failed", "unreachable"} for row in period_attempts),
            },
        },
        "listing_updates": {
            "events": len(trusted_events),
            "unverified_events": len(unverified_events),
            "by_type": event_by_type,
            "by_severity": event_by_severity,
            "by_source": event_by_source,
            "developments_affected": len(event_dev_slugs),
            "development_slugs": event_dev_slugs,
            "construction_updates": construction_updates,
            "price_list_updates": sum(
                event_by_type.get(event_type, 0)
                for event_type in ("price_list_added", "price_list_changed")
            ),
            "unresolved_attention": len(action_events),
        },
        "source": {
            "membership_total": len(memberships),
            "membership_by_status": _counts(row.get("status") for row in memberships),
            "new_upstream": len(new_sources),
            "health_by_status": _counts(row.get("source_health") for row in health_rows),
        },
        "jobs": {
            "created_or_updated": len(period_jobs),
            "by_status": _counts(row.get("status") for row in period_jobs),
            "by_type": _counts(row.get("job_type") for row in period_jobs),
            "active_now": sum(row.get("status") in {"queued", "running"} for row in jobs),
            "failed_or_review": sum(row.get("status") in {"failed", "review_required"} for row in period_jobs),
        },
        "webflow": {
            "links": len(links),
            "by_state": _counts(row.get("link_state") for row in links),
            "by_last_sync_status": _counts(row.get("last_sync_status") for row in links),
            "with_errors": sum(bool(row.get("last_error")) for row in links),
        },
        "actions": actions,
    }


def render_text(summary: dict) -> str:
    """Render the summary as compact operator-readable text."""
    lines = [
        f"MCP scanner summary — {summary['period']['date']} [{summary['status']}].",
        summary["headline"],
        "",
        "Scanner: "
        f"{summary['scanner']['successful']} succeeded, "
        f"{summary['scanner']['failed']} failed; "
        f"{summary['scanner']['totals']['files_added']} files added, "
        f"{summary['scanner']['totals']['files_changed']} changed, "
        f"{summary['scanner']['totals']['files_removed']} removed.",
        "Listing updates: "
        f"{summary['listing_updates']['price_list_updates']} price-list, "
        f"{summary['listing_updates']['construction_updates']} construction, "
        f"{summary['listing_updates']['developments_affected']} developments affected; "
        f"{summary['listing_updates']['unverified_events']} unverified event(s).",
        "Jobs: "
        f"{summary['jobs']['active_now']} active now, "
        f"{summary['jobs']['failed_or_review']} failed/review required in period.",
    ]
    if summary["actions"]:
        lines.extend(["", "Actions:"])
        for item in summary["actions"]:
            subject = item.get("summary") or item.get("observed_name") or item.get("action")
            lines.append(f"- [{item['priority']}] {item['action']} ({subject})")
    else:
        lines.extend(["", "Actions: none."])
    return "\n".join(lines)
