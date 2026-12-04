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

import unittest

from mcp_server import pipeline_funnel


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
    """Runs against the catalog; the invariants are structural, not numeric."""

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
