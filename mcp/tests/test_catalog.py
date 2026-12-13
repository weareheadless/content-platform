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

from mcp_server import catalog, facts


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

    def test_resale_gallery_carries_up_to_thirty_curated_photos_for_wix(self):
        docs = [
            {
                **_doc("other", f"photo-{index}.jpg", f"/s/x/images/other/{index}.webp"),
                "mime_type": "image/jpeg", "is_real_estate": 1,
            }
            for index in range(30)
        ]
        with mock.patch.object(catalog.db, "get_documents", return_value=docs), \
             mock.patch.object(catalog.db, "get_price_sqm_for_dev", return_value=[]), \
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
                "doc_type": "brochure",
                "data": {
                    "price_range": "from 319,000 USD", "currency": "USD",
                    "unit_types": "2 Bedrooms (convertible to 3)",
                    "description": "A 118 m² condo with two bedrooms.",
                    "amenities": [], "confidence": 0.9,
                },
            }
            with mock.patch.object(catalog.db, "get_documents", return_value=[doc]), \
                 mock.patch.object(catalog.db, "get_price_sqm_for_dev", return_value=[]), \
                 mock.patch.object(catalog.extract_info, "get_extractions_for_dev", return_value=[extraction]), \
                 mock.patch.object(catalog, "links") as mlinks:
                mlinks.make_document_url.return_value = "https://static.example/brochure.pdf"
                payload = catalog.build_payload(
                    {"slug": "magia-102g", "name": "Magia 102G", "location": "Playa del Carmen"},
                    include_published=False,
                )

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

    def test_hidden_document_extraction_does_not_leak_into_public_structured_facts(self):
        public = {**_doc("brochure", "Public.pdf", "/tmp/public.pdf"),
                  "drive_file_id": "public", "publicly_shareable": 1}
        hidden = {**_doc("brochure", "Internal investor.pdf", "/tmp/internal.pdf"),
                  "drive_file_id": "hidden", "publicly_shareable": 0}
        extractions = [
            {"doc_type": "brochure", "drive_file_id": "public",
             "data": {"unit_types": "5-Bedroom Villa", "size_m2_min": 360,
                      "size_m2_max": 360, "price_range": "from 1,250,000 USD"}},
            {"doc_type": "brochure", "drive_file_id": "hidden",
             "data": {"unit_types": "2 Bedrooms", "size_m2_min": 80,
                      "size_m2_max": 80, "lot_area_m2_min": 500,
                      "lot_area_m2_max": 500, "price_range": "from 900,000 USD"}},
        ]
        with mock.patch.object(catalog.extract_info, "get_extractions_for_dev", return_value=extractions):
            structured = catalog._build_structured("villa", [public, hidden])
        self.assertEqual(structured["price_range"], "from 1,250,000 USD")
        self.assertEqual(structured["unit_types"], "5-Bedroom Villa")
        self.assertEqual(structured["size_m2_min"], 360)
        self.assertIsNone(structured["lot_area_m2_min"])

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
                "data": {
                    "price_range": "from 1,250,000 USD", "currency": "USD",
                    "unit_types": "5-Bedroom Villa", "size_m2_min": 360,
                    "size_m2_max": 360, "lot_area_m2_min": 565.03,
                    "lot_area_m2_max": 565.03, "bedrooms_min": 5,
                    "bedrooms_max": 5, "bathrooms": 5,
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

    def test_dimension_evidence_carries_proved_scope_and_source_hash(self):
        docs = [
            {**_doc("brochure", "Brochure MAIA.pdf", "/s/maia/brochure.pdf"),
             "md5": "hash-brochure", "publicly_shareable": 1},
            {**_doc("brochure", "1-Bedroom-D.png", "/s/maia/1-bedroom-d.png"),
             "md5": "hash-d", "publicly_shareable": 1},
        ]
        extractions = [
            {"drive_file_id": "Brochure MAIA.pdf", "doc_type": "brochure",
             "data": {"unit_types": "Suites, Studios, 1 & 2 Bedrooms",
                      "size_m2_min": 20, "size_m2_max": 148,
                      "size_m2_source_quote": "20 to 148 m2"}},
            {"drive_file_id": "1-Bedroom-D.png", "doc_type": "brochure",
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
        by_name = {item.get("source_document"): item for item in evidence}
        self.assertEqual(by_name["Brochure MAIA.pdf"]["scope"], "development")
        self.assertEqual(by_name["Brochure MAIA.pdf"]["unit_types"],
                         "Suites, Studios, 1 & 2 Bedrooms")
        self.assertEqual(by_name["Brochure MAIA.pdf"]["document_hash"], "hash-brochure")
        self.assertEqual(by_name["1-Bedroom-D.png"]["scope"], "1_bed")
        self.assertEqual(by_name["1-Bedroom-D.png"]["document_hash"], "hash-d")
        # The R1 paired case survives the richer evidence: a studio-range
        # brochure and a one-bedroom sheet are a compatible range, not a conflict.
        typed = facts.typed_facts(structured)
        statuses = {item["field"]: item["status"] for item in typed["conflicts"]}
        self.assertEqual(statuses.get("size_m2_min"), "range")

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
        self.assertEqual(structured["listing_type"], "Resale")
        self.assertTrue(structured["listing_type_evidence"])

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
                "text_path": str(text_path), "publicly_shareable": 1,
            }
            extraction = {
                "doc_type": "technical_specs", "drive_file_id": "unit-specs",
                "data": {
                    "price_range": "from 3,400,000 MXN", "currency": "MXN",
                    "description": "", "unit_types": "1 Bedroom",
                    "size_m2_min": 68, "size_m2_max": 68,
                    "bedrooms_min": 1, "bedrooms_max": 1, "bathrooms": 1,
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
                              "zone": "Region 15", "property_type": "Condo"},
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
    def test_top_level_size_is_the_resolved_view_never_the_sampled_range(self):
        """INV-3: a document range and a sampled range are one resolved view.

        The old code published the sampled 31–59 under an unread document
        70–130. Now both are development-scope observations in one resolver and
        the top-level size is its output, not the sampler's.
        """
        doc = {**_doc("brochure", "Brochure.pdf", "/srv/unit/brochure.pdf"),
               "publicly_shareable": 1}
        extraction = {
            "drive_file_id": "Brochure.pdf", "doc_type": "brochure",
            "data": {"unit_types": "2 & 3 Bedrooms",
                     "size_m2_min": 70, "size_m2_max": 130,
                     "price_range": "from 5,000,000 MXN", "currency": "MXN",
                     "description": "A useful description", "amenities": [],
                     "confidence": 0.9},
        }
        sampled = [{"size_m2_min": 31, "size_m2_max": 59,
                    "source_relevance": "relevant"}]
        with mock.patch.object(catalog.db, "get_documents", return_value=[doc]), \
             mock.patch.object(catalog.db, "get_price_sqm_for_dev", return_value=sampled), \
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
        # The two ranges disagree, so the resolved bound is withheld — never
        # the sampled one.
        self.assertIsNone(payload["size_m2_min"])
        self.assertNotEqual(payload["size_m2_min"], 31)
        self.assertEqual(structured["size_m2_min"],
                         resolved["size_m2_min"])


class TypedPriceSubjectTest(unittest.TestCase):
    """S11: the price is one typed fact about a named subject.

    Measured live defects: `acacia` resolved `from 3,626,405 MXN` and published
    it as an exact asking price; `aak-g01` (one resale unit) published a USD
    figure while its Spanish copy quoted `MXN 2,600,000`.
    """

    def _payload(self, *, slug="typed-price", docs=(), extractions=(),
                 **dev_fields):
        dev = {"slug": slug, "name": dev_fields.pop("name", "Typed Price"),
               "location": "Tulum", "zone": "Region 15",
               "property_type": "Condo", **dev_fields}
        with mock.patch.object(catalog.db, "get_documents",
                               return_value=list(docs)), \
             mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=list(extractions)), \
             mock.patch.object(catalog.db, "get_price_sqm_for_dev",
                               return_value=[]), \
             mock.patch.object(catalog.db, "get_development_sale_class",
                               return_value=None), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            return catalog.build_payload(dev)

    def test_acacia_keeps_its_from_shape(self):
        extras = _doc("price_list", "Lista Acacia.pdf", "/s/acacia/lista.pdf")
        extractions = [{
            "drive_file_id": "Lista Acacia.pdf", "doc_type": "price_list",
            "data": {"price_range": "from 3,626,405 MXN", "currency": "MXN",
                     "unit_types": "1, 2 & 3 Bedroom, Local Mediano"},
        }]
        payload = self._payload(slug="acacia", name="Acacia", docs=[extras],
                                extractions=extractions)
        structured = payload["structured"]
        self.assertEqual(structured["price"]["shape"], "from")
        self.assertEqual(structured["price"]["amount_min"], 3_626_405)
        self.assertEqual(structured["price"]["amount_max"], 3_626_405)
        self.assertEqual(structured["price"]["currency"], "MXN")
        self.assertEqual(structured["price"]["subject_kind"], "development")
        # Backward compatible display string, derived from the fact.
        self.assertEqual(structured["price_range"], "from 3,626,405 MXN")
        self.assertEqual(structured["currency"], "MXN")

    def test_aak_g01_publishes_its_own_units_exact_price(self):
        doc = _doc("technical_specs", "Unit specs.pdf", "/docs/unit.pdf")
        technical = {
            "drive_file_id": "Unit specs.pdf", "doc_type": "technical_specs",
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
            "data": {"price_range": "2,460,092 - 10,436,205 MXN",
                     "currency": "MXN"},
        }]
        structured = self._payload(docs=[doc],
                                   extractions=extractions)["structured"]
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
    adjudicate (docs/listing-pipeline-contract-repair.md §3e).
    """

    def _payload(self, docs=(), extractions=(), **dev_fields):
        dev = {"slug": "op-dev", "name": "Op Dev", "location": "Tulum",
               "zone": "Region 15", "property_type": "Condo", **dev_fields}
        with mock.patch.object(catalog.db, "get_documents",
                               return_value=list(docs)), \
             mock.patch.object(catalog.extract_info, "get_extractions_for_dev",
                               return_value=list(extractions)), \
             mock.patch.object(catalog.db, "get_price_sqm_for_dev",
                               return_value=[]), \
             mock.patch.object(catalog, "links") as mlinks:
            mlinks.make_document_url.side_effect = lambda p, lead_id=None: f"url:{p}"
            return catalog.build_payload(dev)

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

    def test_an_extracted_price_wins_over_the_row(self):
        docs = [{"doc_type": "price_list", "drive_name": "lista.pdf",
                 "drive_file_id": "p1", "local_path": "/s/lista.pdf",
                 "size_bytes": 1, "modified_time": "t"}]
        extractions = [{"drive_file_id": "p1", "doc_type": "price_list",
                        "data": {"price_range": "1,000,000 - 2,000,000 USD",
                                 "currency": "USD"}}]
        payload = self._payload(docs=docs, extractions=extractions,
                                source="manual", price_range="MXN 2,600,000")
        structured = payload["structured"]
        self.assertIn("USD", structured["price_range"])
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
