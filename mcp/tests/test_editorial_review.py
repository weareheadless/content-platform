# -*- coding: utf-8 -*-
"""The isolated editorial benchmark: contracts, fixtures and fail-closed paths.

Every test uses synthetic frozen revisions and injected sources. No catalog, no
network, no model and no report path inside the repository. The fixtures are the
small labelled benchmark: a clean listing that must pass, and the defects the
production plan names — wrong subject, a photo caption used as evidence, area
ambiguity, a verified override, an approved omission, reduced coverage, invented
visual evidence, malformed output and a repair that never lands.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from mcp_server import editorial_review as er

SOURCE_TEXT = (
    "Fixture G01 is a 1-bedroom condo in Region 15, Tulum. "
    "Interior area: 68 m2. The terrace is 12 m2. Price: MXN 2,600,000. "
    "Lot area: 84 m2. Amenities: pool and gym. "
    "Developer: Constructora Ejemplo, founded in 2005."
)
SOURCE_ID = "doc-1"
SOURCE_NAME = "fixture-specs.pdf"
SOURCE_MD5 = "frozen-md5-1"


def make_entry(*, slug="fixture-g01", name="Fixture G01", omitted=None,
               overrides=None, areas=None, conflicts=None, revision=9001,
               gallery_captions=None):
    if omitted is None:
        omitted = ["lot_area_m2_max"]
    captions = gallery_captions or [
        "Furnished living room in a model unit",
        "Bedroom with a queen bed",
        "Terrace with outdoor seating",
        "Pool and gym area",
        "Bathroom with a walk-in shower",
    ]
    payload = {
        "_review_omitted_fields": list(omitted),
        "_source_manifest": [{
            "drive_file_id": SOURCE_ID,
            "drive_name": SOURCE_NAME,
            "doc_type": "technical_specs",
            "md5": SOURCE_MD5,
            "modified_time": "2026-04-14T23:06:58.000Z",
            "publicly_shareable": 1,
            "size_bytes": 1234,
        }],
        "development": {
            "name": name,
            "unit_code": "G01",
            "parent_slug": "fixture",
            "subject_kind": "unit",
            "location": "Tulum",
            "zone": "Region 15",
            "property_type": "Condo",
            "listing_type": "Presale",
            "summary": "A one-bedroom unit at Fixture Residences.",
            "developer": "Constructora Ejemplo",
        },
        "structured": {
            "description": (
                f"{name} is a one-bedroom condo in Region 15, Tulum, with a "
                "68 m2 interior and a 12 m2 terrace."
            ),
            "currency": "MXN",
            "price": 2600000,
            "price_range": "MXN 2,600,000",
            "size_m2_min": 68.0,
            "size_m2_max": 68.0,
            "lot_area_m2_max": 84.0,
            "bedrooms_min": 1,
            "bedrooms_max": 1,
            "bathrooms": 1,
            "manual_fact_overrides": overrides or {},
        },
        "typed_facts": {
            "areas": areas if areas is not None else [{
                "kind": "interior", "min": 68.0, "max": 68.0, "unit": "m2",
                "scope": "development", "observed_at": "2026-04-14",
            }],
            "conflicts": conflicts or [],
            "area_issues": [],
        },
        "gallery": [
            {"name": f"IMG_{index + 1}.jpg", "caption": caption,
             "category": "interior" if index < 2 else "amenity",
             "url": f"https://example.invalid/{index + 1}.webp"}
            for index, caption in enumerate(captions)
        ],
        "documents": {"primary": [], "secondary": [], "other": []},
    }
    return {
        "slug": slug,
        "revision": revision,
        "decision": "approve_with_omissions",
        "omitted": list(omitted),
        "payload": payload,
    }


def make_sources(text=SOURCE_TEXT, *, md5=SOURCE_MD5, extra=None):
    sources = [{
        "document_id": SOURCE_ID,
        "name": SOURCE_NAME,
        "type": "technical_specs",
        "text": text,
        "md5": md5,
    }]
    sources.extend(extra or [])
    return sources


def make_inspections(count=5):
    return {
        f"IMG_{index + 1}.jpg": {
            "asset_sha256": hashlib.sha256(f"image-{index}".encode()).hexdigest(),
            "observation": "A furnished room photographed in daylight.",
            "inspected_at": "2026-12-01T00:00:00+00:00",
        }
        for index in range(count)
    }


def make_readings(*, subject_slug="fixture-g01", subject_name="Fixture G01",
                  evidence=None, facts=None, areas=None, ambiguities=None,
                  conflicts=None, developer=None, excerpts_reviewed=None,
                  gaps=None, assessment="ready"):
    return {
        "subject": {"slug": subject_slug, "name": subject_name},
        "assessment": assessment,
        "evidence": evidence if evidence is not None else default_evidence(),
        "facts": facts if facts is not None else default_facts(),
        "areas": areas if areas is not None else [{
            "kind": "interior", "min": 68, "max": 68, "unit": "m2",
            "scope": "unit", "evidence_ids": ["E1"], "status": "supported",
        }],
        "ambiguities": ambiguities or [],
        "conflicts": conflicts or [],
        "developer": developer if developer is not None else {
            "name": "Constructora Ejemplo", "evidence_ids": ["E3"],
        },
        "coverage": {
            "excerpts_reviewed": excerpts_reviewed if excerpts_reviewed is not None
            else ["S1"],
            "gaps": gaps or [],
        },
    }


def default_evidence():
    return [
        {"id": "E1", "kind": "document_text", "source_id": SOURCE_ID,
         "quote": "Interior area: 68 m2", "subject": "Fixture G01",
         "subject_scope": "listing", "note": None},
        {"id": "E2", "kind": "document_text", "source_id": SOURCE_ID,
         "quote": "The terrace is 12 m2", "subject": "Fixture G01",
         "subject_scope": "listing", "note": None},
        {"id": "E3", "kind": "document_text", "source_id": SOURCE_ID,
         "quote": "Developer: Constructora Ejemplo, founded in 2005.",
         "subject": "Constructora Ejemplo", "subject_scope": "developer",
         "note": "developer profile passage"},
        {"id": "E4", "kind": "document_text", "source_id": SOURCE_ID,
         "quote": "Price: MXN 2,600,000", "subject": "Fixture G01",
         "subject_scope": "listing", "note": None},
        {"id": "E5", "kind": "document_text", "source_id": SOURCE_ID,
         "quote": "Fixture G01 is a 1-bedroom condo in Region 15, Tulum.",
         "subject": "Fixture G01", "subject_scope": "listing", "note": None},
    ]


def default_facts():
    return [
        {"field": "bedrooms", "value": 1, "unit": None, "scope": "unit",
         "status": "supported", "evidence_ids": ["E5"], "note": None},
        {"field": "size_m2", "value": 68, "unit": "m2", "scope": "unit",
         "status": "supported", "evidence_ids": ["E1"], "note": None},
        {"field": "terrace_m2", "value": 12, "unit": "m2", "scope": "unit",
         "status": "supported", "evidence_ids": ["E2"], "note": None},
        {"field": "price", "value": 2600000, "unit": "MXN", "scope": "unit",
         "status": "supported", "evidence_ids": ["E4"], "note": None},
    ]


OVERVIEW_TEXT = (
    "Fixture G01 is a one-bedroom condo in Tulum with 68 m2 of interior living "
    "space. The home includes a 12 m2 terrace, and a pool and gym are available "
    "to residents. The asking price is MXN 2,600,000. The layout is efficient "
    "and the setting is quiet."
)


def make_proposal(*, overview_text=OVERVIEW_TEXT, subject_slug="fixture-g01",
                  subject_name="Fixture G01", structured_facts=None,
                  dispositions=None, omissions=None, media=None,
                  developer=None):
    claims = [
        {"id": "C1", "field": "size_m2",
         "text": "68 m2 of interior living space",
         "source_id": SOURCE_ID, "quote": "Interior area: 68 m2",
         "evidence_ids": ["E1"]},
        {"id": "C2", "field": "terrace_m2", "text": "12 m2 terrace",
         "source_id": SOURCE_ID, "quote": "The terrace is 12 m2",
         "evidence_ids": ["E2"]},
        {"id": "C3", "field": "price",
         "text": "asking price is MXN 2,600,000",
         "source_id": SOURCE_ID, "quote": "Price: MXN 2,600,000",
         "evidence_ids": ["E4"]},
    ]
    return {
        "subject": {"slug": subject_slug, "name": subject_name},
        "overview": {"complete": True, "text": overview_text, "claims": claims},
        "developer_profile": developer if developer is not None else {
            "name": "Constructora Ejemplo",
            "text": "Constructora Ejemplo is the verified developer behind the project.",
            "claims": [{
                "text": "Constructora Ejemplo",
                "source_id": SOURCE_ID,
                "quote": "Developer: Constructora Ejemplo, founded in 2005.",
                "evidence_ids": ["E3"],
            }],
        },
        "structured_facts": structured_facts if structured_facts is not None else [
            {"field": "bedrooms", "value": 1, "unit": None,
             "source_id": SOURCE_ID,
             "quote": "Fixture G01 is a 1-bedroom condo in Region 15, Tulum.",
             "evidence_ids": ["E5"]},
            {"field": "size_m2", "value": 68, "unit": "m2",
             "source_id": SOURCE_ID, "quote": "Interior area: 68 m2",
             "evidence_ids": ["E1"]},
            {"field": "terrace_m2", "value": 12, "unit": "m2",
             "source_id": SOURCE_ID, "quote": "The terrace is 12 m2",
             "evidence_ids": ["E2"]},
            {"field": "price", "value": 2600000, "unit": "MXN",
             "source_id": SOURCE_ID, "quote": "Price: MXN 2,600,000",
             "evidence_ids": ["E4"]},
        ],
        "fact_dispositions": dispositions if dispositions is not None else [
            {"field": "bedrooms", "action": "stated", "reason": None},
            {"field": "size_m2", "action": "stated", "reason": None},
            {"field": "terrace_m2", "action": "stated", "reason": None},
            {"field": "price", "action": "stated", "reason": None},
        ],
        "omissions": omissions if omissions is not None else [
            {"field": "lot_area_m2_max", "reason": "not part of the approved listing"},
        ],
        "media": media if media is not None else [
            {"evidence_id": f"M{index + 1}", "caption": caption,
             "caption_source": "source_caption", "visual_claims": [],
             "inspection_id": None}
            for index, caption in enumerate([
                "Furnished living room in a model unit",
                "Bedroom with a queen bed",
                "Terrace with outdoor seating",
                "Pool and gym area",
                "Bathroom with a walk-in shower",
            ])
        ],
    }


def make_review(*, decision="approve", findings=None, requested=None,
                reason="The proposal is supported by the cited evidence.",
                gaps=None):
    return {
        "decision": decision,
        "findings": findings or [],
        "requested_evidence": requested or [],
        "coverage": {"excerpts_reviewed": ["S1"], "gaps": gaps or []},
        "reason": reason,
    }


def make_finding(**overrides):
    finding = {
        "id": "D1",
        "stage": "writing",
        "code": "unsupported_claim",
        "location": "overview",
        "field": "size_m2",
        "detail": "The overview states a size that the cited passage does not establish.",
        "evidence_ids": ["E1"],
        "quote": "Interior area: 68 m2",
        "action": "revise",
        "required_fix": "State the interior size only with the passage that names it as interior.",
    }
    finding.update(overrides)
    return finding


class FakeCompletion:
    """A scripted model: one queue per role, last answer repeats."""

    def __init__(self, *, interpretation, writing, editor):
        self.queues = {
            "interpretation": list(interpretation),
            "writing": list(writing),
            "editor": list(editor),
        }
        self.calls = []

    @staticmethod
    def _stage(prompt):
        if prompt.startswith("You are the interpreter"):
            return "interpretation"
        if prompt.startswith("You write the complete public listing"):
            return "writing"
        if prompt.startswith("You are an independent real estate editor"):
            return "editor"
        raise AssertionError(f"unrecognised prompt: {prompt[:80]!r}")

    def __call__(self, prompt):
        stage = self._stage(prompt)
        self.calls.append({"stage": stage, "prompt": prompt})
        queue = self.queues[stage]
        assert queue, f"no scripted response left for {stage}"
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, dict) and not (
                set(answer) <= {"text", "model", "provider", "finish_reason", "usage"}):
            return json.dumps(answer)
        return answer

    def stages(self):
        return [call["stage"] for call in self.calls]

    def prompt_for(self, stage, index=0):
        matching = [call["prompt"] for call in self.calls if call["stage"] == stage]
        return matching[index]


def bundle_for(entry=None, *, sources=None, inspections=None):
    return er.collect_evidence(entry or make_entry(),
                               sources=sources if sources is not None
                               else make_sources(),
                               inspections=inspections)


class PromptTest(unittest.TestCase):
    def test_prompts_format_and_carry_exact_inputs(self):
        bundle = bundle_for(inspections=make_inspections())
        readings = make_readings()
        proposal = make_proposal()
        interpreter = er.interpreter_prompt(bundle)
        writer = er.writer_prompt(bundle, readings)
        editor = er.editor_prompt(bundle, readings, proposal)
        for prompt in (interpreter, writer, editor):
            self.assertIn(SOURCE_TEXT.split(".")[0], prompt)
            self.assertNotIn("{{", prompt)
        self.assertIn("S1", interpreter)
        self.assertIn(bundle["excerpts"][0]["sha256"][:16], interpreter)
        self.assertNotIn(OVERVIEW_TEXT, interpreter)
        self.assertIn("Interior area: 68 m2", writer)
        self.assertIn(OVERVIEW_TEXT, editor)
        self.assertIn("Constructora Ejemplo is the verified developer", editor)
        self.assertIn("Fixture G01 is a 1-bedroom condo", editor)


class CoverageTest(unittest.TestCase):
    def test_excerpt_text_hash_and_identity_are_audited(self):
        bundle = bundle_for(inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "complete")
        self.assertTrue(bundle["coverage"]["identity_complete"])
        excerpt = bundle["excerpts"][0]
        self.assertEqual(excerpt["text"], " ".join(SOURCE_TEXT.split()))
        self.assertEqual(excerpt["sha256"],
                         hashlib.sha256(excerpt["text"].encode()).hexdigest())
        self.assertEqual(excerpt["chars_total"], len(" ".join(SOURCE_TEXT.split())))
        self.assertFalse(excerpt["truncated"])
        self.assertEqual(excerpt["identity_status"], "verified")
        self.assertEqual(bundle["frozen_revision"], 9001)
        self.assertEqual(bundle["frozen_omitted"], ["lot_area_m2_max"])

    def test_changed_source_is_stale_and_missing_source_is_reported(self):
        bundle = bundle_for(sources=make_sources(md5="different-md5"),
                            inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "stale")
        self.assertEqual(len(bundle["coverage"]["changed"]), 1)
        self.assertFalse(bundle["coverage"]["identity_complete"])
        self.assertEqual(bundle["excerpts"][0]["identity_status"], "changed")

        entry = make_entry()
        entry["payload"]["_source_manifest"].append({
            "drive_file_id": "doc-missing", "drive_name": "gone.pdf",
            "doc_type": "brochure", "md5": "x", "publicly_shareable": 1,
        })
        bundle = bundle_for(entry, sources=make_sources(),
                            inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "stale")
        self.assertEqual([item["document_id"]
                          for item in bundle["coverage"]["missing"]],
                         ["doc-missing"])

    def test_an_unverifiable_identity_is_not_complete_coverage(self):
        sources = make_sources()
        sources[0]["md5"] = None
        bundle = bundle_for(sources=sources, inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "reduced")
        self.assertFalse(bundle["coverage"]["identity_complete"])
        self.assertEqual(len(bundle["coverage"]["unverifiable"]), 1)

    def test_truncated_and_unlisted_sources_reduce_coverage(self):
        long_text = SOURCE_TEXT + " " + ("Additional detail without figures. " * 300)
        bundle = bundle_for(sources=make_sources(text=long_text),
                            inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "reduced")
        self.assertTrue(bundle["excerpts"][0]["truncated"])
        self.assertIn("[...]", bundle["excerpts"][0]["text"])
        self.assertEqual(bundle["coverage"]["truncated"], ["doc-1"])

        extra = {"document_id": "doc-2", "name": "new.pdf", "type": "brochure",
                 "text": "A newly added brochure.", "md5": "new"}
        bundle = bundle_for(sources=make_sources(extra=[extra]),
                            inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "reduced")
        self.assertEqual(bundle["coverage"]["unlisted"], ["doc-2"])

    def test_no_readable_text_is_not_a_clean_packet(self):
        bundle = bundle_for(sources=[], inspections=make_inspections())
        self.assertEqual(bundle["coverage"]["status"], "stale")
        self.assertEqual(bundle["excerpts"], [])
        self.assertEqual([item["document_id"]
                          for item in bundle["coverage"]["missing"]], ["doc-1"])


class HappyPathTest(unittest.TestCase):
    def test_clean_listing_passes_after_exactly_three_role_calls(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "passed", result["errors"])
        self.assertEqual(result["decision"], "approve")
        self.assertEqual(completion.stages(),
                         ["interpretation", "writing", "editor"])
        self.assertEqual(result["deterministic_findings"], [])
        self.assertEqual(len(result["calls"]), 3)
        versions = {call["prompt_version"] for call in result["calls"]}
        self.assertEqual(versions, {er.INTERPRETER_PROMPT_VERSION,
                                    er.WRITER_PROMPT_VERSION,
                                    er.EDITOR_PROMPT_VERSION})
        self.assertEqual(len({call["prompt_sha256"] for call in result["calls"]}), 3)
        editor_prompt = completion.prompt_for("editor")
        self.assertIn(OVERVIEW_TEXT, editor_prompt)
        self.assertIn("Interior area: 68 m2", editor_prompt)
        self.assertIn("Fixture G01 is a 1-bedroom condo", editor_prompt)
        self.assertEqual(result["model"], er.MODEL_ID)

    def test_repair_of_one_malformed_answer_succeeds(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=["this is not json", make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "passed", result["errors"])
        self.assertEqual(completion.stages(),
                         ["interpretation", "writing", "writing", "editor"])
        self.assertFalse(result["calls"][1]["repair"])
        self.assertTrue(result["calls"][2]["repair"])
        self.assertEqual(result["calls"][2]["prior_errors"],
                         ["the answer is not a JSON object"])


class WrongSubjectTest(unittest.TestCase):
    def test_fabricated_quote_is_rejected_even_when_plausible(self):
        evidence = default_evidence()
        evidence[0] = dict(evidence[0], quote="Interior area: 70 m2")
        completion = FakeCompletion(
            interpretation=[make_readings(evidence=evidence)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "interpretation")
        self.assertTrue(any("does not occur in the shown excerpt" in error
                            for error in result["errors"]))

    def test_every_recorded_conflict_must_be_addressed(self):
        entry = make_entry(conflicts=[{
            "field": "price", "status": "unresolved",
            "observations": [
                {"value": 2600000, "source_document": "specs.pdf"},
                {"value": 2900000, "source_document": "price list.pdf"},
            ],
        }])
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            entry, sources=make_sources(), inspections=make_inspections(),
            complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "interpretation")
        self.assertTrue(any("SIG-CONFLICT-price" in error
                            or "recorded conflict" in error
                            for error in result["errors"]))
    def test_interpreter_speaking_about_another_subject_fails_closed(self):
        completion = FakeCompletion(interpretation=[make_readings(
            subject_slug="other-unit", subject_name="Other Unit")],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "interpretation")
        self.assertTrue(any("is not the listing subject" in error
                            for error in result["errors"]))
        self.assertEqual(completion.stages(),
                         ["interpretation", "interpretation"])
        self.assertTrue(result["calls"][1]["repair"])

    def test_real_quote_about_another_unit_cannot_support_a_fact(self):
        evidence = default_evidence()
        evidence.append({
            "id": "E6", "kind": "document_text", "source_id": SOURCE_ID,
            "quote": "Deposit: MXN 30,000 for reservation of unit 7.",
            "subject": "Unit 7 reservation", "subject_scope": "other",
            "note": "a different unit's deposit, not this listing",
        })
        facts = default_facts() + [{
            "field": "deposit", "value": 30000, "unit": "MXN", "scope": "unit",
            "status": "supported", "evidence_ids": ["E6"], "note": None,
        }]
        completion = FakeCompletion(
            interpretation=[make_readings(evidence=evidence, facts=facts)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("not this listing" in error for error in result["errors"]))

    def test_identity_currency_cannot_be_rewritten_as_a_settled_fact(self):
        facts = default_facts() + [{
            "field": "structured.currency", "value": "USD", "unit": None,
            "scope": "unit", "status": "supported",
            "evidence_ids": ["E4"], "note": None,
        }]
        completion = FakeCompletion(
            interpretation=[make_readings(facts=facts)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("identity/classification" in error
                            for error in result["errors"]))


class PhotoCaptionTest(unittest.TestCase):
    def test_a_caption_cannot_prove_a_property_fact(self):
        evidence = default_evidence() + [{
            "id": "E6", "kind": "caption", "source_id": "M1",
            "quote": "Furnished living room in a model unit",
            "subject": "Fixture G01", "subject_scope": "listing", "note": None,
        }]
        facts = default_facts() + [{
            "field": "furnishing", "value": "furnished", "unit": None,
            "scope": "unit", "status": "supported", "evidence_ids": ["E6"],
            "note": None,
        }]
        completion = FakeCompletion(
            interpretation=[make_readings(evidence=evidence, facts=facts)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "interpretation")
        self.assertTrue(any("caption, not property evidence" in error
                            for error in result["errors"]))


class AreaAmbiguityTest(unittest.TestCase):
    def ambiguous_entry(self):
        return make_entry(areas=[
            {"kind": "interior", "min": 68, "max": 68, "unit": "m2",
             "scope": "unit", "observed_at": "2026-04-14"},
            {"kind": "lot", "min": 68, "max": 68, "unit": "m2",
             "scope": "development", "observed_at": "2026-04-14"},
        ])

    def test_interpreter_must_record_the_bundle_signal(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            self.ambiguous_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "interpretation")
        self.assertTrue(any("SIG-AREA" in error for error in result["errors"]))

    def test_unresolved_area_meaning_cannot_be_published_as_one_fact(self):
        ambiguity = [{
            "id": "A1", "signal_id": "SIG-AREA", "topic": "area_scope",
            "detail": "68 m2 is recorded as both interior and lot area.",
            "affected_fields": ["size_m2"], "resolution": "unresolved",
        }]
        completion = FakeCompletion(
            interpretation=[make_readings(ambiguities=ambiguity)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            self.ambiguous_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "writing")
        self.assertTrue(any("cannot be published as a single fact" in error
                            for error in result["errors"]))

    def test_qualified_area_meaning_requires_the_qualifier(self):
        ambiguity = [{
            "id": "A1", "signal_id": "SIG-AREA", "topic": "area_scope",
            "detail": "68 m2 is recorded as both interior and lot area.",
            "affected_fields": ["size_m2"], "resolution": "qualify",
        }]
        completion = FakeCompletion(
            interpretation=[make_readings(ambiguities=ambiguity)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            self.ambiguous_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "writing")
        self.assertTrue(any("recorded qualification" in error
                            for error in result["errors"]))

        qualified = make_proposal()
        for fact in qualified["structured_facts"]:
            if fact["field"] == "size_m2":
                fact["qualification"] = "interior area, not the lot"
        completion = FakeCompletion(
            interpretation=[make_readings(ambiguities=ambiguity)],
            writing=[qualified], editor=[make_review()])
        result = er.run_benchmark_entry(
            self.ambiguous_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "passed", result["errors"])


class DeveloperAttributionTest(unittest.TestCase):
    def test_a_developer_profile_needs_an_interpreter_attribution(self):
        completion = FakeCompletion(
            interpretation=[make_readings(
                developer={"name": None, "evidence_ids": []})],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "writing")
        self.assertTrue(any("do not invent one" in error
                            for error in result["errors"]))

    def test_property_evidence_cannot_attribute_a_developer(self):
        proposal = make_proposal()
        proposal["developer_profile"]["claims"][0]["evidence_ids"] = ["E1"]
        proposal["developer_profile"]["claims"][0]["quote"] = "Interior area: 68 m2"
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[proposal], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("is not developer evidence" in error
                            for error in result["errors"]))


class OverridesAndOmissionsTest(unittest.TestCase):
    def test_writer_cannot_ignore_a_verified_override(self):
        entry = make_entry(overrides={
            "price": {"value": 2600000, "source_label": "operator sheet",
                      "source_quote": "MXN 2,600,000", "actor": "operator"},
        })
        facts = [dict(item) for item in default_facts()]
        for item in facts:
            if item["field"] == "price":
                item["value"] = 2900000
                item["status"] = "supported"
        completion = FakeCompletion(
            interpretation=[make_readings(facts=facts)],
            writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            entry, sources=make_sources(), inspections=make_inspections(),
            complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("verified override" in error for error in result["errors"]))

    def test_approved_omission_must_be_carried_forward(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal(omissions=[])],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "writing")
        self.assertTrue(any("approved omission" in error for error in result["errors"]))

    def test_omitted_value_cannot_reappear_in_the_overview(self):
        text = OVERVIEW_TEXT.replace(
            "The layout is efficient",
            "The 84 m2 lot is included. The layout is efficient")
        proposal = make_proposal(overview_text=text)
        proposal["overview"]["claims"].append({
            "id": "C4", "field": "lot_area_m2_max", "text": "The 84 m2 lot is included",
            "source_id": SOURCE_ID, "quote": "Lot area: 84 m2", "evidence_ids": ["E6"],
        })
        readings = make_readings(evidence=default_evidence() + [{
            "id": "E6", "kind": "document_text", "source_id": SOURCE_ID,
            "quote": "Lot area: 84 m2", "subject": "Fixture G01",
            "subject_scope": "listing", "note": None,
        }])
        completion = FakeCompletion(interpretation=[readings],
                                    writing=[proposal], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("approved omitted value" in error
                            for error in result["errors"]))


class CoverageAndVisualTest(unittest.TestCase):
    def test_editor_cannot_approve_a_reduced_input(self):
        long_text = SOURCE_TEXT + " " + ("Additional detail without figures. " * 300)
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(text=long_text),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "editor")
        self.assertTrue(any("reduced input" in error for error in result["errors"]))
        self.assertEqual(result["coverage"]["status"], "reduced")

    def test_editor_cannot_approve_without_inspected_images(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(), inspections=None,
            complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("five inspected suitable images" in error
                            for error in result["errors"]))
        self.assertFalse(result["media_coverage"]["satisfied"])

    def test_writer_cannot_describe_an_uninspected_image(self):
        proposal = make_proposal()
        proposal["media"][0]["visual_claims"] = ["A bright living room"]
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[proposal], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(), inspections=None,
            complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "writing")
        self.assertTrue(any("no rendered asset was inspected" in error
                            for error in result["errors"]))

    def test_a_missing_caption_blocks_the_pass(self):
        completion = FakeCompletion(
            interpretation=[make_readings()],
            writing=[make_proposal(media=[])],
            editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        codes = {item["code"] for item in result["deterministic_findings"]}
        self.assertIn("missing_caption", codes)
        self.assertTrue(any("deterministic defects" in error
                            for error in result["errors"]))

    def test_editor_cannot_approve_while_declaring_coverage_gaps(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review(gaps=["S1"])])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "editor")
        self.assertTrue(any("declaring coverage gaps" in error
                            for error in result["errors"]))

    def test_editor_cannot_invent_a_page_locator(self):
        finding = make_finding(page="12")
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review(decision="revise",
                                                        findings=[finding])])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(), inspections=make_inspections(),
            complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(result["invalid_stage"], "editor")
        self.assertTrue(any("page" in error for error in result["errors"]))


class EditorialRoundsTest(unittest.TestCase):
    def test_approve_with_omissions_is_reedited_before_it_freezes(self):
        omission = make_finding(
            code="incomplete_output", location="structured_facts", field="bedrooms",
            detail="The bedroom count is not material to this proposal.",
            action="omit", required_fix="Omit the bedroom count from the proposal.")
        completion = FakeCompletion(
            interpretation=[make_readings()],
            writing=[make_proposal()],
            editor=[make_review(decision="approve_with_omissions",
                                findings=[omission]), make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "passed", result["errors"])
        self.assertEqual(completion.stages().count("editor"), 2)
        self.assertEqual(completion.stages().count("writing"), 1)
        fields = [item["field"] for item in result["effective_proposal"]["structured_facts"]]
        self.assertNotIn("bedrooms", fields)
        self.assertEqual(result["effective_proposal"]["developer_profile"]["name"],
                         "Constructora Ejemplo")


class MalformedAndRepairTest(unittest.TestCase):
    def test_non_json_answer_gets_one_repair_then_fails_closed(self):
        completion = FakeCompletion(interpretation=["not JSON at all"],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertEqual(completion.stages(),
                         ["interpretation", "interpretation"])
        self.assertEqual(len(result["calls"]), 2)
        self.assertEqual(result["calls"][0]["errors"],
                         ["the answer is not a JSON object"])
        self.assertIn("not a JSON object", result["errors"][0])

    def test_two_corrective_rounds_are_bounded(self):
        def revised(marker):
            proposal = make_proposal()
            proposal["overview"]["text"] = (
                OVERVIEW_TEXT + f" {marker} A quiet residential setting.")
            return proposal

        completion = FakeCompletion(
            interpretation=[make_readings()],
            writing=[make_proposal(), revised("First revision."),
                     revised("Second revision.")],
            editor=[make_review(decision="revise", findings=[make_finding(
                detail="The overview's size claim is not tied to the interior passage.",
                required_fix="Tie the size claim to the passage that names interior area.")]),
            ])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("after 2 corrective rounds" in error
                            for error in result["errors"]))
        self.assertEqual(completion.stages().count("editor"), 3)
        self.assertEqual(completion.stages().count("writing"), 3)
        self.assertEqual(len(result["rounds"]), 3)
        self.assertTrue(result["findings"])

    def test_a_revision_without_progress_stops_early(self):
        completion = FakeCompletion(
            interpretation=[make_readings()],
            writing=[make_proposal()],
            editor=[make_review(decision="revise", findings=[make_finding()])])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("no editorial progress" in error
                            for error in result["errors"]))
        self.assertEqual(completion.stages().count("editor"), 1)

    def test_fact_finding_reruns_interpretation(self):
        revised = make_proposal()
        revised["overview"]["text"] = OVERVIEW_TEXT + " A quiet residential setting."
        completion = FakeCompletion(
            interpretation=[make_readings(), make_readings()],
            writing=[make_proposal(), revised],
            editor=[make_review(decision="revise", findings=[make_finding(
                stage="interpretation", code="wrong_subject",
                detail="The 68 m2 passage is a lot area, not the interior.",
                required_fix="Use the interior passage for the size reading."),
            ]), make_review(decision="approve")])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "passed", result["errors"])
        self.assertEqual(completion.stages().count("interpretation"), 2)
        self.assertEqual(result["rounds"][0]["review"]["decision"], "revise")

    def test_model_call_cap_stops_without_passing(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion,
            max_model_calls=1)
        self.assertEqual(result["status"], "failed_closed")
        self.assertTrue(any("call cap" in error for error in result["errors"]))
        self.assertEqual(len(completion.calls), 1)

    def test_run_cap_is_shared_across_listings(self):
        completion = FakeCompletion(interpretation=[make_readings()],
                                    writing=[make_proposal()],
                                    editor=[make_review()])
        report = er.run_benchmark(
            [make_entry(), make_entry(slug="fixture-two")],
            sources_by_slug={
                "fixture-g01": make_sources(),
                "fixture-two": make_sources(),
            },
            inspections_by_slug={
                "fixture-g01": make_inspections(),
                "fixture-two": make_inspections(),
            },
            complete=completion, max_model_calls=2)
        self.assertEqual(report["totals"]["model_calls"], 2)
        self.assertEqual(len(completion.calls), 2)
        self.assertEqual(report["totals"]["failed_closed"], 2)
        self.assertTrue(any("declared model-call cap" in error
                            for result in report["results"]
                            for error in (result.get("errors") or [])
                            if "cap" in error))

    def test_provider_failure_is_retryable_not_a_refusal(self):
        def unavailable(prompt):
            raise er.ModelUnavailable("provider is down", kind="unavailable")

        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=unavailable)
        self.assertEqual(result["status"], "retryable_failure")
        self.assertEqual(result["error_kind"], "unavailable")

    def test_wrong_model_answer_is_not_accepted(self):
        completion = FakeCompletion(interpretation=[{
            "text": json.dumps(make_readings()),
            "model": "some-other-model",
        }], writing=[make_proposal()], editor=[make_review()])
        result = er.run_benchmark_entry(
            make_entry(), sources=make_sources(),
            inspections=make_inspections(), complete=completion)
        self.assertEqual(result["status"], "retryable_failure")
        self.assertEqual(result["error_kind"], "wrong_model")


class PinnedModelTest(unittest.TestCase):
    class Provider:
        name = "opencode"
        model = "deepseek-v4.1-flash"
        base_url = "https://example.invalid/v1"
        api_key = "not-a-real-key"

    def test_real_run_uses_only_the_pinned_provider_and_model(self):
        from unittest import mock

        from mcp_server import llm_chain

        provider = self.Provider()
        response = {
            "choices": [{"message": {"content": '{"ok": true}'},
                         "finish_reason": "stop"}],
            "usage": {"total_tokens": 12},
        }
        with mock.patch.object(llm_chain, "chain", return_value=[provider]), \
                mock.patch.object(llm_chain, "chat",
                                  return_value=(response, provider)) as chat:
            result = er.deepseek_completion("prompt", max_tokens=123)
        self.assertEqual(result["model"], er.MODEL_ID)
        self.assertEqual(result["text"], '{"ok": true}')
        self.assertEqual(result["usage"], {"total_tokens": 12})
        self.assertEqual(chat.call_args.kwargs["providers"], [provider])
        self.assertEqual(chat.call_args.kwargs["payload"]["max_tokens"], 123)

    def test_no_other_provider_is_tried(self):
        from unittest import mock

        from mcp_server import llm_chain

        other = type("P", (), {"name": "commandcode",
                               "model": "deepseek/deepseek-v4.1-flash",
                               "base_url": "", "api_key": ""})()
        with mock.patch.object(llm_chain, "chain", return_value=[other]), \
                mock.patch.object(llm_chain, "chat") as chat:
            with self.assertRaises(er.ModelUnavailable):
                er.deepseek_completion("prompt")
        chat.assert_not_called()

    def test_a_differently_configured_model_is_refused(self):
        from unittest import mock

        from mcp_server import llm_chain

        wrong = type("P", (), {"name": "opencode", "model": "some-other-model",
                               "base_url": "", "api_key": ""})()
        with mock.patch.object(llm_chain, "chain", return_value=[wrong]), \
                mock.patch.object(llm_chain, "chat") as chat:
            with self.assertRaises(er.ModelUnavailable) as caught:
                er.deepseek_completion("prompt")
        self.assertEqual(caught.exception.kind, "wrong_model")
        chat.assert_not_called()


class OfflineBenchmarkTest(unittest.TestCase):
    def test_offline_run_counts_coverage_and_calls_no_model(self):
        stale = make_entry(slug="fixture-stale")
        report = er.run_benchmark(
            [make_entry(), stale],
            sources_by_slug={
                "fixture-g01": make_sources(),
                "fixture-stale": make_sources(md5="changed-md5"),
            },
            complete=None)
        self.assertEqual(report["mode"], "offline_coverage")
        self.assertIsNone(report["model"])
        self.assertEqual(report["totals"]["listings"], 2)
        self.assertEqual(report["totals"]["coverage_complete"], 1)
        self.assertEqual(report["totals"]["coverage_stale"], 1)
        self.assertEqual(report["totals"]["model_calls"], 0)
        self.assertEqual(report["totals"]["coverage_only"], 2)
        for result in report["results"]:
            self.assertEqual(result["status"], "coverage_only")
            self.assertIn("evidence_audit", result)
            self.assertEqual(result["calls"], [])


class ReleaseAndReportTest(unittest.TestCase):
    def test_load_release_rejects_non_list_and_missing_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "release.json"
            path.write_text(json.dumps({"slug": "x"}), encoding="utf-8")
            with self.assertRaises(er.EditorialBenchmarkError):
                er.load_release(path)
            path.write_text(json.dumps([{"slug": "x"}]), encoding="utf-8")
            with self.assertRaises(er.EditorialBenchmarkError):
                er.load_release(path)
            path.write_text(json.dumps([make_entry()]), encoding="utf-8")
            self.assertEqual(er.load_release(path)[0]["slug"], "fixture-g01")

    def test_report_path_inside_repository_is_refused(self):
        with self.assertRaises(er.EditorialBenchmarkError):
            er.assert_outside_repository(
                Path("/srv/content-platform/mcp/report.json"))
        with tempfile.TemporaryDirectory() as tmp:
            report = er.run_benchmark(
                [make_entry()], sources_by_slug={"fixture-g01": make_sources()})
            destination = er.write_report(report, Path(tmp) / "nested" / "r.json")
            self.assertTrue(destination.is_file())
            self.assertEqual(
                json.loads(destination.read_text(encoding="utf-8"))["mode"],
                "offline_coverage")


if __name__ == "__main__":
    unittest.main()
