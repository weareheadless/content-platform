"""The scheduled generators must complete without any Webflow call in site mode.

These run under the generator virtualenv, which has the provider SDKs but not
pytest, so they use ``unittest`` and are also collected by pytest.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["PUBLISH_TARGET"] = "site"

from intelligence import daily_dashboard_generator as dashboard  # noqa: E402
from intelligence import generate_daily_pickv2 as daily_pick  # noqa: E402
from intelligence import weekly_report_generator as weekly  # noqa: E402
from lib import site_publish  # noqa: E402


def candidate(**overrides):
    value = {
        "dev_name": "Luna",
        "webflow_id": "listing-id",
        "property_url": "https://www.casamigo.net/property/luna-playa-del-carmen",
        "images": [
            "https://static.casamigo.net/photo-1.webp",
            "https://static.casamigo.net/photo-2.webp",
            "https://static.casamigo.net/photo-3.webp",
        ],
        "unit_price_usd": 461319.0,
        "size_m2": 106.0,
        "price_m2": 4370.0,
        "market_m2": 4813.0,
        "delta_pct": -9.2,
        "u_type": "1 Bed",
        "city": "Playa del Carmen",
    }
    value.update(overrides)
    return value


def copy():
    return {
        "en": {"title": "Luna: Value Play", "body": "A strong value entry.", "cta": "View Full Analysis"},
        "es": {"title": "Luna: oportunidad", "body": "Una oportunidad.", "cta": "Ver análisis"},
    }


WEBFLOW_ONLY = (
    "debug_print_collection_state",
    "force_field_localization",
    "get_site_locales",
    "fetch_active_webflow_listing",
    "webflow_listing_has_locale",
    "find_or_create_golden_record",
    "verify_staged_locales",
    "publish_webflow_items",
    "mark_locales_as_draft",
)


class DailyPickSiteMode(unittest.TestCase):
    def test_run_completes_for_both_locales_without_webflow(self):
        with tempfile.TemporaryDirectory() as temporary:
            guards = [patch.object(daily_pick, name, side_effect=AssertionError(f"Webflow call: {name}"))
                      for name in WEBFLOW_ONLY]
            with patch.object(site_publish, "DATA_ROOT", Path(temporary)), \
                    patch.object(daily_pick, "configure_gemini"), \
                    patch.object(daily_pick, "load_exchange_rates", return_value={}), \
                    patch.object(daily_pick, "load_history", return_value={}), \
                    patch.object(daily_pick, "build_sql_benchmarks", return_value={}), \
                    patch.object(daily_pick, "scan_sql_developments", return_value=[candidate()]), \
                    patch.object(daily_pick, "calculate_analyst_score", return_value=1.0), \
                    patch.object(daily_pick, "generate_analyst_content_multilingual", return_value=copy()), \
                    patch.object(daily_pick, "save_history") as history:
                for guard in guards:
                    guard.start()
                try:
                    daily_pick.run_daily_pick()
                finally:
                    for guard in guards:
                        guard.stop()
                published = site_publish.read_dataset("daily-pick")
            self.assertEqual(set(published), {"en", "es"})
            self.assertIn("alpha-wrapper", published["en"]["html"])
            self.assertIn("alpha-wrapper", published["es"]["html"])
            self.assertEqual(published["es"]["propertyUrl"],
                             "https://www.casamigo.net/property/luna-playa-del-carmen")
            self.assertNotEqual(published["en"]["html"], published["es"]["html"])
            history.assert_called_once()

    def test_site_candidate_rejects_unverifiable_picks(self):
        self.assertTrue(daily_pick.prepare_alpha_candidate_site(candidate()))
        self.assertFalse(daily_pick.prepare_alpha_candidate_site(candidate(images=["https://x.test/a.webp"])))
        self.assertFalse(daily_pick.prepare_alpha_candidate_site(candidate(property_url="https://www.casamigo.net/")))
        self.assertFalse(daily_pick.prepare_alpha_candidate_site(candidate(price_m2=0)))


class WeeklyReportSiteMode(unittest.TestCase):
    def test_publishes_both_locales_without_webflow(self):
        def fake_stage(**kwargs):
            # Tests must never write to the live tenant.
            return {"documentId": 7, "slug": kwargs["slug"], "draftHash": "sha256:" + "b" * 64,
                    "status": "draft", "locales": ["en", "es"], "published": False}

        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(site_publish, "DATA_ROOT", Path(temporary)), \
                    patch.object(weekly, "decorate_article_html", side_effect=lambda html: html), \
                    patch.object(weekly, "normalize_market_brief_links", side_effect=lambda html, items: html), \
                    patch.object(weekly, "translate_batch_with_gemini",
                                 side_effect=lambda texts: [f"ES:{text}" for text in texts]), \
                    patch.object(weekly, "translate_html_safely", side_effect=lambda html: f"<p>ES</p>{html}"), \
                    patch("reaiupdate.lib.payload_weekly_draft.stage_weekly_draft", side_effect=fake_stage):
                ok = weekly.publish_weekly_report(
                    {"title": "Weekly brief", "summary": "Summary", "html_body": "<p>Body</p>"},
                    "https://static.casamigo.net/cover.jpg")
                published = site_publish.read_dataset("weekly-report")
            self.assertTrue(ok)
            self.assertIsNone(published, "an unapproved draft must not reach the public dataset")

    def test_untranslated_spanish_stops_the_run_instead_of_shipping_english(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(site_publish, "DATA_ROOT", Path(temporary)), \
                    patch.object(weekly, "decorate_article_html", side_effect=lambda html: html), \
                    patch.object(weekly, "normalize_market_brief_links", side_effect=lambda html, items: html), \
                    patch.object(weekly, "translate_batch_with_gemini", side_effect=lambda texts: texts), \
                    patch.object(weekly, "translate_html_safely", side_effect=lambda html: html):
                ok = weekly.publish_weekly_report(
                    {"title": "Weekly brief", "summary": "Summary", "html_body": "<p>Body</p>"}, None)
                published = site_publish.read_dataset("weekly-report")
            self.assertFalse(ok, "an English body under a Spanish heading is not a bilingual edition")
            self.assertIsNone(published, "a failed translation must stage nothing")

    def test_a_translated_brief_is_staged_as_a_payload_draft(self):
        staged = {}

        def fake_stage(**kwargs):
            staged.update(kwargs)
            return {"documentId": 42, "slug": kwargs["slug"], "draftHash": "sha256:" + "a" * 64,
                    "status": "draft", "locales": ["en", "es"], "published": False}

        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(site_publish, "DATA_ROOT", Path(temporary)), \
                    patch.object(weekly, "decorate_article_html", side_effect=lambda html: html), \
                    patch.object(weekly, "normalize_market_brief_links", side_effect=lambda html, items: html), \
                    patch.object(weekly, "translate_batch_with_gemini", side_effect=lambda texts: [f"ES {t}" for t in texts]), \
                    patch.object(weekly, "translate_html_safely", side_effect=lambda html: html.replace("Body", "Cuerpo")), \
                    patch("reaiupdate.lib.payload_weekly_draft.stage_weekly_draft", side_effect=fake_stage):
                ok = weekly.publish_weekly_report(
                    {"title": "Weekly brief", "summary": "Summary", "html_body": "<p>Body</p>"}, None)
                published = site_publish.read_dataset("weekly-report")
                waiting = site_publish.read_dataset("weekly-report-staged")
            self.assertTrue(ok)
            self.assertTrue(staged["es_html"].strip())
            self.assertEqual(staged["slug"][:13], "weekly-brief-")
            self.assertFalse(staged.get("published", False))
            self.assertIsNone(published, "staging never writes the public dataset")
            self.assertFalse(waiting["en"]["published"], "the staged edition waits for publication")
            self.assertEqual(waiting["en"]["payloadDocumentId"], 42)

    def test_city_baselines_come_from_the_sql_store(self):
        cities, urls = weekly.site_city_reports()
        self.assertTrue(cities, "the SQL research store should hold city baselines")
        for city in cities:
            self.assertTrue(urls[city].startswith("https://www.casamigo.net/cities/"))


class DashboardSiteMode(unittest.TestCase):
    def test_publishes_dataset_and_reads_catalog_without_webflow(self):
        properties = dashboard.get_published_properties()
        self.assertTrue(properties, "the SQL catalog should list active developments")
        pulses = dashboard.fetch_recent_promo_pulses()
        self.assertIsInstance(pulses, list)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(site_publish, "DATA_ROOT", Path(temporary)):
                published = dashboard.push_dashboard_to_webflow(
                    {"title": "Live screener", "html_body": "<div class='reai-terminal'></div>"})
                stored = site_publish.read_dataset("daily-dashboard")
            self.assertTrue(published)
            self.assertEqual(stored["title"], "Live screener")
            self.assertTrue(stored["slug"].startswith("live-screener-"))

    def test_missing_payload_is_a_failure_not_an_empty_dataset(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(site_publish, "DATA_ROOT", Path(temporary)), \
                    patch.object(site_publish, "read_dataset", return_value={"html": "different"}):
                self.assertFalse(dashboard.push_dashboard_to_webflow(
                    {"title": "Live screener", "html_body": "<div></div>"}))


if __name__ == "__main__":
    unittest.main()
