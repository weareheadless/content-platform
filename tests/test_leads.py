# -*- coding: utf-8 -*-
"""Tests for mcp_server.leads (Phase 3 structured callback intent).

Covers:
  - normalize_wants: synonym mapping, unknown dropping, dedup, order, empty.
  - request_callback: stores callback_wants (JSON) correctly.
"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, leads


class NormalizeWantsTest(unittest.TestCase):
    def test_maps_synonyms_to_canonical(self):
        cases = [
            (["price list"], ["unit_prices"]),
            (["prices"], ["unit_prices"]),
            (["exact prices"], ["unit_prices"]),
            (["hoa"], ["hoa_estimate"]),
            (["maintenance"], ["hoa_estimate"]),
            (["visit"], ["site_visit"]),
            (["tour"], ["site_visit"]),
            (["payment plan"], ["financing"]),
            (["mortgage"], ["financing"]),
            (["plans"], ["floor_plans"]),
            (["blueprints"], ["floor_plans"]),
            (["airbnb"], ["rental_projection"]),
            (["rental income"], ["rental_projection"]),
        ]
        for raw, expected in cases:
            self.assertEqual(leads.normalize_wants(raw), expected, raw)

    def test_exact_canonical_passthrough(self):
        self.assertEqual(
            leads.normalize_wants(["unit_prices", "financing"]),
            ["unit_prices", "financing"],
        )

    def test_drops_unknown(self):
        self.assertEqual(leads.normalize_wants(["price list", "banana", "xyz"]),
                         ["unit_prices"])

    def test_dedupes_preserves_order(self):
        self.assertEqual(
            leads.normalize_wants(["prices", "price list", "financing", "prices"]),
            ["unit_prices", "financing"],
        )

    def test_empty_inputs(self):
        self.assertEqual(leads.normalize_wants(None), [])
        self.assertEqual(leads.normalize_wants([]), [])
        self.assertEqual(leads.normalize_wants([None, "", "  "]), [])

    def test_case_and_whitespace_insensitive(self):
        self.assertEqual(leads.normalize_wants(["  Price List  ", "MORTGAGE"]),
                         ["unit_prices", "financing"])


class RequestCallbackWantsTest(unittest.TestCase):
    def setUp(self):
        # Point the DB layer at a fresh temp sqlite file for this test.
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self._tmp_path = Path(self._tmp.name)
        self._conn = sqlite3.connect(str(self._tmp_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        # Patch db.get_conn so both init_db and request_callback use the temp DB.
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        db.init_db()

    def tearDown(self):
        self._patcher.stop()
        self._conn.close()
        self._tmp_path.unlink(missing_ok=True)

    def _add_lead(self, email="buyer@example.com", dev_slug="aak"):
        return db.add_lead(email, dev_slug, "AAK", "show me prices")

    def test_stores_callback_wants_json(self):
        lead_id = self._add_lead()
        result = leads.request_callback(
            "buyer@example.com", "aak", "AAK",
            phone="+52 1 555 1234", notes="interested",
            preferred_contact="phone",
            wants=["price list", "financing", "banana"],
        )
        self.assertEqual(result, lead_id)
        row = self._conn.execute(
            "SELECT * FROM leads WHERE id = ?", (lead_id,)
        ).fetchone()
        self.assertEqual(row["callback_requested"], 1)
        self.assertEqual(row["callback_phone"], "+52 1 555 1234")
        self.assertEqual(row["callback_notes"], "interested")
        self.assertEqual(row["preferred_contact"], "phone")
        self.assertEqual(json.loads(row["callback_wants"]),
                         ["unit_prices", "financing"])

    def test_wants_none_leaves_column_null(self):
        lead_id = self._add_lead()
        leads.request_callback("buyer@example.com", "aak", "AAK")
        row = self._conn.execute(
            "SELECT * FROM leads WHERE id = ?", (lead_id,)
        ).fetchone()
        self.assertIsNone(row["callback_wants"])

    def test_wants_empty_list_stores_empty_json(self):
        lead_id = self._add_lead()
        leads.request_callback("buyer@example.com", "aak", "AAK", wants=[])
        row = self._conn.execute(
            "SELECT * FROM leads WHERE id = ?", (lead_id,)
        ).fetchone()
        self.assertEqual(json.loads(row["callback_wants"]), [])

    def test_no_matching_lead_returns_none(self):
        self.assertIsNone(
            leads.request_callback("nobody@example.com", "aak", "AAK",
                                   wants=["prices"])
        )


if __name__ == "__main__":
    unittest.main()
