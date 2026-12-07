"""The English accuracy lane: a grounded factual review gates every city guide.

These tests mock both external calls (the writer and the reviewer); nothing
reaches a provider. They prove that a structurally valid draft with valid
registered IDs can still be refused when its material claims are not supported
by the grounded research, that one repair is allowed and re-checked, and that no
guide reaches the cache or the rendered HTML before the current review passes.
"""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from . import wix_city_guides as guides


def research(city="Tulum"):
    source = {"internal_id": "news-1", "title": "Transport timetable changes",
              "publisher": "Local News", "source_type": "News",
              "public_url": "https://news.example/report?a=1&b=2",
              "published_at": datetime.now(timezone.utc).date().isoformat()}
    return {"city_name": city, "research_status": "grounded",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "sources": [source], "news": [copy.deepcopy(source)],
            "deep_market_context": "The town contains houses and condominiums.",
            "gaps": ["No closing-price data; every figure is an asking price."]}


UNSUPPORTED = "Prices in Tulum will double by 2030."
GROUNDED = "Reported prices are asking prices, not closing prices."
DESIGNATION_CLAIM = "Tulum has held the national Heritage Town designation since 2015."


def draft(*, claim=GROUNDED, claim_ids=None, context=None):
    def paragraph(text, ids=None):
        return {"text": text, "source_ids": list(ids or [])}

    doc = {"sections": [
        {"heading": "Tulum locations and daily life", "paragraphs": [
            paragraph("Tulum's Centro has a central square and walkable access to local amenities."),
            paragraph("The municipal permit register is a useful starting point when checking a "
                      "specific development.")]},
        {"heading": "Homes and ownership choices", "paragraphs": [
            paragraph("Buyers can compare the property types described in the local brief."),
            paragraph("Ownership responsibilities vary by property.")]},
        {"heading": "Planning and services", "paragraphs": [
            paragraph("Local planning context identifies a public permit register."),
            paragraph("For a specific address, ask which services are available.")]},
        {"heading": "Recent transport reporting", "paragraphs": [
            paragraph("Transport choices are part of comparing daily routines in Tulum."),
            paragraph(claim, claim_ids)]},
    ]}
    if context is not None:
        doc["context"] = context
    return doc


def review(issues):
    return json.dumps({"approved": not issues, "issues": issues})


def issue(quote, problem="unsupported_claim", reason="The research does not state this."):
    return {"problem": problem, "quote": quote, "reason": reason}


class ReviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)
        self.packet = research()
        self.writer = Mock(return_value=json.dumps(draft()))
        self.reviewer = Mock(return_value=review([]))
        for name, mock in (("_writer", self.writer), ("_reviewer", self.reviewer)):
            patcher = patch.object(guides, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, packet=None, **kwargs):
        return guides.build_city_guide_content(
            "Tulum", packet or self.packet, cache_dir=self.cache, **kwargs)

    def test_grounded_draft_is_approved_and_cached(self):
        content = self.build()

        self.assertIn(GROUNDED, content)
        self.assertEqual(self.writer.call_count, 1)
        self.assertEqual(self.reviewer.call_count, 1)
        files = list(self.cache.iterdir())
        self.assertEqual(len(files), 1)
        stored = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(stored["review"]["version"], guides.FACTUAL_REVIEW_VERSION)
        self.assertTrue(stored["review"]["approved"])

    def test_review_is_against_the_grounded_research_not_just_ids(self):
        self.build()

        prompt = self.reviewer.call_args.args[0]
        instructions, _, evidence = prompt.partition("\nEVIDENCE:\n")
        payload = json.loads(evidence)
        research = payload["evidence"]["research"]
        self.assertEqual(payload["draft"]["sections"][3]["paragraphs"][1]["text"], GROUNDED)
        self.assertEqual(research["city_name"], "Tulum")
        self.assertEqual(research["gaps"], self.packet["gaps"])
        self.assertEqual(len(research["sources"]), 1)
        self.assertIn("asking price", research["gaps"][0])
        # The draft is data in the user turn, never system instructions.
        self.assertNotIn(GROUNDED, instructions)
        self.assertIn(GROUNDED, evidence)

    def test_valid_id_but_unsupported_fact_cannot_be_cached(self):
        # The paragraph cites a registered ID, so structural validation passes;
        # the claim itself is not in the research.
        self.writer.return_value = json.dumps(draft(claim=UNSUPPORTED, claim_ids=["news-1"]))
        self.reviewer.return_value = review([issue(UNSUPPORTED)])

        with self.assertRaisesRegex(guides.WixCityGuideError, "Wix item preserved"):
            self.build()

        self.assertEqual(list(self.cache.iterdir()), [])
        # Initial draft plus exactly one targeted repair, then a fresh review.
        self.assertEqual(self.writer.call_count, 2)
        self.assertEqual(self.reviewer.call_count, 2)
        repair_prompt = self.writer.call_args_list[1].args[0]
        self.assertIn(f'"{UNSUPPORTED}"', repair_prompt)
        self.assertIn("EVIDENCE:", repair_prompt)

    def test_repair_with_grounded_facts_is_accepted_and_cached(self):
        self.writer.side_effect = [
            json.dumps(draft(claim=UNSUPPORTED, claim_ids=["news-1"])),
            json.dumps(draft(claim=GROUNDED, claim_ids=["news-1"])),
        ]
        self.reviewer.side_effect = [review([issue(UNSUPPORTED)]), review([])]
        diagnostics = {}

        content = self.build(diagnostics=diagnostics)

        self.assertIn(GROUNDED, content)
        self.assertNotIn(UNSUPPORTED, content)
        self.assertEqual(self.writer.call_count, 2)
        self.assertEqual(self.reviewer.call_count, 2)
        self.assertTrue(diagnostics["factual_review"]["approved"])
        self.assertTrue(diagnostics["factual_review"]["repaired"])
        self.assertEqual(len(list(self.cache.iterdir())), 1)

    def test_repair_prompt_quotes_the_reviewer_as_data(self):
        self.writer.side_effect = [
            json.dumps(draft(claim=UNSUPPORTED, claim_ids=["news-1"])),
            json.dumps(draft(claim=GROUNDED, claim_ids=["news-1"])),
        ]
        self.reviewer.side_effect = [
            review([issue(UNSUPPORTED, "wrong_number", "The research gives no such forecast.")]),
            review([]),
        ]

        self.build()

        prompt = self.writer.call_args_list[1].args[0]
        instructions, _, evidence = prompt.partition("\nEVIDENCE:\n")
        payload = json.loads(evidence)
        self.assertEqual(payload["issues"][0]["quote"], UNSUPPORTED)
        self.assertEqual(payload["issues"][0]["problem"], "wrong_number")
        self.assertEqual(payload["issues"][0]["reason"], "The research gives no such forecast.")
        self.assertEqual(payload["evidence"]["research"]["city_name"], "Tulum")
        self.assertNotIn(UNSUPPORTED, instructions)
        self.assertIn(UNSUPPORTED, evidence)
        self.assertIn("registered IDs", instructions)

    def test_repair_may_drop_a_citation_for_a_changed_claim(self):
        # A corrected or removed claim must not keep its old citation; dropping
        # a registered citation is allowed, keeping an unregistered one is not.
        self.writer.side_effect = [
            json.dumps(draft(claim=UNSUPPORTED, claim_ids=["news-1"])),
            json.dumps(draft(claim=GROUNDED, claim_ids=[])),
        ]
        self.reviewer.side_effect = [
            review([issue(UNSUPPORTED, "misattributed_source")]),
            review([]),
        ]

        content = self.build()

        self.assertIn(GROUNDED, content)
        self.assertEqual(len(list(self.cache.iterdir())), 1)

    def test_unsupported_official_designation_is_rejected_then_omitted_on_repair(self):
        # The source audit case: a commercial snippet echoed an official
        # designation the packet has no primary text for. The guide must drop
        # it, not assert it or its opposite.
        self.writer.side_effect = [
            json.dumps(draft(claim=DESIGNATION_CLAIM, claim_ids=["news-1"])),
            json.dumps(draft(claim=GROUNDED, claim_ids=[])),
        ]
        self.reviewer.side_effect = [
            review([issue(DESIGNATION_CLAIM, "unsupported_claim",
                          "No primary government or official source text in the packet establishes "
                          "this designation, its scope or date.")]),
            review([]),
        ]

        content = self.build()

        self.assertNotIn("designation", content)
        self.assertIn(GROUNDED, content)
        self.assertEqual(self.writer.call_count, 2)
        self.assertEqual(self.reviewer.call_count, 2)

    def test_repair_that_keeps_an_invalid_id_fails_closed(self):
        # The repair must not strip the bad ID to pass; the existing editorial
        # validator stands, and the fresh review is never reached.
        self.writer.side_effect = [
            json.dumps(draft(claim=UNSUPPORTED, claim_ids=["news-1"])),
            json.dumps(draft(claim=GROUNDED, claim_ids=["invented-id"])),
        ]
        self.reviewer.return_value = review([issue(UNSUPPORTED)])

        with self.assertRaisesRegex(guides.WixCityGuideError, "unknown source ID"):
            self.build()

        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertEqual(self.reviewer.call_count, 1)

    def test_context_note_is_reviewed(self):
        context_claim = "The new bridge opens next month."
        doc = draft(context={"heading": "What is changing", "paragraphs": [
            {"text": context_claim, "source_ids": []},
            {"text": "A buyer should verify the timeline.", "source_ids": []}]})
        self.writer.return_value = json.dumps(doc)
        self.reviewer.return_value = review([issue(context_claim, "wrong_status")])

        with self.assertRaisesRegex(guides.WixCityGuideError, "Wix item preserved"):
            self.build()

        self.assertEqual(list(self.cache.iterdir()), [])

    def test_malformed_review_fails_closed_without_caching(self):
        cases = {
            "not json": "not json",
            "wrong root": json.dumps({"approved": True, "issues": [], "extra": 1}),
            "approved with an issue": json.dumps({"approved": True, "issues": [issue(GROUNDED)]}),
            "failed with no issue": json.dumps({"approved": False, "issues": []}),
            "quote not in draft": review([issue("A sentence that is not in the guide.")]),
            "unknown problem": review([issue(GROUNDED, problem="style")]),
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                self.reviewer.return_value = raw
                with self.assertRaisesRegex(guides.WixCityGuideError, "Wix item preserved"):
                    self.build()
                self.assertEqual(list(self.cache.iterdir()), [])

    def test_issues_over_cap_still_get_one_repair_then_approve(self):
        """A review with more issues than the cap is sloppy, not malformed: the
        highest-signal issues drive one repair and the whole draft is rechecked."""
        over = [issue(GROUNDED, problem=problem) for problem in
                ["other", "wrong_number", "missing_source_caveat"] * 4]  # 12 issues
        self.reviewer.side_effect = [review(over), review([])]

        content = self.build()

        self.assertIn(GROUNDED, content)
        self.assertEqual(self.reviewer.call_count, 2)
        self.assertEqual(self.writer.call_count, 2)  # draft + exactly one repair
        fed = json.loads(self.writer.call_args_list[1].args[0].split("\nEVIDENCE:\n")[1])["issues"]
        self.assertEqual(len(fed), guides.MAX_REVIEW_ISSUES)  # bounded prompt
        self.assertNotIn("other", [i["problem"] for i in fed])  # highest signal kept
        self.assertEqual(len(list(self.cache.iterdir())), 1)

    def test_issues_over_cap_and_recheck_fails_closed_without_write(self):
        over = [issue(GROUNDED, problem="wrong_number")
                for _ in range(guides.MAX_REVIEW_ISSUES + 4)]
        self.reviewer.side_effect = [review(over), review([issue(GROUNDED)])]

        with self.assertRaisesRegex(guides.WixCityGuideError,
                                    "material factual issue remained after one repair"):
            self.build()

        self.assertEqual(self.reviewer.call_count, 2)
        self.assertEqual(self.writer.call_count, 2)  # draft + exactly one repair
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_unavailable_reviewer_fails_closed(self):
        self.reviewer.side_effect = TimeoutError("gateway timeout")

        with patch.object(guides.time, "sleep"):
            with self.assertRaisesRegex(guides.WixCityGuideError, "Wix item preserved"):
                self.build()

        self.assertEqual(self.writer.call_count, 1)
        self.assertEqual(self.reviewer.call_count, 3)  # transient retry
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_incomplete_review_response_fails_closed(self):
        self.reviewer.return_value = None

        with self.assertRaisesRegex(guides.WixCityGuideError,
                                    "reviewer returned no complete JSON response"):
            self.build()

        self.assertEqual(self.reviewer.call_count, 1)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_truncated_review_is_not_an_approval(self):
        """A reviewer that ran out of budget has not approved anything."""
        self.reviewer.side_effect = guides.ReviewerIncomplete(
            "length", SimpleNamespace(name="openrouter", model="deepseek/deepseek-v4.1-flash"),
            {"completion_tokens": 20_000,
             "completion_tokens_details": {"reasoning_tokens": 19_900}})

        with self.assertRaises(guides.WixCityGuideError) as caught:
            self.build()

        message = str(caught.exception)
        self.assertIn("reviewer returned no complete JSON response", message)
        self.assertIn("finish_reason='length'", message)
        self.assertIn("openrouter/deepseek/deepseek-v4.1-flash", message)
        self.assertIn("reasoning_tokens=19900", message)
        self.assertEqual(self.reviewer.call_count, 1)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_an_unverifiable_quote_is_reasked_once_then_verified(self):
        unverified = review([issue("A sentence that is not in the guide.")])
        verified = review([issue(GROUNDED)])
        self.reviewer.side_effect = [unverified, verified, review([])]

        content = self.build()

        self.assertIn(GROUNDED, content)
        self.assertEqual(self.reviewer.call_count, 3)  # ask, re-ask, recheck
        self.assertEqual(self.writer.call_count, 2)    # draft + one repair
        self.assertIn(guides.REVIEW_QUOTE_CORRECTION, self.reviewer.call_args_list[1].args[0])
        self.assertEqual(len(list(self.cache.iterdir())), 1)

    def test_a_quote_that_stays_unverifiable_fails_closed_without_cache(self):
        unverified = review([issue("A sentence that is not in the guide.")])
        self.reviewer.return_value = unverified

        with self.assertRaises(guides.WixCityGuideError) as caught:
            self.build()

        message = str(caught.exception)
        self.assertIn("not in the draft after one re-ask", message)
        self.assertIn("A sentence that is not in the guide.", message)
        self.assertEqual(self.reviewer.call_count, 2)  # ask + exactly one re-ask
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_cached_approved_guide_is_reused_without_regeneration(self):
        first = self.build()
        second = self.build()

        self.assertEqual(first, second)
        self.assertEqual(self.writer.call_count, 1)
        self.assertEqual(self.reviewer.call_count, 1)

    def test_cache_entry_without_current_review_is_not_trusted(self):
        first = self.build()
        cache_file = next(self.cache.iterdir())
        for name, stamp in (("missing stamp", None),
                            ("older review version", {"version": "older", "approved": True})):
            with self.subTest(name=name):
                stored = json.loads(cache_file.read_text(encoding="utf-8"))
                if stamp is None:
                    stored.pop("review", None)
                else:
                    stored["review"] = stamp
                cache_file.write_text(json.dumps(stored), encoding="utf-8")
                self.writer.reset_mock()
                self.reviewer.reset_mock()

                self.assertEqual(self.build(), first)
                self.assertEqual(self.writer.call_count, 1)
                self.assertEqual(self.reviewer.call_count, 1)

    def test_diagnostics_report_the_review(self):
        diagnostics = {}

        self.build(diagnostics=diagnostics)

        report = diagnostics["factual_review"]
        self.assertEqual(report["version"], guides.FACTUAL_REVIEW_VERSION)
        self.assertTrue(report["approved"])
        self.assertEqual(report["issues"], 0)
        self.assertFalse(report["repaired"])


class RegenerationTest(unittest.TestCase):
    """One bounded regeneration per city when the accuracy gate rejects a draft."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)
        self.packet = research()
        self.writer = Mock(return_value=json.dumps(draft()))
        self.reviewer = Mock(return_value=review([]))
        for name, mock in (("_writer", self.writer), ("_reviewer", self.reviewer)):
            patcher = patch.object(guides, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, **kwargs):
        return guides.build_city_guide_content_with_retry(
            "Tulum", self.packet, cache_dir=self.cache, **kwargs)

    def test_first_attempt_rejected_then_second_approved(self):
        rejected = review([issue(GROUNDED)])
        self.reviewer.side_effect = [rejected, rejected, review([])]

        diagnostics = {}
        content = self.build(diagnostics=diagnostics)

        self.assertIn(GROUNDED, content)
        attempts = diagnostics["attempts"]
        self.assertEqual([a["outcome"] for a in attempts], ["rejected", "approved"])
        self.assertEqual(attempts[0]["issues"], ["unsupported_claim"])
        self.assertEqual(len(list(self.cache.iterdir())), 1)  # only the approved draft

    def test_both_attempts_rejected_fails_closed_without_cache(self):
        self.reviewer.return_value = review([issue(GROUNDED)])

        diagnostics = {}
        with self.assertRaises(guides.WixCityGuideError) as caught:
            self.build(diagnostics=diagnostics)

        self.assertIn("not approved after 2 attempts", str(caught.exception))
        self.assertEqual([a["outcome"] for a in diagnostics["attempts"]],
                         ["rejected", "rejected"])
        self.assertEqual([a["outcome"] for a in caught.exception.attempts],
                         ["rejected", "rejected"])
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_a_target_or_schema_error_is_not_retried(self):
        for error in (guides.WixCityGuideError("city name does not match the grounded research packet"),
                      guides.WixCityGuideError("invalid editorial JSON: schema")):
            with self.subTest(error=str(error)):
                with patch.object(guides, "build_city_guide_content", side_effect=error) as build:
                    with self.assertRaises(guides.WixCityGuideError):
                        self.build()
                self.assertEqual(build.call_count, 1)  # no second attempt

    def test_an_accuracy_rejection_is_regenerated_exactly_once(self):
        with patch.object(guides, "build_city_guide_content",
                          side_effect=guides.CityGuideRegeneration(
                              "material factual issue remained after one repair: unsupported_claim",
                              issues=["unsupported_claim"])) as build:
            with self.assertRaises(guides.WixCityGuideError):
                self.build()
        self.assertEqual(build.call_count, 2)

    def test_attempt_records_finish_reason_and_usage(self):
        def recording_writer(prompt, *, record=None):
            if record is not None:
                record.append({"role": "writer", "finish_reason": "stop",
                               "completion_tokens": 1234, "reasoning_tokens": 0})
            return json.dumps(draft())

        self.writer.side_effect = recording_writer
        diagnostics = {}
        self.build(diagnostics=diagnostics)

        call = diagnostics["attempts"][0]["model_calls"][0]
        self.assertEqual(call["role"], "writer")
        self.assertEqual(call["finish_reason"], "stop")
        self.assertEqual(call["completion_tokens"], 1234)


class ReviewSchemaTest(unittest.TestCase):
    def test_designation_and_attribution_instruction_reaches_author_and_review(self):
        marker = "primary government"
        for prompt in (guides.WRITING_PROMPT, guides.REVIEW_PROMPT):
            self.assertIn(marker, prompt)
            self.assertIn("secondary", prompt)
        # The author must omit an unestablished designation, not invert it.
        self.assertIn("omit", guides.WRITING_PROMPT)
        # The instruction travels in the real generation and review prompts.
        packet = research()
        self.assertIn(marker, guides._generation_prompt(packet))
        self.assertIn(marker, guides._review_prompt(packet, draft()))

    def test_secondary_requirement_is_attributed_not_stated_bare(self):
        # A legal/fee/planning requirement established only through secondary
        # reporting must be attributed in the sentence, not stated as bare fact.
        self.assertIn("state it as reported and name who reported it in the same sentence",
                      guides.WRITING_PROMPT)
        self.assertIn("Never state the requirement itself as bare fact", guides.WRITING_PROMPT)
        self.assertIn("name the reporter in that same sentence",
                      guides.FACTUAL_REPAIR_PROMPT)
        self.assertIn("state it as reported",
                      guides.FACTUAL_REPAIR_PROMPT)
        # The reviewer accepts an in-sentence attribution and flags a bare claim.
        self.assertIn("secondary reporter in the sentence is acceptable",
                      guides.REVIEW_PROMPT)
        self.assertIn("stated as bare fact", guides.REVIEW_PROMPT)

    def test_evidence_projection_keeps_every_evidence_string(self):
        packet = {
            "city": "Tulum",
            "research": {
                "city_name": "Tulum", "research_status": "grounded",
                "generated_at": "2026-12-01T00:00:00Z", "model": "drop-model",
                "prompt_version": "drop-version", "source_count": 2,
                "deep_market_context": "context unique-A",
                "market_thesis": "thesis unique-B", "investment_position": "position unique-C",
                "regulatory_outlook": "outlook unique-D",
                "headwinds": [{"text": "headwind unique-E", "source_ids": ["s1"]}],
                "tailwinds": [{"text": "tailwind unique-F", "source_ids": ["s1"]}],
                "gaps": ["gap unique-G"],
                "neighborhood_analysis": {"Centro": "analysis unique-H"},
                "neighborhood_claims": {"Centro": {"text": "claim unique-I", "source_ids": ["s1"]}},
                "sources": [{"internal_id": "s1", "title": "title unique-J", "publisher": "Pub",
                            "public_url": "https://e/x", "published_at": "2026-11-01",
                            "source_type": "Official", "source_quality": "Primary",
                            "relevance_note": "note unique-K", "model": "drop-me"}],
                "news": [{"internal_id": "s1", "title": "news unique-L", "publisher": "Pub",
                          "public_url": "https://e/n", "published_at": "2026-11-02",
                          "source_ids": ["s1"], "investor_summary": "summary unique-M",
                          "relevance_note": "summary unique-M", "observed_at": "drop-me"},
                         {"internal_id": "s2", "title": "news unique-P", "publisher": "Pub",
                          "public_url": "https://e/n2", "published_at": "2026-11-03",
                          "source_ids": ["s2"], "investor_summary": "summary unique-N",
                          "relevance_note": "note unique-O"}],
            },
            "eligible_news": [{"id": "s1", "title": "news unique-L", "summary": "summary unique-M"}],
        }

        blob = json.dumps(guides._review_evidence(packet), ensure_ascii=False)

        for marker in ("unique-A", "unique-B", "unique-C", "unique-D", "unique-E", "unique-F",
                       "unique-G", "unique-H", "unique-I", "unique-J", "unique-K", "unique-L",
                       "unique-M", "unique-N", "unique-O"):
            with self.subTest(marker=marker):
                self.assertIn(marker, blob)
        # Bookkeeping is dropped; no evidence is.
        self.assertNotIn("drop-me", blob)
        self.assertNotIn("prompt_version", blob)
        self.assertNotIn("drop-model", blob)

    def test_approval_must_match_its_issues(self):
        doc = draft()
        self.assertTrue(guides._validate_review(review([]), doc)["approved"])
        with self.assertRaises(guides.WixCityGuideError):
            guides._validate_review(json.dumps({"approved": True, "issues": [issue(GROUNDED)]}), doc)
        with self.assertRaises(guides.WixCityGuideError):
            guides._validate_review(json.dumps({"approved": False, "issues": []}), doc)

    def test_issue_must_quote_the_draft(self):
        doc = draft()
        self.assertEqual(len(guides._validate_review(review([issue(GROUNDED)]), doc)["issues"]), 1)
        with self.assertRaises(guides.WixCityGuideError):
            guides._validate_review(review([issue("Not in the draft.")]), doc)

    def test_unknown_problem_or_extra_field_fails(self):
        doc = draft()
        for raw in (review([issue(GROUNDED, problem="style")]),
                    json.dumps({"approved": False, "issues": [
                        {"problem": "wrong_date", "quote": GROUNDED}]})):
            with self.subTest(raw=raw):
                with self.assertRaises(guides.WixCityGuideError):
                    guides._validate_review(raw, doc)

    def test_typographic_quote_still_matches_the_draft(self):
        doc = draft(claim="Tulum's Centro is walkable.")
        raw = review([issue("Tulum\u2019s Centro is walkable.", "other")])

        parsed = guides._validate_review(raw, doc)

        self.assertEqual(parsed["issues"][0]["problem"], "other")

    def test_a_review_may_list_more_issues_than_the_cap(self):
        # The count is not a validation rule any more; the repair prompt is the
        # only thing capped.
        doc = draft()
        raw = review([issue(GROUNDED, problem="wrong_number")
                      for _ in range(guides.MAX_REVIEW_ISSUES + 5)])

        parsed = guides._validate_review(raw, doc)

        self.assertFalse(parsed["approved"])
        self.assertEqual(len(parsed["issues"]), guides.MAX_REVIEW_ISSUES + 5)

    def test_repair_issue_selection_is_capped_and_prioritised(self):
        issues = [{"problem": problem, "quote": GROUNDED, "reason": "The research says otherwise."}
                  for problem in ["other", "unsupported_claim", "wrong_number",
                                  "missing_source_caveat", "wrong_status"] * 3]

        selected = guides._repair_issues(issues)

        self.assertEqual(len(selected), guides.MAX_REVIEW_ISSUES)
        problems = [issue["problem"] for issue in selected]
        self.assertEqual(problems.count("unsupported_claim"), 3)  # highest signal first
        self.assertEqual(problems.count("wrong_status"), 3)
        self.assertNotIn("other", problems)  # dropped from the prompt, not the recheck
        self.assertLessEqual(len(guides._repair_issues(issues, limit=3)), 3)


class ReviewerClientTest(unittest.TestCase):
    def test_reviewer_uses_the_shared_chain_with_json_output(self):
        seen = {}

        def fake_chat(*, messages, payload=None, timeout=None, providers=None):
            seen["messages"] = messages
            seen["payload"] = payload or {}
            seen["timeout"] = timeout
            provider = SimpleNamespace(name="commandcode", model="a-model")
            return {"choices": [{"message": {"content": '{"approved":true,"issues":[]}'},
                                 "finish_reason": "stop"}]}, provider

        module = SimpleNamespace(llm_chain=SimpleNamespace(chat=fake_chat))
        with patch.dict("sys.modules", {"mcp_server": module}):
            self.assertEqual(guides._reviewer("Review\nEVIDENCE:\n{}"),
                             '{"approved":true,"issues":[]}')

        self.assertEqual(seen["payload"]["response_format"], {"type": "json_object"})
        self.assertEqual(seen["payload"]["max_tokens"], guides.REVIEW_MAX_TOKENS)
        self.assertEqual(guides.REVIEW_MAX_TOKENS, 128_000)
        self.assertEqual(seen["payload"]["temperature"], 0.0)
        # The reviewer keeps reasoning: judgement is its job, and the
        # non-thinking controls produced spurious defects on healthy copy.
        self.assertNotIn("thinking", seen["payload"])
        self.assertNotIn("reasoning", seen["payload"])
        self.assertEqual(seen["timeout"], 240.0)

    def test_unfinished_review_is_not_a_review(self):
        def fake_chat(**kwargs):
            provider = SimpleNamespace(name="openrouter", model="deepseek/deepseek-v4.1-flash")
            return {"choices": [{"message": {"content": '{"approved":'},
                                 "finish_reason": "length"}],
                    "usage": {"completion_tokens": 20_000,
                              "completion_tokens_details": {"reasoning_tokens": 19_900}}}, provider

        module = SimpleNamespace(llm_chain=SimpleNamespace(chat=fake_chat))
        with patch.dict("sys.modules", {"mcp_server": module}):
            with self.assertRaises(guides.ReviewerIncomplete) as caught:
                guides._reviewer("Review\nEVIDENCE:\n{}")

        error = caught.exception
        self.assertEqual(error.finish_reason, "length")
        self.assertEqual(error.provider, "openrouter/deepseek/deepseek-v4.1-flash")
        self.assertEqual(error.usage["reasoning_tokens"], 19_900)
        self.assertIn("finish_reason='length'", str(error))


if __name__ == "__main__":
    unittest.main()
