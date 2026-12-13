# -*- coding: utf-8 -*-
"""S8 (§3c): one approval boundary for every publication path.

A publication revision is an approval. `operations_service.assert_publishable`
reads the listing review's decision for the exact payload being published, and
every path that creates a revision or queues a consumer passes through it:

* a `refuse` blocks, with no override;
* `needs_evidence` and "no decision" block every automatic path and need an
  explicit operator override with a non-empty reason, recorded on the revision;
* an `approve` / `approve_with_omissions` is allowed, and an omitted field the
  payload still carries blocks;
* the worker re-checks immediately before the revision is created.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import catalog, config, db, extract_info, job_service
from mcp_server import facts, listing_review, operations_service, wix_service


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
        # this file pins the fact-review boundary at the same call sites.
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

    def _draft(self):
        return operations_service.generate_mcp_draft(self.slug, actor="test")

    def _decision(self, payload, decision, *, fields=None, reason="test reason"):
        packet = listing_review.build_packet(self.slug, payload=payload)
        db.save_listing_review_decision({
            "dev_slug": self.slug,
            "input_hash": packet["input_hash"],
            "review_version": listing_review.REVIEW_VERSION,
            "decision": decision,
            "payload": {"decision": decision, "fields": fields or [],
                        "reason": reason},
            "model": "test",
            "created_at": db._now(),
        })
        return packet["input_hash"]

    def _job_for(self, draft, *, allow_incomplete_review=False,
                 override_reason=None):
        progress = {
            "draft_id": draft["id"], "revision": draft["revision"],
            "content_hash": draft["content_hash"],
            # `complete_listing_publication` reads the mcp_* keys.
            "mcp_draft_id": draft["id"], "mcp_revision": draft["revision"],
            "mcp_content_hash": draft["content_hash"],
        }
        if allow_incomplete_review:
            progress["allow_incomplete_review"] = True
            progress["override_reason"] = override_reason
        return {
            "id": 9001, "dev_slug": self.slug, "requested_by": "test",
            "progress_json": json.dumps(progress),
        }

    def _revisions(self):
        return db.get_conn().execute(
            "SELECT COUNT(*) FROM publication_revisions WHERE dev_slug=? AND target='mcp'",
            (self.slug,),
        ).fetchone()[0]


class RefusalTest(_Base):
    def test_a_refusal_blocks_publish_listing_queueing(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(draft["effective_payload"], "refuse",
                       reason="not ours to publish")
        with self.assertRaises(operations_service.PublicationReviewBlocked) as caught:
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(caught.exception.decision, "refuse")
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == operations_service.LISTING_PUBLICATION_JOB], [])

    def test_a_refusal_blocks_the_worker_with_no_revision_or_delivery(self):
        draft = self._draft()
        self._decision(draft["effective_payload"], "refuse")
        job = self._job_for(draft)
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.complete_mcp_publication(job)
        self.assertEqual(self._revisions(), 0)
        self.assertEqual(db.list_publication_deliveries(self.slug), [])
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "sync_wix_listing"], [])

    def test_an_override_does_not_clear_a_refusal(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(draft["effective_payload"], "refuse")
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test",
                allow_incomplete_review=True, override_reason="please publish",
            )


class NeedsEvidenceTest(_Base):
    def test_needs_evidence_blocks_the_automatic_path(self):
        self._link()
        payload = operations_service.build_mcp_generated_payload(self.slug)
        self._decision(payload, "needs_evidence")
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")
        self.assertEqual(result["status"], "review_blocked")
        self.assertEqual(result["decision"], "needs_evidence")

    def test_an_override_without_a_reason_blocks(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(draft["effective_payload"], "needs_evidence")
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test",
                allow_incomplete_review=True, override_reason="   ",
            )

    def test_an_override_with_a_reason_publishes_and_records_it(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(draft["effective_payload"], "needs_evidence")
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test",
            allow_incomplete_review=True, override_reason="operator accepts",
        )
        self.assertEqual(queued["status"], "queued")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}):
            operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertEqual(revision["review_decision"], "needs_evidence")
        self.assertEqual(revision["review_override_reason"], "operator accepts")
        self.assertTrue(revision["review_input_hash"])


class NoReviewTest(_Base):
    def test_no_review_queues_the_review_instead_of_stopping(self):
        self._link()
        self.assertEqual(
            db.get_listing_review_decision(self.slug, None, None), None)
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")
        # A missing decision is a missing step, not a human decision: the chain
        # hands off to the durable review instead of stopping here.
        self.assertEqual(result["status"], "review_queued")
        self.assertFalse(result["already_active"])
        jobs = [j for j in db.list_jobs(dev_slug=self.slug)
                if j["job_type"] == operations_service.LISTING_REVIEW_JOB]
        self.assertEqual([j["id"] for j in jobs], [result["job"]["id"]])

    def test_the_operator_override_path_publishes_and_records_it(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test",
            allow_incomplete_review=True, override_reason="operator accepts",
        )
        self.assertEqual(queued["status"], "queued")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}):
            operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertEqual(revision["review_decision"], "operator_override")
        self.assertEqual(revision["review_override_reason"], "operator accepts")


class ApprovalTest(_Base):
    def test_an_approving_review_is_allowed_and_recorded(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        input_hash = self._decision(draft["effective_payload"], "approve")
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(queued["status"], "queued")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}):
            operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertEqual(revision["review_input_hash"], input_hash)
        self.assertEqual(revision["review_decision"], "approve")
        self.assertIsNone(revision["review_override_reason"])


class OmissionAuthorizationTest(_Base):
    """§3c S8: an omission is part of the authorisation, not a veto.

    The reviewer's `omit` means "do not publish this value". The candidate keeps
    an approved value for a fact the fresh composition withheld, so a boundary
    that refused while the omitted field was present could never be satisfied:
    the review had to approve a payload nobody could produce. The published
    payload is now the reviewed candidate minus the omitted fields.
    """

    def _publish(self, fields, *, decision="approve_with_omissions"):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        input_hash = self._decision(draft["effective_payload"], decision, fields=fields)
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(queued["status"], "queued")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}):
            operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        job_service.succeed(queued["job"]["id"])
        return draft, input_hash, db.get_latest_publication_revision(
            self.slug, "mcp")

    def _size_readings(self):
        for field, value in (("size_m2_min", 50), ("size_m2_max", 80)):
            db.save_fact_reading({
                "dev_slug": self.slug, "field_name": field, "scope": "development",
                "value": value, "source_label": "operator", "method": "operator",
                "source_quote": "operator verified the built area",
                "reading_version": facts.READING_VERSION,
            })

    def test_an_omitted_field_is_withheld_from_the_published_payload(self):
        draft, input_hash, revision = self._publish([
            {"name": "price_range", "action": "omit", "reason_code": "price_review"},
        ])
        # The candidate still carries it: that is the whole point.
        self.assertIsNotNone(
            draft["effective_payload"]["structured"].get("price_range"))
        payload = revision["payload"]
        self.assertNotIn("price_range", payload["structured"])
        self.assertNotIn("price", payload["structured"])
        self.assertNotIn("price_range", payload)
        self.assertNotIn("price_range", payload["development"])
        # The price fact is withheld from the payload; the typed view says so
        # without carrying an amount.
        self.assertNotIn("price", payload["typed_facts"])
        self.assertEqual(payload["typed_facts"]["price_status"], "on_request")
        self.assertIsNone(payload["typed_facts"].get("price"))
        self.assertEqual(revision["review_input_hash"], input_hash)
        self.assertEqual(revision["review_decision"], "approve_with_omissions")
        self.assertEqual(
            revision["review_omitted_fields"], ["price", "price_range"])

    def test_a_named_bound_withholds_both_bounds(self):
        self._size_readings()
        draft, _, revision = self._publish([
            {"name": "size_m2_max", "action": "omit", "reason_code": "conflict"},
        ])
        candidate = draft["effective_payload"]
        self.assertEqual(candidate["structured"]["size_m2_min"], 50)
        self.assertEqual(candidate["structured"]["size_m2_max"], 80)
        payload = revision["payload"]
        for container in (payload["structured"], payload):
            self.assertNotIn("size_m2_min", container)
            self.assertNotIn("size_m2_max", container)
        self.assertEqual(
            revision["review_omitted_fields"], ["size_m2_max", "size_m2_min"])
        # The typed view is recomposed, not left holding the pair.
        self.assertEqual(
            [area for area in payload["typed_facts"]["areas"]
             if area.get("kind") == "unspecified"], [])

    def test_the_published_payload_cannot_carry_an_omitted_field(self):
        _, input_hash, revision = self._publish([
            {"name": "price_range", "action": "omit", "reason_code": "price_review"},
        ])
        published = revision["payload"]
        # Replaying the decision on the approved payload removes nothing: the
        # check is structural, not a message.
        review = operations_service.assert_publishable(
            self.slug, published, actor="test",
            decision_input_hash=input_hash,
        )
        self.assertEqual(review["effective_payload"], published)
        self.assertEqual(review["omitted_fields"], [])

        tampered = json.loads(json.dumps(published))
        tampered["structured"]["price_range"] = "999,000 USD"
        with self.assertRaises(operations_service.PublicationReviewBlocked) as caught:
            operations_service.assert_publishable(
                self.slug, tampered, actor="test",
                decision_input_hash=input_hash,
            )
        self.assertIn("price_range", caught.exception.reason)

    def test_an_omission_the_payload_cannot_locate_blocks(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(
            draft["effective_payload"], "approve_with_omissions",
            fields=[{"name": "bedroom_count", "action": "omit",
                     "reason_code": "conflict"}],
        )
        with self.assertRaises(operations_service.PublicationReviewBlocked) as caught:
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertIn("bedroom_count", caught.exception.reason)
        self.assertEqual(self._revisions(), 0)

    def test_an_omitted_field_absent_from_the_payload_is_allowed(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(
            draft["effective_payload"], "approve_with_omissions",
            fields=[{"name": "lot_area_m2_min", "action": "omit",
                     "reason_code": "not_applicable"}],
        )
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(queued["status"], "queued")

    def test_the_freshness_path_republishes_the_withheld_payload(self):
        self._link()
        _, input_hash, revision = self._publish([
            {"name": "price_range", "action": "omit", "reason_code": "price_review"},
        ])
        result = operations_service.queue_freshness_update(
            self.slug, source_revision=revision["id"], freshness_state="stale")
        self.assertEqual(result["status"], "queued")
        # The new draft is the approved payload, unchanged: the freshness pass
        # adds no fact and resurrects no omission.
        draft = db.get_publication_draft(self.slug, "mcp")
        self.assertEqual(draft["effective_payload"], revision["payload"])


class FreshnessBoundaryTest(_Base):
    def _approved_revision(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        db.create_publication_with_deliveries(
            self.slug, "mcp", payload=draft["effective_payload"],
            content_hash=draft["content_hash"], delivery_targets=[],
            draft_id=draft["id"], draft_revision=draft["revision"],
            status="succeeded",
        )
        return draft["effective_payload"]

    def test_freshness_cannot_publish_a_refused_listing(self):
        self._link()
        payload = self._approved_revision()
        self._decision(payload, "refuse")
        result = operations_service.queue_freshness_update(
            self.slug, source_revision=1, freshness_state="stale")
        self.assertEqual(result["status"], "review_blocked")
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "auto_update_listing"], [])

    def test_freshness_with_an_approving_review_queues(self):
        self._link()
        payload = self._approved_revision()
        self._decision(payload, "approve")
        result = operations_service.queue_freshness_update(
            self.slug, source_revision=1, freshness_state="stale")
        self.assertEqual(result["status"], "queued")


class RecheckTest(_Base):
    def test_a_review_removed_between_queueing_and_execution_blocks(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        self._decision(draft["effective_payload"], "approve")
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(queued["status"], "queued")

        # The decision no longer exists for this input by the time the worker
        # runs (e.g. invalidated): the re-check must block.
        with db.transaction() as conn:
            conn.execute("DELETE FROM listing_review_decisions WHERE dev_slug=?",
                         (self.slug,))
        job = db.get_job(queued["job"]["id"])
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.complete_listing_publication(job)
        self.assertEqual(self._revisions(), 0)


class CorrectionAuthorizationTest(_Base):
    """§3f (S11): the review that corrects a listing publishes its own result.

    A review with `apply_readings=True` writes the corrections it asked for, so
    the candidate publication rebuilds afterwards is the *corrected* one. The
    approving decision must authorize that candidate, or every corrected listing
    would need a second review before it could publish.
    """

    def setUp(self):
        super().setUp()
        # The reviewer needs a quotable sentence that states the corrected value.
        (self.storage / "brochure.txt").write_text(
            "Two bedroom residences from 100,000 USD. Unit 3 is available.\n",
            encoding="utf-8",
        )

    def _review(self):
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
            return listing_review.review_listing(self.slug, apply_readings=True)

    def test_a_corrected_listing_publishes_without_a_second_review(self):
        self._link()
        reviewed = listing_review.build_packet(
            self.slug,
            payload=operations_service.build_mcp_generated_payload(self.slug),
        )["input_hash"]
        result = self._review()
        # The identity moved: the candidate publication asserts is the corrected
        # one, and the decision is stored under it.
        self.assertNotEqual(result["input_hash"], reviewed)
        self.assertEqual(result["payload"]["review_input_hash"], reviewed)

        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(queued["status"], "queued")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}):
            operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertEqual(revision["review_decision"], "approve")
        self.assertEqual(revision["review_input_hash"], result["input_hash"])

        # The automatic path agrees, on the same identity.
        self.assertEqual(
            db.get_listing_review_decision(
                self.slug, result["input_hash"], listing_review.REVIEW_VERSION,
            )["decision"], "approve")

    def test_an_unreviewed_change_after_the_correction_blocks_the_publish(self):
        self._review()
        operations_service.assert_publishable(
            self.slug, operations_service.build_mcp_generated_payload(self.slug),
            actor="test",
        )
        extract_info.store_extraction(
            self.slug, "brochure", "brochure",
            {"price_range": "130,000 - 150,000 USD", "currency": "USD",
             "description": "A useful description", "amenities": []}, "test",
        )
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(self._revisions(), 0)


class EntrypointSpyTest(_Base):
    """Each path that can create a revision or queue a consumer calls the boundary."""

    _ALLOWED = {"input_hash": "h", "decision": "approve", "override_reason": None}

    def test_publish_listing_asserts_the_boundary(self):
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        with mock.patch.object(operations_service, "assert_publishable",
                               return_value=self._ALLOWED) as spy:
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertGreaterEqual(spy.call_count, 1)

    def test_publish_mcp_asserts_the_boundary(self):
        draft = self._draft()
        with mock.patch.object(operations_service, "assert_publishable",
                               return_value=self._ALLOWED) as spy:
            operations_service.publish_mcp(
                self.slug, draft_id=draft["id"], revision=draft["revision"],
                payload_hash=draft["content_hash"], actor="test")
        self.assertGreaterEqual(spy.call_count, 1)

    def test_automatic_update_asserts_the_boundary(self):
        self._link()
        with mock.patch.object(operations_service, "assert_publishable",
                               return_value=self._ALLOWED) as spy:
            operations_service.queue_automatic_listing_update(self.slug)
        self.assertGreaterEqual(spy.call_count, 1)

    def test_queue_freshness_update_asserts_the_boundary(self):
        self._link()
        draft = operations_service._materialize_mcp_draft(self.slug, actor="test")
        db.create_publication_with_deliveries(
            self.slug, "mcp", payload=draft["effective_payload"],
            content_hash=draft["content_hash"], delivery_targets=[],
            draft_id=draft["id"], draft_revision=draft["revision"],
            status="succeeded",
        )
        with mock.patch.object(operations_service, "assert_publishable",
                               return_value=self._ALLOWED) as spy:
            operations_service.queue_freshness_update(
                self.slug, source_revision=1, freshness_state="stale")
        self.assertGreaterEqual(spy.call_count, 1)

    def test_complete_mcp_publication_asserts_the_boundary(self):
        draft = self._draft()
        with mock.patch.object(operations_service, "assert_publishable",
                               return_value=self._ALLOWED) as spy:
            operations_service.complete_mcp_publication(self._job_for(draft))
        self.assertGreaterEqual(spy.call_count, 1)

    def test_complete_listing_publication_asserts_the_boundary(self):
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test",
            allow_incomplete_review=True, override_reason="test fixture",
        )
        with mock.patch.object(operations_service, "assert_publishable",
                               return_value=self._ALLOWED) as spy, \
             mock.patch.object(
                 operations_service.investment_analysis_service, "run_stage",
                 return_value={"status": "reused"}):
            operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        self.assertGreaterEqual(spy.call_count, 1)


if __name__ == "__main__":
    unittest.main()
