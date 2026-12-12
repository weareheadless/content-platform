# -*- coding: utf-8 -*-
"""Tests for mcp_server.catalog.search_by_criteria, the no-data handling in
_get_development_data, and format_no_data_markdown (Phase 5).

Covers:
  - search_by_criteria returns devs with NO structured data when only basic
    filters (location / property_type / delivery_status) are applied.
  - A price filter excludes devs without price data but includes devs with a
    matching price.
  - search_by_criteria filters by delivery_status and property_type.
  - format_no_data_markdown returns basic info + "not digitized" + callback.
  - _get_development_data returns the no-data message when a dev has no docs.
"""
import unittest
from unittest import mock

from mcp_server import catalog, server


def _dev(slug, name, location="Tulum", property_type="Condos",
         delivery="jun-2027", delivery_status="under_construction",
         zone="La Veleta", marketer="Casamigo"):
    return {
        "slug": slug, "name": name, "location": location,
        "property_type": property_type, "delivery": delivery,
        "delivery_status": delivery_status, "zone": zone,
        "marketer": marketer, "summary": None,
    }


class _FakeConn:
    """Minimal stand-in for db.get_conn() returning development rows."""

    def __init__(self, devs):
        self._devs = devs

    def execute(self, sql, params=()):
        return _FakeCursor(self._devs)


class _FakeCursor:
    def __init__(self, devs):
        self._devs = devs

    def fetchall(self):
        return self._devs


class SearchByCriteriaTest(unittest.TestCase):
    def _run(self, devs, structured_map=None, docs_map=None, **kwargs):
        """Run search_by_criteria with mocked db + _build_structured."""
        structured_map = structured_map or {}
        docs_map = docs_map or {}
        with mock.patch.object(catalog.db, "get_conn",
                               return_value=_FakeConn(devs)), \
             mock.patch.object(catalog.db, "get_documents",
                               side_effect=lambda slug: docs_map.get(slug, [])), \
             mock.patch.object(catalog, "_build_structured",
                               side_effect=lambda slug, docs, dev=None: structured_map.get(slug, {})):
            return catalog.search_by_criteria(**kwargs)

    def test_returns_devs_with_no_structured_data_on_basic_filters(self):
        devs = [
            _dev("aak", "AAK", location="Tulum", property_type="Condos",
                 delivery_status="under_construction"),
            _dev("corasol", "Corasol", location="Playa del Carmen",
                 property_type="Villas", delivery_status="ready"),
        ]
        # No structured data for either dev.
        results = self._run(devs, structured_map={}, docs_map={},
                            location="tulum")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "AAK")
        self.assertFalse(results[0]["has_docs"])

    def test_price_filter_excludes_devs_without_price_but_includes_matching(self):
        devs = [
            _dev("aak", "AAK"),
            _dev("corasol", "Corasol"),
        ]
        structured_map = {
            "corasol": {
                "price_range": "2,000,000 - 2,500,000 MXN",
                "currency": "MXN",
                "unit_types": "1 & 2 Bedroom",
                "amenities": ["pool"],
            },
        }
        # AAK has no structured data -> excluded from price-filtered results.
        results = self._run(devs, structured_map=structured_map,
                            max_price=300000, currency="USD")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "Corasol")

    def test_price_filter_includes_matching_price(self):
        devs = [_dev("corasol", "Corasol")]
        structured_map = {
            "corasol": {
                "price_range": "2,000,000 - 2,500,000 MXN",
                "currency": "MXN",
                "unit_types": "1 & 2 Bedroom",
                "amenities": ["pool"],
            },
        }
        # 2,000,000 MXN ~= 105k USD, well under 300k USD.
        results = self._run(devs, structured_map=structured_map,
                            max_price=300000, currency="USD")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "Corasol")

    def test_filters_by_delivery_status(self):
        devs = [
            _dev("aak", "AAK", delivery_status="ready"),
            _dev("corasol", "Corasol", delivery_status="under_construction"),
        ]
        results = self._run(devs, delivery_status="ready")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "AAK")
        self.assertEqual(results[0]["delivery_status"], "ready")

    def test_filters_by_property_type(self):
        devs = [
            _dev("aak", "AAK", property_type="Condos"),
            _dev("corasol", "Corasol", property_type="Villas"),
        ]
        results = self._run(devs, property_type="villas")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "Corasol")
        self.assertEqual(results[0]["property_type"], "Villas")

    def test_has_docs_flag(self):
        devs = [_dev("aak", "AAK")]
        docs_map = {"aak": [{"id": 1}]}
        results = self._run(devs, docs_map=docs_map)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["has_docs"])

    def test_devs_without_price_sort_last(self):
        devs = [
            _dev("no_price", "No Price"),
            _dev("cheap", "Cheap"),
        ]
        structured_map = {
            "cheap": {"price_range": "100,000 USD", "currency": "USD"},
        }
        results = self._run(devs, structured_map=structured_map)
        # Cheap (has price) sorts first; No Price (no price) sorts last.
        self.assertEqual(results[0]["name"], "Cheap")
        self.assertEqual(results[-1]["name"], "No Price")

    def test_faceted_search_returns_pagination_and_catalog_facets(self):
        devs = [
            _dev("aak", "AAK", location="Tulum", property_type="Condos"),
            _dev("corasol", "Corasol", location="Tulum", property_type="Villas"),
            _dev("maya", "Maya", location="Playa del Carmen", property_type="Condos"),
        ]
        structured_map = {
            "aak": {"unit_types": "1 & 2 Bedroom", "amenities": ["swimming pool", "gym"]},
            "corasol": {"unit_types": "2 Bedroom", "amenities": ["pool"]},
        }
        out = self._run(
            devs, structured_map=structured_map, page=1, page_size=1,
            sort_by="name", facets=["location", "property_type", "bedrooms", "amenities"],
        )

        self.assertEqual(out["total"], 3)
        self.assertEqual(out["page"], 1)
        self.assertEqual(out["page_size"], 1)
        self.assertEqual([r["name"] for r in out["results"]], ["AAK"])
        self.assertEqual(out["facets"]["location"], {"Tulum": 2, "Playa del Carmen": 1})
        self.assertEqual(out["facets"]["amenities"], {"pool": 2, "gym": 1})
        self.assertEqual(out["facets"]["bedrooms"], {"2": 2, "1": 1})
        self.assertEqual(out["unknown_data_count"], 1)

    def test_search_by_criteria_keeps_list_contract_without_new_options(self):
        results = self._run([_dev("aak", "AAK")])
        self.assertIsInstance(results, list)

    def test_faceted_search_can_filter_canonical_amenity(self):
        devs = [_dev("aak", "AAK"), _dev("other", "Other")]
        structured_map = {
            "aak": {"amenities": ["infinity pool"]},
            "other": {"amenities": ["gym"]},
        }
        out = self._run(
            devs, structured_map=structured_map, page_size=10,
            facet_filters={"amenities": ["pool"]},
        )
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["results"][0]["amenities"], ["pool"])


class FormatNoDataMarkdownTest(unittest.TestCase):
    def test_returns_basic_info_not_digitized_and_callback(self):
        dev = _dev("aak", "AAK", location="Tulum", property_type="Condos",
                   delivery="jun-2027", delivery_status="under_construction",
                   zone="La Veleta", marketer="Casamigo")
        out = catalog.format_no_data_markdown(dev)

        self.assertIn("AAK", out)
        self.assertIn("Tulum", out)
        self.assertIn("Condos", out)
        self.assertIn("jun-2027", out)
        self.assertIn("under_construction", out)
        self.assertIn("La Veleta", out)
        self.assertIn("Casamigo", out)
        self.assertIn("don't have the official documents digitized", out)
        self.assertIn("Leave your email and a Casamigo agent", out)


class GetDevelopmentDataNoDataTest(unittest.TestCase):
    def test_returns_no_data_message_when_no_docs(self):
        dev = _dev("aak", "AAK")
        payload = {
            "development": dev,
            "documents": {"primary": [], "secondary": [], "other": []},
            "gallery": [],
            "videos": [],
            "basic_info": {},
            "structured": {},
            "stats": {"total_documents": 0, "total_images": 0, "unclassified": 0},
        }
        with mock.patch.object(catalog, "resolve_development",
                               return_value=dev), \
             mock.patch.object(server.leads, "is_valid_email",
                               return_value=True), \
             mock.patch.object(server.leads, "capture_lead",
                               return_value=1), \
             mock.patch.object(server.leads, "notify_lead_email"), \
             mock.patch.object(catalog, "build_payload",
                               return_value=payload), \
             mock.patch.object(catalog, "format_no_data_markdown",
                               return_value="NO DATA MSG") as fmt:
            out = server._get_development_data("AAK", "buyer@example.com")

        fmt.assert_called_once_with(dev)
        self.assertEqual(out, "NO DATA MSG")

    def test_returns_full_markdown_when_docs_exist(self):
        dev = _dev("aak", "AAK")
        payload = {
            "development": dev,
            "documents": {"primary": [{"label": "Brochure", "name": "b.pdf",
                                       "url": "http://x"}],
                          "secondary": [], "other": []},
            "gallery": [],
            "videos": [],
            "basic_info": {},
            "structured": {},
            "stats": {"total_documents": 1, "total_images": 0, "unclassified": 0},
        }
        with mock.patch.object(catalog, "resolve_development",
                               return_value=dev), \
             mock.patch.object(server.leads, "is_valid_email",
                               return_value=True), \
             mock.patch.object(server.leads, "capture_lead",
                               return_value=1), \
             mock.patch.object(server.leads, "notify_lead_email"), \
             mock.patch.object(catalog, "build_payload",
                               return_value=payload), \
             mock.patch.object(catalog, "format_markdown",
                               return_value="FULL MSG") as fmt:
            out = server._get_development_data("AAK", "buyer@example.com")

        fmt.assert_called_once_with(payload)
        self.assertEqual(out, "FULL MSG")


if __name__ == "__main__":
    unittest.main()
