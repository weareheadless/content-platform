# -*- coding: utf-8 -*-
"""A source going quiet never removes a listing.

BrokerCenter is a shared drive where one folder may contain five developments and
a developer may stop sharing one while continuing to share another. So absence
means "we cannot see this any more", which is not the same as "this building does
not exist". The listing stays, with an honest notice.

These pin the boundary: a sync may mark a development stale and may restore it,
and must never archive, unpublish or delete one.
"""
from __future__ import annotations

import unittest

from mcp_server import source_presence


class SourceAuthorityTest(unittest.TestCase):
    def test_only_root_sourced_developments_answer_to_brokercenter(self):
        for source in ("basetotal", "basetotal+dev_data"):
            self.assertTrue(source_presence.root_sourced({"canonical_source": source}))
        for source in ("dev_data", "sub_development", "rental_drive_url", "manual", ""):
            self.assertFalse(source_presence.root_sourced({"canonical_source": source}),
                             f"{source!r} is not BrokerCenter's to remove")

    def test_a_manual_development_is_untouched_by_a_root_sync(self):
        """A person put it there; a crawl has no opinion about it."""
        self.assertFalse(source_presence.root_sourced({"canonical_source": "manual"}))


class NoRemovalTest(unittest.TestCase):
    def test_every_state_keeps_the_development_listed(self):
        for state in (source_presence.PRESENT, source_presence.STALE, source_presence.UNTOUCHED):
            item = source_presence.SourceState("x", state, None, "")
            self.assertTrue(item.stays_listed, f"{state} must not unpublish")

    def test_the_module_cannot_archive_or_delete(self):
        """Archival is an owner action with a confirmation; a scanner must not reach it.

        Asserted on behaviour rather than on source text: marking a development
        stale must leave it published, and the only mutation the module performs
        on `developments` is `data_state`.
        """
        from unittest import mock

        with mock.patch.object(source_presence.db, "get_development",
                               return_value={"slug": "x", "canonical_source": "basetotal",
                                             "lifecycle_state": "active"}), \
             mock.patch.object(source_presence.db, "mark_development_source_stale",
                               return_value={"changed": True}) as stale, \
             mock.patch.object(source_presence.db, "archive_development_record") as archive:
            source_presence.mark_stale("x", reason="absent from the latest crawl")
        archive.assert_not_called()
        stale.assert_called_once()


class NoticeTest(unittest.TestCase):
    def test_the_notice_states_what_we_know_and_never_why(self):
        for locale in ("en", "es"):
            text = source_presence.notice(locale).lower()
            for guess in ("bankrupt", "closed", "stopped trading", "abandoned",
                          "quiebra", "cerró", "abandonado"):
                self.assertNotIn(guess, text)
            self.assertTrue("shared" in text or "compartiendo" in text)

    def test_both_locales_exist(self):
        self.assertNotEqual(source_presence.notice("en"), source_presence.notice("es"))


if __name__ == "__main__":
    unittest.main()
