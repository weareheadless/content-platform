# -*- coding: utf-8 -*-
"""Tests for the Phase 2 incremental scanner logic (scripts.scan_mcp_updates).

Covers the pure, Drive-independent pieces:
  - should_process: MD5/modified-time skip/process decision
  - detect_fresh_tag: construction/showroom image tagging
  - recompute_delivery_statuses: derives delivery_date/status from raw value
"""
import importlib.util
import json
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

from mcp_server import scanner_service

# /MCP/scripts is not a package (no __init__.py) and `scripts` on sys.path
# resolves to /REAIupdate/scripts, so load the scanner module by file path.
_SCANNER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "scan_mcp_updates.py"
_spec = importlib.util.spec_from_file_location("scan_mcp_updates", _SCANNER_PATH)
scanner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scanner)


class ShouldProcessTest(unittest.TestCase):
    def test_new_file_processes(self):
        self.assertTrue(scanner.should_process(None, "abc123"))

    def test_unchanged_skips(self):
        self.assertFalse(scanner.should_process("abc123", "abc123"))

    def test_changed_processes(self):
        self.assertTrue(scanner.should_process("abc123", "def456"))

    def test_existing_but_new_md5_none(self):
        # Existing row but no new md5 -> treat as changed (reprocess).
        self.assertTrue(scanner.should_process("abc123", None))

    def test_existing_null_md5_uses_modified_time(self):
        self.assertFalse(scanner.should_process(
            None, None, "2026-09-21T10:00:00Z", "2026-09-21T10:00:00Z"))
        self.assertTrue(scanner.should_process(
            None, None, "2026-09-21T10:00:00Z", "2026-09-21T11:00:00Z"))

    def test_existing_without_fingerprint_is_not_retried_forever(self):
        self.assertFalse(scanner.change_detection.file_needs_processing(
            {"md5": None, "modified_time": None},
            {"md5Checksum": None, "modifiedTime": None},
        ))

    def test_reclassification_triggers_processing_even_when_file_hash_is_same(self):
        self.assertTrue(scanner.change_detection.file_needs_processing(
            {"md5": "same", "doc_type": "other"},
            {"md5Checksum": "same", "doc_type": "price_list"},
        ))

    def test_structure_fingerprint_ignores_content_only_metadata(self):
        before = [{"id": "1", "name": "brochure.pdf", "path": "Docs/brochure.pdf",
                   "mimeType": "application/pdf", "modifiedTime": "old"}]
        after = [{"id": "1", "name": "brochure.pdf", "path": "Docs/brochure.pdf",
                  "mimeType": "application/pdf", "modifiedTime": "new"}]
        self.assertEqual(
            scanner.change_detection.structure_fingerprint(before),
            scanner.change_detection.structure_fingerprint(after),
        )

    def test_unchanged_structure_uses_cached_plan_without_llm(self):
        files = [{"name": "brochure.pdf", "path": "Docs/brochure.pdf",
                  "mimeType": "application/pdf"}]
        fingerprint = scanner.change_detection.structure_fingerprint(files)
        cached = {"sub_developments": [], "fallback": True}
        with mock.patch.object(
            scanner.db, "get_drive_scan_state",
            return_value={"last_structure_hash": fingerprint,
                          "last_structure_plan": json.dumps(cached)},
        ), mock.patch.object(scanner.structure_classifier,
                             "resolve_sub_developments") as m_resolve:
            plan = scanner._structure_plan("parent", files)

        self.assertEqual(plan["sub_developments"], [])
        self.assertEqual(plan["parent_files"], [])
        m_resolve.assert_not_called()

    def test_cached_incomplete_folder_is_kept_in_parent_file_set(self):
        files = [
            {"name": "biodigestor ficha tecnica.pdf",
             "path": "SHANGRI-LA PROYECTO COMPLETO/biodigestor ficha tecnica.pdf",
             "mimeType": "application/pdf"},
            {"name": "lista en pesos.pdf",
             "path": "SHANGRI-LA PROYECTO COMPLETO/lista en pesos.pdf",
             "mimeType": "application/pdf"},
        ]
        fingerprint = scanner.change_detection.structure_fingerprint(files)
        cached = {
            "sub_developments": [{
                "name": "SHANGRI-LA PROYECTO COMPLETO",
                "path": "SHANGRI-LA PROYECTO COMPLETO",
                "is_complete": False,
                "matches_known": None,
            }],
            "fallback": False,
        }
        with mock.patch.object(
            scanner.db, "get_drive_scan_state",
            return_value={"last_structure_hash": fingerprint,
                          "last_structure_plan": json.dumps(cached)},
        ), mock.patch.object(scanner.structure_classifier,
                              "resolve_sub_developments") as m_resolve:
            plan = scanner._structure_plan("shangri-la-villas", files)

        self.assertEqual({f["name"] for f in plan["parent_files"]},
                         {"biodigestor ficha tecnica.pdf", "lista en pesos.pdf"})
        m_resolve.assert_not_called()

    def test_snapshot_diff_does_not_emit_before_ingestion(self):
        file = {
            "id": "pdf-1", "name": "brochure.pdf", "path": "brochure.pdf",
            "mimeType": "application/pdf", "md5Checksum": "hash-1",
        }
        snapshot = SimpleNamespace(status="complete", files=[file])
        with mock.patch.object(scanner.db, "get_documents", return_value=[]), \
             mock.patch.object(scanner.classifier, "classify_documents",
                               side_effect=lambda files: [dict(files[0], doc_type="brochure")]), \
             mock.patch.object(scanner.classifier, "select_files_for_download",
                               side_effect=lambda files, **kwargs: files), \
             mock.patch.object(scanner.db, "record_change_event") as record:
            changes = scanner_service._file_changes("alpha", snapshot, run_id=1)
        self.assertEqual(len(changes["added"]), 1)
        record.assert_not_called()


class DetectFreshTagTest(unittest.TestCase):
    def test_construction_keywords(self):
        cases = [
            "construction_progress_01.jpg",
            "avance_obra_02.jpg",
            "progress_phase_3.jpg",
            "estructura_edificio.jpg",
            "foundation_work.jpg",
            "cimentacion.jpg",
            "roofing_installed.jpg",
            "techado.jpg",
            "finishes_kitchen.jpg",
            "acabados_sala.jpg",
            "phase_2.jpg",
            "fase_1.jpg",
        ]
        for name in cases:
            self.assertEqual(scanner.detect_fresh_tag(name), "construction", name)

    def test_showroom_keywords(self):
        cases = [
            "showroom_interior.jpg",
            "model_home.jpg",
            "casa_muestra.jpg",
        ]
        for name in cases:
            self.assertEqual(scanner.detect_fresh_tag(name), "showroom", name)

    def test_showroom_wins_over_construction(self):
        # "showroom" is checked first; a name with both tags -> showroom.
        self.assertEqual(
            scanner.detect_fresh_tag("showroom_construction.jpg"), "showroom"
        )

    def test_normal_image_returns_none(self):
        cases = [
            "IMG_1234.jpg",
            "render_front.jpg",
            "pool_area.jpg",
            "master_plan.jpg",
            "photo_1.webp",
            "",
            None,
        ]
        for name in cases:
            self.assertIsNone(scanner.detect_fresh_tag(name), name)

    def test_case_insensitive(self):
        self.assertEqual(scanner.detect_fresh_tag("CONSTRUCTION_01.JPG"), "construction")
        self.assertEqual(scanner.detect_fresh_tag("ShowRoom.jpg"), "showroom")


class RecomputeDeliveryStatusesTest(unittest.TestCase):
    def test_derives_status_and_date(self):
        devs = [
            {"slug": "a", "delivery": "jun-2027"},
            {"slug": "b", "delivery": "Inmediata"},
            {"slug": "c", "delivery": None},  # skipped
            {"slug": "d", "delivery": ""},    # skipped
        ]
        with mock.patch.object(scanner.db, "list_developments", return_value=devs) as m_list, \
             mock.patch.object(scanner.db, "update_development_delivery") as m_update:
            updated = scanner.recompute_delivery_statuses()

        m_list.assert_called_once()
        self.assertEqual(updated, 2)
        # a: jun-2027 -> future -> under_construction
        m_update.assert_any_call("a", "2027-06-01", "under_construction")
        # b: Inmediata -> ready, no date
        m_update.assert_any_call("b", None, "ready")
        # c and d must NOT be updated.
        for call in m_update.call_args_list:
            self.assertNotIn(call.args[0], ("c", "d"))

    def test_no_delivery_values_updates_nothing(self):
        devs = [{"slug": "a", "delivery": None}, {"slug": "b", "delivery": ""}]
        with mock.patch.object(scanner.db, "list_developments", return_value=devs), \
             mock.patch.object(scanner.db, "update_development_delivery") as m_update:
            updated = scanner.recompute_delivery_statuses()
        self.assertEqual(updated, 0)
        m_update.assert_not_called()


class StaleDocumentSafetyTest(unittest.TestCase):
    def setUp(self):
        self.dev = {"slug": "safe-dev", "drive_folder_id": "root"}
        self.documents = [
            {"drive_file_id": "known", "drive_name": "Known.pdf"},
            {"drive_file_id": "missing", "drive_name": "Missing.pdf"},
        ]

    def snapshot(self, status="complete", files=None):
        return scanner.drive.DriveSnapshot(
            status=status,
            folder_id="root",
            folder_name=None,
            files=[] if files is None else files,
            subfolders=[],
        )

    def test_partial_snapshot_cannot_remove_documents(self):
        snapshot = self.snapshot("partial", [{"id": "known"}])
        with mock.patch.object(scanner.db, "get_documents") as m_get, \
             mock.patch.object(scanner.db, "remove_document") as m_remove:
            removed = scanner.remove_stale_documents(self.dev, snapshot)

        self.assertEqual(removed, 0)
        m_get.assert_not_called()
        m_remove.assert_not_called()

    def test_failed_snapshot_cannot_remove_documents(self):
        snapshot = self.snapshot("failed")
        with mock.patch.object(scanner.db, "get_documents") as m_get, \
             mock.patch.object(scanner.db, "remove_document") as m_remove:
            removed = scanner.remove_stale_documents(self.dev, snapshot)

        self.assertEqual(removed, 0)
        m_get.assert_not_called()
        m_remove.assert_not_called()

    def test_complete_empty_snapshot_cannot_remove_documents(self):
        snapshot = self.snapshot("complete")
        with mock.patch.object(scanner.db, "get_documents") as m_get, \
             mock.patch.object(scanner.db, "remove_document") as m_remove:
            removed = scanner.remove_stale_documents(self.dev, snapshot)

        self.assertEqual(removed, 0)
        m_get.assert_not_called()
        m_remove.assert_not_called()

    def test_complete_snapshot_removes_only_confirmed_stale_document(self):
        snapshot = self.snapshot("complete", [{"id": "known"}])
        with mock.patch.object(scanner.db, "get_documents", return_value=self.documents), \
             mock.patch.object(scanner.db, "remove_document") as m_remove:
            removed = scanner.remove_stale_documents(self.dev, snapshot)

        self.assertEqual(removed, 1)
        m_remove.assert_called_once_with("safe-dev", "missing")


class ScannerSnapshotReuseTest(unittest.TestCase):
    def test_cycle_uses_one_snapshot_for_ingest_and_reconciliation(self):
        dev = {"slug": "one-pass", "drive_folder_id": "root"}
        snapshot = scanner.drive.DriveSnapshot(
            status="complete",
            folder_id="root",
            folder_name=None,
            files=[{"id": "current"}],
            subfolders=[],
        )
        with mock.patch.object(scanner.seeds, "seed_catalog", return_value={}), \
             mock.patch.object(scanner.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner.db, "list_developments", return_value=[dev]), \
             mock.patch.object(scanner.drive, "list_folder_snapshot", return_value=snapshot) as m_list, \
             mock.patch.object(scanner, "process_new_files", return_value=0) as m_process, \
              mock.patch.object(scanner, "remove_stale_documents", return_value=0) as m_remove, \
              mock.patch.object(scanner, "recompute_delivery_statuses", return_value=0), \
              mock.patch.object(scanner.webflow_service, "patch_linked_content") as m_patch, \
              mock.patch("mcp_server.operations_service.queue_automatic_listing_update",
                         return_value={"status": "unlinked"}), \
              mock.patch.object(scanner.db, "count_documents", return_value=0):
            scanner.run_cycle()

        m_list.assert_called_once_with("root")
        m_process.assert_called_once_with(dev, snapshot)
        m_remove.assert_called_once_with(dev, snapshot)

    def test_global_drive_failure_stops_before_project_scans(self):
        with mock.patch.object(scanner.seeds, "seed_catalog", return_value={"total": 1}), \
             mock.patch.object(scanner.drive, "check_access", return_value=(False, "expired")), \
             mock.patch.object(scanner.db, "list_developments") as m_devs, \
             mock.patch.object(scanner.drive, "list_folder_snapshot") as m_list:
            result = scanner.run_cycle()

        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["drive_error"], "expired")
        m_devs.assert_not_called()
        m_list.assert_not_called()

    def test_incomplete_snapshot_does_not_patch_webflow(self):
        dev = {"slug": "frozen", "drive_folder_id": "root"}
        snapshot = scanner.drive.DriveSnapshot(
            status="partial",
            folder_id="root",
            folder_name=None,
            files=[{"id": "observed"}],
            subfolders=[],
        )
        with mock.patch.object(scanner.seeds, "seed_catalog", return_value={}), \
             mock.patch.object(scanner.drive, "check_access", return_value=(True, None)), \
             mock.patch.object(scanner.db, "list_developments", return_value=[dev]), \
             mock.patch.object(scanner.drive, "list_folder_snapshot", return_value=snapshot), \
             mock.patch.object(scanner, "process_new_files", return_value=0), \
             mock.patch.object(scanner, "remove_stale_documents", return_value=0), \
             mock.patch.object(scanner, "recompute_delivery_statuses", return_value=0), \
             mock.patch.object(scanner.webflow_service, "patch_linked_content") as m_patch, \
             mock.patch.object(scanner.db, "get_documents", return_value=[{"id": 1}]), \
             mock.patch.object(scanner.db, "count_documents", return_value=1):
            scanner.run_cycle()

        m_patch.assert_not_called()


class ScannerIngestEventTest(unittest.TestCase):
    def test_parent_content_subfolder_is_ingested_and_event_emits_after_upsert(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf") as source:
            file_meta = {
                "id": "price-id", "name": "LISTA EN PESOS OCTUBRE 2025.pdf",
                "path": "SHANGRI-LA PROYECTO COMPLETO/LISTA EN PESOS OCTUBRE 2025.pdf",
                "mimeType": "application/pdf", "md5Checksum": "file-hash",
                "modifiedTime": "2026-10-08T00:00:00Z",
            }
            persisted = {}
            def lookup(_slug, file_id):
                return persisted.get(file_id)
            def upsert(row):
                persisted[row["drive_file_id"]] = dict(row)

            snapshot = SimpleNamespace(status="complete", files=[file_meta])
            plan = {
                "sub_developments": [{"name": "SHANGRI-LA PROYECTO COMPLETO"}],
                "root_files": [],
                "parent_files": [file_meta],
            }
            def assert_persisted(*args, **kwargs):
                self.assertIn("price-id", persisted)
                return {"id": 1}

            with mock.patch.object(scanner, "_structure_plan", return_value=plan), \
                 mock.patch.object(scanner, "_process_sub_development", return_value=False), \
                 mock.patch.object(scanner.classifier, "classify_documents",
                                   side_effect=lambda files: [dict(files[0], doc_type="price_list")]), \
                 mock.patch.object(scanner.classifier, "select_files_for_download",
                                   side_effect=lambda files, **kwargs: files), \
                 mock.patch.object(scanner.db, "get_document_by_drive_id", side_effect=lookup), \
                 mock.patch.object(scanner.db, "upsert_document", side_effect=upsert), \
                 mock.patch.object(scanner.drive, "download_file", return_value=Path(source.name)), \
                 mock.patch.object(scanner.compressor, "compress_pdf"), \
                 mock.patch.object(scanner.extractor, "extract_text", return_value=("", None)), \
                 mock.patch.object(scanner.extract_info, "extract_document_info", return_value=None), \
                 mock.patch.object(scanner.sync, "_do_price_data"), \
                 mock.patch.object(scanner.change_events, "record_ingested_file", side_effect=assert_persisted) as record, \
                 mock.patch.object(scanner.time, "sleep"):
                result = scanner.process_new_files(
                    {"slug": "shangri-la-villas", "name": "Shangri-La Villas", "drive_folder_id": "folder"},
                    snapshot, run_id=8, return_details=True,
                )

            self.assertEqual(result["processed"], 1)
            self.assertEqual(result["added"], 1)
            record.assert_called_once()
            self.assertEqual(record.call_args.kwargs["run_id"], 8)

    def test_failed_download_does_not_emit_change_event(self):
        file_meta = {
            "id": "failed-id", "name": "brochure.pdf", "path": "brochure.pdf",
            "mimeType": "application/pdf", "md5Checksum": "hash",
        }
        snapshot = SimpleNamespace(status="complete", files=[file_meta])
        with mock.patch.object(scanner, "_structure_plan", return_value={"sub_developments": []}), \
             mock.patch.object(scanner.classifier, "classify_documents",
                               side_effect=lambda files: [dict(files[0], doc_type="brochure")]), \
             mock.patch.object(scanner.classifier, "select_files_for_download",
                               side_effect=lambda files, **kwargs: files), \
             mock.patch.object(scanner.db, "get_document_by_drive_id", return_value=None), \
             mock.patch.object(scanner.drive, "download_file", return_value=None), \
             mock.patch.object(scanner.change_events, "record_ingested_file") as record:
            result = scanner.process_new_files(
                {"slug": "alpha", "drive_folder_id": "folder"},
                snapshot, return_details=True,
            )
        self.assertEqual(result["processed"], 0)
        self.assertEqual(result["failed"], 1)
        record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
