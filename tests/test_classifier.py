# -*- coding: utf-8 -*-
"""Tests for classifier.select_files_for_download (per-dev download budget)."""
import unittest

from mcp_server import classifier


def _file(name, mime, doc_type):
    return {"name": name, "mimeType": mime, "doc_type": doc_type, "id": name}


class SelectFilesForDownloadTest(unittest.TestCase):
    def test_prioritizes_key_docs(self):
        files = [
            _file("photo1.jpg", "image/jpeg", "other"),
            _file("brochure.pdf", "application/pdf", "brochure"),
            _file("pricelist.pdf", "application/pdf", "price_list"),
            _file("photo2.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        # brochure + price_list come first (priority), then images.
        self.assertEqual(types[0], "brochure")
        self.assertEqual(types[1], "price_list")
        self.assertIn("other", types)  # images are "other"

    def test_respects_max_files(self):
        files = [_file(f"doc{i}.pdf", "application/pdf", "other") for i in range(50)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        self.assertLessEqual(len(sel), 20)

    def test_respects_max_images(self):
        files = [_file(f"img{i}.jpg", "image/jpeg", "other") for i in range(50)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        images = [f for f in sel if f["mimeType"].startswith("image/")]
        self.assertLessEqual(len(images), 12)

    def test_respects_max_other_docs(self):
        files = [_file(f"doc{i}.pdf", "application/pdf", "other") for i in range(50)]
        sel = classifier.select_files_for_download(files, max_files=20, max_images=12, max_other=3)
        other_docs = [f for f in sel if f["doc_type"] == "other" and f["mimeType"] == "application/pdf"]
        self.assertLessEqual(len(other_docs), 3)

    def test_empty(self):
        self.assertEqual(classifier.select_files_for_download([], 20, 12, 3), [])

    def test_key_docs_never_dropped_when_budget_small(self):
        files = [
            _file("brochure.pdf", "application/pdf", "brochure"),
            _file("pricelist.pdf", "application/pdf", "price_list"),
            _file("avail.pdf", "application/pdf", "availability_map"),
            _file("img1.jpg", "image/jpeg", "other"),
        ]
        sel = classifier.select_files_for_download(files, max_files=3, max_images=12, max_other=3)
        types = [f["doc_type"] for f in sel]
        self.assertIn("brochure", types)
        self.assertIn("price_list", types)
        self.assertIn("availability_map", types)


if __name__ == "__main__":
    unittest.main()
