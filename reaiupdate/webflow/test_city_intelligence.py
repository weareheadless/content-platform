"""Regression tests for the additive City Intelligence boundary."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from .city_intelligence_mcp import build_mcp_city_payload
from .city_intelligence_fragments import (
    FRAGMENT_KEYS,
    FragmentValidationError,
    build_city_intelligence_fragments,
    build_semantic_force_lists,
)
from .city_intelligence_package import (
    CityPackageValidationError,
    build_city_intelligence_package,
    freshness_state,
    sanitize_fragment,
    validate_city_intelligence_package,
)
from .city_intelligence_webflow import (
    CityIntelligenceCollections,
    CityIntelligenceSchema,
    LIVE_COLLECTIONS,
    LIVE_SCHEMA,
    REQUIRED_LOGICAL_FIELDS,
    build_sync_plan,
)
from .city_research_gemini import (
    GeminiResearchError,
    PROMPT_VERSION,
    RESEARCH_PACKET_VERSION,
    _normalize_taxonomy,
    _promote_grounded_recent_news,
    build_research_prompt,
    build_taxonomy_prompt,
    load_neighborhood_taxonomy,
    normalize_city_research,
    research_city_market,
    resolve_neighborhood_taxonomy,
    revalidate_recent_news,
    translate_text_batch_to_spanish,
)


def _payload() -> dict:
    return {
        "city_name": "Playa del Carmen",
        "snapshot_date": "2026-09-07",
        "macro": {
            "city_median_pps": 4451,
            "city_median_pps_currency": "MXN",
            "city_sell_through": 0.517,
            "active_inventory": 2083,
            "total_inventory": 4312,
            "active_developments": 12,
            "observed_developments": 8,
            "avg_listing_price_usd": 0,
        },
        "regions": [
            {
                "name": "Coco Beach",
                "median_pps": 5200,
                "sell_through": 0.72,
                "inventory": 12,
                "count": 25,
            },
            {
                "name": "Unknown Prices",
                "median_pps": 0,
                "sell_through": 0,
                "inventory": 0,
            },
        ],
        "price_ranges": [
            {"currency": "MXN", "min": 1_000_000, "max": 4_000_000, "development_count": 5}
        ],
        "availability": {
            "state": "observed",
            "sold_out_developments": 1,
            "limited_developments": 3,
            "observed_developments": 4,
        },
        "weekly_updates": [
            {
                "scope_type": "market",
                "scope_name": "All tracked cities",
                "week": "2026-W37",
                "currency": "MXN",
                "current_price_sqm": 5000,
                "previous_price_sqm": 4900,
                "change_percent": 2.04,
                "observation_count": 20,
                "development_count": 10,
                "as_of": "2026-09-08T00:00:00Z",
            },
            {
                "scope_type": "city",
                "scope_name": "Playa del Carmen",
                "week": "2026-W37",
                "currency": "MXN",
                "current_price_sqm": 4600,
                "previous_price_sqm": 4450,
                "change_percent": 3.37,
                "as_of": "2026-09-08T00:00:00Z",
            },
            {
                "scope_type": "region",
                "scope_name": "Coco Beach",
                "week": "2026-W37",
                "currency": "MXN",
                "current_price_sqm": 5400,
                "previous_price_sqm": 5200,
                "change_percent": 3.85,
                "as_of": "2026-09-08T00:00:00Z",
            },
        ],
        "price_sqm_history": [
            {
                "scope_type": "city",
                "scope_name": "Playa del Carmen",
                "week": "2026-W36",
                "currency": "MXN",
                "price_sqm": 4600,
                "observation_count": 8,
                "development_count": 6,
                "as_of": "2026-09-08T00:00:00Z",
            },
        ],
        "news": [
            {
                "title": "Infrastructure update",
                "source_type": "News",
                "publisher": "Research Desk",
                "internal_id": "news-1",
                "observed_at": "2026-09-07T00:00:00Z",
                "published_at": "2026-09-07T00:00:00Z",
            }
        ],
        "asset_classes": {
            "Studio": {"avg_pps": 3900, "count": 14, "avg_size_m2": 39},
            "1 Bed": {"avg_pps": 0, "count": 0},
        },
    }


def _research() -> dict:
    return {
        "market_outlook": "Selective Opportunities",
        "macro_analysis": '<div style="color:red"><p>Measured thesis.</p></div><script>alert(1)</script>',
        "conclusion": "Prioritize verified demand and price discipline.",
        "tailwinds": ["Transit investment is improving access."],
        "headwinds": ["Coverage remains uneven across neighborhoods."],
        "neighborhood_tags": {"Coco Beach": "High velocity"},
        "neighborhood_analysis": {
            "Coco Beach": "Strong short-term demand with established services."
        },
    }


def _schema() -> CityIntelligenceSchema:
    return CityIntelligenceSchema(
        fields={
            collection: {
                logical_name: f"{logical_name}-field"
                for logical_name in required
            }
            for collection, required in REQUIRED_LOGICAL_FIELDS.items()
        }
    )


class CityIntelligencePackageTest(unittest.TestCase):
    def test_gemini_research_packet_preserves_grounded_source_provenance(self):
        packet = normalize_city_research(
            {
                "market_state": "Selective opportunity",
                "market_thesis": "Demand remains strongest near serviced coastal districts.",
                "tailwinds": [
                    {
                        "text": "Mobility investment supports access to established districts.",
                        "source_urls": ["https://example.gov.mx/mobility"],
                    }
                ],
                "headwinds": [
                    {
                        "text": "Infrastructure delivery remains uneven between districts.",
                        "source_urls": ["https://example.gov.mx/infrastructure"],
                    }
                ],
                "sources": [
                    {
                        "title": "Mobility plan",
                        "publisher": "Government source",
                        "url": "https://example.gov.mx/mobility",
                        "source_type": "Regulatory",
                    },
                    {
                        "title": "Infrastructure plan",
                        "publisher": "Government source",
                        "url": "https://example.gov.mx/infrastructure",
                        "source_type": "Infrastructure",
                    },
                ],
            },
            city_name="Playa del Carmen",
            grounding_sources=[
                {
                    "title": "Mobility plan",
                    "url": "https://example.gov.mx/mobility",
                },
            ],
        )

        self.assertEqual(packet["research_packet_version"], RESEARCH_PACKET_VERSION)
        self.assertEqual(packet["prompt_version"], PROMPT_VERSION)
        self.assertEqual(packet["research_status"], "grounded")
        self.assertEqual(packet["grounding_source_count"], 1)
        self.assertEqual(packet["source_count"], 2)
        self.assertEqual(len(packet["sources"]), 2)
        self.assertTrue(packet["tailwinds"][0]["source_ids"])
        self.assertTrue(packet["headwinds"][0]["source_ids"])

    def test_supplied_urls_without_grounding_metadata_remain_unverified(self):
        packet = normalize_city_research(
            {
                "market_thesis": "A source-listed but ungrounded draft.",
                "sources": [
                    {
                        "title": "Planning source",
                        "url": "https://example.gov.mx/planning",
                    }
                ],
            },
            city_name="Playa del Carmen",
        )

        self.assertEqual(packet["research_status"], "unverified_draft")
        self.assertEqual(packet["grounding_source_count"], 0)

    def test_research_prompt_separates_market_forces_from_structured_context(self):
        prompt = build_research_prompt(
            "Playa del Carmen",
            ["Centro", "Colosio"],
            market_context={"median_price_sqm": 69777, "currency": "MXN"},
            year=2026,
        )

        self.assertIn("Google Search grounding", prompt)
        self.assertIn("tailwind", prompt.lower())
        self.assertIn("headwind", prompt.lower())
        self.assertIn("MCP snapshot", prompt)
        self.assertIn("do not replace", prompt.lower())

    def test_recent_news_prompt_excludes_travel_listicles(self):
        prompt = build_research_prompt("Bacalar", year=2026, news_days=15)

        self.assertIn("HARD EXCLUSIONS", prompt)
        self.assertIn("Airbnb", prompt)
        self.assertIn("canonical public article URL", prompt)
        self.assertIn("tourism investment", prompt)

    def test_default_recent_news_window_is_one_month(self):
        prompt = build_research_prompt("Cancún", year=2026)
        self.assertIn("last 30 days", prompt)

    def test_taxonomy_prompt_asks_for_local_knowledge_not_a_search(self):
        prompt = build_taxonomy_prompt("Playa del Carmen", year=2026)

        self.assertIn("Playa del Carmen", prompt)
        self.assertIn("Do not search", prompt)
        self.assertIn('"neighborhoods"', prompt)

    def test_taxonomy_cache_is_reused_instead_of_regenerating(self):
        class NeverCalled:
            def generate_content(self, **_kwargs):  # pragma: no cover - must not run
                raise AssertionError("cached taxonomy should not call the model")

        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "taxonomy.json"
            entry = {
                "city": "Playa del Carmen",
                "version": "city-neighborhood-taxonomy.v1",
                "generated_at": "2026-11-02T00:00:00Z",
                "model": "fake-model",
                "neighborhoods": [{"name": "Centro", "role": "tourist core"}],
            }
            from .city_research_gemini import _write_taxonomy_cache

            _write_taxonomy_cache("Playa del Carmen", entry, cache_path=cache)

            self.assertEqual(
                load_neighborhood_taxonomy("Playa del Carmen", cache_path=cache)["neighborhoods"],
                [{"name": "Centro", "role": "tourist core"}],
            )
            resolved = resolve_neighborhood_taxonomy(
                "Playa del Carmen",
                client=type("Client", (), {"models": NeverCalled()})(),
                cache_path=cache,
            )
        self.assertEqual(resolved["neighborhoods"][0]["name"], "Centro")

    def test_taxonomy_generation_writes_one_entry_per_city(self):
        class FakeModels:
            def generate_content(self, *, model, contents, config):
                return type(
                    "Response",
                    (),
                    {"text": json.dumps({"neighborhoods": [{"name": "Zazil-Ha", "role": "beach core"}, {"name": "Zazil-Ha"}]})},
                )()

        client = type("Client", (), {"models": FakeModels()})()
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "taxonomy.json"
            entry = resolve_neighborhood_taxonomy(
                "Playa del Carmen", client=client, cache_path=cache, refresh=True
            )
            self.assertEqual(entry["neighborhoods"], [{"name": "Zazil-Ha", "role": "beach core"}])
            stored = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(list(stored["cities"]), ["playa-del-carmen"])

    def test_research_prompt_pins_the_neighborhood_vocabulary(self):
        prompt = build_research_prompt("Playa del Carmen", ["Centro", "Zazil-Ha"], year=2026)

        self.assertIn("Neighborhoods that matter to investors", prompt)
        self.assertIn("Do not add or rename neighborhoods", prompt)
        self.assertNotIn("observed by the structured source", prompt)

    def test_research_uses_the_cached_taxonomy_when_no_names_are_passed(self):
        prompts: list[str] = []

        class FakeModels:
            def generate_content(self, *, model, contents, config):
                prompts.append(contents)
                if "Google Search grounding" not in contents:
                    payload = {"neighborhoods": [{"name": "Zazil-Ha", "role": "beach core"}]}
                else:
                    payload = {"market_state": "Selective", "neighborhood_analysis": {}}
                return type("Response", (), {"text": json.dumps(payload)})()

        client = type("Client", (), {"models": FakeModels()})()
        with tempfile.TemporaryDirectory() as temporary:
            packet = research_city_market(
                "Playa del Carmen",
                client=client,
                taxonomy_cache_path=Path(temporary) / "taxonomy.json",
            )
        self.assertEqual(packet["city_name"], "Playa del Carmen")
        self.assertIn("Zazil-Ha", prompts[-1])
        self.assertIn("Google Search grounding", prompts[-1])

    def test_recent_news_normalization_keeps_investor_updates_and_drops_airbnb(self):
        serious_url = "https://example.local/news/land-regularization"
        weak_url = "https://example.com/best-airbnb-stays-bacalar"
        packet = normalize_city_research(
            {
                "recent_news": [
                    {
                        "title": "Land regularization brings legal certainty to Bacalar",
                        "publisher": "Local Political Desk",
                        "url": serious_url,
                        "published_at": "2026-09-10",
                        "category": "Policy",
                        "relevance_note": "Titling can reduce land-banking and ownership risk.",
                        "source_type": "News",
                    },
                    {
                        "title": "Best 2026 Airbnb Stays in Bacalar",
                        "publisher": "Travel Listicle",
                        "url": weak_url,
                        "published_at": "2026-09-09",
                        "category": "Tourism",
                        "relevance_note": "A list of places to stay.",
                        "source_type": "News",
                    },
                ],
                "sources": [
                    {
                        "title": "Land regularization brings legal certainty to Bacalar",
                        "publisher": "Local Political Desk",
                        "url": serious_url,
                    },
                    {
                        "title": "Best 2026 Airbnb Stays in Bacalar",
                        "publisher": "Travel Listicle",
                        "url": weak_url,
                    },
                ],
            },
            city_name="Bacalar",
            generated_at="2026-09-12T12:00:00Z",
            grounding_sources=[
                {"title": "Land regularization brings legal certainty to Bacalar", "url": serious_url},
                {"title": "Best 2026 Airbnb Stays in Bacalar", "url": weak_url},
            ],
            news_days=15,
        )

        self.assertEqual([item["title"] for item in packet["news"]], [
            "Land regularization brings legal certainty to Bacalar"
        ])

    def test_recent_news_normalization_drops_grounding_redirects(self):
        redirect_url = (
            "https://vertexaisearch.cloud.google.com/grounding-api-redirect/temporary"
        )
        packet = normalize_city_research(
            {
                "recent_news": [
                    {
                        "title": "Public works update for Bacalar",
                        "publisher": "Official Desk",
                        "url": redirect_url,
                        "published_at": "2026-09-10",
                        "category": "Infrastructure",
                        "relevance_note": "Public works affect access and utilities.",
                        "source_type": "Official",
                    }
                ],
            },
            city_name="Bacalar",
            generated_at="2026-09-12T12:00:00Z",
            grounding_sources=[{"title": "Public works update", "url": redirect_url}],
            news_days=15,
        )

        self.assertEqual(packet["news"], [])

    def test_recent_news_requires_a_recent_publication_date_not_a_recent_observation(self):
        packet = normalize_city_research(
            {
                "recent_news": [
                    {
                        "title": "Construction investment improves Cancun access",
                        "publisher": "Local Desk",
                        "url": "https://news.example.test/cancun-access",
                        "published_at": "2026-09-05",
                        "observed_at": "2026-09-07",
                        "source_type": "News",
                    },
                    {
                        "title": "Cancun construction plan from 2023",
                        "publisher": "Old Local Desk",
                        "url": "https://news.example.test/cancun-2023",
                        "published_at": "2023-04-12",
                        "observed_at": "2026-09-07",
                        "source_type": "News",
                    },
                    {
                        "title": "Undated Cancun construction article",
                        "publisher": "Undated Desk",
                        "url": "https://news.example.test/cancun-undated",
                        "observed_at": "2026-09-07",
                        "source_type": "News",
                    },
                ]
            },
            city_name="Cancún",
            generated_at="2026-09-08T00:00:00Z",
            grounding_sources=[],
            news_days=30,
        )
        self.assertEqual([item["title"] for item in packet["news"]], [
            "Construction investment improves Cancun access"
        ])
        self.assertEqual(packet["news_window_days"], 30)

    def test_city_package_rejects_stale_mcp_news_even_when_observed_this_week(self):
        payload = _payload()
        payload["news"] = [
            {
                "title": "Recent infrastructure investment update",
                "source_type": "News",
                "publisher": "Local Desk",
                "public_url": "https://news.example.test/recent-infrastructure",
                "published_at": "2026-09-04T00:00:00Z",
                "observed_at": "2026-09-07T00:00:00Z",
            },
            {
                "title": "Old 2023 development article",
                "source_type": "News",
                "publisher": "Old Desk",
                "public_url": "https://news.example.test/old-development-article",
                "published_at": "2023-04-12T00:00:00Z",
                "observed_at": "2026-09-07T00:00:00Z",
            },
        ]
        package = build_city_intelligence_package(
            payload,
            _research(),
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )
        self.assertEqual([item["title"] for item in package["news"]], [
            "Recent infrastructure investment update"
        ])
        self.assertEqual(package["news_window_days"], 30)

    def test_old_normalized_recent_news_is_revalidated_against_this_week(self):
        packet = normalize_city_research(
            {
                "recent_news": [{
                    "title": "Recent construction investment improves access",
                    "publisher": "Local Desk",
                    "url": "https://news.example.test/access-update",
                    "published_at": "2026-08-31",
                    "source_type": "News",
                }],
            },
            city_name="Cancún",
            generated_at="2026-09-01T00:00:00Z",
            grounding_sources=[],
            news_days=30,
        )
        refreshed = revalidate_recent_news(
            packet,
            reference_at="2026-10-15T00:00:00Z",
            news_days=30,
        )
        self.assertEqual(refreshed["news"], [])

    def test_spanish_translation_batch_requires_every_requested_key(self):
        class FakeModels:
            def __init__(self, *, omit_key=None):
                self.omit_key = omit_key

            def generate_content(self, *, model, contents, config):
                payload = json.loads(contents.split("JSON:\n", 1)[1])
                result = {key: f"ES: {value}" for key, value in payload.items() if key != self.omit_key}
                return type("Response", (), {"text": json.dumps(result, ensure_ascii=False)})()

        fake_client = type("Client", (), {"models": FakeModels()})()
        translated = translate_text_batch_to_spanish(
            ["Recent city news", "Investment position"],
            client=fake_client,
            model="fake-model",
        )
        self.assertEqual(translated, ["ES: Recent city news", "ES: Investment position"])

        incomplete_client = type("Client", (), {"models": FakeModels(omit_key="1")})()
        with self.assertRaises(GeminiResearchError):
            translate_text_batch_to_spanish(
                ["Recent city news", "Investment position"],
                client=incomplete_client,
                model="fake-model",
            )

    def test_spanish_translation_retries_transient_provider_errors(self):
        class FlakyModels:
            def __init__(self, failures):
                self.failures = failures
                self.calls = 0

            def generate_content(self, *, model, contents, config):
                self.calls += 1
                if self.calls <= self.failures:
                    raise RuntimeError(
                        "503 UNAVAILABLE. {'error': {'code': 503, "
                        "'message': 'This model is currently experiencing high demand.'}}"
                    )
                payload = json.loads(contents.split("JSON:\n", 1)[1])
                return type(
                    "Response", (),
                    {"text": json.dumps({key: f"ES: {value}" for key, value in payload.items()})},
                )()

        models = FlakyModels(2)
        fake_client = type("Client", (), {"models": models})()
        with patch("reaiupdate.webflow.city_research_gemini.time.sleep") as sleep:
            translated = translate_text_batch_to_spanish(
                ["Recent city news"],
                client=fake_client,
                model="fake-model",
            )
        self.assertEqual(translated, ["ES: Recent city news"])
        self.assertEqual(models.calls, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_spanish_translation_fails_fast_on_permanent_errors(self):
        class FailingModels:
            def __init__(self):
                self.calls = 0

            def generate_content(self, *, model, contents, config):
                self.calls += 1
                raise RuntimeError("API key not valid. Please pass a valid API key.")

        models = FailingModels()
        fake_client = type("Client", (), {"models": models})()
        with patch("reaiupdate.webflow.city_research_gemini.time.sleep") as sleep:
            with self.assertRaises(GeminiResearchError):
                translate_text_batch_to_spanish(
                    ["Recent city news"],
                    client=fake_client,
                    model="fake-model",
                )
        self.assertEqual(models.calls, 1)
        self.assertEqual(sleep.call_count, 0)

    def test_promote_grounded_news_reads_nested_packet_sources(self):
        redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/article"
        direct = "https://example.local/news/public-works"
        raw = {
            "research_packet": {
                "sources": [
                    {
                        "internal_id": "gemini:news-1",
                        "title": "Public works improve Bacalar access",
                        "publisher": "Local Political Desk",
                        "url": redirect,
                        "published_at": "2026-09-11",
                        "source_type": "News",
                        "relevance_note": "Road and drainage investment can reduce access risk.",
                    }
                ]
            }
        }
        with patch(
            "reaiupdate.webflow.city_research_gemini._resolve_grounding_url",
            return_value=direct,
        ):
            promoted = _promote_grounded_recent_news(
                raw,
                reference_at=datetime(2026, 9, 12, tzinfo=timezone.utc),
                news_days=15,
            )

        self.assertEqual(len(promoted), 1)
        self.assertEqual(promoted[0]["public_url"], direct)

    def test_package_keeps_gemini_manifest_and_evidence_separate_from_mcp_metrics(self):
        research = normalize_city_research(
            {
                "market_thesis": "A selective market with differentiated neighborhood demand.",
                "tailwinds": ["Serviced districts retain buyer attention."],
                "headwinds": ["Construction and infrastructure timing require diligence."],
                "sources": [
                    {
                        "title": "Official planning source",
                        "url": "https://example.gov.mx/planning",
                        "publisher": "Planning authority",
                    }
                ],
            },
            city_name="Playa del Carmen",
            grounding_sources=[
                {
                    "title": "Official planning source",
                    "url": "https://example.gov.mx/planning",
                }
            ],
        )
        package = build_city_intelligence_package(
            _payload(),
            research,
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        self.assertEqual(package["schema_version"], "city-intelligence.v3")
        self.assertEqual(package["research"]["status"], "grounded")
        self.assertEqual(package["research"]["source_count"], 1)
        self.assertEqual(package["metrics"]["median_price_sqm"]["value"], 4451.0)
        self.assertEqual(package["evidence"][0]["title"], "Official planning source")
        self.assertEqual(package["forces"]["tailwinds"][0]["text"], "Serviced districts retain buyer attention.")

    def test_package_maps_snapshot_without_zero_filling(self):
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        self.assertEqual(package["city"]["slug"], "playa-del-carmen")
        self.assertEqual(package["metrics"]["median_price_sqm"]["value"], 4451.0)
        self.assertEqual(package["metrics"]["median_price_sqm"]["unit"], "MXN/m²")
        self.assertNotIn("sell_through", package["metrics"])
        self.assertEqual(package["metrics"]["units_available"]["value"], 2083)
        self.assertNotIn("average_listing_price_usd", package["metrics"])
        self.assertEqual(package["freshness"]["state"], "current")
        self.assertEqual(package["unit_economics"], [])
        self.assertEqual(package["price_ranges"][0]["currency"], "MXN")
        self.assertEqual(package["availability"]["sold_out_developments"], 1)
        self.assertEqual(package["city_weekly_update"]["change_percent"], 3.37)
        self.assertEqual(package["market_weekly_update"]["scope_name"], "All tracked cities")
        self.assertEqual(package["market_weekly_update"]["observation_count"], 20)
        self.assertEqual(package["price_sqm_history"][0]["price_sqm"], 4600.0)
        self.assertEqual(package["news"][0]["title"], "Infrastructure update")
        self.assertEqual(package["neighborhoods"][0]["signal"], "Momentum")
        self.assertEqual(
            package["neighborhoods"][0]["weekly_update"]["current_price_sqm"],
            5400,
        )
        self.assertNotIn(
            "Unknown Prices", {row["name"] for row in package["neighborhoods"]}
        )

    def test_fragment_sanitizer_keeps_semantics_and_removes_dangerous_markup(self):
        sanitized, dropped = sanitize_fragment(
            '<p style="color:red" onclick="bad()">Safe <strong>text</strong></p>'
            '<script>alert(1)</script><iframe src="bad"></iframe>'
        )

        self.assertEqual(sanitized, "<p>Safe <strong>text</strong></p>")
        self.assertIn("script", dropped)
        self.assertIn("iframe", dropped)
        self.assertNotIn("style=", sanitized)
        self.assertNotIn("onclick", sanitized)

    def test_neighborhood_interpretation_is_not_clipped_at_the_package_boundary(self):
        long_interpretation = " ".join(
            f"Verified neighborhood detail {index}." for index in range(120)
        )
        research = _research() | {
            "neighborhood_analysis": {"Coco Beach": long_interpretation}
        }
        package = build_city_intelligence_package(
            _payload(),
            research,
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )
        interpretation = package["neighborhoods"][0]["interpretation_html"]
        self.assertIn("Verified neighborhood detail 119", interpretation)
        self.assertNotIn("truncated", package["neighborhoods"][0].get("sanitized_tags", []))

    def test_fragment_builder_has_explicit_keys_and_semantic_force_lists(self):
        research = {
            "market_thesis": "Demand is strongest in established districts.",
            "investment_position": {
                "text": "Prioritize serviced locations and verify execution risk.",
                "actions": ["Compare pricing", "Review infrastructure", "Confirm title"],
            },
            "deep_market_context": "Tourism, mobility, and construction timing shape the market.",
            "regulatory_outlook": "Planning changes require project-level diligence.",
            "methodology": "The brief separates grounded research from structured observations.",
            "tailwinds": [
                {
                    "text": "Transit investment supports access.",
                    "source_ids": ["research-mobility"],
                }
            ],
            "headwinds": [
                {
                    "text": "Infrastructure delivery remains uneven.",
                    "source_ids": ["research-infrastructure"],
                }
            ],
        }

        fragments = build_city_intelligence_fragments(research)
        self.assertEqual(set(fragments), set(FRAGMENT_KEYS))
        self.assertTrue(fragments["market_thesis_html"].startswith("<p>"))
        self.assertIn("<p>", fragments["investment_position_html"])
        self.assertIn("<ul>", fragments["investment_position_html"])
        self.assertIn("</ul>", fragments["investment_position_html"])

        force_lists = build_semantic_force_lists(research)
        self.assertTrue(force_lists["tailwinds"].startswith("<ul>"))
        self.assertTrue(force_lists["headwinds"].startswith("<ul>"))
        self.assertIn("[source:research-mobility]", force_lists["tailwinds"])
        self.assertIn("[source:research-infrastructure]", force_lists["headwinds"])

    def test_methodology_fragment_has_deterministic_source_boundary_fallback(self):
        fragments = build_city_intelligence_fragments(
            {"market_thesis": "A selective market."}
        )

        self.assertIn("<p>", fragments["methodology_html"])
        self.assertIn("Structured metrics come from the city snapshot", fragments["methodology_html"])
        self.assertIn("Missing values remain unreported", fragments["methodology_html"])

    def test_fragments_are_content_only_and_safely_escaped(self):
        fragments = build_city_intelligence_fragments(
            {
                "market_thesis": (
                    '<div class="layout" id="bad" style="color:red">'
                    '<section><p>Safe & sound <strong>signal</strong>.</p></section>'
                    '<script>alert("bad")</script><iframe src="bad"></iframe>'
                    "</div>"
                ),
                "investment_position": "Use a measured posture.",
                "deep_market_context": "Context remains subject to verification.",
                "regulatory_outlook": "Review applicable planning rules.",
                "methodology": "Compare the source packet with the snapshot.",
            }
        )
        html = fragments["market_thesis_html"]
        self.assertEqual(html, "<p>Safe &amp; sound <strong>signal</strong>.</p>")
        for fragment in fragments.values():
            self.assertNotRegex(
                fragment,
                r"<(?:script|style|iframe|svg|form|div|section|header|footer|main|aside|h[1-6])\b",
            )
            self.assertNotRegex(fragment, r"\s(?:style|class|id|on[a-z-]+)\s*=")
            self.assertNotIn("<table", fragment)

    def test_fragment_source_urls_reconcile_to_source_ids(self):
        force_lists = build_semantic_force_lists(
            {
                "tailwinds": [
                    {
                        "text": "A published plan supports mobility investment.",
                        "source_urls": ["https://example.gov.mx/mobility/"],
                    }
                ],
                "headwinds": [],
                "sources": [
                    {
                        "internal_id": "planning-mobility",
                        "public_url": "https://example.gov.mx/mobility",
                    }
                ],
            }
        )
        self.assertIn("[source:planning-mobility]", force_lists["tailwinds"])

    def test_fragment_paragraph_and_list_limits_are_enforced(self):
        too_many_paragraphs = {
            "market_thesis": "<p>One.</p><p>Two.</p><p>Three.</p>",
        }
        with self.assertRaises(FragmentValidationError) as context:
            build_city_intelligence_fragments(too_many_paragraphs)
        self.assertTrue(
            any(
                issue["code"] == "fragment_paragraph_limit"
                for issue in context.exception.issues
            )
        )

        too_many_actions = {
            "investment_position": (
                "<p>Posture.</p>"
                "<ul><li>One</li><li>Two</li><li>Three</li><li>Four</li></ul>"
            )
        }
        with self.assertRaises(FragmentValidationError) as context:
            build_city_intelligence_fragments(too_many_actions)
        self.assertTrue(
            any(
                issue["code"] == "fragment_list_limit"
                for issue in context.exception.issues
            )
        )

    def test_force_lists_preserve_all_claims_and_long_context_remains_bounded(self):
        claims = [f"Force {index}" for index in range(6)]
        force_lists = build_semantic_force_lists(
            {"tailwinds": claims, "headwinds": claims}
        )
        self.assertEqual(force_lists["tailwinds"].count("<li>"), 6)
        self.assertEqual(force_lists["headwinds"].count("<li>"), 6)

        long_context = " ".join("context" for _ in range(1501))
        with self.assertRaises(FragmentValidationError) as context:
            build_city_intelligence_fragments(
                {"deep_market_context": long_context}
            )
        self.assertTrue(
            any(
                issue["code"] == "fragment_word_limit"
                for issue in context.exception.issues
            )
        )

    def test_package_exposes_fragment_and_force_boundaries(self):
        research = {
            "market_thesis": "A differentiated market requires selectivity.",
            "investment_position": "Prioritize evidence-backed opportunities.",
            "deep_market_context": "Demand is shaped by tourism and mobility.",
            "regulatory_outlook": "Review zoning and infrastructure timing.",
            "methodology": "Structured metrics and research claims remain separate.",
            "tailwinds": [
                {"text": "Mobility investment supports demand.", "source_ids": ["mobility"]}
            ],
            "headwinds": [
                {"text": "Delivery timing remains a risk.", "source_ids": ["delivery"]}
            ],
            "sources": [
                {"title": "Mobility", "internal_id": "mobility"},
                {"title": "Delivery", "internal_id": "delivery"},
            ],
        }
        package = build_city_intelligence_package(
            _payload(),
            research,
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        self.assertEqual(set(package["fragments"]), set(FRAGMENT_KEYS))
        self.assertIn("[source:mobility]", package["force_fragments"]["tailwinds"])
        self.assertEqual(package["forces"]["tailwinds"][0]["source_ids"], ["mobility"])

    def test_package_preserves_all_market_forces(self):
        forces = [{"text": f"Force {index}"} for index in range(6)]
        package = build_city_intelligence_package(
            _payload(),
            {
                **_research(),
                "tailwinds": forces,
                "headwinds": forces,
            },
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        self.assertEqual(len(package["forces"]["tailwinds"]), 6)
        self.assertEqual(len(package["forces"]["headwinds"]), 6)

    def test_package_rejects_unsafe_force_fragment_serialization(self):
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )
        package["force_fragments"]["tailwinds"] = '<ul class="bad"><li>Unsafe</li></ul>'

        issues = validate_city_intelligence_package(package)

        self.assertTrue(
            any(issue["code"] == "forbidden_fragment_attribute" for issue in issues)
        )

    def test_freshness_is_deterministic_and_configurable(self):
        current = freshness_state(
            "2026-09-08T00:00:00Z", now="2026-09-08T12:00:00Z"
        )
        stale = freshness_state(
            "2026-07-01T00:00:00Z", now="2026-09-08T12:00:00Z"
        )
        unverified = freshness_state(None, now="2026-09-08T12:00:00Z")

        self.assertEqual(current["state"], "current")
        self.assertEqual(stale["state"], "stale")
        self.assertEqual(unverified["state"], "unverified")

    def test_opportunities_are_snapshot_bound_and_city_scoped(self):
        listings = [
            {
                "id": "listing-value",
                "name": "Value House",
                "city": "Playa del Carmen",
                "category": "Value Opportunity",
                "delta_pct": -12.4,
                "price_per_sqm": 3900,
            },
            {
                "id": "listing-other-city",
                "name": "Other City",
                "city": "Tulum",
                "category": "Prime Collection",
            },
        ]
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            property_listings=listings,
            snapshot_id="playa-2026-09-07-test",
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        self.assertEqual(len(package["opportunities"]), 1)
        opportunity = package["opportunities"][0]
        self.assertEqual(opportunity["property_listing_id"], "listing-value")
        self.assertEqual(opportunity["snapshot_id"], package["snapshot_id"])
        self.assertEqual(opportunity["why_it_qualifies"], "12% below the selected market benchmark.")

    def test_opportunities_accept_live_webflow_option_ids_and_field_slugs(self):
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            property_listings=[
                {
                    "id": "webflow-listing-id",
                    "fieldData": {
                        "name": "Live Listing",
                        "slug": "live-listing-playa-del-carmen",
                        "city-2": "687fb1c1cf874c5eb88b8d2f",
                        "investment-tag": "c1f97752919bf8a09dddb6bf9a4bde99",
                        "default-price-min": 100000,
                        "default-price-max": 120000,
                        "price-per-sqm-2": 4200,
                        "sold-percentage": 80,
                        "delta-perc": -12,
                        "analyst-rating": "High-Yield Opportunity",
                    },
                }
            ],
            snapshot_id="playa-2026-09-07-webflow-test",
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        self.assertEqual(len(package["opportunities"]), 1)
        opportunity = package["opportunities"][0]
        self.assertEqual(opportunity["opportunity_category"], "Value Opportunity")
        self.assertEqual(opportunity["property_listing_id"], "webflow-listing-id")
        self.assertEqual(opportunity["price_per_sqm"], 4200.0)

    def test_sync_plan_is_dry_run_and_isolated_to_new_collections(self):
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )
        collections = CityIntelligenceCollections(
            snapshots="snapshots-id",
            unit_economics="unit-id",
            neighborhood_signals="neighborhood-id",
            opportunities="opportunity-id",
            evidence="evidence-id",
        )
        schema = _schema()

        plan = build_sync_plan(package, collections=collections, schema=schema)

        self.assertTrue(plan["dry_run"])
        self.assertFalse(plan["writes_enabled"])
        self.assertFalse(plan["publish"])
        self.assertTrue(plan["requires_user_confirmation"])
        self.assertTrue(plan["schema_ready"])
        self.assertFalse(plan["research_ready"])
        self.assertFalse(plan["promotion_ready"])
        self.assertIn("grounded Gemini city-market research is missing", plan["promotion_blockers"])
        self.assertEqual(plan["legacy_writes"], [])
        self.assertEqual(set(plan["collections"]), {
            "snapshots",
            "unit_economics",
            "neighborhood_signals",
            "opportunities",
            "evidence",
        })
        self.assertTrue(
            all("html-content" not in action["field_data"] for action in plan["actions"])
        )

    def test_sync_plan_rejects_legacy_field_mapping(self):
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )
        collections = CityIntelligenceCollections(
            snapshots="snapshots-id",
            unit_economics="unit-id",
            neighborhood_signals="neighborhood-id",
            opportunities="opportunity-id",
            evidence="evidence-id",
        )
        schema = _schema()
        schema.fields["snapshots"]["market_thesis_html"] = "html-content"  # type: ignore[index]

        with self.assertRaises(CityPackageValidationError):
            build_sync_plan(package, collections=collections, schema=schema)

    def test_live_sync_plan_maps_aggregate_fields_and_skips_unit_rows(self):
        package = build_city_intelligence_package(
            _payload(),
            _research(),
            now="2026-09-08T00:00:00Z",
            generated_at="2026-09-08T00:00:00Z",
        )

        plan = build_sync_plan(
            package,
            collections=LIVE_COLLECTIONS,
            schema=LIVE_SCHEMA,
        )

        snapshot = next(
            action for action in plan["actions"] if action["collection"] == "snapshots"
        )
        self.assertEqual(snapshot["field_data"]["price-sqm-currency"], "MXN")
        self.assertIn("price-range-summary", snapshot["field_data"])
        self.assertEqual(snapshot["field_data"]["sold-out-developments"], 1)
        self.assertEqual(
            sum(action["collection"] == "unit_economics" for action in plan["actions"]),
            0,
        )

    def test_mcp_adapter_builds_aggregate_payload_and_currency_safe_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "mcp.sqlite"
            news_path = root / "news.jsonl"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE developments (
                    slug TEXT PRIMARY KEY, name TEXT, location TEXT, zone TEXT,
                    price_range TEXT, status TEXT, last_verified TEXT,
                    updated_at TEXT, lifecycle_state TEXT
                );
                CREATE TABLE documents (
                    dev_slug TEXT, drive_file_id TEXT, doc_type TEXT,
                    modified_time TEXT
                );
                CREATE TABLE extracted (
                    dev_slug TEXT, drive_file_id TEXT, doc_type TEXT,
                    data TEXT, created_at TEXT
                );
                CREATE TABLE price_sqm (
                    dev_slug TEXT, drive_file_id TEXT, currency TEXT,
                    studio REAL, price_1_bed REAL, price_2_bed REAL,
                    price_3_bed REAL, price_4_bed REAL, penthouse REAL,
                    villa REAL, general REAL, updated_at TEXT, created_at TEXT
                );
                CREATE TABLE price_sqm_history (
                    dev_slug TEXT, dev_name TEXT, drive_file_id TEXT,
                    zone TEXT, location TEXT, currency TEXT, studio REAL,
                    price_1_bed REAL, price_2_bed REAL, price_3_bed REAL,
                    price_4_bed REAL, penthouse REAL, villa REAL,
                    general REAL, captured_at TEXT
                );
                """
            )
            connection.executemany(
                """
                INSERT INTO developments
                (slug, name, location, zone, price_range, status,
                 last_verified, updated_at, lifecycle_state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        "alpha",
                        "Alpha Playa",
                        "Playa del Carmen",
                        "Centro",
                        "MX$1,000,000 - MX$2,000,000",
                        None,
                        "2026-09-08T00:00:00Z",
                        "2026-09-08T00:00:00Z",
                        "active",
                    ),
                    (
                        "beta",
                        "Beta Playa",
                        "Playa del Carmen",
                        "Centro",
                        None,
                        None,
                        "2026-09-08T00:00:00Z",
                        "2026-09-08T00:00:00Z",
                        "active",
                    ),
                    (
                        "archived",
                        "Archived Playa",
                        "Playa del Carmen",
                        "Centro",
                        "MX$1,000,000 - MX$2,000,000",
                        None,
                        "2026-09-08T00:00:00Z",
                        "2026-09-08T00:00:00Z",
                        "archived",
                    ),
                ],
            )
            connection.execute(
                "INSERT INTO documents VALUES (?, ?, ?, ?)",
                ("alpha", "file-alpha", "price_list", "2026-09-08T00:00:00Z"),
            )
            connection.execute(
                "INSERT INTO extracted VALUES (?, ?, ?, ?, ?)",
                (
                    "alpha",
                    "file-alpha",
                    "price_list",
                    json.dumps(
                        {
                            "price_range": "MX$1,100,000 - MX$2,100,000",
                            "description": "Some units are reserved; availability remains limited.",
                        }
                    ),
                    "2026-09-08T00:00:00Z",
                ),
            )
            connection.execute(
                "INSERT INTO price_sqm VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "alpha",
                    "file-alpha",
                    "MXN",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    60_000,
                    "2026-09-08T00:00:00Z",
                    "2026-09-08T00:00:00Z",
                ),
            )
            connection.executemany(
                "INSERT INTO price_sqm_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "alpha",
                        "Alpha Playa",
                        "file-alpha",
                        "Centro",
                        "Playa del Carmen",
                        "MXN",
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        50_000,
                        "2026-09-01T00:00:00Z",
                    ),
                    (
                        "alpha",
                        "Alpha Playa",
                        "file-alpha",
                        "Centro",
                        "Playa del Carmen",
                        "MXN",
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        55_000,
                        "2026-09-08T00:00:00Z",
                    ),
                ],
            )
            connection.commit()
            connection.close()
            news_path.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-09-08T00:00:00Z",
                        "listing": "Alpha Playa",
                        "summary": "Alpha Playa infrastructure update",
                        "category": "infrastructure",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            payload = build_mcp_city_payload(
                "Playa del Carmen",
                db_path=db_path,
                news_path=news_path,
                now="2026-09-09T00:00:00Z",
            )

        self.assertEqual(payload["macro"]["active_developments"], 2)
        self.assertEqual(payload["macro"]["observed_developments"], 1)
        self.assertEqual(payload["price_ranges"][0]["currency"], "MXN")
        self.assertEqual(payload["availability"]["limited_developments"], 1)
        self.assertEqual(payload["availability"]["priced_developments"], 1)
        self.assertEqual(payload["availability"]["no_current_price_developments"], 1)
        self.assertEqual(payload["availability"]["price_list_developments"], 1)
        city_update = next(
            update for update in payload["weekly_updates"] if update["scope_type"] == "city"
        )
        self.assertEqual(city_update["currency"], "MXN")
        self.assertEqual(city_update["change_percent"], 10.0)
        market_update = next(
            update for update in payload["weekly_updates"] if update["scope_type"] == "market"
        )
        self.assertEqual(market_update["scope_name"], "All tracked cities")
        self.assertEqual(market_update["observation_count"], 1)
        self.assertEqual(market_update["development_count"], 1)
        self.assertEqual(market_update["coverage_state"], "partial")
        self.assertIsNone(market_update["change_percent"])
        self.assertEqual(
            sum(
                row["scope_type"] == "city"
                for row in payload["price_sqm_history"]
            ),
            2,
        )
        self.assertEqual(len(payload["news"]), 1)


if __name__ == "__main__":
    unittest.main()
