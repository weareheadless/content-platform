# -*- coding: utf-8 -*-
"""Durable job boundary for long-running catalog work."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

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


# A temporary all-provider outage must not fail a job permanently. Requeue the
# same job (same row, same idempotency key) after a growing delay, then fail
# visibly once the outage outlasts the budget.
PROVIDER_RETRY_DELAYS = (600, 1800, 7200, 21600)
MAX_PROVIDER_RETRIES = len(PROVIDER_RETRY_DELAYS)


_EMPTY_WIX_COPY_ERROR = (
    "Original Wix writer returned empty copy; refusing a shallow replacement"
)


def is_provider_unavailable(exc: BaseException) -> bool:
    """True when the error is transient and the job should be deferred.

    That covers a model-provider outage, any exception explicitly marked
    `retryable=True`, and the original Wix writer returning empty copy (the model
    answered nothing, not a content defect to fail permanently).
    """
    from . import (extractor, listing_review, llm_chain, location_review,
                   read_write_check, wix_content)

    if bool(getattr(exc, "retryable", False)):
        return True
    if isinstance(exc, wix_content.WixContentError):
        return _EMPTY_WIX_COPY_ERROR in str(exc)
    return isinstance(
        exc,
        (
            listing_review.ReviewUnavailable,
            llm_chain.LLMUnavailable,
            read_write_check.ReadWriteCheckUnavailable,
            location_review.ProviderUnavailable,
            extractor.ProviderUnavailable,
        ),
    )


def defer_provider_unavailable(job: dict, exc: BaseException) -> dict:
    """Record a provider outage on `job`, requeue it with backoff, or fail it.

    The same job row is returned to `queued` with `available_at` in the future,
    keeping the completion guards (idempotency key and active-job uniqueness)
    intact. The attempt count and last provider error live in job progress.
    After `MAX_PROVIDER_RETRIES` retries the job fails with an error that says
    how many retries were spent.
    """
    progress = db._decode_json(job.get("progress_json")) or {}
    if not isinstance(progress, dict):
        progress = {}
    prior = progress.get("provider_retry")
    prior_attempts = int(prior.get("attempts") or 0) if isinstance(prior, dict) else 0
    error = str(exc)[:1000]
    if prior_attempts >= MAX_PROVIDER_RETRIES:
        progress["provider_retry"] = {
            "attempts": prior_attempts,
            "last_error": error[:500],
            "exhausted": True,
        }
        progress["stage"] = "failed"
        message = f"provider unavailable after {prior_attempts} retries: {error}"[:1000]
        update(job["id"], stage="failed", progress=progress, error=message,
               status="failed", message=message)
        return {
            "id": job["id"], "status": "failed", "error": message,
            "progress": progress, "retries": prior_attempts,
        }
    attempt = prior_attempts + 1
    delay = PROVIDER_RETRY_DELAYS[prior_attempts]
    available_at = (
        datetime.now(timezone.utc) + timedelta(seconds=delay)
    ).isoformat()
    progress["provider_retry"] = {
        "attempts": attempt,
        "last_error": error[:500],
        "delay_seconds": delay,
        "next_attempt_at": available_at,
    }
    progress["stage"] = "provider_unavailable"
    message = (f"provider unavailable; retry {attempt}/{MAX_PROVIDER_RETRIES} "
               f"scheduled in {delay}s: {error[:300]}")
    deferred = db.defer_job(
        job["id"], delay_seconds=delay, progress=progress, error=error[:500],
        stage="provider_unavailable", message=message,
    )
    if deferred is None:
        # The row is no longer running (e.g. cancelled while executing); do not
        # resurrect it or hide the provider error.
        return {"id": job["id"], "status": "failed", "error": message,
                "progress": progress, "retries": prior_attempts}
    return {
        "id": job["id"], "status": "queued", "error": error,
        "progress": progress, "retries": attempt, "delay_seconds": delay,
        "available_at": deferred.get("available_at"),
    }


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
