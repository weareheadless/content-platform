"""Tests for rendering and staging complete localized City CMS pages."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from ..scripts import push_city_brochure_html as migration


class CityBrochureHtmlMigrationTest(unittest.TestCase):
    def test_cms_content_drops_controls_that_require_unavailable_inline_javascript(self):
        html = """
        <main>
          <a href="https://www.casamigo.net/property/a">Open property</a>
          <button data-quick-view="a">Details</button>
          <button data-save-id="a">Save</button>
          <button data-insight-view="tailwinds">More</button>
          <dialog id="listing-modal">Modal</dialog>
          <script>throw new Error('must not execute in CMS Rich Text')</script>
        </main>
        """

        output = migration._prepare_cms_main_html(html)

        self.assertIn('href="https://www.casamigo.net/property/a"', output)
        self.assertIn("Open property", output)
        for forbidden in ("data-quick-view", "data-save-id", "data-insight-view", "<button", "<dialog", "<script"):
            self.assertNotIn(forbidden, output)

    def test_spanish_page_preserves_links_and_untranslated_article_titles(self):
        source_url = "https://publisher.example.test/city-update"
        source = (
            "<main><section><h2>Market overview</h2>"
            f'<a class="ci-no-translate" href="{source_url}">Original article headline</a>'
            "</section></main>"
        )
        output = migration._localized_cms_html(
            "Cancún",
            source,
            {"shortlist": []},
            locale="es",
            translator=lambda values: [f"ES {value}" for value in values],
        )
        root = BeautifulSoup(output, "html.parser").select_one(".ci-generated-city-html")

        self.assertIsNotNone(root)
        self.assertEqual(root.get("lang"), "es")
        self.assertIn("ES Market overview", output)
        self.assertIn("Original article headline", output)
        self.assertIn(f'href="{source_url}"', output)
        self.assertNotIn("<dialog", output)

    def test_stage_preflights_and_verifies_both_locale_variants_without_publishing(self):
        state = {"en-cms": "old English", "es-cms": "Español anterior"}
        calls: list[tuple[str, str, str | None]] = []

        def fake_request(_session, _api_key, method, path, **kwargs):
            locale = (kwargs.get("params") or {}).get("cmsLocaleId")
            calls.append((method, path, locale))
            if method == "GET":
                return {
                    "id": "city-1",
                    "isArchived": False,
                    "lastUpdated": f"{locale}-updated",
                    "fieldData": {"name": "Cancún", "html-content": state[locale]},
                }
            if method == "PATCH":
                locale = kwargs["json"]["cmsLocaleId"]
                state[locale] = kwargs["json"]["fieldData"]["html-content"]
                return {"id": "city-1"}
            raise AssertionError(f"unexpected Webflow method {method}")

        rendered = (
            "Cancún",
            '<main><h1>Cancún</h1><p>Current market overview</p>'
            '<a href="https://publisher.example.test/story">Original article</a></main>',
            {"shortlist": []},
        )
        with tempfile.TemporaryDirectory() as directory, patch.object(
            migration, "_render_middle", return_value=rendered
        ), patch.object(migration, "_request", side_effect=fake_request):
            result = migration.stage_city_html_locales(
                city="Cancún",
                city_item_id="city-1",
                page_path=Path(directory) / "cancun.html",
                collection_id="cities-collection",
                primary_cms_locale_id="en-cms",
                spanish_cms_locale_id="es-cms",
                api_key="test-only",
                session=object(),
                backup_root=Path(directory) / "backups",
                translator=lambda values: [f"ES {value}" for value in values],
            )
            backups = [Path(value) for value in result["backup_paths"].values()]
            backup_contents = [
                json.loads(path.read_text(encoding="utf-8"))["html_content"]
                for path in backups
            ]

        self.assertEqual(result["status"], "staged")
        self.assertFalse(result["published_item"])
        self.assertFalse(result["site_published"])
        self.assertIn('lang="en"', state["en-cms"])
        self.assertIn('lang="es"', state["es-cms"])
        self.assertIn("ES Current market overview", state["es-cms"])
        self.assertIn('href="https://publisher.example.test/story"', state["es-cms"])
        self.assertEqual(backup_contents, ["old English", "Español anterior"])
        self.assertEqual([method for method, _, _ in calls].count("PATCH"), 2)
        self.assertFalse(any(method == "POST" for method, _, _ in calls))
        self.assertTrue(all("cities-collection" in path for _, path, _ in calls))

    def test_failed_second_locale_readback_restores_both_prior_values(self):
        original = {"en-cms": "old English", "es-cms": "Español anterior"}
        state = dict(original)
        patch_count = 0

        def fake_request(_session, _api_key, method, _path, **kwargs):
            nonlocal patch_count
            if method == "GET":
                locale = kwargs["params"]["cmsLocaleId"]
                value = state[locale]
                if locale == "es-cms" and patch_count == 2:
                    value = "incorrect remote readback"
                return {
                    "id": "city-1",
                    "isArchived": False,
                    "fieldData": {"name": "Cancún", "html-content": value},
                }
            if method == "PATCH":
                patch_count += 1
                body = kwargs["json"]
                state[body["cmsLocaleId"]] = body["fieldData"]["html-content"]
                return {"id": "city-1"}
            raise AssertionError(f"unexpected Webflow method {method}")

        rendered = ("Cancún", "<main><p>Current market overview</p></main>", {"shortlist": []})
        with tempfile.TemporaryDirectory() as directory, patch.object(
            migration, "_render_middle", return_value=rendered
        ), patch.object(migration, "_request", side_effect=fake_request):
            with self.assertRaisesRegex(RuntimeError, "restored"):
                migration.stage_city_html_locales(
                    city="Cancún",
                    city_item_id="city-1",
                    page_path=Path(directory) / "cancun.html",
                    primary_cms_locale_id="en-cms",
                    spanish_cms_locale_id="es-cms",
                    api_key="test-only",
                    session=object(),
                    backup_root=Path(directory) / "backups",
                    translator=lambda values: [f"ES {value}" for value in values],
                )

        self.assertEqual(state, original)
        self.assertEqual(patch_count, 4)  # two stage attempts and two rollback patches


if __name__ == "__main__":
    unittest.main()
