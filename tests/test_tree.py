# -*- coding: utf-8 -*-
"""Tests for tree.build_tree (compact folder tree builder)."""
import unittest

from mcp_server import tree


def _f(path, mime="application/pdf"):
    return {"path": path, "mimeType": mime}


class BuildTreeTest(unittest.TestCase):
    def test_root_files(self):
        files = [_f("Brochure.pdf"), _f("Price List.pdf")]
        t = tree.build_tree(files)
        self.assertEqual(t["root_file_count"], 2)
        self.assertEqual(len(t["root_files"]), 2)
        self.assertEqual(t["folders"], [])

    def test_single_subfolder(self):
        files = [_f("1.- BROCHURE/KUNE_brochure.pdf")]
        t = tree.build_tree(files)
        self.assertEqual(len(t["folders"]), 1)
        self.assertEqual(t["folders"][0]["name"], "1.- BROCHURE")
        self.assertEqual(t["folders"][0]["file_count"], 1)

    def test_nested_subdevelopment(self):
        files = [
            _f("1.- KUNE - TULUM 101/1.- BROCHURE/KUNE_brochure.pdf"),
            _f("1.- KUNE - TULUM 101/2.- PRICE LIST/KUNE_prices.pdf"),
            _f("2.- SONNI - TULUM/BROCHURE/SONNI_brochure.pdf"),
        ]
        t = tree.build_tree(files)
        self.assertEqual(len(t["folders"]), 2)
        # First folder has 2 descendants.
        self.assertEqual(t["folders"][0]["total_files"], 2)
        self.assertEqual(t["folders"][0]["name"], "1.- KUNE - TULUM 101")

    def test_mixed_root_and_subfolders(self):
        files = [
            _f("Brochure.pdf"),
            _f("1.- KUNE - TULUM 101/1.- BROCHURE/KUNE_brochure.pdf"),
        ]
        t = tree.build_tree(files)
        self.assertEqual(t["root_file_count"], 1)
        self.assertEqual(len(t["folders"]), 1)

    def test_tree_to_text(self):
        files = [
            _f("Brochure.pdf"),
            _f("1.- KUNE - TULUM 101/1.- BROCHURE/KUNE_brochure.pdf"),
        ]
        t = tree.build_tree(files)
        text = tree.tree_to_text(t)
        self.assertIn("Brochure.pdf", text)
        self.assertIn("1.- KUNE - TULUM 101", text)


if __name__ == "__main__":
    unittest.main()
