"""Offline browser regressions for the shared brochure's reading layer.

Run: reai-venv/bin/python -m unittest REAIupdate.webflow.test_city_brochure_reading
from the parent of REAIupdate. All browser network requests are blocked.
"""
import json
from pathlib import Path
import re
import unittest

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from ..scripts.push_city_brochure_html import _prepare_cms_main_html


TEMPLATE = Path(__file__).resolve().parents[1] / "templates/city_brochure_page.html"
PAGE = Path("/CASAMIGO/personal/playa-del-carmen.html")
CSS = Path(__file__).resolve().parents[1] / "templates/city_brochure.css"


class BrochureReadingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text()
        cls.package = json.loads(re.search(
            r"<!-- CITY_PACKAGE_JSON_START -->(.*?)<!-- CITY_PACKAGE_JSON_END -->",
            cls.html, re.S).group(1))
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 1000})
        self.page.route("https://**/*", lambda route: route.abort())
        self.page.route("http://**/*", lambda route: route.abort())
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_function("document.querySelector('main').getAttribute('aria-busy') === 'false'")

    def tearDown(self):
        self.page.close()

    def test_complete_research_and_decimal_values_survive_rendering(self):
        selectors = {
            "investment_position": ".ci-thesis-detail:nth-child(1) .ci-read-core",
            "deep_market_context": ".ci-thesis-detail:nth-child(2) .ci-read-core",
            "regulatory_outlook": ".ci-thesis-detail:nth-child(3) .ci-read-core",
        }
        for key, selector in selectors.items():
            text = re.sub(r"\s+", " ", self.page.locator(selector).text_content())
            # Topic cards re-group sentences but must not drop or rewrite them.
            for sentence in re.split(r"(?<=[.!?])\s+", self.package["research"][key]):
                sentence = sentence.strip()
                if sentence:
                    self.assertIn(sentence, text, f"{key}: {sentence[:60]}")
        # Content is chunked into topic cards rather than one wall of prose.
        self.assertGreaterEqual(self.page.locator(".ci-topic").count(), 6)
        thesis = re.sub(r"\s+", " ", self.page.locator("#market-thesis").text_content())
        for sentence in re.split(r"(?<=[.!?])\s+", self.package["research"]["market_thesis"]):
            if sentence.strip():
                self.assertIn(sentence.strip(), thesis)
        context = self.page.locator(".ci-thesis-detail:nth-child(2)").text_content()
        self.assertIn("11.7%", context)
        self.assertIn("75.3%", context)
        self.assertFalse(self.errors)

    def test_splitter_retains_decimals_urls_and_unpunctuated_tail(self):
        # Exercise the actual template functions without adding a production API.
        source = self.html.split("      function textFromHtml(value) {", 1)[1]
        source = "function textFromHtml(value) {" + source.split("      function sentenceKey", 1)[0]
        result = self.page.evaluate("""source => {
            return new Function(source + '; return sentenceList(arguments[0]);')(
              'Prices rose 11.7%. Occupancy was 75.3%. See https://example.test/a. Final evidence without punctuation'
            );
        }""", source)
        self.assertEqual(result, ["Prices rose 11.7%.", "Occupancy was 75.3%.",
                                  "See https://example.test/a.", "Final evidence without punctuation"])

    def test_history_never_substitutes_weekly_or_global_for_monthly(self):
        presentation = self.package["presentation"]
        display = presentation["history"]["display"]
        # The fake window rail ("3/6/12 months · Unavailable") is gone; the
        # component charts the dated city-scope readings we actually have.
        self.assertEqual(self.page.locator(".ci-history-slot").count(), 0)
        self.assertEqual(self.page.locator(".ci-rail").count(), 0)
        self.assertEqual(self.page.locator(".ci-history-chart").count(), 1)
        self.assertEqual(self.page.locator(".ci-history-bar").count(), len(display))
        # Thin samples are visibly marked instead of printing as equal evidence.
        self.assertGreaterEqual(self.page.locator(".ci-history-bar.is-thin").count(), 1)
        section_text = self.page.locator("#history").text_content()
        self.assertIn("not a repeat-sales index or a forecast", section_text)
        self.assertIn("Latest reading with a robust sample", section_text)
        self.assertIn(f"{presentation['history']['capture_count']} dated city", section_text)
        # No raw combined table and no global benchmark substituted for city rows.
        self.assertEqual(self.page.locator("#history-observations table").count(), 0)
        self.assertNotIn("All tracked cities", self.page.locator("#history-observations").text_content())
        self.assertIn("Global / all tracked cities", self.page.locator("#market-note").inner_text())

    def test_availability_overlap_is_disclosed_not_stacked(self):
        model = self.package["presentation"]["availability"]
        self.assertFalse(model["partition_verified"])
        section = self.page.locator("#availability")
        text = section.text_content()
        self.assertIn("may overlap", text)
        self.assertIn("Availability signals", text)
        # Overlapping development-level signals must not get percentages or a bar.
        self.assertEqual(section.locator(".ci-comp__bar").count(), 0)
        self.assertEqual(section.locator(".ci-comp__pct").count(), 0)
        for signal in model["signals"]:
            self.assertIn(signal["label"], text)

    def test_public_updates_drop_internal_ledger_and_link_only_public_articles(self):
        model = self.package["presentation"]["recent_public_news"]
        grid = self.page.locator("#updates-grid")
        self.assertEqual(grid.locator("article.ci-news-lead").count(), 1 if model else 0)
        self.assertEqual(grid.locator("article.ci-news-row").count(), max(len(model) - 1, 0))
        self.assertEqual(self.page.locator("#updates-ledger").text_content().strip(), "")
        self.assertNotIn("Data ledger", self.page.locator("#updates").text_content())
        for card in grid.locator("article").all():
            self.assertTrue(card.locator("a[href^='https://']").count() >= 1)
        # Raw URL text is gone: the lead title and rows carry the links.
        self.assertEqual(self.page.locator(".ci-news-card__url").count(), 0)
        text = grid.text_content()
        self.assertNotIn("CASAMIGO research pipeline", text)
        self.assertNotIn("MCP catalog", text)

    def test_related_reading_uses_the_city_reference_and_real_links(self):
        model = self.package.get("related_collections") or []
        section = self.page.locator("#related")
        self.assertGreaterEqual(len(model), 1, "Playa del Carmen has city-matched guides")
        self.assertFalse(section.is_hidden())
        cards = section.locator(".ci-related-card")
        self.assertEqual(cards.count(), len(model))
        for card in cards.all():
            link = card.locator("a[href^='https://www.casamigo.net/collections/']")
            self.assertEqual(link.count(), 1)
        # Titles come from the referenced Collections records, not keyword guesses.
        for row in model:
            self.assertIn(row["title"]["en"], section.text_content())

    def test_focus_heading_is_reader_facing_and_cards_are_structured(self):
        self.assertEqual(self.page.locator("#focus-title").inner_text(), "The areas worth a closer look.")
        section_text = self.page.locator("#focus").text_content()
        self.assertNotIn("Only where the data is usable", section_text)
        # No per-area bar: the metric is a labelled stat, not a fake scale.
        self.assertEqual(self.page.locator("#focus .ci-bar").count(), 0)
        self.assertGreaterEqual(self.page.locator(".ci-focus-card").count(), 1)
        cards = self.page.locator(".ci-focus-card")
        self.assertGreaterEqual(cards.first.locator(".ci-focus-stats dt").count(), 2)
        self.assertTrue(cards.first.locator(".ci-focus-card__lead").is_visible())

    def test_native_disclosures_survive_scriptless_cms_and_keep_links(self):
        original = self.page.locator("main").inner_html()
        cleaned = _prepare_cms_main_html(original)
        original_links = [node.get("href") for node in BeautifulSoup(original, "html.parser").select("a")]
        cleaned_links = [node.get("href") for node in BeautifulSoup(cleaned, "html.parser").select("a")]
        self.assertEqual(original_links, cleaned_links)
        context = self.browser.new_context(java_script_enabled=False)
        page = context.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content(f'<style>{CSS.read_text()}</style><main class="ci-generated-city-html">{cleaned}</main>')
        # No expanders: research content must be visible without interaction.
        self.assertEqual(page.locator("details").count(), 0)
        self.assertTrue(page.locator(".ci-thesis-detail .ci-read-lead").first.is_visible())
        self.assertTrue(page.locator(".ci-thesis-detail .ci-topic li").first.is_visible())
        self.assertTrue(page.locator(".ci-force-list li").first.is_visible())
        context.close()

    def test_cms_reading_components_have_computed_style_parity(self):
        cleaned = _prepare_cms_main_html(self.page.locator("main").inner_html())
        cms = self.browser.new_page(viewport={"width": 1440, "height": 1000})
        cms.route("**/*", lambda route: route.abort())
        cms.set_content(f'<style>{CSS.read_text()}</style><main class="ci-generated-city-html">{cleaned}</main>')
        properties = ['color', 'backgroundColor', 'fontSize', 'lineHeight', 'padding', 'borderRadius', 'gridTemplateColumns']
        for selector in ['.ci-thesis-card', '.ci-read-core', '.ci-topic', '.ci-prose',
                          '.ci-brief-point', '.ci-history-chart', '.ci-news-row', '.ci-focus-card',
                          '.ci-related-card']:
            read_style = "(el, properties) => Object.fromEntries(properties.map(p => [p, getComputedStyle(el)[p]]))"
            self.assertEqual(self.page.locator(selector).first.evaluate(read_style, properties),
                             cms.locator(selector).first.evaluate(read_style, properties), selector)
        cms.close()

    def test_decision_read_spans_full_width_above_side_by_side_bull_bear_cases(self):
        layout = self.browser.new_page(viewport={"width": 1440, "height": 900})
        layout.set_content(
            f"<style>{CSS.read_text()}</style>"
            '<main class="ci-generated-city-html"><section class="ci-brief-grid">'
            '<article class="ci-thesis-card" id="decision"><div class="ci-thesis-copy" id="market-thesis">'
            '<div class="ci-prose"><p id="decision-copy">Decision text should use the full black card width.</p>'
            '</div></div></article>'
            '<div class="ci-brief-points"><article class="ci-brief-point" id="bull">Bull case</article>'
            '<article class="ci-brief-point" id="bear">Bear case</article></div>'
            '</section></main>'
        )
        decision = layout.locator("#decision").bounding_box()
        prose = layout.locator("#market-thesis .ci-prose").bounding_box()
        decision_copy = layout.locator("#decision-copy").bounding_box()
        bull = layout.locator("#bull").bounding_box()
        bear = layout.locator("#bear").bounding_box()
        self.assertAlmostEqual(decision["x"], bull["x"], delta=1)
        self.assertAlmostEqual(decision["width"], layout.locator(".ci-brief-grid").bounding_box()["width"], delta=1)
        content_width = layout.locator("#decision").evaluate(
            "el => el.clientWidth - parseFloat(getComputedStyle(el).paddingLeft) - "
            "parseFloat(getComputedStyle(el).paddingRight)"
        )
        self.assertAlmostEqual(prose["width"], content_width, delta=1)
        self.assertEqual(layout.locator("#decision-copy").evaluate("el => getComputedStyle(el).maxWidth"), "none")
        self.assertAlmostEqual(decision_copy["width"], content_width, delta=1)
        self.assertAlmostEqual(bull["y"], bear["y"], delta=1)
        self.assertGreater(bear["x"], bull["x"])

        layout.set_viewport_size({"width": 390, "height": 844})
        bull_mobile = layout.locator("#bull").bounding_box()
        bear_mobile = layout.locator("#bear").bounding_box()
        decision_mobile = layout.locator("#decision").bounding_box()
        prose_mobile = layout.locator("#market-thesis .ci-prose").bounding_box()
        copy_mobile = layout.locator("#decision-copy").bounding_box()
        content_mobile = layout.locator("#decision").evaluate(
            "el => el.clientWidth - parseFloat(getComputedStyle(el).paddingLeft) - "
            "parseFloat(getComputedStyle(el).paddingRight)"
        )
        self.assertAlmostEqual(prose_mobile["width"], content_mobile, delta=1)
        self.assertAlmostEqual(copy_mobile["width"], content_mobile, delta=1)
        self.assertAlmostEqual(decision_mobile["width"], layout.locator(".ci-brief-grid").bounding_box()["width"], delta=1)
        self.assertAlmostEqual(bull_mobile["x"], bear_mobile["x"], delta=1)
        self.assertGreater(bear_mobile["y"], bull_mobile["y"])
        layout.close()

    def test_reading_styles_match_and_mobile_does_not_clip(self):
        pattern = r"/\* BEGIN CITY READING LAYER.*?/\* END CITY READING LAYER \*/"
        self.assertEqual(re.search(pattern, TEMPLATE.read_text(), re.S).group(),
                         re.search(pattern, CSS.read_text(), re.S).group())
        for width in [320, 390, 768, 1440]:
            self.page.set_viewport_size({"width": width, "height": 900})
            self.page.locator("details").evaluate_all("nodes => nodes.forEach(n => n.open = true)")
            overflow = self.page.evaluate("""() => [...document.querySelectorAll('main p, main h2, main h3, main summary')]
                .filter(el => !el.closest('.ci-table-scroll'))
                .filter(el => el.getBoundingClientRect().right > innerWidth + 1 || el.scrollWidth > el.clientWidth + 1)
                .map(el => el.textContent.slice(0, 80))""")
            self.assertEqual(overflow, [], f"Overflow at {width}px")


if __name__ == "__main__":
    unittest.main()
