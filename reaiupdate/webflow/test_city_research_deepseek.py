"""Tests for the DeepSeek Search/Fetch city-research boundary."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from . import city_research_deepseek as deepseek
from .city_research_gemini import load_neighborhood_taxonomy


class DeepSeekResearchTest(unittest.TestCase):
    def test_queries_fit_the_search_api_limit(self):
        queries = deepseek.build_queries(
            "Playa del Carmen",
            ["Centro", "Playacar Fase II"],
            year=2026,
        )
        self.assertTrue(any(label.startswith("neighborhood:") for label, _ in queries))
        for label, query in queries:
            self.assertLessEqual(len(query), deepseek.MAX_QUERY_CHARS, label)

    def test_listing_portals_are_not_accepted_as_evidence(self):
        self.assertFalse(deepseek._trusted({"url": "https://www.airbnb.com/rooms/1"}))
        self.assertFalse(deepseek._trusted({"url": "https://www.realtor.com/x"}))
        self.assertTrue(deepseek._trusted({"url": "https://www.eluniversal.com.mx/nota"}))

    def test_source_rows_keep_canonical_url_and_publication_date(self):
        row = deepseek._source_row(
            {
                "title": "Playa del Carmen prices",
                "url": "https://tulugar.com/en/market/mexico/playa-del-carmen",
                "site_name": "TuLugar",
                "date": "2026-10-23T00:00:00+00:00",
                "summary": "October index",
                "authority": 3,
            }
        )
        self.assertEqual(row["public_url"], "https://tulugar.com/en/market/mexico/playa-del-carmen")
        self.assertEqual(row["publisher"], "TuLugar")
        self.assertTrue(row["internal_id"].startswith("deepseek:"))
        self.assertEqual(row["authority"], 3)

    def test_research_packet_is_grounded_from_search_evidence(self):
        evidence_rows = [
            {
                "title": "Playa del Carmen market",
                "url": "https://tulugar.com/en/market/mexico/playa-del-carmen",
                "site_name": "TuLugar",
                "date": "2026-10-23T00:00:00+00:00",
                "summary": "Apartment asking price 3,346 USD per m2 in October 2026.",
                "authority": 3,
            }
        ]
        synthesis = {
            "market_state": "Fragmented",
            "neighborhood_analysis": {"Centro": {"text": "Asking prices fell in October."}},
            "gaps": ["No closing-price series exists."],
        }
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "taxonomy.json"
            with patch.object(deepseek, "search", return_value=evidence_rows), patch.object(
                deepseek, "_synthesize", return_value=synthesis
            ):
                packet = deepseek.research_city_market(
                    "Playa del Carmen",
                    ["Centro"],
                    taxonomy_cache_path=cache,
                )
        self.assertEqual(packet["research_status"], "grounded")
        self.assertEqual(packet["source_count"], 1)
        self.assertEqual(packet["grounding_source_count"], 1)
        self.assertIn("Centro", packet["neighborhood_analysis"])
        self.assertEqual(packet["gaps"], ["No closing-price series exists."])
        self.assertEqual(
            packet["sources"][0]["public_url"],
            "https://tulugar.com/en/market/mexico/playa-del-carmen",
        )

    def test_taxonomy_is_cached_after_the_grounded_call(self):
        results = [
            {
                "title": "Neighborhoods",
                "url": "https://example.com/neighborhoods",
                "site_name": "Example",
                "content": "Centro is the tourist core.",
            }
        ]
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary) / "taxonomy.json"
            with patch.object(deepseek, "search", return_value=results), patch.object(
                deepseek,
                "_synthesize",
                return_value={"neighborhoods": [{"name": "Centro", "role": "tourist core"}]},
            ):
                entry = deepseek.resolve_neighborhood_taxonomy(
                    "Playa del Carmen", cache_path=cache, refresh=True
                )
            self.assertEqual(entry["neighborhoods"][0]["name"], "Centro")
            cached = load_neighborhood_taxonomy("Playa del Carmen", cache_path=cache)
        self.assertEqual(cached["model"], "deepseek:deepseek-flash")
        self.assertEqual(cached["neighborhoods"][0]["role"], "tourist core")

    def test_synthesis_reports_empty_content_instead_of_a_json_error(self):
        with patch.object(
            deepseek,
            "_post",
            return_value={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]},
        ):
            with self.assertRaises(deepseek.DeepSeekResearchError) as raised:
                deepseek._synthesize("prompt", model="deepseek-flash")
        self.assertIn("finish_reason=length", str(raised.exception))

    def test_titles_keep_the_headline_not_the_publisher_or_a_sidebar(self):
        self.assertEqual(
            deepseek._clean_title(
                "Bad Bunny en el Supertazón - El Zenit | Programa de Desarrollo Urbano de Playa del Carmen",
                "Playa del Carmen",
            ),
            "Programa de Desarrollo Urbano de Playa del Carmen",
        )
        self.assertEqual(
            deepseek._clean_title("Prevén aprobar el nuevo PDU | Noticaribe", "Playa del Carmen"),
            "Prevén aprobar el nuevo PDU",
        )

    def test_news_is_taken_from_search_rows_not_from_the_synthesis(self):
        article = {
            "title": "Sedetus alerta por 21 fraccionamientos irregulares en Playa",
            "url": "https://sipse.com/nota",
            "site_name": "sipse.com",
            "date": "2026-10-24T00:00:00+00:00",
            "summary": "Desarrollos irregulares detectados en Playa del Carmen.",
        }
        index = {
            "title": "Playa del Carmen prices",
            "url": "https://tulugar.com/en/market/mexico/playa-del-carmen",
            "site_name": "TuLugar",
            "date": "2026-10-23T00:00:00+00:00",
            "summary": "October index",
        }

        def fake_search(query, **_kwargs):
            return [article] if "news after:" in query else [index]

        synthesis = {
            "market_state": "Fragmented",
            "recent_news": [
                {
                    "title": "Irregular projects found",
                    "publisher": "sipse.com",
                    "url": "https://sipse.com/nota",
                    "published_at": "2026-10-24",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(deepseek, "search", side_effect=fake_search), patch.object(
                deepseek, "_synthesize", return_value=synthesis
            ):
                packet = deepseek.research_city_market(
                    "Playa del Carmen",
                    ["Centro"],
                    taxonomy_cache_path=Path(temporary) / "taxonomy.json",
                )
        self.assertEqual(len(packet["news"]), 1)
        news = packet["news"][0]
        self.assertEqual(news["title"], article["title"])
        self.assertEqual(news["publisher"], "sipse.com")
        self.assertEqual(news["public_url"], "https://sipse.com/nota")
        self.assertEqual(news["source_type"], "News")
        typed = {s["public_url"]: s.get("source_type") for s in packet["sources"]}
        self.assertEqual(typed["https://sipse.com/nota"], "News")
        self.assertEqual(typed["https://tulugar.com/en/market/mexico/playa-del-carmen"], "Research")


if __name__ == "__main__":
    unittest.main()
