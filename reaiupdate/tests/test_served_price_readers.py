# -*- coding: utf-8 -*-
"""The SQL readers take the served price, not raw `price_sqm` rows (step 4).

Each reader is run on a real catalog schema (built by `db.init_db`) holding:
  * ``dev``    two lists — an older one pricing two types and a newer one
               pricing only the 1-bed: only the newer list's figures stand;
  * ``gone``   a row whose document left the folder: never a price;
  * ``legacy`` a stored row with no repaired-reader envelope: never a price.
"""
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from mcp_server import db

from lib import sql_source
from mcp_city_source import _price_sqm as city_source_price_sqm
from webflow import city_intelligence_mcp

TODAY = date(2026, 12, 18)


def _type(low, high, size_low, size_high):
    return {"min_price": low, "min_price_size_m2": size_low,
            "max_price": high, "max_price_size_m2": size_high,
            "size_min_m2": size_low, "size_max_m2": size_high,
            "units_priced": 2}


class ServedPriceReaderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "catalog.db"
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        with mock.patch.object(db, "get_conn", return_value=conn):
            db.init_db()
        self.conn = conn
        for slug, location in (("dev", "Tulum"), ("gone", "Tulum"),
                               ("legacy", "Cancun")):
            conn.execute(
                "INSERT INTO developments (slug, name, location, created_at, "
                "updated_at, lifecycle_state) VALUES (?,?,?,?,?,?)",
                (slug, slug.title(), location, "2026-01-01", "2026-01-01",
                 "active"))
        self._list("dev", "old", "2026-09-01",
                   {"1_bed": _type(1_000_000, 1_200_000, 50, 60),
                    "2_bed": _type(2_000_000, 2_400_000, 80, 100)})
        self._list("dev", "new", "2026-12-01",
                   {"1_bed": _type(1_500_000, 1_800_000, 50, 60)})
        self._list("gone", "removed", "2026-12-01",
                   {"1_bed": _type(900_000, 1_000_000, 50, 60)},
                   keep_document=False)
        conn.execute(
            "INSERT INTO documents (dev_slug, drive_file_id, drive_name, "
            "doc_type, created_at, modified_time) VALUES "
            "('legacy','l1','l1.pdf','price_list','2026-12-01','2026-12-01')")
        conn.execute(
            "INSERT INTO price_sqm (dev_slug, drive_file_id, currency, "
            "price_1_bed, general, created_at, updated_at) VALUES "
            "('legacy','l1','MXN',99999,99999,'2026-12-01','2026-12-01')")
        conn.commit()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(conn.close)

    def _list(self, slug, file_id, as_of, types, keep_document=True):
        envelope = {"reader": "text@test", "as_of": as_of, "scope": None,
                    "currency": "MXN", "currency_basis": "printed",
                    "input": "text", "discounts": [], "types": types}
        if keep_document:
            self.conn.execute(
                "INSERT INTO documents (dev_slug, drive_file_id, drive_name, "
                "doc_type, created_at, modified_time) VALUES (?,?,?,?,?,?)",
                (slug, file_id, f"{file_id}.pdf", "price_list", as_of, as_of))
        # The legacy flat columns still hold the *old* list's values: a reader
        # that selects them directly would serve these.
        self.conn.execute(
            "INSERT INTO price_sqm (dev_slug, drive_file_id, currency, "
            "price_1_bed, price_2_bed, general, type_ranges_json, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (slug, file_id, "MXN", 11111, 22222, 33333, json.dumps(envelope),
             as_of, as_of))

    def _ro(self):
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def test_sql_source_serves_only_the_newest_list_and_no_removed_or_legacy(self):
        conn = self._ro()
        try:
            rows = sql_source._latest_price_rows(conn)
        finally:
            conn.close()
        self.assertEqual(set(rows), {"dev"})
        dev = rows["dev"]
        self.assertAlmostEqual(dev["price_1_bed"], (1_500_000 / 50 + 1_800_000 / 60) / 2)
        # the old list's 2-bed is not carried over, nor the stored raw columns
        self.assertNotIn("price_2_bed", dev)
        self.assertNotEqual(dev["price_1_bed"], 11111)
        self.assertEqual(dev["currency"], "MXN")
        self.assertEqual((dev["size_m2_min"], dev["size_m2_max"]), (50, 60))

    def test_city_coverage_counts_only_developments_with_a_served_price(self):
        with mock.patch.object(sql_source, "MCP_DB", self.path):
            self.assertEqual(sql_source.city_coverage(), {"tulum": 1})

    def test_city_intelligence_median_uses_the_served_price(self):
        conn = self._ro()
        try:
            facts = city_intelligence_mcp._price_sqm_facts(conn, "dev")
            none = city_intelligence_mcp._price_sqm_facts(conn, "gone")
            legacy = city_intelligence_mcp._price_sqm_facts(conn, "legacy")
        finally:
            conn.close()
        self.assertEqual(facts["observation_count"], 1)
        self.assertEqual(facts["currency"], "MXN")
        self.assertAlmostEqual(facts["median"], (30_000 + 30_000) / 2)
        self.assertIsNone(none["median"])
        self.assertIsNone(legacy["median"])

    def test_city_history_skips_rows_of_removed_documents(self):
        for file_id, value in (("gone-doc", 70_000.0), ("new", 30_000.0)):
            self.conn.execute(
                "INSERT INTO price_sqm_history (dev_slug, drive_file_id, zone, "
                "location, currency, price_1_bed, captured_at, expired_at) "
                "VALUES ('dev', ?, 'Z', 'Tulum', 'MXN', ?, "
                "'2026-12-10T00:00:00+00:00', ?)",
                (file_id, value,
                 "2026-12-12T00:00:00+00:00" if file_id == "gone-doc" else None))
        self.conn.commit()
        conn = self._ro()
        try:
            rows = city_intelligence_mcp._history_rows(conn)
        finally:
            conn.close()
        self.assertEqual([r["drive_file_id"] for r in rows], ["new"])

    def test_mcp_city_source_general_comes_from_the_served_price(self):
        # `general` is stored on every row above (33333/99999) but no served
        # list prices a "general" type, so nothing is served for it.
        conn = self._ro()
        try:
            self.assertEqual(city_source_price_sqm(conn), {})
        finally:
            conn.close()
        self._list("dev", "general", "2026-12-10",
                   {"general": _type(2_000_000, 2_000_000, 40, 40)})
        self.conn.commit()
        conn = self._ro()
        try:
            self.assertEqual(city_source_price_sqm(conn), {"dev": 50_000.0})
        finally:
            conn.close()


class PushListingPreviewTest(unittest.TestCase):
    def test_price_by_typology_asks_the_served_price(self):
        spec = importlib.util.spec_from_file_location(
            "push_listing_preview",
            Path(__file__).resolve().parents[2] / "ops" / "push_listing_preview.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["push_listing_preview"] = module
        self.addCleanup(sys.modules.pop, "push_listing_preview", None)
        spec.loader.exec_module(module)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "catalog.db"
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        with mock.patch.object(db, "get_conn", return_value=conn):
            db.init_db()
        envelope = {"reader": "text@test", "as_of": "2026-12-01", "scope": None,
                    "currency": "MXN", "currency_basis": "printed",
                    "input": "text", "discounts": [],
                    "types": {"studio": _type(1_000_000, 1_200_000, 40, 50)}}
        conn.execute(
            "INSERT INTO documents (dev_slug, drive_file_id, drive_name, "
            "doc_type, created_at, modified_time) VALUES "
            "('serenata','f1','f1.pdf','price_list','2026-12-01','2026-12-01')")
        # Stored raw values must not be what is returned.
        conn.execute(
            "INSERT INTO price_sqm (dev_slug, drive_file_id, currency, studio, "
            "type_ranges_json, created_at, updated_at) VALUES "
            "('serenata','f1','MXN',1,?,'2026-12-01','2026-12-02')",
            (json.dumps(envelope),))
        conn.commit()
        conn.close()
        with mock.patch.object(module, "MCP_DB", path):
            typology = module.price_by_typology("serenata-playa-del-carmen")
            missing = module.price_by_typology("nothing-here")
        self.assertEqual(typology["currency"], "MXN")
        self.assertEqual(typology["asOf"], "2026-12-01")
        self.assertEqual(typology["sizeMin"], 40)
        self.assertAlmostEqual(typology["values"]["Studio"],
                               (1_000_000 / 40 + 1_200_000 / 50) / 2)
        self.assertIsNone(missing)


if __name__ == "__main__":
    unittest.main()
