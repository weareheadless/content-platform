# -*- coding: utf-8 -*-
"""The sync must not rewrite identity, classification or a frozen price.

Measured 2026-12-02 against the 214 live Susi items, deriving these from the
catalog would have moved 9 URLs, flipped 13 categories, blanked 28 cities and
rewritten 128 prices (`docs/listing-content-architecture.md` §5.6). These tests
pin the fix: on update the adapter keeps what the target holds, and the price only
moves when the source range moved.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import wix_service


def _live(**over):
    data = {
        "slug": "akasha---playa-del-carmen",
        "title": "Akasha",
        "city": "playa-del-carmen",
        "saleStatus": "resale",
        "currency": "USD",
        "priceFrom": 250000.0,
        "priceTo": 300000.0,
        "bedsFrom": 2,
        "baths": 2.0,
    }
    data.update(over)
    return {"id": "live-1", "data": data}


def _fields(**over):
    fields = {
        "title": "Akasha",
        "slug": "akasha---tulum",
        "city": "tulum",
        "saleStatus": "presale",
        "currency": "USD",
        "priceFrom": 237000.0,
        "priceTo": 285000.0,
        "bedsFrom": 2,
        "baths": 2.0,
        "published": True,
    }
    fields.update(over)
    return fields


class IdentityPinTest(unittest.TestCase):
    def test_update_keeps_the_live_slug_and_city(self):
        """The live slug is the URL. A catalog city change must not move it."""
        resolved = wix_service._pinned_identity(_live(), _fields())
        self.assertEqual(resolved["slug"], "akasha---playa-del-carmen")
        self.assertEqual(resolved["city"], "playa-del-carmen")

    def test_update_keeps_the_live_classification(self):
        resolved = wix_service._pinned_identity(_live(), _fields())
        self.assertEqual(resolved["saleStatus"], "resale")

    def test_update_keeps_the_live_currency(self):
        live = _live(currency="MXN")
        resolved = wix_service._pinned_identity(live, _fields(currency="USD"))
        self.assertEqual(resolved["currency"], "MXN")

    def test_create_uses_the_catalog_values(self):
        """No live item: there is nothing to keep, so the catalog is written."""
        resolved = wix_service._pinned_identity(None, _fields())
        self.assertEqual(resolved["slug"], "akasha---tulum")
        self.assertEqual(resolved["city"], "tulum")
        self.assertEqual(resolved["saleStatus"], "presale")

    def test_a_pin_survives_a_catalog_change_when_the_item_is_gone(self):
        resolved = wix_service._pinned_identity(
            None, _fields(),
            pinned={"slug": "akasha---playa-del-carmen", "city": "playa-del-carmen",
                    "sale_status": "resale"},
        )
        self.assertEqual(resolved["slug"], "akasha---playa-del-carmen")
        self.assertEqual(resolved["saleStatus"], "resale")

    def test_the_remote_item_outranks_the_pin(self):
        """The page is what readers see, so it wins over a stored pin."""
        resolved = wix_service._pinned_identity(
            _live(slug="akasha---renamed"), _fields(),
            pinned={"slug": "akasha---playa-del-carmen"},
        )
        self.assertEqual(resolved["slug"], "akasha---renamed")

    def test_pin_values_are_the_storable_subset(self):
        pinned = wix_service._pin_link_values(
            {"slug": "a", "city": "b", "saleStatus": "resale", "currency": "USD"}
        )
        self.assertEqual(
            pinned, {"slug": "a", "city": "b", "sale_status": "resale", "currency": "USD"}
        )


class UnitPriceCurrencyPinTest(unittest.TestCase):
    """A unit's stated asking price decides its currency, not the live item."""

    def _payload(self, subject_kind="development"):
        return {"structured": {
            "subject_kind": subject_kind,
            "price": {"shape": "exact", "currency": "MXN", "amount_min": 2600000,
                      "amount_max": 2600000, "subject_kind": subject_kind,
                      "observed_at": "2026-10-19"},
        }}

    def test_a_unit_price_never_moves_the_row_currency(self):
        # Owner D1 (2026-12-22): a unit's price is converted, the pin stays.
        pin = wix_service._price_currency_pin(
            self._payload("unit"), {"currency": "MXN"})
        self.assertEqual(pin, {})

    def test_a_development_keeps_the_identity_pin(self):
        self.assertEqual(
            wix_service._price_currency_pin(
                self._payload("development"), {"currency": "USD"}),
            {},
        )

    def test_a_legacy_payload_is_a_development(self):
        self.assertEqual(
            wix_service._price_currency_pin({"structured": {}}, {"currency": "USD"}),
            {},
        )

    def test_the_subject_kind_is_read_from_the_payload(self):
        self.assertEqual(
            wix_service._payload_subject_kind(self._payload("unit")), "unit")
        self.assertEqual(
            wix_service._payload_subject_kind({"structured": {}}), "development")


class DiffTest(unittest.TestCase):
    def test_float_noise_is_not_a_change(self):
        self.assertFalse(wix_service._differs(168644.05, 168644.0499))

    def test_a_real_price_move_is_a_change(self):
        self.assertTrue(wix_service._differs(168644.0, 160000.0))

    def test_media_compares_by_content_not_by_object_identity(self):
        live = [{"uri": "wix:image://v1/a/x.webp", "altText": "x", "id": "1", "width": 10}]
        same = [{"uri": "wix:image://v1/a/x.webp", "altText": "x", "id": "2", "width": 99}]
        self.assertFalse(wix_service._differs(live, same))

    def test_a_different_image_is_a_change(self):
        live = [{"uri": "wix:image://v1/a/x.webp", "altText": "x"}]
        other = [{"uri": "wix:image://v1/a/y.webp", "altText": "y"}]
        self.assertTrue(wix_service._differs(live, other))

    def test_absent_and_present_differ(self):
        self.assertTrue(wix_service._differs(None, "value"))
        self.assertFalse(wix_service._differs("same", "same"))


class FieldsHashTest(unittest.TestCase):
    def test_hash_is_stable_across_key_order(self):
        first = wix_service._fields_hash({"a": 1, "b": [1, 2]})
        second = wix_service._fields_hash({"b": [1, 2], "a": 1})
        self.assertEqual(first, second)

    def test_hash_changes_with_content(self):
        self.assertNotEqual(
            wix_service._fields_hash({"priceFrom": 1}),
            wix_service._fields_hash({"priceFrom": 2}),
        )


if __name__ == "__main__":
    unittest.main()


class SaleStatusTest(unittest.TestCase):
    """The three sale classes reach the site as three different states."""

    def _status(self, listing_type=None):
        from mcp_server import catalog, catalog as cat
        dev = {"slug": "x", "name": "X", "location": "Tulum"}
        if listing_type:
            dev["listing_type"] = listing_type
        payload = {"structured": {"listing_type": listing_type} if listing_type else {},
                   "development": {"location": "Tulum"}}
        with mock.patch.object(wix_service, "_city_label", return_value="Tulum", create=True):
            fields = wix_service.build_listings_fields(dev, payload, generated_content={})
        return fields.get("saleStatus")

    def test_unclassified_is_a_presale(self):
        self.assertEqual(self._status(), "presale")

    def test_a_stated_resale_stays_a_resale(self):
        self.assertEqual(self._status("Resale"), "resale")

    def test_a_completed_development_is_for_sale_not_presale(self):
        """Collapsing it into presale is the defect the class exists to fix."""
        self.assertEqual(self._status("ForSale"), "for-sale")

    def test_a_presale_is_not_a_resale(self):
        """`"resale" in "presale"` labelled every presale a resale once."""
        self.assertEqual(self._status("Presale"), "presale")
