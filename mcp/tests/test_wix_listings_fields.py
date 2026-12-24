# -*- coding: utf-8 -*-
"""The Headless `Listings` field map (docs/ARCHITECTURE.md §5.1).

These cover the cases the checklist names: full facts, missing price, missing
size, a conflicted field, and a price/m² that must not become a unit price.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import wix_service


def _fresh(days=10):
    return {"state": "fresh", "as_of": "2026-11-23", "age_days": days,
            "document": "Prices.pdf", "doc_type": "price_list",
            "reason": "", "verdict_allowed": True, "text": "Prices current."}


def _dev(**over):
    dev = {"slug": "test-dev", "name": "Test Dev", "location": "Playa del Carmen",
           "zone": "Centro", "property_type": "Condo"}
    dev.update(over)
    return dev


def _payload(**structured_over):
    structured = {
        "price_range": "5,000,000 - 6,000,000",
        "currency": "MXN",
        "size_m2_min": 80,
        "size_m2_max": 120,
        "bedrooms_min": 2,
        "bedrooms_max": 3,
        "bathrooms": 2,
        "description": "A development in Playa.",
        "amenities": ["pool", "gym"],
    }
    structured.update(structured_over)
    return {"structured": structured, "size_m2_min": 80, "size_m2_max": 120}


class ListingsFieldMapTest(unittest.TestCase):
    def build(self, dev=None, payload=None, generated=None, freshness=None):
        # The field map is gated on evidence age (§11): a fixture with no dated
        # evidence is an expired listing and correctly drops its price, so these
        # tests state the freshness they are exercising.
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness or _fresh()):
            return wix_service.build_listings_fields(
                dev or _dev(), payload or _payload(), generated_content=generated or {},
            )

    def test_full_facts_map_to_the_typed_schema(self):
        fields = self.build()
        self.assertEqual(fields["title"], "Test Dev")
        self.assertEqual(fields["slug"], "test-dev---playa-del-carmen")
        self.assertEqual(fields["city"], "playa-del-carmen")
        self.assertEqual(fields["currency"], "USD")
        self.assertEqual(fields["pricePeriod"], "total")
        self.assertIsInstance(fields["priceFrom"], float)
        self.assertGreater(fields["priceFrom"], fields["priceTo"] / 2)
        self.assertEqual(fields["bedsFrom"], 2)
        self.assertEqual(fields["bedsTo"], 3)
        self.assertEqual(fields["baths"], 2.0)
        self.assertEqual(fields["builtArea"], 120.0)
        self.assertEqual(fields["propertyTypes"], ["condo"])
        # Owner D3 (2026-12-22): a new row is created hidden until go-live.
        self.assertIs(fields["published"], False)

    def test_sale_price_is_converted_not_copied(self):
        fields = self.build()
        self.assertEqual(fields["currency"], "USD")
        # Source is MXN 5,000,000; the collection states USD.
        self.assertLess(fields["priceFrom"], 5_000_000)

    def test_missing_price_marks_on_request(self):
        payload = _payload()
        payload["structured"].pop("price_range")
        fields = self.build(payload=payload)
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)

    def test_missing_size_is_omitted(self):
        payload = _payload()
        for key in ("size_m2_min", "size_m2_max"):
            payload["structured"].pop(key, None)
            payload.pop(key, None)
        fields = self.build(payload=payload)
        self.assertNotIn("builtArea", fields)

    def test_unclassified_listing_defaults_to_presale(self):
        fields = self.build()
        self.assertEqual(fields["saleStatus"], "presale")

    def test_resale_is_preserved_when_stated(self):
        dev = _dev(listing_type="Resale")
        fields = self.build(dev=dev)
        self.assertEqual(fields["saleStatus"], "resale")

    def test_price_per_sqm_never_becomes_a_unit_price(self):
        """docs/ARCHITECTURE.md §5.1: a sampled estimate is not a unit price."""
        payload = _payload()
        payload["structured"].pop("price_range")
        payload["price_per_sqm"] = {"currency": "MXN", "values": {"2 Bedroom": 60000}}
        fields = self.build(payload=payload)
        self.assertNotIn("priceFrom", fields)
        self.assertTrue(fields["priceOnRequest"])

    def test_generated_copy_is_used_for_the_body(self):
        fields = self.build(generated={
            "description_html": "<h2>About</h2><p>Written copy.</p>",
            "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>",
            "meta_description": "Written meta.",
            "intro_html": "<p>Short intro.</p>",
        })
        self.assertIn("Written copy.", fields["description"])
        self.assertNotIn("Pool", fields["description"])
        self.assertEqual(fields["metaDescription"], "Written meta.")
        self.assertEqual(fields["summary"], "Short intro.")

    def test_empty_values_are_omitted(self):
        payload = {"structured": {}, "size_m2_min": None, "size_m2_max": None}
        fields = self.build(payload=payload)
        for key, value in fields.items():
            self.assertNotIn(value, ("", [], {}), f"{key} should have been omitted")


class DeliveryFieldTest(unittest.TestCase):
    def build(self, **dev):
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=_fresh()):
            return wix_service.build_listings_fields(
                _dev(**dev), _payload(), generated_content={})

    def test_planned_month_and_immediate_are_written(self):
        self.assertEqual(self.build(delivery="mar-2027", delivery_date="2027-03-01")["delivery"],
                         "2027-03")
        self.assertEqual(self.build(delivery="Inmediata")["delivery"], "immediate")

    def test_no_stated_delivery_writes_nothing(self):
        self.assertNotIn("delivery", self.build())


class ConfidenceFieldsTest(unittest.TestCase):
    """D2: every Susi row carries the code-computed confidence and its reasons."""

    def build(self):
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=_fresh()):
            return wix_service.build_listings_fields(
                _dev(), _payload(), generated_content={})

    def test_confidence_columns_come_from_the_projected_facts(self):
        from mcp_server import ingestion_projection

        facts = {
            "price": {"from": None, "to": None, "currency": None},
            "sizeM2Min": None, "bedroomsMin": 1, "bathrooms": None,
            "availability": None,
            "updatedFromSourceAt": "2026-12-01T00:00:00Z",
        }
        projected = {"item": {"facts": facts}}
        with mock.patch.object(
                ingestion_projection, "project_listing",
                return_value=projected) as project:
            fields = self.build()
        project.assert_called_once_with("test-dev", 1, today=None)
        # The badge judges the price the row shows, not only the price list.
        shown = dict(facts, price=dict(facts["price"], **{"from": fields["priceFrom"]}))
        expected = ingestion_projection.listing_confidence(shown)
        self.assertEqual(fields["confidence"], expected["level"])
        self.assertEqual(fields["confidenceReasons"], expected["reasons"])
        self.assertEqual(fields["confidenceReasonsEs"], expected["reasonsEs"])

    def test_a_projection_failure_omits_the_confidence_columns(self):
        from mcp_server import ingestion_projection

        with mock.patch.object(
                ingestion_projection, "project_listing",
                side_effect=ValueError("unknown development")):
            fields = self.build()
        for key in ("confidence", "confidenceReasons", "confidenceReasonsEs"):
            self.assertNotIn(key, fields)

    def test_create_is_unpublished_and_update_keeps_the_live_publish_state(self):
        fields = self.build()
        self.assertIs(fields["published"], False)
        live = {"id": "item-1", "data": {"slug": "live---tulum",
                                         "city": "tulum", "saleStatus": "presale",
                                         "currency": "USD", "published": True}}
        resolved, identity = wix_service.resolve_update(
            live, fields, _payload(), _dev(), None, "development")
        self.assertNotIn("published", resolved)
        self.assertIs(identity["published"], True)
        self.assertIs(wix_service.row_body(resolved, identity)["published"], True)
        # A create has no remote state to pin and writes its hidden default.
        resolved_new, identity_new = wix_service.resolve_update(
            None, fields, _payload(), _dev(), None, "development")
        self.assertIs(resolved_new["published"], False)
        self.assertNotIn("published", identity_new)


class ListingFactColumnsTest(unittest.TestCase):
    """Phase 3b: amenities, price per m², list date, available units, sold share."""

    FACTS = {
        "price": {"from": 4_000_000, "to": 6_000_000, "currency": "MXN",
                  "sheetDateMax": "2026-12-14", "unitInventory": []},
        "amenities": ["pool", "gym", "not-a-category"],
        "pricePerSqm": {"currency": "MXN", "values": {"2_bed": 50_000}},
        "salesProgress": {"soldShare": 0.825, "unitsPrinted": 40, "sold": 33,
                          "asOf": "2026-11-09", "stale": False},
        "updatedFromSourceAt": "2026-12-14T00:00:00Z",
    }
    SITE = {
        "pricePerSqmRange": {"from": 40_000, "to": 60_000, "currency": "MXN"},
        "availableUnits": {"available": 7, "printed": 40, "byType": {"2_bed": 7},
                           "asOf": "2026-12-14", "asOfMin": "2026-12-14"},
    }

    def build(self, payload=None, freshness=None, facts=None, site=None):
        from mcp_server import ingestion_projection

        projected = {"item": {"facts": facts or self.FACTS},
                     "site_facts": self.SITE if site is None else site}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness or _fresh()), \
                mock.patch.object(ingestion_projection, "project_listing",
                                  return_value=projected), \
                mock.patch.object(wix_service.currency_module, "convert",
                                  side_effect=lambda amount, a, b: amount / 20 if a != b else amount):
            return wix_service.build_listings_fields(
                _dev(), payload or _payload(), generated_content={})

    def test_every_fact_the_record_has_is_a_column(self):
        fields = self.build()
        self.assertEqual(fields["amenities"], ["Pool", "Gym"])
        self.assertEqual(fields["amenitiesEs"], ["Alberca", "Gimnasio"])
        self.assertEqual(fields["pricePerSqmFrom"], 2000.0)
        self.assertEqual(fields["pricePerSqmTo"], 3000.0)
        self.assertEqual(fields["priceListDate"], "2026-12-14")
        self.assertEqual(json.loads(fields["availableUnits"])["byType"], {"2_bed": 7})
        self.assertEqual(json.loads(fields["salesProgress"]),
                         {"asOf": "2026-11-09", "sold": 33, "soldShare": 0.825,
                          "unitsPrinted": 40})

    def test_a_size_span_keeps_both_ends(self):
        fields = self.build()
        self.assertEqual((fields["builtAreaFrom"], fields["builtArea"]), (80.0, 120.0))
        single = _payload(size_m2_min=95, size_m2_max=95)
        single["size_m2_min"] = single["size_m2_max"] = 95
        fields = self.build(payload=single)
        self.assertEqual(fields["builtArea"], 95.0)
        self.assertNotIn("builtAreaFrom", fields)

    def test_a_missing_fact_writes_no_column(self):
        facts = dict(self.FACTS, amenities=None, salesProgress=None)
        fields = self.build(facts=facts, site={})
        for key in ("amenities", "amenitiesEs", "pricePerSqmFrom", "pricePerSqmTo",
                    "availableUnits", "salesProgress"):
            self.assertNotIn(key, fields)

    def test_no_shown_price_shows_no_priced_figure(self):
        payload = _payload()
        payload["structured"].pop("price_range")
        fields = self.build(payload=payload)
        self.assertTrue(fields["priceOnRequest"])
        for key in ("pricePerSqmFrom", "pricePerSqmTo", "priceListDate",
                    "availableUnits", "salesProgress"):
            self.assertNotIn(key, fields)
        self.assertEqual(fields["amenities"], ["Pool", "Gym"])

    def test_a_withdrawn_row_keeps_amenities_and_no_priced_figure(self):
        row = wix_service.withdrawn_row(self.build())
        self.assertEqual(row["amenities"], ["Pool", "Gym"])
        for key in ("pricePerSqmFrom", "priceListDate", "availableUnits", "salesProgress"):
            self.assertNotIn(key, row)

    def test_a_review_that_withheld_the_price_withholds_the_per_m2_figures(self):
        payload = _payload()
        payload["_review_omitted_fields"] = ["price"]
        fields = self.build(payload=payload)
        for key in ("pricePerSqmFrom", "pricePerSqmTo", "priceListDate"):
            self.assertNotIn(key, fields)


class PriceHistoryFieldTest(unittest.TestCase):
    """The page's price evolution, as compact JSON for the `priceHistory` field."""

    def build(self, history, *, freshness=None):
        payload = _payload()
        payload["development"] = {"price_history": history}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness or _fresh()):
            return wix_service.build_listings_fields(
                _dev(), payload, generated_content={},
            )

    def _history(self, *, points=2):
        # Deliberately unsorted: the field must come out oldest first.
        rows = [
            {"approved_at": "2026-03-01T09:00:00",
             "unit_counts": {"price_1_bed": 3, "price_2_bed": 3}},
            {"approved_at": "2026-01-01T09:00:00",
             "unit_counts": {"price_1_bed": 3, "price_2_bed": 4}},
        ]
        series = {
            "price_1_bed": [
                {"approved_at": "2026-03-01T09:00:00", "value": 78_000,
                 "currency": "MXN", "usd": 3_900.2},
                {"approved_at": "2026-01-01T09:00:00", "value": 72_000,
                 "currency": "MXN", "usd": 3_600.6},
            ],
            "price_2_bed": [
                {"approved_at": "2026-03-01T09:00:00", "value": 88_000,
                 "currency": "MXN", "usd": 4_400.4},
                {"approved_at": "2026-01-01T09:00:00", "value": 80_000,
                 "currency": "MXN", "usd": 4_000.4},
            ],
        }
        if points == 1:
            rows, series = rows[:1], {key: values[:1] for key, values in series.items()}
        return {
            "computed_points": points,
            "displayable_points": points,
            "history": rows,
            "per_sqm": series,
            "change_pct": 10.0,
            "compared_typologies": 2,
        }

    def test_two_computed_points_become_compact_sorted_json(self):
        fields = self.build(self._history())
        self.assertIn("priceHistory", fields)
        data = json.loads(fields["priceHistory"])
        self.assertEqual(data["currency"], "USD")
        self.assertEqual(data["changePct"], 10.0)
        self.assertEqual(data["comparedTypologies"], 2)
        # Canonical unit keys, whole-unit per-m², oldest first.
        self.assertEqual(data["points"], [
            {"date": "2026-01-01",
             "perSqm": {"1_bed": 3601, "2_bed": 4000},
             "units": {"1_bed": 3, "2_bed": 4}},
            {"date": "2026-03-01",
             "perSqm": {"1_bed": 3900, "2_bed": 4400},
             "units": {"1_bed": 3, "2_bed": 3}},
        ])
        self.assertEqual(
            fields["priceHistory"],
            json.dumps(data, separators=(",", ":"), sort_keys=True),
        )

    def test_points_are_dated_by_their_price_lists(self):
        history = self._history()
        # The March row carries the January sheet, and the reverse: the field
        # must follow the sheets, not the approvals.
        history["per_sqm"]["price_2_bed"][0]["date"] = "2025-01-30"
        history["per_sqm"]["price_2_bed"][1]["date"] = "2025-01-02"
        history["history"][0]["date"] = "2025-01-30"
        history["history"][1]["date"] = "2025-01-02"

        data = json.loads(self.build(history)["priceHistory"])

        self.assertEqual([point["date"] for point in data["points"]],
                         ["2025-01-02", "2025-01-30"])
        # The 2025-01-02 point is the one approved in January (80,000 MXN).
        self.assertEqual(data["points"][0]["perSqm"]["2_bed"], 4_000)

    def test_only_typologies_resting_on_enough_units_are_charted(self):
        history = self._history()
        # summary() leaves the one-unit typology out of the series entirely.
        history["per_sqm"].pop("price_1_bed")
        for row in history["history"]:
            row["unit_counts"]["price_1_bed"] = 1

        data = json.loads(self.build(history)["priceHistory"])

        for point in data["points"]:
            self.assertNotIn("1_bed", point["perSqm"])
            self.assertNotIn("1_bed", point["units"])

    def test_no_displayable_points_is_omitted(self):
        history = self._history()
        history["displayable_points"] = 0
        self.assertNotIn("priceHistory", self.build(history))

    def test_one_computed_point_is_omitted(self):
        self.assertNotIn("priceHistory", self.build(self._history(points=1)))

    def test_expired_listing_does_not_chart_a_price_it_withdrew(self):
        expired = {"state": "expired", "as_of": None, "text": "", "verdict_allowed": False}
        self.assertNotIn("priceHistory", self.build(self._history(), freshness=expired))

    def test_the_whole_row_write_drops_a_field_the_facts_lost(self):
        # A PUT replaces the item: a field absent from the body is removed.
        live = {"id": "item-1", "data": {"slug": "live---tulum", "priceHistory": "{}",
                                         "published": True, "bedsFrom": 3}}
        resolved, kept = wix_service.resolve_update(live, {"title": "Test Dev"})
        self.assertEqual(wix_service.row_body(resolved, kept),
                         {"title": "Test Dev", "slug": "live---tulum", "published": True})


class InformationNoticeTest(unittest.TestCase):
    """Not-fresh listings carry a bilingual call to action, never a buyer warning."""

    def build(self, state, as_of="2026-06-01"):
        freshness = {"state": state, "as_of": as_of, "text": "", "verdict_allowed": True}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness):
            return wix_service.build_listings_fields(_dev(), _payload(), generated_content={})

    def test_fresh_has_no_notice_and_the_sync_clears_an_old_one(self):
        fields = self.build("fresh")
        self.assertFalse(fields.get("notice"))
        self.assertFalse(fields.get("noticeEs"))

    def test_stale_keeps_the_price_and_dates_it_in_both_languages(self):
        fields = self.build("stale")
        self.assertIn("priceFrom", fields)
        self.assertIn("2026-06-01", fields["notice"])
        self.assertIn("2026-06-01", fields["noticeEs"])
        # The price detail is the price, not an English sentence on the ES page.
        self.assertNotIn("contact", fields.get("priceNote", "").lower())

    def test_expired_withdraws_the_price_and_asks_for_contact(self):
        fields = self.build("expired", as_of=None)
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)
        self.assertIn("contact us", fields["notice"].lower())
        self.assertIn("contáctanos", fields["noticeEs"].lower())
        self.assertNotIn("warning", fields)


def _typed_payload(price, *, subject_kind="development", **structured_over):
    """A payload carrying the typed price fact (S11)."""
    structured = {
        "price": {**price, "subject_kind": subject_kind},
        "subject_kind": subject_kind,
        "price_range": price.get("raw"),
        "currency": price.get("currency"),
        "size_m2_min": 80,
        "size_m2_max": 120,
        "description": "A development in Playa.",
    }
    structured.update(structured_over)
    return {"structured": structured, "size_m2_min": 80, "size_m2_max": 120}


def _price(shape, low, high=None, currency="MXN", *, raw=None, observed_at=None,
           reason=None):
    return {"shape": shape, "amount_min": low,
            "amount_max": high if high is not None else low,
            "currency": currency, "raw": raw or "", "observed_at": observed_at,
            "reason": reason, "status": "stated", "currency_source": "stated_in_text"}


class TypedPriceDeliveryTest(unittest.TestCase):
    """Every delivered price field is projected from `structured.price` alone.

    Measured live defects: `acacia` published `from 3,626,405 MXN` as an exact
    `priceFrom`; `aak-g01` published a USD figure beside MXN copy.
    """

    def build(self, dev, payload, freshness=None):
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=freshness or _fresh()):
            return wix_service.build_listings_fields(dev, payload,
                                                     generated_content={})

    def test_exact_delivers_one_amount_and_no_upper_bound(self):
        fields = self.build(
            _dev(), _typed_payload(_price("exact", 2_600_000, raw="MXN 2,600,000"),
                                   subject_kind="development"),
        )
        self.assertIsInstance(fields["priceFrom"], float)
        self.assertNotIn("priceTo", fields)
        self.assertFalse(fields["priceOnRequest"])

    def test_from_carries_the_qualifier_with_the_amount(self):
        fields = self.build(
            _dev(),
            _typed_payload(_price("from", 3_626_405, raw="from 3,626,405 MXN"),
                           subject_kind="development"),
        )
        self.assertEqual(fields["currency"], "USD")
        self.assertIn("priceFrom", fields)
        self.assertNotIn("priceTo", fields)
        self.assertFalse(fields["priceOnRequest"])
        note = fields["priceNote"]
        self.assertTrue(note.startswith("From "), note)
        # One fact, one rendering: the note states the currency it delivers.
        self.assertIn("USD", note)
        self.assertNotIn("MXN", note)
        self.assertEqual(note, wix_service._delivered_price(
            {**_price("from", 3_626_405, raw="from 3,626,405 MXN"),
             "subject_kind": "development"})["note_en"])

    def test_range_delivers_both_bounds(self):
        fields = self.build(
            _dev(),
            _typed_payload(_price("range", 2_460_092, 10_436_205,
                                  raw="2,460,092 - 10,436,205 MXN")),
        )
        self.assertIn("priceTo", fields)
        self.assertGreater(fields["priceTo"], fields["priceFrom"])
        self.assertIn(" - ", fields["priceNote"])
        self.assertIn("USD", fields["priceNote"])

    def test_on_request_withholds_every_amount(self):
        fields = self.build(
            _dev(),
            _typed_payload(_price("on_request", None, currency=None,
                                  reason="the source publishes the project price "
                                         "and no price for this unit"),
                           subject_kind="unit"),
        )
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)
        self.assertNotIn("priceTo", fields)
        self.assertNotIn("priceNote", fields)

    def test_every_shape_is_written_as_data_beside_the_amounts(self):
        """The site renders the qualifier from this field, not from prose.

        Measured: 23 live listings carry a `from` price and the site printed
        `acacia` as `$182,386 USD` — one exact asking price.
        """
        cases = {
            "exact": _price("exact", 2_600_000, raw="MXN 2,600,000"),
            "from": _price("from", 3_626_405, raw="from 3,626,405 MXN"),
            "range": _price("range", 2_460_092, 10_436_205,
                            raw="2,460,092 - 10,436,205 MXN"),
            "on_request": _price("on_request", None, currency=None),
        }
        for shape, price in cases.items():
            with self.subTest(shape=shape):
                fields = self.build(_dev(), _typed_payload(price))
                self.assertEqual(fields.get("priceShape"), shape)

    def test_a_withdrawn_price_is_on_request_and_not_a_stale_shape(self):
        expired = {"state": "expired", "as_of": None, "text": "",
                   "verdict_allowed": False}
        fields = self.build(
            _dev(),
            _typed_payload(_price("from", 3_626_405, raw="from 3,626,405 MXN")),
            freshness=expired,
        )
        self.assertNotIn("priceFrom", fields)
        self.assertEqual(fields["priceShape"], "on_request")

    def test_a_unit_price_is_converted_to_usd(self):
        # Owner D1 (2026-12-22): currency is never a blocker; a unit is shown
        # in the collection's USD convention at the daily rate.
        with mock.patch.object(wix_service.currency_module, "convert",
                          side_effect=lambda amount, src, dst: amount / 20.0):
            fields = self.build(
                {"slug": "aak-g01", "name": "AAK G01", "location": "Tulum",
                 "subject_kind": "unit", "parent_slug": "aak", "unit_code": "G01"},
                _typed_payload(_price("exact", 2_600_000, raw="MXN 2,600,000"),
                               subject_kind="unit"),
            )
        self.assertEqual(fields["currency"], "USD")
        self.assertEqual(fields["priceFrom"], 130_000.0)
        self.assertNotIn("MXN", fields["priceNote"])

    def test_a_stated_price_without_a_currency_is_withheld(self):
        fields = self.build(
            _dev(), _typed_payload(_price("exact", 2_600_000, currency=None)),
        )
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)

    def test_a_legacy_payload_is_typed_once_and_still_delivered(self):
        legacy = {"structured": {"price_range": "from 5,000,000 MXN",
                                 "currency": "MXN"}, "size_m2_min": 80}
        fields = self.build(_dev(), legacy)
        self.assertIn("priceFrom", fields)
        self.assertIn("From ", fields["priceNote"])

    def test_the_note_is_available_in_spanish_from_the_same_fact(self):
        delivered = wix_service._delivered_price(
            {**_price("from", 3_626_405), "subject_kind": "development"})
        self.assertTrue(delivered["note_es"].startswith("Desde "), delivered)


class UnitPriceFreshnessTest(unittest.TestCase):
    """A unit's dated asking price dates the page, not the project's old sheet."""

    def test_a_newer_unit_price_moves_a_stale_document_date(self):
        stale = {"state": "stale", "as_of": "2026-04-14", "text": "",
                 "verdict_allowed": True}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=stale), \
             mock.patch.object(wix_service.freshness_module, "state_from_date",
                               return_value="fresh"):
            state = wix_service._freshness_for(
                "aak-g01", {"observed_at": "2026-10-19"}, subject_kind="unit")
        self.assertEqual(state["state"], "fresh")
        self.assertEqual(state["as_of"], "2026-10-19")

    def test_a_development_keeps_its_document_date(self):
        stale = {"state": "stale", "as_of": "2026-04-14", "text": "",
                 "verdict_allowed": True}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=stale):
            state = wix_service._freshness_for(
                "acacia", {"observed_at": "2026-10-19"}, subject_kind="development")
        self.assertEqual(state["state"], "stale")
        self.assertEqual(state["as_of"], "2026-04-14")

    def test_an_expired_source_is_never_revived_by_a_new_price(self):
        expired = {"state": "expired", "as_of": None, "text": "",
                   "verdict_allowed": False}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=expired):
            state = wix_service._freshness_for(
                "aak-g01", {"observed_at": "2026-10-19"}, subject_kind="unit")
        self.assertEqual(state["state"], "expired")

    def test_an_expired_listing_still_withdraws_the_unit_price(self):
        expired = {"state": "expired", "as_of": None, "text": "",
                   "verdict_allowed": False}
        payload = _typed_payload(_price("exact", 2_600_000), subject_kind="unit")
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=expired):
            fields = wix_service.build_listings_fields(
                {"slug": "aak-g01", "name": "AAK G01", "location": "Tulum",
                 "subject_kind": "unit"}, payload, generated_content={})
        self.assertTrue(fields["priceOnRequest"])
        self.assertNotIn("priceFrom", fields)
        self.assertNotIn("priceTo", fields)


class OmittedFactDeliveryTest(unittest.TestCase):
    """A fact the review withheld is not delivered by any route.

    Measured live: seven listings had `bedrooms_min`/`bedrooms_max` omitted by an
    approving review, and the field map still published a count parsed out of the
    unit-type prose. The effective payload is the authorisation; the adapter must
    not re-derive what it does not carry.
    """

    def build(self, payload, *, omitted=None):
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=_fresh()):
            return wix_service.build_listings_fields(
                _dev(), payload, generated_content={}, omitted=omitted,
            )

    def test_omitted_bedrooms_are_not_parsed_back_out_of_unit_types(self):
        payload = _payload(unit_types="1-4 Bedroom", bedrooms_min=None,
                           bedrooms_max=None)
        payload["_review_omitted_fields"] = ["bedrooms_min", "bedrooms_max"]
        fields = self.build(payload)
        self.assertNotIn("bedsFrom", fields)
        self.assertNotIn("bedsTo", fields)

    def test_the_same_payload_without_the_omission_still_derives_bedrooms(self):
        payload = _payload(unit_types="1-4 Bedroom", bedrooms_min=None,
                           bedrooms_max=None)
        fields = self.build(payload)
        self.assertEqual(fields["bedsFrom"], 4)

    def test_an_omitted_price_is_price_on_request_not_the_old_figure(self):
        payload = _typed_payload(
            _price("exact", 2_600_000, raw="MXN 2,600,000"),
            subject_kind="unit",
        )
        payload["_review_omitted_fields"] = ["price_range", "currency"]
        fields = self.build(payload)
        self.assertTrue(fields["priceOnRequest"])
        for key in ("priceFrom", "priceTo", "priceNote", "priceShape"):
            self.assertNotIn(key, fields)

    def test_an_explicit_omitted_argument_wins_over_the_payload(self):
        payload = _payload(bedrooms_min=3, bedrooms_max=3)
        fields = self.build(payload, omitted=["bedrooms_min"])
        self.assertNotIn("bedsFrom", fields)
        self.assertNotIn("bedsTo", fields)

    def test_omitted_size_withholds_built_area(self):
        payload = _payload(size_m2_min=80, size_m2_max=120)
        self.assertNotIn("builtArea", self.build(payload, omitted=["size_m2_min"]))
        self.assertNotIn("builtArea", self.build(payload, omitted=["size_m2_min", "size_m2_max"]))
        self.assertEqual(self.build(payload)["builtArea"], 120.0)

    def test_a_named_bound_withholds_both_bounds_of_a_pair(self):
        payload = _payload(bedrooms_min=1, bedrooms_max=4, unit_types="1-4 Bedroom")
        for name in ("bedrooms_min", "bedrooms_max", "structured.bedrooms_min"):
            with self.subTest(omitted=name):
                fields = self.build(payload, omitted=[name])
                self.assertNotIn("bedsFrom", fields)
                self.assertNotIn("bedsTo", fields)
        fields = self.build(payload, omitted=["bathrooms"])
        self.assertNotIn("baths", fields)
        self.assertEqual(self.build(payload)["baths"], 2.0)

    def test_an_omitted_zone_or_location_withholds_place_fields(self):
        payload = _payload()
        zone_omitted = self.build(payload, omitted=["zone"])
        self.assertNotIn("neighbourhood", zone_omitted)
        self.assertIn("city", zone_omitted)
        for name in ("location", "region"):
            with self.subTest(omitted=name):
                fields = self.build(payload, omitted=["zone", name])
                self.assertNotIn("neighbourhood", fields)
                self.assertNotIn("city", fields)
        fields = self.build(payload, omitted=["neighbourhood"])
        self.assertNotIn("neighbourhood", fields)
        self.assertIn("city", fields)

    def test_a_withheld_field_is_named_for_clearing_on_the_item(self):
        self.assertIn("builtArea", wix_service._omitted_wix_fields(["size_m2_min"]))
        self.assertIn("lotArea", wix_service._omitted_wix_fields(["lot_area_m2_max"]))
        self.assertIn("bedsTo", wix_service._omitted_wix_fields(["structured.bedrooms_max"]))
        self.assertIn("neighbourhood", wix_service._omitted_wix_fields(["payload.region"]))
        self.assertEqual(wix_service._omitted_wix_fields(["garage_spaces"]), set())
        self.assertEqual(wix_service._omitted_wix_fields(None), set())

    def test_no_omission_leaves_the_field_map_untouched(self):
        # The suppression is a pass-through with no omission: the map is the one
        # this adapter produced before it answered review omissions at all.
        payload = _payload(unit_types="1-4 Bedroom", bedrooms_min=1, bedrooms_max=4)
        baseline = self.build(payload)
        self.assertEqual(self.build(payload, omitted=[]), baseline)
        self.assertEqual(
            json.dumps(self.build(payload, omitted=None), sort_keys=True),
            json.dumps(baseline, sort_keys=True),
        )
        unchanged = dict(baseline)
        self.assertIs(wix_service._without_omitted(unchanged, None), unchanged)
        self.assertIs(wix_service._without_omitted(unchanged, []), unchanged)
        for key in ("title", "slug", "city", "neighbourhood", "currency",
                    "priceFrom", "priceTo", "priceShape", "priceNote", "pricePeriod",
                    "priceOnRequest", "bedsFrom", "bedsTo", "baths", "builtArea"):
            self.assertIn(key, baseline)

    def test_the_legacy_editor_map_honours_the_same_omission(self):
        payload = _payload(unit_types="1-4 Bedroom", bedrooms_min=None, bedrooms_max=None)
        fields = wix_service.build_fields(
            _dev(), payload, generated_content={},
            omitted=["bedrooms_min", "bedrooms_max"],
        )
        self.assertIsNone(fields[wix_service.WIX_FIELD_BY_KEY["bedrooms"]])
        self.assertEqual(
            wix_service.build_fields(_dev(), payload, generated_content={})[
                wix_service.WIX_FIELD_BY_KEY["bedrooms"]],
            "4",
        )
        posted = wix_service.build_fields(
            _dev(), payload, generated_content={}, omitted=["price_range"],
        )
        self.assertNotIn(wix_service.WIX_FIELD_BY_KEY["price"], posted)
        self.assertNotIn(wix_service.WIX_FIELD_BY_KEY["price_range"], posted)
        self.assertNotIn(
            "Current price range",
            posted.get(wix_service.WIX_FIELD_BY_KEY["amenities_html"], ""),
        )
        sized = wix_service.build_fields(
            _dev(), _payload(), generated_content={},
            omitted=["size_m2_min", "size_m2_max"],
        )
        self.assertNotIn(
            "Built area",
            sized.get(wix_service.WIX_FIELD_BY_KEY["amenities_html"], ""),
        )


class SpanishRowFieldsTest(unittest.TestCase):
    """The approved Spanish copy is written onto the row's `*Es` columns.

    The Headless `Listings` collection carries row-level Spanish twins and the
    site reads them directly. The Translation Manager path is not available on
    this project, so a frozen `es` bundle that only went there reached nothing.
    """

    SPANISH_SPECS = "<h2>Especificaciones del inmueble</h2><ul><li>Recámaras: 2</li></ul>"
    ENGLISH_SPECS = "<h2>Property Specifications</h2><ul><li>Bedrooms: 2</li></ul>"
    SPANISH = {
        "seo_title": "Test Dev | Departamento en Playa del Carmen",
        "intro_html": '<div style="text-align: center;"><h2>Test Dev</h2>'
                      "<p>Introducción en español.</p></div>",
        "description_html": "<h2>Descripción</h2><p>Cuerpo en español.</p>",
        "amenities_html": "<h2>Amenidades</h2><ul><li>Alberca</li></ul>" + SPANISH_SPECS,
        "meta_description": "Test Dev, departamento en preventa en Playa del Carmen.",
        # Writer metadata that is not copy: it must not be mistaken for text.
        "price_display": "Desde $300,000 USD",
        "source_hash": "abc123",
        "writer_version": "wix-translation-9",
    }

    ENGLISH = {
        "seo_title": "English marketing title",
        "intro_html": "<p>English intro.</p>",
        "description_html": "<h2>English</h2><p>English body.</p>",
        "amenities_html": "<h2>Amenities</h2><ul><li>Pool</li></ul>" + ENGLISH_SPECS,
        "meta_description": "English meta.",
    }

    def build(self, generated):
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=_fresh()):
            return wix_service.build_listings_fields(
                _dev(), _payload(), generated_content=generated,
            )

    def spanish_build(self, **over):
        spanish = dict(self.SPANISH)
        spanish.update(over)
        return self.build({**self.ENGLISH, "es": spanish})

    def test_the_twins_are_the_spanish_values_not_the_english_ones(self):
        fields = self.spanish_build()
        self.assertEqual(fields["titleEs"], self.SPANISH["seo_title"])
        self.assertEqual(fields["summaryEs"], "Test Dev Introducción en español.")
        self.assertEqual(
            fields["descriptionEs"],
            self.SPANISH["description_html"] + self.SPANISH_SPECS,
        )
        self.assertEqual(fields["metaDescriptionEs"],
                         self.SPANISH["meta_description"])
        for key in ("titleEs", "summaryEs", "descriptionEs", "metaDescriptionEs"):
            self.assertNotIn("English", fields[key], key)

    def test_the_summary_is_plain_text_in_a_text_column(self):
        fields = self.spanish_build()
        self.assertNotIn("<", fields["summaryEs"])
        self.assertNotIn("Introducción</p>", fields["summaryEs"])

    def test_the_plain_text_summary_keeps_the_same_cap_as_the_english_one(self):
        fields = self.spanish_build(intro_html="<p>" + ("palabra " * 200) + "</p>")
        self.assertEqual(len(fields["summaryEs"]), 600)

    def test_the_meta_keeps_the_same_cap_as_the_english_one(self):
        fields = self.spanish_build(meta_description="m" * 200)
        self.assertEqual(len(fields["metaDescriptionEs"]), 160)

    def test_the_rich_text_description_follows_the_english_composition(self):
        fields = self.spanish_build()
        self.assertEqual(fields["descriptionEs"],
                         self.SPANISH["description_html"] + self.SPANISH_SPECS)
        self.assertEqual(fields["description"],
                         self.ENGLISH["description_html"] + self.ENGLISH_SPECS)
        # Amenities are the `amenities` columns' block, never the body's.
        self.assertNotIn("Alberca", fields["descriptionEs"])
        self.assertNotIn("Pool", fields["description"])

    def test_the_title_falls_back_to_the_listing_name_not_the_english_title(self):
        spanish = {key: value for key, value in self.SPANISH.items()
                   if key != "seo_title"}
        fields = self.build({**self.ENGLISH, "es": spanish})
        self.assertEqual(fields["titleEs"], "Test Dev")
        self.assertNotEqual(fields["titleEs"], self.ENGLISH["seo_title"])

    def test_a_bundle_without_spanish_writes_no_twin_field(self):
        writer_metadata = {
            "price_display": "Desde $300,000 USD",
            "source_hash": "abc123",
            "writer_version": "wix-translation-9",
        }
        for bundle in ({}, self.ENGLISH,
                       {**self.ENGLISH, "es": {}},
                       {**self.ENGLISH, "es": writer_metadata},
                       {**self.ENGLISH, "es": "not a bundle"}):
            with self.subTest(bundle=bundle.get("es", "absent")):
                fields = self.build(bundle)
                # The same bundle with no `es` key at all is the reference: the
                # Spanish block must add nothing and remove nothing.
                baseline = self.build({key: value for key, value in bundle.items()
                                       if key != "es"})
                self.assertEqual(
                    json.dumps(fields, sort_keys=True),
                    json.dumps(baseline, sort_keys=True),
                    "a bundle with no Spanish copy must map exactly as before",
                )
                for key in ("titleEs", "summaryEs", "descriptionEs",
                            "metaDescriptionEs"):
                    self.assertNotIn(key, fields)

    def test_a_withheld_spanish_description_is_absent_and_cleared(self):
        # `es.description_html` is a required block, so a bundle missing it is
        # the copy gate's refusal. Amenities alone are not the Spanish overview.
        spanish = {key: value for key, value in self.SPANISH.items()
                   if key != "description_html"}
        fields = self.build({**self.ENGLISH, "es": spanish})
        self.assertNotIn("descriptionEs", fields)
        self.assertNotIn("Cuerpo en español", json.dumps(fields))

    def test_a_withheld_spanish_intro_or_meta_is_not_filled_from_english(self):
        spanish = {key: value for key, value in self.SPANISH.items()
                   if key not in {"intro_html", "meta_description", "seo_title"}}
        fields = self.build({**self.ENGLISH, "es": spanish})
        self.assertNotIn("summaryEs", fields)
        self.assertNotIn("metaDescriptionEs", fields)
        # The title still has an honest Spanish source: the listing name.
        self.assertEqual(fields["titleEs"], "Test Dev")

    def test_the_notice_pair_is_never_duplicated_from_the_bundle(self):
        spanish = dict(self.SPANISH, notice="Aviso del paquete")
        stale = {"state": "stale", "as_of": "2026-06-01", "text": "",
                 "verdict_allowed": True}
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=stale):
            fields = wix_service.build_listings_fields(
                _dev(), _payload(), generated_content={**self.ENGLISH, "es": spanish},
            )
        self.assertEqual(fields["noticeEs"], wix_service.freshness_module.notice(
            stale)["es"])
        self.assertNotEqual(fields["noticeEs"], "Aviso del paquete")
        self.assertNotIn("Aviso del paquete", json.dumps(fields))

    def test_the_editor_target_is_unchanged(self):
        with mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=_fresh()):
            without = wix_service.build_fields(
                _dev(), _payload(), generated_content=dict(self.ENGLISH))
            with_es = wix_service.build_fields(
                _dev(), _payload(),
                generated_content={**self.ENGLISH, "es": dict(self.SPANISH)})
        self.assertEqual(json.dumps(with_es, sort_keys=True),
                         json.dumps(without, sort_keys=True))
        self.assertEqual(
            sorted(set(with_es) & {"titleEs", "summaryEs", "descriptionEs",
                                   "metaDescriptionEs"}),
            [],
        )

class SpanishDryRunReportTest(unittest.TestCase):
    """The dry run must show the Spanish fields as changes like any other."""

    SITE_ID = "site-id"
    COLLECTION = "Listings"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(wix_service.config, "CATALOG_DB",
                                  Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        wix_service.db._local.conn = None
        self.addCleanup(setattr, wix_service.db._local, "conn", None)
        wix_service.db.init_db()
        self.slug = "test-dev"
        wix_service.db.insert_development(
            {"slug": self.slug, "name": "Test Dev", "location": "Playa del Carmen",
             "zone": "Centro", "property_type": "Condo"},
            lifecycle_state="active", canonical_source="test",
        )
        wix_service.db.update_development_fields(self.slug, {"data_state": "current"})

    def _run(self, generated, *, dry_run=True, live_spanish=None):
        from contextlib import ExitStack
        live = {
            "title": "Test Dev", "slug": "test-dev---playa-del-carmen",
            "city": "playa-del-carmen", "_publishStatus": "PUBLISHED",
        }
        live.update(live_spanish or {})
        self.bodies = []
        stored = dict(live)

        def fake_request(method, url, *, headers=None, json=None, **kwargs):
            if json and isinstance(json, dict) and "dataItem" in json:
                self.bodies.append(json)
                stored.update(json["dataItem"].get("data") or {})
            return {"dataItem": {"id": "item-1",
                                 "data": {**stored, "_publishStatus": "PUBLISHED"}},
                    "dataItems": [{"id": "item-1",
                                   "data": {**stored, "_publishStatus": "PUBLISHED"}}]}

        with ExitStack() as stack:
            for name, value in (("WIX_SYNC_ENABLED", True),
                                ("WIX_API_KEY", "test-key"),
                                ("WIX_HEADLESS_ENABLED", True),
                                ("WIX_LISTINGS_SITE_ID", self.SITE_ID),
                                ("WIX_LISTINGS_COLLECTION", self.COLLECTION),
                                ("WIX_SITE_ID", self.SITE_ID),
                                ("WIX_COLLECTION_ID", self.COLLECTION)):
                stack.enter_context(mock.patch.object(wix_service.config, name, value))
            wix_service.db.save_wix_link(self.slug, site_id=self.SITE_ID,
                                         collection_id=self.COLLECTION,
                                         item_id="item-1")
            stack.enter_context(mock.patch.object(
                wix_service, "sync_blockers", return_value=[]))
            stack.enter_context(mock.patch.object(
                wix_service, "is_listing_target", return_value=True))
            stack.enter_context(mock.patch.object(
                wix_service.db, "get_latest_publication_revision",
                return_value={"id": 1, "payload": {}}))
            stack.enter_context(mock.patch.object(
                wix_service.freshness_module, "state_for", return_value=_fresh()))
            stack.enter_context(mock.patch.object(
                wix_service, "_gallery_items", return_value=[]))
            stack.enter_context(mock.patch.object(
                wix_service, "_request", side_effect=fake_request))
            return wix_service.sync_development(
                self.slug,
                confirmation=wix_service.confirmation_token(self.slug),
                payload_override=_payload(),
                generated_content_override=generated,
                dry_run=dry_run,
            )

    def written_data(self):
        """The `data` of the one item write this run made."""
        writes = [body for body in self.bodies
                  if isinstance(body, dict) and "dataItem" in body
                  and "dataCollectionId" in body]
        self.assertEqual(len(writes), 1, writes)
        return writes[0]["dataItem"]["data"]

    def test_the_spanish_values_are_reported_as_changes(self):
        result = self._run({**SpanishRowFieldsTest.ENGLISH,
                            "es": dict(SpanishRowFieldsTest.SPANISH)})
        self.assertEqual(result["status"], "dry_run")
        changes = result["changes"]
        self.assertEqual(changes["titleEs"]["would_write"],
                         SpanishRowFieldsTest.SPANISH["seo_title"])
        self.assertIn("Introducción en español.", changes["summaryEs"]["would_write"])
        self.assertIn("Cuerpo en español.", changes["descriptionEs"]["would_write"])
        self.assertEqual(changes["metaDescriptionEs"]["would_write"],
                         SpanishRowFieldsTest.SPANISH["meta_description"])

    def test_without_spanish_the_report_has_no_spanish_change(self):
        result = self._run(dict(SpanishRowFieldsTest.ENGLISH))
        for key in ("titleEs", "summaryEs", "descriptionEs", "metaDescriptionEs"):
            self.assertNotIn(key, result["changes"])

    def test_the_write_carries_the_spanish_values(self):
        self._run({**SpanishRowFieldsTest.ENGLISH,
                   "es": dict(SpanishRowFieldsTest.SPANISH)}, dry_run=False)
        data = self.written_data()
        self.assertEqual(data["titleEs"], SpanishRowFieldsTest.SPANISH["seo_title"])
        self.assertIn("Cuerpo en español.", data["descriptionEs"])
        self.assertEqual(data["metaDescriptionEs"],
                         SpanishRowFieldsTest.SPANISH["meta_description"])

    def test_a_stale_spanish_value_is_cleared_when_the_copy_carries_none(self):
        self._run({"description_html": "<h2>English</h2><p>body</p>"},
                  dry_run=False,
                  live_spanish={"titleEs": "Título anterior",
                                "descriptionEs": "<h2>Descripción anterior</h2>",
                                "metaDescriptionEs": "Meta anterior"})
        data = self.written_data()
        # Absent from the whole-row write, so not left from the older revision.
        self.assertNotIn("descriptionEs", data)
        self.assertNotIn("metaDescriptionEs", data)
        self.assertNotIn("Título anterior", json.dumps(data))

    def test_a_create_does_not_send_a_null_for_an_unwritten_twin(self):
        self._run({"description_html": "<h2>English</h2><p>body</p>"},
                  dry_run=False)
        data = self.written_data()
        for key in ("titleEs", "summaryEs", "descriptionEs", "metaDescriptionEs"):
            self.assertNotIn(key, data)


