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


class ParsePriceRangeTest(unittest.TestCase):
    def test_from_usd(self):
        p = normalize.parse_price_range("from 429,000 USD")
        self.assertEqual(p["min"], 429000.0)
        self.assertEqual(p["max"], 429000.0)
        self.assertEqual(p["currency"], "USD")
        self.assertTrue(p["has_price"])

    def test_range_mxn(self):
        p = normalize.parse_price_range("2,000,000 - 2,500,000 MXN")
        self.assertEqual(p["min"], 2000000.0)
        self.assertEqual(p["max"], 2500000.0)
        self.assertEqual(p["currency"], "MXN")

    def test_range_no_currency_defaults_mxn(self):
        p = normalize.parse_price_range("450,000 - 1,200,000")
        self.assertEqual(p["min"], 450000.0)
        self.assertEqual(p["max"], 1200000.0)
        self.assertEqual(p["currency"], "MXN")

    def test_bare_dollar_heuristic(self):
        # Small price with bare $ -> USD.
        p = normalize.parse_price_range("from $450,000")
        self.assertEqual(p["currency"], "USD")
        # Large price with bare $ -> MXN (heuristic).
        p = normalize.parse_price_range("from $4,500,000")
        self.assertEqual(p["currency"], "MXN")

    def test_pesos_token(self):
        p = normalize.parse_price_range("desde 3,500,000 pesos")
        self.assertEqual(p["min"], 3500000.0)
        self.assertEqual(p["currency"], "MXN")

    def test_usd_prefix(self):
        p = normalize.parse_price_range("USD 750,000")
        self.assertEqual(p["min"], 750000.0)
        self.assertEqual(p["currency"], "USD")

    def test_million_shorthand(self):
        p = normalize.parse_price_range("1.5M - 2.2M")
        self.assertEqual(p["min"], 1500000.0)
        self.assertEqual(p["max"], 2200000.0)

    def test_no_price(self):
        p = normalize.parse_price_range("price on request")
        self.assertFalse(p["has_price"])
        self.assertIsNone(p["min"])
        self.assertIsNone(p["max"])

    def test_empty_and_none(self):
        for c in (None, ""):
            p = normalize.parse_price_range(c)
            self.assertFalse(p["has_price"])
            self.assertIsNone(p["min"])
            self.assertIsNone(p["max"])

    def test_ignores_years(self):
        # A year like 2026 should not be treated as a price.
        p = normalize.parse_price_range("Delivery 2026, from 429,000 USD")
        self.assertEqual(p["min"], 429000.0)
        self.assertEqual(p["max"], 429000.0)

    def test_explicit_currency_flag(self):
        # Explicit currency tokens -> currency_explicit True.
        for c in ["from 429,000 USD", "2,000,000 - 2,500,000 MXN",
                  "desde 3,500,000 pesos", "USD 750,000", "from 1.5 million USD"]:
            p = normalize.parse_price_range(c)
            self.assertTrue(p["currency_explicit"], c)

    def test_ambiguous_currency_flag(self):
        # No explicit currency token -> currency_explicit False (caller should
        # defer to the LLM's context-derived currency field).
        for c in ["450,000 - 1,200,000", "from $450,000", "1.5M - 2.2M",
                  "from 2,150,000 to 3,300,000"]:
            p = normalize.parse_price_range(c)
            self.assertFalse(p["currency_explicit"], c)

    def test_ambiguous_defaults_mxn(self):
        # Ambiguous string with no currency -> MXN default, not explicit.
        p = normalize.parse_price_range("450,000 - 1,200,000")
        self.assertEqual(p["currency"], "MXN")
        self.assertFalse(p["currency_explicit"])


class AmenityLabelsTest(unittest.TestCase):
    def test_keys_become_fixed_labels_in_both_languages(self):
        self.assertEqual(normalize.amenity_labels(["pool", "Swimming pool", "gym", "nope"]),
                         (["Pool", "Gym"], ["Alberca", "Gimnasio"]))

    def test_every_canonical_amenity_has_a_label(self):
        self.assertEqual(set(normalize.AMENITY_SYNONYMS) - set(normalize.AMENITY_LABELS), set())


if __name__ == "__main__":
    unittest.main()
