# -*- coding: utf-8 -*-
"""Durable job boundary for long-running catalog work."""
from __future__ import annotations

from . import db


def enqueue(job_type: str, dev_slug: str | None = None, *,
            requested_by: str | None = None, progress: dict | None = None,
            idempotency_key: str | None = None) -> dict:
    if job_type != "full_drive_audit":
        if not dev_slug:
            raise ValueError(f"{job_type} requires a development")
        dev = db.get_development(dev_slug)
        if not dev:
            raise ValueError(f"unknown development: {dev_slug}")
        lifecycle = dev.get("lifecycle_state") or "active"
        if lifecycle == "archived" and job_type not in {"archive_development"}:
            raise ValueError("archived developments cannot receive this job")
        if lifecycle == "quarantined" and job_type not in {"verify_mapping", "full_drive_audit"}:
            raise ValueError("quarantined developments require an explicit verification job")
        if job_type == "publish_listing":
            confirmation = (progress or {}).get("confirmation")
            prefix = (
                "refresh-brochure:" if (progress or {}).get("refresh_brochure") else
                "refresh-neighborhood:" if (progress or {}).get("refresh_neighborhood") else
                "refresh-overview:" if (progress or {}).get("refresh_overview") else
                "full-republish:" if (progress or {}).get("full_republish") else
                "publish-listing:"
            )
            if confirmation != f"{prefix}{dev_slug}":
                raise ValueError("listing publication confirmation is required")
        if job_type == "sync_wix_listing":
            from . import wix_service
            if (progress or {}).get("confirmation") != wix_service.confirmation_token(dev_slug):
                raise ValueError("Wix sync confirmation is required")
            blockers = wix_service.sync_blockers(dev_slug)
            if blockers:
                raise ValueError("Wix sync is blocked: " + "; ".join(blockers))
            active = db.get_active_job(job_type, dev_slug)
            if active:
                return active
    return db.enqueue_job(
        job_type, dev_slug, requested_by=requested_by, progress=progress,
        idempotency_key=idempotency_key,
    )


def claim(*, stale_after_seconds: int = 1800) -> dict | None:
    db.requeue_stale_jobs(stale_after_seconds)
    return db.claim_job()


def update(job_id: int, *, stage: str | None = None,
           progress: dict | None = None, error: str | None = None,
           status: str | None = None, message: str | None = None) -> bool:
    return db.update_job(
        job_id, stage=stage, progress=progress, error=error, status=status,
        message=message,
    )


def succeed(job_id: int, *, stage: str = "complete", progress: dict | None = None) -> bool:
    return update(job_id, stage=stage, progress=progress, status="succeeded")


def fail(job_id: int, error: str, *, stage: str = "failed",
         progress: dict | None = None) -> bool:
    return update(job_id, stage=stage, progress=progress, error=error, status="failed")


def review_required(job_id: int, summary: str, *, stage: str = "review_required",
                    progress: dict | None = None) -> bool:
    """Finish a job safely when an operator decision is required."""
    return update(
        job_id, stage=stage, progress=progress, error=summary,
        status="review_required", message=summary,
    )


def retry(job_id: int) -> bool:
    return db.retry_job(job_id)


def resume_review(job_id: int, *, progress: dict | None = None) -> bool:
    """Resume a job after the operator resolves its review checkpoint."""
    return db.resume_review_job(job_id, progress=progress)
