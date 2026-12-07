"""Evidence selection, weekly coverage and real Wix update protocol regressions."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from bs4 import BeautifulSoup
from . import wix_city_guides as guides
from reaiupdate.scripts import sync_wix_city_guide as cli


# Every fresh guide now passes the grounded factual review. These tests cover
# selection, protocol, coverage and the Spanish variant, not the review itself,
# so the reviewer is approved for the whole module here;
# test_wix_city_guide_factual_review.py exercises the accuracy lane.
_REVIEW_APPROVED = json.dumps({"approved": True, "issues": []})
_reviewer_patch = None


def setUpModule():
    global _reviewer_patch
    _reviewer_patch = patch.object(guides, "_reviewer", return_value=_REVIEW_APPROVED)
    _reviewer_patch.start()


def tearDownModule():
    if _reviewer_patch is not None:
        _reviewer_patch.stop()


def research(city="Tulum"):
    source = {"internal_id": "news-1", "title": "Transport timetable changes",
              "publisher": "Local News", "source_type": "News",
              "public_url": "https://news.example/report?a=1&b=2",
              "published_at": datetime.now(timezone.utc).date().isoformat()}
    return {"city_name": city, "research_status": "grounded",
            "generated_at": datetime.now(timezone.utc).isoformat(), "sources": [source],
            "news": [copy.deepcopy(source)],
            "deep_market_context": "The town contains houses and condominiums. Prices will double.",
            "regulatory_outlook": "The authority maintains a public permit register.",
            "neighborhood_analysis": {"Centro": "Centro has a central square. "
                "It likely has better utilities. This scarcity drives up prices."}}


def editorial(city="Tulum"):
    return {"sections": [
        {"heading": f"{city} locations and daily life", "paragraphs": [
            {"text": f"{city}'s Centro has a central square and walkable access to local amenities. "
                     "That layout may suit buyers who want daily errands close by.", "source_ids": []},
            {"text": "The municipal permit register is a useful starting point when checking a "
                     "specific development. Buyers can compare the documents with the plans for "
                     "the property they are considering.", "source_ids": []},
        ]},
        {"heading": "Homes and ownership choices", "paragraphs": [
            {"text": "Buyers can compare the property types described in the local brief against "
                     "their intended use. Ask for current documents for the exact home being considered.",
             "source_ids": []},
            {"text": "Ownership responsibilities vary by property. Review the applicable building "
                     "or community documents before comparing costs and services.", "source_ids": []},
        ]},
        {"heading": "Planning and services", "paragraphs": [
            {"text": "Local planning context identifies a public permit register. "
                     "A register entry can guide follow-up, but does not replace checking the parcel's documents.",
             "source_ids": []},
            {"text": "For a specific address, ask which services are available and who maintains them. "
                     "Confirm details in writing rather than assuming nearby properties are identical.",
             "source_ids": []},
        ]},
        {"heading": "Recent transport reporting", "paragraphs": [
            {"text": f"Transport choices are part of comparing daily routines in {city}. The exact "
                     "route and schedule should be checked for the address and times that matter to you.",
             "source_ids": []},
            {"text": f"Local News reported a transport timetable change in {city}; the report is "
                     "useful local context, not evidence of service at an individual address.",
             "source_ids": ["news-1"]},
        ]},
    ]}


class Response:
    status_code, content = 200, b"json"
    def __init__(self, value):
        self.value = value
    def json(self):
        return copy.deepcopy(self.value)


class Session:
    """A multi-item collection keyed by id, like the real one.

    It used to hold a single item and answer every PUT into it. That was fine
    while the writer could only update; once it can create, a fake that ignores
    ids lets a new row overwrite an existing one and a test fails on identity
    rather than on the behaviour it is checking.
    """

    def __init__(self):
        self.item = {"id": "guide", "data": {"title": "Tulum — Homes for Sale",
            "pageSlug": "homes-for-sale-in-tulum", "cityGuideContent": "old",
            "custom": "preserve", "_publishStatus": "PUBLISHED"}}
        self.items = {"guide": self.item}
        self.calls = []
        self.corrupt = False
        self._next_id = 2

    def request(self, method, url, **kwargs):
        self.calls.append((method, kwargs))
        if "/collections/" in url:
            return Response({"collection": {"id": "CityGuides", "fields": [
                {"key": k, "type": v} for k, v in guides.CITY_GUIDE_FIELDS.items()]}})
        if url.endswith("/query"):
            return Response({"dataItems": list(self.items.values())})
        if method == "POST" and url.endswith("/items"):
            item_id = f"guide-{self._next_id}"
            self._next_id += 1
            self.items[item_id] = {
                "id": item_id, "data": copy.deepcopy(kwargs["json"]["dataItem"]["data"])}
            return Response({"dataItem": self.items[item_id]})
        if method == "PUT":
            item_id = url.rsplit("/", 1)[-1].split("?")[0]
            target = self.items.setdefault(item_id, {"id": item_id, "data": {}})
            target["data"] = copy.deepcopy(kwargs["json"]["dataItem"]["data"])
            if self.corrupt:
                target["data"]["title"] = "wrong"
            return Response({"dataItem": target})
        if method == "GET":
            item_id = url.rsplit("/", 1)[-1].split("?")[0]
            return Response({"dataItem": self.items.get(item_id, self.item)})
        return Response({"dataItem": self.item})


class GenerationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)
        p = patch.object(guides, "CACHE_DIR", self.cache)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(guides, "_writer", return_value=json.dumps(editorial()))
        self.writer = p.start()
        self.addCleanup(p.stop)
        self.packet = research()

    def build(self, packet=None):
        return guides.build_city_guide_content("Tulum", packet or self.packet)

    def test_full_research_is_passed_to_freeform_writer(self):
        content = self.build()
        evidence = json.loads(self.writer.call_args.args[0].split("\nEVIDENCE:\n")[1])
        self.assertEqual(evidence["research"], self.packet)
        self.assertIn("Prices will double", evidence["research"]["deep_market_context"])
        self.assertIn("neutral editorial", self.writer.call_args.args[0])
        self.assertNotIn("selected_ids", self.writer.call_args.args[0])
        self.assertIn("daily errands close by", content)

    def test_invalid_schema_or_source_ids_fail_closed(self):
        for raw in ('{"sections":[{"text":"not the required shape"}]}', '{"sections":[]}',
                    json.dumps({"sections": [{"heading": "Unsupported source", "paragraphs": [
                        {"text": "Paragraph text.", "source_ids": ["made-up-id"]}]}]}),
                    'null', 'broken'):
            with self.subTest(raw=raw):
                self.writer.return_value = raw
                with self.assertRaises(guides.WixCityGuideError):
                    self.build()
                for cache in self.cache.iterdir():
                    cache.unlink()

    def test_timeout_fails_closed_without_substituting_canned_copy(self):
        self.writer.side_effect = TimeoutError("do not disclose endpoint details")
        with patch.object(guides.time, "sleep"):
            with self.assertRaisesRegex(guides.WixCityGuideError, "Wix item preserved"):
                self.build()
        # A gateway timeout is retried before the city is reported failed.
        self.assertEqual(self.writer.call_count, 3)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_writer_authors_natural_paragraphs_instead_of_copying_packet_openers(self):
        content = self.build()
        soup = BeautifulSoup(content, "html.parser")
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        self.assertTrue(any(text.startswith("Tulum's Centro") for text in paragraphs))
        self.assertFalse(any(text.startswith("The supplied") for text in paragraphs))
        self.assertFalse(any("research (" in text.casefold() for text in paragraphs))
        self.assertEqual(len(soup.find_all("h2")), 4)

    def test_duplicate_news_headline_is_not_repeated_for_different_urls(self):
        packet = research()
        duplicate = {**packet["sources"][0], "internal_id": "duplicate",
                     "public_url": "https://news.example/alternate"}
        packet["sources"].append(duplicate)
        packet["news"].append(copy.deepcopy(duplicate))
        self.assertEqual(len(guides._verified_news_items(packet)), 1)

    def test_only_registered_news_url_and_terminal_h3(self):
        content = self.build()
        soup = BeautifulSoup(content, "html.parser")
        self.assertEqual([a["href"] for a in soup.find_all("a")], [self.packet["sources"][0]["public_url"]])
        self.assertEqual(soup.div.find_all(recursive=False)[-1].name, "h3")
        self.assertIn("Recent transport reporting", content)
        self.assertNotIn("included in the supplied research", content)

    def test_wix_rich_text_gets_spacer_paragraphs_and_italic_source_links(self):
        soup = BeautifulSoup(self.build(), "html.parser")
        paragraphs = soup.find_all("p")
        self.assertGreaterEqual(sum(p.get_text() == "\u200b" for p in paragraphs), 7)
        links = soup.find_all("a")
        self.assertEqual(len(links), 1)
        self.assertIsNotNone(links[0].find("em"))
        self.assertEqual(links[0].find("em").get_text(strip=True), "Source: news.example")

    def test_only_explicit_registered_sources_render_as_italic_links(self):
        packet = copy.deepcopy(self.packet)
        packet["sources"].append({"internal_id": "planning-1", "title": "Planning note",
            "publisher": "Town Council", "source_type": "Official",
            "public_url": "https://planning.example/permit", "published_at": "2026-10-01"})
        doc = editorial()
        doc["sections"][0]["paragraphs"][0]["source_ids"] = ["planning-1"]
        self.writer.return_value = json.dumps(doc)

        content = guides.build_city_guide_content("Tulum", packet, cache_dir=self.cache)
        soup = BeautifulSoup(content, "html.parser")

        link = next(a for a in soup.find_all("a") if "planning.example" in a["href"])
        self.assertEqual(link["href"], "https://planning.example/permit")
        self.assertEqual(link.find("em").get_text(strip=True), "Source: planning.example")
        self.assertEqual(len(soup.find_all("a")), 2)

    def test_citation_label_is_the_registered_hostname_not_provider_metadata(self):
        """The provider's `publisher` mislabels a source with another article's
        headline (and, elsewhere, a generic "Real Estate"), and its dates are
        inconsistent between packets. The public label is the registered URL's
        own hostname, with `www.` dropped and no publisher or date."""
        packet = copy.deepcopy(self.packet)
        misleading = {
            "publisher": "¿Cuándo son los días festivos y puente de mayo 2025?",
            "public_url": "https://www.grupoanimal.mx/quintana-roo/sociedad/report",
            "published_at": "2026-12-03T16:00:00+00:00",
        }
        packet["sources"][0].update(misleading)
        packet["news"][0].update(copy.deepcopy(misleading))

        soup = BeautifulSoup(self.build(packet), "html.parser")
        link = soup.find("a")
        self.assertEqual(link["href"], "https://www.grupoanimal.mx/quintana-roo/sociedad/report")
        self.assertEqual(link.find("em").get_text(strip=True), "Source: grupoanimal.mx")
        self.assertNotIn("días festivos", link.get_text())
        self.assertNotIn("2026", link.get_text())

    def test_unverified_or_search_redirect_sources_do_not_become_public_links(self):
        self.assertEqual(guides._registered_source_link({
            "publisher": "Data provider (inferred)",
            "public_url": "https://data.example/report",
            "published_at": "2026-10-01",
        }), {})
        self.assertEqual(guides._registered_source_link({
            "publisher": "Local reporting",
            "public_url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc",
            "published_at": "2026-10-01",
        }), {})

    def test_small_draft_is_rewritten_once_to_build_a_landing_page(self):
        tiny = {"sections": [{"heading": "Short opening", "paragraphs": [
            {"text": "A first short paragraph.", "source_ids": []},
            {"text": "A second short paragraph.", "source_ids": []},
        ]}]}
        self.writer.side_effect = [json.dumps(tiny), json.dumps(editorial())]

        content = self.build()

        self.assertIn("daily errands close by", content)
        self.assertEqual(self.writer.call_count, 2)
        self.assertIn("at least four distinct sections", self.writer.call_args.args[0])

    def test_unregistered_citation_gets_one_id_only_repair(self):
        invalid = editorial()
        invalid["sections"][0]["paragraphs"][0]["source_ids"] = ["invented-id"]
        self.writer.side_effect = [json.dumps(invalid), json.dumps(editorial())]

        self.assertIn("daily errands close by", self.build())
        self.assertEqual(self.writer.call_count, 2)
        self.assertIn('"news-1"', self.writer.call_args.args[0])
        self.assertIn("CITATION CORRECTION", self.writer.call_args.args[0])

    def test_citation_repair_that_still_has_unknown_ids_gets_one_fresh_draft(self):
        """Akumal: the guided repair kept the unregistered ID, and one fresh
        draft from the same grounded packet was what recovered the city."""
        invalid = editorial()
        invalid["sections"][0]["paragraphs"][0]["source_ids"] = ["invented-id"]
        self.writer.side_effect = [json.dumps(invalid), json.dumps(invalid),
                                   json.dumps(editorial())]

        content = self.build()

        self.assertIn("daily errands close by", content)
        self.assertEqual(self.writer.call_count, 3)
        self.assertIn("CITATION CORRECTION", self.writer.call_args_list[1].args[0])
        # The recovery is a fresh generation from the packet, not a third
        # guided correction that carries the bad draft forward.
        recovery = self.writer.call_args_list[2].args[0]
        self.assertNotIn("CITATION CORRECTION", recovery)
        self.assertNotIn("FIRST DRAFT", recovery)
        self.assertEqual(json.loads(recovery.split("\nEVIDENCE:\n")[1])["city"], "Tulum")

    def test_fresh_draft_recovery_is_bounded_and_fails_closed(self):
        invalid = editorial()
        invalid["sections"][0]["paragraphs"][0]["source_ids"] = ["invented-id"]
        self.writer.side_effect = [json.dumps(invalid), json.dumps(invalid),
                                   json.dumps(invalid)]

        with self.assertRaisesRegex(guides.WixCityGuideError, "unknown source ID"):
            self.build()

        # Initial draft + citation correction + exactly one fresh draft.
        self.assertEqual(self.writer.call_count, 3)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_only_unknown_source_ids_earn_the_fresh_draft(self):
        invalid = editorial()
        invalid["sections"][0]["paragraphs"][0]["source_ids"] = ["invented-id"]
        # A different defect in the repaired draft must fail closed rather than
        # earn the citation-specific fresh draft.
        broken = {"sections": [{"heading": "Only one", "paragraphs": [
            {"text": "A single paragraph.", "source_ids": []}]}]}
        self.writer.side_effect = [json.dumps(invalid), json.dumps(broken)]

        with self.assertRaises(guides.WixCityGuideError):
            self.build()

        self.assertEqual(self.writer.call_count, 2)

    def test_background_prose_does_not_repeat_packet_provenance_or_research_date(self):
        content = self.build()
        soup = BeautifulSoup(content, "html.parser")
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        self.assertTrue(any(text.startswith("Tulum's Centro has a central square") for text in paragraphs))
        self.assertFalse(any(text.startswith("The supplied") for text in paragraphs))
        self.assertFalse(any("research (" in text.casefold() for text in paragraphs))
        self.assertEqual(len(soup.find_all("h3")), 1)
        self.assertEqual(soup.div.find_all(recursive=False)[-1].name, "h3")

    def test_no_guessed_news_citations_on_background(self):
        soup = BeautifulSoup(self.build(), "html.parser")
        background = next(p for p in soup.find_all("p")
                          if "Centro has a central square" in p.text)
        self.assertIsNone(background.a)

    def test_cache_keys_full_research_and_version(self):
        self.assertEqual(self.build(), self.build())
        self.writer.assert_called_once()
        packet = copy.deepcopy(self.packet)
        packet["extra_full_context"] = "changed"
        self.build(packet)
        with patch.object(guides, "GENERATOR_VERSION", "next"):
            self.build(packet)
        self.assertEqual(self.writer.call_count, 3)

    def test_no_word_count_gates(self):
        for text in ("Short.", "word " * 2000):
            doc = {"sections": [{"heading": f"Section {i}", "paragraphs": [
                {"text": text, "source_ids": []}, {"text": "Another paragraph.", "source_ids": []},
            ]} for i in range(4)]}
            self.assertTrue(guides._validate_editorial(json.dumps(doc), {}))

    def test_tiny_writer_response_gets_one_structure_only_retry(self):
        tiny = {"sections": [{"heading": "Brief page", "paragraphs": [
            {"text": "A short but valid opening paragraph.", "source_ids": []},
            {"text": "A second short paragraph.", "source_ids": []},
        ]}]}
        self.writer.side_effect = [json.dumps(tiny), json.dumps(editorial())]

        content = self.build()

        self.assertIn("daily errands close by", content)
        self.assertEqual(self.writer.call_count, 2)
        self.assertIn("STRUCTURE CORRECTION", self.writer.call_args.args[0])

    def test_writer_prompt_bounds_the_response_to_one_pass(self):
        # The bound is what makes the JSON close; it is not a word-count gate.
        self.assertIn("one writing pass", guides.WRITING_PROMPT)
        self.assertIn("under 130 words", guides.WRITING_PROMPT)

    def test_truncated_draft_gets_one_bounded_shorter_retry(self):
        """Puerto Morelos returned no complete JSON twice at 20k: reasoning had
        spent the budget. The retry must be a shorter request with the cap in the
        instructions, not the same long packet with a note appended."""
        incomplete = guides.WriterIncomplete(
            "length", SimpleNamespace(name="openrouter", model="deepseek/deepseek-v4.1-flash"),
            {"completion_tokens": 20_000,
             "completion_tokens_details": {"reasoning_tokens": 19_500}})
        self.writer.side_effect = [incomplete, json.dumps(editorial())]

        content = self.build()

        self.assertIn("daily errands close by", content)
        self.assertEqual(self.writer.call_count, 2)
        retry = self.writer.call_args_list[1].args[0]
        instructions, _, evidence = retry.partition("\nEVIDENCE:\n")
        self.assertIn(guides.WRITER_LENGTH_CORRECTION, instructions)
        self.assertNotIn(guides.WRITER_LENGTH_CORRECTION, evidence)
        self.assertEqual(json.loads(evidence)["city"], "Tulum")

    def test_double_truncation_fails_closed_with_provider_metadata(self):
        incomplete = guides.WriterIncomplete(
            "length", SimpleNamespace(name="openrouter", model="deepseek/deepseek-v4.1-flash"),
            {"completion_tokens": 20_000,
             "completion_tokens_details": {"reasoning_tokens": 19_900}})
        self.writer.side_effect = [incomplete, incomplete]

        with self.assertRaises(guides.WixCityGuideError) as caught:
            self.build()

        self.assertEqual(self.writer.call_count, 2)
        message = str(caught.exception)
        self.assertIn("no complete JSON response", message)
        self.assertIn("finish_reason='length'", message)
        self.assertIn("openrouter/deepseek/deepseek-v4.1-flash", message)
        self.assertIn("reasoning_tokens=19900", message)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_news_recency_and_identity(self):
        for field, value in (("published_at", "2020-01-01"), ("published_at", "2099-01-01"),
                             ("title", "wrong"), ("public_url", "https://evil.example")):
            packet = copy.deepcopy(self.packet)
            packet["news"][0][field] = value
            self.assertEqual(guides._verified_news_items(packet), [])
            self.assertEqual(guides._editorial_packet("Tulum", packet)["research"], packet)

    def test_identity_grounding_and_date_required(self):
        for changes in ({"city_name": "Bacalar"}, {"research_status": "bad"}, {"generated_at": "bad"}):
            with self.assertRaises(guides.WixCityGuideError):
                self.build({**self.packet, **changes})
        self.writer.assert_not_called()

    def test_live_protocol_readback_and_idempotency(self):
        session = Session()
        before = copy.deepcopy(session.item["data"])
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)
        self.assertEqual(sync.sync("Tulum", self.packet, dry_run=True)["status"], "planned_update")
        self.assertNotIn("PUT", [c[0] for c in session.calls])
        self.assertTrue(sync.sync("Tulum", self.packet)["verified"])
        self.assertEqual(sync.sync("Tulum", self.packet)["status"], "unchanged")
        self.assertEqual([c[0] for c in session.calls].count("PUT"), 1)
        for field in ("title", "pageSlug", "custom"):
            self.assertEqual(session.item["data"][field], before[field])

    def test_first_draft_rejected_then_regenerated_writes_once(self):
        reject = json.dumps({"approved": False, "issues": [
            {"problem": "unsupported_claim",
             "quote": "Local News reported a transport timetable change",
             "reason": "The research does not state this."}]})
        approve = json.dumps({"approved": True, "issues": []})
        session = Session()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)

        with patch.object(guides, "_reviewer", Mock(side_effect=[reject, reject, approve])):
            result = sync.sync("Tulum", self.packet)

        self.assertEqual(result["status"], "updated")
        self.assertEqual([c[0] for c in session.calls].count("PUT"), 1)  # one paired write
        self.assertEqual([a["outcome"] for a in result["generation_attempts"]],
                         ["rejected", "approved"])
        self.assertEqual(result["generation_attempts"][0]["issues"], ["unsupported_claim"])

    def test_both_drafts_rejected_writes_nothing(self):
        reject = json.dumps({"approved": False, "issues": [
            {"problem": "unsupported_claim",
             "quote": "Local News reported a transport timetable change",
             "reason": "The research does not state this."}]})
        session = Session()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)

        with patch.object(guides, "_reviewer", Mock(return_value=reject)):
            with self.assertRaisesRegex(guides.WixCityGuideError, "not approved after 2 attempts"):
                sync.sync("Tulum", self.packet)

        self.assertNotIn("PUT", [c[0] for c in session.calls])
        self.assertEqual(list(self.cache.iterdir()), [])  # no failed draft cached

    def test_an_unverifiable_quote_writes_nothing(self):
        # The quote is not in the draft, so the reviewer is re-asked and then the
        # build is regenerated once; two failures write nothing and cache nothing.
        unverified = json.dumps({"approved": False, "issues": [
            {"problem": "unsupported_claim", "quote": "not in the draft at all",
             "reason": "The research does not state this."}]})
        session = Session()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)

        with patch.object(guides, "_reviewer", Mock(return_value=unverified)):
            with self.assertRaisesRegex(guides.WixCityGuideError, "not approved after 2 attempts"):
                sync.sync("Tulum", self.packet)

        self.assertNotIn("PUT", [c[0] for c in session.calls])
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_ambiguous_missing_and_corrupted_readback(self):
        session = Session()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)
        with patch.object(sync, "_list_items", return_value=[session.item, {**session.item, "id": "other"}]):
            self.assertEqual(sync.sync("Tulum", self.packet)["status"], "ambiguous")
        # A city with no item now gets one, named the way the other guides are.
        # Creating it still runs the full validation and verifies the readback.
        packet = research()
        packet["city_name"] = "Bacalar"
        with patch.object(guides, "_writer", Mock(return_value=json.dumps(editorial("Bacalar")))):
            created = sync.sync("Bacalar", packet)
        self.assertEqual(created["status"], "updated")
        self.assertTrue(created["created"])
        self.assertEqual(created["page_slug"], "bacalar-real-estate")
        self.assertEqual(created["title"], "Bacalar — Homes for Sale")
        self.assertTrue(bytes(json.dumps(created), "utf-8"))
        session.corrupt = True
        with self.assertRaisesRegex(guides.WixCityGuideError, "identity fields changed"):
            sync.sync("Tulum", self.packet)

    def test_a_new_city_keeps_its_accented_name_and_route(self):
        """Cancún's research packet says `Cancun`; the city, its guide and its
        page say `Cancún`."""
        self.assertEqual(guides._display_city("Cancun"), "Cancún")
        self.assertEqual(guides._existing_slug_for_city("Cancun"), "homes-for-sale-in-cancun")
        self.assertEqual(guides._city_key("Cancún"), guides._city_key("Cancun"))

    def test_title_mismatch_never_writes(self):
        session = Session()
        session.item["data"]["title"] = "Other title"
        with self.assertRaisesRegex(guides.WixCityGuideError, "required city identity"):
            guides.WixCityGuideSync(api_key="test", site_id="test", session=session).sync("Tulum", self.packet)
        self.assertNotIn("PUT", [c[0] for c in session.calls])


class ClientTest(unittest.TestCase):
    def test_the_writer_uses_the_shared_chain_and_keeps_its_timeout(self):
        """One exhausted account must not skip every city in the run.

        The writer used to name a single provider, so the balance that killed
        the 2026-11-30 article also failed every guide in the same hour with
        `APIStatusError`. It now walks the host chain; the ceiling stays
        configurable because a full guide outlives 45s and a slow response is a
        lost city.
        """
        seen: dict = {}

        def fake_chat(*, messages, payload=None, timeout=None, providers=None):
            seen["messages"] = messages
            seen["payload"] = payload or {}
            seen["timeout"] = timeout
            provider = SimpleNamespace(name="commandcode", model="a-model")
            return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}, provider

        module = SimpleNamespace(llm_chain=SimpleNamespace(chat=fake_chat))
        with patch.dict("sys.modules", {"mcp_server": module}):
            self.assertEqual(guides._writer("Select\nEVIDENCE:\n{}"), "{}")
            self.assertEqual(seen["timeout"], 240.0)
            self.assertEqual(seen["payload"]["response_format"], {"type": "json_object"})
            self.assertEqual(seen["payload"]["max_tokens"], 20_000)
            # The writer alone disables reasoning, under both gateway keys.
            self.assertEqual(seen["payload"]["thinking"], {"type": "disabled"})
            self.assertEqual(seen["payload"]["reasoning"], {"enabled": False})
            with patch.dict(os.environ, {"MCP_TEXT_TIMEOUT_SECONDS": "300"}):
                guides._writer("Select\nEVIDENCE:\n{}")
            self.assertEqual(seen["timeout"], 300.0)

    def test_an_unfinished_completion_is_not_a_guide(self):
        def fake_chat(**kwargs):
            provider = SimpleNamespace(name="openrouter", model="deepseek/deepseek-v4.1-flash")
            return {"choices": [{"message": {"content": "{\"a\":"}, "finish_reason": "length"}],
                    "usage": {"completion_tokens": 20_000,
                              "completion_tokens_details": {"reasoning_tokens": 19_800}}}, provider

        module = SimpleNamespace(llm_chain=SimpleNamespace(chat=fake_chat))
        with patch.dict("sys.modules", {"mcp_server": module}):
            with self.assertRaises(guides.WriterIncomplete) as caught:
                guides._writer("Select\nEVIDENCE:\n{}")

        error = caught.exception
        self.assertEqual(error.finish_reason, "length")
        self.assertEqual(error.provider, "openrouter/deepseek/deepseek-v4.1-flash")
        self.assertEqual(error.usage["completion_tokens"], 20_000)
        self.assertEqual(error.usage["reasoning_tokens"], 19_800)
        # The reason travels in the message so a run report is actionable.
        self.assertIn("finish_reason='length'", str(error))
        self.assertIn("openrouter/deepseek/deepseek-v4.1-flash", str(error))

    def test_analysis_left_in_reasoning_content_is_not_an_answer(self):
        # A reasoning field can hold a rejected draft; only completed assistant
        # content counts, so empty content is incomplete even at finish "stop".
        def fake_chat(**kwargs):
            provider = SimpleNamespace(name="commandcode", model="a-model")
            return {"choices": [{"message": {"content": "",
                                             "reasoning_content": 'Draft: {"ok":true}'},
                                 "finish_reason": "stop"}]}, provider

        module = SimpleNamespace(llm_chain=SimpleNamespace(chat=fake_chat))
        with patch.dict("sys.modules", {"mcp_server": module}):
            with self.assertRaises(guides.WriterIncomplete) as caught:
                guides._writer("Select\nEVIDENCE:\n{}")

        self.assertEqual(caught.exception.content_chars, 0)
        self.assertIn("no assistant content", str(caught.exception))


class WeeklySelectionTest(unittest.TestCase):
    def test_exact_eight_including_region_without_brief_publication_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").mkdir()
            for city in guides.REQUIRED_CITIES:
                if city != "Riviera Maya":
                    (root / "data" / f"{guides._city_key(city)}_city_research.json").write_text(json.dumps(research(city)))
            summary = root / "summary.json"
            summary.write_text(json.dumps({"results": [{"city": "Holbox", "status": "published"},
                                                      {"city": "Tulum", "status": "blocked"}]}))
            with patch.object(cli, "REPO_ROOT", root):
                jobs = cli._city_jobs(summary)
            self.assertEqual([j["city"] for j in jobs], list(guides.REQUIRED_CITIES))
            self.assertTrue(all("research" in j for j in jobs), jobs)
            region = jobs[6]["research"]
            self.assertEqual(len(region["regional_packets"]), 5)
            self.assertNotIn("Bacalar", [p["city_name"] for p in region["regional_packets"]])
            self.assertNotIn("Cozumel", [p["city_name"] for p in region["regional_packets"]])
            region_doc = editorial("Riviera Maya")
            for section in region_doc["sections"]:
                for paragraph in section["paragraphs"]:
                    paragraph["source_ids"] = []
            writer = Mock(return_value=json.dumps(region_doc))
            with tempfile.TemporaryDirectory() as cache:
                content = guides.build_city_guide_content("Riviera Maya", region,
                    writer=writer, cache_dir=cache)
            prompt_evidence = json.loads(writer.call_args.args[0].split("\nEVIDENCE:\n")[1])
            self.assertEqual(len(prompt_evidence["research"]["regional_packets"]), 5)
            self.assertIn("Akumal", json.dumps(prompt_evidence["research"], ensure_ascii=False))
            self.assertIn("Playa del Carmen", json.dumps(prompt_evidence["research"], ensure_ascii=False))
            self.assertIn("daily errands close by", content)
            self.assertNotIn("The supplied Akumal research", content)
            self.assertNotIn("The supplied Playa del Carmen research", content)

    def test_missing_or_stale_regional_input_is_not_fabricated(self):
        jobs = [{"city": c, "research": research(c)} for c in
                ("Akumal", "Puerto Aventuras", "Puerto Morelos", "Tulum", "Playa del Carmen")]
        with self.assertRaises(RuntimeError):
            cli._regional_research(jobs[:-1])
        jobs[0]["research"]["generated_at"] = "2020-01-01"
        with self.assertRaises(RuntimeError):
            cli._regional_research(jobs)

    def test_malformed_research_is_a_city_failure_not_an_unhandled_batch_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data").mkdir()
            (root / "data" / "akumal_city_research.json").write_text("[]")
            with patch.object(cli, "REPO_ROOT", root):
                jobs = cli._city_jobs(root / "missing-summary.json")
            self.assertEqual(len(jobs), len(guides.REQUIRED_CITIES))
            self.assertEqual(jobs[0]["status"], "failed")
            self.assertIn("JSON object", jobs[0]["error"])


if __name__ == "__main__":
    unittest.main()


class SpanishSession(Session):
    """Session fake that also answers the Wix Multilingual endpoints."""

    def __init__(self, *, existing=None):
        super().__init__()
        self.schema = {"id": "schema-1", "key": {"entityType": "CityGuides", "scope": "SITE"}}
        self.content = existing
        self.writes = []

    def request(self, method, url, **kwargs):
        if url.endswith("/translation-schema/v1/schemas/site"):
            return Response({"schemas": [self.schema]})
        if url.endswith("/translation-content/v1/contents/query"):
            return Response({"contents": [self.content] if self.content else []})
        if url.endswith("/translation-content/v1/contents"):
            content = copy.deepcopy(kwargs["json"]["content"])
            self.content = {**content, "id": "content-1", "publishStatus": "PUBLISHED"}
            self.writes.append(content)
            return Response({"content": self.content})
        if url.endswith("/bulk/contents/update-by-key"):
            content = copy.deepcopy(kwargs["json"]["contents"][0]["content"])
            self.content = {**content, "id": "content-1", "publishStatus": "PUBLISHED"}
            self.writes.append(content)
            return Response({"results": [{"itemMetadata": {"success": True}}]})
        return super().request(method, url, **kwargs)


class HeadlessSpanishSession(Session):
    """The Headless collection: Spanish lives in the item's `translation` field."""

    def __init__(self):
        super().__init__()
        # The Headless item carries `slug` (not the Editor's `pageSlug`) and the
        # Spanish body in `translation`.
        data = self.item["data"]
        data["slug"] = data.pop("pageSlug")
        data["translation"] = ""
        self.puts = []
        self.writes = []

    def request(self, method, url, **kwargs):
        if "/collections/" in url:
            return Response({"collection": {"id": "CityGuides", "fields": [
                {"key": "title", "type": "TEXT"}, {"key": "slug", "type": "TEXT"},
                {"key": "content", "type": "RICH_TEXT"},
                {"key": "translation", "type": "RICH_TEXT"}]}})
        response = super().request(method, url, **kwargs)
        if method == "PUT":
            self.puts.append(copy.deepcopy(kwargs["json"]["dataItem"]["data"]))
        return response


class SpanishVariantTest(unittest.TestCase):
    def setUp(self):
        self.packet = research()
        self.writer = Mock(return_value=json.dumps(editorial()))
        self.patches = [
            patch.object(guides, "_writer", self.writer),
            patch.object(guides, "CACHE_DIR", Path(tempfile.mkdtemp())),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def translator(values):
        return [value.upper() for value in values]

    @staticmethod
    def approving_reviewer(_english, _spanish):
        # The EN↔ES parity review is exercised in
        # test_wix_city_guide_spanish_review.py; here the pair is approved so the
        # persistence protocol is what is under test.
        return {"approved": True, "issues": []}

    def test_spanish_variant_is_written_published_and_verified(self):
        session = SpanishSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)

        result = sync.sync("Tulum", self.packet, spanish=True, translator=self.translator)

        self.assertTrue(result["verified"])
        self.assertEqual(result["spanish"]["status"], "updated")
        self.assertEqual(result["spanish"]["publish_status"], "PUBLISHED")
        self.assertEqual(session.writes[0]["locale"], "es")
        self.assertEqual(session.writes[0]["schemaId"], "schema-1")
        self.assertEqual(session.writes[0]["entityId"], "guide")
        self.assertEqual(sorted(session.writes[0]["fields"]), ["cityGuideContent", "title"])
        self.assertTrue(session.writes[0]["fields"]["title"]["published"])
        self.assertTrue(session.writes[0]["fields"]["title"]["textValue"])

    def test_unchanged_spanish_copy_is_not_rewritten(self):
        session = SpanishSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)
        sync.sync("Tulum", self.packet, spanish=True, translator=self.translator)

        second = sync.sync("Tulum", self.packet, spanish=True, translator=self.translator)

        self.assertEqual(second["spanish"]["status"], "unchanged")
        self.assertEqual(len(session.writes), 1)

    def test_translation_failure_is_reported_without_losing_the_english_update(self):
        session = SpanishSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)

        def broken(_values):
            raise RuntimeError("model unavailable")

        result = sync.sync("Tulum", self.packet, spanish=True, translator=broken)

        self.assertTrue(result["verified"])
        self.assertEqual(result["spanish"]["status"], "failed")
        self.assertIn("model unavailable", result["spanish"]["error"])
        self.assertFalse(session.writes)

    def test_headless_collection_writes_spanish_to_its_own_field(self):
        session = HeadlessSpanishSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)

        result = sync.sync("Tulum", self.packet, spanish=True, translator=self.translator,
                           reviewer=self.approving_reviewer)

        self.assertEqual(result["spanish"]["status"], "updated")
        self.assertEqual(result["spanish"]["field"], "translation")
        self.assertTrue(session.item["data"]["translation"])
        self.assertFalse(session.writes)  # no translation-content call

        again = sync.sync("Tulum", self.packet, spanish=True, translator=self.translator,
                          reviewer=self.approving_reviewer)
        self.assertEqual(again["spanish"]["status"], "unchanged")

    def test_missing_translation_schema_is_a_clear_error(self):
        class NoSchemaSession(SpanishSession):
            def request(self, method, url, **kwargs):
                if url.endswith("/translation-schema/v1/schemas/site"):
                    return Response({"schemas": []})
                return super().request(method, url, **kwargs)

        session = NoSchemaSession()
        sync = guides.WixCityGuideSync(api_key="test", site_id="test", session=session)
        # A missing schema is a site configuration error, not a per-city fluke:
        # it fails loudly so the weekly run reports it instead of silently
        # publishing English on the Spanish pages.
        with patch.object(sync, "_list_items", return_value=[session.item]):
            with self.assertRaisesRegex(guides.WixCityGuideError, "Translation Manager"):
                sync.sync("Tulum", self.packet, spanish=True, translator=self.translator)

    def test_transient_writer_failures_are_retried(self):
        calls = []

        def flaky(prompt):
            calls.append(prompt)
            if len(calls) < 3:
                raise TimeoutError("gateway timeout")
            return "{}"

        with patch.object(guides.time, "sleep"):
            self.assertEqual(guides._call_with_retry(flaky, "p"), "{}")
        self.assertEqual(len(calls), 3)

    def test_permanent_writer_failures_are_not_retried(self):
        calls = []

        def broken(prompt):
            calls.append(prompt)
            raise ValueError("bad prompt")

        with self.assertRaises(ValueError):
            guides._call_with_retry(broken, "p")
        self.assertEqual(len(calls), 1)
