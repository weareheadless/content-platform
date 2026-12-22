# -*- coding: utf-8 -*-
"""A held consumer cannot be written by any route (S1 checklist item 1).

The release hold is a state of the consumer, not of one revision. It was
enforced where an obligation is created and skipped again at dispatch, which
left four unguarded routes:

- a direct ``wix_service.sync_development`` call (operator, script, rental
  importer) that passes its own payload;
- a ``sync_wix_listing`` job queued *before* the hold;
- an obligation that was already ``pending`` when the hold was set;
- the Spanish translation and media side effects of a write.

These tests are negative first: hold set, the call is refused, and the
transport (``wix_service._request``) is never called. They also pin the release
side: only the newest eligible revision is dispatched, older ones are
superseded, and running the release twice queues one write, not two.
"""
from __future__ import annotations

import contextlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (config, db, job_service, operations_service,
                        wix_service)

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_hold", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)

SITE_ID = "site-id"
COLLECTION = "Listings"
REASON = "owner release decision 2026-12-13: publish MCP facts, hold Wix"

PAYLOAD = {
    "development": {"summary": "A source-backed project"},
    "structured": {"price_range": "$200,000 USD", "description": "Verified details"},
    "gallery": [],
    "documents": {"primary": [], "secondary": []},
}
GENERATED = {
    "seo_title": "Held Test in Tulum",
    "meta_description": "Held test listing.",
    "intro_html": "<div><h2>Held Test</h2></div>",
    "description_html": "<h2>Description</h2>",
    "amenities_html": "<h2>Amenities</h2>",
}


class _HoldTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "held-consumer-test"
        db.insert_development(
            {"slug": self.slug, "name": "Held Test", "location": "Tulum",
             "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(self.slug, {"data_state": "current"})
        self._wix_config_patch = None

    # ── fixtures ───────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def wix_config(self):
        """The configured Wix listing target, with the sync enabled."""
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("WIX_SYNC_ENABLED", True),
                ("WIX_API_KEY", "test-key"),
                ("WIX_HEADLESS_ENABLED", False),
                ("WIX_SPANISH_ENABLED", False),
                ("WIX_LISTINGS_SITE_ID", SITE_ID),
                ("WIX_LISTINGS_COLLECTION", COLLECTION),
                ("WIX_SITE_ID", SITE_ID),
                ("WIX_COLLECTION_ID", COLLECTION),
            ):
                stack.enter_context(mock.patch.object(config, name, value))
            yield

    def link(self, *, item_id="item-1", link_state="linked"):
        with self.wix_config():
            db.save_wix_link(self.slug, site_id=SITE_ID, collection_id=COLLECTION,
                             item_id=item_id, link_state=link_state)

    def hold(self, target="wix", reason=REASON):
        return db.set_delivery_hold(target, reason=reason, actor="owner")

    def revision(self, *, content_hash="hash-1"):
        payload = dict(PAYLOAD)
        with self.wix_config():
            targets = operations_service._publication_delivery_targets(
                self.slug, payload)
            created = db.create_publication_with_deliveries(
                self.slug, "mcp", payload=payload, content_hash=content_hash,
                delivery_targets=targets,
                delivery_states=operations_service._publication_delivery_states(targets),
                delivery_errors=operations_service._publication_delivery_errors(targets),
            )
        return created["revision"]

    def delivery_job(self, revision_id, *, item_id="item-1"):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            job = job_service.enqueue(
                "sync_wix_listing", self.slug, requested_by="test",
                progress={
                    "confirmation": wix_service.confirmation_token(self.slug),
                    "mcp_publication_revision_id": revision_id,
                    "wix_item_id": item_id,
                    "trigger": "delivery_obligation",
                },
                idempotency_key=f"delivery:{revision_id}:wix",
            )
        return db.get_job(job["id"])

    def operator_job(self):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            job = job_service.enqueue(
                "sync_wix_listing", self.slug, requested_by="operator",
                progress={"confirmation": wix_service.confirmation_token(self.slug)},
                idempotency_key=f"operator:{self.slug}",
            )
        return db.get_job(job["id"])

    def wix_jobs(self):
        return [job for job in db.list_jobs(dev_slug=self.slug)
                if job["job_type"] == "sync_wix_listing"]

    def obligation(self, revision_id, target="wix"):
        return db.get_publication_delivery(self.slug, revision_id, target)


class DirectWriteTest(_HoldTest):
    """`sync_development` itself refuses, before any generation or request."""

    def test_a_held_sync_refuses_before_any_http_call_or_generation(self):
        self.hold()
        self.link()
        generate = mock.Mock(return_value=dict(GENERATED))
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service.wix_content, "get_or_generate", generate), \
             mock.patch.object(wix_service, "_request") as request:
            with self.assertRaises(wix_service.WixSyncError) as raised:
                wix_service.sync_development(
                    self.slug,
                    confirmation=wix_service.confirmation_token(self.slug),
                    payload_override=dict(PAYLOAD),
                    payload_approved=True,
                    expected_item_id="item-1",
                )
        request.assert_not_called()
        generate.assert_not_called()
        message = str(raised.exception)
        self.assertIn("on hold", message)
        self.assertIn("owner release decision", message)

    def test_a_held_sync_refuses_even_without_a_queued_obligation(self):
        """The operator/script path has no obligation to consult: still refused."""
        self.hold()
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service, "_request") as request:
            with self.assertRaises(wix_service.WixSyncError):
                wix_service.sync_development(
                    self.slug,
                    confirmation=wix_service.confirmation_token(self.slug),
                )
        request.assert_not_called()

    def test_the_drip_lane_passes_the_hold_and_reaches_the_write(self):
        """Owner D3 (2026-12-22): only the gated drip lane writes through it."""
        self.hold()
        generate = mock.Mock(return_value=dict(GENERATED))
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service.wix_content, "get_or_generate", generate), \
             mock.patch.object(wix_service, "_request",
                               side_effect=RuntimeError("reached Wix")) as request:
            with self.assertRaises(Exception) as raised:
                wix_service.sync_development(
                    self.slug,
                    confirmation=wix_service.confirmation_token(self.slug),
                    payload_override=dict(PAYLOAD),
                    drip_lane=True,
                )
        self.assertNotIn("on hold", str(raised.exception))
        self.assertTrue(request.called)

    def test_a_held_dry_run_still_maps_and_uploads_nothing(self):
        """A dry run writes nothing, so it stays readable while held."""
        self.hold()
        self.link()
        remote = {"dataItem": {"id": "item-1", "data": {
            "title": "Held Test", "slug": "held-test", "city": "Tulum",
            "_publishStatus": "PUBLISHED",
        }}}
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service.wix_content, "get_or_generate",
                               return_value=dict(GENERATED)), \
             mock.patch.object(wix_service, "_gallery_items") as gallery, \
             mock.patch.object(wix_service, "_request",
                               return_value=remote) as request:
            result = wix_service.sync_development(
                self.slug,
                confirmation=wix_service.confirmation_token(self.slug),
                payload_override=dict(PAYLOAD),
                dry_run=True,
            )
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["action"], "update")
        # No media is imported into a held consumer's media manager.
        gallery.assert_not_called()
        # Every call is a read: no PUT and no POST reached the item write.
        verbs = [call.args[0] for call in request.call_args_list]
        self.assertTrue(verbs)
        self.assertTrue(all(verb is wix_service.requests.get for verb in verbs), verbs)

    def test_without_a_hold_the_same_call_writes(self):
        """Regression: no hold, unchanged behaviour."""
        self.link()
        responses = [
            {"dataItem": {"id": "item-1", "data": {
                "title": "Held Test", "slug": "held-test", "city": "Tulum",
                "_publishStatus": "PUBLISHED",
            }}},
            {"dataItem": {"id": "item-1", "data": {
                "title": "Held Test", "slug": "held-test", "city": "Tulum",
                "_publishStatus": "PUBLISHED",
            }}},
            {"dataItems": [{"id": "item-1", "data": {
                "title": "Held Test", "slug": "held-test", "city": "Tulum",
                "_publishStatus": "PUBLISHED",
            }}]},
        ]
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service.wix_content, "get_or_generate",
                               return_value=dict(GENERATED)), \
             mock.patch.object(wix_service, "_gallery_items", return_value=[]), \
             mock.patch.object(wix_service.db, "get_latest_publication_revision",
                               return_value={"id": 1, "payload": {}}), \
             mock.patch.object(wix_service, "_request",
                               side_effect=responses) as request:
            result = wix_service.sync_development(
                self.slug,
                confirmation=wix_service.confirmation_token(self.slug),
                payload_override=dict(PAYLOAD),
                expected_item_id="item-1",
            )
        self.assertEqual(result["status"], "succeeded")
        self.assertIn(wix_service.requests.put,
                      [call.args[0] for call in request.call_args_list])


class QueuedWorkTest(_HoldTest):
    """Work queued before the hold re-records `held` and writes nothing."""

    def test_a_job_queued_before_the_hold_does_not_write(self):
        self.link()
        revision = self.revision()
        job = self.delivery_job(revision["id"])
        self.assertEqual(self.obligation(revision["id"])["state"], "pending")
        # The hold row exists while the obligation is still `pending`, so this
        # exercises the worker's own refusal, not the parking done at hold time.
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO delivery_holds(target, reason, created_by, created_at) "
                "VALUES ('wix', ?, 'owner', '2026-12-13T05:00:00+00:00')", (REASON,))
        self.assertEqual(self.obligation(revision["id"])["state"], "pending")

        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service, "_request") as request:
            progress = run_catalog_jobs.execute(job)

        request.assert_not_called()
        self.assertEqual(progress["stage"], "delivery_held")
        obligation = self.obligation(revision["id"])
        self.assertEqual(obligation["state"], "held")
        self.assertIn("owner release decision", obligation["last_error"])
        # No attempt was consumed: the release dispatches it once.
        self.assertEqual(obligation["attempts"], 0)

    def test_an_operator_job_while_held_fails_visibly_without_a_write(self):
        self.link()
        job = self.operator_job()
        self.hold()
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service, "_request") as request:
            with self.assertRaises(run_catalog_jobs.JobExecutionError) as raised:
                run_catalog_jobs.execute(job)
        request.assert_not_called()
        self.assertIn("on hold", str(raised.exception))

    def test_setting_a_hold_parks_an_outstanding_obligation(self):
        self.link()
        revision = self.revision()
        self.assertEqual(self.obligation(revision["id"])["state"], "pending")
        self.hold()
        obligation = self.obligation(revision["id"])
        self.assertEqual(obligation["state"], "held")
        self.assertIn("owner release decision", obligation["last_error"])

    def test_dispatch_of_a_pending_obligation_records_held_and_queues_nothing(self):
        self.link()
        revision = self.revision()
        # A hold set behind the dispatch's back, so the obligation is still
        # `pending` when dispatch reads it.
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO delivery_holds(target, reason, created_by, created_at) "
                "VALUES ('wix', ?, 'owner', '2026-12-13T05:00:00+00:00')", (REASON,))
        result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        wix = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertEqual(wix["status"], "held")
        self.assertEqual(self.obligation(revision["id"])["state"], "held")
        self.assertEqual(self.wix_jobs(), [])


class DirectScriptTest(_HoldTest):
    """A script that writes the CMS directly honours the same hold."""

    def test_the_spanish_backfill_refuses_a_held_consumer(self):
        import sys

        script = (Path(__file__).resolve().parent.parent / "scripts"
                  / "backfill_wix_spanish.py")
        spec = importlib.util.spec_from_file_location("backfill_wix_spanish_hold",
                                                     script)
        backfill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backfill)
        self.hold()
        with self.wix_config(), \
             mock.patch.object(sys, "argv", ["backfill_wix_spanish.py"]), \
             mock.patch.object(wix_service, "_request") as request:
            code = backfill.main()
        self.assertEqual(code, 2)
        request.assert_not_called()


class ReleaseTest(_HoldTest):
    """Release is resumable, newest-only, and limited to adapters we have."""

    def test_release_dispatches_only_the_newest_revision_and_supersedes_the_older(self):
        self.link()
        self.hold()
        older = self.revision(content_hash="hash-old")
        newer = self.revision(content_hash="hash-new")
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            released = operations_service.release_delivery_hold("wix", actor="owner")
            queued = self.wix_jobs()
        self.assertEqual(released["status"], "released")
        self.assertEqual([item["revision_id"] for item in released["superseded"]],
                         [older["id"]])
        self.assertEqual(self.obligation(older["id"])["state"], "superseded")
        self.assertEqual(self.obligation(newer["id"])["state"], "pending")
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["idempotency_key"], f"delivery:{newer['id']}:wix")

    def test_release_twice_dispatches_once(self):
        self.link()
        self.hold()
        revision = self.revision()
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            first = operations_service.release_delivery_hold("wix", actor="owner")
            second = operations_service.release_delivery_hold("wix", actor="owner")
        self.assertEqual(first["status"], "released")
        self.assertEqual(second["status"], "no_hold")
        self.assertEqual(len(self.wix_jobs()), 1)
        self.assertEqual(len(first["released"]), 1)
        self.assertEqual(second["released"], [])

    def test_release_resumes_after_the_hold_was_cleared(self):
        """A crash between clearing the hold and dispatching is not a dead end."""
        self.link()
        self.hold()
        revision = self.revision()
        db.clear_delivery_hold("wix")  # the interrupted release
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            resumed = operations_service.release_delivery_hold("wix", actor="owner")
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(len(resumed["released"]), 1)
        self.assertEqual(resumed["released"][0]["revision_id"], revision["id"])
        self.assertEqual(len(self.wix_jobs()), 1)

    def test_release_does_not_release_atlas(self):
        self.link()
        self.hold("atlas", reason="atlas has no adapter")
        revision = self.revision()
        self.assertEqual(self.obligation(revision["id"], "atlas")["state"], "held")
        released = operations_service.release_delivery_hold("atlas", actor="owner")
        self.assertEqual(released["status"], "no_adapter")
        self.assertIsNotNone(db.get_delivery_hold("atlas"))
        self.assertEqual(self.obligation(revision["id"], "atlas")["state"], "held")


if __name__ == "__main__":
    unittest.main()
