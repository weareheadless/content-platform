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

    def test_over_a_year_is_stale_because_the_price_is_still_dated(self):
        """Age marks the price as last-seen; it does not withdraw it."""
        self.assertEqual(freshness.state_from_date("2025-01-01", now=NOW), freshness.STALE)

    def test_no_date_is_expired_not_fresh(self):
        """No dated sheet is the same as not being able to assess the listing."""
        for value in (None, "", "unknown"):
            self.assertEqual(freshness.state_from_date(value, now=NOW), freshness.EXPIRED)

    def test_the_boundary_is_inclusive_as_the_document_states(self):
        # Exactly 90 days reads "under 90 days" in the table's first row.
        self.assertEqual(freshness.state_from_date("2026-09-04", now=NOW), freshness.FRESH)


class VerdictTest(unittest.TestCase):
    def test_a_verdict_is_withheld_without_dated_evidence(self):
        """A rating is a claim about the present tense and cannot survive this."""
        for as_of in (None, ""):
            self.assertEqual(freshness.state_from_date(as_of, now=NOW), freshness.EXPIRED)

    def test_a_stale_listing_keeps_its_analysis_but_is_dated(self):
        text = freshness.STATE_TEXT[freshness.STALE].format(as_of="2026-06-01")
        self.assertIn("2026-06-01", text)
        self.assertIn("Last seen price", text)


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


class StateForTest(unittest.TestCase):
    """Age labels a price as last-seen; it does not withdraw it.

    The one withdrawal path is an unavailable source or an undated sheet: we can
    date a stale price and say so, but we cannot stand behind a price we cannot
    date at all.
    """

    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from mcp_server import config, db

        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB",
                                  Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum"},
            lifecycle_state="active", canonical_source="test",
        )
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO documents
               (dev_slug, drive_file_id, drive_name, doc_type, modified_time,
                created_at)
               VALUES ('d','f1','PRECIOS.pdf','price_list',
                       '2025-11-01T00:00:00Z','2025-11-01T00:00:00Z')"""
        )
        conn.commit()
        self.db = db

    def test_evidence_over_a_year_is_stale_and_keeps_the_price(self):
        state = freshness.state_for("d", now=NOW)
        self.assertEqual(state["state"], freshness.STALE)
        self.assertTrue(state["price_is_stale"])
        self.assertFalse(state["verdict_allowed"])
        self.assertEqual(state["as_of"], "2025-11-01")

    def test_evidence_between_the_thresholds_keeps_its_verdict(self):
        conn = self.db.get_conn()
        conn.execute("UPDATE documents SET modified_time='2026-06-01T00:00:00Z'")
        conn.commit()
        state = freshness.state_for("d", now=NOW)
        self.assertEqual(state["state"], freshness.STALE)
        self.assertTrue(state["verdict_allowed"])

    def test_an_unavailable_source_is_expired(self):
        self.db.mark_development_source_stale(
            "d", reason="the folder was removed", as_of="2026-12-01",
            canonical_source="test",
        )
        state = freshness.state_for("d", now=NOW)
        self.assertEqual(state["state"], freshness.EXPIRED)
        self.assertFalse(state["verdict_allowed"])


    def test_an_unreachable_drive_folder_is_expired_and_recovers(self):
        for _ in range(3):
            self.db.record_drive_scan_result(
                "d", "unreachable", 0, mapping_revision=1, error_code="404",
                error="File not found")
        state = freshness.state_for("d", now=NOW)
        self.assertEqual(state["state"], freshness.EXPIRED)
        self.assertEqual(state["source_state"], "unreachable")
        self.assertFalse(state["verdict_allowed"])
        self.db.record_drive_scan_result("d", "complete", 4, mapping_revision=1)
        self.assertEqual(freshness.state_for("d", now=NOW)["state"], freshness.STALE)

    def test_one_failed_scan_does_not_expire(self):
        self.db.record_drive_scan_result(
            "d", "unreachable", 0, mapping_revision=1, error_code="404")
        self.assertEqual(freshness.state_for("d", now=NOW)["state"], freshness.STALE)

if __name__ == "__main__":
    unittest.main()
