# -*- coding: utf-8 -*-
"""Typed facts: a price has a basis, an area has a scope, 68 equals 68.0."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from mcp_server import facts


class PriceFactTest(unittest.TestCase):
    def test_sale_range_is_a_total_in_its_stated_currency(self):
        fact = facts.build_price_fact(
            "3,150,000 - 4,300,000 MXN", listing_type="Presale",
        )
        self.assertEqual(fact.status, "stated")
        self.assertEqual(fact.basis, "total")
        self.assertEqual(fact.currency, "MXN")
        self.assertTrue(fact.currency_explicit)
        self.assertEqual((fact.minimum, fact.maximum), (3_150_000, 4_300_000))

    def test_per_square_metre_is_not_an_asking_price(self):
        fact = facts.build_price_fact("from 25,900 MXN/m²", listing_type="Presale")
        self.assertEqual(fact.basis, "per_m2")

    def test_deposit_is_not_an_asking_price(self):
        fact = facts.build_price_fact("Deposit 50,000 MXN", listing_type="Presale")
        self.assertEqual(fact.basis, "deposit")

    def test_rental_amount_is_monthly(self):
        fact = facts.build_price_fact("25,000 MXN", listing_type="rental")
        self.assertEqual(fact.basis, "monthly")

    def test_missing_currency_is_unknown_not_mxn(self):
        fact = facts.build_price_fact("450,000 - 1,200,000", listing_type="Presale")
        self.assertEqual(fact.status, "currency_unknown")
        self.assertIsNone(fact.currency)
        self.assertFalse(fact.currency_explicit)

    def test_explicit_text_currency_overrides_none_evidence(self):
        fact = facts.build_price_fact(
            "MXN 2,600,000", currency_evidence="none",
        )
        self.assertEqual((fact.status, fact.currency, fact.minimum),
                         ("stated", "MXN", 2_600_000))

    def test_number_without_currency_and_evidence_stays_unknown(self):
        fact = facts.build_price_fact(
            "2,600,000", currency_evidence="none",
        )
        self.assertEqual(fact.status, "currency_unknown")

    def test_structured_currency_is_used_when_the_string_omits_it(self):
        fact = facts.build_price_fact(
            "450,000 - 1,200,000", currency="USD", listing_type="Presale",
        )
        self.assertEqual(fact.status, "stated")
        self.assertEqual(fact.currency, "USD")

    def test_no_price_is_on_request_not_a_guess(self):
        fact = facts.build_price_fact(None, listing_type="Presale")
        self.assertEqual(fact.status, "on_request")
        self.assertIsNone(fact.currency)
        self.assertIsNone(fact.minimum)

    def test_text_without_a_number_is_unparsed(self):
        fact = facts.build_price_fact("Contact for price", listing_type="Presale")
        self.assertEqual(fact.status, "unparsed")

    def test_scope_and_subject_survive(self):
        fact = facts.build_price_fact(
            "2,000,000 MXN", listing_type="Presale",
            subject="2-bed", scope="typology", source="price-list.pdf",
        )
        self.assertEqual(fact.scope, "typology")
        self.assertEqual(fact.subject, "2-bed")
        self.assertEqual(fact.source, "price-list.pdf")


class PriceShapeTest(unittest.TestCase):
    """S11: `shape` is derived once, from the amount text and its count.

    The live audit found 24 `from` prices and 71 ranges published with **no**
    notion of shape, so every consumer re-inferred it and the Wix field map
    presented a starting price as an exact asking price (`acacia`).
    """

    def test_a_single_amount_is_exact(self):
        self.assertEqual(facts.build_price_fact("MXN 2,600,000").shape, "exact")

    def test_a_from_qualifier_is_not_an_exact_amount(self):
        fact = facts.build_price_fact("from 3,626,405 MXN")
        self.assertEqual(fact.shape, "from")
        self.assertEqual(fact.minimum, 3_626_405)
        self.assertEqual(fact.maximum, 3_626_405)

    def test_from_to_is_a_range_not_a_from(self):
        self.assertEqual(
            facts.build_price_fact("from 2,000,000 to 3,000,000 MXN").shape,
            "range",
        )

    def test_two_distinct_amounts_are_a_range(self):
        self.assertEqual(
            facts.build_price_fact("2,460,092 - 10,436,205 MXN").shape, "range",
        )

    def test_spanish_from_qualifier_is_recognised(self):
        self.assertEqual(facts.build_price_fact("desde 3,626,405 MXN").shape, "from")
        self.assertEqual(
            facts.build_price_fact("a partir de $2,500,000 USD").shape, "from",
        )

    def test_explicit_price_on_request_is_on_request(self):
        self.assertEqual(
            facts.build_price_fact("Price on request").shape, "on_request",
        )
        self.assertEqual(
            facts.build_price_fact("Precio a consultar").shape, "on_request",
        )

    def test_nothing_at_all_is_unknown(self):
        self.assertEqual(facts.build_price_fact(None).shape, "unknown")

    def test_an_unreadable_text_is_unknown_and_stays_unparsed(self):
        fact = facts.build_price_fact("Contact for price")
        self.assertEqual(fact.shape, "unknown")
        # The gate still treats an unparsed amount as a blocker; shape is typing.
        self.assertEqual(fact.status, "unparsed")

    def test_shape_survives_the_dict(self):
        self.assertEqual(
            facts.build_price_fact("from 1,000,000 USD").as_dict()["shape"], "from",
        )


class PriceSubjectScopeTest(unittest.TestCase):
    """S11: a price observation whose scope cannot describe the subject is
    rejected by name, never silently preferred."""

    def _observations(self):
        project = facts.build_price_fact(
            "from 3,400,000 MXN", scope="development", source_kind="technical_specs",
            observed_at="2026-04-14",
        ).as_dict()
        project["source_kind"] = "technical_specs"
        unit = facts.build_price_fact(
            "MXN 2,600,000", scope="unit", source_kind="operator",
            currency_evidence="operator", observed_at="2026-10-19",
        ).as_dict()
        unit["source_kind"] = "operator"
        return project, unit

    def test_a_unit_never_resolves_a_project_price(self):
        project, _ = self._observations()
        resolved = facts.resolve_price([project], subject_kind="unit")
        self.assertIsNone(resolved["price"]["amount_min"])
        self.assertEqual(resolved["price"]["shape"], "on_request")
        self.assertEqual(resolved["price"]["subject_kind"], "unit")
        self.assertEqual(resolved["rejected"][0]["reason"], "subject_scope_mismatch")
        self.assertIn("project price", resolved["reason"])
        self.assertIn("no price for this unit", resolved["reason"])

    def test_a_development_never_resolves_a_unit_price(self):
        _, unit = self._observations()
        resolved = facts.resolve_price([unit], subject_kind="development")
        self.assertIsNone(resolved["price"]["amount_min"])
        self.assertEqual(resolved["price"]["shape"], "on_request")
        self.assertEqual(resolved["rejected"][0]["reason"], "subject_scope_mismatch")

    def test_the_operator_unit_price_beats_a_project_figure(self):
        project, unit = self._observations()
        resolved = facts.resolve_price([project, unit], subject_kind="unit")
        self.assertEqual(resolved["price"]["amount_min"], 2_600_000)
        self.assertEqual(resolved["price"]["amount_max"], 2_600_000)
        self.assertEqual(resolved["price"]["currency"], "MXN")
        self.assertEqual(resolved["price"]["shape"], "exact")
        self.assertEqual(resolved["price"]["subject_kind"], "unit")
        self.assertEqual(resolved["price"]["observed_at"], "2026-10-19")
        self.assertEqual([item["reason"] for item in resolved["rejected"]],
                         ["subject_scope_mismatch"])

    def test_a_development_keeps_its_project_price(self):
        project, _ = self._observations()
        resolved = facts.resolve_price([project], subject_kind="development")
        self.assertEqual(resolved["price"]["shape"], "from")
        self.assertEqual(resolved["price"]["amount_min"], 3_400_000)
        self.assertEqual(resolved["rejected"], [])

    def test_no_observation_is_on_request_with_no_amount(self):
        resolved = facts.resolve_price([], subject_kind="development")
        self.assertIsNone(resolved["price"]["amount_min"])
        self.assertEqual(resolved["price"]["shape"], "unknown")

    def test_resolve_facts_carries_the_typed_price(self):
        project, unit = self._observations()
        resolved = facts.resolve_facts(
            {"price_observations": [project, unit]}, subject_kind="unit",
        )
        self.assertEqual(resolved["price"]["amount_min"], 2_600_000)
        self.assertEqual(resolved["price"]["shape"], "exact")
        self.assertEqual(resolved["price_rejected"][0]["reason"],
                         "subject_scope_mismatch")


class AreaFactTest(unittest.TestCase):
    def test_normal_range_has_no_issue(self):
        area = facts.build_area_fact("built", 80, 120)
        self.assertEqual(facts.area_issues([area]), [])

    def test_conflated_range_is_an_outlier(self):
        area = facts.build_area_fact("unspecified", 2.44, 188.35)
        codes = {issue["code"] for issue in facts.area_issues([area])}
        self.assertIn("area_spread_outlier", codes)
        self.assertIn("implausible_small_area", codes)

    def test_lot_smaller_than_the_built_area(self):
        built = facts.build_area_fact("built", 120, 180)
        lot = facts.build_area_fact("lot", 60, 90)
        codes = {issue["code"] for issue in facts.area_issues([built, lot])}
        self.assertIn("lot_smaller_than_built", codes)

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(ValueError):
            facts.build_area_fact("garden", 10, 20)

    def test_empty_measurement_is_none(self):
        self.assertIsNone(facts.build_area_fact("built", None, None))


class ComparisonTest(unittest.TestCase):
    def test_float_representation_is_not_a_conflict(self):
        self.assertTrue(facts.values_equal(68, 68.0))
        self.assertFalse(facts.values_equal(68, 68.5))

    def test_booleans_and_non_finite_numbers_are_not_numbers(self):
        self.assertFalse(facts.values_equal(True, 1))
        self.assertFalse(facts.values_equal(float("nan"), float("nan")))
        self.assertFalse(facts.values_equal(float("inf"), 1e308))
        self.assertIsNone(facts.numeric_bounds(float("nan")))
        self.assertIsNone(facts.numeric_bounds(True))
        self.assertIsNone(facts.numeric_bounds("not-a-range"))

    def test_conflicts_are_classified_by_value(self):
        conflicts = [
            {"field": "size_m2_min", "observations": [
                {"value": 68}, {"value": 68.0}]},
            {"field": "currency", "observations": [
                {"value": "MXN"}, {"value": "USD"}]},
        ]
        result = facts.normalize_conflicts(conflicts)
        self.assertEqual(result[0]["status"], "equivalent")
        self.assertEqual(result[0]["values"], [68])
        self.assertEqual(result[1]["status"], "conflict")
        self.assertEqual(result[1]["values"], ["MXN", "USD"])

    def test_size_observations_are_a_range_not_a_conflict(self):
        conflicts = [{
            "field": "size_m2_min",
            "observations": [
                {"value": 20, "source_document": "MAIA ESP.pdf",
                 "unit_types": "Suites, Studios, 1 & 2 Bedrooms, Penthouses"},
                {"value": 20, "source_document": "Suite-Hotelera.png",
                 "unit_types": "Suite Hotelera"},
                {"value": 36, "source_document": "1-Bedroom-D.png",
                 "unit_types": "1 Bedroom", "subject": "1-Bedroom-D"},
                {"value": 38, "source_document": "1-Bedroom-B.png",
                 "unit_types": "1 Bedroom", "subject": "1-Bedroom-B"},
            ],
        }]
        result = facts.normalize_conflicts(conflicts)[0]
        self.assertEqual(result["status"], "range")
        self.assertEqual((result["min"], result["max"]), (20, 38))
        self.assertEqual(result["scopes"]["development"], [20])
        self.assertEqual(result["scopes"]["studio"], [20])
        self.assertEqual(sorted(result["scopes"]["1_bed"]), [36, 38])

    def test_maia_studio_and_one_bedroom_are_a_compatible_range(self):
        """A studio's 20 m² and a one-bedroom's 36–38 m² are both true."""
        observations = [
            {"value": 20, "unit_types": "Suite Hotelera"},
            {"value": 36, "unit_types": "1 Bedroom", "subject": "1-Bedroom-D"},
            {"value": 38, "unit_types": "1 Bedroom", "subject": "1-Bedroom-B"},
        ]
        result = facts.normalize_conflicts(
            [{"field": "size_m2_min", "observations": observations}]
        )[0]
        self.assertEqual(result["status"], "range")
        self.assertEqual((result["min"], result["max"]), (20, 38))

    def test_the_same_one_bedroom_plan_with_contradictory_areas_is_a_conflict(self):
        observations = [
            {"value": 36, "unit_types": "1 Bedroom", "subject": "1-Bedroom-D"},
            {"value": 45, "unit_types": "1 Bedroom", "subject": "1-Bedroom-D"},
        ]
        result = facts.normalize_conflicts(
            [{"field": "size_m2_min", "observations": observations}]
        )[0]
        self.assertEqual(result["status"], "conflict")

    def test_parking_and_interior_are_not_one_area_range(self):
        observations = [
            {"value": 30, "kind": "parking", "source_document": "parking.png"},
            {"value": 80, "kind": "interior", "source_document": "unit.png"},
        ]
        result = facts.normalize_conflicts(
            [{"field": "size_m2_min", "observations": observations}]
        )[0]
        self.assertEqual(result["status"], "conflict")
        self.assertNotEqual(result["status"], "range")

    def test_an_unprovable_scope_is_unresolved_not_a_range(self):
        observations = [
            {"value": 68, "source_document": "brochure.pdf"},
            {"value": 80, "source_document": "price-list.pdf"},
        ]
        result = facts.normalize_conflicts(
            [{"field": "size_m2_min", "observations": observations}]
        )[0]
        self.assertEqual(result["status"], "scope_unknown")

    def test_translated_revisions_of_one_document_are_not_independent(self):
        observations = [
            {"value": 36, "source_document": "1-Bedroom-D EN.pdf",
             "unit_types": "1 Bedroom", "subject": "1-Bedroom-D"},
            {"value": 36, "source_document": "1-Bedroom-D ES.pdf",
             "unit_types": "1 Bedroom", "subject": "1-Bedroom-D"},
            {"value": 38, "source_document": "1-Bedroom-B.png",
             "unit_types": "1 Bedroom", "subject": "1-Bedroom-B"},
        ]
        result = facts.normalize_conflicts(
            [{"field": "size_m2_min", "observations": observations}]
        )[0]
        # The EN/ES pair is one witness, not two corroborating values.
        self.assertEqual(len(result["observations"]), 2)
        self.assertEqual(result["status"], "range")

    def test_conflicting_explicit_currencies_are_a_conflict(self):
        observations = [
            {"value": "MXN", "currency_explicit": True},
            {"value": "USD", "currency_explicit": True},
        ]
        result = facts.normalize_conflicts(
            [{"field": "currency", "observations": observations}]
        )[0]
        self.assertEqual(result["status"], "conflict")
        self.assertCountEqual(result["values"], ["MXN", "USD"])

    def test_two_development_written_ranges_that_disagree_are_a_conflict(self):
        """INV-2: development-scope measurements that differ are a conflict."""
        conflicts = [{
            "field": "bedrooms_range",
            "observations": [
                {"value": "0-4", "scope": "development", "source_document": "A.pdf"},
                {"value": "1-4", "scope": "development", "source_document": "B.pdf"},
            ],
        }]
        result = facts.normalize_conflicts(conflicts)[0]
        self.assertEqual(result["status"], "conflict")

    def test_written_ranges_across_typologies_are_a_range(self):
        conflicts = [{
            "field": "bedrooms_range",
            "observations": [
                {"value": "0-1", "scope": "studio", "source_document": "A.pdf"},
                {"value": "2-3", "scope": "2_bed", "source_document": "B.pdf"},
            ],
        }]
        result = facts.normalize_conflicts(conflicts)[0]
        self.assertEqual(result["status"], "range")
        self.assertEqual((result["min"], result["max"]), (0, 3))

    def test_a_reading_that_shrinks_a_development_range_is_flagged(self):
        self.assertTrue(facts.narrows_range("size_m2_max", 455.24, 118.0))
        self.assertTrue(facts.narrows_range("size_m2_min", 4.0, 58.0))
        self.assertFalse(facts.narrows_range("size_m2_min", 20, 20))
        self.assertFalse(facts.narrows_range("price_range", 100, 90))

    def test_a_brochure_listing_several_types_is_development_scope(self):
        self.assertEqual(
            facts.observation_scope({
                "unit_types": "Suites, Studios, 1 & 2 Bedrooms, Penthouses",
            }),
            "development",
        )
        self.assertEqual(
            facts.observation_scope({"unit_types": "Suite Hotelera"}),
            "studio",
        )
        self.assertEqual(
            facts.observation_scope({"unit_types": "1 Bedroom"}),
            "1_bed",
        )
        # An inventory scope must be stated; a filename is never identity.
        self.assertEqual(
            facts.observation_scope({"scope": "inventory"}),
            "inventory",
        )
        # A source that names no unit type is unknown, never "development".
        self.assertEqual(
            facts.observation_scope({"source_document": "MAIA ESP.pdf"}),
            "unknown",
        )
        self.assertEqual(
            facts.observation_scope({"source_document": "1-Bedroom-D.png"}),
            "unknown",
        )


class ResolverTest(unittest.TestCase):
    """One resolver: the S1 negative cases (INV-1..INV-4)."""

    def _unresolved(self, resolved):
        return {item["field"]: item for item in resolved["unresolved"]}

    def test_two_development_measurements_that_disagree_are_unresolved(self):
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 70, "scope": "development"},
            {"field": "size_m2_min", "value": 31, "scope": "development"},
        ]}
        resolved = facts.resolve_facts(structured)
        self.assertIsNone(resolved["values"]["size_m2_min"])
        self.assertEqual(self._unresolved(resolved)["size_m2_min"]["status"],
                         "conflict")

    def test_explicit_subjects_with_different_areas_are_a_range(self):
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 70, "scope": "unit", "subject": "A101"},
            {"field": "size_m2_max", "value": 100, "scope": "unit", "subject": "A101"},
            {"field": "size_m2_min", "value": 100, "scope": "unit", "subject": "B202"},
            {"field": "size_m2_max", "value": 130, "scope": "unit", "subject": "B202"},
        ]}
        resolved = facts.resolve_facts(structured)
        self.assertEqual(resolved["values"]["size_m2_min"], 70)
        self.assertEqual(resolved["values"]["size_m2_max"], 130)
        self.assertEqual(resolved["provenance"]["size_m2_min"]["kind"], "range")

    def test_same_one_bedroom_documents_that_disagree_are_unresolved(self):
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 36, "unit_types": "1 Bedroom",
             "source_document": "a.pdf"},
            {"field": "size_m2_min", "value": 45, "unit_types": "1 Bedroom",
             "source_document": "b.pdf"},
        ]}
        resolved = facts.resolve_facts(structured)
        self.assertIsNone(resolved["values"]["size_m2_min"])
        self.assertEqual(self._unresolved(resolved)["size_m2_min"]["status"],
                         "conflict")

    def test_parking_and_interior_are_unresolved(self):
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 30, "kind": "parking",
             "scope": "development"},
            {"field": "size_m2_min", "value": 80, "kind": "interior",
             "scope": "development"},
        ]}
        resolved = facts.resolve_facts(structured)
        self.assertIsNone(resolved["values"]["size_m2_min"])
        self.assertEqual(self._unresolved(resolved)["size_m2_min"]["status"],
                         "conflict")

    def test_unknown_scope_is_unresolved(self):
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 68},
            {"field": "size_m2_min", "value": 80},
        ]}
        resolved = facts.resolve_facts(structured)
        self.assertIsNone(resolved["values"]["size_m2_min"])
        self.assertEqual(self._unresolved(resolved)["size_m2_min"]["status"],
                         "scope_unknown")

    def test_a_single_unknown_scope_observation_is_withheld(self):
        resolved = facts.resolve_facts({"fact_evidence": [
            {"field": "size_m2_min", "value": 68},
        ]})
        self.assertIsNone(resolved["values"]["size_m2_min"])
        self.assertEqual(self._unresolved(resolved)["size_m2_min"]["status"],
                         "scope_unknown")

    def test_a_single_development_scope_measurement_resolves(self):
        resolved = facts.resolve_facts({"fact_evidence": [
            {"field": "size_m2_min", "value": 68, "scope": "development"},
            {"field": "size_m2_max", "value": 80, "scope": "development"},
        ]})
        self.assertEqual(resolved["values"]["size_m2_min"], 68)
        self.assertEqual(resolved["values"]["size_m2_max"], 80)

    def test_two_proven_typologies_are_a_range(self):
        resolved = facts.resolve_facts({"fact_evidence": [
            {"field": "bathrooms", "value": 1, "scope": "studio"},
            {"field": "bathrooms", "value": 2, "scope": "1_bed"},
        ]})
        self.assertEqual(resolved["values"]["bathrooms"], 1)
        self.assertEqual(resolved["provenance"]["bathrooms"]["kind"], "range")

    def test_an_inverted_range_withholds_both_bounds(self):
        structured = {
            "fact_evidence": [
                {"field": "size_m2_min", "value": 150, "scope": "development"},
                {"field": "size_m2_max", "value": 130, "scope": "development"},
            ],
            "size_m2_min": 150,
            "size_m2_max": 130,
        }
        resolved = facts.resolve_facts(structured)
        self.assertIsNone(resolved["values"]["size_m2_min"])
        self.assertIsNone(resolved["values"]["size_m2_max"])
        reasons = {item["reason"] for item in resolved["unresolved"]}
        self.assertIn("inverted_range", reasons)

    def test_operator_beats_reading_beats_extraction(self):
        structured = {
            "fact_evidence": [
                {"field": "size_m2_min", "value": 100, "scope": "development"},
                {"field": "size_m2_max", "value": 120, "scope": "development"},
            ],
        }
        readings = {
            "size_m2_min:development": {
                "field_name": "size_m2_min", "scope": "development", "value": 80,
                "source_label": "review.pdf", "input_hash": "h",
            },
            "size_m2_max:development": {
                "field_name": "size_m2_max", "scope": "development", "value": 100,
                "source_label": "review.pdf", "input_hash": "h",
            },
        }
        reading_view = facts.resolve_facts(structured, current_readings=readings)
        self.assertEqual(reading_view["values"]["size_m2_min"], 80)
        self.assertEqual(reading_view["values"]["size_m2_max"], 100)
        self.assertEqual(reading_view["provenance"]["size_m2_min"]["kind"], "reading")

        overrides = {
            "size_m2_min": {"value": 50, "source_label": "Owner"},
            "size_m2_max": {"value": 60, "source_label": "Owner"},
        }
        operator_view = facts.resolve_facts(
            structured, current_readings=readings, overrides=overrides,
        )
        self.assertEqual(operator_view["values"]["size_m2_min"], 50)
        self.assertEqual(operator_view["values"]["size_m2_max"], 60)
        self.assertEqual(operator_view["provenance"]["size_m2_min"]["kind"],
                         "operator")
        self.assertIn(
            {"field": "size_m2_min", "reason": "operator_override"},
            operator_view["suppressed"],
        )

    def test_validate_resolved_set_enforces_pairs_and_bounds(self):
        self.assertEqual(
            facts.validate_resolved_set({"size_m2_min": 70, "size_m2_max": 130}), [],
        )
        self.assertTrue(any("inverted" in error for error in facts.validate_resolved_set(
            {"size_m2_min": 150, "size_m2_max": 130},
        )))
        self.assertTrue(any("together" in error for error in facts.validate_resolved_set(
            {"size_m2_min": 70},
        )))
        self.assertNotEqual(facts.validate_resolved_set({"size_m2_min": -1}), [])


class CurrencyProvenanceTest(unittest.TestCase):
    def test_a_parser_default_currency_is_not_stated(self):
        fact = facts.build_price_fact(
            "$ 2,600,000", currency="MXN", currency_evidence="default",
        )
        self.assertEqual(fact.status, "currency_unknown")
        self.assertEqual(fact.as_dict()["currency_source"], "default")

    def test_a_text_stated_currency_is_provenance_from_the_text(self):
        fact = facts.build_price_fact("2,000,000 MXN")
        self.assertEqual(fact.status, "stated")
        self.assertEqual(fact.as_dict()["currency_source"], "stated_in_text")

    def test_an_extraction_currency_is_model_provenance(self):
        fact = facts.build_price_fact("450,000 - 1,200,000", currency="USD")
        self.assertEqual(fact.status, "stated")
        self.assertEqual(fact.as_dict()["currency_source"], "model")


class DeliveryFactTest(unittest.TestCase):
    def test_past_plan_is_not_completion_evidence(self):
        delivery = facts.delivery_fact(
            {"delivery": "dic-2025"}, as_of="2026-12-08",
        )
        self.assertTrue(delivery["planned_in_past"])
        self.assertFalse(delivery["completion_evidence"])
        self.assertEqual(
            {issue["code"] for issue in delivery["issues"]},
            {"planned_delivery_in_past_unconfirmed"},
        )

    def test_future_plan_is_not_an_issue(self):
        delivery = facts.delivery_fact(
            {"delivery": "dic-2027"}, as_of="2026-12-08",
        )
        self.assertFalse(delivery["planned_in_past"])
        self.assertEqual(delivery["issues"], [])

    def test_immediate_delivery_has_no_plan(self):
        delivery = facts.delivery_fact(
            {"delivery": "Inmediata"}, as_of="2026-12-08",
        )
        self.assertEqual(delivery["state"], "ready")
        self.assertIsNone(delivery["planned"])
        self.assertEqual(delivery["issues"], [])


class FactDateTest(unittest.TestCase):
    """A fact's date is evidence; the build clock never stamps a fact."""

    def test_a_price_without_an_evidence_date_carries_no_date(self):
        fact = facts.build_price_fact("3,150,000 MXN", listing_type="Presale")
        self.assertIsNone(fact.observed_at)
        self.assertIsNone(fact.as_dict()["observed_at"])

    def test_an_area_without_an_evidence_date_carries_no_date(self):
        area = facts.build_area_fact("built", 80, 120)
        self.assertIsNone(area.observed_at)
        self.assertIsNone(area.as_dict()["observed_at"])

    def test_an_evidence_date_is_kept_verbatim(self):
        fact = facts.build_price_fact("3,150,000 MXN", observed_at="2026-10-19")
        self.assertEqual(fact.as_dict()["observed_at"], "2026-10-19")

    def test_typed_facts_without_a_date_carry_none(self):
        typed = facts.typed_facts(
            {"price_range": "3,150,000 MXN", "size_m2_min": 70, "size_m2_max": 90},
            {"delivery": "dic-2025"},
        )
        self.assertIsNone(typed["as_of"])
        self.assertIsNone(typed["price"]["observed_at"])
        self.assertTrue(typed["areas"])
        self.assertEqual({area["observed_at"] for area in typed["areas"]}, {None})
        self.assertIsNone(typed["delivery"]["as_of"])
        # With no evidence date it cannot claim the plan is late either.
        self.assertFalse(typed["delivery"]["planned_in_past"])

    def test_typed_facts_use_the_payload_evidence_date_when_one_exists(self):
        typed = facts.typed_facts(
            {"as_of": "2026-11-19", "price_range": "3,150,000 MXN"},
            {"delivery": "dic-2025"},
        )
        self.assertEqual(typed["as_of"], "2026-11-19")
        self.assertEqual(typed["price"]["observed_at"], "2026-11-19")
        self.assertTrue(typed["delivery"]["planned_in_past"])


class ResolutionOrderTest(unittest.TestCase):
    """The resolver's lists are review identity: one order in every process."""

    def test_the_resolved_field_order_is_canonical_not_hash_seeded(self):
        self.assertIsInstance(facts.RESOLVED_FIELDS, tuple)
        # Fixed on purpose: any other order re-keys every stored review decision
        # (see the comment in mcp_server/facts.py). Appending is safe; reordering
        # is not.
        self.assertEqual(
            facts.RESOLVED_FIELDS,
            ("bedrooms_max", "size_m2_min", "lot_area_m2_min", "garage_spaces",
             "size_m2_max", "lot_area_m2_max", "bedrooms_min", "bathrooms"),
        )
        self.assertEqual(set(facts.READABLE_FIELDS), set(facts.RESOLVED_FIELDS))

    def test_two_hash_seeds_produce_the_same_lists(self):
        observations = [
            {"field": "bathrooms", "value": 2},
            {"field": "bathrooms", "value": 3},
            {"field": "garage_spaces", "value": 1},
            {"field": "garage_spaces", "value": 2},
        ]
        script = (
            "import json, sys; sys.path.insert(0, {root!r});"
            "from mcp_server import facts;"
            "r = facts.resolve_facts({{'fact_observations': {observations!r}}});"
            "print(json.dumps([u['field'] for u in r['unresolved']]))"
        ).format(root=str(Path(__file__).resolve().parent.parent),
                 observations=observations)
        orders = []
        for seed in ("1", "2"):
            env = {**os.environ, "PYTHONHASHSEED": seed}
            result = subprocess.run(
                [sys.executable, "-c", script], capture_output=True, text=True,
                env=env, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            orders.append(json.loads(result.stdout))
        self.assertEqual(orders[0], orders[1])
        # Every unsettled field is listed, in the canonical order.
        self.assertEqual(orders[0], list(facts.RESOLVED_FIELDS))


class FactsAsOfTest(unittest.TestCase):
    def test_the_newest_source_date_anchors_the_facts(self):
        from mcp_server import catalog
        dev = {"created_at": "2026-01-01T00:00:00+00:00"}
        docs = [{"modified_time": "2026-03-02T10:00:00Z"},
                {"modified_time": "2026-02-01T00:00:00Z"}]
        self.assertEqual(catalog._facts_as_of(dev, docs), "2026-03-02")

    def test_without_sources_the_creation_date_is_used(self):
        from mcp_server import catalog
        dev = {"created_at": "2026-01-01T00:00:00+00:00"}
        self.assertEqual(catalog._facts_as_of(dev, []), "2026-01-01")


class TypedFactsTest(unittest.TestCase):
    def test_assembly_keeps_price_area_and_delivery_separate(self):
        structured = {
            "price_range": "3,000,000 - 4,000,000 MXN",
            "currency": "MXN",
            "listing_type": "Presale",
            "size_m2_min": 2.44,
            "size_m2_max": 188.35,
            "fact_conflicts": [
                {"field": "size_m2_min", "observations": [{"value": 68}, {"value": 68.0}]},
            ],
        }
        dev = {"delivery": "dic-2025", "property_type": "Condo"}
        typed = facts.typed_facts(structured, dev, as_of="2026-12-08")
        self.assertEqual(typed["version"], facts.FACTS_VERSION)
        self.assertEqual(typed["price_status"], "stated")
        self.assertEqual(typed["price"]["basis"], "total")
        self.assertEqual(typed["property_type"], {"raw": "Condo", "canonical": "condo"})
        self.assertEqual(typed["conflicts"][0]["status"], "equivalent")
        self.assertEqual(
            {issue["code"] for issue in typed["area_issues"]},
            {"area_spread_outlier", "implausible_small_area"},
        )
        self.assertTrue(typed["delivery"]["planned_in_past"])

    def test_missing_price_is_on_request(self):
        typed = facts.typed_facts({"listing_type": "Presale"}, {})
        self.assertEqual(typed["price_status"], "on_request")


if __name__ == "__main__":
    unittest.main()
