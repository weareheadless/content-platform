"""Tests for the weekly objective Wix Blog article workflow; all providers are mocked."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from reaiupdate.wix_blog import editorial as article
from reaiupdate.wix_blog import mcp_sources as article_mcp_sources


def city_research(city: str, now: datetime) -> dict:
    items = []
    sources = []
    for index, (title, summary) in enumerate((
        (f"{city} planning update", f"The municipal plan for {city} is under review."),
        (f"{city} infrastructure report", f"A public works project was reported for {city}."),
    )):
        source_id = f"{city.lower().replace(' ', '-')}-news-{index}"
        source = {
            "internal_id": source_id,
            "title": title,
            "publisher": "Local News",
            "source_type": "News",
            "public_url": f"https://news.example/{source_id}",
            "published_at": now.isoformat(),
        }
        sources.append(source)
        items.append({**source, "investor_summary": summary})
    return {
        "city_name": city,
        "research_status": "grounded",
        "generated_at": now.isoformat(),
        "news_window_days": 30,
        "sources": sources,
        "news": items,
        "market_thesis": f"The supplied market analysis for {city} remains uncertain.",
        "deep_market_context": f"{city} is a coastal community with several distinct areas.",
        "regulatory_outlook": f"Planning for {city} includes public infrastructure questions.",
        "neighborhood_analysis": {"Centro": f"{city} Centro is described in the research."},
        "headwinds": [],
        "tailwinds": [],
        "sources": sources + [{
            "internal_id": f"{city.lower().replace(' ', '-')}-background-1",
            "title": f"{city} Municipal Plan", "publisher": "Town Council",
            "source_type": "Official", "public_url": f"https://planning.example/{_city_key(city)}",
            "published_at": now.isoformat(),
        }],
    }


def article_plan():
    return {
        "angle": "How regional planning and infrastructure reports intersect with property due diligence.",
        "idea_summary": "A balanced weekly read on regional property context and uncertainty.",
        "keyword_candidates": [
            "Riviera Maya real estate market", "Riviera Maya property market update",
            "buying property in Riviera Maya", "Riviera Maya infrastructure real estate",
            "Mexico coastal property due diligence", "Riviera Maya real estate news",
        ],
        "unsplash_query": "Riviera Maya coastline aerial",
    }


def editorial_shortlist():
    return {
        "status": "shortlist", "selected_index": 0, "skip_reason": "",
        "candidates": [{
            "question": "What do the latest local planning reports establish about regional infrastructure?",
            "angle": "Separate reported planning steps from completed work and property-level assumptions.",
            "why_now": "Recent reporting provides a concrete update worth checking against its actual status.",
            "source_ids": ["akumal:akumal-news-0", "bacalar:bacalar-news-0"],
            "uncertainties": ["The supplied reports do not establish parcel-level impacts."],
            "mcp_development_queries": [],
        }],
    }


def new_coverage_decision():
    return {"disposition": "new_analysis", "target_post_id": None, "target_draft_id": None,
            "rationale": "Existing posts do not answer this specific reporting question.",
            "new_value": "Compare reported planning status with what the sources do not establish."}


def article_document(keyword="Riviera Maya real estate market"):
    return {
        "title": "Riviera Maya Real Estate: What This Week's Reports Do—and Don't—Tell Buyers",
        "excerpt": "A measured look at regional planning and infrastructure news, what it establishes, and the property-level questions that remain.",
        "meta_title": "Riviera Maya Real Estate Market | Weekly Brief",
        "meta_description": "A weekly Riviera Maya real estate market brief examines recent planning and infrastructure reports, their limits, and practical questions for careful buyers.",
        "primary_keyword": keyword,
        "related_keywords": ["Riviera Maya property market update", "buying property in Riviera Maya"],
        "update_note": None,
        "sections": [
            {"heading": "What the reports say", "blocks": [
                {"type": "paragraph", "text": "Local reporting describes planning discussions and infrastructure work in several Riviera Maya communities. Each item concerns a named place and should be read in that local context.", "source_ids": ["akumal:akumal-news-0"], "bold_phrases": ["a named place"]},
                {"type": "paragraph", "text": "These reports do not establish the condition, access, permits, or value of any particular property. Readers can use them to frame questions for a specific address.", "source_ids": ["bacalar:bacalar-news-0"], "bold_phrases": []},
            ]},
            {"heading": "A regional market is not one market", "blocks": [
                {"type": "paragraph", "text": "The supplied city research describes different local contexts across the region. Comparing a named neighborhood requires current, comparable evidence rather than a regional headline alone.", "source_ids": [], "bold_phrases": []},
            ]},
            {"heading": "Questions for further verification", "blocks": [
                {"type": "paragraph", "text": "For a property under consideration, ask which planning documents and service records apply to the parcel. Confirm answers with the relevant authority and an independent local adviser.", "source_ids": [], "bold_phrases": []},
                {"type": "bulleted_list", "items": [
                    {"text": "Check whether a stated project is proposed, approved, underway, or complete.", "source_ids": ["akumal:akumal-news-0"], "bold_phrases": ["proposed, approved, underway, or complete"]},
                    {"text": "Confirm any property-specific impact with records for the actual address.", "source_ids": ["bacalar:bacalar-news-0"], "bold_phrases": []},
                ]},
            ]},
        ],
    }


class FakeCrawler:
    def __init__(self, domain="www.susimacdonald.com", empty_keyword_metrics=False):
        self.domain = domain
        self.empty_keyword_metrics = empty_keyword_metrics
        self.calls = []
        self.article_research_limit = None

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "seo_get_project":
            return {"site": {"domain": self.domain}, "connections": {"dataforseo": {"status": "active"}}}
        if name == "seo_get_search_summary":
            return {"top_queries": [
                {"query": "Tulum homes for sale", "clicks": 7, "impressions": 120,
                 "ctr": 0.058, "position": 8.5},
                {"query": "hospital near me", "clicks": 15, "impressions": 500,
                 "ctr": 0.03, "position": 6.0},
            ]}
        if name == "seo_list_article_keyword_research":
            self.article_research_limit = arguments.get("limit")
            return {"runs": []}
        if name == "seo_request_article_keyword_research":
            return {"run_id": "keyword-run", "status": "requested"}
        if name == "seo_request_article_serp_research":
            return {"run_id": "serp-run", "status": "requested"}
        if name == "seo_get_article_keyword_research_status":
            return {"status": "completed"}
        if name == "seo_get_article_keyword_research":
            if arguments["run_id"] == "keyword-run":
                if self.empty_keyword_metrics:
                    return {"result": []}
                return {"result": [
                    {"keyword": "Riviera Maya real estate market", "volume": 1200,
                     "difficulty": 28, "competition": 0.4, "competitionLevel": "MEDIUM"},
                    {"keyword": "Riviera Maya property market update", "volume": 400,
                     "difficulty": 12, "competition": 0.2, "competitionLevel": "LOW"},
                ]}
            return {"result": {
                "organic": [{"rank": 1, "domain": "example.org", "title": "Market guide",
                             "url": "https://example.org/guide", "description": "Regional guide."}],
                "peopleAlsoAsk": [{"question": "What should buyers verify?", "url": "https://example.org/faq"}],
                "relatedSearches": ["Riviera Maya property market update"],
            }}
        raise AssertionError(f"unexpected CrawlSEO tool: {name}")


class FakeUnsplash:
    def __init__(self):
        self.downloads = 0

    def search(self, query, *, target_locations=None):
        self.query = query
        self.target_locations = target_locations or []
        return {"urls": {"regular": "https://images.unsplash.com/photo-123?fit=crop"},
                "links": {"download_location": "https://api.unsplash.com/photos/123/download",
                          "html": "https://unsplash.com/photos/123"},
                "user": {"name": "A. Photographer", "links": {"html": "https://unsplash.com/@photographer"}},
                "width": 1600, "height": 900, "alt_description": "Coastline at dusk",
                "_weekly_location_match": (target_locations or ["Riviera Maya"])[0]}

    def record_download(self, photo):
        self.downloads += 1


class FakeWix:
    def __init__(self, already_exists=False, published=False, posts=None, drafts=None, post_detail=None):
        self.created = None
        self.imported = 0
        self.already_exists = already_exists
        self.published = published
        self.slug_checks = []
        self.posts = list(posts or [])
        self.drafts = list(drafts or [])
        self.post_detail = post_detail
        self.updated = None
        self.updated_draft = None
        self.updated_draft = None

    def list_published_posts(self):
        return self.posts

    def list_draft_posts(self):
        return self.drafts

    def get_post(self, post_id):
        if self.post_detail is None or str(self.post_detail.get("id")) != str(post_id):
            raise AssertionError("unexpected post id")
        return self.post_detail

    def get_post_summary(self, post_id):
        row = next((item for item in self.posts if str(item.get("id")) == str(post_id)), None)
        if row is None:
            raise AssertionError("unexpected summary post id")
        return row

    def get_draft_post(self, draft_id):
        row = next((item for item in self.drafts if str(item.get("id")) == str(draft_id)), None)
        if row is None:
            raise AssertionError("unexpected draft id")
        return row

    def existing_slug(self, slug):
        self.slug_checks.append(slug)
        return self.already_exists

    def published_slug(self, slug):
        return self.published

    def categories(self):
        return [{"id": "cat-market", "label": article.ARTICLE_CATEGORY}]

    def tags(self):
        return [{"id": "tag-riviera", "label": "Riviera Maya"},
                {"id": "tag-akumal", "label": "Akumal"},
                {"id": "tag-bacalar", "label": "Bacalar"}]

    def author_member_id(self, nickname):
        assert nickname == "Susi MacDonald"
        return "member-susi"

    def import_image(self, photo, slug):
        self.imported += 1
        return {"media_id": "wix-image-1", "url": "https://static.wixstatic.com/media/image.jpg",
                "width": 1600, "height": 900, "alt_text": "Coastline at dusk",
                "photographer": "A. Photographer",
                "photographer_url": "https://unsplash.com/@photographer?utm_source=casamigo&utm_medium=referral",
                "photo_url": "https://unsplash.com/photos/123?utm_source=casamigo&utm_medium=referral"}

    def create_and_publish(self, draft, slug):
        self.created = (draft, slug)
        return {"status": "published_new", "post_id": "published-post", "slug": slug, "verified": True}

    def create_as_draft(self, draft, slug):
        self.created = (draft, slug)
        return {"status": "draft_created", "draft_id": "new-draft", "slug": slug, "verified": True}

    def update_existing_post(self, post_id, draft, *, publish, expected_fingerprint):
        self.updated = (post_id, draft, publish, expected_fingerprint)
        return {"status": "updated_existing" if publish else "update_draft_created",
                "post_id": post_id, "draft_id": "update-draft", "slug": self.post_detail.get("slug"),
                "verified": True}

    def update_unpublished_draft(self, draft_id, draft, *, publish, expected_fingerprint):
        self.updated_draft = (draft_id, draft, publish, expected_fingerprint)
        return {"status": "published_new" if publish else "draft_updated",
                "post_id": "published-from-draft" if publish else None,
                "source_draft_id": draft_id, "slug": self.drafts[0].get("seoSlug"), "verified": True}

    def update_unpublished_draft(self, draft_id, draft, *, publish, expected_fingerprint):
        self.updated_draft = (draft_id, draft, publish, expected_fingerprint)
        return {"status": "published_new" if publish else "draft_updated",
                "post_id": "published-from-draft" if publish else None,
                "source_draft_id": draft_id, "slug": self.drafts[0].get("seoSlug"), "verified": True}


def build_fixture_dir(root: Path, now: datetime):
    (root / "data").mkdir(parents=True, exist_ok=True)
    for city in article.REQUIRED_MARKET_CITIES:
        (root / "data" / f"{_city_key(city)}_city_research.json").write_text(
            json.dumps(city_research(city, now)), encoding="utf-8")


_city_key = article._city_key


class WeeklyArticleTests(unittest.TestCase):
    def setUp(self):
        self.mcp_recent_patcher = patch.object(article, "load_recent_mcp_article_sources",
            return_value={"status": "no_recent_shareable_updates", "sources": [], "issues": []})
        self.mcp_recent_patcher.start()

    def tearDown(self):
        self.mcp_recent_patcher.stop()

    def test_wix_credentials_are_required_but_seo_and_unsplash_are_not_preflight_gates(self):
        with patch.dict("os.environ", {"WIX_API_KEY": "", "WIX_SITE_ID": ""}):
            with self.assertRaisesRegex(article.WeeklyArticleError, "WIX_API_KEY/WIX_SITE_ID"):
                article.run_weekly_article(wix=None)

    def test_gathers_fresh_news_without_arbitrary_city_or_story_count_gates(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            packet = article.build_weekly_evidence(root / "data", now=now)
            stale = article.build_weekly_evidence(root / "data", now=now + timedelta(days=20))
        self.assertEqual(packet["fresh_city_packet_count"], len(article.REQUIRED_MARKET_CITIES))
        self.assertTrue(packet["recent_news"])
        self.assertTrue(all(story["url"].startswith("https://news.example/") for story in packet["recent_news"]))
        self.assertTrue(any(source["source_type"] == "Official" for source in packet["registered_sources"]))
        self.assertEqual(stale["fresh_city_packet_count"], 0)
        self.assertEqual(stale["recent_news"], [])

    def test_redirected_news_is_excluded_without_failing_evidence_collection(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for city in article.REQUIRED_CITIES[:4]:
                value = city_research(city, now)
                for source in value["sources"]:
                    source["public_url"] = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
                for story in value["news"]:
                    story["public_url"] = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
                (root / f"{_city_key(city)}_city_research.json").write_text(json.dumps(value), encoding="utf-8")
            packet = article.build_weekly_evidence(root, now=now)
        self.assertEqual(packet["recent_news"], [])
        self.assertEqual(packet["fresh_city_packet_count"], 4)

    def test_topic_and_coverage_contracts_use_editorial_evidence_and_known_wix_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 10, 16, tzinfo=timezone.utc)
            root = Path(directory)
            build_fixture_dir(root, now)
            evidence = article.build_weekly_evidence(root / "data", now=now)
        selected = article.validate_topic_shortlist(json.dumps(editorial_shortlist()), evidence)
        self.assertEqual(selected["status"], "shortlist")
        self.assertEqual(selected["candidates"][0]["source_ids"][0], "akumal:akumal-news-0")
        shortlist_with_null_reason = {**editorial_shortlist(), "skip_reason": None}
        self.assertEqual(article.validate_topic_shortlist(
            json.dumps(shortlist_with_null_reason), evidence,
        )["skip_reason"], "")
        posts = [{"id": "known-post", "title": "Older local planning analysis"}]
        decision = article.validate_coverage_decision(json.dumps({
            "disposition": "update_existing", "target_post_id": "known-post", "target_draft_id": None,
            "rationale": "Fresh reporting changes the earlier assessment.", "new_value": "A documented reassessment.",
        }), posts, [])
        self.assertEqual(decision["disposition"], "update_existing")
        with self.assertRaisesRegex(article.WeeklyArticleError, "inventoried published Wix post"):
            article.validate_coverage_decision(json.dumps({
                "disposition": "update_existing", "target_post_id": "invented", "target_draft_id": None,
                "rationale": "Update.", "new_value": "New evidence.",
            }), posts, [])

    def test_keyword_choice_is_after_editorial_topic_and_dataforseo_supports_not_controls(self):
        plan = article.validate_plan(json.dumps(article_plan()), expected_topic=editorial_shortlist()["candidates"][0])
        selected, ranked = article.select_primary_keyword([
            {"keyword": plan["keyword_candidates"][0], "volume": 100, "difficulty": 70},
            {"keyword": plan["keyword_candidates"][1], "volume": 90, "difficulty": 5},
        ], plan["keyword_candidates"])
        self.assertEqual(selected, plan["keyword_candidates"][1])
        self.assertEqual(len(ranked), 2)
        with self.assertRaises(article.WeeklyArticleError):
            article.validate_plan(json.dumps({**article_plan(), "keyword_candidates": ["one"]}))

    def test_gsc_fallback_filters_irrelevant_queries_and_uses_site_history_only(self):
        rows = article.filter_gsc_queries([
            {"query": "hospital near me", "impressions": 9000, "clicks": 900},
            {"query": "Tulum homes for sale", "impressions": 120, "clicks": 7, "position": 8.5},
            {"query": "Riviera Maya real estate", "impressions": 85, "clicks": 5, "position": 10},
        ])
        self.assertEqual([row["query"] for row in rows], ["Tulum homes for sale", "Riviera Maya real estate"])
        keyword, signal = article.select_gsc_keyword(rows, article_plan()["keyword_candidates"])
        self.assertIn(keyword, {row["query"] for row in rows})
        self.assertEqual(signal["source"], "Google Search Console")

    def test_ricos_document_formats_headings_paragraphs_lists_and_citations(self):
        doc = article_document()
        doc["sections"][0]["blocks"][0]["source_ids"].append("akumal:duplicate-story-record")
        news = [{"id": "akumal:akumal-news-0", "publisher": "Local News", "published_at": "16 Oct 2026",
                 "url": "https://news.example/akumal"},
                {"id": "bacalar:bacalar-news-0", "publisher": "Local News", "published_at": "16 Oct 2026",
                 "url": "https://news.example/bacalar"}]
        evidence = {"recent_news": news, "registered_sources": [{
            "id": "akumal:duplicate-story-record", "publisher": "Local News",
            "published_at": "16 Oct 2026", "url": "https://news.example/akumal",
        }]}
        result = article.validate_article(json.dumps(doc), evidence, doc["primary_keyword"],
                                          topic_source_ids={"akumal:akumal-news-0"})
        image = {"media_id": "image-id", "width": 1600, "height": 900,
                 "alt_text": "A coastal landscape", "photographer": "Photographer",
                 "photographer_url": "https://unsplash.com/@photographer"}
        source_map = {story["id"]: story for story in news}
        source_map["akumal:duplicate-story-record"] = evidence["registered_sources"][0]
        rich = article.build_ricos_content(result, source_map, image)
        types = [node["type"] for node in rich["nodes"]]
        self.assertIn("HEADING", types)
        self.assertNotIn("IMAGE", types)
        self.assertIn("BULLETED_LIST", types)
        heading = next(node for node in rich["nodes"] if node["type"] == "HEADING")
        heading_marks = heading["nodes"][0]["textData"]["decorations"]
        self.assertTrue(any(mark["type"] == "BOLD" for mark in heading_marks))
        paragraphs = [node for node in rich["nodes"] if node["type"] == "PARAGRAPH"]
        self.assertTrue(all(node["style"].get("paddingBottom") == article.ARTICLE_PARAGRAPH_PADDING
                            for node in paragraphs))
        text_nodes = [child for node in paragraphs for child in node.get("nodes", [])]
        all_marks = [mark for child in text_nodes for mark in (child.get("textData") or {}).get("decorations", [])]
        self.assertTrue(any(mark["type"] == "ITALIC" for mark in all_marks))
        self.assertTrue(any(mark["type"] == "LINK" for mark in all_marks))
        self.assertTrue(any(mark["type"] == "BOLD" for mark in all_marks))
        first_article_paragraph = next(
            node for node in rich["nodes"] if node["type"] == "PARAGRAPH"
            and any(child.get("textData", {}).get("text", "").startswith("Local reporting")
                    for child in node.get("nodes", []))
        )
        citation_urls = [decoration["linkData"]["link"]["url"]
                         for child in first_article_paragraph["nodes"]
                         for decoration in child.get("textData", {}).get("decorations", [])
                         if decoration.get("type") == "LINK"]
        self.assertEqual(len(citation_urls), len(set(citation_urls)))
        duplicated = json.loads(json.dumps(rich))
        paragraph_node = next(node for node in duplicated["nodes"] if node["type"] == "PARAGRAPH"
                              and any(child.get("textData", {}).get("text", "").startswith("Local reporting")
                                      for child in node.get("nodes", [])))
        citation_node = next(child for child in paragraph_node["nodes"]
                             if any(dec.get("type") == "LINK"
                                    for dec in child.get("textData", {}).get("decorations", [])))
        paragraph_node["nodes"].append(json.loads(json.dumps(citation_node)))
        repaired = article.dedupe_ricos_source_links(duplicated)
        repaired_paragraph = next(node for node in repaired["nodes"] if node["type"] == "PARAGRAPH"
                                  and any(child.get("textData", {}).get("text", "").startswith("Local reporting")
                                          for child in node.get("nodes", [])))
        repaired_urls = [dec["linkData"]["link"]["url"] for child in repaired_paragraph["nodes"]
                         for dec in child.get("textData", {}).get("decorations", [])
                         if dec.get("type") == "LINK"]
        self.assertEqual(len(repaired_urls), len(set(repaired_urls)))

    def test_unsplash_rejects_unrelated_location_and_selects_topic_local_cover(self):
        class Response:
            status_code = 200
            def __init__(self, results):
                self.results = results
            def json(self):
                return {"results": self.results}

        class Session:
            def __init__(self, results):
                self.results = results
            def get(self, *_args, **_kwargs):
                return Response(self.results)

        def photo(photo_id, city, description):
            return {"id": photo_id, "urls": {"regular": f"https://images.unsplash.com/{photo_id}"},
                    "links": {"download_location": f"https://api.unsplash.com/photos/{photo_id}/download",
                              "html": f"https://unsplash.com/photos/{photo_id}"},
                    "user": {"name": "Photographer", "links": {"html": "https://unsplash.com/@photo"}},
                    "location": {"name": city, "city": city, "country": "Mexico"},
                    "alt_description": description, "tags": []}

        wrong = photo("pacific", "Puerto Escondido, Oaxaca", "Small island in the ocean")
        local = photo("bacalar", "Bacalar, Quintana Roo", "Bacalar lagoon in southern Mexico")
        selected = article.UnsplashClient("test-key", session=Session([wrong, local])).search(
            "Bacalar land regularization", target_locations=["Bacalar", "Tulum"],
        )
        self.assertEqual(selected["id"], "bacalar")
        self.assertEqual(selected["_weekly_location_match"], "Bacalar")
        with self.assertRaisesRegex(article.WeeklyArticleError, "verifiable location relevance"):
            article.UnsplashClient("test-key", session=Session([wrong])).search(
                "Bacalar land regularization", target_locations=["Bacalar", "Tulum"],
            )

    def test_mcp_context_reads_only_exact_active_public_shareable_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "mcp.db"
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE developments(slug TEXT, name TEXT, lifecycle_state TEXT, data_state TEXT);
                CREATE TABLE drive_scan_state(dev_slug TEXT, source_health TEXT);
                CREATE TABLE development_drive_mappings(dev_slug TEXT, is_current INTEGER, mapping_state TEXT, folder_kind TEXT);
                CREATE TABLE documents(id INTEGER, dev_slug TEXT, drive_file_id TEXT, drive_name TEXT,
                    doc_type TEXT, public_url TEXT, modified_time TEXT, extracted_at TEXT, text_path TEXT,
                    publicly_shareable INTEGER, relevance TEXT);
                CREATE TABLE extracted(dev_slug TEXT, drive_file_id TEXT, data TEXT);
            """)
            conn.execute("INSERT INTO developments VALUES ('akumal-grove','Akumal Grove','active','current')")
            conn.execute("INSERT INTO drive_scan_state VALUES ('akumal-grove','healthy')")
            conn.execute("INSERT INTO development_drive_mappings VALUES ('akumal-grove',1,'verified','development_root')")
            conn.execute("INSERT INTO documents VALUES (1,'akumal-grove','public-file','Current brochure',"
                         "'brochure','https://docs.example/public.pdf','2026-10-10','2026-10-11',NULL,1,'relevant')")
            conn.execute("INSERT INTO documents VALUES (2,'akumal-grove','private-file','Private file',"
                         "'brochure','https://docs.example/private.pdf','2026-10-10','2026-10-11',NULL,0,'relevant')")
            conn.execute("INSERT INTO extracted VALUES ('akumal-grove','public-file',?)",
                         (json.dumps({"price_range": "USD 200,000-250,000", "amenities": ["pool"]}),))
            conn.commit()
            conn.close()
            packet = article.load_mcp_article_context(["Akumal Grove"], db_path=db)
            recent = article_mcp_sources.load_recent_mcp_article_sources(
                db_path=db, now=datetime(2026, 10, 16, tzinfo=timezone.utc),
            )
            ambiguous = article.load_mcp_article_context(["Unknown Development"], db_path=db)
        self.assertEqual(packet["status"], "resolved")
        self.assertEqual(len(packet["sources"]), 1)
        self.assertEqual(packet["sources"][0]["facts"]["price_range"], "USD 200,000-250,000")
        self.assertEqual(len(recent["sources"]), 1)
        self.assertIn("modified_at", recent["sources"][0])
        self.assertEqual(ambiguous["status"], "no_exact_match")

    def _run_writer(self, article_doc=None, coverage=None, *, include_meta_repair=None, correction=None):
        values = [json.dumps(editorial_shortlist()), json.dumps(coverage or new_coverage_decision()),
                  json.dumps(article_plan())]
        doc = article_doc or article_document()
        values.append(json.dumps(doc))
        if include_meta_repair is not None:
            values.append(json.dumps(include_meta_repair))
        if correction is not None:
            values.append(json.dumps(correction))
        return Mock(side_effect=values)

    def test_no_news_skips_without_keyword_or_image_calls(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            writer, crawler, unsplash, wix = Mock(), Mock(), FakeUnsplash(), FakeWix()
            result = article.run_weekly_article(data_dir=Path(directory), writer=writer,
                crawler=crawler, unsplash=unsplash, wix=wix, now=now)
        self.assertEqual(result["status"], "skipped_no_strong_topic")
        self.assertIsNone(writer.call_args)
        self.assertIsNone(crawler.call_args)
        self.assertEqual(unsplash.downloads, 0)

    def test_topic_skip_stops_before_coverage_keywords_and_unsplash(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            writer = Mock(return_value=json.dumps({
                "status": "skip", "selected_index": None,
                "skip_reason": "The recent items are too weak to support an article.", "candidates": [],
            }))
            crawler, unsplash, wix = Mock(), FakeUnsplash(), FakeWix()
            result = article.run_weekly_article(data_dir=root / "data", writer=writer,
                crawler=crawler, unsplash=unsplash, wix=wix, now=now)
        self.assertEqual(result["status"], "skipped_no_strong_topic")
        self.assertEqual(writer.call_count, 1)
        self.assertIsNone(crawler.call_args)
        self.assertEqual(unsplash.downloads, 0)

    def test_recent_public_mcp_source_can_trigger_editorial_triage_without_a_news_packet(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        mcp_source = {
            "id": "mcp-recent:akumal-grove:abc123", "title": "Akumal Grove brochure",
            "publisher": "MCP public-shareable catalog document", "published_at": "",
            "modified_at": "2026-10-12T00:00:00+00:00", "url": "https://docs.example/akumal.pdf",
            "development_name": "Akumal Grove", "source_type": "brochure", "facts": {"delivery": "2027"},
            "mcp_document": True,
        }
        shortlist = {"status": "shortlist", "selected_index": 0, "skip_reason": "", "candidates": [{
            "question": "What has changed in the newly updated Akumal Grove source material?",
            "angle": "Assess the dated source update without implying current unit availability.",
            "why_now": "A public-shareable development document was modified recently.",
            "source_ids": [mcp_source["id"]], "uncertainties": ["A brochure does not confirm live inventory."],
            "mcp_development_queries": ["Akumal Grove"],
        }]}
        coverage_skip = {"disposition": "skip", "target_post_id": None, "target_draft_id": None,
                         "rationale": "The change is not material enough for an article.", "new_value": "No post."}
        with tempfile.TemporaryDirectory() as directory, patch.object(
                article, "load_recent_mcp_article_sources", return_value={
                    "status": "available", "sources": [mcp_source], "issues": [],
                }):
            writer = Mock(side_effect=[json.dumps(shortlist), json.dumps(coverage_skip)])
            crawler, wix = Mock(), FakeWix()
            result = article.run_weekly_article(data_dir=Path(directory), writer=writer,
                crawler=crawler, unsplash=FakeUnsplash(), wix=wix, now=now)
        self.assertEqual(result["status"], "skipped_no_strong_topic")
        self.assertEqual(writer.call_count, 2)
        self.assertIsNone(crawler.call_args)

    def test_mcp_document_update_alone_cannot_force_a_new_news_article(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        mcp_source = {"id": "mcp-recent:akumal-grove:abc123", "title": "Akumal Grove brochure",
                      "publisher": "MCP public-shareable catalog document", "published_at": "",
                      "modified_at": "2026-10-12T00:00:00+00:00", "url": "https://docs.example/akumal.pdf",
                      "development_name": "Akumal Grove", "source_type": "brochure", "facts": {},
                      "mcp_document": True}
        shortlist = {"status": "shortlist", "selected_index": 0, "skip_reason": "", "candidates": [{
            "question": "What does the recent Akumal Grove brochure update establish?",
            "angle": "Explain what changed in the source material without implying market effects.",
            "why_now": "The public-shareable brochure was modified recently.",
            "source_ids": [mcp_source["id"]], "uncertainties": ["A brochure does not establish live inventory."],
            "mcp_development_queries": ["Akumal Grove"],
        }]}
        with tempfile.TemporaryDirectory() as directory, patch.object(
                article, "load_recent_mcp_article_sources", return_value={
                    "status": "available", "sources": [mcp_source], "issues": [],
                }):
            writer = Mock(side_effect=[json.dumps(shortlist), json.dumps(new_coverage_decision())])
            crawler, wix = Mock(), FakeWix()
            result = article.run_weekly_article(data_dir=Path(directory), writer=writer,
                crawler=crawler, unsplash=FakeUnsplash(), wix=wix, now=now)
        self.assertEqual(result["status"], "skipped_no_strong_topic")
        self.assertIn("not a new news-led story", result["reason"])
        self.assertEqual(writer.call_count, 2)
        self.assertIsNone(crawler.call_args)

    def test_draft_overlap_is_reviewed_without_keyword_research_or_writes(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            draft_record = {"id": "pending-draft", "title": "Planning update", "excerpt": "Fresh local planning",
                            "seoSlug": "planning-update", "status": "UNPUBLISHED",
                            "hasUnpublishedChanges": True, "editedDate": "2026-10-15T00:00:00Z"}
            decision = {"disposition": "needs_review", "target_post_id": None,
                        "target_draft_id": "pending-draft", "rationale": "A similar draft already exists.",
                        "new_value": "Review it before creating another post."}
            writer = Mock(side_effect=[json.dumps(editorial_shortlist()), json.dumps(decision)])
            crawler, unsplash, wix = FakeCrawler(), FakeUnsplash(), FakeWix(drafts=[draft_record])
            result = article.run_weekly_article(data_dir=root / "data", writer=writer,
                crawler=crawler, unsplash=unsplash, wix=wix, now=now)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["target_draft_id"], "pending-draft")
        self.assertEqual(writer.call_count, 2)
        self.assertEqual(crawler.calls, [])
        self.assertEqual(unsplash.downloads, 0)

    def test_editorial_topic_is_fixed_before_keyword_and_seo_calls(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            crawler = FakeCrawler()
            calls_before_writer = []
            values = [json.dumps(editorial_shortlist()), json.dumps(new_coverage_decision()),
                      json.dumps(article_plan()), json.dumps(article_document())]
            def writer(prompt):
                calls_before_writer.append(len(crawler.calls))
                return values.pop(0)
            result = article.run_weekly_article(data_dir=root / "data", writer=writer,
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=crawler, unsplash=FakeUnsplash(), wix=FakeWix(), now=now,
                poll_interval=0, poll_timeout=30)
        self.assertEqual(result["status"], "preview_new")
        self.assertEqual(calls_before_writer[:3], [0, 0, 0])
        self.assertGreater(calls_before_writer[3], 0)
        self.assertEqual(result["editorial_disposition"], "new_analysis")

    def test_end_to_end_preview_and_explicit_publish_use_wix_blog_and_seo_support(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            crawler, unsplash, wix = FakeCrawler(), FakeUnsplash(), FakeWix()
            preview = article.run_weekly_article(data_dir=root / "data", publish=False,
                writer=self._run_writer(), reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=crawler, unsplash=unsplash, wix=wix, now=now,
                poll_interval=0, poll_timeout=30)
            self.assertEqual(preview["status"], "preview_new")
            self.assertEqual(preview["primary_keyword"], "Riviera Maya real estate market")
            self.assertIsNone(wix.created)
            self.assertEqual(unsplash.downloads, 0)

            publish_crawler = FakeCrawler()
            published = article.run_weekly_article(data_dir=root / "data", publish=True,
                writer=self._run_writer(), reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=publish_crawler, unsplash=unsplash, wix=wix, now=now,
                poll_interval=0, poll_timeout=30)
            self.assertEqual(published["status"], "published_new")
            self.assertEqual(publish_crawler.article_research_limit, 50)
            self.assertEqual(unsplash.downloads, 1)
            draft, _slug = wix.created
            self.assertEqual(draft["categoryIds"], ["cat-market"])
            self.assertTrue(draft["tagIds"])
            self.assertTrue(draft["seoData"]["tags"])
            self.assertEqual(draft["heroImage"]["id"], "wix-image-1")
            self.assertIn("Akumal", draft["heroImage"]["altText"])
            self.assertTrue(any(name == "seo_request_article_serp_research" for name, _args in crawler.calls))

    def test_explicit_save_draft_creates_a_reviewable_wix_draft(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            unsplash, wix = FakeUnsplash(), FakeWix()
            result = article.run_weekly_article(data_dir=root / "data", save_draft=True,
                writer=self._run_writer(),
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=FakeCrawler(), unsplash=unsplash, wix=wix, now=now,
                poll_interval=0, poll_timeout=30)
        self.assertEqual(result["status"], "draft_created")
        self.assertIsNotNone(wix.created)
        self.assertEqual(unsplash.downloads, 1)
        self.assertEqual(wix.imported, 1)

    def test_update_reuses_post_identity_cover_and_dates_instead_of_creating_a_url(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        image = {"type": "IMAGE", "id": "old-img-node", "nodes": [], "imageData": {
            "image": {"src": {"id": "old-image"}, "width": 1200, "height": 800},
            "altText": "Akumal Bacalar lagoon aerial",
        }}
        credit = {"type": "PARAGRAPH", "id": "old-credit", "nodes": [{"type": "TEXT", "id": "",
            "nodes": [], "textData": {"text": "Photo by A. Photographer on Unsplash", "decorations": [
                {"type": "LINK", "linkData": {"link": {"url": "https://unsplash.com/@photographer"}}},
            ]}}]}
        post = {
            "id": "post-1", "title": "Earlier local planning analysis", "excerpt": "Earlier evidence",
            "slug": "earlier-local-planning-analysis", "firstPublishedDate": "2026-01-01T00:00:00Z",
            "lastPublishedDate": "2026-01-01T00:00:00Z", "contentText": "An earlier sourced analysis.",
            "hasUnpublishedChanges": False, "categoryIds": ["cat-market"], "tagIds": ["tag-riviera"],
            "memberId": "member-susi", "hashtags": ["ExistingTag"], "commentingEnabled": True,
            "featured": False, "richContent": {"nodes": [image, credit]},
            "url": {"path": "/post/earlier-local-planning-analysis"},
        }
        coverage = {"disposition": "update_existing", "target_post_id": "post-1", "target_draft_id": None,
                    "rationale": "Fresh reports materially change the earlier analysis.",
                    "new_value": "Reassess the earlier planning status against current reporting."}
        update_doc = article_document()
        update_doc["update_note"] = "This revision checks the earlier planning assessment against newer local reporting."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            wix, unsplash = FakeWix(posts=[post], post_detail=post), FakeUnsplash()
            result = article.run_weekly_article(data_dir=root / "data", save_draft=True,
                writer=self._run_writer(article_doc=update_doc, coverage=coverage),
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=FakeCrawler(), unsplash=unsplash, wix=wix, now=now,
                poll_interval=0, poll_timeout=30)
            backup_exists = Path(result["target_post_backup"]).is_file()
        self.assertEqual(result["status"], "update_draft_created")
        self.assertEqual(result["slug"], post["slug"])
        self.assertEqual(result["target_post_id"], "post-1")
        self.assertEqual(wix.updated[0], "post-1")
        self.assertFalse(wix.updated[2])
        draft = wix.updated[1]
        self.assertEqual(draft["seoSlug"], post["slug"])
        self.assertEqual(draft["heroImage"]["id"], "old-image")
        self.assertFalse(any(node["type"] == "IMAGE" for node in draft["richContent"]["nodes"]))
        self.assertTrue(any("Cover photo by A. Photographer" in json.dumps(node)
                            for node in draft["richContent"]["nodes"]))
        self.assertTrue(any(block.get("text", "").startswith("Updated on 2026-10-16:")
                            for section in result["article"]["sections"]
                            for block in section["blocks"] if block["type"] == "paragraph"))
        self.assertEqual(unsplash.downloads, 0)
        self.assertTrue(result["target_post_snapshot_sha256"])
        self.assertTrue(backup_exists)

    def test_explicit_unpublished_draft_refresh_targets_buyers_and_publishes_same_slug(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        stale_image = {"type": "IMAGE", "id": "old-img", "nodes": [], "imageData": {
            "image": {"src": {"id": "old-image"}, "width": 1200, "height": 800},
            "altText": "Puerto Escondido Pacific shoreline",
        }}
        old_credit = {"type": "PARAGRAPH", "id": "old-credit", "nodes": [{"type": "TEXT", "id": "",
            "nodes": [], "textData": {"text": "Photo by Old Photographer on Unsplash", "decorations": [
                {"type": "LINK", "linkData": {"link": {"url": "https://unsplash.com/@old"}}},
            ]}}]}
        draft_record = {
            "id": "draft-1", "title": "What Bacalar and Tulum Residents Should Know About Settlement Regularization",
            "excerpt": "A prior factual account of the policy.", "seoSlug": "bacalar-tulum-settlement-policy",
            "status": "UNPUBLISHED", "hasUnpublishedChanges": True, "editedDate": "2026-10-16T00:00:00Z",
            "categoryIds": ["cat-market"], "tagIds": ["tag-riviera"], "memberId": "member-susi",
            "hashtags": [], "commentingEnabled": True, "featured": False,
            "heroImage": {"id": "old-image", "url": "https://static.wixstatic.com/media/old.jpg",
                          "altText": "Puerto Escondido Pacific shoreline"},
            "richContent": {"nodes": [stale_image, old_credit]},
        }
        update_doc = article_document()
        update_doc["title"] = "Quintana Roo's Settlement Plan: What Bacalar and Tulum Buyers Should Verify"
        update_doc["update_note"] = None
        topic = editorial_shortlist()
        topic["candidates"][0]["question"] = "What does Quintana Roo's 780-settlement plan mean for Bacalar and Tulum buyers?"
        topic["candidates"][0]["angle"] = "Explain what buyers can and cannot infer about land-title risk while the policy is still being prepared."
        update_plan = article_plan()
        update_plan["angle"] = "How the settlement plan changes land-title due diligence for Bacalar and Tulum buyers."
        update_plan["idea_summary"] = "A neutral review of the settlement plan and unanswered land-title questions for local buyers."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            wix, unsplash = FakeWix(drafts=[draft_record]), FakeUnsplash()
            writer = Mock(side_effect=[json.dumps(topic), json.dumps(update_plan),
                                       json.dumps(update_doc)])
            result = article.run_weekly_article(data_dir=root / "data", publish=True,
                update_draft_id="draft-1", writer=writer,
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=FakeCrawler(), unsplash=unsplash, wix=wix, now=now,
                poll_interval=0, poll_timeout=30)
            backup_exists = Path(result["target_post_backup"]).is_file()
        self.assertEqual(result["status"], "published_new")
        self.assertEqual(result["slug"], draft_record["seoSlug"])
        self.assertEqual(result["target_draft_id"], "draft-1")
        self.assertEqual(wix.updated_draft[0], "draft-1")
        self.assertTrue(wix.updated_draft[2])
        updated_draft = wix.updated_draft[1]
        self.assertIn("buyers", updated_draft["title"].casefold())
        self.assertEqual(updated_draft["heroImage"]["id"], "wix-image-1")
        self.assertFalse(any(node["type"] == "IMAGE" for node in updated_draft["richContent"]["nodes"]))
        self.assertEqual(unsplash.downloads, 1)
        self.assertTrue(backup_exists)

    def test_identical_well_formatted_existing_article_is_a_noop(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        doc = article_document()
        doc["update_note"] = "This revision checks the previous assessment against the latest reports."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            evidence = article.build_weekly_evidence(root / "data", now=now)
            sources = {source["id"]: source for source in evidence["registered_sources"]}
            sources.update({story["id"]: story for story in evidence["recent_news"]})
            for story in evidence["recent_news"]:
                for source_id in story.get("source_ids") or []:
                    sources[source_id] = {**story, "id": source_id}
            img = {"media_id": "old-image", "url": "https://images.example/old.jpg", "width": 1200,
                   "height": 800, "alt_text": "Existing image", "photographer": "Photographer",
                   "photographer_url": "https://unsplash.com/@photographer", "photo_url": "https://unsplash.com/p/1"}
            rich = article.build_ricos_content(doc, sources, img)
            post = {"id": "post-1", "title": doc["title"], "excerpt": doc["excerpt"],
                    "slug": "existing-analysis", "firstPublishedDate": "2026-01-01T00:00:00Z",
                    "lastPublishedDate": "2026-10-01T00:00:00Z", "contentText": "",
                    "hasUnpublishedChanges": False, "categoryIds": ["cat-market"],
                    "tagIds": ["tag-riviera"], "memberId": "member-susi", "richContent": rich,
                    "seoData": article._seo_tags(doc["meta_title"], doc["meta_description"],
                                                   [doc["primary_keyword"], *doc["related_keywords"]])}
            coverage = {"disposition": "update_existing", "target_post_id": "post-1", "target_draft_id": None,
                        "rationale": "Fresh coverage bears on this existing article.",
                        "new_value": "Recheck it against current reporting."}
            wix = FakeWix(posts=[post], post_detail=post)
            result = article.run_weekly_article(data_dir=root / "data", publish=True,
                writer=self._run_writer(article_doc=doc, coverage=coverage),
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=FakeCrawler(), unsplash=FakeUnsplash(), wix=wix, now=now,
                poll_interval=0, poll_timeout=30)
            backup_dir = root / "data" / "wix_blog_update_backups"
        self.assertEqual(result["status"], "skipped_no_strong_topic")
        self.assertIsNone(wix.updated)
        self.assertFalse(backup_dir.exists())

    def test_unpublished_edits_on_existing_post_require_human_review(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        post = {"id": "post-1", "title": "Earlier", "slug": "earlier", "contentText": "Old.",
                "firstPublishedDate": "2026-01-01T00:00:00Z", "hasUnpublishedChanges": True}
        coverage = {"disposition": "update_existing", "target_post_id": "post-1", "target_draft_id": None,
                    "rationale": "Update it.", "new_value": "Current evidence changes it."}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            wix = FakeWix(posts=[post], post_detail=post)
            writer = self._run_writer(coverage=coverage)
            result = article.run_weekly_article(data_dir=root / "data", save_draft=True,
                writer=writer, crawler=Mock(), unsplash=FakeUnsplash(), wix=wix, now=now)
        self.assertEqual(result["status"], "needs_review")
        self.assertIsNone(wix.updated)
        self.assertEqual(writer.call_count, 2)

    def test_empty_dataforseo_overview_uses_gsc_for_terms_without_changing_story(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            crawler = FakeCrawler(empty_keyword_metrics=True)
            writer = self._run_writer(article_doc=article_document("Tulum homes for sale"))
            result = article.run_weekly_article(data_dir=root / "data", writer=writer,
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=crawler, unsplash=FakeUnsplash(), wix=FakeWix(), now=now,
                poll_interval=0, poll_timeout=30)
        self.assertEqual(result["status"], "preview_new")
        self.assertEqual(result["primary_keyword"], "Tulum homes for sale")
        self.assertEqual(result["keyword_evidence_source"],
                         "Google Search Console (DataForSEO overview returned no rows)")
        self.assertEqual(result["gsc_query_signal"]["impressions"], 120)
        self.assertTrue(any(name == "seo_request_article_serp_research" for name, _args in crawler.calls))
        self.assertFalse(any("hospital" in json.dumps(args).casefold()
                             for name, args in crawler.calls if name == "seo_request_article_serp_research"))

    def test_seo_meta_overflow_gets_one_metadata_only_repair(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            long_article = article_document()
            long_article["meta_title"] = "Riviera Maya Real Estate Market Update for Strategic Property Owners 2026"
            writer = self._run_writer(article_doc=long_article, include_meta_repair={
                "meta_title": "Riviera Maya Real Estate Market | Weekly Brief",
                "meta_description": "A weekly Riviera Maya real estate market brief reviews fresh planning news, evidence gaps, and practical diligence questions for careful property owners.",
            })
            result = article.run_weekly_article(data_dir=root / "data", writer=writer,
                reviewer=Mock(return_value=json.dumps({"approved": True, "issues": []})),
                crawler=FakeCrawler(), unsplash=FakeUnsplash(), wix=FakeWix(), now=now,
                poll_interval=0, poll_timeout=30)
        self.assertLessEqual(len(result["article"]["meta_title"]), 60)
        self.assertEqual(writer.call_count, 5)
        self.assertIn("Revise only the SEO meta title", writer.call_args.args[0])

    def test_factual_review_corrects_only_flagged_text_block(self):
        now = datetime(2026, 10, 16, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_fixture_dir(root, now)
            draft = article_document()
            quote = draft["sections"][0]["blocks"][0]["text"]
            issue = {"section_index": 0, "block_index": 0, "item_index": None, "quote": quote,
                     "reason": "The sentence implies the reports cover every community.",
                     "fix": "Name only the cities actually covered by the cited reports."}
            revised = "Local reporting describes planning discussions in Akumal and Bacalar. Each report concerns its named place, not every Riviera Maya community."
            writer = self._run_writer(correction={"replacements": [{
                "section_index": 0, "block_index": 0, "item_index": None,
                "text": revised, "source_ids": ["akumal:akumal-news-0"], "bold_phrases": [],
            }]})
            reviewer = Mock(side_effect=[
                json.dumps({"approved": False, "issues": [issue]}),
                json.dumps({"approved": True, "issues": []}),
            ])
            result = article.run_weekly_article(data_dir=root / "data", writer=writer,
                reviewer=reviewer, crawler=FakeCrawler(), unsplash=FakeUnsplash(),
                wix=FakeWix(), now=now, poll_interval=0, poll_timeout=30)
        self.assertIn("report concerns its named place", result["article"]["sections"][0]["blocks"][0]["text"])
        self.assertEqual(reviewer.call_count, 2)
        self.assertEqual(writer.call_count, 5)

    def test_wix_update_endpoint_stages_review_before_publish(self):
        class Response:
            def __init__(self, payload):
                self.status_code = 200
                self.content = json.dumps(payload).encode()
            def json(self):
                return json.loads(self.content)

        class Session:
            def __init__(self, post):
                self.calls = []
                self.post = post
            def request(self, method, url, *, headers, params=None, json=None, timeout=None):
                self.calls.append((method, url, params, json))
                if method == "GET" and url.endswith("/v3/posts/post-1"):
                    return Response({"post": self.post})
                if method == "PATCH" and url.endswith("/blog/v3/draft-posts/post-1"):
                    return Response({"draftPost": {"id": "revision-1", "title": "Revised"}})
                if method == "GET" and url.endswith("/blog/v3/draft-posts/revision-1"):
                    return Response({"draftPost": {"id": "revision-1", "title": "Revised",
                                                     "seoSlug": "stable-url",
                                                     "richContent": {"nodes": [{"type": "PARAGRAPH"}]}}})
                raise AssertionError((method, url, json))

        post = {"id": "post-1", "title": "Old", "excerpt": "Old excerpt", "slug": "stable-url",
                "firstPublishedDate": "2026-01-01T00:00:00Z", "lastPublishedDate": "2026-01-01T00:00:00Z",
                "contentText": "Old content", "hasUnpublishedChanges": False}
        session = Session(post)
        api = article.WixBlogApi(api_key="fake", site_id="fake", session=session)
        draft = {"title": "Revised", "excerpt": "New", "richContent": {"nodes": [{"type": "PARAGRAPH"}]}}
        result = api.update_existing_post("post-1", draft, publish=False,
            expected_fingerprint=article._post_fingerprint(post))
        self.assertEqual(result["status"], "update_draft_created")
        patch_call = next(call for call in session.calls if call[0] == "PATCH")
        self.assertEqual(patch_call[3]["action"], "UPDATE_PUBLICATION")
        self.assertEqual(patch_call[3]["draftPost"]["seoSlug"], "stable-url")
        self.assertFalse(any(call[3] and call[3].get("action") == "UPDATE_PUBLISH" for call in session.calls))

    def test_explicit_wix_update_publishes_staged_revision_and_keeps_original_date_and_slug(self):
        class Response:
            def __init__(self, payload):
                self.status_code = 200
                self.content = json.dumps(payload).encode()
            def json(self):
                return json.loads(self.content)

        original = {"id": "post-1", "title": "Old", "excerpt": "Old excerpt", "slug": "stable-url",
                    "firstPublishedDate": "2026-01-01T00:00:00Z", "lastPublishedDate": "2026-01-01T00:00:00Z",
                    "contentText": "Old content", "hasUnpublishedChanges": False,
                    "richContent": {"nodes": [{"type": "PARAGRAPH"}]}}
        live = {**original, "id": "published-1", "title": "Revised", "excerpt": "New excerpt",
                "lastPublishedDate": "2026-10-16T00:00:00Z"}
        class Session:
            def __init__(self):
                self.calls = []
            def request(self, method, url, *, headers, params=None, json=None, timeout=None):
                self.calls.append((method, url, json))
                if method == "GET" and url.endswith("/v3/posts/post-1"):
                    return Response({"post": original})
                if method == "GET" and url.endswith("/v3/posts/published-1"):
                    return Response({"post": live})
                if method == "PATCH" and url.endswith("/blog/v3/draft-posts/post-1"):
                    return Response({"draftPost": {"id": "revision-1", "title": "Revised"}})
                if method == "POST" and url.endswith("/blog/v3/draft-posts/revision-1/publish"):
                    return Response({"postId": "published-1"})
                raise AssertionError((method, url, json))

        session = Session()
        api = article.WixBlogApi(api_key="fake", site_id="fake", session=session)
        draft = {"title": "Revised", "excerpt": "New excerpt", "richContent": {"nodes": []},
                 "seoSlug": "not-used", "seoData": {"tags": []}}
        result = api.update_existing_post("post-1", draft, publish=True,
            expected_fingerprint=article._post_fingerprint(original))
        patches = [call for call in session.calls if call[0] == "PATCH"]
        self.assertEqual([call[2]["action"] for call in patches], ["UPDATE_PUBLICATION"])
        self.assertTrue(any(call[0] == "POST" and call[1].endswith("/revision-1/publish")
                            for call in session.calls))
        self.assertEqual(patches[0][2]["draftPost"]["seoSlug"], "stable-url")
        self.assertEqual(patches[0][2]["draftPost"]["firstPublishedDate"], original["firstPublishedDate"])
        self.assertEqual(result["status"], "updated_existing")
        self.assertEqual(result["post_id"], "published-1")
        self.assertEqual(result["slug"], "stable-url")

    def test_wix_published_inventory_follows_cursor_pages(self):
        class Response:
            def __init__(self, payload):
                self.status_code = 200
                self.content = json.dumps(payload).encode()
            def json(self):
                return json.loads(self.content)

        class Session:
            def __init__(self):
                self.calls = []
            def request(self, method, url, *, headers, params=None, json=None, timeout=None):
                self.calls.append((method, url, json))
                if json["query"]["cursorPaging"].get("cursor"):
                    return Response({"posts": [{"id": "post-2", "title": "Second", "slug": "second"}],
                                     "pagingMetadata": {"hasNext": False, "cursors": {}}})
                return Response({"posts": [{"id": "post-1", "title": "First", "slug": "first"}],
                                 "pagingMetadata": {"hasNext": True, "cursors": {"next": "cursor-2"}}})

        session = Session()
        api = article.WixBlogApi(api_key="fake", site_id="fake", session=session)
        posts = api.list_published_posts()
        self.assertEqual([post["id"] for post in posts], ["post-1", "post-2"])
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[0][2]["fieldsets"], ["SEO", "URL"])
        self.assertEqual(session.calls[1][2]["query"]["cursorPaging"]["cursor"], "cursor-2")

    def test_wix_update_refuses_a_concurrent_edit_before_patch(self):
        class Response:
            def __init__(self, payload):
                self.status_code = 200
                self.content = json.dumps(payload).encode()
            def json(self):
                return json.loads(self.content)

        original = {"id": "post-1", "title": "Old", "excerpt": "Old", "slug": "stable",
                    "firstPublishedDate": "2026-01-01T00:00:00Z", "lastPublishedDate": "2026-01-01T00:00:00Z",
                    "contentText": "Original content", "hasUnpublishedChanges": False}
        changed = {**original, "lastPublishedDate": "2026-10-15T00:00:00Z", "contentText": "Human edit"}
        class Session:
            def __init__(self):
                self.calls = []
            def request(self, method, url, *, headers, params=None, json=None, timeout=None):
                self.calls.append((method, url, json))
                return Response({"post": changed})
        session = Session()
        api = article.WixBlogApi(api_key="fake", site_id="fake", session=session)
        with self.assertRaisesRegex(article.WeeklyArticleError, "changed during article research"):
            api.update_existing_post("post-1", {"title": "Revised", "excerpt": "New"}, publish=False,
                expected_fingerprint=article._post_fingerprint(original))
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][0], "GET")

    def test_wix_existing_draft_update_uses_publish_draft_endpoint(self):
        class Response:
            def __init__(self, payload):
                self.status_code = 200
                self.content = json.dumps(payload).encode()
            def json(self):
                return json.loads(self.content)

        original = {"id": "draft-1", "title": "Old draft", "excerpt": "Old", "seoSlug": "stable-draft",
                    "status": "UNPUBLISHED", "hasUnpublishedChanges": True,
                    "richContent": {"nodes": [{"type": "PARAGRAPH"}]}, "categoryIds": ["cat"],
                    "tagIds": ["tag"], "memberId": "member", "heroImage": {"id": "image", "url": "u"}}
        revised = {**original, "title": "Revised draft", "excerpt": "New", "seoData": {}}
        live = {"id": "post-2", "title": "Revised draft", "excerpt": "New", "slug": "stable-draft",
                "firstPublishedDate": "2026-10-17T14:00:00Z", "hasUnpublishedChanges": False,
                "richContent": {"nodes": [{"type": "PARAGRAPH"}]}, "seoData": {}}

        class Session:
            def __init__(self):
                self.calls = []
            def request(self, method, url, *, headers, params=None, json=None, timeout=None):
                self.calls.append((method, url, json))
                if method == "GET" and url.endswith("/blog/v3/draft-posts/draft-1"):
                    return Response({"draftPost": original if len([x for x in self.calls if x[0] == "GET"]) == 1 else revised})
                if method == "PATCH" and url.endswith("/blog/v3/draft-posts/draft-1"):
                    return Response({"draftPost": {"id": "draft-1", "title": "Revised draft"}})
                if method == "POST" and url.endswith("/blog/v3/draft-posts/draft-1/publish"):
                    return Response({"postId": "post-2"})
                if method == "GET" and url.endswith("/v3/posts/post-2"):
                    return Response({"post": live})
                raise AssertionError((method, url, json))

        session = Session()
        api = article.WixBlogApi(api_key="fake", site_id="fake", session=session)
        result = api.update_unpublished_draft("draft-1", {
            "title": "Revised draft", "excerpt": "New", "seoSlug": "stable-draft",
            "richContent": {"nodes": [{"type": "PARAGRAPH"}]},
        }, publish=True, expected_fingerprint=article._draft_fingerprint(original))
        self.assertEqual(result["status"], "published_new")
        self.assertEqual(result["post_id"], "post-2")
        self.assertTrue(any(method == "POST" and url.endswith("/draft-1/publish")
                            for method, url, _payload in session.calls))
        patch = next(payload for method, _url, payload in session.calls if method == "PATCH")
        self.assertEqual(patch["action"], "UPDATE")

    def test_mcp_context_reads_only_exact_public_shareable_source_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "mcp.db"
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE developments(slug TEXT, name TEXT, lifecycle_state TEXT, data_state TEXT);
                CREATE TABLE drive_scan_state(dev_slug TEXT, source_health TEXT);
                CREATE TABLE development_drive_mappings(dev_slug TEXT, is_current INTEGER, mapping_state TEXT, folder_kind TEXT);
                CREATE TABLE documents(id INTEGER, dev_slug TEXT, drive_file_id TEXT, drive_name TEXT,
                    doc_type TEXT, public_url TEXT, modified_time TEXT, extracted_at TEXT, text_path TEXT,
                    publicly_shareable INTEGER, relevance TEXT);
                CREATE TABLE extracted(dev_slug TEXT, drive_file_id TEXT, data TEXT);
            """)
            conn.execute("INSERT INTO developments VALUES ('akumal-grove','Akumal Grove','active','current')")
            conn.execute("INSERT INTO drive_scan_state VALUES ('akumal-grove','healthy')")
            conn.execute("INSERT INTO development_drive_mappings VALUES ('akumal-grove',1,'verified','development_root')")
            conn.execute("INSERT INTO documents VALUES (1,'akumal-grove','public-file','Current brochure',"
                         "'brochure','https://docs.example/public.pdf','2026-10-10','2026-10-11',NULL,1,'relevant')")
            conn.execute("INSERT INTO documents VALUES (2,'akumal-grove','private-file','Private file',"
                         "'brochure','https://docs.example/private.pdf','2026-10-10','2026-10-11',NULL,0,'relevant')")
            conn.execute("INSERT INTO extracted VALUES ('akumal-grove','public-file',?)",
                         (json.dumps({"price_range": "USD 200,000-250,000", "amenities": ["pool"]}),))
            conn.commit()
            conn.close()
            packet = article.load_mcp_article_context(["Akumal Grove"], db_path=db)
            ambiguous = article.load_mcp_article_context(["Unknown Development"], db_path=db)
        self.assertEqual(packet["status"], "resolved")
        self.assertEqual(len(packet["sources"]), 1)
        self.assertEqual(packet["sources"][0]["facts"]["price_range"], "USD 200,000-250,000")
        self.assertEqual(ambiguous["status"], "no_exact_match")

    def test_crawlseo_client_requires_scoped_service_token(self):
        with self.assertRaisesRegex(article.WeeklyArticleError, "service token"):
            article.CrawlSeoMcp("http://127.0.0.1:3006/mcp", "")


if __name__ == "__main__":
    unittest.main()
