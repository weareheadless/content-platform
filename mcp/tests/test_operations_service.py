# -*- coding: utf-8 -*-
"""Isolated tests for operations projections, drafts, and publication guards."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, drive, extract_info, job_service, operations_service, scanner_service
from mcp_server import config, investment_analysis_service, webflow_service, wix_service


class OperationsDbTest(unittest.TestCase):
    def _historical_webflow_job(self, dev_slug: str, draft: dict) -> dict:
        """Insert the pipeline row a pre-retirement `publish_webflow` job left.

        `publish_webflow` refuses to enqueue now (W1b), but the publication it
        started must still be completable and verifiable from its history row.
        """
        now = "2026-12-01T00:00:00+00:00"
        cursor = self.conn.execute(
            """INSERT INTO pipeline_jobs
                   (dev_slug, job_type, status, stage, progress_json, requested_by,
                    created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (dev_slug, "publish_webflow", "running", "publish_webflow",
             json.dumps({
                 "confirmation": True, "draft_id": draft["id"],
                 "revision": draft["revision"], "content_hash": draft["content_hash"],
             }), "test", now, now),
        )
        self.conn.commit()
        return {"job": db.get_job(cursor.lastrowid)}

    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()
        self.storage = Path(tempfile.mkdtemp())

    def tearDown(self):
        self.patcher.stop()
        self.conn.close()
        self.db_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)
        for path in self.storage.glob("*"):
            path.unlink(missing_ok=True)
        self.storage.rmdir()

    def add_ready_dev(self, slug="alpha"):
        db.insert_development({
            "slug": slug, "name": "Alpha", "location": "Tulum",
            "zone": "Quintana Roo", "summary": "Canonical summary",
        }, lifecycle_state="active", canonical_source="test")
        db.set_development_gmaps(
            slug, 20.2119, -87.4631, "Tulum",
            map_url="https://maps.app.goo.gl/example",
        )
        self.assertEqual(db.get_development(slug)["gmaps_url"], "https://maps.app.goo.gl/example")
        db.add_drive_mapping(
            slug, "folder", "https://drive.google.com/drive/folders/folder",
            mapping_state="verified", folder_kind="development_root", is_current=True,
        )
        brochure = self.storage / "brochure.pdf"
        brochure.write_bytes(b"brochure")
        db.upsert_document({
            "dev_slug": slug, "drive_file_id": "brochure", "drive_name": "Brochure.pdf",
            "doc_type": "brochure", "mime_type": "application/pdf",
            "local_path": str(brochure), "md5": "brochure-md5",
        })
        extract_info.store_extraction(
            slug, "brochure", "brochure",
            {"price_range": "100,000 - 120,000 USD", "currency": "USD",
             "description": "A useful description", "amenities": []}, "test",
        )
        for index in range(5):
            image = self.storage / f"image-{index}.jpg"
            image.write_bytes(b"image")
            db.upsert_document({
                "dev_slug": slug, "drive_file_id": f"image-{index}",
                "drive_name": f"Image {index}.jpg", "doc_type": "other",
                "mime_type": "image/jpeg", "local_path": str(image),
                "md5": f"image-md5-{index}", "is_real_estate": 1,
            })
        db.record_drive_scan_result(slug, "complete", 6, mapping_revision=1)
        self.assertTrue(db.mark_data_current(slug))
        db.upsert_source_membership(
            operations_service.SOURCE_KIND, "folder", folder_id="folder",
            observed_name="Alpha", mapped_dev_slug=slug, payload_hash="seed",
            status="mapped",
        )
        return db.get_development(slug)

    def test_readiness_requires_five_usable_images(self):
        dev = self.add_ready_dev()
        payload = operations_service.build_mcp_generated_payload(dev["slug"])
        result = operations_service.validate_mcp_payload(dev["slug"], payload)
        self.assertTrue(result["valid"])
        self.assertEqual(len(payload["gallery"]), 5)

        db.update_document_real_estate(dev["slug"], "image-0", False)
        payload = operations_service.build_mcp_generated_payload(dev["slug"])
        result = operations_service.validate_mcp_payload(dev["slug"], payload)
        self.assertFalse(result["valid"])
        self.assertIn("images_required", {item["code"] for item in result["blockers"]})

    def test_readiness_does_not_require_a_map_location(self):
        """A pin is an optional fact with an empty state, not a precondition.

        Blocking publication on it made the last mile need a human for every
        listing instead of only the ambiguous ones (§5.9 A2).
        """
        dev = self.add_ready_dev()
        db.clear_development_gmaps(dev["slug"])
        result = operations_service.validate_mcp_payload(
            dev["slug"], operations_service.build_mcp_generated_payload(dev["slug"]),
        )
        codes = {item["code"] for item in result["blockers"]}
        self.assertNotIn("location_required", codes)
        self.assertIn("location_optional", {item["code"] for item in result["warnings"]})

    def test_owner_fact_override_is_typed_auditable_and_applied_over_document_extracts(self):
        dev = self.add_ready_dev()
        quote = "350 m² built; 500 m² lot; 5 bedrooms; 4.5 bathrooms."
        result = operations_service.save_source_fact_overrides(
            dev["slug"],
            {"size_m2_min": 350, "size_m2_max": 350,
             "lot_area_m2_min": 500, "lot_area_m2_max": 500,
             "bedrooms_min": 5, "bedrooms_max": 5, "bathrooms": 4.5},
            source_label="Owner-provided property reference",
            source_quote=quote, actor="test-owner",
        )
        structured = result["structured"]
        self.assertEqual(structured["size_m2_min"], 350)
        self.assertEqual(structured["lot_area_m2_min"], 500)
        self.assertEqual(structured["bedrooms_min"], 5)
        self.assertEqual(structured["bathrooms"], 4.5)
        self.assertEqual(
            result["fact_overrides"]["lot_area_m2_min"]["source_quote"], quote,
        )

    def test_detail_state_reconciles_location_projection_changes(self):
        """A missing map point no longer blocks, but the state must still refresh.

        The projection records whether a pin exists; losing one is a real change
        even though publication is allowed without it.
        """
        dev = self.add_ready_dev()
        self.assertEqual(operations_service.get_state(dev["slug"])["mcp_state"], "ready")
        db.clear_development_gmaps(dev["slug"])
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["mcp_state"], "ready")
        self.assertGreaterEqual(state["mcp_warning_count"], 1)

    def test_drafts_keep_overrides_separate_and_reject_stale_saves(self):
        dev = self.add_ready_dev()
        generated = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        self.assertEqual(generated["revision"], 1)
        saved = operations_service.save_mcp_draft(
            dev["slug"], revision=1,
            overrides={"structured": {"description": "Operator description"}},
            actor="test",
        )
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["generated_payload"]["structured"]["description"], "A useful description")
        self.assertEqual(saved["effective_payload"]["structured"]["description"], "Operator description")
        with self.assertRaises(db.RevisionConflict):
            operations_service.save_mcp_draft(
                dev["slug"], revision=1, overrides={}, actor="stale-operator",
            )
        self.assertEqual(
            extract_info.get_extraction(dev["slug"], "brochure")["data"]["description"],
            "A useful description",
        )

    def test_document_category_review_persists_manual_override_through_ingestion(self):
        dev = self.add_ready_dev()
        payment_plan = self.storage / "payment-plan.pdf"
        payment_plan.write_bytes(b"payment plan")
        db.upsert_document({
            "dev_slug": dev["slug"], "drive_file_id": "payment-plan",
            "drive_name": "Payment Plan.pdf", "doc_type": "price_list",
            "mime_type": "application/pdf", "local_path": str(payment_plan),
            "md5": "payment-plan-md5",
        })

        before = operations_service.document_review(dev["slug"])
        row = next(item for item in before["documents"] if item["drive_file_id"] == "payment-plan")
        self.assertEqual(row["doc_type"], "price_list")
        self.assertEqual(row["extraction_status"], "not_run")
        self.assertTrue(row["file_url"].endswith("/documents/payment-plan/file"))

        result = operations_service.set_document_categories(
            dev["slug"],
            [{"drive_file_id": "payment-plan", "doc_type": "financing_plan"}],
            actor="test",
        )
        changed = next(item for item in result["documents"] if item["drive_file_id"] == "payment-plan")
        self.assertEqual(changed["doc_type"], "financing_plan")
        self.assertEqual(changed["effective_type"], "financing_plan")
        self.assertEqual(changed["doc_type_override"], "financing_plan")
        self.assertEqual(changed["category_source"], "manual")
        extract_info.store_extraction(
            dev["slug"], "payment-plan", "price_list",
            {"financing_plan": "20% down, balance on delivery"}, "test",
        )
        self.assertEqual(extract_info.get_extraction(dev["slug"], "payment-plan")["doc_type"], "financing_plan")
        self.assertIsNotNone(result["draft"]["id"])

        # A later scanner/upsert must not undo the operator's decision.
        db.upsert_document({
            "dev_slug": dev["slug"], "drive_file_id": "payment-plan",
            "drive_name": "Payment Plan.pdf", "doc_type": "price_list",
            "mime_type": "application/pdf", "local_path": str(payment_plan),
            "md5": "payment-plan-md5-new",
        })
        persisted = db.get_document_by_drive_id(dev["slug"], "payment-plan")
        self.assertEqual(persisted["doc_type"], "financing_plan")
        self.assertEqual(persisted["doc_type_override"], "financing_plan")
        self.assertEqual(
            extract_info.get_extraction(dev["slug"], "payment-plan")["doc_type"],
            "financing_plan",
        )
        refreshed = operations_service.document_review(dev["slug"])
        refreshed_row = next(item for item in refreshed["documents"] if item["drive_file_id"] == "payment-plan")
        self.assertEqual(refreshed_row["extraction_status"], "complete")
        self.assertIn("financing_plan", refreshed_row["extracted_fields"])
        self.assertTrue(any(
            event["event_type"] == "document_category_changed"
            for event in db.list_change_events(dev_slug=dev["slug"])
        ))

    def test_force_extraction_queues_one_full_pass_and_is_single_flight(self):
        dev = self.add_ready_dev()

        first = operations_service.queue_extraction(dev["slug"], actor="test")
        second = operations_service.queue_extraction(dev["slug"], actor="test")

        self.assertEqual(first["status"], "queued")
        self.assertEqual(second["status"], "already_active")
        self.assertEqual(first["job"]["id"], second["job"]["id"])
        progress = db._decode_json(db.get_job(first["job"]["id"])["progress_json"])
        self.assertTrue(progress["force_price"])
        self.assertTrue(progress["force_full"])
        self.assertEqual(progress["requested_from"], "operations_document_review")
        review = operations_service.document_review(dev["slug"])
        self.assertEqual(review["extraction_job"]["id"], first["job"]["id"])
        self.assertTrue(any(
            event["event_type"] == "extraction_requested"
            for event in db.list_change_events(dev_slug=dev["slug"])
        ))

    def test_force_extraction_worker_forwards_both_force_flags(self):
        dev = self.add_ready_dev()
        queued = operations_service.queue_extraction(dev["slug"], actor="test")

        import importlib.util
        worker_path = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
        spec = importlib.util.spec_from_file_location("force_extraction_worker", worker_path)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        with mock.patch.object(
            worker.sync, "sync_development",
            return_value={"price_range": 1, "description": 1},
        ) as sync_run, mock.patch.object(
            worker.investment_analysis_service, "run_stage",
            return_value={"status": "succeeded", "research_sources": 2},
        ) as analysis_run:
            result = worker.run_once()

        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(sync_run.call_args.kwargs["force_price"])
        self.assertTrue(sync_run.call_args.kwargs["force_full"])
        analysis_run.assert_called_once_with("alpha", force=True)
        self.assertEqual(result["progress"]["investment_analysis"]["research_sources"], 2)
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "succeeded")

    def test_investment_analysis_cache_reuses_only_researched_briefs(self):
        self.add_ready_dev()
        generated = {
            "investment_thesis_html": "<div>researched thesis</div>",
            "investment_summary_html": "<div>researched summary</div>",
            "research_sources": [],
            "city_research": {"sources": [{"public_url": "https://research.example/source"}]},
            "rating": "Fair",
        }
        first_generator = mock.Mock(return_value=generated)
        first = investment_analysis_service.get_or_generate(
            dev_slug="alpha", fingerprint="source-v1",
            generate=first_generator, force=True,
        )
        generator = mock.Mock(return_value=generated)
        second = investment_analysis_service.get_or_generate(
            dev_slug="alpha", fingerprint="source-v1",
            generate=generator,
        )

        self.assertEqual(first, generated)
        self.assertEqual(second, generated)
        first_generator.assert_called_once()
        generator.assert_not_called()
        self.assertEqual(
            db.get_investment_analysis_cache("alpha", "source-v1")["status"],
            "succeeded",
        )

    def test_brief_without_a_price_must_be_rated_insufficient(self):
        self.add_ready_dev()
        generated = {
            "investment_thesis_html": "<div>researched thesis</div>",
            "investment_summary_html": "<div>researched summary</div>",
            "research_sources": [{"url": "https://research.example/source"}],
            "city_research": {"sources": []},
            "rating": "Fair",
            "analysis_input": {"price_usd_min": None},
        }
        generator = mock.Mock(return_value=generated)
        with self.assertRaisesRegex(
            investment_analysis_service.InvestmentAnalysisError,
            "without a source price",
        ):
            investment_analysis_service.get_or_generate(
                dev_slug="alpha", fingerprint="source-v3",
                generate=generator, force=True,
            )
        # One automatic retry, then a failed cache row; no bad brief is stored.
        self.assertEqual(generator.call_count, 2)
        self.assertEqual(
            db.get_investment_analysis_cache("alpha", "source-v3")["status"],
            "failed",
        )

    def test_investment_analysis_cache_rejects_source_only_fallback(self):
        self.add_ready_dev()
        source_only = {
            "source_only": True,
            "investment_thesis_html": "<div>source-only fallback</div>",
            "investment_summary_html": "<div>source-only</div>",
        }
        with self.assertRaisesRegex(
            investment_analysis_service.InvestmentAnalysisError,
            "source-only fallback",
        ):
            investment_analysis_service.get_or_generate(
                dev_slug="alpha", fingerprint="source-v2",
                generate=lambda: source_only, force=True,
            )
        cached = db.get_investment_analysis_cache("alpha", "source-v2")
        self.assertEqual(cached["status"], "failed")

    def test_pipeline_state_uses_effective_draft_validation(self):
        dev = self.add_ready_dev()
        draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        saved = operations_service.save_mcp_draft(
            dev["slug"], revision=draft["revision"],
            overrides={"gallery": []}, actor="test",
        )
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(state["mcp_state"], "blocked")
        self.assertEqual(state["selected_images_count"], 0)

    def test_image_review_saves_source_backed_order_and_caption(self):
        dev = self.add_ready_dev()
        review = operations_service.get_mcp_image_review(dev["slug"])
        selected = [image for image in review["images"] if image["selected"]]
        self.assertEqual(len(selected), 5)
        reordered = list(reversed(selected))
        saved = operations_service.save_mcp_gallery(
            dev["slug"], revision=0,
            images=[
                {"id": reordered[0]["id"], "caption": "Primary view"},
                *[{"id": image["id"], "caption": image.get("caption") or ""}
                  for image in reordered[1:]],
            ],
            actor="test",
        )
        gallery = saved["draft"]["effective_payload"]["gallery"]
        self.assertEqual(gallery[0]["name"], reordered[0]["name"])
        self.assertEqual(gallery[0]["caption"], "Primary view")
        self.assertEqual(saved["images"]["images"][0]["id"], reordered[0]["id"])

    def test_image_review_supports_ten_curated_images(self):
        dev = self.add_ready_dev()
        for index in range(5, 10):
            image = self.storage / f"image-{index}.jpg"
            image.write_bytes(b"image")
            db.upsert_document({
                "dev_slug": dev["slug"], "drive_file_id": f"image-{index}",
                "drive_name": f"Image {index}.jpg", "doc_type": "other",
                "mime_type": "image/jpeg", "local_path": str(image),
                "md5": f"image-md5-{index}", "is_real_estate": 1,
            })

        review = operations_service.get_mcp_image_review(dev["slug"])
        selected = [image for image in review["images"] if image["usable"]][:10]
        saved = operations_service.save_mcp_gallery(
            dev["slug"], revision=0,
            images=[{"id": image["id"], "caption": image.get("caption") or ""}
                    for image in selected],
            actor="test",
        )

        self.assertEqual(len(saved["draft"]["effective_payload"]["gallery"]), 10)
        with self.assertRaises(ValueError):
            operations_service.save_mcp_gallery(
                dev["slug"], revision=saved["draft"]["revision"],
                images=[{"id": image["id"]} for image in selected] + [{"id": selected[0]["id"]}],
                actor="test",
            )

    def test_catalog_uses_source_listing_type_when_canonical_type_is_generic(self):
        dev = self.add_ready_dev()
        source_path = self.storage / "magia-brochure.txt"
        source_path.write_text(
            "Departamento en Venta en Condominio Example. "
            "Unidad lista para uso habitacional. "
            "Construction Size: 118 m². Two bedrooms and two bathrooms.",
            encoding="utf-8",
        )
        brochure = db.get_document_by_drive_id(dev["slug"], "brochure")
        db.upsert_document({
            **brochure, "text_path": str(source_path), "text_chars": source_path.stat().st_size,
        })
        db.update_development_fields(dev["slug"], {"status": "Development"})

        payload = operations_service.catalog.build_payload(
            db.get_development(dev["slug"]), include_published=False,
        )

        self.assertEqual(payload["structured"]["listing_type"], "Resale")
        self.assertEqual(payload["development"]["status"], "Resale")
        self.assertEqual(
            payload["structured"]["listing_type_evidence"][0]["basis"],
            "unit_for_sale_ready_for_occupancy",
        )

    def test_image_review_exposes_caption_ranked_recommendations(self):
        dev = self.add_ready_dev()
        db.update_document_caption(dev["slug"], "image-0", "interior",
                                   "Bathroom vanity and marble shower")
        db.update_document_caption(dev["slug"], "image-1", "amenity",
                                   "Swimming pool with lounge chairs and palm trees")
        db.update_document_caption(dev["slug"], "image-2", "showroom",
                                   "Bright bedroom with large windows")
        db.update_document_caption(dev["slug"], "image-3", "amenity",
                                   "Outdoor garden lounge with palm trees")
        db.update_document_caption(dev["slug"], "image-4", "interior",
                                   "Bathroom with a glass shower and vanity")

        review = operations_service.get_mcp_image_review(dev["slug"])
        recommended = [image for image in review["images"] if image["recommended"]]
        recommended_scenes = [
            operations_service.catalog.classifier.gallery_image_assessment(image)["scene"]
            for image in recommended
        ]

        self.assertEqual(review["selection_method"], "vision_caption_scene_diversity")
        self.assertEqual(review["recommended_count"], len(recommended))
        self.assertLessEqual(recommended_scenes.count("bathroom"), 1)
        self.assertIn("pool", recommended_scenes)
        self.assertIn("bedroom", recommended_scenes)
        self.assertIn("garden", recommended_scenes)
        self.assertTrue(all(image["recommendation_rank"] for image in recommended))

    def test_image_review_rejects_non_marketing_source_images(self):
        dev = self.add_ready_dev()
        db.update_document_real_estate(dev["slug"], "image-0", False)
        review = operations_service.get_mcp_image_review(dev["slug"])
        rejected = next(image for image in review["images"] if image["id"] == "image-0")
        self.assertFalse(rejected["usable"])
        self.assertIn("non-real-estate", rejected["rejection_reason"])
        with self.assertRaises(ValueError):
            operations_service.save_mcp_gallery(
                dev["slug"], revision=0, images=[{"id": "image-0"}], actor="test",
            )

    def test_webflow_payload_exposes_explicit_field_manifest(self):
        dev = self.add_ready_dev()
        payload = operations_service.build_webflow_generated_payload(dev["slug"])
        manifest = payload["field_manifest"]
        self.assertEqual(
            {entry["field_name"] for entry in manifest if entry["kind"] == "required"},
            {"name", "slug", "latitude", "longitude"},
        )
        self.assertIn("preserved-historical", {entry["kind"] for entry in manifest})
        validation = operations_service.validate_webflow_payload(dev["slug"], payload)
        self.assertEqual(validation["field_manifest"], manifest)

    def test_webflow_payload_does_not_overwrite_pipeline_owned_rich_fields(self):
        dev = self.add_ready_dev()
        payload = operations_service.build_webflow_generated_payload(dev["slug"])

        self.assertNotIn("introduction", payload["fields"])
        self.assertNotIn("investment-summary-html", payload["fields"])
        self.assertNotIn("financing-plans-html", payload["fields"])

    def test_mcp_text_sanitization_does_not_encode_apostrophes(self):
        value = "Tulum's Region 15"

        sanitized = operations_service._sanitize({
            "structured": {"description": value},
        })

        self.assertEqual(sanitized["structured"]["description"], value)

    def test_webflow_match_data_classifies_ambiguous_remote_candidates(self):
        dev = self.add_ready_dev()
        remote = {
            "status": "ok", "dev_slug": dev["slug"], "current": None,
            "candidates": [{"item_id": "one"}, {"item_id": "two"}],
            "excluded_candidates": [], "property_items": 2,
        }
        with mock.patch.object(
            operations_service.webflow_service,
            "property_listing_match_data", return_value=remote,
        ):
            result = operations_service.webflow_match_data(dev["slug"])
        self.assertEqual(result["match_state"], "ambiguous")
        self.assertEqual(result["property_items"], 2)

    def test_webflow_match_data_flags_a_missing_current_link(self):
        dev = self.add_ready_dev()
        remote = {
            "status": "ok", "dev_slug": dev["slug"],
            "current": {"name": "Missing Property Listing", "item_id": "gone"},
            "candidates": [{"item_id": "replacement"}],
            "excluded_candidates": [], "property_items": 1,
        }
        with mock.patch.object(
            operations_service.webflow_service,
            "property_listing_match_data", return_value=remote,
        ):
            result = operations_service.webflow_match_data(dev["slug"])
        self.assertEqual(result["match_state"], "stale_link")

    def test_pipeline_state_reports_consumer_states_not_a_webflow_state(self):
        dev = self.add_ready_dev()
        operations_service.rebuild_pipeline_state(dev["slug"])
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["wix_state"], "absent")
        self.assertEqual(state["casamigo_state"], "absent")
        self.assertNotIn("webflow_state", state)
        db.save_webflow_link(
            dev["slug"], operations_service.webflow_service.PROPERTY_COLLECTION,
            "collection", "item", link_state="verified", verified_by="test",
        )
        state = operations_service.get_state(dev["slug"])
        # A reviewed Casamigo/product link is a live consumer item.
        self.assertEqual(state["casamigo_state"], "live")
        self.assertEqual(state["wix_state"], "absent")

    def test_wix_state_is_live_for_a_linked_listings_item(self):
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="wix-item", link_state="linked",
        )
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["wix_state"], "live")
        self.assertEqual(state["casamigo_state"], "absent")

    def test_wix_state_is_draft_for_an_unpublished_listings_item(self):
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="wix-item", link_state="draft", last_sync_status="draft_saved",
        )
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["wix_state"], "draft")
        # A draft is not a live consumer item, so it is not in the summary count.
        self.assertNotIn(
            "live", {r["wix_state"]
                     for r in operations_service.list_development_states()["rows"]
                     if r["dev_slug"] == dev["slug"]},
        )

    def test_wix_state_is_retired_for_a_recipes_link(self):
        """A retired Editor `Recipes` row names an item the site does not render.

        Reporting it as `absent` would invite a second automatic create.
        """
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_SITE_ID, collection_id="Recipes",
            item_id="recipes-item", link_state="retired",
        )
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["wix_state"], "retired")
        self.assertEqual(state["casamigo_state"], "absent")

    def test_every_consumer_state_is_processing_while_a_publication_is_active(self):
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="wix-item", link_state="linked",
        )
        job_service.enqueue(
            operations_service.LISTING_PUBLICATION_JOB, dev["slug"],
            requested_by="test", idempotency_key=f"test-publish:{dev['slug']}",
            progress={"confirmation": f"publish-listing:{dev['slug']}"},
        )
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["wix_state"], "processing")
        self.assertEqual(state["casamigo_state"], "processing")
        summary = operations_service.summary()
        self.assertEqual(summary["wix_states"].get("processing"), 1)
        self.assertEqual(summary["casamigo_states"].get("processing"), 1)

    def test_a_non_consumer_job_does_not_report_processing(self):
        """`processing` follows today's consumer job types, not any active job."""
        dev = self.add_ready_dev()
        job_service.enqueue(
            "validate_ready", dev["slug"],
            requested_by="test", idempotency_key=f"test-validate:{dev['slug']}",
        )
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["wix_state"], "absent")
        self.assertEqual(state["casamigo_state"], "absent")

    def test_consumer_state_filters_apply_to_hydrated_rows(self):
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="wix-item", link_state="linked",
        )
        self.assertEqual(
            [row["dev_slug"] for row in operations_service.list_development_states(
                wix_state="live")["rows"]],
            [dev["slug"]],
        )
        self.assertEqual(
            operations_service.list_development_states(wix_state="draft")["total"], 0,
        )

    def test_pipeline_state_reports_webflow_diagnostics_without_blocking(self):
        """Webflow is disengaged: its validation is reported, never blocking.

        The Operations detail surfaces no longer show a Webflow state (W3b), but
        the preflight packet still carries its diagnostics and they must not stop
        a publication.
        """
        dev = self.add_ready_dev()
        preflight = operations_service.listing_publication_preflight(dev["slug"])
        self.assertNotIn(
            "webflow_link_required",
            {item["code"] for item in preflight["webflow_validation"]["blockers"]},
        )
        self.assertFalse(
            [item for item in preflight["blockers"] if str(item.get("code") or "").startswith("webflow_")],
            preflight["blockers"],
        )

    def test_pipeline_state_exposes_one_click_publication_action(self):
        dev = self.add_ready_dev()
        state = operations_service.get_state(dev["slug"])
        self.assertEqual(state["publication_action"]["state"], "ready")
        self.assertEqual(state["publication_action"]["label"], "Publish listing")
        self.assertEqual(state["publication_action"]["issues"], [])

    def test_verified_legacy_mcp_link_is_published_in_operations_filter(self):
        dev = self.add_ready_dev()
        db.save_webflow_link(
            dev["slug"], operations_service.webflow_service.MCP_COLLECTION,
            "mcp-collection", "mcp-item", link_state="verified", verified_by="test",
        )

        state = operations_service.get_state(dev["slug"])

        self.assertEqual(state["mcp_state"], "published")
        rows = db.list_pipeline_states(mcp_state="published")
        self.assertEqual(rows["total"], 1)
        self.assertEqual(rows["rows"][0]["dev_slug"], dev["slug"])

    def test_publication_action_does_not_block_on_a_webflow_pipeline_reason(self):
        """The missing-amenities fact used to arrive as a Webflow blocker.

        It is no longer a publication blocker: Webflow is disengaged and the
        MCP validation packet decides readiness.
        """
        dev = self.add_ready_dev()
        state = operations_service.get_state(dev["slug"])

        action = state["publication_action"]
        self.assertNotIn(
            "webflow_pipeline_blocked",
            {item.get("code") for item in action["issues"]},
        )
        self.assertNotEqual(action["state"], "review_required")

    def test_initialize_rebuilds_rows_missing_publication_action(self):
        dev = self.add_ready_dev()
        db.upsert_pipeline_state(dev["slug"], {"mcp_state": "ready"})
        with mock.patch.object(operations_service, "rebuild_pipeline_state") as rebuild:
            operations_service.initialize()
        rebuild.assert_called_once_with()

    def test_initialize_does_not_rebuild_legacy_published_mcp_without_location(self):
        dev = self.add_ready_dev()
        db.clear_development_gmaps(dev["slug"])
        db.save_webflow_link(
            dev["slug"], operations_service.webflow_service.MCP_COLLECTION,
            "mcp-collection", "mcp-item", link_state="verified", verified_by="test",
        )
        operations_service.rebuild_pipeline_state()

        with mock.patch.object(operations_service, "rebuild_pipeline_state") as rebuild:
            operations_service.initialize()

        rebuild.assert_not_called()

    def test_stage_webflow_listing_is_retired(self):
        dev = self.add_ready_dev()
        with self.assertRaisesRegex(ValueError, "Webflow is disengaged"):
            operations_service.stage_webflow_listing(dev["slug"], actor="test")

    def test_webflow_draft_revalidates_after_linking(self):
        dev = self.add_ready_dev()
        mcp_draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        mcp_job = operations_service.publish_mcp(
            dev["slug"], draft_id=mcp_draft["id"], revision=mcp_draft["revision"],
            payload_hash=mcp_draft["content_hash"], actor="test",
        )
        operations_service.complete_mcp_publication(mcp_job["job"])
        with mock.patch.object(operations_service.webflow_service, "property_configured", return_value=True):
            draft = operations_service.generate_webflow_draft(dev["slug"], actor="test")
            self.assertTrue(draft["validation"]["valid"])
            self.assertFalse(draft["validation"]["direct_publishable"])
            self.assertIn(
                "webflow_link_pending",
                {item["code"] for item in draft["validation"]["warnings"]},
            )
        with mock.patch.object(operations_service.webflow_service, "property_configured", return_value=True):
            draft = operations_service.generate_webflow_draft(dev["slug"], actor="test")
            self.assertTrue(draft["validation"]["valid"])
            self.assertFalse(draft["validation"]["direct_publishable"])
            self.assertIn(
                "webflow_link_pending",
                {item["code"] for item in draft["validation"]["warnings"]},
            )
            with self.assertRaisesRegex(ValueError, "Webflow is disengaged"):
                operations_service.publish_webflow(
                    dev["slug"], draft_id=draft["id"], revision=draft["revision"],
                    payload_hash=draft["content_hash"], confirmation=True, actor="test",
                )
            db.save_webflow_link(
                dev["slug"], operations_service.webflow_service.PROPERTY_COLLECTION,
                "collection", "item", link_state="verified", verified_by="test",
            )
            refreshed = operations_service.get_webflow_draft(dev["slug"])
        self.assertTrue(refreshed["validation"]["valid"])
        self.assertTrue(refreshed["validation"]["direct_publishable"])

    def test_distinct_match_decision_resolves_and_resumes_publication_review(self):
        dev = self.add_ready_dev()
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            queued = operations_service.publish_listing(
                dev["slug"], confirmation="publish-listing:alpha", actor="test",
            )

        progress = db._decode_json(db.get_job(queued["job"]["id"])["progress_json"])
        case = db.open_review_case(
            "webflow_match_ambiguous", "high", "Multiple listings need review",
            dev_slug=dev["slug"], evidence={"item_id": "candidate"},
            dedupe_key="match-review:alpha",
        )
        progress.update({
            "stage": "review_required", "review_section": "matches",
            "review_case_id": case["id"],
        })
        db.update_job(
            queued["job"]["id"], stage="review_required", progress=progress,
            error="Multiple listings need review", status="review_required",
        )

        with mock.patch.object(
            operations_service.webflow_service,
            "set_property_listing_match_decision",
            return_value={
                "status": "excluded", "match_review_ready": True,
            },
        ):
            result = operations_service.decide_webflow_candidate(
                dev["slug"], "candidate", "distinct", actor="test",
            )

        self.assertEqual(
            result["resumed_jobs"],
            [{"id": queued["job"]["id"], "status": "queued"}],
        )
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "queued")
        self.assertEqual(db.list_review_cases(status="open", dev_slug=dev["slug"]), [])
        resumed_progress = db._decode_json(
            db.get_job(queued["job"]["id"])["progress_json"]
        )
        self.assertEqual(resumed_progress["match_resolution"]["decision"], "distinct")

    def test_rich_text_is_sanitized_before_draft_persistence(self):
        self.assertEqual(
            operations_service.sanitize_rich_html('<script>alert(1)</script><p onclick="x">Safe</p>'),
            "<p>Safe</p>",
        )

    def test_mcp_public_reads_use_successful_immutable_revision(self):
        dev = self.add_ready_dev()
        draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        queued = operations_service.publish_mcp(
            dev["slug"], draft_id=draft["id"], revision=draft["revision"],
            payload_hash=draft["content_hash"], actor="test",
        )
        result = operations_service.complete_mcp_publication(queued["job"])
        self.assertEqual(result["draft_revision"], draft["revision"])
        public_payload = operations_service.catalog.build_payload(dev)
        expected_public = {
            key: value for key, value in draft["effective_payload"].items()
            if key != "_source_manifest"
        }
        self.assertEqual(public_payload, expected_public)

    def test_generated_payload_advances_without_mutating_public_snapshot(self):
        dev = self.add_ready_dev()
        draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        queued = operations_service.publish_mcp(
            dev["slug"], draft_id=draft["id"], revision=draft["revision"],
            payload_hash=draft["content_hash"], actor="test",
        )
        operations_service.complete_mcp_publication(queued["job"])

        profile = self.storage / "developer-profile.pdf"
        profile.write_bytes(b"developer profile")
        db.upsert_document({
            "dev_slug": dev["slug"], "drive_file_id": "developer-profile",
            "drive_name": "Developer Profile.pdf", "doc_type": "developer_profile",
            "mime_type": "application/pdf", "local_path": str(profile),
            "md5": "developer-profile-md5",
        })
        extract_info.store_extraction(
            dev["slug"], "developer-profile", "developer_profile",
            {"developer_name": "Namus", "total_units": 33,
             "completed_projects": ["Project One"],
             "developer_experience_years": 7}, "test",
        )

        generated = operations_service.build_mcp_generated_payload(dev["slug"])
        public = operations_service.catalog.build_payload(dev)

        self.assertEqual(generated["structured"]["developer_name"], "Namus")
        self.assertEqual(generated["structured"]["total_units"], 33)
        self.assertEqual(generated["structured"]["completed_projects"], ["Project One"])
        self.assertEqual(generated["structured"]["developer_experience_years"], 7)
        self.assertIsNone(public["structured"].get("developer_name"))
        self.assertIsNone(public["structured"].get("total_units"))

    def test_webflow_publication_uses_reviewed_link_and_verifies_remote_item(self):
        dev = self.add_ready_dev()
        db.update_development_fields(dev["slug"], {"status": "Presale"})
        mcp_draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        mcp_job = operations_service.publish_mcp(
            dev["slug"], draft_id=mcp_draft["id"], revision=mcp_draft["revision"],
            payload_hash=mcp_draft["content_hash"], actor="test",
        )
        operations_service.complete_mcp_publication(mcp_job["job"])
        db.save_webflow_link(
            dev["slug"], "property_listings", "collection", "item",
            link_state="verified", verified_by="test",
        )
        with mock.patch.object(operations_service.webflow_service, "property_configured", return_value=True):
            webflow_draft = operations_service.generate_webflow_draft(dev["slug"], actor="test")
        queued = self._historical_webflow_job(dev["slug"], webflow_draft)

        class Response:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"id": "item", "isDraft": False, "fieldData": {}}

        with mock.patch.object(
            operations_service.webflow_service, "_request_with_retry",
            side_effect=[Response(), Response(), Response()],
        ) as publication_requests, mock.patch.object(
            wix_service, "sync_blockers", return_value=[],
        ):
            result = operations_service.complete_webflow_publication(queued["job"])
        self.assertEqual(result["item_id"], "item")
        self.assertEqual(result["draft_revision"], webflow_draft["revision"])
        self.assertEqual(result["wix_sync"]["status"], "queued")
        self.assertEqual(result["wix_sync"]["publication_revision_id"],
                         result["publication_revision"]["id"])
        wix_jobs = [j for j in db.list_jobs(dev_slug=dev["slug"])
                    if j["job_type"] == "sync_wix_listing"]
        self.assertEqual(len(wix_jobs), 1)
        wix_progress = db._decode_json(wix_jobs[0]["progress_json"])
        self.assertEqual(wix_progress["trigger"], "webflow_publication")
        self.assertEqual(wix_progress["webflow_item_id"], "item")
        written_fields = publication_requests.call_args_list[0].kwargs["json"]["fieldData"]
        self.assertNotIn("name", written_fields)
        self.assertNotIn("slug", written_fields)
        job_service.succeed(wix_jobs[0]["id"])
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            again = operations_service.complete_webflow_publication(queued["job"])
        self.assertTrue(again["already_published"])
        self.assertEqual(again["wix_sync"]["status"], "already_succeeded")
        self.assertEqual(
            len([j for j in db.list_jobs(dev_slug=dev["slug"])
                 if j["job_type"] == "sync_wix_listing"]),
            1,
        )

    def test_post_publish_wix_dispatch_skips_rentals_and_reports_blockers(self):
        dev = self.add_ready_dev()
        db.update_development_fields(dev["slug"], {"status": "Rental"})
        job = {
            "dev_slug": dev["slug"], "requested_by": "test",
            "progress_json": "{}",
        }
        publication = {"id": 91, "remote_item_id": "webflow-item"}

        skipped = operations_service._queue_wix_sync_after_webflow_publish(
            job, publication,
        )
        self.assertEqual(skipped["status"], "skipped")
        self.assertIn("rental listings", skipped["reason"])
        self.assertEqual(db.list_jobs(dev_slug=dev["slug"]), [])

        db.update_development_fields(dev["slug"], {"status": "Resale"})
        with mock.patch.object(
            wix_service, "sync_blockers", return_value=["Wix integration is not configured"],
        ):
            blocked = operations_service._queue_wix_sync_after_webflow_publish(
                job, publication,
            )
        self.assertEqual(blocked["status"], "blocked")
        self.assertIn("Wix sync is blocked", blocked["reason"])
        self.assertEqual(db.list_jobs(dev_slug=dev["slug"]), [])

    def test_unverified_webflow_draft_does_not_trigger_wix(self):
        dev = self.add_ready_dev()
        db.update_development_fields(dev["slug"], {"status": "Resale"})
        mcp_draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        mcp_job = operations_service.publish_mcp(
            dev["slug"], draft_id=mcp_draft["id"], revision=mcp_draft["revision"],
            payload_hash=mcp_draft["content_hash"], actor="test",
        )
        operations_service.complete_mcp_publication(mcp_job["job"])
        db.save_webflow_link(
            dev["slug"], "property_listings", "collection", "item",
            link_state="verified", verified_by="test",
        )
        with mock.patch.object(operations_service.webflow_service, "property_configured", return_value=True):
            draft = operations_service.generate_webflow_draft(dev["slug"], actor="test")
        queued = self._historical_webflow_job(dev["slug"], draft)

        class DraftResponse:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"id": "item", "isDraft": True, "fieldData": {}}

        with mock.patch.object(
            operations_service.webflow_service, "_request_with_retry",
            side_effect=[DraftResponse(), DraftResponse(), DraftResponse()],
        ), mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "remained a draft"):
                operations_service.complete_webflow_publication(queued["job"])

        self.assertIsNone(db.get_latest_publication_revision(dev["slug"], "webflow"))
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=dev["slug"])
             if j["job_type"] == "sync_wix_listing"],
            [],
        )

    def test_publish_listing_queues_one_immutable_snapshot_and_is_single_flight(self):
        dev = self.add_ready_dev()
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            first = operations_service.publish_listing(
                dev["slug"], confirmation="publish-listing:alpha", actor="test",
            )
            second = operations_service.publish_listing(
                dev["slug"], confirmation="publish-listing:alpha", actor="test",
            )

        self.assertEqual(first["status"], "queued")
        self.assertEqual(second["status"], "already_active")
        self.assertEqual(first["job"]["id"], second["job"]["id"])
        job = db.get_job(first["job"]["id"])
        progress = db._decode_json(job["progress_json"])
        self.assertEqual(progress["workflow"], "listing_publication_v1")
        self.assertEqual(progress["confirmation"], "publish-listing:alpha")
        self.assertTrue(progress["mcp_draft_id"])
        self.assertEqual(len(db.list_jobs(dev_slug="alpha")), 1)
        self.assertEqual(first["action"]["state"], "publishing")
        self.assertEqual(
            db.get_pipeline_state(dev["slug"])["publication_action"]["state"],
            "publishing",
        )

    def test_full_republish_queues_force_flag_with_distinct_confirmation(self):
        dev = self.add_ready_dev()
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            queued = operations_service.publish_listing(
                dev["slug"], confirmation="full-republish:alpha", actor="test",
                full_republish=True,
            )

        self.assertEqual(queued["status"], "queued")
        progress = db._decode_json(db.get_job(queued["job"]["id"])["progress_json"])
        self.assertTrue(progress["full_republish"])
        self.assertEqual(progress["confirmation"], "full-republish:alpha")
        self.assertIn(":full:", db.get_job(queued["job"]["id"])["idempotency_key"])

    def test_full_republish_forces_a_new_webflow_draft_revision(self):
        dev = self.add_ready_dev()
        mcp_draft = operations_service.generate_mcp_draft(dev["slug"], actor="test")
        first = operations_service.generate_webflow_draft(
            dev["slug"], actor="test", mcp_draft=mcp_draft,
        )
        second = operations_service.materialize_webflow_draft(
            dev["slug"], mcp_draft, actor="test", force_new=True,
        )

        self.assertEqual(second["revision"], first["revision"] + 1)
        self.assertEqual(second["generated_payload"], first["generated_payload"])

    def test_full_republish_worker_runs_analysis_without_forcing_webflow(self):
        dev = self.add_ready_dev()
        db.save_webflow_link(
            dev["slug"], operations_service.webflow_service.PROPERTY_COLLECTION,
            "collection", "item", link_state="verified", verified_by="test",
        )
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            queued = operations_service.publish_listing(
                dev["slug"], confirmation="full-republish:alpha", actor="test",
                full_republish=True,
            )

        with mock.patch.object(
            operations_service.investment_analysis_service, "run_stage",
            return_value={"status": "succeeded", "research_sources": 1},
        ) as analysis, mock.patch.object(
            operations_service.webflow_service, "run_property_listing_pipeline",
        ) as pipeline:
            import importlib.util
            worker_path = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
            spec = importlib.util.spec_from_file_location("full_republish_worker", worker_path)
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
            result = worker.run_once()

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "succeeded")
        analysis.assert_called_once()
        self.assertEqual(analysis.call_args.args[0], "alpha")
        self.assertIs(analysis.call_args.kwargs["force"], False)
        self.assertIn("development", analysis.call_args.kwargs["mcp_payload"])
        pipeline.assert_not_called()

    def test_publish_listing_worker_runs_analysis_and_skips_webflow(self):
        dev = self.add_ready_dev()
        db.update_development_fields(dev["slug"], {"status": "Resale"})
        db.save_webflow_link(
            dev["slug"], operations_service.webflow_service.PROPERTY_COLLECTION,
            "collection", "item", link_state="verified", verified_by="test",
        )
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            queued = operations_service.publish_listing(
                dev["slug"], confirmation="refresh-overview:alpha", actor="test",
                refresh_overview=True, sync_wix=False,
            )

        with mock.patch.object(
            operations_service.investment_analysis_service, "run_stage",
            return_value={"status": "succeeded", "research_sources": 2},
        ) as analysis, mock.patch.object(
            operations_service.webflow_service, "run_property_listing_pipeline",
        ) as pipeline:
            import importlib.util
            worker_path = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
            spec = importlib.util.spec_from_file_location("operations_test_worker", worker_path)
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
            result = worker.run_once()

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "succeeded")
        analysis.assert_called_once()
        self.assertIs(analysis.call_args.kwargs["force"], False)
        pipeline.assert_not_called()
        self.assertEqual(result["progress"]["stage"], "complete")
        self.assertEqual(result["progress"]["investment_analysis"]["research_sources"], 2)
        self.assertEqual(len(db.list_jobs(dev_slug="alpha")), 1)
        self.assertIsNotNone(db.get_latest_publication_revision("alpha", "mcp"))
        self.assertIsNone(db.get_latest_publication_revision("alpha", "webflow"))
        wix_jobs = [j for j in db.list_jobs(dev_slug="alpha")
                    if j["job_type"] == "sync_wix_listing"]
        self.assertEqual(wix_jobs, [])
        self.assertEqual(
            {event["stage"] for event in db.get_job_events(queued["job"]["id"])},
            {
                "queued", "started", "mcp_preflight", "mcp_publish",
                "investment_analysis", "complete",
            },
        )

        with mock.patch.object(
            operations_service.investment_analysis_service, "run_stage",
        ) as analysis, mock.patch.object(
            operations_service.webflow_service, "run_property_listing_pipeline",
        ) as pipeline:
            resumed = operations_service.complete_listing_publication(
                db.get_job(queued["job"]["id"]),
            )
        self.assertEqual(resumed["stage"], "complete")
        analysis.assert_not_called()
        pipeline.assert_not_called()

    def test_publish_listing_worker_records_analysis_failure_without_review(self):
        dev = self.add_ready_dev()
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            queued = operations_service.publish_listing(
                dev["slug"], confirmation="publish-listing:alpha", actor="test",
            )

        with mock.patch.object(
            operations_service.investment_analysis_service, "run_stage",
            side_effect=RuntimeError("analysis exploded"),
        ), mock.patch.object(
            operations_service.webflow_service, "run_property_listing_pipeline",
        ) as pipeline:
            import importlib.util
            worker_path = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
            spec = importlib.util.spec_from_file_location("operations_analysis_failure_worker", worker_path)
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
            result = worker.run_once()

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "succeeded")
        self.assertEqual(result["progress"]["stage"], "complete")
        self.assertEqual(
            result["progress"]["investment_analysis"],
            {"status": "failed", "error": "analysis exploded"},
        )
        self.assertEqual(db.list_review_cases(status="open", dev_slug="alpha"), [])
        self.assertIsNotNone(db.get_latest_publication_revision("alpha", "mcp"))
        self.assertIsNone(db.get_latest_publication_revision("alpha", "webflow"))
        pipeline.assert_not_called()

    def test_publish_listing_worker_reviews_changed_source_snapshot(self):
        dev = self.add_ready_dev()
        with mock.patch.object(
            operations_service.webflow_service, "property_configured", return_value=True,
        ), mock.patch.object(
            operations_service.webflow_service,
            "property_listing_pipeline_block_reason", return_value=None,
        ):
            queued = operations_service.publish_listing(
                dev["slug"], confirmation="publish-listing:alpha", actor="test",
            )

        db.upsert_document({
            "dev_slug": "alpha", "drive_file_id": "image-0",
            "drive_name": "Image 0.jpg", "doc_type": "other",
            "mime_type": "image/jpeg", "local_path": str(self.storage / "image-0.jpg"),
            "md5": "changed-md5", "is_real_estate": 1,
        })
        with mock.patch.object(
            operations_service.investment_analysis_service, "run_stage",
        ) as analysis:
            import importlib.util
            worker_path = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
            spec = importlib.util.spec_from_file_location("operations_source_worker", worker_path)
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
            result = worker.run_once()

        self.assertEqual(result["status"], "review_required")
        self.assertEqual(db.get_job(queued["job"]["id"])["status"], "review_required")
        self.assertEqual(db.list_review_cases(status="open", dev_slug="alpha")[0]["case_type"],
                         "publication_source_changed")
        analysis.assert_not_called()

    def test_scanner_run_is_single_flight(self):
        first = db.create_scanner_run("manual", requested_by="test")
        second = db.create_scanner_run("manual", requested_by="test")
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["already_active"])
        self.assertTrue(db.claim_scanner_run(first["id"], "worker-a"))
        self.assertFalse(db.claim_scanner_run(first["id"], "worker-b"))
        db.upsert_scanner_target(
            first["id"], "folder", dev_slug="alpha", status="running", stage="snapshot",
        )
        self.conn.execute(
            "UPDATE scanner_runs SET heartbeat_at=?, updated_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00", first["id"]),
        )
        self.conn.commit()
        self.assertEqual(db.recover_stale_scanner_runs(), 1)
        self.assertEqual(db.get_scanner_run(first["id"])["status"], "failed")
        self.assertEqual(db.list_scanner_targets(first["id"])[0]["status"], "failed")

    def test_source_observer_preserves_ignore_and_marks_missing_sources(self):
        dev = self.add_ready_dev()
        db.upsert_source_membership(
            operations_service.SOURCE_KIND, "ignored-folder", folder_id="ignored-folder",
            observed_name="Ignored", status="ignored",
        )
        db.upsert_source_membership(
            operations_service.SOURCE_KIND, "gone-folder", folder_id="gone-folder",
            observed_name="Gone", status="mapped", mapped_dev_slug="alpha",
        )
        source = {
            "slug": "alpha", "name": "Alpha", "drive_folder_id": "folder",
            "location": "Tulum", "zone": "Quintana Roo",
        }
        with mock.patch.object(scanner_service.seeds, "load_basetotal_snapshot", return_value={"alpha": source}):
            observed = scanner_service._source_memberships(9)
        self.assertEqual(observed[0]["status"], "changed")
        ignored = next(row for row in db.list_source_memberships(source_kind=operations_service.SOURCE_KIND) if row["source_key"] == "ignored-folder")
        gone = next(row for row in db.list_source_memberships(source_kind=operations_service.SOURCE_KIND) if row["source_key"] == "gone-folder")
        self.assertEqual(ignored["status"], "ignored")
        self.assertEqual(gone["status"], "absent")
        source_state, _, _, _ = operations_service._source_snapshot(dev)
        self.assertEqual(source_state, "unavailable")

    def test_source_failure_causes_share_one_unavailable_projection(self):
        dev = self.add_ready_dev()
        for status, count in (("complete", 0), ("partial", 0), ("unreachable", 0)):
            if status == "complete":
                db.record_drive_scan_result(
                    dev["slug"], status, count, mapping_revision=1,
                    empty_threshold=1,
                )
            else:
                db.record_drive_scan_result(
                    dev["slug"], status, count, mapping_revision=1,
                )
            source_state, _, _, _ = operations_service._source_snapshot(dev)
            self.assertEqual(source_state, "unavailable")

    def test_scanner_preflight_failure_is_recorded_without_touching_targets(self):
        run = db.create_scanner_run("manual", requested_by="test")
        with mock.patch.object(scanner_service.drive, "check_access", return_value=(False, "offline")):
            result = scanner_service.run_cycle(run["id"])
        self.assertEqual(result["status"], "failed")
        recorded = db.get_scanner_run(run["id"])
        self.assertEqual(recorded["status"], "failed")
        self.assertEqual(recorded["error_code"], "drive_unavailable")
        self.assertEqual(db.list_scanner_targets(run["id"]), [])

    def test_scanner_snapshot_diff_does_not_emit_events_before_ingest(self):
        dev = self.add_ready_dev()
        run = db.create_scanner_run("manual", requested_by="test")
        snapshot = drive.DriveSnapshot(
            status="complete", folder_id="folder", folder_name="Alpha",
            files=[
                {"id": "new-price", "name": "Lista de precios 2026.pdf",
                 "mimeType": "application/pdf", "md5Checksum": "price-md5"},
                {"id": "new-construction", "name": "construction_progress_01.jpg",
                 "mimeType": "image/jpeg", "md5Checksum": "image-md5"},
            ], subfolders=[],
        )

        changes = scanner_service._file_changes(dev["slug"], snapshot, run["id"])

        # Drive metadata is only a planned diff. The actual image classification
        # and change event are recorded after the file is downloaded/upserted.
        self.assertEqual({file["id"] for file in changes["added"]},
                         {"new-price", "new-construction"})
        self.assertEqual(db.list_change_events(dev_slug=dev["slug"], limit=10), [])

    def test_scanner_maps_ingestion_added_changed_counters_to_run_summary(self):
        dev = self.add_ready_dev()
        mapping = db.get_current_drive_mapping(dev["slug"])
        run = db.create_scanner_run("manual", requested_by="test")
        snapshot = drive.DriveSnapshot(
            status="complete", folder_id=mapping["folder_id"], folder_name="Alpha",
            files=[
                {"id": "new-price", "name": "New price list.pdf",
                 "mimeType": "application/pdf", "md5Checksum": "new-price-md5"},
                {"id": "image-0", "name": "Image 0.jpg", "mimeType": "image/jpeg",
                 "md5Checksum": "changed-image-md5"},
            ],
            subfolders=[],
        )
        legacy = mock.Mock()
        legacy.process_new_files.return_value = {
            "processed": 2,
            "added": 1,
            "changed": 1,
            "failed": 0,
            "images_added": 0,
            "price_lists_added": 1,
            "price_lists_changed": 0,
        }
        with mock.patch.object(scanner_service.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner_service.seeds, "seed_catalog", return_value={}), \
             mock.patch.object(scanner_service.seeds, "load_basetotal_snapshot", return_value={}), \
             mock.patch.object(scanner_service.scan_service, "periodic_targets", return_value=[dev]), \
             mock.patch.object(scanner_service.scan_service, "mapping_for_scan", return_value=mapping), \
             mock.patch.object(scanner_service.drive, "list_folder_snapshot", return_value=snapshot), \
             mock.patch.object(scanner_service, "_legacy_scanner", return_value=legacy), \
             mock.patch("mcp_server.sync.sync_development", return_value={}), \
             mock.patch.object(operations_service, "queue_automatic_listing_update",
                               return_value={"status": "unchanged"}):
            result = scanner_service.run_cycle(run["id"])

        target = db.list_scanner_targets(run["id"])[0]
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["files_added"], 1)
        self.assertEqual(result["files_changed"], 1)
        self.assertEqual(target["files_added"], 1)
        self.assertEqual(target["files_changed"], 1)
        self.assertTrue(legacy.process_new_files.call_args.kwargs["return_details"])

    def test_partial_snapshot_never_removes_existing_documents(self):
        dev = self.add_ready_dev()
        mapping = db.get_current_drive_mapping(dev["slug"])
        before = {row["drive_file_id"] for row in db.get_documents(dev["slug"])}
        run = db.create_scanner_run("manual", requested_by="test")
        partial = drive.DriveSnapshot(
            status="partial", folder_id=mapping["folder_id"], folder_name="Alpha",
            files=[], subfolders=[], error_code="503", error="temporary",
        )
        with mock.patch.object(scanner_service.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner_service.seeds, "seed_catalog", return_value={}), \
             mock.patch.object(scanner_service.seeds, "load_basetotal_snapshot", return_value={}), \
             mock.patch.object(scanner_service.scan_service, "periodic_targets", return_value=[dev]), \
             mock.patch.object(scanner_service.scan_service, "mapping_for_scan", return_value=mapping), \
             mock.patch.object(scanner_service.drive, "list_folder_snapshot", return_value=partial), \
             mock.patch.object(scanner_service, "_legacy_scanner", return_value=mock.Mock(recompute_delivery_statuses=lambda: 0)):
            result = scanner_service.run_cycle(run["id"])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(before, {row["drive_file_id"] for row in db.get_documents(dev["slug"])})

    def test_scoped_scan_does_not_seed_or_observe_unrelated_sources(self):
        dev = self.add_ready_dev()
        mapping = db.get_current_drive_mapping(dev["slug"])
        run = db.create_scanner_run("manual", requested_by="test")
        partial = drive.DriveSnapshot(
            status="partial", folder_id=mapping["folder_id"], folder_name="Alpha",
            files=[], subfolders=[], error_code="503", error="temporary",
        )
        with mock.patch.object(scanner_service.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner_service.seeds, "seed_catalog") as seed_catalog, \
             mock.patch.object(scanner_service.seeds, "load_basetotal_snapshot") as load_snapshot, \
             mock.patch.object(scanner_service.scan_service, "periodic_targets", return_value=[dev]), \
             mock.patch.object(scanner_service.scan_service, "mapping_for_scan", return_value=mapping), \
             mock.patch.object(scanner_service.drive, "list_folder_snapshot", return_value=partial), \
             mock.patch.object(scanner_service, "_legacy_scanner", return_value=mock.Mock(recompute_delivery_statuses=lambda: 0)):
            result = scanner_service.run_cycle(run["id"], only_slug=dev["slug"])

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["developments_observed"], 0)
        self.assertEqual(result["seed"]["reason"], "scoped_scan")
        seed_catalog.assert_not_called()
        load_snapshot.assert_not_called()
        self.assertEqual(
            db.list_source_memberships(source_kind=operations_service.SOURCE_KIND)[0]["status"],
            "mapped",
        )

    def test_changed_files_queue_automatic_update_without_patching_webflow(self):
        dev = self.add_ready_dev()
        mapping = db.get_current_drive_mapping(dev["slug"])
        snapshot = drive.DriveSnapshot(
            status="complete", folder_id=mapping["folder_id"], folder_name="Alpha",
            files=[{
                "id": "image-0", "name": "Image 0.jpg", "mimeType": "image/jpeg",
                "md5Checksum": "changed-md5", "modifiedTime": "2026-09-21T10:00:00Z",
            }], subfolders=[],
        )
        run = db.create_scanner_run("manual", requested_by="test")
        legacy = mock.Mock()
        legacy.process_new_files.return_value = 1
        legacy.remove_stale_documents.return_value = 0
        with mock.patch.object(scanner_service.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner_service.seeds, "seed_catalog", return_value={}), \
             mock.patch.object(scanner_service.seeds, "load_basetotal_snapshot", return_value={}), \
             mock.patch.object(scanner_service.scan_service, "periodic_targets", return_value=[dev]), \
             mock.patch.object(scanner_service.scan_service, "mapping_for_scan", return_value=mapping), \
             mock.patch.object(scanner_service.drive, "list_folder_snapshot", return_value=snapshot), \
             mock.patch.object(scanner_service, "_legacy_scanner", return_value=legacy), \
             mock.patch("mcp_server.sync.sync_development", return_value={}), \
             mock.patch("mcp_server.webflow_service.patch_linked_content") as patch_webflow, \
             mock.patch.object(operations_service, "queue_automatic_listing_update",
                               return_value={"status": "queued"}):
            result = scanner_service.run_cycle(run["id"])

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["auto_updates_queued"], 1)
        patch_webflow.assert_not_called()

    def test_missing_field_filter_uses_validation_codes(self):
        dev = self.add_ready_dev()
        for index in range(1, 5):
            db.update_document_real_estate(dev["slug"], f"image-{index}", False)
        result = operations_service.list_development_states(
            missing_field="images", page=1, page_size=50,
        )
        self.assertEqual([row["dev_slug"] for row in result["rows"]], ["alpha"])
        db.clear_development_gmaps(dev["slug"])
        result = operations_service.list_development_states(
            missing_field="location", page=1, page_size=50,
        )
        self.assertEqual([row["dev_slug"] for row in result["rows"]], ["alpha"])
        with self.assertRaises(ValueError):
            operations_service.list_development_states(missing_field="not-a-field")

    def test_casamigo_only_item_is_eligible_for_automatic_update(self):
        dev = self.add_ready_dev()
        db.save_webflow_link(
            dev["slug"], operations_service.CASAMIGO_PROPERTY_COLLECTION,
            "property-collection", "casamigo-item", link_state="verified",
            verified_by="test",
        )
        consumers = operations_service.live_consumer_items(dev["slug"])
        self.assertEqual(consumers, {"wix": False, "casamigo": True})
        with mock.patch.object(
            operations_service, "listing_publication_preflight",
            return_value={"ready": True, "mcp_draft": {
                "id": "draft-1", "revision": 1, "content_hash": "hash-1",
            }},
        ):
            result = operations_service.queue_automatic_listing_update(dev["slug"])

        self.assertEqual(result["status"], "queued")
        # The local identity row is read, never rewritten by the gate.
        link = db.get_webflow_link(dev["slug"], operations_service.CASAMIGO_PROPERTY_COLLECTION)
        self.assertEqual(link["item_id"], "casamigo-item")

    def test_susi_only_link_is_eligible_for_automatic_update(self):
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="wix-item", link_state="linked",
        )
        consumers = operations_service.live_consumer_items(dev["slug"])
        self.assertEqual(consumers, {"wix": True, "casamigo": False})
        with mock.patch.object(
            operations_service, "listing_publication_preflight",
            return_value={"ready": True, "mcp_draft": {
                "id": "draft-2", "revision": 1, "content_hash": "hash-2",
            }},
        ):
            result = operations_service.queue_automatic_listing_update(dev["slug"])

        self.assertEqual(result["status"], "queued")

    def test_no_live_consumer_item_requires_the_operator_first_publish(self):
        dev = self.add_ready_dev()
        result = operations_service.queue_automatic_listing_update(dev["slug"])

        self.assertEqual(result["status"], "first_publish_required")
        self.assertEqual(result["reason"], "no live Susi or Casamigo item")

    def test_a_recipes_wix_link_alone_is_not_a_live_consumer_item(self):
        """A retired Editor `Recipes` row names an item the site does not render."""
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_SITE_ID, collection_id="Recipes",
            item_id="recipes-item", link_state="linked",
        )
        consumers = operations_service.live_consumer_items(dev["slug"])
        self.assertEqual(consumers, {"wix": False, "casamigo": False})
        result = operations_service.queue_automatic_listing_update(dev["slug"])

        self.assertEqual(result["status"], "first_publish_required")
        self.assertEqual(result["reason"], "no live Susi or Casamigo item")

    def test_a_staged_casamigo_link_is_not_a_live_consumer_item(self):
        """A pipeline-created link that was never published is not live."""
        dev = self.add_ready_dev()
        db.save_webflow_link(
            dev["slug"], operations_service.CASAMIGO_PROPERTY_COLLECTION,
            "property-collection", "staged-item", link_state="verified",
            match_method="property_pipeline_create", verified_by="test",
        )
        consumers = operations_service.live_consumer_items(dev["slug"])
        self.assertEqual(consumers["casamigo"], False)

    def test_automatic_update_eligibility_attempts_no_http(self):
        """Webflow is disengaged: eligibility is a local DB read only."""
        dev = self.add_ready_dev()
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id="wix-item", link_state="linked",
        )

        def _explode(*args, **kwargs):
            raise AssertionError("an HTTP call was attempted from the publication gate")

        with mock.patch.object(webflow_service, "_fetch_property_items", side_effect=_explode) as fetch, \
             mock.patch.object(webflow_service, "_request_with_retry", side_effect=_explode), \
             mock.patch.object(webflow_service, "_property_item_match", side_effect=_explode), \
             mock.patch.object(operations_service, "_auto_link_property_items", side_effect=_explode), \
             mock.patch.object(operations_service, "_recover_exact_published_property_link", side_effect=_explode), \
             mock.patch.object(webflow_service.requests, "get", side_effect=_explode), \
             mock.patch.object(webflow_service.requests, "post", side_effect=_explode), \
             mock.patch.object(webflow_service.requests, "patch", side_effect=_explode), \
             mock.patch.object(
                 operations_service, "listing_publication_preflight",
                 return_value={"ready": True, "mcp_draft": {
                     "id": "draft-3", "revision": 1, "content_hash": "hash-3",
                 }},
             ):
            consumers = operations_service.live_consumer_items(dev["slug"])
            result = operations_service.queue_automatic_listing_update(dev["slug"])

        self.assertEqual(consumers, {"wix": True, "casamigo": False})
        self.assertEqual(result["status"], "queued")
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
