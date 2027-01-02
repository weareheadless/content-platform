# -*- coding: utf-8 -*-
"""Regression tests for extract_info token handling.

Guards against the "files rejected" regression:
- `_amenity_aware_text` must bound the input sent to the LLM
  (config.LLM_MAX_INPUT_CHARS). Feeding whole 10MB OCR docs made
  deepseek burn its budget on reasoning -> finish_reason='length'
  -> empty output -> extractions rejected.
- The chain controls output length.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, extract_info, extractor  # noqa: E402


class AmenityAwareTextTest(unittest.TestCase):
    def test_short_text_returns_as_is(self):
        text = "Short brochure with pool and gym."
        self.assertEqual(extract_info._amenity_aware_text(text), text)

    def test_long_text_is_bounded(self):
        long = "A" * 9000
        out = extract_info._amenity_aware_text(long)
        self.assertLessEqual(len(out), config.LLM_MAX_INPUT_CHARS)

    def test_late_amenity_keyword_is_captured(self):
        # Amenity section FAR beyond the prefix — must be pulled in via
        # keyword-window logic so amenities are not lost.
        long = "A" * 3000 + " [AMENITIES] alberca piscina gym jacuzzi rooftop" + "B" * 5000
        out = extract_info._amenity_aware_text(long)
        self.assertLessEqual(len(out), config.LLM_MAX_INPUT_CHARS)
        for kw in ("alberca", "gym", "jacuzzi"):
            self.assertIn(kw, out)

    def test_prefix_always_present(self):
        long = "PRICE LIST AAK from 2,000,000 MXN" + "x" * 9000
        out = extract_info._amenity_aware_text(long)
        self.assertIn("from 2,000,000 MXN", out)

    def test_late_financing_keyword_is_captured(self):
        # 'esquema de pago' / financing section FAR beyond the prefix — must be
        # pulled in via the financing keyword windows, not cut off by the cap.
        long = "A" * 3000 + " ESQUEMA DE PAGO: 20% enganche, 36 mensualidades, saldo en entrega" + "B" * 5000
        out = extract_info._amenity_aware_text(long)
        self.assertLessEqual(len(out), config.LLM_MAX_INPUT_CHARS)
        self.assertIn("enganche", out.lower())
        self.assertIn("mensualidades", out.lower())


class LooksLikeRealTextTest(unittest.TestCase):
    """Heuristic that routes design-heavy/noise brochures to the vision path."""

    def test_rejects_short_or_no_text(self):
        self.assertFalse(extract_info._looks_like_real_text(""))
        self.assertFalse(extract_info._looks_like_real_text("CAMINO A TULUM 3"))

    def test_rejects_repeated_page_header_noise(self):
        # design-heavy brochure whose text layer is just a repeated header
        noise = "CAMINO A TULUM · 1\nCAMINO A TULUM · 2\n" * 8 + \
                "ALDEA ZAMÁ ZONA HOTELERA CENTRO AV. COBÁ PLAYA PESCADORES"
        self.assertFalse(extract_info._looks_like_real_text(noise))

    def test_accepts_real_prose(self):
        prose = ("Peregrina is a 45-unit residential development in Tulum with "
                 "1 and 2 bedroom suites, a pool, gym and rooftop terrace, 400m "
                 "from the beach. Units from 43 to 141 sqm. Delivery 2027.")
        self.assertTrue(extract_info._looks_like_real_text(prose))

    def test_accepts_mixed_brochure_text(self):
        mixed = ("WELCOME TO TULUM. Peregrina offers 1 and 2 bed condos, a "
                 "rooftop pool, gym and spa, 5 minutes from Aldea Zama and the "
                 "beach club. 42 units total, modern architecture.")
        self.assertTrue(extract_info._looks_like_real_text(mixed))

    def test_financing_plan_is_extracted_type(self):
        # financing_plan docs ('esquema de pago') must trigger extraction.
        self.assertIn("financing_plan", extract_info.EXTRACT_TYPES)

    def test_technical_specs_are_extracted_for_document_features(self):
        # Architectural plans can explicitly document shared amenities.
        self.assertIn("technical_specs", extract_info.EXTRACT_TYPES)


class AmenityInterpretationTest(unittest.TestCase):
    def test_rental_pool_is_not_added_when_the_reader_does_not_identify_an_amenity(self):
        text = ("Owners may enroll their apartment in the Rental Pool program. "
                "The management team coordinates guest reservations and rental income.")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text(text, encoding="utf-8")
            for response in (None, {"amenities": [], "confidence": 0.9}):
                with self.subTest(response=response), mock.patch.object(
                    extract_info, "_call_llm_json", return_value=response,
                ) as reader:
                    result = extract_info.extract_document_info(
                        "Example", {"doc_type": "brochure", "text_path": str(path)},
                    )
                    reader.assert_called_once()
                    if response is None:
                        self.assertIsNone(result)
                    else:
                        self.assertEqual(result["amenities"], [])


class PriceInterpretationTest(unittest.TestCase):
    def test_reader_abstention_is_not_replaced_with_a_deposit_or_guessed_currency(self):
        text = ("This sheet describes a 68 m² apartment and its reservation terms. "
                "The reservation deposit is $100,000. The asking price is not listed.")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sheet.txt"
            path.write_text(text, encoding="utf-8")
            with mock.patch.object(extract_info, "_call_llm_json", return_value={
                "price_range": None, "currency": "unknown", "confidence": 0.5,
            }) as reader:
                result = extract_info.extract_document_info(
                    "Example", {"doc_type": "price_list", "text_path": str(path)},
                )
        reader.assert_called_once()
        self.assertIsNone(result["price_range"])
        self.assertEqual(result["currency"], "unknown")
        self.assertEqual(result["confidence"], 0.5)


class SourceFactsTest(unittest.TestCase):
    def test_dimension_quote_cannot_join_pages_or_use_a_unit_exponent(self):
        reading = {
            "size_m2_min": 118, "bedrooms_min": 2,
            "dimension_evidence": {
                "size_m2_min": {"quote": "Interior: 118 m2", "scope": "unit"},
                "bedrooms_min": {"quote": "Interior: 118 m2", "scope": "unit"},
            },
        }
        self.assertEqual(
            set(extract_info.verified_dimension_evidence(reading, "Interior: 118 m2")),
            {"size_m2_min"},
        )
        self.assertEqual(
            extract_info.verified_dimension_evidence(reading, "Interior:\f118 m2"), {},
        )

    def test_wide_blank_columns_preserve_dimension_matches_and_quotes(self):
        blank = " " * 256
        text = f"1{blank}column\n2\t-  car{blank}garages\n1,5 - full bathrooms"
        facts = extract_info._document_dimension_facts(text)
        self.assertEqual(facts["garage_spaces"], 2)
        self.assertEqual(facts["garage_spaces_source_quote"], "2 - car garages")
        self.assertEqual(facts["bathrooms"], 1.5)
        self.assertEqual(facts["bathrooms_source_quote"], "1,5 - full bathrooms")
        for phrase in ("3 vehicle garage", "3-cocheras", "3cochera", "3  garage"):
            with self.subTest(phrase=phrase):
                self.assertEqual(extract_info._GARAGE_COUNT_RE.fullmatch(phrase)[1], "3")

    def test_interior_area_extracts_misspelled_square_meters_source_label(self):
        text = "Squre Meters: 68 m2\nUnit Type: 1BR 1 BA"

        facts = extract_info.extract_document_facts(text, "AAK G01")

        self.assertEqual(facts["size_m2_min"], 68)
        self.assertEqual(facts["size_m2_max"], 68)
        self.assertEqual(facts["size_m2_source_quote"], "Squre Meters: 68 m2")

    def test_bathroom_count_extracts_hyphenated_unit_description(self):
        facts = extract_info.extract_document_facts(
            "The unit is a 1-bedroom, 1-bathroom condo with 68 m² interior area.",
            "AAK G01",
        )

        self.assertEqual(facts["bedrooms_min"], 1)
        self.assertEqual(facts["bathrooms"], 1)

    def test_operating_costs_accept_currency_suffix_after_dollar_amount(self):
        facts = extract_info.extract_document_facts(
            "HOA: $2,515 MXN per Month", "AAK G01",
        )

        self.assertEqual(facts["operating_costs"][0]["type"], "hoa_fee")
        self.assertEqual(facts["operating_costs"][0]["amount"], 2515)
        self.assertEqual(facts["operating_costs"][0]["currency"], "MXN")
        self.assertEqual(facts["operating_costs"][0]["period"], "month")
        self.assertIn("$2,515 MXN per Month", facts["operating_costs"][0]["source_quote"])

    def test_classifies_magia_unit_level_sale_as_resale_with_two_source_quotes(self):
        text = (
            "Departamento en Venta en Condominio Magia – Playa del Carmen\n"
            "Precio: $319,000 USD\nConstrucción: 118 m²\n"
            "Unidad lista para uso habitacional, renta vacacional o largo plazo."
        )

        facts = extract_info.extract_document_facts(text, "Magia 102G")

        self.assertEqual(facts["listing_type"], "Resale")
        self.assertEqual(
            facts["listing_type_basis"], "unit_for_sale_ready_for_occupancy",
        )
        self.assertIn(facts["listing_type_source_quote"], text)
        self.assertIn(facts["listing_type_supporting_quote"], text)

    def test_explicit_presale_wins_over_ready_inventory_context(self):
        facts = extract_info.extract_document_facts(
            "Preventa de departamento en Playa del Carmen. Entrega 2028.",
            "Example",
        )

        self.assertEqual(facts["listing_type"], "Presale")
        self.assertEqual(facts["listing_type_basis"], "explicit_presale_term")

    def test_for_sale_without_resale_or_ready_evidence_stays_unclassified(self):
        facts = extract_info.extract_document_facts(
            "Apartment for sale in Playa del Carmen, 2 bedrooms and 2 bathrooms.",
            "Example",
        )

        self.assertIsNone(facts["listing_type"])
        self.assertEqual(
            facts["listing_type_basis"], "insufficient_source_evidence",
        )

    def test_conflicting_explicit_terms_stay_unclassified(self):
        facts = extract_info.extract_document_facts(
            "Resale or presale units available in Playa del Carmen.", "Example",
        )

        self.assertIsNone(facts["listing_type"])
        self.assertTrue(facts["listing_type_conflict"])
        self.assertEqual(
            facts["listing_type_basis"], "conflicting_source_signals",
        )

    def test_normalizes_presale_before_resale_and_reads_a_stated_delivery(self):
        self.assertEqual(extract_info.normalize_listing_type("Pre-sale"), "Presale")
        self.assertEqual(extract_info.normalize_listing_type("Resale"), "Resale")
        # A source that states immediate delivery is describing a completed
        # development, which is its own class — not a presale and not a resale.
        # The old rule deliberately returned None here, which pushed every
        # completed unsold unit into "presale" and lost the distinction.
        self.assertEqual(extract_info.normalize_listing_type("Inmediata"), "ForSale")
        # Delivery is still never *inferred*: a date passing is not a statement.
        self.assertIsNone(extract_info.normalize_listing_type("2026-01-01"))

    def test_narrative_does_not_classify_a_listing(self):
        text = (
            "Departamento en Venta en Condominio Magia. "
            "Unidad lista para uso habitacional. Construction Size: 118 m². "
            "The bright apartment includes bedrooms and bathrooms in Playa del Carmen."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "magia.txt"
            path.write_text(text, encoding="utf-8")
            with mock.patch.object(extract_info, "_call_llm_json", return_value={
                "listing_type": "Presale", "description": "Source summary",
                "amenities": [], "confidence": 0.9,
            }):
                result = extract_info.extract_document_info(
                    "Magia 102G", {"doc_type": "brochure", "text_path": str(path)},
                )

        self.assertNotIn("listing_type", result)

    def test_extracts_developer_total_and_completed_projects(self):
        text = (
            "The 5th project of Namus, one of the market top performers, "
            "features 33 units.\n"
            "With a proven track record, Namus has completed projects:\n"
            "Chukum-Nah\n9 units\n"
            "Kinich-Nah\n9 units\n"
            "Casa Kuro\n10 units\n"
            "Hacienda Wabi\n16 units\n"
            "ENSAMBLE\n33 units\n"
            "With over 7 years of experience."
        )

        facts = extract_info.extract_document_facts(text, "ensamble")

        self.assertEqual(facts["developer_name"], "Namus")
        self.assertEqual(facts["total_units"], 33)
        self.assertIn("33 units", facts["total_units_source"])
        self.assertEqual(
            facts["completed_projects"],
            ["Chukum-Nah", "Kinich-Nah", "Casa Kuro", "Hacienda Wabi"],
        )
        self.assertEqual(facts["developer_experience_years"], 7)

    def test_does_not_use_first_portfolio_unit_count_as_total(self):
        text = "Chukum-Nah\n9 units\nENSAMBLE\n33 units\n"

        facts = extract_info.extract_document_facts(text, "ensamble")

        self.assertEqual(facts["total_units"], 33)

    def test_prompt_does_not_hardcode_example_facts(self):
        self.assertIn('"total_units": null', extract_info.EXTRACT_PROMPT)
        self.assertIn('"developer_experience_years": null', extract_info.EXTRACT_PROMPT)
        self.assertNotIn('"total_units": 33', extract_info.EXTRACT_PROMPT)

    def test_extracts_typed_unit_area_and_convertible_bedroom_bounds(self):
        text = (
            "Construction Size: 118 m² (1,270 sq ft)\n"
            "Bedrooms: 2 (with option for a 3rd)\n"
            "Balcony: 9.8 m²\nStorage: 10 m²"
        )
        facts = extract_info.extract_document_facts(text, "Magia 102G")
        self.assertEqual(facts["size_m2_min"], 118.0)
        self.assertEqual(facts["size_m2_max"], 118.0)
        self.assertEqual(facts["bedrooms_min"], 2)
        self.assertEqual(facts["bedrooms_max"], 3)

    def test_extracts_hyphenated_bedroom_typology(self):
        self.assertEqual(extract_info.bedroom_values("5-Bedroom Villa"), [5])

    def test_extracts_half_bathrooms(self):
        facts = extract_info.extract_document_facts(
            "350 m² built area; 500 m² lot; 5 bedrooms; 4.5 bathrooms.", "Villa",
        )
        self.assertEqual(facts["bathrooms"], 4.5)

    def test_extracts_documented_operating_costs_with_currency_period_and_approximation(self):
        facts = extract_info.extract_document_facts(
            "Approx. operating costs — HOA USD 380/yr · Property tax USD 400/yr · Water USD 50/mo.",
            "Ikebana Villa",
        )
        costs = {item["type"]: item for item in facts["operating_costs"]}
        self.assertEqual(costs["hoa_fee"]["amount"], 380)
        self.assertEqual(costs["hoa_fee"]["currency"], "USD")
        self.assertEqual(costs["hoa_fee"]["period"], "year")
        self.assertTrue(costs["hoa_fee"]["approximate"])
        self.assertEqual(costs["property_tax"]["amount"], 400)
        self.assertTrue(costs["property_tax"]["approximate"])
        self.assertEqual(costs["water"]["period"], "month")
        self.assertTrue(costs["water"]["approximate"])

    def test_numeric_investment_metrics_require_verbatim_source_quotes(self):
        text = "Owner scenario: target rental yield 5.2% based on 40% occupancy."
        items = [
            {"metric": "gross_yield", "value": "5.2%",
             "source_quote": "target rental yield 5.2% based on 40% occupancy"},
            {"metric": "gross_yield", "value": "8%",
             "source_quote": "estimated gross yield 8%"},
        ]
        verified = extract_info._verify_quoted_items(
            items, text, required_keys=("metric", "value"),
        )
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0]["value"], "5.2%")

    def test_broker_only_appendix_costs_are_not_publicly_extracted(self):
        facts = extract_info.extract_document_facts(
            "Approx. operating costs: HOA USD 380/yr.\n"
            "INFORMACION PARA BROKERS (No para Listado)\n"
            "HOA $12,000 MXN mensuales; Comision 6%.",
            "Condominio Magia",
        )
        self.assertEqual(len(facts["operating_costs"]), 1)
        self.assertEqual(facts["operating_costs"][0]["amount"], 380)
        self.assertEqual(facts["operating_costs"][0]["period"], "year")

    def test_does_not_mistake_balcony_or_storage_area_for_interior_surface(self):
        facts = extract_info.extract_document_facts(
            "Private balcony: 9.8 m². Private storage: 10 m².", "Magia",
        )
        self.assertNotIn("size_m2_min", facts)
        self.assertNotIn("size_m2_max", facts)

    def test_converts_only_labeled_built_square_feet_not_lot_area(self):
        facts = extract_info.extract_document_facts(
            "3,875\nF T ² B U I LT\n6,082\nF T ² L O T\n"
            "5 BEDROOMS 5 BATHROOMS", "Villa",
        )
        self.assertAlmostEqual(facts["size_m2_min"], 360.0, places=1)
        self.assertAlmostEqual(facts["size_m2_max"], 360.0, places=1)
        self.assertAlmostEqual(facts["lot_area_m2_min"], 565.04, places=2)
        self.assertAlmostEqual(facts["lot_area_m2_max"], 565.04, places=2)
        self.assertEqual(facts["bathrooms"], 5)

    def test_reader_must_state_and_quote_the_dimension(self):
        text = ("Construction Size: 118 m². Bedrooms: 2 (with option for a 3rd). "
                "Condominio Magia is a condo in Playa del Carmen with a private balcony.")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text(text, encoding="utf-8")
            doc = {"doc_type": "brochure", "text_path": str(path)}
            result = {
                "price_range": "from 319,000 USD", "currency": "USD",
                "unit_types": "2 Bedrooms (convertible to 3)",
                "amenities": [], "confidence": 0.9,
                "size_m2_min": 118, "size_m2_max": 119,
                "dimension_evidence": {
                    "size_m2_min": {"quote": "Construction Size: 118 m²", "scope": "unit"},
                    "size_m2_max": {"quote": "Construction Size: 118 m²", "scope": "unit"},
                },
            }
            with mock.patch.object(extract_info, "_call_llm_json", return_value=result):
                extracted = extract_info.extract_document_info("Magia 102G", doc)
        self.assertEqual(extracted["size_m2_min"], 118.0)
        self.assertIsNone(extracted["size_m2_max"])
        self.assertIsNone(extracted["bedrooms_min"])
        self.assertIsNone(extracted["bedrooms_max"])


class CallLlmJsonBudgetTest(unittest.TestCase):
    def setUp(self):
        # _call_llm_json -> extractor.chat_completion -> llm_chain.chat ->
        # requests.post. Every test here must mock llm_chain.chat; if one
        # doesn't, fail loudly instead of making a live model call.
        # (_call_llm_json swallows Exception, so tearDown asserts the count.)
        self._http_calls = []
        patcher = mock.patch("mcp_server.llm_chain.requests.post",
                             side_effect=self._record_http_call)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _record_http_call(self, *args, **kwargs):
        self._http_calls.append((args, kwargs))
        raise AssertionError("test made a live HTTP call")

    def tearDown(self):
        self.assertEqual(
            self._http_calls, [],
            "test reached requests.post; mock mcp_server.llm_chain.chat instead",
        )

    def test_one_uncapped_read(self):
        response = {"choices": [{"message": {"content": '{}'}}]}
        with mock.patch("mcp_server.llm_chain.chat", return_value=(response, mock.Mock(model="deepseek"))) as chat:
            result = extract_info._call_llm_json("prompt", dev_slug="example")
        self.assertEqual(result["_reader_model"], "deepseek")
        chat.assert_called_once()
        self.assertNotIn("max_tokens", chat.call_args.kwargs["payload"])
        self.assertEqual(chat.call_args.kwargs["dev_slug"], "example")

    def test_literal_backslash_does_not_repair_unsupported_quote(self):
        content = r'{"property_details":[{"kind":"shared","en":"Pool","es":"Alberca","source_quote":"Shared\ pool"}]}'
        response = {"choices": [{"message": {"content": content}}]}
        with mock.patch("mcp_server.llm_chain.chat", return_value=(response, mock.Mock(model="reader"))) as chat:
            result = extract_info._call_llm_json("prompt")
        chat.assert_called_once()
        self.assertEqual(result["property_details"][0]["source_quote"], r"Shared\ pool")
        extract_info._verified_details(result, "Shared pool")
        self.assertEqual(result["property_details"], [])

    def test_brochure_evidence(self):
        from mcp_server import catalog
        quote = "Price: $310,000 USD"
        data = {"resale_ask": {"amount": 310000, "currency": "USD", "source_quote": quote},
                "property_details": [{"kind":"private", "en":"12 m² terrace", "es":"terraza de 12 m²", "source_quote":"terrace"}]}
        extract_info._verified_details(data, quote + " terrace and 12 m² storage")
        self.assertEqual(data["property_details"], [])
        doc = dict(drive_file_id="file", md5="a", modified_time="2026-12-01", doc_type="brochure")
        row = dict(drive_file_id="file", document_hash="a", data=data)
        self.assertEqual(catalog._current_brochure([doc], [row])["data"]["resale_ask"]["amount"], 310000)
        detail = dict(kind="private", en="Terrace", es="Terraza", source_quote="terrace")
        reading = dict(row, doc_type="brochure", data={"property_details": [detail]})
        self.assertEqual(catalog._current_property_details([doc], [reading]), [
            dict(detail, source_id="file", document_hash="a", source_kind="brochure")])
        for change in (dict(is_real_estate=0), dict(publicly_shareable=0), dict(relevance="other")):
            excluded = dict(doc, **change)
            self.assertFalse(catalog._current_brochure([excluded], [row]))
            self.assertFalse(catalog._current_property_details([excluded], [reading]))
        self.assertFalse(catalog._current_brochure([dict(doc, md5="b")], [row]))
        self.assertFalse(catalog._current_brochure([doc, dict(doc, drive_file_id="new", modified_time="2026-12-02")], [row]))
        other = dict(doc, drive_file_id="other", md5="b")
        conflicting = dict(drive_file_id="other", document_hash="b",
                           data={"resale_ask": {"amount": 320000, "currency": "USD"}})
        self.assertFalse(catalog._current_brochure([doc, other], [row, conflicting]))
        data["resale_ask"]["amount"] = 999999
        extract_info._verified_details(data, quote)
        self.assertNotIn("resale_ask", data)
        for line in ("$310,000", "$310,000 MXN"):
            data = {"resale_ask": {"amount": 310000, "currency": "USD", "source_quote": line}}
            extract_info._verified_details(data, line)
            self.assertNotIn("resale_ask", data)

    def test_current_property_details_refreshes_paginated_source_pages_without_mutation(self):
        from mcp_server import catalog

        doc = dict(drive_file_id="fid", md5="a", modified_time="2026-12-01",
                   doc_type="brochure")
        details = [
            dict(kind="shared", en="Pool", es="Alberca", source_quote="Pool",
                 source_pages=[1]),
            dict(kind="shared", en="Elevator lobby", es="Vestíbulo del elevador", source_quote="Elevator lobby",
                 source_pages=[1]),
        ]
        reading = dict(drive_file_id="fid", document_hash="a", doc_type="brochure",
                       data={"property_details": details})
        original_reading = dict(reading, data={"property_details": [dict(item) for item in details]})

        result = catalog._current_property_details(
            [doc], [reading], document_text_by_id={"fid": "\fPool Elevator\flobby Pool"})

        self.assertEqual(result, [
            dict(details[0], source_pages=[2, 3], source_id="fid",
                 document_hash="a", source_kind="brochure"),
        ])
        self.assertEqual(reading, original_reading)
        for proven in (False, True):
            flat = dict(reading, data={"property_details": [dict(
                kind="shared", en="Pool", es="Alberca", source_quote="Pool")]})
            with mock.patch.object(catalog, "_verified_single_page", return_value=proven):
                projected = catalog._current_property_details(
                    [doc], [flat], document_text_by_id={"fid": "Pool"})
            self.assertEqual(projected[0].get("source_pages"), [1] if proven else None)

    def test_partial_export_does_not_number_original_pages(self):
        import hashlib
        import fitz
        from mcp_server import catalog

        with tempfile.TemporaryDirectory() as folder, fitz.open() as pdf:
            path = Path(folder) / "original.pdf"
            pdf.new_page()
            pdf.new_page()
            pdf.new_page().insert_text((72, 72), "Pool")
            path.write_bytes(pdf.tobytes())
            doc = dict(local_path=str(path), md5=hashlib.md5(path.read_bytes()).hexdigest())
            pages = catalog._detail_citation_pages(doc, "Cover\fPool")
            self.assertEqual(extract_info.matching_detail_pages(pages, "Pool"), [3])

    def test_detail_evidence_keeps_page_numbers_and_cannot_bridge_pages(self):
        detail = dict(kind="shared", en="Pool", es="Alberca", source_quote="Shared pool")
        result = {"property_details": [detail, dict(detail, source_quote="plan Shared")],
                  "resale_ask": dict(amount=310000, currency="USD", source_quote="Price: $310,000 USD")}
        extract_info._verified_details(result, "Site plan\fShared pool\fPrice: $310,000 USD\nShared pool")
        self.assertEqual(result["property_details"], [dict(detail, source_pages=[2, 3])])
        self.assertEqual(result["resale_ask"]["source_pages"], [3])


class SingleProviderPathTest(unittest.TestCase):
    """Every call goes through the llm.env chain, whatever vendor a caller names."""

    def test_caller_provider_arguments_are_ignored(self):
        provider = mock.Mock(); provider.name = "commandcode"; provider.model = "deepseek"
        answer = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        with mock.patch("mcp_server.llm_chain.chat", return_value=(answer, provider)) as chat, \
             mock.patch("openai.OpenAI") as m_openai:
            result = extractor.chat_completion(
                [{"role": "user", "content": "prompt"}], model="Qwen/Entrim",
                api_key="dead-key", base_url="https://api.entrim.ai/v1",
                extra_body={"thinking": {"type": "disabled"}})
        self.assertEqual(result, ("ok", "stop"))
        m_openai.assert_not_called()
        self.assertNotIn("thinking", chat.call_args.kwargs["payload"])

    def test_no_provider_answering_is_unanswered(self):
        from mcp_server import llm_chain
        with mock.patch("mcp_server.llm_chain.chat", side_effect=llm_chain.LLMUnavailable("all refused")):
            self.assertEqual(extractor.chat_completion([{"role": "user", "content": "p"}]),
                             (None, extractor.PROVIDER_ERROR))


class VisionFullDocFallbackTest(unittest.TestCase):
    """Image-only PDFs (no usable text) must go to the vision model — the
    "if OCR is not possible, the LLM must do it" path."""

    _VISION_RESULT = {
        "price_range": None, "currency": "unknown", "unit_types": None,
        "amenities": ["pool"], "region": None,
        "description": "vision fallback worked", "delivery": "may-2026",
        "confidence": 0.8,
    }

    def test_short_text_routes_to_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = {
                "doc_type": "brochure",
                "text_path": str(Path(tmp) / "short.txt"),
                "local_path": str(Path(tmp) / "brochure.pdf"),
            }
            Path(tmp, "short.txt").write_text("tiny", encoding="utf-8")
            with mock.patch.object(extract_info, "_vision_full_extraction",
                                   return_value=self._VISION_RESULT) as m:
                result = extract_info.extract_document_info("Test Dev", doc)
        self.assertEqual(result["description"], "vision fallback worked")
        m.assert_called_once_with("Test Dev", doc)

    def test_missing_text_file_routes_to_vision(self):
        doc = {
            "doc_type": "price_list",
            "text_path": str(Path("/nonexistent") / "missing.txt"),
            "local_path": "/tmp/some.pdf",
        }
        with mock.patch.object(extract_info, "_vision_full_extraction",
                               return_value=self._VISION_RESULT) as m:
            extract_info.extract_document_info("Test Dev", doc)
        m.assert_called_once()

    def test_no_text_no_local_pdf_returns_none(self):
        doc = {"doc_type": "brochure", "local_path": None}
        with mock.patch.object(extract_info, "_vision_full_extraction",
                               return_value=None) as m:
            result = extract_info.extract_document_info("Test Dev", doc)
        self.assertIsNone(result)
        m.assert_called_once()

    def test_usable_text_stays_on_text_path(self):
        """A doc WITH real text must NOT go through the vision fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            doc = {
                "doc_type": "brochure",
                "text_path": str(Path(tmp) / "good.txt"),
                "local_path": str(Path(tmp) / "b.pdf"),
            }
            Path(tmp, "good.txt").write_text(
                "A brochure with lots of text about amenities and prices.",
                encoding="utf-8")
            with mock.patch.object(extract_info, "_vision_full_extraction") as m:
                with mock.patch.object(extract_info, "_call_llm_json",
                                       return_value=None):
                    extract_info.extract_document_info("Test Dev", doc)
        m.assert_not_called()

    def test_image_brochure_uses_single_image_vision(self):
        """A brochure stored as an image (.webp) must NOT be sent to pdftoppm —
        it goes straight to the vision model as a single image."""
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "brochure.webp"
            img.write_bytes(b"fake-image-bytes")
            doc = {
                "doc_type": "brochure",
                "text_path": None,
                "local_path": str(img),
            }
            with mock.patch.object(extract_info, "_vision_single_image_extraction",
                                   return_value=self._VISION_RESULT) as m:
                result = extract_info._vision_full_extraction("Test Dev", doc)
        self.assertEqual(result["description"], "vision fallback worked")
        m.assert_called_once_with("Test Dev", img)

    def test_image_brochure_does_not_call_pdftoppm(self):
        """An image brochure must never reach the PDF renderer."""
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "brochure.png"
            img.write_bytes(b"fake-image-bytes")
            doc = {
                "doc_type": "brochure",
                "text_path": None,
                "local_path": str(img),
            }
            with mock.patch.object(extract_info, "_vision_single_image_extraction",
                                   return_value=None) as m, \
                 mock.patch.object(extract_info.extractor,
                                   "render_pdf_contact_sheets") as rcs:
                result = extract_info._vision_full_extraction("Test Dev", doc)
        self.assertIsNone(result)
        m.assert_called_once()
        rcs.assert_not_called()


class MergeVisionBatchTest(unittest.TestCase):
    """Merging multi-batch vision full-doc results.

    The vision provider caps at 4 images/prompt, so a long brochure is split
    into several vision calls. Each returns only what IT sees; _merge_vision_batch
    must union amenities, prefer the first non-empty field, and take max
    confidence.
    """

    def test_first_batch_is_base(self):
        batch = {"amenities": ["pool"], "description": "d", "confidence": 0.7}
        out = extract_info._merge_vision_batch({}, batch)
        self.assertEqual(out, batch)

    def test_unions_amenities_and_max_confidence(self):
        acc = {"amenities": ["pool"], "description": "d1", "confidence": 0.7}
        batch = {"amenities": ["gym", "pool"], "description": None,
                 "confidence": 0.9}
        out = extract_info._merge_vision_batch(acc, batch)
        self.assertEqual(sorted(out["amenities"]), ["gym", "pool"])
        self.assertEqual(out["description"], "d1")  # keep first non-empty
        self.assertEqual(out["confidence"], 0.9)

    def test_takes_later_non_empty_description(self):
        acc = {"amenities": [], "description": None, "confidence": 0.5}
        batch = {"amenities": [], "description": "found later", "confidence": 0.6}
        out = extract_info._merge_vision_batch(acc, batch)
        self.assertEqual(out["description"], "found later")
        self.assertEqual(out["confidence"], 0.6)

    def test_currency_unknown_does_not_win_over_real(self):
        acc = {"currency": "MXN", "amenities": []}
        out = extract_info._merge_vision_batch(acc, {"currency": "unknown"})
        self.assertEqual(out["currency"], "MXN")


if __name__ == "__main__":
    unittest.main()
