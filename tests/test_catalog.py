# -*- coding: utf-8 -*-
"""Tests for catalog.build_payload document/image/video split.

A price list / brochure shared as an image (.png/.jpg/.webp) must appear in
the official documents list (not the gallery). Only "other" images are gallery
photos; "other" PDFs are documents.
"""
import unittest
from unittest import mock

from mcp_server import catalog


def _doc(doc_type, name, local_path):
    return {"doc_type": doc_type, "drive_name": name, "local_path": local_path,
            "drive_file_id": name, "size_bytes": 100, "modified_time": "t"}


class BuildPayloadDocSplitTest(unittest.TestCase):
    def _payload(self, docs):
        dev = {"slug": "test-dev", "name": "Test Dev"}
        with mock.patch.object(catalog.db, "get_documents", return_value=docs), \
             mock.patch.object(catalog.db, "get_price_sqm_for_dev", return_value=[]), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            return catalog.build_payload(dev)

    def test_image_price_list_is_document_not_gallery(self):
        """A price list shared as a PNG must appear in primary docs, not the
        gallery (Amanecer case)."""
        docs = [
            _doc("price_list", "Lista Amanecer.png", "/s/amanecer/images/price_list/x.webp"),
            _doc("brochure", "brochure.pdf", "/s/amanecer/docs/brochure/b.pdf"),
            _doc("other", "photo.jpg", "/s/amanecer/images/other/p.webp"),
        ]
        payload = self._payload(docs)
        primary = payload["documents"]["primary"]
        types = [d["type"] for d in primary]
        self.assertIn("price_list", types)
        self.assertIn("brochure", types)
        # The gallery photo is NOT a document.
        self.assertEqual(payload["documents"]["other"], [])
        # The gallery photo IS in the gallery.
        self.assertEqual(len(payload["gallery"]), 1)

    def test_other_pdf_is_document_other_image_is_gallery(self):
        """'other' PDFs are documents; 'other' images are gallery photos."""
        docs = [
            _doc("other", "Mapa.pdf", "/s/amanecer/docs/other/mapa.pdf"),
            _doc("other", "photo.jpg", "/s/amanecer/images/other/p.webp"),
        ]
        payload = self._payload(docs)
        self.assertEqual(len(payload["documents"]["other"]), 1)
        self.assertEqual(payload["documents"]["other"][0]["name"], "Mapa.pdf")
        self.assertEqual(len(payload["gallery"]), 1)
        self.assertEqual(payload["gallery"][0]["name"], "photo.jpg")

    def test_total_documents_excludes_gallery_images(self):
        """stats.total_documents counts documents, not gallery images."""
        docs = [
            _doc("price_list", "Lista.png", "/s/x/images/price_list/l.webp"),
            _doc("other", "photo.jpg", "/s/x/images/other/p.webp"),
        ]
        payload = self._payload(docs)
        self.assertEqual(payload["stats"]["total_documents"], 1)


if __name__ == "__main__":
    unittest.main()