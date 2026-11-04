"""Tests for the editorial pass.

The OpenAI client is faked, so these check the contract between the model's JSON
and the code: refs must be real, notes must reach the right items, and the issue
may legitimately be written from market context alone. The model's judgement —
which theme, whether to show a property — is not asserted here.
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from mcp_server.hubspot_newsletter import brand, editorial
from mcp_server.hubspot_newsletter.exceptions import NewsletterCopyError
from mcp_server.hubspot_newsletter.master import button_widget
from mcp_server.hubspot_newsletter.models import ArticleItem, ListingItem
from mcp_server.hubspot_newsletter.voice import CopyWriter


class EditorialTests(unittest.TestCase):
    def setUp(self):
        self.listing = ListingItem(id="l-1", title="Villa — Tulum", url="https://e.com/l",
                                   image_url="https://e.com/l.jpg", property_type="Villa")
        self.article = ArticleItem(id="a-1", title="Infrastructure gaps", url="https://e.com/a",
                                   image_url="https://e.com/a.jpg")
        client = Mock()
        settings = SimpleNamespace(copy_model="glm", copy_credentials=lambda: ("k", "u", "m"))
        self.writer = CopyWriter(settings, client=client)

    def compose(self, payload, listings=None, articles=None, research=None):
        self.writer.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        return editorial.compose(
            self.writer,
            [self.listing] if listings is None else listings,
            [self.article] if articles is None else articles,
            research if research is not None else {"market": [], "recent_news": []})

    def payload(self, **overrides):
        base = {
            "theme": "Small condos are oversupplied; unique assets are not",
            "listing_refs": ["L1"],
            "article_refs": [],
            "subject": "The discount isn't the deal",
            "preview_text": "What the correction changed about how I would buy",
            "headline": "The Discount Isn't the Deal",
            "intro": "One opening paragraph.",
            "body": "First paragraph.\n\nSecond paragraph.",
            "listing_notes": {"L1": "A 350 m2 villa in an established gated community."},
            "cta_line": "Talk it through with Susi.",
        }
        base.update(overrides)
        return base

    def test_writes_in_first_person_with_body_prose(self):
        edition = self.compose(self.payload())
        self.assertIn("First paragraph.", edition.body)
        self.assertEqual(edition.theme, "Small condos are oversupplied; unique assets are not")

    def test_issue_can_be_written_from_market_context_alone(self):
        edition = self.compose(self.payload(article_refs=[]), articles=[])
        self.assertEqual(edition.articles, [])
        self.assertIn("Second paragraph.", edition.body)

    def test_property_is_optional(self):
        edition = self.compose(self.payload(listing_refs=[], listing_notes={}))
        self.assertEqual(edition.listings, [])

    def test_listing_note_is_keyed_by_item_id(self):
        edition = self.compose(self.payload())
        self.assertEqual(edition.listing_notes["l-1"],
                         "A 350 m2 villa in an established gated community.")

    def test_invented_refs_fail(self):
        with self.assertRaises(NewsletterCopyError):
            self.compose(self.payload(listing_refs=["L99"]))

    def test_missing_theme_or_body_fails(self):
        for field in ("theme", "body", "subject"):
            with self.assertRaises(NewsletterCopyError):
                self.compose(self.payload(**{field: ""}))

    def test_dossier_carries_market_conditions_and_inventory_shape(self):
        research = {"market": [{"city": "Tulum", "market_thesis": "Oversupplied condos"}],
                    "recent_news": []}
        dossier = editorial.build_dossier([self.listing], [self.article], research)
        self.assertEqual(dossier["market"][0]["city"], "Tulum")
        self.assertEqual(dossier["inventory"][0]["type"], "Villa")
        self.assertEqual(dossier["inventory"][0]["count"], 1)
        self.assertIn("text", dossier["articles"][0])

    def test_cta_uses_the_website_booking_page(self):
        body = button_widget("cta", text=brand.CTA_BUTTON, url=brand.CTA_URL, order=1)["body"]
        self.assertEqual(body["background_color"], "#f6e995")
        self.assertIn("book-a-free-consultation", body["destination"])


if __name__ == "__main__":
    unittest.main()
