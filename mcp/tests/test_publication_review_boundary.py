# -*- coding: utf-8 -*-
"""Publication boundary after owner decision 2026-12-18: READ -> WRITE -> CHECK.

There is no review decision and no review handoff on a publication path: the
publication worker runs `read_write_check.run(slug)` directly, freezes its
bundle/facts/confidence on the revision and publishes from verified facts. The
identity/policy hard gates (validation, price, city, listing type, rental
refusal, mapping) remain in the preflight.
"""
from __future__ import annotations

import copy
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
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_boundary", _WORKER_PATH)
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
            "modified_time": "2026-12-01T00:00:00Z",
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

    def _draft(self):
        return operations_service.generate_mcp_draft(self.slug, actor="test")

    def _job_for(self, draft, **extra_progress):
        progress = {
            "draft_id": draft["id"], "revision": draft["revision"],
            "content_hash": draft["content_hash"],
            "mcp_draft_id": draft["id"], "mcp_revision": draft["revision"],
            "mcp_content_hash": draft["content_hash"],
            **extra_progress,
        }
        return {
            "id": 9001, "dev_slug": self.slug, "requested_by": "test",
            "progress_json": json.dumps(progress),
        }

    def _revisions(self):
        return db.get_conn().execute(
            "SELECT COUNT(*) FROM publication_revisions WHERE dev_slug=? AND target='mcp'",
            (self.slug,),
        ).fetchone()[0]


class RetiredReviewGateTest(_Base):
    def test_a_stored_refusal_does_not_block_queueing_or_publication(self):
        self._link()
        self._draft()
        db.save_listing_review_decision({
            "dev_slug": self.slug, "input_hash": "legacy-input-hash",
            "review_version": "listing-review-1",
            "decision": "refuse",
            "payload": {"decision": "refuse", "reason": "legacy refusal"},
            "model": "test", "created_at": db._now(),
        })
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        self.assertEqual(queued["status"], "queued")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow_result()) as flow, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            progress = operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]))
        flow.assert_called_once_with(self.slug)
        self.assertEqual(progress["stage"], "complete")
        self.assertIsNotNone(db.get_latest_publication_revision(self.slug, "mcp"))

    def test_no_review_decision_is_needed_for_the_automatic_path(self):
        self._link()
        self.assertIsNone(db.get_listing_review_decision(self.slug, None, None))
        result = operations_service.queue_automatic_listing_update(
            self.slug, actor="scanner")
        self.assertEqual(result["status"], "queued")
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "listing_review"], [])


class HardGateTest(_Base):
    def test_read_only_preflight_previews_regeneration_with_saved_overrides(self):
        generated = operations_service.build_mcp_generated_payload(self.slug)
        stale = copy.deepcopy(generated)
        stale["structured"]["garage_spaces"] = 9
        overrides = {"development": {"summary": "Reviewed summary"}}
        saved = db.save_publication_draft(
            self.slug, "mcp", generated_payload=stale, overrides=overrides,
            effective_payload=operations_service._merge(stale, overrides),
            validation_result={"valid": True}, content_hash="old")
        preview = operations_service.listing_publication_preflight(self.slug)
        self.assertEqual(db.get_publication_draft(self.slug, "mcp")["id"], saved["id"])
        self.assertEqual(preview["mcp_effective"]["structured"].get("garage_spaces"),
                         generated["structured"].get("garage_spaces"))
        self.assertEqual(preview["mcp_effective"]["development"]["summary"], "Reviewed summary")
        actual = operations_service.listing_publication_preflight(self.slug, materialize=True)
        self.assertEqual(preview["mcp_effective"]["structured"], actual["mcp_effective"]["structured"])
        self.assertEqual(preview["blockers"], actual["blockers"])

    def test_rental_listing_is_refused_by_the_preflight(self):
        db.update_development_fields(self.slug, {"status": "Rental"})
        payload = copy.deepcopy(operations_service.build_mcp_generated_payload(self.slug))
        payload.setdefault("structured", {})["listing_type"] = "Rental"
        payload["development"]["status"] = "Rental"
        preflight = operations_service.listing_publication_preflight(self.slug)
        self.assertFalse(preflight["ready"])
        codes = {item["code"] for item in preflight["blockers"]}
        self.assertIn("rental_listing", codes)
        with self.assertRaises(operations_service.PublicationBlocked):
            operations_service.publish_listing(
                self.slug, confirmation="publish-listing:alpha", actor="test")

    def test_invalid_payload_blocks_publication(self):
        payload = copy.deepcopy(operations_service.build_mcp_generated_payload(self.slug))
        payload["gallery"] = []
        db.save_publication_draft(
            self.slug, "mcp", generated_payload=payload, overrides={"gallery": []},
            effective_payload=payload, validation_result={"valid": True},
            content_hash="invalid-hash",
        )
        preflight = operations_service.listing_publication_preflight(self.slug)
        self.assertFalse(preflight["ready"])
        codes = {item["code"] for item in preflight["blockers"]}
        self.assertIn("images_required", codes)

    def test_worker_fails_clearly_when_the_draft_became_invalid(self):
        payload = copy.deepcopy(operations_service.build_mcp_generated_payload(self.slug))
        draft = db.save_publication_draft(
            self.slug, "mcp", generated_payload=payload, overrides={},
            effective_payload=payload, validation_result={"valid": True},
            content_hash="changed-hash",
        )
        with db.transaction() as conn:
            conn.execute(
                "UPDATE publication_drafts SET effective_payload_json=? WHERE id=?",
                (json.dumps({**payload, "gallery": []}), draft["id"]),
            )
        with self.assertRaises(ValueError) as raised:
            operations_service.complete_listing_publication(self._job_for(draft))
        self.assertIn("readiness changed", str(raised.exception))
        self.assertEqual(self._revisions(), 0)


class FlowFreezeAndFactsTest(_Base):
    def _custom_draft(self):
        payload = {
            "development": {
                "name": "Alpha", "location": "Tulum", "zone": "Old Zone",
                "property_type": "Condo", "status": "Presale",
                "listing_type": "Presale", "price_range": "MXN 3,150,000",
            },
            "structured": {
                "slug": "frozen-slug", "city": "frozen-city",
                "currency": "MXN", "listing_type": "Presale",
                "price_range": "MXN 3,150,000",
                "size_m2_min": 99, "size_m2_max": 99,
                "bedrooms_min": 9, "bedrooms_max": 9,
                "bathrooms": 9, "bathrooms_min": 9, "bathrooms_max": 9,
                "garage_spaces": 9, "garage_spaces_min": 9,
                "garage_spaces_max": 9,
                "delivery": "Old delivery", "unit_types": "Old layout",
                "amenities": ["old"], "lot_area_m2_min": 999,
                "lot_area_m2_max": 999,
            },
            "typed_facts": {},
        }
        return db.save_publication_draft(
            self.slug, "mcp", generated_payload=payload, overrides={},
            effective_payload=payload, validation_result={"valid": True},
            content_hash="custom-hash",
        )

    def test_freeze_carries_bundle_facts_confidence_and_payload_fields(self):
        draft = self._custom_draft()
        verified = {
            "size_m2": {"value": [68, 80], "quotes": [{"quote": "68 a 80 m2"}]},
            "bedrooms": {"value": [2, 3], "quotes": [{"quote": "2 a 3"}]},
            "bathrooms": None,
            "delivery": {"value": {"year": 2027, "month": 12},
                         "quotes": [{"quote": "December 2027"}]},
            "unit_types": {"value": ["2 Bedroom", "3 Bedroom"], "quotes": []},
            "amenities": {"value": ["pool", "gym"], "quotes": []},
            "property_type": {"value": "Condo", "quotes": []},
            "lot_area_m2": None,
            "parking": None,
            "interior_m2": None,
            "highlights": None,
            "total_units": None,
            "floors": None,
            "zone": {"value": "Region 15", "quotes": []},
            "developer": {"value": "Builder", "quotes": []},
        }
        flow = flow_result(
            bundle={
                "seo_title": "Frozen title", "meta_description": "Frozen meta",
                "intro_html": "<p>Intro</p>", "description_html": "<p>Description</p>",
                "amenities_html": "<ul><li>Pool</li></ul>",
                "es": {"seo_title": "Título congelado",
                       "meta_description": "Meta congelada",
                       "intro_html": "<p>Introducción</p>",
                       "description_html": "<p>Descripción</p>",
                       "amenities_html": "<ul><li>Alberca</li></ul>",
                       "price_display": "MXN 3,150,000"},
            },
            verified_facts=verified,
            confidence={"level": "low",
                        "reasons": ["doubtful core fact: bathrooms",
                                    "sentences removed from 2 blocks"],
                        "sources_newest": "2026-06-01"},
            spec_rows={"en": [{"label": "Area", "value": "68–80 m²"},
                              {"label": "Bathrooms", "value": "N/A"}], "es": []},
            audit=[{"round": "check", "field": "bathrooms",
                    "problem": "the source is ambiguous", "kind": "fact_suspicion"}],
            removals=[{"block": "intro_html", "sentence": "a", "removed": "a"},
                      {"block": "description_html", "sentence": "b", "removed": "b"}],
            removed_sentences=["a", "b"],
            fact_status={"bathrooms": "doubtful", "size_m2": "verified"},
            sources_newest="2026-06-01",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=flow) as run, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.complete_mcp_publication(
                self._job_for(draft))

        run.assert_called_once_with(self.slug)
        revision = result["publication_revision"]
        frozen = revision["generated_content"]
        self.assertEqual(frozen["seo_title"], "Frozen title")
        self.assertEqual(frozen["es"]["description_html"], "<p>Descripción</p>")
        self.assertEqual(frozen["verified_facts"]["size_m2"]["value"], [68, 80])
        self.assertEqual(frozen["confidence"]["level"], "low")
        self.assertEqual(frozen["confidence"]["reasons"],
                         ["doubtful core fact: bathrooms",
                          "sentences removed from 2 blocks"])
        self.assertEqual(frozen["spec_rows"]["en"][1]["value"], "N/A")
        self.assertEqual(frozen["audit"][0]["field"], "bathrooms")
        self.assertEqual(frozen["removed_sentences"], ["a", "b"])
        self.assertEqual(frozen["flow"], "read_write_check")
        self.assertEqual(revision["confidence"]["level"], "low")
        self.assertEqual(result["confidence"]["level"], "low")

        payload = revision["payload"]
        structured = payload["structured"]
        # Verified facts win.
        self.assertEqual(structured["size_m2_min"], 68)
        self.assertEqual(structured["size_m2_max"], 80)
        self.assertEqual(structured["bedrooms_min"], 2)
        self.assertEqual(structured["bedrooms_max"], 3)
        self.assertEqual(structured["delivery"], "December 2027")
        self.assertEqual(structured["unit_types"], "2 Bedroom, 3 Bedroom")
        self.assertEqual(structured["amenities"], ["pool", "gym"])
        self.assertEqual(structured["developer"], "Builder")
        self.assertEqual(structured["developer_name"], "Builder")
        # Unverified facts are null, never the stale draft value.
        self.assertIsNone(structured.get("bathrooms"))
        self.assertIsNone(structured.get("bathrooms_min"))
        self.assertIsNone(structured.get("bathrooms_max"))
        self.assertIsNone(structured.get("garage_spaces"))
        self.assertIsNone(structured.get("garage_spaces_min"))
        self.assertIsNone(structured.get("garage_spaces_max"))
        self.assertIsNone(structured.get("lot_area_m2_min"))
        self.assertIsNone(structured.get("lot_area_m2_max"))
        # No verified listed range: the price is cleared, never the catalog value.
        self.assertIsNone(structured.get("price_range"))
        self.assertEqual(structured.get("price_source"), "none")
        self.assertIsNone(payload["development"].get("price_range"))
        self.assertIsNone(structured.get("currency"))
        # Identity/policy fields stay frozen.
        self.assertEqual(structured.get("listing_type"), "Presale")
        self.assertEqual(payload["development"].get("listing_type"), "Presale")
        self.assertEqual(payload["development"].get("location"), "Tulum")
        self.assertEqual(structured.get("slug"), "frozen-slug")
        self.assertEqual(structured.get("city"), "frozen-city")


class IdempotencyTest(_Base):
    def test_same_source_fingerprint_and_flow_version_reuses_the_frozen_result(self):
        self._link()
        first_draft = db.save_publication_draft(
            self.slug, "mcp",
            generated_payload={"development": {"name": "Alpha", "location": "Tulum"},
                               "structured": {"currency": "USD", "price_range": "100,000 USD"}},
            overrides={},
            effective_payload={"development": {"name": "Alpha", "location": "Tulum"},
                               "structured": {"currency": "USD", "price_range": "100,000 USD"}},
            validation_result={"valid": True}, content_hash="idem-hash-1",
        )
        flow = flow_result()
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=flow) as run, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            operations_service.complete_mcp_publication(self._job_for(first_draft))
            self.assertEqual(run.call_count, 1)
            second_draft = db.save_publication_draft(
                self.slug, "mcp",
                generated_payload={"development": {"name": "Alpha", "location": "Tulum"},
                                   "structured": {"currency": "USD", "price_range": "100,000 USD"}},
                overrides={},
                effective_payload={"development": {"name": "Alpha", "location": "Tulum"},
                                   "structured": {"currency": "USD", "price_range": "100,000 USD"}},
                validation_result={"valid": True}, content_hash="idem-hash-2",
            )
            operations_service.complete_mcp_publication(self._job_for(second_draft))
            # Same sources and same flow version: no second model call.
            self.assertEqual(run.call_count, 1)
            # Bumping the flow version invalidates the frozen result.
            with mock.patch.object(
                    operations_service, "READ_WRITE_CHECK_FLOW_VERSION", "future"):
                operations_service._read_write_check_freeze(self.slug)
            self.assertEqual(run.call_count, 2)


class OutageAndFailureTest(_Base):
    def test_provider_outage_raises_the_existing_unavailable_error(self):
        self._link()
        draft = self._draft()
        failure = flow_result(
            status="failed", bundle=None,
            errors=["read model unavailable: every provider refused"],
            failure_kind="provider_unavailable",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=failure), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            with self.assertRaises(llm_chain.LLMUnavailable):
                operations_service.complete_mcp_publication(self._job_for(draft))
        self.assertEqual(self._revisions(), 0)

    def test_provider_outage_defers_the_durable_publication_job(self):
        self._link()
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        failure = flow_result(
            status="failed", bundle=None,
            errors=["check model unavailable: rate limit"],
            failure_kind="provider_unavailable",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=failure), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            outcome = run_catalog_jobs.run_once()
        self.assertEqual(outcome["status"], "queued")
        stored = db.get_job(queued["job"]["id"])
        self.assertEqual(stored["status"], "queued")
        self.assertTrue(stored.get("available_at"))
        self.assertEqual(self._revisions(), 0)

    def test_failed_flow_fails_the_job_clearly_with_no_revision(self):
        self._link()
        queued = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        failure = flow_result(
            status="failed", bundle=None,
            errors=["checker returned invalid JSON: two attempts failed"],
            failure_kind="failed",
        )
        with mock.patch.object(operations_service.read_write_check, "run",
                               return_value=failure), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            outcome = run_catalog_jobs.run_once()
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("checker returned invalid JSON", outcome["error"])
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "failed")
        self.assertEqual(self._revisions(), 0)
        self.assertEqual(db.list_publication_deliveries(self.slug), [])


class FreshnessFlowTest(_Base):
    def test_freshness_update_queues_without_review_and_reuses_the_freeze(self):
        self._link()
        first = operations_service.publish_listing(
            self.slug, confirmation="publish-listing:alpha", actor="test")
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow_result()) as run, \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            operations_service.complete_listing_publication(
                db.get_job(first["job"]["id"]))
            job_service.succeed(first["job"]["id"])
            self.assertEqual(run.call_count, 1)
            revision = db.get_latest_publication_revision(self.slug, "mcp")
            queued = operations_service.queue_freshness_update(
                self.slug, source_revision=revision["id"],
                freshness_state="stale")
            self.assertEqual(queued["status"], "queued")
            job = db.get_job(queued["job"]["id"])
            progress = run_catalog_jobs._run_auto_update_listing(job)
            self.assertEqual(progress["stage"], "complete")
            # Same source fingerprint and flow version: the frozen result is
            # reused and no second READ -> WRITE -> CHECK runs.
            self.assertEqual(run.call_count, 1)
        latest = db.get_latest_publication_revision(self.slug, "mcp")
        self.assertEqual(latest["flow"], "read_write_check")
        self.assertEqual(latest["generated_content"]["flow"], "read_write_check")


if __name__ == "__main__":
    unittest.main()
