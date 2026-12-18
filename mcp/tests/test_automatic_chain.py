# -*- coding: utf-8 -*-
"""Automatic source-change chain: source change -> publication -> delivery.

Owner decision 2026-12-18: the automatic path has no review decision or review
handoff. A source change runs READ -> WRITE -> CHECK directly and freezes the
result on the revision; the frozen bundle is what the Wix delivery writes.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (config, db, extract_info, job_service, llm_chain,
                        operations_service, wix_service)
from publication_flow_stub import flow_result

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

    def _link(self):
        db.save_wix_link(
            self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="item-1", link_state="linked",
        )

    def _jobs(self, job_type):
        return [job for job in db.list_jobs(dev_slug=self.slug, limit=200)
                if job["job_type"] == job_type]

    def _review_jobs(self):
        return self._jobs(operations_service.LISTING_REVIEW_JOB)

    def _update_jobs(self):
        return self._jobs(operations_service.AUTOMATIC_LISTING_UPDATE_JOB)

    def _run(self, job_id, flow=None):
        """Execute one queued job the way the worker does."""
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow or flow_result()) as flow_mock, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            progress = run_catalog_jobs.execute(db.get_job(job_id))
        return progress, flow_mock


class AutomaticDeliveryTest(_Base):
    def test_source_change_publishes_without_a_review_decision_and_queues_delivery(self):
        self._link()
        self.assertIsNone(db.get_listing_review_decision(self.slug, None, None))
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["job"]["job_type"],
                         operations_service.AUTOMATIC_LISTING_UPDATE_JOB)
        self.assertEqual(self._review_jobs(), [])

        progress, flow = self._run(result["job"]["id"])
        flow.assert_called_once_with(self.slug)
        self.assertEqual(progress["stage"], "complete")
        self.assertIn("confidence", progress)
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertIsNotNone(revision)
        self.assertEqual(revision["flow"], "read_write_check")
        self.assertEqual(revision["generated_content"]["flow"], "read_write_check")
        self.assertEqual(revision["generated_content"]["es"]["seo_title"], "Alpha | Tulum")
        self.assertEqual(revision["confidence"]["level"], "high")
        # Delivery was reached: the Wix obligation was dispatched as a job.
        wix_jobs = self._jobs("sync_wix_listing")
        self.assertEqual(len(wix_jobs), 1)
        self.assertEqual(wix_jobs[0]["status"], "queued")
        deliveries = {row["target"]: row
                      for row in db.list_publication_deliveries(
                          self.slug, revision["id"])}
        self.assertIn("wix", deliveries)
        self.assertIn(deliveries["wix"]["state"], {"pending", "queued"})
        self.assertEqual(self._review_jobs(), [])

    def test_a_stored_legacy_refusal_does_not_block_the_automatic_update(self):
        from mcp_server import listing_review

        self._link()
        payload = operations_service.build_mcp_generated_payload(self.slug)
        packet = listing_review.build_packet(self.slug, payload=payload)
        db.save_listing_review_decision({
            "dev_slug": self.slug,
            "input_hash": packet["input_hash"],
            "review_version": listing_review.REVIEW_VERSION,
            "decision": "refuse",
            "payload": {"decision": "refuse", "reason": "legacy refusal"},
            "model": "test",
            "created_at": db._now(),
        })
        result = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(result["status"], "queued")
        self._run(result["job"]["id"])
        self.assertIsNotNone(db.get_latest_publication_revision(self.slug, "mcp"))
        self.assertEqual(self._review_jobs(), [])


class NewListingAutomaticTest(_Base):
    def test_a_new_listing_publishes_automatically_without_review(self):
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["job"]["job_type"],
                         operations_service.LISTING_PUBLICATION_JOB)
        self.assertEqual(result["job"]["requested_by"], "scanner")
        self.assertEqual(self._review_jobs(), [])
        progress = db._decode_json(result["job"]["progress_json"])
        self.assertTrue(progress.get("first_publication"))
        self.assertTrue(progress.get("automatic"))
        self.assertEqual(self._update_jobs(), [])

        self._run(result["job"]["id"])
        revision = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertIsNotNone(revision)
        self.assertEqual(revision["flow"], "read_write_check")
        self.assertEqual(len(self._jobs("sync_wix_listing")), 1)
        self.assertEqual(self._review_jobs(), [])

    def test_a_rental_with_no_live_consumer_keeps_the_first_publication_gate(self):
        db.update_development_fields(self.slug, {"status": "Rental"})
        result = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(result["status"], "first_publish_required")
        self.assertEqual(result["reason"], "no live Susi or Casamigo item")
        self.assertEqual(self._jobs(operations_service.LISTING_PUBLICATION_JOB), [])
        self.assertEqual(self._update_jobs(), [])
        self.assertEqual(self._jobs("sync_wix_listing"), [])
        self.assertEqual(self._review_jobs(), [])


class AutomaticJobNoReviewTest(_Base):
    def _auto_job(self, *, key_suffix="one"):
        draft = operations_service._materialize_mcp_draft(
            self.slug, actor="scanner")
        progress = {
            "workflow": operations_service.LISTING_PUBLICATION_WORKFLOW,
            "confirmation": (
                f"{operations_service.AUTOMATIC_LISTING_UPDATE_CONFIRMATION_PREFIX}"
                f"{self.slug}"),
            "automatic_update": True,
            "reason": "source_change",
            "stage": "queued",
            "full_republish": False,
            "flow": "read_write_check",
            "mcp_draft_id": draft["id"],
            "mcp_revision": draft["revision"],
            "mcp_content_hash": draft["content_hash"],
            "checkpoints": {},
        }
        return job_service.enqueue(
            operations_service.AUTOMATIC_LISTING_UPDATE_JOB, self.slug,
            requested_by="scanner", progress=progress,
            idempotency_key=(
                f"auto-job:{self.slug}:{key_suffix}:"
                f"{draft['id']}:{draft['revision']}:{draft['content_hash']}"),
        )

    def test_an_automatic_job_succeeds_without_any_review_decision(self):
        self._link()
        job = self._auto_job()
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow_result()) as flow, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["id"], job["id"])
        self.assertEqual(result["status"], "succeeded")
        flow.assert_called_once_with(self.slug)
        self.assertEqual(result["progress"]["stage"], "complete")
        self.assertEqual(self._review_jobs(), [])
        self.assertIsNotNone(db.get_latest_publication_revision(self.slug, "mcp"))

    def test_a_provider_outage_defers_the_automatic_job(self):
        self._link()
        job = self._auto_job()
        failure = flow_result(
            status="failed", bundle=None,
            errors=["read model unavailable: every provider refused"],
            failure_kind="provider_unavailable",
        )
        with mock.patch.object(
                operations_service.read_write_check, "run",
                return_value=failure):
            outcome = run_catalog_jobs.run_once()
        self.assertEqual(outcome["id"], job["id"])
        self.assertEqual(outcome["status"], "queued")
        stored = db.get_job(job["id"])
        self.assertEqual(stored["status"], "queued")
        self.assertTrue(stored.get("available_at"))
        self.assertIn("provider_unavailable", stored["progress_json"])
        self.assertIn("every provider refused", stored["progress_json"])
        self.assertIsNone(db.get_latest_publication_revision(self.slug, "mcp"))

    def test_a_model_exception_provider_outage_is_recognised(self):
        self._link()
        job = self._auto_job()
        with mock.patch.object(
                operations_service.read_write_check, "run",
                side_effect=llm_chain.LLMUnavailable("every provider refused")):
            outcome = run_catalog_jobs.run_once()
        self.assertEqual(outcome["id"], job["id"])
        self.assertEqual(outcome["status"], "queued")
        self.assertTrue(job_service.is_provider_unavailable(
            llm_chain.LLMUnavailable("every provider refused")))


class FreezeAutomaticTest(_Base):
    def test_the_automatic_revision_freezes_bundle_facts_and_confidence(self):
        self._link()
        verified = {
            "size_m2": {"value": [68, 68], "quotes": [{"quote": "68 m2"}]},
            "bedrooms": {"value": [2, 2], "quotes": [{"quote": "two bedroom"}]},
            "delivery": {"value": {"year": 2027, "month": 12},
                         "quotes": [{"quote": "December 2027"}]},
            "bathrooms": None,
            "unit_types": {"value": ["2 Bedroom"], "quotes": []},
            "property_type": {"value": "Condo", "quotes": []},
            "amenities": None,
            "highlights": None,
            "interior_m2": None,
            "lot_area_m2": None,
            "parking": None,
            "total_units": None,
            "floors": None,
            "zone": None,
            "developer": None,
        }
        flow = flow_result(
            bundle={
                "seo_title": "Frozen alpha", "meta_description": "Frozen meta",
                "intro_html": "<p>Alpha intro</p>",
                "description_html": "<p>Alpha description</p>",
                "amenities_html": "",
                "es": {"seo_title": "Alpha congelado",
                       "description_html": "<p>Descripción congelada</p>"},
            },
            verified_facts=verified,
            confidence={"level": "medium",
                        "reasons": ["sources may be outdated"],
                        "sources_newest": "2024-01-01"},
            spec_rows={"en": [{"label": "Area", "value": "68 m²"}], "es": []},
            audit=[{"round": "check", "field": "bathrooms",
                    "problem": "bathroom count unclear", "kind": "fact_suspicion"}],
            removed_sentences=["Removed claim."],
            fact_status={"size_m2": "verified", "bathrooms": "doubtful"},
            sources_newest="2024-01-01",
        )
        result = operations_service.queue_automatic_listing_update(self.slug)
        self.assertEqual(result["status"], "queued")
        progress, _ = self._run(result["job"]["id"], flow=flow)

        revision = db.get_latest_publication_revision(self.slug, "mcp")
        frozen = revision["generated_content"]
        self.assertEqual(frozen["seo_title"], "Frozen alpha")
        self.assertEqual(frozen["description_html"], "<p>Alpha description</p>")
        self.assertEqual(frozen["es"]["seo_title"], "Alpha congelado")
        self.assertEqual(frozen["verified_facts"]["size_m2"]["value"], [68, 68])
        self.assertEqual(frozen["confidence"]["level"], "medium")
        self.assertTrue(frozen["audit"][0]["field"])
        self.assertEqual(frozen["removed_sentences"], ["Removed claim."])
        self.assertEqual(frozen["flow"], "read_write_check")
        self.assertEqual(revision["confidence"]["level"], "medium")
        self.assertEqual(progress["confidence"]["level"], "medium")

        structured = revision["payload"]["structured"]
        self.assertEqual(structured["size_m2_min"], 68)
        self.assertEqual(structured["size_m2_max"], 68)
        self.assertEqual(structured["bedrooms_min"], 2)
        self.assertEqual(structured["bedrooms_max"], 2)
        self.assertEqual(structured["delivery"], "December 2027")
        self.assertEqual(structured["unit_types"], "2 Bedroom")
        # Verified or absent, an unverified fact is null in the payload.
        self.assertIsNone(structured.get("bathrooms"))
        self.assertIsNone(structured.get("garage_spaces"))


class AtlasObligationTest(_Base):
    def test_atlas_stays_blocked_and_is_never_delivered(self):
        self._link()
        queued = operations_service.queue_automatic_listing_update(self.slug)
        self._run(queued["job"]["id"])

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
