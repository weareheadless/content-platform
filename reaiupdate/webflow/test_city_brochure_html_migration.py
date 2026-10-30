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

    def test_translation_retries_omitted_gemini_keys_with_smaller_batches(self):
        calls = []

        class GeminiResearchError(RuntimeError):
            pass

        def translator(values):
            calls.append(list(values))
            if len(values) > 1:
                raise GeminiResearchError("Spanish City Brief translation omitted text key 1")
            return [f"ES {values[0]}"]

        translated = migration.translate_html_fields(
            {"html-content": "<p>Alpha</p><p>Bravo</p><p>Charlie</p>"},
            translator,
        )

        self.assertIn("ES Alpha", translated["html-content"])
        self.assertIn("ES Bravo", translated["html-content"])
        self.assertIn("ES Charlie", translated["html-content"])
        self.assertGreater(len(calls), 1)
        self.assertTrue(all(len(batch) == 1 for batch in calls[-2:]))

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

    def test_publish_stages_and_verifies_only_the_existing_city_locale_variants(self):
        draft = {"en-cms": "old English", "es-cms": "Español anterior"}
        live = dict(draft)
        calls: list[tuple[str, str, dict]] = []

        def fake_request(_session, _api_key, method, path, **kwargs):
            calls.append((method, path, kwargs))
            locale = (kwargs.get("params") or {}).get("cmsLocaleId")
            if method == "GET":
                source = live if path.endswith("/live") else draft
                return {
                    "id": "city-1",
                    "isArchived": False,
                    "lastUpdated": f"{locale}-updated",
                    "fieldData": {"name": "Cancún", "html-content": source[locale]},
                }
            if method == "PATCH":
                body = kwargs["json"]
                draft[body["cmsLocaleId"]] = body["fieldData"]["html-content"]
                return {"id": "city-1"}
            if method == "POST":
                for locale_id in kwargs["json"]["items"][0]["cmsLocaleIds"]:
                    live[locale_id] = draft[locale_id]
                return {"publishedItemIds": ["city-1"]}
            raise AssertionError(f"unexpected Webflow method {method}")

        rendered = (
            "Cancún",
            "<main><h1>Cancún</h1><p>Current market overview</p></main>",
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
                publish=True,
            )

        self.assertEqual(result["status"], "published")
        self.assertTrue(result["published_item"])
        self.assertFalse(result["site_published"])
        self.assertTrue(all(result["locales"][locale]["live_verified"] for locale in ("en", "es")))
        self.assertEqual(live, draft)
        publish_calls = [call for call in calls if call[0] == "POST"]
        self.assertEqual(len(publish_calls), 1)
        self.assertEqual(publish_calls[0][1], "/collections/cities-collection/items/publish")
        self.assertEqual(
            publish_calls[0][2]["json"],
            {"items": [{"id": "city-1", "cmsLocaleIds": ["en-cms", "es-cms"]}]},
        )
        self.assertEqual(sum(method == "GET" and path.endswith("/live") for method, path, _ in calls), 4)

    def test_failed_live_readback_restores_staged_and_live_locale_content(self):
        original = {"en-cms": "old English", "es-cms": "Español anterior"}
        draft = dict(original)
        live = dict(original)
        publish_count = 0

        def fake_request(_session, _api_key, method, path, **kwargs):
            nonlocal publish_count
            locale = (kwargs.get("params") or {}).get("cmsLocaleId")
            if method == "GET":
                source = live if path.endswith("/live") else draft
                return {
                    "id": "city-1",
                    "isArchived": False,
                    "fieldData": {"name": "Cancún", "html-content": source[locale]},
                }
            if method == "PATCH":
                body = kwargs["json"]
                draft[body["cmsLocaleId"]] = body["fieldData"]["html-content"]
                return {"id": "city-1"}
            if method == "POST":
                publish_count += 1
                locale_ids = kwargs["json"]["items"][0]["cmsLocaleIds"]
                # Simulate a partial live publish on the first call. The retry
                # after rollback publishes the restored content for both locales.
                for locale_id in locale_ids if publish_count > 1 else locale_ids[:1]:
                    live[locale_id] = draft[locale_id]
                return {"publishedItemIds": ["city-1"]}
            raise AssertionError(f"unexpected Webflow method {method}")

        rendered = ("Cancún", "<main><p>New overview</p></main>", {"shortlist": []})
        with tempfile.TemporaryDirectory() as directory, patch.object(
            migration, "_render_middle", return_value=rendered
        ), patch.object(migration, "_request", side_effect=fake_request):
            with self.assertRaisesRegex(RuntimeError, "staged variants were restored"):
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
                    publish=True,
                )

        self.assertEqual(draft, original)
        self.assertEqual(live, original)
        self.assertEqual(publish_count, 2)

    def test_publish_refuses_to_publish_unrelated_staged_cms_fields(self):
        draft = {
            "en-cms": {"name": "Cancún", "html-content": "old English", "seo-title": "draft title"},
            "es-cms": {"name": "Cancún", "html-content": "Español anterior", "seo-title": "título borrador"},
        }
        live = {
            "en-cms": {"name": "Cancún", "html-content": "old English", "seo-title": "live title"},
            "es-cms": {"name": "Cancún", "html-content": "Español anterior", "seo-title": "título live"},
        }
        writes = []

        def fake_request(_session, _api_key, method, path, **kwargs):
            locale = (kwargs.get("params") or {}).get("cmsLocaleId")
            if method == "GET":
                source = live if path.endswith("/live") else draft
                return {"id": "city-1", "isArchived": False, "fieldData": source[locale]}
            writes.append((method, path, kwargs))
            raise AssertionError("publication must stop before any write")

        rendered = ("Cancún", "<main><p>Current market overview</p></main>", {"shortlist": []})
        with tempfile.TemporaryDirectory() as directory, patch.object(
            migration, "_render_middle", return_value=rendered
        ), patch.object(migration, "_request", side_effect=fake_request):
            with self.assertRaisesRegex(RuntimeError, "unpublished changes"):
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
                    publish=True,
                )

        self.assertEqual(writes, [])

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
