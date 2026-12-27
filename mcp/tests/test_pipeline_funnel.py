# -*- coding: utf-8 -*-
"""The pipeline funnel is the owner's first question: where does work stop?

Two properties are pinned here because a dashboard that gets either wrong is
worse than no dashboard:

- **Monotonic.** A development with price facts must also count as documented,
  extracted and mapped. A funnel that grows measures different things at each
  step and silently overstates progress.
- **Explained.** Every drop names a reason, and the reasons add up to the drop.
  "Unknown" is allowed; a loss larger than the reasons given is not.
"""
from __future__ import annotations

import sqlite3
import unittest
from unittest import mock

from mcp_server import db, pipeline_funnel


class StructureTest(unittest.TestCase):
    def test_the_trunk_is_ordered_from_known_to_facts(self):
        keys = [key for key, _label, _predicate in pipeline_funnel.TRUNK]
        self.assertEqual(keys[0], "known")
        self.assertEqual(keys[-1], "facts")

    def test_consumers_are_legs_from_facts_not_a_chain(self):
        """Wix and Casamigo project the same facts; neither depends on the other."""
        legs = {key for key, _label, _predicate in pipeline_funnel.LEGS}
        self.assertIn("wix", legs)
        self.assertIn("casamigo", legs)
        trunk = {key for key, _label, _predicate in pipeline_funnel.TRUNK}
        self.assertNotIn("wix", trunk)
        self.assertNotIn("casamigo", trunk)

    def test_every_transition_has_its_own_reasons(self):
        """A generic reason list would attribute earlier losses to later steps."""
        steps = [key for key, _label, _predicate in pipeline_funnel.TRUNK]
        for previous, current in zip(steps, steps[1:]):
            self.assertIn((previous, current), pipeline_funnel.DROP_REASONS,
                          f"{previous} -> {current} has no reasons")


class LiveFunnelTest(unittest.TestCase):
    """Exercise the real schema with a mix of scanned and imported data."""

    def setUp(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        patcher = mock.patch.object(db, "get_conn", return_value=conn)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        for slug in ("archived", "unmapped", "imported", "empty", "complete"):
            conn.execute(
                """INSERT INTO developments (slug, name, lifecycle_state, created_at, updated_at)
                   VALUES (?, ?, ?, 'now', 'now')""",
                (slug, slug, "archived" if slug == "archived" else "active"))
            if slug != "unmapped":
                conn.execute(
                    """INSERT INTO development_drive_mappings
                       (dev_slug, folder_id, folder_url, mapping_state, source, revision,
                        is_current, created_at, updated_at)
                       VALUES (?, ?, ?, 'verified', 'test', 1, 1, 'now', 'now')""",
                    (slug, slug, slug))
            if slug in {"empty", "complete"}:
                conn.execute(
                    """INSERT INTO drive_scan_attempts (dev_slug, snapshot_status, attempted_at)
                       VALUES (?, 'complete', 'now')""", (slug,))
            if slug != "empty":
                conn.execute(
                    """INSERT INTO documents (dev_slug, drive_file_id, doc_type, created_at)
                       VALUES (?, 'f', 'price_list', 'now')""", (slug,))
                conn.execute(
                    """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, created_at)
                       VALUES (?, 'f', 'price_list', '{}', 'now')""", (slug,))
                conn.execute(
                    """INSERT INTO price_sqm (dev_slug, drive_file_id, created_at, updated_at)
                       VALUES (?, 'f', 'now', 'now')""", (slug,))

    def test_imports_do_not_skip_stages_or_inflate_consumer_denominators(self):
        result = pipeline_funnel.funnel()
        self.assertEqual([s["count"] for s in result["steps"]], [5, 4, 3, 2, 1, 1, 1])
        self.assertEqual([d["reasons"][0]["key"] for d in result["drops"] if d["lost"]],
                         ["archived", "no_mapping", "never_scanned", "no_files"])
        self.assertTrue(all(leg["of"] == 1 for leg in result["consumers"]))

    def test_every_step_is_monotonic(self):
        self.assertEqual(pipeline_funnel.monotonic_problems(), [])

    def test_no_step_count_is_negative(self):
        for step in pipeline_funnel.funnel()["steps"]:
            self.assertGreaterEqual(step["count"], 0, step["key"])

    def test_every_drop_is_fully_attributed(self):
        result = pipeline_funnel.funnel()
        for drop in result["drops"]:
            explained = sum(reason["count"] for reason in drop["reasons"])
            self.assertEqual(
                explained, drop["lost"],
                f"{drop['from']} -> {drop['to']}: {drop['lost']} lost, "
                f"{explained} explained")

    def test_every_consumer_leg_is_attributed(self):
        for leg in pipeline_funnel.funnel()["consumers"]:
            explained = sum(reason["count"] for reason in leg["reasons"])
            self.assertEqual(explained, leg["lost"],
                             f"{leg['key']}: {leg['lost']} lost, {explained} explained")

    def test_consumers_cannot_exceed_the_facts_they_project(self):
        for leg in pipeline_funnel.funnel()["consumers"]:
            self.assertLessEqual(leg["count"], leg["of"], leg["key"])


if __name__ == "__main__":
    unittest.main()
