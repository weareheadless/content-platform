# -*- coding: utf-8 -*-
"""Automatic Wix updates are paced to a daily cap, never dropped.

One MCP publication can queue a `sync_wix_listing` job for every listing it
touched. Rewriting dozens of live pages in a single day is a bulk change nobody
reviewed, so the worker claims at most `WIX_AUTOMATIC_UPDATES_PER_DAY` of them
in any rolling 24 hours and takes other queued work meanwhile. The skipped jobs
stay queued for the next window.

Only jobs queued from a publication delivery obligation
(`idempotency_key LIKE 'delivery:%'`) are paced; an operator-triggered sync is
never held back.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from mcp_server import config, db, operations_service

AUTOMATIC = "delivery:1:wix:official-{slug}"


class PacingTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()
        self.set_cap(25)

    def tearDown(self):
        self._cap.stop()
        self.patcher.stop()
        self.conn.close()
        self.db_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)

    def set_cap(self, cap: int) -> None:
        if hasattr(self, "_cap"):
            self._cap.stop()
        self._cap = mock.patch.object(config, "WIX_AUTOMATIC_UPDATES_PER_DAY", cap)
        self._cap.start()

    def enqueue(self, slug: str, *, key: str | None = None,
                job_type: str = "sync_wix_listing") -> dict:
        return db.enqueue_job(
            job_type, slug, requested_by="test",
            idempotency_key=key if key is not None else AUTOMATIC.format(slug=slug),
        )

    def mark_started(self, job_id: int, when: datetime,
                     status: str = "succeeded") -> None:
        stamp = when.isoformat()
        with db.transaction() as conn:
            conn.execute(
                """UPDATE pipeline_jobs
                      SET status=?, started_at=?, finished_at=?, updated_at=?
                    WHERE id=?""",
                (status, stamp, stamp, stamp, job_id),
            )

    def status_of(self, job_id: int) -> str:
        return db.get_job(job_id)["status"]


class UnderCapTest(PacingTest):
    def test_automatic_updates_are_claimed_in_id_order_under_the_cap(self):
        first = self.enqueue("pacing-alpha")
        second = self.enqueue("pacing-beta")

        claimed = db.claim_job()
        self.assertEqual(claimed["id"], first["id"])
        self.assertEqual(self.status_of(first["id"]), "running")

        claimed = db.claim_job()
        self.assertEqual(claimed["id"], second["id"])
        self.assertEqual(self.status_of(second["id"]), "running")


class AtCapTest(PacingTest):
    def test_at_the_cap_the_worker_skips_automatic_updates_for_other_work(self):
        self.set_cap(1)
        started = self.enqueue("pacing-already-started")
        self.mark_started(started["id"], datetime.now(timezone.utc))
        waiting = self.enqueue("pacing-waiting")
        other = self.enqueue("pacing-other", key="validate:pacing-other",
                             job_type="validate_ready")

        claimed = db.claim_job()
        self.assertEqual(claimed["id"], other["id"])
        self.assertEqual(self.status_of(waiting["id"]), "queued")

        # The skipped update is not lost: it is still first in line for the
        # next window (nothing else is queued now, and the cap is still full).
        self.assertIsNone(db.claim_job())
        self.assertEqual(self.status_of(waiting["id"]), "queued")

    def test_at_the_cap_with_only_automatic_updates_queued_nothing_is_claimed(self):
        self.set_cap(1)
        started = self.enqueue("pacing-already-started")
        self.mark_started(started["id"], datetime.now(timezone.utc))
        first = self.enqueue("pacing-waiting-one")
        second = self.enqueue("pacing-waiting-two")

        self.assertIsNone(db.claim_job())
        self.assertEqual(self.status_of(first["id"]), "queued")
        self.assertEqual(self.status_of(second["id"]), "queued")

    def test_an_operator_sync_is_claimed_even_at_the_cap(self):
        self.set_cap(1)
        started = self.enqueue("pacing-already-started")
        self.mark_started(started["id"], datetime.now(timezone.utc))
        operator = self.enqueue("pacing-operator", key="operator-sync:pacing-operator")

        claimed = db.claim_job()
        self.assertEqual(claimed["id"], operator["id"])
        self.assertEqual(self.status_of(operator["id"]), "running")


class WindowTest(PacingTest):
    def test_a_started_update_older_than_24h_does_not_count(self):
        self.set_cap(1)
        old = self.enqueue("pacing-old")
        self.mark_started(old["id"], datetime.now(timezone.utc) - timedelta(hours=25))
        waiting = self.enqueue("pacing-waiting")

        claimed = db.claim_job()
        self.assertEqual(claimed["id"], waiting["id"])


class DisabledCapTest(PacingTest):
    def test_cap_zero_is_unlimited(self):
        self.set_cap(0)
        started = self.enqueue("pacing-already-started")
        self.mark_started(started["id"], datetime.now(timezone.utc))
        waiting = self.enqueue("pacing-waiting")

        claimed = db.claim_job()
        self.assertEqual(claimed["id"], waiting["id"])


class SummaryVisibilityTest(PacingTest):
    def test_summary_reports_the_pacing_numbers(self):
        self.set_cap(3)
        for slug in ("pacing-already-started", "pacing-waiting-one",
                     "pacing-waiting-two", "pacing-operator"):
            db.insert_development({"slug": slug, "name": slug},
                                  lifecycle_state="active", canonical_source="test")
        started = self.enqueue("pacing-already-started")
        self.mark_started(started["id"], datetime.now(timezone.utc))
        self.enqueue("pacing-waiting-one")
        self.enqueue("pacing-waiting-two")
        self.enqueue("pacing-operator", key="operator-sync:pacing-operator")

        pacing = operations_service.summary()["wix_pacing"]
        self.assertEqual(pacing, {"cap": 3, "started_last_24h": 1, "waiting": 2})
