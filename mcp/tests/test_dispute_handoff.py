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

from mcp_server import (config, copy_review, db, listing_review, llm_chain,
                        operations_service, wix_service)
from publication_flow_stub import flow_result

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


class PublicationDisputeLoopRetiredTest(_Fixture):
    def test_publication_runs_read_write_check_without_the_retired_loop(self):
        with mock.patch.object(listing_review, "resolve_disputes",
                               side_effect=AssertionError("retired dispute loop")), \
             mock.patch.object(listing_review, "review_listing",
                               side_effect=AssertionError("retired reviewer")), \
             mock.patch.object(copy_review, "review_copy",
                               side_effect=AssertionError("retired copy review")), \
             mock.patch.object(operations_service, "ensure_approved_copy",
                               side_effect=AssertionError("retired copy gate")), \
             mock.patch.object(operations_service.read_write_check, "run",
                               return_value=flow_result()) as flow, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.complete_mcp_publication(self._job())

        flow.assert_called_once_with(SLUG)
        self.assertEqual(self._revision_count(), 1)
        revision = db.get_latest_publication_revision(SLUG, "mcp")
        self.assertEqual(revision["flow"], "read_write_check")
        self.assertEqual(revision["generated_content"]["flow"], "read_write_check")
        self.assertEqual(result["publication_revision"]["id"], revision["id"])

    def test_a_provider_outage_is_not_recorded_as_a_content_refusal(self):
        failure = flow_result(
            status="failed", bundle=None,
            errors=["read model unavailable: every provider refused"],
            failure_kind="provider_unavailable",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=failure):
            with self.assertRaises(llm_chain.LLMUnavailable):
                operations_service.complete_mcp_publication(self._job())
        self.assertEqual(self._revision_count(), 0)
        self.assertEqual(db.list_publication_deliveries(SLUG), [])

class HistoricalDisputeDoesNotBlockTest(_Fixture):
    def _historical_dispute(self):
        db.record_listing_dispute({
            "dev_slug": SLUG, "fingerprint": "fp-bathrooms", "field": "bathrooms",
            "claim": "bathrooms conflict", "status": "unresolved",
            "outcome": "unresolved", "reason": "sources disagree",
        })

    def test_dispatch_ignores_a_historical_open_dispute(self):
        created = db.create_publication_with_deliveries(
            SLUG, "mcp", payload=PAYLOAD, content_hash="h1",
            delivery_targets=["wix"], generated_content=BUNDLE,
        )
        revision = created["revision"]
        self._historical_dispute()
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.dispatch_deliveries(SLUG, revision["id"])
        entry = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertNotEqual(entry["status"], "blocked_by_dispute")
        self.assertNotIn("fact_dispute", json.dumps(entry))
        jobs = [job for job in db.list_jobs(dev_slug=SLUG)
                if job["job_type"] == "sync_wix_listing"]
        self.assertEqual(len(jobs), 1)

    def test_the_delivery_worker_ignores_a_historical_open_dispute(self):
        created = db.create_publication_with_deliveries(
            SLUG, "mcp", payload=PAYLOAD, content_hash="h1",
            delivery_targets=["wix"], generated_content=BUNDLE,
        )
        revision = created["revision"]
        self._historical_dispute()
        job = {
            "id": 99, "dev_slug": SLUG,
            "progress_json": json.dumps({
                "mcp_publication_revision_id": revision["id"],
                "confirmation": wix_service.confirmation_token(SLUG),
            }),
        }
        delivered = {"status": "succeeded", "item_id": "wix-1", "published": True}
        with mock.patch.object(wix_service, "sync_development",
                               return_value=delivered) as sync:
            result = run_catalog_jobs._run_wix_sync(job)
        sync.assert_called_once()
        self.assertEqual(result["stage"], "wix_sync_complete")
        delivery = db.list_publication_deliveries(SLUG, revision["id"])
        self.assertEqual(delivery[0]["state"], "verified")


if __name__ == "__main__":
    unittest.main()
