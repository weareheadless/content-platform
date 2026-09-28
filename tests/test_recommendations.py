# -*- coding: utf-8 -*-
"""Focused tests for deterministic recommendation ranking."""
import unittest

from mcp_server.recommendations import recommend


def _dev(slug, name, **values):
    result = {"slug": slug, "name": name}
    result.update(values)
    return result


class RecommendationTest(unittest.TestCase):
    def test_budget_is_scored_and_hard_budget_excludes_unknown(self):
        candidates = [
            _dev("over", "Over Budget", price_range="700,000 USD", currency="USD"),
            _dev("fit", "Within Budget", price_range="400,000 - 450,000 USD", currency="USD"),
            _dev("unknown", "Price Unknown"),
        ]
        results = recommend(
            candidates,
            {"max_price": 500_000, "hard_constraints": ["max_price"]},
        )
        self.assertEqual([row["name"] for row in results], ["Within Budget"])
        self.assertIn("within budget", results[0]["reasons"][0].lower())

    def test_location_and_amenity_synonyms_are_explained(self):
        results = recommend(
            [_dev("a", "A", location="Tulum, Region 10", amenities=["pool", "gym"])],
            {"locations": ["tulum"], "amenities": ["swimming pool"]},
        )
        row = results[0]
        self.assertEqual(row["match_score"], 100.0)
        self.assertTrue(any("location" in reason.lower() for reason in row["reasons"]))
        self.assertTrue(any("amenities" in reason.lower() for reason in row["reasons"]))
        self.assertEqual(row["missing_data"], [])

    def test_unknown_soft_data_is_not_a_match(self):
        results = recommend(
            [_dev("a", "A", location="Tulum")],
            {"locations": ["Tulum"], "amenities": ["pool"], "purpose": "rental"},
        )
        row = results[0]
        self.assertEqual(row["match_score"], 62.5)
        self.assertIn("amenities", row["missing_data"])
        self.assertIn("purpose", row["missing_data"])
        self.assertFalse(any("pool" in reason.lower() for reason in row["reasons"]))
        self.assertLess(row["data_confidence"], 1.0)
        self.assertTrue(any("not documented" in tradeoff for tradeoff in row["tradeoffs"]))

    def test_full_catalog_payload_is_supported_without_inventing_financials(self):
        payload = {
            "development": {"slug": "x", "name": "X", "location": "Akumal"},
            "structured": {
                "price_range": "from 300,000 USD",
                "currency": "USD",
                "unit_types": "1 & 2 Bedroom",
                "amenities": ["pool"],
            },
        }
        row = recommend(payload, {"bedrooms": 2, "amenities": ["pool"]})[0]
        self.assertEqual(row["match_score"], 100.0)
        self.assertNotIn("rental", repr(row).lower())
        self.assertNotIn("hoa", repr(row).lower())

    def test_bedroom_lists_match_each_listed_configuration(self):
        results = recommend(
            [_dev("a", "A", unit_types="1 & 2 Bedroom")],
            {"bedrooms": 1},
        )
        self.assertEqual(results[0]["match_score"], 100.0)

    def test_partial_price_overlap_is_not_full_price_credit(self):
        results = recommend(
            [_dev("a", "A", price_range="100,000 - 1,000,000 USD", currency="USD")],
            {"max_price": 200_000},
        )
        self.assertEqual(results[0]["match_score"], 50.0)
        self.assertTrue(any("part" in note.lower() for note in results[0]["tradeoffs"]))

    def test_deterministic_order_and_limit_do_not_depend_on_input_order(self):
        first = [_dev("b", "Same", location="Tulum"), _dev("a", "Same", location="Tulum")]
        second = list(reversed(first))
        profile = {"locations": ["Tulum"], "limit": 1}
        self.assertEqual(recommend(first, profile)[0]["slug"], "a")
        self.assertEqual(recommend(second, profile)[0]["slug"], "a")


if __name__ == "__main__":
    unittest.main()
