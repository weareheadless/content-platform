"""REAI/MCP editorial bridge for Susi MacDonald's Wix Blog.

Reads grounded REAI city research and the read-only MCP catalog, then handles
editorial selection, review, and Wix Blog preparation through ``wix_blog.api``.
This module has no Webflow API dependency.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl
import unicodedata
import uuid

from bs4 import BeautifulSoup
import requests
from dotenv import load_dotenv

from .api import (WixBlogApi, draft_fingerprint as _draft_fingerprint,
                  post_fingerprint as _post_fingerprint, seo_metadata as _seo_metadata)
from .errors import WeeklyArticleError
from .mcp_sources import load_mcp_article_context, load_recent_mcp_article_sources

REQUIRED_CITIES = ("Akumal", "Bacalar", "Cozumel", "Puerto Aventuras", "Puerto Morelos",
                   "Tulum", "Riviera Maya", "Playa del Carmen")
REQUIRED_MARKET_CITIES = tuple(city for city in REQUIRED_CITIES if city != "Riviera Maya")

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")
MCP_ROOT = Path("/MCP")
if MCP_ROOT.exists() and str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))
EXPECTED_SITE_DOMAIN = "www.susimacdonald.com"
DEFAULT_KEYWORD_LANGUAGE = "en"
DEFAULT_KEYWORD_COUNTRY = "US"
ARTICLE_CATEGORY = "Real Estate Market Updates"
MAX_NEWS_AGE_DAYS = 30
DEFAULT_REPORT_PATH = REPO_ROOT / "data" / "weekly_market_article_report.json"
ARTICLE_PARAGRAPH_PADDING = "18px"
ARTICLE_HEADING_PADDING_TOP = "24px"


def _city_key(value: Any) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-")


def _parse_date(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc)
    except ValueError:
        return None


def _plain_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    for _ in range(12):
        decoded = html.unescape(value)
        if decoded == value:
            break
        value = decoded
    else:
        raise WeeklyArticleError("source text contains excessively nested HTML entities")
    soup = BeautifulSoup(value, "html.parser")
    for tag in soup(["script", "style", "iframe", "object"]):
        tag.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


def _format_news_date(value: Any) -> str:
    parsed = _parse_date(value)
    return parsed.strftime("%d %b %Y").lstrip("0") if parsed else "date not provided"


def _verified_news_items(research: Mapping[str, Any], *, limit=1000) -> list[dict[str, Any]]:
    """Validate recent news against the packet's registered source table."""
    register = {str(source.get("internal_id")): source for source in research.get("sources") or []
                if isinstance(source, Mapping) and source.get("internal_id")}
    reference = _parse_date(research.get("generated_at"))
    try:
        window = max(1, min(90, int(research.get("news_window_days") or 30)))
    except (TypeError, ValueError):
        window = 30
    candidates: dict[str, dict[str, Any]] = {}
    identities = set()
    for item in research.get("news") or []:
        if not isinstance(item, Mapping):
            continue
        source_ids = [str(item.get("internal_id") or ""), *map(str, item.get("source_ids") or [])]
        source = next((register[source_id] for source_id in source_ids if source_id in register), None)
        if not source or str(source.get("source_type") or "").casefold() != "news":
            continue
        title = _plain_text(item.get("title"))
        publisher = _plain_text(item.get("publisher") or source.get("publisher"))
        url = str(item.get("public_url") or source.get("public_url") or "").strip()
        parsed_url = urlparse(url)
        published = _parse_date(item.get("published_at") or source.get("published_at"))
        if (not title or not publisher or title != _plain_text(source.get("title"))
                or url != str(source.get("public_url") or "").strip()
                or parsed_url.scheme != "https" or not parsed_url.hostname
                or parsed_url.username or parsed_url.password
                or any(char in url for char in '\r\n\t<>"')
                or "vertexaisearch.cloud.google.com" in parsed_url.hostname.casefold()
                or not reference or not published or published != _parse_date(source.get("published_at"))
                or not 0 <= (reference - published).total_seconds() <= window * 86400):
            continue
        identity = (title.casefold(), publisher.casefold(), published.date())
        if identity in identities:
            continue
        identities.add(identity)
        candidates[url] = {
            "id": str(source["internal_id"]), "title": title, "publisher": publisher,
            "url": url, "published_at": _format_news_date(published.isoformat()),
            "publication_date": published.date().isoformat(),
            "summary": _plain_text(item.get("investor_summary") or item.get("relevance_note")
                                    or source.get("relevance_note")),
        }
    return sorted(candidates.values(), key=lambda row: row["publication_date"], reverse=True)[:limit]


def _default_writer(prompt: str):
    from mcp_server import config
    from openai import OpenAI
    instructions, _, evidence = prompt.partition("\nEVIDENCE:\n")
    client = OpenAI(api_key=config.TEXT_API_KEY, base_url=config.TEXT_BASE_URL,
                    max_retries=0, timeout=45)
    response = client.chat.completions.create(
        messages=[{"role": "system", "content": instructions},
                  {"role": "user", "content": evidence}],
        model=config.TEXT_MODEL_ACTUAL, max_tokens=6000, temperature=0.5,
        response_format={"type": "json_object"},
        extra_body={"thinking": {"type": "disabled"}},
    )
    choice = response.choices[0]
    return choice.message.content if choice.finish_reason == "stop" else None


def _invoke_writer(writer, prompt: str):
    return writer(prompt)


def iso_week_key(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    year, week, _ = value.isocalendar()
    return f"{year}-W{week:02d}"


def _normalize_domain(value: str) -> str:
    text = str(value or "").strip().lower()
    if "://" in text:
        text = urlparse(text).hostname or ""
    return text.removeprefix("www.").rstrip(".")


_SEARCH_STOPWORDS = {
    "about", "after", "along", "among", "and", "are", "been", "before", "between",
    "could", "from", "have", "into", "more", "over", "that", "their", "there", "these",
    "they", "this", "those", "through", "under", "what", "when", "where", "which", "while",
    "with", "would", "your", "the", "for", "not", "how", "why", "who", "was", "were",
}


def _search_tokens(value: str) -> set[str]:
    return {
        token for token in re.findall(r"[a-z0-9]{3,}", str(value or "").casefold())
        if token not in _SEARCH_STOPWORDS
    }


def _article_plain_text(article: Mapping[str, Any], sources: Mapping[str, Mapping[str, Any]]) -> str:
    parts = []
    for section in article.get("sections") or []:
        parts.append(str(section.get("heading") or ""))
        for _si, _bi, _ii, block in _article_text_targets({"sections": [section]}):
            if str(block.get("text") or "").startswith("Updated on "):
                continue
            parts.append(str(block.get("text") or ""))
    return " ".join(parts)


def _same_plain_article_content(article: Mapping[str, Any], post: Mapping[str, Any],
                                evidence: Mapping[str, Any]) -> bool:
    normalized = lambda value: " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))
    def rich_body_text(node):
        if not isinstance(node, Mapping):
            return []
        if node.get("type") == "TEXT":
            decorations = (node.get("textData") or {}).get("decorations") or []
            if any(decoration.get("type") == "LINK" for decoration in decorations):
                return []
            return [str((node.get("textData") or {}).get("text") or "")]
        output = []
        for child in node.get("nodes") or []:
            output.extend(rich_body_text(child))
        return output
    rich = post.get("richContent") or {}
    old_parts = []
    for node in rich.get("nodes") or [] if isinstance(rich, Mapping) else []:
        if isinstance(node, Mapping) and node.get("type") in {
                "HEADING", "PARAGRAPH", "BULLETED_LIST", "ORDERED_LIST", "LIST_ITEM"}:
            if node.get("type") == "PARAGRAPH":
                first_text = next((str((child.get("textData") or {}).get("text") or "")
                                   for child in node.get("nodes") or []
                                   if isinstance(child, Mapping)), "")
                if first_text.startswith("Updated on "):
                    continue
            old_parts.extend(rich_body_text(node))
    return bool(normalized(_article_plain_text(article, {})) == normalized(" ".join(old_parts)))


def _walk_ricos_nodes(nodes):
    for node in nodes or []:
        if not isinstance(node, Mapping):
            continue
        yield node
        yield from _walk_ricos_nodes(node.get("nodes") or [])


def _article_source_urls(article: Mapping[str, Any], evidence: Mapping[str, Any]) -> set[str]:
    sources = {row["id"]: row for row in evidence.get("registered_sources", []) if row.get("id")}
    for story in evidence.get("recent_news", []):
        sources[story["id"]] = story
        for source_id in story.get("source_ids") or []:
            sources[source_id] = story
    return {
        str(sources[source_id].get("url"))
        for _si, _bi, _ii, block in _article_text_targets(article)
        for source_id in block.get("source_ids") or []
        if source_id in sources and sources[source_id].get("url")
    }


def _post_link_urls(post: Mapping[str, Any]) -> set[str]:
    urls = set()
    for node in _walk_ricos_nodes((post.get("richContent") or {}).get("nodes") or []):
        for decoration in (node.get("textData") or {}).get("decorations") or []:
            if decoration.get("type") == "LINK":
                url = ((decoration.get("linkData") or {}).get("link") or {}).get("url")
                if url:
                    urls.add(str(url))
    return urls


def _post_has_requested_formatting(post: Mapping[str, Any]) -> bool:
    rich = post.get("richContent") or {}
    nodes = list(_walk_ricos_nodes(rich.get("nodes") or [])) if isinstance(rich, Mapping) else []
    headings = [node for node in nodes if node.get("type") == "HEADING"]
    paragraphs = [node for node in nodes if node.get("type") == "PARAGRAPH"]
    if not headings or not paragraphs:
        return False
    for heading in headings:
        texts = heading.get("nodes") or []
        if not any(
            decoration.get("type") == "BOLD"
            for child in texts if isinstance(child, dict)
            for decoration in (child.get("textData") or {}).get("decorations") or []
        ):
            return False
    for paragraph in paragraphs:
        padding = str((paragraph.get("style") or {}).get("paddingBottom") or "")
        if padding != ARTICLE_PARAGRAPH_PADDING:
            return False
        if not any(
            decoration.get("type") == "ITALIC"
            for child in (paragraph.get("nodes") or []) if isinstance(child, dict)
            for decoration in (child.get("textData") or {}).get("decorations") or []
        ):
            return False
    return True


def _write_update_backup(post: Mapping[str, Any], backup_dir: str | Path, period: str) -> str:
    fingerprint = _post_fingerprint(post)
    slug = _article_slug(str(post.get("slug") or post.get("id") or "wix-post"))
    path = Path(backup_dir) / f"{slug}-{period.lower().replace('-', '')}-{fingerprint[:12]}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = {
        "backed_up_at": datetime.now(timezone.utc).isoformat(),
        "post_id": post.get("id"), "slug": post.get("slug"),
        "snapshot_sha256": fingerprint, "post": post,
    }
    path.write_text(json.dumps(backup, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return str(path)


def _write_draft_backup(draft: Mapping[str, Any], backup_dir: str | Path, period: str) -> str:
    fingerprint = _draft_fingerprint(draft)
    slug = _article_slug(str(draft.get("seoSlug") or draft.get("id") or "wix-draft"))
    path = Path(backup_dir) / f"draft-{slug}-{period.lower().replace('-', '')}-{fingerprint[:12]}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = {
        "backed_up_at": datetime.now(timezone.utc).isoformat(),
        "draft_id": draft.get("id"), "slug": draft.get("seoSlug"),
        "snapshot_sha256": fingerprint, "draft": draft,
    }
    path.write_text(json.dumps(backup, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    return str(path)


def _coverage_post_record(post: Mapping[str, Any]) -> dict[str, Any]:
    url = post.get("url") or {}
    return {
        "id": str(post.get("id") or ""),
        "title": str(post.get("title") or "")[:240],
        "excerpt": str(post.get("excerpt") or "")[:500],
        "slug": str(post.get("slug") or ""),
        "url": url.get("path") if isinstance(url, Mapping) else str(url),
        "first_published_date": post.get("firstPublishedDate"),
        "last_published_date": post.get("lastPublishedDate"),
        "has_unpublished_changes": bool(post.get("hasUnpublishedChanges")),
        "content_excerpt": str(post.get("contentText") or "")[:700],
    }


def _coverage_draft_record(draft: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(draft.get("id") or ""),
        "title": str(draft.get("title") or "")[:240],
        "excerpt": str(draft.get("excerpt") or "")[:500],
        "slug": str(draft.get("seoSlug") or ""),
        "status": str(draft.get("status") or "UNKNOWN"),
        "has_unpublished_changes": bool(draft.get("hasUnpublishedChanges")),
        "edited_date": draft.get("editedDate"),
        "content_id": str(draft.get("contentId") or ""),
    }


def _ricos_plain_text(node: Any) -> str:
    if not isinstance(node, Mapping):
        return ""
    text = str((node.get("textData") or {}).get("text") or "")
    return " ".join([text, *(_ricos_plain_text(child) for child in node.get("nodes") or [])]).strip()


def _relevant_coverage(topic: Mapping[str, Any], rows: list[dict[str, Any]], *, limit=24):
    """Rank existing coverage lexically without dropping an exact title match."""
    query = _search_tokens(" ".join((
        str(topic.get("question") or ""), str(topic.get("angle") or ""),
        str(topic.get("why_now") or ""),
    )))
    scored = []
    for row in rows:
        title = _search_tokens(str(row.get("title") or ""))
        excerpt = _search_tokens(str(row.get("excerpt") or ""))
        body = _search_tokens(str(row.get("content_excerpt") or ""))
        score = 5 * len(query & title) + 2 * len(query & excerpt) + len(query & body)
        if score:
            scored.append((score, row))
    scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("title") or "").casefold()))
    picked = [row for _score, row in scored[:limit]]
    # Keep a few recent posts visible as a backstop for semantic overlap missed
    # by lexical matching, but do not send the entire article archive to the LLM.
    selected_ids = {row.get("id") for row in picked}
    for row in sorted(rows, key=lambda item: str(item.get("first_published_date") or ""), reverse=True):
        if len(picked) >= limit:
            break
        if row.get("id") not in selected_ids:
            picked.append(row)
            selected_ids.add(row.get("id"))
    return picked


def _safe_news_url(value: Any) -> bool:
    parsed = urlparse(str(value or "").strip())
    return bool(
        parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
        and "vertexaisearch.cloud.google.com" not in parsed.hostname.casefold()
        and not any(char in str(value) for char in '\r\n\t<>"')
    )


def build_weekly_evidence(
    data_dir: Path = REPO_ROOT / "data",
    *,
    now: datetime | None = None,
    max_research_age_days: int = 10,
    news_window_days: int = MAX_NEWS_AGE_DAYS,
) -> dict[str, Any]:
    """Collect grounded weekly city research and registered, direct news links."""
    reference = now or datetime.now(timezone.utc)
    cities: list[dict[str, Any]] = []
    stories_by_url: dict[str, dict[str, Any]] = {}
    registered_sources: dict[str, dict[str, Any]] = {}
    fresh_sources: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for city in REQUIRED_CITIES:
        if city == "Riviera Maya":
            # The regional page is a synthesis, not an independent research packet.
            continue
        path = data_dir / f"{_city_key(city)}_city_research.json"
        if not path.is_file():
            missing.append(city)
            continue
        try:
            packet = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WeeklyArticleError(f"{city}: research JSON is unreadable") from exc
        if not isinstance(packet, dict) or packet.get("research_status") != "grounded":
            missing.append(city)
            continue
        if _city_key(packet.get("city_name")) != _city_key(city):
            raise WeeklyArticleError(f"{city}: research identity does not match the expected city")
        generated = _parse_date(packet.get("generated_at"))
        if not generated or not timedelta(0) <= reference - generated <= timedelta(days=max_research_age_days):
            missing.append(city)
            continue
        city_prefix = _city_key(city) + ":"
        direct_source_ids: set[str] = set()
        for source in packet.get("sources") or []:
            if not isinstance(source, Mapping) or not source.get("internal_id"):
                continue
            publisher = str(source.get("publisher") or "").strip()
            source_url = str(source.get("public_url") or "").strip()
            source_id = city_prefix + str(source["internal_id"])
            if (not _safe_news_url(source_url) or not publisher
                    or any(flag in publisher.casefold() for flag in ("inferred", "unknown", "not provided"))):
                continue
            direct_source_ids.add(str(source["internal_id"]))
            registered_sources[source_id] = {
                "id": source_id, "title": str(source.get("title") or ""),
                "publisher": publisher, "published_at": str(source.get("published_at") or ""),
                "url": source_url, "city": city, "source_type": str(source.get("source_type") or ""),
            }
            source_date = _parse_date(source.get("published_at"))
            if (source_date and timedelta(0) <= reference - source_date
                    <= timedelta(days=news_window_days)):
                fresh_sources[source_id] = registered_sources[source_id]

        def prefix_citations(value):
            if isinstance(value, Mapping):
                copied = {key: prefix_citations(item) for key, item in value.items()}
                if isinstance(value.get("source_ids"), list):
                    copied["source_ids"] = [city_prefix + str(sid) for sid in value["source_ids"]
                                             if str(sid) in direct_source_ids]
                return copied
            if isinstance(value, list):
                return [prefix_citations(item) for item in value]
            return value

        context = {
            key: packet.get(key)
            for key in (
                "market_thesis", "deep_market_context", "investment_position", "market_state",
                "regulatory_outlook", "headwinds", "tailwinds", "neighborhood_analysis",
            )
            if packet.get(key)
        }
        context = prefix_citations(context)
        cities.append({"city": city, "generated_at": generated.isoformat(), "context": context})
        for story in _verified_news_items(packet, limit=100):
            if not _safe_news_url(story.get("url")):
                continue
            published = _parse_date(story.get("publication_date"))
            if not published or reference - published > timedelta(days=news_window_days):
                continue
            url = story["url"]
            existing = stories_by_url.get(url)
            source_id = f"{_city_key(city)}:{story['id']}"
            if existing:
                existing["cities"] = sorted(set(existing["cities"] + [city]))
                existing["source_ids"].append(source_id)
                continue
            stories_by_url[url] = {
                "id": source_id,
                "source_ids": [source_id],
                "title": story["title"],
                "publisher": story["publisher"],
                "published_at": story["published_at"],
                "publication_date": story["publication_date"],
                "summary": story["summary"],
                "url": url,
                "cities": [city],
            }
    stories = sorted(stories_by_url.values(), key=lambda row: row["publication_date"], reverse=True)
    return {
        "generated_at": reference.isoformat(),
        "window_days": news_window_days,
        "scope": "Grounded REAI city research and recent registered reporting; not independent reporting",
        "cities": cities,
        "recent_news": stories[:30],
        "registered_sources": list(registered_sources.values()),
        "fresh_sources": list(fresh_sources.values()),
        "excluded_cities": missing,
        "fresh_city_packet_count": len(cities),
        "recent_news_count": len(stories),
    }


def _json_from_model(raw: Any, expected: set[str]) -> dict[str, Any]:
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError) as exc:
        raise WeeklyArticleError("writer did not return valid JSON") from exc
    if not isinstance(obj, dict) or set(obj) != expected:
        raise WeeklyArticleError("writer returned an unexpected JSON schema")
    return obj


def editorial_topic_prompt(evidence: Mapping[str, Any], *, existing_article: Mapping[str, Any] | None = None) -> str:
    """Choose a story from evidence before consulting keywords or rankings."""
    sources = [
        {key: story.get(key) for key in (
            "id", "source_ids", "title", "publisher", "published_at", "summary", "url", "cities",
        )}
        for story in evidence.get("recent_news", [])
    ]
    return (
        "You are the objective editorial analyst for Susi MacDonald's Wix Blog. "
        "Select a worthwhile, news-led question only if recent reporting or a fresh dated official "
        "source supports it. A recent publicly-shareable MCP document update may also justify a "
        "substantive update to an existing article when it changes relevant evidence. If an explicit "
        "existing article is supplied, select only fresh evidence relevant to its reader question; keep "
        "its intent and skip if current evidence does not materially improve its answer. Do not invent a "
        "different subject to satisfy the explicit target. "
        "Center each candidate on one specific development or report. Do not combine unrelated news "
        "items into a roundup; use a second source only when it directly deepens the same story. "
        "The intended readers are people evaluating real-estate purchases and investments in the "
        "Riviera Maya. Prefer stories that help them understand land tenure, regulation, access, "
        "tourism, local conditions, or property risk. The story may concern public policy, tourism, "
        "ecology, infrastructure, planning, or the property market; do not force an investment upside. "
        "Do not claim an effect on property values, rents, safety, or returns without direct evidence. Separate what happened "
        "from what is interpretation and what remains unknown. A short news summary is not the full "
        "article: use only its stated facts and cite its exact source ID. Return zero to three "
        "candidate questions, ranked editorially, or skip if nothing offers a useful, evidence-based "
        "angle for a buyer or investor. Do not think "
        "about keywords, search volume, headlines optimized for search, or publishing cadence. Return "
        "JSON only with exactly: {\"status\":\"shortlist\"|\"skip\",\"selected_index\":integer|null,"
        "\"skip_reason\":string|null (non-empty only for skip),\"candidates\":[{\"question\":string,\"angle\":string,"
        "\"why_now\":string,\"source_ids\":[string],\"uncertainties\":[string],"
        "\"mcp_development_queries\":[string]}]}. Each candidate must cite one or more of the supplied "
        "recent-news, fresh-official-source, or supplied MCP source IDs. A document's MCP modified_at "
        "is its last file-modified date, not a publication date. mcp_development_queries are optional "
        "exact development names only; "
        "do not put city names there. Never invent an event or a source.\nEVIDENCE:\n"
        + json.dumps({"recent_reporting": sources,
                      "fresh_dated_sources": evidence.get("fresh_sources", []),
                      "recent_mcp_source_updates": evidence.get("mcp_recent_sources", {}),
                      "grounded_city_research": evidence.get("cities", []),
                      "source_registry": evidence.get("registered_sources", []),
                      "explicit_existing_article_to_refresh": existing_article}, ensure_ascii=False)
    )


def validate_topic_shortlist(raw: Any, evidence: Mapping[str, Any]) -> dict[str, Any]:
    result = _json_from_model(raw, {"status", "selected_index", "skip_reason", "candidates"})
    if result.get("status") not in {"shortlist", "skip"}:
        raise WeeklyArticleError("editorial topic selection returned an invalid status")
    skip_reason = result.get("skip_reason")
    if result["status"] == "skip":
        if not isinstance(skip_reason, str) or not skip_reason.strip():
            raise WeeklyArticleError("editorial skip decision needs a concise skip_reason")
        result["skip_reason"] = skip_reason.strip()
    elif skip_reason is None:
        result["skip_reason"] = ""
    elif isinstance(skip_reason, str):
        result["skip_reason"] = skip_reason.strip()
    else:
        raise WeeklyArticleError("editorial topic skip_reason must be text or null")
    candidates = result.get("candidates")
    if not isinstance(candidates, list) or len(candidates) > 3:
        raise WeeklyArticleError("editorial shortlist must contain at most three candidates")
    allowed_sources = {
        source_id for story in evidence.get("recent_news", [])
        for source_id in story.get("source_ids") or [story.get("id")]
        if isinstance(source_id, str)
    }
    allowed_sources.update(
        source.get("id") for source in evidence.get("fresh_sources", []) if source.get("id")
    )
    allowed_sources.update(
        source.get("id") for source in (evidence.get("mcp_recent_sources") or {}).get("sources", [])
        if source.get("id")
    )
    normalized = []
    expected = {"question", "angle", "why_now", "source_ids", "uncertainties", "mcp_development_queries"}
    for candidate in candidates:
        if not isinstance(candidate, dict) or set(candidate) != expected:
            raise WeeklyArticleError("editorial candidate has an unexpected schema")
        for field, max_len in (("question", 300), ("angle", 1_000), ("why_now", 1_000)):
            value = candidate.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > max_len:
                raise WeeklyArticleError(f"editorial candidate field {field} is invalid")
            candidate[field] = value.strip()
        sources = candidate.get("source_ids")
        if (not isinstance(sources, list) or not sources
                or any(not isinstance(value, str) or value not in allowed_sources for value in sources)):
            raise WeeklyArticleError("editorial candidate cites a missing or unregistered recent source")
        if len(set(sources)) != len(sources):
            raise WeeklyArticleError("editorial candidate repeats a source ID")
        for field in ("uncertainties", "mcp_development_queries"):
            values = candidate.get(field)
            if (not isinstance(values, list) or len(values) > 5
                    or any(not isinstance(value, str) or not value.strip() or len(value) > 200
                           for value in values)):
                raise WeeklyArticleError(f"editorial candidate field {field} is invalid")
            candidate[field] = [value.strip() for value in values]
        normalized.append(candidate)
    result["candidates"] = normalized
    index = result.get("selected_index")
    if result["status"] == "skip":
        if index is not None or normalized:
            raise WeeklyArticleError("skip decision must not select or retain article candidates")
    elif type(index) is not int or not 0 <= index < len(normalized):
        raise WeeklyArticleError("shortlist decision must select an available candidate")
    return result


def coverage_decision_prompt(topic: Mapping[str, Any], published_posts: list[dict[str, Any]],
                             draft_posts: list[dict[str, Any]]) -> str:
    return (
        "Decide whether the selected objective news-led analysis belongs in a new Wix Blog post, "
        "should substantively update an existing published post, should wait for review because a "
        "similar draft already exists, or should be skipped. Compare the reader question, intent, "
        "argument and evidence—not just title or keyword overlap. A new post needs a distinct answer. "
        "An update must have fresh evidence that materially improves or changes the existing answer; "
        "do not choose an update merely to rephrase old copy. If a relevant unpublished draft exists, "
        "choose needs_review and name its exact draft ID; never overwrite it. No disposition may force "
        "a real-estate investment conclusion. Return JSON only with exactly {\"disposition\":"
        "\"new_analysis\"|\"update_existing\"|\"needs_review\"|\"skip\",\"target_post_id\":string|null,"
        "\"target_draft_id\":string|null,\"rationale\":string,\"new_value\":string}. IDs must be "
        "copied exactly from the supplied inventory. For new_analysis, both target IDs are null; for "
        "update_existing, target_post_id must identify a published post and target_draft_id is null; "
        "for needs_review, target_draft_id must identify an existing Wix draft; for skip, both are null.\n"
        "SELECTED TOPIC:\n" + json.dumps(topic, ensure_ascii=False)
        + "\nPUBLISHED WIX BLOG COVERAGE:\n" + json.dumps(published_posts, ensure_ascii=False)
        + "\nEXISTING WIX BLOG DRAFTS:\n" + json.dumps(draft_posts, ensure_ascii=False)
    )


def validate_coverage_decision(raw: Any, published_posts: list[dict[str, Any]],
                               draft_posts: list[dict[str, Any]]) -> dict[str, Any]:
    decision = _json_from_model(raw, {
        "disposition", "target_post_id", "target_draft_id", "rationale", "new_value",
    })
    allowed = {"new_analysis", "update_existing", "needs_review", "skip"}
    if decision.get("disposition") not in allowed:
        raise WeeklyArticleError("coverage decision returned an invalid disposition")
    for field in ("rationale", "new_value"):
        value = decision.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 1_200:
            raise WeeklyArticleError(f"coverage decision field {field} is invalid")
        decision[field] = value.strip()
    post_ids = {str(row.get("id")) for row in published_posts if row.get("id")}
    draft_ids = {str(row.get("id")) for row in draft_posts if row.get("id")}
    disposition = decision["disposition"]
    post_id = decision.get("target_post_id")
    draft_id = decision.get("target_draft_id")
    if disposition == "new_analysis" and (post_id is not None or draft_id is not None):
        raise WeeklyArticleError("new-analysis decision cannot target an existing Wix post or draft")
    if disposition == "update_existing":
        if not isinstance(post_id, str) or post_id not in post_ids or draft_id is not None:
            raise WeeklyArticleError("update decision must target an inventoried published Wix post")
    if disposition == "needs_review":
        if not isinstance(draft_id, str) or draft_id not in draft_ids or post_id is not None:
            raise WeeklyArticleError("review decision must target an inventoried Wix draft")
    if disposition == "skip" and (post_id is not None or draft_id is not None):
        raise WeeklyArticleError("skip decision cannot target an existing Wix post or draft")
    return decision


def _keyword_plan_prompt(topic: Mapping[str, Any], gsc_signals: list[dict[str, Any]] | None = None) -> str:
    return (
        "The editor has already selected this article question. Do not change its topic, argument, "
        "geography, or disposition to chase search traffic. Suggest five to eight natural English "
        "search phrases that accurately describe this exact analysis, plus a concise image search query. "
        "Use GSC signals only as optional terminology; they are historical queries for this site, not "
        "market-demand evidence. Return JSON only with exactly {\"angle\":string,\"idea_summary\":string,"
        "\"keyword_candidates\":[five to eight unique strings],\"unsplash_query\":string}. The angle "
        "and summary must restate the chosen editorial question without adding claims.\nSELECTED TOPIC:\n"
        + json.dumps(topic, ensure_ascii=False)
        + "\nOPTIONAL GSC SIGNALS:\n"
        + json.dumps((gsc_signals or [])[:30], ensure_ascii=False)
    )


def validate_plan(raw: Any, *, expected_topic: Mapping[str, Any] | None = None) -> dict[str, Any]:
    plan = _json_from_model(raw, {"angle", "idea_summary", "keyword_candidates", "unsplash_query"})
    for field, max_len in (("angle", 1_000), ("idea_summary", 2_000), ("unsplash_query", 200)):
        value = plan.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > max_len:
            raise WeeklyArticleError(f"article plan field {field} is invalid")
        plan[field] = value.strip()
    queries = plan.get("keyword_candidates")
    if (not isinstance(queries, list) or not 5 <= len(queries) <= 8
            or any(not isinstance(q, str) or not q.strip() or len(q) > 120 for q in queries)):
        raise WeeklyArticleError("keyword_candidates must contain 5-8 concise queries")
    normalized = [re.sub(r"\s+", " ", q.strip()) for q in queries]
    if len({q.casefold() for q in normalized}) != len(normalized):
        raise WeeklyArticleError("keyword_candidates must be unique")
    if expected_topic:
        topic_words = _search_tokens(str(expected_topic.get("question", "")) + " "
                                     + str(expected_topic.get("angle", "")))
        plan_words = _search_tokens(plan["angle"] + " " + plan["idea_summary"])
        if topic_words and len(topic_words & plan_words) < min(2, len(topic_words)):
            raise WeeklyArticleError("keyword plan drifted away from the editor-selected topic")
    plan["keyword_candidates"] = normalized
    return plan


class CrawlSeoMcp:
    """Small stateless Streamable HTTP client for CrawlSEO's authenticated MCP."""

    def __init__(self, url: str, token: str, *, session=None, timeout: int = 20):
        if not token:
            raise WeeklyArticleError("CrawlSEO service token is not configured")
        self.url = url.rstrip("/")
        self.token = token
        self.session = session or requests.Session()
        self.timeout = timeout
        self._request_id = 0
        self._initialized = False

    @classmethod
    def from_env(cls, *, session=None):
        token = os.getenv("CRAWLSEO_SERVICE_TOKEN", "").strip()
        token_file = os.getenv("CRAWLSEO_SERVICE_TOKEN_FILE", "").strip()
        if not token and token_file:
            path = Path(token_file)
            try:
                contents = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise WeeklyArticleError("CrawlSEO service-token file is unavailable") from exc
            match = re.search(r"^(?:export\s+)?CRAWLSEO_SERVICE_TOKEN=(.*)$", contents, re.M)
            token = match.group(1).strip().strip("'\"") if match else ""
        return cls(os.getenv("CRAWLSEO_MCP_URL", "http://127.0.0.1:3006/mcp"), token, session=session)

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notification=False):
        if not notification:
            self._request_id += 1
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notification:
            body["id"] = self._request_id
        response = self.session.post(
            self.url,
            json=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-03-26",
            },
            timeout=self.timeout,
        )
        if notification and response.status_code in {200, 202, 204}:
            return None
        if response.status_code == 401:
            raise WeeklyArticleError("CrawlSEO rejected the service credential")
        if response.status_code == 403:
            raise WeeklyArticleError("CrawlSEO service credential lacks required project scope")
        if response.status_code >= 400:
            raise WeeklyArticleError(f"CrawlSEO MCP returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise WeeklyArticleError("CrawlSEO MCP returned a non-JSON response") from exc
        if not isinstance(payload, dict):
            raise WeeklyArticleError("CrawlSEO MCP returned an invalid response")
        if payload.get("error"):
            error = payload["error"]
            raise WeeklyArticleError(str(error.get("message") or "CrawlSEO MCP request failed"))
        return payload.get("result")

    def connect(self) -> None:
        if self._initialized:
            return
        result = self._rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "reai-weekly-market-article", "version": "1.0.0"},
        })
        if not isinstance(result, dict) or not isinstance(result.get("protocolVersion"), str):
            raise WeeklyArticleError("CrawlSEO MCP initialization failed")
        self._rpc("notifications/initialized", notification=True)
        self._initialized = True

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self.connect()
        result = self._rpc("tools/call", {"name": name, "arguments": dict(arguments)})
        if not isinstance(result, dict):
            raise WeeklyArticleError(f"CrawlSEO tool {name} returned an invalid response")
        if result.get("isError"):
            structured = result.get("structuredContent")
            message = structured.get("error") if isinstance(structured, dict) else None
            if not message:
                content = result.get("content")
                if isinstance(content, list):
                    message = next((item.get("text") for item in content
                                    if isinstance(item, dict) and item.get("type") == "text"), None)
            # CrawlSEO's project MCP sanitizes error details before returning them.
            raise WeeklyArticleError(str(message or f"CrawlSEO tool {name} failed")[:300])
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    try:
                        parsed = json.loads(item.get("text") or "")
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        return parsed
        raise WeeklyArticleError(f"CrawlSEO tool {name} returned no structured result")


def _tool_run_result(client: CrawlSeoMcp, request_tool: str, poll_tool: str,
                     result_tool: str, arguments: dict[str, Any], *, wait_seconds=180,
                     poll_interval=2, sleep=time.sleep) -> dict[str, Any]:
    receipt = client.call_tool(request_tool, arguments)
    run_id = receipt.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise WeeklyArticleError(f"CrawlSEO {request_tool} returned no run id")
    deadline = time.monotonic() + wait_seconds
    while True:
        status = client.call_tool(poll_tool, {"run_id": run_id})
        state = str(status.get("status") or "").casefold()
        if state == "completed":
            result = client.call_tool(result_tool, {"run_id": run_id})
            data = result.get("result")
            if data is None:
                raise WeeklyArticleError(f"CrawlSEO research run {run_id} completed without results")
            return {"run_id": run_id, "receipt": receipt, "status": status, "result": data}
        if state in {"failed", "uncertain"}:
            raise WeeklyArticleError(f"CrawlSEO research run {run_id} ended {state}")
        if time.monotonic() >= deadline:
            raise WeeklyArticleError(f"CrawlSEO research run {run_id} did not complete in time")
        sleep(poll_interval)


def _keyword_rows(result: Any) -> list[dict[str, Any]]:
    if isinstance(result, dict):
        rows = result.get("keywords") or result.get("result") or []
    else:
        rows = result
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def select_primary_keyword(result: Any, candidates: list[str]) -> tuple[str, list[dict[str, Any]]]:
    rows = _keyword_rows(result)
    candidate_by_key = {re.sub(r"\s+", " ", value).casefold(): value for value in candidates}
    useful = []
    for row in rows:
        keyword = re.sub(r"\s+", " ", str(row.get("keyword") or "")).strip()
        exact = candidate_by_key.get(keyword.casefold())
        if not exact:
            continue
        volume = row.get("volume")
        difficulty = row.get("difficulty")
        try:
            volume_n = max(0, int(volume)) if volume is not None else 0
        except (TypeError, ValueError):
            volume_n = 0
        try:
            difficulty_n = min(100, max(0, float(difficulty))) if difficulty is not None else 60.0
        except (TypeError, ValueError):
            difficulty_n = 60.0
        score = math.log1p(volume_n) * (1 - difficulty_n / 140)
        useful.append((score, exact, row))
    if not useful:
        raise WeeklyArticleError("DataForSEO returned no metrics for the candidate keywords")
    useful.sort(key=lambda row: (row[0], str(row[1]).casefold()), reverse=True)
    return useful[0][1], [row[2] for row in useful]


_LOCAL_TERMS = ("riviera maya", "tulum", "cozumel", "bacalar", "playa del carmen",
                "puerto aventuras", "puerto morelos", "akumal", "mexico", "mexican")
_PROPERTY_TERMS = ("real estate", "property", "properties", "home", "homes", "house",
                   "houses", "condo", "condos", "apartment", "apartments", "land", "beachfront")
_IRRELEVANT_QUERY_TERMS = ("hospital", "near me", "jobs", "weather", "restaurant")


def filter_gsc_queries(query_rows: Any, *, limit: int = 30) -> list[dict[str, Any]]:
    if not isinstance(query_rows, list):
        return []
    selected = []
    for row in query_rows:
        if not isinstance(row, dict):
            continue
        query = str(row.get("query") or "").casefold()
        if (query and any(term in query for term in _LOCAL_TERMS)
                and any(term in query for term in _PROPERTY_TERMS)
                and not any(term in query for term in _IRRELEVANT_QUERY_TERMS)):
            selected.append(row)
    selected.sort(key=lambda row: (float(row.get("impressions") or 0),
                                   float(row.get("clicks") or 0)), reverse=True)
    return selected[:max(1, min(int(limit), 100))]


def select_gsc_keyword(query_rows: Any, candidates: list[str]) -> tuple[str, dict[str, Any]]:
    """Use this site's actual Search Console query signals when DataForSEO has no volume rows."""
    if not isinstance(query_rows, list):
        raise WeeklyArticleError("CrawlSEO Search Console query result is unavailable")
    normalized_candidates = [set(re.findall(r"[a-z0-9]+", q.casefold())) for q in candidates]
    scored = []
    for row in query_rows:
        if not isinstance(row, dict):
            continue
        query = re.sub(r"\s+", " ", str(row.get("query") or "")).strip()
        lowered = query.casefold()
        if (not query or any(term in lowered for term in _IRRELEVANT_QUERY_TERMS)
                or not any(term in lowered for term in _LOCAL_TERMS)
                or not any(term in lowered for term in _PROPERTY_TERMS)):
            continue
        tokens = set(re.findall(r"[a-z0-9]+", lowered))
        similarity = max((len(tokens & candidate) / max(1, len(tokens | candidate))
                          for candidate in normalized_candidates), default=0)
        try:
            impressions = max(0, float(row.get("impressions") or 0))
            clicks = max(0, float(row.get("clicks") or 0))
            position = max(1, float(row.get("position") or 100))
        except (TypeError, ValueError):
            continue
        score = math.log1p(impressions) + 2 * math.log1p(clicks) + 8 * similarity - position / 50
        scored.append((score, query, {
            "keyword": query, "source": "Google Search Console",
            "clicks": int(clicks), "impressions": int(impressions),
            "ctr": row.get("ctr"), "position": round(position, 2),
        }))
    if not scored:
        raise WeeklyArticleError("No relevant existing Search Console query can back a SERP fallback")
    scored.sort(key=lambda item: (item[0], item[1].casefold()), reverse=True)
    return scored[0][1], scored[0][2]


def _find_existing_run(runs: Any, *, idea_key: str, kind: str, parent_run_id: str | None = None):
    if not isinstance(runs, list):
        return None
    for run in runs:
        if (isinstance(run, dict) and run.get("idea_key") == idea_key
                and run.get("kind") == kind
                and (parent_run_id is None or run.get("parent_run_id") == parent_run_id)):
            return run
    return None


def _read_existing_run(client: CrawlSeoMcp, run: Mapping[str, Any], *, wait_seconds=180,
                       poll_interval=2, sleep=time.sleep) -> dict[str, Any]:
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise WeeklyArticleError("CrawlSEO historical research run has no run id")
    deadline = time.monotonic() + wait_seconds
    while True:
        status = client.call_tool("seo_get_article_keyword_research_status", {"run_id": run_id})
        state = str(status.get("status") or "").casefold()
        if state == "completed":
            result = client.call_tool("seo_get_article_keyword_research", {"run_id": run_id})
            return {"run_id": run_id, "receipt": dict(run), "status": status,
                    "result": result.get("result")}
        if state in {"failed", "uncertain"}:
            raise WeeklyArticleError(f"CrawlSEO research run {run_id} ended {state}")
        if time.monotonic() >= deadline:
            raise WeeklyArticleError(f"CrawlSEO research run {run_id} did not complete in time")
        sleep(poll_interval)


def article_prompt(evidence: Mapping[str, Any], plan: Mapping[str, Any], primary_keyword: str,
                   keyword_metrics: list[dict[str, Any]], serp: Mapping[str, Any], *,
                   keyword_evidence_source: str = "DataForSEO",
                   gsc_signal: Mapping[str, Any] | None = None,
                   selected_topic: Mapping[str, Any] | None = None,
                   existing_article: Mapping[str, Any] | None = None) -> str:
    prompt = """Write an objective analysis for Susi MacDonald's Wix Blog using the editor-selected
question below. This is an editorial-first story: the selected question is fixed and centers on one
main development, not a roundup of unrelated items. Supporting sources should deepen that story, not
introduce separate developments. SEO phrases are supporting metadata, not a reason to change the
subject, exaggerate significance, or repeat existing
coverage. The intended readers are prospective property buyers and real-estate investors in the
Riviera Maya. Do more than restate what happened: explain, in plain terms, what the evidence could
mean for a buyer/investor decision and what it cannot establish. If there is no demonstrated
property-level effect, say so and make the uncertainty itself useful. The tone is measured and
analytical, never promotional. A conclusion that evidence is mixed, limited, or too early is valid.
Do not force an investment upside, recommendation, or sales angle.

Use only the supplied evidence for factual claims. A news summary is not the full article: stay within
what it reports, attribute the publisher/date, and cite the exact source ID. Separate facts, analysis,
forecasts, and unknowns. Distinguish proposals, approvals, work in progress, and completed outcomes.
Bring Susi's positioning to the analysis: strategic investment and wealth preservation, approached
objectively. Explain how the evidence may affect a buyer's or investor's decision, risk assessment,
or due diligence, and be clear about what is not established. Do not turn the positioning into a sales
pitch, guaranteed growth, rental income, appreciation, safety, or price claim. MCP catalog
documents are optional context: use only their allowlisted, publicly-shareable facts, name the source
document, include its linked source ID, and do not describe a representative price range as available
unit inventory or as a current market price unless the dated source supports that. Never expose internal
record IDs, local paths, operator identities, or raw source data in prose.

Use the selected keyword only when natural and accurate; a search phrase is not evidence. DataForSEO
SERP results describe search results, not local-market facts. GSC describes this site's historical
queries, not market demand. No fixed word count or mandatory section count. Use useful headings and
original prose. Include a clear buyer/investor analysis and, where relevant, a few practical questions
to verify; keep the structure natural rather than following a fixed template. Return JSON only with exactly:
{"title":string,"excerpt":string,"meta_title":string,"meta_description":string,
"primary_keyword":string,"related_keywords":[string],"update_note":string|null,
"sections":[{"heading":string,"blocks":[
{"type":"paragraph","text":string,"source_ids":[string],"bold_phrases":[string]},
{"type":"bulleted_list"|"ordered_list","items":[{"text":string,"source_ids":[string],
"bold_phrases":[string]}]}]}]}.

Use a list only where a short set of genuinely parallel points is easier to scan; otherwise write
paragraphs. Bold phrases must be exact short excerpts from their associated text; use few or none.
For an existing-article update, set update_note to one concise evidence-based sentence (20-240
characters) explaining the material change, without a date. For a new article, set update_note to null.
Body prose will be rendered in italics and selected heading labels in bold by the Wix adapter. Do not
insert Markdown, HTML, literal asterisks, citations as raw URLs, date banners, or photo credit in prose.
The cover image belongs only in Wix's hero/banner image; do not add an inline image node. The adapter
adds a separate photo credit. Links/citations and paragraph spacing are structured rich content.
Keep SEO title at most
60 characters and meta description 120-160 characters. Do not let SEO alter editorial meaning.
"""
    payload = {
        "selected_editorial_topic": selected_topic,
        "existing_article_to_update": existing_article,
        "evidence": evidence,
        "article_angle": plan.get("angle"),
        "audience_summary": plan.get("idea_summary"),
        "selected_primary_keyword": primary_keyword,
        "keyword_evidence_source": keyword_evidence_source,
        "gsc_query_signal": gsc_signal,
        "dataforseo_keyword_metrics": keyword_metrics[:8],
        "dataforseo_serp_competition": {
            "organic": (serp.get("organic") or [])[:8],
            "people_also_ask": (serp.get("peopleAlsoAsk") or [])[:8],
            "related_searches": (serp.get("relatedSearches") or [])[:8],
            "item_types": serp.get("itemTypes") or [],
        },
    }
    return prompt + "EVIDENCE:\n" + json.dumps(payload, ensure_ascii=False)


def _article_text_targets(article: Mapping[str, Any]):
    """Yield stable section/block/item coordinates and their text blocks."""
    for section_index, section in enumerate(article.get("sections") or []):
        for block_index, block in enumerate(section.get("blocks") or []):
            if block.get("type") == "paragraph":
                yield section_index, block_index, None, block
            elif block.get("type") in {"bulleted_list", "ordered_list"}:
                for item_index, item in enumerate(block.get("items") or []):
                    yield section_index, block_index, item_index, item


def _validate_text_block(block: Any, allowed_sources: set[str], *, label: str) -> set[str]:
    if (not isinstance(block, dict) or set(block) != {"text", "source_ids", "bold_phrases"}
            or not isinstance(block.get("text"), str) or not block["text"].strip()):
        raise WeeklyArticleError(f"article {label} has an invalid text block")
    text = block["text"].strip()
    if "<" in text or ">" in text or "**" in text or "__" in text:
        raise WeeklyArticleError(f"article {label} must use plain text, not markup")
    block["text"] = text
    source_ids = block.get("source_ids")
    if (not isinstance(source_ids, list) or len(set(source_ids)) != len(source_ids)
            or any(not isinstance(source_id, str) or source_id not in allowed_sources
                   for source_id in source_ids)):
        raise WeeklyArticleError(f"article {label} references an unregistered source")
    bold_phrases = block.get("bold_phrases")
    if (not isinstance(bold_phrases, list) or len(bold_phrases) > 4
            or any(not isinstance(value, str) or not value.strip() or len(value) > 100
                   or value not in text for value in bold_phrases)):
        raise WeeklyArticleError(f"article {label} bold_phrases must be exact short text spans")
    spans = sorted((text.index(value), text.index(value) + len(value)) for value in bold_phrases)
    if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
        raise WeeklyArticleError(f"article {label} bold_phrases cannot overlap")
    return set(source_ids)


def validate_article(raw: Any, evidence: Mapping[str, Any], primary_keyword: str,
                     *, topic_source_ids: set[str] | None = None, is_update=False) -> dict[str, Any]:
    fields = {"title", "excerpt", "meta_title", "meta_description", "primary_keyword",
              "related_keywords", "update_note", "sections"}
    article = _json_from_model(raw, fields)
    for field, max_size in (("title", 120), ("excerpt", 500), ("meta_title", 60),
                            ("meta_description", 160), ("primary_keyword", 120)):
        value = article.get(field)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_size:
            raise WeeklyArticleError(f"article {field} must be nonempty and at most {max_size} characters")
        article[field] = value.strip()
    if article["primary_keyword"].casefold() != primary_keyword.casefold():
        raise WeeklyArticleError("article changed the editorially selected supporting keyword")
    if len(article["meta_title"]) < 30 or len(article["meta_description"]) < 120:
        raise WeeklyArticleError("SEO title/description are shorter than useful search snippets")
    update_note = article.get("update_note")
    if is_update:
        if not isinstance(update_note, str) or not 20 <= len(update_note.strip()) <= 240:
            raise WeeklyArticleError("substantive article update needs a concise evidence-based update_note")
        article["update_note"] = update_note.strip()
    elif update_note is not None:
        raise WeeklyArticleError("new articles must set update_note to null")
    related = article.get("related_keywords")
    if (not isinstance(related, list) or any(not isinstance(x, str) for x in related)
            or len(related) > 8):
        raise WeeklyArticleError("related_keywords must be a list of at most 8 phrases")
    sections = article.get("sections")
    if not isinstance(sections, list) or not sections or len(sections) > 12:
        raise WeeklyArticleError("article must contain one to twelve useful sections")
    registered_sources = {source["id"]: source for source in evidence.get("registered_sources", [])}
    news_ids: dict[str, str] = {}
    for story in evidence.get("recent_news", []):
        for source_id in story.get("source_ids") or [story["id"]]:
            news_ids[source_id] = story["url"]
    allowed = set(registered_sources) | set(news_ids)
    cited_ids: set[str] = set()
    for section in sections:
        if not isinstance(section, dict) or set(section) != {"heading", "blocks"}:
            raise WeeklyArticleError("article section has an invalid structure")
        if (not isinstance(section["heading"], str) or not section["heading"].strip()
                or len(section["heading"]) > 180 or "<" in section["heading"]):
            raise WeeklyArticleError("article section heading is empty")
        blocks = section["blocks"]
        if not isinstance(blocks, list) or not blocks or len(blocks) > 20:
            raise WeeklyArticleError("article section needs one to twenty structured text blocks")
        if section is sections[0] and (not isinstance(blocks[0], dict)
                                       or blocks[0].get("type") != "paragraph"):
            raise WeeklyArticleError("the opening section must begin with a paragraph")
        for block in blocks:
            if not isinstance(block, dict):
                raise WeeklyArticleError("article block is malformed")
            if block.get("type") == "paragraph" and set(block) == {
                    "type", "text", "source_ids", "bold_phrases"}:
                normalized = {key: block[key] for key in ("text", "source_ids", "bold_phrases")}
                cited_ids |= _validate_text_block(normalized, allowed, label="paragraph")
                block.update(normalized)
            elif block.get("type") in {"bulleted_list", "ordered_list"} and set(block) == {"type", "items"}:
                items = block.get("items")
                if not isinstance(items, list) or not 2 <= len(items) <= 8:
                    raise WeeklyArticleError("article lists must contain two to eight items")
                for item in items:
                    cited_ids |= _validate_text_block(item, allowed, label="list item")
            else:
                raise WeeklyArticleError("article block has an unsupported structure")
    if not cited_ids:
        raise WeeklyArticleError("article must cite at least one registered source")
    if topic_source_ids and not (cited_ids & set(topic_source_ids)):
        raise WeeklyArticleError("article must cite at least one source that supports the selected topic")
    return article


def _ensure_update_note(raw: Any, topic: Mapping[str, Any], coverage: Mapping[str, Any], *, is_update: bool):
    """Fill a missing note from the already-validated editorial rationale, not new model claims."""
    if not is_update:
        return raw
    try:
        article = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(article, dict):
        return raw
    current = article.get("update_note")
    if isinstance(current, str) and 20 <= len(current.strip()) <= 240:
        return article
    question = str(topic.get("question") or coverage.get("new_value") or "the selected topic").strip()
    article["update_note"] = f"Refreshed with current evidence about {question}"[:240]
    return article


def _repair_meta_prompt(article: Mapping[str, Any], primary_keyword: str) -> str:
    return (
        "Revise only the SEO meta title and meta description for this article. Do not change the article "
        "title, excerpt, claims, or body. Return JSON only with exactly {\"meta_title\":string,"
        "\"meta_description\":string}. Keep the title natural, include the primary keyword where it "
        "fits, and target 50-60 characters (maximum 60). Write an accurate, compelling description "
        "between 120 and 160 characters. Do not add promises or facts.\nPRIMARY KEYWORD:\n"
        + primary_keyword + "\nCURRENT ARTICLE METADATA:\n"
        + json.dumps({"meta_title": article.get("meta_title"),
                      "meta_description": article.get("meta_description")}, ensure_ascii=False)
    )


def _article_review_prompt(evidence: Mapping[str, Any], article: Mapping[str, Any]) -> str:
    return (
        "Fact-check this market-intelligence article against the supplied research. Return only "
        "{\"approved\":true,\"issues\":[]} or {\"approved\":false,\"issues\":[{"
        "\"section_index\":0,\"block_index\":0,\"item_index\":null,\"quote\":\"exact sentence\","
        "\"reason\":\"material factual issue\",\"fix\":\"small correction\"}]}. Zero-based "
        "indices; `item_index` is null for a paragraph and a zero-based index for a list item; at most "
        "5 issues. Check material numbers, current events, causal links, outcomes, plans, and specific "
        "property assertions. News claims must stay inside their registered source summary. MCP facts "
        "must be attributed to their named public-shareable source document and must not imply current "
        "unit inventory. Do not turn regional facts into parcel-level effects. Confirm the piece offers "
        "a useful, objective buyer/investor interpretation rather than a fact-only recap; do not demand "
        "a positive investment conclusion. Only flag material factual or analytical gaps that change "
        "reader understanding; approve if none.\n"
        "EVIDENCE:\n"
        + json.dumps({"city_research": evidence["cities"], "recent_news": evidence["recent_news"],
                      "mcp_recent_source_updates": evidence.get("mcp_recent_sources"),
                      "registered_sources": evidence.get("registered_sources", []),
                      "mcp_context": evidence.get("mcp_context"),
                      "article": article}, ensure_ascii=False)
    )


def _validate_article_review(raw: Any, article: Mapping[str, Any]) -> dict[str, Any]:
    review = _json_from_model(raw, {"approved", "issues"})
    if (type(review.get("approved")) is not bool or not isinstance(review.get("issues"), list)
            or len(review["issues"]) > 5 or review["approved"] != (not review["issues"])):
        raise WeeklyArticleError("factual review returned an invalid approval")
    seen = set()
    targets = {
        (section_index, block_index, item_index): target
        for section_index, block_index, item_index, target in _article_text_targets(article)
    }
    for issue in review["issues"]:
        if not isinstance(issue, dict) or set(issue) != {
                "section_index", "block_index", "item_index", "quote", "reason", "fix"}:
            raise WeeklyArticleError("factual review issue schema is invalid")
        si, bi, ii = issue["section_index"], issue["block_index"], issue["item_index"]
        key = (si, bi, ii)
        if (type(si) is not int or type(bi) is not int
                or (ii is not None and type(ii) is not int)
                or key not in targets or key in seen):
            raise WeeklyArticleError("factual review returned invalid article-block indices")
        seen.add(key)
        paragraph = targets[key]["text"]
        if (not isinstance(issue["quote"], str) or not issue["quote"].strip()
                or issue["quote"] not in paragraph
                or not isinstance(issue["reason"], str) or not issue["reason"].strip()
                or not isinstance(issue["fix"], str) or not issue["fix"].strip()):
            raise WeeklyArticleError("factual review must quote the exact affected sentence")
    return review


def _article_correction_prompt(evidence: Mapping[str, Any], article: Mapping[str, Any],
                               issues: list[dict[str, Any]]) -> str:
    return (
        "Correct only the article text blocks identified by the fact-check. Keep the article's natural "
        "voice and preserve all unaffected blocks. Use the source evidence, not the reviewer's suggested "
        "fix as evidence. Return JSON only as {\"replacements\":[{\"section_index\":0,"
        "\"block_index\":0,\"item_index\":null,\"text\":\"corrected text\","
        "\"source_ids\":[\"registered id\"],\"bold_phrases\":[]}]}, one per issue. Do not add "
        "unsupported facts or generic provenance boilerplate.\nEVIDENCE:\n"
        + json.dumps({"city_research": evidence["cities"], "recent_news": evidence["recent_news"],
                      "mcp_recent_source_updates": evidence.get("mcp_recent_sources"),
                      "registered_sources": evidence.get("registered_sources", []),
                      "mcp_context": evidence.get("mcp_context"),
                      "article": article, "issues": issues}, ensure_ascii=False)
    )


def _apply_article_corrections(article: Mapping[str, Any], raw: Any,
                               issues: list[dict[str, Any]], evidence: Mapping[str, Any]) -> dict[str, Any]:
    result = _json_from_model(raw, {"replacements"})
    replacements = result.get("replacements")
    if not isinstance(replacements, list) or len(replacements) != len(issues):
        raise WeeklyArticleError("factual correction did not return one replacement per issue")
    updated = json.loads(json.dumps(article, ensure_ascii=False))
    allowed = ({source["id"] for source in evidence.get("registered_sources", [])}
               | {source_id for story in evidence["recent_news"]
                  for source_id in story.get("source_ids") or [story["id"]]})
    for issue, replacement in zip(issues, replacements):
        key = (issue["section_index"], issue["block_index"], issue["item_index"])
        if (not isinstance(replacement, dict)
                or set(replacement) != {
                    "section_index", "block_index", "item_index", "text", "source_ids", "bold_phrases",
                }
                or (replacement["section_index"], replacement["block_index"],
                    replacement["item_index"]) != key
                or not isinstance(replacement["text"], str) or not replacement["text"].strip()
                or not isinstance(replacement["source_ids"], list)
                or any(source_id not in allowed for source_id in replacement["source_ids"])
                or not isinstance(replacement["bold_phrases"], list)):
            raise WeeklyArticleError("factual correction returned an invalid replacement")
        section_index, block_index, item_index = key
        block = updated["sections"][section_index]["blocks"][block_index]
        target = block if item_index is None else block["items"][item_index]
        target["text"] = replacement["text"].strip()
        target["source_ids"] = replacement["source_ids"]
        target["bold_phrases"] = replacement["bold_phrases"]
    return updated


def _text_node(text: str, *, link_url: str | None = None, bold=False, italic=False) -> dict[str, Any]:
    decorations = []
    if bold:
        decorations.append({"type": "BOLD", "fontWeightValue": 700})
    if italic:
        decorations.append({"type": "ITALIC", "italicData": True})
    if link_url:
        decorations.append({"type": "LINK", "linkData": {"link": {
            "url": link_url, "target": "BLANK", "rel": {"noreferrer": True},
        }}})
    return {"type": "TEXT", "id": "", "nodes": [],
            "textData": {"text": text, "decorations": decorations}}


def _formatted_text_nodes(text: str, bold_phrases: list[str] | None = None, *, italic=True):
    phrases = sorted(set(bold_phrases or []), key=lambda value: text.find(value))
    spans = []
    for phrase in phrases:
        start = text.find(phrase)
        if start >= 0:
            spans.append((start, start + len(phrase)))
    spans.sort()
    nodes = []
    cursor = 0
    for start, end in spans:
        if start < cursor:
            continue
        if start > cursor:
            nodes.append(_text_node(text[cursor:start], italic=italic))
        nodes.append(_text_node(text[start:end], bold=True, italic=italic))
        cursor = end
    if cursor < len(text) or not nodes:
        nodes.append(_text_node(text[cursor:], italic=italic))
    return nodes


def _citation_nodes(source_ids: list[str], sources: Mapping[str, Mapping[str, Any]]):
    nodes = []
    seen_urls = set()
    for source_id in source_ids:
        source = sources[source_id]
        url = str(source.get("url") or "")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        if source.get("mcp_document"):
            title = str(source.get("title") or "MCP public-shareable document")
            modified = str(source.get("modified_at") or "").strip()
            label = f" Source document: {title} (MCP public-shareable source"
            if modified:
                label += f"; last modified {modified}"
            label += ")"
        else:
            publisher = str(source.get("publisher") or source.get("source_type") or "Source")
            date = str(source.get("published_at") or "").strip()
            label = f" Source: {publisher}" + (f", {date}" if date else "")
        nodes.append(_text_node(label, link_url=url, italic=True))
    return nodes


def _article_paragraph_node(text_block: Mapping[str, Any], sources: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    children = _formatted_text_nodes(str(text_block["text"]), text_block.get("bold_phrases"), italic=True)
    children.extend(_citation_nodes(text_block.get("source_ids") or [], sources))
    return {
        "type": "PARAGRAPH", "id": uuid.uuid4().hex[:10],
        "style": {"paddingBottom": ARTICLE_PARAGRAPH_PADDING},
        "nodes": children,
        "paragraphData": {"textStyle": {"textAlignment": "AUTO"}},
    }


def _existing_photo_credit(existing_rich_content: Mapping[str, Any] | None):
    nodes = (existing_rich_content or {}).get("nodes") or []
    for index, node in enumerate(nodes):
        if isinstance(node, dict) and node.get("type") == "IMAGE":
            if index + 1 < len(nodes):
                following = nodes[index + 1]
                if isinstance(following, dict) and following.get("type") == "PARAGRAPH":
                    text = " ".join(str((child.get("textData") or {}).get("text") or "")
                                    for child in following.get("nodes") or [] if isinstance(child, dict))
                    url = next((str(((decoration.get("linkData") or {}).get("link") or {}).get("url") or "")
                                for child in following.get("nodes") or [] if isinstance(child, dict)
                                for decoration in (child.get("textData") or {}).get("decorations") or []
                                if decoration.get("type") == "LINK"), "")
                    match = re.search(r"Photo by (.+?) on Unsplash", text, re.I)
                    if match and url:
                        return {"photographer": match.group(1).strip(), "photographer_url": url}
    return None


def dedupe_ricos_source_links(rich_content: Mapping[str, Any]) -> dict[str, Any]:
    """Collapse repeated citations to the same URL within each paragraph node."""
    result = json.loads(json.dumps(rich_content, ensure_ascii=False))

    def visit(nodes):
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            if node.get("type") == "PARAGRAPH":
                seen_urls = set()
                kept = []
                for child in node.get("nodes") or []:
                    if not isinstance(child, dict):
                        kept.append(child)
                        continue
                    urls = []
                    for decoration in (child.get("textData") or {}).get("decorations") or []:
                        if decoration.get("type") == "LINK":
                            url = ((decoration.get("linkData") or {}).get("link") or {}).get("url")
                            if url:
                                urls.append(str(url))
                    if urls and all(url in seen_urls for url in urls):
                        continue
                    seen_urls.update(urls)
                    kept.append(child)
                node["nodes"] = kept
            visit(node.get("nodes") or [])

    visit(result.get("nodes") or [])
    return result


def build_ricos_content(article: Mapping[str, Any], sources: Mapping[str, Mapping[str, Any]],
                        image: Mapping[str, Any] | None, *,
                        existing_rich_content: Mapping[str, Any] | None = None) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    for section_index, section in enumerate(article["sections"]):
        nodes.append({
            "type": "HEADING", "id": uuid.uuid4().hex[:10],
            "style": {"paddingTop": ARTICLE_HEADING_PADDING_TOP, "paddingBottom": "8px"},
            "nodes": [_text_node(section["heading"], bold=True)],
            "headingData": {"level": 2, "textStyle": {"textAlignment": "AUTO"}},
        })
        for block_index, block in enumerate(section["blocks"]):
            if block["type"] == "paragraph":
                nodes.append(_article_paragraph_node(block, sources))
                continue
            list_items = []
            for item_index, item in enumerate(block["items"]):
                list_items.append({
                    "type": "LIST_ITEM", "id": uuid.uuid4().hex[:10], "style": {},
                    "listItemData": {}, "nodes": [_article_paragraph_node(item, sources)],
                })
            list_type = "ORDERED_LIST" if block["type"] == "ordered_list" else "BULLETED_LIST"
            list_node = {
                "type": list_type, "id": uuid.uuid4().hex[:10],
                "style": {"paddingBottom": ARTICLE_PARAGRAPH_PADDING}, "nodes": list_items,
            }
            list_node["orderedListData" if list_type == "ORDERED_LIST" else "bulletedListData"] = {
                "indentation": 0, "offset": 0,
            }
            nodes.append(list_node)
    credit = _existing_photo_credit(existing_rich_content) if existing_rich_content else None
    photographer = str((image or {}).get("photographer") or (credit or {}).get("photographer") or "")
    photographer_url = str((image or {}).get("photographer_url") or (credit or {}).get("photographer_url") or "")
    if photographer and photographer_url:
        nodes.append({
            "type": "PARAGRAPH", "id": uuid.uuid4().hex[:10],
            "style": {"paddingBottom": ARTICLE_PARAGRAPH_PADDING},
            "nodes": [_text_node(f"Cover photo by {photographer} on Unsplash",
                                 link_url=photographer_url, italic=True)],
            "paragraphData": {"textStyle": {"textAlignment": "AUTO"}},
        })
    return {"documentStyle": {}, "nodes": nodes}


def _utm(url: str, source: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"utm_source": "casamigo", "utm_medium": "referral"})
    return urlunparse(parsed._replace(query=urlencode(query)))


class UnsplashClient:
    def __init__(self, access_key: str, *, session=None):
        if not access_key:
            raise WeeklyArticleError("UNSPLASH_ACCESS_KEY is required for publication")
        self.access_key = access_key
        self.session = session or requests.Session()

    @staticmethod
    def _location_match(photo: Mapping[str, Any], target_locations: list[str]) -> str | None:
        location = photo.get("location") or {}
        if not isinstance(location, Mapping):
            location = {}
        location_text = " ".join(str(location.get(key) or "") for key in ("name", "city", "country"))
        tags = " ".join(str((tag or {}).get("title") or "") if isinstance(tag, Mapping) else str(tag)
                         for tag in photo.get("tags") or [])
        descriptive = " ".join((str(photo.get("alt_description") or ""),
                                 str(photo.get("description") or ""), tags))
        location_norm = " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", location_text).casefold()))
        descriptive_norm = " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", descriptive).casefold()))
        for wrong_place in ("puerto escondido", "oaxaca", "pacific ocean", "pacific coast"):
            wrong = " ".join(wrong_place.split())
            if wrong in location_norm:
                return None
        targets = list(dict.fromkeys([
            *target_locations, "Quintana Roo", "Riviera Maya", "Mexican Caribbean",
        ]))
        for target in targets:
            normalized = " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", target).casefold()))
            if normalized and (normalized in location_norm or normalized in descriptive_norm):
                return target
        return None

    def search(self, query: str, *, target_locations: list[str] | None = None) -> dict[str, Any]:
        target_locations = target_locations or ["Riviera Maya", "Quintana Roo"]
        specific_places = [place for place in target_locations
                           if place.casefold() not in {"riviera maya", "quintana roo", "mexican caribbean"}]
        queries = list(dict.fromkeys([
            *(f"{place} Quintana Roo Mexico landscape" for place in specific_places),
            query.strip(),
            "Riviera Maya Quintana Roo Mexico landscape",
        ]))
        for candidate in queries:
            response = self.session.get("https://api.unsplash.com/search/photos", params={
                "query": candidate, "orientation": "landscape", "per_page": 10,
                "content_filter": "high",
            }, headers={"Authorization": f"Client-ID {self.access_key}"}, timeout=30)
            if response.status_code >= 400:
                raise WeeklyArticleError(f"Unsplash search returned HTTP {response.status_code}")
            results = response.json().get("results") or []
            photos = [row for row in results if isinstance(row, dict) and row.get("urls", {}).get("regular")
                      and row.get("links", {}).get("download_location") and row.get("user", {}).get("name")
                      and not row.get("sponsorship")]
            for photo in photos:
                location_match = self._location_match(photo, target_locations)
                if location_match:
                    photo["_weekly_search_query"] = candidate
                    photo["_weekly_location_match"] = location_match
                    return photo
        raise WeeklyArticleError(
            "Unsplash returned no landscape image with verifiable location relevance to "
            + ", ".join(target_locations)
        )

    def record_download(self, photo: Mapping[str, Any]) -> None:
        response = self.session.get(photo["links"]["download_location"], params={
            "client_id": self.access_key,
        }, timeout=20)
        if response.status_code >= 400:
            raise WeeklyArticleError(f"Unsplash download tracking returned HTTP {response.status_code}")


def _tag_labels(evidence: Mapping[str, Any], story_ids: set[str]) -> list[str]:
    counts = Counter()
    for story in evidence["recent_news"]:
        if story_ids.intersection(story.get("source_ids") or [story["id"]]):
            for city in story["cities"]:
                counts[city] += 1
    chosen = [city for city, _ in counts.most_common(3)]
    # A regional topic tag plus the cities discussed gives the post stable,
    # discoverable taxonomy without inventing market-category labels.
    return list(dict.fromkeys(["Riviera Maya", *chosen]))[:4]


def _seo_tags(title: str, description: str, keywords: list[str], *, keyword_origin="DataForSEO") -> dict[str, Any]:
    return {
        "tags": [
            {"type": "title", "children": title, "custom": False, "disabled": False},
            {"type": "meta", "props": {"name": "description", "content": description},
             "children": "", "custom": False, "disabled": False},
        ],
        "settings": {"keywords": [
            {"term": keyword, "isMain": index == 0, "origin": keyword_origin}
            for index, keyword in enumerate(keywords[:5])
        ]},
    }


def _existing_post_image(post: Mapping[str, Any]) -> dict[str, Any] | None:
    rich = post.get("richContent") or {}
    nodes = rich.get("nodes") or [] if isinstance(rich, Mapping) else []
    hero = post.get("heroImage") or (((post.get("media") or {}).get("wixMedia") or {}).get("image") or {})
    media_id = hero.get("id") if isinstance(hero, Mapping) else None
    media_url = hero.get("url") if isinstance(hero, Mapping) else None
    alt_text = hero.get("altText") if isinstance(hero, Mapping) else None
    width = hero.get("width") if isinstance(hero, Mapping) else None
    height = hero.get("height") if isinstance(hero, Mapping) else None
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "IMAGE":
            continue
        image_data = node.get("imageData") or {}
        image = image_data.get("image") or {}
        source = image.get("src") or {}
        media_id = media_id or source.get("id")
        media_url = media_url or source.get("url")
        alt_text = alt_text or image_data.get("altText")
        width = width or image.get("width")
        height = height or image.get("height")
        break
    if not media_id:
        return None
    credit = _existing_photo_credit(rich) or {}
    return {
        "media_id": str(media_id), "url": str(media_url or ""),
        "width": int(width or 1600), "height": int(height or 900),
        "alt_text": str(alt_text or ""),
        "photographer": str(credit.get("photographer") or "Existing Wix Blog image"),
        "photographer_url": str(credit.get("photographer_url") or ""),
        "photo_url": str(credit.get("photographer_url") or ""),
    }


def _image_matches_topic(image: Mapping[str, Any] | None, target_locations: list[str]) -> bool:
    if not image:
        return False
    text = " ".join(str(image.get(key) or "") for key in ("alt_text", "photographer", "photo_url"))
    normalized = " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", text).casefold()))
    return any(
        " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", location).casefold())) in normalized
        for location in target_locations if location.strip()
    )


def _topic_locations(topic: Mapping[str, Any], evidence: Mapping[str, Any]) -> list[str]:
    source_ids = set(topic.get("source_ids") or [])
    locations = []
    for story in evidence.get("recent_news", []):
        if source_ids.intersection(story.get("source_ids") or [story.get("id")]):
            locations.extend(str(city) for city in story.get("cities") or [])
    for source in evidence.get("fresh_sources", []):
        if source.get("id") in source_ids and source.get("city"):
            locations.append(str(source["city"]))
    for source in (evidence.get("mcp_recent_sources") or {}).get("sources", []):
        if source.get("id") in source_ids and source.get("development_name"):
            locations.append(str(source["development_name"]))
    for query in topic.get("mcp_development_queries") or []:
        locations.append(str(query))
    return list(dict.fromkeys([*locations, "Quintana Roo", "Riviera Maya"]))


def build_draft_post(article: Mapping[str, Any], evidence: Mapping[str, Any], image: Mapping[str, Any],
                     *, category_id: str, tag_ids: list[str], member_id: str,
                     slug: str, period: str, keyword_origin="DataForSEO",
                     existing_rich_content: Mapping[str, Any] | None = None,
                     category_ids: list[str] | None = None) -> dict[str, Any]:
    sources = {source["id"]: source for source in evidence.get("registered_sources", [])}
    sources.update({story["id"]: story for story in evidence["recent_news"]})
    for story in evidence["recent_news"]:
        for source_id in story.get("source_ids") or []:
            sources[source_id] = {**story, "id": source_id}
    rich = build_ricos_content(article, sources, image, existing_rich_content=existing_rich_content)
    return {
        "title": article["title"],
        "excerpt": article["excerpt"],
        "seoSlug": slug,
        "memberId": member_id,
        "language": "en",
        "categoryIds": category_ids or [category_id],
        "tagIds": tag_ids,
        "hashtags": ["RivieraMaya", "WealthPreservation", period.replace("-", "")],
        "commentingEnabled": True,
        "featured": False,
        "richContent": rich,
        "heroImage": {"id": image["media_id"], "url": image["url"],
                      "altText": image["alt_text"]},
        "media": {"wixMedia": {"image": {"id": image["media_id"]}},
                  "displayed": True, "custom": True},
        "seoData": _seo_tags(article["meta_title"], article["meta_description"],
                             [article["primary_keyword"], *article["related_keywords"]],
                             keyword_origin=keyword_origin),
    }


def _article_slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(title).casefold()).strip("-")
    return slug[:95].rstrip("-")


def _seo_support(*, plan: Mapping[str, Any], topic: Mapping[str, Any], period: str,
                 reference: datetime, crawler=None, poll_interval=2, poll_timeout=180):
    """Add SEO signals after editorial selection; any SEO outage is non-blocking."""
    result = {
        "crawler": crawler, "primary_keyword": plan["keyword_candidates"][0],
        "keyword_metrics": [], "keyword_evidence_source": "editorial wording (no search metrics)",
        "gsc_signal": None, "serp": {}, "keyword_run": None, "serp_run": None,
        "locale": {"language": os.getenv("CRAWLSEO_KEYWORD_LANGUAGE", DEFAULT_KEYWORD_LANGUAGE).strip().lower(),
                   "country": os.getenv("CRAWLSEO_KEYWORD_COUNTRY", DEFAULT_KEYWORD_COUNTRY).strip().upper()},
        "site_domain": EXPECTED_SITE_DOMAIN, "status": "unavailable", "note": None,
    }
    if crawler is None:
        if not (os.getenv("CRAWLSEO_SERVICE_TOKEN", "").strip()
                or os.getenv("CRAWLSEO_SERVICE_TOKEN_FILE", "").strip()):
            result["note"] = "no project-scoped CrawlSEO credential; editorial topic retained without keyword metrics"
            return result
        try:
            crawler = CrawlSeoMcp.from_env()
            result["crawler"] = crawler
        except WeeklyArticleError as exc:
            result["note"] = str(exc)
            return result
    try:
        project = crawler.call_tool("seo_get_project", {})
        site = project.get("site") or {}
        expected = os.getenv("CRAWLSEO_EXPECTED_DOMAIN", EXPECTED_SITE_DOMAIN)
        site_domain = site.get("domain") or site.get("url") or ""
        if _normalize_domain(site_domain) != _normalize_domain(expected):
            result["note"] = f"SEO data skipped: CrawlSEO project is not scoped to {expected}"
            return result
        connections = project.get("connections") or {}
        if (connections.get("dataforseo") or {}).get("status") != "active":
            result["note"] = "DataForSEO grant is inactive; editorial topic retained without keyword metrics"
            return result
        result["site_domain"] = str(site_domain)
        result["status"] = "active"
        idea_digest = hashlib.sha256(
            (str(topic.get("question")) + "\n" + str(topic.get("angle"))).encode("utf-8")
        ).hexdigest()[:16]
        idea_key = f"wix-blog-editorial:{idea_digest}"
        key = period.lower().replace("-", "")
        try:
            gsc = crawler.call_tool("seo_get_search_summary", {"days": 90, "query_limit": 100})
            gsc_queries = filter_gsc_queries(gsc.get("top_queries"))
        except WeeklyArticleError as exc:
            gsc_queries = []
            result["note"] = f"GSC unavailable: {exc}"
        research_runs = crawler.call_tool("seo_list_article_keyword_research", {
            "period": reference.strftime("%Y-%m"), "limit": 50,
        }).get("runs") or []
        existing_keyword = _find_existing_run(research_runs, idea_key=idea_key, kind="keyword_overview")
        if existing_keyword:
            stored_queries = existing_keyword.get("queries")
            if isinstance(stored_queries, list) and 5 <= len(stored_queries) <= 8:
                query_candidates = stored_queries
            else:
                query_candidates = plan["keyword_candidates"]
            keyword_run = _read_existing_run(
                crawler, existing_keyword, wait_seconds=poll_timeout, poll_interval=poll_interval,
            )
        else:
            query_candidates = plan["keyword_candidates"]
            keyword_run = _tool_run_result(
                crawler, "seo_request_article_keyword_research",
                "seo_get_article_keyword_research_status", "seo_get_article_keyword_research",
                {"idea_key": idea_key, "idea_summary": plan["idea_summary"],
                 "queries": query_candidates, "language": result["locale"]["language"],
                 "country": result["locale"]["country"],
                 "idempotency_key": f"wix-blog-keyword:{site_domain}:{idea_digest}:{key}"},
                wait_seconds=poll_timeout, poll_interval=poll_interval,
            )
        result["keyword_run"] = keyword_run
        try:
            primary, metrics = select_primary_keyword(keyword_run["result"], query_candidates)
            result["primary_keyword"] = primary
            result["keyword_metrics"] = metrics
            result["keyword_evidence_source"] = "DataForSEO"
        except WeeklyArticleError as exc:
            if "DataForSEO returned no metrics" not in str(exc):
                raise
            try:
                primary, signal = select_gsc_keyword(gsc_queries, query_candidates)
                result["primary_keyword"] = primary
                result["gsc_signal"] = signal
                result["keyword_evidence_source"] = "Google Search Console (DataForSEO overview returned no rows)"
            except WeeklyArticleError:
                result["keyword_evidence_source"] = "editorial wording (DataForSEO overview returned no rows)"
        try:
            existing_serp = _find_existing_run(
                research_runs, idea_key=idea_key, kind="organic_serp",
                parent_run_id=keyword_run["run_id"],
            )
            if existing_serp:
                seed = str(existing_serp.get("seed") or "")
                if seed and seed.casefold() in {q.casefold() for q in query_candidates}:
                    result["primary_keyword"] = seed
                serp_run = _read_existing_run(
                    crawler, existing_serp, wait_seconds=poll_timeout, poll_interval=poll_interval,
                )
            else:
                serp_run = _tool_run_result(
                    crawler, "seo_request_article_serp_research",
                    "seo_get_article_keyword_research_status", "seo_get_article_keyword_research",
                    {"parent_run_id": keyword_run["run_id"], "keyword": result["primary_keyword"],
                     "idempotency_key": f"wix-blog-serp:{site_domain}:{idea_digest}:{key}"},
                    wait_seconds=poll_timeout, poll_interval=poll_interval,
                )
            result["serp_run"] = serp_run
            result["serp"] = serp_run["result"] if isinstance(serp_run["result"], dict) else {}
        except WeeklyArticleError as exc:
            result["note"] = (result["note"] + "; " if result["note"] else "") + f"SERP unavailable: {exc}"
    except WeeklyArticleError as exc:
        result["status"] = "partial"
        result["note"] = (result["note"] + "; " if result["note"] else "") + str(exc)
    return result


def run_weekly_article(*, data_dir=REPO_ROOT / "data", publish=False, save_draft=False,
                       update_post_id: str | None = None, update_draft_id: str | None = None,
                       writer=None, reviewer=None, crawler=None, unsplash=None, wix=None, now=None,
                       poll_interval=2, poll_timeout=180, backup_dir=None):
    """Run an editorial review; writes to Wix only under explicit --save-draft/--publish."""
    if publish and save_draft:
        raise WeeklyArticleError("choose either publish or save_draft, not both")
    if update_post_id and update_draft_id:
        raise WeeklyArticleError("choose either update_post_id or update_draft_id")
    reference = now or datetime.now(timezone.utc)
    period = iso_week_key(reference)
    if wix is None and (not os.getenv("WIX_API_KEY", "").strip()
                        or not os.getenv("WIX_SITE_ID", "").strip()):
        raise WeeklyArticleError("weekly article preflight is missing: WIX_API_KEY/WIX_SITE_ID")
    wix = wix or WixBlogApi()
    model = writer or _default_writer
    evidence = build_weekly_evidence(data_dir, now=reference)
    mcp_recent = load_recent_mcp_article_sources(now=reference)
    mcp_recent_report = {
        "status": mcp_recent.get("status"),
        "issues": mcp_recent.get("issues", []),
        "sources": [{key: source.get(key) for key in (
            "id", "title", "development_name", "source_type", "modified_at", "url",
        )} for source in mcp_recent.get("sources", [])],
    }
    evidence["mcp_recent_sources"] = mcp_recent
    registered_ids = {source.get("id") for source in evidence.get("registered_sources", [])}
    for source in mcp_recent.get("sources", []):
        public_source = {key: value for key, value in source.items() if key != "facts"}
        if public_source.get("id") not in registered_ids:
            evidence["registered_sources"].append(public_source)
            registered_ids.add(public_source.get("id"))
    if (not evidence.get("recent_news") and not evidence.get("fresh_sources")
            and not mcp_recent.get("sources")):
        return {
            "status": "skipped_no_strong_topic", "period": period,
            "site_domain": EXPECTED_SITE_DOMAIN,
            "reason": "No current reporting, dated official sources, or recent shareable MCP updates are available.",
            "fresh_city_packet_count": evidence.get("fresh_city_packet_count", 0),
            "mcp_recent_source_updates": mcp_recent_report,
        }

    # Read both inventories before writing. A pending Wix draft is not a
    # published article and may represent human work that needs review.
    published_raw = wix.list_published_posts()
    draft_raw = wix.list_draft_posts()
    published_records = [_coverage_post_record(row) for row in published_raw]
    draft_records = [_coverage_draft_record(row) for row in draft_raw]
    forced_post = None
    forced_draft = None
    forced_article_context = None
    if update_post_id:
        if update_post_id not in {str(row.get("id")) for row in published_raw}:
            raise WeeklyArticleError(f"requested Wix Blog post {update_post_id!r} is not published on this site")
        forced_post = wix.get_post(update_post_id)
        if forced_post.get("hasUnpublishedChanges"):
            return {
                "status": "needs_review", "period": period, "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": "The explicitly selected Wix Blog post already has unpublished edits.",
                "target_post_id": update_post_id, "target_post_slug": forced_post.get("slug"),
                "mcp_recent_source_updates": mcp_recent_report,
            }
        forced_article_context = {
            "post_id": forced_post.get("id"), "title": forced_post.get("title"),
            "excerpt": forced_post.get("excerpt"), "slug": forced_post.get("slug"),
            "first_published_date": forced_post.get("firstPublishedDate"),
            "last_published_date": forced_post.get("lastPublishedDate"),
            "content_text": str(forced_post.get("contentText") or "")[:18_000],
        }
    elif update_draft_id:
        if update_draft_id not in {str(row.get("id")) for row in draft_raw}:
            raise WeeklyArticleError(f"requested Wix Blog draft {update_draft_id!r} is not in the draft inventory")
        forced_draft = wix.get_draft_post(update_draft_id)
        if forced_draft.get("status") not in {"UNPUBLISHED", "IN_REVIEW"}:
            return {
                "status": "needs_review", "period": period, "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": f"The selected Wix Blog draft has state {forced_draft.get('status')!r}; it was not changed.",
                "target_draft_id": update_draft_id, "target_post_slug": forced_draft.get("seoSlug"),
                "mcp_recent_source_updates": mcp_recent_report,
            }
        forced_article_context = {
            "draft_id": forced_draft.get("id"), "title": forced_draft.get("title"),
            "excerpt": forced_draft.get("excerpt"), "slug": forced_draft.get("seoSlug"),
            "content_text": _ricos_plain_text(forced_draft.get("richContent") or {})[:18_000],
        }

    shortlist = validate_topic_shortlist(
        model(editorial_topic_prompt(evidence, existing_article=forced_article_context)), evidence,
    )
    if shortlist["status"] == "skip":
        return {
            "status": "skipped_no_strong_topic", "period": period,
            "site_domain": EXPECTED_SITE_DOMAIN,
            "reason": shortlist["skip_reason"] or "No current story merits an article.",
            "editorial_candidates": [], "fresh_city_packet_count": evidence.get("fresh_city_packet_count", 0),
            "mcp_recent_source_updates": mcp_recent_report,
        }
    topic = shortlist["candidates"][shortlist["selected_index"]]
    # Fetch full-text excerpts only for the most lexically relevant records.
    # The complete Wix inventory stays small and bounded, while the editor can
    # inspect more than titles when deciding whether an update is warranted.
    for row in _relevant_coverage(topic, published_records, limit=8):
        summary = wix.get_post_summary(row["id"])
        row["content_excerpt"] = str(summary.get("contentText") or "")[:1_000]
    for row in _relevant_coverage(topic, draft_records, limit=8):
        draft_summary = wix.get_draft_post(row["id"])
        row["content_excerpt"] = _ricos_plain_text(draft_summary.get("richContent") or {})[:1_000]
    relevant_posts = _relevant_coverage(topic, published_records)
    relevant_drafts = _relevant_coverage(topic, draft_records)
    if update_post_id or update_draft_id:
        target_text = _search_tokens(" ".join((
            str(forced_article_context.get("title") or ""),
            str(forced_article_context.get("excerpt") or ""),
            str(forced_article_context.get("content_text") or "")[:2_000],
        )))
        topic_text = _search_tokens(str(topic.get("question") or "") + " " + str(topic.get("angle") or ""))
        if len(target_text & topic_text) < 2:
            return {
                "status": "needs_review", "period": period, "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": "The selected fresh topic does not clearly match the explicitly selected article.",
                "selected_topic": topic, "target_post_id": update_post_id,
                "target_draft_id": update_draft_id,
                "mcp_recent_source_updates": mcp_recent_report,
            }
        coverage = {
            "disposition": "update_existing", "target_post_id": update_post_id,
            "target_draft_id": update_draft_id,
            "rationale": "The operator selected this Wix Blog article/draft for a substantive refresh using current evidence.",
            "new_value": str(topic.get("angle") or topic.get("question") or "Update using current evidence."),
        }
    else:
        coverage = validate_coverage_decision(
            model(coverage_decision_prompt(topic, relevant_posts, relevant_drafts)),
            relevant_posts, relevant_drafts,
        )
    if coverage["disposition"] == "skip":
        return {
            "status": "skipped_no_strong_topic", "period": period,
            "site_domain": EXPECTED_SITE_DOMAIN,
            "reason": coverage["rationale"], "selected_topic": topic,
            "coverage_decision": coverage,
            "mcp_recent_source_updates": mcp_recent_report,
        }
    if coverage["disposition"] == "needs_review":
        return {
            "status": "needs_review", "period": period,
            "site_domain": EXPECTED_SITE_DOMAIN,
            "reason": coverage["rationale"], "selected_topic": topic,
            "coverage_decision": coverage,
            "target_draft_id": coverage["target_draft_id"],
            "mcp_recent_source_updates": mcp_recent_report,
        }

    topic_source_ids = set(topic["source_ids"])
    reported_or_official_ids = {
        source_id for story in evidence.get("recent_news", [])
        for source_id in story.get("source_ids") or [story.get("id")]
    } | {source.get("id") for source in evidence.get("fresh_sources", [])}
    mcp_recent_ids = {source.get("id") for source in mcp_recent.get("sources", [])}
    if (coverage["disposition"] == "new_analysis"
            and not (topic_source_ids & reported_or_official_ids)
            and topic_source_ids & mcp_recent_ids):
        return {
            "status": "skipped_no_strong_topic", "period": period,
            "site_domain": EXPECTED_SITE_DOMAIN,
            "reason": "A recent MCP document change alone is not a new news-led story; it may support an existing-article update instead.",
            "selected_topic": topic, "coverage_decision": coverage,
            "mcp_recent_source_updates": mcp_recent_report,
        }

    disposition = coverage["disposition"]
    existing_post = None
    existing_draft = None
    existing_article = None
    expected_post_fingerprint = None
    expected_draft_fingerprint = None
    if disposition == "update_existing":
        if update_draft_id:
            existing_draft = forced_draft
            expected_draft_fingerprint = _draft_fingerprint(existing_draft)
        else:
            existing_post = forced_post if update_post_id else wix.get_post(coverage["target_post_id"])
        if existing_post and existing_post.get("hasUnpublishedChanges"):
            return {
                "status": "needs_review", "period": period,
                "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": "The selected published article already has unpublished Wix edits.",
                "selected_topic": topic, "coverage_decision": coverage,
                "target_post_id": coverage["target_post_id"],
                "mcp_recent_source_updates": mcp_recent_report,
            }
        if existing_post:
            expected_post_fingerprint = _post_fingerprint(existing_post)
            existing_article = {
                "post_id": existing_post.get("id"), "title": existing_post.get("title"),
                "excerpt": existing_post.get("excerpt"), "slug": existing_post.get("slug"),
                "first_published_date": existing_post.get("firstPublishedDate"),
                "last_published_date": existing_post.get("lastPublishedDate"),
                "content_text": str(existing_post.get("contentText") or "")[:18_000],
            }
        elif existing_draft:
            existing_article = {
                "draft_id": existing_draft.get("id"), "title": existing_draft.get("title"),
                "excerpt": existing_draft.get("excerpt"), "slug": existing_draft.get("seoSlug"),
                "content_text": _ricos_plain_text(existing_draft.get("richContent") or {})[:18_000],
            }

    mcp_context = load_mcp_article_context(topic.get("mcp_development_queries") or [])
    evidence["mcp_context"] = mcp_context
    registered_ids = {source.get("id") for source in evidence.get("registered_sources", [])}
    for source in mcp_context.get("sources", []):
        public_source = {key: value for key, value in source.items() if key != "facts"}
        if public_source.get("id") not in registered_ids:
            evidence["registered_sources"].append(public_source)
            registered_ids.add(public_source.get("id"))

    # Only now, after the story and coverage decision, do keyword planning.
    plan = validate_plan(
        model(_keyword_plan_prompt(topic)), expected_topic=topic,
    )
    seo = _seo_support(
        plan=plan, topic=topic, period=period, reference=reference, crawler=crawler,
        poll_interval=max(0, poll_interval), poll_timeout=poll_timeout,
    )
    primary_keyword = seo["primary_keyword"]
    keyword_metrics = seo["keyword_metrics"]
    serp = seo["serp"]
    keyword_evidence_source = seo["keyword_evidence_source"]
    gsc_signal = seo["gsc_signal"]
    article_raw = model(article_prompt(
        evidence, plan, primary_keyword, keyword_metrics, serp,
        keyword_evidence_source=keyword_evidence_source, gsc_signal=gsc_signal,
        selected_topic=topic, existing_article=existing_article,
    ))
    article_raw = _ensure_update_note(
        article_raw, topic, coverage, is_update=existing_post is not None or existing_draft is not None,
    )
    try:
        article = validate_article(
            article_raw, evidence, primary_keyword, topic_source_ids=set(topic["source_ids"]),
            is_update=existing_post is not None or existing_draft is not None,
        )
    except WeeklyArticleError as exc:
        message = str(exc)
        if "meta_title" not in message and "meta_description" not in message:
            raise
        current = _json_from_model(article_raw, {
            "title", "excerpt", "meta_title", "meta_description", "primary_keyword",
            "related_keywords", "update_note", "sections",
        })
        repaired_meta = _json_from_model(
            model(_repair_meta_prompt(current, primary_keyword)),
            {"meta_title", "meta_description"},
        )
        current.update(repaired_meta)
        article = validate_article(
            current, evidence, primary_keyword, topic_source_ids=set(topic["source_ids"]),
            is_update=existing_post is not None or existing_draft is not None,
        )

    if existing_post or existing_draft:
        updated_text = f"Updated on {reference.strftime('%Y-%m-%d')}: {article['update_note']}"
        article["sections"][0]["blocks"].insert(1, {
            "type": "paragraph", "text": updated_text,
            "source_ids": list(topic["source_ids"]), "bold_phrases": [],
        })

    review_fn = reviewer or model
    factual_review = _validate_article_review(
        _invoke_writer(review_fn, _article_review_prompt(evidence, article)), article,
    )
    if not factual_review["approved"]:
        corrected_raw = model(_article_correction_prompt(evidence, article, factual_review["issues"]))
        article = _apply_article_corrections(article, corrected_raw, factual_review["issues"], evidence)
        article = validate_article(
            article, evidence, primary_keyword, topic_source_ids=set(topic["source_ids"]),
            is_update=existing_post is not None or existing_draft is not None,
        )
        final_review = _validate_article_review(
            _invoke_writer(review_fn, _article_review_prompt(evidence, article)), article,
        )
        if not final_review["approved"]:
            raise WeeklyArticleError("material factual issue remained after one article correction")

    if existing_post:
        old_meta_title, old_meta_description = _seo_metadata(existing_post)
        source_urls = _article_source_urls(article, evidence)
        if (_same_plain_article_content(article, existing_post, evidence)
                and article["title"] == str(existing_post.get("title") or "")
                and article["excerpt"] == str(existing_post.get("excerpt") or "")
                and article["meta_title"] == old_meta_title
                and article["meta_description"] == old_meta_description
                and source_urls.issubset(_post_link_urls(existing_post))
                and _post_has_requested_formatting(existing_post)):
            return {
                "status": "skipped_no_strong_topic", "period": period,
                "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": "The existing article already matches the reviewed content, sources, metadata, and formatting.",
                "editorial_disposition": disposition,
                "selected_topic": topic, "coverage_decision": coverage,
                "target_post_id": existing_post.get("id"),
                "target_post_slug": existing_post.get("slug"),
                "keyword_evidence_source": keyword_evidence_source,
                "mcp_recent_source_updates": mcp_recent_report,
            }

    slug = (str(existing_post.get("slug")) if existing_post else
            str(existing_draft.get("seoSlug")) if existing_draft else _article_slug(article["title"]))
    if not slug:
        raise WeeklyArticleError("article title did not produce a safe Wix Blog slug")
    if existing_post is None and existing_draft is None:
        exact_published = [row for row in published_records if row.get("slug") == slug]
        exact_drafts = [row for row in draft_records if row.get("slug") == slug]
        if exact_published or exact_drafts or wix.existing_slug(slug):
            return {
                "status": "needs_review", "period": period, "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": "The proposed article slug already exists as a published post or Wix draft.",
                "selected_topic": topic, "coverage_decision": coverage, "conflicting_slug": slug,
                "matching_posts": exact_published, "matching_drafts": exact_drafts,
                "mcp_recent_source_updates": mcp_recent_report,
            }

    write_requested = bool(publish or save_draft)
    backup_path = None
    if write_requested and existing_post:
        backup_path = _write_update_backup(
            existing_post, backup_dir or (Path(data_dir) / "wix_blog_update_backups"), period,
        )
    elif write_requested and existing_draft:
        backup_path = _write_draft_backup(
            existing_draft, backup_dir or (Path(data_dir) / "wix_blog_update_backups"), period,
        )
    photo = None
    topic_locations = _topic_locations(topic, evidence)
    existing_source = existing_post or existing_draft
    existing_image = _existing_post_image(existing_source) if existing_source else None
    reused_existing_image = _image_matches_topic(existing_image, topic_locations)
    image_data = existing_image if reused_existing_image else None
    unsplash_key = os.getenv("UNSPLASH_ACCESS_KEY", "").strip()
    if unsplash is None and unsplash_key and (image_data is None or not existing_source):
        unsplash = UnsplashClient(unsplash_key)
    image_query = plan["unsplash_query"]
    image_warning = None
    if image_data is None:
        if unsplash is None and write_requested:
            return {
                "status": "needs_review", "period": period, "site_domain": EXPECTED_SITE_DOMAIN,
                "reason": "A topic-relevant cover image is not configured; no article content was written.",
                "selected_topic": topic, "coverage_decision": coverage,
                "target_post_id": existing_post.get("id") if existing_post else None,
                "target_draft_id": existing_draft.get("id") if existing_draft else None,
                "mcp_recent_source_updates": mcp_recent_report,
            }
        if unsplash is not None:
            try:
                photo = unsplash.search(image_query, target_locations=topic_locations)
            except WeeklyArticleError as exc:
                image_warning = str(exc)
                if write_requested:
                    return {
                        "status": "needs_review", "period": period, "site_domain": EXPECTED_SITE_DOMAIN,
                        "reason": image_warning + "; no unrelated cover was imported or published.",
                        "selected_topic": topic, "coverage_decision": coverage,
                        "target_post_id": existing_post.get("id") if existing_post else None,
                        "target_draft_id": existing_draft.get("id") if existing_draft else None,
                        "target_locations": topic_locations,
                        "mcp_recent_source_updates": mcp_recent_report,
                    }
                photo = None
            if photo is None:
                image_data = {
                    "media_id": "WIX_MEDIA_ID_ON_SAVE", "url": "", "width": 1600, "height": 900,
                    "alt_text": image_query, "photographer": "Location-verified cover needed",
                    "photographer_url": "", "photo_url": "",
                }
            elif write_requested:
                unsplash.record_download(photo)
                image_data = wix.import_image(photo, slug)
                location_match = str(photo.get("_weekly_location_match") or "")
                image_data["location_match"] = location_match or None
                if location_match and location_match.casefold() not in image_data["alt_text"].casefold():
                    image_data["alt_text"] = (
                        image_data["alt_text"].rstrip(" .")
                        + f" in {location_match}, Quintana Roo, Mexico"
                    )
            else:
                user = photo.get("user") or {}
                image_data = {
                    "media_id": "WIX_MEDIA_ID_ON_SAVE", "url": str(photo.get("urls", {}).get("regular") or ""),
                    "width": int(photo.get("width") or 1600), "height": int(photo.get("height") or 900),
                    "alt_text": str(photo.get("alt_description") or photo.get("description") or image_query),
                    "photographer": str(user.get("name") or "Unsplash contributor"),
                    "photographer_url": _utm(str((user.get("links") or {}).get("html")
                                                  or photo.get("links", {}).get("html") or ""),
                                              "photographer-portfolio"),
                    "photo_url": _utm(str(photo.get("links", {}).get("html") or ""), "photo-page"),
                    "location_match": photo.get("_weekly_location_match"),
                }
        else:
            image_data = {
                "media_id": "WIX_MEDIA_ID_ON_SAVE", "url": "", "width": 1600, "height": 900,
                "alt_text": image_query, "photographer": "Image selection pending",
                "photographer_url": "", "photo_url": "",
            }

    if existing_source:
        category_ids = list(existing_source.get("categoryIds") or [])
        tag_ids = list(existing_source.get("tagIds") or [])
        member_id = str(existing_source.get("memberId") or "")
        if not category_ids or not member_id:
            raise WeeklyArticleError("existing Wix Blog post/draft is missing category or author identity")
        category_id = category_ids[0]
        tag_labels = list(tag_ids)
    else:
        category = next((row for row in wix.categories() if row.get("label") == ARTICLE_CATEGORY), None)
        if not category or not category.get("id"):
            raise WeeklyArticleError(f"Wix Blog category {ARTICLE_CATEGORY!r} is unavailable")
        article_source_ids = {
            source_id for _si, _bi, _ii, block in _article_text_targets(article)
            for source_id in block["source_ids"]
        }
        tag_labels = _tag_labels(evidence, article_source_ids)
        existing_tags = {str(row.get("label", "")).casefold(): row for row in wix.tags()}
        tag_ids = []
        for label in tag_labels:
            row = existing_tags.get(label.casefold())
            if row and row.get("id"):
                tag_ids.append(str(row["id"]))
            elif write_requested:
                created = wix.create_tag(label)
                tag_ids.append(str(created["id"]))
            else:
                tag_ids.append(f"TAG_TO_CREATE:{label}")
        category_ids = [str(category["id"])]
        category_id = str(category["id"])
        member_id = wix.author_member_id("Susi MacDonald")

    draft = build_draft_post(
        article, evidence, image_data, category_id=category_id,
        tag_ids=[tag for tag in tag_ids if not tag.startswith("TAG_TO_CREATE:")],
        member_id=member_id, slug=slug, period=period,
        keyword_origin=keyword_evidence_source,
        existing_rich_content=existing_source.get("richContent") if reused_existing_image and existing_source else None,
        category_ids=category_ids,
    )
    publication = None
    if publish and existing_post:
        publication = wix.update_existing_post(
            str(existing_post["id"]), draft, publish=True,
            expected_fingerprint=expected_post_fingerprint,
        )
        status = publication["status"]
    elif publish and existing_draft:
        publication = wix.update_unpublished_draft(
            str(existing_draft["id"]), draft, publish=True,
            expected_fingerprint=expected_draft_fingerprint,
        )
        status = publication["status"]
    elif save_draft and existing_post:
        publication = wix.update_existing_post(
            str(existing_post["id"]), draft, publish=False,
            expected_fingerprint=expected_post_fingerprint,
        )
        status = publication["status"]
    elif save_draft and existing_draft:
        publication = wix.update_unpublished_draft(
            str(existing_draft["id"]), draft, publish=False,
            expected_fingerprint=expected_draft_fingerprint,
        )
        status = publication["status"]
    elif publish:
        if any(tag.startswith("TAG_TO_CREATE:") for tag in tag_ids):
            raise WeeklyArticleError("Wix tag creation did not resolve all required blog tags")
        publication = wix.create_and_publish(draft, slug)
        status = publication["status"]
    elif save_draft:
        if any(tag.startswith("TAG_TO_CREATE:") for tag in tag_ids):
            raise WeeklyArticleError("Wix tag creation did not resolve all required blog tags")
        publication = wix.create_as_draft(draft, slug)
        status = publication["status"]
    else:
        status = "preview_update" if existing_source else "preview_new"

    return {
        "status": status,
        "period": period,
        "site_domain": EXPECTED_SITE_DOMAIN,
        "editorial_disposition": disposition,
        "editorial_candidates": shortlist["candidates"],
        "selected_topic": topic,
        "coverage_decision": coverage,
        "target_post_id": existing_post.get("id") if existing_post else None,
        "target_post_slug": existing_post.get("slug") if existing_post else (
            existing_draft.get("seoSlug") if existing_draft else None),
        "target_draft_id": existing_draft.get("id") if existing_draft else None,
        "target_post_snapshot_sha256": expected_post_fingerprint or expected_draft_fingerprint,
        "target_post_backup": backup_path,
        "mcp_context": {key: value for key, value in mcp_context.items() if key != "sources"},
        "mcp_recent_source_updates": mcp_recent_report,
        "title": article["title"],
        "slug": slug,
        "category": ARTICLE_CATEGORY if not existing_source else None,
        "tags": tag_labels,
        "primary_keyword": primary_keyword,
        "keyword_evidence_source": keyword_evidence_source,
        "gsc_query_signal": gsc_signal,
        "keyword_locale": seo["locale"],
        "keyword_metrics": keyword_metrics,
        "seo_status": seo["status"],
        "seo_note": seo["note"],
        "serp_competition": {"organic_count": len(serp.get("organic") or []),
                              "organic": (serp.get("organic") or [])[:5],
                              "people_also_ask": (serp.get("peopleAlsoAsk") or [])[:5]},
        "unsplash": {
            "photographer": image_data.get("photographer"),
            "search_query": str(photo.get("_weekly_search_query") or image_query) if photo else image_query,
            "photo_url": image_data.get("photo_url"), "alt_text": image_data.get("alt_text"),
            "location_match": image_data.get("location_match"),
            "search_warning": image_warning,
            "reused_existing_image": reused_existing_image,
        },
        "keyword_research_runs": {
            "overview": (seo.get("keyword_run") or {}).get("run_id"),
            "serp": (seo.get("serp_run") or {}).get("run_id"),
        },
        "publication": publication,
        "article": article,
        "draft_preview": draft if not (publish or save_draft) else None,
    }
