# -*- coding: utf-8 -*-
"""Focused tests for the catalog state and service boundaries."""
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mcp_server import catalog, db, development_service, job_service, mapping_service
from mcp_server import scan_service, source_service, webflow_service
from mcp_server.drive import DriveSnapshot


_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_worker_spec = importlib.util.spec_from_file_location("run_catalog_jobs", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_worker_spec)
_worker_spec.loader.exec_module(run_catalog_jobs)


class _CatalogDbTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()

    def tearDown(self):
        self.patcher.stop()
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)

    def add_dev(self, slug="alpha", **fields):
        lifecycle_state = fields.pop("lifecycle_state", "candidate")
        seed_policy = fields.pop("seed_policy", "protected")
        values = {"slug": slug, "name": fields.pop("name", slug.title()),
                  "drive_folder_id": fields.pop("drive_folder_id", None),
                  "drive_url": fields.pop("drive_url", None), **fields}
        self.assertTrue(db.insert_development(values, lifecycle_state=lifecycle_state,
                                              seed_policy=seed_policy,
                                              canonical_source="test"))
        return db.get_development(slug)


class MigrationTest(_CatalogDbTest):
    def test_migration_is_idempotent_and_backfills_legacy_mapping(self):
        self.add_dev("mapped", drive_folder_id="folder-1", drive_url="https://drive.google.com/drive/folders/folder-1")
        db.init_db()
        db.init_db()
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(developments)")}
        self.assertTrue({"lifecycle_state", "seed_policy", "data_state", "canonical_source"} <= columns)
        scan_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(drive_scan_state)")}
        self.assertTrue({"last_structure_hash", "last_structure_plan"} <= scan_columns)
        mappings = db.list_drive_mappings("mapped", current_only=True)
        self.assertEqual(len(mappings), 1)
        self.assertEqual(mappings[0]["mapping_state"], "proposed")
        self.assertEqual(mappings[0]["revision"], 1)


class SourceProtectionTest(_CatalogDbTest):
    def test_protected_metadata_and_mapping_survive_observation(self):
        self.add_dev("alpha", name="Canonical Alpha", location="Tulum", drive_folder_id="canonical")
        result = source_service.reconcile_observation(
            {"slug": "alpha", "name": "Changed Alpha", "location": "Cancun",
             "drive_folder_id": "stale"}, source="basetotal",
        )
        current = db.get_development("alpha")
        self.assertEqual(current["name"], "Canonical Alpha")
        self.assertEqual(current["location"], "Tulum")
        self.assertEqual(current["drive_folder_id"], "canonical")
        self.assertEqual(result["action"], "observed")
        self.assertEqual(len(db.list_review_cases(status="open")), 3)

    def test_suppressed_source_never_creates_candidate(self):
        db.set_source_suppression("basetotal", "new", "known bad", created_by="test")
        result = source_service.reconcile_observation(
            {"slug": "new", "name": "New Project", "drive_folder_id": "folder"},
            source="basetotal",
        )
        self.assertEqual(result["action"], "suppressed")
        self.assertIsNone(db.get_development("new"))

    def test_new_source_creates_candidate_and_proposed_mapping(self):
        result = source_service.reconcile_observation(
            {"slug": "new", "name": "New Project", "drive_folder_id": "folder"},
            source="basetotal",
        )
        dev = db.get_development("new")
        self.assertEqual(result["action"], "candidate_created")
        self.assertEqual(dev["lifecycle_state"], "candidate")
        self.assertEqual(dev["seed_policy"], "bootstrap")
        self.assertEqual(db.get_current_drive_mapping("new"), None)
        self.assertEqual(db.list_drive_mappings("new")[0]["mapping_state"], "proposed")


class LifecycleAndMappingTest(_CatalogDbTest):
    def test_archive_preserves_record_and_suppresses_source(self):
        self.add_dev("alpha", drive_folder_id="folder")
        db.add_drive_mapping("alpha", "folder", "https://drive.google.com/drive/folders/folder",
                             mapping_state="verified", folder_kind="development_root", is_current=True)
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "file", "doc_type": "brochure"})
        archived = development_service.archive_development(
            "alpha", reason="duplicate", actor="test", confirmation="archive:alpha",
        )
        self.assertEqual(archived["lifecycle_state"], "archived")
        self.assertEqual(archived["seed_policy"], "suppressed")
        self.assertEqual(len(db.get_documents("alpha")), 1)
        self.assertTrue(db.is_source_suppressed("test", "alpha"))
        self.assertIsNone(db.get_current_drive_mapping("alpha"))

    def test_promotion_rejects_duplicate_verified_folder(self):
        self.add_dev("one", drive_folder_id="one")
        self.add_dev("two", drive_folder_id="two")
        db.add_drive_mapping("one", "shared", "https://drive.google.com/drive/folders/shared",
                             mapping_state="verified", folder_kind="development_root", is_current=True)
        candidate = db.add_drive_mapping("two", "shared", "https://drive.google.com/drive/folders/shared")
        with self.assertRaises(ValueError):
            db.promote_drive_mapping(candidate["id"], verified_by="test")

    def test_verified_mapping_promotion_dual_writes_legacy_columns(self):
        self.add_dev("alpha")
        mapping = db.add_drive_mapping("alpha", "folder", "https://drive.google.com/drive/folders/folder")
        db.update_drive_mapping(mapping["id"], mapping_state="verified", folder_kind="development_root")
        promoted = mapping_service.promote_mapping(mapping["id"], actor="test")
        self.assertTrue(promoted["is_current"])
        dev = db.get_development("alpha")
        self.assertEqual(dev["drive_folder_id"], "folder")
        self.assertEqual(dev["lifecycle_state"], "active")
        self.assertEqual(db.get_drive_scan_state("alpha")["source_health"], "never_scanned")


class ManualDevelopmentIntakeTest(_CatalogDbTest):
    def test_manual_drive_intake_is_protected_and_idempotent(self):
        folder_id = "Abcdefghijk_1234567890"
        url = f"https://drive.google.com/drive/folders/{folder_id}?usp=sharing"
        first = development_service.create_candidate("Manual Tulum Project", url, actor="test")
        db.init_db()
        second = development_service.create_candidate("Manual Tulum Project", url, actor="test")

        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["development"]["lifecycle_state"], "candidate")
        self.assertEqual(first["development"]["seed_policy"], "protected")
        self.assertEqual(first["development"]["canonical_source"], "manual")
        self.assertEqual(first["development"]["drive_url"],
                         f"https://drive.google.com/drive/folders/{folder_id}")
        self.assertIsNone(first["development"]["drive_folder_id"])
        self.assertEqual(first["mapping"]["mapping_state"], "proposed")
        self.assertEqual(first["job"]["job_type"], "verify_mapping")
        self.assertEqual(second["job"]["id"], first["job"]["id"])
        self.assertEqual(len(db.list_drive_mappings(first["development"]["slug"])), 1)
        self.assertEqual(len(db.list_jobs(dev_slug=first["development"]["slug"])), 1)

    def test_manual_drive_intake_rejects_non_folder_urls_without_writes(self):
        invalid = [
            "https://drive.google.com/file/d/Abcdefghijk_1234567890/view",
            "https://example.com/drive/folders/Abcdefghijk_1234567890",
            "https://drive.google.com/drive/folders/short",
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                development_service.create_candidate("Manual Project", value)
        self.assertEqual(db.list_developments(limit=100), [])
        self.assertEqual(db.list_drive_mappings(), [])

    def test_manual_drive_intake_blocks_another_candidate_claiming_same_folder(self):
        folder_id = "Abcdefghijk_1234567890"
        url = f"https://drive.google.com/drive/folders/{folder_id}"
        development_service.create_candidate("Manual Project A", url)
        with self.assertRaisesRegex(ValueError, "already claimed"):
            development_service.create_candidate("Manual Project B", url)
        self.assertIsNone(db.get_development("manual-project-b"))

    def test_manual_drive_intake_blocks_legacy_development_folder_ownership(self):
        folder_id = "Abcdefghijk_1234567890"
        self.add_dev("legacy", name="Legacy Project", drive_folder_id=folder_id)
        with self.assertRaisesRegex(ValueError, "already assigned"):
            development_service.create_candidate(
                "Manual Project", f"https://drive.google.com/drive/folders/{folder_id}",
            )
        self.assertIsNone(db.get_development("manual-project"))


class WixPersistenceTest(_CatalogDbTest):
    def test_wix_links_and_media_cache_are_idempotent(self):
        self.add_dev("alpha")
        db.save_wix_link(
            "alpha", site_id="site", collection_id="collection", item_id="item-1",
            last_sync_status="succeeded", last_synced_at="2026-10-08T00:00:00+00:00",
        )
        db.save_wix_link(
            "alpha", site_id="site", collection_id="collection", item_id="item-1",
            last_sync_status="succeeded", last_synced_at="2026-10-08T00:01:00+00:00",
        )
        self.assertEqual(db.get_wix_link("alpha")["item_id"], "item-1")
        self.assertEqual(db.get_wix_link("alpha")["last_synced_at"], "2026-10-08T00:01:00+00:00")

        db.save_wix_media_cache(
            "alpha", "drive-file-1", site_id="site",
            wix_image_uri="wix:image://v1/file.jpg/file.jpg#originWidth=10&originHeight=10",
            file_data={"id": "file.jpg", "url": "https://static.wixstatic.com/media/file.jpg"},
        )
        cached = db.get_wix_media_cache("alpha", "drive-file-1", site_id="site")
        self.assertEqual(cached["file"]["id"], "file.jpg")
        self.assertEqual(cached["wix_image_uri"],
                         "wix:image://v1/file.jpg/file.jpg#originWidth=10&originHeight=10")


class PublicDocumentVisibilityTest(_CatalogDbTest):
    def test_private_source_document_is_omitted_from_public_catalog_payload(self):
        dev = self.add_dev("alpha", lifecycle_state="active")
        for file_id, name in (("public", "Public brochure.pdf"), ("private", "Tax receipt.pdf")):
            db.upsert_document({
                "dev_slug": "alpha", "drive_file_id": file_id, "drive_name": name,
                "doc_type": "other", "mime_type": "application/pdf",
                "local_path": f"/tmp/{file_id}.pdf",
            })
        self.assertTrue(db.set_document_public_visibility("alpha", "private", False))
        with mock.patch("mcp_server.catalog.links.make_document_url",
                        side_effect=lambda path, lead_id=None: f"https://static.test/{Path(path).name}"):
            payload = catalog.build_payload(dev, include_published=False)
        self.assertEqual(
            [item["name"] for item in payload["documents"]["other"]],
            ["Public brochure.pdf"],
        )
        rows = {doc["drive_file_id"]: doc for doc in db.get_documents("alpha")}
        self.assertEqual(rows["private"]["publicly_shareable"], 0)


class ScanHealthTest(_CatalogDbTest):
    def test_structure_state_is_persisted_with_scan_state(self):
        self.add_dev("alpha")
        db.record_drive_scan_result("alpha", "complete", 1, mapping_revision=1)
        self.assertTrue(db.update_drive_structure_state(
            "alpha", "tree-hash", {"sub_developments": [], "fallback": True}
        ))
        state = db.get_drive_scan_state("alpha")
        self.assertEqual(state["last_structure_hash"], "tree-hash")
        self.assertIn('"fallback": true', state["last_structure_plan"])

    def test_failure_threshold_freezes_and_recovery_marks_healthy(self):
        self.add_dev("alpha")
        for _ in range(2):
            state = db.record_drive_scan_result(
                "alpha", "unreachable", 0, mapping_revision=1,
                error_code="404", error="missing", failure_threshold=3,
            )
        self.assertEqual(state["source_health"], "transient_error")
        state = db.record_drive_scan_result(
            "alpha", "unreachable", 0, mapping_revision=1,
            error_code="404", error="missing", failure_threshold=3,
        )
        self.assertEqual(state["source_health"], "unreachable")
        self.assertEqual(db.get_development("alpha")["data_state"], "absent")
        state = db.record_drive_scan_result("alpha", "complete", 1, mapping_revision=1)
        self.assertEqual(state["source_health"], "healthy")
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "file", "doc_type": "brochure"})
        self.assertTrue(db.mark_data_current("alpha"))
        self.assertEqual(db.get_development("alpha")["data_state"], "current")

    def test_two_empty_snapshots_are_required(self):
        self.add_dev("alpha")
        first = db.record_drive_scan_result("alpha", "complete", 0, mapping_revision=1)
        self.assertNotEqual(first["source_health"], "empty")
        second = db.record_drive_scan_result("alpha", "complete", 0, mapping_revision=1)
        self.assertEqual(second["source_health"], "empty")

    def test_periodic_targets_skip_non_active_and_suspicious_mappings(self):
        self.add_dev("active", lifecycle_state="active")
        self.add_dev("archived", lifecycle_state="archived")
        self.add_dev("candidate")
        db.add_drive_mapping("active", "folder", "https://drive.google.com/drive/folders/folder",
                             mapping_state="verified", folder_kind="development_root", is_current=True)
        db.add_drive_mapping("archived", "archived-folder", "https://drive.google.com/drive/folders/archived-folder",
                             mapping_state="verified", folder_kind="development_root", is_current=True)
        targets = {row["slug"] for row in scan_service.periodic_targets()}
        self.assertEqual(targets, {"active"})


class JobServiceTest(_CatalogDbTest):
    def test_property_pipeline_enqueue_is_single_flight(self):
        self.add_dev("alpha")
        with mock.patch.object(
            webflow_service, "property_listing_pipeline_block_reason", return_value=None,
        ):
            first = job_service.enqueue(
                webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
                "alpha", requested_by="test",
            )
            second = job_service.enqueue(
                webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
                "alpha", requested_by="test",
            )
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(len(db.list_jobs(dev_slug="alpha")), 1)

    def test_wix_sync_requires_confirmation_and_runs_as_a_durable_job(self):
        self.add_dev("alpha")
        token = "sync-wix:alpha"
        with mock.patch("mcp_server.wix_service.sync_blockers", return_value=[]):
            with self.assertRaisesRegex(ValueError, "confirmation is required"):
                job_service.enqueue("sync_wix_listing", "alpha")
            job = job_service.enqueue(
                "sync_wix_listing", "alpha", requested_by="test",
                progress={"confirmation": token}, idempotency_key="wix-sync:alpha",
            )
            duplicate = job_service.enqueue(
                "sync_wix_listing", "alpha", requested_by="test",
                progress={"confirmation": token}, idempotency_key="wix-sync:alpha",
            )
        self.assertEqual(duplicate["id"], job["id"])
        with mock.patch.object(
            run_catalog_jobs.wix_service, "sync_development",
            return_value={"status": "succeeded", "action": "created", "item_id": "wix-1"},
        ) as sync:
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(db.get_job(job["id"])["status"], "succeeded")
        sync.assert_called_once_with("alpha", confirmation=token)

    def test_property_listing_image_refresh_uses_image_only_path(self):
        self.add_dev("alpha")
        job = {
            "id": 99, "dev_slug": "alpha", "requested_by": "test",
            "job_type": "property_listing_pipeline",
            "progress_json": json.dumps({"images_only": True}),
        }
        with mock.patch.object(
            run_catalog_jobs.webflow_service, "refresh_property_listing_images",
            return_value={"status": "updated", "changed": ["slider-images"]},
        ) as refresh:
            result = run_catalog_jobs._run_property_listing_pipeline(job)

        self.assertEqual(result["property_listing"]["status"], "updated")
        self.assertEqual(result["stage"], "property_listing_images_complete")
        refresh.assert_called_once_with(
            "alpha", actor="test", publish=False, confirmation=None,
        )

    def test_property_listing_image_refresh_publish_requires_slug_confirmation(self):
        self.add_dev("alpha")
        with mock.patch.object(
            webflow_service, "property_listing_pipeline_block_reason", return_value=None,
        ):
            with self.assertRaisesRegex(ValueError, "image refresh publication confirmation"):
                job_service.enqueue(
                    "property_listing_pipeline", "alpha", requested_by="test",
                    progress={"images_only": True, "publish": True},
                )
            job = job_service.enqueue(
                "property_listing_pipeline", "alpha", requested_by="test",
                progress={"images_only": True, "publish": True,
                          "confirmation": "refresh-images:alpha"},
                idempotency_key="refresh-images:alpha",
            )
        self.assertEqual(job["status"], "queued")

    def test_jobs_are_queued_claimed_and_retryable(self):
        self.add_dev("alpha")
        job = job_service.enqueue("verify_mapping", "alpha", requested_by="test")
        self.assertEqual(job["status"], "queued")
        claimed = job_service.claim()
        self.assertEqual(claimed["id"], job["id"])
        job_service.fail(job["id"], "verification failed")
        self.assertTrue(job_service.retry(job["id"]))
        self.assertEqual(db.get_job(job["id"])["status"], "queued")

    def test_claim_requeues_expired_worker_lease(self):
        self.add_dev("alpha")
        job = job_service.enqueue("verify_mapping", "alpha", requested_by="test")
        self.assertIsNotNone(job_service.claim())
        self.conn.execute(
            "UPDATE pipeline_jobs SET updated_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", job["id"]),
        )
        self.conn.commit()
        reclaimed = job_service.claim(stale_after_seconds=1)
        self.assertEqual(reclaimed["id"], job["id"])
        self.assertEqual(reclaimed["attempts"], 2)

    def test_worker_initial_ingest_uses_one_verified_snapshot(self):
        self.add_dev("alpha", lifecycle_state="active")
        db.add_drive_mapping(
            "alpha", "folder", "https://drive.google.com/drive/folders/folder",
            mapping_state="verified", folder_kind="development_root", is_current=True,
        )
        job = job_service.enqueue("initial_ingest", "alpha", requested_by="test")
        snapshot = DriveSnapshot(
            status="complete", folder_id="folder", folder_name="Alpha",
            files=[{"id": "file-1"}], subfolders=[],
        )
        import crawl_basetotal_pdfs
        with mock.patch.object(run_catalog_jobs.drive, "list_folder_snapshot", return_value=snapshot), \
             mock.patch.object(crawl_basetotal_pdfs, "process_development",
                               return_value={"status": "done", "downloaded": 1}) as process:
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "succeeded")
        self.assertIs(process.call_args.kwargs["snapshot"], snapshot)
        self.assertEqual(process.call_args.kwargs["max_images"], 30)
        self.assertGreaterEqual(process.call_args.kwargs["max_files"], 40)
        self.assertEqual(db.get_job(job["id"])["status"], "succeeded")

    def test_worker_rejects_publish_without_confirmation(self):
        self.add_dev("alpha")
        with self.assertRaises(ValueError):
            job_service.enqueue("publish_webflow", "alpha", requested_by="test")
        job = job_service.enqueue(
            "publish_webflow", "alpha", requested_by="test",
            progress={"confirmation": "publish:alpha"},
        )
        result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(db.get_job(job["id"])["status"], "failed")
        self.assertIn("current validated MCP data", db.get_job(job["id"])["error"])

    def test_worker_accepts_full_republish_confirmation(self):
        self.add_dev("alpha")
        job = job_service.enqueue(
            "publish_listing", "alpha", requested_by="test",
            progress={
                "confirmation": "full-republish:alpha",
                "full_republish": True,
            },
        )
        self.assertEqual(job["status"], "queued")

    def test_worker_validation_records_not_ready_case(self):
        self.add_dev("alpha")
        job = job_service.enqueue("validate_ready", "alpha", requested_by="test")
        result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "succeeded")
        self.assertFalse(result["progress"]["ready"])
        self.assertEqual(db.get_job(job["id"])["status"], "succeeded")
        self.assertEqual(len(db.list_review_cases(dev_slug="alpha")), 1)

    def test_worker_runs_full_property_listing_pipeline(self):
        self.add_dev("alpha")
        with mock.patch.object(
            webflow_service, "property_listing_pipeline_block_reason", return_value=None,
        ):
            job = job_service.enqueue(
                webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
                "alpha", requested_by="test",
            )
        pipeline_result = {
            "dev_slug": "alpha", "status": "created", "item_id": "property-1",
            "published": False,
        }
        with mock.patch.object(
            run_catalog_jobs.webflow_service,
            "run_property_listing_pipeline",
            return_value=pipeline_result,
        ) as pipeline:
            result = run_catalog_jobs.run_once()

        self.assertEqual(result["status"], "succeeded")
        pipeline.assert_called_once_with("alpha", actor="test")
        self.assertEqual(
            result["progress"]["property_listing"], pipeline_result,
        )
        self.assertEqual(db.get_job(job["id"])["status"], "succeeded")

    def test_worker_forwards_explicit_force_full_to_property_pipeline(self):
        self.add_dev("alpha")
        with mock.patch.object(
            webflow_service, "property_listing_pipeline_block_reason", return_value=None,
        ):
            job = job_service.enqueue(
                webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
                "alpha", requested_by="test", progress={"force_full": True},
            )
        with mock.patch.object(
            run_catalog_jobs.webflow_service,
            "run_property_listing_pipeline",
            return_value={"dev_slug": "alpha", "status": "updated", "published": False},
        ) as pipeline:
            result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "succeeded")
        pipeline.assert_called_once_with("alpha", actor="test", force_full=True)


class WebflowLinkSafetyTest(_CatalogDbTest):
    def test_relink_clears_stale_sync_error(self):
        self.add_dev("alpha")
        db.save_webflow_link("alpha", webflow_service.MCP_COLLECTION,
                             "collection", "item")
        db.set_webflow_link_state(
            "alpha", webflow_service.MCP_COLLECTION, "verified",
            last_sync_status="pipeline_failed", last_error="stale failure",
        )

        link = db.save_webflow_link(
            "alpha", webflow_service.MCP_COLLECTION, "collection", "item",
        )

        self.assertIsNone(link["last_sync_at"])
        self.assertIsNone(link["last_sync_status"])
        self.assertIsNone(link["last_error"])

    def test_linked_content_patches_existing_item_without_creating_or_publishing(self):
        self.add_dev("alpha", lifecycle_state="active", data_state="current")
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "file",
                            "doc_type": "brochure"})
        db.record_drive_scan_result("alpha", "complete", 1, mapping_revision=1)
        db.save_webflow_link("alpha", webflow_service.MCP_COLLECTION,
                             "collection", "item")

        response = mock.Mock()
        response.raise_for_status.return_value = None
        with mock.patch.object(webflow_service.webflow, "configured", return_value=True), \
             mock.patch.object(webflow_service.webflow, "_item_fields",
                               return_value={"name": "Alpha"}), \
             mock.patch.object(webflow_service.webflow, "_field_key",
                               side_effect=lambda key: key), \
             mock.patch.object(webflow_service.requests, "patch",
                               return_value=response) as patch_request, \
             mock.patch.object(webflow_service.requests, "post") as post_request:
            result = webflow_service.patch_linked_content("alpha")

        self.assertEqual(result["status"], "updated")
        self.assertIn("/collections/collection/items/item",
                      patch_request.call_args.args[0])
        post_request.assert_not_called()

    def test_linked_backfill_skips_unlinked_item_without_network_write(self):
        self.add_dev("alpha", lifecycle_state="active", data_state="current")
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "file",
                            "doc_type": "brochure"})
        db.record_drive_scan_result("alpha", "complete", 1, mapping_revision=1)

        with mock.patch.object(webflow_service.webflow, "configured", return_value=True), \
             mock.patch.object(webflow_service.requests, "patch") as patch_request, \
             mock.patch.object(webflow_service.requests, "post") as post_request:
            result = webflow_service.sync_linked_catalog()

        self.assertEqual(result, {"created": 0, "updated": 0, "skipped": 1})
        patch_request.assert_not_called()
        post_request.assert_not_called()

    def test_unverified_link_is_not_patched(self):
        self.add_dev("alpha", lifecycle_state="active", data_state="current")
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "file",
                            "doc_type": "brochure"})
        db.record_drive_scan_result("alpha", "complete", 1, mapping_revision=1)
        db.save_webflow_link("alpha", webflow_service.MCP_COLLECTION,
                             "collection", "item", link_state="proposed")

        with mock.patch.object(webflow_service.webflow, "configured", return_value=True), \
             mock.patch.object(webflow_service.requests, "patch") as patch_request:
            result = webflow_service.patch_linked_content("alpha")

        self.assertEqual(result["status"], "unlinked")
        patch_request.assert_not_called()


class CatalogBedroomReconciliationTest(unittest.TestCase):
    def test_typed_range_widens_collapsed_extraction_bounds(self):
        self.assertEqual(
            catalog._reconcile_bedroom_bounds(
                3, 3, "2 & 3 Bedroom Residences",
                "2 & 3 Bedroom Residences with area relaxation",
            ),
            (2, 3),
        )

    def test_typed_range_fills_missing_bounds(self):
        self.assertEqual(
            catalog._reconcile_bedroom_bounds(None, None, "1, 2 and 3 Bedrooms"),
            (1, 3),
        )

    def test_no_typed_range_preserves_extraction(self):
        self.assertEqual(
            catalog._reconcile_bedroom_bounds(2, 2, None, None),
            (2, 2),
        )


class PropertyListingSyncTest(_CatalogDbTest):
    def test_rich_text_converts_markdown_bold_without_allowing_raw_html(self):
        self.assertEqual(
            webflow_service._rich_text("A **bold** <script>bad</script>"),
            "<p>A <strong>bold</strong> &lt;script&gt;bad&lt;/script&gt;</p>",
        )
        self.assertEqual(
            webflow_service._rich_text("Tulum&#x27;s **best** address"),
            "<p>Tulum's <strong>best</strong> address</p>",
        )
        self.assertEqual(
            webflow_service._rich_text("Tulum&amp;#x27;s **best** address"),
            "<p>Tulum's <strong>best</strong> address</p>",
        )

    def ready_dev(self, slug="alpha"):
        self.add_dev(
            slug, name="Alpha", location="Tulum", zone="Region 15",
            marketer="Acme", lifecycle_state="active", data_state="current",
            gmaps_lat=20.21, gmaps_lng=-87.46,
        )
        db.upsert_document({"dev_slug": slug, "drive_file_id": "file",
                            "doc_type": "brochure"})
        db.record_drive_scan_result(slug, "complete", 1, mapping_revision=1)
        return db.get_development(slug)

    def field_map(self):
        return dict(webflow_service._PROPERTY_FIELD_FALLBACKS)

    def test_property_listing_fields_include_surface_range(self):
        dev = self.ready_dev()
        db.upsert_price_sqm(
            "alpha", "price-file", "MXN", {"studio": 73500},
            size_m2_min=68, size_m2_max=92,
        )
        fields = webflow_service.property_listing_fields(
            dev, structured={"amenities": [], "description": ""},
            field_map=self.field_map(),
        )
        self.assertNotIn("developer", fields)
        self.assertEqual(fields["size-m2-min-2"], 68)
        self.assertEqual(fields["size-m2-max-2"], 92)

    def test_property_listing_fields_fall_back_to_brochure_dimensions(self):
        dev = self.ready_dev()
        fields = webflow_service.property_listing_fields(
            dev,
            structured={
                "amenities": [], "description": "5-bedroom villa",
                "size_m2_min": 360, "size_m2_max": 360,
                "bedrooms_min": 5, "bedrooms_max": 5,
            },
            field_map=self.field_map(),
        )
        self.assertEqual(fields["size-m2-min-2"], 360)
        self.assertEqual(fields["size-m2-max-2"], 360)
        self.assertEqual(fields["bedrooms-min"], 5)
        self.assertEqual(fields["bedrooms-max"], 5)

    def test_property_listing_fields_leave_pipeline_owned_rich_content_untouched(self):
        dev = self.ready_dev()
        fields = webflow_service.property_listing_fields(
            dev,
            structured={"description": "A basic description", "financing_plan": "10%"},
            field_map=self.field_map(),
        )

        self.assertNotIn("introduction", fields)
        self.assertNotIn("investment-summary-html", fields)
        self.assertNotIn("financing-plans-html", fields)
        self.assertTrue(fields["financing-plans"])

    def test_property_listing_fields_accepts_explicit_developer_only(self):
        dev = self.ready_dev()
        dev["developer"] = "IN-CAP"
        fields = webflow_service.property_listing_fields(
            dev, structured={"amenities": [], "description": ""},
            field_map=self.field_map(),
        )
        self.assertEqual(fields["developer"], "IN-CAP")

    def test_property_listing_sync_clears_legacy_marketer_developer_alias(self):
        self.ready_dev()
        response = mock.Mock(status_code=200)
        response.raise_for_status.return_value = None
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                                return_value={"amenities": [], "description": ""}), \
             mock.patch.object(webflow_service.requests, "patch",
                                return_value=response) as patch_request:
            result = webflow_service.sync_property_listing(
                "alpha",
                property_items=[{
                    "id": "property-1",
                    "fieldData": {"name": "Alpha", "developer": "ACME"},
                }],
                field_map=self.field_map(),
            )

        self.assertEqual(result["status"], "updated")
        self.assertIn("developer", result["changed"])
        self.assertIsNone(patch_request.call_args.kwargs["json"]["fieldData"]["developer"])

    def full_ready_dev(self, slug="alpha"):
        dev = self.ready_dev(slug)
        db.set_development_gmaps(slug, 20.21, -87.46, "Tulum")
        db.add_drive_mapping(
            slug, "folder", "https://drive.google.com/drive/folders/folder",
            mapping_state="verified", folder_kind="development_root", is_current=True,
        )
        return dev

    def test_property_listing_sync_creates_and_records_durable_link(self):
        self.ready_dev()
        response = mock.Mock(status_code=201)
        response.raise_for_status.return_value = None
        response.json.return_value = {"items": [{"id": "property-1"}]}
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                                return_value={"amenities": ["pool"], "description": "A home"}), \
             mock.patch.object(webflow_service.requests, "post",
                                return_value=response) as post_request:
            result = webflow_service.sync_property_listing(
                "alpha", field_map=self.field_map(),
            )

        self.assertEqual(result["status"], "created")
        self.assertEqual(result["item_id"], "property-1")
        self.assertTrue(post_request.call_args.args[0].endswith(
            f"/collections/{webflow_service.config.WEBFLOW_PROPERTY_COLLECTION_ID}/items/bulk"
        ))
        self.assertEqual(
            db.get_webflow_link("alpha", webflow_service.PROPERTY_COLLECTION)["item_id"],
            "property-1",
        )

    def test_property_listing_sync_updates_exact_reviewed_item_without_creating(self):
        dev = self.ready_dev()
        db.save_webflow_link(
            "alpha", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-1",
        )
        response = mock.Mock(status_code=200)
        response.raise_for_status.return_value = None
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                                return_value={"amenities": ["pool"], "description": "A home"}), \
             mock.patch.object(webflow_service.requests, "patch",
                                return_value=response) as patch_request, \
             mock.patch.object(webflow_service.requests, "post") as post_request:
            result = webflow_service.sync_property_listing(
                "alpha",
                property_items=[{
                    "id": "property-1", "isArchived": False,
                    "fieldData": {"name": dev["name"], "slug": "alpha-tulum"},
                }],
                field_map=self.field_map(),
            )

        self.assertEqual(result["status"], "updated")
        self.assertIn(
            f"/collections/{webflow_service.config.WEBFLOW_PROPERTY_COLLECTION_ID}/items/property-1",
            patch_request.call_args.args[0])
        post_request.assert_not_called()

    def test_property_listing_sync_rejects_ambiguous_exact_match(self):
        self.ready_dev()
        items = [
            {"id": "property-1", "fieldData": {"slug": "other", "name": "Alpha"}},
            {"id": "property-2", "fieldData": {"slug": "other-2", "name": "Alpha"}},
        ]
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service.requests, "post") as post_request:
            result = webflow_service.sync_property_listing(
                "alpha", property_items=items, field_map=self.field_map(),
            )

        self.assertEqual(result["status"], "ambiguous")
        post_request.assert_not_called()

    def test_full_property_pipeline_requires_verified_source(self):
        self.ready_dev()
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service.subprocess, "run") as run:
            result = webflow_service.run_property_listing_pipeline("alpha")

        self.assertEqual(result["status"], "blocked")
        self.assertIn("Drive source is not verified", result["reason"])
        run.assert_not_called()

    def test_full_property_pipeline_stops_before_webflow_writes_if_brief_fails(self):
        self.full_ready_dev()
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.dict(webflow_service.os.environ, {
                 "WEBFLOW_SITE_ID": "site",
                 "WEBFLOW_PRICES_COLLECTION_ID": "prices",
                 "WEBFLOW_DOCS_COLLECTION_ID": "docs",
             }, clear=False), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                               return_value={"price_range": "2,000,000 MXN",
                                             "amenities": ["pool"],
                                             "description": "A home"}), \
             mock.patch.object(webflow_service, "_fetch_property_items", return_value=[]), \
             mock.patch.object(
                 webflow_service, "run_investment_analysis_stage",
                 side_effect=RuntimeError("researched investment brief unavailable"),
             ), \
             mock.patch.object(webflow_service.subprocess, "run") as webflow_stage:
            with self.assertRaisesRegex(RuntimeError, "researched investment brief"):
                webflow_service.run_property_listing_pipeline("alpha")

        webflow_stage.assert_not_called()

    def test_overview_refresh_runs_only_the_overview_stage(self):
        dev = self.full_ready_dev()
        db.save_webflow_link(
            "alpha", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-1", link_state="verified",
            verified_by="test",
        )
        item = {
            "id": "property-1", "isArchived": False,
            "fieldData": {"name": "Alpha", "slug": "alpha-tulum"},
        }
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service, "property_listing_pipeline_block_reason", return_value=None), \
             mock.patch.object(webflow_service, "_fetch_property_items", side_effect=[[item], [item]]), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                               return_value={"amenities": [], "description": "A home"}), \
             mock.patch.object(
                 webflow_service.subprocess, "run",
                 return_value=mock.Mock(returncode=0, stdout="", stderr=""),
             ) as stage, \
             mock.patch.object(webflow_service, "run_investment_analysis_stage") as analysis, \
             mock.patch.object(webflow_service, "_verify_property_listing_pipeline_output",
                               return_value={"verified": True}):
            result = webflow_service.run_property_listing_pipeline(
                dev["slug"], refresh_overview=True,
            )

        self.assertEqual(result["status"], "updated")
        self.assertTrue(result["overview_refresh"])
        self.assertEqual(result["pipeline"], ["refresh_overview"])
        self.assertEqual(stage.call_count, 1)
        command = stage.call_args.args[0]
        self.assertTrue(command[1].endswith("create_listing_from_mcp.py"))
        self.assertIn("--refresh-overview", command)
        self.assertIn("--no-publish", command)
        self.assertNotIn("--force-full", command)
        self.assertNotIn("--refresh-images", command)
        analysis.assert_not_called()

    def test_neighborhood_refresh_runs_only_the_completion_stage(self):
        dev = self.full_ready_dev()
        db.save_webflow_link(
            "alpha", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-1", link_state="verified",
            verified_by="test",
        )
        item = {
            "id": "property-1", "isArchived": False,
            "fieldData": {"name": "Alpha", "slug": "alpha-tulum"},
        }
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service, "property_listing_pipeline_block_reason", return_value=None), \
             mock.patch.object(webflow_service, "_fetch_property_items", side_effect=[[item], [item]]), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                               return_value={"amenities": [], "description": "A home"}), \
             mock.patch.object(
                 webflow_service.subprocess, "run",
                 return_value=mock.Mock(returncode=0, stdout="", stderr=""),
             ) as stage, \
             mock.patch.object(webflow_service, "run_investment_analysis_stage") as analysis, \
             mock.patch.object(webflow_service, "_verify_property_listing_pipeline_output",
                               return_value={"verified": True}):
            result = webflow_service.run_property_listing_pipeline(
                dev["slug"], refresh_neighborhood=True,
            )

        self.assertEqual(result["status"], "updated")
        self.assertTrue(result["neighborhood_refresh"])
        self.assertEqual(result["pipeline"], ["refresh_neighborhood"])
        self.assertEqual(stage.call_count, 1)
        command = stage.call_args.args[0]
        self.assertTrue(command[1].endswith("complete_listing_from_mcp.py"))
        self.assertIn("--refresh-neighborhood", command)
        self.assertIn("--no-publish", command)
        self.assertNotIn("--force-full", command)
        analysis.assert_not_called()

    def test_brochure_refresh_runs_only_the_completion_stage(self):
        dev = self.full_ready_dev()
        db.save_webflow_link(
            "alpha", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-1", link_state="verified",
            verified_by="test",
        )
        item = {
            "id": "property-1", "isArchived": False,
            "fieldData": {"name": "Alpha", "slug": "alpha-tulum"},
        }
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service, "property_listing_pipeline_block_reason", return_value=None), \
             mock.patch.object(webflow_service, "_fetch_property_items", side_effect=[[item], [item]]), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                               return_value={"amenities": [], "description": "A home"}), \
             mock.patch.object(
                 webflow_service.subprocess, "run",
                 return_value=mock.Mock(returncode=0, stdout="", stderr=""),
             ) as stage, \
             mock.patch.object(webflow_service, "run_investment_analysis_stage") as analysis, \
             mock.patch.object(webflow_service, "_verify_property_listing_pipeline_output",
                               return_value={"verified": True}):
            result = webflow_service.run_property_listing_pipeline(
                dev["slug"], refresh_brochure=True,
            )

        self.assertEqual(result["status"], "updated")
        self.assertTrue(result["brochure_refresh"])
        self.assertEqual(result["pipeline"], ["refresh_brochure"])
        self.assertEqual(stage.call_count, 1)
        command = stage.call_args.args[0]
        self.assertTrue(command[1].endswith("complete_listing_from_mcp.py"))
        self.assertIn("--refresh-brochure", command)
        self.assertIn("--no-publish", command)
        self.assertNotIn("--force-full", command)
        analysis.assert_not_called()

    def test_overview_refresh_dry_run_is_scoped_to_the_introduction(self):
        dev = self.full_ready_dev()
        db.save_webflow_link(
            "alpha", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-1", link_state="verified",
            verified_by="test",
        )
        item = {
            "id": "property-1", "isArchived": False,
            "fieldData": {"name": "Alpha", "slug": "alpha-tulum"},
        }
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.object(webflow_service, "property_listing_pipeline_block_reason", return_value=None), \
             mock.patch.object(webflow_service, "_fetch_property_items", return_value=[item]), \
             mock.patch.object(webflow_service, "_run_property_listing_stage") as stage:
            result = webflow_service.run_property_listing_pipeline(
                dev["slug"], refresh_overview=True, dry_run=True,
            )

        self.assertEqual(result["status"], "planned_update")
        self.assertEqual(result["changed"], ["introduction"])
        stage.assert_not_called()

    def test_full_property_pipeline_verifier_rejects_missing_documentation(self):
        self.full_ready_dev()
        with mock.patch.dict(webflow_service.os.environ, {
                  "WEBFLOW_PRICES_COLLECTION_ID": "prices",
                  "WEBFLOW_DOCS_COLLECTION_ID": "docs",
              }, clear=False), \
             mock.patch.object(webflow_service.catalog, "freshest_document",
                               return_value={"local_path": "/tmp/price-list.pdf"}), \
             mock.patch.object(webflow_service, "_fetch_collection_items",
                               side_effect=[
                                   [{"id": "price-1", "isArchived": False,
                                     "fieldData": {"q-price-usd-min": 1,
                                                    "q-price-usd-max": 2}}],
                                   [],
                               ]):
            with self.assertRaisesRegex(RuntimeError, "Listing Documentation"):
                webflow_service._verify_property_listing_pipeline_output(
                    "alpha",
                    {"price_range": "2,000,000 MXN"},
                    {"fieldData": {"prices": "price-1"}},
                )

    def test_full_property_pipeline_verifier_rejects_missing_template_references(self):
        self.full_ready_dev()
        with mock.patch.dict(webflow_service.os.environ, {
            "WEBFLOW_CITIES_COLLECTION_ID": "cities",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID": "types",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID": "listing-types",
            "WEBFLOW_BEDROOMS_COLLECTION_ID": "bedrooms",
        }, clear=False), \
             mock.patch.object(webflow_service.catalog, "freshest_document",
                               return_value=None):
            with self.assertRaisesRegex(RuntimeError, "city-2"):
                webflow_service._verify_property_listing_pipeline_output(
                    "alpha", {}, {"fieldData": {}},
                )

    def test_full_property_pipeline_does_not_require_bedrooms_for_villa_only_data(self):
        self.full_ready_dev()
        db.upsert_price_sqm("alpha", "price-file", "MXN", {"villa": 73500})
        with mock.patch.dict(webflow_service.os.environ, {
            "WEBFLOW_CITIES_COLLECTION_ID": "cities",
            "WEBFLOW_PROPERTY_TYPES_COLLECTION_ID": "types",
            "WEBFLOW_LISTING_TYPES_COLLECTION_ID": "listing-types",
            "WEBFLOW_BEDROOMS_COLLECTION_ID": "bedrooms",
        }, clear=False), \
             mock.patch.object(webflow_service.catalog, "freshest_document",
                               return_value=None):
            result = webflow_service._verify_property_listing_pipeline_output(
                "alpha",
                {},
                {"fieldData": {
                    "city-2": "city-1",
                    "listing-type": "listing-1",
                }},
            )

        self.assertEqual(result["image_count"], 0)

    def test_full_property_pipeline_verifier_rejects_missing_images(self):
        self.full_ready_dev()
        image_path = self.path.with_suffix(".webp")
        image_path.write_bytes(b"image")
        try:
            with mock.patch.object(webflow_service.db, "get_documents", return_value=[{
                "mime_type": "image/webp", "local_path": str(image_path),
                "is_real_estate": 1, "caption_category": "amenity",
            }]), \
                 mock.patch.object(webflow_service.catalog, "freshest_document",
                                   return_value=None):
                with self.assertRaisesRegex(RuntimeError, "thumbnail-image"):
                    webflow_service._verify_property_listing_pipeline_output(
                        "alpha", {}, {"fieldData": {}},
                    )
        finally:
            image_path.unlink(missing_ok=True)

    def test_full_property_pipeline_verifier_ignores_construction_images(self):
        self.full_ready_dev()
        image_path = self.path.with_suffix(".webp")
        image_path.write_bytes(b"construction")
        try:
            with mock.patch.object(webflow_service.db, "get_documents", return_value=[{
                "mime_type": "image/webp", "local_path": str(image_path),
                "is_real_estate": 1, "fresh_tag": "construction",
            }]), \
                 mock.patch.object(webflow_service,
                                   "_property_listing_reference_requirements",
                                   return_value=[]), \
                 mock.patch.object(webflow_service.catalog, "freshest_document",
                                   return_value=None):
                result = webflow_service._verify_property_listing_pipeline_output(
                    "alpha", {}, {"fieldData": {}},
                )

            self.assertEqual(result["image_count"], 0)
        finally:
            image_path.unlink(missing_ok=True)

    def test_full_property_pipeline_runs_create_and_complete_without_publish(self):
        self.full_ready_dev()
        items = [
            [],
            [{
                "id": "property-1", "isArchived": False, "isDraft": True,
                "fieldData": {"name": "Alpha", "slug": "alpha-tulum", "introduction": "complete"},
            }],
        ]
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.dict(webflow_service.os.environ, {
                  "WEBFLOW_SITE_ID": "site",
                  "WEBFLOW_PRICES_COLLECTION_ID": "prices",
                  "WEBFLOW_DOCS_COLLECTION_ID": "docs",
             }, clear=False), \
             mock.patch.object(webflow_service.catalog, "_build_structured",
                               return_value={"price_range": "2,000,000 MXN",
                                             "amenities": ["pool"],
                                             "description": "A home"}), \
             mock.patch.object(webflow_service, "_fetch_property_items",
                                side_effect=items), \
              mock.patch.object(webflow_service,
                                "_verify_property_listing_pipeline_output",
                                return_value={"image_count": 0}), \
             mock.patch(
                 "mcp_server.investment_analysis_service.latest_status",
                 return_value={"status": "succeeded", "research_sources": 2},
             ), \
             mock.patch.object(webflow_service.subprocess, "run",
                                 return_value=completed) as run:
            result = webflow_service.run_property_listing_pipeline("alpha", actor="test")

        self.assertEqual(result["status"], "created")
        self.assertEqual(result["item_id"], "property-1")
        self.assertFalse(result["published"])
        self.assertTrue(result["draft"])
        self.assertEqual(result["verification"], {"image_count": 0})
        self.assertEqual(run.call_count, 4)
        analysis_command = run.call_args_list[0].args[0]
        self.assertIn("--analysis-only", analysis_command)
        self.assertNotIn("--force-analysis", analysis_command)
        for call in run.call_args_list[1:]:
            self.assertEqual(call.args[0][-3:], ["--dev", "alpha", "--no-publish"])
        self.assertEqual(
            result["pipeline"],
            ["investment_analysis", "create_listing_from_mcp",
             "sync_webflow_price_docs", "complete_listing_from_mcp"],
        )
        self.assertEqual(
            db.get_webflow_link("alpha", webflow_service.PROPERTY_COLLECTION)["item_id"],
            "property-1",
        )

    def test_full_property_pipeline_adds_force_flag_to_creator_stage(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(webflow_service.subprocess, "run", return_value=completed) as run:
            webflow_service._run_property_listing_stage(
                "create_listing_from_mcp.py", "alpha", force_full=True,
            )
            webflow_service._run_property_listing_stage(
                "sync_webflow_price_docs.py", "alpha", force_full=True,
            )
            webflow_service._run_property_listing_stage(
                "complete_listing_from_mcp.py", "alpha",
                analysis_only=True, force_analysis=True,
            )

        self.assertIn("--force-full", run.call_args_list[0].args[0])
        self.assertNotIn("--force-full", run.call_args_list[1].args[0])
        self.assertIn("--analysis-only", run.call_args_list[2].args[0])
        self.assertIn("--force-analysis", run.call_args_list[2].args[0])
        self.assertNotIn("--no-publish", run.call_args_list[2].args[0])

    def test_full_property_pipeline_passes_pinned_payload_to_each_stage(self):
        self.full_ready_dev()
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        payload = {
            "development": {"name": "Alpha"},
            "structured": {
                "description": "Pinned", "price_range": "100,000 USD",
                "currency": "USD", "amenities": ["pool"],
            },
            "gallery": [],
        }
        with mock.patch.object(webflow_service, "property_configured", return_value=True), \
             mock.patch.dict(webflow_service.os.environ, {
                 "WEBFLOW_SITE_ID": "site",
                 "WEBFLOW_PRICES_COLLECTION_ID": "prices",
                 "WEBFLOW_DOCS_COLLECTION_ID": "docs",
             }, clear=False), \
              mock.patch.object(webflow_service, "_fetch_property_items", side_effect=[[], [{
                  "id": "property-1", "isArchived": False, "isDraft": True,
                  "fieldData": {"name": "Alpha", "slug": "alpha-tulum"},
              }]]), \
              mock.patch.object(webflow_service, "_verify_property_listing_pipeline_output", return_value={}), \
              mock.patch(
                  "mcp_server.investment_analysis_service.latest_status",
                  return_value={"status": "succeeded", "research_sources": 2},
              ), \
              mock.patch.object(webflow_service.subprocess, "run", return_value=completed) as run:
             webflow_service.run_property_listing_pipeline("alpha", mcp_payload=payload)

        self.assertEqual(run.call_count, 4)
        for call in run.call_args_list:
            self.assertEqual(
                json.loads(call.kwargs["env"]["MCP_PUBLICATION_PAYLOAD_JSON"]),
                payload,
            )


class PropertyListingReviewTest(_CatalogDbTest):
    def setUp(self):
        super().setUp()
        self.items = [
            {
                "id": "property-playa",
                "isArchived": False,
                "fieldData": {
                    "name": "Akasha",
                    "slug": "akasha-playa-del-carmen",
                    "region": "Centro",
                },
            },
            {
                "id": "property-tulum",
                "isArchived": False,
                "fieldData": {
                    "name": "Akasha Homes",
                    "slug": "akasha-homes-tulum",
                    "region": "Centro",
                },
            },
            {
                "id": "property-other",
                "isArchived": False,
                "fieldData": {
                    "name": "Akasha",
                    "slug": "akasha-cancun",
                },
            },
        ]

    def test_candidates_use_location_to_disambiguate_same_name(self):
        tulum = self.add_dev("akasha", name="Akasha", location="Tulum")
        playa = self.add_dev("akasha-pdc", name="Akasha PDC", location="Playa del Carmen")

        tulum_candidates = webflow_service.property_listing_candidates(
            tulum, items=self.items,
        )
        playa_candidates = webflow_service.property_listing_candidates(
            playa, items=self.items,
        )

        self.assertEqual([row["item_id"] for row in tulum_candidates], ["property-tulum"])
        self.assertEqual([row["item_id"] for row in playa_candidates], ["property-playa"])
        self.assertEqual(tulum_candidates[0]["confidence"], "high")
        self.assertIn("same location: Tulum", tulum_candidates[0]["match_reason"])

    def test_candidates_match_camel_case_and_spaced_names(self):
        dev = self.add_dev("dejavu", name="DejaVu", location="Tulum")
        items = [{
            "id": "property-deja-vu",
            "isArchived": False,
            "fieldData": {
                "name": "Deja Vu",
                "slug": "deja-vu-tulum",
            },
        }]

        candidates = webflow_service.property_listing_candidates(dev, items=items)

        self.assertEqual([row["item_id"] for row in candidates], ["property-deja-vu"])
        self.assertEqual(candidates[0]["confidence"], "high")

    def test_match_does_not_prioritize_exact_slug_over_spaced_duplicate(self):
        dev = self.add_dev("dejavu", name="DejaVu", location="Tulum")
        items = [{
            "id": "property-exact",
            "isArchived": False,
            "fieldData": {
                "name": "DejaVu",
                "slug": "dejavu-tulum",
            },
        }, {
            "id": "property-spaced",
            "isArchived": False,
            "fieldData": {
                "name": "Deja Vu",
                "slug": "deja-vu-tulum",
            },
        }]

        item, error = webflow_service._property_item_match(dev, items, None)

        self.assertIsNone(item)
        self.assertEqual(
            error, "potential Property Listing duplicate; review candidates in the admin UI",
        )

    def test_match_data_surfaces_wrong_current_link_and_candidate(self):
        dev = self.add_dev("akasha", name="Akasha", location="Tulum")
        db.save_webflow_link(
            "akasha", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-playa",
        )

        with mock.patch.object(webflow_service, "property_configured", return_value=True):
            result = webflow_service.property_listing_match_data(
                dev["slug"], property_items=self.items,
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["current"]["item_id"], "property-playa")
        self.assertEqual(result["candidates"][0]["item_id"], "property-tulum")
        self.assertFalse(result["candidates"][0]["is_current"])

    def test_match_data_does_not_block_on_current_property_link(self):
        dev = self.add_dev("akasha-pdc", name="Akasha", location="Playa del Carmen")
        db.save_webflow_link(
            "akasha-pdc", webflow_service.PROPERTY_COLLECTION,
            "property-collection", "property-playa",
        )

        with mock.patch.object(webflow_service, "property_configured", return_value=True):
            result = webflow_service.property_listing_match_data(
                dev["slug"], property_items=self.items,
            )

        self.assertEqual(result["current"]["item_id"], "property-playa")
        self.assertEqual(result["candidates"], [])

    def test_remap_requires_explicit_takeover_and_moves_unique_link(self):
        self.add_dev("akasha", name="Akasha", location="Tulum")
        self.add_dev("akasha-homes", name="Akasha Homes", location="Tulum")
        collection_id = webflow_service.config.WEBFLOW_PROPERTY_COLLECTION_ID
        db.save_webflow_link(
            "akasha", webflow_service.PROPERTY_COLLECTION,
            collection_id, "property-playa",
        )
        db.save_webflow_link(
            "akasha-homes", webflow_service.PROPERTY_COLLECTION,
            collection_id, "property-tulum",
        )

        with mock.patch.object(webflow_service, "property_configured", return_value=True):
            with self.assertRaisesRegex(ValueError, "already linked to development akasha-homes"):
                webflow_service.remap_property_listing(
                    "akasha", "property-tulum", property_items=self.items,
                )

            result = webflow_service.remap_property_listing(
                "akasha", "property-tulum", replace=True,
                actor="test", property_items=self.items,
            )

        self.assertEqual(result["status"], "remapped")
        self.assertEqual(result["reassigned_from"], "akasha-homes")
        self.assertEqual(
            db.get_webflow_link("akasha", webflow_service.PROPERTY_COLLECTION)["item_id"],
            "property-tulum",
        )
        self.assertIsNone(
            db.get_webflow_link("akasha-homes", webflow_service.PROPERTY_COLLECTION)
        )

    def test_distinct_decision_removes_candidate_and_allows_new_listing(self):
        dev = self.add_dev("akasha-pdc", name="Akasha PDC", location="Playa del Carmen")

        with mock.patch.object(webflow_service, "property_configured", return_value=True):
            result = webflow_service.set_property_listing_match_decision(
                "akasha-pdc", "property-playa", "distinct",
                actor="test", property_items=self.items,
            )
            self.assertEqual(result["status"], "excluded")
            self.assertTrue(result["match_review_ready"])
            self.assertEqual(
                webflow_service.property_listing_candidates(dev, items=self.items), [],
            )
            match_data = webflow_service.property_listing_match_data(
                "akasha-pdc", property_items=self.items,
            )
            self.assertEqual(match_data["candidates"], [])
            self.assertEqual(
                match_data["excluded_candidates"][0]["item_id"], "property-playa",
            )
            item, error = webflow_service._property_item_match(dev, self.items, None)
            self.assertIsNone(item)
            self.assertIsNone(error)

        with mock.patch.object(webflow_service, "property_configured", return_value=True):
            restored = webflow_service.set_property_listing_match_decision(
                "akasha-pdc", "property-playa", "restore",
                actor="test", property_items=self.items,
            )
        self.assertEqual(restored["status"], "restored")
        self.assertEqual(
            webflow_service.property_listing_candidates(dev, items=self.items)[0]["item_id"],
            "property-playa",
        )

    def test_distinct_decision_overrides_exact_name_matching(self):
        dev = self.add_dev("akasha-pdc", name="Akasha", location="Playa del Carmen")
        items = [self.items[0]]

        with mock.patch.object(webflow_service, "property_configured", return_value=True):
            webflow_service.set_property_listing_match_decision(
                "akasha-pdc", "property-playa", "distinct",
                actor="test", property_items=items,
            )
            item, error = webflow_service._property_item_match(dev, items, None)

        self.assertIsNone(item)
        self.assertIsNone(error)


if __name__ == "__main__":
    unittest.main()
