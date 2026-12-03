# -*- coding: utf-8 -*-
"""Tests for the Spanish Wix translation-content writer."""
import unittest
from unittest import mock

from mcp_server import wix_translation


class SpanishFieldMappingTest(unittest.TestCase):
    def base_fields(self):
        return {
            "title": "AAK G01",
            "title1": '<p class="font_8"><strong>AAK G01</strong></p>',
            "title2": "AAK G01 | 1 BR Condo in Tulum",
            "shortDescription": "<p>English intro</p>",
            "shortDescription1": "English meta",
            "metaDescription": "English meta",
            "introduction2": "<p>English description</p>",
            "introduction22": "<p>English amenities</p>",
            "type": "Resale",
            "bed": "Studio",
            "bath": "1",
            "price": "From $120,000 USD",
            "priceRange": "From $120,000 USD",
            "location": "Tulum",
            "location1": "Region 15",
            "url": "https://www.example.com/real-estate-listings/aak-g01---tulum",
        }

    def generated(self):
        return {
            "seo_title": "AAK G01 | Departamento de 1 recámara en Tulum",
            "meta_description": "AAK G01, departamento en reventa en Tulum: 68 m².",
            "intro_html": "<p>Introducción</p>",
            "description_html": "<p>Descripción</p>",
            "amenities_html": "<h2>Amenidades</h2><ul><li>Alberca</li></ul>",
        }

    def test_prose_fields_use_the_spanish_copy(self):
        values = wix_translation.translation_fields(
            self.base_fields(), self.generated(),
            source={"city": "Tulum"},
        )
        self.assertEqual(values["title2"], "AAK G01 | Departamento de 1 recámara en Tulum")
        self.assertEqual(values["shortDescription"], "<p>Introducción</p>")
        self.assertEqual(values["introduction2"], "<p>Descripción</p>")
        self.assertEqual(values["introduction22"], "<h2>Amenidades</h2><ul><li>Alberca</li></ul>")
        self.assertEqual(values["shortDescription1"], self.generated()["meta_description"])
        self.assertEqual(values["metaDescription"], self.generated()["meta_description"])

    def test_language_neutral_and_non_text_fields_are_left_to_the_primary_locale(self):
        values = wix_translation.translation_fields(
            self.base_fields(), self.generated(), source={"city": "Tulum"},
        )
        for key in ("url", "location", "location1", "image", "videoUrl", "_id"):
            self.assertNotIn(key, values)

    def test_listing_type_and_studio_bedroom_are_translated(self):
        values = wix_translation.translation_fields(
            self.base_fields(), self.generated(), source={"city": "Tulum"},
        )
        self.assertEqual(values["type"], "Reventa")
        self.assertEqual(values["bed"], "Estudio")

    def test_price_prefix_is_spanish_but_the_amount_is_unchanged(self):
        values = wix_translation.translation_fields(
            self.base_fields(), self.generated(), source={"city": "Tulum"},
        )
        self.assertEqual(values["price"], "Desde $120,000 USD")
        self.assertEqual(values["priceRange"], "Desde $120,000 USD")

    def test_unknown_listing_type_is_carried_through_rather_than_guessed(self):
        fields = self.base_fields()
        fields["type"] = "Lease To Own"
        values = wix_translation.translation_fields(
            fields, self.generated(), source={"city": "Tulum"},
        )
        self.assertEqual(values["type"], "Lease To Own")

    def test_rental_type_maps_to_renta(self):
        fields = self.base_fields()
        fields["type"] = "Rental"
        values = wix_translation.translation_fields(
            fields, self.generated(), source={"city": "Tulum"},
        )
        self.assertEqual(values["type"], "Renta")


class SpanishCopyTest(unittest.TestCase):
    def test_bedroom_phrase_pluralizes(self):
        self.assertEqual(
            wix_translation._spanish_bedrooms({"bedrooms_min": 1, "bedrooms_max": 1}),
            "1 recámara",
        )
        self.assertEqual(
            wix_translation._spanish_bedrooms({"bedrooms_min": 2, "bedrooms_max": 3}),
            "2-3 recámaras",
        )
        self.assertIsNone(wix_translation._spanish_bedrooms({}))

    def test_specs_section_is_built_from_typed_facts_in_spanish(self):
        source = {
            "size_m2_min": 68, "size_m2_max": 68,
            "bedrooms_min": 1, "bedrooms_max": 1,
            "bathrooms": 1, "garage_spaces": 2,
        }
        section = wix_translation._spanish_specs_section(source, {}, "MXN 2,600,000")
        self.assertIn("<h2>Especificaciones del inmueble</h2>", section)
        self.assertIn("68 m²", section)
        self.assertIn("1 recámara", section)
        self.assertIn("1 baño", section)
        self.assertIn("2 estacionamientos", section)
        self.assertIn("MXN 2,600,000", section)
        self.assertNotIn("Bedrooms", section)

    def test_specs_section_is_omitted_without_facts(self):
        self.assertEqual(wix_translation._spanish_specs_section({}, {}, None), "")

    def test_seo_title_drops_the_connector_without_a_property_type(self):
        title = wix_translation._spanish_seo_title(
            {"development_name": "Kokoon Bohemio", "city": "Tulum",
             "bedrooms_min": 4, "bedrooms_max": 4},
            {},
        )
        self.assertEqual(title, "Kokoon Bohemio | 4 recámaras en Tulum")

    def test_seo_title_and_meta_respect_their_length_limits(self):
        source = {
            "development_name": "A Very Long Development Name Example Residences",
            "city": "Playa del Carmen", "bedrooms_min": 2, "bedrooms_max": 3,
            "size_m2_min": 120, "lot_area_m2_min": 200, "bathrooms": 3,
            "garage_spaces": 2,
        }
        title = wix_translation._spanish_seo_title(source, {"property_type": "Condo"})
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, "Desde $200,000 USD",
        )
        self.assertLessEqual(len(title), 60)
        self.assertLessEqual(len(meta), 155)

    def test_generation_defaults_an_unclassified_listing_to_presale(self):
        dev = {"slug": "x", "name": "X", "location": "Tulum"}
        payload = {"structured": {}, "development": {}}
        seen = []

        def fake_generate(prompt, max_tokens=1200):
            seen.append(prompt)
            return "<p>copy</p>"

        with mock.patch.object(
            wix_translation.wix_content, "legacy_source_payload",
            return_value={
                "development_name": "X", "city": "Tulum",
                "summary": "s", "details": "d", "listing_type": None,
                "source_hash": "h", "amenities_list": [],
            },
        ), mock.patch.object(wix_translation, "_generate", fake_generate):
            content = wix_translation.generate_spanish_content(dev, payload)
        self.assertTrue(seen)
        self.assertIn("PREVENTA", seen[0])
        self.assertTrue(content["intro_html"])

    def test_generation_refuses_a_rental_only_when_type_cannot_be_resolved(self):
        dev = {"slug": "x", "name": "X", "location": "Tulum"}
        payload = {"structured": {}, "development": {}}
        with mock.patch.object(
            wix_translation.wix_content, "legacy_source_payload",
            return_value={
                "development_name": "X", "city": "Tulum",
                "summary": "s", "details": "d", "listing_type": "Lease To Own",
                "source_hash": "h", "amenities_list": [],
            },
        ), mock.patch.object(wix_translation.config, "DEFAULT_LISTING_TYPE", "unknown"):
            with self.assertRaises(wix_translation.WixTranslationError):
                wix_translation.generate_spanish_content(dev, payload)


class SpanishContentApiTest(unittest.TestCase):
    def test_a_missing_schema_is_created_not_refused(self):
        """Wix never creates a schema for a custom collection — we must.

        There is no "add the collection" control in the Translation Manager for a
        Headless collection, so the old message sent operators to a screen that
        could not satisfy it. Confirmed 2026-12-03: 1000 schemas returned, every
        one GLOBAL, zero SITE. The schema is now created on first use.
        """
        wix_translation._SCHEMA_CACHE.clear()
        seen = {}

        def fake_request(method, url, **kwargs):
            if method is wix_translation.requests.post and url.endswith("/schemas"):
                seen["body"] = kwargs.get("json")
                return {"schema": {"id": "created-schema"}}
            return {"schemas": []}

        with mock.patch.object(wix_translation, "_request", side_effect=fake_request):
            schema_id = wix_translation.listings_schema_id()

        self.assertEqual(schema_id, "created-schema")
        key = seen["body"]["schema"]["key"]
        self.assertEqual(key["scope"], "SITE")
        self.assertEqual(key["entityType"], wix_translation.config.WIX_LISTINGS_COLLECTION)
        self.assertIn("title", seen["body"]["schema"]["fields"])

    def test_schema_creation_can_be_refused_without_creating_it(self):
        wix_translation._SCHEMA_CACHE.clear()

        def fake_request(method, url, **kwargs):
            if method is wix_translation.requests.post:
                raise AssertionError("create=False must never create a schema")
            return {"schemas": []}

        with mock.patch.object(wix_translation, "_request", side_effect=fake_request):
            with self.assertRaisesRegex(
                wix_translation.WixTranslationError, "no translation schema",
            ):
                wix_translation.listings_schema_id(create=False)

    def test_existing_content_is_updated_by_key_instead_of_duplicated(self):
        wix_translation._SCHEMA_CACHE["Listings"] = "schema-1"
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append(url)
            if url.endswith("/contents/query"):
                return {"contents": [{"id": "content-1", "locale": "es"}]}
            return {}

        with mock.patch.object(wix_translation, "_request", side_effect=fake_request):
            with mock.patch.object(
                wix_translation, "existing_content",
                side_effect=[
                    {"id": "content-1"},
                    {"id": "content-1",
                     "fields": {"title2": {"textValue": "Título"}}},
                ],
            ):
                wix_translation.write_content("item-1", {"title2": "Título"})
        self.assertTrue(
            any(url.endswith("/bulk/contents/update-by-key") for url in calls),
        )
        self.assertFalse(any(url.endswith("/contents") for url in calls))

    def test_new_item_creates_translation_content(self):
        wix_translation._SCHEMA_CACHE["Listings"] = "schema-1"
        seen = {}

        def fake_request(method, url, **kwargs):
            if url.endswith("/contents"):
                seen["body"] = kwargs.get("json")
                return {"content": {"id": "content-2"}}
            return {}

        with mock.patch.object(wix_translation, "_request", side_effect=fake_request):
            with mock.patch.object(wix_translation, "existing_content", return_value=None):
                wix_translation.write_content("item-2", {"title2": "Título"})
        self.assertEqual(seen["body"]["content"]["entityId"], "item-2")
        self.assertEqual(seen["body"]["content"]["locale"], "es")
        self.assertEqual(seen["body"]["content"]["fields"]["title2"]["textValue"], "Título")

    def test_sync_verifies_the_written_fields(self):
        dev = {"slug": "aak-g01", "name": "AAK G01", "location": "Tulum"}
        payload = {"structured": {"listing_type": "Resale"}}
        with mock.patch.object(
            wix_translation, "get_or_generate",
            return_value={"seo_title": "Título", "meta_description": "Meta",
                          "intro_html": "<p>i</p>", "description_html": "<p>d</p>",
                          "amenities_html": "<p>a</p>"},
        ), mock.patch.object(
            wix_translation.wix_content, "legacy_source_payload",
            return_value={"city": "Tulum"},
        ), mock.patch.object(
            wix_translation, "write_content",
            return_value={"id": "c1", "publishStatus": "PUBLISHED",
                          "fields": {"title2": {"textValue": "Título"}}},
        ):
            with self.assertRaisesRegex(
                wix_translation.WixTranslationError, "did not store",
            ):
                wix_translation.sync_translation(
                    dev, payload, "item-1",
                    fields={"title": "AAK G01", "type": "Resale"},
                    content={},
                )


if __name__ == "__main__":
    unittest.main()
