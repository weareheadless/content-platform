# -*- coding: utf-8 -*-
"""The Headless `Listings` field map (ADAPTERS.md §3.2 / §3.6).

These cover the cases the checklist names: full facts, missing price, missing
size, a conflicted field, and a price/m² that must not become a unit price.
"""
from __future__ import annotations

import json
import unittest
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
        self.assertTrue(fields["published"])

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
        """ADAPTERS.md §1.3: a sampled estimate is not a unit price."""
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
        self.assertIn("Pool", fields["description"])
        self.assertEqual(fields["metaDescription"], "Written meta.")
        self.assertEqual(fields["summary"], "Short intro.")

    def test_empty_values_are_omitted(self):
        payload = {"structured": {}, "size_m2_min": None, "size_m2_max": None}
        fields = self.build(payload=payload)
        for key, value in fields.items():
            self.assertNotIn(value, ("", [], {}), f"{key} should have been omitted")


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

    def test_the_field_is_cleared_when_the_facts_lose_it(self):
        self.assertIn("priceHistory", wix_service._FACT_OWNED_CLEARABLE)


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
        # Absent from the facts means cleared on the live item, not kept.
        self.assertIn("notice", wix_service._FACT_OWNED_CLEARABLE)
        self.assertIn("priceFrom", wix_service._FACT_OWNED_CLEARABLE)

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

    def test_the_shape_is_cleared_when_the_facts_lose_it(self):
        # The write is a merge over the live item: a shape the facts no longer
        # carry must not survive on the page as a qualifier for no amount.
        self.assertIn("priceShape", wix_service._FACT_OWNED_CLEARABLE)

    def test_a_unit_keeps_the_currency_its_price_states(self):
        fields = self.build(
            {"slug": "aak-g01", "name": "AAK G01", "location": "Tulum",
             "subject_kind": "unit", "parent_slug": "aak", "unit_code": "G01"},
            _typed_payload(_price("exact", 2_600_000, raw="MXN 2,600,000"),
                           subject_kind="unit"),
        )
        # A unit's asking price is the contract: not converted, not guessed.
        self.assertEqual(fields["currency"], "MXN")
        self.assertEqual(fields["priceFrom"], 2_600_000.0)
        self.assertIn("MXN", fields["priceNote"])
        self.assertIn("2,600,000", fields["priceNote"])
        self.assertNotIn("USD", fields["priceNote"])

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


class FrozenCopyOwnershipTest(unittest.TestCase):
    """Approved copy is written; a facts refresh may not replace it.

    `_pinned_copy` protects live prose from being replaced by a catalog fallback.
    It must not protect it from the bundle the copy gate approved for this
    revision — that was the whole point of freezing it.
    """

    PIN = {"summary": "live intro", "description": "live body",
           "metaDescription": "live meta"}

    def test_a_bundle_supplying_a_field_owns_it(self):
        # The summary is derived from intro_html or description_html, so a body
        # owns both; only the SEO string is left to the bundle as well.
        bundle = {"description_html": "<p>approved body</p>",
                  "meta_description": "approved meta"}
        self.assertEqual(wix_service._content_owned(dict(self.PIN), bundle), {})

    def test_a_bundle_with_only_the_seo_string_leaves_the_prose_pinned(self):
        bundle = {"meta_description": "approved meta"}
        owned = wix_service._content_owned(dict(self.PIN), bundle)
        self.assertEqual(sorted(owned), ["description", "summary"])

    def test_a_bundle_supplying_every_copy_field_owns_all_of_them(self):
        bundle = {"intro_html": "<p>intro</p>", "description_html": "<p>body</p>",
                  "meta_description": "meta"}
        self.assertEqual(wix_service._content_owned(dict(self.PIN), bundle), {})

    def test_no_bundle_keeps_every_pinned_field(self):
        self.assertEqual(wix_service._content_owned(dict(self.PIN), None), self.PIN)
        self.assertEqual(wix_service._content_owned(dict(self.PIN), {}), self.PIN)

    def test_an_empty_block_does_not_claim_the_field(self):
        bundle = {"description_html": "   ", "meta_description": ""}
        self.assertEqual(wix_service._content_owned(dict(self.PIN), bundle), self.PIN)
