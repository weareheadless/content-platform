# -*- coding: utf-8 -*-
"""Tests for conservative Webflow-to-MCP coordinate matching."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import import_webflow_locations as importer  # noqa: E402


def _item(name, slug, lat="20.21", lng="-87.46"):
    return {"fieldData": {
        "name": name, "slug": slug, "latitude": lat, "longitude": lng,
    }}


class WebflowLocationMatchTest(unittest.TestCase):
    def test_exact_name_matches_city_suffixed_listing(self):
        dev = {"name": "The Stella", "slug": "the-stella"}
        item, reason = importer._find_item(dev, [_item("The Stella", "the-stella-cozumel")])
        self.assertIsNotNone(item)
        self.assertEqual(reason, "exact-name")

    def test_exact_slug_is_supported(self):
        dev = {"name": "Demo", "slug": "demo"}
        item, reason = importer._find_item(dev, [_item("Different label", "demo-tulum")])
        self.assertIsNotNone(item)
        self.assertEqual(reason, "exact-slug")

    def test_safe_suffix_matches_base_development(self):
        dev = {"name": "Costalina", "slug": "costalina"}
        item, reason = importer._find_item(
            dev, [_item("Costalina Residences", "costalina-residences-playa-del-carmen")]
        )
        self.assertIsNotNone(item)
        self.assertEqual(reason, "safe-suffix")

    def test_safe_beach_suffix_matches_base_development(self):
        dev = {"name": "Distrito Xcalacoco", "slug": "distrito-xcalacoco"}
        item, reason = importer._find_item(
            dev, [_item("Distrito Xcalacoco Beach", "distrito-xcalacoco-beach-playa-del-carmen")]
        )
        self.assertIsNotNone(item)
        self.assertEqual(reason, "safe-suffix")

    def test_safe_suffix_can_be_on_mcp_name(self):
        dev = {"name": "Villas Tamarindos", "slug": "villas-tamarindos"}
        item, reason = importer._find_item(
            dev, [_item("Tamarindos", "tamarindos-bacalar")]
        )
        self.assertIsNotNone(item)
        self.assertEqual(reason, "safe-suffix")

    def test_regional_name_spelling_variant_is_supported(self):
        dev = {"name": "Xpu-Ha Oasis", "slug": "xpu-ha-oasis"}
        item, reason = importer._find_item(
            dev, [_item("Oasis XpuHa", "oasis-xpuha-xpu-ha")]
        )
        self.assertIsNotNone(item)
        self.assertEqual(reason, "exact-variant")

    def test_document_name_can_confirm_listing_variant(self):
        dev = {"name": "Xkaa 2", "slug": "xkaa-2"}
        item, reason = importer._find_item(
            dev,
            [_item("Xkaa Urban Condos", "xkaa-urban-condos-playa-del-carmen")],
            ["XKAA-II-URBAN_CONDOS_brochure.pdf"],
        )
        self.assertIsNotNone(item)
        self.assertEqual(reason, "document-variant")

    def test_location_words_out_of_order_do_not_confirm_document_variant(self):
        dev = {"name": "Torre 10", "slug": "torre-10"}
        item, reason = importer._find_item(
            dev,
            [_item("Punta Playa", "punta-playa-playa-del-carmen")],
            ["UBICACION PLAYA PUNTA ESMERALDA.JPG"],
        )
        self.assertIsNone(item)
        self.assertEqual(reason, "unmatched")

    def test_connector_and_word_order_variant_is_supported(self):
        dev = {"name": "Cosmos by Amari", "slug": "cosmos-by-amari"}
        item, reason = importer._find_item(
            dev, [_item("Amari Cosmos", "amari-cosmos-tulum")]
        )
        self.assertIsNotNone(item)
        self.assertEqual(reason, "exact-variant")

    def test_fuzzy_sibling_match_is_rejected(self):
        dev = {"name": "Amari Cosmos", "slug": "amari-cosmos"}
        item, reason = importer._find_item(dev, [_item("Amari", "amari-tulum")])
        self.assertIsNone(item)
        self.assertEqual(reason, "unmatched")

    def test_unapproved_suffix_sibling_is_rejected(self):
        dev = {"name": "Amari", "slug": "amari"}
        item, reason = importer._find_item(dev, [_item("Amari Cosmos", "amari-cosmos-tulum")])
        self.assertIsNone(item)
        self.assertEqual(reason, "unmatched")

    def test_city_variant_is_not_collapsed_into_same_project(self):
        dev = {"name": "Musa del Carmen", "slug": "musa-del-carmen"}
        item, reason = importer._find_item(
            dev, [_item("Musa del Puerto", "musa-del-puerto-puerto-morelos")]
        )
        self.assertIsNone(item)
        self.assertEqual(reason, "unmatched")

    def test_same_coordinate_variant_tie_is_safe(self):
        dev = {"name": "Retiro Tulum", "slug": "retiro-tulum"}
        items = [
            _item("Retiro Tulum-Villas", "retiro-tulum-villas-tulum"),
            _item("Retiro Tulum-Townhouses", "retiro-tulum-townhouses-tulum"),
        ]
        item, reason = importer._find_item(dev, items)
        self.assertIsNotNone(item)
        self.assertEqual(reason, "safe-suffix")

    def test_ambiguous_exact_names_are_rejected(self):
        dev = {"name": "The Stella", "slug": "the-stella"}
        items = [_item("The Stella", "the-stella-cozumel", lng="-87.46"),
                 _item("The Stella", "the-stella-tulum", lng="-87.47")]
        item, reason = importer._find_item(dev, items)
        self.assertIsNone(item)
        self.assertEqual(reason, "ambiguous")


if __name__ == "__main__":
    unittest.main()
