# -*- coding: utf-8 -*-
"""Tests for the Phase 2 incremental scanner logic (scripts.scan_mcp_updates).

Covers the pure, Drive-independent pieces:
  - should_process: MD5/modified-time skip/process decision
  - detect_fresh_tag: construction/showroom image tagging
  - recompute_delivery_statuses: derives delivery_date/status from raw value
"""
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

from mcp_server import scanner_service
from mcp_server import db

# /MCP/scripts is not a package (no __init__.py) and `scripts` on sys.path
# resolves to /REAIupdate/scripts, so load the scanner module by file path.
_SCANNER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "scan_mcp_updates.py"
_spec = importlib.util.spec_from_file_location("scan_mcp_updates", _SCANNER_PATH)
scanner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scanner)

_BACKFILL_PATH = Path(__file__).resolve().parent.parent / "scripts" / "backfill_drip_vision.py"
_backfill_spec = importlib.util.spec_from_file_location("backfill_drip_vision", _BACKFILL_PATH)
backfill = importlib.util.module_from_spec(_backfill_spec)
_backfill_spec.loader.exec_module(backfill)


class BackfillDripVisionTest(unittest.TestCase):
    def test_false_hold_does_not_consume_attempt_limit_or_starve_next_row(self):
        rows = [{"id": 1, "dev_slug": "dev"}, {"id": 2, "dev_slug": "dev"},
                {"id": 3, "dev_slug": "dev"}]
        conn = mock.Mock()
        conn.execute.side_effect = [
            mock.Mock(fetchall=mock.Mock(return_value=rows)),
            mock.Mock(fetchone=mock.Mock(return_value=(2, 0.0, 0))),
        ]
        process = mock.Mock(side_effect=[False, True])
        with mock.patch.object(backfill.db, "_running_under_tests", return_value=False), \
             mock.patch.object(backfill.db, "get_conn", return_value=conn), \
             mock.patch.object(backfill.drip_vision, "initialize"), \
             mock.patch.object(backfill.drip_vision, "process", process), \
             mock.patch("sys.argv", ["backfill_drip_vision.py", "--apply", "--limit", "1"]), \
             mock.patch("builtins.print") as output:
            backfill.main()

        self.assertEqual([call.args[0]["id"] for call in process.call_args_list], [1, 2])
        report = json.loads(output.call_args.args[0])
        self.assertEqual(report["processed"], 1)
        self.assertEqual(report["attempts"], 1)
        self.assertEqual(report["holds"], 1)
        self.assertEqual(report["pending_at_start"], 3)

    def test_holds_do_not_reset_three_consecutive_errors(self):
        rows = [{"id": i, "dev_slug": "dev"} for i in range(1, 6)]
        conn = mock.Mock()
        conn.execute.side_effect = [
            mock.Mock(fetchall=mock.Mock(return_value=rows)),
            mock.Mock(fetchone=mock.Mock(return_value=(0, 0.0, 0))),
        ]
        process = mock.Mock(side_effect=[
            RuntimeError("first"), False, RuntimeError("second"), False, RuntimeError("third"),
        ])
        with mock.patch.object(backfill.db, "_running_under_tests", return_value=False), \
             mock.patch.object(backfill.db, "get_conn", return_value=conn), \
             mock.patch.object(backfill.drip_vision, "initialize"), \
             mock.patch.object(backfill.drip_vision, "process", process), \
             mock.patch("sys.argv", ["backfill_drip_vision.py", "--apply"]), \
             mock.patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "third"):
                backfill.main()
        self.assertEqual(process.call_count, 5)

    def test_exact_progress_multiple_is_reported_once(self):
        rows = [{"id": i, "dev_slug": "dev"} for i in range(1, 26)]
        conn = mock.Mock()
        conn.execute.side_effect = [
            mock.Mock(fetchall=mock.Mock(return_value=rows)),
            mock.Mock(fetchone=mock.Mock(return_value=(25, 0.0, 0))),
        ]
        with mock.patch.object(backfill.db, "_running_under_tests", return_value=False), \
             mock.patch.object(backfill.db, "get_conn", return_value=conn), \
             mock.patch.object(backfill.drip_vision, "initialize"), \
             mock.patch.object(backfill.drip_vision, "process", return_value=True), \
             mock.patch("sys.argv", ["backfill_drip_vision.py", "--apply"]), \
             mock.patch("builtins.print") as output:
            backfill.main()
        self.assertEqual(output.call_count, 1)
        self.assertEqual(json.loads(output.call_args.args[0])["processed"], 25)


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

    def test_reclassification_only_updates_metadata_without_buying_a_read(self):
        file = dict(id="file", md5Checksum="same", doc_type="price_list",
                    mimeType="application/pdf", name="prices.pdf")
        snapshot = SimpleNamespace(status="complete", files=[file])
        with mock.patch.object(scanner, "_structure_plan", return_value={}), \
                mock.patch.object(scanner.classifier, "classify_documents", return_value=[file]), \
                mock.patch.object(scanner.classifier, "select_files_for_download", return_value=[file]), \
                mock.patch.object(scanner.db, "get_document_by_drive_id",
                                  return_value=dict(md5="same", doc_type="other")), \
                mock.patch.object(scanner.db, "update_document_type") as update, \
                mock.patch.object(scanner.drive, "download_file") as download, \
                mock.patch.object(scanner.extract_info, "extract_document_info") as read:
            scanner.process_new_files(dict(slug="dev", drive_folder_id="folder"), snapshot)
        update.assert_called_once_with("dev", "file", "price_list",
                                       source=dict(md5="same", doc_type="other"))
        download.assert_not_called()
        read.assert_not_called()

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


class ScannerIngestEventTest(unittest.TestCase):
    def test_unchanged_photo_observation_failure_does_not_starve_next_photo(self):
        photos = [
            {
                "id": "photo-1", "name": "first.jpg", "path": "first.jpg",
                "mimeType": "image/jpeg", "md5Checksum": "hash-1",
            },
            {
                "id": "photo-2", "name": "second.jpg", "path": "second.jpg",
                "mimeType": "image/jpeg", "md5Checksum": "hash-2",
            },
        ]
        existing = {
            photo["id"]: {
                "dev_slug": "alpha",
                "drive_file_id": photo["id"],
                "drive_name": photo["name"],
                "mime_type": photo["mimeType"],
                "md5": photo["md5Checksum"],
                "relevance": None,
                "publicly_shareable": 1,
            }
            for photo in photos
        }
        snapshot = SimpleNamespace(status="complete", files=photos)

        with mock.patch.object(scanner, "_structure_plan",
                              return_value={"sub_developments": []}), \
             mock.patch.object(scanner.classifier, "classify_documents",
                               side_effect=lambda files: files), \
             mock.patch.object(scanner.classifier, "select_files_for_download",
                               side_effect=lambda files, **kwargs: files), \
             mock.patch.object(scanner.db, "get_document_by_drive_id",
                               side_effect=lambda _slug, file_id: existing[file_id]), \
             mock.patch("mcp_server.drip_vision.observe", side_effect=[
                 RuntimeError("Stale photo source"), None,
             ]) as observe:
            stats = scanner.process_new_files(
                {"slug": "alpha", "drive_folder_id": "folder"},
                snapshot,
                return_details=True,
            )

        self.assertEqual(stats["failed"], 1)
        self.assertEqual(
            [call.args[1]["id"] for call in observe.call_args_list],
            ["photo-1", "photo-2"],
        )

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
                 mock.patch.object(scanner.extract_info, "extract_document_info") as full, \
                 mock.patch.object(scanner.sync.document_reads, "known", return_value=False), \
                 mock.patch.object(scanner.sync, "_do_price_data", return_value=None) as price, \
                 mock.patch.object(scanner.change_events, "record_ingested_file", side_effect=assert_persisted) as record, \
                 mock.patch.object(scanner.time, "sleep"):
                result = scanner.process_new_files(
                    {"slug": "shangri-la-villas", "name": "Shangri-La Villas", "drive_folder_id": "folder"},
                    snapshot, run_id=8, return_details=True,
                )

            self.assertEqual(result["processed"], 1)
            self.assertEqual(result["added"], 1)
            price.assert_called_once()
            full.assert_not_called()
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


class ScannerVerdictIdentityTest(unittest.TestCase):
    """Exercise verdict invalidation through process_new_files and SQLite."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.get_conn = mock.patch.object(scanner.db, "get_conn",
                                          return_value=self.conn)
        self.get_conn.start()
        self.addCleanup(self.get_conn.stop)
        scanner.db.init_db()
        self.conn.execute(
            """INSERT INTO developments (slug,name,created_at,updated_at)
               VALUES ('dev','Development','2026-01-01','2026-01-01')""")
        scanner.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "file-1",
            "drive_name": "brochure.pdf", "doc_type": "brochure",
            "mime_type": "application/pdf", "size_bytes": 6,
            "md5": "old-hash", "modified_time": "2026-01-01T00:00:00Z",
        })
        scanner.db.update_document_relevance("dev", "file-1", "mismatch")
        self.conn.commit()

    def stored(self):
        return scanner.db.get_document_by_drive_id("dev", "file-1")

    def run_scan(self, file_meta, *, downloaded=True, answer=(False, None),
                 mapping_revision=None):
        snapshot = SimpleNamespace(status="complete", files=[dict(file_meta)])
        downloads = []

        def download(meta, path):
            downloads.append(meta["id"])
            if not downloaded:
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"new pdf")
            return path

        classified = lambda files: [dict(files[0], doc_type="brochure")]
        with mock.patch.object(scanner, "_structure_plan",
                              return_value={"sub_developments": []}), \
             mock.patch.object(scanner.classifier, "classify_documents",
                               side_effect=classified), \
             mock.patch.object(scanner.classifier, "select_files_for_download",
                               side_effect=lambda files, **kwargs: files), \
             mock.patch.object(scanner.drive, "download_file", side_effect=download), \
             mock.patch.object(scanner.compressor, "compress_pdf"), \
             mock.patch.object(scanner.extractor, "extract_text",
                               return_value=("", None)), \
             mock.patch.object(scanner.sync, "read_new_document",
                               return_value=answer) as paid_read, \
             mock.patch.object(scanner.change_events, "record_ingested_file"), \
             mock.patch.object(scanner.config, "STORAGE_DIR",
                               Path(self.temp.name)), \
             mock.patch.object(scanner.config, "DOWNLOAD_DELAY", 0), \
             mock.patch.object(scanner.time, "sleep"):
            result = scanner.process_new_files(
                {"slug": "dev", "name": "Development", "drive_folder_id": "folder"},
                snapshot, mapping_revision=mapping_revision, return_details=True,
            )
        return result, downloads, paid_read

    def test_unchanged_flat_pdf_repairs_once_from_exact_original_without_a_read(self):
        import hashlib
        import fitz

        root = Path(self.temp.name)
        media = root / "compressed.pdf"
        flat = root / "flat.txt"
        flat.write_text("First page Second page")
        with fitz.open() as pdf:
            for line in ("First page", "Second page"):
                pdf.new_page().insert_text((72, 72), line)
            pdf.new_page()  # A blank back cover still counts as a page.
            original = pdf.tobytes()
            pdf.set_metadata({"title": "derivative"})
            pdf.save(media)
        md5 = hashlib.md5(original).hexdigest()
        self.conn.execute("""UPDATE documents SET md5=?, relevance=NULL, local_path=?,
                             text_path=? WHERE drive_file_id='file-1'""",
                          (md5, str(media), str(flat)))
        self.conn.commit()
        meta = dict(id="file-1", mimeType="application/pdf", md5Checksum=md5)

        def download(meta, path):
            path.write_bytes(original)
            return path

        with mock.patch.object(scanner.config, "STORAGE_DIR", root), \
             mock.patch.object(scanner.config, "TEXT_MIN_CHARS", 1), \
             mock.patch.object(scanner.drive, "download_file", side_effect=download) as fetch, \
             mock.patch.object(scanner.sync, "read_new_document") as reader:
            for _ in range(2):
                scanner._repair_flat_pdf(self.stored(), meta)
            fetch.assert_called_once()
            reader.assert_not_called()
        text = Path(self.stored()["text_path"]).read_text()
        self.assertIn("Second page", text.split("\f")[1])
        self.assertEqual(self.stored()["local_path"], str(media))
        self.assertEqual(flat.read_text(), "First page Second page")

    def test_delivery_replay_requires_the_scanned_mapping_revision(self):
        self.conn.execute("UPDATE developments SET drive_folder_id='folder' WHERE slug='dev'")
        self.conn.commit()
        for expected_revision, delivery in ((1, None), (0, "may-2029")):
            with self.subTest(scanned_revision=expected_revision):
                result, _, reader = self.run_scan({
                    "id": f"new-{expected_revision}", "name": "brochure.pdf",
                    "mimeType": "application/pdf", "md5Checksum": f"bytes-{expected_revision}",
                }, answer=(False, {"delivery": "may-2029"}), mapping_revision=expected_revision)
                self.assertEqual(result["processed"], 1)
                reader.assert_called_once()
                self.assertEqual(scanner.db.get_development("dev")["delivery"], delivery)

    def test_lost_md5_with_same_timestamp_reviews_without_download(self):
        result, downloads, paid_read = self.run_scan({
            "id": "file-1", "name": "brochure.pdf", "mimeType": "application/pdf",
            "md5Checksum": None, "modifiedTime": "2026-01-01T00:00:00Z",
        })
        self.assertEqual(result["processed"], 0)
        self.assertEqual(downloads, [])
        self.assertEqual(self.stored()["relevance"], "review")
        paid_read.assert_not_called()

    def test_failed_replacement_download_leaves_verdict_at_review(self):
        result, downloads, paid_read = self.run_scan({
            "id": "file-1", "name": "brochure.pdf", "mimeType": "application/pdf",
            "md5Checksum": "new-hash", "modifiedTime": "2026-02-01T00:00:00Z",
        }, downloaded=False)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(downloads, ["file-1"])
        self.assertEqual(self.stored()["relevance"], "review")
        self.assertEqual(self.stored()["md5"], "old-hash")
        paid_read.assert_not_called()
        result, _, retry = self.run_scan({
            "id": "file-1", "name": "brochure.pdf", "mimeType": "application/pdf",
            "md5Checksum": "new-hash", "modifiedTime": "2026-02-01T00:00:00Z",
        })
        self.assertEqual(result["processed"], 1)
        self.assertEqual(self.stored()["relevance"], "review")
        retry.assert_not_called()

    def test_photo_backfill_filters_holds_before_limit(self):
        spec = importlib.util.spec_from_file_location(
            "backfill_drip_vision", _SCANNER_PATH.with_name("backfill_drip_vision.py"))
        backfill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backfill)
        self.conn.execute("UPDATE documents SET mime_type='image/jpeg'")
        scanner.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "eligible", "drive_name": "photo.jpg",
            "mime_type": "image/jpeg", "doc_type": "photo", "md5": "eligible-hash",
        })
        with mock.patch.object(backfill.db, "_running_under_tests", return_value=False), \
             mock.patch.object(backfill.drip_vision, "process") as process, \
             mock.patch.object(backfill.sys, "argv", ["backfill", "--apply", "--limit", "1"]):
            backfill.main()
        self.assertEqual([call.args[0]["drive_file_id"] for call in process.call_args_list],
                         ["eligible"])

    def test_disputed_image_skips_both_readers(self):
        with mock.patch.object(scanner.image_compressor, "compress_image", return_value=None), \
             mock.patch("mcp_server.drip_vision.observe") as observe:
            meta = {
                "id": "file-1", "name": "plan.jpg", "mimeType": "image/jpeg",
                "md5Checksum": "new-hash", "modifiedTime": "2026-02-01T00:00:00Z",
            }
            result, _, reader = self.run_scan(meta)
            replay, downloads, retry = self.run_scan(meta)
            self.assertEqual(replay["processed"], 0)
            self.assertEqual(downloads, [])
            retry.assert_not_called()
        self.assertEqual(result["processed"], 1)
        self.assertEqual(self.stored()["relevance"], "review")
        reader.assert_not_called()
        observe.assert_not_called()

    def test_same_bytes_preserves_verdict_without_download(self):
        result, downloads, paid_read = self.run_scan({
            "id": "file-1", "name": "brochure.pdf", "mimeType": "application/pdf",
            "md5Checksum": "old-hash", "modifiedTime": "2026-02-01T00:00:00Z",
        })
        self.assertEqual(result["processed"], 0)
        self.assertEqual(downloads, [])
        self.assertEqual(self.stored()["relevance"], "mismatch")
        paid_read.assert_not_called()

    def test_replacement_ingests_but_does_not_make_paid_read(self):
        result, downloads, paid_read = self.run_scan({
            "id": "file-1", "name": "brochure.pdf", "mimeType": "application/pdf",
            "md5Checksum": "new-hash", "modifiedTime": "2026-02-01T00:00:00Z",
        })
        self.assertEqual(result["processed"], 1)
        self.assertEqual(downloads, ["file-1"])
        self.assertEqual(self.stored()["md5"], "new-hash")
        self.assertEqual(self.stored()["relevance"], "review")
        paid_read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
