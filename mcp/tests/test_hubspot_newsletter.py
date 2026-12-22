"""Tests for the HubSpot newsletter integration.

Run from /MCP:

    PYTHONPATH=/MCP:/MCP/tests python -m unittest discover -s tests -p 'test_hubspot_newsletter.py'

No network access: the client is faked, and the fixture is a sanitized snapshot
of the real master template.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server.hubspot_newsletter import brand, renderer, select, service, store
from mcp_server.hubspot_newsletter.client import HubSpotClient
from mcp_server.hubspot_newsletter.config import Settings, load_mapping
from mcp_server.hubspot_newsletter.exceptions import (
    HubSpotDraftVerificationError,
    HubSpotModuleNotFoundError,
    HubSpotModuleTypeError,
    NewsletterCopyError,
    NewsletterValidationError,
)
from mcp_server.hubspot_newsletter.mapping import ModuleMapper
from mcp_server.hubspot_newsletter.models import ArticleItem, ListingItem, Newsletter

FIXTURE = Path(__file__).parent / "fixtures" / "master_email.json"
MAPPING = Path(__file__).parent.parent / "mcp_server" / "hubspot_newsletter" / "mapping_default.json"


def master_content() -> dict:
    return json.loads(FIXTURE.read_text())["content"]


def mapping() -> dict:
    return json.loads(MAPPING.read_text())


def make_newsletter(**overrides) -> Newsletter:
    data = {
        "newsletter_id": "newsletter-2026-11-04",
        "name": "Newsletter — November 4, 2026",
        "subject": "Pricing environmental risk",
        "preview_text": "Enforcement events and a Tulum discount.",
        "headline": "When regulation moves, price follows",
        "intro": "First paragraph.\n\nSecond paragraph.",
        "listings": [
            ListingItem(id=f"listing-{i}", title=f"Listing {i}",
                        description="A description.",
                        price="MX$2,600,000", location="Tulum",
                        image_url=f"https://cdn.example.com/{i}.webp",
                        image_alt="Pool and terrace",
                        url=f"https://www.susimacdonald.com/real-estate-listings/l{i}")
            for i in range(1, 5)
        ],
        "articles": [
            ArticleItem(id=f"article-{i}", title=f"Article {i}",
                        summary="A summary.",
                        image_url=f"https://cdn.example.com/a{i}.jpg",
                        image_alt="Article image",
                        url=f"https://www.susimacdonald.com/post/a{i}")
            for i in range(1, 4)
        ],
    }
    data.update(overrides)
    return Newsletter(**data)


class RendererTests(unittest.TestCase):
    def test_escapes_html_in_source_text(self):
        html = renderer.render_listing(ListingItem(
            id="x", title='<script>alert(1)</script>', description="a & b",
            image_url="https://cdn.example.com/x.webp", url="https://example.com/x"))
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("a &amp; b", html)

    def test_intro_paragraphs(self):
        html = renderer.render_intro("One.\n\nTwo.")
        self.assertEqual(html.count("<p"), 2)

    def test_alt_text_is_trimmed(self):
        self.assertEqual(renderer.clean_alt("  lots   of\nspace ", "fallback"),
                         "lots of space")
        self.assertEqual(renderer.clean_alt("", "fallback"), "fallback")


class ModelTests(unittest.TestCase):
    def test_rejects_non_https_image(self):
        with self.assertRaises(Exception):
            ListingItem(id="x", title="t", image_url="http://insecure/x.jpg",
                        url="https://example.com/x")

    def test_rejects_duplicate_items(self):
        item = ListingItem(id="dup", title="t", image_url="https://c/x.jpg",
                           url="https://e/x")
        with self.assertRaises(Exception):
            Newsletter(newsletter_id="n", name="n", subject="s",
                       listings=[item, item])

    def test_capacity_check(self):
        newsletter = make_newsletter()
        with self.assertRaises(NewsletterValidationError):
            newsletter.check_capacity(listing_slots=3, article_slots=3)

    def test_empty_newsletter_rejected(self):
        with self.assertRaises(NewsletterValidationError):
            make_newsletter(listings=[], articles=[]).check_capacity(
                listing_slots=4, article_slots=3)

    def test_content_hash_changes_with_content(self):
        a = make_newsletter()
        b = make_newsletter(subject="A different subject")
        self.assertNotEqual(a.content_hash, b.content_hash)


class MapperTests(unittest.TestCase):
    def setUp(self):
        self.mapper = ModuleMapper(mapping())
        self.newsletter = make_newsletter()

    def test_populates_all_slots(self):
        content = self.mapper.populate(master_content(), self.newsletter,
                                       listing_slots=4, article_slots=3)
        widgets = content["widgets"]
        slots = mapping()["slots"]
        first = slots["listings"][0]
        self.assertIn("Listing 1", widgets[first["text"]["module"]]["body"]["html"])
        self.assertEqual(widgets[first["image"]["module"]]["body"]["img"]["src"],
                         "https://cdn.example.com/1.webp")
        self.assertEqual(widgets[first["image"]["module"]]["body"]["img"]["alt"],
                         "Pool and terrace")
        self.assertEqual(widgets[first["button"]["module"]]["body"]["destination"],
                         "https://www.susimacdonald.com/real-estate-listings/l1")
        self.assertEqual(widgets[first["button"]["module"]]["body"]["text"],
                         brand.LISTING_CTA)
        self.assertIn("First paragraph.", widgets[slots["intro"]["module"]]["body"]["html"])
        self.assertEqual(widgets["preview_text"]["body"]["value"],
                         "Enforcement events and a Tulum discount.")

    def test_unused_slots_are_unlinked_not_deleted(self):
        newsletter = make_newsletter(listings=self.newsletter.listings[:2])
        content = self.mapper.populate(master_content(), newsletter,
                                       listing_slots=4, article_slots=3)
        slots = mapping()["slots"]
        unused = slots["listings"][3]["text"]["module"]
        self.assertIn(unused, content["widgets"])  # definition kept
        linked = {w for s in content["flexAreas"]["main"]["sections"]
                  for c in s["columns"] for w in c["widgets"]}
        self.assertNotIn(unused, linked)  # but no longer rendered

    def test_preserves_unrelated_widgets_and_style(self):
        original = master_content()
        content = self.mapper.populate(original, self.newsletter,
                                       listing_slots=4, article_slots=3)
        for name in ("module-0-0-0", "module-9-0-2"):
            self.assertEqual(content["widgets"][name], original["widgets"][name])
        self.assertEqual(content['styleSettings']['backgroundColor'], brand.PAGE_BACKGROUND)
        self.assertEqual(content['styleSettings']['bodyColor'], brand.SURFACE)
        self.assertEqual(content["templatePath"], original["templatePath"])

    def test_does_not_mutate_the_input(self):
        original = master_content()
        snapshot = copy.deepcopy(original)
        self.mapper.populate(original, self.newsletter,
                             listing_slots=4, article_slots=3)
        self.assertEqual(original, snapshot)

    def test_missing_module_fails_loudly(self):
        content = master_content()
        broken = copy.deepcopy(mapping())
        broken["slots"]["intro"]["module"] = "module-does-not-exist"
        with self.assertRaises(HubSpotModuleNotFoundError):
            ModuleMapper(broken).populate(content, self.newsletter,
                                          listing_slots=4, article_slots=3)

    def test_wrong_module_type_fails_loudly(self):
        broken = copy.deepcopy(mapping())
        broken["slots"]["intro"]["module"] = broken["slots"]["listings"][0]["image"]["module"]
        with self.assertRaises(HubSpotModuleTypeError):
            ModuleMapper(broken).populate(master_content(), self.newsletter,
                                          listing_slots=4, article_slots=3)

    def test_too_many_listings_fails(self):
        extra = [item.model_copy(update={"id": f"extra-{i}", "url": f"https://e/x{i}"})
                 for i, item in enumerate(make_newsletter().listings)]
        newsletter = make_newsletter(listings=make_newsletter().listings + extra)
        with self.assertRaises(NewsletterValidationError):
            self.mapper.populate(master_content(), newsletter,
                                 listing_slots=4, article_slots=3)


class FakeClient(HubSpotClient):
    """In-memory stand-in for the HubSpot API."""

    def __init__(self, settings):
        super().__init__(settings)
        self.emails: dict[str, dict] = {}
        self.clones = 0
        self.updates: list[dict] = []
        self.fail_update = False
        self.archived: list[str] = []

    def get_email(self, email_id):
        return copy.deepcopy(self.emails[email_id])

    def clone_email(self, source_email_id, clone_name):
        self.clones += 1
        email_id = str(900000 + self.clones)
        self.emails[email_id] = {
            "id": email_id, "name": clone_name, "state": "DRAFT",
            "isPublished": False, "subject": "",
            "content": master_content(),
        }
        return {"id": email_id}

    def update_email(self, email_id, payload):
        if self.fail_update:
            payload = copy.deepcopy(payload)
            payload["content"]["widgets"]["module-1-0-0"]["body"]["html"] = "<p>lost</p>"
        email = self.emails[email_id]
        email["name"] = payload.get("name", email["name"])
        email["subject"] = payload.get("subject", email["subject"])
        email["content"] = payload.get("content", email["content"])
        self.updates.append(payload)
        return {"id": email_id}

    def archive_email(self, email_id):
        self.archived.append(email_id)
        self.emails.pop(email_id, None)

    def find_drafts_by_name(self, name):
        return [e for e in self.emails.values()
                if e.get("state") == "DRAFT" and e.get("name") == name]


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "catalog.db"
        self.settings = Settings(
            access_token="test-token", master_email_id="111",
            portal_id="21881116", mapping_file=MAPPING, database_path=self.db,
            listing_slots=4, article_slots=3, reuse_window_issues=5,
        )
        self.client = FakeClient(self.settings)

    def tearDown(self):
        self.tmp.cleanup()

    def test_creates_one_draft_and_verifies(self):
        result = service.create_draft(newsletter=make_newsletter(),
                                      settings=self.settings, client=self.client,
                                      db_path=self.db)
        self.assertTrue(result.verification_passed)
        self.assertTrue(result.created)
        self.assertEqual(self.client.clones, 1)
        saved = self.client.emails[result.hubspot_email_id]
        self.assertEqual(saved["state"], "DRAFT")
        self.assertEqual(saved["subject"], "Pricing environmental risk")
        self.assertIn("21881116", result.editor_url)

    def test_second_run_does_not_clone_again(self):
        first = service.create_draft(newsletter=make_newsletter(),
                                     settings=self.settings, client=self.client,
                                     db_path=self.db)
        second = service.create_draft(newsletter=make_newsletter(),
                                      settings=self.settings, client=self.client,
                                      db_path=self.db)
        self.assertEqual(self.client.clones, 1)
        self.assertEqual(first.hubspot_email_id, second.hubspot_email_id)
        self.assertFalse(second.created)

    def test_different_content_does_not_overwrite(self):
        service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                             client=self.client, db_path=self.db)
        other = make_newsletter(subject="A different subject")
        result = service.create_draft(newsletter=other, settings=self.settings,
                                      client=self.client, db_path=self.db)
        self.assertEqual(self.client.clones, 1)
        self.assertTrue(result.warnings)
        self.assertEqual(self.client.emails[result.hubspot_email_id]["subject"],
                         "Pricing environmental risk")

    def test_force_repopulates_without_cloning(self):
        service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                             client=self.client, db_path=self.db)
        other = make_newsletter(subject="A different subject")
        result = service.create_draft(newsletter=other, settings=self.settings,
                                      client=self.client, db_path=self.db, force=True)
        self.assertEqual(self.client.clones, 1)
        self.assertEqual(self.client.emails[result.hubspot_email_id]["subject"],
                         "A different subject")

    def test_failed_verification_keeps_the_draft_and_records_failure(self):
        self.client.fail_update = True
        with self.assertRaises(Exception):
            service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                                 client=self.client, db_path=self.db)
        row = store.get_draft("newsletter-2026-11-04", db_path=self.db)
        self.assertEqual(row["status"], store.STATUS_FAILED)
        self.assertEqual(self.client.clones, 1)

    def test_a_clone_that_is_not_an_unpublished_draft_fails_verification(self):
        clone_email = self.client.clone_email

        def published_clone(source_email_id, clone_name):
            clone = clone_email(source_email_id, clone_name)
            self.client.emails[clone["id"]].update(state="PUBLISHED", isPublished=True)
            return clone

        self.client.clone_email = published_clone
        with self.assertRaises(HubSpotDraftVerificationError) as caught:
            service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                                 client=self.client, db_path=self.db)
        self.assertEqual(caught.exception.email_id, "900001")
        self.assertEqual(self.client.updates, [])
        row = store.get_draft("newsletter-2026-11-04", db_path=self.db)
        self.assertEqual(row["status"], store.STATUS_FAILED)

    def test_resume_after_failure_reuses_the_clone(self):
        self.client.fail_update = True
        with self.assertRaises(Exception):
            service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                                 client=self.client, db_path=self.db)
        self.client.fail_update = False
        result = service.create_draft(newsletter=make_newsletter(),
                                      settings=self.settings, client=self.client,
                                      db_path=self.db)
        self.assertEqual(self.client.clones, 1)
        self.assertTrue(result.verification_passed)
        self.assertFalse(result.created)

    def test_usage_is_recorded_for_reuse_control(self):
        service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                             client=self.client, db_path=self.db)
        used = store.recently_used("listing", window_issues=5, db_path=self.db)
        self.assertEqual(used, {f"listing-{i}" for i in range(1, 5)})
        used_articles = store.recently_used("article", window_issues=5, db_path=self.db)
        self.assertEqual(len(used_articles), 3)

    def test_repopulate_replaces_usage_instead_of_adding(self):
        service.create_draft(newsletter=make_newsletter(), settings=self.settings,
                             client=self.client, db_path=self.db)
        shorter = make_newsletter(listings=make_newsletter().listings[:2])
        service.create_draft(newsletter=shorter, settings=self.settings,
                             client=self.client, db_path=self.db, force=True)
        used = store.recently_used("listing", window_issues=5, db_path=self.db)
        self.assertEqual(used, {"listing-1", "listing-2"})


class DiscardTests(unittest.TestCase):
    """An option nobody sent gives its picks back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "catalog.db"
        self.settings = Settings(access_token="t", master_email_id="111",
                                 mapping_file=MAPPING, database_path=self.db,
                                 listing_slots=4, article_slots=3,
                                 discard_grace_days=0)
        self.client = FakeClient(self.settings)

    def tearDown(self):
        self.tmp.cleanup()

    def _create(self, newsletter_id, subject):
        newsletter = make_newsletter(newsletter_id=newsletter_id, subject=subject,
                                     name=f"Newsletter {newsletter_id}")
        return service.create_draft(newsletter=newsletter, settings=self.settings,
                                    client=self.client, db_path=self.db)

    def test_unsent_option_releases_its_picks_and_is_archived(self):
        kept = self._create("newsletter-2026-11-04-a", "Kept")
        dropped = self._create("newsletter-2026-11-04-b", "Dropped")
        # The sent one is published; the other is still a draft.
        self.client.emails[kept.hubspot_email_id]["state"] = "PUBLISHED"
        self.client.emails[kept.hubspot_email_id]["isPublished"] = True

        released = service.reconcile_unsent(self.settings, self.client, db_path=self.db)

        self.assertEqual([r["newsletter_id"] for r in released], ["newsletter-2026-11-04-b"])
        self.assertEqual(self.client.archived, [dropped.hubspot_email_id])
        self.assertEqual(store.get_draft("newsletter-2026-11-04-b", db_path=self.db)["status"],
                         store.STATUS_DISCARDED)
        # The sent option keeps its picks.
        used = store.recently_used("listing", db_path=self.db)
        self.assertEqual(used, {f"listing-{i}" for i in range(1, 5)})

    def test_published_option_is_never_touched(self):
        result = self._create("newsletter-2026-11-04-a", "Sent")
        self.client.emails[result.hubspot_email_id]["state"] = "PUBLISHED"
        self.client.emails[result.hubspot_email_id]["isPublished"] = True
        self.assertEqual(service.reconcile_unsent(self.settings, self.client,
                                                  db_path=self.db), [])
        self.assertEqual(self.client.archived, [])

    def test_nothing_is_released_inside_the_grace_period(self):
        self._create("newsletter-2026-11-04-a", "Fresh")
        self.settings.discard_grace_days = 7
        self.assertEqual(service.reconcile_unsent(self.settings, self.client,
                                                  db_path=self.db), [])

    def test_failed_composition_leaves_passed_over_drafts_alone(self):
        # The 16 Nov run archived last week's two options and then failed to
        # compose, leaving the operator with nothing to send.
        stale = self._create("newsletter-2026-11-09-a", "Stale")
        with mock.patch.object(
                service, "compose_newsletter", side_effect=NewsletterCopyError("boom")):
            with self.assertRaises(NewsletterCopyError):
                service.create_options(2, settings=self.settings, client=self.client,
                                       db_path=self.db)
        self.assertEqual(self.client.archived, [])
        self.assertIn(stale.hubspot_email_id, self.client.emails)
        self.assertEqual(store.get_draft("newsletter-2026-11-09-a",
                                         db_path=self.db)["status"],
                         store.STATUS_VERIFIED)
        used = store.recently_used("listing", db_path=self.db)
        self.assertEqual(used, {f"listing-{i}" for i in range(1, 5)})


class ClientTests(unittest.TestCase):
    def test_classifies_auth_errors_as_permanent(self):
        settings = Settings(access_token="t", master_email_id="1")
        client = HubSpotClient(settings)

        class Response:
            status_code = 403
            headers: dict = {}
            content = b"{}"
            text = "{}"

            def json(self):
                return {"message": "missing scope"}

        error = client._classify("PATCH", "/1", Response(), email_id="1")
        self.assertFalse(error.retryable)

    def test_classifies_429_as_retryable_with_retry_after(self):
        settings = Settings(access_token="t", master_email_id="1")
        client = HubSpotClient(settings)

        class Response:
            status_code = 429
            headers = {"Retry-After": "7"}
            content = b"{}"
            text = "{}"

            def json(self):
                return {"message": "slow down"}

        error = client._classify("GET", "/1", Response(), email_id="1")
        self.assertTrue(error.retryable)
        self.assertEqual(error.retry_after, 7.0)


class ArticleUrlTest(unittest.TestCase):
    """A newsletter link must open the article it names.

    Wix stores `url.path` as `/es/post/<slug>` for *English* posts on the
    Headless project, because the path was written when the post was created and
    was never rewritten when the locale handling changed. Taking it at face
    value put four `/es/` links into a letter to English readers, and every one
    of them was a 404.
    """

    def test_english_post_is_linked_without_a_locale_prefix(self):
        post = {
            "slug": "tulum-condo-prices-2026",
            "language": "en",
            "url": {"base": "https://www.susimacdonald.com",
                    "path": "/es/post/tulum-condo-prices-2026"},
        }
        self.assertEqual(
            select._post_url(post),
            "https://www.susimacdonald.com/post/tulum-condo-prices-2026",
        )

    def test_spanish_post_keeps_its_prefix(self):
        post = {
            "slug": "precios-de-condominios-en-tulum-2026",
            "language": "es",
            "url": {"base": "https://www.susimacdonald.com",
                    "path": "/es/post/precios-de-condominios-en-tulum-2026"},
        }
        self.assertEqual(
            select._post_url(post),
            "https://www.susimacdonald.com/es/post/precios-de-condominios-en-tulum-2026",
        )

    def test_a_post_with_no_language_is_english(self):
        post = {"slug": "a-story", "url": {"path": "/es/post/a-story"}}
        self.assertEqual(select._post_url(post), "https://www.susimacdonald.com/post/a-story")


if __name__ == "__main__":
    unittest.main()
