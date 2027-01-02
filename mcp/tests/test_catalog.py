# -*- coding: utf-8 -*-
"""Tests for catalog.build_payload document/image/video split.

A price list / brochure shared as an image (.png/.jpg/.webp) must appear in
the official documents list (not the gallery). Only "other" images are gallery
photos; "other" PDFs are documents.
"""
import json
import unittest
import tempfile
from unittest import mock
from pathlib import Path

from mcp_server import catalog, config, db, extract_info, facts, price_sqm


def _doc(doc_type, name, local_path):
    return {"doc_type": doc_type, "drive_name": name, "local_path": local_path,
            "drive_file_id": name, "size_bytes": 100, "modified_time": "t"}


def _range_type(min_price=None, max_price=None, *, size_min=None, size_max=None,
                min_size=None, max_size=None, unit="1 Bedroom",
                units_priced=1):
    """One unit type's printed range inside a price list's stored envelope."""
    return {
        "min_price": min_price, "min_price_unit": unit,
        "min_price_size_m2": min_size, "max_price": max_price,
        "max_price_unit": unit, "max_price_size_m2": max_size,
        "size_min_m2": size_min, "size_max_m2": size_max,
        "units_priced": units_priced,
    }


def _price_sqm_row(*, drive_file_id="lista", drive_name="Lista de precios.pdf",
                   doc_type="price_list", doc_type_override=None,
                   relevance=None, currency="MXN", as_of="2026-12-01",
                   scope=None, types=None, discounts=None, reader=None,
                   created_at="2026-01-05T00:00:00+00:00",
                   modified_time="2026-01-06T00:00:00+00:00",
                   dev_slug="test-dev"):
    """One stored `price_sqm` row, shaped as `db.price_sqm_candidates` returns it.

    The projection (`price_sqm.current_prices`) is the one place that decides
    which stored sheet is current, and it reads candidates through that query.
    A test therefore states what the folder holds by patching that read with
    these rows, and every decision below it stays the real code.
    """
    envelope = {
        "as_of": as_of, "as_of_quote": as_of, "scope": scope,
        "scope_quote": scope, "currency": currency,
        "currency_basis": "printed", "input": "text",
        "discounts": list(discounts or []),
        "types": dict(types or {}),
        "reader": reader or f"text@{price_sqm.PRICE_READER_VERSION}",
    }
    return {
        "dev_slug": dev_slug, "drive_file_id": drive_file_id,
        "currency": currency, "notes": None,
        "type_ranges_json": json.dumps(envelope),
        "size_m2_min": None, "size_m2_max": None,
        "updated_at": modified_time,
        "source_drive_name": drive_name,
        "source_doc_type": doc_type,
        "source_doc_type_override": doc_type_override,
        "source_created_at": created_at,
        "source_modified_time": modified_time,
        "source_relevance": relevance,
    }


def _stored_price_lists(*rows):
    """Patch the storage read underneath `price_sqm.current_prices`."""
    return mock.patch.object(catalog.price_sqm.db, "price_sqm_candidates",
                             return_value=list(rows))


def _dimensions(scope="development", **quotes):
    return {field: {"quote": quote, "scope": scope} for field, quote in quotes.items()}


class BuildPayloadDocSplitTest(unittest.TestCase):
    def _payload(self, docs, price_lists=(), **dev_fields):
        dev = {"slug": "test-dev", "name": "Test Dev", **dev_fields}
        with mock.patch.object(catalog.db, "get_documents", return_value=docs), \
             _stored_price_lists(*price_lists), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            return catalog.build_payload(dev, include_published=False)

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

    def test_candidate_payload_keeps_developer_docs_out_of_listing_media(self):
        docs = [
            {**_doc("other", "developer-photo.jpg", "/s/x/images/other/dev.webp"),
             "relevance": "developer"},
            {**_doc("other", "developer-progress.jpg", "/s/x/images/other/progress.webp"),
             "relevance": "developer", "fresh_tag": "construction"},
            {**_doc("brochure", "developer-brochure.pdf",
                    "/s/x/docs/brochure/dev.pdf"), "relevance": "developer"},
            {**_doc("video_tour", "developer-video.mp4",
                    "/s/x/videos/tour/dev.mp4"), "relevance": "developer"},
            {**_doc("other", "listing-photo.jpg", "/s/x/images/other/listing.webp"),
             "relevance": "listing"},
            {**_doc("other", "legacy-photo.jpg", "/s/x/images/other/legacy.webp"),
             "relevance": None},
        ]
        dev = {"slug": "test-dev", "name": "Test Dev"}
        with mock.patch.object(catalog.db, "get_development", return_value=dev), \
             mock.patch.object(catalog.db, "get_documents", return_value=docs), \
             mock.patch.object(catalog.db, "get_latest_publication_revision",
                               return_value=None), \
             mock.patch.object(catalog, "_extract_basic_info",
                               wraps=catalog._extract_basic_info) as basic_info, \
             _stored_price_lists(), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            payload = catalog.build_candidate_payload("test-dev")

        self.assertEqual(
            [item["name"] for item in payload["gallery"]],
            ["listing-photo.jpg", "legacy-photo.jpg"],
        )
        self.assertEqual(payload["construction_updates"], [])
        self.assertEqual(payload["videos"], [])
        self.assertEqual(payload["documents"]["primary"], [])
        basic_info.assert_called_once_with([])
        secondary = payload["documents"]["secondary"]
        self.assertEqual([item["name"] for item in secondary],
                         ["developer-brochure.pdf"])
        self.assertEqual(secondary[0]["type"], "developer_profile")

    def test_resale_gallery_carries_up_to_thirty_curated_photos_for_wix(self):
        docs = [
            {
                **_doc("other", f"photo-{index}.jpg", f"/s/x/images/other/{index}.webp"),
                "mime_type": "image/jpeg", "is_real_estate": 1,
            }
            for index in range(30)
        ]
        with mock.patch.object(catalog.db, "get_documents", return_value=docs), \
             _stored_price_lists(), \
             mock.patch.object(catalog, "_build_structured", return_value={"listing_type": "Resale"}), \
             mock.patch.object(catalog.classifier, "select_gallery_images",
                               side_effect=lambda images, limit, **_kwargs: images[:limit]) as select, \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda path, lead_id=None: f"url:{path}"
            payload = catalog.build_payload(
                {"slug": "unit", "name": "Unit", "status": "Resale"},
                include_published=False,
            )

        self.assertEqual(select.call_args.kwargs["limit"], 30)
        self.assertEqual(len(payload["gallery"]), 30)

    def test_total_documents_excludes_gallery_images(self):
        """stats.total_documents counts documents, not gallery images."""
        docs = [
            _doc("price_list", "Lista.png", "/s/x/images/price_list/l.webp"),
            _doc("other", "photo.jpg", "/s/x/images/other/p.webp"),
        ]
        payload = self._payload(docs)
        self.assertEqual(payload["stats"]["total_documents"], 1)

    def test_brochure_dimensions_and_convertible_bedrooms_become_typed_payload_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "brochure.txt"
            text_path.write_text(
                "Construction Size: 118 m²\n"
                "Bedrooms: 2 (with option for a 3rd)\n"
                "Bathrooms: 5\n"
                "Balcony: 9.8 m²\nStorage: 10 m²\n"
                "Approx operating costs — HOA USD 380/yr · Property tax USD 400/yr · Water USD 50/mo.",
                encoding="utf-8",
            )
            doc = {
                **_doc("brochure", "Magia brochure.pdf", "/tmp/magia.pdf"),
                "text_path": str(text_path),
                "publicly_shareable": 1,
            }
            extraction = {
                "drive_file_id": doc["drive_file_id"],
                "document_hash": doc["modified_time"],
                "doc_type": "brochure",
                "data": {
                    "price_range": "from 319,000 USD", "currency": "USD",
                    "unit_types": "2 Bedrooms (convertible to 3)",
                    "size_m2_min": 118, "size_m2_max": 118,
                    "bedrooms_min": 2, "bedrooms_max": 3, "bathrooms": 5,
                    "dimension_evidence": _dimensions(
                        "unit", size_m2_min="Construction Size: 118 m²",
                        size_m2_max="Construction Size: 118 m²",
                        bedrooms_min="Bedrooms: 2 (with option for a 3rd)",
                        bedrooms_max="Bedrooms: 2 (with option for a 3rd)",
                        bathrooms="Bathrooms: 5",
                    ),
                    "operating_costs": [
                        {"type": "hoa_fee", "amount": 380, "period": "year", "currency": "USD", "source_quote": "HOA USD 380/yr"},
                        {"type": "property_tax", "amount": 400, "period": "year", "currency": "USD", "source_quote": "Property tax USD 400/yr"},
                        {"type": "water", "amount": 50, "period": "month", "currency": "USD", "source_quote": "Water USD 50/mo."},
                    ],
                    "description": "A 118 m² condo with two bedrooms.",
                    "amenities": [], "confidence": 0.9,
                },
            }
            with mock.patch.object(catalog.db, "get_documents", return_value=[doc]), \
                 _stored_price_lists(), \
                 mock.patch.object(catalog.extract_info, "get_extractions_for_dev", return_value=[extraction]), \
                 mock.patch.object(catalog, "links") as mlinks:
                mlinks.make_document_url.return_value = "https://static.example/brochure.pdf"
                payload = catalog.build_payload(
                    {"slug": "magia-102g", "name": "Magia 102G", "location": "Playa del Carmen",
                     "subject_kind": "unit"},
                    include_published=False,
                )
                wrong_subject = catalog._build_structured(
                    "magia-102g", [doc], dev={"subject_kind": "development"},
                )

        self.assertIsNone(wrong_subject["size_m2_min"])
        self.assertIsNone(wrong_subject["bedrooms_max"])
        self.assertEqual(payload["structured"]["size_m2_min"], 118.0)
        self.assertEqual(payload["structured"]["size_m2_max"], 118.0)
        self.assertEqual(payload["structured"]["bedrooms_min"], 2)
        self.assertEqual(payload["structured"]["bedrooms_max"], 3)
        self.assertEqual(payload["structured"]["bathrooms"], 5)
        self.assertEqual(payload["size_m2_min"], 118.0)
        self.assertEqual(payload["size_m2_max"], 118.0)
        costs = {item["type"]: item for item in payload["structured"]["operating_costs"]}
        self.assertEqual(costs["hoa_fee"]["amount"], 380)
        self.assertEqual(costs["hoa_fee"]["period"], "year")

    def test_a_brochures_price_never_becomes_the_listings_price(self):
        """A brochure states what the folder held, not the current asking price.

        Plan §3: only the newest current price list may state a price, so a
        brochure range is not a price at all — neither the public document's own
        figure nor a hidden internal study's may reach the public facts.
        """
        public = {**_doc("brochure", "Public.pdf", "/tmp/public.pdf"),
                  "drive_file_id": "public", "publicly_shareable": 1}
        hidden = {**_doc("brochure", "Internal investor.pdf", "/tmp/internal.pdf"),
                  "drive_file_id": "hidden", "publicly_shareable": 0}
        extractions = [
            {"doc_type": "brochure", "drive_file_id": "public",
             "document_hash": public["modified_time"],
             "data": {"unit_types": "5-Bedroom Villa", "size_m2_min": 360,
                      "size_m2_max": 360, "price_range": "from 1,250,000 USD"}},
            {"doc_type": "brochure", "drive_file_id": "hidden",
             "document_hash": hidden["modified_time"],
             "data": {"unit_types": "2 Bedrooms", "size_m2_min": 80,
                      "size_m2_max": 80, "lot_area_m2_min": 500,
                      "lot_area_m2_max": 500, "price_range": "from 900,000 USD"}},
        ]
        with mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=extractions), \
             _stored_price_lists():
            structured = catalog._build_structured("villa", [public, hidden])
        self.assertIsNone(structured["price_range"])
        self.assertIsNone(structured["price"]["amount_min"])
        self.assertEqual(structured["unit_types"], "5-Bedroom Villa")
        self.assertIsNone(structured["size_m2_min"])
        self.assertIsNone(structured["lot_area_m2_min"])

    def test_the_current_price_list_states_the_price_brochures_do_not(self):
        """The brochure's range stays descriptive; the stored list is the price."""
        public = {**_doc("brochure", "Public.pdf", "/tmp/public.pdf"),
                  "drive_file_id": "public", "publicly_shareable": 1}
        extractions = [
            {"doc_type": "brochure", "drive_file_id": "public",
             "document_hash": public["modified_time"],
             "data": {"unit_types": "5-Bedroom Villa", "size_m2_min": 360,
                      "size_m2_max": 360, "price_range": "from 1,250,000 USD"}},
        ]
        price_list = _price_sqm_row(
            dev_slug="villa", currency="USD", as_of="2026-11-15",
            types={"villa": _range_type(1_300_000, 1_600_000, size_min=360,
                                        size_max=360, unit="Villa")},
        )
        with mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=extractions), \
             _stored_price_lists(price_list):
            structured = catalog._build_structured("villa", [public])
        self.assertEqual(structured["price_range"], "1,300,000 - 1,600,000 USD")
        self.assertEqual(structured["price"]["source_kind"], "price_list")

    def test_manual_owner_facts_override_but_preserve_document_conflicts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "villa.txt"
            text_path.write_text(
                "Built area: 360 m²\nLot size: 565.03 m²\n"
                "5 bedrooms and 5 bathrooms",
                encoding="utf-8",
            )
            doc = {
                **_doc("brochure", "Villa.pdf", "/tmp/villa.pdf"),
                "text_path": str(text_path), "publicly_shareable": 1,
            }
            extraction = {
                "drive_file_id": doc["drive_file_id"], "doc_type": "brochure",
                "document_hash": doc["modified_time"],
                "data": {
                    "price_range": "from 1,250,000 USD", "currency": "USD",
                    "unit_types": "5-Bedroom Villa", "size_m2_min": 360,
                    "size_m2_max": 360, "lot_area_m2_min": 565.03,
                    "lot_area_m2_max": 565.03, "bedrooms_min": 5,
                    "bedrooms_max": 5, "bathrooms": 5,
                    "dimension_evidence": _dimensions(
                        size_m2_min="Built area: 360 m²", size_m2_max="Built area: 360 m²",
                        lot_area_m2_min="Lot size: 565.03 m²", lot_area_m2_max="Lot size: 565.03 m²",
                        bedrooms_min="5 bedrooms", bedrooms_max="5 bedrooms", bathrooms="5 bathrooms",
                    ),
                    "description": "The villa has 360 m² built area on a 565.03 m² lot, "
                                   "with 5 bedrooms and 5 bathrooms.",
                    "amenities": [], "confidence": 0.9,
                },
            }
            overrides = {
                "size_m2_min": {"value": 350, "source_label": "Owner reference",
                                 "source_quote": "350 m2 built"},
                "size_m2_max": {"value": 350, "source_label": "Owner reference",
                                 "source_quote": "350 m2 built"},
                "lot_area_m2_min": {"value": 500, "source_label": "Owner reference",
                                    "source_quote": "500 m2 land"},
                "lot_area_m2_max": {"value": 500, "source_label": "Owner reference",
                                    "source_quote": "500 m2 land"},
                "bathrooms": {"value": 4.5, "source_label": "Owner reference",
                              "source_quote": "4.5 bathrooms"},
            }
            with mock.patch.object(catalog.extract_info, "get_extractions_for_dev", return_value=[extraction]), \
                 mock.patch.object(catalog.db, "get_development_fact_overrides", return_value=overrides):
                structured = catalog._build_structured("villa", [doc])

        self.assertEqual(structured["size_m2_min"], 350)
        self.assertEqual(structured["lot_area_m2_min"], 500)
        self.assertEqual(structured["bedrooms_min"], 5)
        self.assertEqual(structured["bathrooms"], 4.5)
        conflicts = {item["field"] for item in structured["fact_conflicts"]}
        self.assertIn("size_m2_min", conflicts)
        self.assertIn("lot_area_m2_min", conflicts)
        self.assertIn("bathrooms", conflicts)
        override_sources = [item for item in structured["fact_evidence"]
                            if item.get("source_kind") == "manual_override"]
        self.assertTrue(override_sources)
        quotes = {item["field"]: item.get("source_quote") for item in override_sources}
        self.assertEqual(quotes["size_m2_min"], "350 m2 built")
        self.assertEqual(quotes["lot_area_m2_min"], "500 m2 land")
        self.assertEqual(quotes["bathrooms"], "4.5 bathrooms")
        self.assertIn("350 m² built area", structured["description"])
        self.assertIn("500 m² lot", structured["description"])
        self.assertNotIn("360 m² built area", structured["description"])

    def test_legacy_dimensions_do_not_gain_scope_from_unit_type_labels(self):
        docs = [
            {**_doc("brochure", "Brochure MAIA.pdf", "/s/maia/brochure.pdf"),
             "md5": "hash-brochure", "publicly_shareable": 1},
            {**_doc("brochure", "1-Bedroom-D.png", "/s/maia/1-bedroom-d.png"),
             "md5": "hash-d", "publicly_shareable": 1},
        ]
        extractions = [
            {"drive_file_id": "Brochure MAIA.pdf", "doc_type": "brochure",
             "document_hash": "hash-brochure",
             "data": {"unit_types": "Suites, Studios, 1 & 2 Bedrooms",
                      "size_m2_min": 20, "size_m2_max": 148,
                      "size_m2_source_quote": "20 to 148 m2"}},
            {"drive_file_id": "1-Bedroom-D.png", "doc_type": "brochure",
             "document_hash": "hash-d",
             "data": {"unit_types": "1 Bedroom", "size_m2_min": 36,
                      "size_m2_max": 36, "size_m2_source_quote": "36 m2"}},
        ]
        with mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=extractions), \
             mock.patch.object(catalog.db, "get_development_fact_overrides",
                               return_value={}):
            structured = catalog._build_structured("maia", docs)

        evidence = [item for item in structured["fact_evidence"]
                    if item.get("field") == "size_m2_min"]
        self.assertEqual(evidence, [])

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

    def test_raw_developer_profile_cannot_supply_a_listing_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            text_path = Path(tmp) / "profile.txt"
            text_path.write_text("Developer profile source", encoding="utf-8")
            document = _doc(
                "developer_profile", "Developer CV.pdf", "/s/x/docs/profile.pdf",
            )
            document["text_path"] = str(text_path)
            with mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                                   return_value=[]):
                structured = catalog._build_structured("test-dev", [document])

        self.assertIsNone(structured["developer_name"])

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
        """A payment sheet states terms; only the price list states a price.

        Plan §3: the price comes from the current price list, and a payment-only
        sheet contributes its financing terms and nothing else. The old test fed
        both through one `extract_info` range string.
        """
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
            {"doc_type": "financing_plan", "drive_file_id": "payment",
             "document_hash": payment["modified_time"],
             "data": {"financing_plan": "30/70", "price_range": None}},
            {"doc_type": "price_list", "drive_file_id": "actual",
             "document_hash": actual["modified_time"],
             "data": {"price_range": "3,711,602 - 8,751,329 MXN",
                      "currency": "MXN"}},
        ]
        price_list = _price_sqm_row(
            drive_file_id="actual", dev_slug="bojo-luxury", currency="MXN",
            as_of="2026-07-16",
            types={"1_bed": _range_type(3_711_602, 3_711_602, size_min=90,
                                        size_max=90),
                   "3_bed": _range_type(8_751_329, 8_751_329, size_min=210,
                                        size_max=210)},
        )
        by_id = {item["drive_file_id"]: item for item in extractions}
        with mock.patch.object(
                 catalog.extract_info,
                 "get_extraction",
                 side_effect=lambda _slug, file_id: by_id.get(file_id),
             ), mock.patch.object(
                 catalog.extract_info,
                 "get_extractions_for_dev",
                 return_value=extractions,
             ), _stored_price_lists(price_list):
            structured = catalog._build_structured("bojo-luxury", [payment, actual])

        self.assertEqual(structured["price_range"], "3,711,602 - 8,751,329 MXN")
        self.assertEqual(structured["financing_plan"], "30/70")

    def test_structured_data_uses_explicit_technical_spec_amenities(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "technical-specs.txt"
            text_path.write_text(
                "Unit For Sale: G1 Ground Floor\n"
                "Fully furnished and equipped; turnkey ready.\n",
                encoding="utf-8",
            )
            technical = {
                "doc_type": "technical_specs", "drive_name": "Unit specs.pdf",
                "drive_file_id": "technical", "local_path": "/docs/plan.pdf",
                "text_path": str(text_path), "modified_time": "2026-08-07T21:52:18.000Z",
            }
            extractions = [{
                "doc_type": "technical_specs", "drive_file_id": "technical",
                "document_hash": technical["modified_time"],
                "data": {
                    "amenities": ["pool", "gym"],
                    "description": "A one-bedroom condo with 68 m² of interior space.",
                    "price_range": "from 3,400,000 MXN",
                    "listing_type": "Resale",
                    "listing_type_basis": "unit_for_sale_ready_for_occupancy",
                    "listing_type_source_quote": "Unit For Sale",
                    "listing_type_supporting_quote": "turnkey ready",
                },
            }]
            with mock.patch.object(
                catalog.extract_info,
                "get_extractions_for_dev",
                return_value=extractions,
            ), mock.patch.object(
                # The catalogue is not isolated from these tests: a slug that
                # collides with a real development picks up its stored sale class,
                # which is a *later* reading of the same documents and correctly
                # outranks this fixture. Clear it so the fixture is what is tested.
                catalog.db, "get_development_sale_class", return_value=None,
            ):
                structured = catalog._build_structured("musa-del-puerto", [technical])

        self.assertEqual(structured["amenities"], ["pool", "gym"])
        self.assertEqual(
            structured["description"],
            "A one-bedroom condo with 68 m² of interior space.",
        )
        # A project-wide starting price in technical specifications is not
        # promoted to the current asking price of a particular unit.
        self.assertIsNone(structured["price_range"])
        self.assertIsNone(structured["listing_type"])
        self.assertFalse(structured["listing_type_evidence"])

    def test_empty_technical_description_falls_back_to_typed_source_facts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "unit-specs.txt"
            text_path.write_text(
                "Unit For Sale: G1 Ground Floor\n"
                "The 1-bedroom, 1-bathroom condo offers 68 m² of interior area.\n"
                "Fully furnished and equipped; turnkey ready.\n"
                "HOA: MXN 2,515 per month\n",
                encoding="utf-8",
            )
            technical = {
                "doc_type": "technical_specs", "drive_name": "Unit specs.pdf",
                "drive_file_id": "unit-specs", "local_path": "/docs/unit.pdf",
                "md5": "unit-specs-hash",
                "text_path": str(text_path), "publicly_shareable": 1,
            }
            extraction = {
                "doc_type": "technical_specs", "drive_file_id": "unit-specs",
                "document_hash": technical["md5"],
                "data": {
                    "price_range": "from 3,400,000 MXN", "currency": "MXN",
                    "description": "", "unit_types": "1 Bedroom",
                    "size_m2_min": 68, "size_m2_max": 68,
                    "bedrooms_min": 1, "bedrooms_max": 1, "bathrooms": 1,
                    "dimension_evidence": _dimensions(
                        "unit", size_m2_min="68 m² of interior area",
                        size_m2_max="68 m² of interior area", bedrooms_min="1-bedroom",
                        bedrooms_max="1-bedroom", bathrooms="1-bathroom",
                    ),
                    "total_units": 30, "amenities": ["furnished"],
                    "listing_type": "Resale",
                    "listing_type_basis": "unit_for_sale_ready_for_occupancy",
                    "listing_type_source_quote": "Unit For Sale",
                    "listing_type_supporting_quote": "turnkey ready",
                },
            }
            with mock.patch.object(
                catalog.db, "get_development",
                return_value={"name": "AAK G01", "location": "Tulum",
                              "zone": "Region 15", "property_type": "Condo", "subject_kind": "unit"},
            ), mock.patch.object(
                catalog.extract_info, "get_extractions_for_dev", return_value=[extraction],
            ):
                structured = catalog._build_structured("aak-g01", [technical])

        self.assertIn("1 bedroom and 1 bathroom condo", structured["description"])
        self.assertIn("68 m² of interior space", structured["description"])
        self.assertIn("30 units", structured["description"])
        self.assertIn("Region 15, Tulum", structured["description"])
        self.assertIn("furnished", structured["description"])
        self.assertIsNone(structured["price_range"])


class ResolvedSizeProjectionTest(unittest.TestCase):
    def test_price_sample_does_not_override_or_conflict_with_listing_size(self):
        """A price denominator is not a listing-wide dimension observation."""
        doc = {**_doc("brochure", "Brochure.pdf", "/srv/unit/brochure.pdf"),
               "publicly_shareable": 1}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        text_path = Path(folder.name) / "brochure.txt"
        text_path.write_text("Interior areas 70–130 m²", encoding="utf-8")
        doc["text_path"] = str(text_path)
        extraction = {
            "drive_file_id": "Brochure.pdf", "doc_type": "brochure",
            "document_hash": doc["modified_time"],
            "data": {"unit_types": "2 & 3 Bedrooms",
                     "size_m2_min": 70, "size_m2_max": 130,
                     "dimension_evidence": _dimensions(
                         size_m2_min="Interior areas 70–130 m²",
                         size_m2_max="Interior areas 70–130 m²",
                     ),
                     "price_range": "from 5,000,000 MXN", "currency": "MXN",
                     "description": "A useful description", "amenities": [],
                     "confidence": 0.9},
        }
        # The priced unit sample has a different range from the brochure.
        priced = _price_sqm_row(
            dev_slug="unit",
            types={"2_bed": _range_type(5_000_000, 5_000_000, size_min=31,
                                        size_max=59)},
        )
        with mock.patch.object(catalog.db, "get_documents", return_value=[doc]), \
             _stored_price_lists(priced), \
             mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=[extraction]), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            payload = catalog.build_payload(
                {"slug": "unit", "name": "Unit", "location": "Tulum"},
                include_published=False,
            )

        structured = payload["structured"]
        resolved = facts.resolve_facts(structured)["values"]
        self.assertEqual(payload["size_m2_min"], resolved["size_m2_min"])
        self.assertEqual(payload["size_m2_max"], resolved["size_m2_max"])
        self.assertEqual((payload["size_m2_min"], payload["size_m2_max"]), (70, 130))
        self.assertEqual(structured["size_m2_min"],
                         resolved["size_m2_min"])


class TypedPriceSubjectTest(unittest.TestCase):
    """S11: the price is one typed fact about a named subject.

    Measured live defects: `acacia` served a "from" figure as an exact asking
    price; `aak-g01` (one resale unit) published a USD figure while its Spanish
    copy quoted `MXN 2,600,000`. Plan §3 now decides the price from the newest
    current price list, so these tests state what the folder holds.
    """

    def _payload(self, *, slug="typed-price", docs=(), extractions=(),
                 price_lists=(), **dev_fields):
        dev = {"slug": slug, "name": dev_fields.pop("name", "Typed Price"),
               "location": "Tulum", "zone": "Region 15",
               "property_type": "Condo", **dev_fields}
        with mock.patch.object(catalog.db, "get_documents",
                               return_value=list(docs)), \
             mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=list(extractions)), \
             _stored_price_lists(*price_lists), \
             mock.patch.object(catalog.db, "get_development_sale_class",
                               return_value=None), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            return catalog.build_payload(dev, include_published=False)

    def test_acacia_serves_the_current_lists_own_range(self):
        """The measured defect: a "from" reading published as an asking price.

        The list prints a range, so both ends are the list's own figures; the
        extraction's "from 3,626,405 MXN" is descriptive only and never becomes
        the price.
        """
        extras = _doc("price_list", "Lista Acacia.pdf", "/s/acacia/lista.pdf")
        extractions = [{
            "drive_file_id": "Lista Acacia.pdf", "doc_type": "price_list",
            "document_hash": extras["modified_time"],
            "data": {"price_range": "from 3,626,405 MXN", "currency": "MXN",
                     "unit_types": "1, 2 & 3 Bedroom, Local Mediano"},
        }]
        price_list = _price_sqm_row(
            drive_file_id="Lista Acacia.pdf", dev_slug="acacia",
            as_of="2026-08-12",
            types={"1_bed": _range_type(2_460_052, 2_460_052, size_min=70,
                                        size_max=70),
                   "3_bed": _range_type(10_436_205, 10_436_205, size_min=260,
                                        size_max=260)},
        )
        payload = self._payload(slug="acacia", name="Acacia", docs=[extras],
                                extractions=extractions,
                                price_lists=[price_list])
        structured = payload["structured"]
        self.assertEqual(structured["price"]["shape"], "range")
        self.assertEqual(structured["price"]["amount_min"], 2_460_052)
        self.assertEqual(structured["price"]["amount_max"], 10_436_205)
        self.assertEqual(structured["price"]["currency"], "MXN")
        self.assertEqual(structured["price"]["subject_kind"], "development")
        self.assertEqual(structured["price"]["source_kind"], "price_list")
        # Backward compatible display string, derived from the fact.
        self.assertEqual(structured["price_range"],
                         "2,460,052 - 10,436,205 MXN")
        self.assertEqual(structured["currency"], "MXN")

    def test_aak_g01_publishes_its_own_units_exact_price(self):
        doc = _doc("technical_specs", "Unit specs.pdf", "/docs/unit.pdf")
        technical = {
            "drive_file_id": "Unit specs.pdf", "doc_type": "technical_specs",
            "document_hash": doc["modified_time"],
             "data": {"price_range": "from 3,400,000 MXN", "currency": "MXN",
                     "unit_types": "1 Bedroom"},
        }
        payload = self._payload(
            slug="aak-g01", name="AAK G01", source="manual",
            price_range="MXN 2,600,000",
            last_verified="2026-10-19T14:51:42.744272+00:00",
            subject_kind="unit", parent_slug="aak", unit_code="G01",
            summary="Current G01 unit sale price: MXN 2,600,000",
            docs=[doc], extractions=[technical],
        )
        structured = payload["structured"]
        self.assertEqual(structured["subject_kind"], "unit")
        self.assertEqual(structured["price"]["shape"], "exact")
        self.assertEqual(structured["price"]["subject_kind"], "unit")
        self.assertEqual(structured["price"]["amount_min"], 2_600_000)
        self.assertEqual(structured["price"]["amount_max"], 2_600_000)
        self.assertEqual(structured["price"]["currency"], "MXN")
        # Dated by the operator's own entry, not the project's spec sheet.
        self.assertEqual(structured["price"]["observed_at"], "2026-10-19")
        self.assertEqual(structured["price_range"], "MXN 2,600,000")
        self.assertEqual(payload["development"]["price_range"], "MXN 2,600,000")
        # The project's "from" figure is refused by name, not silently used.
        self.assertEqual(
            [item["reason"] for item in structured["price_rejected"]],
            ["subject_scope_mismatch"],
        )

    def test_a_unit_without_an_operator_price_states_the_project_price_reason(self):
        doc = _doc("technical_specs", "Unit specs.pdf", "/docs/unit.pdf")
        technical = {
            "drive_file_id": "Unit specs.pdf", "doc_type": "technical_specs",
            "document_hash": doc["modified_time"],
            "data": {"price_range": "from 3,400,000 MXN", "currency": "MXN"},
        }
        payload = self._payload(
            slug="aak-g01", name="AAK G01", source="basetotal",
            subject_kind="unit", parent_slug="aak", unit_code="G01",
            docs=[doc], extractions=[technical],
        )
        structured = payload["structured"]
        self.assertIsNone(structured["price_range"])
        self.assertIsNone(structured["price"]["amount_min"])
        self.assertEqual(structured["price"]["shape"], "on_request")
        self.assertIn("project price", structured["price_reason"])
        self.assertIn("no price for this unit", structured["price_reason"])

    def test_the_operator_unit_price_survives_a_project_level_extraction(self):
        docs = [{"doc_type": "price_list", "drive_name": "lista.pdf",
                 "drive_file_id": "p1", "local_path": "/s/lista.pdf",
                 "size_bytes": 1, "modified_time": "2026-11-01T00:00:00.000Z",
                 "publicly_shareable": 1}]
        extractions = [{
            "drive_file_id": "p1", "doc_type": "price_list",
            "document_hash": docs[0]["modified_time"],
            "data": {"price_range": "from 3,400,000 MXN", "currency": "MXN"},
        }]
        payload = self._payload(
            slug="aak-g01", name="AAK G01", source="manual",
            price_range="MXN 2,600,000",
            last_verified="2026-10-19T00:00:00+00:00",
            subject_kind="unit", parent_slug="aak", unit_code="G01",
            docs=docs, extractions=extractions,
        )
        structured = payload["structured"]
        # An extracted price wins over an operator row on a *development*; on a
        # unit the extracted project figure is inadmissible and never wins.
        self.assertEqual(structured["price"]["amount_min"], 2_600_000)
        self.assertEqual(structured["price"]["source_kind"], "operator")

    def test_the_display_string_is_derived_from_the_fact(self):
        doc = _doc("price_list", "Lista.pdf", "/s/lista.pdf")
        extractions = [{
            "drive_file_id": "Lista.pdf", "doc_type": "price_list",
            "document_hash": doc["modified_time"],
            "data": {"price_range": "2,460,092 - 10,436,205 MXN",
                     "currency": "MXN"},
        }]
        price_list = _price_sqm_row(
            drive_file_id="Lista.pdf",
            types={"1_bed": _range_type(2_460_092, 2_460_092, size_min=70,
                                        size_max=70),
                   "3_bed": _range_type(10_436_205, 10_436_205, size_min=260,
                                        size_max=260)},
        )
        structured = self._payload(docs=[doc], extractions=extractions,
                                   price_lists=[price_list])["structured"]
        self.assertEqual(structured["price"]["shape"], "range")
        self.assertEqual(structured["price_range"], "2,460,092 - 10,436,205 MXN")
        # The string is the fact's own rendering: withdrawing the fact
        # withdraws the string with it.
        self.assertEqual(
            catalog.facts.price_display({**structured["price"],
                                         "shape": "on_request"}),
            None,
        )


if __name__ == "__main__":
    unittest.main()


class OperatorPriceTest(unittest.TestCase):
    """A manual row's price is an operator-authored asking price.

    `aak-g01` is one resale unit: the operator recorded `MXN 2,600,000` on the
    development row (with its provenance in `summary`), and no price list
    extraction exists. Composition used to publish the listing as
    price-on-request while the row stated a price, so a review had nothing to
    adjudicate.
    """

    def _payload(self, docs=(), extractions=(), price_lists=(), **dev_fields):
        dev = {"slug": "op-dev", "name": "Op Dev", "location": "Tulum",
               "zone": "Region 15", "property_type": "Condo", **dev_fields}
        with mock.patch.object(catalog.db, "get_documents",
                               return_value=list(docs)), \
             mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=list(extractions)), \
             _stored_price_lists(*price_lists), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            return catalog.build_payload(dev, include_published=False)

    def test_a_manual_rows_price_is_the_operators_asking_price(self):
        payload = self._payload(source="manual", price_range="MXN 2,600,000",
                                summary="Current unit sale price: MXN 2,600,000")
        structured = payload["structured"]
        self.assertEqual(structured["price_range"], "MXN 2,600,000")
        self.assertEqual(structured["currency"], "MXN")
        self.assertEqual(structured["currency_source"], "operator")
        evidence = [e for e in structured["fact_evidence"]
                    if e.get("field") == "price_range"]
        self.assertTrue(evidence)
        self.assertEqual(evidence[0]["source_kind"], "operator")
        self.assertEqual(evidence[0]["source_id"], "op-dev")

    def test_a_manual_rows_price_is_dated_by_the_operators_evidence(self):
        payload = self._payload(
            source="manual", price_range="MXN 2,600,000",
            created_at="2026-10-09T14:29:02+00:00",
            updated_at="2026-12-13T00:22:07+00:00",
        )
        evidence = [e for e in payload["structured"]["fact_evidence"]
                    if e.get("field") == "price_range"]
        self.assertTrue(evidence)
        # The row's write time is not evidence: any job touching the row updates
        # it, which would re-key the review of an unchanged listing.
        self.assertEqual(evidence[0]["observed_at"], "2026-10-09T14:29:02+00:00")

    def test_a_verified_manual_row_is_dated_by_its_verification(self):
        payload = self._payload(
            source="manual", price_range="MXN 2,600,000",
            last_verified="2026-10-19T14:51:42+00:00",
            created_at="2026-10-09T14:29:02+00:00",
            updated_at="2026-12-13T00:22:07+00:00",
        )
        evidence = [e for e in payload["structured"]["fact_evidence"]
                    if e.get("field") == "price_range"]
        self.assertEqual(evidence[0]["observed_at"], "2026-10-19T14:51:42+00:00")

    def test_a_current_price_list_wins_over_the_row(self):
        """The stored list is the price; the row stays the operator's entry.

        The old test fed the price through an `extract_info` range string. Plan
        §3 makes the newest current price list the only price source, so the
        list's own currency is what the listing states — never a preference for
        USD, and never the row's amount when a list is current.
        """
        docs = [{"doc_type": "price_list", "drive_name": "lista.pdf",
                 "drive_file_id": "p1", "local_path": "/s/lista.pdf",
                 "size_bytes": 1, "modified_time": "t",
                 "publicly_shareable": 1}]
        price_list = _price_sqm_row(
            drive_file_id="p1", dev_slug="op-dev", currency="USD",
            as_of="2026-11-01",
            types={"1_bed": _range_type(1_000_000, 1_000_000, size_min=90,
                                        size_max=90),
                   "2_bed": _range_type(2_000_000, 2_000_000, size_min=140,
                                        size_max=140)},
        )
        payload = self._payload(docs=docs, price_lists=[price_list],
                                source="manual", price_range="MXN 2,600,000")
        structured = payload["structured"]
        self.assertEqual(structured["price_range"], "1,000,000 - 2,000,000 USD")
        self.assertEqual(structured["price"]["source_kind"], "price_list")
        self.assertNotEqual(structured["currency_source"], "operator")

    def test_a_non_manual_row_price_is_ignored(self):
        payload = self._payload(source="basetotal", price_range="MXN 9,999,999")
        self.assertIsNone(payload["structured"]["price_range"])

    def test_an_operator_price_without_a_currency_token_is_not_evidence(self):
        payload = self._payload(source="manual", price_range="2,600,000")
        structured = payload["structured"]
        self.assertEqual(structured["price_range"], "2,600,000")
        self.assertEqual(structured["currency_source"], "default")
        self.assertIsNone(structured["currency"])


class StandaloneResaleBrochureTest(unittest.TestCase):
    """A current resale brochure can bind a standalone property as a unit."""

    def _payload(self, *, ask=True, current=True, status="Resale", verdict=None):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "resale-brochure.txt"
            text_path.write_text(
                "Casa independiente en venta\n"
                "Construcción: 142 m²\n"
                "3 recámaras\n"
                "Precio de venta: MXN 4,250,000\n",
                encoding="utf-8",
            )
            doc = {
                **_doc("brochure", "Casa resale.pdf", "/docs/casa-resale.pdf"),
                "modified_time": "2026-12-31T00:00:00Z",
                "md5": "current-brochure" if current else "newer-brochure",
                "text_path": str(text_path),
                "publicly_shareable": 1,
            }
            data = {
                "listing_type": "Resale",
                "listing_type_basis": "unit_for_sale_ready_for_occupancy",
                "listing_type_source_quote": "Casa independiente en venta",
                "size_m2_min": 142,
                "size_m2_max": 142,
                "size_m2_source_quote": "Construcción: 142 m²",
                "bedrooms_min": 3,
                "bedrooms_max": 3,
                "bedrooms_source_quote": "3 recámaras",
                "dimension_evidence": {},
                "property_details": [{
                    "kind": "private",
                    "en": "Detached house",
                    "es": "Casa independiente",
                    "source_quote": "Casa independiente en venta",
                }],
            }
            if ask:
                data["resale_ask"] = {
                    "amount": 4_250_000,
                    "currency": "MXN",
                    "source_quote": "Precio de venta: MXN 4,250,000",
                }
            extraction = {
                "drive_file_id": doc["drive_file_id"],
                "doc_type": "brochure",
                "document_hash": "current-brochure",
                "data": data,
            }
            # This is a stored development row with an operator-confirmed resale
            # status, not a pre-classified unit or a fabricated parent record.
            payload = self._build(doc, extraction, status, verdict)
        return payload

    @staticmethod
    def _build(doc, extraction, status, verdict):
        with mock.patch("mcp_server.freshness.state_for", return_value={"state": "fresh"}), \
             mock.patch.object(catalog.db, "get_documents", return_value=[doc]), \
             mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=[extraction]), \
             mock.patch.object(catalog, "_current_sale_class", return_value=verdict), \
             _stored_price_lists(), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda path, lead_id=None: f"url:{path}"
            return catalog.build_payload(
                {"slug": "standalone-resale", "name": "Casa Resale",
                 "subject_kind": "development", "status": status,
                 "source": "manual"},
                include_published=False,
            )

    def test_current_exact_resale_ask_binds_standalone_listing_as_unit(self):
        payload = self._payload()
        structured = payload["structured"]

        self.assertEqual(structured["subject_kind"], "unit")
        self.assertEqual(structured["listing_type"], "Resale")
        self.assertIsNone(structured.get("parent_slug"))
        self.assertIsNone(structured.get("unit_code"))
        self.assertEqual(structured["size_m2_min"], 142)
        self.assertEqual(structured["size_m2_max"], 142)
        self.assertEqual(structured["bedrooms_min"], 3)
        self.assertEqual(structured["bedrooms_max"], 3)
        self.assertEqual(structured["property_details"][0]["en"], "Detached house")
        self.assertEqual(structured["price"]["subject_kind"], "unit")
        self.assertEqual(structured["price"]["amount_min"], 4_250_000)
        self.assertEqual(structured["price"]["amount_max"], 4_250_000)
        self.assertEqual(structured["price"]["currency"], "MXN")
        self.assertEqual(payload["development"]["subject_kind"], "unit")
        self.assertEqual([a["scope"] for a in payload["typed_facts"]["areas"]], ["unit"])
        self.assertEqual(payload["size_m2_min"], 142)
        self.assertEqual(payload["size_m2_max"], 142)

    def test_current_reader_verdict_needs_no_operator_status(self):
        structured = self._payload(status=None, verdict={
            "sale_class": "resale", "evidence": []})["structured"]
        self.assertEqual(structured["subject_kind"], "unit")
        self.assertEqual(structured["price"]["amount_min"], 4_250_000)
        self.assertEqual(structured["listing_type"], "Resale")

    def test_missing_or_stale_resale_ask_does_not_reuse_legacy_bounds(self):
        for ask, current in ((False, True), (True, False)):
            with self.subTest(ask=ask, current=current):
                payload = self._payload(ask=ask, current=current)
                structured = payload["structured"]

                self.assertEqual(structured["subject_kind"], "development")
                self.assertIsNone(structured["size_m2_min"])
                self.assertIsNone(structured["size_m2_max"])
                self.assertIsNone(structured["bedrooms_min"])
                self.assertIsNone(structured["bedrooms_max"])


class SaleClassPayloadReadTest(unittest.TestCase):
    """Sale-class overlays work for pinned and current payload reads."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(
            config, "CATALOG_DB", Path(self.dir.name) / "catalog.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "sale-class-read", "name": "Sale Class Read",
             "location": "Tulum", "zone": "Region 15",
             "property_type": "Condo"},
            lifecycle_state="active", canonical_source="test",
        )
        mapping = db.add_drive_mapping("sale-class-read", "folder", "url",
                                       mapping_state="verified", is_current=True)
        db.upsert_document({"dev_slug": "sale-class-read", "drive_file_id": "list",
                            "drive_name": "Lista.pdf", "doc_type": "price_list",
                            "md5": "v1", "local_path": "docs/list.pdf"})
        self.evidence = [{"document": "Lista.pdf", "quote": "Listo para entregar",
                          "drive_file_id": "list", "document_hash": "v1",
                          "doc_type": "price_list", "mapping_revision": mapping["revision"]}]
        db.save_development_sale_class(
            "sale-class-read", sale_class="completed", confidence="high",
            reasoning="Delivery is complete", prompt_version="test",
            evidence=self.evidence,
        )
        # Original schema without the additive fact_readings.action column.
        conn = db.get_conn()
        conn.execute("ALTER TABLE fact_readings DROP COLUMN action")
        conn.commit()

    def _insert_publication(self, payload):
        now = "2026-12-08T00:00:00+00:00"
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, generated_payload_json, overrides_json,
                effective_payload_json, validation_json, content_hash, status,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            ("sale-class-read", "mcp", 1, "{}", "{}", json.dumps(payload),
             "{}", "hash", "approved", now, now),
        )
        draft_id = conn.execute(
            "SELECT MAX(id) FROM publication_drafts").fetchone()[0]
        conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash,
                payload_json, status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("sale-class-read", "mcp", draft_id, 1, "hash",
             json.dumps(payload), "succeeded", now),
        )
        conn.commit()

    def test_published_and_current_reads_use_the_sale_class_without_action_column(self):
        published_payload = {
            "development": {"name": "Sale Class Read", "price_history": {}},
            "structured": {"listing_type": "Presale"},
        }
        self._insert_publication(published_payload)
        dev = db.get_development("sale-class-read")

        published = catalog.build_payload(
            dev, include_published=True, require_published=True)
        current = catalog.build_payload(dev, include_published=False)

        for payload in (published, current):
            self.assertEqual(payload["structured"]["listing_type"], "ForSale")
        self.assertEqual(published["structured"]["sale_class"], "completed")
        self.assertEqual(
            published["structured"]["sale_class_evidence"],
            self.evidence,
        )

    def test_changed_source_cannot_override_a_pin_or_supply_fresh_class(self):
        self._insert_publication({"development": {"name": "Sale Class Read"},
                                  "structured": {"listing_type": "Presale"}})
        dev = db.get_development("sale-class-read")
        conn = db.get_conn()
        for change in ("md5='v2'", "md5='v1', relevance='developer'",
                       "relevance='review'", "relevance=NULL, doc_type_override='other'"):
            conn.execute(f"UPDATE documents SET {change} WHERE drive_file_id='list'")
            conn.commit()
            self.assertEqual(catalog.build_payload(dev, include_published=True)
                             ["structured"]["listing_type"], "Presale")
            self.assertIsNone(catalog.build_payload(dev, include_published=False)
                              ["structured"]["listing_type"])

    def test_remapping_or_missing_version_holds_the_stored_verdict(self):
        slug = "sale-class-read"
        db.add_drive_mapping(slug, "new", "url2", mapping_state="verified", is_current=True)
        self.assertIsNone(catalog._current_sale_class(slug))
        db.save_development_sale_class(
            slug, sale_class="completed", confidence="high", reasoning=None,
            prompt_version="legacy", evidence=[{"document": "Lista.pdf",
                                                "quote": "Listo para entregar"}])
        self.assertIsNone(catalog._current_sale_class(slug))
        self.assertEqual(db.get_development_sale_class(slug)["sale_class"], "completed")


class VisionOnlyPropertyDetailsTest(unittest.TestCase):
    def test_build_structured_drops_unverified_vision_property_details(self):
        vision_doc = {
            **_doc("technical_specs", "vision.jpg", "/tmp/vision.jpg"),
            "publicly_shareable": 1,
        }
        valid_doc = {
            **_doc("brochure", "source.pdf", "/tmp/source.pdf"),
            "publicly_shareable": 1,
        }
        quote = {
            "kind": "shared",
            "en": "Pool",
            "es": "Alberca",
            "source_quote": "The shared pool is on the rooftop.",
        }
        extractions = [
            {
                "drive_file_id": "vision.jpg", "doc_type": "technical_specs",
                "document_hash": "t",
                "data": {
                    "listing_type_basis": "unverified_vision_only",
                    "property_details": [dict(quote, en="Gym", es="Gimnasio",
                                              source_quote="Visual estimate: gym")],
                },
            },
            {
                "drive_file_id": "source.pdf", "doc_type": "brochure",
                "document_hash": "t",
                "data": {"property_details": [quote]},
            },
        ]
        with mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=extractions), \
             mock.patch.object(catalog.db, "get_development_fact_overrides", return_value={}), \
             _stored_price_lists():
            structured = catalog._build_structured(
                "dev", [vision_doc, valid_doc], {"slug": "dev", "name": "Dev"}
            )

        self.assertEqual([detail["source_id"] for detail in structured["property_details"]],
                         ["source.pdf"])
        self.assertIn(
            {"document_id": "vision.jpg", "name": "vision.jpg",
             "gap": "unverified_vision_only",
             "detail": "the image reading needs independent source evidence"},
            structured["evidence_gaps"],
        )


class DeveloperRoleCandidateEvidenceTest(unittest.TestCase):
    """Developer-role portfolio material cannot become facts about this listing."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch_db = mock.patch.object(
            config, "CATALOG_DB", Path(self.dir.name) / "catalog.db")
        patch_db.start()
        self.addCleanup(patch_db.stop)
        patch_data = mock.patch.object(config, "DATA_DIR", Path(self.dir.name))
        patch_data.start()
        self.addCleanup(patch_data.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "developer-role-candidate"
        db.insert_development(
            {"slug": self.slug, "name": "Developer Role Candidate",
             "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(self.slug, {"data_state": "current"})

    def _source(self, file_id, relevance, text, data):
        text_path = Path(self.dir.name) / f"{file_id}.txt"
        text_path.write_text(text, encoding="utf-8")
        db.upsert_document({
            "dev_slug": self.slug, "drive_file_id": file_id,
            "drive_name": f"{file_id}.pdf", "doc_type": "brochure",
            "md5": f"hash-{file_id}", "modified_time": f"2027-01-0{file_id[-1]}",
            "local_path": f"docs/{file_id}.pdf", "text_path": str(text_path),
            "text_chars": len(text),
        })
        db.get_conn().execute(
            "UPDATE documents SET relevance=? WHERE dev_slug=? AND drive_file_id=?",
            (relevance, self.slug, file_id),
        )
        db.get_conn().commit()
        extract_info.store_extraction(
            self.slug, file_id, "brochure", data, "fake-catalog-test")

    def test_candidate_excludes_developer_portfolio_listing_facts_but_keeps_company_facts(self):
        developer_details = {
            "kind": "amenity", "en": "Portfolio Pool", "es": "Alberca de portafolio",
            "source_quote": "Portfolio property has a pool.",
        }
        self._source(
            "d1", "developer",
            "Portfolio property has 120 units, 85 m2, 2 bedrooms, 2 bathrooms, "
            "1 garage, pool, and starts at MXN 3,000,000.",
            {
                "description": "Portfolio property narrative.",
                "price_range": "MXN 3,000,000",
                "currency": "MXN",
                "unit_types": "2 Bedroom",
                "total_units": 120,
                "developer_name": "Sample Development Co.",
                "developer_experience_years": 25,
                "completed_projects": ["Portfolio Property"],
                "amenities": ["Portfolio Pool"],
                "size_m2_min": 85,
                "size_m2_max": 85,
                "bedrooms_min": 2,
                "bedrooms_max": 2,
                "bathrooms": 2,
                "garage_spaces": 1,
                "property_details": [developer_details],
            },
        )
        self._source(
            "l2", "listing",
            "Current listing has 3 bedrooms, 3 bathrooms, 2 garages, and 140 m2.",
            {
                "description": "Current listing narrative.",
                "unit_types": "3 Bedroom",
                "amenities": ["Listing Garden"],
                "size_m2_min": 140,
                "size_m2_max": 140,
                "bedrooms_min": 3,
                "bedrooms_max": 3,
                "bathrooms": 3,
                "garage_spaces": 2,
                "dimension_evidence": _dimensions(
                    size_m2_min="140 m2", size_m2_max="140 m2", bedrooms_min="3 bedrooms",
                    bedrooms_max="3 bedrooms", bathrooms="3 bathrooms", garage_spaces="2 garages",
                ),
                "property_details": [{
                    "kind": "amenity", "en": "Listing Garden", "es": "Jardín",
                    "source_quote": "The current listing includes a garden.",
                }],
            },
        )
        listing_details = {
            "kind": "amenity", "en": "Listing Garden", "es": "Jardín",
            "source_quote": "The current listing includes a garden.",
        }

        payload = catalog.build_candidate_payload(self.slug)
        structured = payload["structured"]

        self.assertEqual(structured["size_m2_min"], 140)
        self.assertEqual(structured["bedrooms_min"], 3)
        self.assertEqual(structured["bathrooms"], 3)
        self.assertEqual(structured["garage_spaces"], 2)
        self.assertEqual(structured["unit_types"], "3 Bedroom")
        self.assertEqual(structured["description"], "Current listing narrative.")
        self.assertEqual(structured["amenities"], ["Listing Garden"])
        self.assertIsNone(structured["total_units"])
        self.assertIsNone(structured["price_range"])
        self.assertEqual(structured["property_details"], [dict(
            listing_details, source_id="l2", document_hash="hash-l2",
            source_kind="brochure",
        )])
        self.assertNotIn("d1", {
            item.get("source_id") for item in structured["fact_evidence"]
        })
        self.assertEqual(structured["developer_name"], "Sample Development Co.")
        self.assertEqual(structured["developer_experience_years"], 25)
        self.assertEqual(structured["completed_projects"], ["Portfolio Property"])
        self.assertEqual(structured["sources"], ["brochure"])

        extract_info.store_extraction(
            self.slug, "d1", "brochure",
            {"developer_name": "Unverified Co.", "completed_projects": ["Unverified Project"],
             "listing_type_basis": "unverified_vision_only"},
            "fake-catalog-test",
        )
        structured = catalog.build_candidate_payload(self.slug)["structured"]
        self.assertNotEqual(structured["developer_name"], "Unverified Co.")
        self.assertNotIn("Unverified Project", structured["completed_projects"])
