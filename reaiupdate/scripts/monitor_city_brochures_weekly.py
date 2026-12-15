#!/usr/bin/env python3
"""Alert when the scheduled city-brochure run or its outputs are stale."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata


REPO_ROOT = Path(__file__).resolve().parents[1]
# The repository root (the parent of this package) must be importable for the
# `reaiupdate.*` imports below. The scheduled wrapper sets PYTHONPATH to the
# checkout directory, which already satisfies this; this keeps direct runs and
# tests working from any cwd.
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))
DEFAULT_SUMMARY = REPO_ROOT / "data" / "city_brochure_weekly_run.json"
DEFAULT_LOG_DIR = REPO_ROOT / "data" / "logs"
DEFAULT_MAX_AGE_HOURS = 180
# The scheduled wrapper holds this lock across its whole chain. The city-guide
# lane now allows one bounded regeneration per city, and the measured worst
# English guide attempt on 2026-12-07 was 816s (13.6 min); two attempts across
# nine cities can therefore reach ~4h on the guides alone, before research.
# 6h keeps the stuck-run alarm clear of that measured bound while still
# catching a genuinely stuck wrapper.
DEFAULT_MAX_RUN_HOURS = 6

PER_CITY_RECOVERY_RE = re.compile(r"^(?P<slug>.+)_recovery_(?P<date>\d{8})\.json$")


def _timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _status_label(value: Any, *, missing: str = "no status") -> str:
    """Render a report status safely, even when it is not a string."""
    if value is None or value == "":
        return missing
    return value if isinstance(value, str) else str(value)


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        return {"_read_error": "summary could not be read as valid JSON"}
    return value if isinstance(value, dict) else {"_read_error": "summary is not an object"}


def _city_token(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")


def _scheduling_week(value: datetime) -> tuple[int, int]:
    iso = value.isocalendar()
    return iso.year, iso.week


def _positive_count(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _per_city_recovery_row(
    report: dict,
    failed_row: dict,
    *,
    filename_slug: str,
    filename_date: datetime,
    scheduled_week: tuple[int, int],
    baseline: datetime,
    recovery_started: datetime | None,
    recovery_completed: datetime | None,
) -> dict | None:
    """Return the grounded result of a valid same-week per-city recovery."""
    if not report or report.get("_read_error"):
        return None
    if report.get("completed") is not True or report.get("completion_status") != "success":
        return None
    if report.get("run_error") or any(report.get(key) for key in ("failed", "blocked", "not_started")):
        return None
    if recovery_completed is None or recovery_started is not None and recovery_started < baseline:
        return None
    if recovery_completed <= baseline:
        return None
    if _scheduling_week(recovery_completed) != scheduled_week:
        return None
    if _scheduling_week(filename_date) != scheduled_week:
        return None
    report_rows = [row for row in report.get("results") or [] if isinstance(row, dict)]
    if len(report_rows) != 1:
        return None
    row = report_rows[0]
    failed_slug = _city_token(failed_row.get("slug") or failed_row.get("city"))
    if not failed_slug or _city_token(filename_slug) != failed_slug:
        return None
    if _city_token(row.get("slug") or row.get("city")) != failed_slug:
        return None
    if _city_token(row.get("city") or row.get("slug")) != failed_slug:
        return None
    if row.get("status") not in {"succeeded", "published"}:
        return None
    if str(row.get("research_status") or "").strip().casefold() != "grounded":
        return None
    if "research_grounding_source_count" in row:
        if not _positive_count(row.get("research_grounding_source_count")):
            return None
    elif not _positive_count(row.get("research_source_count")):
        return None
    if row.get("publication_ready") is False:
        return None
    if "refresh_exit_code" in row and row.get("refresh_exit_code") != 0:
        return None
    freshness = row.get("freshness")
    if isinstance(freshness, dict) and freshness.get("listing_gate_passed") is False:
        return None
    return row


def _merge_per_city_recoveries(summary_path: Path, summary: dict) -> dict:
    """Reconcile failed cities with durable `<slug>_recovery_YYYYMMDD.json` runs.

    A targeted rerun after the weekly summary can leave a newer per-city report
    under the data directory instead of replacing the weekly summary. Accept it
    only when it is the same city, reports grounded research, falls in the same
    scheduling week, and completed after the weekly run. Other failures remain
    untouched so they still alert.
    """
    raw_results = summary.get("results")
    if not isinstance(raw_results, list):
        return summary
    results = [dict(row) if isinstance(row, dict) else row for row in raw_results]
    failed_indices = [
        index for index, row in enumerate(results)
        if isinstance(row, dict) and row.get("status") in {"failed", "blocked"}
    ]
    if not failed_indices:
        return summary
    summary_started = _timestamp(summary.get("started_at"))
    summary_completed = _timestamp(summary.get("completed_at"))
    scheduled_at = summary_started or summary_completed
    if scheduled_at is None:
        return summary
    scheduled_week = _scheduling_week(scheduled_at)

    best: dict[int, tuple[datetime, Path, dict]] = {}
    for candidate in sorted(summary_path.parent.glob("*_recovery_*.json")):
        match = PER_CITY_RECOVERY_RE.match(candidate.name)
        if not match:
            continue
        try:
            filename_date = datetime.strptime(match.group("date"), "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        report = _read_json(candidate)
        if not report:
            continue
        recovery_started = _timestamp(report.get("started_at"))
        recovery_completed = _timestamp(report.get("completed_at"))
        for index in failed_indices:
            failed_row = results[index]
            baseline = max(
                value for value in (
                    summary_started,
                    summary_completed,
                    _timestamp(failed_row.get("completed_at")),
                ) if value is not None
            )
            row = _per_city_recovery_row(
                report,
                failed_row,
                filename_slug=match.group("slug"),
                filename_date=filename_date,
                scheduled_week=scheduled_week,
                baseline=baseline,
                recovery_started=recovery_started,
                recovery_completed=recovery_completed,
            )
            if row is None:
                continue
            current = best.get(index)
            if current is None or recovery_completed > current[0]:
                best[index] = (recovery_completed, candidate, row)

    if not best:
        return summary
    used_recoveries = []
    for index, (_completed, candidate, row) in sorted(best.items()):
        results[index] = row
        used_recoveries.append(str(candidate))

    reconciled = dict(summary)
    reconciled["results"] = results
    reconciled["cities_processed"] = sum(
        1 for row in results if isinstance(row, dict) and row.get("started_at")
    ) or len([row for row in results if isinstance(row, dict)])
    reconciled["failed"] = [
        row for row in results if isinstance(row, dict) and row.get("status") == "failed"
    ]
    reconciled["blocked"] = [
        row for row in results if isinstance(row, dict) and row.get("status") == "blocked"
    ]
    reconciled["not_started"] = [
        row for row in results if isinstance(row, dict) and row.get("status") == "not_started"
    ]
    reconciled["wix_city_guide_sync_failed"] = [
        row for row in results
        if isinstance(row, dict)
        and (row.get("wix_city_guide_sync") or {}).get("status") in {"failed", "ambiguous"}
    ]
    reconciled["wix_city_guide_sync_skipped"] = [
        row for row in results
        if isinstance(row, dict)
        and (row.get("wix_city_guide_sync") or {}).get("status") == "skipped_not_found"
    ]
    reconciled["status_counts"] = {
        status: sum(
            1 for row in results if isinstance(row, dict) and row.get("status") == status
        )
        for status in ("published", "succeeded", "blocked", "failed", "not_started")
    }
    if summary.get("run_error"):
        reconciled["completion_status"] = "failed"
    elif (reconciled["failed"] or reconciled["blocked"] or reconciled["not_started"]
          or reconciled["wix_city_guide_sync_failed"]):
        reconciled["completion_status"] = "partial"
    else:
        reconciled["completion_status"] = "success"
    reconciled["reconciled_recovery_summaries"] = used_recoveries
    return reconciled


def _merge_completed_recoveries(summary_path: Path, summary: dict) -> dict:
    """Reconcile a failed or interrupted attempt with same-root recovery runs.

    The weekly wrapper can be interrupted after publishing several cities, and a
    city can fail for a transient reason and be republished by a targeted rerun
    (which writes `city_brochure_recovery_*.json` rather than overwriting the
    weekly summary). Keep the original summary file immutable, but let health
    checks combine those completed city outcomes instead of reporting recovered
    cities as failed or never started.
    """
    summary = _merge_per_city_recoveries(summary_path, summary)
    prior_recoveries = list(summary.get("reconciled_recovery_summaries") or [])
    expected = [
        str(row.get("city") or row.get("slug") or "").strip()
        for row in summary.get("results") or [] if isinstance(row, dict)
    ]
    if not expected:
        return summary
    run_started = _timestamp(summary.get("started_at"))
    latest_by_city: dict[str, dict] = {}
    for row in summary.get("results") or []:
        if isinstance(row, dict):
            name = str(row.get("city") or row.get("slug") or "").strip()
            if name:
                latest_by_city[name.casefold()] = dict(row)

    used_recoveries = []
    for candidate in sorted(summary_path.parent.glob("city_brochure_recovery_*.json")):
        recovery = _read_json(candidate)
        if not recovery or recovery.get("completed") is not True:
            continue
        recovery_started = _timestamp(recovery.get("started_at"))
        if run_started and recovery_started and recovery_started < run_started:
            continue
        used_recoveries.append(str(candidate))
        for row in recovery.get("results") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("city") or row.get("slug") or "").strip()
            if not name:
                continue
            old = latest_by_city.get(name.casefold())
            old_at = _timestamp(old.get("completed_at")) if old else None
            new_at = _timestamp(row.get("completed_at"))
            if old is None or (new_at and (old_at is None or new_at >= old_at)):
                latest_by_city[name.casefold()] = dict(row)

    if not used_recoveries:
        return summary
    results = [latest_by_city.get(name.casefold()) for name in expected]
    if any(row is None or row.get("status") in {"running", "not_started"} for row in results):
        return summary
    reconciled = dict(summary)
    reconciled["results"] = results
    reconciled["completed"] = True
    reconciled["completed_at"] = max(
        (str(row.get("completed_at") or "") for row in results if row), default="",
    ) or summary.get("completed_at")
    reconciled["cities_processed"] = len(results)
    reconciled["failed"] = [row for row in results if row.get("status") == "failed"]
    reconciled["blocked"] = [row for row in results if row.get("status") == "blocked"]
    reconciled["wix_city_guide_sync_failed"] = [
        row for row in results
        if (row.get("wix_city_guide_sync") or {}).get("status")
        in {"failed", "ambiguous"}
    ]
    reconciled["wix_city_guide_sync_skipped"] = [
        row for row in results
        if (row.get("wix_city_guide_sync") or {}).get("status") == "skipped_not_found"
    ]
    reconciled["not_started"] = []
    reconciled["status_counts"] = {
        status: sum(1 for row in results if row.get("status") == status)
        for status in ("published", "succeeded", "blocked", "failed", "not_started")
    }
    reconciled["completion_status"] = (
        "partial" if (reconciled["failed"] or reconciled["blocked"]
                      or reconciled["wix_city_guide_sync_failed"]) else "success"
    )
    reconciled["reconciled_recovery_summaries"] = prior_recoveries + [
        path for path in used_recoveries if path not in prior_recoveries
    ]
    reconciled["reconciled_from_interrupted_attempt"] = summary.get("completed") is not True
    return reconciled


def _weekly_lock_held(path: Path) -> bool:
    """Probe the weekly wrapper's flock without waiting or disturbing it."""
    if not path.exists():
        return False
    try:
        with path.open("a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def _age_hours(epoch_seconds: float | None, now: datetime) -> float | None:
    """Age in hours, rejecting a missing or future timestamp.

    A future timestamp is not a usable age: trusting it would keep a run in
    ``in_progress`` until the clock caught up, so it is treated as unknown.
    """
    if epoch_seconds is None:
        return None
    age = (now.timestamp() - epoch_seconds) / 3600
    return age if age >= 0 else None


def _lock_age_hours(path: Path, now: datetime) -> float | None:
    """Run age from the lock file itself when the summary has no usable start.

    The wrapper opens the lock with a truncating redirect when it starts, so the
    file's mtime approximates the run start. Returns None when it cannot be read
    or lies in the future, so the caller can fall back or alert instead of
    reporting progress forever.
    """
    try:
        modified = path.stat().st_mtime
    except OSError:
        return None
    return _age_hours(modified, now)


def inspect_health(
    summary_path: Path = DEFAULT_SUMMARY,
    *,
    lock_path: Path | None = None,
    now: datetime | None = None,
    max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
    max_run_hours: int = DEFAULT_MAX_RUN_HOURS,
) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    lock_path = lock_path or DEFAULT_LOG_DIR / "city_brochures_weekly.lock"
    summary = _read_json(summary_path)
    if summary is None:
        issues = ["weekly run summary is missing"]
        return {"status": "alert", "checked_at": now.isoformat(),
                "summary_path": str(summary_path), "issues": issues,
                "summary": None}

    if summary.get("_read_error"):
        return {"status": "alert", "checked_at": now.isoformat(),
                "summary_path": str(summary_path),
                "issues": [summary["_read_error"]], "summary": summary}

    summary = _merge_completed_recoveries(summary_path, summary)

    lock_held = _weekly_lock_held(lock_path)
    started = _timestamp(summary.get("started_at"))
    run_age_hours = _age_hours(started.timestamp(), now) if started else None
    # The scheduled wrapper holds this lock across its whole chain, not only the
    # research step: it finishes the research summary, then runs the Wix guides
    # under the same lock. A held lock is therefore an active wrapper even when
    # the summary already says `completed`, and the guide report may legitimately
    # be absent or mid-write. Report progress inside the runtime limit; a lock
    # held past it is a stuck wrapper and still alerts.
    if lock_held:
        # Prefer the lock file's own age: it is stamped when this wrapper starts,
        # before the research summary is rewritten, so it is the reliable run age
        # while the wrapper waits for the market-data lock and the only summary on
        # disk is the previous week's. Fall back to the summary age when the lock
        # has no usable mtime; if neither is usable, alert rather than report
        # progress forever.
        lock_age_hours = _lock_age_hours(lock_path, now)
        age_hours = lock_age_hours if lock_age_hours is not None else run_age_hours
        if age_hours is None:
            return {
                "status": "alert", "checked_at": now.isoformat(),
                "summary_path": str(summary_path), "lock_held": True,
                "run_age_hours": None,
                "issues": ["weekly run holds its lock but has no usable start time"],
                "summary": summary,
            }
        if age_hours <= max_run_hours:
            return {
                "status": "in_progress", "checked_at": now.isoformat(),
                "summary_path": str(summary_path), "lock_held": True,
                "run_age_hours": round(age_hours, 2),
                "issues": [], "summary": summary,
            }
        return {
            "status": "alert", "checked_at": now.isoformat(),
            "summary_path": str(summary_path), "lock_held": True,
            "run_age_hours": round(age_hours, 2),
            "issues": [f"weekly run has held its lock for {age_hours:.1f} hours"],
            "summary": summary,
        }

    issues: list[str] = []
    if summary.get("completed") is not True:
        issues.append("latest weekly run is incomplete and holds no active lock")
    elif summary.get("completion_status") != "success":
        issues.append(f"latest weekly run status is {summary.get('completion_status') or 'unknown'}")

    completed = _timestamp(summary.get("completed_at"))
    if completed is None:
        issues.append("latest weekly run has no valid completion timestamp")
    else:
        age_hours = (now - completed).total_seconds() / 3600
        if age_hours > max_age_hours:
            issues.append(
                f"latest completed weekly run is {age_hours:.1f} hours old "
                f"(limit {max_age_hours})"
            )
        elif age_hours < -1:
            issues.append("latest weekly run completion timestamp is in the future")

    for row in summary.get("results") or []:
        if not isinstance(row, dict):
            continue
        status = row.get("status")
        city_name = str(row.get("city") or row.get("slug") or "Unknown city")
        freshness = row.get("freshness") or {}
        if status in {"blocked", "failed", "not_started", "running"}:
            detail = str(row.get("error") or "").strip()
            stale_count = int(freshness.get("listing_rejected_freshness_expired") or 0)
            if stale_count:
                detail = (detail + "; " if detail else "") + f"{stale_count} listings rejected as stale"
            issues.append(f"{city_name}: {status}" + (f" ({detail})" if detail else ""))
        wix_guide = row.get("wix_city_guide_sync") or {}
        if wix_guide.get("status") in {"failed", "ambiguous"}:
            detail = str(wix_guide.get("error") or wix_guide.get("status"))
            issues.append(
                f"{city_name}: Wix City Guide sync {wix_guide.get('status')} ({detail})"
            )
        if status not in {"published", "succeeded"}:
            continue
        package_value = str(row.get("package_path") or "").strip()
        if not package_value:
            issues.append(f"{city_name}: successful run has no package path")
            continue
        package_path = Path(package_value)
        if not package_path.is_absolute():
            package_path = REPO_ROOT / package_path
        try:
            output_age_hours = (now.timestamp() - package_path.stat().st_mtime) / 3600
        except OSError:
            issues.append(f"{row.get('city') or row.get('slug')}: successful package output is missing")
            continue
        if output_age_hours > max_age_hours:
            issues.append(
                f"{row.get('city') or row.get('slug')}: package output is "
                f"{output_age_hours:.1f} hours old"
            )
        elif output_age_hours < -1:
            issues.append(f"{city_name}: package output timestamp is in the future")
        if (summary.get("publication_mode") == "live_locales"
                and not (row.get("city_page_staging") or {}).get("published_item")):
            issues.append(f"{row.get('city') or row.get('slug')}: live publish was not verified")

    # The scheduled wrapper runs the required Wix guides (EN + ES)
    # independently of Webflow listing gates; regional results have no Webflow
    # city row. The guide report is the only evidence the guides were refreshed,
    # so an absent, unreadable, stale, failed or per-city incomplete report must
    # every time surface a concrete reason — never be silently accepted.
    from reaiupdate.webflow.wix_city_guides import REQUIRED_CITIES, _city_key
    guide_path = summary_path.parent / "wix_city_guides_weekly_run.json"
    guide_report = _read_json(guide_path)
    if guide_report is None:
        issues.append("Wix City Guides: weekly report is missing")
    elif guide_report.get("_read_error"):
        issues.append(
            f"Wix City Guides: weekly report is unreadable ({guide_report['_read_error']})"
        )
    else:
        raw_results = guide_report.get("results")
        if isinstance(raw_results, list):
            rows = [row for row in raw_results if isinstance(row, dict)]
        else:
            # `results` present but the wrong shape (number, object, string) is
            # malformed, not an empty report: say so instead of crashing on it.
            issues.append("Wix City Guides: weekly report has no usable results list")
            rows = []
        if [str(row.get("city") or "") for row in rows] != list(REQUIRED_CITIES):
            issues.append("Wix City Guides: weekly report does not cover the exact required cities")
        if guide_report.get("completion_status") != "success":
            issues.append(
                "Wix City Guides: weekly report status is "
                f"{guide_report.get('completion_status') or 'unknown'}"
            )
        completed = _timestamp(guide_report.get("completed_at"))
        if (not completed or not -3600 <= (now - completed).total_seconds() <= max_age_hours * 3600
                or guide_report.get("mode") != "apply"):
            issues.append("Wix City Guides: no current completed apply report")
        # A prior week's report can still sit inside the age window on Monday
        # morning (last week's run was ~168h ago) and look current even though
        # this week's wrapper died after the research step. The report must not
        # predate the current run: compare against the research summary's start,
        # falling back to its completion timestamp when the start is unusable.
        run_started = (_timestamp(summary.get("started_at"))
                       or _timestamp(summary.get("completed_at")))
        if completed and run_started and completed < run_started:
            issues.append(
                "Wix City Guides: weekly report predates the current run "
                f"(guide {guide_report.get('completed_at')}, "
                f"run {summary.get('started_at') or summary.get('completed_at')})"
            )
        by_city = {_city_key(row.get("city")): row for row in rows if row.get("city")}
        for city in REQUIRED_CITIES:
            row = by_city.get(_city_key(city))
            if row is None:
                issues.append(f"{city}: missing from the Wix City Guide report")
                continue
            status = row.get("status")
            # A dict/list status cannot be hashed for set membership; only a
            # string can name a known state, anything else is surfaced safely.
            if not isinstance(status, str) or status not in {"updated", "unchanged"}:
                detail = str(row.get("error") or "").strip()
                issues.append(
                    f"{city}: Wix City Guide {_status_label(status)}"
                    + (f" ({detail})" if detail else "")
                )
            elif row.get("verified") is not True:
                issues.append(f"{city}: Wix City Guide was written but not verified")
            spanish = row.get("spanish")
            if isinstance(spanish, dict):
                spanish_status = spanish.get("status")
                spanish_detail = str(spanish.get("error") or "").strip()
            elif spanish is None:
                spanish_status, spanish_detail = None, ""
            else:
                # A number, list or string here is malformed Spanish evidence.
                spanish_status, spanish_detail = "malformed", ""
            if not isinstance(spanish_status, str) or spanish_status not in {"updated", "unchanged"}:
                issues.append(
                    f"{city}: Wix City Guide Spanish {_status_label(spanish_status, missing='missing')}"
                    + (f" ({spanish_detail})" if spanish_detail else "")
                )

    # The public homepage renders HOME_CITIES straight from these package files
    # and hides a city's shortlist once its package passes the desk's freshness
    # window. A city that is absent from the weekly selection, or whose run
    # failed, therefore goes silently blank on the homepage.
    from reaiupdate.webflow.home_market_desk import HOME_CITIES, MAX_BRIEF_AGE_DAYS
    selected_slugs = {
        str(row.get("slug") or "")
        for row in summary.get("results") or []
        if isinstance(row, dict)
    }
    # A targeted rerun writes `city_brochure_recovery_*.json` instead of
    # overwriting the weekly summary, so count recoveries completed after it.
    main_completed = _timestamp(summary.get("completed_at"))
    for recovery_path in sorted(summary_path.parent.glob("city_brochure_recovery_*.json")):
        recovery = _read_json(recovery_path)
        if not recovery or recovery.get("completed") is not True:
            continue
        recovery_completed = _timestamp(recovery.get("completed_at"))
        if main_completed and recovery_completed and recovery_completed < main_completed:
            continue
        for row in recovery.get("results") or []:
            if isinstance(row, dict) and row.get("slug"):
                selected_slugs.add(str(row["slug"]))
    for name, slug in HOME_CITIES:
        if slug not in selected_slugs:
            issues.append(f"{name}: homepage city is missing from the weekly run selection")
        package = _read_json(summary_path.parent / f"{slug}_city_brochure_package.json")
        if package is None:
            issues.append(f"{name}: homepage city package is missing")
            continue
        as_of = _timestamp(package.get("as_of"))
        if as_of is None:
            issues.append(f"{name}: homepage city package has no valid as_of timestamp")
            continue
        age_days = (now - as_of).total_seconds() / 86400
        if age_days > MAX_BRIEF_AGE_DAYS:
            issues.append(
                f"{name}: homepage city brief is {age_days:.1f} days old "
                f"(limit {MAX_BRIEF_AGE_DAYS}); its shortlist is hidden"
            )

    return {
        "status": "alert" if issues else "healthy",
        "checked_at": now.isoformat(),
        "summary_path": str(summary_path),
        "lock_held": lock_held,
        "issues": issues,
        "summary": summary,
        "wix_city_guides": guide_report,
    }


def _alert_signature(report: dict) -> str:
    summary = report.get("summary") or {}
    stable_issues = [
        re.sub(r"\d+(?:\.\d+)? hours(?: old)?(?: \([^)]*\))?", "<duration>", str(issue))
        for issue in (report.get("issues") or [])
    ]
    payload = {
        "run_generated_at": summary.get("generated_at"),
        "completion_status": summary.get("completion_status"),
        "issues": stable_issues,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _send_email(subject: str, message: str) -> bool:
    required = ("BREVO_SENDER_EMAIL", "BREVO_SMTP_USER", "BREVO_SMTP_PASS", "RECIPIENT_EMAIL")
    if not all(os.getenv(name) for name in required):
        print("city-brochure monitor: alert email is not configured", file=sys.stderr)
        return False
    try:
        from lib.send_email import send_email
        send_email(subject, message)
    except (Exception, SystemExit) as exc:
        print(f"city-brochure monitor: alert email failed ({type(exc).__name__})", file=sys.stderr)
        return False
    return True


def deliver_alert(report: dict, state_path: Path) -> bool:
    signature = _alert_signature(report)
    try:
        previous = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        previous = {}
    if previous.get("last_alert_signature") == signature:
        report["alert_delivery"] = "already_sent_for_this_failure"
        return True

    summary = report.get("summary") or {}
    subject = "Casamigo city brochure refresh needs attention"
    message = "\n".join([
        "The automated weekly City brochure pipeline is stale or incomplete.",
        f"Status: {report.get('status')}",
        f"Run started: {summary.get('started_at') or 'unknown'}",
        f"Run completed: {summary.get('completed_at') or 'unknown'}",
        "Issues:",
        *[f"- {issue}" for issue in report.get("issues") or []],
        f"Run summary: {report.get('summary_path')}",
    ])
    if not _send_email(subject, message):
        report["alert_delivery"] = "failed"
        return False

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"last_alert_signature": signature,
                    "alerted_at": datetime.now(timezone.utc).isoformat()}, indent=2) + "\n",
        encoding="utf-8",
    )
    report["alert_delivery"] = "sent"
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOG_DIR / "city_brochures_weekly.lock")
    parser.add_argument("--alert-state", type=Path, default=DEFAULT_LOG_DIR / "city_brochure_alert_state.json")
    parser.add_argument("--max-age-hours", type=int, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument("--max-run-hours", type=int, default=DEFAULT_MAX_RUN_HOURS)
    args = parser.parse_args(argv)
    report = inspect_health(
        args.summary, lock_path=args.lock,
        max_age_hours=args.max_age_hours, max_run_hours=args.max_run_hours,
    )
    if report["status"] == "alert":
        delivery_ok = deliver_alert(report, args.alert_state)
        if not delivery_ok:
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
            return 2
    elif report["status"] == "healthy":
        # Let the next recurrence of the same failure generate a fresh alert.
        try:
            args.alert_state.write_text("{}\n", encoding="utf-8")
        except OSError:
            pass
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
