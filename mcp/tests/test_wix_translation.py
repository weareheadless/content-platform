# -*- coding: utf-8 -*-
"""Tests for the Spanish Wix translation-content writer."""
import unittest
from unittest import mock

from mcp_server import llm_chain, llm_provider, wix_translation, wix_writer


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
        # A count is the unit's own fact; this fixture is one unit (68 m2, 1 bed).
        payload = {"structured": {"subject_kind": "unit"}}
        section = wix_translation._spanish_specs_section(source, payload, "MXN 2,600,000")
        self.assertIn("<h2>Especificaciones del inmueble</h2>", section)
        self.assertIn("68 m²", section)
        self.assertIn("1 recámara", section)
        self.assertIn("1 baño", section)
        self.assertIn("2 estacionamientos", section)
        self.assertIn("MXN 2,600,000", section)
        self.assertNotIn("Bedrooms", section)

    def test_a_development_states_a_range_and_not_one_units_count(self):
        source = {"size_m2_min": 60, "size_m2_max": 120,
                  "bedrooms_min": 1, "bedrooms_max": 3,
                  "bathrooms": 1, "garage_spaces": 2}
        payload = {"structured": {"subject_kind": "development",
                                  "bathrooms": [1, 2]}}
        section = wix_translation._spanish_specs_section(source, payload, "$200,000")
        # One unit's bathroom count is not the development's fact.
        self.assertNotIn("1 baño", section)
        self.assertIn("1-2 baños", section)
        # A single garage count is likewise not stated for a development.
        self.assertNotIn("estacionamiento", section)

    def test_specs_section_states_nd_without_facts(self):
        section = wix_translation._spanish_specs_section({}, {}, None)
        self.assertIn("<h2>Especificaciones del inmueble</h2>", section)
        self.assertIn("<strong>Área:</strong> N/D", section)
        self.assertIn("<strong>Recámaras:</strong> N/D", section)
        self.assertIn("<strong>Baños:</strong> N/D", section)
        self.assertIn("<strong>Estacionamientos:</strong> N/D", section)
        self.assertIn("<strong>Entrega:</strong> N/D", section)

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


class SpanishMetaSubjectScopeTest(unittest.TestCase):
    """The /es meta describes the subject the listing is, and nothing smaller.

    Measured 2026-12-13: `es.meta_description` was the single most frequent refusal
    across 56 real publications (33 findings), always because the deterministic
    block described the wrong subject — akasha called a "departamento" with one
    unit's 262.45 m² and 2 bathrooms, idilik's December-2025 delivery called
    "entrega inmediata", ixuh's 1–2 bedroom development given one bathroom. The
    block is built from typed facts, so the rules live here rather than in an edit
    to the generated sentence.
    """

    def test_a_development_states_its_area_range_not_the_smallest_units_area(self):
        source = {"development_name": "Idilik Residences", "city": "Playa del Carmen",
                  "unit_types": "1 Bedroom", "bedrooms_min": 1, "bedrooms_max": 2,
                  "bathrooms": 1, "size_m2_min": 51.73, "size_m2_max": 122.75,
                  "listing_type": "Presale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, None, subject_kind="development",
        )
        self.assertIn("51.73 a 122.75 m²", meta)
        self.assertNotIn("51.73 m²", meta)
        self.assertIn("1 a 2 recámaras", meta)

    def test_a_development_never_states_one_units_bathroom_or_parking_count(self):
        source = {"development_name": "Ixuh", "city": "Playa del Carmen",
                  "unit_types": "1 Bedroom", "bedrooms_min": 1, "bedrooms_max": 2,
                  "bathrooms": 1, "garage_spaces": 2, "listing_type": "Presale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, None, subject_kind="development",
        )
        self.assertIn("recámaras", meta)
        self.assertNotIn("baño", meta)
        self.assertNotIn("estacionamiento", meta)

    def test_a_mixed_development_is_not_called_an_apartment(self):
        source = {"development_name": "Akasha", "city": "Tulum",
                  "unit_types": "3-bedroom houses, 9 apartments",
                  "bedrooms_min": 1, "bedrooms_max": 3, "bathrooms": 2,
                  "size_m2_min": 262.45, "size_m2_max": 295.0,
                  "listing_type": "ForSale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Casas"}, None, subject_kind="development",
        )
        self.assertNotIn("departamento", meta)
        self.assertNotIn("casa", meta.split(":")[0])
        self.assertIn("desarrollo residencial de 1 a 3 recámaras", meta)

    def test_a_presale_never_claims_immediate_delivery(self):
        source = {"development_name": "Ixuh", "city": "Playa del Carmen",
                  "unit_types": "1 Bedroom", "bedrooms_min": 1, "bedrooms_max": 2,
                  "listing_type": "Presale"}
        # The delivery column reads "Inmediata" for this presale; the class decides.
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo", "delivery": "Inmediata"}, None,
            subject_kind="development",
        )
        self.assertNotIn("inmediata", meta)
        self.assertIn("preventa", meta)

    def test_a_delivery_date_the_catalog_states_is_not_published_as_a_property_fact(self):
        source = {"development_name": "Idilik Residences", "city": "Playa del Carmen",
                  "unit_types": "1 Bedroom", "listing_type": "ForSale",
                  "size_m2_min": 51.73, "size_m2_max": 122.75}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo", "delivery": "dic-2025"}, None,
            subject_kind="development",
        )
        # The evidence never states that month, and a catalog date is not evidence for
        # a delivery claim; the meta states none.
        self.assertNotIn("2025", meta)
        self.assertNotIn("inmediata", meta)
        self.assertIn("m²", meta)

    def test_a_finished_listing_states_immediate_delivery_only_when_it_is_delivered(self):
        source = {"development_name": "Akasha", "city": "Tulum",
                  "unit_types": "3 Bedroom", "listing_type": "ForSale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo", "delivery": "Inmediata"}, None,
            subject_kind="development",
        )
        self.assertIn("entrega inmediata", meta)
        self.assertNotIn("entrega inmediata", wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, None, subject_kind="development",
        ))

    def test_a_unit_subject_states_its_own_area_and_price(self):
        source = {"development_name": "Akasha G01", "city": "Tulum",
                  "unit_types": "2 Bedroom", "bedrooms_min": 2, "bedrooms_max": 2,
                  "size_m2_min": 120.0, "size_m2_max": 120.0,
                  "listing_type": "Presale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, "MXN 2,600,000", subject_kind="unit",
        )
        self.assertIn("departamento de 2 recámaras", meta)
        self.assertIn("120 m²", meta)
        self.assertIn("MXN 2,600,000", meta)

    def test_an_unavailable_area_is_omitted_rather_than_borrowed(self):
        source = {"development_name": "Ixuh", "city": "Playa del Carmen",
                  "unit_types": "1 Bedroom", "bedrooms_min": 1, "bedrooms_max": 2,
                  "listing_type": "Presale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, None, subject_kind="development",
        )
        self.assertNotIn("m²", meta)

    def test_the_cap_is_respected_in_plain_text(self):
        source = {"development_name": "Aldea Kalan Residencial de Lujo Frente a la "
                                      "Laguna Nichupté Cancún",
                  "city": "Cancún", "unit_types": "2 Bedroom",
                  "bedrooms_min": 2, "bedrooms_max": 3, "bathrooms": 2,
                  "size_m2_min": 98.0, "size_m2_max": 297.055,
                  "listing_type": "Presale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, "Desde $250,000 USD",
            subject_kind="development",
        )
        self.assertLessEqual(len(meta), wix_translation.META_MAX_CHARS)
        self.assertLessEqual(len(meta), 160)
        self.assertNotIn("<", meta)
        self.assertNotIn("\n", meta)
        self.assertTrue(meta.endswith("."))

    def test_markup_in_a_source_value_is_not_published(self):
        source = {"development_name": "Casa <b>Kaa</b>", "city": "Tulum",
                  "unit_types": "1 Bedroom", "listing_type": "Presale"}
        meta = wix_translation._spanish_seo_meta(
            source, {"property_type": "Condo"}, None, subject_kind="development",
        )
        self.assertNotIn("<", meta)
        self.assertNotIn(">", meta)


class SpanishOverviewRulesTest(unittest.TestCase):
    """The /es overview describes the property, never the source document's inventory.

    Measured 2026-12-13: the copy gate refused aldea-kalan because the Spanish
    description stated one unit's terrace ("terraza de 35.35 m²") as the property's
    area. The English writer already carries the general rules and a guard
    (`wix_writer.scrub_property_overview`); the Spanish writer now states the same
    rules in Spanish and passes the same guard, with the approved figures handed
    over exactly as `wix_content.generate_legacy_content` hands them to English.
    """

    # A Spanish price list: unit codes, per-unit amounts, reservation arithmetic and
    # a named source document. Nothing in this block describes the property.
    PRICE_LIST = (
        "Rango de precios: $970,000 - $1,198,000 USD\n"
        "Entrega: Inmediata\n"
        "Amenidades: lounge, seguridad\n"
        "Financiamiento: apartado de $10,000,000 más IVA, pago único a 30 días\n"
        "Documento público de la fuente (LISTA DE PRECIOS ALDEA.pdf):\n"
        "| PH1 | PH2 | PH3 |\n"
        "| 19A | 19B | 19C |\n"
        "| TORRE A | 101 | 247 | Garden 2 Rec. | $ 30,002 | $ 7,396,000 |\n"
    )

    def _writer(self, *answers):
        prompts = []

        def generate(prompt):
            prompts.append(prompt)
            return answers[min(len(prompts) - 1, len(answers) - 1)]

        return generate, prompts

    def test_a_spanish_price_list_never_becomes_the_property_description(self):
        debris = (
            "<h2>Aldea Kalan en Tulum</h2>"
            "<p>Aldea Kalan es un desarrollo de departamentos en Tulum, con tipologías de "
            "dos y tres recámaras alrededor de un patio central y áreas comunes de uso "
            "diario para sus residentes.</p>"
            "<p>La lista de precios incluye PH1, PH2, PH3, 19A y 19B.</p>"
            "<p>El departamento 19C se ofrece en $7,396,000 MXN con un apartado de $100,000 "
            "y el saldo se cubre en mensualidades.</p>"
            "<p>Las áreas comunes incluyen lounge y seguridad, la entrega es inmediata y la "
            "ubicación permite llegar al centro de Tulum en pocos minutos.</p>"
        )
        generate, prompts = self._writer(debris)

        result = wix_translation._spanish_description(
            "Aldea Kalan", "Tulum", self.PRICE_LIST, "Presale", generate=generate,
        )

        for code in ("PH1", "PH2", "PH3", "19A", "19B", "19C"):
            self.assertNotIn(code, result)
        self.assertNotIn("$", result)
        for term in ("precios", "apartado", "mensualidades", "documento", "USD", "MXN"):
            self.assertNotIn(term, result.casefold())
        # What the source does say about the property survives.
        self.assertIn("patio central", result)
        self.assertIn("lounge y seguridad", result)
        self.assertIn("entrega es inmediata", result)
        # The description was complete enough to accept on the first answer.
        self.assertEqual(len(prompts), 1)

    def test_the_prompt_states_the_same_general_rules_as_the_english_overview(self):
        generate, prompts = self._writer(
            "<h2>Aldea Kalan</h2><p>Un desarrollo de departamentos en Tulum.</p>"
        )

        wix_translation._spanish_description(
            "Aldea Kalan", "Tulum", "Departamentos en Tulum.", "Presale",
            supported_facts="118 2 2", generate=generate,
        )

        prompt = prompts[0]
        self.assertIn("máximo 180 palabras", prompt)
        self.assertIn("nunca transcribas el inventario", prompt)
        self.assertIn("claves de unidad", prompt)
        self.assertIn("condiciones de pago de una unidad como los de la propiedad", prompt)
        self.assertIn("Un calendario de pagos".casefold(), prompt.casefold())
        self.assertIn("la fuente la declara para este sujeto", prompt)
        self.assertIn('nunca escribas "la lista de precios"', prompt)
        self.assertIn("nunca infieras una fecha", prompt)
        self.assertIn("CIFRAS APROBADAS (usables tal cual): 118 2 2", prompt)

    def test_a_per_unit_terrace_is_not_the_property_area_and_a_stated_area_is_kept(self):
        source = (
            "Proyecto: Aldea Kalan\n"
            "Superficie construida: 118 m²\n"
            "Unidad PH3: terraza de 35.35 m²\n"
            "Entrega: Diciembre 2026\n"
            "Amenidades: alberca, gimnasio\n"
        )
        answer = (
            "<h2>Vida en Aldea Kalan</h2>"
            "<p>Aldea Kalan ofrece departamentos de 118 m² en Tulum, con alberca y gimnasio "
            "entre sus áreas comunes y un patio central que organiza el acceso a cada torre "
            "del conjunto residencial.</p>"
            "<p>La propiedad incluye una terraza de 35.35 m² frente a la laguna.</p>"
            "<p>La entrega está prevista para diciembre de 2026 y las áreas comunes se "
            "terminan junto con las viviendas del desarrollo.</p>"
        )
        generate, prompts = self._writer(answer)
        approved = wix_translation._approved_figures(
            {"size_m2_min": 118, "size_m2_max": 118, "bedrooms_min": 2,
             "bedrooms_max": 3, "bathrooms": 2, "unit_types": "2 y 3 recámaras"},
        )

        result = wix_translation._spanish_description(
            "Aldea Kalan", "Tulum", source, "Presale",
            supported_facts=approved, generate=generate,
        )

        self.assertNotIn("35.35", result)
        self.assertNotIn("terraza", result.casefold())
        self.assertIn("118 m²", result)
        self.assertIn("diciembre de 2026", result.casefold())
        self.assertIn("alberca y gimnasio", result)
        self.assertEqual(len(prompts), 1)

    def test_a_floor_plan_spec_line_is_not_the_property_area(self):
        """The shape that actually produced the aldea-kalan refusal.

        The extraction keeps a unit's floor plan as its own lines ("M2 TERRAZA:
        35.35 M2") away from the unit header they belonged to, so a line-level
        filter that only looked at inventory markers let one unit's terrace through
        as the development's measurement.
        """
        source = (
            "Catalog description: Aldea Kalan is a residential development in Bacalar, "
            "facing a tranquil lagoon.\n"
            "Superficie construida: 98 m² - 297 m²\n"
            "Public source document (TORRE HORMIGA D N2 + ROOF 301.pdf):\n"
            "DEPARTAMENTO D 301\n"
            "M2 INTERIORES: 127.40M2\n"
            "M2 TERRAZA: 35.35 M2\n"
            "M2 TOTALES: 297.055 M2\n"
            "Fecha de entrega: Diciembre 2028\n"
        )
        answer = (
            "<h2>Aldea Kalan frente a la laguna</h2>"
            "<p>Aldea Kalan es un desarrollo residencial en Bacalar, frente a una laguna "
            "tranquila, con departamentos de 98 a 297 m² de superficie construida.</p>"
            "<p>Cada departamento incluye una terraza de 35.35 m² orientada a la laguna.</p>"
            "<p>Las amenidades incluyen clubhouse, alberca, gimnasio y seguridad.</p>"
            "<p>La entrega está prevista para diciembre de 2028.</p>"
        )
        generate, prompts = self._writer(answer)

        result = wix_translation._spanish_description(
            "Aldea Kalan", "Bacalar", source, "Presale",
            supported_facts="98.0 297.0", generate=generate,
        )

        self.assertNotIn("35.35", result)
        self.assertNotIn("127.40", result)
        self.assertNotIn("terraza", result.casefold())
        self.assertIn("98 a 297 m²", result)
        self.assertIn("diciembre de 2028", result.casefold())
        self.assertIn("clubhouse", result)
        self.assertEqual(len(prompts), 1)

    def test_the_spanish_vocabulary_removes_a_document_voice_sentence(self):
        value = (
            "<p>El desarrollo se ubica en Tulum. Según el folleto, cuenta con alberca y "
            "gimnasio. El documento indica dos tipologías distintas.</p>"
        )
        cleaned = wix_writer.scrub_property_overview(
            value, "El desarrollo se ubica en Tulum y cuenta con alberca y gimnasio.",
        )

        self.assertIn("El desarrollo se ubica en Tulum.", cleaned)
        self.assertNotIn("folleto", cleaned.casefold())
        self.assertNotIn("El documento", cleaned)

    def test_the_answer_keeps_the_h2_and_paragraph_shape(self):
        answer = (
            "<h2>Aldea Kalan</h2>"
            "<p>Aldea Kalan es un desarrollo de departamentos en Tulum, con áreas comunes "
            "de uso diario para sus residentes y un patio central que ordena el acceso a "
            "cada una de las torres del conjunto residencial.</p>"
            "<ul><li>PH1</li><li>Alberca</li></ul>"
        )
        generate, _prompts = self._writer(answer)

        result = wix_translation._spanish_description(
            "Aldea Kalan", "Tulum", "Departamentos en Tulum con alberca.", "Presale",
            generate=generate,
        )

        self.assertTrue(result.lstrip().startswith("<h2"))
        self.assertIn("<p", result)
        self.assertNotIn("<ul", result)
        self.assertNotIn("<li", result)
        self.assertNotIn("PH1", result)

    def test_a_thin_answer_is_written_once_more(self):
        debris = (
            "<h2>Aldea Kalan</h2>"
            "<p>La lista de precios incluye PH1 y 19A. El departamento 19C se ofrece en "
            "$7,396,000 MXN.</p>"
        )
        retake = (
            "<h2>Aldea Kalan</h2>"
            "<p>Aldea Kalan es un desarrollo de departamentos en Tulum, con alberca y "
            "gimnasio entre sus áreas comunes y un patio central que ordena el acceso a "
            "cada una de las torres del conjunto residencial.</p>"
            "<p>La entrega es inmediata y la ubicación permite llegar al centro de Tulum "
            "en pocos minutos, junto a los servicios de la zona.</p>"
        )
        generate, prompts = self._writer(debris, retake)

        result = wix_translation._spanish_description(
            "Aldea Kalan", "Tulum", self.PRICE_LIST, "Presale", generate=generate,
        )

        self.assertEqual(len(prompts), 2)
        self.assertIn("REESCRITURA", prompts[1])
        self.assertIn("patio central", result)
        self.assertNotIn("$", result)


class EnglishOverviewUnchangedTest(unittest.TestCase):
    """The shared guard still meets the English suite's own expectations.

    The Spanish vocabulary lives in the same regexes as the English rules (the
    guard is one function, not two), so the regression is asserted by *reusing* the
    English tests rather than copying their sentences here: if a Spanish
    alternative changed what English debris matches, these fail.
    """

    def test_the_english_property_overview_expectations_still_hold(self):
        # Imported here, not at module level: a TestCase bound in this module's
        # namespace is collected again by unittest, which would run the English
        # tests twice instead of reusing their expectations once.
        from test_wix_content import PropertyOverviewRulesTest

        for name in (
            "test_a_price_list_never_becomes_the_property_description",
            "test_debris_sentences_leave_the_rest_of_the_paragraph_intact",
            "test_a_normal_brochure_still_yields_a_complete_overview",
        ):
            with self.subTest(english_test=name):
                getattr(PropertyOverviewRulesTest(name), name)()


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


class MixedStudioLayoutTest(unittest.TestCase):
    """A development selling studios beside bedrooms states both everywhere."""

    def _source(self, unit_types="Studio, 1 Bedroom, 2 Bedroom", **extra):
        source = {
            "development_name": "Costera", "city": "Playa del Carmen",
            "unit_types": unit_types, "bedrooms_min": 0, "bedrooms_max": 2,
            "size_m2_min": 25.83, "size_m2_max": 66.92,
            "listing_type": "Presale",
        }
        source.update(extra)
        return source

    def test_spanish_title_and_meta_name_the_studio_and_the_bedroom_range(self):
        source = self._source()
        dev = {"property_type": "Condo"}
        title = wix_translation._spanish_seo_title(source, dev)
        meta = wix_translation._spanish_seo_meta(source, dev, None)
        # Title may trim to the development/city form at the length cap, but it
        # must never state a bedroom-only inventory that omits the studio.
        self.assertNotIn("1-2 recámaras", title)
        self.assertIn("estudio y 1 a 2 recámaras", meta)

    def test_spanish_specs_list_the_studio_and_the_bedroom_range_as_rows(self):
        source = self._source()
        payload = {"structured": {
            "unit_types": source["unit_types"], "bedrooms_min": 0,
            "bedrooms_max": 2, "bathrooms": 2, "subject_kind": "development",
        }}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        self.assertIn("<strong>Distribución:</strong> Estudio, 1-2 recámaras", specs)
        self.assertNotIn("<strong>Distribución:</strong> Estudio<", specs)
        self.assertIn("Studio, 1 Bedroom, 2 Bedroom", specs)

    def test_a_loft_layout_keeps_its_name_and_is_not_called_studio(self):
        source = self._source("Loft, 1 Bedroom, 2 Bedroom",
                              bedrooms_min=None, bedrooms_max=None)
        payload = {"structured": {"unit_types": source["unit_types"]}}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        self.assertIn("<strong>Distribución:</strong> Loft, 1-2 recámaras", specs)
        self.assertNotIn("<strong>Recámaras:</strong>", specs)

    def test_spanish_specs_render_per_layout_count_bounds_as_a_range(self):
        source = self._source(bathrooms=None)
        payload = {"structured": {
            "unit_types": source["unit_types"], "bedrooms_min": 0,
            "bedrooms_max": 2, "bathrooms_min": 1, "bathrooms_max": 2,
            "subject_kind": "development",
        }}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        self.assertIn("<strong>Baños:</strong> 1-2 baños", specs)



class TransparencySpanishSpecRowsTest(unittest.TestCase):
    """Unproven Spanish spec rows publish N/D; condos omit a missing lot row."""

    def test_missing_core_rows_render_nd_and_a_condo_omits_lot_area(self):
        source = {"development_name": "Costera", "city": "Playa del Carmen",
                  "listing_type": "Presale"}
        payload = {"development": {"property_type": "Condo"},
                   "structured": {"subject_kind": "development"}}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        for label in ("Área", "Recámaras", "Baños", "Estacionamientos",
                      "Entrega"):
            self.assertIn(f"<strong>{label}:</strong> N/D", specs)
        self.assertNotIn("Área de terreno", specs)

    def test_a_villa_shows_lot_area_nd_when_missing(self):
        source = {"development_name": "Casa", "city": "Tulum",
                  "listing_type": "Presale", "property_type": "Villa"}
        payload = {"development": {"property_type": "Villa"},
                   "structured": {"subject_kind": "development"}}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        self.assertIn("<strong>Área de terreno:</strong> N/D", specs)

    def test_omitted_values_render_nd_instead_of_the_value(self):
        source = {"development_name": "Costera", "city": "Playa del Carmen",
                  "listing_type": "Presale", "bathrooms": 2}
        payload = {"development": {"property_type": "Condo"},
                   "structured": {"subject_kind": "development", "bathrooms": 2,
                                  "_review_omitted_fields": ["bathrooms"]}}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        self.assertIn("<strong>Baños:</strong> N/D", specs)
        self.assertNotIn("Baños:</strong> 2", specs)

    def test_rental_spanish_specs_keep_omitting_missing_rows(self):
        source = {"development_name": "Nalu", "city": "Playa del Carmen",
                  "listing_type": "Rental", "bathrooms": 1}
        payload = {"structured": {"listing_type": "Rental",
                                  "subject_kind": "unit"}}
        specs = wix_translation._spanish_specs_section(source, payload, None)
        self.assertIn("Baños:</strong> 1 baño", specs)
        self.assertNotIn("N/D", specs)


class WithheldAmenitiesSpanishTest(unittest.TestCase):
    def test_withheld_amenities_render_nd_without_model_and_forbid_enumeration(self):
        dev = {"slug": "withheld-amenities-es", "name": "Demo",
               "location": "Tulum", "property_type": "Condo", "status": "Presale"}
        payload = {
            "structured": {
                "property_type": "Condo", "subject_kind": "development",
                "unit_types": "2 Bedroom", "price_range": "from 300,000 USD",
                "amenities": ["pool", "gym"],
                "_review_omitted_fields": ["amenities"],
            },
            "development": {"location": "Tulum", "property_type": "Condo"},
            "size_m2_min": 118, "size_m2_max": 118,
        }
        source = {
            "development_name": "Demo", "city": "Tulum",
            "summary": "Demo en Tulum.", "details": "Demo en Tulum.",
            "listing_type": "Presale", "amenities_list": [],
            "price_usd_range_display": "from 300,000 USD",
            "size_m2_min": 118.0, "size_m2_max": 118.0,
            "bedrooms_min": 2, "bedrooms_max": 2,
            "unit_types": "2 Bedroom", "property_type": "Condo",
            "dev_slug": "withheld-amenities-es", "source_hash": "h",
        }
        prompts = []

        def fake_generate(prompt):
            prompts.append(prompt)
            if "TAREA: Escribe una introducción" in prompt:
                return ('<div style="text-align: center;"><h2>Demo</h2>'
                        '<p>Introducción de Demo en Tulum.</p></div>')
            return ("<h2>Demo</h2><p>Demo es un desarrollo residencial en Tulum "
                    "con departamentos de dos recámaras, una distribución cómoda y "
                    "una ubicación práctica para visitar la zona y conocer los "
                    "espacios interiores, los detalles de entrega y las características "
                    "generales de cada vivienda antes de decidir la compra.</p>")

        with mock.patch.object(
                wix_translation.wix_content, "legacy_source_payload",
                return_value=source,
        ), mock.patch.object(wix_translation, "_generate", fake_generate):
            content = wix_translation.generate_spanish_content(dev, payload)

        self.assertFalse(any("sección de amenidades" in prompt for prompt in prompts))
        self.assertIn("Amenidades en Demo", content["amenities_html"])
        self.assertIn("N/D", content["amenities_html"])
        self.assertIn("Especificaciones del inmueble", content["amenities_html"])
        description_prompts = [
            prompt for prompt in prompts if "descripción detallada" in prompt
        ]
        self.assertTrue(description_prompts)
        prompt = description_prompts[0]
        self.assertIn("Las amenidades están retenidas", prompt)
        self.assertIn("no menciones, enumeres ni describas amenidades", prompt)

    def test_withheld_amenities_block_regeneration_skips_the_model(self):
        dev = {"slug": "withheld-amenities-es", "name": "Demo",
               "location": "Tulum", "property_type": "Condo", "status": "Presale"}
        payload = {
            "structured": {
                "property_type": "Condo", "subject_kind": "development",
                "unit_types": "2 Bedroom", "_review_omitted_fields": ["amenities"],
                "amenities": ["pool", "gym"],
            },
            "development": {"location": "Tulum", "property_type": "Condo"},
            "size_m2_min": 118, "size_m2_max": 118,
        }
        source = {
            "development_name": "Demo", "city": "Tulum",
            "summary": "Demo en Tulum.", "details": "Demo en Tulum.",
            "listing_type": "Presale", "amenities_list": [],
            "price_usd_range_display": "from 300,000 USD",
            "size_m2_min": 118.0, "size_m2_max": 118.0,
            "bedrooms_min": 2, "bedrooms_max": 2,
            "unit_types": "2 Bedroom", "property_type": "Condo",
            "dev_slug": "withheld-amenities-es", "source_hash": "h",
        }
        with mock.patch.object(
                wix_translation.wix_content, "legacy_source_payload",
                return_value=source,
        ), mock.patch.object(
            wix_translation, "_generate",
            side_effect=AssertionError("no model call for withheld amenities"),
        ):
            block = wix_translation.generate_block("es.amenities_html", dev, payload)
        self.assertIn("Amenidades en Demo", block)
        self.assertIn("N/D", block)
        self.assertIn("Especificaciones del inmueble", block)


if __name__ == "__main__":
    unittest.main()
