# -*- coding: utf-8 -*-
"""Tests for the offline document-type audit."""
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, extract_info


_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit_document_types.py"
_SPEC = importlib.util.spec_from_file_location("audit_document_types", _SCRIPT)
audit_document_types = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit_document_types)


class OfflineDocumentTypeAuditTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()
        self.storage = Path(tempfile.mkdtemp())

        db.insert_development(
            {"slug": "audit-dev", "name": "Audit Dev", "location": "Tulum"},
            lifecycle_state="active", canonical_source="test",
        )

    def _insert_legacy_extraction(self, drive_file_id, data):
        self.conn.execute(
            """INSERT INTO extracted
               (dev_slug, drive_file_id, doc_type, data, model, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("audit-dev", drive_file_id, "price_list", json.dumps(data),
             "test", "2026-01-01T00:00:00+00:00"),
        )
        self.conn.commit()

    def tearDown(self):
        self.patcher.stop()
        self.conn.close()
        self.db_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)
        for path in self.storage.iterdir():
            path.unlink(missing_ok=True)
        self.storage.rmdir()

    def test_dry_run_reports_then_apply_updates_only_metadata(self):
        text_path = self.storage / "payment.txt"
        text_path.write_text(
            "ESQUEMA DE PAGOS\n30% enganche\n70% contra entrega",
            encoding="utf-8",
        )
        db.upsert_document({
            "dev_slug": "audit-dev", "drive_file_id": "payment",
            "drive_name": "Payment Plan.pdf", "drive_path": "Lista de precios",
            "doc_type": "price_list", "mime_type": "application/pdf",
            "text_path": str(text_path), "local_path": str(self.storage / "payment.pdf"),
        })
        self._insert_legacy_extraction(
            "payment", {"price_range": None, "financing_plan": "30/70"}
        )

        report = audit_document_types.audit()
        self.assertEqual(len(report["corrections"]), 1)
        self.assertEqual(report["applied"], 0)
        self.assertEqual(
            db.get_document_by_drive_id("audit-dev", "payment")["doc_type"],
            "price_list",
        )

        applied = audit_document_types.audit(apply=True)
        self.assertEqual(applied["applied"], 1)
        self.assertEqual(
            db.get_document_by_drive_id("audit-dev", "payment")["doc_type"],
            "financing_plan",
        )
        self.assertEqual(
            extract_info.get_extraction("audit-dev", "payment")["doc_type"],
            "price_list",
        )
        self.assertEqual(len(audit_document_types.audit()["review"]), 1)

    def test_explicit_price_list_with_missing_range_is_review_only(self):
        text_path = self.storage / "uncertain.txt"
        text_path.write_text("Payment plan: 30% now, 70% on delivery", encoding="utf-8")
        db.upsert_document({
            "dev_slug": "audit-dev", "drive_file_id": "uncertain",
            "drive_name": "Lista de precios.png", "doc_type": "price_list",
            "mime_type": "image/png", "text_path": str(text_path),
            "local_path": str(self.storage / "uncertain.png"),
        })
        self._insert_legacy_extraction(
            "uncertain", {"price_range": None, "financing_plan": "30/70"}
        )

        report = audit_document_types.audit()
        self.assertEqual(report["corrections"], [])
        self.assertEqual(len(report["review"]), 1)


if __name__ == "__main__":
    unittest.main()
