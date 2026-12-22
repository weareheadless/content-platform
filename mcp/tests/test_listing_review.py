# -*- coding: utf-8 -*-
"""The listing reviewer: evidence required, identity protected, refusals allowed."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (catalog, config, db, extract_info, facts, listing_review,
                        operations_service, price_sqm, source_context)

SOURCES = [{
    "document_id": "d1",
    "name": "price-list.pdf",
    "type": "price_list",
    "text": "Two bedroom residences from 3,150,000 MXN. 2 bedroom residences "
            "from 3,150,000 MXN. Delivery December 2027. "
            "Rooftop with pool and gym.",
}]
TEXTS = {"d1": SOURCES[0]["text"]}

AREAS_SOURCES = [{
    "document_id": "d2",
    "name": "unit.pdf",
    "type": "technical_specs",
    "text": "The unit is 50 m2 interior. The terrace is 10 m2.",
}]
AREAS_TEXTS = {"d2": AREAS_SOURCES[0]["text"]}


def _packet(*, hard=None, fingerprint="abc"):
    return {
        "dev_slug": "d",
        "input_hash": fingerprint,
        "review_version": listing_review.REVIEW_VERSION,
        "hard_blockers": hard or [],
    }


class InputHashTest(unittest.TestCase):
    def test_calendar_does_not_change_the_fingerprint(self):
        base = {"dev_slug": "d", "typed_facts": {"price": 1}, "as_of": "2026-12-08"}
        later = {**base, "as_of": "2026-12-09"}
        self.assertEqual(listing_review.input_hash(base), listing_review.input_hash(later))

    def test_a_changed_fact_changes_the_fingerprint(self):
        base = {"dev_slug": "d", "typed_facts": {"price": 1}}
        changed = {"dev_slug": "d", "typed_facts": {"price": 2}}
        self.assertNotEqual(listing_review.input_hash(base), listing_review.input_hash(changed))

    def test_a_changed_mapping_revision_changes_the_fingerprint(self):
        base = {"dev_slug": "d", "typed_facts": {}}
        moved = {**base, "mapping_revision": 2}
        self.assertNotEqual(listing_review.input_hash(base), listing_review.input_hash(moved))


class JsonParsingTest(unittest.TestCase):
    def test_fenced_and_padded_answers_are_recovered(self):
        self.assertEqual(listing_review._parse_json('```json\n{"decision":"approve"}\n```'),
                         {"decision": "approve"})
        self.assertEqual(listing_review._parse_json('Here it is: {"decision":"refuse"} done'),
                         {"decision": "refuse"})
        self.assertIsNone(listing_review._parse_json("not json"))
        self.assertIsNone(listing_review._parse_json(""))

    def test_an_answer_in_reasoning_content_is_salvaged(self):
        text, finish = listing_review._response_text({
            "choices": [{
                "message": {"content": "", "reasoning_content": 'thinking {"a": 1} done'},
                "finish_reason": "stop",
            }],
        })
        self.assertEqual(json.loads(text), {"a": 1})
        self.assertEqual(finish, "stop")


class DocumentMatchTest(unittest.TestCase):
    def test_a_name_matches_across_accents_punctuation_and_extension(self):
        sources = [{"document_id": "d1", "name": "SIWÁ ÉLEVÉ.pdf", "text": "x"}]
        self.assertIsNotNone(listing_review._resolve_document("SIWA ELEVE", sources))
        self.assertIsNotNone(listing_review._resolve_document("siwa-eleve.pdf", sources))

    def test_two_similar_names_are_not_guessed(self):
        sources = [
            {"document_id": "d1", "name": "Brochure MAIA ES.pdf", "text": "x"},
            {"document_id": "d2", "name": "Brochure MAIA EN.pdf", "text": "y"},
        ]
        self.assertIsNone(listing_review._resolve_document("Brochure MAIA", sources))

    def test_a_section_name_is_not_a_document(self):
        sources = [{"document_id": "d1", "name": "price.pdf", "text": "x"}]
        self.assertIsNone(listing_review._resolve_document("GEOGRAPHY", sources))


class ReviewProviderTest(unittest.TestCase):
    def test_a_review_model_overrides_the_host_chain_for_one_provider(self):
        from mcp_server import llm_chain
        fake = [
            llm_chain.Provider("openrouter", "https://openrouter.ai/api/v1", "k", "host-model"),
            llm_chain.Provider("opencode", "https://opencode.ai/x", "k2", "host-model"),
        ]
        with mock.patch.object(llm_chain, "chain", return_value=fake), \
             mock.patch.dict(os.environ, {
                 "MCP_REVIEW_MODEL": "openai/gpt-4.1-mini",
                 "MCP_REVIEW_PROVIDER": "openrouter",
             }):
            providers = listing_review._review_providers()
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0].name, "openrouter")
        self.assertEqual(providers[0].model, "openai/gpt-4.1-mini")

    def test_without_a_review_model_the_host_chain_is_used(self):
        with mock.patch.dict(os.environ, {"MCP_REVIEW_MODEL": ""}):
            self.assertIsNone(listing_review._review_providers())


class DecisionTest(unittest.TestCase):
    def test_approve_with_no_blockers_is_accepted(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [
                {"name": "price_range", "action": "accept", "value": "3,150,000 MXN"},
            ]}, _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["decision"], "approve")
        self.assertEqual(result["input_hash"], "abc")
        self.assertEqual(result["review_version"], listing_review.REVIEW_VERSION)

    def test_a_one_sided_range_correction_is_returned_with_the_missing_bound(self):
        """A pair resolves together; half a correction can invert a legacy max."""
        packet = _packet()
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [
                    {"name": "bedrooms_min", "action": "correct", "value": 2,
                     "scope": "development",
                     "evidence": {"document": "d1", "quote": "2 bedroom residences"}},
                ]}, packet, TEXTS, sources=SOURCES,
            )
        message = " ".join(caught.exception.errors)
        self.assertIn("bedrooms_max", message)
        self.assertIn("both bounds", message)

    def test_both_bounds_of_a_pair_are_accepted_together(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [
                {"name": "bedrooms_min", "action": "correct", "value": 2,
                 "scope": "development",
                 "evidence": {"document": "d1", "quote": "2 bedroom residences"}},
                {"name": "bedrooms_max", "action": "correct", "value": 2,
                 "scope": "development",
                 "evidence": {"document": "d1", "quote": "2 bedroom residences"}},
            ]}, _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["decision"], "approve")

    def test_a_one_sided_correction_is_accepted_when_the_other_bound_is_settled(self):
        """A studio-to-N sheet states one number because that is what it states."""
        packet = {**_packet(), "manual_fact_overrides": {}, "unresolved": []}
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [
                {"name": "bedrooms_min", "action": "correct", "value": 2,
                 "scope": "development",
                 "evidence": {"document": "d1", "quote": "2 bedroom residences"}},
            ]}, packet, TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["decision"], "approve")

    def test_a_one_sided_correction_is_refused_when_the_pair_is_unresolved(self):
        packet = {**_packet(), "unresolved": [{"field": "bedrooms_max", "reason": "conflict"}]}
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [
                    {"name": "bedrooms_min", "action": "correct", "value": 2,
                     "scope": "development",
                     "evidence": {"document": "d1", "quote": "2 bedroom residences"}},
                ]}, packet, TEXTS, sources=SOURCES,
            )
        self.assertIn("both bounds", " ".join(caught.exception.errors))

    def test_an_omitted_typed_price_addresses_the_legacy_price_gate(self):
        packet = _packet(hard=[{"code": "price_required", "field": "structured.price_range"}])
        result = listing_review.validate_decision(
            {"decision": "approve_with_omissions", "fields": [
                {"name": "price", "action": "omit", "reason_code": "price_on_request"},
            ]}, packet, TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["decision"], "approve_with_omissions")

    def test_approve_cannot_override_a_hard_gate(self):
        packet = _packet(hard=[{"code": "mapping_required", "field": "development.drive_url"}])
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": []}, packet, TEXTS, sources=SOURCES,
            )
        self.assertIn("hard gates", " ".join(caught.exception.errors))

    def test_approve_with_omissions_must_address_the_blocked_field(self):
        packet = _packet(hard=[{"code": "price_required", "field": "structured.price_range"}])
        with self.assertRaises(listing_review.ReviewInvalid):
            listing_review.validate_decision(
                {"decision": "approve_with_omissions", "fields": [
                    {"name": "neighbourhood", "action": "omit", "reason_code": "unknown"},
                ]}, packet, TEXTS, sources=SOURCES,
            )
        result = listing_review.validate_decision(
            {"decision": "approve_with_omissions", "fields": [
                {"name": "price_range", "action": "omit", "reason_code": "price_on_request"},
            ]}, packet, TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["decision"], "approve_with_omissions")

    def test_a_correction_needs_a_quote_that_exists(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "bedrooms_min", "action": "correct", "value": 3,
                    "evidence": {"document": "price-list.pdf",
                                 "quote": "three bedroom penthouses only"},
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("does not occur", " ".join(caught.exception.errors))

    def test_an_elided_quote_is_rejected(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "bedrooms_min", "action": "correct", "value": 2,
                    "evidence": {"document": "price-list.pdf",
                                 "quote": "Two bedroom ... residences from 3,150,000"},
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("elides", " ".join(caught.exception.errors))

    def test_a_verified_correction_is_accepted(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [
                {"name": "bedrooms_min", "action": "correct", "value": 2,
                 "evidence": {"document": "price-list.pdf",
                              "quote": "2 bedroom residences from 3,150,000 MXN"}},
                {"name": "bedrooms_max", "action": "correct", "value": 2,
                 "evidence": {"document": "price-list.pdf",
                              "quote": "2 bedroom residences from 3,150,000 MXN"}},
            ]}, _packet(), TEXTS, sources=SOURCES,
        )
        evidence = result["fields"][0]["evidence"]
        self.assertEqual(evidence["document_id"], "d1")
        self.assertIn("2 bedroom", evidence["quote"])

    def test_a_numeric_correction_must_be_contained_in_its_quote(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "bedrooms_min", "action": "correct", "value": 3,
                    "evidence": {"document": "price-list.pdf",
                                 "quote": "2 bedroom residences from 3,150,000 MXN"},
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("does not contain", " ".join(caught.exception.errors))

    def test_a_dict_correction_value_is_accepted_when_every_leaf_is_supported(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [{
                "name": "price_range", "action": "correct",
                "value": {"min": 3150000},
                "evidence": {"document": "price-list.pdf",
                             "quote": "2 bedroom residences from 3,150,000 MXN"},
            }]}, _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["fields"][0]["action"], "correct")

    def test_an_omission_does_not_need_evidence(self):
        result = listing_review.validate_decision(
            {"decision": "approve_with_omissions", "fields": [{
                "name": "gallery", "action": "omit",
                "reason_code": "images_required",
                "evidence": {"document": "OPEN GATES",
                             "quote": "At least 5 usable marketing images are required"},
            }]}, _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["fields"][0]["action"], "omit")
        self.assertNotIn("evidence", result["fields"][0])

    def test_a_locator_alone_is_not_evidence(self):
        """There is no renderer, so a page/crop locator cannot be substantiated."""
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "amenities", "action": "correct", "value": ["pool", "gym"],
                    "evidence": {"document": "price-list.pdf",
                                 "locator": {"page": 99, "crop_hash": "deadbeef"}},
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("rendered artifact", " ".join(caught.exception.errors))

    def test_a_quote_with_a_locator_is_accepted_and_keeps_the_locator(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [{
                "name": "amenities", "action": "correct", "value": ["pool", "gym"],
                "evidence": {"document": "price-list.pdf",
                             "quote": "Rooftop with pool and gym.",
                             "locator": {"page": 2, "crop_hash": "abc123"}},
            }]}, _packet(), TEXTS, sources=SOURCES,
        )
        evidence = result["fields"][0]["evidence"]
        self.assertEqual(evidence["locator"]["page"], 2)
        self.assertIn("pool and gym", evidence["quote"])

    def test_every_numeric_leaf_of_an_areas_correction_must_be_in_the_quote(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "areas", "action": "correct",
                    "value": [{"kind": "interior", "min": 50, "max": 99}],
                    "evidence": {"document": "unit.pdf",
                                 "quote": "The unit is 50 m2 interior."},
                }]}, _packet(), AREAS_TEXTS, sources=AREAS_SOURCES,
            )
        self.assertIn("does not contain", " ".join(caught.exception.errors))

    def test_a_fully_supported_areas_correction_is_accepted(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [{
                "name": "areas", "action": "correct",
                "value": [{"kind": "interior", "min": 50, "max": 50}],
                "evidence": {"document": "unit.pdf",
                             "quote": "The unit is 50 m2 interior."},
            }]}, _packet(), AREAS_TEXTS, sources=AREAS_SOURCES,
        )
        self.assertEqual(result["fields"][0]["action"], "correct")

    def test_a_prefixed_identity_field_still_needs_a_proposal(self):
        for name in ("structured.currency", "structured.slug", "development.city"):
            with self.subTest(name=name):
                with self.assertRaises(listing_review.ReviewInvalid) as caught:
                    listing_review.validate_decision(
                        {"decision": "approve", "fields": [{
                            "name": name, "action": "correct", "value": "USD",
                            "evidence": {"document": "price-list.pdf",
                                         "quote": "Two bedroom residences from 3,150,000 MXN"},
                        }]}, _packet(), TEXTS, sources=SOURCES,
                    )
                self.assertIn("propose_correction", " ".join(caught.exception.errors))

    def test_a_prefixed_identity_proposal_is_still_accepted(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [{
                "name": "structured.currency", "action": "propose_correction",
                "value": "USD", "reason": "the sheet prices in dollars",
                "evidence": {"document": "price-list.pdf",
                             "quote": "Two bedroom residences from 3,150,000 MXN"},
            }]}, _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["fields"][0]["action"], "propose_correction")

    def test_a_decimal_point_is_evidence(self):
        sources = [{"document_id": "d3", "name": "unit.pdf", "type": "technical_specs",
                    "text": "The apartment is 70 5 m2 with a balcony."}]
        texts = {"d3": sources[0]["text"]}
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "size_m2_min", "action": "correct", "value": 70.5,
                    "evidence": {"document": "unit.pdf",
                                 "quote": "The apartment is 70.5 m2"},
                }]}, _packet(), texts, sources=sources,
            )
        self.assertIn("does not occur", " ".join(caught.exception.errors))

    def test_case_and_accent_differences_still_match(self):
        sources = [{"document_id": "d4", "name": "Brochure.pdf", "type": "brochure",
                    "text": "DEPÓSITO en efectivo por 50 m²."}]
        texts = {"d4": sources[0]["text"]}
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [
                {"name": "lot_area_m2_min", "action": "correct", "value": 50,
                 "evidence": {"document": "Brochure.pdf",
                              "quote": "deposito  en EFECTIVO por 50 m²."}},
                {"name": "lot_area_m2_max", "action": "correct", "value": 50,
                 "evidence": {"document": "Brochure.pdf",
                              "quote": "deposito  en EFECTIVO por 50 m²."}},
            ]}, _packet(), texts, sources=sources,
        )
        self.assertEqual(result["fields"][0]["action"], "correct")

    def test_identity_fields_need_a_proposal_not_a_rewrite(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "currency", "action": "correct", "value": "USD",
                    "evidence": {"document": "price-list.pdf",
                                 "quote": "Two bedroom residences from 3,150,000 MXN"},
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("propose_correction", " ".join(caught.exception.errors))

    def test_an_identity_proposal_is_accepted_with_evidence_and_reason(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [{
                "name": "currency", "action": "propose_correction", "value": "USD",
                "reason": "the sheet prices in dollars",
                "evidence": {"document": "price-list.pdf",
                             "quote": "Two bedroom residences from 3,150,000 MXN"},
            }]}, _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["fields"][0]["action"], "propose_correction")

    def test_omission_needs_a_reason_code(self):
        with self.assertRaises(listing_review.ReviewInvalid):
            listing_review.validate_decision(
                {"decision": "approve_with_omissions", "fields": [
                    {"name": "size_m2", "action": "omit"},
                ]}, _packet(), TEXTS, sources=SOURCES,
            )

    def test_unknown_document_is_rejected(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "bedrooms_min", "action": "correct", "value": 2,
                    "evidence": {"document": "other.pdf", "quote": "Two bedroom residences"},
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("unknown document", " ".join(caught.exception.errors))

    def test_refusal_and_evidence_requests_are_first_class(self):
        with self.assertRaises(listing_review.ReviewInvalid):
            listing_review.validate_decision(
                {"decision": "refuse"}, _packet(), TEXTS, sources=SOURCES,
            )
        with self.assertRaises(listing_review.ReviewInvalid):
            listing_review.validate_decision(
                {"decision": "needs_evidence", "reason": "no price"},
                _packet(), TEXTS, sources=SOURCES,
            )
        result = listing_review.validate_decision(
            {"decision": "needs_evidence", "reason": "no price list",
             "evidence_requests": ["a current price list"]},
            _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["evidence_requests"], ["a current price list"])

    def test_coverage_reports_what_was_read_not_what_the_model_claims(self):
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [], "coverage": {"documents_read": 99}},
            _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["coverage"]["documents_read"], 1)

    def test_an_evidence_request_string_is_one_request_not_characters(self):
        result = listing_review.validate_decision(
            {"decision": "needs_evidence", "reason": "no price list",
             "evidence_requests": "a current price list"},
            _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["evidence_requests"], ["a current price list"])

    def test_a_null_correction_is_an_omission(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            listing_review.validate_decision(
                {"decision": "approve", "fields": [{
                    "name": "price_range", "action": "correct", "value": None,
                }]}, _packet(), TEXTS, sources=SOURCES,
            )
        self.assertIn("use omit", " ".join(caught.exception.errors))

    def test_five_images_are_required_and_cannot_be_omitted(self):
        packet = _packet(hard=[{"code": "images_required", "field": "gallery"}])
        with self.assertRaises(listing_review.ReviewInvalid):
            listing_review.validate_decision(
                {"decision": "approve", "fields": []}, packet, TEXTS, sources=SOURCES,
            )
        with self.assertRaises(listing_review.ReviewInvalid):
            listing_review.validate_decision(
                {"decision": "approve_with_omissions", "fields": [
                    {"name": "gallery", "action": "omit", "reason_code": "images_required"},
                ]}, packet, TEXTS, sources=SOURCES,
            )
        result = listing_review.validate_decision(
            {"decision": "needs_evidence", "reason": "no usable images",
             "evidence_requests": ["at least 5 usable marketing images"]},
            packet, TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["decision"], "needs_evidence")

    def test_a_range_is_not_recorded_as_a_resolved_choice(self):
        packet = _packet()
        packet["typed_facts"] = {
            "conflicts": [{"field": "size_m2_min", "status": "range"}],
        }
        result = listing_review.validate_decision(
            {"decision": "approve", "fields": [], "conflicts": [
                {"field": "size_m2_min", "resolution": "resolved", "value": 20},
            ]}, packet, TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["conflicts"][0]["resolution"], "range")

    def test_media_and_conflicts_are_validated(self):
        result = listing_review.validate_decision(
            {"decision": "approve",
             "media": [{"document_id": "d1", "action": "accept"}],
             "conflicts": [{"field": "size_m2_min", "resolution": "resolved",
                            "value": 68, "reason": "the sheet says 68"}]},
            _packet(), TEXTS, sources=SOURCES,
        )
        self.assertEqual(result["media"][0]["action"], "accept")
        self.assertEqual(result["conflicts"][0]["resolution"], "resolved")

    def test_an_image_candidate_can_be_accepted_without_text_evidence(self):
        documents = SOURCES + [{
            "document_id": "img1", "name": "pool.jpg", "type": "other",
            "kind": "image", "text": None,
        }]
        result = listing_review.validate_decision(
            {"decision": "approve",
             "media": [{"document_id": "img1", "action": "accept"}]},
            _packet(), TEXTS, sources=SOURCES, documents=documents,
        )
        self.assertEqual(result["media"][0]["document_id"], "img1")


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )

    def _record(self, decision="approve", fingerprint="abc"):
        return {
            "dev_slug": "d",
            "input_hash": fingerprint,
            "review_version": listing_review.REVIEW_VERSION,
            "decision": decision,
            "payload": {"decision": decision, "reason": "ok"},
        }

    def test_a_decision_round_trips(self):
        db.save_listing_review_decision(self._record())
        stored = db.get_listing_review_decision("d", "abc", listing_review.REVIEW_VERSION)
        self.assertEqual(stored["decision"], "approve")
        self.assertEqual(stored["payload"]["reason"], "ok")
        self.assertEqual(listing_review.review_state("d")["decision"], "approve")

    def test_saving_the_same_decision_twice_is_idempotent(self):
        first = db.save_listing_review_decision(self._record())
        second = db.save_listing_review_decision(self._record())
        self.assertEqual(first["id"], second["id"])

    def test_a_conflicting_decision_for_the_same_input_is_refused(self):
        db.save_listing_review_decision(self._record("approve"))
        with self.assertRaises(ValueError):
            db.save_listing_review_decision(self._record("refuse"))

    def test_dispute_attempts_upsert_and_terminal_records_are_not_open(self):
        record = {
            "dev_slug": "d", "fingerprint": "claim-1", "field": "bathrooms",
            "claim": "two bathrooms", "status": "open",
        }
        first = db.record_listing_dispute(record)
        second = db.record_listing_dispute(record)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["attempts"], 2)
        self.assertEqual(len(db.list_listing_disputes("d")), 1)
        db.clear_listing_dispute("d", "claim-1", "confirmed",
                                 outcome="confirmed", reason="supported")
        self.assertIsNone(db.open_listing_dispute("d"))


class ReviewListingTest(unittest.TestCase):
    def setUp(self):
        self.packet = {
            "dev_slug": "d", "name": "D", "input_hash": "abc",
            "review_version": listing_review.REVIEW_VERSION,
            "hard_blockers": [], "documents": [], "gates": [],
            "identity": {}, "typed_facts": {}, "geography": {},
            "place_vocabulary": {},
        }
        # §3d S9: `review_listing` now builds the S6 candidate first. These
        # tests exercise the review loop, not the composition, so it is stubbed.
        from mcp_server import operations_service

        candidate = mock.patch.object(
            operations_service, "build_mcp_generated_payload",
            return_value={"development": {}, "structured": {}},
        )
        candidate.start()
        self.addCleanup(candidate.stop)

    def test_no_readable_source_is_a_deterministic_evidence_request(self):
        with mock.patch.object(listing_review, "build_packet", return_value=self.packet), \
             mock.patch.object(listing_review, "_read_sources", return_value=[]), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=None):
            result = listing_review.review_listing("d")
        self.assertEqual(result["decision"], "needs_evidence")
        self.assertEqual(result["payload"]["coverage"]["documents_read"], 0)

    def test_a_provider_outage_is_retryable_not_a_refusal(self):
        with mock.patch.object(listing_review, "build_packet", return_value=self.packet), \
             mock.patch.object(listing_review, "_read_sources", return_value=SOURCES), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=None), \
             mock.patch.object(listing_review, "_complete", return_value=None):
            with self.assertRaises(listing_review.ReviewUnavailable):
                listing_review.review_listing("d")

    def test_a_stored_decision_is_reused_without_a_model_call(self):
        stored = {"decision": "approve", "payload": {}, "input_hash": "abc",
                  "review_version": listing_review.REVIEW_VERSION}
        with mock.patch.object(listing_review, "build_packet", return_value=self.packet), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=stored), \
             mock.patch.object(listing_review, "_complete") as complete:
            result = listing_review.review_listing("d")
        self.assertTrue(result["reused"])
        complete.assert_not_called()

    def test_one_repair_is_allowed_after_a_rejected_answer(self):
        answers = [
            {"decision": "approve_with_omissions", "fields": []},
            {"decision": "approve", "fields": []},
        ]
        with mock.patch.object(listing_review, "build_packet", return_value=self.packet), \
             mock.patch.object(listing_review, "_read_sources", return_value=SOURCES), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=None), \
             mock.patch.object(listing_review, "_complete", side_effect=answers) as complete:
            result = listing_review.review_listing("d")
        self.assertEqual(result["decision"], "approve")
        self.assertEqual(complete.call_count, 2)

    def test_an_answer_is_validated_before_it_is_returned(self):
        answer = {"decision": "approve", "fields": []}
        with mock.patch.object(listing_review, "build_packet", return_value=self.packet), \
             mock.patch.object(listing_review, "_read_sources", return_value=SOURCES), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=None), \
             mock.patch.object(listing_review, "_complete", return_value=answer):
            result = listing_review.review_listing("d")
        self.assertEqual(result["decision"], "approve")
        self.assertEqual(result["payload"]["input_hash"], "abc")


class QueueTest(unittest.TestCase):
    def setUp(self):
        import importlib.util

        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.get_conn().execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, local_path, created_at)
               VALUES ('d','d1','brochure','', '2026-12-08T00:00:00+00:00')"""
        )
        db.get_conn().commit()
        worker_path = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
        spec = importlib.util.spec_from_file_location("run_catalog_jobs_review", worker_path)
        self.worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.worker)

    def test_review_is_queued_once_per_active_job(self):
        from mcp_server import operations_service
        first = operations_service.queue_listing_review("d")
        self.assertEqual(first["status"], "queued")
        second = operations_service.queue_listing_review("d")
        self.assertEqual(second["status"], "already_active")

    def test_a_development_without_documents_is_not_queued(self):
        from mcp_server import operations_service
        db.insert_development(
            {"slug": "empty", "name": "Empty", "location": "Tulum"},
            lifecycle_state="active", canonical_source="test",
        )
        result = operations_service.queue_listing_review("empty")
        self.assertEqual(result["status"], "blocked")

    def test_the_worker_stores_the_decision_and_reports_it(self):
        result = {"decision": "approve_with_omissions", "input_hash": "abc",
                  "review_version": listing_review.REVIEW_VERSION, "reused": False}
        with mock.patch.object(listing_review, "review_listing", return_value=result):
            progress = self.worker._run_listing_review({
                "id": 1, "job_type": "listing_review", "dev_slug": "d",
                "progress_json": "{}",
            })
        self.assertEqual(progress["stage"], "listing_review_complete")
        self.assertEqual(progress["listing_review"]["decision"], "approve_with_omissions")

    def test_the_packet_fingerprint_is_stable_across_builds(self):
        first = listing_review.build_packet("d")
        second = listing_review.build_packet("d")
        self.assertEqual(first["input_hash"], second["input_hash"])
        self.assertEqual(first["as_of"], second["as_of"])

    def test_the_packet_carries_the_current_mapping_revision(self):
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug, folder_id, folder_url, mapping_state, source, revision,
                is_current, created_at, updated_at)
               VALUES ('d', 'folder', 'url', 'verified', 'test', 3, 1, 'now', 'now')"""
        )
        conn.commit()
        packet = listing_review.build_packet("d")
        self.assertEqual(packet["mapping_revision"], 3)

    def test_apply_stores_the_decision_and_a_repeat_reuses_it(self):
        from mcp_server import operations_service

        packet = {
            "dev_slug": "d", "name": "D", "input_hash": "abc",
            "review_version": listing_review.REVIEW_VERSION,
            "hard_blockers": [], "documents": [], "gates": [],
            "identity": {}, "typed_facts": {}, "geography": {},
            "place_vocabulary": {},
        }
        answer = {"decision": "approve", "fields": []}
        with mock.patch.object(listing_review, "build_packet", return_value=packet), \
             mock.patch.object(listing_review, "_read_sources", return_value=SOURCES), \
             mock.patch.object(listing_review, "_complete", return_value=answer), \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value={"development": {}, "structured": {}}):
            result = listing_review.review_listing("d", apply=True)
        self.assertFalse(result["reused"])
        stored = db.get_listing_review_decision(
            "d", "abc", listing_review.REVIEW_VERSION,
        )
        self.assertEqual(stored["decision"], "approve")

        with mock.patch.object(listing_review, "build_packet", return_value=packet), \
             mock.patch.object(listing_review, "_complete") as complete, \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               return_value={"development": {}, "structured": {}}):
            again = listing_review.review_listing("d", apply=True)
        self.assertTrue(again["reused"])
        complete.assert_not_called()


class HeldPriceIdentityTest(unittest.TestCase):
    """A fact never carries the build clock, so the review identity is evidence.

    The live defect: six listings keep `price_range` from an approved revision
    that predates the typed price (the price is held for a currency change, or
    the fresh composition lost it). Re-typing that string at read time stamped
    it with `now()`, so two builds of the same evidence produced two review
    hashes and `db.commit_review` refused forever with `ReviewConflict`.
    """

    SLUG = "held"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": self.SLUG, "name": "Held",
             "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.get_conn().execute(
            "UPDATE developments SET created_at='2026-01-01T00:00:00+00:00' "
            "WHERE slug=?", (self.SLUG,),
        )
        db.get_conn().commit()
        db.update_development_fields(self.SLUG, {"data_state": "current"})
        self.text_path = Path(self.dir.name) / "pricelist.txt"
        self.text_path.write_text(
            "Two bedroom residences from 3,150,000 MXN.\n", encoding="utf-8")
        db.upsert_document({
            "dev_slug": self.SLUG, "drive_file_id": "d1",
            "drive_name": "pricelist.pdf", "doc_type": "price_list",
            "md5": "hash-1", "modified_time": "2026-11-19T10:00:00Z",
            "local_path": "docs/pricelist.pdf", "text_path": str(self.text_path),
            "text_chars": 46,
        })
        self._price_list()
        # A pre-S11 approved revision: the display string, no typed price.
        approved = catalog.build_payload(
            db.get_development(self.SLUG), include_published=False)
        approved["structured"].pop("price", None)
        approved.pop("typed_facts", None)
        self._approve(approved)
        # A currency move holds the price from the approved revision; the fresh
        # composition therefore carries no typed price of its own.
        self._price_list(currency="USD", low=200_000, as_of="2026-11-28")

    def _price_list(self, *, currency="MXN", low=3_150_000,
                    as_of="2026-11-19"):
        """Publish the price list the listing's price is read from (plan §3).

        The price is the newest *current* `price_sqm` row whose document still
        exists; a price that only ever existed on an extraction is not a price.
        """
        envelope = {
            "as_of": as_of, "as_of_quote": as_of,
            "scope": None, "scope_quote": None,
            "currency": currency, "currency_basis": "printed", "input": "text",
            "discounts": [],
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {"2_bed": {
                "min_price": low, "min_price_unit": "2 Bedroom",
                "min_price_size_m2": 90,
                "max_price": low, "max_price_unit": "2 Bedroom",
                "max_price_size_m2": 90,
                "size_min_m2": 90, "size_max_m2": 90, "units_priced": 1,
            }},
        }
        db.upsert_price_sqm(self.SLUG, "d1", currency, {},
                            type_ranges_json=json.dumps(envelope))

    def _extract(self, data):
        extract_info.store_extraction(
            self.SLUG, "d1", "price_list", data, "test-model")

    def _approve(self, payload):
        conn = db.get_conn()
        now = db._now()
        cur = conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, generated_payload_json, overrides_json,
                effective_payload_json, validation_json, content_hash, status,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (self.SLUG, "mcp", 1, "{}", "{}", json.dumps(payload),
             "{}", "hash-1", "published", now, now),
        )
        conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash,
                payload_json, status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (self.SLUG, "mcp", cur.lastrowid, 1, "hash-1",
             json.dumps(payload, sort_keys=True), "succeeded", now),
        )
        conn.commit()

    def _candidate(self):
        return operations_service.build_mcp_generated_payload(self.SLUG)

    def _packet(self, payload=None):
        return listing_review.build_packet(
            self.SLUG, payload=payload if payload is not None else self._candidate())

    def test_a_held_price_produces_one_hash_across_three_builds(self):
        candidate = self._candidate()
        kept = {item["field"]: item["reason"] for item in
                candidate["structured"]["candidate_basis"]["kept_pending_review"]}
        self.assertEqual(kept.get("price_range"),
                         "currency_change_pending_review")
        self.assertEqual(candidate["structured"]["price"]["source_kind"],
                         "legacy_payload")

        packets = [self._packet() for _ in range(3)]
        hashes = {packet["input_hash"] for packet in packets}
        self.assertEqual(len(hashes), 1, packets[0]["typed_facts"]["price"])

    def test_the_held_price_is_dated_by_evidence_not_by_the_build(self):
        packet = self._packet()
        price = packet["typed_facts"]["price"]
        self.assertEqual(price["observed_at"], packet["as_of"])
        # The evidence date is the source document's, and it is a date: a build
        # timestamp (which carries a time) would be the defect.
        self.assertEqual(packet["as_of"], "2026-11-19")
        self.assertEqual(len(str(price["observed_at"])), 10)

    def test_a_changed_document_moves_the_hash(self):
        before = self._packet()["input_hash"]
        db.upsert_document({
            "dev_slug": self.SLUG, "drive_file_id": "d1",
            "drive_name": "pricelist.pdf", "doc_type": "price_list",
            "md5": "hash-2", "modified_time": "2026-11-19T10:00:00Z",
            "local_path": "docs/pricelist.pdf", "text_path": str(self.text_path),
            "text_chars": 46,
        })
        self.assertNotEqual(before, self._packet()["input_hash"])

    def test_a_changed_reading_moves_the_hash(self):
        before = self._packet()["input_hash"]
        payload = self._candidate()
        payload["structured"]["applied_readings"] = [{
            "field": "bathrooms", "value": 3, "source": "brochure.pdf",
            "quote": "Unit 3 is available", "reading_version": "listing-reading-1",
        }]
        self.assertNotEqual(before, listing_review.build_packet(
            self.SLUG, payload=payload)["input_hash"])

    def test_a_changed_override_moves_the_hash(self):
        before = self._packet()["input_hash"]
        payload = self._candidate()
        payload["structured"]["manual_fact_overrides"] = {
            "bathrooms": {"value": 3, "source_label": "operator"},
        }
        self.assertNotEqual(before, listing_review.build_packet(
            self.SLUG, payload=payload)["input_hash"])

    def test_an_overrides_write_time_does_not_move_the_hash(self):
        payload = self._candidate()
        payload["structured"]["manual_fact_overrides"] = {
            "bathrooms": {"value": 3, "source_label": "operator",
                          "source_quote": "3 bathrooms",
                          "created_at": "2026-11-01T00:00:00+00:00",
                          "updated_at": "2026-11-19T00:00:00+00:00"},
        }
        first = listing_review.build_packet(self.SLUG, payload=payload)["input_hash"]
        payload["structured"]["manual_fact_overrides"]["bathrooms"]["updated_at"] = \
            "2026-12-13T00:00:00+00:00"
        self.assertEqual(first, listing_review.build_packet(
            self.SLUG, payload=payload)["input_hash"])

    def test_a_changed_prompt_version_moves_the_hash(self):
        before = self._packet()["input_hash"]
        with mock.patch.object(listing_review, "PROMPT_VERSION",
                               "listing-review-prompt-5"):
            after = self._packet()["input_hash"]
        self.assertNotEqual(before, after)


class ApplyReadingsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO documents
               (dev_slug, drive_file_id, drive_name, doc_type, md5, local_path, created_at)
               VALUES ('d', 'doc-1', 'brochure.pdf', 'brochure', 'h1',
                       'docs/doc-1.pdf', '2026-12-08T00:00:00+00:00')"""
        )
        conn.commit()

    def _record(self, *, payload=None, input_hash="abc", decision="approve"):
        return {
            "dev_slug": "d",
            "input_hash": input_hash,
            "review_version": listing_review.REVIEW_VERSION,
            "decision": decision,
            "payload": payload if payload is not None else {"decision": decision},
        }

    def _insert_mapping(self, revision):
        conn = db.get_conn()
        conn.execute(
            "UPDATE development_drive_mappings SET is_current=0 WHERE dev_slug='d'")
        conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug, folder_id, folder_url, mapping_state, source, revision,
                is_current, created_at, updated_at)
               VALUES ('d', 'folder', 'url', 'verified', 'test', ?, 1, 'now', 'now')""",
            (revision,),
        )
        conn.commit()

    def _packet(self):
        return {
            "dev_slug": "d", "input_hash": "abc",
            "review_version": listing_review.REVIEW_VERSION,
            "documents": [{"document_id": "doc-1", "name": "brochure.pdf",
                           "md5": "h1"}],
            "as_of": "2026-12-08",
            "hard_blockers": [], "gates": [], "typed_facts": {}, "identity": {},
            "geography": {}, "place_vocabulary": {},
            # The reviewed view's own resolved facts: the commit validates the
            # proposed correction against these, not against current data.
            "fact_evidence": [
                {"field": "size_m2_min", "value": 30, "scope": "development"},
                {"field": "size_m2_max", "value": 50, "scope": "development"},
            ],
        }

    def _decision(self):
        return {
            "decision": "approve",
            "fields": [{
                "name": "size_m2_min", "action": "correct", "value": 20,
                "scope": "development",
                "evidence": {"document": "brochure.pdf",
                             "document_id": "doc-1", "quote": "20 m2"},
            }],
        }

    def test_a_failed_reading_write_leaves_neither_decision_nor_reading(self):
        with mock.patch.object(db, "_save_fact_reading",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                db.save_review_with_readings(self._record(), [{
                    "dev_slug": "d", "field_name": "bathrooms",
                    "scope": "development", "value": 2,
                    "source_label": "brochure.pdf", "source_quote": "2 bathrooms",
                    "method": "operator",
                    "reading_version": facts.READING_VERSION,
                }])
        self.assertIsNone(db.get_listing_review_decision(
            "d", "abc", listing_review.REVIEW_VERSION))
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_an_invalid_reading_rolls_back_the_decision(self):
        with self.assertRaises(ValueError):
            db.save_review_with_readings(self._record(), [{
                "dev_slug": "d", "field_name": "bathrooms",
                "scope": "development", "value": None,
                "source_label": "brochure.pdf", "source_quote": "2 bathrooms",
                "method": "operator",
                "reading_version": facts.READING_VERSION,
            }])
        self.assertIsNone(db.get_listing_review_decision(
            "d", "abc", listing_review.REVIEW_VERSION))
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_replay_repairs_missing_readings_without_a_model_call(self):
        db.save_listing_review_decision(self._record(payload=self._decision()))
        packet = self._packet()
        with mock.patch.object(listing_review, "build_packet", return_value=packet), \
             mock.patch.object(listing_review, "_complete") as complete:
            result = listing_review.review_listing("d", apply_readings=True)
        complete.assert_not_called()
        self.assertTrue(result["reused"])
        reading = db.get_active_fact_readings("d")["size_m2_min:development"]
        self.assertEqual(reading["value"], 20)
        self.assertEqual(reading["review_input_hash"], "abc")
        self.assertEqual(reading["source_hash"], "h1")

    def test_replaying_again_is_idempotent(self):
        db.save_listing_review_decision(self._record(payload=self._decision()))
        packet = self._packet()
        with mock.patch.object(listing_review, "build_packet", return_value=packet), \
             mock.patch.object(listing_review, "_complete") as complete:
            listing_review.review_listing("d", apply_readings=True)
            listing_review.review_listing("d", apply_readings=True)
        complete.assert_not_called()
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

    def test_a_reading_keeps_the_mapping_revision_it_was_reviewed_under(self):
        self._insert_mapping(1)
        packet = self._packet()
        packet["mapping_revision"] = 1
        readings = listing_review.readings_from_decision(self._decision(), packet)
        self.assertEqual(readings[0]["mapping_revision"], 1)

        # The review was made under revision 1; it is applied after a remap.
        self._insert_mapping(2)
        stored = db.save_fact_reading(readings[0])
        # Supplied revision wins over the current mapping at save time.
        self.assertEqual(stored["mapping_revision"], 1)

        current, reason = db.fact_reading_is_current(
            stored,
            documents_by_id={"doc-1": {"drive_file_id": "doc-1", "md5": "h1"}},
            mapping_revision=2,
        )
        self.assertFalse(current)
        self.assertEqual(reason, "source mapping revision changed")
        self.assertEqual(
            [item["status"] for item in db.invalidate_stale_fact_readings("d")],
            ["stale"],
        )
        self.assertEqual(db.get_active_fact_readings("d"), {})


class AppliedResolvedSetTest(unittest.TestCase):
    """A correction that applies to an unpublishable fact set is a repair turn.

    `facts.resolve_facts` stays strict: it never emits half a range. The review
    must therefore validate the *applied* decision before committing, or the
    commit's `ValueError` escapes the review as a crash the model never sees and
    the operator cannot act on.
    """

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO documents
               (dev_slug, drive_file_id, drive_name, doc_type, md5, local_path, created_at)
               VALUES ('d', 'doc-1', 'brochure.pdf', 'brochure', 'h1',
                       'docs/doc-1.pdf', '2026-12-08T00:00:00+00:00')"""
        )
        conn.commit()
        self.sources = [{
            "document_id": "doc-1",
            "name": "brochure.pdf",
            "type": "brochure",
            "text": "3 bedroom residences from 3,150,000 MXN. "
                    "Rooftop with pool and gym.",
        }]
        candidate = mock.patch.object(
            operations_service, "build_mcp_generated_payload",
            return_value={"development": {}, "structured": {}},
        )
        candidate.start()
        self.addCleanup(candidate.stop)

    def _packet(self):
        """The reviewed view bakaba showed: no bedroom bound listed unresolved.

        `unresolved` is the candidate payload's projection, so it can omit a
        field the resolver still leaves unset. That is what let a one-bound
        correction pass answer validation while the resolved set held half a
        range.
        """
        return {
            "dev_slug": "d", "input_hash": "abc",
            "review_version": listing_review.REVIEW_VERSION,
            "documents": [{"document_id": "doc-1", "name": "brochure.pdf",
                           "md5": "h1"}],
            "as_of": "2026-12-08",
            "hard_blockers": [], "gates": [], "typed_facts": {}, "identity": {},
            "geography": {}, "place_vocabulary": {},
            "fact_evidence": [
                {"field": "bedrooms_min", "value": 3, "scope": "development"},
            ],
            "unresolved": [
                {"field": "lot_area_m2_min", "status": "unresolved",
                 "reason": "no_observation"},
                {"field": "garage_spaces", "status": "unresolved",
                 "reason": "no_observation"},
            ],
        }

    def _half(self):
        """A correction answer validation accepts: the companion is unresolved."""
        return {
            "decision": "approve",
            "fields": [{
                "name": "bedrooms_min", "action": "correct", "value": 3,
                "scope": "development",
                "evidence": {"document": "doc-1", "quote": "3 bedroom residences"},
            }],
        }

    def _both(self):
        field = {
            "action": "correct", "value": 3, "scope": "development",
            "evidence": {"document": "doc-1", "quote": "3 bedroom residences"},
        }
        return {
            "decision": "approve",
            "fields": [
                {"name": "bedrooms_min", **field},
                {"name": "bedrooms_max", **field},
            ],
        }

    def _review(self, answers, **kwargs):
        with mock.patch.object(listing_review, "build_packet",
                               return_value=self._packet()), \
             mock.patch.object(listing_review, "_read_sources", return_value=self.sources), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=None), \
             mock.patch.object(listing_review, "_complete",
                               side_effect=answers) as complete:
            result = listing_review.review_listing("d", **kwargs)
        return result, complete

    def test_a_half_pair_is_repaired_then_commits_with_both_bounds(self):
        result, complete = self._review([self._half(), self._both()],
                                        apply=True, apply_readings=True)
        self.assertEqual(complete.call_count, 2)
        repair = complete.call_args_list[1][0][0]
        self.assertIn("bedrooms_min/bedrooms_max", repair)
        self.assertIn("both bounds", repair)
        self.assertIn("omit both", repair)
        readings = db.get_active_fact_readings("d")
        self.assertEqual(readings["bedrooms_min:development"]["value"], 3)
        self.assertEqual(readings["bedrooms_max:development"]["value"], 3)
        self.assertEqual(result["decision"], "approve")
        _, values = listing_review._proposed_resolved_values(
            self._packet(), result["payload"])
        self.assertEqual(values["bedrooms_min"], values["bedrooms_max"])

    def test_the_same_half_pair_twice_is_a_review_refusal_not_a_crash(self):
        with self.assertRaises(listing_review.ReviewInvalid) as caught:
            self._review([self._half(), self._half()],
                         apply=True, apply_readings=True)
        message = " ".join(caught.exception.errors)
        self.assertIn("bedrooms_min/bedrooms_max", message)
        self.assertIn("both bounds", message)
        # Nothing was written: no readings, no partial commit.
        self.assertEqual(db.list_fact_readings(active_only=False), [])
        self.assertIsNone(db.get_listing_review_decision(
            "d", "abc", listing_review.REVIEW_VERSION))

    def test_an_invalid_set_outside_a_pair_is_a_readable_review_error(self):
        answer = {"decision": "approve", "fields": []}
        with mock.patch.object(listing_review, "build_packet",
                               return_value=self._packet()), \
             mock.patch.object(listing_review, "_read_sources",
                               return_value=self.sources), \
             mock.patch.object(listing_review.db, "get_listing_review_decision",
                               return_value=None), \
             mock.patch.object(listing_review, "_snapshot_resolved_values",
                               return_value={"bathrooms": -2}), \
             mock.patch.object(listing_review, "_complete",
                               return_value=answer) as complete:
            with self.assertRaises(listing_review.ReviewInvalid) as caught:
                listing_review.review_listing("d", apply=True, apply_readings=True)
        self.assertEqual(complete.call_count, 2)
        message = str(caught.exception)
        self.assertIn("bathrooms", message)
        self.assertIn("cannot be negative", message)
        self.assertIn("Correct the field from the documents", message)
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_replaying_a_stored_half_pair_refuses_without_writing(self):
        """A legacy decision that was stored without a valid set is a refusal."""
        db.save_listing_review_decision({
            "dev_slug": "d", "input_hash": "abc",
            "review_version": listing_review.REVIEW_VERSION,
            "decision": "approve",
            "payload": {"decision": "approve", "fields": self._half()["fields"]},
        })
        with mock.patch.object(listing_review, "build_packet",
                               return_value=self._packet()), \
             mock.patch.object(listing_review, "_complete") as complete:
            with self.assertRaises(listing_review.ReviewInvalid) as caught:
                listing_review.review_listing("d", apply_readings=True)
        complete.assert_not_called()
        self.assertIn("bedrooms_min/bedrooms_max", " ".join(caught.exception.errors))
        self.assertEqual(db.list_fact_readings(active_only=False), [])


class CandidateReviewTest(unittest.TestCase):
    """S9 (§3d): the review and the publication boundary speak about one payload."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields("d", {"data_state": "current"})
        self.text_path = Path(self.dir.name) / "brochure.txt"
        self.text_path.write_text(
            "A residential development in Tulum. Unit 3 is available.\n",
            encoding="utf-8",
        )
        db.upsert_document({
            "dev_slug": "d", "drive_file_id": "d1", "drive_name": "brochure.pdf",
            "doc_type": "brochure", "md5": "hash-1",
            "local_path": "docs/brochure.pdf", "text_path": str(self.text_path),
            "text_chars": 60,
        })
        from mcp_server import extract_info

        extract_info.store_extraction(
            "d", "d1", "brochure",
            {"description": "A useful description"}, "test",
        )
        self._price_list()
        # The readiness gate has its own tests; the review fixture only needs the
        # packet to carry no hard blocker so `approve` is a valid answer.
        self.validate = mock.patch.object(
            operations_service, "validate_mcp_payload",
            return_value={"valid": True, "blockers": [], "warnings": [], "checks": {}},
        )
        self.validate.start()
        self.addCleanup(self.validate.stop)
        # Approve the fresh payload, then let the price list leave the folder so
        # the candidate keeps the approved price (a `kept_pending_review` field).
        approved = operations_service.build_mcp_generated_payload("d")
        self.assertEqual(approved["structured"]["price_range"],
                         "500,000 - 500,000 USD")
        db.create_publication_with_deliveries(
            "d", "mcp", payload=approved, content_hash="hash-1",
            delivery_targets=[], status="succeeded",
        )
        db.remove_document("d", "d2")

    def _candidate(self):
        return operations_service.build_mcp_generated_payload("d")

    def _price_list(self, *, low=500_000, as_of="2026-11-19"):
        """Publish the price list document the listing's price is read from.

        Plan §3: the price is the newest *current* `price_sqm` row whose document
        still exists, so a fixture states what the folder holds instead of
        writing a `price_range` string on an extraction.
        """
        if "d2" not in {d["drive_file_id"] for d in db.get_documents("d")}:
            text_path = Path(self.dir.name) / "pricelist.txt"
            text_path.write_text(
                "Two bedroom residences from 500,000 USD.\n", encoding="utf-8")
            db.upsert_document({
                "dev_slug": "d", "drive_file_id": "d2",
                "drive_name": "pricelist.pdf", "doc_type": "price_list",
                "md5": "hash-2", "modified_time": "2026-11-19T10:00:00Z",
                "local_path": "docs/pricelist.pdf", "text_path": str(text_path),
                "text_chars": 41,
            })
        envelope = {
            "as_of": as_of, "as_of_quote": as_of,
            "scope": None, "scope_quote": None,
            "currency": "USD", "currency_basis": "printed", "input": "text",
            "discounts": [],
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {"2_bed": {
                "min_price": low, "min_price_unit": "2 Bedroom",
                "min_price_size_m2": 90,
                "max_price": low, "max_price_unit": "2 Bedroom",
                "max_price_size_m2": 90,
                "size_min_m2": 90, "size_max_m2": 90, "units_priced": 1,
            }},
        }
        db.upsert_price_sqm("d", "d2", "USD", {},
                            type_ranges_json=json.dumps(envelope))

    def _answer(self, decision="approve", **extra):
        answer = {"decision": decision, "fields": [], "coverage": {"documents_read": 1}}
        answer.update(extra)
        return answer

    def test_the_review_hashes_the_candidate_that_assert_publishable_checks(self):
        candidate = self._candidate()
        packet = listing_review.build_packet("d", payload=candidate)
        with mock.patch.object(listing_review, "_complete",
                               return_value=self._answer("approve")):
            result = listing_review.review_listing("d", apply=True)
        self.assertEqual(result["input_hash"], packet["input_hash"])
        # The same candidate the review approved now authorizes publication.
        review = operations_service.assert_publishable(
            "d", self._candidate(), actor="test")
        self.assertEqual(review["input_hash"], packet["input_hash"])
        self.assertEqual(review["decision"], "approve")

    def test_a_refusal_from_the_candidate_review_blocks_publication(self):
        with mock.patch.object(listing_review, "_complete",
                               return_value=self._answer("refuse",
                                                         reason="not ours to publish")):
            listing_review.review_listing("d", apply=True)
        with self.assertRaises(
                operations_service.PublicationReviewBlocked) as caught:
            operations_service.assert_publishable(
                "d", self._candidate(), actor="test")
        self.assertEqual(caught.exception.decision, "refuse")

    def test_changing_the_candidate_after_the_review_blocks(self):
        with mock.patch.object(listing_review, "_complete",
                               return_value=self._answer("approve")):
            listing_review.review_listing("d", apply=True)
        operations_service.assert_publishable(
            "d", self._candidate(), actor="test")

        # The price list returns, pricing the units higher: the candidate moves.
        self._price_list(low=600_000, as_of="2026-11-28")
        with self.assertRaises(
                operations_service.PublicationReviewBlocked):
            operations_service.assert_publishable(
                "d", self._candidate(), actor="test")

    def test_a_kept_pending_review_field_is_visible_in_packet_and_prompt(self):
        packet = listing_review.build_packet("d", payload=self._candidate())
        kept = {item["field"] for item in
                packet["candidate_basis"]["kept_pending_review"]}
        self.assertIn("price_range", kept)
        sources = listing_review._read_sources("d")
        prompt = listing_review._render_prompt(packet, sources)
        self.assertIn("price_range", prompt)
        self.assertIn("kept from the approved revision", prompt)

    def test_the_worker_commits_the_decision_and_readings_atomically(self):
        answer = {
            "decision": "approve",
            "fields": [{
                "name": "bathrooms", "action": "correct", "value": 3,
                "scope": "development",
                "evidence": {"document": "brochure.pdf",
                             "quote": "Unit 3 is available"},
            }],
            "coverage": {"documents_read": 1},
        }
        import importlib.util

        worker_path = (Path(__file__).resolve().parent.parent
                       / "scripts" / "run_catalog_jobs.py")
        spec = importlib.util.spec_from_file_location("run_catalog_jobs_s9", worker_path)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)

        with mock.patch.object(listing_review, "_complete", return_value=answer), \
             mock.patch.object(db, "_save_fact_reading",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                worker._run_listing_review({
                    "id": 1, "job_type": "listing_review", "dev_slug": "d",
                    "progress_json": "{}",
                })
        # The decision and its readings roll back together: neither survives.
        self.assertEqual(db.list_listing_review_decisions(), [])
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_the_worker_review_uses_apply_readings(self):
        import importlib.util

        worker_path = (Path(__file__).resolve().parent.parent
                       / "scripts" / "run_catalog_jobs.py")
        spec = importlib.util.spec_from_file_location("run_catalog_jobs_s9b", worker_path)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        result = {"decision": "approve", "input_hash": "h",
                  "review_version": listing_review.REVIEW_VERSION, "reused": False}
        with mock.patch.object(listing_review, "review_listing",
                               return_value=result) as spy:
            worker._run_listing_review({
                "id": 1, "job_type": "listing_review", "dev_slug": "d",
                "progress_json": "{}",
            })
        self.assertIs(spy.call_args.kwargs.get("apply_readings"), True)


class CorrectionAuthorizationTest(unittest.TestCase):
    """S11 (§3f): an approval authorizes the result of its own corrections.

    `apply_readings=True` writes the corrections the decision asked for, so the
    candidate that publication rebuilds afterwards is *not* the pre-correction
    candidate the reviewer read. Before this slice the decision was stored under
    the pre-correction hash, so no approving review with a correction could ever
    authorize the payload it produced (the census: 98 of 112 reviews had no
    decision for the rebuilt candidate).
    """

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields("d", {"data_state": "current"})
        self.text_path = Path(self.dir.name) / "brochure.txt"
        self.text_path.write_text(
            "A residential development in Tulum. Unit 3 is available.\n",
            encoding="utf-8",
        )
        db.upsert_document({
            "dev_slug": "d", "drive_file_id": "d1", "drive_name": "brochure.pdf",
            "doc_type": "brochure", "md5": "hash-1",
            "local_path": "docs/brochure.pdf", "text_path": str(self.text_path),
            "text_chars": 60,
        })
        from mcp_server import extract_info

        extract_info.store_extraction(
            "d", "d1", "brochure",
            {"description": "A useful description"}, "test",
        )
        self._price_list()
        self.validate = mock.patch.object(
            operations_service, "validate_mcp_payload",
            return_value={"valid": True, "blockers": [], "warnings": [], "checks": {}},
        )
        self.validate.start()
        self.addCleanup(self.validate.stop)

    # -- helpers ----------------------------------------------------------

    def _price_list(self, *, low=500_000, as_of="2026-11-19") -> None:
        """State the folder's price list, the listing's only price source.

        Plan §3: a `price_range` on an extraction is not a price any more; the
        newest current `price_sqm` row whose document still exists is.
        """
        text_path = Path(self.dir.name) / "pricelist.txt"
        if not text_path.exists():
            text_path.write_text(
                "Two bedroom residences from 500,000 USD.\n", encoding="utf-8")
        if "d2" not in {doc["drive_file_id"] for doc in db.get_documents("d")}:
            db.upsert_document({
                "dev_slug": "d", "drive_file_id": "d2",
                "drive_name": "pricelist.pdf", "doc_type": "price_list",
                "md5": "hash-2", "modified_time": "2026-11-19T10:00:00Z",
                "local_path": "docs/pricelist.pdf", "text_path": str(text_path),
                "text_chars": 41,
            })
        envelope = {
            "as_of": as_of, "as_of_quote": as_of,
            "scope": None, "scope_quote": None,
            "currency": "USD", "currency_basis": "printed", "input": "text",
            "discounts": [],
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {"2_bed": {
                "min_price": low, "min_price_unit": "2 Bedroom",
                "min_price_size_m2": 90,
                "max_price": low, "max_price_unit": "2 Bedroom",
                "max_price_size_m2": 90,
                "size_min_m2": 90, "size_max_m2": 90, "units_priced": 1,
            }},
        }
        db.upsert_price_sqm("d", "d2", "USD", {},
                            type_ranges_json=json.dumps(envelope))

    def _candidate(self) -> dict:
        return operations_service.build_mcp_generated_payload("d")

    def _packet(self) -> dict:
        return listing_review.build_packet("d", payload=self._candidate())

    def _answer(self, decision="approve", *, fields=None, **extra):
        answer = {
            "decision": decision,
            "fields": fields or [],
            "coverage": {"documents_read": 1},
        }
        answer.update(extra)
        return answer

    def _bathrooms_correction(self, *, scope="development", value=3) -> dict:
        return {
            "name": "bathrooms", "action": "correct", "value": value,
            "scope": scope,
            "evidence": {"document": "brochure.pdf",
                         "quote": "Unit 3 is available"},
        }

    def _review(self, answer, *, complete=None, **kwargs):
        with mock.patch.object(
                listing_review, "_complete",
                side_effect=complete or (lambda prompt: answer)):
            return listing_review.review_listing("d", **kwargs)

    # -- the census case --------------------------------------------------

    def test_a_correction_moves_the_identity_and_the_review_authorizes_it(self):
        reviewed = self._packet()["input_hash"]
        result = self._review(
            self._answer(fields=[self._bathrooms_correction()]),
            apply_readings=True,
        )
        # The correction is applied, so the candidate publication rebuilds is a
        # different candidate. The decision is stored under that one.
        self.assertNotEqual(result["input_hash"], reviewed)
        self.assertEqual(result["payload"]["review_input_hash"], reviewed)
        self.assertEqual(result["payload"]["authorized_input_hash"],
                         result["input_hash"])
        self.assertEqual(self._packet()["input_hash"], result["input_hash"])
        # The corrected value is inside the identity, not only its absence from
        # the unresolved list.
        self.assertEqual(
            [(item["field"], item["value"])
             for item in self._packet()["applied_readings"]],
            [("bathrooms", 3)],
        )
        # And the boundary agrees without a second review.
        review = operations_service.assert_publishable(
            "d", self._candidate(), actor="test")
        self.assertEqual(review["input_hash"], result["input_hash"])
        self.assertEqual(review["decision"], "approve")

    def test_a_correction_that_does_not_change_the_candidate_keeps_one_identity(self):
        reviewed = self._packet()["input_hash"]
        # A typology-scope reading never replaces the development value, so the
        # reviewed candidate is still the publishable one.
        result = self._review(
            self._answer(fields=[self._bathrooms_correction(scope="typology")]),
            apply_readings=True,
        )
        self.assertEqual(result["input_hash"], reviewed)
        self.assertNotIn("authorized_input_hash", result["payload"])
        operations_service.assert_publishable("d", self._candidate(), actor="test")
        self.assertEqual(len(db.list_listing_review_decisions()), 1)

    def test_a_replay_after_the_corrections_committed_reuses_the_decision(self):
        first = self._review(
            self._answer(fields=[self._bathrooms_correction()]),
            apply_readings=True,
        )
        second = self._review(
            self._answer(fields=[self._bathrooms_correction()]),
            complete=mock.Mock(side_effect=AssertionError("no model call")),
            apply_readings=True,
        )
        self.assertTrue(second["reused"])
        self.assertEqual(second["input_hash"], first["input_hash"])
        self.assertEqual(len(db.list_listing_review_decisions()), 1)
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)
        operations_service.assert_publishable("d", self._candidate(), actor="test")

    def test_a_stored_decision_is_reused_by_the_packet_it_reviewed(self):
        # The decision moved identity when its correction was applied: the row
        # is keyed by the corrected candidate, the packet inside it by the
        # candidate the model read. When the candidate is back at the reviewed
        # hash, that packet still identifies the decision.
        first = self._review(
            self._answer(fields=[self._bathrooms_correction()]),
            apply_readings=True,
        )
        reviewed = first["payload"]["review_input_hash"]
        conn = db.get_conn()
        conn.execute("DELETE FROM fact_readings WHERE dev_slug='d'")
        conn.commit()
        self.assertEqual(self._packet()["input_hash"], reviewed)
        second = self._review(
            self._answer(fields=[self._bathrooms_correction()]),
            complete=mock.Mock(side_effect=AssertionError("no model call")),
            apply_readings=True,
        )
        self.assertTrue(second["reused"])
        self.assertEqual(second["input_hash"], first["input_hash"])
        self.assertEqual(
            db.get_active_fact_readings("d")["bathrooms:development"]["value"], 3)
        operations_service.assert_publishable("d", self._candidate(), actor="test")

    def test_a_review_reuses_an_approval_that_already_authorizes_its_correction(self):
        # woha sequence: an approval already exists for the candidate the new
        # review's correction produces (60c1...), while the current candidate
        # hashes differently. The model must not overwrite that decision, and
        # the new review's reading still materializes the authorized candidate.
        db.save_fact_reading({
            "dev_slug": "d", "field_name": "bathrooms", "scope": "development",
            "value": 3, "source_label": "brochure.pdf",
            "source_quote": "Unit 3 is available", "method": "operator",
            "reading_version": facts.READING_VERSION,
        })
        approved = self._review(self._answer(), apply=True)
        corrected_hash = approved["input_hash"]
        self.assertEqual(self._packet()["input_hash"], corrected_hash)
        conn = db.get_conn()
        conn.execute("DELETE FROM fact_readings WHERE dev_slug='d'")
        conn.commit()
        self.assertNotEqual(self._packet()["input_hash"], corrected_hash)

        second = self._review(
            self._answer(fields=[self._bathrooms_correction()]),
            apply_readings=True,
        )
        self.assertTrue(second["reused"])
        self.assertEqual(second["input_hash"], corrected_hash)
        self.assertEqual(second["payload"]["decision"], "approve")
        self.assertEqual(self._packet()["input_hash"], corrected_hash)
        self.assertEqual(
            db.get_active_fact_readings("d")["bathrooms:development"]["value"], 3)
        self.assertEqual(len(db.list_listing_review_decisions()), 1)
        operations_service.assert_publishable("d", self._candidate(), actor="test")

    # -- negative cases: anything the review did not authorize still blocks --

    def test_a_field_the_review_never_covered_blocks_after_the_correction(self):
        self._review(self._answer(fields=[self._bathrooms_correction()]),
                     apply_readings=True)
        # The price the review never covered moves: a republished list states a
        # higher price, which the decision did not authorize.
        self._price_list(low=600_000, as_of="2026-11-28")
        with self.assertRaises(operations_service.PublicationReviewBlocked) as caught:
            operations_service.assert_publishable("d", self._candidate(), actor="test")
        self.assertIsNone(caught.exception.decision)

    def test_a_changed_source_document_blocks(self):
        self._review(self._answer(fields=[self._bathrooms_correction()]),
                     apply_readings=True)
        conn = db.get_conn()
        conn.execute("UPDATE documents SET md5='hash-2' WHERE dev_slug='d'")
        conn.commit()
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.assert_publishable("d", self._candidate(), actor="test")

    def test_a_later_reading_for_a_corrected_field_blocks(self):
        self._review(self._answer(fields=[self._bathrooms_correction()]),
                     apply_readings=True)
        operations_service.assert_publishable("d", self._candidate(), actor="test")
        # A count is not a typed fact: the packet must carry the settled reading
        # itself, or this second value would publish under the first review.
        db.save_fact_reading({
            "dev_slug": "d", "field_name": "bathrooms", "scope": "development",
            "value": 9, "source_label": "operator", "method": "operator",
            "source_quote": "operator verified nine",
            "reading_version": facts.READING_VERSION,
        })
        self.assertEqual(self._candidate()["structured"]["bathrooms"], 9)
        with self.assertRaises(operations_service.PublicationReviewBlocked):
            operations_service.assert_publishable("d", self._candidate(), actor="test")

    def test_a_decision_from_another_review_version_blocks(self):
        self._review(self._answer(fields=[self._bathrooms_correction()]),
                     apply_readings=True)
        with mock.patch.object(listing_review, "REVIEW_VERSION",
                               "listing-review-2"):
            with self.assertRaises(operations_service.PublicationReviewBlocked):
                operations_service.assert_publishable(
                    "d", self._candidate(), actor="test")

    def test_a_refusal_with_corrections_still_blocks(self):
        self._review(
            self._answer("refuse", fields=[self._bathrooms_correction()],
                         reason="not an identifiable property"),
            apply_readings=True,
        )
        with self.assertRaises(operations_service.PublicationReviewBlocked) as caught:
            operations_service.assert_publishable("d", self._candidate(), actor="test")
        self.assertEqual(caught.exception.decision, "refuse")

    def test_needs_evidence_blocks_without_an_override(self):
        self._review(
            self._answer("needs_evidence", reason="no price list",
                         evidence_requests=["a price list"]),
            apply_readings=True,
        )
        with self.assertRaises(operations_service.PublicationReviewBlocked) as caught:
            operations_service.assert_publishable("d", self._candidate(), actor="test")
        self.assertEqual(caught.exception.decision, "needs_evidence")
        review = operations_service.assert_publishable(
            "d", self._candidate(), actor="test",
            allow_incomplete_review=True, override_reason="operator accepts",
        )
        self.assertEqual(review["decision"], "needs_evidence")

    # -- the write-side guard ---------------------------------------------

    def test_a_candidate_that_moves_during_the_review_is_not_authorized(self):
        original = operations_service.build_mcp_generated_payload
        calls = {"count": 0}
        real = price_sqm.current_prices

        def repriced(dev_slug, **kwargs):
            result = real(dev_slug, **kwargs)
            price = result.get("price")
            if price:
                result = {**result, "price": {
                    **price, "min_price": 700_000, "max_price": 700_000,
                }}
            return result

        def shifted(slug):
            calls["count"] += 1
            if calls["count"] <= 1:
                return original(slug)
            # The folder is repriced between the review and its commit.
            with mock.patch.object(price_sqm, "current_prices",
                                   side_effect=repriced):
                return original(slug)

        with mock.patch.object(operations_service, "build_mcp_generated_payload",
                               side_effect=shifted):
            with self.assertRaises(db.ReviewConflict):
                self._review(self._answer(fields=[self._bathrooms_correction()]),
                             apply_readings=True)
        # Nothing is stored: the decision and its reading roll back together and
        # the price list still states what it stated before the review.
        self.assertEqual(db.list_listing_review_decisions(), [])
        self.assertEqual(db.list_fact_readings(active_only=False), [])
        self.assertEqual(price_sqm.current_prices("d")["price"]["min_price"],
                         500_000)


class OmissionTest(unittest.TestCase):
    """§3c S8: the transform that turns a reviewed candidate into its payload.

    Pure, no database: the same payload in gives the same payload out, and the
    input is never mutated.
    """

    def _payload(self):
        return {
            "dev_slug": "d",
            "price_range": "100 - 200 MXN",
            "size_m2_min": 50,
            "size_m2_max": 80,
            "structured": {
                "price": {"shape": "range", "currency": "MXN",
                          "amount_min": 100, "amount_max": 200,
                          "raw": "100 - 200 MXN"},
                "price_range": "100 - 200 MXN",
                "currency": "MXN",
                "currency_source": "document",
                "size_m2_min": 50,
                "size_m2_max": 80,
                "lot_area_m2_min": None,
                "lot_area_m2_max": None,
                "bedrooms_min": 1,
                "bedrooms_max": 2,
                "bathrooms": 2,
                "description": "A residential development.",
                "unresolved": [],
            },
            "development": {
                "price_range": "100 - 200 MXN",
                "zone": "Tulum",
                "delivery": "2027",
                "property_type": "Condo",
            },
            "typed_facts": {
                "as_of": "2026-01-01",
                "price": {"shape": "range", "currency": "MXN",
                          "amount_min": 100.0, "amount_max": 200.0},
                "price_status": "stated",
                "areas": [{"kind": "unspecified", "min": 50, "max": 80}],
                "delivery": {"planned": "2027"},
            },
            "geography": {
                "neighbourhood": "Centro", "zone": "Tulum",
                "raw": {"zone": "Tulum"},
            },
        }

    def _decision(self, *names):
        return {"decision": "approve_with_omissions",
                "fields": [{"name": name, "action": "omit",
                            "reason_code": "conflict"} for name in names]}

    def test_no_omission_returns_the_same_payload(self):
        payload = self._payload()
        for decision in ({"decision": "approve"}, {"fields": []}):
            effective, removed = listing_review.apply_omissions(payload, decision)
            self.assertIs(effective, payload)
            self.assertEqual(removed, [])

    def test_the_transform_is_pure_and_idempotent(self):
        payload = self._payload()
        before = json.dumps(payload, sort_keys=True)
        effective, removed = listing_review.apply_omissions(
            payload, self._decision("price_range", "bedrooms_min"))
        self.assertEqual(json.dumps(payload, sort_keys=True), before)
        self.assertEqual(removed, ["bedrooms_max", "bedrooms_min",
                                   "price", "price_range"])
        again, removed_again = listing_review.apply_omissions(
            effective, self._decision("price_range", "bedrooms_min"), replay=True)
        self.assertEqual(again, effective)
        self.assertEqual(removed_again, [])

    def test_a_named_bound_withholds_both_bounds(self):
        effective, removed = listing_review.apply_omissions(
            self._payload(), self._decision("size_m2_max"))
        self.assertEqual(removed, ["size_m2_max", "size_m2_min"])
        for container in (effective["structured"], effective):
            self.assertNotIn("size_m2_min", container)
            self.assertNotIn("size_m2_max", container)
        self.assertEqual(
            [area for area in effective["typed_facts"]["areas"]
             if area.get("kind") == "unspecified"], [])

    def test_delivery_and_class_omissions_clear_dependent_fields(self):
        payload = self._payload()
        payload["development"].update({
            "delivery_status": "ready", "status": "Presale",
            "listing_type": "Presale",
        })
        payload["structured"].update({
            "listing_type": "Presale",
            "listing_type_evidence": [{"quote": "Entrega 2025"}],
            "listing_type_conflicts": [],
            "sale_class": "presale",
            "sale_class_evidence": [{"quote": "Entrega 2025"}],
        })
        effective, removed = listing_review.apply_omissions(
            payload, self._decision("delivery"))
        self.assertEqual(removed, ["delivery", "delivery_status"])
        self.assertNotIn("delivery", effective["development"])
        self.assertNotIn("delivery_status", effective["development"])
        self.assertNotIn("delivery", effective["typed_facts"])
        self.assertEqual(effective["development"]["status"], "Presale")

        effective, removed = listing_review.apply_omissions(
            payload, self._decision("listing_type"))
        self.assertEqual(removed, [
            "listing_type", "listing_type_conflicts",
            "listing_type_evidence", "sale_class", "sale_class_evidence",
            "status",
        ])
        for key in ("listing_type", "listing_type_evidence",
                    "listing_type_conflicts", "sale_class",
                    "sale_class_evidence"):
            self.assertNotIn(key, effective["structured"])
        for key in ("status", "listing_type"):
            self.assertNotIn(key, effective["development"])
        self.assertEqual(effective["development"]["delivery"], "2027")

    def test_the_price_fact_is_withheld_wherever_it_is_carried(self):
        effective, _ = listing_review.apply_omissions(
            self._payload(), self._decision("price_range"))
        self.assertNotIn("price_range", effective["structured"])
        self.assertNotIn("price", effective["structured"])
        self.assertNotIn("price_range", effective)
        self.assertNotIn("price_range", effective["development"])
        self.assertNotIn("price", effective["typed_facts"])
        self.assertEqual(effective["typed_facts"]["price_status"], "on_request")

    def test_a_withheld_currency_withholds_the_amount(self):
        effective, removed = listing_review.apply_omissions(
            self._payload(), self._decision("currency"))
        self.assertEqual(removed, ["currency", "currency_source",
                                   "price", "price_range"])
        self.assertNotIn("currency", effective["structured"])
        self.assertNotIn("currency_source", effective["structured"])
        self.assertNotIn("price", effective["typed_facts"])

    def test_a_derived_only_field_is_withheld_from_its_block(self):
        effective, removed = listing_review.apply_omissions(
            self._payload(),
            self._decision("neighbourhood", "delivery", "delivery.planned"))
        self.assertEqual(removed, ["delivery", "delivery.planned",
                                   "neighbourhood"])
        self.assertNotIn("neighbourhood", effective["geography"])
        self.assertNotIn("delivery", effective["development"])
        self.assertNotIn("delivery", effective["typed_facts"])

    def test_an_unaddressable_name_is_refused(self):
        with self.assertRaises(listing_review.OmissionUnresolved) as caught:
            listing_review.apply_omissions(
                self._payload(), self._decision("bedroom_count"))
        self.assertEqual(caught.exception.names, ["bedroom_count"])

    def test_an_omission_the_payload_already_lacks_is_satisfied(self):
        """`lot_area` with no lot-area key anywhere is not a lost instruction.

        Measured on paravian: the reviewer said "do not publish the lot area",
        the payload has no lot area, and the publication was refused with
        "the review omitted lot_area, which the payload has no field for".
        """
        payload = self._payload()
        for container in (
            payload, payload["structured"], payload["typed_facts"],
            payload["development"], payload["geography"],
        ):
            for key in ("lot_area", "lot_area_m2", "lot_area_m2_min",
                        "lot_area_m2_max", "areas"):
                container.pop(key, None)
        before = json.dumps(payload, sort_keys=True)

        for name in ("lot_area", "lot_area_m2", "Lot Area"):
            effective, removed = listing_review.apply_omissions(
                payload, self._decision(name))

            self.assertEqual(removed, [], name)
            self.assertEqual(json.dumps(effective, sort_keys=True), before, name)
            self.assertNotIn("_review_omitted_fields", effective, name)

    def test_a_known_range_alias_withholds_both_bounds_when_present(self):
        payload = self._payload()
        payload["structured"]["lot_area_m2_min"] = 120
        payload["structured"]["lot_area_m2_max"] = 150
        payload["lot_area_m2_min"] = 120
        payload["lot_area_m2_max"] = 150

        effective, removed = listing_review.apply_omissions(
            payload, self._decision("lot_area"))

        self.assertEqual(removed, ["lot_area_m2_max", "lot_area_m2_min"])
        for container in (effective, effective["structured"]):
            self.assertNotIn("lot_area_m2_min", container)
            self.assertNotIn("lot_area_m2_max", container)

    def test_an_unknown_name_on_a_non_empty_payload_is_still_refused(self):
        """The rule that stayed: an unrecognised name could be payload data.

        The payload is non-empty, so a name the pipeline does not know could
        have meant a value it failed to locate; publishing would drop the
        instruction silently.
        """
        with self.assertRaises(listing_review.OmissionUnresolved) as caught:
            listing_review.apply_omissions(
                self._payload(), self._decision("water_rights"))
        self.assertEqual(caught.exception.names, ["water_rights"])

    def test_an_omission_on_an_empty_payload_is_satisfied(self):
        effective, removed = listing_review.apply_omissions(
            {}, self._decision("bedroom_count"))
        self.assertEqual(removed, [])
        self.assertEqual(effective, {})

    def test_a_field_the_reviewed_packet_showed_is_not_refused(self):
        decision = self._decision("location_coordinates")
        decision["packet"] = {"gates": [{
            "code": "location_optional",
            "field": "development.location_coordinates",
        }]}
        effective, removed = listing_review.apply_omissions(
            self._payload(), decision)
        self.assertEqual(removed, [])
        self.assertEqual(effective, self._payload())


class SourceContextTest(unittest.TestCase):
    """The reviewer sees layout: pages, headings, a table with its header, notes.

    The measured defect: `_read_sources` flattened the text and `_render_sources`
    then cut head+tail, so a terrace area could be read as a built area because
    the row and column it sat in were gone before the model saw it.
    """

    DOCUMENT = (
        "PROYECTO EJEMPLO\n"
        "\n"
        "Departamentos de 2 y 3 recámaras en la Region 15.\n"
        "\n"
        "page 1\n"
        "\n"
        "SUPERFICIES Y PRECIOS\n"
        "\n"
        "| Unidad | Interior | Terraza | Precio |\n"
        "| G01 | 68 m2 | 12 m2 | 2,400,000 |\n"
        "| G02 | 74 m2 | 15 m2 | 2,650,000 |\n"
        "\n"
        "Entrega diciembre 2027.\n"
        "\n"
        "page 2\n"
        "\n"
        "AMENIDADES\n"
        "\n"
        "Alberca, gimnasio y roof garden.\n"
        "\n"
        "* La terraza no forma parte de la superficie construida.\n"
    )

    def test_the_table_header_stays_attached_to_its_rows(self):
        blocks = source_context.parse(self.DOCUMENT)
        table = [block for block in blocks if block["kind"] == "table"]
        self.assertEqual(len(table), 1)
        lines = table[0]["text"].split("\n")
        self.assertEqual(lines[0], "| Unidad | Interior | Terraza | Precio |")
        self.assertIn("| G01 | 68 m2 | 12 m2 | 2,400,000 |", lines[1:])

    def test_the_page_boundary_is_visible_and_ordered(self):
        excerpt = source_context.render(self.DOCUMENT, budget=8000)["excerpt"]
        self.assertIn("[page 1]", excerpt)
        self.assertIn("[page 2]", excerpt)
        self.assertLess(excerpt.index("[page 1]"), excerpt.index("| G01 |"))
        self.assertLess(excerpt.index("| G02 |"), excerpt.index("[page 2]"))
        self.assertLess(excerpt.index("[page 2]"), excerpt.index("AMENIDADES"))

    def test_a_heading_and_a_footnote_are_rendered_as_themselves(self):
        excerpt = source_context.render(self.DOCUMENT, budget=8000)["excerpt"]
        self.assertIn("SUPERFICIES Y PRECIOS", excerpt)
        self.assertIn("[table]", excerpt)
        self.assertIn("[note]", excerpt)
        self.assertIn("La terraza no forma parte", excerpt)

    def test_a_number_in_the_table_is_quotable_against_the_whole_document(self):
        """The excerpt is a rendering, not a rewrite: quotes still verify."""
        text = " ".join(self.DOCUMENT.split())
        excerpt = source_context.render(self.DOCUMENT, budget=8000)["excerpt"]
        for quote in ("| G01 | 68 m2 | 12 m2 | 2,400,000 |", "68 m2", "page 2"):
            self.assertIn(quote, excerpt)
            self.assertIn(listing_review._normalize_quote(quote),
                          listing_review._normalize_quote(text))

    def test_a_document_with_no_layout_is_one_paragraph(self):
        blocks = source_context.parse("Una sola frase sin estructura.")
        self.assertEqual([block["kind"] for block in blocks], ["paragraph"])

    def test_a_bare_number_is_not_a_page_marker(self):
        """A price list's cells are numbers; a page marker needs a page shape."""
        blocks = source_context.parse("45.36 m2\n10.72 m2\n56.08 m2\n2\n3")
        self.assertEqual([block["kind"] for block in blocks], ["paragraph"])
        marked = source_context.parse("1 of 9\n2 of 9\n")
        self.assertEqual([block["kind"] for block in marked], ["page", "page"])

    def test_an_over_budget_document_keeps_whole_blocks_and_reports_the_rest(self):
        documents = []
        for index in range(40):
            documents.append(f"FICHA {index}")
            documents.append("")
            documents.append(f"Unidad G{index:02d} de 68 m2 y terraza de 12 m2 "
                             f"desde 2,400,000 MXN.")
            documents.append("")
        document = "\n".join(documents)
        result = source_context.render(document, budget=1200)
        self.assertTrue(result["truncated"])
        self.assertGreater(result["chars_total"], result["chars_shown"])
        self.assertLess(result["blocks_shown"], result["blocks_total"])
        self.assertGreater(len(result["omitted_sections"]), 0)
        self.assertIn("[...]", result["excerpt"])
        # What is kept is kept whole: every shown block is one of the document's
        # blocks, never a character cut.
        blocks = {block["text"] for block in source_context.parse(document)}
        shown = [line for line in result["excerpt"].split("\n\n")
                 if line and not line.startswith(("[page", "[table", "[note", "[...]"))]
        for piece in shown:
            self.assertIn(piece, blocks)

    def test_a_document_over_the_limit_reports_the_limit(self):
        result = source_context.render("Contenido.", budget=0, reason="document_limit")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["chars_shown"], 0)
        self.assertTrue(any(entry.get("kind") == "summary"
                            for entry in result["omitted_sections"]))

    def test_selection_is_deterministic(self):
        first = source_context.render(self.DOCUMENT, budget=250)
        second = source_context.render(self.DOCUMENT, budget=250)
        self.assertEqual(first, second)


class SourceCoveragePacketTest(unittest.TestCase):
    """Coverage is recorded in the packet and moves the review fingerprint."""

    SLUG = "coverage"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": self.SLUG, "name": "Coverage", "location": "Tulum",
             "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        self.texts = {}

    def _add_document(self, drive_file_id, name, doc_type, text):
        path = Path(self.dir.name) / f"{drive_file_id}.txt"
        path.write_text(text, encoding="utf-8")
        self.texts[drive_file_id] = path
        db.upsert_document({
            "dev_slug": self.SLUG, "drive_file_id": drive_file_id,
            "drive_name": name, "doc_type": doc_type, "md5": f"md5-{drive_file_id}",
            "local_path": f"docs/{drive_file_id}.pdf", "text_path": str(path),
            "text_chars": len(text),
        })

    def test_the_packet_carries_per_document_coverage(self):
        self._add_document("d1", "price-list.pdf", "price_list",
                           "Unidad G01 68 m2, terraza 12 m2, 2,400,000 MXN.")
        packet = listing_review.build_packet(self.SLUG)
        coverage = packet["source_coverage"]
        self.assertEqual(coverage["render_version"], source_context.RENDER_VERSION)
        self.assertEqual(len(coverage["documents"]), 1)
        entry = coverage["documents"][0]
        self.assertEqual(entry["document_id"], "d1")
        self.assertEqual(entry["name"], "price-list.pdf")
        self.assertTrue(entry["content_hash"])
        self.assertGreater(entry["chars_shown"], 0)
        self.assertGreaterEqual(entry["blocks_shown"], 1)
        self.assertFalse(entry["truncated"])
        self.assertEqual(coverage["total"]["chars_shown"], entry["chars_shown"])
        self.assertEqual(packet["render_version"], source_context.RENDER_VERSION)

    def test_the_full_text_is_still_available_for_quote_verification(self):
        import itertools
        import string

        names = ["".join(parts) for parts in itertools.islice(
            itertools.product(string.ascii_lowercase, repeat=3), 0, 900)]
        filler = "\n\n".join(f"Relleno {name} sin cifras." for name in names)
        long_text = ("Encabezado.\n\n" + filler
                     + "\n\nUnidad G01 68 m2 y terraza de 12 m2.")
        self._add_document("d1", "brochure.pdf", "brochure", long_text)
        source = listing_review._read_sources(self.SLUG)[0]
        # `text` is the whole document, so a quote from a section the excerpt did
        # not carry still verifies against it.
        self.assertEqual(source["text"], " ".join(long_text.split()))
        self.assertTrue(source["coverage"]["truncated"])
        dropped = next(entry for entry in source["coverage"]["omitted_sections"]
                       if entry.get("preview"))
        self.assertIn(dropped["preview"].rstrip("…"), source["text"])
        self.assertNotIn(dropped["preview"].rstrip("…"), source["excerpt"])

    def test_the_rendered_excerpt_is_bounded_but_keeps_the_table(self):
        rows = "\n".join(f"| G{index:04d} | 68 m2 | 12 m2 | 2,400,000 |"
                         for index in range(1600))
        document = "PRECIOS\n\n| Unidad | Interior | Terraza | Precio |\n" + rows
        self._add_document("d1", "price-list.pdf", "price_list", document)
        sources = listing_review._read_sources(self.SLUG)
        self.assertLessEqual(len(sources[0]["excerpt"]), listing_review._MAX_TOTAL)
        self.assertIn("| Unidad | Interior | Terraza | Precio |", sources[0]["excerpt"])
        self.assertTrue(sources[0]["coverage"]["truncated"])
        self.assertGreater(len(sources[0]["coverage"]["omitted_sections"]), 0)

    def test_the_shared_budget_keeps_the_price_list_ahead_of_a_technical_file(self):
        rows = "\n".join(f"| G{index:02d} | 68 m2 | 12 m2 | 2,400,000 |"
                         for index in range(600))
        price = "PRECIOS\n\n| Unidad | Interior | Terraza | Precio |\n" + rows
        technical = "\n\n".join(f"ESPECIFICACION {index}\n" + "Sin cifras. " * 60
                                for index in range(40))
        self._add_document("d1", "technical.pdf", "technical_specs", technical)
        self._add_document("d2", "price-list.pdf", "price_list", price)
        sources = listing_review._read_sources(self.SLUG)
        self.assertEqual(sources[0]["document_id"], "d2")
        self.assertIn("| Unidad | Interior | Terraza | Precio |", sources[0]["excerpt"])
        self.assertGreater(sources[0]["coverage"]["chars_shown"], 0)
        self.assertLessEqual(
            sum(len(source["excerpt"]) for source in sources),
            listing_review._MAX_TOTAL,
        )

    def test_coverage_is_deterministic_across_builds(self):
        self._add_document("d1", "price-list.pdf", "price_list",
                           "Unidad G01 68 m2, terraza 12 m2, 2,400,000 MXN.")
        first = listing_review.build_packet(self.SLUG)
        second = listing_review.build_packet(self.SLUG)
        self.assertEqual(first["source_coverage"], second["source_coverage"])
        self.assertEqual(first["input_hash"], second["input_hash"])

    def test_a_changed_document_changes_the_fingerprint(self):
        self._add_document("d1", "price-list.pdf", "price_list",
                           "Unidad G01 68 m2, terraza 12 m2, 2,400,000 MXN.")
        before = listing_review.build_packet(self.SLUG)["input_hash"]
        self._add_document("d1", "price-list.pdf", "price_list",
                           "Unidad G01 70 m2, terraza 12 m2, 2,400,000 MXN.")
        self.assertNotEqual(before, listing_review.build_packet(self.SLUG)["input_hash"])

    def test_dropping_source_coverage_from_the_packet_moves_the_hash(self):
        packet = {"dev_slug": "d", "typed_facts": {},
                  "source_coverage": {"total": {"chars_shown": 10}},
                  "render_version": source_context.RENDER_VERSION}
        without = {key: value for key, value in packet.items()
                   if key != "source_coverage"}
        self.assertNotEqual(listing_review.input_hash(packet),
                            listing_review.input_hash(without))
        other_render = {**packet, "render_version": "source-context-0"}
        self.assertNotEqual(listing_review.input_hash(packet),
                            listing_review.input_hash(other_render))

    def test_dispute_sources_reads_documents_beyond_normal_limit_and_reports_no_window(self):
        for index in range(listing_review._MAX_DOCS + 2):
            text = "Original evidence: 178 m2 interior." if index == 0 else \
                f"Unrelated document number {index}."
            self._add_document(f"doc-{index}", f"file-{index}.txt", "other", text)
        sources, coverage = listing_review.dispute_sources(
            self.SLUG, [{"field": "size_m2_min", "claim": "178 m2 interior",
                         "structured_value": 2}],
        )
        self.assertEqual(len(sources), listing_review._MAX_DOCS + 2)
        self.assertIn("178 m2", sources[0]["excerpt"])
        self.assertTrue(any(item["reason"] == "no_window"
                            for item in coverage["documents"]))

    def test_a_calendar_change_still_does_not_move_the_hash(self):
        self._add_document("d1", "price-list.pdf", "price_list",
                           "Unidad G01 68 m2, terraza 12 m2, 2,400,000 MXN.")
        packet = listing_review.build_packet(self.SLUG)
        self.assertIn("source_coverage", packet)
        later = {**packet, "as_of": "2099-01-01"}
        self.assertEqual(listing_review.input_hash(packet),
                         listing_review.input_hash(later))

    def test_the_prompt_shows_page_and_table_structure(self):
        document = (
            "FICHA\n\npage 1\n\nSUPERFICIES Y PRECIOS\n\n"
            "| Unidad | Terraza | Precio |\n"
            "| G01 | 12 m2 | 2,400,000 |\n"
            "| G02 | 15 m2 | 2,650,000 |\n\n"
            "page 2\n\nENTREGA\n\nDiciembre 2027.\n"
        )
        self._add_document("d1", "price-list.pdf", "price_list", document)
        packet = listing_review.build_packet(self.SLUG)
        prompt = listing_review._render_prompt(
            packet, listing_review._read_sources(self.SLUG))
        documents = prompt.split("DOCUMENTS", 1)[1]
        self.assertIn("[page 1]", documents)
        self.assertIn("[page 2]", documents)
        self.assertIn(
            "[table]\n| Unidad | Terraza | Precio |\n| G01 | 12 m2 | 2,400,000 |",
            documents,
        )
        self.assertIn("Never quote a mark", documents)

    def test_a_document_without_line_breaks_is_still_shown(self):
        """A PDF text extract can be one long line; it must not be all-or-nothing."""
        document = " ".join(["Ficha tecnica de la unidad de 68 m2.", "Sin saltos."]
                            * 900)
        self._add_document("d1", "flat.pdf", "technical_specs", document)
        source = listing_review._read_sources(self.SLUG)[0]
        self.assertGreater(source["coverage"]["chars_shown"], 0)
        self.assertLessEqual(len(source["excerpt"]), listing_review._MAX_TOTAL)

    def test_documents_past_the_per_review_limit_are_recorded_not_shown(self):
        for index in range(8):
            self._add_document(f"d{index}", f"doc{index}.pdf", "brochure",
                               f"Documento {index}.\n\nUnidad de 68 m2.")
        packet = listing_review.build_packet(self.SLUG)
        coverage = packet["source_coverage"]["documents"]
        self.assertEqual(len(coverage), 8)
        hidden = [entry for entry in coverage if not entry["chars_shown"]]
        self.assertEqual(len(hidden), 2)
        self.assertTrue(all(entry["truncated"] for entry in hidden))
        self.assertTrue(all(entry["omitted_sections"] for entry in hidden))

    def test_a_document_without_text_is_reported_as_unreadable(self):
        self._add_document("d1", "price-list.pdf", "price_list",
                           "Unidad G01 68 m2.")
        db.upsert_document({
            "dev_slug": self.SLUG, "drive_file_id": "img1",
            "drive_name": "plan.pdf", "doc_type": "master_plan",
            "md5": "md5-img1", "local_path": "docs/plan.pdf",
        })
        coverage = listing_review.build_packet(self.SLUG)["source_coverage"]
        entry = next(item for item in coverage["documents"]
                     if item["document_id"] == "img1")
        self.assertFalse(entry["readable"])
        self.assertEqual(entry["chars_shown"], 0)


if __name__ == "__main__":
    unittest.main()


class DisputeResolutionTest(unittest.TestCase):
    """§3A: a disputed fact reopens the original documents before any rewrite."""

    DOC_TEXT = (
        "A residential development in Tulum. Unit 3 is available. "
        "INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2. "
        "Unit types: Studio, 1 Bedroom, 2 Bedroom. "
        "Bathrooms: 1 and 2. Delivery: June 2027. Prices in USD."
    )

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields("d", {"data_state": "current"})
        self.text_path = Path(self.dir.name) / "brochure.txt"
        self.text_path.write_text(self.DOC_TEXT, encoding="utf-8")
        db.upsert_document({
            "dev_slug": "d", "drive_file_id": "d1", "drive_name": "brochure.pdf",
            "doc_type": "brochure", "md5": "hash-1",
            "local_path": "docs/brochure.pdf", "text_path": str(self.text_path),
            "text_chars": len(self.DOC_TEXT),
        })
        extract_info.store_extraction(
            "d", "d1", "brochure",
            {"price_range": "500,000 USD", "currency": "USD",
             "unit_types": "1 Bedroom", "description": "A useful description"},
            "test",
        )
        validate = mock.patch.object(
            operations_service, "validate_mcp_payload",
            return_value={"valid": True, "blockers": [], "warnings": [], "checks": {}},
        )
        validate.start()
        self.addCleanup(validate.stop)

    def _dispute(self, field, *, fingerprint=None, **extra):
        value = {
            "fingerprint": fingerprint or f"fp-{field}",
            "field": field, "block": "description_html",
            "claim": f"the evidence disagrees with structured {field}",
            "structured_value": extra.pop("structured_value", "2"),
            "observed": extra.pop("observed", ["178 m2", "333.07 m2"]),
        }
        value.update(extra)
        return value

    def _call(self, disputes, answer, **kwargs):
        retry = kwargs.pop("retry", None)
        answers = [answer] if retry is None else [answer, retry]
        calls = []

        def complete(prompt):
            calls.append(prompt)
            return answers[min(len(calls) - 1, len(answers) - 1)]

        result = listing_review.resolve_disputes(
            "d", disputes, complete=complete, **kwargs)
        return result, calls

    def _resolution(self, field, fp, outcome, **extra):
        value = {"dispute_fingerprint": fp, "field": field, "outcome": outcome}
        value.update(extra)
        return {"resolutions": [value]}

    def test_a_size_conflict_is_corrected_from_the_original_document(self):
        dispute = self._dispute("size_m2")
        answer = self._resolution(
            "size_m2", "fp-size_m2", "corrected",
            supported_value=[178, 333.07],
            quote="INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2.",
            evidence={"document_id": "d1", "name": "brochure.pdf"},
            reason="the plan states interior and total built area",
            prose_action="regenerate",
        )
        result, calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        self.assertEqual(len(calls), 1)
        readings = db.get_active_fact_readings("d")
        self.assertEqual(readings["size_m2_min:development"]["value"], 178)
        self.assertEqual(readings["size_m2_max:development"]["value"], 333.07)
        # A correction never creates a listing approval at the normal version.
        self.assertIsNone(db.get_listing_review_decision(
            "d", result["input_hash"], listing_review.REVIEW_VERSION))
        stored = db.get_listing_dispute("d", "fp-size_m2")
        self.assertEqual(stored["status"], "corrected")
        self.assertEqual(stored["quote"],
                         "INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2.")
        payload = operations_service.build_mcp_generated_payload("d")
        self.assertEqual(payload["structured"]["size_m2_min"], 178)
        self.assertEqual(payload["structured"]["size_m2_max"], 333.07)

    def test_a_correction_already_committed_for_the_candidate_confirms_the_fact(self):
        dispute = self._dispute("size_m2")
        answer = self._resolution(
            "size_m2", "fp-size_m2", "corrected",
            supported_value=[178, 333.07],
            quote="INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2.",
            evidence={"document_id": "d1", "name": "brochure.pdf"},
            reason="the plan states interior and total built area",
            prose_action="regenerate",
        )
        with mock.patch.object(listing_review.db, "commit_review",
                               side_effect=db.ReviewConflict("exists")):
            result, _calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "confirmed")
        self.assertFalse(result["committed"])
        self.assertEqual(result["resolutions"][0]["outcome"], "confirmed")
        self.assertEqual(result["resolutions"][0]["prose_action"], "repair")

    def test_a_confirmed_fact_asks_for_prose_repair_and_is_reused(self):
        dispute = self._dispute("bathrooms", structured_value=2)
        answer = self._resolution(
            "bathrooms", "fp-bathrooms", "confirmed",
            quote="Bathrooms: 1 and 2.", evidence={"name": "brochure.pdf"},
            reason="the structured value stands; the copy is wrong",
            prose_action="repair",
        )
        first, calls = self._call([dispute], answer)
        self.assertEqual(first["status"], "confirmed")
        self.assertFalse(first["committed"])
        self.assertEqual(first["resolutions"][0]["prose_action"], "repair")
        self.assertEqual(db.get_active_fact_readings("d"), {})
        # Same candidate and manifest: reused without a model call, and the
        # prose action is preserved (a repair must not become a no-op).
        second, calls2 = self._call([dispute], answer)
        self.assertTrue(second["reused"])
        self.assertEqual(len(calls2), 0)
        self.assertEqual(second["resolutions"][0]["prose_action"], "repair")

    def test_the_dispute_prompt_treats_wording_disputes_as_confirmed_with_repair(self):
        prompt = listing_review._dispute_prompt(
            {"name": "D"}, [self._dispute("unit_types")], [],
            {"name": "D", "typed_facts": {}},
        )
        self.assertIn("A dispute about wording", prompt)
        self.assertIn("translation or language", prompt)
        self.assertIn("formatting", prompt)
        self.assertIn("emphasis", prompt)
        self.assertIn("presentation", prompt)
        self.assertIn("confirmed with prose_action repair", prompt)
        self.assertIn("Reserve unresolved for genuinely conflicting or absent evidence",
                      prompt)

    def test_a_wording_dispute_confirms_the_fact_and_asks_for_prose_repair(self):
        dispute = self._dispute("unit_types", structured_value="1 Bedroom")
        dispute["claim"] = ("the Spanish block still says 1, 2 & 3 Bedrooms in English "
                            "but the structured unit_types fact is correct")
        before = operations_service.build_mcp_generated_payload("d")["structured"]
        answer = self._resolution(
            "unit_types", "fp-unit_types", "confirmed",
            quote="Unit types: Studio, 1 Bedroom, 2 Bedroom.",
            evidence={"document_id": "d1", "name": "brochure.pdf"},
            reason="wording/language defect in the prose; the structured fact stands",
            prose_action="repair",
        )
        result, _calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "confirmed")
        resolution = result["resolutions"][0]
        self.assertEqual(resolution["outcome"], "confirmed")
        self.assertEqual(resolution["prose_action"], "repair")
        stored = db.get_listing_dispute("d", "fp-unit_types")
        self.assertEqual(stored["status"], "confirmed")
        self.assertEqual(stored["prose_action"], "repair")
        self.assertEqual(db.get_active_fact_readings("d"), {})
        self.assertEqual(
            operations_service.build_mcp_generated_payload("d")["structured"],
            before)

    def test_a_batch_does_not_withhold_a_first_attempt_because_another_was_retried(self):
        manifest = listing_review.source_manifest_hash("d")
        db.record_listing_dispute({
            "dev_slug": "d", "fingerprint": "fp-bathrooms",
            "field": "bathrooms", "block": "description_html",
            "claim": "bathrooms conflict", "status": "unresolved",
            "outcome": "unresolved", "reason": "the units disagree",
            "input_hash": "old-hash", "source_manifest_hash": manifest,
        })
        bathrooms = self._dispute("bathrooms", structured_value=2)
        bedrooms = self._dispute("bedrooms", structured_value=2)
        answer = {"resolutions": [
            {"dispute_fingerprint": "fp-bathrooms", "field": "bathrooms",
             "outcome": "unresolved", "reason": "the units disagree"},
            {"dispute_fingerprint": "fp-bedrooms", "field": "bedrooms",
             "outcome": "unresolved", "reason": "sources disagree"},
        ]}
        result, _calls = self._call([bathrooms, bedrooms], answer)
        by_fp = {item["dispute_fingerprint"]: item for item in result["resolutions"]}
        self.assertEqual(by_fp["fp-bathrooms"]["outcome"], "resolved_unknown")
        self.assertEqual(by_fp["fp-bedrooms"]["outcome"], "unresolved")
        self.assertEqual(db.get_listing_dispute("d", "fp-bedrooms")["attempts"], 1)
        self.assertEqual(result["status"], "unresolved")

    def test_reopen_budget_unknowns_dry_run_and_apply(self):
        def seed(fp, field, attempts, reason):
            for _ in range(attempts):
                db.record_listing_dispute({
                    "dev_slug": "d", "fingerprint": fp, "field": field,
                    "block": "description_html", "claim": f"{field} conflict",
                    "status": "resolved_unknown", "outcome": "resolved_unknown",
                    "reason": reason, "source_manifest_hash": "manifest-1",
                })
        seed("fp-budget-1", "bedrooms", 1,
             "adjudication budget exhausted; field withheld as unknown")
        seed("fp-budget-2", "bathrooms", 2,
             "adjudication budget exhausted; field withheld as unknown")
        seed("fp-other", "unit_types", 1,
             "adjudication ended unresolved; field withheld as unknown")

        dry = listing_review.reopen_budget_unknowns("d")
        self.assertEqual([item["fingerprint"] for item in dry], ["fp-budget-1"])
        self.assertEqual(dry[0]["status"], "superseded")
        self.assertEqual(db.get_listing_dispute("d", "fp-budget-1")["status"],
                         "resolved_unknown")

        applied = listing_review.reopen_budget_unknowns("d", apply=True)
        self.assertEqual([item["fingerprint"] for item in applied], ["fp-budget-1"])
        stored = db.get_listing_dispute("d", "fp-budget-1")
        self.assertEqual(stored["status"], "superseded")
        self.assertEqual(
            stored["reason"],
            "re-adjudicate: withheld by budget exhaustion before two attempts")
        self.assertEqual(stored["attempts"], 1)
        self.assertEqual(db.get_listing_dispute("d", "fp-budget-2")["status"],
                         "resolved_unknown")
        self.assertEqual(db.get_listing_dispute("d", "fp-other")["status"],
                         "resolved_unknown")
        self.assertEqual(listing_review.reopen_budget_unknowns("d"), [])
        self.assertEqual(
            [item["fingerprint"]
             for item in listing_review.reopen_budget_unknowns()],
            [])

    def test_a_claim_in_no_document_asks_for_evidence_without_a_model_call(self):
        dispute = self._dispute("garage_spaces", structured_value=2,
                                observed=["jacuzzi privado zzz"])
        dispute["claim"] = "jacuzzi privado zzz"
        result, calls = self._call([dispute], {"resolutions": []})
        self.assertEqual(result["status"], "needs_evidence")
        self.assertEqual(len(calls), 0)

    def test_a_protected_field_is_refused_without_a_write(self):
        dispute = self._dispute("currency", structured_value="USD",
                                observed=["MXN"])
        dispute["claim"] = "the advertised currency is USD not MXN"
        answer = self._resolution("currency", "fp-currency", "corrected",
                                  supported_value="MXN",
                                  quote="bathrooms 1 2", prose_action="regenerate")
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "refused")
        self.assertFalse(result["committed"])
        self.assertEqual(db.get_active_fact_readings("d"), {})

    def test_a_text_correction_changes_the_candidate_payload(self):
        dispute = self._dispute("unit_types", structured_value="1 Bedroom",
                                observed=["Studio", "2 Bedroom"])
        answer = self._resolution(
            "unit_types", "fp-unit_types", "corrected",
            supported_value="Studio, 1 Bedroom, 2 Bedroom",
            quote="Unit types: Studio, 1 Bedroom, 2 Bedroom.",
            evidence={"name": "brochure.pdf"},
            reason="the brochure lists studios and two-bedroom units too",
            prose_action="regenerate",
        )
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        payload = operations_service.build_mcp_generated_payload("d")
        self.assertEqual(payload["structured"]["unit_types"],
                         "Studio, 1 Bedroom, 2 Bedroom")
        self.assertEqual(
            payload["_structured_corrections"]["unit_types"]["quote"],
            "Unit types: Studio, 1 Bedroom, 2 Bedroom.")

    def test_an_unpaired_range_gets_one_repair_then_succeeds(self):
        dispute = self._dispute("size_m2")
        bad = self._resolution("size_m2", "fp-size_m2", "corrected",
                               supported_value=[178],
                               quote="INTERIOR 178 M2.",
                               evidence={"name": "brochure.pdf"})
        good = self._resolution(
            "size_m2", "fp-size_m2", "corrected",
            supported_value=[178, 333.07],
            quote="INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2.",
            evidence={"name": "brochure.pdf"}, prose_action="regenerate")
        result, calls = self._call([dispute], bad, retry=good)
        self.assertEqual(result["status"], "corrected")
        self.assertEqual(len(calls), 2)
        self.assertIn("rejected by the validator", calls[1])

    def test_a_value_missing_from_the_quote_is_not_corrected(self):
        dispute = self._dispute("size_m2")
        answer = self._resolution(
            "size_m2", "fp-size_m2", "corrected",
            supported_value=[150, 400],
            quote="INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2.",
            evidence={"name": "brochure.pdf"})
        first, calls = self._call([dispute], answer)
        # An invalid correction is unresolved on the first attempt; only the
        # retry turns it into an unknown fact that is withheld, not blocking.
        self.assertEqual(first["status"], "unresolved")
        self.assertEqual(first["resolutions"][0]["outcome"], "unresolved")
        self.assertEqual(first["attempts"], 1)
        self.assertFalse(first["committed"])
        self.assertEqual(db.get_active_fact_readings("d"), {})
        self.assertEqual(db.get_listing_dispute("d", "fp-size_m2")["status"],
                         "unresolved")
        self.assertEqual(db.get_listing_dispute("d", "fp-size_m2")["attempts"], 1)
        self.assertEqual(len(calls), 2)

        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "resolved_unknown")
        self.assertEqual(result["resolutions"][0]["outcome"], "resolved_unknown")
        self.assertEqual(result["attempts"], 2)
        self.assertFalse(result["committed"])
        self.assertEqual(db.get_active_fact_readings("d"), {})
        self.assertIsNone(db.open_listing_dispute("d"))
        stored = db.get_listing_dispute("d", "fp-size_m2")
        self.assertEqual(stored["status"], "resolved_unknown")
        self.assertEqual(stored["attempts"], 2)

    def test_the_attempt_budget_survives_repeated_runs(self):
        dispute = self._dispute("bathrooms", structured_value=2)
        dispute["claim"] = "bathrooms conflict"
        manifest = listing_review.source_manifest_hash("d")
        for _ in range(2):
            db.record_listing_dispute({
                "dev_slug": "d", "fingerprint": "fp-bathrooms",
                "field": "bathrooms", "block": "description_html",
                "claim": "bathrooms conflict", "status": "unresolved",
                "outcome": "unresolved", "reason": "the units disagree",
                "input_hash": "old-hash", "source_manifest_hash": manifest,
            })
        result, calls = self._call([dispute], {"resolutions": []})
        self.assertEqual(len(calls), 0)
        self.assertEqual(result["status"], "resolved_unknown")
        stored = db.get_listing_dispute("d", "fp-bathrooms")
        self.assertEqual(stored["attempts"], 2)
        self.assertEqual(stored["status"], "resolved_unknown")
        self.assertIsNone(db.open_listing_dispute("d"))
        self.assertEqual(db.get_active_fact_readings("d"), {})

    def test_exhausted_identity_dispute_still_blocks(self):
        dispute = self._dispute("currency", structured_value="USD")
        dispute["claim"] = "the advertised currency is USD not MXN"
        manifest = listing_review.source_manifest_hash("d")
        for _ in range(2):
            db.record_listing_dispute({
                "dev_slug": "d", "fingerprint": "fp-currency",
                "field": "currency", "block": "description_html",
                "claim": "the advertised currency is USD not MXN",
                "status": "unresolved", "outcome": "unresolved",
                "reason": "sources disagree", "input_hash": "old-hash",
                "source_manifest_hash": manifest,
            })
        result, calls = self._call([dispute], {"resolutions": []})
        self.assertEqual(len(calls), 0)
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(db.get_listing_dispute("d", "fp-currency")["status"],
                         "unresolved")
        self.assertIsNotNone(db.open_listing_dispute("d"))

    def test_dry_run_writes_nothing(self):
        dispute = self._dispute("size_m2")
        answer = self._resolution(
            "size_m2", "fp-size_m2", "corrected",
            supported_value=[178, 333.07],
            quote="INTERIOR 178 M2. SUPERFICIE TOTAL 333.07 M2.",
            evidence={"name": "brochure.pdf"})
        result, _ = self._call([dispute], answer, apply=False)
        self.assertEqual(result["status"], "corrected")
        self.assertFalse(result["committed"])
        self.assertEqual(db.get_active_fact_readings("d"), {})
        self.assertIsNone(db.get_listing_dispute("d", "fp-size_m2"))


    def test_needs_evidence_dispute_withholds_the_field_and_does_not_block(self):
        from mcp_server import wix_content, wix_translation

        dispute = self._dispute("bathrooms", structured_value=2)
        dispute["claim"] = "the sources do not state a bathroom count for every unit"
        answer = self._resolution(
            "bathrooms", "fp-bathrooms", "needs_evidence",
            reason="the availability table has no bathroom count",
            prose_action="withhold",
        )
        result, calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "needs_evidence")
        self.assertEqual(len(calls), 1)
        self.assertEqual(db.get_listing_dispute("d", "fp-bathrooms")["status"],
                         "needs_evidence")
        # needs_evidence means "unknown": it never blocks Wix dispatch.
        self.assertIsNone(db.open_listing_dispute("d"))

        payload = {
            "dev_slug": "d",
            "structured": {
                "property_type": "Condo", "subject_kind": "development",
                "bathrooms": 2, "unit_types": "1 Bedroom",
            },
            "development": {"property_type": "Condo"},
        }
        effective, removed = listing_review.apply_omissions(
            payload, {"decision": "approve", "fields": []})
        self.assertIn("bathrooms", removed)
        self.assertNotIn("bathrooms", effective["structured"])
        self.assertIn("bathrooms", effective["_review_omitted_fields"])
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Demo</p>", effective["structured"],
            include_financial=False, property_type="Condo",
        )
        self.assertIn("Bathrooms:</strong> N/A", specs)
        self.assertNotIn("Bathrooms:</strong> 2", specs)
        es_specs = wix_translation._spanish_specs_section(
            {"development_name": "D", "city": "Tulum",
             "listing_type": "Presale", "property_type": "Condo",
             "dev_slug": "d"},
            effective, None,
        )
        self.assertIn("Baños:</strong> N/D", es_specs)
        self.assertNotIn("Baños:</strong> 2", es_specs)

    def test_an_unresolved_attempt_is_recorded_then_becomes_unknown_on_retry(self):
        dispute = self._dispute("bathrooms", structured_value=2)
        dispute["claim"] = "bathrooms conflict"
        answer = self._resolution("bathrooms", "fp-bathrooms", "unresolved",
                                  reason="the units disagree")
        first, calls = self._call([dispute], answer)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first["status"], "unresolved")
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(first["resolutions"][0]["outcome"], "unresolved")
        stored = db.get_listing_dispute("d", "fp-bathrooms")
        self.assertEqual(stored["status"], "unresolved")
        self.assertEqual(stored["attempts"], 1)
        self.assertEqual(db.open_listing_dispute("d")["fingerprint"], "fp-bathrooms")

        second, calls2 = self._call([dispute], answer)
        self.assertEqual(len(calls2), 1)
        self.assertEqual(second["status"], "resolved_unknown")
        self.assertEqual(second["attempts"], 2)
        self.assertEqual(second["resolutions"][0]["outcome"], "resolved_unknown")
        stored = db.get_listing_dispute("d", "fp-bathrooms")
        self.assertEqual(stored["status"], "resolved_unknown")
        self.assertEqual(stored["attempts"], 2)
        self.assertIsNone(db.open_listing_dispute("d"))

    def test_an_unresolved_fact_dispute_is_withheld_and_does_not_block(self):
        from mcp_server import wix_content, wix_translation

        dispute = self._dispute("bathrooms", structured_value=2)
        dispute["claim"] = "bathrooms conflict"
        answer = self._resolution("bathrooms", "fp-bathrooms", "unresolved",
                                  reason="the units disagree")
        first, _ = self._call([dispute], answer)
        # The first attempt stays unresolved so the next round adjudicates it.
        self.assertEqual(first["status"], "unresolved")
        self.assertEqual(first["resolutions"][0]["outcome"], "unresolved")
        self.assertEqual(first["attempts"], 1)
        self.assertIsNotNone(db.open_listing_dispute("d"))
        self.assertEqual(db.get_listing_dispute("d", "fp-bathrooms")["status"],
                         "unresolved")
        self.assertEqual(db.get_listing_dispute("d", "fp-bathrooms")["attempts"], 1)

        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "resolved_unknown")
        self.assertEqual(result["resolutions"][0]["outcome"], "resolved_unknown")
        self.assertEqual(result["attempts"], 2)
        self.assertIsNone(db.open_listing_dispute("d"))
        stored = db.get_listing_dispute("d", "fp-bathrooms")
        self.assertEqual(stored["status"], "resolved_unknown")
        self.assertEqual(stored["attempts"], 2)
        effective, removed = listing_review.apply_omissions(
            {"dev_slug": "d", "structured": {
                "property_type": "Condo", "subject_kind": "development",
                "bathrooms": 2, "unit_types": "1 Bedroom",
            }},
            {"decision": "approve", "fields": []},
        )
        self.assertIn("bathrooms", removed)
        self.assertNotIn("bathrooms", effective["structured"])
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Demo</p>", effective["structured"],
            include_financial=False, property_type="Condo",
        )
        self.assertIn("Bathrooms:</strong> N/A", specs)
        es_specs = wix_translation._spanish_specs_section(
            {"development_name": "D", "city": "Tulum",
             "listing_type": "Presale", "property_type": "Condo",
             "dev_slug": "d"},
            effective, None,
        )
        self.assertIn("Baños:</strong> N/D", es_specs)

    def test_an_unresolved_identity_dispute_still_blocks_dispatch(self):
        dispute = self._dispute("currency", structured_value="USD",
                                observed=["MXN"])
        dispute["claim"] = "the advertised currency is USD not MXN"
        answer = self._resolution("currency", "fp-currency", "unresolved",
                                  reason="sources disagree")
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "refused")
        blocking = db.open_listing_dispute("d")
        self.assertIsNotNone(blocking)
        self.assertEqual(blocking["field"], "currency")

    def test_unresolved_unit_types_list_withholds_layout_and_spec_rows(self):
        from mcp_server import wix_content

        dispute = self._dispute("unit_types", structured_value="1 Bedroom",
                                observed=["Studio", "2 Bedroom"])
        dispute["claim"] = "unit type list conflict"
        answer = self._resolution("unit_types", "fp-unit_types", "unresolved",
                                  reason="typologies disagree")
        first, _ = self._call([dispute], answer)
        self.assertEqual(first["status"], "unresolved")
        self.assertEqual(first["attempts"], 1)
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "resolved_unknown")
        self.assertEqual(result["attempts"], 2)
        self.assertIn("unit_types", listing_review.withheld_dispute_fields("d"))
        effective, removed = listing_review.apply_omissions(
            {"dev_slug": "d", "structured": {
                "property_type": "Condo", "subject_kind": "development",
                "unit_types": "1 Bedroom", "bedrooms_min": 1, "bedrooms_max": 2,
            }},
            {"decision": "approve", "fields": []},
        )
        self.assertIn("unit_types", removed)
        self.assertNotIn("unit_types", effective["structured"])
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Demo</p>", effective["structured"],
            include_financial=False, property_type="Condo",
        )
        self.assertIn("Bedrooms:</strong> N/A", specs)
        self.assertNotIn("1 Bedroom", specs)

    def test_unresolved_amenities_list_is_withheld_from_the_payload(self):
        from mcp_server import wix_content

        dispute = self._dispute("amenities", structured_value=["pool", "gym"],
                                observed=["bowling"])
        dispute["claim"] = "the amenities list is not established"
        answer = self._resolution("amenities", "fp-amenities", "unresolved",
                                  reason="no amenity list in sources")
        first, _ = self._call([dispute], answer)
        self.assertEqual(first["status"], "unresolved")
        self.assertEqual(first["attempts"], 1)
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "resolved_unknown")
        self.assertEqual(result["attempts"], 2)
        effective, removed = listing_review.apply_omissions(
            {"dev_slug": "d", "structured": {
                "property_type": "Condo", "subject_kind": "development",
                "amenities": ["pool", "gym"],
            }},
            {"decision": "approve", "fields": []},
        )
        self.assertIn("amenities", removed)
        source = wix_content.legacy_source_payload(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15",
             "status": "Presale", "property_type": "Condo"},
            effective,
        )
        self.assertEqual(source["amenities_list"], [])

    def test_a_zone_dispute_corrects_the_display_neighbourhood_from_a_quote(self):
        from mcp_server import copy_review

        self.text_path.write_text(
            self.DOC_TEXT + " Colonia Gonzalo Guerrero, Playa del Carmen.",
            encoding="utf-8",
        )
        dispute = self._dispute("zone", structured_value="Centro",
                                observed=["Gonzalo Guerrero"])
        dispute["claim"] = "the copy names Gonzalo Guerrero, structured zone is Centro"
        answer = self._resolution(
            "zone", "fp-zone", "corrected",
            supported_value="Gonzalo Guerrero",
            quote="Colonia Gonzalo Guerrero, Playa del Carmen.",
            evidence={"name": "brochure.pdf"},
            reason="the source places the development in Gonzalo Guerrero",
            prose_action="regenerate",
        )
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        payload = operations_service.build_mcp_generated_payload("d")
        self.assertEqual(payload["development"]["zone"], "Gonzalo Guerrero")
        self.assertEqual(payload["structured"]["zone"], "Gonzalo Guerrero")
        self.assertTrue(copy_review._correction_reached_payload(
            payload["structured"], "zone", "Gonzalo Guerrero"))

    def test_a_text_correction_does_not_need_its_digits_in_the_quote(self):
        self.text_path.write_text(
            self.DOC_TEXT + " Typologies include studios, one and two bedrooms and penthouses.",
            encoding="utf-8",
        )
        dispute = self._dispute("unit_types", structured_value="1 Bedroom",
                                observed=["Studio", "2 Bedroom", "Penthouses"])
        dispute["claim"] = "unit types omit penthouses"
        answer = self._resolution(
            "unit_types", "fp-unit_types", "corrected",
            supported_value="Studio, 1 Bedroom, 2 Bedrooms, Suite, Penthouses",
            quote="Typologies include studios, one and two bedrooms and penthouses.",
            evidence={"name": "brochure.pdf"},
            reason="the typologies include penthouses",
            prose_action="regenerate",
        )
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        payload = operations_service.build_mcp_generated_payload("d")
        self.assertEqual(payload["structured"]["unit_types"],
                         "Studio, 1 Bedroom, 2 Bedrooms, Suite, Penthouses")


class DisputeCountRangeTest(DisputeResolutionTest):
    """A count that differs per layout is settled as bounds, not one unit's count."""

    def test_bathrooms_range_is_a_structured_correction_and_reaches_the_gate(self):
        from mcp_server import copy_review, wix_content

        dispute = self._dispute("bathrooms", structured_value=1,
                                observed=["1 bath", "2 baths"])
        answer = self._resolution(
            "bathrooms", "fp-bathrooms", "corrected",
            supported_value=[1, 2],
            quote="Bathrooms: 1 and 2.", evidence={"name": "brochure.pdf"},
            reason="1-bedroom suites have 1 bath; the 2-bedroom suite has 2",
            prose_action="regenerate",
        )
        result, _ = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        self.assertEqual(db.get_active_fact_readings("d"), {})
        payload = operations_service.build_mcp_generated_payload("d")
        structured = payload["structured"]
        self.assertEqual(structured["bathrooms_min"], 1.0)
        self.assertEqual(structured["bathrooms_max"], 2.0)
        self.assertEqual(copy_review._structured_facts(payload)["bathrooms"], (1.0, 2.0))
        specs = wix_content.ensure_property_fact_bullets(
            "<p>Demo</p>", structured, include_financial=False)
        self.assertIn("Bathrooms", specs)
        self.assertIn("1 - 2", specs)

    def test_the_dispute_prompt_states_the_range_rule(self):
        prompt = listing_review._dispute_prompt(
            {"name": "D"},
            [self._dispute("bathrooms", structured_value=[1, 1])],
            [], {"name": "D", "typed_facts": {}},
        )
        self.assertIn("describe the WHOLE development", prompt)
        self.assertIn("different values for different unit types", prompt)
        self.assertIn("is NOT a conflict", prompt)
        self.assertIn("answer corrected with the min-max range", prompt)
        self.assertIn("a quote for each bound", prompt)
        self.assertIn("same unit or typology given contradictory values", prompt)
        self.assertIn("never answer unresolved merely because layouts differ", prompt)

    def test_bathrooms_range_with_two_quotes_is_corrected_and_not_withheld(self):
        extra = (" One-bedroom suite: 1 full bathroom."
                 " Two-bedroom suite: 2 full bathrooms.")
        self.text_path.write_text(self.DOC_TEXT + extra, encoding="utf-8")
        dispute = self._dispute("bathrooms", structured_value=[1, 1],
                                observed=["1 bath", "2 baths"])
        answer = self._resolution(
            "bathrooms", "fp-bathrooms", "corrected",
            supported_value=[1, 2],
            quotes=[
                {"quote": "One-bedroom suite: 1 full bathroom.",
                 "evidence": {"document_id": "d1", "name": "brochure.pdf"}},
                {"quote": "Two-bedroom suite: 2 full bathrooms.",
                 "evidence": {"document_id": "d1", "name": "brochure.pdf"}},
            ],
            evidence={"document_id": "d1", "name": "brochure.pdf"},
            reason="one-bedroom suites have 1 bath and the two-bedroom has 2",
            prose_action="regenerate",
        )
        result, calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        self.assertEqual(len(calls), 1)
        resolution = result["resolutions"][0]
        self.assertEqual(resolution["outcome"], "corrected")
        self.assertEqual(len(resolution["quotes"]), 2)
        self.assertNotIn("bathrooms", listing_review.withheld_dispute_fields("d"))
        payload = operations_service.build_mcp_generated_payload("d")
        structured = payload["structured"]
        self.assertEqual(structured["bathrooms_min"], 1.0)
        self.assertEqual(structured["bathrooms_max"], 2.0)
        stored = db.get_listing_dispute("d", "fp-bathrooms")
        self.assertEqual(stored["status"], "corrected")
        self.assertEqual(stored["supported_value"], [1, 2])
        self.assertEqual(len(stored["evidence"]["quotes"]), 2)

    def test_a_range_with_two_quotes_commits_each_bound_with_its_own_quote(self):
        extra = " Unit A interior 40 m2. Unit B interior 98 m2."
        self.text_path.write_text(self.DOC_TEXT + extra, encoding="utf-8")
        dispute = self._dispute("size_m2", structured_value=[40, 40],
                                observed=["40 m2", "98 m2"])
        answer = self._resolution(
            "size_m2", "fp-size_m2", "corrected",
            supported_value=[40, 98],
            quotes=[
                {"quote": "Unit A interior 40 m2.",
                 "evidence": {"document_id": "d1", "name": "brochure.pdf"}},
                {"quote": "Unit B interior 98 m2.",
                 "evidence": {"document_id": "d1", "name": "brochure.pdf"}},
            ],
            evidence={"document_id": "d1", "name": "brochure.pdf"},
            reason="the smaller unit is 40 m2 and the larger unit is 98 m2",
            prose_action="regenerate",
        )
        result, _calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "corrected")
        self.assertTrue(result["committed"])
        readings = db.get_active_fact_readings("d")
        self.assertEqual(readings["size_m2_min:development"]["value"], 40)
        self.assertEqual(readings["size_m2_min:development"]["source_quote"],
                         "Unit A interior 40 m2.")
        self.assertEqual(readings["size_m2_max:development"]["value"], 98)
        self.assertEqual(readings["size_m2_max:development"]["source_quote"],
                         "Unit B interior 98 m2.")

    def test_same_typology_contradiction_may_stay_unresolved(self):
        dispute = self._dispute("bathrooms", structured_value=[1, 1],
                                observed=["1 bath", "2 baths"])
        answer = self._resolution(
            "bathrooms", "fp-bathrooms", "unresolved",
            reason=("the same one-bedroom suite is stated with one bathroom in one "
                    "document and two bathrooms in another"),
            prose_action="withhold",
        )
        result, _calls = self._call([dispute], answer)
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["resolutions"][0]["outcome"], "unresolved")
        self.assertFalse(result["committed"])
        stored = db.get_listing_dispute("d", "fp-bathrooms")
        self.assertEqual(stored["status"], "unresolved")
        self.assertEqual(stored["attempts"], 1)
