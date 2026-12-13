# -*- coding: utf-8 -*-
"""Tests for the Spanish Wix translation-content writer."""
import unittest
from unittest import mock

from mcp_server import llm_chain, llm_provider, wix_translation


def _response(content, finish_reason=None):
    return {"choices": [{"message": {"content": content},
                         "finish_reason": finish_reason}]}


def _provider(name):
    return llm_provider.Provider(
        name=name, base_url="https://example.test/v1", api_key="unused",
        model="deepseek-v4.1-flash",
    )


# The live Headless `Listings` collection, read from
# `wix-data/v2/collections/Listings` on 2026-12-13 (keys and types as returned).
# A fixture, not production data: the contract being pinned is that the Spanish
# writer keys its values by *these* names, never by the retired Editor ones.
LISTINGS_SCHEMA = {
    "title": "TEXT", "slug": "TEXT", "city": "TEXT", "neighbourhood": "TEXT",
    "propertyTypes": "ARRAY_STRING", "saleStatus": "TEXT", "currency": "TEXT",
    "priceFrom": "NUMBER", "priceTo": "NUMBER", "priceOnRequest": "BOOLEAN",
    "priceNote": "TEXT", "pricePeriod": "TEXT", "priceShape": "SHORT_TEXT",
    "bedsFrom": "NUMBER", "bedsTo": "NUMBER", "baths": "NUMBER",
    "builtArea": "NUMBER", "summary": "TEXT", "description": "RICH_TEXT",
    "metaDescription": "TEXT", "notice": "TEXT", "noticeEs": "TEXT",
    "warning": "TEXT", "warningEs": "TEXT", "titleEs": "TEXT",
    "summaryEs": "TEXT", "descriptionEs": "RICH_TEXT", "metaDescriptionEs": "TEXT",
    "developer": "TEXT", "developerSlug": "TEXT", "published": "BOOLEAN",
    "heroImage": "MEDIA_IMAGE", "gallery": "MEDIA_GALLERY", "videoUrl": "URL",
    "latitude": "NUMBER", "longitude": "NUMBER", "address": "TEXT",
    "priceHistory": "TEXT", "_id": "TEXT",
}

# Keys the retired Editor `Recipes` collection used. If any of these is produced
# for the Headless target, the Spanish content is written into fields the site
# does not read and the /es page silently falls back to English.
EDITOR_ONLY_KEYS = {
    "title1", "title2", "title12", "shortDescription", "shortDescription1",
    "introduction2", "introduction22", "priceRange", "type", "bed", "bath",
    "price", "category", "availability", "priceDetail", "location", "location1",
}


class SpanishListingsFieldMappingTest(unittest.TestCase):
    """The Spanish values must be keyed by the Headless `Listings` fields."""

    def headless_fields(self):
        return {
            "title": "AAK G01",
            "slug": "aak-g01---tulum",
            "city": "tulum",
            "priceFrom": 120000.0,
            "priceTo": 180000.0,
            "priceShape": "from",
            "priceNote": "From $120,000 USD",
            "pricePeriod": "total",
            "currency": "USD",
            "saleStatus": "resale",
            "propertyTypes": ["condo"],
            "bedsFrom": 1,
            "bedsTo": 2,
            "baths": 1.0,
            "builtArea": 68.0,
            "summary": "English intro, plain text",
            "description": "<h2>English</h2><p>body</p>",
            "metaDescription": "English meta",
            "notice": "Price as of 2026-11-01",
            "noticeEs": "Precio con fecha del 1 de noviembre de 2026",
            "warning": "English buyer warning",
            "warningEs": "Advertencia para el comprador",
            "published": True,
            "heroImage": "wix:image://v1/abc.jpg/abc.jpg#originWidth=1200",
        }

    def generated(self):
        return {
            "seo_title": "AAK G01 | Departamento de 1 recámara en Tulum",
            "meta_description": "AAK G01, departamento en reventa en Tulum: 68 m².",
            "intro_html": '<div style="text-align: center;"><h2>AAK G01</h2><p>Introducción</p></div>',
            "description_html": "<h2>Descripción</h2><p>Cuerpo</p>",
            "amenities_html": "<h2>Amenidades</h2><ul><li>Alberca</li></ul>",
            "price_display": "Desde $120,000 USD",
        }

    def values(self, **kwargs):
        kwargs.setdefault("source", {"city": "Tulum"})
        kwargs.setdefault("target", "headless")
        return wix_translation.translation_fields(
            self.headless_fields(), self.generated(), **kwargs,
        )

    def test_every_key_is_a_field_of_the_listings_collection(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        self.assertTrue(values)
        unknown = sorted(set(values) - set(LISTINGS_SCHEMA))
        self.assertEqual(unknown, [], "Spanish values keyed outside the collection")

    def test_no_editor_only_key_is_produced(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        self.assertEqual(sorted(set(values) & EDITOR_ONLY_KEYS), [])

    def test_spanish_description_keeps_the_bundle_html_in_the_rich_text_field(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        self.assertEqual(
            values["description"],
            self.generated()["description_html"] + self.generated()["amenities_html"],
        )
        self.assertIn("<h2>Amenidades</h2>", values["description"])

    def test_meta_and_summary_are_plain_text_in_their_text_columns(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        self.assertEqual(values["metaDescription"], self.generated()["meta_description"])
        self.assertNotIn("<", values["summary"])
        self.assertIn("Introducción", values["summary"])

    def test_notice_and_warning_carry_the_rows_spanish_copy(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        self.assertEqual(values["notice"], "Precio con fecha del 1 de noviembre de 2026")
        self.assertEqual(values["warning"], "Advertencia para el comprador")
        self.assertNotIn("English", values["notice"])
        self.assertNotIn("English", values["warning"])

    def test_price_note_is_spanish_and_the_amount_is_unchanged(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        self.assertEqual(values["priceNote"], "Desde $120,000 USD")
        self.assertIn("120,000", values["priceNote"])

    def test_typed_language_neutral_values_are_not_translated(self):
        values = self.values(schema=LISTINGS_SCHEMA)
        for key in ("priceFrom", "priceTo", "priceShape", "pricePeriod", "currency",
                    "saleStatus", "propertyTypes", "bedsFrom", "bedsTo", "baths",
                    "builtArea", "slug", "city", "published", "heroImage",
                    "developerSlug", "titleEs", "descriptionEs"):
            self.assertNotIn(key, values)

    def test_a_field_the_collection_lacks_is_omitted_not_forced_elsewhere(self):
        schema = {key: value for key, value in LISTINGS_SCHEMA.items()
                  if key not in {"description", "notice", "warning"}}
        values = self.values(schema=schema)
        self.assertNotIn("description", values)
        self.assertNotIn("notice", values)
        self.assertNotIn("warning", values)
        self.assertNotIn("description_html", values)
        self.assertNotIn("introduction2", values)
        self.assertIn("metaDescription", values)

    def test_a_plain_text_column_receives_no_html(self):
        schema = dict(LISTINGS_SCHEMA, description="TEXT", summary="TEXT")
        values = self.values(schema=schema)
        self.assertNotIn("<", values["description"])
        self.assertNotIn("<", values["summary"])
        self.assertIn("Alberca", values["description"])

    def test_the_default_target_follows_the_configured_listing_collection(self):
        with mock.patch.object(wix_translation.config, "WIX_HEADLESS_ENABLED", False):
            values = wix_translation.translation_fields(
                self.headless_fields(), self.generated(), source={"city": "Tulum"},
            )
        self.assertIn("title1", values)
        self.assertIn("introduction2", values)


class SpanishEditorFieldMappingTest(unittest.TestCase):
    """The legacy Editor target keeps its own field names when it is selected."""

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

    def values(self, **kwargs):
        kwargs.setdefault("source", {"city": "Tulum"})
        kwargs.setdefault("target", "editor")
        return wix_translation.translation_fields(
            self.base_fields(), self.generated(), **kwargs,
        )

    def test_prose_fields_use_the_spanish_copy_on_their_own_keys(self):
        values = self.values()
        self.assertEqual(values["title2"], "AAK G01 | Departamento de 1 recámara en Tulum")
        self.assertEqual(values["shortDescription"], "<p>Introducción</p>")
        self.assertEqual(values["introduction2"], "<p>Descripción</p>")
        self.assertEqual(values["introduction22"], "<h2>Amenidades</h2><ul><li>Alberca</li></ul>")
        self.assertEqual(values["shortDescription1"], self.generated()["meta_description"])
        self.assertEqual(values["metaDescription"], self.generated()["meta_description"])
        self.assertEqual(values["title1"], '<p class="font_8"><strong>AAK G01</strong></p>')

    def test_the_editor_target_does_not_produce_headless_keys(self):
        values = self.values()
        for key in ("summary", "description", "notice", "priceNote", "saleStatus"):
            self.assertNotIn(key, values)

    def test_language_neutral_and_non_text_fields_are_left_to_the_primary_locale(self):
        values = self.values()
        for key in ("url", "location", "location1", "image", "videoUrl", "_id"):
            self.assertNotIn(key, values)

    def test_listing_type_and_studio_bedroom_are_translated(self):
        values = self.values()
        self.assertEqual(values["type"], "Reventa")
        self.assertEqual(values["bed"], "Estudio")

    def test_price_prefix_is_spanish_but_the_amount_is_unchanged(self):
        values = self.values()
        self.assertEqual(values["price"], "Desde $120,000 USD")
        self.assertEqual(values["priceRange"], "Desde $120,000 USD")

    def test_unknown_listing_type_is_carried_through_rather_than_guessed(self):
        fields = self.base_fields()
        fields["type"] = "Lease To Own"
        values = wix_translation.translation_fields(
            fields, self.generated(), source={"city": "Tulum"}, target="editor",
        )
        self.assertEqual(values["type"], "Lease To Own")

    def test_rental_type_maps_to_renta(self):
        fields = self.base_fields()
        fields["type"] = "Rental"
        values = wix_translation.translation_fields(
            fields, self.generated(), source={"city": "Tulum"}, target="editor",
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

        def fake_generate(prompt):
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


class SpanishWriterBudgetTest(unittest.TestCase):
    """The writer's budget, not a content defect.

    With the 600-1,400-token caps this module used to send, `deepseek-v4.1-flash`
    spent the whole cap reasoning and answered `finish_reason='length'` with empty
    content, so every Spanish section failed and the bilingual site fell back to
    English. The budget is now explicit and large, reasoning is requested off, a
    truncated answer is retried once with more room, and partial HTML is never
    returned as copy.
    """

    def generate(self, answers, providers=("provider-a",)):
        chain = [_provider(name) for name in providers]
        with mock.patch.object(wix_translation, "_providers", return_value=chain), \
                mock.patch.object(llm_chain, "chat", side_effect=answers) as chat:
            try:
                return wix_translation._generate("PROMPT"), chat
            except wix_translation.WixTranslationError as exc:
                return exc, chat

    def test_a_truncated_section_is_retried_with_more_room_and_the_retry_is_used(self):
        answers = [
            (_response("<p>a mitad de la oración", "length"), _provider("provider-a")),
            (_response("<p>sección completa</p>", "stop"), _provider("provider-a")),
        ]
        text, chat = self.generate(answers)

        self.assertEqual(text, "<p>sección completa</p>")
        budgets = [call.kwargs["payload"]["max_tokens"]
                   for call in chat.call_args_list]
        self.assertEqual(budgets, [wix_translation.MAX_OUTPUT_TOKENS,
                                   wix_translation.RETRY_OUTPUT_TOKENS])
        self.assertGreater(wix_translation.MAX_OUTPUT_TOKENS, 1400)

    def test_reasoning_is_requested_off_and_the_budget_is_explicit(self):
        with mock.patch.object(wix_translation.config, "TEXT_DISABLE_THINKING", True):
            _text, chat = self.generate([(_response("<p>ok</p>", "stop"), _provider("provider-a"))])

        payload = chat.call_args.kwargs["payload"]
        self.assertEqual(payload["reasoning"], {"enabled": False})
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["temperature"], 0.0)
        self.assertNotIn("model", payload)  # the chain assigns the provider's model

    def test_truncation_twice_is_an_error_and_no_partial_copy_is_returned(self):
        truncated = (_response("<p>media oración", "length"), _provider("provider-a"))
        result, chat = self.generate([truncated, truncated])

        self.assertIsInstance(result, wix_translation.WixTranslationError)
        message = str(result)
        self.assertIn("finish_reason=length", message)
        self.assertNotIn("shareable", message)  # not reported as missing source
        self.assertNotIn("media oración", message)
        self.assertEqual(chat.call_count, 2)

    def test_a_content_filtered_answer_is_refused_without_a_retry(self):
        filtered = (_response("recortado", "content_filter"), _provider("provider-a"))
        result, chat = self.generate([filtered])

        self.assertIsInstance(result, wix_translation.WixTranslationError)
        self.assertIn("content_filter", str(result))
        self.assertEqual(chat.call_count, 1)

    def test_the_next_provider_answers_when_the_first_cannot(self):
        answers = [
            llm_chain.LLMUnavailable("provider-a: 402 insufficient balance"),
            (_response("<p>desde el segundo</p>", "stop"), _provider("provider-b")),
        ]
        text, chat = self.generate(answers, providers=("provider-a", "provider-b"))

        self.assertEqual(text, "<p>desde el segundo</p>")
        pinned = [call.kwargs["providers"][0].name for call in chat.call_args_list]
        self.assertEqual(pinned, ["provider-a", "provider-b"])

    def test_an_empty_answer_moves_to_the_next_provider_instead_of_being_stored(self):
        answers = [
            (_response("   ", "stop"), _provider("provider-a")),
            (_response("<p>completo</p>", "stop"), _provider("provider-b")),
        ]
        text, _chat = self.generate(answers, providers=("provider-a", "provider-b"))
        self.assertEqual(text, "<p>completo</p>")

    def test_no_configured_provider_is_a_writer_failure(self):
        with mock.patch.object(wix_translation, "_providers", return_value=[]):
            with self.assertRaisesRegex(
                wix_translation.WixTranslationError, "not a missing source",
            ):
                wix_translation._generate("PROMPT")

    def test_a_real_empty_source_keeps_its_own_message(self):
        dev = {"slug": "x", "name": "X", "location": "Tulum"}
        payload = {"structured": {}, "development": {}}
        with mock.patch.object(
            wix_translation.wix_content, "legacy_source_payload",
            return_value={
                "development_name": "X", "city": "Tulum",
                "summary": "", "details": "", "listing_type": "Resale",
                "source_hash": "h", "amenities_list": [],
            },
        ), mock.patch.object(
            wix_translation, "_generate",
            side_effect=AssertionError("no model call without source text"),
        ):
            with self.assertRaisesRegex(
                wix_translation.WixTranslationError, "No shareable source text",
            ):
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
