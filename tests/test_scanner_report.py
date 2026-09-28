# -*- coding: utf-8 -*-
"""Tests for the read-only daily scanner/action projection."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from mcp_server import db, scanner_report


class ScannerReportTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()
        db.insert_development({"slug": "alpha", "name": "Alpha"}, lifecycle_state="active")

    def tearDown(self):
        self.patcher.stop()
        self.conn.close()
        self.db_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)

    def test_daily_summary_surfaces_listing_changes_and_actions(self):
        run = db.create_scanner_run("manual", requested_by="test")
        self.assertTrue(db.claim_scanner_run(run["id"], "test-worker"))
        db.upsert_scanner_target(
            run["id"], "folder", dev_slug="alpha", status="succeeded",
            files_observed=4, files_added=2, files_changed=1,
            images_added=1, price_lists_added=1,
        )
        db.update_scanner_run(
            run["id"], status="succeeded", roots_total=1, roots_completed=1,
            files_observed=4, files_added=2, files_changed=1,
        )
        db.record_change_event(
            "images_added", "info", "scanner", "Construction image added",
            dev_slug="alpha", run_id=run["id"],
            details={"fresh_tag": "construction"}, dedupe_key="event:image",
        )
        db.record_change_event(
            "price_list_changed", "warning", "scanner", "Price list changed",
            dev_slug="alpha", run_id=run["id"], dedupe_key="event:price",
        )
        job = db.enqueue_job("extract", "alpha", requested_by="test")
        db.update_job(job["id"], status="failed", error="test failure")

        report = scanner_report.daily_summary(
            report_date=datetime.now(timezone.utc).date().isoformat(),
        )

        self.assertEqual(report["schema_version"], "scanner.daily.v1")
        self.assertEqual(report["scanner"]["successful"], 1)
        self.assertEqual(report["scanner"]["targets"]["price_lists_added"], 1)
        self.assertEqual(report["listing_updates"]["price_list_updates"], 1)
        self.assertEqual(report["listing_updates"]["construction_updates"], 1)
        self.assertEqual(report["jobs"]["failed_or_review"], 1)
        self.assertEqual(report["status"], "blocked")
        self.assertTrue(any(item["category"] == "job" for item in report["actions"]))

    def test_text_renderer_is_operator_readable(self):
        report = scanner_report.daily_summary(
            report_date=datetime.now(timezone.utc).date().isoformat(),
        )
        text = scanner_report.render_text(report)
        self.assertIn("MCP scanner summary", text)
        self.assertIn("Actions:", text)


if __name__ == "__main__":
    unittest.main()
