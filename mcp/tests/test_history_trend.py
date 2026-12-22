import unittest

from mcp_server.history_trend import check_numbers, metrics, series_key


def pt(md5, day, sold, printed=None, scope=None, price=None, **kw):
    p = {"md5": md5, "date": day, "currency": "USD", "scope": scope, "sold": sold,
         "units_printed": printed, "reserved": kw.get("reserved"),
         "available": kw.get("available"), "status_basis": kw.get("basis", "stated"),
         "types": [{"unit_type": "1_bed", "price_min": price}] if price else []}
    return p


class HistoryTrendTests(unittest.TestCase):
    def test_number_check_normalizes_separators_and_drops_missing(self):
        value = {"types": [{"unit_type": "1_bed", "price_min": 1250000,
                            "price_max": 1400000, "area_min_m2": 50,
                            "area_max_m2": None}], "sold": 12, "reserved": 2,
                 "available": None}
        checked = check_numbers(value, "Price $1,250,000; 12 sold; 2 reserved; area 50 m2")
        self.assertEqual(checked["types"][0]["price_min"], 1250000)
        self.assertIsNone(checked["types"][0]["price_max"])
        self.assertEqual(checked["dropped"], [1400000])

    def test_series_are_kept_apart_by_scope(self):
        result = metrics([pt("a", "2026-01-01", 10, 40, "Torre A", 100),
                          pt("b", "2026-03-01", 30, 40, "Torre B", 200),
                          pt("c", "2026-04-01", 16, 40, "TORRE A", 110)])
        a = result["series"]["torre a"]
        self.assertEqual(len(a["points"]), 2)
        self.assertAlmostEqual(a["velocity"][0]["velocity"], 6 / (90 / 30.44))
        self.assertAlmostEqual(a["price_change_by_type"]["1_bed"]["change_pct"], 10)
        self.assertEqual(result["series"]["torre b"]["velocity"], [])

    def test_share_uses_units_printed_then_counts(self):
        r = metrics([pt("a", "2026-01-01", 30, 40),
                     pt("b", "2026-02-01", 5, None, reserved=1, available=4)])
        shares = [p["sold_share"] for p in r["points"]]
        self.assertAlmostEqual(shares[0], .75)
        self.assertAlmostEqual(shares[1], .5)

    def test_drop_or_changed_total_is_inconsistent(self):
        r = metrics([pt("a", "2026-01-01", 10, 40), pt("b", "2026-02-01", 9, 40),
                     pt("c", "2026-03-01", 20, 80)])
        self.assertTrue(all(v["inconsistent"] for v in r["series"]["whole"]["velocity"]))

    def test_unstated_status_and_other_inventory_do_not_count(self):
        r = metrics([pt("a", "2026-01-01", 10, 40), pt("b", "2026-02-01", 1, 40, basis="colour_only"),
                     pt("c", "2026-03-01", 30, 43)])
        whole = r["series"]["whole"]
        self.assertIsNone(whole["points"][1]["sold_share"])
        self.assertTrue(whole["velocity"][0]["inconsistent"])

    def test_scope_key(self):
        self.assertEqual(series_key("Whole project"), "whole")
        self.assertEqual(series_key("Fase 2 — Sótano"), "fase 2 sotano")


if __name__ == "__main__":
    unittest.main()


class HistoryPricePointsTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("""CREATE TABLE history_readings (md5 TEXT, dev_slug TEXT, detected TEXT,
            is_current INTEGER, reading_json TEXT, reader TEXT, created_at TEXT, PRIMARY KEY(dev_slug, md5))""")
        from mcp_server import history_trend
        self.ht = history_trend
        rows = [
            {"slug": "dev", "md5": "a", "detected": "2025-03-01", "current": "False"},
            {"slug": "dev", "md5": "b", "detected": "2025-06-01", "current": "False"},
            {"slug": "dev", "md5": "c", "detected": "2025-07-01", "current": "False"},
            {"slug": "dev", "md5": "d", "detected": "2025-08-01", "current": "False"},
            {"slug": "dev", "md5": "e", "detected": "2025-09-01", "current": "True"},
        ]
        t = lambda lo, hi: [{"unit_type": "1_bed", "price_min": lo, "price_max": hi}]
        cache = {
            "a": {"scope": "whole project", "currency": "USD", "types": t(200000, 300000)},
            "b": {"scope": "Torre B", "currency": "USD", "types": t(150000, 160000)},
            "c": {"scope": None, "currency": "USD", "types": t(210000, None), "unverified_image": True},
            "d": {"scope": "whole project", "currency": None, "types": t(220000, None)},
            "e": {"scope": "whole project", "currency": "USD", "types": t(230000, None)},
        }
        self.assertEqual(self.ht.store_readings(self.conn, rows, cache), 5)

    def test_only_checked_whole_project_priced_reads_become_points(self):
        points = self.ht.price_points(self.conn, "dev", exclude_md5={"e"})
        self.assertEqual(points, [{"date": "2025-03-01", "price": 200000,
                                   "priceMax": 300000, "currency": "USD"}])

    def test_scope_naming_the_development_itself_is_whole(self):
        self.assertTrue(self.ht.covers_whole("LIK-XELBA", ("Lik Xelba", "lik-xelba", "tulum")))
        self.assertTrue(self.ht.covers_whole("Casa Makrām Tulum", ("Casa Makram", "tulum")))
        self.assertFalse(self.ht.covers_whole("Villa 1", ("Canopia Villa", "tulum")))
        self.assertFalse(self.ht.covers_whole("Torre B", ("Dev", "tulum")))

    def test_current_lists_are_left_to_the_granular_reading(self):
        dates = [p["date"] for p in self.ht.price_points(self.conn, "dev")]
        self.assertNotIn("2025-09-01", dates)
