"""Analytics contract tests using isolated SQLite files (no config/.env)."""
import csv
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from mcp_server.pulse import build_pulse, to_csv, write_json


class PulseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "catalog.db"
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
          CREATE TABLE developments(slug TEXT PRIMARY KEY, location TEXT, zone TEXT, lifecycle_state TEXT);
          CREATE TABLE price_sqm_history(id INTEGER PRIMARY KEY, dev_slug TEXT, drive_file_id TEXT,
            currency TEXT, price_1_bed REAL, studio REAL, captured_at TEXT, notes TEXT);
          INSERT INTO developments VALUES ('a','Cancún','Centro','active'), ('b','Cancun','Centro','active'),
            ('c','Tulum','Centro','active'), ('hidden','Tulum','Centro','quarantined'),
            ('no-price','Tulum',NULL,'active');
        """)

    def row(self, slug="a", value=100, at="2026-09-01T00:00:00Z", currency="USD", source="file-a", studio=None):
        self.conn.execute("INSERT INTO price_sqm_history(dev_slug,drive_file_id,currency,price_1_bed,studio,captured_at,notes) VALUES (?,?,?,?,?,?,?)",
                          (slug, source, currency, value, studio, at, "PRIVATE source path /secrets/private"))
        self.conn.commit()

    def report(self, **kwargs):
        return build_pulse(self.path, as_of="2026-09-15T00:00:00Z", min_observations=kwargs.pop("min_observations", 1), **kwargs)

    def global_metric(self, report, currency="USD"):
        return next(m for m in report["metrics"] if m["scope"] == "global" and m["currency"] == currency and m["unit_type"] == "1_bed")

    def test_equal_development_weight_and_matched_percentages(self):
        self.row()
        self.row(value=110, at="2026-09-09T00:00:00Z")
        self.row(value=120, at="2026-09-10T00:00:00Z")
        self.row("b", 200, source="file-b")
        self.row("b", 180, "2026-09-10T00:00:00Z", source="file-b")
        result = self.report()
        row = self.global_metric(result)
        self.assertEqual(row["development_count"], 2)
        self.assertEqual(row["median_price_sqm"], 150)
        self.assertEqual(row["change_percent"], 5)  # median(+20%, -10%), not raw-row mean
        self.assertEqual(row["matched_developments"], 2)
        city_rows = [m for m in result["metrics"] if m["scope"] == "city"]
        self.assertEqual(len(city_rows), 1)  # Cancún / Cancun merged
        weekly = [w for w in result["weekly_observations"] if w["scope"] == "global" and w["week_start"] == "2026-09-07"]
        self.assertEqual(weekly[0]["development_count"], 2)
        self.assertEqual(weekly[0]["median_price_sqm"], 150)

    def test_currencies_units_lifecycle_and_public_projection(self):
        self.row(studio=50)
        self.row("b", 10000, currency="MXN")
        self.row("c", 999999, currency="UNKNOWN")
        self.row("hidden", 999999)
        result = self.report()
        self.assertEqual(self.global_metric(result)["median_price_sqm"], 100)
        self.assertEqual(self.global_metric(result, "MXN")["median_price_sqm"], 10000)
        self.assertEqual(result["coverage"]["active_developments"], 4)
        self.assertEqual(result["coverage"]["priced_developments"], 2)
        text = json.dumps(result)
        for forbidden in ("PRIVATE", "/secrets", "file-a", "hidden", "drive_file_id", "dev_slug"):
            self.assertNotIn(forbidden, text)

    def test_source_change_is_not_a_price_change(self):
        self.row()
        self.row(value=130, at="2026-09-10T00:00:00Z", source="replacement")
        metric = self.global_metric(self.report())
        self.assertEqual(metric["median_price_sqm"], 130)
        self.assertIsNone(metric["change_percent"])
        self.assertEqual(metric["matched_developments"], 0)

    def test_currency_switch_and_removed_values_do_not_resurrect(self):
        self.row(studio=50)
        self.row(value=2000, at="2026-09-10T00:00:00Z", currency="MXN")
        result = self.report()
        self.assertFalse(any(m["currency"] == "USD" or m["unit_type"] == "studio" for m in result["metrics"]))
        self.assertIsNone(self.global_metric(result, "MXN")["change_percent"])

    def test_future_bad_dates_invalid_prices_and_staleness(self):
        self.row(value=100, at="2025-01-01")
        self.row("b", 200, "2027-01-01")
        self.row("c", float("inf"))
        self.row("c", 300, "bad date")
        result = self.report()
        row = self.global_metric(result)
        self.assertEqual(row["development_count"], 1)
        self.assertEqual(row["median_price_sqm"], 100)
        self.assertEqual(row["fresh_development_count"], 0)
        self.assertEqual(row["carried_forward_development_count"], 1)
        self.assertEqual(row["freshness_state"], "carried_forward")
        self.assertEqual(result["coverage"]["priced_developments"], 1)
        self.assertEqual(result["coverage"]["fresh_priced_developments"], 0)
        self.assertEqual(result["coverage"]["carried_forward_priced_developments"], 1)
        self.assertEqual(result["coverage"]["stale_only_developments"], 1)
        self.assertEqual(result["coverage"]["excluded"]["invalid_or_future_timestamp_rows"], 2)
        json.dumps(result, allow_nan=False)

    def test_stale_latest_price_is_carried_forward_with_mixed_freshness(self):
        self.row(value=100, at="2025-01-01")
        self.row("b", value=200, at="2026-09-10", source="file-b")
        result = self.report()
        row = self.global_metric(result)
        self.assertEqual(row["development_count"], 2)
        self.assertEqual(row["median_price_sqm"], 150)
        self.assertEqual(row["fresh_development_count"], 1)
        self.assertEqual(row["carried_forward_development_count"], 1)
        self.assertEqual(row["freshness_state"], "mixed")

    def test_boundary_and_sparse_history(self):
        self.row(at="2026-09-08T00:00:00Z")  # exact boundary is baseline
        self.row(value=110, at="2026-09-09T00:00:00Z")
        row = self.global_metric(self.report(min_observations=3))
        self.assertIsNone(row["change_percent"])
        self.assertIsNone(row["median_price_sqm"])
        self.assertEqual(row["matched_developments"], 1)
        self.assertEqual(self.global_metric(self.report())["change_percent"], 10)

    def test_old_baseline_is_not_comparable_and_zones_keep_city_identity(self):
        self.row(at="2025-01-01")
        self.row(value=110, at="2026-09-09T00:00:00Z")
        self.row("c", 300)
        result = self.report()
        self.assertEqual(self.global_metric(result)["matched_developments"], 0)
        zones = [m for m in result["metrics"] if m["scope"] == "zone"]
        self.assertEqual(len(zones), 2)  # Centro in two different cities
        self.assertEqual({m["city"] for m in zones}, {"Cancún", "Tulum"})

    def test_read_only_deterministic_and_missing_database_not_created(self):
        self.row()
        before = self.path.read_bytes()
        self.assertEqual(self.report(), self.report())
        self.assertEqual(before, self.path.read_bytes())
        missing = self.path.parent / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            build_pulse(missing)
        self.assertFalse(missing.exists())

    def test_empty_csv_formula_safety_and_failed_export_preserves_previous(self):
        empty = self.report()
        self.assertEqual(empty["metrics"], [])
        self.row()
        report = self.report()
        report["metrics"][0]["city"] = '=HYPERLINK("evil")'
        records = list(csv.DictReader(io.StringIO(to_csv(report))))
        self.assertTrue(records[0]["city"].startswith("'="))
        self.assertEqual(records[0]["window_days"], "7")
        out = self.path.parent / "pulse.json"
        write_json(report, out)
        self.assertEqual(out.stat().st_mode & 0o444, 0o444)
        before = out.read_bytes()
        with self.assertRaises(ValueError):
            write_json({"invalid": float("nan")}, out)
        self.assertEqual(before, out.read_bytes())

    def test_validation(self):
        for kwargs in ({"days": 0}, {"days": True}, {"weeks": 53}, {"freshness_days": -1}, {"min_observations": 0}):
            with self.assertRaises(ValueError):
                self.report(**kwargs)
        with self.assertRaises(ValueError):
            build_pulse(self.path, as_of="not a timestamp")


if __name__ == "__main__":
    unittest.main()
