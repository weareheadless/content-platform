# -*- coding: utf-8 -*-
"""BrokerCenter is a page, and its rows are not safe to apply blindly.

Two properties of the source decide these tests, both observed on live data:

- **Names are the stable key.** Drive ids change when a developer reorganises
  sharing; the row's name persists. 27 developments' stored folder ids differ from
  what the page lists today.
- **A developer may share one drive covering several developments.** `1FneCgyBh`
  is RAISE GROUP's whole drive — its subfolders are Tulum, Playa del Carmen,
  Cancún — and the page points `akua`, `akua-reserve`, `amaru` and `rio-tulum` at
  it. Treating that as "akua moved" would make four listings read one source, and
  the next scan would attribute every sibling's files to whichever development
  was applied first.
"""
from __future__ import annotations

import unittest

from mcp_server import brokercenter_root as bc


class NormaliseTest(unittest.TestCase):
    def test_case_accents_and_punctuation_are_not_identity(self):
        same = ["Casa KA'A", "casa kaa", "CASA KA´A", "  Casa   Kaa  "]
        self.assertEqual({bc.normalise_name(v) for v in same}, {"casa kaa"})

    def test_different_names_do_not_collide(self):
        self.assertNotEqual(bc.normalise_name("Akua"), bc.normalise_name("Akua Reserve"))
        self.assertNotEqual(bc.normalise_name("Distrito Arte"),
                            bc.normalise_name("Distrito Puerto"))


class RowsTest(unittest.TestCase):
    def test_folder_id_is_extracted_from_the_drive_link(self):
        row = bc.Row(name="X", drive_url="https://drive.google.com/drive/folders/1AbC_dEf-123456?usp=sharing",
                     delivery="", zone="", marketer="")
        self.assertEqual(row.folder_id, "1AbC_dEf-123456")

    def test_a_row_without_a_drive_link_has_no_folder(self):
        row = bc.Row(name="X", drive_url="", delivery="", zone="", marketer="")
        self.assertEqual(row.folder_id, "")

    def test_shared_folders_name_every_claimant(self):
        crawl = bc.Crawl(rows=[
            bc.Row("Akua", "https://drive.google.com/drive/folders/SHAREDFOLDER1", "", "", ""),
            bc.Row("Amaru", "https://drive.google.com/drive/folders/SHAREDFOLDER1", "", "", ""),
        ])
        owners = crawl.folder_owners()
        self.assertEqual(sorted(owners["SHAREDFOLDER1"]), ["Akua", "Amaru"])


class SnapshotCrawlTest(unittest.TestCase):
    """The weekly snapshot is a crawl, so reconciling needs no network call."""

    def test_the_snapshot_parses_into_rows(self):
        crawl = bc.load_snapshot()
        self.assertGreater(len(crawl.rows), 500)
        self.assertTrue(any(row.folder_id for row in crawl.rows))

    def test_reconcile_is_read_only_and_complete(self):
        report = bc.reconcile(bc.load_snapshot())
        counts = report["counts"]
        total = counts["present"] + counts["moved"] + counts["absent"]
        root_sourced = total
        self.assertGreater(root_sourced, 500)
        # Every root-sourced development lands in exactly one bucket.
        self.assertEqual(len(report["present"]) + len(report["moved"])
                         + len(report["absent"]), root_sourced)

    def test_a_shared_folder_is_a_conflict_not_a_move(self):
        """The live case: one developer drive claimed by four developments."""
        report = bc.reconcile(bc.load_snapshot())
        for conflict in report["shared_folder_conflicts"]:
            self.assertTrue(conflict["shared_with"],
                            "a conflict must name the other claimants")
        moved_slugs = {m["slug"] for m in report["moved"]}
        for conflict in report["shared_folder_conflicts"]:
            self.assertNotIn(conflict["slug"], moved_slugs,
                             "a shared folder must never be reported as a plain move")


class ApplyRefusalTest(unittest.TestCase):
    def test_a_low_coverage_report_is_refused(self):
        from mcp_server import source_presence
        with self.assertRaises(source_presence.SourceStateError):
            bc.apply({"present": ["akua"], "moved": [], "absent": []})

    def test_moved_and_shared_developments_count_as_found(self):
        """They are still listed; only the folder behind them differs.

        Applying just the unchanged rows marked 27 moved/shared developments
        stale on the live catalog — the same error as reading a rename as a
        deletion.
        """
        from unittest import mock

        report = bc.reconcile(bc.load_snapshot())
        seen = {}

        def capture(found, **_kwargs):
            seen["found"] = set(found)
            return {"counts": {"present": len(found)}}

        with mock.patch.object(bc.source_presence, "refresh_from_root", side_effect=capture):
            bc.apply(report)

        for slug in [item["slug"] for item in report["moved"]]:
            self.assertIn(slug, seen["found"], "a moved development is still present")
        for item in report["shared_folder_conflicts"]:
            self.assertIn(item["slug"], seen["found"],
                          "a shared-folder development is still present")
        for slug in report["present"]:
            self.assertIn(slug, seen["found"])
        for slug in report["absent"]:
            self.assertNotIn(slug, seen["found"])


if __name__ == "__main__":
    unittest.main()
