"""Source-grounded rent extraction and Wix-only rental copy tests."""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import rental_listing, wix_content, wix_service


def _load_rental_script():
    path = Path(__file__).resolve().parent.parent / "scripts" / "create_rental_listing_from_drive.py"
    spec = importlib.util.spec_from_file_location("create_rental_listing_from_drive", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load_rental_script()


class MonthlyRentExtractionTest(unittest.TestCase):
    def _doc(self, text: str, name: str = "Rental brochure.pdf"):
        handle = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", encoding="utf-8", delete=False)
        handle.write(text)
        handle.close()
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        return {
            "dev_slug": "rental-home", "drive_file_id": name,
            "drive_name": name, "doc_type": "brochure",
            "publicly_shareable": 1, "text_path": handle.name,
        }

    def test_extracts_and_preserves_explicit_monthly_rent_source_quote(self):
        result = rental_listing.extract_monthly_rent([
            self._doc("Renta mensual: $25,000 MXN por mes. Deposit required.")
        ])
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["amount"], 25000)
        self.assertEqual(result["currency"], "MXN")
        self.assertEqual(result["period"], "month")
        self.assertEqual(result["period_basis"], "source")
        self.assertEqual(result["source_quote"], "Renta mensual: $25,000 MXN por mes. Deposit required.")
        self.assertEqual(rental_listing.format_monthly_rent(result), "25,000 MXN")
        self.assertEqual(rental_listing.format_monthly_rent({
            "status": "found", "amount": 12900, "amount_max": 15900, "currency": "MXN",
        }), "12,900–15,900 MXN")

    def test_rental_amount_without_period_uses_the_explicitly_requested_monthly_convention(self):
        result = rental_listing.extract_monthly_rent([
            self._doc("For rent — USD 1,800, furnished apartment in Tulum.")
        ])
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["period"], "month")
        self.assertEqual(result["period_basis"], "rental_workflow_monthly_convention")

    def test_monthly_price_on_adjacent_source_line_is_grounded_with_context(self):
        result = rental_listing.extract_monthly_rent([
            self._doc("Monthly rent\nMXN $25,000\nLease term: 1 year")
        ])
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["amount"], 25000)
        self.assertEqual(result["period_basis"], "source")
        self.assertIn("Monthly rent", result["source_quote"])
        self.assertIn("MXN $25,000", result["source_quote"])

    def test_lease_duration_number_is_not_misread_as_a_conflicting_rent(self):
        result = rental_listing.extract_monthly_rent([
            self._doc("Rental rate: MXN 40,000 per month\nRental term: 6 months")
        ])
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["amount"], 40000)

    def test_parking_and_laundry_counts_are_not_monthly_rent_or_currency(self):
        result = rental_listing.extract_monthly_rent([
            self._doc(
                "Rental Details\n"
                "Laundry room has 3 washers and dryers; parking has 12 unassigned spaces.\n"
                "Long-Term Rental Rate: MXN 27,000 per month."
            )
        ])
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["amount"], 27000)
        self.assertEqual(result["currency"], "MXN")

    def test_sale_only_nightly_and_currency_ambiguous_prices_are_not_monthly_rent(self):
        sale = rental_listing.extract_monthly_rent([
            self._doc("For sale: MXN 2,500,000. Rental potential is excellent.")
        ])
        nightly = rental_listing.extract_monthly_rent([
            self._doc("Vacation rental: USD 150 per night.")
        ])
        ambiguous = rental_listing.extract_monthly_rent([
            self._doc("Monthly rent: $25,000 per month.")
        ])
        self.assertEqual(sale["status"], "unavailable")
        self.assertEqual(nightly["status"], "unavailable")
        self.assertEqual(ambiguous["status"], "unavailable")

    def test_conflicting_monthly_rents_are_refused_not_guessed(self):
        result = rental_listing.extract_monthly_rent([
            self._doc("Monthly rent: USD 1,500 per month.", "Brochure.pdf"),
            self._doc("Renta mensual: MXN 32,000 por mes.", "Updated rates.pdf"),
        ])
        self.assertEqual(result["status"], "conflicting")
        self.assertEqual(len(result["observations"]), 2)

    def test_explicit_lease_policy_and_included_cost_terms_keep_quotes(self):
        result = rental_listing.extract_rental_terms([
            self._doc(
                "Lease Term: 12 Months (Long-Term)\n"
                "Contrato: 12 Meses (Largo Plazo)\n"
                "Policies: No pets allowed\n"
                "Included: Building maintenance fees (HOA) and water service.\n"
                "Not Included: Electricity is strictly separate and must be paid based on your\n"
                "individual consumption."
            )
        ])
        terms = {row["label"]: row for row in result}
        self.assertEqual(terms["Lease term"]["value"], "12 Months (Long-Term)")
        self.assertEqual(terms["Pet policy"]["value"], "No pets allowed")
        self.assertIn("water service", terms["Included costs/utilities"]["source_quote"])
        self.assertEqual(sum(term["label"] == "Lease term" for term in result), 1)
        self.assertIn("individual consumption", terms["Excluded costs/utilities"]["source_quote"])

    def test_social_style_rental_terms_extract_bullet_duration_pets_and_inclusions(self):
        terms = rental_listing.extract_rental_terms([self._doc(
            "📅 6-month rental term\n"
            "💰 MXN 40,000 per month — includes water and maintenance\n"
            "Pet friendly 🐾\n"
            "Tenant pays utilities under this plan"
        )])
        values = {item["label"]: item["value"] for item in terms}
        self.assertEqual(values["Lease term"], "6 months")
        self.assertIn("water", values["Included costs/utilities"])
        self.assertIn("maintenance", values["Included costs/utilities"])
        self.assertEqual(values["Pet policy"], "Pet friendly")
        self.assertIn("Tenant pays utilities", values["Excluded costs/utilities"])

    def test_google_maps_short_link_resolves_to_pinned_coordinates(self):
        response = mock.Mock()
        response.url = (
            "https://www.google.com/maps/place/Nalu/@20.6433643,-87.0649255,17z/"
            "data=!3m1!4b1!4m6!3m5!1s0x8f4e!8m2!3d20.6433593!4d-87.0623452"
        )
        with mock.patch.object(rental_listing.requests, "head", return_value=response):
            result = rental_listing.resolve_google_maps_url(
                "https://maps.app.goo.gl/62cRcpXWBpQcyq4N6",
            )
        self.assertEqual(result["latitude"], 20.6433593)
        self.assertEqual(result["longitude"], -87.0623452)
        with self.assertRaisesRegex(ValueError, "Google Maps"):
            rental_listing.resolve_google_maps_url("https://example.com/@20.6,-87.0")

    def test_property_type_and_display_name_are_read_from_public_brochure(self):
        doc = self._doc(
            "Stunning long-term rentals at Nalu Condominiums – Playa del Carmen",
        )
        dev = {"name": "NALU PLAYA DEL CARMEN", "location": "Playa del Carmen"}
        self.assertEqual(rental_listing.extract_rental_property_type(dev, [doc]), "Condo")
        self.assertEqual(rental_listing.extract_rental_property_name(dev, [doc]), "Nalu Condominiums")

    def test_city_and_apartment_type_can_be_grounded_in_source_filename_and_photo_caption(self):
        dev = {"name": "Olaya 209"}
        docs = [{
            "drive_name": "Olaya Playa del Carmen 209 Renta.pdf",
            "doc_type": "brochure", "publicly_shareable": 1,
        }, {
            "drive_name": "IMG_9010.jpg", "caption": "Olaya Playa Apartments signage",
            "doc_type": "other", "publicly_shareable": 1,
        }]
        self.assertEqual(rental_listing.extract_listing_city(dev, docs), "Playa del Carmen")
        self.assertEqual(rental_listing.extract_rental_property_type(dev, docs), "Apartment")

    def test_rental_output_canonicalizes_price_suffix_and_drops_unsupported_area(self):
        formatted = wix_content._canonicalize_rental_price_copy(
            "<li>Monthly rent: $12,900–$15,900 MXN per month</li>",
            {"amount": 12900, "amount_max": 15900, "currency": "MXN"},
        )
        self.assertEqual(formatted, "<li>Monthly rent: 12,900–15,900 MXN</li>")
        single = wix_content._canonicalize_rental_price_copy(
            "Long-term rental: $40,000 MXN per month",
            {"amount": 40000, "currency": "MXN"},
        )
        self.assertEqual(single, "Long-term rental: 40,000 MXN")
        cleaned = wix_content._remove_unsupported_area_claims(
            "<ul><li>Built Area: 42 m²</li><li>Layout: Studio</li></ul>"
            "<p>The unit covers 42 m².</p>",
            has_built_area=False, has_lot_area=False,
        )
        self.assertNotIn("42 m²", cleaned)
        self.assertIn("Layout: Studio", cleaned)
        duplicate_rent = wix_content._remove_duplicate_rent_from_terms(
            "<h2>Property Specifications</h2><ul><li>Monthly rent: 12,900 MXN</li></ul>"
            "<h2>Rental Terms</h2><ul><li>Lease term: 12 months</li>"
            "<li>Monthly rent ranges from 12,900 to 15,900 MXN</li></ul>"
        )
        self.assertEqual(duplicate_rent.count("Monthly rent"), 1)

    def test_generated_h2_headings_keep_location_in_the_location_field(self):
        result = wix_content._remove_locations_from_headings(
            "<h2>Brand-New Studios in Playa del Carmen with Ocean-View Balconies</h2>",
            name="Nalu Condominiums",
            locations=["Playa del Carmen", "Luis Donaldo Colosio"],
        )
        self.assertIn("Nalu Condominiums", result)
        self.assertNotIn("Playa del Carmen", result)
        self.assertNotIn("Ocean-View Balconies", result)
        intro_heading = wix_content._polish_rental_intro(
            "<h2>Nalu Condominiums: Brand-New Studios in Playa del Carmen</h2>",
            name="Nalu Condominiums",
        )
        self.assertEqual(
            intro_heading,
            "<h2>Nalu Condominiums: Long-Term Studio Rentals</h2>",
        )
        intro_copy = wix_content._clean_rental_intro_unit_paragraph(
            "<div><h2>Title</h2><p>Place and beach.</p>"
            "<p>Private bedroom with King bed, kitchenette, and 24-hour security and parking.</p>"
            "<p>Rent and lease.</p></div>"
        )
        self.assertIn("Private bedroom with King bed, kitchenette.", intro_copy)
        self.assertNotIn("24-hour security", intro_copy)
        qualified = wix_content._preserve_rental_unit_qualifiers(
            "Studios include private gardens for ground-floor units."
        )
        self.assertIn("private gardens available on select ground-floor units", qualified)
        self.assertNotIn("immediate lease", wix_content._remove_unverified_availability_claims(
            "The unit is available for immediate lease."
        ).casefold())

    def test_long_description_discards_tagline_and_rich_text_repairs_nested_blocks(self):
        description = wix_content._ensure_long_description_heading(
            "<p>Nalu Condominiums – A New Standard in Playa del Carmen Living</p>"
            "<p>First paragraph.</p><p>Second paragraph.</p>",
            name="Nalu Condominiums",
        )
        repaired = wix_content._repair_rich_text_blocks(
            "<p><h2>Amenities</h2><ul><li>Pool</li></ul></p>"
            "<p>Contact us.</p></p>",
        )
        self.assertNotIn("New Standard", description)
        self.assertTrue(description.startswith("<h2"))
        self.assertNotIn("<p><h2", repaired)
        self.assertNotIn("</ul></p>", repaired)
        self.assertNotIn("</p></p>", repaired)
        polished = wix_content._polish_rental_long_description(
            "<h2>Contemporary Studios in Tulum</h2>"
            "<p>Nalu Condominiums introduces a new residential address in Colosio, "
            "within a compact footprint.</p>",
            name="Nalu Condominiums",
        )
        self.assertIn("Nalu Condominiums: Studio Design and Location", polished)
        self.assertNotIn("compact footprint", polished)
        self.assertIn("Nalu Condominiums is in Colosio", polished)

    def test_rental_amenities_separate_unit_specs_and_location(self):
        value = (
            "<p>Olaya 209 – Property Amenities</p>"
            "<h2>Amenities</h2><ul>"
            "<li>Prime location in Luis Donaldo Colosio, 650 meters from the beach</li>"
            "<li>Studio with King-size bed and kitchenette</li>"
            "<li>In-unit: two TVs, private balcony, and washer/dryer</li>"
            "<li>Sky bar and shared rooftop jacuzzi</li>"
            "<li>Private gardens on select ground-floor units</li>"
            "<li>Rooftop infinity pool</li></ul>"
        )
        cleaned = wix_content._clean_rental_amenities(value)
        self.assertNotIn("Prime location", cleaned)
        self.assertNotIn("King-size bed", cleaned)
        self.assertNotIn("Property Amenities", cleaned)
        self.assertNotIn("two TVs", cleaned)
        self.assertNotIn("Pet friendly", cleaned)
        self.assertIn("shared rooftop jacuzzi", cleaned)
        self.assertIn("Private gardens", cleaned)
        self.assertIn("Rooftop infinity pool", cleaned)
        long_description = wix_content._remove_shared_amenity_sentences(
            "<p>Located on Calle 38. The building offers a rooftop pool, gym, and lobby.</p>"
            "<p>The private bathroom has an ensuite jacuzzi.</p>"
        )
        self.assertIn("Located on Calle 38", long_description)
        self.assertNotIn("The building offers a rooftop pool", long_description)
        self.assertIn("ensuite jacuzzi", long_description)
        terms = wix_content._clean_rental_terms(
            "<h2>Rental Terms</h2><ul><li>Lease term: 12 months</li>"
            "<li>No deposit or move-in date specified; confirm with agent</li></ul>"
        )
        self.assertIn("Lease term", terms)
        self.assertNotIn("deposit", terms)
        completed_terms = wix_content._ensure_rental_terms(
            "<h2>Rental Terms</h2><ul>"
            "<li>Lease term: 6-month lease</li>"
            "<li>Water and building maintenance included</li></ul>",
            [
                {"label": "Lease term", "value": "6 months"},
                {"label": "Pet policy", "value": "Pet friendly"},
                {"label": "Included costs/utilities",
                 "value": "Water and building maintenance included"},
            ],
        )
        self.assertEqual(completed_terms.count("Lease term"), 1)
        self.assertIn("Pet policy", completed_terms)
        self.assertEqual(completed_terms.count("Water and building maintenance included"), 1)
        sections = wix_content._normalize_rental_sections(
            "<p>Olaya 209 – Rental Details</p>"
            "<h2>Residence Highlights</h2><ul></ul>"
            "<h2>Asset Specifications</h2><ul></ul>"
            "<h2>Lease Terms</h2><ul></ul>"
        )
        self.assertNotIn("Rental Details</p>", sections)
        self.assertEqual(sections.count("<h2"), 3)
        self.assertIn("<h2>Amenities</h2>", sections)
        self.assertIn("<h2>Property Specifications</h2>", sections)
        self.assertIn("<h2>Rental Terms</h2>", sections)
        self.assertNotIn(
            "sauna",
            wix_content._remove_unsupported_sauna_claims(
                "Dry steam room, plus sauna", "Dry steam room"
            ).casefold(),
        )


class WixRentalContentTest(unittest.TestCase):
    def setUp(self):
        self.dev = {
            "slug": "playa-rental", "name": "Casa Verde", "location": "Playa del Carmen",
            "property_type": "Condo", "status": "Rental",
        }
        self.rent = {
            "status": "found", "amount": 25000, "currency": "MXN", "period": "month",
            "period_basis": "source", "source_quote": "Renta mensual MXN 25,000 por mes",
            "source_document": "Casa Verde rental terms.pdf", "source_id": "rent-source",
        }
        self.payload = {
            "development": {"location": "Playa del Carmen", "price_range": "USD 350,000"},
            "structured": {
                "description": "Two-bedroom condo with a balcony. Sale price USD 350,000.",
                "listing_type": "Rental", "rental_price": self.rent,
                "price_range": "USD 350,000", "currency": "USD",
                "bedrooms_min": 2, "bedrooms_max": 2, "bathrooms": 2,
                "size_m2_min": 90, "size_m2_max": 90,
                "rental_terms": [{"label": "Lease term", "value": "12 months",
                                  "source_quote": "Lease term: 12 months",
                                  "source_document": "Rental terms.pdf"}],
                "amenities": ["pool", "gym"],
            },
            "gallery": [], "documents": {"primary": [], "secondary": []},
        }

    def _writer(self):
        writer = mock.Mock()
        writer.generate_intro_html.return_value = (
            '<div style="text-align: center;"><h2>Casa Verde for Rent</h2>'
            '<p>Monthly rent: 25,000 MXN.</p></div>'
        )
        writer.generate_long_description.return_value = (
            "<h2>Location and design</h2><p>Two-bedroom condo with a balcony.</p>"
        )
        writer.generate_specs_and_roi.return_value = (
            "<h2>Features and Amenities</h2><ul><li>Pool and gym.</li></ul>"
            "<h2>Property Specifications</h2><ul>"
            "<li>Layout: 2 Bedrooms</li><li>Bathrooms: 2</li>"
            "<li>Monthly rent: 25,000 MXN</li></ul>"
            "<h2>Rental Terms</h2><ul><li>Lease term: 12 months</li></ul>"
        )
        return writer

    def test_rental_import_reviews_unique_photo_hashes_instead_of_the_generic_twelve_image_cap(self):
        photos = [
            {"mimeType": "image/jpeg", "doc_type": "other",
             "md5Checksum": f"photo-{index}"}
            for index in range(54)
        ]
        photos.extend({**photos[index], "id": f"duplicate-{index}"} for index in range(14))
        limits = script._rental_photo_limits(photos)
        self.assertEqual(limits["max_images"], 54)
        self.assertEqual(limits["max_files"], 59)
        self.assertTrue(limits["deduplicate_images"])

    def test_rental_writer_reuses_legacy_intro_and_long_description_context(self):
        class LegacyGemini:
            def __init__(self, **_kwargs):
                self.style_guide = "Original Wix style guide"
                self.prompts = []
                self.contexts = []

            def _get_type_context(self, listing_type):
                return f"legacy context: {listing_type}"

            def generate_intro_html(self, _name, _city, _summary, listing_type):
                context = self._get_type_context(listing_type)
                self.contexts.append(context)
                return "legacy intro"

            def generate_long_description(self, _name, _city, _details, listing_type):
                context = self._get_type_context(listing_type)
                self.contexts.append(context)
                return "legacy long description"

            def _generate(self, prompt):
                self.prompts.append(prompt)
                if "detailed property description" in prompt:
                    return "<h2>Location</h2><p>First</p><p>Second</p>"
                if "final rental-details section" in prompt:
                    return "<h2>Rental details</h2><ul></ul>"
                return (
                    '<div style="text-align: center;"><h2>Rental details</h2>'
                    "<p>First</p><p>Second</p><p>Third</p></div>"
                )

            def generate_specs_and_roi(self, *_args, **_kwargs):
                raise AssertionError("rental must use the rental-adapted legacy section")

        with mock.patch.object(
            wix_content, "_legacy_writer_module",
            return_value=type("Legacy", (), {"GeminiRewriter": LegacyGemini}),
        ):
            writer = wix_content._new_rental_writer()
            intro = writer.generate_intro_html("Nalu", "Playa", "facts", "Rental")
            description = writer.generate_long_description("Nalu", "Playa", "details", "Rental")
            writer.generate_specs_and_roi(
                "Nalu", ["pool"], "Monthly rent: 12,900–15,900 MXN", "", "Lease term: 12 months",
                "Rental", source_facts="Studio, one bathroom", lot_area_range="",
            )

        self.assertEqual(intro.count("<p>"), 3)
        self.assertEqual(description.count("<p>"), 2)
        self.assertTrue(all("prospective tenants" in value for value in writer.contexts))
        self.assertIn("exactly three separate <p> paragraphs", writer.prompts[0])
        self.assertIn("exactly two separate <p> paragraphs", writer.prompts[1])
        self.assertIn("Amenities", writer.prompts[2])
        self.assertIn("Property Specifications", writer.prompts[2])
        self.assertIn("Rental Terms", writer.prompts[2])
        self.assertIn("12,900–15,900 MXN", writer.prompts[2])
        self.assertNotIn("Investment Analysis", writer.prompts[2])

    def test_rental_copy_is_monthly_and_contains_no_sale_or_investment_copy(self):
        writer = self._writer()
        with mock.patch.object(wix_content, "_new_rental_writer", return_value=writer), \
             mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content.db, "get_webflow_link", side_effect=AssertionError("CasaMigo lookup")), \
             mock.patch.object(wix_content, "_casamigo_property_url", side_effect=AssertionError("CasaMigo backlink")):
            generated = wix_content.generate_rental_content(self.dev, self.payload)

        self.assertIn("Casa Verde: Long-Term Two-Bedroom Rentals", generated["intro_html"])
        self.assertIn("25,000 MXN", generated["intro_html"])
        self.assertIn("Rental Units Design and Location", generated["description_html"])
        self.assertIn("Monthly rent: 25,000 MXN", generated["amenities_html"])
        self.assertIn("Monthly rent", generated["amenities_html"])
        self.assertIn("Lease term: 12 months", generated["amenities_html"])
        self.assertNotIn("Source:", generated["amenities_html"])
        self.assertNotIn("rental terms.pdf", generated["amenities_html"].casefold())
        self.assertNotIn("Renta mensual MXN 25,000 por mes", generated["amenities_html"])
        self.assertNotIn("350,000", generated["intro_html"] + generated["description_html"] + generated["amenities_html"])
        self.assertNotIn("Investment Analysis", generated["amenities_html"])
        self.assertNotIn("yield", generated["amenities_html"].casefold())
        writer.generate_intro_html.assert_called_once()
        writer.generate_long_description.assert_called_once()
        writer.generate_specs_and_roi.assert_called_once()
        self.assertEqual(writer.generate_intro_html.call_args.args[-1], "Rental")
        self.assertEqual(writer.generate_long_description.call_args.args[-1], "Rental")
        self.assertEqual(writer.generate_specs_and_roi.call_args.args[5], "Rental")

    def test_captioned_unit_photos_are_evidence_for_all_legacy_copy_passes(self):
        writer = self._writer()
        photo_docs = [{
            "drive_file_id": "bedroom-photo", "drive_name": "IMG_9175.JPG",
            "local_path": "/storage/nalu/images/bedroom.webp",
            "publicly_shareable": 1, "is_real_estate": 1,
            "caption_category": "interior",
            "caption": "Studio bedroom with a King bed and natural light",
        }]
        with mock.patch.object(wix_content, "_new_rental_writer", return_value=writer), \
             mock.patch.object(wix_content.db, "get_documents", return_value=photo_docs):
            wix_content.generate_rental_content(self.dev, self.payload)

        intro_summary = writer.generate_intro_html.call_args.args[2]
        long_description_source = writer.generate_long_description.call_args.args[2]
        amenities_source = writer.generate_specs_and_roi.call_args.kwargs["source_facts"]
        self.assertNotIn("Studio bedroom with a King bed", intro_summary)
        self.assertIn("Studio bedroom with a King bed", long_description_source)
        self.assertIn("Studio bedroom with a King bed", amenities_source)

    def test_wix_fields_use_rental_type_and_monthly_price_not_catalog_sale_price(self):
        writer = self._writer()
        with mock.patch.object(wix_content, "_new_rental_writer", return_value=writer), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_service.db, "get_webflow_link", side_effect=AssertionError("CasaMigo lookup")), \
             mock.patch.object(wix_content, "_casamigo_property_url", side_effect=AssertionError("CasaMigo backlink")), \
             mock.patch.object(wix_service, "_public_document_links", side_effect=AssertionError("CasaMigo PDF hosting")):
            generated = wix_content.generate_rental_content(self.dev, self.payload)
            fields = wix_service.build_fields(self.dev, self.payload, generated_content=generated)

        self.assertEqual(fields[wix_service.WIX_FIELD_BY_KEY["listing_type"]], "Rental")
        self.assertEqual(fields[wix_service.WIX_FIELD_BY_KEY["price"]], "25,000 MXN")
        self.assertEqual(fields[wix_service.WIX_FIELD_BY_KEY["price_range"]], "25,000 MXN")
        self.assertNotIn("350,000", fields[wix_service.WIX_FIELD_BY_KEY["price"]])

    def test_standard_wix_adapter_extracts_monthly_rent_instead_of_catalog_sale_price(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", encoding="utf-8", delete=False) as handle:
            handle.write("Renta mensual: MXN 25,000 por mes.")
            text_path = handle.name
        self.addCleanup(Path(text_path).unlink, missing_ok=True)
        documents = [{
            "dev_slug": "playa-rental", "drive_file_id": "rental-source",
            "drive_name": "Rental terms.pdf", "doc_type": "brochure",
            "publicly_shareable": 1, "text_path": text_path,
        }]

        with mock.patch.object(wix_service.db, "get_documents", return_value=documents):
            payload = wix_service._rental_payload(self.dev, {
                "structured": {"listing_type": "Rental", "price_range": "USD 350,000"},
                "development": {"status": "Rental", "price_range": "USD 350,000"},
            })

        self.assertIsNone(payload["structured"]["price_range"])
        self.assertEqual(payload["structured"]["rental_price"]["amount"], 25000)
        self.assertEqual(payload["structured"]["monthly_rent_display"], "25,000 MXN")
        self.assertIsNone(payload["development"]["price_range"])

    def test_rental_payload_clears_purchase_price_fields(self):
        # Exercise the script overlay with deterministic rent extraction.
        with mock.patch.object(script.rental_listing, "extract_monthly_rent", return_value=self.rent):
            payload, rent = script.build_rental_payload(dict(self.dev), self.payload, [])
        self.assertEqual(payload["development"]["status"], "Rental")
        self.assertIsNone(payload["development"]["price_range"])
        self.assertIsNone(payload["structured"]["price_range"])
        self.assertEqual(payload["structured"]["rental_price"], rent)

    def test_rental_source_facts_override_empty_catalog_dimensions(self):
        source_facts = {
            "unit_types": "Studio", "bedrooms_min": 0, "bedrooms_max": 0,
            "bathrooms": 1, "description": "A studio with a King bed and kitchenette.",
            "region": "Luis Donaldo Colosio",
        }
        with mock.patch.object(script.rental_listing, "extract_monthly_rent", return_value=self.rent), \
             mock.patch.object(script.rental_listing, "extract_rental_source_facts", return_value=source_facts), \
             mock.patch.object(script.rental_listing, "extract_rental_property_type", return_value="Condo"):
            payload, _ = script.build_rental_payload(dict(self.dev), {
                "structured": {"description": None, "bathrooms": None},
                "development": {},
            }, [])
        self.assertEqual(payload["structured"]["unit_types"], "Studio")
        self.assertEqual(payload["structured"]["bedrooms_min"], 0)
        self.assertEqual(payload["structured"]["bathrooms"], 1)
        self.assertEqual(payload["development"]["property_type"], "Condo")
        self.assertEqual(payload["development"]["zone"], "Luis Donaldo Colosio")
        self.assertIn("King bed", payload["structured"]["description"])

    def test_wix_fields_show_studio_bathroom_title_case_and_google_map(self):
        dev = {
            **self.dev, "name": "NALU PLAYA DEL CARMEN", "property_type": "Condo",
            "gmaps_lat": 20.6433593, "gmaps_lng": -87.0623452,
            "gmaps_url": "https://maps.app.goo.gl/62cRcpXWBpQcyq4N6",
        }
        payload = {
            "development": {"property_type": "Condo"},
            "structured": {
                "listing_type": "Rental", "rental_price": self.rent,
                "unit_types": "Studio", "bedrooms_min": 0, "bedrooms_max": 0,
                "bathrooms": 1, "description": "Nalu Condominiums studios with a King bed.",
            },
        }
        writer = self._writer()
        with mock.patch.object(wix_content, "_new_rental_writer", return_value=writer), \
             mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_service.db, "get_documents", return_value=[]):
            generated = wix_content.generate_rental_content(dev, payload)
            fields = wix_service.build_fields(dev, payload, generated_content=generated)
        self.assertEqual(fields["title"], "Nalu")
        self.assertEqual(fields["title12"], "Nalu for Rent")
        self.assertNotIn("Playa del Carmen", fields["title12"])
        self.assertEqual(fields["housingType"], ["Condo"])
        self.assertEqual(fields["bed"], "Studio")
        self.assertEqual(fields["bath"], "1")
        self.assertIn("Layout:</strong> Studio", fields["introduction22"])
        self.assertNotIn("Built area", fields["introduction22"])
        self.assertIn("View location on Google Maps", fields["introduction22"])

    def test_one_url_orchestrator_calls_wix_and_never_webflow(self):
        url = "https://drive.google.com/drive/folders/abcdefghij1234567890"
        mapping = {"folder_id": "abcdefghij1234567890"}
        with mock.patch.object(script.rental_listing, "normalize_drive_folder_url",
                               return_value=(mapping["folder_id"], url)), \
             mock.patch.object(script, "_rental_development", return_value=(dict(self.dev), mapping)), \
             mock.patch.object(script, "_ingest_and_extract", return_value={"ingest_job_id": 1}), \
             mock.patch.object(script.db, "get_development", return_value=dict(self.dev)), \
             mock.patch.object(script.db, "get_documents", return_value=[]), \
             mock.patch.object(script.catalog, "build_payload", return_value=self.payload), \
             mock.patch.object(script.rental_listing, "extract_monthly_rent", return_value=self.rent), \
             mock.patch.object(script.wix_content, "get_or_generate", return_value={
                 "seo_title": "Casa Verde for Rent", "meta_description": "Monthly rent",
                 "intro_html": "intro", "description_html": "description",
                 "amenities_html": "rental details",
             }), \
             mock.patch.object(script.wix_service, "sync_development", return_value={
                 "status": "succeeded", "action": "created", "item_id": "wix-rental",
             }) as wix_sync:
            result = script.create_rental_listing(url)

        self.assertFalse(result["casamigo_listing_created"])
        self.assertFalse(result["webflow_listing_created"])
        self.assertFalse(hasattr(script, "webflow_service"))
        wix_sync.assert_called_once()


if __name__ == "__main__":
    unittest.main()
