"""MCP-source adapter and legacy Wix copy workflow tests."""
import unittest
from unittest import mock

from mcp_server import wix_content, wix_writer


class WixSourceHashTest(unittest.TestCase):
    def test_a_changed_resolved_size_changes_the_generated_copy_hash(self):
        """The copy/cache key reads the resolved value (INV-3)."""
        dev = {"slug": "unit", "name": "Unit", "location": "Tulum", "zone": "Region 15"}
        base = {
            "structured": {"size_m2_min": 70, "size_m2_max": 130,
                           "description": "A useful description"},
            "size_m2_min": 70, "size_m2_max": 130,
        }
        changed = {
            "structured": {"size_m2_min": 31, "size_m2_max": 59,
                           "description": "A useful description"},
            "size_m2_min": 31, "size_m2_max": 59,
        }
        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content.db, "get_webflow_link", return_value={}):
            first = wix_content._source_hash(dev, base)
            second = wix_content._source_hash(dev, changed)
        self.assertNotEqual(first, second)


class WixLegacySourceAdapterTest(unittest.TestCase):
    def test_adapter_maps_mcp_catalog_to_legacy_inputs_and_excludes_private_documents(self):
        dev = {
            "slug": "magia-102g", "name": "Magia 102G",
            "location": "Playa del Carmen", "zone": "Gonzalo Guerrero",
            "property_type": "Condo", "status": "Resale",
        }
        payload = {
            "development": {"location": "Playa del Carmen", "zone": "Gonzalo Guerrero"},
            "structured": {
                "description": "118 m², two bedrooms convertible to three.",
                "unit_types": "2 Bedrooms (convertible to 3)",
                "price_range": "from 319,000 USD",
                "amenities": ["pool", "gym", "parking"],
            },
            "price_per_sqm": {"values": {"price_2_bed": 319000}},
            "size_m2_min": 118, "size_m2_max": 118,
            "gallery": [{"name": "pool.jpg", "url": "https://img.example/pool.jpg", "caption": "Pool"}],
        }
        documents = [
            {"drive_name": "Brochure.pdf", "doc_type": "brochure", "publicly_shareable": 1,
             "text_path": "/tmp/public-brochure.txt", "modified_time": "2026-01-01"},
            {"drive_name": "Predial.pdf", "doc_type": "other", "publicly_shareable": 0,
             "text_path": "/tmp/private-tax.txt", "modified_time": "2026-02-01"},
            {"drive_name": "Other development.pdf", "doc_type": "brochure", "publicly_shareable": 1,
             "relevance": "mismatch", "text_path": "/tmp/mismatch.txt", "modified_time": "2026-03-01"},
        ]
        def exists(path):
            return str(path) == "/tmp/public-brochure.txt"
        def read_text(path, **_kwargs):
            return ("Construction: 118 m²\nPublic brochure: 9.8 m² balcony and two parking spaces.\n"
                    "INFORMACION PARA BROKERS\nCommission 6%; predial details")
        with mock.patch.object(wix_content.db, "get_documents", return_value=documents), \
             mock.patch.object(wix_content.Path, "is_file", exists), \
             mock.patch.object(wix_content.Path, "read_text", read_text), \
             mock.patch.object(wix_content, "_casamigo_property_url", return_value="https://www.casamigo.net/property/magia-102g"):
            normalized = wix_content.legacy_source_payload(dev, payload)

        self.assertEqual(normalized["city"], "Playa del Carmen")
        self.assertEqual(normalized["region"], "Gonzalo Guerrero")
        self.assertIn("Public brochure", normalized["details"])
        self.assertIn("9.8 m² balcony", normalized["details"])
        self.assertNotIn("Commission", normalized["details"])
        self.assertEqual(normalized["size_m2_min"], 118.0)
        self.assertEqual(normalized["size_m2_max"], 118.0)
        self.assertNotIn("Predial", normalized["details"])
        self.assertNotIn("Other development", normalized["details"])
        self.assertEqual(normalized["price_usd_range_display"], "from 319,000 USD")
        self.assertEqual(normalized["images"][0]["alt_text"], "Pool")
        self.assertEqual(normalized["property_url"], "https://www.casamigo.net/property/magia-102g")

    def test_legacy_copy_generation_runs_separate_detailed_editorial_passes(self):
        dev = {"slug": "magia-102g", "name": "Magia 102G", "location": "Playa del Carmen",
               "property_type": "Condo", "status": "Resale"}
        payload = {"structured": {
            "description": "118 m² condo; two bedrooms convertible to three.",
            "unit_types": "2 Bedrooms (convertible to 3)",
            "lot_area_m2_min": 150, "lot_area_m2_max": 150,
            "amenities": ["pool", "gym", "parking"],
            "price_range": "from 319,000 USD",
        }, "size_m2_min": 118, "size_m2_max": 118}
        answers = [
            '<h2>Flexible Playa del Carmen living</h2><p>Two bedrooms convert to three.</p>',
            'Magia 102G | 2-Bed Condo in Playa del Carmen',
            '118 m² condo with two bedrooms convertible to three in Playa del Carmen.',
            '<h2>Design and location</h2><p>118 m² with a 9.8 m² balcony.</p>',
            '<h2>Turnkey Amenities</h2><ul><li>🏊 <strong>Wellness:</strong> Pool and gym.</li></ul><h2>Asset Specifications</h2><ul><li>118 m²</li></ul><h2>Investment Analysis & Market Potential</h2><p>Resale details.</p><p>Verify rental demand.</p>',
        ]
        legacy_module = mock.Mock()
        rewriter = legacy_module.GeminiRewriter.return_value
        rewriter.generate_intro_html.return_value = answers[0]
        rewriter.generate_seo_title.return_value = answers[1]
        rewriter.generate_seo_meta.return_value = answers[2]
        rewriter.generate_long_description.return_value = answers[3]
        rewriter.generate_specs_and_roi.return_value = answers[4]
        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content, "_casamigo_property_url", return_value="https://www.casamigo.net/property/magia-102g"), \
             mock.patch.object(wix_content, "_legacy_writer_module", return_value=legacy_module):
            result = wix_content.generate_legacy_content(dev, payload)

        legacy_module.GeminiRewriter.assert_called_once()
        rewriter.generate_intro_html.assert_called_once()
        self.assertIn("existing residential unit currently offered for sale",
                      rewriter._get_type_context("Resale"))
        self.assertNotIn(
            "Focus on immediate livability and established value",
            rewriter._get_type_context("Resale"),
        )
        self.assertIn("118 m² condo", rewriter.generate_long_description.call_args.args[2])
        self.assertIn("Price: from 319,000 USD", rewriter.generate_specs_and_roi.call_args.args[2])
        self.assertIn('style="text-align: center;"', result["intro_html"])
        self.assertIn('style="margin-bottom: 16px;"', result["description_html"])
        self.assertIn("118 m²", result["amenities_html"])
        self.assertIn("Lot Area:</strong> 150 m²", result["amenities_html"])
        self.assertIn("<h2 style=", result["amenities_html"])
        self.assertNotIn("<p style=\"margin-bottom: 16px;\">SECTION", result["amenities_html"])
        self.assertIn("casamigo.net/property/magia-102g", result["amenities_html"])
        self.assertEqual(result["seo_title"], "Magia 102G | 2-3 BR Condo in Playa del Carmen")
        self.assertLessEqual(len(result["meta_description"]), 155)

    def test_preview_copy_cache_reuses_exact_content_for_sync(self):
        dev = {"slug": "alpha", "name": "Alpha", "location": "Tulum"}
        payload = {"structured": {"description": "Facts"}}
        content = {"seo_title": "Alpha | Tulum", "source_hash": "hash"}
        with mock.patch.object(wix_content, "_source_hash", return_value="hash"), \
             mock.patch.object(wix_content.db, "get_wix_content_cache", return_value=content) as get_cache, \
             mock.patch.object(wix_content, "generate_legacy_content") as generate:
            result = wix_content.get_or_generate(dev, payload)
        self.assertIs(result, content)
        get_cache.assert_called_once_with("alpha", "hash")
        generate.assert_not_called()

    def test_no_shareable_source_fails_instead_of_generating_filler(self):
        dev = {"slug": "alpha", "name": "Alpha", "location": "Tulum"}
        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content, "_casamigo_property_url", return_value=None), \
             mock.patch.object(wix_content, "_legacy_writer_module") as legacy:
            with self.assertRaisesRegex(wix_content.WixContentError, "No shareable source text"):
                wix_content.generate_legacy_content(dev, {"structured": {}})
        legacy.assert_not_called()

    def test_sale_copy_defaults_an_unclassified_listing_to_presale(self):
        dev = {"slug": "unknown-sale", "name": "Unknown Sale", "location": "Tulum"}
        source = {
            "development_name": "Unknown Sale", "city": "Tulum",
            "summary": "Source-backed details", "details": "Source-backed details",
            "listing_type": None, "amenities_list": [], "source_hash": "h",
            "price_usd_range_display": None, "unit_prices": [], "unit_types": "",
            "investment_highlights": None, "size_m2_min": None, "size_m2_max": None,
            "lot_area_m2_min": None, "lot_area_m2_max": None, "property_url": None,
        }
        seen = []

        class FakeRewriter:
            def __init__(self, **kwargs):
                pass

            def generate_intro_html(self, name, city, summary, listing_type):
                seen.append(listing_type)
                return "<p>intro</p>"

            def generate_long_description(self, *args):
                return "<p>description</p>"

            def generate_specs_and_roi(self, *args, **kwargs):
                return "<p>specs</p>"

        with mock.patch.object(wix_content, "legacy_source_payload", return_value=source), \
             mock.patch.object(wix_content, "_legacy_writer_module") as legacy:
            legacy.return_value.GeminiRewriter = FakeRewriter
            wix_content.generate_legacy_content(dev, {"structured": {}})
        self.assertEqual(seen, ["Presale"])

    def test_sale_context_does_not_assume_investment_or_resale_value(self):
        resale = wix_content._sale_type_context("Resale")
        presale = wix_content._sale_type_context("Presale")
        self.assertIn("Do not call it an investment opportunity", resale)
        self.assertIn("do not imply", resale)
        self.assertIn("Do not claim current occupancy", presale)

    def test_seo_fields_are_deterministic_and_limited_to_verified_facts(self):
        dev = {"name": "Magia 102G", "property_type": "Condo"}
        source = {
            "development_name": "Magia 102G", "city": "Playa del Carmen",
            "listing_type": "Resale", "size_m2_min": 118.0,
            "unit_types": "2 Bedrooms (convertible to 3)",
            "details": ("Construction: 118 m²\nBedrooms: 2 (with option to 3)\n"
                        "Bathrooms: 2 full bathrooms\n9.8 m² private balcony\n"
                        "Parking: 2 assigned spaces\n10 m² private storage\n"
                        "Two swimming pools\nFully equipped gym\n24-hour security"),
        }
        title = wix_content._seo_title(dev, source)
        meta = wix_content._seo_meta(dev, source)
        self.assertEqual(title, "Magia 102G | 2-3 BR Condo in Playa del Carmen")
        self.assertLessEqual(len(title), 60)
        self.assertLessEqual(len(meta), 155)
        self.assertIn("2 pools", meta)
        self.assertIn("24-hour security", meta)
        self.assertNotIn("resort-style", meta.lower())

    def test_seo_prefers_typed_override_facts_over_conflicting_prose(self):
        dev = {"name": "Ikebana Boulevard", "property_type": "Villa"}
        source = {
            "development_name": "Ikebana Boulevard", "city": "Playa del Carmen",
            "listing_type": "Resale", "size_m2_min": 350,
            "lot_area_m2_min": 500, "bedrooms_min": 5, "bedrooms_max": 5,
            "bathrooms": 4.5, "garage_spaces": 4,
            "unit_types": "2 Bedrooms, 5 Bedrooms",
            "details": "The brochure says 3,875 sq ft built and 5 bathrooms.",
        }

        title = wix_content._seo_title(dev, source)
        meta = wix_content._seo_meta(dev, source)

        self.assertIn("5 BR", title)
        self.assertIn("350 m²", meta)
        self.assertNotIn("350 m² built", meta)
        self.assertIn("500 m² lot", meta)
        self.assertIn("4.5BA", meta)
        self.assertIn("4 parking", meta)
        self.assertNotIn(", 5BA", meta)

    def test_wix_specs_replace_old_area_and_bathroom_rows_with_typed_values(self):
        original = (
            "<h2>Asset Specifications</h2><ul>"
            "<li><strong>Built Area:</strong> 360 m²</li>"
            "<li><strong>Lot Area:</strong> 565 m²</li>"
            "<li><strong>Bathrooms:</strong> 5</li><li>Private garden</li></ul>"
        )
        updated = wix_content.ensure_property_fact_bullets(original, {
            "size_m2_min": 350, "size_m2_max": 350,
            "lot_area_m2_min": 500, "lot_area_m2_max": 500,
            "bedrooms_min": 5, "bedrooms_max": 5,
            "bathrooms": 4.5, "garage_spaces": 4,
        })

        self.assertIn("Area:</strong> 350 m²", updated)
        self.assertIn("Lot Area:</strong> 500 m²", updated)
        self.assertIn("Bathrooms:</strong> 4.5", updated)
        self.assertIn("Bedrooms:</strong> 5", updated)
        self.assertIn("Private garden", updated)
        self.assertNotIn("360 m²", updated)
        self.assertNotIn("565 m²", updated)
        self.assertNotIn("Bathrooms:</strong> 5", updated)

    def test_wix_financial_section_reports_source_periods_and_suppresses_roi_estimate(self):
        result = wix_content.ensure_property_fact_bullets(
            "<h2>Amenities</h2><ul><li>Pool</li></ul>",
            {
                "operating_costs": [
                    {"type": "hoa_fee", "amount": 380, "currency": "USD",
                     "period": "year", "approximate": True,
                     "source_quote": "HOA USD 380/yr"},
                    {"type": "water", "amount": 50, "currency": "USD",
                     "period": "month", "approximate": True,
                     "source_quote": "Water USD 50/mo"},
                ],
                "investment_metrics": [],
            },
        )

        self.assertIn("USD 380 per year", result)
        self.assertIn("HOA USD 380/yr", result)
        self.assertIn("USD 50 per month", result)
        self.assertIn("No numeric return estimate is presented", result)
        self.assertNotIn("800", result)
        self.assertNotIn("65%", result)

    def test_wix_financial_conflicts_are_shown_as_conflicts_not_collapsed(self):
        result = wix_content.append_source_financial_evidence("", {
            "operating_costs": [
                {"type": "hoa_fee", "amount": 380, "currency": "USD",
                 "period": "year", "source_quote": "HOA USD 380/yr"},
                {"type": "hoa_fee", "amount": 450, "currency": "USD",
                 "period": "year", "source_quote": "HOA USD 450/yr"},
            ],
            "operating_cost_conflicts": [{
                "type": "hoa_fee", "observations": [
                    {"type": "hoa_fee", "amount": 380, "currency": "USD",
                     "period": "year", "source_quote": "HOA USD 380/yr"},
                    {"type": "hoa_fee", "amount": 450, "currency": "USD",
                     "period": "year", "source_quote": "HOA USD 450/yr"},
                ],
            }],
            "investment_metrics": [],
        })
        self.assertIn("Conflicting Operating Cost Sources", result)
        self.assertIn("USD 380 per year", result)
        self.assertIn("USD 450 per year", result)
        self.assertIn("Source documents disagree", result)

    def test_wix_source_financial_facts_precede_long_investment_prose(self):
        result = wix_content.append_source_financial_evidence(
            "<h2>Investment Analysis &amp; Market Potential</h2>" + "<p>long prose</p>" * 50,
            {"operating_costs": [{
                "type": "hoa_fee", "amount": 380, "currency": "USD",
                "period": "year", "approximate": True,
                "source_quote": "HOA USD 380/yr",
            }], "investment_metrics": []},
        )
        self.assertLess(result.index("USD 380 per year"), result.index("Investment Analysis"))
        self.assertLess(result.index("No numeric return estimate is presented"), result.index("Investment Analysis"))


    def test_mxn_price_is_converted_to_usd_for_wix(self):
        with mock.patch.object(
            wix_content.currency, "convert",
            side_effect=lambda amount, frm, to: amount / 20,
        ):
            self.assertEqual(
                wix_content.usd_price_display({
                    "price_range": "1,000,000 - 2,000,000 MXN",
                    "currency": "MXN",
                }),
                "$50,000 - $100,000 USD",
            )
        self.assertEqual(
            wix_content.usd_price_display({"price_range": "500,000 USD", "currency": "USD"}),
            "500,000 USD",
        )

    def test_a_description_heading_repeating_the_intro_heading_is_dropped(self):
        intro = '<div><h2 style="margin-bottom: 16px;">Serenata: departamentos boutique</h2><p>Uno.</p></div>'
        description = '<h2 style="margin-bottom: 16px;">Serenata: departamentos boutique</h2><p>Dos.</p>'
        self.assertEqual(
            wix_content._drop_duplicate_opening_heading(intro, description),
            "<p>Dos.</p>",
        )
        different = '<h2>Otro título</h2><p>Dos.</p>'
        self.assertEqual(
            wix_content._drop_duplicate_opening_heading(intro, different), different)

    def test_adjacent_paragraphs_get_a_blank_spacer(self):
        rendered = wix_content.add_paragraph_spacing(
            "<h2>Heading</h2><p>One.</p><p>Two.</p><p>Three.</p>"
        )
        self.assertEqual(rendered.count("<p>"), 5)
        self.assertIn("\u00a0", rendered)

    def test_investment_analysis_sections_are_stripped_from_wix_copy(self):
        html = (
            "<h2>Asset Specifications</h2><ul><li>Built Area: 65 m²</li></ul>"
            "<h2>Rental and ROI Evidence</h2><p>No verified ROI.</p>"
            "<h2>Investment Analysis &amp; Market Potential</h2><p>Analysis text.</p>"
            "<h2>Location</h2><p>Playa del Carmen.</p>"
        )
        rendered = wix_content.strip_investment_analysis_html(html)
        self.assertIn("Asset Specifications", rendered)
        self.assertIn("Location", rendered)
        self.assertNotIn("ROI", rendered)
        self.assertNotIn("Investment Analysis", rendered)


class PropertyOverviewRulesTest(unittest.TestCase):
    """The overview describes the property, never the source document's inventory.

    Measured 2026-12-13: 7 of 17 publications were refused by the copy gate and
    the dominant block was `description_html` - the writer copied unit codes,
    per-unit amounts, reservation arithmetic and document names out of the price
    list (blume, amira-district, aldea-kalan, adhonai, akasha). These tests drive
    the real `generate_long_description` with a stubbed completion, so the guard
    and the retake are exercised without a model call.
    """

    PRICE_LIST = (
        "Price range: $970,000 - $1,198,000 USD\n"
        "Delivery: Inmediata\n"
        "Amenities: lounge, security\n"
        "Financing: Reserva $10,000,000 + precio con IVA, pago unico a 30 dias\n"
        "Public source document (LISTA DE PRECIOS BLUME.pdf):\n"
        "| PH1 | PH2 | PH3 | PH4 |\n"
        "| 19A | 19B | 19C | 19D | 19E | 19F |\n"
        "| TORRE A | 101 | 247 | Garden 2 Rec. | $ 30,002 | $ 7,396,000 |\n"
        "| TORRE A | 301 | 297 | PH 3 Rec. | $ 32,660 | $ 9,700,000 |\n"
    )

    def _writer(self, *answers):
        writer = wix_writer.GeminiRewriter(api_key="unused")
        prompts = []

        def complete(prompt):
            prompts.append(prompt)
            return answers[min(len(prompts) - 1, len(answers) - 1)]

        writer._complete = complete
        return writer, prompts

    def test_a_price_list_never_becomes_the_property_description(self):
        debris = (
            "<h2>Blume in Puerto Cancun</h2>"
            "<p>Blume is a condominium development in Puerto Cancun, Cancun.</p>"
            "<p>The price list references PH1, PH2, PH3, PH4, 19A, 19B, 19C, 19D, 19E, "
            "and 19F.</p>"
            "<p>Unit 19C is listed at $7,396,000 MXN with a reservation deposit payable "
            "within 30 days.</p>"
        )
        retake = (
            "<h2>Blume in Puerto Cancun</h2>"
            "<p>Blume is a condominium development in Puerto Cancun, Cancun. The interior "
            "space is planned around a large white coral-inspired ceiling installation, "
            "wood slat walls, and stone cladding.</p>"
            "<p>Residents share a lounge and security, and delivery is immediate.</p>"
        )
        writer, prompts = self._writer(debris, retake)

        result = writer.generate_long_description(
            "Blume", "Cancun", self.PRICE_LIST, "Presale",
        )

        for code in ("PH1", "PH2", "PH3", "PH4", "19A", "19B", "19C", "19D", "19E", "19F"):
            self.assertNotIn(code, result)
        self.assertNotIn("$", result)
        self.assertNotIn("price list", result.casefold())
        self.assertNotIn("reservation", result.casefold())
        self.assertIn("Puerto Cancun", result)
        self.assertIn("lounge and security", result)
        self.assertIn("delivery is immediate", result.casefold())
        # Mostly inventory in the first answer: the overview was written again.
        self.assertEqual(len(prompts), 2)

    def test_debris_sentences_leave_the_rest_of_the_paragraph_intact(self):
        answer = (
            "<h2>Blume in Puerto Cancun</h2>"
            "<p>Blume is a condominium development in Puerto Cancun, Cancun, in the north "
            "of Quintana Roo. The interiors are planned around a large white coral-inspired "
            "ceiling installation, wood slat walls and stone cladding. Shared areas include "
            "a lounge and security, and delivery is immediate. The price list references "
            "PH1, PH2, PH3 and 19A, and Unit 19C is listed at $7,396,000 MXN.</p>"
            "<table><tr><td>PH4</td><td>$9,700,000</td></tr></table>"
        )
        writer, prompts = self._writer(answer)

        result = writer.generate_long_description(
            "Blume", "Cancun", self.PRICE_LIST, "Presale",
        )

        self.assertEqual(len(prompts), 1)
        self.assertIn("in the north of Quintana Roo", result)
        self.assertIn("wood slat walls and stone cladding", result)
        self.assertIn("lounge and security", result)
        self.assertNotIn("PH1", result)
        self.assertNotIn("PH4", result)
        self.assertNotIn("$", result)
        self.assertNotIn("<table", result)

    def test_a_caption_only_source_yields_no_invented_area(self):
        source = (
            "Catalog description: Interior space featuring a large white coral-inspired "
            "ceiling installation, wood slat walls, stone cladding, and blue velvet seating."
        )
        answer = (
            "<h2>Coral-Inspired Interiors</h2>"
            "<p>The interior features a large white coral-inspired ceiling installation, "
            "wood slat walls, stone cladding, and blue velvet seating.</p>"
            "<p>Each home also includes a 35.35 m2 private terrace facing the lagoon.</p>"
        )
        writer, _prompts = self._writer(answer)

        result = writer.generate_long_description("Blume", "Cancun", source, "Presale")

        self.assertIn("coral-inspired ceiling installation", result)
        self.assertNotIn("35.35", result)
        self.assertNotIn("terrace", result.casefold())

    def test_a_normal_brochure_still_yields_a_complete_overview(self):
        source = (
            "Construction: 118 m2\nBedrooms: 2\n9.8 m2 private balcony\n"
            "24-hour security\nFully equipped gym\nDelivery: March 2027"
        )
        answer = (
            "<h2>Design and location</h2>"
            "<p>Magia 102G is a two-bedroom condominium of 118 m2 in Playa del Carmen.</p>"
            "<p>The living area opens onto a 9.8 m2 private balcony, and the building "
            "provides 24-hour security and a fully equipped gym.</p>"
            "<p>Delivery is stated for March 2027.</p>"
        )
        writer, prompts = self._writer(answer)

        result = writer.generate_long_description(
            "Magia 102G", "Playa del Carmen", source, "Resale",
        )

        self.assertEqual(len(prompts), 1)
        self.assertIn("118 m2 in Playa del Carmen", result)
        self.assertIn("9.8 m2 private balcony", result)
        self.assertIn("24-hour security and a fully equipped gym", result)
        self.assertIn("March 2027", result)

    def test_the_prompt_states_the_same_rules_for_every_listing(self):
        writer, prompts = self._writer("<h2>Any</h2><p>A property overview.</p>")

        writer.generate_long_description("Blume", "Cancun", "facts", "Presale")

        prompt = prompts[0]
        self.assertIn("Never name or enumerate individual units", prompt)
        self.assertIn('never write "the price list"', prompt)
        self.assertIn("recompute a currency or an area", prompt)
        self.assertIn("never transcribe the inventory", prompt)

    def test_the_rule_version_participates_in_the_copy_cache_hash(self):
        dev = {"slug": "unit", "name": "Unit", "location": "Tulum"}
        payload = {"structured": {"description": "A useful description"}}
        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content.db, "get_webflow_link", return_value={}):
            current = wix_content._source_hash(dev, payload)
            with mock.patch.object(wix_writer, "WRITER_VERSION", "legacy-wix-writer-v40"):
                previous = wix_content._source_hash(dev, payload)
        self.assertNotEqual(current, previous)
        self.assertIn(wix_writer.WRITER_VERSION, ("legacy-wix-writer-v51",))


class MixedStudioLayoutEnglishTest(unittest.TestCase):
    """English title, meta and specs keep studio and bedroom layouts together."""

    def _source(self):
        return {
            "development_name": "Costera", "city": "Playa del Carmen",
            "unit_types": "Studio, 1 Bedroom, 2 Bedroom",
            "bedrooms_min": 0, "bedrooms_max": 2, "bathrooms": 2,
            "size_m2_min": 25.83, "size_m2_max": 66.92,
            "listing_type": "Presale",
        }

    def test_seo_title_and_meta_name_the_studio_and_bedroom_range(self):
        dev = {"property_type": "Condo"}
        source = self._source()
        title = wix_content._seo_title(dev, source)
        meta = wix_content._seo_meta(dev, source)
        self.assertIn("Studio, 1-2 BR", title)
        self.assertIn("Studio, 1-2BR", meta)
        self.assertNotIn("0-2 BR", title)

    def test_specs_state_the_whole_layout_in_one_row(self):
        structured = {
            "unit_types": "Studio, 1 Bedroom, 2 Bedroom",
            "bedrooms_min": 0, "bedrooms_max": 2, "bathrooms": 2,
            "subject_kind": "development",
        }
        original = (
            "<h2>Asset Specifications</h2><ul>"
            "<li><strong>Layout:</strong> Studio</li>"
            "<li><strong>Bedrooms:</strong> 2</li></ul>"
        )
        updated = wix_content.ensure_property_fact_bullets(
            original, structured, include_financial=False)
        self.assertIn("<strong>Layout:</strong> Studio, 1–2 Bedrooms", updated)
        self.assertNotIn("<strong>Layout:</strong> Studio<", updated)
        self.assertNotIn("<strong>Bedrooms:</strong> 2<", updated)
        # A development does not publish one unit's scalar bathroom count; the
        # unproven fact is stated transparently instead of dropped.
        self.assertNotIn("Bathrooms:</strong> 2", updated)
        self.assertIn("Bathrooms:</strong> N/A", updated)
        # The range is parsed from unit_types when no numeric bounds were set.
        parsed = wix_content.ensure_property_fact_bullets(
            "<p>x</p>",
            {"unit_types": "Loft, 1 Bedroom, 2 Bedroom", "subject_kind": "development"},
            include_financial=False,
        )
        self.assertIn("<strong>Layout:</strong> Loft, 1–2 Bedrooms", parsed)
        self.assertNotIn("<strong>Layout:</strong> Loft<", parsed)

    def test_development_meta_omits_scalar_bathroom_and_uses_a_range(self):
        dev = {"property_type": "Condo"}
        source = {
            "development_name": "Costera", "city": "Playa del Carmen",
            "subject_kind": "development", "listing_type": "Presale",
            "unit_types": "Studio, 1 Bedroom, 2 Bedroom",
            "bedrooms_min": 0, "bedrooms_max": 2, "bathrooms": 2,
            "size_m2_min": 25.83, "size_m2_max": 66.92,
        }
        meta = wix_content._seo_meta(dev, source)
        self.assertNotIn("2BA", meta)
        ranged = {**source, "bathrooms_min": 1, "bathrooms_max": 2}
        self.assertIn("1-2BA", wix_content._seo_meta(dev, ranged))


class VariedViewScrubTest(unittest.TestCase):
    """A universal view claim is dropped when the unit schedule lists varied views."""

    def test_overclaim_sentence_is_removed_for_each_language(self):
        source = ("Unit 101 Ocean View; N2 *Vista parcial al mar; City Skyline. "
                  "Residences will enjoy completely unobstructed views.")
        english = (
            "<h2>IXUH</h2><p>It has 30 suites and six homes per floor. "
            "Its location and design offer unobstructed ocean views and panoramic "
            "Caribbean Sea and skyline views. Amenities include a gym and pool.</p>"
        )
        cleaned = wix_writer.scrub_property_overview(english, source)
        self.assertNotIn("unobstructed", cleaned)
        self.assertNotIn("panoramic", cleaned)
        self.assertIn("30 suites", cleaned)
        self.assertIn("gym and pool", cleaned)
        spanish = (
            "<h2>IXUH</h2><p>Cada condo-suite disfruta de vistas totalmente "
            "despejadas y del Caribe. Las amenidades incluyen gimnasio y alberca.</p>"
        )
        cleaned_es = wix_writer.scrub_property_overview(
            spanish, "Residences", view_source=source)
        self.assertNotIn("totalmente despejadas", cleaned_es)
        self.assertIn("gimnasio y alberca", cleaned_es)


class DiscreteLayoutAndVillaTypeTest(unittest.TestCase):
    def test_discrete_bedroom_layouts_do_not_collapse_into_a_range(self):
        dev = {"name": "Adhonai", "property_type": "Condo"}
        source = {
            "development_name": "Adhonai", "city": "Tulum",
            "listing_type": "Presale",
            "unit_types": "1 Bedroom, 2 Bedroom, 4 Bedroom 2-Story Penthouse",
        }
        self.assertIn("1, 2, 4 BR", wix_content._seo_title(dev, source))
        meta = wix_content._seo_meta(dev, source)
        self.assertIn("1, 2, 4BR", meta)
        self.assertNotIn("1-4BR", meta)
        specs = wix_content.ensure_property_fact_bullets(
            "<p>x</p>", {"unit_types": source["unit_types"],
                         "subject_kind": "development"},
            include_financial=False)
        self.assertIn("Bedrooms:</strong> 1, 2, 4", specs)


    def test_studio_beside_only_three_bedroom_villas_does_not_invent_a_range(self):
        from mcp_server import wix_translation
        dev = {"name": "Villas IICH", "property_type": "Casas"}
        source = {
            "development_name": "Villas IICH", "city": "Tulum",
            "listing_type": "Presale",
            "unit_types": "3-Bedroom Villas, Studio",
            "bedrooms_min": 0, "bedrooms_max": 3,
        }
        title = wix_content._seo_title(dev, source)
        self.assertIn("Studio, 3 BR", title)
        self.assertNotIn("1-3", title)
        self.assertNotIn("1-3", wix_content._seo_meta(dev, source))
        specs = wix_content.ensure_property_fact_bullets(
            "<p>x</p>", {"unit_types": source["unit_types"],
                         "bedrooms_min": 0, "bedrooms_max": 3,
                         "subject_kind": "development"},
            include_financial=False)
        self.assertIn("Layout:</strong> Studio, 3 Bedrooms", specs)
        es_specs = wix_translation._spanish_specs_section(
            source, {"structured": {"unit_types": source["unit_types"]}}, None)
        self.assertIn("Distribución:</strong> Estudio, 3 recámaras", es_specs)

    def test_commercial_local_is_kept_in_the_layout_specs(self):
        from mcp_server import wix_translation
        source = {
            "development_name": "Musa del Puerto", "city": "Puerto Morelos",
            "listing_type": "Presale",
            "unit_types": "1 Bedroom, 2 Bedroom, 3 Bedroom, Loft, Local",
        }
        specs = wix_content.ensure_property_fact_bullets(
            "<p>x</p>", {"unit_types": source["unit_types"],
                         "subject_kind": "development"},
            include_financial=False)
        self.assertIn("Layout:</strong> Loft, 1–3 Bedrooms, Commercial Unit", specs)
        es_specs = wix_translation._spanish_specs_section(
            source, {"structured": {"unit_types": source["unit_types"]}}, None)
        self.assertIn("Distribución:</strong> Loft, 1-3 recámaras, Local comercial", es_specs)

    def test_villa_inventory_uses_villa_type_in_titles_and_meta(self):
        from mcp_server import wix_translation
        dev = {"name": "Bespoke", "property_type": "Condo"}
        source = {
            "development_name": "Bespoke", "city": "Tankah",
            "listing_type": "Presale", "unit_types": "Villas",
        }
        self.assertIn("Villa in Tankah", wix_content._seo_title(dev, source))
        self.assertIn("presale villa in Tankah", wix_content._seo_meta(dev, source))
        self.assertEqual(wix_translation._spanish_seo_title(source, dev),
                         "Bespoke | Villa en Tankah")



class TransparencySpecRowsTest(unittest.TestCase):
    """Owner decision: unproven spec facts publish as N/A, never guessed."""

    def test_missing_core_rows_render_na_and_a_condo_omits_lot_area(self):
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Demo</p>", {"property_type": "Condo"},
            include_financial=False,
        )
        for label in ("Area", "Bedrooms", "Bathrooms", "Garage Spaces",
                      "Delivery"):
            self.assertIn(f"<strong>{label}:</strong> N/A", specs)
        self.assertNotIn("Lot Area", specs)

    def test_a_house_or_villa_shows_lot_area_na_when_missing(self):
        for property_type in ("House", "Villa", "Lot", "Land"):
            specs = wix_content.ensure_property_fact_bullets(
                "<p>Demo</p>", {"property_type": property_type},
                include_financial=False,
            )
            self.assertIn("<strong>Lot Area:</strong> N/A", specs, property_type)

    def test_omitted_or_disputed_values_render_na_instead_of_the_value(self):
        structured = {
            "property_type": "Condo",
            "size_m2_min": 50, "size_m2_max": 60,
            "bathrooms": 2,
            "bedrooms_min": 1, "bedrooms_max": 2,
            "garage_spaces": 1,
            "delivery": "June 2027",
            "_review_omitted_fields": ["bathrooms", "size_m2_min",
                                       "size_m2_max"],
        }
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Demo</p>", structured, include_financial=False,
        )
        self.assertIn("<strong>Area:</strong> N/A", specs)
        self.assertIn("<strong>Bathrooms:</strong> N/A", specs)
        self.assertNotIn("Bathrooms:</strong> 2", specs)
        self.assertIn("<strong>Bedrooms:</strong> 1–2", specs)
        self.assertIn("<strong>Garage Spaces:</strong> 1", specs)
        self.assertIn("<strong>Delivery:</strong> June 2027", specs)

    def test_the_rental_specs_keep_omitting_missing_rows(self):
        structured = {"listing_type": "Rental", "bathrooms": 2}
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Rental</p>", structured, include_financial=False,
        )
        self.assertIn("Bathrooms:</strong> 2", specs)
        self.assertNotIn("N/A", specs)

    def test_removing_unsupported_area_claims_keeps_an_na_row(self):
        value = ("<h2>Asset Specifications</h2><ul>"
                 "<li><strong>Lot Area:</strong> N/A</li>"
                 "<li><strong>Lot Area:</strong> 500 m²</li></ul>")
        cleaned = wix_content._remove_unsupported_area_claims(
            value, has_built_area=True, has_lot_area=False,
        )
        self.assertIn("Lot Area:</strong> N/A", cleaned)
        self.assertNotIn("500 m²", cleaned)


class WithheldAmenitiesEnglishTest(unittest.TestCase):
    def test_withheld_amenities_render_na_without_a_model_call(self):
        dev = {"slug": "withheld-amenities-en", "name": "Demo",
               "location": "Tulum", "zone": "Region 15",
               "property_type": "Condo", "status": "Presale"}
        payload = {
            "structured": {
                "description": "A residential development in Tulum.",
                "unit_types": "2 Bedroom",
                "price_range": "from 300,000 USD",
                "amenities": ["pool", "gym"],
                "_review_omitted_fields": ["amenities"],
            },
            "development": {"location": "Tulum", "property_type": "Condo"},
            "size_m2_min": 118, "size_m2_max": 118,
        }
        seen = {}

        class FakeRewriter:
            def __init__(self, **kwargs):
                pass

            def _get_type_context(self, listing_type):
                return ""

            def generate_intro_html(self, name, city, summary, listing_type):
                return "<h2>Demo</h2><p>Intro copy for Demo in Tulum.</p>"

            def generate_long_description(self, name, city, details,
                                          listing_type, supported_facts=""):
                seen["description_source"] = details
                return ("<h2>Demo</h2><p>Demo is a residential development in "
                        "Tulum with two-bedroom homes and a calm setting.</p>")

            def generate_specs_and_roi(self, *args, **kwargs):
                raise AssertionError("the model must not write withheld amenities")

        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content.db, "get_webflow_link", return_value={}), \
             mock.patch.object(wix_content, "_casamigo_property_url", return_value=None), \
             mock.patch.object(wix_content, "_legacy_writer_module") as legacy:
            legacy.return_value.GeminiRewriter = FakeRewriter
            result = wix_content.generate_legacy_content(dev, payload)

        block = result["amenities_html"]
        self.assertIn("Amenities at Demo", block)
        self.assertIn("N/A", block)
        self.assertIn("Property Specifications", block)
        self.assertIn("Area:</strong> 118 m²", block)
        self.assertNotIn("Pool", block)
        self.assertNotIn("Gym", block)
        description_source = seen["description_source"]
        self.assertIn("Amenities are withheld", description_source)
        self.assertIn("Do not mention, list, describe or enumerate any amenities",
                      description_source)


if __name__ == "__main__":
    unittest.main()
