# -*- coding: utf-8 -*-
"""The Headless `Listings` field map (ADAPTERS.md §3.2 / §3.6).

These cover the cases the checklist names: full facts, missing price, missing
size, a conflicted field, and a price/m² that must not become a unit price.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import wix_service


def _fresh(days=10):
    return {"state": "fresh", "as_of": "2026-11-23", "age_days": days,
            "document": "Prices.pdf", "doc_type": "price_list",
            "reason": "", "verdict_allowed": True, "text": "Prices current."}


def _dev(**over):
    dev = {"slug": "test-dev", "name": "Test Dev", "location": "Playa del Carmen",
           "zone": "Centro", "property_type": "Condo"}
    dev.update(over)
    return dev


def _payload(**structured_over):
    structured = {
        "price_range": "5,000,000 - 6,000,000",
        "currency": "MXN",
        "size_m2_min": 80,
        "size_m2_max": 120,
        "bedrooms_min": 2,
        "bedrooms_max": 3,
        "bathrooms": 2,
        "description": "A development in Playa.",
        "amenities": ["pool", "gym"],
    }
    structured.update(structured_over)
    return {"structured": structured, "size_m2_min": 80, "size_m2_max": 120}


class ListingsFieldMapTest(unittest.TestCase):
    def build(self, dev=None, payload=None, generated=None, freshness=None):
        # The field map is gated on evidence age (§11): a fixture with no dated
        # evidence is an expired listing and correctly drops its price, so these
        # tests state the freshness they are exercising.
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness or _fresh()):
            return wix_service.build_listings_fields(
                dev or _dev(), payload or _payload(), generated_content=generated or {},
            )

    def test_full_facts_map_to_the_typed_schema(self):
        fields = self.build()
        self.assertEqual(fields["title"], "Test Dev")
        self.assertEqual(fields["slug"], "test-dev---playa-del-carmen")
        self.assertEqual(fields["city"], "playa-del-carmen")
        self.assertEqual(fields["currency"], "USD")
        self.assertEqual(fields["pricePeriod"], "total")
        self.assertIsInstance(fields["priceFrom"], float)
        self.assertGreater(fields["priceFrom"], fields["priceTo"] / 2)
        self.assertEqual(fields["bedsFrom"], 2)
        self.assertEqual(fields["bedsTo"], 3)
        self.assertEqual(fields["baths"], 2.0)
        self.assertEqual(fields["builtArea"], 120.0)
        self.assertEqual(fields["propertyTypes"], ["condo"])
        self.assertTrue(fields["published"])

    def test_sale_price_is_converted_not_copied(self):
        fields = self.build()
        self.assertEqual(fields["currency"], "USD")
        # Source is MXN 5,000,000; the collection states USD.
        self.assertLess(fields["priceFrom"], 5_000_000)

    def test_missing_price_marks_on_request(self):
        payload = _payload()
        payload["structured"].pop("price_range")
        fields = self.build(payload=payload)
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)

    def test_missing_size_is_omitted(self):
        payload = _payload()
        for key in ("size_m2_min", "size_m2_max"):
            payload["structured"].pop(key, None)
            payload.pop(key, None)
        fields = self.build(payload=payload)
        self.assertNotIn("builtArea", fields)

    def test_unclassified_listing_defaults_to_presale(self):
        fields = self.build()
        self.assertEqual(fields["saleStatus"], "presale")

    def test_resale_is_preserved_when_stated(self):
        dev = _dev(listing_type="Resale")
        fields = self.build(dev=dev)
        self.assertEqual(fields["saleStatus"], "resale")

    def test_price_per_sqm_never_becomes_a_unit_price(self):
        """ADAPTERS.md §1.3: a sampled estimate is not a unit price."""
        payload = _payload()
        payload["structured"].pop("price_range")
        payload["price_per_sqm"] = {"currency": "MXN", "values": {"2 Bedroom": 60000}}
        fields = self.build(payload=payload)
        self.assertNotIn("priceFrom", fields)
        self.assertTrue(fields["priceOnRequest"])

    def test_generated_copy_is_used_for_the_body(self):
        fields = self.build(generated={
            "description_html": "<h2>About</h2><p>Written copy.</p>",
            "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
            "meta_description": "Written meta.",
            "intro_html": "<p>Short intro.</p>",
        })
        self.assertIn("Written copy.", fields["description"])
        self.assertIn("Pool", fields["description"])
        self.assertEqual(fields["metaDescription"], "Written meta.")
        self.assertEqual(fields["summary"], "Short intro.")

    def test_empty_values_are_omitted(self):
        payload = {"structured": {}, "size_m2_min": None, "size_m2_max": None}
        fields = self.build(payload=payload)
        for key, value in fields.items():
            self.assertNotIn(value, ("", [], {}), f"{key} should have been omitted")


class InformationNoticeTest(unittest.TestCase):
    """Not-fresh listings carry a bilingual call to action, never a buyer warning."""

    def build(self, state, as_of="2026-06-01"):
        freshness = {"state": state, "as_of": as_of, "text": "", "verdict_allowed": True}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness):
            return wix_service.build_listings_fields(_dev(), _payload(), generated_content={})

    def test_fresh_has_no_notice_and_the_sync_clears_an_old_one(self):
        fields = self.build("fresh")
        self.assertFalse(fields.get("notice"))
        self.assertFalse(fields.get("noticeEs"))
        # Absent from the facts means cleared on the live item, not kept.
        self.assertIn("notice", wix_service._FACT_OWNED_CLEARABLE)
        self.assertIn("priceFrom", wix_service._FACT_OWNED_CLEARABLE)

    def test_stale_keeps_the_price_and_dates_it_in_both_languages(self):
        fields = self.build("stale")
        self.assertIn("priceFrom", fields)
        self.assertIn("2026-06-01", fields["notice"])
        self.assertIn("2026-06-01", fields["noticeEs"])
        # The price detail is the price, not an English sentence on the ES page.
        self.assertNotIn("contact", fields.get("priceNote", "").lower())

    def test_expired_withdraws_the_price_and_asks_for_contact(self):
        fields = self.build("expired", as_of=None)
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)
        self.assertIn("contact us", fields["notice"].lower())
        self.assertIn("contáctanos", fields["noticeEs"].lower())
        self.assertNotIn("warning", fields)
