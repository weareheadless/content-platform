"""DeepSeek Search/Fetch research boundary for the City Intelligence release.

DeepSeek exposes search and fetch as raw endpoints rather than as a search tool
inside the chat call, so this module orchestrates the loop itself:

    queries -> search -> evidence -> one synthesis call -> research packet

That is deliberate.  Google grounding hands back ``vertexaisearch`` redirect
URLs that cannot be cited or re-read, so a figure could never be checked against
the article it came from.  DeepSeek returns the canonical URL, publication date,
authority tier and, on request, the page text, which makes the evidence
auditable.

The packet shape is identical to :mod:`webflow.city_research_gemini`; only the
provider differs, so the brochure layer does not care which one produced it.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from .city_research_gemini import (
    DEFAULT_NEWS_DAYS,
    DEFAULT_TAXONOMY_CACHE,
    UNTRUSTED_HOSTS,
    GeminiResearchError,
    _clean_text,
    _is_investor_news_candidate,
    _news_window_days,
    _normalize_taxonomy,
    _parse_json_object,
    _parse_timestamp,
    _source_from_mapping,
    _write_taxonomy_cache,
    load_neighborhood_taxonomy,
    normalize_city_research,
)

try:
    from dotenv import load_dotenv

    # The city workflow loads its own env file; the DeepSeek key lives in the
    # MCP checkout's file, and both trees are the same repository on the host.
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    for _env_path in (_REPO_ROOT / "reaiupdate" / ".env", _REPO_ROOT / "mcp" / ".env"):
        if _env_path.exists():
            load_dotenv(_env_path)
except ImportError:  # pragma: no cover - python-dotenv is a pipeline dependency
    pass


SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
CHAT_URL = "https://api.deepseek.com/chat/completions"
PROMPT_VERSION = "city-market-research-deepseek.v1"
DEFAULT_MODEL = os.getenv("DEEPSEEK_RESEARCH_MODEL", "deepseek-flash")
MAX_NEIGHBORHOOD_QUERIES = 6
SEARCH_TIMEOUT = 60
SYNTHESIS_TIMEOUT = 300

# The Search API caps a query at 128 characters, so listing portals cannot be
# excluded with -site: operators in the query itself; they are filtered by host
# instead, together with the social/accommodation hosts the research contract
# already rejects.
EXTRA_UNTRUSTED_HOSTS = frozenset(
    {
        "booking.com",
        "expedia.com",
        "vrbo.com",
        "realtor.com",
        "jamesedition.com",
        "tripadvisor.com",
        "mexicosir.com",
    }
)
MAX_QUERY_CHARS = 128
# Evidence is bounded so one city cannot exhaust the synthesis output budget on
# an unusually deep search; news and policy queries run before the per-neighborhood
# ones, so trimming only ever drops the tail.
MAX_EVIDENCE_CHARS = 100_000
MAX_SOURCE_SUMMARY_CHARS = 700
# Only the searches that ask for news may produce news cards; a market report or
# a price index is evidence, not an article.
NEWS_QUERY_LABELS = frozenset({"news", "policy"})


class DeepSeekResearchError(RuntimeError):
    """Raised when the DeepSeek research pass cannot produce a packet."""


def _api_key(api_key: str | None = None) -> str:
    resolved = api_key or os.getenv("DEEPSEEK_API_KEY")
    if not resolved:
        raise DeepSeekResearchError("DEEPSEEK_API_KEY is required for DeepSeek research")
    return resolved


def _post(url: str, payload: Mapping[str, Any], *, timeout: int, api_key: str | None = None) -> dict[str, Any]:
    try:
        import requests
    except ImportError as exc:  # pragma: no cover - requests is a pipeline dependency
        raise DeepSeekResearchError("requests is required for DeepSeek research") from exc
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {_api_key(api_key)}", "Content-Type": "application/json"},
        json=dict(payload),
        timeout=timeout,
    )
    if response.status_code != 200:
        raise DeepSeekResearchError(
            f"DeepSeek {url.rsplit('/', 1)[-1]} failed: {response.status_code} {response.text[:300]}"
        )
    try:
        return response.json()
    except ValueError as exc:
        raise DeepSeekResearchError(f"DeepSeek {url} returned invalid JSON") from exc


def search(
    query: str,
    *,
    count: int = 10,
    need_content: bool = False,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    """Run one DeepSeek web search and return its result rows."""
    payload = _post(
        SEARCH_URL,
        {"query": query, "count": max(1, min(50, count)), "need_content": bool(need_content)},
        timeout=SEARCH_TIMEOUT,
        api_key=api_key,
    )
    rows = payload.get("results")
    return [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def fetch(url: str, *, api_key: str | None = None) -> dict[str, Any]:
    """Fetch one page as Markdown through the DeepSeek Fetch API."""
    payload = _post(FETCH_URL, {"url": url}, timeout=SEARCH_TIMEOUT, api_key=api_key)
    return {"title": _clean_text(payload.get("title")) or "", "content": str(payload.get("content") or "")}


def _deepseek_source_id(url: str) -> str:
    return f"deepseek:{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}"


def _trusted(result: Mapping[str, Any]) -> bool:
    url = str(result.get("url") or "")
    host = re.sub(r"^www\.", "", url.split("://", 1)[-1].split("/", 1)[0].lower())
    if not host:
        return False
    blocked = tuple(UNTRUSTED_HOSTS) + tuple(EXTRA_UNTRUSTED_HOSTS)
    return not (host in blocked or any(host.endswith("." + item) for item in blocked))


def _strip_accents(value: str) -> str:
    import unicodedata

    return "".join(
        char
        for char in unicodedata.normalize("NFD", value)
        if unicodedata.category(char) != "Mn"
    )


def _clean_title(title: Any, city_name: str) -> str:
    """Keep the headline, not the site name glued onto it.

    Search engines return whatever the page put in ``<title>``, which is often
    "Headline | Publisher" and occasionally an unrelated sidebar headline plus
    the publisher.  Prefer the segment that names the city, else the longest one.
    """
    text = _clean_text(title) or ""
    parts = [part.strip() for part in re.split(r"\s+[|·–—-]\s+", text) if part.strip()]
    if len(parts) <= 1:
        return text
    key = _strip_accents(city_name).casefold()
    city_parts = [part for part in parts if key and key in _strip_accents(part).casefold()]
    return max(city_parts or parts, key=len)


def _source_row(result: Mapping[str, Any], city_name: str = "") -> dict[str, Any] | None:
    """Map a search result onto the packet's source shape."""
    url = _clean_text(result.get("url"))
    if not url:
        return None
    row = _source_from_mapping(
        {
            "internal_id": _deepseek_source_id(url),
            "url": url,
            "title": _clean_title(result.get("title"), city_name),
            "publisher": result.get("site_name"),
            "published_at": result.get("date"),
            "relevance_note": result.get("summary") or result.get("snippet"),
            "source_type": "Research",
        }
    )
    if row is None:
        return None
    authority = result.get("authority")
    if isinstance(authority, int):
        row["authority"] = authority
    return row


def build_queries(
    city_name: str,
    neighborhoods: Iterable[str],
    *,
    year: int | None = None,
    news_days: int = DEFAULT_NEWS_DAYS,
) -> list[tuple[str, str]]:
    """Return (label, query) pairs covering market, supply, tourism, policy, news."""
    current_year = year or datetime.now(timezone.utc).year
    news_after = (datetime.now(timezone.utc) - timedelta(days=news_days)).date().isoformat()
    queries = [
        ("market", f'"{city_name}" real estate market prices {current_year}'),
        ("prices", f'"{city_name}" property prices per square meter {current_year}'),
        ("supply", f'"{city_name}" unsold units inventory {current_year}'),
        ("tourism", f'"{city_name}" hotel occupancy tourism {current_year}'),
        ("policy", f'"{city_name}" PDU zoning SEDETUS {current_year}'),
        ("news", f'"{city_name}" real estate news after:{news_after}'),
    ]
    for name in [str(n).strip() for n in neighborhoods if str(n).strip()][:MAX_NEIGHBORHOOD_QUERIES]:
        queries.append((f"neighborhood:{name}", f'"{name}" {city_name} property prices {current_year}'))
    for label, query in queries:
        if len(query) > MAX_QUERY_CHARS:
            raise DeepSeekResearchError(
                f"DeepSeek query for {label} is {len(query)} chars, over the {MAX_QUERY_CHARS} limit: {query}"
            )
    return queries


def collect_evidence(
    city_name: str,
    neighborhoods: Iterable[str] = (),
    *,
    news_days: int = DEFAULT_NEWS_DAYS,
    count: int = 8,
    api_key: str | None = None,
    year: int | None = None,
) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
    """Search every query, dedupe by URL, and return (sources, evidence, entries).

    ``entries`` keeps the query label next to each result so news can be taken
    from the searches that actually asked for news, rather than from whatever
    the synthesis chose to restate.
    """
    sources: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    blocks: list[str] = []
    evidence_chars = 0
    for label, query in build_queries(city_name, neighborhoods, year=year, news_days=news_days):
        for result in search(query, count=count, api_key=api_key):
            if not _trusted(result):
                continue
            row = _source_row(result, city_name)
            if row is None or row["public_url"] in seen:
                continue
            seen.add(row["public_url"])
            summary = _clean_text(result.get("summary") or result.get("snippet")) or ""
            block = "\n".join(
                part
                for part in (
                    f"[{row['internal_id']}] {row.get('title') or row['public_url']}",
                    f"URL: {row['public_url']}",
                    f"Publisher: {row.get('publisher') or 'unknown'} | Date: {row.get('published_at') or 'unknown'}",
                    f"Query: {label}",
                    summary[:MAX_SOURCE_SUMMARY_CHARS],
                )
                if part
            )
            if evidence_chars + len(block) > MAX_EVIDENCE_CHARS:
                continue
            evidence_chars += len(block)
            sources.append(row)
            entries.append({"label": label, "result": result, "source": row})
            blocks.append(block)
    return sources, "\n\n".join(blocks), entries


def _news_candidates(
    entries: Iterable[Mapping[str, Any]],
    *,
    reference_at: datetime,
    news_days: int,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Take recent news from the search rows themselves.

    The guide only renders a news card whose title, publisher, URL and date match
    a registered source exactly, so restating an article in prose can never pass.
    Building the rows from the search result keeps that identity intact, and
    marks the matching source row as News.
    """
    cutoff = reference_at - timedelta(days=_news_window_days(news_days))
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if str(entry.get("label") or "") not in NEWS_QUERY_LABELS:
            continue
        result = entry.get("result") or {}
        source = entry.get("source") or {}
        if not isinstance(result, Mapping) or not isinstance(source, Mapping):
            continue
        published = _parse_timestamp(source.get("published_at"))
        if published is None or not cutoff <= published <= reference_at:
            continue
        if not source.get("publisher") or not source.get("public_url"):
            continue
        if not _is_investor_news_candidate(
            {
                "title": source.get("title"),
                "publisher": source.get("publisher"),
                "summary": result.get("summary"),
                "relevance_note": result.get("summary") or result.get("snippet"),
            },
            # The row is typed News only once it passes; the filter rejects the
            # "Research" type that every search row carries.
            dict(source, source_type="News"),
        ):
            continue
        url = str(source["public_url"])
        if url in seen:
            continue
        seen.add(url)
        source["source_type"] = "News"
        candidates.append(
            {
                "title": source.get("title"),
                "publisher": source.get("publisher"),
                "url": url,
                "public_url": url,
                "internal_id": source.get("internal_id"),
                "published_at": published.isoformat().replace("+00:00", "Z"),
                "source_type": "News",
                "category": "Real estate" if str(entry.get("label")) == "policy" else "News",
                "relevance_note": _clean_text(result.get("summary") or result.get("snippet")) or "",
            }
        )
    return sorted(candidates, key=lambda row: row["published_at"], reverse=True)[:limit]


def build_synthesis_prompt(
    city_name: str,
    neighborhoods: Iterable[str],
    evidence: str,
    *,
    market_context: Mapping[str, Any] | None = None,
    news_days: int = DEFAULT_NEWS_DAYS,
    year: int | None = None,
) -> str:
    current_year = year or datetime.now(timezone.utc).year
    news_cutoff = (datetime.now(timezone.utc) - timedelta(days=news_days)).date().isoformat()
    neighborhood_list = ", ".join(str(n).strip() for n in neighborhoods if str(n).strip())
    context_json = json.dumps(dict(market_context or {}), ensure_ascii=False, sort_keys=True, default=str)
    return f"""
You are a senior real-estate market analyst writing a grounded city-market brief for
{city_name}, Quintana Roo, Mexico, as of {current_year}.

You are given search evidence below. Use only that evidence for facts, numbers,
dates and quotations. If the evidence does not support a point, leave it out and
put it in "gaps". Never invent a statistic, a source, a date or a legal claim.

Rules for numbers:
- Restate a figure with the qualifier its source uses. An asking price is not a
  sale price and is not appreciation.
- Keep the period the source states next to the figure.
- Do not merge two sources' figures into one comparison ("including ...").
- If two sources disagree, say so instead of averaging them.

Neighborhoods that matter to investors here: {neighborhood_list}
Write one entry per neighborhood only when the evidence adds something about it.
Do not add or rename neighborhoods; report anything outside the list in "gaps".

The structured MCP snapshot is quantitative context only. Do not replace its
values:
{context_json}

Every tailwind, headwind and neighborhood entry must carry source_urls taken
from the evidence. Recent news must be published on or after {news_cutoff}.

EVIDENCE:
{evidence}

Return a RAW JSON OBJECT only:
{{
  "market_state": "1-3 word posture",
  "market_thesis": "short current city-market thesis",
  "investment_position": "concise investor posture and next actions",
  "deep_market_context": "detailed market analysis",
  "regulatory_outlook": "planning, infrastructure, and regulatory analysis",
  "tailwinds": [{{"text": "city-market force", "source_urls": ["https://..."]}}],
  "headwinds": [{{"text": "city-market risk", "source_urls": ["https://..."]}}],
  "neighborhood_analysis": {{"Neighborhood": {{"text": "what changed and why it matters", "source_urls": ["https://..."]}}}},
  "recent_news": [{{"title": "headline", "publisher": "publisher", "url": "https://...", "published_at": "YYYY-MM-DD", "category": "Policy|Infrastructure|Economy|Tourism|Real estate|Construction", "relevance_note": "what changed and the investor implication", "source_type": "News|Official"}}],
  "sources": [{{"title": "source title", "publisher": "publisher", "url": "https://...", "published_at": "date", "source_type": "Research", "relevance_note": "why it matters"}}],
  "confidence": "High|Medium|Low",
  "gaps": ["claim that could not be verified"]
}}
""".strip()


def _synthesize(
    prompt: str,
    *,
    model: str,
    api_key: str | None = None,
    max_tokens: int = 16000,
    attempts: int = 3,
) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        payload = _post(
            CHAT_URL,
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                # Reasoning tokens are billed against max_tokens; the task here is
                # grounded extraction against supplied evidence, not open reasoning.
                "thinking": {"type": "disabled"},
                "temperature": 0.1,
                "max_tokens": max_tokens,
            },
            timeout=SYNTHESIS_TIMEOUT,
            api_key=api_key,
        )
        choices = payload.get("choices") or []
        choice = choices[0] if choices else {}
        message = (choice or {}).get("message") or {}
        content = message.get("content")
        if not content:
            last_error = DeepSeekResearchError(
                f"DeepSeek synthesis returned no content (finish_reason={choice.get('finish_reason')})"
            )
            continue
        if choice.get("finish_reason") == "length":
            last_error = DeepSeekResearchError(
                f"DeepSeek synthesis was truncated at {max_tokens} tokens"
            )
            continue
        try:
            return _parse_json_object(content)
        except GeminiResearchError:
            last_error = DeepSeekResearchError(
                f"DeepSeek synthesis returned invalid JSON ({len(content)} chars): {content[:200]!r}"
            )
    raise last_error or DeepSeekResearchError("DeepSeek synthesis failed")


def research_city_market(
    city_name: str,
    neighborhood_names: Iterable[str] | None = None,
    *,
    market_context: Mapping[str, Any] | None = None,
    api_key: str | None = None,
    model: str = DEFAULT_MODEL,
    news_days: int = DEFAULT_NEWS_DAYS,
    taxonomy_cache_path: Path | str = DEFAULT_TAXONOMY_CACHE,
    refresh_taxonomy: bool = False,
) -> dict[str, Any]:
    """Search, then synthesise, then normalize into the shared research packet."""
    neighborhoods = [str(name).strip() for name in neighborhood_names or () if str(name).strip()]
    if not neighborhoods:
        neighborhoods = [
            str(row.get("name"))
            for row in resolve_neighborhood_taxonomy(
                city_name,
                api_key=api_key,
                cache_path=taxonomy_cache_path,
                refresh=refresh_taxonomy,
            ).get("neighborhoods", [])
            if isinstance(row, Mapping) and row.get("name")
        ]
    sources, evidence, entries = collect_evidence(
        city_name,
        neighborhoods,
        news_days=news_days,
        api_key=api_key,
    )
    if not sources:
        raise DeepSeekResearchError(f"DeepSeek search returned no evidence for {city_name}")
    raw = _synthesize(
        build_synthesis_prompt(
            city_name,
            neighborhoods,
            evidence,
            market_context=market_context,
            news_days=news_days,
        ),
        model=model,
        api_key=api_key,
    )
    # Replace the model's restated headlines with the articles it actually found:
    # a news card has to match its source exactly to be renderable.
    news = _news_candidates(entries, reference_at=datetime.now(timezone.utc), news_days=news_days)
    if news:
        raw["recent_news"] = news
    return normalize_city_research(
        raw,
        city_name=city_name,
        model=model,
        grounding_sources=sources,
        news_days=news_days,
    )


def resolve_neighborhood_taxonomy(
    city_name: str,
    *,
    api_key: str | None = None,
    model: str = DEFAULT_MODEL,
    cache_path: Path | str = DEFAULT_TAXONOMY_CACHE,
    refresh: bool = False,
    write_cache: bool = True,
) -> dict[str, Any]:
    """Grounded version of the taxonomy call: search first, then answer."""
    if not refresh:
        cached = load_neighborhood_taxonomy(city_name, cache_path=cache_path)
        if cached is not None:
            return cached

    results = search(
        f'neighborhoods in "{city_name}" for property investors',
        count=6,
        need_content=True,
        api_key=api_key,
    )
    evidence = "\n\n".join(
        "\n".join(
            part
            for part in (
                f"URL: {row.get('url')}",
                f"Title: {row.get('title')}",
                f"Publisher: {row.get('site_name') or 'unknown'}",
                (str(row.get("content") or "") or _clean_text(row.get("summary")) or "")[:4000],
            )
            if part
        )
        for row in results
        if isinstance(row, Mapping) and _trusted(row)
    )
    prompt = f"""
You are a senior real-estate analyst who knows {city_name}, Quintana Roo, Mexico.
Using the sources below, list the neighborhoods, colonias and gated communities
that actually matter to a property investor in {city_name} today.

Only list places that exist in {city_name} itself — not in a neighbouring town —
and that at least one source discusses. Do not list portal categories or postal
zones. Give the 6 to 10 places a buyer or appraiser would compare against each
other, with one short line on what each one is and who buys there.

SOURCES:
{evidence}

Return a RAW JSON OBJECT only:
{{"neighborhoods": [{{"name": "Neighborhood", "role": "one short line"}}]}}
""".strip()
    neighborhoods = _normalize_taxonomy(_synthesize(prompt, model=model, api_key=api_key))
    if not neighborhoods:
        raise DeepSeekResearchError(f"DeepSeek returned no neighborhoods for {city_name}")
    entry = {
        "city": city_name,
        "version": "city-neighborhood-taxonomy.v1",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "model": f"deepseek:{model}",
        "neighborhoods": neighborhoods,
    }
    if write_cache:
        _write_taxonomy_cache(city_name, entry, cache_path=cache_path)
    return entry
