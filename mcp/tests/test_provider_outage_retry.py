# -*- coding: utf-8 -*-
"""A temporary all-provider outage requeues the same job with backoff.

Measured failure: job 1538 (publish_listing portofino-28) ended `failed` with
"no provider answered the copy review: every provider in the chain refused"
(commandcode 429 out of credit, openrouter 402, opencode momentarily down).
The provider chain rotates, so a temporary all-provider outage must delay the
same job instead of failing it permanently.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from mcp_server import (config, db, extractor, job_service, listing_review,
                        llm_chain, location_review, wix_content)

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_outage", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)


def _progress(job: dict) -> dict:
    raw = job.get("progress_json")
    return json.loads(raw) if raw else {}


class ProviderOutageRetryTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        patch = mock.patch.object(config, "CATALOG_DB", self.db_path)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(lambda: self.db_path.unlink(missing_ok=True))
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()

    def _make_ready(self, job_id: int) -> None:
        """Simulate the backoff delay elapsing for one deferred job."""
        with db.transaction() as conn:
            conn.execute(
                "UPDATE pipeline_jobs SET available_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", job_id),
            )

    def test_provider_error_types_are_recognised(self):
        for error in (
            listing_review.ReviewUnavailable("no provider answered"),
            llm_chain.LLMUnavailable("every provider refused"),
            location_review.ProviderUnavailable("no vision provider"),
            extractor.ProviderUnavailable("no provider answered"),
        ):
            self.assertTrue(job_service.is_provider_unavailable(error), type(error))
        self.assertFalse(job_service.is_provider_unavailable(ValueError("bad data")))

    def test_provider_outage_requeues_same_job_with_delay(self):
        job = job_service.enqueue("full_drive_audit", requested_by="test")
        with mock.patch.object(
                run_catalog_jobs, "execute",
                side_effect=listing_review.ReviewUnavailable(
                    "no provider answered the copy review: every provider refused")):
            result = run_catalog_jobs.run_once()

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["id"], job["id"])
        self.assertEqual(result["retries"], 1)
        self.assertEqual(result["delay_seconds"], 600)
        stored = db.get_job(job["id"])
        self.assertEqual(stored["status"], "queued")
        self.assertEqual(stored["stage"], "provider_unavailable")
        self.assertIn("no provider answered", stored["error"])
        self.assertIsNone(stored["finished_at"])
        # Same job row, not a new job.
        self.assertEqual(len(db.list_jobs(limit=20)), 1)
        # available_at is about ten minutes in the future.
        available = datetime.fromisoformat(stored["available_at"])
        expected = datetime.now(timezone.utc) + timedelta(seconds=600)
        self.assertLess(abs((available - expected).total_seconds()), 30)
        progress = _progress(stored)
        self.assertEqual(progress["provider_retry"]["attempts"], 1)
        self.assertIn("no provider answered",
                      progress["provider_retry"]["last_error"])

    def test_deferred_job_is_not_claimed_until_delay_elapses(self):
        first = job_service.enqueue("full_drive_audit", requested_by="test")
        second = job_service.enqueue("full_drive_audit", requested_by="test")
        with mock.patch.object(
                run_catalog_jobs, "execute",
                side_effect=llm_chain.LLMUnavailable("all refused")):
            run_catalog_jobs.run_once()
        self.assertEqual(db.get_job(first["id"])["status"], "queued")
        # The future-dated job is skipped; the other queued job is claimed.
        claimed = job_service.claim()
        self.assertEqual(claimed["id"], second["id"])
        # Even with no other work, a deferred job is never claimed early.
        self._make_ready(second["id"])
        db.update_job(second["id"], status="succeeded")
        self.assertIsNone(job_service.claim())
        self._make_ready(first["id"])
        reclaimed = job_service.claim()
        self.assertEqual(reclaimed["id"], first["id"])
        self.assertEqual(reclaimed["attempts"], 2)

    def test_backoff_grows_then_fails_with_clear_message(self):
        job = job_service.enqueue("full_drive_audit", requested_by="test")
        delays = []
        with mock.patch.object(
                run_catalog_jobs, "execute",
                side_effect=listing_review.ReviewUnavailable("every provider refused")):
            for attempt in range(1, job_service.MAX_PROVIDER_RETRIES + 1):
                self._make_ready(job["id"])
                result = run_catalog_jobs.run_once()
                self.assertEqual(result["status"], "queued")
                stored = db.get_job(job["id"])
                progress = _progress(stored)
                self.assertEqual(
                    progress["provider_retry"]["attempts"], attempt)
                delays.append(progress["provider_retry"]["delay_seconds"])
                self.assertEqual(stored["status"], "queued")
            delays_expected = list(job_service.PROVIDER_RETRY_DELAYS)
            self.assertEqual(delays, delays_expected)
            self.assertEqual(delays_expected, [600, 1800, 7200, 21600])

            # The next outage outlasts the retry budget and fails the job.
            self._make_ready(job["id"])
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "failed")
        stored = db.get_job(job["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertIn("provider unavailable after 4 retries", stored["error"])
        self.assertIn("every provider refused", stored["error"])
        progress = _progress(stored)
        self.assertTrue(progress["provider_retry"]["exhausted"])
        # A failed job is not silently requeued; no duplicate job exists.
        self.assertEqual(len(db.list_jobs(limit=20)), 1)
        self.assertIsNone(job_service.claim())

    def test_deferred_job_still_holds_its_idempotency_guard(self):
        job = job_service.enqueue(
            "full_drive_audit", requested_by="test",
            idempotency_key="provider-outage-guard",
        )
        with mock.patch.object(
                run_catalog_jobs, "execute",
                side_effect=location_review.ProviderUnavailable("all refused")):
            run_catalog_jobs.run_once()
        self.assertEqual(db.get_job(job["id"])["status"], "queued")
        duplicate = job_service.enqueue(
            "full_drive_audit", requested_by="test",
            idempotency_key="provider-outage-guard",
        )
        self.assertEqual(duplicate["id"], job["id"])
        self.assertEqual(len(db.list_jobs(limit=20)), 1)

    def test_non_provider_error_fails_job_as_before(self):
        job = job_service.enqueue("full_drive_audit", requested_by="test")
        with mock.patch.object(
                run_catalog_jobs, "execute",
                side_effect=ValueError("bad source data")):
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "failed")
        stored = db.get_job(job["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["error"], "bad source data")
        self.assertIsNone(stored["available_at"])
        self.assertNotIn("provider_retry", _progress(stored))

    def test_an_exception_marked_retryable_is_deferred_with_the_same_backoff(self):
        class RetryableFailure(RuntimeError):
            retryable = True

        job = job_service.enqueue("full_drive_audit", requested_by="test")
        with mock.patch.object(
                run_catalog_jobs, "execute",
                side_effect=RetryableFailure("dispute budget exhausted")):
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["retries"], 1)
        self.assertEqual(result["delay_seconds"], 600)
        stored = db.get_job(job["id"])
        self.assertEqual(stored["status"], "queued")
        self.assertEqual(stored["stage"], "provider_unavailable")
        progress = _progress(stored)
        self.assertEqual(progress["provider_retry"]["attempts"], 1)
        self.assertIn("dispute budget exhausted",
                      progress["provider_retry"]["last_error"])
        self.assertLess(
            abs((datetime.fromisoformat(stored["available_at"])
                 - (datetime.now(timezone.utc) + timedelta(seconds=600)))
                .total_seconds()),
            30,
        )

    def test_empty_wix_writer_copy_is_deferred_with_the_same_backoff(self):
        job = job_service.enqueue("full_drive_audit", requested_by="test")
        error = wix_content.WixContentError(
            "Original Wix writer returned empty copy; refusing a shallow replacement"
        )
        with mock.patch.object(
                run_catalog_jobs, "execute", side_effect=error):
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["retries"], 1)
        self.assertEqual(result["delay_seconds"], 600)
        stored = db.get_job(job["id"])
        self.assertEqual(stored["status"], "queued")
        self.assertEqual(stored["stage"], "provider_unavailable")
        progress = _progress(stored)
        self.assertEqual(progress["provider_retry"]["attempts"], 1)
        self.assertIn("returned empty copy",
                      progress["provider_retry"]["last_error"])
        self.assertTrue(job_service.is_provider_unavailable(error))
        self.assertFalse(job_service.is_provider_unavailable(
            wix_content.WixContentError("No shareable source text is available")))


if __name__ == "__main__":
    unittest.main()
