# -*- coding: utf-8 -*-
"""Focused tests for the public discovery MCP handlers."""
import unittest
from unittest import mock

from mcp_server import server


class DevelopmentSummaryHandlerTest(unittest.TestCase):
    def test_summary_is_public_and_does_not_render_document_urls(self):
        dev = {
            "slug": "aak",
            "name": "AAK",
            "location": "Tulum",
            "property_type": "Condos",
            "delivery": "Jun 2027",
            "delivery_status": "under_construction",
            "last_verified": "2026-08-01",
            "drive_url": "https://drive.example/private-folder",
        }
        structured = {
            "price_range": "from 300,000 USD",
            "unit_types": "1 & 2 Bedroom",
            "amenities": ["pool", "gym"],
            "confidence": 0.84,
        }
        with mock.patch.object(server.catalog, "resolve_development", return_value=dev), \
             mock.patch.object(server.db, "get_documents", return_value=[]), \
             mock.patch.object(server.catalog, "_build_structured", return_value=structured), \
             mock.patch.object(server.leads, "capture_lead") as capture:
            out = server._get_development_summary("AAK")

        self.assertIn("AAK", out)
        self.assertIn("Tulum", out)
        self.assertIn("Condos", out)
        self.assertIn("Jun 2027 (under_construction)", out)
        self.assertIn("from 300,000 USD", out)
        self.assertIn("1 & 2 Bedroom", out)
        self.assertIn("pool, gym", out)
        self.assertIn("2026-08-01", out)
        self.assertIn("84%", out)
        self.assertNotIn("drive.example", out)
        capture.assert_not_called()


class RecommendationHandlerTest(unittest.TestCase):
    def test_recommendations_are_ungated_and_delegate_to_ranker(self):
        candidates = {
            "total": 1,
            "results": [{
                "slug": "aak", "name": "AAK", "location": "Tulum",
                "price_range": "from 300,000 USD", "currency": "USD",
                "unit_types": "1 & 2 Bedroom", "amenities": ["pool"],
            }],
            "facets": {},
            "unknown_data_count": 0,
        }
        ranked = [{
            **candidates["results"][0],
            "match_score": 100,
            "reasons": ["Location matches Tulum."],
            "tradeoffs": [],
            "missing_data": [],
        }]
        with mock.patch.object(server.catalog, "search_catalog", return_value=candidates) as search, \
             mock.patch.object(server.recommendations, "recommend", return_value=ranked) as recommend, \
             mock.patch.object(server.leads, "is_valid_email") as valid, \
             mock.patch.object(server.leads, "capture_lead") as capture:
            out = server._recommend_developments(
                locations=["Tulum"], min_price=200000, max_price=500000,
                bedrooms=2, amenities=["pool"], purpose="rental", limit=5,
                hard_constraints=["max_price"],
                user_email="buyer@example.com",
            )

        search.assert_called_once()
        self.assertEqual(search.call_args.kwargs["page_size"], 1000)
        recommend.assert_called_once()
        self.assertEqual(recommend.call_args.kwargs["locations"], ["Tulum"])
        self.assertEqual(recommend.call_args.kwargs["hard_constraints"], ["max_price"])
        self.assertIn("Recommended developments", out)
        self.assertIn("AAK", out)
        self.assertNotIn("buyer@example.com", out)
        valid.assert_not_called()
        capture.assert_not_called()


class CriteriaSearchHandlerTest(unittest.TestCase):
    def test_empty_faceted_response_reports_no_matches(self):
        response = {
            "total": 0, "page": 1, "page_size": 20,
            "results": [], "facets": {}, "unknown_data_count": 0,
        }
        with mock.patch.object(server.catalog, "search_by_criteria",
                               return_value=response):
            out = server._search_by_criteria(page=1, facets=True)
        self.assertIn("No developments found", out)

    def test_faceted_response_renders_total_facets_and_unknown_data(self):
        response = {
            "total": 4,
            "page": 2,
            "page_size": 2,
            "results": [{
                "name": "AAK", "location": "Tulum", "price_range": None,
                "unit_types": None, "amenities": [], "has_docs": False,
            }],
            "facets": {"location": {"Tulum": 3, "Akumal": 1}},
            "unknown_data_count": 2,
        }
        with mock.patch.object(server.catalog, "search_by_criteria", return_value=response) as search, \
             mock.patch.object(server.leads, "capture_lead") as capture:
            out = server._search_by_criteria(
                page=2, page_size=2, facets=["location"],
                facet_filters={"location": ["Tulum"]},
                user_email="buyer@example.com",
            )

        self.assertIn("Found **4**", out)
        self.assertIn("Tulum (3)", out)
        self.assertIn("Unknown data:", out)
        self.assertIn("AAK", out)
        self.assertEqual(search.call_args.kwargs["page"], 2)
        capture.assert_not_called()

    def test_legacy_list_response_keeps_existing_rendering(self):
        rows = [{
            "name": "AAK", "location": "Tulum", "price_range": None,
            "unit_types": None, "amenities": [], "has_docs": False,
        }]
        with mock.patch.object(server.catalog, "search_by_criteria", return_value=rows):
            out = server._search_by_criteria()

        self.assertIn("Found **1** matching development(s):", out)
        self.assertIn("price on request", out)


if __name__ == "__main__":
    unittest.main()
