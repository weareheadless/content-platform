# -*- coding: utf-8 -*-
"""A listing's claims have exactly as much standing as the evidence under them.

`docs/listing-content-architecture.md` §11. These pin the three states and, more
importantly, the two things the gate must never do: assert *why* evidence stopped
arriving, and let a verdict survive evidence older than a year.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

from mcp_server import freshness

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


class StateFromDateTest(unittest.TestCase):
    def test_evidence_under_ninety_days_is_fresh(self):
        self.assertEqual(freshness.state_from_date("2026-10-01", now=NOW), freshness.FRESH)

    def test_three_to_twelve_months_is_stale(self):
        self.assertEqual(freshness.state_from_date("2026-06-01", now=NOW), freshness.STALE)

    def test_over_a_year_is_expired(self):
        self.assertEqual(freshness.state_from_date("2025-01-01", now=NOW), freshness.EXPIRED)

    def test_no_date_is_expired_not_fresh(self):
        """No dated sheet is the same as not being able to assess the listing."""
        for value in (None, "", "unknown"):
            self.assertEqual(freshness.state_from_date(value, now=NOW), freshness.EXPIRED)

    def test_the_boundary_is_inclusive_as_the_document_states(self):
        # Exactly 90 days reads "under 90 days" in the table's first row.
        self.assertEqual(freshness.state_from_date("2026-09-04", now=NOW), freshness.FRESH)


class VerdictTest(unittest.TestCase):
    def test_a_verdict_is_withheld_when_evidence_is_expired(self):
        """A rating is a claim about the present tense and cannot survive this."""
        for as_of in ("2025-01-01", None, ""):
            self.assertEqual(freshness.state_from_date(as_of, now=NOW), freshness.EXPIRED)

    def test_a_stale_listing_keeps_its_analysis_but_is_dated(self):
        text = freshness.STATE_TEXT[freshness.STALE].format(as_of="2026-06-01")
        self.assertIn("2026-06-01", text)


class WhyTest(unittest.TestCase):
    def test_the_page_never_claims_a_reason(self):
        """We can prove a folder is unreachable; not that a business failed.

        "The developer stopped sharing" is a fact about a folder. "Stopped, done,
        bankrupted" is a guess about a company, and publishing it would be the one
        claim this pipeline must never make.
        """
        for table in (freshness.STATE_TEXT, freshness.STATE_TEXT_ES):
            claim = table[freshness.EXPIRED].lower()
            for guess in ("bankrupt", "closed", "stopped trading", "went under",
                          "abandoned", "not sharing", "quiebra", "cerr", "abandon"):
                self.assertNotIn(guess, claim)

    def test_not_fresh_is_a_call_to_action_in_both_languages(self):
        stale = freshness.notice({"state": freshness.STALE, "as_of": "2026-06-01"})
        expired = freshness.notice({"state": freshness.EXPIRED, "as_of": None})
        self.assertIn("2026-06-01", stale["en"])
        self.assertIn("2026-06-01", stale["es"])
        self.assertIn("contact us", expired["en"].lower())
        self.assertIn("contáctanos", expired["es"].lower())
        self.assertEqual(freshness.notice({"state": freshness.FRESH}), {})
        # A stale state without a date cannot say "as published on".
        self.assertNotIn("{as_of}", freshness.notice({"state": freshness.STALE})["en"])


if __name__ == "__main__":
    unittest.main()
