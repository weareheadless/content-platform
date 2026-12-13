# -*- coding: utf-8 -*-
"""S12 (§3f): the automation chain runs from a source change to delivery.

Measured defect: a source change stopped at "no review decision" with nothing
queueing the review, and an approving review stopped at "decision stored" with
nothing re-driving the publication. Both seams now hand off:

* blocked only by a missing decision → the durable `listing_review` job is
  queued (status ``review_queued``), once per review input hash;
* an approving review re-drives the automatic update for a development that has
  a live consumer item, and delivery is reached;
* `needs_evidence` / `refuse` never publish: a durable, operator-visible blocked
  state carries the reviewer's reason and the exact fields at issue;
* a second block on the same candidate records and stops — no review loop;
* the first-publication gate is untouched and Atlas stays `blocked`.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, extract_info, listing_review, operations_service

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_chain", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)


class _Base(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        patch = mock.patch.object(config, "CATALOG_DB", self.db_path)
        patch.start()
        self.addCleanup(patch.stop)
        self.storage = Path(tempfile.mkdtemp())
        self.addCleanup(self._cleanup)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "alpha"
        self._ready_dev()
        # The copy gate (item 4) is exercised by `test_publication_copy_gate`;
        # this file follows the chain across publication and delivery.
        gate = mock.patch.object(
            operations_service, "ensure_approved_copy",
            return_value={"description_html": "<p>Approved copy.</p>"})
        gate.start()
        self.addCleanup(gate.stop)

    def _cleanup(self):
        for path in self.storage.glob("*"):
            path.unlink(missing_ok=True)
        self.storage.rmdir()
        self.db_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)

    def _ready_dev(self):
        db.insert_development({
            "slug": self.slug, "name": "Alpha", "location": "Tulum",
            "zone": "Quintana Roo", "summary": "Canonical summary",
        }, lifecycle_state="active", canonical_source="test")
        db.set_development_gmaps(
            self.slug, 20.2119, -87.4631, "Tulum",
            map_url="https://maps.app.goo.gl/example",
        )
        db.add_drive_mapping(
            self.slug, "folder", "https://drive.google.com/drive/folders/folder",
            mapping_state="verified", folder_kind="development_root", is_current=True,
        )
        text_path = self.storage / "brochure.txt"
        text_path.write_text(
            "Two bedroom residences from 100,000 USD.\n", encoding="utf-8")
        brochure = self.storage / "brochure.pdf"
        brochure.write_bytes(b"brochure")
        db.upsert_document({
            "dev_slug": self.slug, "drive_file_id": "brochure",
            "drive_name": "Brochure.pdf", "doc_type": "brochure",
            "mime_type": "application/pdf", "local_path": str(brochure),
            "text_path": str(text_path), "text_chars": 41, "md5": "brochure-md5",
        })
        extract_info.store_extraction(
            self.slug, "brochure", "brochure",
            {"price_range": "100,000 - 120,000 USD", "currency": "USD",
             "description": "A useful description", "amenities": []}, "test",
        )
        for index in range(5):
            image = self.storage / f"image-{index}.jpg"
            image.write_bytes(b"image")
            db.upsert_document({
                "dev_slug": self.slug, "drive_file_id": f"image-{index}",
                "drive_name": f"Image {index}.jpg", "doc_type": "other",
                "mime_type": "image/jpeg", "local_path": str(image),
                "md5": f"image-md5-{index}", "is_real_estate": 1,
            })
        db.record_drive_scan_result(self.slug, "complete", 6, mapping_revision=1)
        self.assertTrue(db.mark_data_current(self.slug))
        db.upsert_source_membership(
            operations_service.SOURCE_KIND, "folder", folder_id="folder",
            observed_name="Alpha", mapped_dev_slug=self.slug, payload_hash="seed",
            status="mapped",
        )

    # -- helpers ----------------------------------------------------------

    def _link(self):
        db.save_wix_link(
            self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="item-1", link_state="linked",
        )

    def _candidate(self):
        return operations_service.build_mcp_generated_payload(self.slug)

    def _candidate_hash(self):
        return listing_review.build_packet(
            self.slug, payload=self._candidate())["input_hash"]

    def _decision(self, decision, *, fields=None, reason="test reason",
                  evidence_requests=None):
        payload = {
            "decision": decision, "fields": fields or [], "reason": reason,
            "evidence_requests": evidence_requests or [],
        }
        db.save_listing_review_decision({
            "dev_slug": self.slug,
            "input_hash": self._candidate_hash(),
            "review_version": listing_review.REVIEW_VERSION,
            "decision": decision, "payload": payload, "model": "test",
            "created_at": db._now(),
        })

    def _jobs(self, job_type):
        return [job for job in db.list_jobs(dev_slug=self.slug, limit=200)
                if job["job_type"] == job_type]

    def _review_jobs(self):
        return self._jobs(operations_service.LISTING_REVIEW_JOB)

    def _update_jobs(self):
        return self._jobs(operations_service.AUTOMATIC_LISTING_UPDATE_JOB)

    def _blocked_cases(self):
        return [case for case in db.list_review_cases(status="open", dev_slug=self.slug)
                if case["case_type"] == operations_service.LISTING_REVIEW_BLOCKED_CASE]

    def _run(self, job_id):
        """Execute one queued job the way the worker does."""
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}):
            return run_catalog_jobs.execute(db.get_job(job_id))


class MissingDecisionHandsOffTest(_Base):
    def test_no_decision_queues_the_review_instead_of_stopping(self):
        self._link()
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")
        self.assertEqual(result["status"], "review_queued")
        self.assertEqual(result["input_hash"], self._candidate_hash())
        self.assertEqual([job["id"] for job in self._review_jobs()],
                         [result["job"]["id"]])
        self.assertEqual(result["job"]["requested_by"], "scanner")
        progress = db._decode_json(result["job"]["progress_json"])
        self.assertEqual(progress["trigger"], "automatic_update_blocked")
        self.assertEqual(self._update_jobs(), [])

    def test_the_review_is_queued_exactly_once_per_candidate(self):
        self._link()
        first = operations_service.queue_automatic_listing_update(self.slug)
        second = operations_service.queue_automatic_listing_review(
            self.slug, input_hash=first["input_hash"], reason="again")
        self.assertEqual(second["status"], "review_queued")
        self.assertTrue(second["already_active"])
        self.assertEqual(second["job"]["id"], first["job"]["id"])
        self.assertEqual(len(self._review_jobs()), 1)

    def test_an_active_review_wins_instead_of_a_second_job(self):
        self._link()
        queued = operations_service.queue_listing_review(self.slug, actor="operator")
        self.assertEqual(queued["status"], "queued")
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")
        self.assertEqual(result["status"], "review_queued")
        self.assertTrue(result["already_active"])
        self.assertEqual(result["job"]["id"], queued["job"]["id"])
        self.assertEqual(len(self._review_jobs()), 1)

    def test_a_repeat_block_on_the_same_candidate_does_not_queue_a_review(self):
        self._link()
        first = operations_service.queue_automatic_listing_update(self.slug)
        # The review ran (whatever it decided) and the candidate is still
        # blocked: the automation must record that and stop, not ask again.
        db.update_job(first["job"]["id"], status="succeeded")
        again = operations_service.queue_automatic_listing_review(
            self.slug, input_hash=first["input_hash"],
            reason="no listing review decision exists for the current input")
        self.assertEqual(again["status"], "review_blocked")
        self.assertTrue(again["repeated"])
        self.assertIn("already ran for this candidate", again["reason"])
        self.assertEqual(len(self._review_jobs()), 1)
        self.assertEqual(len(self._blocked_cases()), 1)


class ApprovingReviewDeliversTest(_Base):
    def _approve(self, **extra):
        answer = {"decision": "approve", "fields": [],
                  "coverage": {"documents_read": 1}}
        answer.update(extra)
        return answer

    def test_an_approving_review_re_drives_the_update_and_delivery(self):
        self._link()
        blocked = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(blocked["status"], "review_queued")

        with mock.patch.object(listing_review, "_complete",
                               return_value=self._approve()):
            progress = self._run(blocked["job"]["id"])

        handoff = progress["handoff"]
        self.assertEqual(handoff["status"], "queued")
        self.assertEqual(progress["listing_review"]["decision"], "approve")
        update_job = handoff["job_id"]
        self.assertIsNotNone(update_job)
        self.assertEqual([job["id"] for job in self._update_jobs()], [update_job])

        self._run(update_job)

        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertIsNotNone(revision)
        self.assertEqual(revision["review_decision"], "approve")
        # Delivery was reached: the Wix obligation was dispatched as a job.
        wix_job = self._jobs("sync_wix_listing")
        self.assertEqual(len(wix_job), 1)
        self.assertEqual(wix_job[0]["status"], "queued")
        deliveries = {row["target"]: row
                      for row in db.list_publication_deliveries(
                          self.slug, revision["id"])}
        self.assertIn("wix", deliveries)
        self.assertIn(deliveries["wix"]["state"], {"pending", "queued"})

    def test_an_approval_with_no_live_consumer_item_never_creates_one(self):
        result = operations_service.resume_automatic_after_review(
            self.slug, decision="approve", input_hash=self._candidate_hash())
        self.assertEqual(result["status"], "first_publish_required")
        self.assertEqual(self._update_jobs(), [])
        self.assertEqual(self._jobs("sync_wix_listing"), [])
        self.assertEqual(self._review_jobs(), [])

    def test_a_review_that_corrects_the_listing_delivers_its_own_result(self):
        self._link()
        (self.storage / "brochure.txt").write_text(
            "Two bedroom residences from 100,000 USD. Unit 3 is available.\n",
            encoding="utf-8",
        )
        queued = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(queued["status"], "review_queued")
        answer = {
            "decision": "approve",
            "fields": [{
                "name": "bathrooms", "action": "correct", "value": 3,
                "scope": "development",
                "evidence": {"document": "brochure.pdf",
                             "quote": "Unit 3 is available"},
            }],
            "coverage": {"documents_read": 1},
        }
        with mock.patch.object(listing_review, "_complete", return_value=answer):
            progress = self._run(queued["job"]["id"])

        # The decision authorizes the corrected candidate, so the update the
        # approval re-drove delivers without a second review.
        self.assertEqual(progress["handoff"]["status"], "queued")
        self._run(progress["handoff"]["job_id"])
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertIsNotNone(revision)
        self.assertEqual(revision["review_decision"], "approve")
        self.assertEqual(len(self._jobs("sync_wix_listing")), 1)
        self.assertEqual(self._review_jobs()[0]["id"], queued["job"]["id"])

    def test_the_first_publication_gate_is_unchanged(self):
        result = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(result["status"], "first_publish_required")
        self.assertEqual(result["reason"], "no live Susi or Casamigo item")
        self.assertEqual(self._review_jobs(), [])
        self.assertEqual(self._update_jobs(), [])


class RefusingReviewBlocksTest(_Base):
    def test_needs_evidence_records_the_reason_and_fields_without_delivery(self):
        self._link()
        fields = [{"name": "price_range", "action": "unresolved",
                   "reason_code": "price_conflict"}]
        self._decision("needs_evidence", fields=fields,
                       reason="the brochure and the price list disagree",
                       evidence_requests=["a current price list"])
        result = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(result["status"], "review_blocked")
        self.assertEqual(result["decision"], "needs_evidence")
        self.assertEqual(result["fields"], ["price_range"])
        self.assertEqual(self._update_jobs(), [])
        self.assertEqual(self._jobs("sync_wix_listing"), [])
        case = self._blocked_cases()[0]
        evidence = json.loads(case["evidence_json"])
        self.assertEqual(evidence["decision"], "needs_evidence")
        self.assertEqual(evidence["reason"],
                         "the brochure and the price list disagree")
        self.assertEqual(
            [(field["name"], field["action"]) for field in evidence["fields"]],
            [("price_range", "unresolved")],
        )
        self.assertEqual(evidence["evidence_requests"], ["a current price list"])
        self.assertIn("price_range", case["summary"])

    def test_a_refusal_is_recorded_and_not_overridden(self):
        self._link()
        self._decision("refuse", reason="this listing is not ours to publish")
        result = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(result["status"], "review_blocked")
        self.assertEqual(result["decision"], "refuse")
        self.assertEqual(self._update_jobs(), [])
        self.assertEqual(self._review_jobs(), [])
        case = self._blocked_cases()[0]
        self.assertIn("not ours to publish", case["summary"])

    def test_a_needs_evidence_review_job_records_the_block(self):
        self._link()
        queued = operations_service.queue_automatic_listing_update(self.slug)
        answer = {
            "decision": "needs_evidence",
            "reason": "no price is quoted in a readable source",
            "evidence_requests": ["a price list"],
            "coverage": {"documents_read": 1},
        }
        with mock.patch.object(listing_review, "_complete", return_value=answer):
            progress = self._run(queued["job"]["id"])
        self.assertEqual(progress["handoff"]["status"], "review_blocked")
        self.assertEqual(progress["handoff"]["decision"], "needs_evidence")
        self.assertIsNotNone(progress["handoff"]["review_case_id"])
        self.assertEqual(self._update_jobs(), [])
        self.assertEqual(self._jobs("sync_wix_listing"), [])
        case = self._blocked_cases()[0]
        self.assertIn("no price is quoted", case["summary"])

    def test_a_refuse_review_job_is_never_overridden(self):
        self._link()
        queued = operations_service.queue_automatic_listing_update(self.slug)
        answer = {"decision": "refuse", "fields": [],
                  "reason": "outside our mandate",
                  "coverage": {"documents_read": 1}}
        with mock.patch.object(listing_review, "_complete", return_value=answer):
            progress = self._run(queued["job"]["id"])
        self.assertEqual(progress["handoff"]["status"], "review_blocked")
        self.assertEqual(progress["handoff"]["decision"], "refuse")
        self.assertEqual(self._update_jobs(), [])
        self.assertEqual(db.get_latest_publication_revision(self.slug, "mcp"), None)


class AtlasObligationTest(_Base):
    def test_atlas_stays_blocked_and_is_never_delivered(self):
        self._link()
        queued = operations_service.queue_automatic_listing_update(self.slug)
        self._decision("approve")
        handoff = operations_service.resume_automatic_after_review(
            self.slug, decision="approve", input_hash=self._candidate_hash())
        self.assertEqual(handoff["status"], "queued")
        self._run(handoff["job"]["id"])

        revision = db.get_latest_publication_revision(self.slug, "mcp")
        atlas = db.get_publication_delivery(self.slug, revision["id"], "atlas")
        self.assertEqual(atlas["state"], "blocked")
        self.assertIn("no Atlas consumer adapter", atlas["last_error"])
        self.assertEqual(
            [job for job in db.list_jobs(dev_slug=self.slug, limit=200)
             if job["job_type"] == "sync_atlas_listing"], [])
        # The wix sibling in the same revision is dispatched normally.
        self.assertEqual(len(self._jobs("sync_wix_listing")), 1)


if __name__ == "__main__":
    unittest.main()
