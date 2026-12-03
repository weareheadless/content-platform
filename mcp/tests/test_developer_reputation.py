# -*- coding: utf-8 -*-
"""A reputation finding reports a source; it never judges a company.

The rule these pin is the one that keeps a published page defensible: a finding
carries a URL and a date, describes what the source says, and is released by a
person unless it is a court, regulatory or news record.
"""
from __future__ import annotations

import unittest

from mcp_server import developer_reputation as reputation

URL = "https://example.org/thread/123"


def finding(**over) -> reputation.Finding:
    values = dict(
        developer_slug="grupo-emerita",
        category="complaint",
        source_kind="forum",
        source_url=URL,
        source_title="r/tulum thread on delivery delays",
        observed_at="2026-03",
        summary="Two owners on r/tulum describe paying deposits on a project whose "
                "construction was paused in 2025.",
    )
    values.update(over)
    return reputation.Finding(**values)


class RefusalTest(unittest.TestCase):
    def test_a_finding_without_a_url_is_refused(self):
        """A paraphrase cannot be checked by the reader, the developer or a court."""
        with self.assertRaisesRegex(reputation.ReputationError, "URL"):
            reputation.validate(finding(source_url=""))

    def test_a_finding_without_a_date_is_refused(self):
        with self.assertRaisesRegex(reputation.ReputationError, "date"):
            reputation.validate(finding(observed_at=""))

    def test_a_vague_date_is_refused(self):
        with self.assertRaisesRegex(reputation.ReputationError, "date"):
            reputation.validate(finding(observed_at="recently"))

    def test_a_judgement_is_refused_even_when_the_source_says_it(self):
        for word in ("scam", "fraud", "estafa", "unreliable"):
            with self.assertRaisesRegex(reputation.ReputationError, "judge|judge the company|reports what"):
                reputation.validate(finding(summary=f"This developer is a {word} and buyers should avoid them."))

    def test_spanish_judgements_are_refused_too(self):
        with self.assertRaises(reputation.ReputationError):
            reputation.validate(finding(
                summary="Esta desarrolladora es una estafadora que no entrega los departamentos."))

    def test_a_sentence_about_the_company_is_refused(self):
        """The subject must be the source, not the company."""
        with self.assertRaisesRegex(reputation.ReputationError, "source, not a statement"):
            reputation.validate(finding(
                summary="The developer has taken deposits without completing construction."))

    def test_a_sentence_about_the_source_is_allowed(self):
        reputation.validate(finding(
            summary="A court filing in Quintana Roo lists the developer as defendant in a civil claim."))

    def test_an_unknown_category_is_refused(self):
        with self.assertRaisesRegex(reputation.ReputationError, "category"):
            reputation.validate(finding(category="reputation"))

    def test_an_unresolved_developer_is_refused(self):
        with self.assertRaisesRegex(reputation.ReputationError, "developer slug"):
            reputation.validate(finding(developer_slug=""))


class PublicationTest(unittest.TestCase):
    def test_a_forum_finding_needs_a_person_before_it_is_shown(self):
        ok, why = reputation.is_publishable(finding())
        self.assertFalse(ok)
        self.assertIn("person", why)

    def test_a_court_record_may_publish(self):
        ok, _ = reputation.is_publishable(finding(
            source_kind="court_record", category="litigation",
            summary="A civil claim filed in 2025 in Quintana Roo names the developer as defendant."))
        self.assertTrue(ok)

    def test_a_released_forum_finding_publishes_only_with_a_reviewer(self):
        released = finding(published=True, reviewed_by="owner")
        self.assertTrue(reputation.is_publishable(released)[0])
        unreviewed = finding(published=True, reviewed_by="")
        self.assertFalse(reputation.is_publishable(unreviewed)[0])

    def test_an_adverse_finding_needs_a_right_of_reply(self):
        self.assertTrue(reputation.right_of_reply_required(finding()))

    def test_praise_does_not_need_a_reply(self):
        self.assertFalse(reputation.right_of_reply_required(
            finding(category="positive_record", source_kind="news")))


if __name__ == "__main__":
    unittest.main()
