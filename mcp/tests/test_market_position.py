import json
import sqlite3
import unittest
from unittest import mock
from datetime import date

from mcp_server import db, market_position, price_sqm
from mcp_server.market_position import price_position, sales_progress


def make_conn(slug="dev", name="Casa Test", location="Tulum", status="Presale"):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with mock.patch.object(db, "get_conn", return_value=conn):
        db.init_db()
        db.insert_development(
            {"slug": slug, "name": name, "location": location, "status": status},
            lifecycle_state="active", canonical_source="test")
        db.upsert_document({
            "dev_slug": slug, "drive_file_id": "current", "drive_name": "Current.pdf",
            "doc_type": "price_list", "modified_time": "2025-01-01T00:00:00Z",
            "md5": "current", "local_path": "",
        })
    return conn


def add_point(conn, md5, detected, *, slug="dev", sold=10, units=100,
              scope="whole project", status_basis="stated", **kw):
    with mock.patch.object(db, "get_conn", return_value=conn):
        db.upsert_document({
            "dev_slug": slug, "drive_file_id": md5, "drive_name": f"{md5}.pdf",
            "doc_type": "price_list", "modified_time": detected, "md5": md5,
            "local_path": "",
        })
    reading = {
        "scope": scope,
        "currency": kw.get("currency", "USD"),
        "types": kw.get("types", []),
        "units_printed": units,
        "sold": sold,
        "reserved": kw.get("reserved"),
        "available": kw.get("available"),
        "status_basis": status_basis,
        "unverified_image": kw.get("unverified_image", False),
    }
    conn.execute(
        """INSERT INTO history_readings
           (md5, dev_slug, detected, is_current, reading_json, reader, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (md5, slug, detected, 0, json.dumps(reading), "test", "2026-01-01"),
    )
    conn.commit()


class SalesProgressTests(unittest.TestCase):
    def test_only_verified_readings_matching_eligible_current_documents_count(self):
        conn = make_conn()
        add_point(conn, "valid", "2025-12-01", sold=3)
        for key in ("removed", "replaced", "reclassified", "mismatch", "image"):
            add_point(conn, key, "2026-01-01", sold=99, unverified_image=key == "image")
        conn.execute("DELETE FROM documents WHERE md5='removed'")
        conn.execute("UPDATE documents SET md5='new' WHERE md5='replaced'")
        conn.execute("UPDATE documents SET doc_type_override='brochure' WHERE md5='reclassified'")
        conn.execute("UPDATE documents SET relevance='mismatch' WHERE md5='mismatch'")
        self.assertEqual(sales_progress(conn, "dev", today=date(2026, 1, 2))["sold"], 3)
        conn.execute("DELETE FROM documents WHERE md5='valid'")
        self.assertIsNone(sales_progress(conn, "dev", today=date(2026, 1, 2)))

    def test_withdrawal_invalidates_the_cohort_and_sold_share(self):
        conn = make_conn()
        today = date(2026, 1, 2)
        add_point(conn, "a", "2026-01-01")
        self.assertIsNotNone(sales_progress(conn, "dev", today=today))
        self.assertIn("dev", market_position.cohort_for(conn, today=today))
        conn.execute("DELETE FROM documents WHERE dev_slug='dev'")
        self.assertIsNone(sales_progress(conn, "dev", today=today))
        self.assertNotIn("dev", market_position.cohort_for(conn, today=today))

    def test_other_connection_commit_invalidates_the_cohort(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as directory:
            path = Path(directory) / "isolated.db"
            conn, writer = sqlite3.connect(path), sqlite3.connect(path)
            try:
                make_conn().backup(conn)
                today = date(2026, 1, 2)
                self.assertIn("dev", market_position.cohort_for(conn, today=today))
                with writer:
                    writer.execute("DELETE FROM documents")
                self.assertNotIn("dev", market_position.cohort_for(conn, today=today))
            finally:
                conn.close()
                writer.close()

    def test_suppression_with_a_different_trend_hash_blocks_sales(self):
        conn = make_conn()
        add_point(conn, "different-trend-hash", "2026-01-01")
        with mock.patch.object(db, "get_conn", return_value=conn):
            db.upsert_price_sqm("dev", "current", "USD", {}, source_md5="current")
            price_sqm.suppress_price_reading("dev", "current", "current", reason="bad")
        self.assertIsNone(sales_progress(conn, "dev", today=date(2026, 1, 2)))

    def test_change_published_above_both_thresholds(self):
        conn = make_conn()
        add_point(conn, "a", "2025-01-01", sold=10, units=100)
        add_point(conn, "b", "2026-01-01", sold=30, units=100)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertEqual(result["soldShare"], 0.3)
        self.assertEqual(result["unitsPrinted"], 100)
        self.assertEqual(result["sold"], 30)
        self.assertEqual(result["asOf"], "2026-01-01")
        self.assertIsNone(result["changeNullReason"])
        change = result["change"]
        self.assertEqual(change["fromDate"], "2025-01-01")
        self.assertEqual(change["fromSoldShare"], 0.1)
        self.assertEqual(change["soldDelta"], 20)
        self.assertEqual(change["shareDeltaPts"], 20.0)
        self.assertEqual(change["months"], 12.0)

    def test_change_null_below_read_noise_two_units(self):
        conn = make_conn()
        add_point(conn, "a", "2025-01-01", sold=10, units=100)
        add_point(conn, "b", "2026-01-01", sold=12, units=100)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertIsNone(result["change"])
        self.assertEqual(result["changeNullReason"], "below_read_noise")

    def test_change_null_different_inventory_ten_percent(self):
        conn = make_conn()
        add_point(conn, "a", "2025-01-01", sold=10, units=100)
        add_point(conn, "b", "2026-01-01", sold=30, units=110)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertIsNone(result["change"])
        self.assertEqual(result["changeNullReason"], "different_inventory")

    def test_change_null_no_point_six_months_earlier(self):
        conn = make_conn()
        add_point(conn, "a", "2025-12-15", sold=10, units=100)
        add_point(conn, "b", "2026-01-01", sold=30, units=100)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertIsNone(result["change"])
        self.assertEqual(result["changeNullReason"], "no_point_6_months_earlier")

    def test_change_null_sold_decreased(self):
        conn = make_conn()
        add_point(conn, "a", "2025-01-01", sold=30, units=100)
        add_point(conn, "b", "2026-01-01", sold=20, units=100)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertIsNone(result["change"])
        self.assertEqual(result["changeNullReason"], "sold_decreased")

    def test_point_selling_more_than_it_prints_is_not_used(self):
        conn = make_conn()
        add_point(conn, "a", "2025-06-01", sold=20, units=100)
        add_point(conn, "b", "2026-01-01", sold=49, units=26)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertEqual(result["asOf"], "2025-06-01")
        self.assertEqual(result["sold"], 20)

    def test_stale_after_180_days(self):
        conn = make_conn()
        add_point(conn, "a", "2025-01-01", sold=20, units=100)
        self.assertFalse(sales_progress(conn, "dev", today=date(2025, 6, 30))["stale"])
        self.assertTrue(sales_progress(conn, "dev", today=date(2025, 7, 1))["stale"])

    def test_non_whole_scope_points_are_ignored(self):
        conn = make_conn()
        add_point(conn, "a", "2025-01-01", sold=10, units=100)
        add_point(conn, "t", "2025-12-01", sold=90, units=100,
                  scope="Torre A")
        add_point(conn, "b", "2026-01-01", sold=30, units=100)
        result = sales_progress(conn, "dev", today=date(2026, 1, 2))
        self.assertEqual(result["sold"], 30)
        self.assertEqual(result["change"]["soldDelta"], 20)

    def test_only_non_whole_points_returns_none(self):
        conn = make_conn()
        add_point(conn, "t", "2025-12-01", sold=90, units=100,
                  scope="Torre A")
        self.assertIsNone(sales_progress(conn, "dev", today=date(2026, 1, 2)))


def entry(slug, town, value, *, currency="USD", indicative=False, unit_type="1_bed"):
    return {
        "slug": slug,
        "townSlug": town,
        "pricePerSqm": {
            "currency": currency,
            "indicative": indicative,
            "values": {unit_type: value},
        },
    }


def cohort(*entries):
    return {item["slug"]: item for item in entries}


class PricePositionTests(unittest.TestCase):
    def test_cohort_of_four_is_skipped(self):
        own = entry("me", "tulum", 9999)
        peers = [entry(f"p{i}", "tulum", v)
                 for i, v in enumerate((2000, 3000, 4000, 5000), 1)]
        result = price_position("me", cohort(own, *peers))
        self.assertEqual(result["types"], {})
        self.assertEqual(result["skipped"],
                         [{"unitType": "1_bed", "reason": "cohort_below_5"}])

    def test_cohort_of_five_median_excludes_self(self):
        own = entry("me", "tulum", 9999)
        peers = [entry(f"p{i}", "tulum", v)
                 for i, v in enumerate((2000, 3000, 4000, 5000, 6000), 1)]
        result = price_position("me", cohort(own, *peers))
        self.assertEqual(result["skipped"], [])
        position = result["types"]["1_bed"]
        self.assertEqual(position["value"], 9999)
        self.assertEqual(position["townMedian"], 4000)
        self.assertEqual(position["ratio"], 2.5)
        self.assertEqual(position["cohortSize"], 5)
        self.assertEqual(position["currency"], "USD")

    def test_other_currencies_join_the_cohort_in_usd(self):
        # Owner D1 (2026-12-22): MXN peers are converted, not excluded.
        own = entry("me", "tulum", 6000, currency="USD")
        peers = [entry(f"p{i}", "tulum", v, currency="USD")
                 for i, v in enumerate((2000, 3000, 4000), 1)]
        mxn = [entry("mx1", "tulum", 100000, currency="MXN"),
               entry("mx2", "tulum", 120000, currency="MXN")]
        with mock.patch("mcp_server.currency.convert",
                        side_effect=lambda a, src, dst: a / 20.0), \
             mock.patch("mcp_server.currency.rate_as_of", return_value="2026-12-22"):
            result = price_position("me", cohort(own, *peers, *mxn))
        position = result["types"]["1_bed"]
        self.assertEqual(position["cohortSize"], 5)
        self.assertEqual(position["townMedian"], 4000)
        self.assertEqual(position["currency"], "USD")
        self.assertEqual(position["rateAsOf"], "2026-12-22")

    def test_no_rate_skips_the_type(self):
        own = entry("me", "tulum", 120000, currency="MXN")
        with mock.patch("mcp_server.currency.convert", return_value=None):
            result = price_position("me", cohort(own))
        self.assertEqual(result["types"], {})
        self.assertEqual(result["skipped"][0]["reason"], "no_exchange_rate")

    def test_indicative_when_more_than_half_of_cohort_is_indicative(self):
        own = entry("me", "tulum", 6000, indicative=False)
        peers = [
            entry("p1", "tulum", 2000, indicative=True),
            entry("p2", "tulum", 3000, indicative=True),
            entry("p3", "tulum", 4000, indicative=True),
            entry("p4", "tulum", 5000, indicative=False),
            entry("p5", "tulum", 6000, indicative=False),
        ]
        result = price_position("me", cohort(own, *peers))
        self.assertTrue(result["types"]["1_bed"]["indicative"])

        peers[2] = entry("p3", "tulum", 4000, indicative=False)
        result = price_position("me", cohort(own, *peers))
        self.assertFalse(result["types"]["1_bed"]["indicative"])


if __name__ == "__main__":
    unittest.main()
