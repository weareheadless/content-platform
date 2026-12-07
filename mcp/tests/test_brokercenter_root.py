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

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import brokercenter_root as bc
from mcp_server import db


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


def _drive(folder_id):
    return f"https://drive.google.com/drive/folders/{folder_id}"


def _row(name, folder_id):
    return bc.Row(name=name, drive_url=_drive(folder_id) if folder_id else "",
                  delivery="", zone="", marketer="")


class _CatalogCrawlTest(unittest.TestCase):
    """Reconciliation against a catalog this test builds, not the live one.

    The catalog is the input to `reconcile`/`apply`; reading the production one
    made these tests depend on whatever the live crawl last wrote. The shapes
    below are the live ones that matter: a shared developer drive (three
    developments pointed at it), a plain move, a steady row, a vanished row and
    a development from another source that BrokerCenter has no opinion about.
    """

    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()
        # A shared developer drive: three developments whose stored folder ids
        # differ from the one BrokerCenter now lists for all of them.
        self.add_dev("akua", "Akua", "AKUAOLD0001")
        self.add_dev("amaru", "Amaru", "AMARUOLD001")
        self.add_dev("rio-tulum", "Río Tulum", "RIOTULUM001")
        # A development whose folder moved, one that is unchanged, one that is
        # no longer listed, and one BrokerCenter never sourced.
        self.add_dev("moved-dev", "Moved Dev", "MOVEDOLD001")
        self.add_dev("steady", "Steady", "STEADYFOLDER1")
        self.add_dev("gone", "Gone", "GONEFOLDER1")
        self.add_dev("seeded", "Seeded", "SEEDEDFOLDER1", source="dev_data")
        self.crawl = bc.Crawl(rows=[
            _row("Akua", "SHAREDFOLDER1"),
            _row("Amaru", "SHAREDFOLDER1"),
            _row("Río Tulum", "SHAREDFOLDER1"),
            _row("Moved Dev", "MOVEDNEW001"),
            _row("Steady", "STEADYFOLDER1"),
            _row("Brand New", "BRANDNEW001"),
        ], fetched_at="2026-12-06T00:00:00Z")

    def tearDown(self):
        self.patcher.stop()
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)

    def add_dev(self, slug, name, folder_id, *, source="basetotal"):
        self.assertTrue(db.insert_development(
            {"slug": slug, "name": name, "location": "Tulum"},
            lifecycle_state="active", canonical_source=source,
        ))
        db.add_drive_mapping(
            slug, folder_id, _drive(folder_id),
            mapping_state="verified", folder_kind="development_root",
            is_current=True,
        )


class SnapshotCrawlTest(_CatalogCrawlTest):
    """The weekly snapshot is a crawl, so reconciling needs no network call."""

    def test_the_snapshot_parses_into_rows(self):
        crawl = bc.load_snapshot()
        self.assertGreater(len(crawl.rows), 500)
        self.assertTrue(any(row.folder_id for row in crawl.rows))

    def test_reconcile_is_read_only_and_complete(self):
        report = bc.reconcile(self.crawl)
        counts = report["counts"]
        self.assertEqual(counts["present"], 1)
        self.assertEqual(counts["moved"], 1)
        self.assertEqual(counts["absent"], 1)
        self.assertEqual(counts["shared_folder_conflicts"], 3)
        self.assertEqual(counts["new"], 1)
        # The dev_data development is not BrokerCenter's to decide.
        self.assertEqual(report["present"], ["steady"])
        self.assertEqual([item["slug"] for item in report["moved"]], ["moved-dev"])
        self.assertEqual(report["absent"], ["gone"])
        self.assertEqual(
            {item["slug"] for item in report["shared_folder_conflicts"]},
            {"akua", "amaru", "rio-tulum"},
        )
        # Every root-sourced development lands in exactly one bucket, including
        # the shared-folder conflicts (which are reported, never applied).
        self.assertEqual(
            len(report["present"]) + len(report["moved"]) + len(report["absent"])
            + len(report["shared_folder_conflicts"]),
            6,
        )
        # Reconciling writes nothing.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM developments").fetchone()[0], 7
        )

    def test_a_shared_folder_is_a_conflict_not_a_move(self):
        """The live case: one developer drive claimed by several developments."""
        report = bc.reconcile(self.crawl)
        self.assertTrue(report["shared_folder_conflicts"])
        for conflict in report["shared_folder_conflicts"]:
            self.assertTrue(conflict["shared_with"],
                            "a conflict must name the other claimants")
        moved_slugs = {m["slug"] for m in report["moved"]}
        for conflict in report["shared_folder_conflicts"]:
            self.assertNotIn(conflict["slug"], moved_slugs,
                             "a shared folder must never be reported as a plain move")


class ApplyRefusalTest(_CatalogCrawlTest):
    def test_a_low_coverage_report_is_refused(self):
        from mcp_server import source_presence
        with self.assertRaises(source_presence.SourceStateError):
            bc.apply({"present": ["steady"], "moved": [], "absent": []})

    def test_moved_and_shared_developments_count_as_found(self):
        """They are still listed; only the folder behind them differs.

        Applying just the unchanged rows marked moved/shared developments
        stale on the live catalog — the same error as reading a rename as a
        deletion.
        """
        report = bc.reconcile(self.crawl)
        seen = {}

        def capture(found, **_kwargs):
            seen["found"] = set(found)
            return {"counts": {"present": len(found)}}

        with mock.patch.object(bc.source_presence, "refresh_from_root", side_effect=capture):
            result = bc.apply(report)

        self.assertGreaterEqual(result["coverage"], 0.5)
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
