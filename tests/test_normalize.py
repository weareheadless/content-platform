# -*- coding: utf-8 -*-
"""Tests for mcp_server.normalize (Phase 1 normalization spec)."""
import unittest

from mcp_server import normalize


class CanonicalAmenityTest(unittest.TestCase):
    def test_en_synonyms(self):
        cases = {
            "pool": "pool",
            "swimming pool": "pool",
            "infinity pool": "pool",
            "gym": "gym",
            "fitness center": "gym",
            "spa": "spa",
            "rooftop": "rooftop",
            "roof terrace": "rooftop",
            "beach club": "beach_club",
            "parking": "parking",
            "garage": "parking",
            "security": "security",
            "gated": "security",
            "elevator": "elevator",
            "lift": "elevator",
            "jacuzzi": "jacuzzi",
            "hot tub": "jacuzzi",
            "yoga": "yoga",
            "restaurant": "restaurant",
            "bar": "restaurant",
        }
        for raw, expected in cases.items():
            self.assertEqual(normalize.canonical_amenity(raw), expected, raw)

    def test_es_synonyms(self):
        cases = {
            "alberca": "pool",
            "piscina": "pool",
            "gimnasio": "gym",
            "spa": "spa",
            "azotea": "rooftop",
            "terraza": "rooftop",
            "club de playa": "beach_club",
            "estacionamiento": "parking",
            "parking": "parking",
            "seguridad": "security",
            "vigilancia": "security",
            "elevador": "elevator",
            "jacuzzi": "jacuzzi",
            "yoga": "yoga",
            "restaurante": "restaurant",
            "bar": "restaurant",
        }
        for raw, expected in cases.items():
            self.assertEqual(normalize.canonical_amenity(raw), expected, raw)

    def test_case_insensitive(self):
        self.assertEqual(normalize.canonical_amenity("Swimming Pool"), "pool")
        self.assertEqual(normalize.canonical_amenity("ALBERCA"), "pool")

    def test_unknown_returns_none(self):
        self.assertIsNone(normalize.canonical_amenity("unknown_feature"))
        self.assertIsNone(normalize.canonical_amenity(""))
        self.assertIsNone(normalize.canonical_amenity(None))

    def test_riviera_maya_wellness(self):
        # Temazcal and sauna collapse into the same wellness category.
        self.assertEqual(normalize.canonical_amenity("sauna"), "sauna")
        self.assertEqual(normalize.canonical_amenity("temazcal"), "sauna")
        self.assertEqual(normalize.canonical_amenity("temascal"), "sauna")
        self.assertEqual(normalize.canonical_amenity("steam room"), "sauna")
        self.assertEqual(normalize.canonical_amenity("baño de vapor"), "sauna")

    def test_riviera_maya_cenote(self):
        self.assertEqual(normalize.canonical_amenity("cenote"), "cenote")
        self.assertEqual(normalize.canonical_amenity("cenotes"), "cenote")
        self.assertEqual(normalize.canonical_amenity("natural pool"), "cenote")


class NormalizeAmenitiesTest(unittest.TestCase):
    def test_dedupes_drops_none_preserves_order(self):
        raw = ["pool", "swimming pool", "gym", "unknown", "pool", "gimnasio", "spa"]
        self.assertEqual(normalize.normalize_amenities(raw), ["pool", "gym", "spa"])

    def test_empty(self):
        self.assertEqual(normalize.normalize_amenities([]), [])
        self.assertEqual(normalize.normalize_amenities(None), [])


class ParseDeliveryTest(unittest.TestCase):
    def test_inmediata_ready(self):
        self.assertEqual(normalize.parse_delivery("Inmediata"), (None, "ready"))
        self.assertEqual(normalize.parse_delivery("now"), (None, "ready"))

    def test_month_year_iso_and_status(self):
        # Future date -> under_construction.
        iso, status = normalize.parse_delivery("jun-2027")
        self.assertEqual(iso, "2027-06-01")
        self.assertEqual(status, "under_construction")

        # Past date -> ready.
        iso, status = normalize.parse_delivery("dic-2025")
        self.assertEqual(iso, "2025-12-01")
        self.assertEqual(status, "ready")

    def test_full_date(self):
        iso, status = normalize.parse_delivery("2027-06-01")
        self.assertEqual(iso, "2027-06-01")
        self.assertEqual(status, "under_construction")

        iso, status = normalize.parse_delivery("2026-05-01")
        self.assertEqual(iso, "2026-05-01")
        self.assertEqual(status, "ready")

    def test_empty(self):
        self.assertEqual(normalize.parse_delivery(""), (None, None))
        self.assertEqual(normalize.parse_delivery(None), (None, None))

    def test_no_date_pre_sale(self):
        self.assertEqual(normalize.parse_delivery("Preventa"), (None, "pre_sale"))
        self.assertEqual(normalize.parse_delivery("some text"), (None, "pre_sale"))


class NormalizePriceTest(unittest.TestCase):
    def test_none_currency_defaults_mxn(self):
        self.assertEqual(normalize.normalize_price(1000.0, None), (1000.0, "MXN"))
        self.assertEqual(normalize.normalize_price(1000.0, ""), (1000.0, "MXN"))

    def test_given_mxn_stays(self):
        self.assertEqual(normalize.normalize_price(1000.0, "mxn"), (1000.0, "MXN"))

    def test_given_usd_stays(self):
        self.assertEqual(normalize.normalize_price(1000.0, "USD"), (1000.0, "USD"))

    def test_unsupported_defaults_mxn(self):
        self.assertEqual(normalize.normalize_price(1000.0, "EUR"), (1000.0, "EUR"))
        self.assertEqual(normalize.normalize_price(1000.0, "GBP"), (1000.0, "MXN"))

    def test_none_amount(self):
        self.assertEqual(normalize.normalize_price(None, None), (None, "MXN"))


class ExtractLocationRawTest(unittest.TestCase):
    def test_finds_tulum_region(self):
        self.assertEqual(
            normalize.extract_location_raw("Located in Tulum, Region 10, Quintana Roo"),
            "Tulum, Region 10",
        )

    def test_finds_playa_del_carmen_centro(self):
        self.assertEqual(
            normalize.extract_location_raw("Playa del Carmen, Centro is the heart of the city"),
            "Playa del Carmen, Centro",
        )

    def test_finds_bare_area(self):
        self.assertEqual(normalize.extract_location_raw("A development in Akumal."), "Akumal")

    def test_no_location_returns_none(self):
        self.assertIsNone(normalize.extract_location_raw("No location mentioned here."))
        self.assertIsNone(normalize.extract_location_raw(None))
        self.assertIsNone(normalize.extract_location_raw(""))


if __name__ == "__main__":
    unittest.main()
