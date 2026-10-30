# -*- coding: utf-8 -*-
"""Tests for the Wix Spanish backfill helpers."""
import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backfill_wix_spanish.py"


def load_script():
    spec = importlib.util.spec_from_file_location("backfill_wix_spanish", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = load_script()


class DevelopmentMatchTest(unittest.TestCase):
    def setUp(self):
        self.index = {
            "petruscondos": ["petrus-condos"],
            "dejavu": ["deja-vu", "dejavu"],
            "tringulo": ["tringulo"],
        }

    def test_exact_normalized_name_links(self):
        slug, reason = backfill.match_development("Petrus Condos", self.index)
        self.assertEqual(slug, "petrus-condos")
        self.assertEqual(reason, "exact name match")

    def test_accents_and_punctuation_are_ignored(self):
        slug, _ = backfill.match_development("Triángulo", self.index)
        self.assertEqual(slug, "tringulo")

    def test_ambiguous_names_are_never_linked(self):
        slug, reason = backfill.match_development("Deja Vu", self.index)
        self.assertIsNone(slug)
        self.assertIn("ambiguous", reason)

    def test_unknown_name_is_not_linked(self):
        slug, reason = backfill.match_development("Casa Cielo", self.index)
        self.assertIsNone(slug)
        self.assertIn("no development", reason)

    def test_item_label_prefers_the_cms_title(self):
        self.assertEqual(
            backfill.item_label({"id": "x", "data": {"title": "Petrus Condos"}}),
            "Petrus Condos",
        )
        self.assertEqual(backfill.item_label({"id": "x", "data": {}}), "x")


if __name__ == "__main__":
    unittest.main()
