# -*- coding: utf-8 -*-
"""§3A: a fact dispute is adjudicated, corrected and re-reviewed before publication.

These tests pin the orchestration loop in `complete_mcp_publication` and the
guard that keeps a disputed revision from being dispatched to a consumer.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (config, copy_review, db, listing_review,
                        operations_service, wix_service)

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_disputes", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)

SLUG = "dispute-fixture"

PAYLOAD = {
    "development": {"name": "Demo", "location": "Tulum"},
    "structured": {"unit_types": "1 Bedroom", "bathrooms": 1, "subject_kind": "development"},
    "typed_facts": {},
}
CORRECTED_PAYLOAD = {
    "development": {"name": "Demo", "location": "Tulum"},
    "structured": {"unit_types": "Studio, 1 Bedroom, 2 Bedroom", "bathrooms": 1,
                   "subject_kind": "development"},
    "typed_facts": {},
}
BUNDLE = {"description_html": "<p>Approved description.</p>", "meta_description": "m"}


def _blocked(dispute):
    return operations_service.PublicationCopyBlocked(
        SLUG,
        findings=[{"block": "description_html", "problem": "fact conflict",
                   "code": "fact_conflict", "dispute": dispute}],
        blockers=[{"code": "fact_conflict", "block": "description_html",
                   "field": dispute["field"], "problem": "fact conflict",
                   "dispute": dispute}],
    )


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": SLUG, "name": "Demo", "location": "Tulum",
             "zone": "Region 15", "property_type": "Condo", "status": "Presale"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(SLUG, {"data_state": "current"})
        text = Path(self.dir.name) / "brochure.txt"
        text.write_text("Unit types: Studio, 1 Bedroom, 2 Bedroom.",
                        encoding="utf-8")
        db.upsert_document({
            "dev_slug": SLUG, "drive_file_id": "d1", "drive_name": "brochure.pdf",
            "doc_type": "brochure", "md5": "md5-d1", "local_path": "docs/brochure.pdf",
            "text_path": str(text), "text_chars": 45,
        })
        self.draft = db.save_publication_draft(
            SLUG, "mcp", generated_payload=PAYLOAD, overrides={},
            effective_payload=PAYLOAD, validation_result={"valid": True},
            content_hash="draft-hash",
        )

    def _job(self):
        return {
            "id": 4242, "dev_slug": SLUG, "requested_by": "test",
            "progress_json": json.dumps({
                "draft_id": self.draft["id"],
                "revision": self.draft["revision"],
                "content_hash": self.draft["content_hash"],
                "allow_incomplete_review": True,
                "override_reason": "fixture",
            }),
        }

    def _dispute(self, field="unit_types"):
        return {"field": field, "block": "description_html", "locale": "en",
                "claim": "the copy names the layouts the source states",
                "structured_value": "1 Bedroom", "prose_values": [], "observed": [],
                "evidence_refs": [], "subject": "development",
                "fingerprint": f"fp-{field}"}

    def _revision_count(self):
        return db.get_conn().execute(
            "SELECT COUNT(*) FROM publication_revisions WHERE dev_slug=?",
            (SLUG,)).fetchone()[0]


class PublicationDisputeLoopTest(_Fixture):
    def test_a_corrected_dispute_rebuilds_the_payload_and_publishes_it(self):
        dispute = self._dispute()
        outcome = {"status": "corrected", "committed": True,
                   "resolutions": [{"field": "unit_types", "outcome": "corrected",
                                    "supported_value": "Studio, 1 Bedroom, 2 Bedroom",
                                    "prose_action": "regenerate",
                                    "dispute_fingerprint": "fp-unit_types"}],
                   "input_hash": "h-old", "corrected_input_hash": "h-new",
                   "attempts": 1, "reused": False, "reason": "corrected"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), BUNDLE]) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome) as resolve, \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD) as build:
            result = operations_service.complete_mcp_publication(self._job())

        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[1][0]["field"], "unit_types")
        # The corrected payload is rebuilt once in the loop (later state reads
        # may rebuild it again for display).
        self.assertIn(mock.call(SLUG), build.call_args_list)
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(result["publication_revision"]["payload"], CORRECTED_PAYLOAD)
        self.assertEqual(result["publication_revision"]["generated_content"], BUNDLE)
        self.assertEqual(self._revision_count(), 1)

    def test_a_confirmed_fact_re_gates_with_the_settled_resolutions(self):
        dispute = self._dispute("bathrooms")
        resolutions = [{"field": "bathrooms", "outcome": "confirmed",
                        "prose_action": "repair", "reason": "fact confirmed",
                        "dispute_fingerprint": "fp-bathrooms"}]
        outcome = {"status": "confirmed", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "confirmed"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), BUNDLE]) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome):
            result = operations_service.complete_mcp_publication(self._job())

        self.assertEqual(gate.call_count, 2)
        self.assertEqual(gate.call_args_list[1].kwargs.get("settled"), resolutions)
        self.assertEqual(result["publication_revision"]["payload"], PAYLOAD)

    def test_an_unresolved_dispute_names_the_conflict_and_publishes_nothing(self):
        # A hard-gate fact (currency) keeps blocking unresolved; a non-blocking
        # fact is retried and later withheld, so only the blocking field still
        # names the conflict and publishes nothing.
        dispute = self._dispute("currency")
        resolutions = [{"field": "currency", "outcome": "unresolved",
                        "prose_action": "withhold", "reason": "sources disagree",
                        "quote": "Prices in USD and MXN", "evidence": {"name": "brochure.pdf"},
                        "dispute_fingerprint": "fp-currency"}]
        outcome = {"status": "unresolved", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "sources disagree"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=_blocked(dispute)), \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome):
            with self.assertRaises(operations_service.PublicationFactDispute) as raised:
                operations_service.complete_mcp_publication(self._job())

        self.assertIn("currency", str(raised.exception))
        self.assertIn("brochure.pdf", str(raised.exception))
        self.assertEqual(self._revision_count(), 0)
        self.assertEqual(db.list_publication_deliveries(SLUG), [])

    def test_a_needs_evidence_dispute_publishes_without_the_unknown_fact(self):
        dispute = self._dispute("bathrooms")
        resolutions = [{"field": "bathrooms", "outcome": "needs_evidence",
                        "prose_action": "withhold", "reason": "no per-unit count",
                        "dispute_fingerprint": "fp-bathrooms"}]
        outcome = {"status": "needs_evidence", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "no per-unit count"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), BUNDLE]) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome), \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD):
            result = operations_service.complete_mcp_publication(self._job())

        self.assertEqual(gate.call_count, 2)
        self.assertEqual(result["publication_revision"]["payload"], CORRECTED_PAYLOAD)
        self.assertEqual(self._revision_count(), 1)

    def test_a_provider_outage_is_not_recorded_as_a_content_refusal(self):
        dispute = self._dispute()
        outcome = {"status": "unavailable", "committed": False, "resolutions": [],
                   "input_hash": "h", "attempts": 0, "reused": False,
                   "reason": "adjudication provider unavailable"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=_blocked(dispute)), \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome):
            with self.assertRaises(operations_service.PublicationCopyBlocked):
                operations_service.complete_mcp_publication(self._job())
        self.assertEqual(self._revision_count(), 0)

    def test_a_corrected_candidate_without_a_review_decision_is_reviewed(self):
        dispute = self._dispute()
        outcome = {"status": "corrected", "committed": True,
                   "resolutions": [{"field": "unit_types", "outcome": "corrected",
                                    "supported_value": "Studio, 1 Bedroom, 2 Bedroom",
                                    "prose_action": "regenerate",
                                    "dispute_fingerprint": "fp-unit_types"}],
                   "input_hash": "h-old", "corrected_input_hash": "h-new",
                   "attempts": 1, "reused": False, "reason": "corrected"}
        job = self._job()
        progress = json.loads(job["progress_json"])
        progress.pop("allow_incomplete_review")
        progress.pop("override_reason")
        job["progress_json"] = json.dumps(progress)
        calls = {"n": 0}

        def assert_publishable(dev_slug, payload, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise operations_service.PublicationReviewBlocked(
                    dev_slug, decision=None, reason="no decision yet")
            return {"input_hash": f"h-{calls['n']}",
                    "decision": "approve",
                    "effective_payload": payload, "omitted_fields": []}

        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), BUNDLE]), \
             mock.patch.object(operations_service, "assert_publishable",
                               side_effect=assert_publishable), \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome), \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD), \
             mock.patch.object(listing_review, "review_listing") as review:
            result = operations_service.complete_mcp_publication(job)

        review.assert_called_once_with(SLUG, apply=True, apply_readings=True)
        self.assertEqual(result["publication_revision"]["payload"], CORRECTED_PAYLOAD)

    def test_a_prose_only_refusal_is_not_treated_as_a_fact_dispute(self):
        block = operations_service.PublicationCopyBlocked(
            SLUG, findings=[{"block": "description_html",
                             "problem": "unsupported claim"}],
            blockers=[],
        )
        with mock.patch.object(operations_service, "ensure_approved_copy",
                               side_effect=block), \
             mock.patch.object(listing_review, "resolve_disputes") as resolve:
            with self.assertRaises(operations_service.PublicationCopyBlocked):
                operations_service.complete_mcp_publication(self._job())
        resolve.assert_not_called()

    def test_an_unresolved_fact_dispute_is_withheld_and_published(self):
        dispute = self._dispute("bathrooms")
        resolutions = [{"field": "bathrooms", "outcome": "resolved_unknown",
                        "prose_action": "withhold", "reason": "sources disagree",
                        "dispute_fingerprint": "fp-bathrooms"}]
        outcome = {"status": "resolved_unknown", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 2,
                   "reused": False, "reason": "sources disagree"}

        def resolve(_slug, disputes, **_kwargs):
            # The second adjudication persisted the unknown outcome itself.
            manifest = listing_review.source_manifest_hash(SLUG)
            db.record_listing_dispute({
                "dev_slug": SLUG, "fingerprint": "fp-bathrooms",
                "field": "bathrooms", "block": "description_html",
                "claim": dispute["claim"], "status": "unresolved",
                "outcome": "unresolved", "reason": "sources disagree",
                "input_hash": "h", "source_manifest_hash": manifest,
            })
            db.clear_listing_dispute(
                SLUG, "fp-bathrooms", "resolved_unknown",
                field="bathrooms", claim=dispute["claim"],
                outcome="resolved_unknown", prose_action="withhold",
                reason="sources disagree", count_attempt=True)
            return outcome

        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), BUNDLE]) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               side_effect=resolve), \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD):
            result = operations_service.complete_mcp_publication(self._job())

        self.assertEqual(gate.call_count, 2)
        self.assertEqual(self._revision_count(), 1)
        self.assertEqual(
            db.get_listing_dispute(SLUG, "fp-bathrooms")["status"],
            "resolved_unknown")
        self.assertIsNone(db.open_listing_dispute(SLUG))
        payload = result["publication_revision"]["payload"]
        self.assertNotIn("bathrooms", payload["structured"])
        self.assertIn("bathrooms", payload["_review_omitted_fields"])

    def test_the_first_unresolved_attempt_is_retried_then_published(self):
        dispute = self._dispute("bathrooms")
        unresolved_resolutions = [{
            "field": "bathrooms", "outcome": "unresolved",
            "prose_action": "withhold", "reason": "sources disagree",
            "dispute_fingerprint": "fp-bathrooms"}]
        unknown_resolutions = [{
            "field": "bathrooms", "outcome": "resolved_unknown",
            "prose_action": "withhold", "reason": "sources disagree",
            "dispute_fingerprint": "fp-bathrooms"}]
        outcomes = [
            {"status": "unresolved", "committed": False,
             "resolutions": unresolved_resolutions, "input_hash": "h",
             "attempts": 1, "reused": False, "reason": "sources disagree"},
            {"status": "resolved_unknown", "committed": False,
             "resolutions": unknown_resolutions, "input_hash": "h",
             "attempts": 2, "reused": False, "reason": "sources disagree"},
        ]
        calls = []

        def resolve(_slug, disputes, **_kwargs):
            calls.append(disputes)
            outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
            db.clear_listing_dispute(
                SLUG, "fp-bathrooms",
                "unresolved" if len(calls) == 1 else "resolved_unknown",
                field="bathrooms", claim=dispute["claim"],
                outcome=("unresolved" if len(calls) == 1 else "resolved_unknown"),
                prose_action="withhold", reason="sources disagree",
                count_attempt=True)
            return outcome

        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), _blocked(dispute), BUNDLE]) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               side_effect=resolve) as resolve_mock, \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD):
            result = operations_service.complete_mcp_publication(self._job())

        self.assertEqual(resolve_mock.call_count, 2)
        self.assertEqual([call.args[1][0]["field"] for call in resolve_mock.call_args_list],
                         ["bathrooms", "bathrooms"])
        self.assertEqual(gate.call_count, 3)
        self.assertEqual(self._revision_count(), 1)
        stored = db.get_listing_dispute(SLUG, "fp-bathrooms")
        self.assertEqual(stored["status"], "resolved_unknown")
        self.assertEqual(stored["attempts"], 2)
        self.assertIsNone(db.open_listing_dispute(SLUG))
        payload = result["publication_revision"]["payload"]
        self.assertNotIn("bathrooms", payload["structured"])
        self.assertIn("bathrooms", payload["_review_omitted_fields"])

    def test_an_unresolved_identity_dispute_still_blocks(self):
        dispute = self._dispute("currency")
        resolutions = [{"field": "currency", "outcome": "refused",
                        "prose_action": "withhold", "reason": "currency mismatch",
                        "dispute_fingerprint": "fp-currency"}]
        outcome = {"status": "refused", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "currency mismatch"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=_blocked(dispute)), \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome):
            with self.assertRaises(operations_service.PublicationFactDispute):
                operations_service.complete_mcp_publication(self._job())
        self.assertEqual(self._revision_count(), 0)

    def test_budget_exhausted_non_identity_dispute_is_withheld_and_published(self):
        dispute = self._dispute("bathrooms")
        manifest = listing_review.source_manifest_hash(SLUG)
        for _ in range(2):
            db.record_listing_dispute({
                "dev_slug": SLUG, "fingerprint": "fp-bathrooms",
                "field": "bathrooms", "block": "description_html",
                "claim": dispute["claim"], "status": "unresolved",
                "outcome": "unresolved", "reason": "sources disagree",
                "input_hash": "old-hash", "source_manifest_hash": manifest,
            })
        resolutions = [{"field": "bathrooms", "outcome": "confirmed",
                        "prose_action": "repair", "reason": "fact confirmed",
                        "dispute_fingerprint": "fp-bathrooms"}]
        outcome = {"status": "confirmed", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "confirmed"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute), _blocked(dispute),
                             _blocked(dispute), _blocked(dispute),
                             _blocked(dispute), BUNDLE]) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome), \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD):
            result = operations_service.complete_mcp_publication(self._job())

        self.assertEqual(gate.call_count, 6)
        self.assertEqual(self._revision_count(), 1)
        stored = db.get_listing_dispute(SLUG, "fp-bathrooms")
        self.assertEqual(stored["status"], "resolved_unknown")
        self.assertEqual(stored["attempts"], 2)
        self.assertIsNone(db.open_listing_dispute(SLUG))
        payload = result["publication_revision"]["payload"]
        self.assertNotIn("bathrooms", payload["structured"])
        self.assertIn("bathrooms", payload["_review_omitted_fields"])

    def test_budget_exhausted_before_two_adjudications_raises_retryable(self):
        dispute = self._dispute("bathrooms")
        resolutions = [{"field": "bathrooms", "outcome": "confirmed",
                        "prose_action": "repair", "reason": "fact confirmed",
                        "dispute_fingerprint": "fp-bathrooms"}]
        outcome = {"status": "confirmed", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "confirmed"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=[_blocked(dispute)] * 5) as gate, \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome) as resolve, \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value=CORRECTED_PAYLOAD):
            with self.assertRaises(operations_service.PublicationFactDispute) as raised:
                operations_service.complete_mcp_publication(self._job())

        self.assertEqual(resolve.call_count, 4)
        self.assertEqual(gate.call_count, 5)
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(raised.exception.reason,
                         "dispute budget exhausted before adjudication")
        self.assertIsNone(db.get_listing_dispute(SLUG, "fp-bathrooms"))
        self.assertIsNone(db.open_listing_dispute(SLUG))
        self.assertEqual(self._revision_count(), 0)
        self.assertEqual(db.list_publication_deliveries(SLUG), [])

    def test_budget_exhausted_identity_dispute_still_blocks(self):
        dispute = self._dispute("currency")
        resolutions = [{"field": "currency", "outcome": "confirmed",
                        "prose_action": "repair", "reason": "still blocked",
                        "dispute_fingerprint": "fp-currency"}]
        outcome = {"status": "confirmed", "committed": False,
                   "resolutions": resolutions, "input_hash": "h", "attempts": 1,
                   "reused": False, "reason": "confirmed"}
        with mock.patch.object(
                operations_service, "ensure_approved_copy",
                side_effect=_blocked(dispute)), \
             mock.patch.object(listing_review, "resolve_disputes",
                               return_value=outcome):
            with self.assertRaises(operations_service.PublicationFactDispute):
                operations_service.complete_mcp_publication(self._job())
        self.assertEqual(self._revision_count(), 0)


class DisputedRevisionGuardTest(_Fixture):
    def test_dispatch_refuses_a_revision_while_a_dispute_is_open(self):
        created = db.create_publication_with_deliveries(
            SLUG, "mcp", payload=PAYLOAD, content_hash="h1",
            delivery_targets=["wix"], generated_content=BUNDLE,
        )
        revision = created["revision"]
        db.record_listing_dispute({
            "dev_slug": SLUG, "fingerprint": "fp-bathrooms", "field": "bathrooms",
            "claim": "bathrooms conflict", "status": "unresolved",
            "outcome": "unresolved", "reason": "sources disagree",
        })
        result = operations_service.dispatch_deliveries(SLUG, revision["id"])
        entry = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertEqual(entry["status"], "blocked_by_dispute")
        self.assertIn("fact_dispute", entry["reason"])
        jobs = [job for job in db.list_jobs(dev_slug=SLUG)
                if job["job_type"] == "sync_wix_listing"]
        self.assertEqual(jobs, [])

    def test_the_delivery_worker_refuses_before_the_copy_gate(self):
        created = db.create_publication_with_deliveries(
            SLUG, "mcp", payload=PAYLOAD, content_hash="h1",
            delivery_targets=["wix"], generated_content=BUNDLE,
        )
        revision = created["revision"]
        db.record_listing_dispute({
            "dev_slug": SLUG, "fingerprint": "fp-bathrooms", "field": "bathrooms",
            "claim": "bathrooms conflict", "status": "unresolved",
            "outcome": "unresolved", "reason": "sources disagree",
        })
        job = {
            "id": 99, "dev_slug": SLUG,
            "progress_json": json.dumps({
                "mcp_publication_revision_id": revision["id"],
                "confirmation": wix_service.confirmation_token(SLUG),
            }),
        }
        with mock.patch.object(operations_service, "ensure_approved_copy") as gate:
            with self.assertRaises(run_catalog_jobs.JobExecutionError) as raised:
                run_catalog_jobs._run_wix_sync(job)
        gate.assert_not_called()
        self.assertIn("fact_dispute", str(raised.exception))
        delivery = db.list_publication_deliveries(SLUG, revision["id"])
        self.assertEqual(delivery[0]["state"], "failed")
        self.assertIn("fact_dispute", delivery[0]["last_error"])


if __name__ == "__main__":
    unittest.main()
