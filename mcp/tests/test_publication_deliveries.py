# -*- coding: utf-8 -*-
"""S3: durable delivery obligations from one approved revision.

A publication records what was approved; a delivery obligation records what is
still owed to a consumer. These tests pin the contract:

- a revision and its obligations are one transaction, and a replay repairs a
  missing obligation and its job;
- a newer approved revision supersedes an older obligation instead of racing it;
- a failed write is `failed` with the error and no receipt; a retry can reach
  `verified` only after the adapter's own readback;
- `atlas` is `blocked` with a reason and never gets a receipt;
- the adapter receives exactly revision N's payload, not the latest.
"""
from __future__ import annotations

import importlib.util
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, job_service, operations_service, wix_service
from publication_flow_stub import flow_result

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_delivery", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)

# The copy a revision is approved with. These tests pin delivery mechanics, not
# the copy gate (see `test_publication_copy_gate`), so a frozen bundle stands in
# for what the gate approved.
FROZEN_COPY = {
    "seo_title": "Delivery Test in Tulum",
    "meta_description": "Delivery test listing.",
    "intro_html": "<p>Delivery Test in Tulum.</p>",
    "description_html": "<p>A frozen description of Delivery Test in Tulum.</p>",
    "amenities_html": "<ul><li>Pool</li></ul>",
    "es": {"description_html": "<p>Una descripción congelada de Delivery Test.</p>"},
}


class _DbTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "delivery-test"
        db.insert_development(
            {"slug": self.slug, "name": "Delivery Test",
             "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(self.slug, {"data_state": "current"})

    def _link(self):
        db.save_wix_link(self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
                         collection_id=config.WIX_LISTINGS_COLLECTION,
                         item_id="item-1", link_state="linked")

    def _revision(self, payload=None, *, content_hash="hash-1"):
        payload = payload or {"development": {"name": "A"}, "structured": {}}
        targets = operations_service._publication_delivery_targets(self.slug, payload)
        created = db.create_publication_with_deliveries(
            self.slug, "mcp", payload=payload, content_hash=content_hash,
            delivery_targets=targets,
            delivery_states=operations_service._publication_delivery_states(targets),
            delivery_errors=operations_service._publication_delivery_errors(targets),
            # An approved revision carries the public copy it was approved with;
            # the delivery must write that, not generate its own (item 4). The
            # gate itself is exercised by `test_publication_copy_gate`.
            generated_content=dict(FROZEN_COPY),
        )
        return created["revision"]

    def _delivery_job(self, revision_id, item_id="item-1"):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            return job_service.enqueue(
                "sync_wix_listing", self.slug, requested_by="test",
                progress={
                    "confirmation": wix_service.confirmation_token(self.slug),
                    "mcp_publication_revision_id": revision_id,
                    "wix_item_id": item_id,
                    "trigger": "delivery_obligation",
                },
                idempotency_key=f"delivery:{revision_id}:wix",
            )


class ObligationCreationTest(_DbTest):
    def test_a_revision_and_its_obligations_are_one_transaction(self):
        self._link()
        revision = self._revision()
        deliveries = {d["target"]: d for d in db.list_publication_deliveries(
            self.slug, revision["id"])}
        self.assertEqual(deliveries["wix"]["state"], "pending")
        self.assertEqual(deliveries["atlas"]["state"], "blocked")
        self.assertIn("no Atlas consumer adapter configured",
                      deliveries["atlas"]["last_error"])

    def test_replay_repairs_a_missing_obligation_and_job(self):
        self._link()
        revision = self._revision()
        # Simulate the crash: the revision exists but its wix obligation and job
        # are gone.
        with db.transaction() as conn:
            conn.execute(
                "DELETE FROM publication_deliveries WHERE dev_slug=? AND target='wix'",
                (self.slug,),
            )
        self.assertIsNone(db.get_publication_delivery(self.slug, revision["id"], "wix"))

        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service._ensure_publication_deliveries(
                self.slug, revision)

        obligation = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertIsNotNone(obligation)
        jobs = [j for j in db.list_jobs(dev_slug=self.slug)
                if j["job_type"] == "sync_wix_listing"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["idempotency_key"], f"delivery:{revision['id']}:wix")
        self.assertEqual(result["status"], "dispatched")

    def test_atlas_is_blocked_and_has_no_receipt(self):
        revision = self._revision()
        atlas = db.get_publication_delivery(self.slug, revision["id"], "atlas")
        self.assertEqual(atlas["state"], "blocked")
        self.assertIsNone(atlas["applied_revision"])
        self.assertIsNone(atlas["verified_at"])
        self.assertEqual(
            db.get_latest_publication_for_target(self.slug, "wix"), None)


class SupersessionTest(_DbTest):
    def test_an_older_obligation_is_superseded_when_a_newer_revision_exists(self):
        self._link()
        older = self._revision(content_hash="hash-old")
        newer = self._revision(content_hash="hash-new")
        self.assertGreater(newer["id"], older["id"])
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.dispatch_deliveries(self.slug, older["id"])
        wix = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertEqual(wix["status"], "superseded")
        obligation = db.get_publication_delivery(self.slug, older["id"], "wix")
        self.assertEqual(obligation["state"], "superseded")
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "sync_wix_listing"], [])


class PinnedDeliveryTest(_DbTest):
    def test_the_adapter_receives_exactly_the_pinned_revision_payload(self):
        self._link()
        revision = self._revision(
            payload={"development": {"name": "Pinned"}, "structured": {},
                     "marker": "revision-N"})
        job = self._delivery_job(revision["id"])
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded", "action": "updated",
                              "item_id": "item-1", "published": True},
        ) as sync:
            run_catalog_jobs._run_wix_sync(job)
        sync.assert_called_once()
        _, kwargs = sync.call_args
        self.assertTrue(kwargs["payload_approved"])
        self.assertEqual(kwargs["payload_override"], revision["payload"])
        self.assertEqual(kwargs["payload_override"]["marker"], "revision-N")
        self.assertEqual(kwargs["expected_item_id"], "item-1")

    def test_a_delivery_marks_verified_only_after_the_adapter_readback(self):
        self._link()
        revision = self._revision()
        job = self._delivery_job(revision["id"])
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded", "action": "updated",
                              "item_id": "item-1", "published": True},
        ):
            run_catalog_jobs._run_wix_sync(job)
        obligation = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertEqual(obligation["state"], "verified")
        self.assertEqual(obligation["applied_revision"], revision["id"])
        self.assertIsNotNone(obligation["verified_at"])
        self.assertGreaterEqual(obligation["attempts"], 1)

    def test_a_draft_item_is_failed_not_verified(self):
        """INV-10: a draft readback is not a live delivery."""
        self._link()
        revision = self._revision()
        job = self._delivery_job(revision["id"])
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded", "action": "updated",
                              "item_id": "item-1", "published": False,
                              "draft": True},
        ):
            with self.assertRaises(run_catalog_jobs.JobExecutionError):
                run_catalog_jobs._run_wix_sync(job)
        obligation = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertEqual(obligation["state"], "failed")
        self.assertIn("draft", obligation["last_error"])
        self.assertIsNone(obligation["verified_at"])
        # The write landed, so the applied revision is recorded; verification
        # never is.
        self.assertEqual(obligation["applied_revision"], revision["id"])
        self.assertIsNone(db.get_latest_publication_for_target(self.slug, "wix"))

    def test_a_delivered_obligation_is_redispatched_for_verification(self):
        """A crash between delivered and verified is repaired, not stranded."""
        self._link()
        revision = self._revision()
        db.mark_delivery(self.slug, revision["id"], "wix", state="delivered",
                         applied_revision=revision["id"])
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            write_job = self._delivery_job(revision["id"])
        job_service.succeed(write_job["id"], progress={})

        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        verify_jobs = [
            j for j in db.list_jobs(dev_slug=self.slug)
            if j["job_type"] == "sync_wix_listing"
            and str(j["idempotency_key"]).endswith(":verify")
        ]
        self.assertEqual(len(verify_jobs), 1)
        self.assertEqual(verify_jobs[0]["idempotency_key"],
                         f"delivery:{revision['id']}:wix:verify")
        wix = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertEqual(wix["status"], "queued")

        verify_job = db.get_job(verify_jobs[0]["id"])
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded", "action": "updated",
                              "item_id": "item-1", "published": True},
        ):
            run_catalog_jobs._run_wix_sync(verify_job)
        obligation = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertEqual(obligation["state"], "verified")
        self.assertIsNotNone(obligation["verified_at"])


class FailedDeliveryTest(_DbTest):
    def test_a_failed_write_is_recorded_and_a_retry_can_verify(self):
        self._link()
        revision = self._revision()
        job = self._delivery_job(revision["id"])
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                side_effect=wix_service.WixSyncError("Wix write failed"),
        ):
            with self.assertRaises(wix_service.WixSyncError):
                run_catalog_jobs._run_wix_sync(job)
        failed = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertEqual(failed["state"], "failed")
        self.assertIn("Wix write failed", failed["last_error"])
        self.assertIsNone(failed["verified_at"])
        self.assertIsNone(failed["applied_revision"])
        self.assertIsNone(db.get_latest_publication_for_target(self.slug, "wix"))

        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded", "action": "updated",
                              "item_id": "item-1", "published": True},
        ):
            run_catalog_jobs._run_wix_sync(job)
        verified = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertEqual(verified["state"], "verified")
        self.assertEqual(verified["applied_revision"], revision["id"])
        self.assertIsNotNone(verified["verified_at"])


class CompletePublicationTest(_DbTest):
    def test_complete_publication_records_obligations_and_dispatches(self):
        self._link()
        payload = {"development": {"name": "Delivery Test"}, "structured": {}}
        draft = db.save_publication_draft(
            self.slug, "mcp", generated_payload=payload, overrides={},
            effective_payload=payload, validation_result={"valid": True},
            content_hash="draft-hash",
        )
        job = {
            "id": 4242, "dev_slug": self.slug, "requested_by": "test",
            "progress_json": json.dumps({
                "draft_id": draft["id"], "revision": draft["revision"],
                "content_hash": draft["content_hash"],
                # This test exercises the delivery obligations, not the §3c S8
                # review boundary; carry the operator override a real caller
                # would pass to proceed without a stored review.
                "allow_incomplete_review": True,
                "override_reason": "test fixture",
            }),
        }
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow_result()):
            result = operations_service.complete_mcp_publication(job)
        revision_id = result["publication_revision"]["id"]
        deliveries = {d["target"]: d for d in db.list_publication_deliveries(
            self.slug, revision_id)}
        self.assertIn("wix", deliveries)
        self.assertEqual(deliveries["atlas"]["state"], "blocked")
        self.assertEqual(
            len([j for j in db.list_jobs(dev_slug=self.slug)
                 if j["job_type"] == "sync_wix_listing"]), 1)


class GeneratedContentFreezeTest(_DbTest):
    """A revision must carry the exact public content it was approved with.

    The approved facts already live in `payload_json`; this pins that the
    generated public copy (description, title, SEO, notices, Spanish) is frozen
    on the same revision, so a delivery reads back what a reviewer approved
    instead of generating something new at sync time.
    """

    CONTENT = {
        "title": "Casa AAK G01",
        "description": "A two-bedroom unit with a private terrace.",
        "seo": {"title": "Casa AAK G01, Tulum",
                "description": "Two bedrooms, private terrace, Region 15."},
        "notices": ["Delivery 2027"],
        "es": {"title": "Casa AAK G01",
               "description": "Unidad de dos recámaras con terraza privada."},
    }

    def _draft(self, payload=None, *, content_hash="hash-freeze", slug=None):
        payload = payload or {"development": {"name": "Freeze"}, "structured": {}}
        return db.save_publication_draft(
            slug or self.slug, "mcp", generated_payload=payload, overrides={},
            effective_payload=payload, validation_result={"valid": True},
            content_hash=content_hash,
        )

    def _create(self, draft, *, generated_content=None, slug=None):
        payload = db.get_publication_draft(
            slug or self.slug, "mcp", draft_id=draft["id"])["effective_payload"]
        return db.create_publication_with_deliveries(
            slug or self.slug, "mcp", payload=payload,
            content_hash=draft["content_hash"],
            delivery_targets=["atlas"],
            draft_id=draft["id"], draft_revision=draft["revision"],
            generated_content=generated_content,
        )["revision"]

    @staticmethod
    def _canonical(content):
        return hashlib.sha256(json.dumps(
            content, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    def _revision_rows(self, slug=None):
        return db.get_conn().execute(
            "SELECT COUNT(*) FROM publication_revisions WHERE dev_slug=?",
            (slug or self.slug,)).fetchone()[0]

    def test_the_approved_content_round_trips_from_every_read_helper(self):
        draft = self._draft()
        created = self._create(draft, generated_content=self.CONTENT)
        expected_hash = self._canonical(self.CONTENT)
        self.assertEqual(created["generated_content"], self.CONTENT)
        self.assertEqual(created["generated_content_hash"], expected_hash)

        by_snapshot = db.get_publication_revision(
            self.slug, "mcp", draft_id=draft["id"],
            draft_revision=draft["revision"],
            content_hash=draft["content_hash"])
        latest = db.get_latest_publication_revision(self.slug, "mcp")
        by_id = db.get_publication_revision_by_id(created["id"])
        for revision in (by_snapshot, latest, by_id):
            self.assertEqual(revision["generated_content"], self.CONTENT)
            self.assertEqual(revision["generated_content_hash"], expected_hash)
            self.assertNotIn("generated_content_json", revision)

        stored = db.get_conn().execute(
            """SELECT generated_content_json FROM publication_revisions
               WHERE id=?""", (created["id"],)).fetchone()[0]
        self.assertEqual(stored, json.dumps(
            self.CONTENT, sort_keys=True, ensure_ascii=False))

    def test_the_hash_is_canonical_not_insertion_ordered(self):
        reordered = {key: self.CONTENT[key]
                     for key in reversed(list(self.CONTENT))}
        first = self._create(self._draft(content_hash="hash-a"),
                            generated_content=self.CONTENT)
        second = self._create(self._draft(content_hash="hash-b"),
                             generated_content=reordered)
        self.assertEqual(second["generated_content"], self.CONTENT)
        self.assertEqual(first["generated_content_hash"],
                         second["generated_content_hash"])

        changed = dict(self.CONTENT, description="A different description.")
        third = self._create(self._draft(content_hash="hash-c"),
                            generated_content=changed)
        self.assertNotEqual(first["generated_content_hash"],
                            third["generated_content_hash"])

    def test_a_revision_without_frozen_content_reads_none(self):
        draft = self._draft()
        created = self._create(draft)
        reads = [
            created,
            db.get_publication_revision(
                self.slug, "mcp", draft_id=draft["id"],
                draft_revision=draft["revision"],
                content_hash=draft["content_hash"]),
            db.get_latest_publication_revision(self.slug, "mcp"),
            db.get_publication_revision_by_id(created["id"]),
        ]
        for revision in reads:
            self.assertIsNone(revision["generated_content"])
            self.assertNotEqual(revision["generated_content"], "")
            self.assertNotEqual(revision["generated_content"], {})
            self.assertIsNone(revision["generated_content_hash"])

    def test_a_replay_fills_missing_content_on_the_existing_row(self):
        draft = self._draft()
        first = self._create(draft)
        self.assertIsNone(first["generated_content"])
        self.assertEqual(self._revision_rows(), 1)

        replays = [self._create(draft, generated_content=self.CONTENT)
                   for _ in range(2)]
        expected_hash = self._canonical(self.CONTENT)
        for replay in replays:
            self.assertEqual(replay["id"], first["id"])
            self.assertEqual(replay["generated_content"], self.CONTENT)
            self.assertEqual(replay["generated_content_hash"], expected_hash)
        self.assertEqual(self._revision_rows(), 1)

        # A replay carrying different content does not rewrite an approved
        # revision: the first freeze wins and the stored hash stays consistent.
        other = self._create(draft, generated_content={"title": "Something else"})
        self.assertEqual(other["id"], first["id"])
        self.assertEqual(other["generated_content"], self.CONTENT)
        self.assertEqual(other["generated_content_hash"], expected_hash)

    def test_an_older_database_gains_the_columns_and_keeps_null(self):
        """The additive migration is what an existing database goes through."""
        draft = self._draft()
        created = self._create(draft)
        with db.transaction() as conn:
            conn.execute(
                "ALTER TABLE publication_revisions DROP COLUMN generated_content_json")
            conn.execute(
                "ALTER TABLE publication_revisions DROP COLUMN generated_content_hash")
        db.init_db()
        columns = {row[1] for row in db.get_conn().execute(
            "PRAGMA table_info(publication_revisions)").fetchall()}
        self.assertIn("generated_content_json", columns)
        self.assertIn("generated_content_hash", columns)
        legacy = db.get_publication_revision_by_id(created["id"])
        self.assertIsNone(legacy["generated_content"])
        self.assertIsNone(legacy["generated_content_hash"])
        db.update_revision_generated_content(
            self.slug, created["id"], self.CONTENT)
        self.assertEqual(
            db.get_publication_revision_by_id(
                created["id"])["generated_content"], self.CONTENT)

    def test_update_freezes_content_on_an_existing_revision(self):
        draft = self._draft()
        created = self._create(draft)
        db.insert_development(
            {"slug": "other-dev", "name": "Other", "location": "Tulum",
             "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        other = self._create(
            self._draft(content_hash="hash-other", slug="other-dev"),
            slug="other-dev")

        # A revision is addressed by (development, id): a foreign slug cannot
        # write this development's revision.
        with self.assertRaises(ValueError):
            db.update_revision_generated_content(
                "other-dev", created["id"], self.CONTENT)
        self.assertIsNone(
            db.get_publication_revision_by_id(created["id"])["generated_content"])

        self.assertTrue(db.update_revision_generated_content(
            self.slug, created["id"], self.CONTENT))
        updated = db.get_publication_revision_by_id(created["id"])
        self.assertEqual(updated["generated_content"], self.CONTENT)
        self.assertEqual(updated["generated_content_hash"],
                         self._canonical(self.CONTENT))
        # The other development's revision is untouched.
        self.assertIsNone(
            db.get_publication_revision_by_id(other["id"])["generated_content"])



class DeliveryHoldTest(_DbTest):
    """A held consumer records what is owed and dispatches nothing.

    Owner decision 2026-12-13: approved facts may be published to MCP while the
    website is deliberately not written. The hold is a release state on the
    consumer, not a flag on one revision, so a new publication cannot bypass it.
    """

    def test_a_held_target_records_the_obligation_without_dispatching(self):
        self._link()
        db.set_delivery_hold("wix", reason="release review", actor="owner")
        revision = self._revision()
        deliveries = {d["target"]: d for d in db.list_publication_deliveries(
            self.slug, revision["id"])}
        self.assertEqual(deliveries["wix"]["state"], "held")
        self.assertIn("release review", deliveries["wix"]["last_error"])
        result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        states = {entry["target"]: entry.get("status") for entry in result["deliveries"]}
        self.assertEqual(states["wix"], "already_held")
        queued = [job for job in db.list_jobs()
                  if job.get("job_type") == "sync_wix_listing"]
        self.assertEqual(queued, [])

    def test_release_dispatches_only_the_current_revision(self):
        self._link()
        db.set_delivery_hold("wix", reason="release review", actor="owner")
        first = self._revision(content_hash="hash-1")
        second = self._revision(content_hash="hash-2")
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            released = operations_service.release_delivery_hold("wix", actor="owner")
        self.assertEqual(released["status"], "released")
        superseded = {item["revision_id"] for item in released["superseded"]}
        self.assertEqual(superseded, {first["id"]})
        deliveries = {d["target"]: d for d in db.list_publication_deliveries(
            self.slug, second["id"])}
        self.assertIn(deliveries["wix"]["state"], {"pending", "delivered", "verified"})
        self.assertIsNone(db.get_delivery_hold("wix"))

    def test_releasing_without_a_hold_is_a_no_op(self):
        self.assertIsNone(db.get_delivery_hold("wix"))
        self.assertEqual(
            operations_service.release_delivery_hold("wix")["status"], "no_hold")


if __name__ == "__main__":
    unittest.main()
