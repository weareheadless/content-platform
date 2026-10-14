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

    def test_rental_copy_is_monthly_and_contains_no_sale_or_investment_copy(self):
        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
             mock.patch.object(wix_content.db, "get_webflow_link", side_effect=AssertionError("CasaMigo lookup")), \
             mock.patch.object(wix_content, "_casamigo_property_url", side_effect=AssertionError("CasaMigo backlink")):
            generated = wix_content.generate_rental_content(self.dev, self.payload)

        self.assertIn("Casa Verde for Rent", generated["intro_html"])
        self.assertIn("25,000 MXN", generated["intro_html"])
        self.assertIn("About Casa Verde", generated["description_html"])
        self.assertIn("Monthly rent:</strong> 25,000 MXN", generated["amenities_html"])
        self.assertIn("Monthly rent", generated["amenities_html"])
        self.assertIn("Lease term:</strong> 12 months", generated["amenities_html"])
        self.assertNotIn("Source:", generated["amenities_html"])
        self.assertNotIn("rental terms.pdf", generated["amenities_html"].casefold())
        self.assertNotIn("Renta mensual MXN 25,000 por mes", generated["amenities_html"])
        self.assertNotIn("350,000", generated["intro_html"] + generated["description_html"] + generated["amenities_html"])
        self.assertNotIn("Investment Analysis", generated["amenities_html"])
        self.assertNotIn("yield", generated["amenities_html"].casefold())

    def test_wix_fields_use_rental_type_and_monthly_price_not_catalog_sale_price(self):
        with mock.patch.object(wix_service.db, "get_documents", return_value=[]), \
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
        with mock.patch.object(wix_content.db, "get_documents", return_value=[]), \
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
