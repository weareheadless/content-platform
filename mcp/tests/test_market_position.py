import json
import sqlite3
import unittest
from unittest import mock
from datetime import date

from mcp_server.market_position import price_position, sales_progress


def make_conn(slug="dev", name="Casa Test", location="Tulum", status="Presale"):
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE developments (
        slug TEXT PRIMARY KEY, name TEXT, location TEXT, zone TEXT,
        status TEXT, lifecycle_state TEXT)""")
    conn.execute("""CREATE TABLE history_readings (
        md5 TEXT, dev_slug TEXT, detected TEXT, is_current INTEGER,
        reading_json TEXT, reader TEXT, created_at TEXT, PRIMARY KEY(dev_slug, md5))""")
    conn.execute("""CREATE TABLE extracted (
        dev_slug TEXT, doc_type TEXT, data TEXT)""")
    conn.execute(
        "INSERT INTO developments (slug,name,location,zone,status,lifecycle_state)"
        " VALUES (?,?,?,?,?,?)",
        (slug, name, location, "", status, "active"),
    )
    return conn


def add_point(conn, md5, detected, *, slug="dev", sold=10, units=100,
              scope="whole project", status_basis="stated", **kw):
    reading = {
        "scope": scope,
        "currency": kw.get("currency", "USD"),
        "types": kw.get("types", []),
        "units_printed": units,
        "sold": sold,
        "reserved": kw.get("reserved"),
        "available": kw.get("available"),
        "status_basis": status_basis,
    }
    conn.execute(
        """INSERT INTO history_readings
           (md5, dev_slug, detected, is_current, reading_json, reader, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (md5, slug, detected, 0, json.dumps(reading), "test", "2026-01-01"),
    )
    conn.commit()


class SalesProgressTests(unittest.TestCase):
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
