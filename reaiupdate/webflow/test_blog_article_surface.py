"""Offline regressions for the Blog Posts reading layer."""

import json
import unittest

from bs4 import BeautifulSoup

from webflow.blog_article_surface import (
    build_live_snapshot,
    decorate_article_html,
    inject_live_context,
    normalize_market_brief_links,
    public_listing_url,
    public_source_url,
    remove_live_context,
)


ARTICLE = """
<div style="background-color: #111111; color: #ffffff; padding: 32px;">
  <h4>Executive Summary</h4><p>Summary</p>
</div>
<div style="display: flex; flex-wrap: wrap; gap: 48px; align-items: flex-start;">
  <div><h2 id="thesis-1">Thesis One</h2><p>Body</p></div>
  <div><h5>Targeted Acquisitions</h5></div>
</div>
<div style="background-color: #fff6f0;"><h4>Translation</h4><p>Plain English</p></div>
<h2 id="market-briefs">Weekly Market Briefs</h2>
<div><ul><li>Brief</li></ul></div>
"""


class BlogArticleSurfaceTest(unittest.TestCase):
    def test_decoration_adds_stable_classes_without_removing_content(self):
        result = decorate_article_html(ARTICLE)
        soup = BeautifulSoup(result, "html.parser")

        self.assertEqual(soup.select_one(".casa-blog-summary").get_text(strip=True), "Executive SummarySummary")
        self.assertIsNotNone(soup.select_one(".casa-blog-layout .casa-blog-main"))
        self.assertIsNotNone(soup.select_one(".casa-blog-layout .casa-blog-rail"))
        self.assertIsNotNone(soup.select_one("#thesis-1.casa-blog-section-heading"))
        self.assertIsNotNone(soup.select_one(".casa-blog-translation"))
        self.assertIsNotNone(soup.select_one(".casa-blog-market-briefs"))
        self.assertIn("Targeted Acquisitions", soup.get_text(" "))

    def test_decoration_is_idempotent(self):
        once = decorate_article_html(ARTICLE)
        twice = decorate_article_html(once)
        first = BeautifulSoup(once, "html.parser")
        second = BeautifulSoup(twice, "html.parser")

        for selector in [
            ".casa-blog-summary",
            ".casa-blog-layout",
            ".casa-blog-main",
            ".casa-blog-rail",
            ".casa-blog-translation",
            ".casa-blog-market-briefs",
        ]:
            self.assertEqual(len(first.select(selector)), len(second.select(selector)), selector)

    def test_snapshot_is_public_safe_and_supports_legacy_payload_shapes(self):
        items = [
            {
                "short_title": "Inventory update",
                "city": "Tulum",
                "category": "Inventory",
                "timestamp": "2026-09-28T12:00:00Z",
                "slug": "inventory-update",
                "twitter_summary": "Public summary",
                "html_body": "internal body must not be copied",
                "pdf_url": "https://static.casamigo.net/pulse/inventory-update.pdf",
            },
            {
                "title": "Property fallback",
                "property_url": "https://www.casamigo.net/property/example",
                "summary_text": "Property summary",
            },
            {
                "title": "Off-site record",
                "news_url": "https://evil.example/internal",
                "slug": "safe-fallback",
            },
        ]

        snapshot = build_live_snapshot(
            items,
            generated_at="2026-09-28T13:00:00Z",
            listing_index={
                "Unknown Development": "https://www.casamigo.net/property/unknown-development"
            },
        )

        self.assertEqual(snapshot["item_count"], 3)
        self.assertEqual(
            snapshot["items"][0]["url"],
            "https://static.casamigo.net/pulse/inventory-update.pdf",
        )
        self.assertEqual(snapshot["items"][1]["url"], "https://www.casamigo.net/property/example")
        self.assertEqual(snapshot["items"][2]["url"], "")
        self.assertEqual(snapshot["items"][1]["listing_url"], "https://www.casamigo.net/property/example")
        self.assertEqual(snapshot["items"][2]["listing_url"], "")
        self.assertEqual(
            snapshot["listing_index"]["unknown development"],
            "https://www.casamigo.net/property/unknown-development",
        )
        self.assertNotIn("html_body", json.dumps(snapshot))
        self.assertEqual(snapshot["generated_at"], "2026-09-28T13:00:00Z")

    def test_public_source_url_rejects_retired_routes_and_offsite_urls(self):
        self.assertEqual(
            public_source_url(
                {"pdf_url": "https://www.casamigo.net/property-news/old-document"}
            ),
            "",
        )
        self.assertEqual(
            public_source_url(
                {
                    "document_url": "https://docs.google.com/document/d/brief",
                    "property_url": "https://www.casamigo.net/property/fallback",
                }
            ),
            "https://docs.google.com/document/d/brief",
        )
        self.assertEqual(
            public_source_url({"source_url": "https://evil.example/internal"}),
            "",
        )

    def test_listing_url_never_falls_back_to_generic_properties_index(self):
        self.assertEqual(
            public_listing_url({"property_url": "https://www.casamigo.net/property/maia-playa-del-carmen"}),
            "https://www.casamigo.net/property/maia-playa-del-carmen",
        )
        self.assertEqual(
            public_listing_url({"property_url": "https://www.casamigo.net/properties"}),
            "",
        )
        self.assertEqual(
            public_listing_url({"property_url": "https://www.casamigo.net/property-news/old"}),
            "",
        )

    def test_market_brief_links_are_repaired_to_matching_individual_listings(self):
        html = """
        <h2 id="market-briefs">Weekly Market Briefs</h2>
        <div class="casa-blog-market-briefs">
          <ul>
            <li>Tulum | <a href="/property-news/le-reve-old">Le Reve Cenote</a></li>
            <li>Unknown | <a href="/properties">Unknown Development</a></li>
          </ul>
        </div>
        """
        result = normalize_market_brief_links(
            html,
            [
                {
                    "development_name": "Le Reve Cenote",
                    "city": "Tulum",
                    "listing_url": "https://www.casamigo.net/property/le-reve-cenote-tulum",
                }
            ],
            {
                "Unknown Development": "https://www.casamigo.net/property/unknown-development",
            },
        )
        soup = BeautifulSoup(result, "html.parser")
        links = soup.select("#market-briefs + div a")
        self.assertEqual(
            links[0].get("href"),
            "https://www.casamigo.net/property/le-reve-cenote-tulum",
        )
        self.assertEqual(
            links[1].get("href"),
            "https://www.casamigo.net/property/unknown-development",
        )
        self.assertIsNone(links[1].get("data-casamigo-unresolved"))

    def test_legacy_live_panel_is_removed(self):
        with_panel = (
            '<section class="casa-blog-live-panel" data-blog-live-panel>'
            "CURRENT MARKET CONTEXT"
            "</section>"
            + decorate_article_html(ARTICLE)
        )
        result = remove_live_context(with_panel)
        soup = BeautifulSoup(result, "html.parser")
        self.assertIsNone(soup.select_one("[data-blog-live-panel]"))
        self.assertNotIn("CURRENT MARKET CONTEXT", soup.get_text(" "))

    def test_legacy_injector_is_a_safe_noop(self):
        with_panel = (
            '<section class="casa-blog-live-panel" data-blog-live-panel>'
            "legacy"
            "</section>"
            + decorate_article_html(ARTICLE)
        )
        replaced = inject_live_context(with_panel, [], locale="en")
        soup = BeautifulSoup(replaced, "html.parser")
        self.assertEqual(len(soup.select("[data-blog-live-panel]")), 0)
        self.assertNotIn("legacy", soup.get_text(" "))


if __name__ == "__main__":
    unittest.main()
