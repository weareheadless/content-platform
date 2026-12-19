# -*- coding: utf-8 -*-
"""A removed document's `price_sqm_history` rows are marked, never deleted."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, price_trends


class HistoryExpiryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "catalog.db"
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _history(self, file_id, value=50_000.0):
        db.capture_price_sqm_history(
            "dev", "Dev", file_id, "Zone", "Tulum", "MXN",
            {"1_bed": value}, captured_at="2026-11-01T00:00:00+00:00")

    def _doc(self, file_id):
        db.upsert_document({
            "dev_slug": "dev", "drive_file_id": file_id,
            "drive_name": f"{file_id}.pdf", "doc_type": "price_list",
            "md5": file_id, "modified_time": "2026-11-01T00:00:00Z",
            "local_path": "x", "text_path": "y", "text_chars": 10})

    def test_column_exists_and_removal_marks_only_that_documents_rows(self):
        columns = {r[1] for r in self.conn.execute(
            "PRAGMA table_info(price_sqm_history)")}
        self.assertIn("expired_at", columns)
        self._doc("gone")
        self._doc("kept")
        self._history("gone")
        self._history("kept", 60_000.0)

        db.remove_document("dev", "gone")

        rows = {r["drive_file_id"]: r["expired_at"] for r in self.conn.execute(
            "SELECT drive_file_id, expired_at FROM price_sqm_history")}
        self.assertEqual(set(rows), {"gone", "kept"})  # nothing deleted
        self.assertIsNotNone(rows["gone"])
        self.assertIsNone(rows["kept"])

    def test_history_readers_skip_expired_rows_unless_asked(self):
        self._doc("gone")
        self._history("gone")
        self._doc("kept")
        self._history("kept", 60_000.0)
        db.remove_document("dev", "gone")

        live = db.get_price_sqm_history(dev_slug="dev")
        self.assertEqual([r["drive_file_id"] for r in live], ["kept"])
        everything = db.get_price_sqm_history(dev_slug="dev", include_expired=True)
        self.assertEqual({r["drive_file_id"] for r in everything},
                         {"gone", "kept"})

    def test_a_second_removal_keeps_the_first_expiry_time(self):
        self._doc("gone")
        self._history("gone")
        db.remove_document("dev", "gone")
        first = self.conn.execute(
            "SELECT expired_at FROM price_sqm_history").fetchone()[0]
        db.remove_document("dev", "gone")
        again = self.conn.execute(
            "SELECT expired_at FROM price_sqm_history").fetchone()[0]
        self.assertEqual(first, again)

    def test_an_unmigrated_catalog_has_no_filter_instead_of_an_error(self):
        self.conn.execute("ALTER TABLE price_sqm_history DROP COLUMN expired_at")
        self.assertEqual(db.history_live_clause(self.conn), "1=1")
        self.assertEqual(db.history_live_clause(self.conn, "h"), "1=1")


if __name__ == "__main__":
    unittest.main()
