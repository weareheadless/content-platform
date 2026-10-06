# -*- coding: utf-8 -*-
"""Tests for catalog.build_payload document/image/video split.

A price list / brochure shared as an image (.png/.jpg/.webp) must appear in
the official documents list (not the gallery). Only "other" images are gallery
photos; "other" PDFs are documents.
"""
import unittest
import tempfile
from unittest import mock
from pathlib import Path

from mcp_server import catalog


def _doc(doc_type, name, local_path):
    return {"doc_type": doc_type, "drive_name": name, "local_path": local_path,
            "drive_file_id": name, "size_bytes": 100, "modified_time": "t"}


class BuildPayloadDocSplitTest(unittest.TestCase):
    def _payload(self, docs, **dev_fields):
        dev = {"slug": "test-dev", "name": "Test Dev", **dev_fields}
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

    def test_construction_images_go_to_updates_not_marketing_gallery(self):
        docs = [
            {**_doc("other", "construction.jpg", "/s/x/images/other/c.webp"),
             "fresh_tag": "construction"},
            _doc("other", "marketing.jpg", "/s/x/images/other/m.webp"),
        ]

        payload = self._payload(docs)

        self.assertEqual([image["name"] for image in payload["gallery"]],
                         ["marketing.jpg"])
        self.assertEqual([image["name"] for image in payload["construction_updates"]],
                         ["construction.jpg"])

    def test_total_documents_excludes_gallery_images(self):
        """stats.total_documents counts documents, not gallery images."""
        docs = [
            _doc("price_list", "Lista.png", "/s/x/images/price_list/l.webp"),
            _doc("other", "photo.jpg", "/s/x/images/other/p.webp"),
        ]
        payload = self._payload(docs)
        self.assertEqual(payload["stats"]["total_documents"], 1)

    def test_video_tour_pdf_is_a_document_but_video_file_is_a_video(self):
        docs = [
            _doc("video_tour", "Tour.pdf", "/s/x/docs/video_tour/tour.pdf"),
            _doc("video_tour", "Tour.mp4", "/s/x/videos/video_tour/tour.mp4"),
        ]
        payload = self._payload(docs)

        self.assertEqual(
            [item["type"] for item in payload["documents"]["secondary"]],
            ["video_tour"],
        )
        self.assertEqual([item["name"] for item in payload["videos"]], ["Tour.mp4"])

    def test_developer_profile_text_contributes_to_fallback_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            text_path = Path(tmp) / "profile.txt"
            text_path.write_text("Developer profile source", encoding="utf-8")
            document = _doc(
                "developer_profile", "Developer CV.pdf", "/s/x/docs/profile.pdf",
            )
            document["text_path"] = str(text_path)
            with mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                                   return_value=[]), \
                 mock.patch.object(
                     catalog.extract_info, "extract_document_facts",
                     return_value={"developer_name": "Namus"},
                 ) as extract_facts:
                structured = catalog._build_structured("test-dev", [document])

        self.assertEqual(structured["developer_name"], "Namus")
        self.assertIn("Developer profile source", extract_facts.call_args.args[0])

    def test_public_payload_does_not_alias_marketer_to_developer(self):
        payload = self._payload(
            [], developer="IN-CAP", marketer="THE AGENCY",
        )
        public_dev = payload["development"]
        self.assertEqual(public_dev["developer"], "IN-CAP")
        self.assertNotIn("marketer", public_dev)


class EffectiveDocumentTypeTest(unittest.TestCase):
    def test_freshest_price_list_ignores_payment_only_sheet(self):
        payment = {
            "doc_type": "price_list", "drive_name": "Descuentos autorizados.pdf",
            "drive_file_id": "payment", "local_path": "/docs/payment.pdf",
            "modified_time": "2026-08-07T21:52:18.000Z",
        }
        actual = {
            "doc_type": "price_list", "drive_name": "Lista de precios.pdf",
            "drive_file_id": "actual", "local_path": "/docs/actual.pdf",
            "modified_time": "2026-07-16T21:52:18.000Z",
        }
        extractions = {
            "payment": {"data": {"financing_plan": "30/70", "price_range": None}},
            "actual": {"data": {"price_range": "3,711,602 - 8,751,329 MXN"}},
        }
        with mock.patch.object(catalog.db, "get_documents", return_value=[payment, actual]), \
             mock.patch.object(
                 catalog.extract_info,
                 "get_extraction",
                 side_effect=lambda _slug, file_id: extractions.get(file_id),
             ):
            result = catalog.freshest_document("bojo-luxury", "price_list")

        self.assertEqual(result["drive_file_id"], "actual")

    def test_structured_data_separates_price_and_financing_sources(self):
        payment = {
            "doc_type": "price_list", "drive_name": "Descuentos autorizados.pdf",
            "drive_file_id": "payment", "local_path": "/docs/payment.pdf",
            "modified_time": "2026-08-07T21:52:18.000Z",
        }
        actual = {
            "doc_type": "price_list", "drive_name": "Lista de precios.pdf",
            "drive_file_id": "actual", "local_path": "/docs/actual.pdf",
            "modified_time": "2026-07-16T21:52:18.000Z",
        }
        extractions = [
            {"doc_type": "price_list", "drive_file_id": "payment",
             "data": {"financing_plan": "30/70", "price_range": None}},
            {"doc_type": "price_list", "drive_file_id": "actual",
             "data": {"price_range": "3,711,602 - 8,751,329 MXN",
                      "currency": "MXN"}},
        ]
        by_id = {item["drive_file_id"]: item for item in extractions}
        with mock.patch.object(
                 catalog.extract_info,
                 "get_extraction",
                 side_effect=lambda _slug, file_id: by_id.get(file_id),
             ), mock.patch.object(
                 catalog.extract_info,
                 "get_extractions_for_dev",
                 return_value=extractions,
             ):
            structured = catalog._build_structured("bojo-luxury", [payment, actual])

        self.assertEqual(structured["price_range"], "3,711,602 - 8,751,329 MXN")
        self.assertEqual(structured["financing_plan"], "30/70")

    def test_structured_data_uses_explicit_technical_spec_amenities(self):
        technical = {
            "doc_type": "technical_specs", "drive_name": "Architectural plan.pdf",
            "drive_file_id": "technical", "local_path": "/docs/plan.pdf",
            "modified_time": "2026-08-07T21:52:18.000Z",
        }
        extractions = [{
            "doc_type": "technical_specs", "drive_file_id": "technical",
            "data": {"amenities": ["pool", "gym"]},
        }]
        with mock.patch.object(
            catalog.extract_info,
            "get_extractions_for_dev",
            return_value=extractions,
        ):
            structured = catalog._build_structured("musa-del-puerto", [technical])

        self.assertEqual(structured["amenities"], ["pool", "gym"])


if __name__ == "__main__":
    unittest.main()
