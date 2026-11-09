"""Focused resilience and release-gating tests for the weekly city runner."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from reaiupdate.scripts import refresh_city_brochures_weekly as weekly


RUN_NOW = "2026-09-08T00:00:00Z"


def _args(root: Path) -> SimpleNamespace:
    data_dir = root / "data"
    data_dir.mkdir(exist_ok=True)
    return SimpleNamespace(
        data_dir=data_dir,
        mcp_db=root / "mcp.sqlite",
        news_log=root / "news.jsonl",
        news_days=30,
        research_retries=1,
        research_model="test-model",
        research_provider="gemini",
        min_items=1,
        max_items=6,
        max_age_days=30,
        max_per_neighborhood=2,
    )


class CityBrochureWeeklyTest(unittest.TestCase):
    def test_successful_city_writes_package_and_research_from_mcp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = _args(root)

            def fake_refresh_city_main(argv):
                def option_path(option):
                    return Path(argv[argv.index(option) + 1])

                self.assertNotIn("--schema", argv)
                self.assertNotIn("--city-item-id", argv)
                package = {
                    "shortlist": [{"property_listing_id": "listing-1", "last_updated": RUN_NOW}],
                    "selection": {
                        "policy": {"max_age_days": 30},
                        "eligible_count": 1,
                        "rejected_count": 0,
                        "rejected": [],
                    },
                    "freshness": {"state": "current"},
                }
                plan = {
                    "validation": {"publication_ready": True},
                    "shortlist": {"count": 1},
                    "eligible_count": 1,
                }
                option_path("--output").write_text(json.dumps(package), encoding="utf-8")
                option_path("--plan-output").write_text(json.dumps(plan), encoding="utf-8")
                return 0

            research = {
                "city_name": "Tulum",
                "research_status": "grounded",
                "generated_at": RUN_NOW,
                "market_thesis": "Grounded Tulum thesis.",
            }
            with patch.object(weekly, "build_mcp_city_payload", return_value={}), \
                 patch.object(weekly, "research_city_market", return_value=research), \
                 patch.object(weekly, "refresh_city_main", side_effect=fake_refresh_city_main):
                result = weekly._refresh_city(
                    {"name": "Tulum", "slug": "tulum", "id": "mcp:tulum"},
                    [{"id": "listing-1"}],
                    args,
                    RUN_NOW,
                )

            self.assertEqual(result["status"], "succeeded")
            self.assertTrue(result["publication_ready"])
            self.assertEqual(result["city_source"], "mcp")
            self.assertEqual(result["wix_city_guide_sync"]["status"], "skipped_not_requested")
            self.assertTrue((args.data_dir / "tulum_city_research.json").is_file())
            self.assertTrue((args.data_dir / "tulum_city_brochure_package.json").is_file())

    def test_city_system_exit_is_recorded_as_blocked_and_remaining_city_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "weekly-summary.json"

            def refresh(city, _listings, _args, _now):
                if city["name"] == "Holbox":
                    raise SystemExit("freshness gate blocked this city")
                return {
                    "city": city["name"],
                    "slug": city["slug"],
                    "status": "succeeded",
                    "publication_ready": True,
                    "freshness": {"listing_guard_days": 30, "listing_gate_passed": True},
                }

            with patch.object(
                weekly.mcp_city_source,
                "list_cities",
                return_value=[
                    {"id": "mcp:holbox", "name": "Holbox", "slug": "holbox"},
                    {"id": "mcp:bacalar", "name": "Bacalar", "slug": "bacalar"},
                ],
            ), patch.object(
                weekly.mcp_city_source, "city_listings", return_value=[]
            ), patch.object(
                weekly, "_refresh_city", side_effect=refresh
            ), redirect_stdout(io.StringIO()):
                status = weekly.main(
                    [
                        "--city",
                        "Holbox",
                        "--city",
                        "Bacalar",
                        "--data-dir",
                        str(root / "data"),
                        "--run-summary-output",
                        str(summary_path),
                        "--now",
                        RUN_NOW,
                    ]
                )

            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(status, 2)
        self.assertTrue(summary["completed"])
        self.assertEqual(summary["completion_status"], "partial")
        self.assertEqual(summary["cities_processed"], 2)
        self.assertIsNone(summary["run_error"])
        holbox, bacalar = summary["results"]
        self.assertEqual(holbox["status"], "blocked")
        self.assertEqual(holbox["exception"], {"name": "SystemExit", "message": "freshness gate blocked this city"})
        self.assertTrue(holbox["started_at"])
        self.assertTrue(holbox["completed_at"])
        self.assertEqual(bacalar["status"], "succeeded")
        self.assertTrue(bacalar["started_at"])
        self.assertTrue(bacalar["completed_at"])

    def test_run_level_error_still_persists_completed_attempt_and_exception(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "weekly-summary.json"
            with patch.object(
                weekly.mcp_city_source,
                "list_cities",
                side_effect=RuntimeError("MCP catalog unavailable"),
            ), redirect_stdout(io.StringIO()):
                status = weekly.main(
                    [
                        "--city",
                        "Holbox",
                        "--data-dir",
                        str(root / "data"),
                        "--run-summary-output",
                        str(summary_path),
                    ]
                )
            summary = json.loads(summary_path.read_text(encoding="utf-8"))

        self.assertEqual(status, 2)
        self.assertTrue(summary["completed"])
        self.assertTrue(summary["completed_at"])
        self.assertEqual(summary["completion_status"], "failed")
        self.assertEqual(
            summary["run_error"],
            {"name": "RuntimeError", "message": "MCP catalog unavailable", "stage": "cities"},
        )
        self.assertEqual(summary["results"], [])

    def test_listing_freshness_limit_defaults_to_30_days_and_cannot_be_relaxed(self):
        self.assertEqual(weekly._parser().parse_args([]).max_age_days, 30)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            weekly._parser().parse_args(["--max-age-days", "31"])
        self.assertEqual(weekly._parser().parse_args(["--max-age-days", "14"]).max_age_days, 14)

    def test_failed_refresh_does_not_replace_the_last_city_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = _args(root)
            package_path = args.data_dir / "cancun_city_brochure_package.json"
            package_path.write_text("last-successful-package", encoding="utf-8")

            def fake_refresh_city_main(argv):
                def option_path(option):
                    return Path(argv[argv.index(option) + 1])

                option_path("--plan-output").write_text(
                    json.dumps(
                        {
                            "validation": {"publication_ready": False},
                            "shortlist": {"count": 0},
                            "freshness": {"listing_guard_days": 30, "listing_gate_passed": False},
                        }
                    ),
                    encoding="utf-8",
                )
                raise RuntimeError("live package write failed")

            with patch.object(weekly, "build_mcp_city_payload", return_value={"regions": []}), patch.object(
                weekly,
                "research_city_market",
                return_value={"research_status": "grounded", "source_count": 1, "grounding_source_count": 1},
            ), patch.object(weekly, "refresh_city_main", side_effect=fake_refresh_city_main):
                with self.assertRaisesRegex(RuntimeError, "live package write failed") as context:
                    weekly._refresh_city(
                        {"name": "Cancun", "slug": "cancun", "id": "mcp:cancun"},
                        [{"id": "listing-1"}],
                        args,
                        RUN_NOW,
                    )

            self.assertEqual(package_path.read_text(encoding="utf-8"), "last-successful-package")
            self.assertEqual(context.exception.city_observability["freshness"]["listing_guard_days"], 30)

    def test_blocked_city_is_not_published_and_keeps_its_last_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = _args(root)
            package_path = args.data_dir / "holbox_city_brochure_package.json"
            package_path.write_text("last-successful-holbox-package", encoding="utf-8")

            def fake_refresh_city_main(argv):
                plan_path = Path(argv[argv.index("--plan-output") + 1])
                plan_path.write_text(
                    json.dumps(
                        {
                            "validation": {
                                "publication_ready": False,
                                "issues": [{"code": "shortlist_minimum", "message": "no fresh listings"}],
                            },
                            "shortlist": {"count": 0},
                            "eligible_count": 0,
                            "freshness": {
                                "listing_guard_days": 30,
                                "listing_rejected_freshness_expired": 1,
                                "listing_gate_passed": False,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return 2

            with patch.object(weekly, "build_mcp_city_payload", return_value={"regions": []}), patch.object(
                weekly,
                "research_city_market",
                return_value={"research_status": "grounded", "source_count": 1, "grounding_source_count": 1},
            ), patch.object(weekly, "refresh_city_main", side_effect=fake_refresh_city_main):
                result = weekly._refresh_city(
                    {"name": "Holbox", "slug": "holbox", "id": "mcp:holbox"},
                    [{"id": "listing-1"}],
                    args,
                    RUN_NOW,
                )

            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["publication_ready"])
            self.assertEqual(package_path.read_text(encoding="utf-8"), "last-successful-holbox-package")


class McpCitySourceTest(unittest.TestCase):
    def test_city_key_ignores_accents_and_case(self):
        from reaiupdate import mcp_city_source

        self.assertEqual(mcp_city_source.city_key("Cancún"), mcp_city_source.city_key("CANCUN"))
        self.assertEqual(mcp_city_source.city_key("Playa del Carmen"), "playa del carmen")

    def test_unknown_requested_city_fails_closed(self):
        from reaiupdate import mcp_city_source

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "catalog.db"
            import sqlite3

            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE city_briefs (city_name TEXT)")
            connection.execute("CREATE TABLE developments (slug TEXT, location TEXT, lifecycle_state TEXT)")
            connection.execute("INSERT INTO city_briefs VALUES ('Tulum')")
            connection.execute("INSERT INTO developments VALUES ('aak', 'Tulum', 'active')")
            connection.commit()
            connection.close()

            rows = mcp_city_source.list_cities(db, ["Tulum"])
            self.assertEqual(rows, [{"id": "mcp:tulum", "name": "Tulum", "slug": "tulum"}])
            with self.assertRaises(SystemExit):
                mcp_city_source.list_cities(db, ["Atlantis"])


if __name__ == "__main__":
    unittest.main()
