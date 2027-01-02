# -*- coding: utf-8 -*-
"""Isolated tests for the source-side day-one ingestion listing projection."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

from mcp_server import db, freshness, ingestion_projection, operations_service, price_sqm


def _make_dev(slug: str, name: str = "Jade") -> None:
    db.insert_development(
        {
            "slug": slug,
            "name": name,
            "location": "Tulum",
            "property_type": "Condo",
            "zone": "Aldea Zama",
            "delivery": "June 2027",
            "status": "Presale",
        },
        lifecycle_state="active",
        canonical_source="test",
    )
    conn = db.get_conn()
    conn.execute(
        """UPDATE developments
              SET delivery_status=?, delivery_date=?, gmaps_lat=?, gmaps_lng=?,
                  gmaps_url=?
            WHERE slug=?""",
        (
            "under_construction",
            "2027-06-30",
            20.2114,
            -87.4298,
            "https://www.google.com/maps/search/?api=1&query=20.2114,-87.4298"
            "&query_place_id=place_jade",
            slug,
        ),
    )
    conn.commit()


def _add_extracted_doc(slug: str, file_id: str = "price-1", *, text_path="") -> None:
    db.upsert_document({
        "dev_slug": slug,
        "drive_file_id": file_id,
        "drive_name": "Lista de precios noviembre.pdf",
        "doc_type": "price_list",
        "mime_type": "application/pdf",
        "local_path": "",
        "text_path": text_path,
        "md5": "md5-jade-price",
        "modified_time": "2026-12-15T00:00:00Z",
        "publicly_shareable": 1,
    })
    data = {
        "price_range": "USD 250,000 - 480,000",
        "currency": "USD",
        "unit_types": "1, 2 & 3 Bedrooms",
        "size_m2_min": 62.0,
        "size_m2_max": 138.0,
        "lot_area_m2_min": None,
        "lot_area_m2_max": None,
        "bedrooms_min": 1,
        "bedrooms_max": 3,
        "bathrooms": 2,
        "garage_spaces": None,
        "developer_name": "Jade Developers",
        "total_units": 42,
        "total_units_source": "42 unidades",
        "completed_projects": [],
        "developer_experience_years": None,
        "amenities": ["pool"],
        "operating_costs": [],
        "investment_metrics": [],
        "region": "Aldea Zama",
        "description": "Jade is a residential development in Aldea Zama.",
        "delivery": "June 2027",
        "financing_plan": "30% down, balance on delivery",
        "confidence": 0.9,
    }
    if text_path:
        data["dimension_evidence"] = {
            field: {"scope": "development", "quote": quote}
            for field, quote in _DIMENSIONS.items()
        }
    now = datetime.now(timezone.utc).isoformat()
    conn = db.get_conn()
    conn.execute(
        """INSERT INTO extracted
           (dev_slug, drive_file_id, doc_type, data, model, created_at,
            document_hash, extractor_version)
           VALUES (?,?,?,?,?,?,?,?)""",
        (slug, file_id, "price_list", json.dumps(data), "test", now,
         "md5-jade-price", "extract-1"),
    )
    conn.commit()


def _add_price(slug: str, file_id: str = "price-1", *, currency_basis="printed",
               max_price=480000) -> None:
    price_sqm.store_price_sqm(
        slug,
        file_id,
        {
            "currency": "USD",
            "as_of": "2026-11-30",
            "as_of_quote": "Noviembre 30, 2026",
            "currency_basis": currency_basis,
            "reader": f"price-sqm@{price_sqm.PRICE_READER_VERSION}",
            "units": [
                ["A-101", "2_bed", 250000, 62.0, "disponible"],
                ["A-102", "3_bed", max_price, 138.0, "disponible"],
                ["A-103", "2_bed", 300000, 95.0, "vendido"],
            ],
        },
        source_md5="md5-jade-price",
    )


_DIMENSIONS = {
    "bedrooms_min": "1 to 3 bedrooms", "bedrooms_max": "1 to 3 bedrooms",
    "size_m2_min": "62 to 138 m²", "size_m2_max": "62 to 138 m²",
    "bathrooms": "2 bathrooms",
}


def _missing(result: dict) -> dict[str, str]:
    return {item["field"]: item["reason"] for item in result["missing_reasons"]}


class IngestionProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        patch = mock.patch.object(db, "get_conn", return_value=conn)
        patch.start()
        self.addCleanup(patch.stop)
        db.init_db()

    def test_individual_resale_without_parent_or_operator_price(self):
        from mcp_server import catalog, extract_info
        slug = "resale"
        _make_dev(slug)
        db.upsert_document(dict(dev_slug=slug, drive_file_id="home", drive_name="Home.pdf",
                                doc_type="brochure", mime_type="application/pdf", md5="v1", local_path="",
                                modified_time="2026-12-15T00:00:00Z", publicly_shareable=1))
        extract_info.store_extraction(slug, "home", "brochure", {
            "resale_ask": {"amount": 310000, "currency": "USD", "source_quote": "$310,000 USD"},
            "property_details": [{"kind": "private", "en": "TV room", "es": "sala de TV",
                                  "source_quote": "TV room"}]}, "mock")
        def project():
            return ingestion_projection.project_listing(slug, 1)["item"]["facts"]
        self.assertIsNone(project()["price"]["from"])
        db.get_conn().execute("UPDATE developments SET status='Resale' WHERE slug=?", (slug,))
        price = catalog.build_payload(db.get_development(slug), include_published=False)["structured"]["price"]
        self.assertEqual((price["shape"], price["source_kind"]), ("exact", "brochure"))
        self.assertEqual(project()["price"]["from"], 310000)
        self.assertEqual(project()["propertyDetails"][0]["es"], "sala de TV")
        for _ in range(3):
            db.record_drive_scan_result(slug, "unreachable", 0, mapping_revision=1, error_code="404")
        self.assertIsNone(project()["price"]["from"])

    def test_explicit_resale_ignores_development_price_list_with_or_without_brochure_ask(self):
        from mcp_server import catalog, extract_info
        slug = "resale-price-evidence"
        _make_dev(slug)
        _add_extracted_doc(slug)
        _add_price(slug)
        db.get_conn().execute("UPDATE developments SET status='Resale' WHERE slug=?", (slug,))
        db.get_conn().commit()

        def projected():
            return catalog.build_payload(db.get_development(slug),
                                         include_published=False)["structured"]["price"]

        missing = projected()
        self.assertIsNone(missing["amount_min"])
        self.assertIn(missing.get("source_kind"), (None, "none"))
        source_facts = ingestion_projection.project_listing(slug, 1)["item"]["facts"]
        self.assertIsNone(source_facts["price"]["from"])
        self.assertEqual(source_facts["price"]["unitInventory"], [])
        self.assertIsNone(source_facts["pricePerSqm"])

        db.upsert_document(dict(dev_slug=slug, drive_file_id="home", drive_name="Home.pdf",
                                doc_type="brochure", mime_type="application/pdf", md5="home-v1",
                                local_path="", modified_time="2026-12-20T00:00:00Z",
                                publicly_shareable=1))
        extract_info.store_extraction(slug, "home", "brochure", {
            "resale_ask": {"amount": 310000, "currency": "USD",
                           "source_quote": "$310,000 USD"},
            "property_details": []}, "fixture")
        ask = projected()
        self.assertEqual((ask["shape"], ask["amount_min"], ask["amount_max"],
                          ask["source_kind"]), ("exact", 310000, 310000, "brochure"))
        self.assertEqual(ask["scope"], "unit")
        self.assertEqual(ask["currency_source"], "stated_in_text")

    def test_projection_uses_operator_unit_ask_instead_of_project_sheet(self):
        _make_dev("parent")
        _make_dev("unit-resale")
        _add_extracted_doc("unit-resale")
        _add_price("unit-resale")
        db.get_conn().execute(
            "UPDATE developments SET status='Resale', source='manual', "
            "price_range='2,600,000 MXN' WHERE slug='unit-resale'"
        )
        db.set_development_subject("unit-resale", subject_kind="unit", parent_slug="parent")
        facts = ingestion_projection.project_listing("unit-resale", 1)["item"]["facts"]
        self.assertEqual(facts["price"]["from"], 2600000)
        self.assertEqual(facts["price"]["currency"], "MXN")
        self.assertEqual(facts["price"]["unitInventory"], [])

    def test_price_projection_does_not_turn_inferred_currency_into_a_printed_fact(self):
        from mcp_server import catalog
        slug = "inferred-currency"
        _make_dev(slug)
        _add_extracted_doc(slug)
        _add_price(slug, currency_basis="inferred", max_price=480000.29)
        price = catalog.build_payload(db.get_development(slug), include_published=False)["structured"]["price"]
        self.assertEqual(price["currency"], "USD")
        self.assertEqual(price["currency_source"], "inferred")
        self.assertEqual(price["status"], "currency_unknown")
        self.assertFalse(price["currency_explicit"])
        self.assertEqual(price["amount_max"], 480000.29)

    def test_detail_sources_must_be_current_public_and_same_role(self):
        from mcp_server import extract_info
        _make_dev("details")
        for role in ("technical_specs", "finishes_list", "master_plan", "brochure"):
            db.upsert_document(dict(dev_slug="details", drive_file_id=role, drive_name=role,
                                    doc_type=role, local_path="", md5=role))
            extract_info.store_extraction("details", role, role, {"property_details": [
                dict(kind="shared", source_quote=role, en=role, es="es " + role)]}, "mock")

        def details():
            facts = ingestion_projection.project_listing("details", 1)["item"]["facts"]
            return {d["es"] for d in facts["propertyDetails"]}

        self.assertEqual(details(), {"es technical_specs", "es finishes_list", "es master_plan", "es brochure"})
        db.get_conn().execute("UPDATE documents SET publicly_shareable=0 WHERE drive_file_id='brochure'")
        db.get_conn().execute("UPDATE documents SET md5='new' WHERE drive_file_id='master_plan'")
        db.get_conn().execute("UPDATE documents SET doc_type='other' WHERE drive_file_id='technical_specs'")
        self.assertEqual(details(), {"es finishes_list"})

    def test_only_current_operator_confirmation_is_exact(self):
        _make_dev("pin")
        db.record_change_event("location_saved", "info", "operations", "Confirmed",
                               dev_slug="pin", details={"latitude": 20.2114, "longitude": -87.4298})
        facts = ingestion_projection.project_listing("pin", 1)["item"]["facts"]
        self.assertEqual(facts["locationPrecision"], "exact")
        db.get_conn().execute("UPDATE developments SET gmaps_lat=20.1234 WHERE slug='pin'")
        facts = ingestion_projection.project_listing("pin", 2)["item"]["facts"]
        self.assertEqual((facts["locationPrecision"], facts["lat"]), ("place", 20.123))

    def test_a_passed_planned_date_is_not_reported_as_delivered(self):
        _make_dev("passed")
        conn = db.get_conn()
        conn.execute("UPDATE developments SET delivery='ago-2026', delivery_date='2026-08-01', "
                     "delivery_status='ready' WHERE slug='passed'")
        conn.commit()
        result = ingestion_projection.project_listing("passed", 1)
        facts = result["item"]["facts"]
        self.assertIsNone(facts["deliveryStatus"])
        self.assertEqual(facts["deliveryDate"], "2026-08-01")
        self.assertEqual(_missing(result)["facts.deliveryStatus"],
                         "planned_date_passed_delivery_unconfirmed")
        dev = db.get_development("passed")
        self.assertEqual(ingestion_projection.delivery_display(dev), "2026-08")

    def test_an_explicit_immediate_delivery_stays_ready(self):
        _make_dev("now")
        conn = db.get_conn()
        conn.execute("UPDATE developments SET delivery='Inmediata', delivery_date=NULL, "
                     "delivery_status='ready' WHERE slug='now'")
        conn.commit()
        facts = ingestion_projection.project_listing("now", 1)["item"]["facts"]
        self.assertEqual(facts["deliveryStatus"], "ready")
        self.assertEqual(ingestion_projection.delivery_display(
            db.get_development("now")), "immediate")

    def test_an_unreachable_source_withholds_price_and_says_why(self):
        slug = "ing-proj-expired"
        _make_dev(slug)
        _add_extracted_doc(slug)
        _add_price(slug)
        before = ingestion_projection.project_listing(
            slug, 1, today=date(2026, 12, 21))["item"]["facts"]
        self.assertIsNotNone(before["price"]["from"])
        for _ in range(3):
            db.record_drive_scan_result(slug, "unreachable", 0, mapping_revision=1,
                                        error_code="404")
        result = ingestion_projection.project_listing(slug, 2, today=date(2026, 12, 21))
        facts = result["item"]["facts"]
        missing = _missing(result)
        self.assertIsNone(facts["price"]["from"])
        self.assertEqual(facts["price"]["unitInventory"], [])
        self.assertIsNone(facts["availability"])
        self.assertIsNone(facts["salesProgress"])
        self.assertEqual(missing["facts.price.from"], ingestion_projection.SOURCE_EXPIRED)
        self.assertEqual(missing["facts.availability"], ingestion_projection.SOURCE_EXPIRED)
        for key in ("priceHistory", "pricePerSqm", "salesProgress", "pricePosition"):
            self.assertIsNone(facts[key])
            self.assertEqual(missing[f"facts.{key}"], ingestion_projection.SOURCE_EXPIRED)
        self.assertEqual(result["site_facts"], {"pricePerSqmRange": None, "availableUnits": None})
        for locale, notice in freshness.notice({"state": freshness.EXPIRED}).items():
            self.assertEqual(result["item"]["copy"][locale]["notices"], [notice])
        if facts["confidence"] is not None:
            self.assertEqual(facts["confidence"]["level"], "low")
            self.assertEqual(facts["confidence"]["reasons"][0], "source no longer shared")
            self.assertEqual(facts["confidence"]["reasonsEs"][0], "la fuente ya no se comparte")
        # The descriptive facts stay.
        self.assertEqual(facts["developer"], before["developer"])

    def test_region_supplies_area_but_is_not_a_neighbourhood(self):
        _make_dev("area")
        _make_dev("nearby")
        conn = db.get_conn()
        conn.execute("UPDATE developments SET zone='Region 8' WHERE slug IN ('area','nearby')")
        conn.execute("UPDATE developments SET gmaps_lat=NULL,gmaps_lng=NULL WHERE slug='area'")
        facts = ingestion_projection.project_listing("area", 1)["item"]["facts"]
        self.assertIsNone(facts["neighbourhoodSlug"])
        self.assertEqual((facts["locationPrecision"], facts["lat"]), ("place", 20.211))

    def test_projects_catalog_facts_price_and_media_without_inventing_copy(self):
        slug = "ing-proj-day-one-basic"
        _make_dev(slug)
        text = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8")
        self.addCleanup(text.close)
        text.write("\n".join(_DIMENSIONS.values()))
        text.flush()
        _add_extracted_doc(slug, text_path=text.name)
        _add_price(slug)
        media = [{
            "sha256": "a" * 64,
            "url": "https://static.casamigo.net/property-images/jade/fachada.webp",
            "kind": "property",
            "category": "exterior",
            "is_real_estate": True,
            "score": 0.94,
            "rank": 1,
            "width": 1800,
            "height": 1200,
            "mime": "image/webp",
            "order": 0,
            "caption": {"en": "Facade", "es": None},
            "alt": {"en": "Jade facade", "es": None},
            "source_page": "https://developer.example/jade",
            "captured_at": "2025-08-11T14:36:53Z",
            "usage_provenance": "developer-brochure:jade-2025-08",
        }]
        updates = [{
            "sha256": "b" * 64,
            "url": "https://static.casamigo.net/property-images/jade/obra.jpg",
            "kind": "property",
            "category": "construction",
            "is_real_estate": True,
            "score": 0.8,
            "rank": 1,
            "width": 1600,
            "height": 1200,
            "mime": "image/jpeg",
            "order": 0,
            "caption": {"en": "Construction", "es": "Obra"},
            "alt": {"en": "Jade under construction", "es": "Jade en construcción"},
            "source_page": "https://developer.example/jade/updates",
            "captured_at": "2026-12-10T16:00:00Z",
            "usage_provenance": "developer-update:jade-2026-12-10",
        }]
        result = ingestion_projection.project_listing(
            slug, 1, media=media, cover_index=0,
            constructionUpdates=updates, today=date(2026, 12, 21),
        )
        item = result["item"]
        self.assertEqual(item["externalId"], slug)
        self.assertEqual(item["revision"], 1)
        self.assertFalse(item["withdrawn"])
        self.assertIsNone(item["replacementSourceId"])
        self.assertEqual(item["media"], media)
        self.assertEqual(item["coverIndex"], 0)
        self.assertEqual(item["constructionUpdates"], updates)

        facts = item["facts"]
        self.assertEqual(facts["developer"], "Jade Developers")
        self.assertEqual(facts["propertyTypes"], ["condo"])
        self.assertEqual(facts["townSlug"], "tulum")
        self.assertEqual(facts["neighbourhoodSlug"], "aldea-zama")
        self.assertNotIn("placeId", facts)
        self.assertEqual(facts["locationPrecision"], "place")
        self.assertEqual((facts["lat"], facts["lng"]), (20.211, -87.43))
        price = facts["price"]
        self.assertEqual(price["from"], 250000)
        self.assertEqual(price["to"], 480000)
        self.assertEqual(price["currency"], "USD")
        self.assertEqual(price["sheetDateMin"], "2026-11-30")
        self.assertEqual(price["sheetDateMax"], "2026-11-30")
        self.assertEqual(price["sheetDateBasis"], "printed")
        history = facts["priceHistory"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["date"], "2026-11-30")
        self.assertEqual(history[0]["currency"], "USD")
        self.assertEqual(history[0]["price"], 250000)
        self.assertEqual(facts["pricePerSqm"]["currency"], "USD")
        self.assertFalse(facts["pricePerSqm"]["indicative"])
        self.assertTrue(all(v > 0 for v in facts["pricePerSqm"]["values"].values()))
        self.assertEqual(len(price["unitInventory"]), 3)
        sold = next(unit for unit in price["unitInventory"]
                    if unit["availability"] == "sold")
        self.assertEqual(sold["sizeM2"], 95)
        self.assertIsNone(sold["price"])
        self.assertIsNone(sold["currency"])
        available = next(unit for unit in price["unitInventory"]
                         if unit["price"] == 250000)
        self.assertEqual(available["availability"], "available")
        self.assertEqual(available["bedrooms"], 2)
        self.assertEqual(available["sizeM2"], 62)
        self.assertEqual(available["currency"], "USD")
        self.assertEqual(available["sheetDate"], "2026-11-30")
        self.assertEqual(facts["deliveryStatus"], "under_construction")
        self.assertEqual(facts["deliveryDate"], "2027-06-30")
        self.assertEqual(facts["bedroomsMin"], 1)
        self.assertEqual(facts["bedroomsMax"], 3)
        self.assertEqual(facts["sizeM2Min"], 62)
        self.assertEqual(facts["sizeM2Max"], 138)
        self.assertEqual(facts["bathrooms"], 2)
        self.assertIsNone(facts["lotAreaM2Min"])
        self.assertEqual(facts["totalUnits"], 42)
        self.assertEqual(facts["availability"], "available")
        self.assertEqual(facts["unitTypes"], "1, 2 & 3 Bedrooms")
        self.assertEqual(facts["financingPlan"],
                         "30% down, balance on delivery")
        self.assertEqual(facts["updatedFromSourceAt"],
                         "2026-12-15T00:00:00Z")

        copy = item["copy"]
        self.assertEqual(copy["en"]["title"], "Jade")
        self.assertEqual(copy["es"]["title"], "Jade")
        self.assertIsNone(copy["en"]["summary"])
        self.assertIsNone(copy["en"]["brief"])
        self.assertIsNone(copy["es"]["summary"])
        self.assertEqual(copy["en"]["notices"], [])
        reasons = _missing(result)
        self.assertEqual(reasons["copy.en.summary"], "frozen_copy_missing")
        self.assertEqual(reasons["copy.es.brief"], "frozen_copy_missing")
        self.assertNotIn("media", reasons)
        self.assertNotIn("coverIndex", reasons)
        self.assertFalse(result["frozen_copy"]["current"])

    def test_uses_frozen_copy_only_when_current_and_reports_stale(self):
        slug = "ing-proj-day-one-frozen"
        _make_dev(slug)
        _add_extracted_doc(slug)
        _add_price(slug)
        fingerprint = operations_service.listing_source_fingerprint(slug)
        frozen = {
            "flow": operations_service.READ_WRITE_CHECK_FLOW,
            "flow_version": operations_service.READ_WRITE_CHECK_FLOW_VERSION,
            "source_fingerprint": fingerprint,
            "seo_title": "Jade | Condo in Tulum",
            "intro_html": "<div><h2>Jade</h2><p>English summary.</p></div>",
            "description_html": "<h2>Overview</h2><p>English brief.</p>",
            "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
            "notice": "Prices as of 2026-11-30; may have changed",
            "es": {
                "seo_title": "Jade | Condo en Tulum",
                "intro_html": "<div><p>Resumen en espanol.</p></div>",
                "description_html": "<h2>Resumen</h2><p>Descripcion breve.</p>",
                "amenities_html": "",
            },
            "noticeEs": "Precios a 2026-11-30; pueden haber cambiado",
        }
        db.create_publication_with_deliveries(
            slug, "mcp", payload={}, content_hash="hash-jade",
            delivery_targets=[], generated_content=frozen,
        )
        result = ingestion_projection.project_listing(
            slug, 2, today=date(2026, 12, 21))
        self.assertTrue(result["frozen_copy"]["current"])
        copy = result["item"]["copy"]
        self.assertEqual(copy["en"]["summary"], "Jade English summary.")
        self.assertIn("English brief.", copy["en"]["brief"])
        self.assertIn("Pool", copy["en"]["brief"])
        self.assertEqual(copy["es"]["summary"], "Resumen en espanol.")
        self.assertIn("Descripcion breve.", copy["es"]["brief"])
        self.assertEqual(copy["en"]["notices"],
                         ["Prices as of 2026-11-30; may have changed"])
        self.assertEqual(copy["es"]["notices"],
                         ["Precios a 2026-11-30; pueden haber cambiado"])
        reasons = _missing(result)
        self.assertNotIn("copy.en.summary", reasons)

        # A changed source document makes the frozen copy stale.
        db.upsert_document({
            "dev_slug": slug,
            "drive_file_id": "brochure-1",
            "drive_name": "Brochure.pdf",
            "doc_type": "brochure",
            "mime_type": "application/pdf",
            "local_path": "",
            "md5": "md5-jade-brochure",
            "modified_time": "2026-12-20T00:00:00Z",
            "publicly_shareable": 1,
        })
        stale = ingestion_projection.project_listing(
            slug, 3, today=date(2026, 12, 21))
        self.assertFalse(stale["frozen_copy"]["current"])
        self.assertTrue(stale["frozen_copy"]["revision_seen"])
        self.assertIsNone(stale["item"]["copy"]["en"]["summary"])
        self.assertIsNone(stale["item"]["copy"]["es"]["summary"])
        self.assertEqual(_missing(stale)["copy.en.summary"],
                         "frozen_copy_not_current")

    def test_missing_prices_and_media_have_reasons_and_no_placeholders(self):
        slug = "ing-proj-day-one-missing"
        _make_dev(slug, name="Bare")
        result = ingestion_projection.project_listing(
            slug, 5, today=date(2026, 12, 21))
        item = result["item"]
        self.assertEqual(item["media"], [])
        self.assertIsNone(item["coverIndex"])
        self.assertEqual(item["constructionUpdates"], [])
        facts = item["facts"]
        price = facts["price"]
        self.assertIsNone(price["from"])
        self.assertIsNone(price["to"])
        self.assertIsNone(price["currency"])
        self.assertIsNone(price["sheetDateMin"])
        self.assertEqual(price["unitInventory"], [])
        self.assertIsNone(facts["availability"])
        for locale, notice in freshness.notice({"state": freshness.EXPIRED}).items():
            self.assertEqual(item["copy"][locale]["notices"], [notice])
        reasons = _missing(result)
        self.assertEqual(reasons["facts.price.from"], ingestion_projection.SOURCE_EXPIRED)
        self.assertEqual(reasons["facts.price.unitInventory"],
                         ingestion_projection.SOURCE_EXPIRED)
        self.assertEqual(reasons["media"], "no_media_supplied")
        self.assertEqual(reasons["coverIndex"], "no_cover_index_supplied")
        self.assertEqual(reasons["copy.en.summary"], "frozen_copy_missing")
        self.assertEqual(reasons["facts.availability"], ingestion_projection.SOURCE_EXPIRED)

    def test_never_runs_the_content_flow_and_accepts_media_mapping(self):
        slug = "ing-proj-day-one-no-paid"
        _make_dev(slug)
        _add_extracted_doc(slug)
        _add_price(slug)
        media_bundle = {
            "media": [],
            "cover_index": None,
            "constructionUpdates": [],
        }
        with mock.patch("mcp_server.read_write_check.run",
                        side_effect=AssertionError("content flow must not run")):
            result = ingestion_projection.project_listing(
                slug, 7, media=media_bundle, today=date(2026, 12, 21))
        self.assertEqual(result["item"]["revision"], 7)
        self.assertEqual(result["item"]["media"], [])


class SiteFactsTest(unittest.TestCase):
    """The site cuts of the projected facts (plan §6 Phase 3b)."""

    def test_price_per_sqm_range_spans_every_served_list_in_one_currency(self):
        groups = [
            {"types": {"1_bed": {"currency": "MXN", "price_sqm_min": 60000, "price_sqm_max": 66000},
                       "2_bed": {"currency": "MXN", "price_sqm_min": 44000, "price_sqm_max": 50000}}},
            {"types": {"3_bed": {"currency": "USD", "price_sqm_min": 1, "price_sqm_max": 2}}},
        ]
        self.assertEqual(ingestion_projection.price_per_sqm_range(groups, "MXN"),
                         {"from": 44000, "to": 66000, "currency": "MXN"})
        self.assertIsNone(ingestion_projection.price_per_sqm_range(groups, None))
        self.assertIsNone(ingestion_projection.price_per_sqm_range([], "MXN"))

    def test_available_units_counts_only_lists_that_mark_every_unit(self):
        inventory = [
            {"sheetDate": "2026-12-14", "unitType": "2_bed", "availability": "available"},
            {"sheetDate": "2026-12-14", "unitType": "2_bed", "availability": "sold"},
            {"sheetDate": "2026-12-14", "unitType": "1_bed", "availability": "available"},
            {"sheetDate": "2026-11-03", "unitType": "3_bed", "availability": "reserved"},
            {"sheetDate": "2026-11-03", "unitType": "3_bed", "availability": "available"},
            # A list that leaves a unit unmarked says nothing about what is free.
            {"sheetDate": "2026-10-01", "unitType": "1_bed", "availability": "available"},
            {"sheetDate": "2026-10-01", "unitType": "1_bed", "availability": None},
        ]
        self.assertEqual(ingestion_projection.available_units(inventory), {
            "available": 3, "printed": 5,
            "byType": {"1_bed": 1, "2_bed": 1, "3_bed": 1},
            "asOf": "2026-12-14", "asOfMin": "2026-11-03",
        })
        self.assertIsNone(ingestion_projection.available_units(inventory[-2:]))
        self.assertIsNone(ingestion_projection.available_units([]))


if __name__ == "__main__":
    unittest.main()


class ListingConfidenceTest(unittest.TestCase):
    """Owner D2 (2026-12-22): code-computed confidence, bilingual reasons."""

    def test_no_price_is_low_with_spanish_reasons(self):
        from datetime import date
        from mcp_server.ingestion_projection import listing_confidence
        result = listing_confidence({"price": {}, "sizeM2Min": 50, "bedroomsMin": 1,
                                     "updatedFromSourceAt": "2026-12-01T00:00:00Z"},
                                    today=date(2026, 12, 22))
        self.assertEqual(result["level"], "low")
        self.assertIn("sin precio publicado", result["reasonsEs"])
        self.assertEqual(len(result["reasons"]), len(result["reasonsEs"]))

    def test_complete_current_listing_is_high(self):
        from datetime import date
        from mcp_server.ingestion_projection import listing_confidence
        result = listing_confidence({
            "price": {"from": 100000, "sheetDateMax": "2026-12-01"},
            "sizeM2Min": 50, "bedroomsMin": 1, "deliveryDate": "2027-06",
            "availability": "available",
            "updatedFromSourceAt": "2026-12-01T00:00:00Z"}, today=date(2026, 12, 22))
        self.assertEqual(result["level"], "high")
        self.assertEqual(result["reasons"], [])
