"""Evidence-bounded weekly landing pages for existing Wix City Guides."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata
from urllib.parse import quote, urlparse
from typing import Any, Mapping

from bs4 import BeautifulSoup
import requests
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
from .wix_update import Config

DEFAULT_CITY_GUIDES_COLLECTION_ID = "CityGuides"
CITY_GUIDE_FIELDS = {"title": "TEXT", "pageSlug": "TEXT", "cityGuideContent": "RICH_TEXT"}

# The Headless project's collection is the one the public site reads, and its
# fields are named differently: `slug`, `content` and `translation` instead of
# `pageSlug`, `cityGuideContent` and the Translation Manager. Both shapes are
# accepted so one writer serves either project, and the field names are never
# guessed: they are read off the collection's own schema.
FIELD_ALIASES = {
    "slug": ("slug", "pageSlug"),
    "content": ("content", "cityGuideContent"),
    "translation": ("translation",),
}
WIX_API_BASE = str(Config.WIX_API_BASE).rstrip("/")
GENERATOR_VERSION = "landing-page-v49-context-note"
# The cities whose guides the weekly job keeps current. Cancún joined when the
# catalogue gained a live inventory there (ten published developments): a city
# page with no guide is a city page whose research section is empty.
REQUIRED_CITIES = ("Akumal", "Bacalar", "Cozumel", "Puerto Aventuras", "Puerto Morelos",
                   "Tulum", "Riviera Maya", "Playa del Carmen", "Cancún")
CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "city_guide_cache"

# Wix Multilingual serves the /es city pages from `es` translation content on the
# same CityGuides item. The English item stays the primary locale; the Spanish
# variant is the two visible fields the city template renders.
SPANISH_LOCALE = "es"
# The Headless `CityGuides` collection keeps Spanish in `translation` on the same
# item, and that is the field the site reads (`cms.ts` → `GuideRow.contentEs`).
# The older Editor collection used Wix Multilingual *translation content* keyed
# by schema; writing it here left every /es guide English while the job reported
# success. Both shapes are supported: the schema path is used only when the
# collection has no `translation` field.
SPANISH_FIELDS = ("title", "cityGuideContent")
TRANSLATION_SCHEMA_PATH = "/translation-schema/v1/schemas/site"
TRANSLATION_CONTENT_PATH = "/translation-content/v1/contents"
TRANSLATION_BULK_PATH = "/translation-content/v1/bulk/contents/update-by-key"

# Provider errors worth a second attempt. A weekly run that loses one city to a
# gateway timeout leaves that city a week stale, so retry before giving up.
_TRANSIENT_ERROR_HINTS = (
    "timeout", "connection", "ratelimit", "rate_limit", "temporarily",
    "internalserver", "serviceunavailable", "overloaded", "502", "503", "504",
)


class WixCityGuideError(RuntimeError):
    """Generation or an existing-item update could not be verified."""


def _is_transient(exc: BaseException) -> bool:
    name = type(exc).__name__.casefold()
    message = str(exc).casefold()
    return any(hint in name or hint in message for hint in _TRANSIENT_ERROR_HINTS)


def _call_with_retry(writer, prompt: str, *, attempts: int = 3,
                     delays: tuple[float, ...] = (2.0, 8.0)):
    """Call the editorial writer, retrying transient provider failures."""
    last = None
    for attempt in range(attempts):
        try:
            return writer(prompt)
        except Exception as exc:  # noqa: BLE001 - classified below
            last = exc
            if attempt >= attempts - 1 or not _is_transient(exc):
                raise
            delay = delays[min(attempt, len(delays) - 1)]
            time.sleep(delay)
    raise last  # pragma: no cover - unreachable



def _plain_text(value):
    if not isinstance(value, str):
        return ""
    for _ in range(12):
        decoded = html.unescape(value)
        if decoded == value:
            break
        value = decoded
    else:
        raise WixCityGuideError("text contains excessively nested HTML entities")
    soup = BeautifulSoup(value, "html.parser")
    for tag in soup(["script", "style", "iframe", "object"]):
        tag.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


def _city_key(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")


def _parse_date(value):
    try:
        result = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return result.replace(tzinfo=result.tzinfo or timezone.utc).astimezone(timezone.utc)
    except ValueError:
        return None


def _format_news_date(value):
    parsed = _parse_date(value)
    return parsed.strftime("%d %b %Y").lstrip("0") if parsed else "date not provided"


def _registered_source_link(source):
    """Return link metadata only for a registered HTTPS source."""
    url = str(source.get("public_url") or "").strip()
    parsed = urlparse(url)
    publisher = _plain_text(source.get("publisher"))
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or any(char in url for char in '\r\n\t<>"') or not publisher
            or "vertexaisearch.cloud.google.com" in parsed.hostname.casefold()
            or any(marker in publisher.casefold() for marker in ("inferred", "unknown", "not provided"))):
        return {}
    date = _format_news_date(source.get("published_at")) if _parse_date(source.get("published_at")) else ""
    return {"url": url, "publisher": publisher, "published_at": date}


def _verified_news_items(research, *, limit=1000):
    """Validate news identity and recency, without rewriting supplied summaries."""
    register = {str(s.get("internal_id")): s for s in research.get("sources") or []
                if isinstance(s, Mapping) and s.get("internal_id")}
    reference = _parse_date(research.get("generated_at"))
    try:
        window = max(1, min(90, int(research.get("news_window_days") or 30)))
    except (TypeError, ValueError):
        window = 30
    candidates, identities = {}, set()
    for item in research.get("news") or []:
        if not isinstance(item, Mapping):
            continue
        ids = [str(item.get("internal_id") or ""), *map(str, item.get("source_ids") or [])]
        source = next((register[sid] for sid in ids if sid in register), None)
        if not source or str(source.get("source_type", "")).casefold() != "news":
            continue
        title = _plain_text(item.get("title"))
        publisher = _plain_text(item.get("publisher") or source.get("publisher"))
        url = str(item.get("public_url") or source.get("public_url") or "").strip()
        parsed = urlparse(url)
        date = _parse_date(item.get("published_at") or source.get("published_at"))
        if (not title or not publisher or title != _plain_text(source.get("title"))
                or url != str(source.get("public_url") or "").strip()
                or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or any(c in url for c in '\r\n\t<>"')
                or not reference or not date or date != _parse_date(source.get("published_at"))
                or not 0 <= (reference - date).total_seconds() <= window * 86400):
            continue
        identity = (title.casefold(), publisher.casefold(), date.date())
        if identity in identities:
            continue
        identities.add(identity)
        candidates.setdefault(url, {
            "id": str(source["internal_id"]), "title": title, "publisher": publisher,
            "url": url, "published_at": _format_news_date(date.isoformat()),
            "publication_date": date.date().isoformat(),
            "summary": _plain_text(item.get("investor_summary") or item.get("relevance_note")
                                   or source.get("relevance_note")),
        })
    return sorted(candidates.values(), key=lambda row: row["publication_date"], reverse=True)[:limit]


def _editorial_packet(city, research):
    if not _parse_date(research.get("generated_at")):
        raise WixCityGuideError("research generated_at must be a valid date")
    return {"city": city, "research": research,
            "eligible_news": _verified_news_items(research)}


# Reasoning counts against max_tokens: a large research packet used all 8,000
# tokens before writing any JSON. Leave room for both reasoning and the guide.
WRITER_MAX_TOKENS = 20_000


def _writer(prompt):
    from mcp_server import llm_chain
    instructions, _, evidence = prompt.partition("\nEVIDENCE:\n")
    # One bounded writing request with the complete research as context. A full
    # guide regularly outlives a 45s ceiling on a shared text provider, which
    # lost a city to APITimeoutError; allow an override.
    #
    # This used to name a single provider, so one exhausted balance skipped
    # every city in the same run. It now walks the shared chain: the first
    # account that can answer writes the guide.
    data, provider = llm_chain.chat(
        messages=[{"role": "system", "content": instructions},
                  {"role": "user", "content": evidence}],
        payload={"max_tokens": WRITER_MAX_TOKENS, "temperature": 0.5,
                 "response_format": {"type": "json_object"}},
        timeout=float(os.getenv("MCP_TEXT_TIMEOUT_SECONDS") or 240),
    )
    choice = (data.get("choices") or [{}])[0] or {}
    content = str((choice.get("message") or {}).get("content") or "")
    finish = choice.get("finish_reason")
    if finish != "stop":
        return None
    return content


WRITING_PROMPT = """Write a clear, natural landing page for people considering homes in this city.
Use the complete supplied research as context; choose the strongest local details, locations, property
types, services, planning and current reporting, then synthesize a cohesive article. Use a neutral editorial
voice, not sales copy. Organize it into 4-7 useful sections, each with at least two distinct, readable
paragraphs; split material at natural points rather than writing one or two large blocks. Do not pad with
repetition. The market_thesis, investment_position, deep_market_context, headwinds and tailwinds fields
contain researcher analysis: do not turn their interpretations into facts or advice. Attribute an
estimate or opinion as the city's research assessment when useful; omit forecasts, investment opportunities,
and expected price or rental outcomes. Do not use outside facts or invent causal effects. Give the page
natural flow and varied paragraph openings; avoid research-process language. Check claims against the full
research. Cite only supplied sources actually discussed, using their exact IDs.

Also write a short market-context note that sits under the article: one heading of under twelve words naming
the single most consequential thing changing in this market right now (a planning rule, a tax, a supply or
tourism turning point), then two paragraphs of at most sixty words each saying what changed and what a buyer
should therefore check. This is a briefing, not a summary of the article: it must carry the newest concrete
development in the research, be dated by the research rather than framed as durable truth, and contain no
advice beyond what to verify. Cite it with the same registered IDs.

Return JSON only with this shape:
{"sections":[{"heading":"Natural section heading","paragraphs":[{"text":"Editorial prose",
"source_ids":["registered ID"]}]}],
"context":{"heading":"Market context heading","paragraphs":[{"text":"Briefing prose",
"source_ids":["registered ID"]}]}}. Choose headings and length to fit this city's evidence; no
fixed word count or section count. Put no HTML, URLs, outer title or date in prose; code renders safe
links and appends the visible update date."""


def _generation_prompt(packet):
    return WRITING_PROMPT + "\nEVIDENCE:\n" + json.dumps(packet, ensure_ascii=False)


def _validate_editorial(raw, allowed, *, city=None):
    """Validate structure and explicit source IDs; never infer a citation."""
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict) or set(doc) - {"sections", "context"}:
            raise ValueError("root must contain only sections and context")
        if "sections" not in doc:
            raise ValueError("sections are required")
        if not isinstance(doc["sections"], list) or len(doc["sections"]) < 4:
            raise ValueError("landing page needs at least 4 useful sections")
        headings = set()
        for section in doc["sections"]:
            if not isinstance(section, dict) or set(section) != {"heading", "paragraphs"}:
                raise ValueError("section schema")
            heading = _plain_text(section["heading"])
            if not heading or _city_key(heading) in headings:
                raise ValueError("empty or duplicate heading")
            headings.add(_city_key(heading))
            section["heading"] = heading
            if not isinstance(section["paragraphs"], list) or len(section["paragraphs"]) < 2:
                raise ValueError("each section needs at least 2 distinct paragraphs")
            for paragraph in section["paragraphs"]:
                if not isinstance(paragraph, dict) or set(paragraph) != {"text", "source_ids"}:
                    raise ValueError("paragraph schema")
                text = _plain_text(paragraph["text"])
                if not text or not isinstance(paragraph["source_ids"], list):
                    raise ValueError("nonempty text and source_ids list required")
                if any(not isinstance(sid, str) or sid not in allowed for sid in paragraph["source_ids"]):
                    raise ValueError("unknown source ID")
                paragraph.update(text=text, source_ids=list(dict.fromkeys(paragraph["source_ids"])))
        # The market-context note is optional: an older cached document, or a
        # writer that omits it, must still produce a usable guide rather than
        # failing the city for the week. When present it is held to the same
        # citation rule as the sections above it.
        if "context" in doc:
            doc["context"] = _validate_context(doc["context"], allowed)
        return doc
    except (ValueError, TypeError, KeyError) as exc:
        raise WixCityGuideError(f"invalid editorial JSON: {exc}") from exc


def _validate_context(context, allowed):
    """Validate the market-context note: a heading and one or two short paragraphs."""
    if not isinstance(context, dict) or set(context) != {"heading", "paragraphs"}:
        raise ValueError("context schema")
    heading = _plain_text(context.get("heading"))
    if not heading:
        raise ValueError("context heading is required")
    paragraphs = context.get("paragraphs")
    if not isinstance(paragraphs, list) or not 1 <= len(paragraphs) <= 3:
        raise ValueError("context needs one to three paragraphs")
    clean = []
    for paragraph in paragraphs:
        if not isinstance(paragraph, dict) or set(paragraph) != {"text", "source_ids"}:
            raise ValueError("context paragraph schema")
        text = _plain_text(paragraph["text"])
        if not text:
            raise ValueError("empty context paragraph")
        ids = paragraph["source_ids"]
        if not isinstance(ids, list):
            raise ValueError("context paragraph source_ids list required")
        if any(not isinstance(sid, str) or sid not in allowed for sid in ids):
            raise ValueError("unknown source ID")
        clean.append({"text": text, "source_ids": list(dict.fromkeys(ids))})
    return {"heading": heading, "paragraphs": clean}


def build_city_guide_content(city, research, *, writer=None, cache_dir=None, diagnostics=None):
    city = _plain_text(city)
    # Accent- and case-insensitive: the research packet writes `Cancun`, the
    # tracked city and the page title write `Cancún`, and they are the same city.
    if not city or _city_key(city) != _city_key(_plain_text(research.get("city_name"))):
        raise WixCityGuideError("city name does not match the grounded research packet")
    if research.get("research_status") != "grounded":
        raise WixCityGuideError("City Guide requires a grounded weekly research packet")
    packet = _editorial_packet(city, research)
    allowed = {str(s["internal_id"]): _registered_source_link(s)
               for s in research.get("sources") or []
               if isinstance(s, Mapping) and s.get("internal_id")}
    allowed.update({s["id"]: s for s in packet["eligible_news"]})
    encoded = json.dumps(packet, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256((GENERATOR_VERSION + encoded).encode()).hexdigest()
    directory = Path(cache_dir) if cache_dir is not None else CACHE_DIR
    cache = directory / f"{digest}.json"
    doc = None
    generation = {"mode": "llm_authored", "eligible_news_count": len(packet["eligible_news"])}
    if cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            doc = _validate_editorial(json.dumps(cached["document"]), allowed)
            generation = cached["diagnostics"]
        except (OSError, ValueError, KeyError, TypeError, WixCityGuideError):
            pass
    if doc is None:
        try:
            raw = _call_with_retry(writer or _writer, _generation_prompt(packet))
            if raw is None:
                # A response cut off at the token limit returns None rather than
                # raising. One tighter retry recovers the city instead of
                # leaving it a week stale.
                raw = _call_with_retry(
                    writer or _writer,
                    _generation_prompt(packet) + "\nLENGTH CORRECTION:\n"
                    "The previous response was cut off before its JSON closed. Return the same "
                    "article again as one complete, valid JSON object, using four sections with "
                    "two paragraphs each and under 120 words per paragraph. Keep the same schema.",
                )
            if raw is None:
                raise WixCityGuideError("writer returned no complete JSON response")
            try:
                doc = _validate_editorial(raw, allowed)
            except WixCityGuideError as exc:
                message = str(exc).casefold()
                if "unknown source id" in message:
                    valid_ids = sorted(allowed)
                    raw = _call_with_retry(
                        writer or _writer,
                        _generation_prompt(packet) + "\nCITATION CORRECTION:\n"
                        "The first draft used a source ID that is not registered. Keep the prose, "
                        "remove invalid IDs, and use only these exact registered IDs when a supplied "
                        "source is discussed: " + json.dumps(valid_ids, ensure_ascii=False)
                        + "\nFIRST DRAFT:\n" + str(raw)
                    )
                    if raw is None:
                        raise WixCityGuideError("writer returned no complete citation correction")
                    try:
                        doc = _validate_editorial(raw, allowed)
                    except WixCityGuideError as still_invalid:
                        if "unknown source id" not in str(still_invalid).casefold():
                            raise
                        # The guided repair can reproduce the same unregistered
                        # ID, because it edits the first draft in place. One
                        # fresh draft from the same grounded packet is the
                        # recovery that worked by hand; it is allowed exactly
                        # once, after which strict validation stands.
                        raw = _call_with_retry(writer or _writer, _generation_prompt(packet))
                        if raw is None:
                            raise WixCityGuideError("writer returned no complete fresh draft")
                        doc = _validate_editorial(raw, allowed)
                elif ("at least 4 useful sections" in message
                      or "at least 2 distinct paragraphs" in message):
                    raw = _call_with_retry(
                        writer or _writer,
                        _generation_prompt(packet) + "\nSTRUCTURE CORRECTION:\n"
                        "Rewrite the draft as a real landing page with at least four distinct sections "
                        "and two useful paragraphs per section. Develop other supported city details in "
                        "the research; do not pad by repeating points. Keep the same JSON schema.\nFIRST DRAFT:\n"
                        + str(raw)
                    )
                    if raw is None:
                        raise WixCityGuideError("writer returned no complete structure correction")
                    doc = _validate_editorial(raw, allowed)
                elif ("schema" in message or "root must contain" in message
                      or "nonempty text" in message or "empty or duplicate heading" in message):
                    # The writer sometimes returns a paragraph as a string or
                    # adds a key. Resample with the exact shape instead of
                    # losing the city for the week.
                    raw = _call_with_retry(
                        writer or _writer,
                        _generation_prompt(packet) + "\nJSON REPAIR:\n"
                        "The first draft did not match the required JSON shape. Return the same "
                        "article, repaired, as JSON only with exactly this shape: "
                        '{"sections":[{"heading":"Natural section heading","paragraphs":'
                        '[{"text":"Editorial prose","source_ids":["registered ID"]}]}]}. '
                        "Every paragraph must be an object with exactly the keys text and "
                        "source_ids; source_ids is a list of registered IDs. Keep at least four "
                        "distinct sections and two paragraphs per section.\nFIRST DRAFT:\n" + str(raw)
                    )
                    if raw is None:
                        raise WixCityGuideError("writer returned no complete JSON repair")
                    doc = _validate_editorial(raw, allowed)
                else:
                    raise
        except Exception as exc:
            detail = str(exc) if isinstance(exc, WixCityGuideError) else type(exc).__name__
            raise WixCityGuideError(f"editorial generation failed; Wix item preserved: {detail}") from exc
        directory.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                             suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump({"document": doc, "diagnostics": generation}, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(cache)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
    if diagnostics is not None:
        diagnostics.update(generation)
    output, linked = ['<div class="strategix-city-guide">'], set()

    def render_paragraphs(paragraphs, *, share_links):
        """Render editorial paragraphs plus their citation links.

        `share_links` keeps the once-per-document rule for the article body: a
        source already cited above is not repeated. The context note renders
        with its own set, because it sits below the article and a reader
        arriving there should still see what it rests on.
        """
        rendered = []
        for paragraph in paragraphs:
            parts = [html.escape(paragraph["text"], quote=False)]
            for sid in paragraph["source_ids"]:
                source = allowed[sid]
                if not source.get("url") or sid in share_links:
                    continue
                share_links.add(sid)
                label = f"Source: {source['publisher']}"
                if source.get("published_at"):
                    label += f", {source['published_at']}"
                parts.append(f' <a href="{html.escape(source["url"], quote=True)}"><em>'
                             + html.escape(label, quote=False) + '</em></a>')
            rendered.append("<p>" + "".join(parts) + "</p>")
        return rendered

    paragraph_total = sum(len(section["paragraphs"]) for section in doc["sections"])
    paragraphs_rendered = 0
    for section in doc["sections"]:
        output.append(f"<h2>{html.escape(section['heading'], quote=False)}</h2>")
        for markup in render_paragraphs(section["paragraphs"], share_links=linked):
            output.append(markup)
            paragraphs_rendered += 1
            if paragraphs_rendered < paragraph_total:
                # The live Wix site resets all paragraph margins to zero.
                # Its existing rich-text content uses this spacer convention.
                output.append("<p>\u200b</p>")
    context = doc.get("context")
    if context:
        # The market-context note travels in the same rich-text field so the
        # Spanish translation of this item covers it without a second pipeline.
        # It is wrapped in its own element because the page code turns every
        # heading in this field into a chapter: without a wrapper the briefing
        # would appear as chapter eight of the guide. The page code extracts
        # this block first and sends it as its own attribute.
        output.append('<div class="strategix-guide-context">')
        output.append(f"<h4>{html.escape(context['heading'], quote=False)}</h4>")
        output.extend(render_paragraphs(context["paragraphs"], share_links=set()))
        output.append("</div>")
    output.append("<h3>" + _parse_date(research["generated_at"]).strftime("%-d %B %Y") + "</h3>")
    return "\n".join(output + ["</div>"])


# The page a city guide belongs to. The market pages are the routes the site
# serves the guide on, and they are not derived from the city name ("Cancún" is
# `/homes-for-sale-in-cancun`, "Puerto Morelos" is `puerto-morelos-real-estate`).
CITY_GUIDE_SLUGS = {
    "Akumal": "homes-for-sale-in-akumal",
    "Bacalar": "bacalar-real-estate",
    "Cancún": "homes-for-sale-in-cancun",
    "Cozumel": "homes-for-sale-in-cozumel",
    "Playa del Carmen": "homes-for-sale-in-playa-del-carmen",
    "Puerto Aventuras": "homes-for-sale-in-puerto-aventuras",
    "Puerto Morelos": "puerto-morelos-real-estate",
    "Riviera Maya": "riviera-maya-real-estate",
    "Tulum": "homes-for-sale-in-tulum",
}


def _display_city(city: str) -> str:
    """The city's own spelling: `Cancún`, not the research packet's `Cancun`."""
    key = _city_key(city)
    for name in CITY_GUIDE_SLUGS:
        if _city_key(name) == key:
            return name
    return str(city or "").strip()


def _existing_slug_for_city(city: str) -> str:
    """The page slug a city's guide belongs to."""
    key = _city_key(city)
    for name, slug in CITY_GUIDE_SLUGS.items():
        if _city_key(name) == key:
            return slug
    raise WixCityGuideError(f"no guide page is registered for {city}")


class WixCityGuideSync:
    """Write one city guide and verify content and identity.

    It used to refuse to create anything: the eight guides were seeded by hand
    and the weekly job only refreshed them. That made a new city a manual step
    forever — Cancún had a live inventory and no guide, so its market page had
    no research section. A city in `REQUIRED_CITIES` with grounded research and
    no item now gets one, named exactly as the others are, so the next weekly
    run finds and refreshes it like the rest.
    """

    def __init__(self, *, api_key=None, site_id=None, collection_id=None, session=None, api_base=None):
        self.api_key = api_key or Config.WIX_API_KEY
        # The project the public site reads. WIX_SITE_ID is the legacy Editor
        # project, whose guides nothing renders, so a weekly run written there
        # updated a page no visitor sees.
        self.site_id = site_id or getattr(Config, "WIX_CMS_SITE_ID", "") or Config.WIX_SITE_ID
        self.collection_id = collection_id or os.getenv("WIX_CITY_GUIDES_COLLECTION_ID") or DEFAULT_CITY_GUIDES_COLLECTION_ID
        self.api_base = str(api_base or WIX_API_BASE).rstrip("/")
        # Filled by _validate_schema from the collection itself.
        self._fields = {}
        self.session = session or requests.Session()
        if not self.api_key or not self.site_id:
            raise WixCityGuideError("Wix API key and site ID are required")
        self.headers = {"Authorization": self.api_key, "wix-site-id": self.site_id,
                        "Content-Type": "application/json"}

    def _request(self, method, path, **kwargs):
        try:
            response = self.session.request(method, f"{self.api_base}{path}", headers=self.headers,
                                            timeout=30, **kwargs)
        except requests.RequestException as exc:
            raise WixCityGuideError(f"Wix City Guides request failed ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            raise WixCityGuideError(f"Wix City Guides API returned HTTP {response.status_code}")
        try:
            return response.json() if response.content else {}
        except (TypeError, ValueError) as exc:
            raise WixCityGuideError("Wix City Guides returned an unreadable response") from exc

    def _validate_schema(self):
        collection = self._request("GET", f"/wix-data/v2/collections/{quote(self.collection_id, safe='')}").get("collection") or {}
        fields = {str(f.get("key") or ""): str(f.get("type") or "").upper()
                  for f in collection.get("fields") or [] if isinstance(f, Mapping)}
        if str(collection.get("id") or self.collection_id) != self.collection_id:
            raise WixCityGuideError("Wix returned a different collection than configured")
        if fields.get("title") != "TEXT":
            raise WixCityGuideError("Wix City Guides schema mismatch")
        # Which of the two known shapes this project uses. Read from the schema
        # rather than assumed, so the same writer serves the Headless project
        # (`slug`/`content`) and the older Editor one (`pageSlug`/
        # `cityGuideContent`) without writing into a field that does not exist.
        resolved = {}
        for role, candidates in FIELD_ALIASES.items():
            for name in candidates:
                if name in fields:
                    resolved[role] = name
                    break
        if "slug" not in resolved or "content" not in resolved:
            raise WixCityGuideError(
                "Wix City Guides needs a slug field and a content field; found "
                + ", ".join(sorted(fields))
            )
        if fields[resolved["content"]] not in {"RICH_TEXT", "TEXT"}:
            raise WixCityGuideError("Wix City Guides content field is not rich text")
        self._fields = resolved

    def _list_items(self):
        items = {}
        for offset in range(0, 2000, 100):
            batch = self._request("POST", "/wix-data/v2/items/query", json={
                "dataCollectionId": self.collection_id, "consistentRead": True,
                "query": {"paging": {"limit": 100, "offset": offset}},
                "publishPluginOptions": {"includeDraftItems": True}}).get("dataItems") or []
            items.update({str(i["id"]): i for i in batch if isinstance(i, dict) and i.get("id")})
            if len(batch) < 100:
                return list(items.values())
        raise WixCityGuideError("Wix City Guides collection exceeded the safe paging limit")

    def _match_items(self, city, items):
        key = _city_key(city)
        slug_field = (getattr(self, "_fields", None) or {}).get("slug", "pageSlug")
        return [i for i in items if key and f"-{key}-" in
                f"-{_city_key(str((i.get('data') or {}).get(slug_field) or ''))}-"]

    def sync(self, city, research, *, dry_run=False, spanish=False, translator=None):
        city = str(city or "").strip()
        self._validate_schema()
        matches = self._match_items(city, self._list_items())
        if len(matches) > 1:
            return {"city": city, "status": "ambiguous", "collection_id": self.collection_id,
                    "item_ids": [str(i.get("id")) for i in matches]}
        created = False
        if not matches:
            # Creation goes through exactly the same validation and write path as
            # an update; only the identity is new. Slug and title are the ones the
            # page already routes to, so the site finds the row without a change.
            display = _display_city(city)
            item = {"id": None, "data": {
                self._fields["slug"]: _existing_slug_for_city(city),
                "title": f"{display} — Homes for Sale",
                self._fields["content"]: "",
            }}
            created = True
        else:
            item = matches[0]
        item_id, current = str(item.get("id") or ""), item.get("data") or {}
        if not created and _city_key(current.get("title", "").replace("—", " ").replace("Homes for Sale", "")) \
                != _city_key(city):
            raise WixCityGuideError("existing guide title does not match the required city identity")
        diagnostics = {}
        content = build_city_guide_content(city, research, diagnostics=diagnostics)
        slug_field = self._fields["slug"]
        content_field = self._fields["content"]
        result = {"city": city, "item_id": item_id or None, "created": created,
                  "page_slug": current.get(slug_field),
                  "title": current.get("title"), "generator_version": GENERATOR_VERSION,
                  "generation_mode": "llm_authored_grounded",
                  "generation_diagnostics": diagnostics,
                  "collection_id": self.collection_id, "content_chars": len(content),
                  "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                  "source_generated_at": research.get("generated_at"),
                  "preview_html": content if dry_run else None}
        if current.get(content_field) == content:
            result.update(status="unchanged", verified=True)
            if spanish:
                # The English guide is current, but the Spanish variant may be
                # missing or left over from an earlier week; refresh it anyway.
                result["spanish"] = self._sync_spanish(
                    item_id, current.get("title"), content,
                    dry_run=dry_run, translator=translator, item_data=current,
                )
            return result
        if dry_run:
            result.update(status="planned_update", verified=False)
            if spanish:
                result["spanish"] = {"status": "planned", "locale": SPANISH_LOCALE,
                                     "fields": list(SPANISH_FIELDS)}
            return result
        data = {k: v for k, v in current.items() if not str(k).startswith("_")}
        data[content_field] = content
        if created:
            inserted = (self._request("POST", "/wix-data/v2/items", json={
                "dataCollectionId": self.collection_id,
                "dataItem": {"data": {k: v for k, v in data.items() if v not in (None, "")}},
            }).get("dataItem") or {})
            item_id = str(inserted.get("id") or "")
            if not item_id:
                raise WixCityGuideError("Wix did not return the id of the new city guide")
            data = {k: v for k, v in (inserted.get("data") or {}).items() if not str(k).startswith("_")}
            data[content_field] = content
            self._request("PUT", f"/wix-data/v2/items/{quote(item_id, safe='')}",
                          json={"dataCollectionId": self.collection_id, "dataItem": {"data": data}})
            result["item_id"] = item_id
        path = f"/wix-data/v2/items/{quote(item_id, safe='')}"
        self._request("PUT", path, json={"dataCollectionId": self.collection_id, "dataItem": {"data": data}})
        saved = (self._request("GET", path, params={"dataCollectionId": self.collection_id,
                 "consistentRead": "true"}).get("dataItem") or {}).get("data") or {}
        if saved.get(content_field) != content:
            raise WixCityGuideError("Wix City Guide content did not match the written version")
        if any(saved.get(k) != current.get(k) for k in ("title", slug_field)):
            raise WixCityGuideError("Wix City Guide identity fields changed during content update")
        if any(saved.get(k) != v for k, v in data.items() if k != content_field):
            raise WixCityGuideError("Wix City Guide other fields changed during content update")
        result.update(status="updated", verified=True, publish_status=saved.get("_publishStatus"))
        if spanish:
            result["spanish"] = self._sync_spanish(
                item_id, current.get("title"), content,
                dry_run=False, translator=translator, item_data=saved,
            )
        return result

    # ── Spanish variant ───────────────────────────────────────────────────

    def _translation_schema_id(self):
        """Return the Translation Manager schema GUID for the City Guides."""
        if getattr(self, "_schema_id", None):
            return self._schema_id
        payload = self._request("GET", TRANSLATION_SCHEMA_PATH,
                                params={"entityType": self.collection_id, "paging.limit": 50})
        schemas = [s for s in payload.get("schemas") or []
                   if (s.get("key") or {}).get("entityType") == self.collection_id]
        site_scoped = [s for s in schemas if (s.get("key") or {}).get("scope") == "SITE"]
        for schema in site_scoped + schemas:
            if str(schema.get("id") or "").strip():
                self._schema_id = str(schema["id"])
                return self._schema_id
        raise WixCityGuideError(
            "the City Guides collection is not in the Wix Translation Manager; "
            "add it under CMS > Manage translations before syncing Spanish"
        )

    def _spanish_content(self, item_id):
        payload = self._request("POST", f"{TRANSLATION_CONTENT_PATH}/query", json={
            "query": {
                "filter": {"schemaId": self._translation_schema_id(),
                           "entityId": item_id, "locale": SPANISH_LOCALE},
                "cursorPaging": {"limit": 1},
            },
        })
        contents = payload.get("contents") or []
        return contents[0] if contents else None

    def _write_spanish(self, item_id, fields):
        """Write published `es` translation content for one City Guides item."""
        entries = {key: {"textValue": value, "published": True}
                   for key, value in fields.items() if isinstance(value, str) and value.strip()}
        if not entries:
            raise WixCityGuideError("no translatable Spanish fields were produced")
        content = {"schemaId": self._translation_schema_id(), "entityId": item_id,
                   "locale": SPANISH_LOCALE, "fields": entries}
        if self._spanish_content(item_id) is None:
            self._request("POST", TRANSLATION_CONTENT_PATH, json={"content": content})
        else:
            self._request("POST", TRANSLATION_BULK_PATH,
                          json={"contents": [{"content": content}]})
        stored = self._spanish_content(item_id) or {}
        saved = stored.get("fields") or {}
        missing = [key for key in entries if not (saved.get(key) or {}).get("textValue")]
        if missing:
            raise WixCityGuideError(
                "Wix did not store the Spanish city guide for: " + ", ".join(sorted(missing))
            )
        return stored

    def _translate_spanish(self, title, content, translator):
        """Translate the visible guide fields while preserving their markup."""
        from .city_brochure_localization import translate_html_fields

        if translator is None:
            from functools import partial
            from .city_research_gemini import translate_text_batch_to_spanish
            # Rewritten in a Mexican writer's voice, not translated literally.
            translator = partial(translate_text_batch_to_spanish, localize=True)
        translated = translate_html_fields(
            {"title": title or "", "cityGuideContent": content or ""},
            translator,
        )
        return {key: translated.get(key, "") for key in SPANISH_FIELDS}

    def _sync_spanish(self, item_id, title, content, *, dry_run=False, translator=None,
                      item_data=None):
        """Refresh the Spanish copy of one city guide.

        Returns a status block rather than raising: the English guide is already
        written and verified by this point, so a translation failure must be
        reported without discarding that result.

        Two storage shapes, chosen from the collection's schema:

        - `translation` on the item (the Headless collection). The site reads this
          field, so this is the path that makes /es pages Spanish.
        - Wix Multilingual *translation content* keyed by schema (the older Editor
          collection). Kept for a schema without `translation`.
        """
        if dry_run:
            return {"status": "planned", "locale": SPANISH_LOCALE,
                    "fields": list(SPANISH_FIELDS)}
        try:
            fields = self._translate_spanish(title, content, translator)
        except Exception as exc:  # noqa: BLE001 - reported on the city result
            return {"status": "failed", "locale": SPANISH_LOCALE,
                    "error": f"{type(exc).__name__}: {exc}"}
        if not all(str(fields.get(key) or "").strip() for key in SPANISH_FIELDS):
            return {"status": "failed", "locale": SPANISH_LOCALE,
                    "error": "translation returned empty Spanish fields"}
        if self._fields.get("translation"):
            try:
                return self._write_spanish_field(item_id, fields, item_data=item_data)
            except WixCityGuideError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported on the city result
                return {"status": "failed", "locale": SPANISH_LOCALE,
                        "error": f"{type(exc).__name__}: {exc}"}
        return self._write_spanish_content(item_id, fields)

    def _write_spanish_field(self, item_id, fields, *, item_data=None):
        """Write the guide's Spanish into the item's own `translation` field."""
        spanish = str(fields.get("cityGuideContent") or "").strip()
        if not spanish:
            raise WixCityGuideError("no translatable Spanish guide body was produced")
        path = f"/wix-data/v2/items/{quote(item_id, safe='')}"
        current = item_data
        if current is None:
            current = (self._request("GET", path, params={
                "dataCollectionId": self.collection_id, "consistentRead": "true",
            }).get("dataItem") or {}).get("data") or {}
        if str(current.get("translation") or "") == spanish:
            return {"status": "unchanged", "locale": SPANISH_LOCALE,
                    "publish_status": current.get("_publishStatus"),
                    "field": "translation", "chars": len(spanish)}
        data = {k: v for k, v in current.items() if not str(k).startswith("_")}
        data["translation"] = spanish
        # The Spanish title is the guide's own title translated; the collection
        # carries one title per item, so it is kept as the identity it is and
        # only the body is localised here.
        self._request("PUT", path, json={
            "dataCollectionId": self.collection_id, "dataItem": {"data": data},
        })
        saved = (self._request("GET", path, params={
            "dataCollectionId": self.collection_id, "consistentRead": "true",
        }).get("dataItem") or {}).get("data") or {}
        if str(saved.get("translation") or "") != spanish:
            raise WixCityGuideError("Wix did not store the Spanish city guide body")
        if any(saved.get(k) != current.get(k) for k in ("title", "slug", "content")):
            raise WixCityGuideError("Wix City Guide identity fields changed during the Spanish update")
        return {"status": "updated", "locale": SPANISH_LOCALE,
                "publish_status": saved.get("_publishStatus"),
                "field": "translation", "chars": len(spanish)}

    def _write_spanish_content(self, item_id, fields):
        """Write Wix Multilingual translation content (Editor collection shape)."""
        entries = {key: {"textValue": value, "published": True}
                   for key, value in fields.items() if isinstance(value, str) and value.strip()}
        if not entries:
            raise WixCityGuideError("no translatable Spanish fields were produced")
        content = {"schemaId": self._translation_schema_id(), "entityId": item_id,
                   "locale": SPANISH_LOCALE, "fields": entries}
        existing = self._spanish_content(item_id)
        if existing is not None:
            current = existing.get("fields") or {}
            if all((current.get(key) or {}).get("textValue") == fields.get(key)
                   for key in SPANISH_FIELDS):
                return {"status": "unchanged", "locale": SPANISH_LOCALE,
                        "publish_status": existing.get("publishStatus"),
                        "field": "translation-content", "fields": sorted(fields)}
        if existing is None:
            self._request("POST", TRANSLATION_CONTENT_PATH, json={"content": content})
        else:
            self._request("POST", TRANSLATION_BULK_PATH,
                          json={"contents": [{"content": content}]})
        stored = self._spanish_content(item_id) or {}
        saved = stored.get("fields") or {}
        missing = [key for key in entries if not (saved.get(key) or {}).get("textValue")]
        if missing:
            raise WixCityGuideError(
                "Wix did not store the Spanish city guide for: " + ", ".join(sorted(missing))
            )
        return {"status": "updated", "locale": SPANISH_LOCALE,
                "publish_status": stored.get("publishStatus"),
                "field": "translation-content", "content_id": stored.get("id"),
                "fields": sorted(fields)}


def sync_existing_city_guide(city, research, *, dry_run=False, collection_id=None,
                             spanish=False, translator=None):
    return WixCityGuideSync(collection_id=collection_id).sync(
        city, research, dry_run=dry_run, spanish=spanish, translator=translator,
    )


def publish_site(*, api_key=None, site_id=None, session=None, api_base=None) -> dict:
    """Publish the Wix site so CMS and translation changes reach the live pages.

    Wix serves dynamic pages from the published site snapshot, so a City Guide
    or Spanish translation written to the CMS is not visible on the live page
    until the site is published. This publishes everything pending, including
    unrelated editor work — only call it when that is intended.
    """
    resolved_key = api_key or Config.WIX_API_KEY
    resolved_site = site_id or Config.WIX_SITE_ID
    if not resolved_key or not resolved_site:
        raise WixCityGuideError("Wix API key and site ID are required to publish the site")
    client = session or requests.Session()
    try:
        response = client.request(
            "POST", f"{str(api_base or WIX_API_BASE).rstrip('/')}/site-publisher/v1/site/publish",
            headers={"Authorization": resolved_key, "wix-site-id": resolved_site,
                     "Content-Type": "application/json"},
            timeout=120,
        )
    except requests.RequestException as exc:
        raise WixCityGuideError(f"Wix site publish failed ({type(exc).__name__})") from exc
    if response.status_code >= 400:
        raise WixCityGuideError(f"Wix site publish returned HTTP {response.status_code}")
    return {"status": "published", "site_id": resolved_site}
