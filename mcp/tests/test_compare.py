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
        # Public browsing remains ungated; documents are gated separately.
        self.assertIn("public summary", out)
        self.assertIn("official documents", out)

    def test_lists_not_found_names(self):
        result = {"rows": [], "not_found": ["nope", "missing"]}
        with mock.patch.object(catalog, "compare_developments",
                               return_value=result):
            out = server._compare_developments(["nope", "missing"])
        self.assertIn("nope", out)
        self.assertIn("missing", out)

    def test_comparison_does_not_capture_email(self):
        result = {"rows": [{
            "name": "AAK", "location": "Tulum", "property_type": "Condos",
            "price_range": None, "currency": "USD", "delivery": "jun-2027",
            "delivery_status": "under_construction", "unit_types": None,
            "amenities": [], "doc_count": 0, "has_docs": False,
        }], "not_found": []}
        with mock.patch.object(catalog, "compare_developments",
                               return_value=result), \
              mock.patch.object(server.leads, "capture_lead") as cap:
            server._compare_developments(["AAK"], user_email="buyer@example.com")
        cap.assert_not_called()


class BuildStructuredCurrencyTest(unittest.TestCase):
    """The listing's currency is the current price list's own printed currency.

    Currency used to be resolved from the extraction's `price_range` string with
    the model as the authoritative reader. Plan §3 removed the string as a price
    source: the amount and the currency now come together from the newest
    current price list, so no other reader can flip the currency under a figure
    taken from a different sheet.
    """

    def _structured(self, price_range, llm_currency, *, list_currency="MXN",
                    price_lists=None):
        rows = price_lists
        if rows is None:
            rows = [_row(currency=list_currency)]
        with mock.patch.object(catalog, "extract_info") as ei, \
             mock.patch.object(catalog.price_sqm.db, "price_sqm_candidates",
                               return_value=rows):
            ei.get_extractions_for_dev.return_value = [
                {"doc_type": "price_list", "drive_file_id": "e1", "data": {
                    "price_range": price_range, "currency": llm_currency,
                    "amenities": [], "description": "x", "confidence": 0.8}},
            ]
            ei.get_extraction.return_value = None
            return catalog._build_structured("test", [])

    def test_the_lists_currency_wins_over_the_extractions_reading(self):
        # The extraction reads USD; the list prints MXN. The list is the price,
        # so it brings its own currency with it.
        s = self._structured("2,000,000 - 2,500,000 MXN", "USD",
                             list_currency="MXN")
        self.assertEqual(s["currency"], "MXN")
        self.assertEqual(s["price_range"], "2,000,000 - 2,500,000 MXN")

    def test_a_dollar_list_is_served_in_dollars(self):
        s = self._structured("from 429,000 USD", "MXN", list_currency="USD")
        self.assertEqual(s["currency"], "USD")
        self.assertEqual(s["price_range"], "429,000 - 429,000 USD")

    def test_no_current_list_leaves_no_extracted_price(self):
        # Neither the string nor a default currency invents a price.
        s = self._structured("450,000 - 1,200,000", None, price_lists=[])
        self.assertIsNone(s["price_range"])
        self.assertIsNone(s["price"].get("amount_min"))


def _row(*, currency="MXN", as_of="2026-11-01", drive_file_id="lista",
         dev_slug="test"):
    """One stored `price_sqm` row as `db.price_sqm_candidates` returns it."""
    import json as _json
    from mcp_server import price_sqm as _psqm
    envelope = {
        "as_of": as_of, "as_of_quote": as_of, "scope": None, "scope_quote": None,
        "currency": currency, "currency_basis": "printed", "input": "text",
        "discounts": [], "reader": f"text@{_psqm.PRICE_READER_VERSION}",
        "types": {"1_bed": {
            "min_price": 429_000 if currency == "USD" else 2_000_000,
            "min_price_unit": "1 Bedroom", "min_price_size_m2": 90,
            "max_price": 429_000 if currency == "USD" else 2_500_000,
            "max_price_unit": "1 Bedroom", "max_price_size_m2": 120,
            "size_min_m2": 90, "size_max_m2": 120, "units_priced": 2,
        }},
    }
    return {
        "dev_slug": dev_slug, "drive_file_id": drive_file_id,
        "currency": currency, "notes": None,
        "type_ranges_json": _json.dumps(envelope),
        "updated_at": "2026-11-02T00:00:00+00:00",
        "source_drive_name": "Lista de precios.pdf",
        "source_doc_type": "price_list", "source_doc_type_override": None,
        "source_created_at": "2026-01-05T00:00:00+00:00",
        "source_modified_time": "2026-11-02T00:00:00+00:00",
        "source_relevance": None,
    }


if __name__ == "__main__":
    unittest.main()
