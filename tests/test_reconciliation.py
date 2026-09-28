# -*- coding: utf-8 -*-
"""Tests for conservative legacy catalog reconciliation."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, mapping_service


class ReconciliationDbTest(unittest.TestCase):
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
        values = {"slug": slug, "name": fields.pop("name", slug.title()), **fields}
        self.assertTrue(db.insert_development(values, lifecycle_state="active", seed_policy="protected"))

    def test_legacy_crawl_mapping_promotes_without_drive_write(self):
        self.add_dev("alpha", drive_folder_id="folder")
        mapping = db.add_drive_mapping(
            "alpha", "folder", "https://drive.google.com/drive/folders/folder",
            mapping_state="proposed", folder_kind="unknown", is_current=True,
        )
        promoted = mapping_service.reconcile_legacy_crawl_mapping(
            mapping["id"], evidence={"reason": "unique_completed_crawl"}, actor="test",
        )
        self.assertEqual(promoted["mapping_state"], "verified")
        self.assertEqual(promoted["folder_kind"], "development_root")
        self.assertEqual(db.get_development("alpha")["drive_folder_id"], "folder")

    def test_legacy_scan_backfill_is_idempotent_and_keeps_crawl_time(self):
        self.add_dev("alpha")
        first = db.backfill_drive_scan_success(
            "alpha", mapping_revision=1, file_count=4,
            observed_at="2026-08-01T00:00:00Z",
        )
        second = db.backfill_drive_scan_success(
            "alpha", mapping_revision=2, file_count=8,
            observed_at="2026-08-02T00:00:00Z",
        )
        self.assertEqual(first["source_health"], "healthy")
        self.assertEqual(second["mapping_revision"], 1)
        self.assertEqual(second["last_success_at"], "2026-08-01T00:00:00Z")
        self.assertEqual(len(db.get_drive_scan_attempts("alpha")), 1)


if __name__ == "__main__":
    unittest.main()
