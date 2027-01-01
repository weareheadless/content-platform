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
from mcp_server import scan_service, source_service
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
    def test_remap_requires_complete_successful_scanner_reconciliation(self):
        from mcp_server import operations_service, scanner_service
        self.add_dev("alpha", drive_folder_id="old")
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "old-file", "doc_type": "brochure"})
        candidate = db.add_drive_mapping("alpha", "new", "url")
        db.promote_drive_mapping(candidate["id"], verified_by="test")
        dev = db.get_development("alpha")
        scanner = scanner_service._legacy_scanner()
        snapshot = DriveSnapshot(status="complete", folder_id="new", folder_name="New",
                                 files=[{"id": "new-file", "name": "New.pdf", "mimeType": "application/pdf"}],
                                 subfolders=[])
        with mock.patch.object(scanner_service.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner_service.seeds, "seed_catalog", return_value={}), \
             mock.patch.object(scanner_service.seeds, "load_basetotal_snapshot", return_value={}), \
             mock.patch.object(scan_service, "periodic_targets", return_value=[dev]), \
             mock.patch.object(scanner_service.drive, "list_folder_snapshot", return_value=snapshot), \
             mock.patch.object(scanner, "process_new_files", side_effect=[
                 {"failed": 1}, {"failed": 0}]), \
             mock.patch("mcp_server.sync.sync_development") as sync:
            for failed in (True, False):
                run = db.create_scanner_run("manual", requested_by="test")
                scanner_service.run_cycle(run["id"])
                self.assertEqual(db.remap_pending("alpha"), failed)
                packet = operations_service.listing_publication_preflight("alpha")
                self.assertEqual("remap_pending" in {b["code"] for b in packet["blockers"]}, failed)
            sync.assert_called_once()
            self.assertIsNone(db.get_document_by_drive_id("alpha", "old-file"))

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


class ExpiredSourceSyncTest(_CatalogDbTest):
    """D4: an expired source reaches its live row; it never creates one."""

    def _expire(self, slug):
        for _ in range(3):
            db.record_drive_scan_result(slug, "unreachable", 0, mapping_revision=1,
                                        error_code="404")

    def test_linked_expired_listing_is_not_blocked_but_a_create_is(self):
        from mcp_server import config, wix_service
        self.add_dev("gone", lifecycle_state="active")
        self.add_dev("gone-new", lifecycle_state="active")
        self._expire("gone")
        self._expire("gone-new")
        db.save_wix_link("gone", site_id=config.WIX_LISTINGS_SITE_ID,
                         collection_id=config.WIX_LISTINGS_COLLECTION, item_id="i1")
        with mock.patch.object(wix_service, "missing_configuration", return_value=[]):
            self.assertTrue(wix_service.expired_source_update("gone"))
            self.assertEqual(wix_service.sync_blockers("gone"), [])
            self.assertFalse(wix_service.expired_source_update("gone-new"))
            self.assertTrue(wix_service.sync_blockers("gone-new"))

    def test_a_linked_listing_with_no_dated_evidence_is_expired_on_the_site(self):
        # No price list or brochure we can date is expired too (owner,
        # 2026-12-23): the site must say so even without a mapping.
        from mcp_server import config, wix_service
        self.add_dev("bare", lifecycle_state="active")
        db.save_wix_link("bare", site_id=config.WIX_LISTINGS_SITE_ID,
                         collection_id=config.WIX_LISTINGS_COLLECTION, item_id="i3")
        with mock.patch.object(wix_service, "missing_configuration", return_value=[]):
            self.assertTrue(wix_service.expired_source_update("bare"))
            self.assertEqual(wix_service.sync_blockers("bare"), [])

    def _doc(self, slug, file_id, when="2026-08-22T22:10:00Z"):
        db.get_conn().execute(
            "INSERT INTO documents (dev_slug, drive_file_id, drive_name, doc_type, "
            "modified_time, created_at) VALUES (?,?,'P.pdf','price_list',?,?)",
            (slug, file_id, when, when))

    def _service(self, answers):
        class Error(Exception):
            def __init__(self, status):
                self.resp = type("R", (), {"status": status})()

        class Files:
            def get(self, fileId, **kwargs):
                answer = answers[fileId]

                class Call:
                    def execute(self_inner):
                        if isinstance(answer, int):
                            raise Error(answer)
                        return answer
                return Call()

        return type("S", (), {"files": lambda self: Files()})()

    def test_a_file_imported_development_whose_documents_404_expires(self):
        from mcp_server import freshness, source_presence
        self.add_dev("filed", lifecycle_state="active")
        self.add_dev("shared", lifecycle_state="active")
        self.add_dev("foldered", lifecycle_state="active", drive_folder_id="folder-9")
        self._doc("filed", "f1"); self._doc("filed", "f2")
        self._doc("shared", "s1"); self._doc("shared", "s2")
        self._doc("foldered", "g1")
        service = self._service({"f1": 404, "f2": 403, "s1": 404,
                                 "s2": {"id": "s2", "trashed": False}, "g1": 404})
        self.assertEqual(freshness.state_for("filed")["state"], freshness.STALE)
        result = source_presence.refresh_from_documents(service=service)
        self.assertEqual(result["stale"], ["filed"])
        self.assertEqual(result["present"], ["shared"])
        state = freshness.state_for("filed")
        self.assertEqual((state["state"], state["source_state"]),
                         (freshness.EXPIRED, "stale"))
        # A folder scan owns "foldered"; one document still served is presence.
        self.assertNotEqual(freshness.state_for("shared")["state"], freshness.EXPIRED)
        self.assertNotEqual(freshness.state_for("foldered")["state"], freshness.EXPIRED)

        recovered = source_presence.refresh_from_documents(
            service=self._service({"f1": {"id": "f1"}, "f2": 404, "s1": 404,
                                   "s2": {"id": "s2"}, "g1": 404}))
        self.assertEqual(recovered["recovered"], ["filed"])
        self.assertEqual(db.get_development_source_state("filed")["state"], "present")

    def test_an_unclear_drive_answer_changes_nothing(self):
        from mcp_server import source_presence
        self.add_dev("quiet", lifecycle_state="active")
        self._doc("quiet", "q1"); self._doc("quiet", "q2")
        result = source_presence.refresh_from_documents(
            service=self._service({"q1": 404, "q2": 500}))
        self.assertEqual(result["unknown"], ["quiet"])
        self.assertIsNone(db.get_development_source_state("quiet"))

    def test_a_healthy_linked_listing_keeps_its_blockers(self):
        from mcp_server import config, wix_service
        self.add_dev("here", lifecycle_state="active")
        db.save_wix_link("here", site_id=config.WIX_LISTINGS_SITE_ID,
                         collection_id=config.WIX_LISTINGS_COLLECTION, item_id="i2")
        db.get_conn().execute(
            "INSERT INTO documents (dev_slug, drive_file_id, drive_name, doc_type, "
            "modified_time, created_at) VALUES ('here','f','P.pdf','price_list',"
            "'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')")
        with mock.patch.object(wix_service, "missing_configuration", return_value=[]):
            self.assertFalse(wix_service.expired_source_update("here"))
            self.assertIn("a verified current Drive development-root mapping is required",
                          wix_service.sync_blockers("here"))


class PublicDocumentVisibilityTest(_CatalogDbTest):
    def test_unverified_plan_stays_cached_without_supplying_public_facts(self):
        from mcp_server import extract_info, document_reads
        dev = self.add_dev("alpha", lifecycle_state="active")
        db.upsert_document(dict(dev_slug="alpha", drive_file_id="plan", drive_name="plan.png",
                                mime_type="image/png", doc_type="technical_specs", md5="version"))
        doc = db.get_document_by_drive_id("alpha", "plan")
        data = dict(listing_type_basis="unverified_vision_only", bedrooms_min=4,
                    bedrooms_max=4, size_m2_min=200, amenities=["Inferred sauna"])
        extract_info.store_extraction("alpha", "plan", "technical_specs", data, "fake", source=doc)
        for _ in range(2):
            st = catalog.build_payload(dev, include_published=False)["structured"]
            self.assertFalse(any(o.get("source_id") == "plan" for o in st["fact_evidence"]))
            self.assertNotIn("Inferred sauna", json.dumps(st))
            self.assertIn("unverified_vision_only", [g["gap"] for g in st["evidence_gaps"]])
            self.assertEqual(document_reads.matching_extraction(doc)["data"], data)

    def test_missing_media_cache_preserves_evidence_without_a_link(self):
        dev = self.add_dev("alpha", lifecycle_state="active")
        db.upsert_document({"dev_slug": "alpha", "drive_file_id": "missing",
                            "drive_name": "missing.pdf", "doc_type": "brochure",
                            "mime_type": "application/pdf", "md5": "version",
                            "local_path": None})
        with mock.patch.object(catalog, "_build_structured", wraps=catalog._build_structured) as build:
            payload = catalog.build_payload(dev, include_published=False)
        self.assertEqual(build.call_args.args[1][0]["drive_file_id"], "missing")
        self.assertNotIn("missing.pdf", json.dumps(payload["documents"]))

    def test_unresolved_and_mismatched_sources_are_not_served(self):
        dev = self.add_dev("alpha", lifecycle_state="active")
        for role in ("review", "mismatch"):
            db.upsert_document({
                "dev_slug": "alpha", "drive_file_id": role, "drive_name": role + ".pdf",
                "doc_type": "technical_specs", "mime_type": "application/pdf",
                "local_path": f"/tmp/{role}.pdf", "md5": role,
            })
            db.update_document_relevance("alpha", role, role)
        with mock.patch("mcp_server.catalog.links.make_document_url", return_value="https://static.test/doc"):
            payload = catalog.build_payload(dev, include_published=False)
        self.assertNotIn("mismatch.pdf", json.dumps(payload["documents"]))
        self.assertNotIn("review.pdf", json.dumps(payload["documents"]))
        self.assertIsNone(catalog.freshest_document("alpha", "technical_specs"))
        from mcp_server import operations_service

        def disputed():
            result = operations_service.listing_publication_preflight("alpha")
            return any(b["field"] == "documents.relevance" for b in result["blockers"])

        self.assertTrue(disputed())
        db.update_document_relevance("alpha", "review", "listing")
        self.assertTrue(disputed())
        db.set_document_public_visibility("alpha", "mismatch", False)
        self.assertFalse(disputed())
        self.assertEqual(catalog.freshest_document("alpha", "technical_specs")["drive_file_id"], "review")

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
    def test_retired_job_types_refuse_enqueue(self):
        self.add_dev("alpha")
        for job_type in sorted(db.RETIRED_JOB_TYPES):
            with self.assertRaisesRegex(ValueError, f"{job_type} is retired"):
                db.enqueue_job(job_type, "alpha", requested_by="test")
            with self.assertRaisesRegex(ValueError, f"{job_type} is retired"):
                job_service.enqueue(job_type, "alpha", requested_by="test")
        self.assertEqual(db.list_jobs(dev_slug="alpha"), [])

    def test_worker_fails_a_leftover_retired_row(self):
        self.add_dev("alpha")
        for index, job_type in enumerate(sorted(db.RETIRED_JOB_TYPES)):
            # A historical row may still be queued (or requeued by an old
            # worker). The worker must fail it with a clear reason.
            self.conn.execute(
                """INSERT INTO pipeline_jobs
                       (dev_slug, job_type, status, stage, requested_by,
                        created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?)""",
                ("alpha", job_type, "queued", "queued", "test",
                 f"2026-12-01T00:00:0{index}+00:00",
                 f"2026-12-01T00:00:0{index}+00:00"),
            )
            self.conn.commit()
        for job in db.list_jobs(dev_slug="alpha", limit=10):
            with self.assertRaisesRegex(
                run_catalog_jobs.JobExecutionError, "is retired: Webflow is disengaged",
            ):
                run_catalog_jobs.execute(job)
        result = run_catalog_jobs.run_once()
        self.assertEqual(result["status"], "failed")
        self.assertIn("is retired: Webflow is disengaged", result["error"])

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
        sync.assert_called_once_with(
            "alpha", confirmation=token, expected_item_id=None)

    def _automatic_wix_job(self, *, pin=None, key="delivery:7:wix",
                           trigger=None) -> dict:
        progress = {"confirmation": "sync-wix:alpha"}
        if trigger is not None:
            progress["trigger"] = trigger
        if pin is not None:
            progress["wix_item_id"] = pin
        return {"id": 1, "dev_slug": "alpha", "job_type": "sync_wix_listing",
                "idempotency_key": key, "progress_json": json.dumps(progress)}

    def test_an_automatic_wix_job_without_a_pin_fails_closed(self):
        self.add_dev("alpha")
        for job in (
            self._automatic_wix_job(),
            self._automatic_wix_job(key=None, trigger="mcp_publication"),
        ):
            with self.subTest(job=job), mock.patch.object(
                    run_catalog_jobs.wix_service, "sync_development") as sync:
                with self.assertRaisesRegex(
                    run_catalog_jobs.JobExecutionError, "no pinned Wix item ID",
                ):
                    run_catalog_jobs._run_wix_sync(job)
                sync.assert_not_called()

    def test_an_automatic_wix_job_passes_the_queued_item_id(self):
        self.add_dev("alpha")
        job = self._automatic_wix_job(pin="item-1", trigger="mcp_publication")
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded", "action": "updated",
                              "item_id": "item-1"}) as sync:
            progress = run_catalog_jobs._run_wix_sync(job)
        sync.assert_called_once_with(
            "alpha", confirmation="sync-wix:alpha", expected_item_id="item-1")
        self.assertEqual(progress["stage"], "wix_sync_complete")

    def test_an_operator_wix_job_still_calls_the_upsert_without_a_pin(self):
        self.add_dev("alpha")
        job = {"id": 1, "dev_slug": "alpha", "job_type": "sync_wix_listing",
               "idempotency_key": "wix-sync:alpha",
               "progress_json": json.dumps({"confirmation": "sync-wix:alpha"})}
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded"}) as sync:
            run_catalog_jobs._run_wix_sync(job)
        sync.assert_called_once_with(
            "alpha", confirmation="sync-wix:alpha", expected_item_id=None)

    def test_an_automatic_wix_retry_keeps_its_pinned_item(self):
        """A retry reuses the same row and progress, so it cannot lose the pin."""
        self.add_dev("alpha")
        with mock.patch("mcp_server.wix_service.sync_blockers", return_value=[]):
            job = job_service.enqueue(
                "sync_wix_listing", "alpha", requested_by="test",
                progress={"confirmation": "sync-wix:alpha",
                          "trigger": "delivery_obligation", "wix_item_id": "item-1"},
                idempotency_key="delivery:7:wix",
            )
        job_service.fail(job["id"], "transient Wix failure")
        self.assertTrue(job_service.retry(job["id"]))
        retried = db.get_job(job["id"])
        self.assertEqual(
            db._decode_json(retried["progress_json"])["wix_item_id"], "item-1")
        with mock.patch.object(
                run_catalog_jobs.wix_service, "sync_development",
                return_value={"status": "succeeded"}) as sync:
            run_catalog_jobs._run_wix_sync(retried)
        sync.assert_called_once_with(
            "alpha", confirmation="sync-wix:alpha", expected_item_id="item-1")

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


class CatalogBedroomObservationsTest(unittest.TestCase):
    """The unit-type mix is a typed observation, not a widening rule."""

    def test_unit_type_mix_names_the_documented_range(self):
        self.assertEqual(
            catalog._unit_type_bedroom_bounds("2 & 3 Bedroom Residences"), (2, 3))
        self.assertEqual(
            catalog._unit_type_bedroom_bounds("1, 2 and 3 Bedrooms"), (1, 3))
        self.assertEqual(
            catalog._unit_type_bedroom_bounds("2 Bedrooms (convertible to 3)"), (2, 3))
        self.assertEqual(catalog._unit_type_bedroom_bounds(None), (None, None))
        self.assertEqual(catalog._unit_type_bedroom_bounds(""), (None, None))

    def test_a_document_value_outside_the_mix_is_withheld_not_substituted(self):
        from mcp_server import facts

        structured = {"fact_evidence": [
            {"field": "bedrooms_min", "value": 5, "scope": "development"},
            {"field": "bedrooms_max", "value": 5, "scope": "development"},
            {"field": "bedrooms_min", "value": 0, "scope": "development"},
            {"field": "bedrooms_max", "value": 1, "scope": "development"},
        ]}
        resolved = facts.resolve_facts(structured)["values"]
        self.assertIsNone(resolved["bedrooms_min"])
        self.assertIsNone(resolved["bedrooms_max"])

