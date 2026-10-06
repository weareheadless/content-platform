# -*- coding: utf-8 -*-
"""Tests for the long-format market data model and the price backfill."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, market_data


class _MarketDbTest(unittest.TestCase):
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
        self.assertTrue(db.insert_development(
            {"slug": "alpha", "name": "Alpha", "location": "Tulum"},
            lifecycle_state="active", seed_policy="protected",
            canonical_source="test",
        ))

    def tearDown(self):
        self.patcher.stop()
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)

    def add_document(self, file_id="f1", modified_time="2026-09-01T00:00:00Z"):
        self.conn.execute(
            """INSERT INTO documents
               (dev_slug, drive_file_id, drive_name, doc_type, modified_time, created_at)
               VALUES ('alpha', ?, 'price list.pdf', 'price_list', ?, '2026-09-01T00:00:00Z')""",
            (file_id, modified_time),
        )

    def add_history(self, file_id="f1", captured_at="2026-09-02T00:00:00Z",
                    currency="MXN", **values):
        values.setdefault("studio", 1000)
        self.conn.execute(
            """INSERT INTO price_sqm_history
               (dev_slug, drive_file_id, currency, captured_at,
                studio, price_1_bed, price_2_bed, price_3_bed, price_4_bed,
                penthouse, villa, size_m2_min, size_m2_max)
               VALUES ('alpha', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_id, currency, captured_at,
             values.get("studio"), values.get("price_1_bed"),
             values.get("price_2_bed"), values.get("price_3_bed"),
             values.get("price_4_bed"), values.get("penthouse"),
             values.get("villa"), values.get("size_m2_min"),
             values.get("size_m2_max")),
        )

    def add_current(self, file_id="f2", updated_at="2026-09-03T00:00:00Z",
                    currency="USD", **values):
        values.setdefault("studio", 1500)
        self.conn.execute(
            """INSERT INTO price_sqm
               (dev_slug, drive_file_id, currency, studio, price_1_bed,
                price_2_bed, price_3_bed, price_4_bed, penthouse, villa,
                size_m2_min, size_m2_max, created_at, updated_at)
               VALUES ('alpha', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_id, currency, values.get("studio"), values.get("price_1_bed"),
             values.get("price_2_bed"), values.get("price_3_bed"),
             values.get("price_4_bed"), values.get("penthouse"),
             values.get("villa"), values.get("size_m2_min"),
             values.get("size_m2_max"), updated_at, updated_at),
        )


class BackfillTest(_MarketDbTest):
    def test_unpivots_history_and_current_only_rows(self):
        self.add_document("f1")
        self.add_history("f1", studio=1000, price_1_bed=2000)
        # Current row for f1 is already represented by its history baseline.
        self.add_current("f1", studio=1000)
        # Current-only row (no history baseline) must still be captured.
        self.add_current("f2", studio=1500)
        result = market_data.backfill_price_observations()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["by_source"]["price_sqm_history"], 2)
        self.assertEqual(result["by_source"]["price_sqm"], 1)
        rows = db.price_observations_for("alpha")
        self.assertEqual(len(rows), 3)
        history_row = next(r for r in rows if r["source_drive_file_id"] == "f1"
                           and r["unit_type"] == "studio")
        self.assertEqual(history_row["observed_at"], "2026-09-01T00:00:00Z")
        self.assertEqual(history_row["currency"], "MXN")
        current_row = next(r for r in rows if r["source_drive_file_id"] == "f2")
        self.assertEqual(current_row["currency"], "USD")

    def test_backfill_is_idempotent(self):
        self.add_document("f1")
        self.add_history("f1")
        market_data.backfill_price_observations()
        again = market_data.backfill_price_observations()
        self.assertEqual(again["inserted"], 0)
        self.assertEqual(again["skipped_duplicate"], 1)
        self.assertEqual(len(db.price_observations_for("alpha")), 1)

    def test_dry_run_writes_nothing(self):
        self.add_document("f1")
        self.add_history("f1")
        result = market_data.backfill_price_observations(dry_run=True)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["created"], 1)
        self.assertEqual(len(db.price_observations_for("alpha")), 0)

    def test_invalid_rows_and_values_skipped(self):
        self.conn.execute(
            """INSERT INTO price_sqm_history
               (dev_slug, drive_file_id, currency, captured_at, studio)
               VALUES ('ghost', 'g1', 'USD', '2026-09-02T00:00:00Z', 500)""")
        self.add_document("f1")
        self.add_history("f1", studio=-5, price_1_bed=0)
        result = market_data.backfill_price_observations()
        self.assertEqual(result["inserted"], 0)
        self.assertEqual(result["skipped_invalid"], 1)

    def test_current_prices_view_returns_latest(self):
        db.insert_price_observation({
            "dev_slug": "alpha", "unit_type": "studio", "currency": "USD",
            "price_per_m2": 1000, "captured_at": "2026-08-01T00:00:00Z"})
        db.insert_price_observation({
            "dev_slug": "alpha", "unit_type": "studio", "currency": "USD",
            "price_per_m2": 1200, "captured_at": "2026-09-01T00:00:00Z"})
        row = self.conn.execute(
            "SELECT price_per_m2 FROM current_prices WHERE dev_slug='alpha'"
        ).fetchone()
        self.assertEqual(row["price_per_m2"], 1200)


class MarketHelpersTest(_MarketDbTest):
    def test_snapshot_dedupe_and_stats_upsert(self):
        snapshot = {
            "scope": "city", "scope_key": "tulum", "unit_type": "1_bed",
            "currency": "USD", "captured_at": "2026-10-06T00:00:00Z",
            "median_pps": 3000, "observations": 12,
        }
        self.assertTrue(db.insert_market_snapshot(snapshot))
        self.assertFalse(db.insert_market_snapshot(snapshot))
        db.record_development_market_stats(
            "alpha", "2026-10-06T00:00:00Z", price_pps=2500,
            benchmark_pps=3000, benchmark_scope="city", delta_pct=-16.7,
            category="Value Opportunity")
        db.record_development_market_stats(
            "alpha", "2026-10-06T00:00:00Z", delta_pct=-17.0)
        latest = db.latest_development_market_stats("alpha")
        self.assertEqual(latest["delta_pct"], -17.0)
        self.assertEqual(latest["benchmark_pps"], 3000)
        current = self.conn.execute(
            "SELECT delta_pct FROM current_market_stats WHERE dev_slug='alpha'"
        ).fetchone()
        self.assertEqual(current["delta_pct"], -17.0)

    def test_market_signal_dedupe(self):
        signal = {
            "entity_type": "development", "entity_key": "alpha",
            "metric_key": "units_available", "value_num": 32,
            "captured_at": "2026-10-06T00:00:00Z",
        }
        self.assertTrue(db.record_market_signal(signal))
        self.assertFalse(db.record_market_signal(signal))


if __name__ == "__main__":
    unittest.main()
