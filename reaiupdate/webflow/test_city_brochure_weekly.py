"""Focused resilience and publication-gating tests for the weekly City runner."""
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

from REAIupdate.scripts import refresh_city_brochures_weekly as weekly


RUN_NOW = "2026-09-08T00:00:00Z"


class _FakeSource:
    def __init__(self, *_args, **_kwargs):
        self.session = object()

    def get_site(self, _site_id):
        return {}

    def get_collection(self, collection_id):
        return {"id": collection_id, "fields": []}

    def list_items(self, collection_id, _locale_ids=None):
        if collection_id == "cities":
            return [
                {"id": "holbox-id", "fieldData": {"name": "Holbox", "slug": "holbox"}},
                {"id": "bacalar-id", "fieldData": {"name": "Bacalar", "slug": "bacalar"}},
            ]
        return []


class CityBrochureWeeklyTest(unittest.TestCase):
    def test_successful_published_city_brief_triggers_existing_wix_city_guide_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            page_dir = root / "pages"
            data_dir.mkdir()
            args = SimpleNamespace(
                data_dir=data_dir,
                page_dir=page_dir,
                mcp_db=root / "mcp.sqlite",
                news_log=root / "news.jsonl",
                news_days=30,
                research_retries=1,
                research_model="test-model",
                page_template=root / "template.html",
                min_items=1,
                max_items=6,
                max_age_days=30,
                max_per_neighborhood=2,
                stage_locales=True,
                html_backup_dir=root / "backups",
            )

            def fake_refresh_city_main(argv):
                def option_path(option):
                    return Path(argv[argv.index(option) + 1])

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
                    "page_generation": {"state": "generated"},
                }
                option_path("--output").write_text(json.dumps(package), encoding="utf-8")
                option_path("--plan-output").write_text(json.dumps(plan), encoding="utf-8")
                option_path("--field-payload-output").write_text("{}", encoding="utf-8")
                return 0

            research = {
                "city_name": "Tulum", "research_status": "grounded",
                "generated_at": RUN_NOW, "market_thesis": "Grounded Tulum thesis.",
            }
            with patch.object(weekly, "build_mcp_city_payload", return_value={}), \
                 patch.object(weekly, "research_city_market", return_value=research), \
                 patch.object(weekly, "refresh_city_main", side_effect=fake_refresh_city_main), \
                 patch.object(
                     weekly, "stage_city_html_locales",
                     return_value={"status": "published", "published_item": True},
                 ), patch.object(
                     weekly, "sync_existing_city_guide",
                     return_value={"status": "updated", "verified": True},
                 ) as wix_sync:
                result = weekly._refresh_city(
                    object(),
                    {"name": "Tulum", "slug": "tulum", "id": "tulum-id"},
                    [{"fieldData": {"city-2": {"id": "tulum-id"}}}],
                    data_dir / "cities_schema.json",
                    args,
                    RUN_NOW,
                    cities_collection_id="cities",
                    primary_cms_locale_id="en-cms",
                    spanish_cms_locale_id="es-cms",
                    staging_session=object(),
                    api_key="test-only",
                )

        self.assertEqual(result["status"], "published")
        self.assertEqual(result["wix_city_guide_sync"]["status"], "updated")
        wix_sync.assert_called_once_with("Tulum", research, dry_run=False)

    def test_city_system_exit_is_recorded_as_blocked_and_remaining_city_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "weekly-summary.json"

            def refresh(_source, city, *_args, **_kwargs):
                if city["name"] == "Holbox":
                    raise SystemExit("freshness gate blocked this city")
                return {
                    "city": city["name"],
                    "slug": city["slug"],
                    "city_item_id": city["id"],
                    "status": "succeeded",
                    "publication_ready": True,
                    "freshness": {"listing_guard_days": 30, "listing_gate_passed": True},
                }

            with patch.dict(
                os.environ,
                {
                    "WEBFLOW_API_KEY": "test-only",
                    "WEBFLOW_CITIES_COLLECTION_ID": "cities",
                    "WEBFLOW_PROPERTY_LISTINGS_COLLECTION_ID": "listings",
                },
            ), patch.object(weekly, "WebflowCmsSource", _FakeSource), patch.object(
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
        class FailingSource(_FakeSource):
            def get_site(self, _site_id):
                raise RuntimeError("Webflow preflight unavailable")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "weekly-summary.json"
            with patch.dict(
                os.environ,
                {
                    "WEBFLOW_API_KEY": "test-only",
                    "WEBFLOW_CITIES_COLLECTION_ID": "cities",
                    "WEBFLOW_PROPERTY_LISTINGS_COLLECTION_ID": "listings",
                },
            ), patch.object(weekly, "WebflowCmsSource", FailingSource), redirect_stdout(io.StringIO()):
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
            {"name": "RuntimeError", "message": "Webflow preflight unavailable", "stage": "webflow_preflight"},
        )
        self.assertEqual(summary["results"][0]["status"], "not_started")
        self.assertEqual(summary["results"][0]["city"], "Holbox")

    def test_listing_freshness_limit_defaults_to_30_days_and_cannot_be_relaxed(self):
        self.assertEqual(weekly._parser().parse_args([]).max_age_days, 30)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            weekly._parser().parse_args(["--max-age-days", "31"])
        self.assertEqual(weekly._parser().parse_args(["--max-age-days", "14"]).max_age_days, 14)

    def test_failed_locale_publication_does_not_replace_the_last_city_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            data_dir.mkdir()
            package_path = data_dir / "cancun_city_brochure_package.json"
            package_path.write_text("last-successful-package", encoding="utf-8")
            args = SimpleNamespace(
                data_dir=data_dir,
                page_dir=root / "pages",
                mcp_db=root / "mcp.sqlite",
                news_log=root / "news.jsonl",
                news_days=30,
                research_retries=1,
                research_model="test-model",
                page_template=root / "template.html",
                min_items=1,
                max_items=6,
                max_age_days=30,
                max_per_neighborhood=2,
                stage_locales=True,
                html_backup_dir=root / "backups",
            )

            def fake_refresh_city_main(argv):
                def option_path(option):
                    return Path(argv[argv.index(option) + 1])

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
                    "page_generation": {"state": "generated"},
                }
                option_path("--output").write_text(json.dumps(package), encoding="utf-8")
                option_path("--plan-output").write_text(json.dumps(plan), encoding="utf-8")
                option_path("--field-payload-output").write_text("{}", encoding="utf-8")
                return 0

            with patch.object(weekly, "build_mcp_city_payload", return_value={"regions": []}), patch.object(
                weekly,
                "research_city_market",
                return_value={"research_status": "grounded", "source_count": 1, "grounding_source_count": 1},
            ), patch.object(weekly, "refresh_city_main", side_effect=fake_refresh_city_main), patch.object(
                weekly, "stage_city_html_locales", side_effect=RuntimeError("live publish verification failed")
            ) as publish:
                with self.assertRaisesRegex(RuntimeError, "live publish verification failed") as context:
                    weekly._refresh_city(
                        object(),
                        {"name": "Cancun", "slug": "cancun", "id": "cancun-id"},
                        [{"fieldData": {"city-2": {"id": "cancun-id"}}}],
                        data_dir / "cities_schema.json",
                        args,
                        RUN_NOW,
                        cities_collection_id="cities",
                        primary_cms_locale_id="en-cms",
                        spanish_cms_locale_id="es-cms",
                        staging_session=object(),
                        api_key="test-only",
                    )

            self.assertEqual(package_path.read_text(encoding="utf-8"), "last-successful-package")
            self.assertTrue(publish.call_args.kwargs["publish"])
            self.assertEqual(context.exception.city_observability["freshness"]["listing_guard_days"], 30)

    def test_blocked_city_is_not_published_and_keeps_its_last_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            data_dir.mkdir()
            package_path = data_dir / "holbox_city_brochure_package.json"
            package_path.write_text("last-successful-holbox-package", encoding="utf-8")
            args = SimpleNamespace(
                data_dir=data_dir,
                page_dir=root / "pages",
                mcp_db=root / "mcp.sqlite",
                news_log=root / "news.jsonl",
                news_days=30,
                research_retries=1,
                research_model="test-model",
                page_template=root / "template.html",
                min_items=1,
                max_items=6,
                max_age_days=30,
                max_per_neighborhood=2,
                stage_locales=True,
                html_backup_dir=root / "backups",
            )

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
            ), patch.object(weekly, "refresh_city_main", side_effect=fake_refresh_city_main), patch.object(
                weekly, "stage_city_html_locales"
            ) as publish:
                result = weekly._refresh_city(
                    object(),
                    {"name": "Holbox", "slug": "holbox", "id": "holbox-id"},
                    [{"fieldData": {"city-2": {"id": "holbox-id"}}}],
                    data_dir / "cities_schema.json",
                    args,
                    RUN_NOW,
                    cities_collection_id="cities",
                    primary_cms_locale_id="en-cms",
                    spanish_cms_locale_id="es-cms",
                    staging_session=object(),
                    api_key="test-only",
                )

            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["publication_ready"])
            self.assertEqual(result["freshness"]["listing_rejected_freshness_expired"], 1)
            self.assertEqual(package_path.read_text(encoding="utf-8"), "last-successful-holbox-package")
            publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
