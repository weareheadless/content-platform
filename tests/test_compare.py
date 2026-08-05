# -*- coding: utf-8 -*-
"""Tests for mcp_server.catalog.compare_developments and the
compare_developments MCP tool handler (Phase 4).

Covers:
  - compare_developments resolves multiple names and builds rows.
  - A name that doesn't resolve goes to not_found.
  - A dev with no docs has has_docs False.
  - _compare_developments renders a markdown table with expected columns and
    shows "price on request" for missing price.
"""
import unittest
from unittest import mock

from mcp_server import catalog, server


def _dev(slug, name, location="Tulum", property_type="Condos",
         delivery="jun-2027", delivery_status="under_construction"):
    return {
        "slug": slug, "name": name, "location": location,
        "property_type": property_type, "delivery": delivery,
        "delivery_status": delivery_status,
    }


class CompareDevelopmentsTest(unittest.TestCase):
    def test_resolves_multiple_names_and_builds_rows(self):
        devs = {
            "aak": _dev("aak", "AAK"),
            "corasol": _dev("corasol", "Corasol", location="Playa del Carmen"),
        }
        structured = {
            "price_range": "2,000,000 - 2,500,000 MXN",
            "currency": "MXN",
            "unit_types": "1 & 2 Bedroom",
            "amenities": ["pool", "gym"],
        }
        with mock.patch.object(catalog, "resolve_development",
                               side_effect=lambda n: devs.get(n)), \
             mock.patch.object(catalog, "_build_structured",
                               return_value=structured), \
             mock.patch.object(catalog.db, "get_documents",
                               return_value=[{"id": 1}, {"id": 2}]):
            result = catalog.compare_developments(["aak", "corasol"], "USD")

        self.assertEqual(result["not_found"], [])
        self.assertEqual(len(result["rows"]), 2)
        row = result["rows"][0]
        self.assertEqual(row["name"], "AAK")
        self.assertEqual(row["location"], "Tulum")
        self.assertEqual(row["property_type"], "Condos")
        self.assertEqual(row["delivery"], "jun-2027")
        self.assertEqual(row["delivery_status"], "under_construction")
        self.assertEqual(row["unit_types"], "1 & 2 Bedroom")
        self.assertEqual(row["amenities"], ["pool", "gym"])
        self.assertEqual(row["doc_count"], 2)
        self.assertTrue(row["has_docs"])
        # Price converted to USD (MXN -> USD).
        self.assertIsNotNone(row["price_range"])
        self.assertEqual(row["currency"], "USD")

    def test_unresolved_name_goes_to_not_found(self):
        devs = {"aak": _dev("aak", "AAK")}
        with mock.patch.object(catalog, "resolve_development",
                               side_effect=lambda n: devs.get(n)), \
             mock.patch.object(catalog, "_build_structured", return_value={}), \
             mock.patch.object(catalog.db, "get_documents", return_value=[]):
            result = catalog.compare_developments(["aak", "nonexistent"])

        self.assertEqual(result["not_found"], ["nonexistent"])
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0]["name"], "AAK")

    def test_dev_with_no_docs_has_docs_false(self):
        devs = {"aak": _dev("aak", "AAK")}
        with mock.patch.object(catalog, "resolve_development",
                               side_effect=lambda n: devs.get(n)), \
             mock.patch.object(catalog, "_build_structured", return_value={}), \
             mock.patch.object(catalog.db, "get_documents", return_value=[]):
            result = catalog.compare_developments(["aak"])

        row = result["rows"][0]
        self.assertEqual(row["doc_count"], 0)
        self.assertFalse(row["has_docs"])

    def test_missing_price_is_none(self):
        devs = {"aak": _dev("aak", "AAK")}
        with mock.patch.object(catalog, "resolve_development",
                               side_effect=lambda n: devs.get(n)), \
             mock.patch.object(catalog, "_build_structured", return_value={}), \
             mock.patch.object(catalog.db, "get_documents", return_value=[]):
            result = catalog.compare_developments(["aak"])

        self.assertIsNone(result["rows"][0]["price_range"])


class CompareDevelopmentsHandlerTest(unittest.TestCase):
    def test_renders_markdown_table_with_expected_columns(self):
        result = {
            "rows": [{
                "name": "AAK", "location": "Tulum",
                "property_type": "Condos", "price_range": None,
                "currency": "USD", "delivery": "jun-2027",
                "delivery_status": "under_construction",
                "unit_types": "1 & 2 Bedroom",
                "amenities": ["pool", "gym"],
                "doc_count": 0, "has_docs": False,
            }],
            "not_found": [],
        }
        with mock.patch.object(catalog, "compare_developments",
                               return_value=result):
            out = server._compare_developments(["AAK"])

        # Expected columns.
        for col in ["Development", "Location", "Price", "Delivery",
                    "Units", "Amenities", "Docs"]:
            self.assertIn(col, out)
        # Missing price shown honestly.
        self.assertIn("price on request", out)
        # No docs shown honestly.
        self.assertIn("no docs digitized", out)
        # Callback prompt appended.
        self.assertIn("Request a callback", out)

    def test_lists_not_found_names(self):
        result = {"rows": [], "not_found": ["nope", "missing"]}
        with mock.patch.object(catalog, "compare_developments",
                               return_value=result):
            out = server._compare_developments(["nope", "missing"])
        self.assertIn("nope", out)
        self.assertIn("missing", out)

    def test_captures_lead_when_email_valid(self):
        result = {"rows": [{
            "name": "AAK", "location": "Tulum", "property_type": "Condos",
            "price_range": None, "currency": "USD", "delivery": "jun-2027",
            "delivery_status": "under_construction", "unit_types": None,
            "amenities": [], "doc_count": 0, "has_docs": False,
        }], "not_found": []}
        with mock.patch.object(catalog, "compare_developments",
                               return_value=result), \
             mock.patch.object(server.leads, "is_valid_email",
                               return_value=True) as valid, \
             mock.patch.object(server.leads, "capture_lead") as cap:
            server._compare_developments(["AAK"], user_email="buyer@example.com")
        valid.assert_called_once_with("buyer@example.com")
        cap.assert_called_once()


class BuildStructuredCurrencyTest(unittest.TestCase):
    """Currency resolution in _build_structured: the LLM is AUTHORITATIVE
    (it reads document context — unit types, whether MXN appears for other
    reasons). The price string is only a fallback when the LLM provides no
    currency."""

    def _structured(self, price_range, llm_currency):
        with mock.patch.object(catalog, "extract_info") as ei:
            ei.get_extractions_for_dev.return_value = [
                {"doc_type": "price_list", "data": {
                    "price_range": price_range, "currency": llm_currency,
                    "amenities": [], "description": "x", "confidence": 0.8}},
            ]
            return catalog._build_structured("test", [])

    def test_llm_wins_over_explicit_string(self):
        # LLM says USD even though the string says MXN. The LLM has context
        # (e.g. MXN mentioned for HOA fees, but unit prices are USD) — it wins.
        s = self._structured("2,000,000 - 2,500,000 MXN", "USD")
        self.assertEqual(s["currency"], "USD")

    def test_llm_wins_over_explicit_usd_string(self):
        # LLM says MXN even though the string says USD (e.g. studios priced
        # in MXN, "$" used loosely). LLM context wins.
        s = self._structured("from 429,000 USD", "MXN")
        self.assertEqual(s["currency"], "MXN")

    def test_ambiguous_string_defers_to_llm(self):
        # Ambiguous price string (no currency token) + LLM says USD -> USD.
        s = self._structured("450,000 - 1,200,000", "USD")
        self.assertEqual(s["currency"], "USD")

    def test_no_llm_currency_falls_back_to_explicit_string(self):
        # No LLM currency + explicit MXN in string -> MXN (string fallback).
        s = self._structured("2,000,000 - 2,500,000 MXN", None)
        self.assertEqual(s["currency"], "MXN")

    def test_no_llm_currency_ambiguous_uses_default(self):
        # No LLM currency + ambiguous string -> MXN heuristic default.
        s = self._structured("450,000 - 1,200,000", None)
        self.assertEqual(s["currency"], "MXN")


if __name__ == "__main__":
    unittest.main()
