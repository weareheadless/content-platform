"""Focused tests for the deterministic brochure and safe Webflow boundary."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from .city_brochure_package import BrochurePolicy, build_city_brochure_package
from .city_brochure_renderer import (
    render_evidence_ledger,
    render_investor_shortlist,
    render_neighborhood_brochure,
    render_brochure_fragments,
    validate_html_contract,
)
from .city_brochure_presentation import build_presentation_model
from .city_brochure_localization import (
    CityBrochureLocalizationError,
    translate_html_fields,
)
from .city_brochure_selector import (
    DEFAULT_CITY_REFERENCE_IDS,
    SelectionPolicy,
    normalize_listing,
    select_shortlist,
)
from .city_brochure_webflow import (
    CityBrochureLedger,
    PublicationError,
    RequestsWebflowTransport,
    RequestsWebflowTransport,
    SchemaResolutionError,
    build_city_field_payload,
    build_brochure_field_payload,
    field_diff,
    guard_city_field_payload,
    publish_city_item,
    resolve_city_field_map,
    stage_city_item_locale,
    validate_city_field_payload_schema,
)
from .city_research_gemini import normalize_city_research
from .test_city_intelligence import _payload
from ..scripts.refresh_city_brochure import _fail_closed_on_empty_shortlist, embed_city_package
from ..scripts.refresh_city_brochures_weekly import _city_rows, _spanish_field_payload


NOW = "2026-09-08T00:00:00Z"


def _listing(index: int, *, neighborhood: str = "Coco Beach", city_id: str | None = None, updated: str = NOW) -> dict:
    name = f"Development {index}"
    return {
        "id": f"listing-{index}",
        "isDraft": False,
        "fieldData": {
            "slug": f"development-{index}",
            "name": name,
            "city": {"id": city_id or DEFAULT_CITY_REFERENCE_IDS["playa del carmen"], "name": "Playa del Carmen"},
            "listing_url": f"https://www.casamigo.net/properties/development-{index}",
            "image": {"url": f"https://cdn.example.com/development-{index}.jpg", "altText": f"{name} exterior"},
            "price": 250000 + index * 10000,
            "price_per_sqm": 4500 + index * 25,
            "availability": "Available",
            "last_updated": updated,
            "neighborhood": neighborhood,
            "opportunity_category": "Value Opportunity" if index % 2 else "Emerging Market",
            "bedrooms": 2,
            "size_m2_min": 60,
            "size_m2_max": 80,
            "analyst_rating": "Strong",
            "amenities": ["Pool"],
            "developer": "Casamigo Development",
        },
    }


def _grounded_research() -> dict:
    return normalize_city_research(
        {
            "market_state": "Selective opportunity",
            "market_thesis": "Demand is strongest in serviced districts.",
            "investment_position": "Prefer verified inventory and price discipline.",
            "deep_market_context": "The market remains selective.",
            "regulatory_outlook": "Confirm current planning records before purchase.",
            "tailwinds": [{"text": "Mobility investment supports access.", "source_urls": ["https://example.gov.mx/mobility"]}],
            "headwinds": [{"text": "Coverage remains uneven.", "source_urls": ["https://example.gov.mx/mobility"]}],
            "neighborhood_analysis": {"Coco Beach": {"text": "Established services support liquidity."}},
            "sources": [{"title": "Mobility plan", "publisher": "Government source", "url": "https://example.gov.mx/mobility"}],
        },
        city_name="Playa del Carmen",
        grounding_sources=[{"title": "Mobility plan", "url": "https://example.gov.mx/mobility"}],
    )


class FakeWebflowTransport:
    def __init__(self, *, live: dict | None = None, public_verified: bool = True):
        self.live = dict(live or {"ci-generation-version": "old"})
        self.draft = dict(self.live)
        self.public_verified = public_verified
        self.calls: list[tuple[str, object]] = []

    def get_collection_schema(self, collection_id: str):
        return {"id": collection_id, "fields": []}

    def get_item(self, collection_id: str, item_id: str, *, live: bool = False):
        self.calls.append(("get_live" if live else "get_draft", (collection_id, item_id)))
        return {"id": item_id, "revision": "r1", "fieldData": dict(self.live if live else self.draft)}

    def patch_item(self, collection_id: str, item_id: str, field_data):
        self.calls.append(("patch", dict(field_data)))
        for key, value in field_data.items():
            if value is None:
                self.draft.pop(key, None)
            else:
                self.draft[key] = value
        return {"id": item_id, "fieldData": dict(self.draft)}

    def publish_item(self, collection_id: str, item_id: str):
        self.calls.append(("publish", item_id))
        self.live = dict(self.draft)
        return {"published": [item_id]}

    def verify_public_url(self, url: str, expected_tokens: tuple[str, ...]):
        self.calls.append(("verify", url))
        return {"url": url, "verified": self.public_verified, "missing_tokens": [] if self.public_verified else list(expected_tokens)}


class FakeLocalizedWebflowTransport:
    def __init__(self):
        self.variants = {
            "en-cms": {"ci-evidence-ledger": "<p>Old English</p>"},
            "es-cms": {"ci-evidence-ledger": "<p>Español anterior</p>"},
        }
        self.draft_state = {"en-cms": False, "es-cms": False}
        self.calls: list[tuple[str, Any]] = []

    def get_collection_schema(self, collection_id: str):
        return {"id": collection_id, "fields": []}

    def get_item(self, collection_id: str, item_id: str, *, live: bool = False, cms_locale_id: str | None = None):
        self.calls.append(("get", cms_locale_id))
        if cms_locale_id not in self.variants:
            raise PublicationError("missing CMS locale variant")
        return {
            "id": item_id,
            "revision": f"{cms_locale_id}-r1",
            "isArchived": False,
            "isDraft": self.draft_state[cms_locale_id],
            "fieldData": dict(self.variants[cms_locale_id]),
        }

    def patch_item(
        self,
        collection_id: str,
        item_id: str,
        field_data,
        *,
        cms_locale_id: str | None = None,
        is_draft: bool | None = True,
        is_archived: bool | None = False,
    ):
        self.calls.append(("patch", {"locale": cms_locale_id, "fields": dict(field_data), "is_draft": is_draft, "is_archived": is_archived}))
        self.variants[cms_locale_id].update(field_data)
        if is_draft is not None:
            self.draft_state[cms_locale_id] = is_draft
        return {"id": item_id, "fieldData": dict(self.variants[cms_locale_id])}

    def publish_item(self, collection_id: str, item_id: str):
        self.calls.append(("publish", item_id))
        raise AssertionError("stage-only locale update must never publish")

    def verify_public_url(self, url: str, expected_tokens: tuple[str, ...]):
        raise AssertionError("stage-only locale update must never verify a public URL")


class CityBrochureTest(unittest.TestCase):
    def test_recent_news_links_are_date_gated_and_stale_articles_are_not_clickable(self):
        fresh_url = "https://news.example.test/cancun-infrastructure-update"
        stale_url = "https://news.example.test/cancun-article-from-2023"
        html = render_evidence_ledger(
            [
                {
                    "title": "Cancun background article from 2023",
                    "source_type": "Research",
                    "publisher": "Old Publisher",
                    "public_url": stale_url,
                    "published_at": "2023-04-12T00:00:00Z",
                },
                {
                    "title": "Recent Cancun infrastructure article",
                    "source_type": "News",
                    "publisher": "Local Desk",
                    "public_url": fresh_url,
                    "published_at": "2026-09-03T00:00:00Z",
                    "internal_id": "news:fresh-1",
                },
            ],
            research={
                "generated_at": NOW,
                "news_window_days": 30,
                "confidence": "High",
                "source_count": 2,
                "grounding_source_count": 1,
                "news": [{
                    "title": "Recent Cancun infrastructure article",
                    "source_type": "News",
                    "publisher": "Local Desk",
                    "public_url": fresh_url,
                    "published_at": "2026-09-03T00:00:00Z",
                    "relevance_note": "A dated infrastructure update affects access and future investment risk.",
                    "internal_id": "news:fresh-1",
                }],
            },
            reference_at=NOW,
        )
        self.assertIn("Recent city news", html)
        self.assertIn(f'href="{fresh_url}"', html)
        self.assertNotIn(f'href="{stale_url}"', html)
        self.assertNotIn("Cancun background article from 2023", html)
        self.assertIn("full source records remain available in the audit export", html)
        self.assertFalse(validate_html_contract({
            "neighborhood_brochure_html": "",
            "investor_shortlist_html": "",
            "evidence_ledger_html": html,
        }))

    def test_spanish_city_fragments_translate_text_without_rewriting_markup_or_source_titles(self):
        source_url = "https://publisher.example.test/cancun-update"
        source = (
            '<section><h2>Recent city news</h2>'
            '<p>New infrastructure changes market access.</p>'
            f'<a class="ci-no-translate" href="{source_url}">Original publisher headline</a>'
            '<time datetime="2026-09-03">2026-09-03</time>'
            '<img src="https://images.example.test/cancun.jpg" alt="Construction site" /></section>'
        )
        calls = []

        def fake_translate(values):
            calls.append(list(values))
            return [f"ES {value}" for value in values]

        translated = translate_html_fields({"ci-evidence-ledger": source}, fake_translate)
        output = translated["ci-evidence-ledger"]
        self.assertIn("ES Recent city news", output)
        self.assertIn("ES New infrastructure changes market access.", output)
        self.assertIn("Original publisher headline", output)
        self.assertIn(f'href="{source_url}"', output)
        self.assertIn('datetime="2026-09-03"', output)
        self.assertIn('alt="ES Construction site"', output)
        self.assertNotIn("__CI_TRANSLATE_", output)
        self.assertTrue(calls)

    def test_spanish_city_fragment_translation_fails_closed_on_incomplete_batch(self):
        with self.assertRaises(CityBrochureLocalizationError):
            translate_html_fields(
                {"ci-neighborhood-brochure": "<p>Recent market activity</p>"},
                lambda _values: [],
            )

    def test_weekly_spanish_payload_preserves_the_cms_field_map(self):
        english = {
            "ci-neighborhood-brochure": "<section><h2>Neighborhood signals</h2><p>Recent city activity.</p></section>",
            "ci-investor-shortlist": "<section><h2>Investor shortlist</h2></section>",
            "ci-evidence-ledger": "<section><h2>Recent city news</h2></section>",
        }
        spanish = _spanish_field_payload(
            english,
            translator=lambda values: [f"ES {value}" for value in values],
        )
        self.assertEqual(set(spanish), set(english))
        self.assertIn("ES Neighborhood signals", spanish["ci-neighborhood-brochure"])
        self.assertIn("ES Recent city news", spanish["ci-evidence-ledger"])

    def test_weekly_city_selection_skips_archived_cms_items(self):
        rows = _city_rows(
            [
                {"id": "active-id", "fieldData": {"name": "Cancún", "slug": "cancun"}},
                {"id": "archived-id", "isArchived": True, "fieldData": {"name": "Xpu-Ha", "slug": "xpu-ha"}},
            ]
        )
        self.assertEqual([row["id"] for row in rows], ["active-id"])

    def test_page_generator_embeds_package_without_replacing_template_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "template.html"
            output = root / "generated.html"
            template.write_text(
                "<main>reviewed shell</main>"
                "<!-- CITY_PACKAGE_JSON_START -->old<!-- CITY_PACKAGE_JSON_END -->",
                encoding="utf-8",
            )
            package = {
                "city": {"name": "Playa del Carmen"},
                "snapshot_id": "playa-test-1",
                "validation": {"publication_ready": True},
            }

            embed_city_package(template, output, package)

            generated = output.read_text(encoding="utf-8")
            self.assertIn("<main>reviewed shell</main>", generated)
            self.assertIn('"snapshot_id": "playa-test-1"', generated)
            self.assertNotIn("old", generated)

    def test_selector_applies_hard_gates_and_is_deterministic(self):
        policy = SelectionPolicy(min_items=2, max_items=2, max_per_neighborhood=1)
        listings = [
            _listing(1, neighborhood="Coco Beach"),
            _listing(2, neighborhood="Centro"),
            _listing(3, neighborhood="Coco Beach"),
            _listing(4, neighborhood="Centro", city_id="wrong-city") | {
                "fieldData": {
                    **_listing(4, neighborhood="Centro", city_id="wrong-city")["fieldData"],
                    "city": {"id": "wrong-city", "name": "Tulum"},
                }
            },
        ]
        first = select_shortlist(listings, city_name="Playa del Carmen", policy=policy, now=NOW)
        second = select_shortlist(listings, city_name="Playa del Carmen", policy=policy, now=NOW)
        self.assertEqual(first["shortlist"], second["shortlist"])
        self.assertEqual(len(first["shortlist"]), 2)
        self.assertEqual({row["neighborhood"] for row in first["shortlist"]}, {"Coco Beach", "Centro"})
        rejected_ids = {row["property_listing_id"] for row in first["rejected"]}
        self.assertIn("listing-4", rejected_ids)

    def test_selector_supports_live_property_listing_fields_without_guessing_detail_urls(self):
        live = _listing(1)
        field_data = dict(live["fieldData"])
        field_data.pop("listing_url")
        field_data["thumbnail-image"] = field_data.pop("image")
        field_data.pop("availability")
        field_data["total-units-available"] = 3
        field_data["delivery-status-text"] = "Ready"
        field_data["city-2"] = field_data.pop("city")
        candidate, reasons = normalize_listing(
            {**live, "fieldData": field_data},
            city_name="Playa del Carmen",
            policy=SelectionPolicy(),
            now=NOW,
        )
        self.assertIsNone(candidate)
        self.assertTrue(any(reason["code"] == "public_url_missing" for reason in reasons))
        candidate, reasons = normalize_listing(
            {**live, "fieldData": field_data},
            city_name="Playa del Carmen",
            policy=SelectionPolicy(public_url_base="https://www.casamigo.net/property"),
            now=NOW,
        )
        self.assertFalse(reasons, reasons)
        self.assertEqual(candidate["public_url"], "https://www.casamigo.net/property/development-1")
        self.assertNotIn("availability", candidate)
        self.assertNotIn("available_units", candidate)

    def test_selector_prefers_live_api_default_prices_over_display_fallbacks(self):
        live = _listing(1)
        field_data = {
            **live["fieldData"],
            "default-price-min": 148699,
            "default-price-max": 191667,
            "price": "$145,691 - $187,789",
        }
        candidate, reasons = normalize_listing(
            {**live, "fieldData": field_data},
            city_name="Playa del Carmen",
            policy=SelectionPolicy(),
            now=NOW,
        )
        self.assertFalse(reasons, reasons)
        self.assertEqual(candidate["price_usd_min"], 148699)
        self.assertEqual(candidate["price_usd_max"], 191667)
        self.assertEqual(candidate["price_source"], "webflow_api_default_price")

    def test_renderer_allows_cdn_images_but_rejects_external_shortlist_links(self):
        shortlist = [_listing(1)["fieldData"] | {
            "id": "listing-1",
            "property_listing_id": "listing-1",
            "development_name": "Development 1",
            "public_url": "https://www.casamigo.net/properties/development-1",
            "image_url": "https://cdn.example.com/development-1.jpg",
            "image_alt": "Development 1 exterior",
            "neighborhood": "Coco Beach",
        }]
        html = render_investor_shortlist(shortlist, city_name="Playa del Carmen", view_all_url="https://www.casamigo.net/properties")
        self.assertFalse(validate_html_contract({
            "neighborhood_brochure_html": "",
            "investor_shortlist_html": html,
            "evidence_ledger_html": "",
        }))
        external = html.replace("https://www.casamigo.net/properties/development-1", "https://evil.example/listing")
        issues = validate_html_contract({
            "neighborhood_brochure_html": "",
            "investor_shortlist_html": external,
            "evidence_ledger_html": "",
        })
        self.assertTrue(any(issue["code"] == "listing_url_host" for issue in issues))

    def test_shortlist_never_renders_individual_availability_or_velocity(self):
        listing = _listing(1)["fieldData"] | {
            "property_listing_id": "listing-1",
            "development_name": "Development 1",
            "public_url": "https://www.casamigo.net/properties/development-1",
            "image_url": "https://cdn.example.com/development-1.jpg",
            "image_alt": "Development 1 exterior",
            "total-units-available": 12,
            "availability": "Available",
            "velocity": "Fast",
        }
        html = render_investor_shortlist(
            [listing],
            city_name="Playa del Carmen",
            view_all_url="https://www.casamigo.net/properties",
        )
        lowered = html.lower()
        self.assertNotIn("units available", lowered)
        self.assertNotIn("velocity", lowered)
        self.assertNotIn("selling fast", lowered)

    def test_neighborhood_renderer_uses_availability_and_history_not_sell_through(self):
        html = render_neighborhood_brochure(
            [
                {
                    "name": "Centro",
                    "median_price_sqm": 72_200,
                    "price_sqm_currency": "MXN",
                    "sell_through": {"display_percent": 51.7},
                    "available_with_prices_developments": 12,
                    "no_current_price_developments": 3,
                }
            ],
            research={
                "market_state": "Selective opportunity",
                "market_thesis": "Choose verified inventory.",
                "confidence": "Medium",
                "gaps": ["Unit-level availability is not exposed."],
            },
            availability={
                "available_with_prices_developments": 12,
                "limited_developments": 2,
                "sold_out_developments": 0,
                "no_current_price_developments": 3,
                "availability_note": "Pricing is a development-level proxy.",
            },
            price_history=[
                {
                    "scope_type": "city",
                    "scope_name": "Playa del Carmen",
                    "week": "2026-W36",
                    "price_sqm": 72_200,
                    "currency": "MXN",
                    "observation_count": 10,
                    "development_count": 8,
                    "as_of": "2026-09-08T00:00:00Z",
                }
            ],
        )
        lowered = html.lower()
        self.assertNotIn("sell-through", lowered)
        self.assertIn("Availability signals", html)
        self.assertIn("Available price history", html)
        self.assertIn("may overlap", html)
        self.assertIn("Selective opportunity", html)
        self.assertFalse(
            validate_html_contract(
                {
                    "neighborhood_brochure_html": html,
                    "investor_shortlist_html": "",
                    "evidence_ledger_html": "",
                }
            )
        )

    def test_presentation_model_separates_public_news_city_history_and_overlapping_signals(self):
        model = build_presentation_model(
            {
                "city": {"name": "Playa del Carmen", "slug": "playa-del-carmen"},
                "generated_at": NOW,
                "news_window_days": 30,
                "news": [
                    {
                        "title": "Public works improve access",
                        "publisher": "Local Desk",
                        "source_type": "News",
                        "public_url": "https://news.example.test/public-works",
                        "published_at": "2026-09-05T00:00:00Z",
                    },
                    {
                        "title": "Catalog availability update",
                        "publisher": "CASAMIGO research pipeline",
                        "source_type": "News",
                        "published_at": "2026-09-05T00:00:00Z",
                    },
                    {
                        "title": "Best Airbnb stays",
                        "publisher": "Travel Listicle",
                        "source_type": "News",
                        "public_url": "https://travel.example.test/airbnb",
                        "published_at": "2026-09-05T00:00:00Z",
                    },
                ],
                "availability": {
                    "total_developments": 185,
                    "available_with_prices_developments": 83,
                    "limited_developments": 35,
                    "no_current_price_developments": 68,
                    "sold_out_developments": 0,
                },
                "price_sqm_history": [
                    {
                        "scope_type": "city",
                        "scope_name": "Playa del Carmen",
                        "week": "2026-W36",
                        "price_sqm": 72000,
                        "currency": "MXN",
                        "as_of": "2026-09-08T00:00:00Z",
                    },
                    {
                        "scope_type": "city",
                        "scope_name": "Playa del Carmen",
                        "week": "2026-W37",
                        "price_sqm": 2100,
                        "currency": "USD",
                        "as_of": "2026-09-15T00:00:00Z",
                    },
                    {
                        "scope_type": "global",
                        "scope_name": "All tracked cities",
                        "week": "2026-W37",
                        "price_sqm": 5000,
                        "currency": "MXN",
                        "as_of": "2026-09-15T00:00:00Z",
                    },
                ],
            }
        )
        self.assertEqual([row["title"] for row in model["recent_public_news"]], ["Public works improve access"])
        self.assertEqual(model["history"]["capture_count"], 2)
        self.assertEqual(model["history"]["currencies"], ["MXN", "USD"])
        self.assertIsNotNone(model["history"]["benchmark"])
        self.assertFalse(model["availability"]["partition_verified"])
        self.assertFalse(model["availability"]["sum_matches_total"])

    def test_fragment_renderer_uses_presentation_projection_for_city_history(self):
        package = {
            "city": {"name": "Playa del Carmen", "slug": "playa-del-carmen"},
            "generated_at": NOW,
            "news": [],
            "research": {},
            "availability": {"total_developments": 1, "limited_developments": 1},
            "price_sqm_history": [
                {
                    "scope_type": "city",
                    "scope_name": "Playa del Carmen",
                    "week": "2026-W36",
                    "price_sqm": 72000,
                    "currency": "MXN",
                    "as_of": "2026-09-08T00:00:00Z",
                },
                {
                    "scope_type": "global",
                    "scope_name": "All tracked cities",
                    "week": "2026-W36",
                    "price_sqm": 5000,
                    "currency": "MXN",
                    "as_of": "2026-09-08T00:00:00Z",
                },
            ],
            "neighborhoods": [],
            "shortlist": [],
        }
        fragments = render_brochure_fragments(
            package,
            city_name="Playa del Carmen",
            view_all_url="https://www.casamigo.net/properties",
        )
        html = fragments["neighborhood_brochure_html"]
        self.assertIn("72,000 MXN/m²", html)
        self.assertNotIn("5,000 MXN/m²", html)
        self.assertNotIn("All tracked cities", html)

    def test_package_can_be_valid_when_all_release_gates_are_satisfied(self):
        policy = BrochurePolicy(
            view_all_url_verified=True,
            selector=SelectionPolicy(min_items=6, max_items=6, max_per_neighborhood=2),
        )
        listings = [_listing(index, neighborhood=("Coco Beach", "Centro", "Colosio")[index % 3]) for index in range(1, 7)]
        package = build_city_brochure_package(
            _payload(),
            _grounded_research(),
            (row for row in listings),
            city_name="Playa del Carmen",
            snapshot_id="playa-2026-09-08",
            as_of=NOW,
            source_cutoff=NOW,
            generated_at=NOW,
            now=NOW,
            policy=policy,
        )
        self.assertTrue(package["validation"]["publication_ready"], package["validation"]["issues"])
        self.assertEqual(len(package["shortlist"]), 6)
        self.assertEqual(package["schema_version"], "city-brochure.v1")
        self.assertEqual(package["research_manifest"]["status"], "grounded")
        self.assertEqual(package["presentation"]["version"], "city-brochure-presentation.v1")
        self.assertFalse(package["presentation"]["availability"]["partition_verified"])
        neighborhood_html = package["brochure_fragments"]["neighborhood_brochure_html"]
        self.assertIn("Available price history", neighborhood_html)
        self.assertIn("may overlap", neighborhood_html)

    def test_reduced_shortlist_policy_allows_limited_inventory(self):
        policy = BrochurePolicy(
            view_all_url_verified=True,
            allow_reduced_shortlist=True,
            selector=SelectionPolicy(min_items=6, max_items=8, max_per_neighborhood=2),
        )
        package = build_city_brochure_package(
            _payload(),
            _grounded_research(),
            [_listing(1)],
            city_name="Playa del Carmen",
            snapshot_id="playa-reduced-2026-09-08",
            as_of=NOW,
            source_cutoff=NOW,
            generated_at=NOW,
            now=NOW,
            policy=policy,
        )
        self.assertTrue(package["validation"]["publication_ready"], package["validation"]["issues"])
        self.assertEqual(len(package["shortlist"]), 1)
        self.assertEqual(package["shortlist_state"], "reduced")

    def test_refresh_refuses_to_overwrite_nonempty_feed_with_empty_shortlist(self):
        with self.assertRaises(SystemExit):
            _fail_closed_on_empty_shortlist(
                [{"id": "listing-1"}],
                {"selection": {"eligible_count": 0}, "shortlist": []},
                city="Playa del Carmen",
            )

    def test_unfiltered_view_all_scope_is_explicitly_persisted(self):
        policy = BrochurePolicy(
            view_all_url_verified=True,
            view_all_url_scope="unfiltered",
            selector=SelectionPolicy(min_items=6, max_items=6, max_per_neighborhood=2),
        )
        listings = [_listing(index, neighborhood=("Coco Beach", "Centro", "Colosio")[index % 3]) for index in range(1, 7)]
        package = build_city_brochure_package(
            _payload(),
            _grounded_research(),
            listings,
            city_name="Playa del Carmen",
            snapshot_id="playa-2026-09-08",
            as_of=NOW,
            source_cutoff=NOW,
            generated_at=NOW,
            now=NOW,
            policy=policy,
        )
        self.assertTrue(package["validation"]["publication_ready"], package["validation"]["issues"])
        self.assertEqual(package["view_all_url_scope"], "unfiltered")

    def test_field_resolution_payload_and_protected_field_guard(self):
        schema = {"fields": [
            {"slug": "ci-neighborhood-brochure", "displayName": "Neighborhood Brochure"},
            {"slug": "ci-investor-shortlist", "displayName": "Investor Shortlist"},
            {"slug": "ci-evidence-ledger", "displayName": "Evidence Ledger"},
            {"slug": "ci-generation-version"},
        ]}
        field_map = resolve_city_field_map(schema)
        payload = build_city_field_payload({
            "schema_version": "city-brochure.v1",
            "brochure_fragments": {
                "neighborhood_brochure_html": "<section></section>",
                "investor_shortlist_html": "<section></section>",
                "evidence_ledger_html": "<section></section>",
            },
            "shortlist": [],
        }, field_map)
        self.assertEqual(payload["ci-generation-version"], "city-brochure.v1")
        with self.assertRaises(PublicationError):
            guard_city_field_payload({"html-content": "must not change"})

    def test_field_payload_matches_live_webflow_types(self):
        schema = {"fields": [
            {"slug": "ci-neighborhood-brochure", "type": "RichText", "isEditable": True},
            {"slug": "ci-confidence-score", "type": "Number", "isEditable": True},
            {"slug": "ci-snapshot-timestamp", "type": "DateTime", "isEditable": True},
        ]}
        validate_city_field_payload_schema(
            {
                "ci-neighborhood-brochure": "<p>Verified</p>",
                "ci-confidence-score": 0.9,
                "ci-snapshot-timestamp": "2026-09-10T00:00:00Z",
            },
            schema,
        )
        with self.assertRaises(PublicationError):
            validate_city_field_payload_schema({"ci-confidence-score": "high"}, schema)

    def test_brochure_payload_contains_only_brochure_owned_fields(self):
        schema = {"fields": [
            {"slug": "ci-neighborhood-brochure", "type": "RichText", "isEditable": True},
            {"slug": "ci-investor-shortlist", "type": "RichText", "isEditable": True},
            {"slug": "ci-evidence-ledger", "type": "RichText", "isEditable": True},
            {"slug": "ci-market-state", "type": "PlainText", "isEditable": True},
        ]}
        field_map = resolve_city_field_map(schema)
        payload = build_brochure_field_payload({
            "market_state": "Shifting",
            "brochure_fragments": {
                "neighborhood_brochure_html": "<p>Neighborhoods</p>",
                "investor_shortlist_html": "<p>Shortlist</p>",
                "evidence_ledger_html": "<p>Evidence</p>",
            },
        }, field_map)
        self.assertEqual(set(payload), {
            "ci-neighborhood-brochure",
            "ci-investor-shortlist",
            "ci-evidence-ledger",
        })

    def test_live_cities_schema_resolves_existing_fields_but_blocks_missing_brochure_fields(self):
        schema = {"fields": [
            {"slug": "ci-market-state", "displayName": "CI Market State"},
            {"slug": "ci-snapshot-timestamp", "displayName": "CI Snapshot Timestamp"},
            {"slug": "ci-market-summary", "displayName": "CI Market Summary"},
        ]}
        existing = resolve_city_field_map(schema, required_logical_fields=set())
        self.assertEqual(existing["market_state"], "ci-market-state")
        with self.assertRaises(SchemaResolutionError) as context:
            resolve_city_field_map(schema)
        self.assertIn("evidence_ledger", str(context.exception))

    def test_publish_is_idempotent_and_only_rolls_back_owned_fields(self):
        transport = FakeWebflowTransport()
        proposed = {"ci-generation-version": "new", "ci-investor-shortlist": "<section></section>"}
        result = publish_city_item(transport, collection_id="cities", item_id="playa", proposed_fields=proposed)
        self.assertEqual(result["status"], "published")
        self.assertEqual(transport.live["ci-generation-version"], "new")
        calls_after_first = len(transport.calls)
        unchanged = publish_city_item(transport, collection_id="cities", item_id="playa", proposed_fields=proposed)
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(len(transport.calls), calls_after_first + 1)

        failing = FakeWebflowTransport(public_verified=False)
        with self.assertRaises(PublicationError) as context:
            publish_city_item(
                failing,
                collection_id="cities",
                item_id="playa",
                proposed_fields=proposed,
                public_url="https://www.casamigo.net/playa-del-carmen",
            )
        self.assertTrue(context.exception.rollback_attempted)
        self.assertEqual(failing.live, {"ci-generation-version": "old"})
        self.assertTrue(all(key.startswith("ci-") for name, payload in failing.calls if name == "patch" for key in payload))

    def test_localized_city_update_stages_existing_locale_without_publishing_or_changing_status(self):
        transport = FakeLocalizedWebflowTransport()
        proposed = {"ci-evidence-ledger": "<section><h2>Noticias recientes</h2></section>"}
        result = stage_city_item_locale(
            transport,
            collection_id="cities",
            item_id="cancun",
            cms_locale_id="es-cms",
            proposed_fields=proposed,
        )
        self.assertEqual(result["status"], "staged")
        self.assertFalse(result["published"])
        self.assertFalse(result["publish_called"])
        self.assertEqual(transport.variants["es-cms"]["ci-evidence-ledger"], proposed["ci-evidence-ledger"])
        self.assertEqual(transport.variants["en-cms"]["ci-evidence-ledger"], "<p>Old English</p>")
        self.assertFalse(transport.draft_state["es-cms"], "staging must preserve the item's existing publication state")
        patch_calls = [payload for name, payload in transport.calls if name == "patch"]
        self.assertEqual(len(patch_calls), 1)
        self.assertEqual(patch_calls[0]["locale"], "es-cms")
        self.assertIsNone(patch_calls[0]["is_draft"])
        self.assertFalse(any(name == "publish" for name, _ in transport.calls))

    def test_localized_city_update_rejects_protected_legacy_content(self):
        transport = FakeLocalizedWebflowTransport()
        with self.assertRaises(PublicationError):
            stage_city_item_locale(
                transport,
                collection_id="cities",
                item_id="cancun",
                cms_locale_id="es-cms",
                proposed_fields={"html-content": "<p>must not overwrite the legacy brief</p>"},
            )
        self.assertFalse(any(name == "patch" for name, _ in transport.calls))

    def test_requests_transport_targets_locale_and_preserves_existing_item_state(self):
        class Response:
            status_code = 200
            headers = {}
            text = ""
            content = b"{}"

            def raise_for_status(self):
                return None

            def json(self):
                return {"id": "cancun", "fieldData": {}}

        class Session:
            def __init__(self):
                self.calls = []

            def request(self, method, url, **kwargs):
                self.calls.append((method, url, kwargs))
                return Response()

        session = Session()
        transport = RequestsWebflowTransport(api_key="test-key", session=session)
        transport.get_item("cities", "cancun", cms_locale_id="spanish-cms-id")
        transport.patch_item(
            "cities",
            "cancun",
            {"ci-evidence-ledger": "<section>Noticias recientes</section>"},
            cms_locale_id="spanish-cms-id",
            is_draft=None,
            is_archived=None,
        )
        self.assertEqual(session.calls[0][2]["params"], {"cmsLocaleId": "spanish-cms-id"})
        patch_body = session.calls[1][2]["json"]
        self.assertEqual(patch_body["cmsLocaleId"], "spanish-cms-id")
        self.assertNotIn("isDraft", patch_body)
        self.assertNotIn("isArchived", patch_body)

    def test_ledger_works_with_default_sqlite_row_shape(self):
        connection = sqlite3.connect(":memory:")
        ledger = CityBrochureLedger(connection)
        shortlist = [{"property_listing_id": "listing-1", "material_fingerprint": "fp-1"}]
        package = {"metadata": {"input_snapshot_checksum": "in", "generated_content_checksum": "out"}, "shortlist": shortlist, "change_set": {}, "validation": {}}
        created = ledger.create_run(run_id="run-1", city_slug="playa-del-carmen", city_item_id="playa", trigger="manual", package=package)
        self.assertEqual(created["status"], "running")
        updated = ledger.update("run-1", status="succeeded", before_fields={"ci-generation-version": "old"}, public_verified=True)
        self.assertEqual(updated["status"], "succeeded")
        self.assertEqual(ledger.latest_successful("playa-del-carmen")["before_fields"], {"ci-generation-version": "old"})
        self.assertEqual(ledger.latest_successful("playa-del-carmen")["shortlist"], shortlist)

    def test_refresh_cli_records_dry_run_and_reuses_content_checksum(self):
        from ..scripts.refresh_city_brochure import main

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload_path = root / "payload.json"
            research_path = root / "research.json"
            listings_path = root / "listings.json"
            ledger_path = root / "ledger.sqlite"
            plan_path = root / "plan.json"
            package_path = root / "package.json"
            payload_path.write_text(json.dumps(_payload()), encoding="utf-8")
            research_path.write_text(json.dumps(_grounded_research()), encoding="utf-8")
            listings_path.write_text(json.dumps([_listing(index, neighborhood=("Coco Beach", "Centro", "Colosio")[index % 3]) for index in range(1, 7)]), encoding="utf-8")
            args = [
                "--payload", str(payload_path),
                "--research", str(research_path),
                "--listings", str(listings_path),
                "--ledger-db", str(ledger_path),
                "--output", str(package_path),
                "--plan-output", str(plan_path),
                "--view-all-url-verified",
                "--min-items", "6",
                "--max-items", "6",
                "--as-of", NOW,
                "--source-cutoff", NOW,
                "--generated-at", NOW,
                "--now", NOW,
                "--fail-on-blocked",
            ]
            self.assertEqual(main(args), 0)
            first_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(first_plan["ledger"]["state"], "dry_run")
            self.assertFalse(first_plan["webflow_write_performed"])
            self.assertTrue(json.loads(package_path.read_text(encoding="utf-8"))["validation"]["publication_ready"])

            self.assertEqual(main(args), 0)
            second_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(second_plan["ledger"]["state"], "unchanged")
            self.assertEqual(second_plan["run_id"], first_plan["run_id"])

    def test_stale_listing_is_rejected_and_last_package_is_retained_with_freshness_diagnostics(self):
        from ..scripts.refresh_city_brochure import main

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload_path = root / "payload.json"
            research_path = root / "research.json"
            listings_path = root / "listings.json"
            ledger_path = root / "ledger.sqlite"
            plan_path = root / "plan.json"
            package_path = root / "package.json"
            payload_path.write_text(json.dumps(_payload()), encoding="utf-8")
            research_path.write_text(json.dumps(_grounded_research()), encoding="utf-8")
            listings_path.write_text(
                json.dumps(
                    [
                        _listing(index, neighborhood=("Coco Beach", "Centro", "Colosio")[index % 3], updated="2026-07-01T00:00:00Z")
                        for index in range(1, 7)
                    ]
                ),
                encoding="utf-8",
            )
            package_path.write_text("last-successful-package", encoding="utf-8")
            args = [
                "--payload", str(payload_path),
                "--research", str(research_path),
                "--listings", str(listings_path),
                "--ledger-db", str(ledger_path),
                "--output", str(package_path),
                "--plan-output", str(plan_path),
                "--view-all-url-verified",
                "--min-items", "6",
                "--max-items", "6",
                "--as-of", NOW,
                "--source-cutoff", NOW,
                "--generated-at", NOW,
                "--now", NOW,
            ]

            with self.assertRaises(SystemExit):
                main(args)

            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(package_path.read_text(encoding="utf-8"), "last-successful-package")
            self.assertFalse(plan["publication_ready"])
            self.assertEqual(plan["freshness"]["listing_guard_days"], 30)
            self.assertEqual(plan["freshness"]["listing_rejected_freshness_expired"], 6)
            self.assertEqual(plan["freshness"]["selected_count"], 0)
            self.assertFalse(plan["freshness"]["listing_gate_passed"])
            self.assertEqual(plan["weekly_status"], "blocked")

    def test_refresh_cli_reuses_last_successful_shortlist_when_file_is_omitted(self):
        from ..scripts.refresh_city_brochure import main

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload_path = root / "payload.json"
            research_path = root / "research.json"
            listings_path = root / "listings.json"
            ledger_path = root / "ledger.sqlite"
            plan_path = root / "plan.json"
            payload_path.write_text(json.dumps(_payload()), encoding="utf-8")
            research_path.write_text(json.dumps(_grounded_research()), encoding="utf-8")
            listings_path.write_text(json.dumps([_listing(index, neighborhood=("Coco Beach", "Centro", "Colosio")[index % 3]) for index in range(1, 7)]), encoding="utf-8")
            args = [
                "--payload", str(payload_path),
                "--research", str(research_path),
                "--listings", str(listings_path),
                "--ledger-db", str(ledger_path),
                "--plan-output", str(plan_path),
                "--view-all-url-verified",
                "--min-items", "6",
                "--max-items", "6",
                "--as-of", NOW,
                "--source-cutoff", NOW,
                "--generated-at", NOW,
                "--now", NOW,
            ]
            self.assertEqual(main(args), 0)
            first_plan = json.loads(plan_path.read_text(encoding="utf-8"))

            connection = sqlite3.connect(str(ledger_path))
            try:
                connection.execute(
                    "UPDATE city_brochure_runs SET status='succeeded', finished_at='done' WHERE run_id=?",
                    (first_plan["run_id"],),
                )
                connection.commit()
            finally:
                connection.close()

            self.assertEqual(main(args), 0)
            second_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertTrue(second_plan["shortlist"]["previous_source"].startswith("ledger:"))
            self.assertEqual(second_plan["shortlist"]["change_set"]["added"], [])
            self.assertEqual(second_plan["shortlist"]["change_set"]["removed"], [])


if __name__ == "__main__":
    unittest.main()
