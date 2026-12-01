"""The weekly brief is the article's specification, and it is testable.

The 2026-W49 piece shipped as a survey of quotations because the brief it was
written from was one boilerplate sentence: no figures, no markets, no thesis, and
no reader defined — so the review pass, which only runs when the brief names a
reader or an action, never ran at all. These tests hold the builder to the
properties that made W48 good and W49 bad.

Run from /srv/content-platform:

    PYTHONPATH=/srv/content-platform:/srv/content-platform/reaiupdate \
        python -m unittest reaiupdate.scripts.test_build_editorial_brief
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from reaiupdate.scripts import build_editorial_brief as builder

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

REPORTING = (
    "Quintana Roo / Cancún Ventas inmobiliarias se desaceleran en la Riviera Maya. "
    "En el segmento residencial turístico, la desaceleración se estimó hasta en un "
    "15 por ciento, comentó Wilberth Jiménez."
)


def _packet(city: str, **overrides) -> dict:
    payload = {
        "city_name": city,
        "generated_at": "2026-11-30T00:00:00Z",
        "market_state": "Corrective, oversupplied",
        "market_thesis": (
            "Tulum is in a demand-driven correction: tourism and air connectivity "
            "have fallen, leaving an oversupply of vacation-oriented condos."
        ),
        "deep_market_context": (
            "Official tourism figures show a 45.0% decline in international air "
            "arrivals to Tulum, and hotel occupancy averaged 63.7% this year."
        ),
        "headwinds": [
            {"text": "International air arrivals fell 45.0% in January-August 2026."},
            {"text": "Airlines cut 27-30% of capacity versus end-2024."},
        ],
        "news": [
            {
                "title": "Ventas inmobiliarias se desaceleran en la Riviera Maya durante 2026",
                "public_url": "https://poresto.com/quintana-roo/cancun/2026/11/29/ventas.html",
                "published_at": "2026-11-28T16:00:00Z",
                "publisher": "Por Esto!",
                # The scraper leaves its markdown in, which used to reach the brief.
                "investor_summary": "#### Quintana Roo / Cancún # " + REPORTING,
            }
        ],
    }
    payload.update(overrides)
    return payload


class Room:
    """A data directory holding this week's packets."""

    def __init__(self, cities=("Tulum",)):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        for city in cities:
            name = f"{builder._city_key(city)}_city_research.json"
            (self.root / name).write_text(
                json.dumps(_packet(city), ensure_ascii=False), encoding="utf-8"
            )

    def brief(self) -> dict:
        return builder.build_brief(self.root, now=NOW, site_id="56c47f5c")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._dir.cleanup()


class BriefTest(unittest.TestCase):
    def test_the_angle_carries_the_figures_the_evidence_states(self):
        with Room() as room:
            angle = room.brief()["topic"]["angle"]
        self.assertIn("15 por ciento", angle)
        # A number with a unit from the research narrative, not only the lead.
        self.assertIn("45.0%", angle)

    def test_the_angle_states_what_the_market_is(self):
        with Room() as room:
            angle = room.brief()["topic"]["angle"]
        self.assertIn("corrective, oversupplied", angle.lower())
        self.assertIn("demand-driven correction", angle)

    def test_the_scrapers_markdown_never_reaches_the_brief(self):
        with Room() as room:
            brief = room.brief()
        blob = json.dumps(brief, ensure_ascii=False)
        self.assertNotIn("####", blob)
        self.assertNotIn("## ", blob)

    def test_the_brief_defines_a_reader_so_the_review_pass_runs(self):
        """Without these the gate is skipped, which is how W49 passed."""

        with Room() as room:
            brief = room.brief()
        self.assertTrue(brief["business"]["audience"].strip())
        self.assertTrue(brief["requirements"]["action"].strip())
        self.assertTrue(brief["business"]["topics"])
        self.assertTrue(brief["business"]["services"])

    def test_a_packet_with_no_quantity_is_refused_not_padded(self):
        """A survey is what a brief with nothing to measure produces.

        Refusing is the industrial behaviour: the run is reported, not filled
        with prose that has no evidence behind it.
        """
        with Room(cities=()) as room:
            (room.root / "tulum_city_research.json").write_text(
                json.dumps(_packet("Tulum", deep_market_context="", headwinds=[],
                                   news=[{
                                       "title": "Something happened in Tulum",
                                       "public_url": "https://example.com/a",
                                       "published_at": "2026-11-28T16:00:00Z",
                                       "investor_summary": "A report with no numbers in it at all.",
                                   }]), ensure_ascii=False),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit):
                room.brief()

    def test_the_brief_points_at_the_headless_project(self):
        with Room() as room:
            brief = room.brief()
        self.assertEqual(brief["destination"]["site_id"], "56c47f5c")
        self.assertEqual(brief["destination"]["adapter"], "wix_blog")

    def test_two_locales_and_a_real_length_floor(self):
        with Room() as room:
            brief = room.brief()
        self.assertEqual(brief["locales"], ["en", "es"])
        self.assertGreaterEqual(brief["policy"]["min_words"], 900)

    def test_the_source_urls_are_the_week_reporting(self):
        with Room() as room:
            brief = room.brief()
        self.assertIn(
            "https://poresto.com/quintana-roo/cancun/2026/11/29/ventas.html",
            brief["evidence"]["source_urls"],
        )
        self.assertGreaterEqual(brief["evidence"]["min_sources"], 3)


if __name__ == "__main__":
    unittest.main()
