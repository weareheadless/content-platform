# -*- coding: utf-8 -*-
"""Tests for mcp_server.validation (post-crawl completeness gate)."""
import unittest
from unittest import mock

from mcp_server import validation


class ValidateDevelopmentTest(unittest.TestCase):
    def _dev(self, **overrides):
        dev = {"slug": "test-dev", "name": "Test Dev", "location": "Tulum"}
        dev.update(overrides)
        return dev

    def test_valid_development(self):
        dev = self._dev(location="Tulum")
        structured = {
            "price_range": "from 429,000 USD",
            "description": "A nice condo",
            "amenities": ["pool", "gym"],
        }
        with mock.patch("mcp_server.validation.db.get_documents", return_value=[{"id": 1}]):
            result = validation.validate_development(dev, structured)
        self.assertTrue(result["valid"])
        self.assertEqual(result["missing"], [])

    def test_missing_location(self):
        dev = self._dev(location="")
        structured = {"price_range": "from 100k", "description": "x", "amenities": ["pool"]}
        result = validation.validate_development(dev, structured)
        self.assertFalse(result["valid"])
        self.assertIn("location", result["missing"])

    def test_missing_price_and_description(self):
        dev = self._dev(location="Tulum")
        structured = {"price_range": None, "description": None, "amenities": ["pool"]}
        result = validation.validate_development(dev, structured)
        self.assertFalse(result["valid"])
        self.assertIn("price_or_description", result["missing"])

    def test_missing_amenities(self):
        dev = self._dev(location="Tulum")
        structured = {"price_range": "from 100k", "description": "x", "amenities": []}
        result = validation.validate_development(dev, structured)
        self.assertFalse(result["valid"])
        self.assertIn("amenities", result["missing"])

    def test_price_or_description_either_is_enough(self):
        # Only price, no description -> still valid on that check.
        dev = self._dev(location="Tulum")
        structured = {"price_range": "from 100k", "description": None, "amenities": ["pool"]}
        result = validation.validate_development(dev, structured)
        self.assertNotIn("price_or_description", result["missing"])

    def test_has_docs_flag(self):
        dev = self._dev(location="Tulum")
        structured = {"price_range": "x", "description": "x", "amenities": ["pool"]}
        with mock.patch("mcp_server.validation.db.get_documents", return_value=[]):
            result = validation.validate_development(dev, structured)
        self.assertFalse(result["has_docs"])


class SummarizeTest(unittest.TestCase):
    def test_summarize(self):
        results = [
            {"valid": True, "has_docs": True, "missing": []},
            {"valid": False, "has_docs": True, "missing": ["location"]},
            {"valid": False, "has_docs": False, "missing": ["price_or_description", "amenities"]},
        ]
        s = validation.summarize(results)
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["valid"], 1)
        self.assertEqual(s["invalid"], 2)
        self.assertEqual(s["with_docs"], 2)
        self.assertEqual(s["missing_location"], 1)
        self.assertEqual(s["missing_price_or_description"], 1)
        self.assertEqual(s["missing_amenities"], 1)


if __name__ == "__main__":
    unittest.main()
