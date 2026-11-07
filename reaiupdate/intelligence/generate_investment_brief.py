import os
import json
import argparse
import time
import re
import unicodedata
import requests
import tempfile
import mimetypes
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

# --- Dependency Check ---
try:
    from dotenv import load_dotenv
    load_dotenv()
    from google import genai
    from google.genai import types
    from bs4 import BeautifulSoup 
except ImportError as e:
    print(f"❌ Missing libraries: {e}")
    print("Please run: pip install qdrant-client google-genai python-dotenv requests beautifulsoup4")
    exit(1)

# MCP's source-facts-only analysis path imports this module for listing-type
# helpers but does not access Qdrant. Keep Qdrant optional at import time so a
# Webflow completion job can still produce its conservative brief; the
# standalone Qdrant-backed CLI reports a clear error if that client is absent.
try:
    from qdrant_client import QdrantClient
    from qdrant_client.http import models
    _QDRANT_IMPORT_ERROR = None
except ImportError as exc:
    QdrantClient = None
    models = None
    _QDRANT_IMPORT_ERROR = exc

# Gemini is deliberately kept here instead of routing this workflow through a
# generic chat provider: Google Search grounding is part of the old brief's
# due-diligence behavior.
_gemini_client = None

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# High-risk claims need primary evidence. Market commentary can still use
# reputable secondary research, but allegations about a developer, HOA, debt,
# legal disputes, or resident access must not be promoted from reviews or
# search snippets into facts.
OFFICIAL_SOURCE_TYPES = frozenset({
    "official_primary", "government", "court", "hoa", "property_manager",
    "developer", "regulatory", "official_project",
})
RESEARCH_SOURCE_TYPES = OFFICIAL_SOURCE_TYPES | {"reputable_secondary"}
UNTRUSTED_SOURCE_HOSTS = frozenset({
    "reddit.com", "facebook.com", "instagram.com", "x.com", "twitter.com",
    "yelp.com", "tripadvisor.com", "airbnb.com", "google.com",
})
_ADVERSE_CLAIM_RE = re.compile(
    r"\b(?:mismanagement|mismanaged|hostile control|significant debts?|"
    r"accumulating debts?|locked out|lockout|denied access|maintenance\s+"
    r"(?:issue|failure|problem)s?|hoa\s+(?:issue|problem|concern|complaint|"
    r"dispute|debt|lockout|control)s?|homeowners association\s+(?:issue|"
    r"problem|concern|complaint|dispute|debt|lockout|control)s?|"
    r"toxic operational|administrative dispute|capital calls?|fraud|scam|"
    r"lawsuits?|litigation|legal dispute|embezzlement|misconduct|poor management)\b",
    re.IGNORECASE,
)
_FALSE_DEVELOPER_TRACK_RECORD_RE = re.compile(
    r"(?:\b(?:unverified|unknown|unproven)\s+developer\b[^.]{0,140}"
    r"\b(?:no|zero|without|none)\s+(?:completed\s+)?projects?\b|"
    r"\b(?:developer|track record)\b[^.]{0,140}\b(?:no|zero|without|none)\s+"
    r"(?:completed\s+)?projects?\b)",
    re.IGNORECASE,
)
_FALSE_REPRESENTATIVE_INVENTORY_RE = re.compile(
    r"(?:\b(?:limited|scarce|small)\s+(?:project\s+)?inventory\b|"
    r"\bonly\s+(?:two|2|a couple of)\s+(?:available\s+)?units?\b|"
    r"\b(?:two|2)\s+units?\s+(?:available|remaining)\b)",
    re.IGNORECASE,
)
_UNVERIFIED_ADVERSE_CLAIM_COPY = (
    "No official primary source verified a management, HOA, debt, or legal "
    "allegation; confirm building records before underwriting operational risk."
)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_SEARCH_MODEL = os.getenv(
    "MCP_GEMINI_SEARCH_MODEL",
    os.getenv("GEMINI_SEARCH_MODEL", "gemini-2.5-flash"),
)
# Gemini 2.5 Flash is a thinking model and thinking tokens share the output
# budget. A 1600-token cap let reasoning consume almost everything, so the
# JSON answer was cut mid-string ("Unterminated string"). Keep thinking ON and
# give the model room for reasoning + the full evidence object.
GEMINI_SEARCH_MAX_OUTPUT_TOKENS = int(
    os.getenv("MCP_GEMINI_SEARCH_MAX_OUTPUT_TOKENS", "8192")
)
DEEPSEEK_BRIEF_MAX_TOKENS = int(os.getenv("MCP_BRIEF_MAX_TOKENS", "5000"))
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"

# --- GLOBAL VISUAL STYLE ---
STANDARD_CARD_STYLE = (
    "font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; "
    "font-size: 16px; "
    "line-height: 1.6; "
    "color: #2d3748; "
    "background-color: #ffffff; "
    "padding: 25px; "
    "border-radius: 8px; "
    "border: 1px solid #e2e8f0; "
    "width: 100%; "
    "max-width: none; "
    "box-sizing: border-box; "
    "margin-bottom: 2em;"
)

# --- Clients ---
def get_qdrant_client():
    if QdrantClient is None:
        raise RuntimeError(
            f"qdrant-client is required for the standalone investment-brief CLI: "
            f"{_QDRANT_IMPORT_ERROR}"
        )
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set in .env file.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def get_gemini_client():
    global _gemini_client
    if _gemini_client is None:
        if not GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY not found in .env file.")
        _gemini_client = genai.Client(api_key=GEMINI_API_KEY)
    return _gemini_client


def _json_object_is_valid(value: str | None) -> bool:
    """Check the model's JSON envelope before returning it to a caller."""
    text = re.sub(r"^```json\s*|^```\s*|```$", "", str(value or "").strip(), flags=re.I | re.M)
    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        return False
    try:
        return isinstance(json.loads(match.group(0)), dict)
    except (TypeError, ValueError):
        return False


def _parse_json_loose(raw_text: str | None) -> dict:
    """Best-effort parse of a model JSON answer.

    Gemini Search grounding sometimes returns JSON that is *almost* valid: a
    markdown fence, a trailing comma, a literal newline inside a string, or a
    short prose preamble. ``json.loads`` rejects all of those, which used to
    discard the entire evidence pass. Repair the common shapes before giving
    up, and let the caller retry the model when nothing parses.
    """
    text = str(raw_text or "").strip()
    if not text:
        return {}
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text).strip()

    candidates: list[str] = []
    for open_char, close_char in (("{", "}"), ("[", "]")):
        start, end = text.find(open_char), text.rfind(close_char)
        if start != -1 and end > start:
            candidates.append(text[start:end + 1])
    candidates.append(text)

    for candidate in candidates:
        for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                value = json.loads(attempt, strict=False)
            except (TypeError, ValueError):
                continue
            if isinstance(value, list):
                value = value[0] if value else {}
            if isinstance(value, dict):
                return value
    return {}


def call_deepseek_text(prompt: str, max_tokens: int = 5000,
                       json_mode: bool = False) -> str:
    """Write through the MCP text route, never through the Search model."""
    try:
        from mcp_server import config as mcp_config
        from mcp_server import extractor as mcp_extractor

        if not mcp_config.TEXT_API_KEY:
            logger.warning("MCP text API key is not configured.")
            return ""
        for attempt in range(2):
            budget = int(max_tokens) * (2 ** attempt)
            content, finish = mcp_extractor.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=mcp_config.TEXT_MODEL_ACTUAL,
                max_tokens=budget,
                response_format={"type": "json_object"} if json_mode else None,
                timeout=240,
                api_key=mcp_config.TEXT_API_KEY,
                base_url=mcp_config.TEXT_BASE_URL,
                extra_body=(
                    {"thinking": {"type": "disabled"}}
                    if mcp_config.TEXT_DISABLE_THINKING else None
                ),
            )
            content = content.strip() if content else ""
            if content and finish != "length" and (
                not json_mode or _json_object_is_valid(content)
            ):
                return content
            if attempt == 0 and (finish == "length" or (json_mode and content)):
                logger.warning(
                    "Retrying investment writer response (finish=%s, json_valid=%s, tokens=%s)",
                    finish, _json_object_is_valid(content) if json_mode else None,
                    budget * 2,
                )
                continue
            return content
        return ""
    except ImportError:
        # The legacy standalone script does not import the MCP package. Keep
        # it on the same Entrim route instead of silently falling back to
        # OpenRouter.
        entrim_key = os.getenv("ENTRIM_API_KEY")
        if not entrim_key:
            logger.warning("Entrim text API key is not configured.")
            return ""
        try:
            from openai import OpenAI
            client = OpenAI(
                api_key=entrim_key,
                base_url=os.getenv("ENTRIM_BASE_URL", "https://api.entrim.ai/v1"),
            )
            for attempt in range(2):
                budget = int(max_tokens) * (2 ** attempt)
                completion = client.chat.completions.create(
                    model=os.getenv("MCP_TEXT_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=budget,
                    temperature=0.1,
                    response_format={"type": "json_object"} if json_mode else None,
                    timeout=240,
                    extra_body={"thinking": {"type": "disabled"}},
                )
                content = (completion.choices[0].message.content or "").strip()
                finish = completion.choices[0].finish_reason
                if content and finish != "length" and (
                    not json_mode or _json_object_is_valid(content)
                ):
                    return content
                if attempt == 0 and (finish == "length" or (json_mode and content)):
                    continue
                return content
            return ""
        except Exception as exc:
            logger.error("Entrim text API error: %s", exc)
            return ""
    except Exception as exc:
        logger.error("MCP text API error: %s", exc)
        return ""


def _response_value(value: Any, key: str) -> Any:
    """Read SDK objects and test doubles with the same small adapter."""
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _canonical_url(url: Any) -> str:
    """Normalize a source URL enough to compare it with grounding metadata."""
    if not url:
        return ""
    try:
        parsed = urlsplit(str(url).strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return ""
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = parsed.path.rstrip("/") or "/"
        return urlunsplit((parsed.scheme.lower(), netloc, path, parsed.query, ""))
    except (TypeError, ValueError):
        return ""


def _is_official_source_url(url: str, source_type: str) -> bool:
    """Reject obvious review/social hosts before accepting an official claim."""
    parsed = urlsplit(url)
    host = parsed.netloc.lower().removeprefix("www.")
    if host in UNTRUSTED_SOURCE_HOSTS or any(
        host.endswith("." + blocked) for blocked in UNTRUSTED_SOURCE_HOSTS
    ):
        return False
    if source_type in {"government", "court", "regulatory"}:
        return host in {"gov", "gob.mx", "gov.mx"} or \
            host.endswith((".gov", ".gob.mx", ".gov.mx")) or \
            ".gov." in host
    return True


def _grounding_urls(response: Any) -> set[str]:
    """Collect URLs actually returned by Gemini's Google Search grounding."""
    roots = [response]
    candidates = _response_value(response, "candidates") or []
    if not isinstance(candidates, (list, tuple)):
        candidates = [candidates]
    roots.extend(candidates)

    urls: set[str] = set()
    for root in roots:
        metadata = (
            _response_value(root, "grounding_metadata")
            or _response_value(root, "groundingMetadata")
        )
        if not metadata:
            continue
        chunks = (
            _response_value(metadata, "grounding_chunks")
            or _response_value(metadata, "groundingChunks")
            or []
        )
        for chunk in chunks:
            web = _response_value(chunk, "web") or _response_value(chunk, "source")
            url = _response_value(web, "uri") or _response_value(web, "url")
            canonical = _canonical_url(url)
            if canonical:
                urls.add(canonical)
    return urls


def _source_records(payload: dict | None) -> list[dict]:
    """Return the model's optional source register without trusting its labels."""
    if not isinstance(payload, dict):
        return []
    records = payload.get("research_sources") or payload.get("sources") or []
    if not isinstance(records, list):
        return []
    return [record for record in records if isinstance(record, dict)]


_GROUNDING_REDIRECT_CACHE: dict[str, str] = {}


def _resolve_grounding_redirect(url: str) -> str:
    """Follow Google's grounding redirect to the real publisher URL.

    Gemini Search grounding cites opaque
    ``vertexaisearch.cloud.google.com/grounding-api-redirect/...`` links.
    They are genuine evidence, but the host belongs to Google, so the
    untrusted/official host checks would reject every source. Resolve the
    redirect once per URL (cached) and validate the publisher URL instead.
    Returns "" when the redirect cannot be resolved.
    """
    if not url:
        return ""
    parsed = urlsplit(url)
    host = parsed.netloc.lower()
    is_redirect = ("grounding-api-redirect" in parsed.path
                   or host.endswith(".google.com"))
    if not is_redirect:
        return url
    if url in _GROUNDING_REDIRECT_CACHE:
        return _GROUNDING_REDIRECT_CACHE[url]
    resolved = ""
    try:
        response = requests.get(
            url, timeout=6, allow_redirects=True, stream=True,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resolved = response.url or ""
        response.close()
    except Exception as exc:
        logger.debug("Could not resolve grounding redirect %.80s: %s", url, exc)
    _GROUNDING_REDIRECT_CACHE[url] = resolved
    return resolved


def _grounded_sources(records: list[dict], grounding_urls: set[str]) -> list[dict]:
    """Keep source-register entries backed by actual Search grounding."""
    verified = []
    for record in records:
        source_type = str(record.get("source_type") or "").strip().lower()
        url = _canonical_url(record.get("url"))
        if source_type not in RESEARCH_SOURCE_TYPES or not url:
            continue
        if not grounding_urls:
            continue
        if not any(
            url == grounded or urlsplit(url).netloc == urlsplit(grounded).netloc
            and urlsplit(url).path == urlsplit(grounded).path
            for grounded in grounding_urls
        ):
            continue
        # Validate the real publisher, not Google's redirect host.
        resolved = _resolve_grounding_redirect(url)
        check_url = _canonical_url(resolved) or url
        if not _is_official_source_url(check_url, source_type):
            continue
        verified.append({
            "url": resolved or record.get("url"),
            "source_type": source_type,
            "supports": record.get("supports") or record.get("claim") or "",
        })
    return verified


def _official_sources(records: list[dict], grounding_urls: set[str], *, adverse: bool = False) -> list[dict]:
    """Keep only grounded official sources, optionally for adverse claims."""
    verified = [
        record for record in _grounded_sources(records, grounding_urls)
        if record["source_type"] in OFFICIAL_SOURCE_TYPES
    ]
    if not adverse:
        return verified
    return [
        record for record in verified
        if _ADVERSE_CLAIM_RE.search(record.get("supports") or "")
    ]


def _has_adverse_claim(text: str) -> bool:
    return bool(_ADVERSE_CLAIM_RE.search(text or ""))


def _adverse_claim_phrases(text: str) -> set[str]:
    return {
        re.sub(r"\s+", " ", match.group(0).lower()).strip()
        for match in _ADVERSE_CLAIM_RE.finditer(text or "")
    }


def _adverse_claim_is_supported(text: str, official_sources: list[dict]) -> bool:
    """Require one source to describe every adverse phrase in the element."""
    phrases = _adverse_claim_phrases(text)
    if not phrases:
        return True
    for source in official_sources:
        support = str(source.get("supports") or "").lower()
        if phrases.issubset(_adverse_claim_phrases(support)):
            return True
    return False


def _sanitize_unverified_adverse_claims(html: str, official_sources: list[dict]) -> tuple[str, bool]:
    """Replace unsupported allegations while preserving the rest of the brief."""
    if not html or not _has_adverse_claim(html):
        return html, False

    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for element in soup.find_all(["p", "li"]):
        target = element
        if element.name == "li":
            # Preserve the labelled panel inside a template <li>; rewriting the
            # outer list item would delete the section label.
            panel = element.find("div")
            if panel is not None and not panel.find(["p", "li", "div"]):
                target = panel
        text = target.get_text(" ", strip=True)
        if _has_adverse_claim(text) and not _adverse_claim_is_supported(
                text, official_sources):
            candidates.append(target)

    # The template's Strength/Risk cells are divs rather than list elements.
    for element in soup.find_all("div"):
        if element.find(["p", "li", "div"]):
            continue
        label = element.find("strong", recursive=False)
        text = element.get_text(" ", strip=True)
        if label and "risk" in label.get_text(" ", strip=True).lower() \
                and _has_adverse_claim(text) \
                and not _adverse_claim_is_supported(text, official_sources):
            candidates.append(element)

    changed = False
    for element in candidates:
        label = element.find("strong", recursive=False)
        label_text = label.get_text(" ", strip=True) if label else ""
        element.clear()
        if label_text:
            strong = soup.new_tag("strong")
            strong.string = label_text
            element.append(strong)
            element.append(" " + _UNVERIFIED_ADVERSE_CLAIM_COPY)
        else:
            element.string = _UNVERIFIED_ADVERSE_CLAIM_COPY
        changed = True
    return str(soup), changed


def _source_facts_from_description(description: str, development_name: str) -> dict:
    """Recover identity facts when an older payload lacks new fields."""
    if not description:
        return {}
    try:
        from mcp_server.extract_info import extract_document_facts
        return extract_document_facts(description, development_name)
    except ImportError:
        return {}


def _usable_developer_name(value: object) -> str | None:
    name = str(value or "").strip()
    if not name or name.casefold() in {"unknown", "unknown developer", "n/a", "none", "null"}:
        return None
    return name


def _project_name(value: object) -> str:
    """Return a display name for a project entry from payload, PDF or Search.

    Search models occasionally return objects ({"name": ...}) instead of
    strings. Normalize here so later ", ".join(...) calls cannot fail.
    """
    if isinstance(value, dict):
        for key in ("name", "project", "project_name", "title"):
            name = str(value.get(key) or "").strip()
            if name:
                return name
        return ""
    return str(value or "").strip()


def _project_names(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    return [name for name in (_project_name(item) for item in values) if name]


def _set_rewritten_element(soup, element, replacement: str) -> None:
    label = element.find("strong", recursive=False)
    label_text = label.get_text(" ", strip=True) if label else ""
    element.clear()
    if label_text:
        strong = soup.new_tag("strong")
        strong.string = label_text
        element.append(strong)
        element.append(" " + replacement)
    else:
        element.string = replacement


def _sanitize_contradictory_source_claims(
    html: str,
    developer_profile: dict,
    source_description: str,
    total_units: int | None,
    representative_typologies: bool,
) -> tuple[str, bool]:
    """Prevent generated copy from contradicting source facts.

    The writer receives one synthetic row per priced bedroom type. Those rows
    are not availability counts, and source materials naming a developer and
    reporting its track record must not become an "unknown/no projects" claim.
    """
    if not html:
        return html, False

    developer_name = str(developer_profile.get("name") or "").strip()
    known_name = developer_name and "unknown" not in developer_name.casefold()
    completed_projects = _project_names(
        developer_profile.get("completed_projects") or []
    )
    reports_prior_projects = bool(
        re.search(
            r"\b(?:fifth|5th|\d+\s*[ºo])\s+project\b",
            source_description or "", re.IGNORECASE,
        )
    )
    has_track_record_fact = bool(known_name and (completed_projects or reports_prior_projects))
    has_inventory_fact = bool(total_units and representative_typologies)
    if not has_track_record_fact and not has_inventory_fact:
        return html, False

    if completed_projects:
        track_record_copy = (
            f"Project materials identify {developer_name} as the developer and "
            f"list completed projects including {', '.join(completed_projects[:4])}. "
            "Independent verification of the reported track record remains advisable."
        )
    else:
        track_record_copy = (
            f"Project materials identify {developer_name} as the developer and "
            "describe this as its fifth project. Independent verification of the "
            "reported track record remains advisable."
        )
    inventory_copy = None
    if has_inventory_fact:
        inventory_copy = (
            f"The project comprises {int(total_units)} total units. Current pricing "
            "data covers bedroom types, not the number of available units, so it "
            "must not be interpreted as a scarcity signal."
        )

    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for element in soup.find_all(["p", "li", "div"]):
        if element.name == "div" and element.find(["p", "li", "div"]):
            continue
        text = element.get_text(" ", strip=True)
        replacement = None
        if has_track_record_fact and _FALSE_DEVELOPER_TRACK_RECORD_RE.search(text):
            replacement = track_record_copy
        elif has_inventory_fact and _FALSE_REPRESENTATIVE_INVENTORY_RE.search(text):
            replacement = inventory_copy
        if replacement:
            _set_rewritten_element(soup, element, replacement)
            changed = True
    return str(soup), changed


def call_llm_gemini_with_reasoning(prompt: str) -> str:
    """Call the small Gemini Search model for a standalone search request."""
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY not found in .env file.")

    client = get_gemini_client()
    tool_config = [types.Tool(google_search=types.GoogleSearch())]
    generate_config = types.GenerateContentConfig(
        tools=tool_config,
        temperature=0.1,
        response_mime_type="text/plain",
    )

    try:
        response = client.models.generate_content(
            model=GEMINI_SEARCH_MODEL,
            contents=prompt,
            config=generate_config,
        )
        return response.text if response.text else "Error: No text returned."
    except Exception as e:
        logger.error(f"Gemini API Error: {e}")
        return ""


def _search_investment_evidence(dev_name: str, city: str, listing_type: str,
                                location: str, price: str,
                                developer_context: str) -> dict:
    """Run one compact Gemini Search pass and return grounded evidence only."""
    empty = {
        "data": {},
        "sources": [],
        "official_sources": [],
        "grounding_urls": set(),
    }
    if not GEMINI_API_KEY:
        logger.warning("Skipping investment Search pass: missing GEMINI_API_KEY.")
        return empty

    prompt = f"""Use Google Search to gather compact, source-backed evidence for one real-estate investment brief.

PROPERTY: {dev_name}
CITY: {city}
LISTING TYPE: {listing_type}
ZONE: {location}
PRICE: {price}
DEVELOPER CONTEXT: {developer_context}

Search only these topics:
1. The exact project's official developer, plus the named developer's official
   portfolio or government/project records for any source-reported completed
   projects. Also check construction/delivery, HOA, property-manager, court,
   or regulatory records for the exact project.
2. Dated reputable market and rental-demand context for this city and zone.

Rules:
- Return facts, not a finished article and not HTML.
- Identify the project by its exact name, city, and zone. A similarly named
  development, or one with a different unit count or unit mix, is a different
  project: do not use its developer, track record, or pricing as evidence.
- When DEVELOPER CONTEXT names a developer, keep that name unless an official
  source for this exact project contradicts it. Never substitute the developer
  of another project because its name looks similar.
- An adverse claim about management, HOA, debt, maintenance, access, fraud, misconduct, or legal disputes requires a direct official primary source for this exact project.
- Reviews, forums, Reddit, social media, blogs, snippets, anonymous posts, and other projects are not evidence for adverse claims.
- Include only URLs actually returned by Google Search and state the exact fact each supports.
- If a source-reported track record cannot be independently verified, say that
  verification was unavailable; do not turn that gap into "no completed projects."
- Keep each text field below 80 words and return ONLY valid JSON.

JSON schema:
{{
  "developer_name": "Exact verified name or Unknown",
  "developer_summary": "Officially supported capability/track-record fact or No official source verified.",
  "years_of_experience": 0,
  "completed_projects": [],
  "market_context": "Short dated market fact or unavailable",
  "rental_context": "Short dated rental-demand fact or unavailable",
  "sources": [{{
    "url": "Direct URL returned by Google Search",
    "source_type": "official_primary|government|court|hoa|property_manager|developer|regulatory|official_project|reputable_secondary",
    "supports": "Exact fact supported by this source"
  }}]
}}
"""

    def _run_search(search_prompt: str):
        result = get_gemini_client().models.generate_content(
            model=GEMINI_SEARCH_MODEL,
            contents=search_prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.0,
                # Thinking stays ON — the brief relies on it. The budget must
                # therefore cover the reasoning tokens AND the JSON answer
                # (~2.5k chars); 1600 cut the answer mid-string.
                max_output_tokens=GEMINI_SEARCH_MAX_OUTPUT_TOKENS,
                # Gemini Search tool calls do not reliably support JSON
                # response mode. The prompt still requires JSON; parse and
                # validate the returned text below instead of failing the
                # evidence pass with HTTP 400.
                response_mime_type="text/plain",
            ),
        )
        return result, (result.text or "")

    try:
        response, raw_text = _run_search(prompt)
        data = _parse_json_loose(raw_text)
        if not data:
            logger.warning(
                "Investment Search pass returned unparseable JSON (%d chars): "
                "%.400s — retrying once with strict formatting.",
                len(raw_text.strip()), raw_text.strip(),
            )
            strict_prompt = prompt + (
                "\n\nCRITICAL: Your previous answer was not valid JSON. Return ONE "
                "compact JSON object on a single line. Escape every newline as \\n, "
                "use double quotes only, no trailing commas, no markdown fences, "
                "and no commentary before or after the object."
            )
            response, raw_text = _run_search(strict_prompt)
            data = _parse_json_loose(raw_text)
        if not data:
            logger.warning("Investment Search pass JSON still invalid; "
                           "discarding this evidence pass.")
        grounding_urls = _grounding_urls(response)
        sources = _grounded_sources(_source_records(data), grounding_urls)
        official_sources = [
            source for source in sources
            if source["source_type"] in OFFICIAL_SOURCE_TYPES
        ]
        return {
            "data": data,
            "sources": sources,
            "official_sources": official_sources,
            "grounding_urls": grounding_urls,
        }
    except Exception as exc:
        logger.warning("Investment Search pass failed: %s", exc)
        return empty

# --- Visual Cortex Helper ---
def _clean_and_validate_html(html_string: str | None, context_name: str, apply_wrapper: bool = False) -> str:
    if not html_string or not html_string.strip():
        logger.warning(f"Received empty content for '{context_name}'.")
        return ""
    
    try:
        html_string = re.sub(r"^```html", "", html_string, flags=re.MULTILINE)
        html_string = re.sub(r"^```", "", html_string, flags=re.MULTILINE)
        html_string = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html_string)
        
        # 👇 ADD THIS LINE: Strip Gemini Google Search citations (e.g. [1], [6, 8, 9])
        html_string = re.sub(r'\s*\[\d+(?:,\s*\d+)*\]', '', html_string)
        
        soup = BeautifulSoup(html_string, 'html.parser')

        if context_name == "Investment Thesis":
            # Webflow caps rich-text paragraphs at 66ch. Keep the thesis copy
            # aligned with the wider Analyst Verdict card instead.
            for paragraph in soup.select(".report-container p"):
                style = (paragraph.get("style") or "").strip()
                if style and not style.endswith(";"):
                    style += ";"
                paragraph["style"] = f"{style} width: 100%; max-width: none;"

        clean_html = str(soup.prettify())
        
        if apply_wrapper:
            return f'<div style="{STANDARD_CARD_STYLE}">{clean_html}</div>'
            
        return clean_html

    except Exception as e:
        logger.error(f"Error cleaning HTML for '{context_name}': {e}")
        if apply_wrapper:
             return f'<div style="{STANDARD_CARD_STYLE}">{html_string}</div>'
        return html_string
# --- Developer Analysis Helpers (local text + Entrim DeepSeek) ---

def analyze_developer_from_url(doc_url: str) -> Dict[str, Any]:
    """
    Extracts a developer profile with the MCP text route.

    ``doc_url`` may also be a local MCP PDF path. The new pipeline keeps
    crawled source documents on disk, extracts their text locally, and sends
    only that text to Entrim's configured DeepSeek model.
    """
    if not doc_url:
        return {}
    
    logger.info(f"   > 🕵️ Analyzing Developer Doc: {doc_url}")
    
    temp_path = None
    try:
        source_path = str(doc_url)
        if not Path(source_path).is_file():
            # 1. Download a remote document to a temporary file.
            headers = {'User-Agent': 'Mozilla/5.0'}
            resp = requests.get(doc_url, headers=headers, timeout=20)
            if resp.status_code != 200:
                logger.warning(f"     ❌ Download Failed: Status {resp.status_code}")
                return {}

            content_type = resp.headers.get('content-type', '').split(';')[0]
            extension = mimetypes.guess_extension(content_type) or ".pdf"
            with tempfile.NamedTemporaryFile(delete=False, suffix=extension) as tmp:
                tmp.write(resp.content)
                temp_path = tmp.name
            source_path = temp_path

        # 2. Prefer the free text layer. MCP's Qwen OCR path has already
        # produced a text file for image-only source documents when needed.
        path = Path(source_path)
        if path.suffix.lower() == ".txt":
            document_text = path.read_text(errors="ignore")
        else:
            try:
                from mcp_server.extractor import extract_text_fitz
                document_text = extract_text_fitz(path)
            except ImportError:
                import fitz
                document = fitz.open(str(path))
                document_text = "\n".join(page.get_text("text") for page in document)
                document.close()

        if not document_text or not document_text.strip():
            logger.warning("     ⚠️ Developer document has no readable text.")
            return {}

        prompt = f"""Analyze this Real Estate Developer portfolio/CV text.
Extract the following strictly as a JSON object:
{{
    "name": "The exact name of the developer group",
    "reputation_summary": "A summary of their capability, mentioning specific regions (e.g. Tulum, CDMX) and specialties (e.g. Infrastructure, Hotels).",
    "years_of_experience": Integer (Calculate based on the earliest date found in the document vs today),
    "completed_projects": ["List", "of", "specific", "completed", "project", "names", "or", "contracts", "found", "in", "text"]
}}

Use only the supplied document text. Do not infer reputation or add facts from memory.

DOCUMENT TEXT:
{document_text[:12000]}
"""

        raw = call_deepseek_text(prompt, max_tokens=2400, json_mode=True)
        if not raw:
            return {}
        data = json.loads(raw.replace("```json", "").replace("```", "").strip())
        return data if isinstance(data, dict) else {}

    except Exception as e:
        logger.error(f"     ❌ Developer Doc Error: {e}")
        return {}
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def research_developer_background(dev_name: str, city: str, project_name: str) -> Dict[str, Any]:
    """
    Explicit standalone Google Search helper for developer background.

    Reputation claims are discarded unless the response includes a directly
    grounded official/primary source. Reviews, forums, social posts, snippets,
    and ungrounded model memory are not evidence for this section.

    The main brief does not call this separately; it uses the single combined
    ``_search_investment_evidence`` pass instead.
    """
    if not GEMINI_API_KEY:
        logger.warning("⚠️ Skipping Developer Research: Missing GEMINI_API_KEY.")
        return {}

    # Force the SDK to use GEMINI_API_KEY rather than an unrelated GOOGLE_API_KEY.
    os.environ.pop("GOOGLE_API_KEY", None)

    # 1. Clean and Detect "Unknown" Status
    clean_name = str(dev_name).strip()
    unknown_triggers = ["n/a", "unknown", "tbd", "pending", "null", "none", "consultar", "contact us"]
    
    is_unknown = (not clean_name) or \
                 (clean_name.lower() in unknown_triggers) or \
                 ("condo" in clean_name.lower())

    # 2. Construct context
    if is_unknown:
        logger.info(f"   > 🕵️ Developer is Unknown/N/A. Searching for creator of '{project_name}'...")
        query_context = f"official site or government record: real estate developer of project '{project_name}' in {city}"
    else:
        logger.info(f"   > 🕵️ Vetting known developer: '{clean_name}'")
        query_context = f"official site or government record: real estate developer '{clean_name}' track record {city} completed projects"

    logger.info(f"   > 🌐 Google Search Query: {query_context}")
    client = get_gemini_client()
    tool_config = [types.Tool(google_search=types.GoogleSearch())]

    prompt = f"""Perform a Google Search for: "{query_context}"

GOAL: Identify the Real Estate Developer behind "{project_name}" in {city}.

INSTRUCTIONS:
1. Identify the company name (e.g., "Origina", "Menesse").
2. Summarize only capability or track-record facts supported by an official
   primary source: the developer's official site, a government/court/regulatory
   record, or an official project/HOA/property-manager record.
3. Do not use reviews, Reddit, forums, social media, anonymous posts, search
   snippets, or claims about another project. Do not state allegations about
   fraud, mismanagement, debt, HOA disputes, lawsuits, or resident access
   unless the exact project and claim appear in an official primary source.
4. Return ONLY a valid JSON object. Do not add markdown formatting or explanations.

JSON SCHEMA:
{{
    "name": "The Developer Name (or 'Unknown')",
    "reputation_summary": "Brief source-backed track record summary, or 'No official source verified.'",
    "years_of_experience": Integer,
    "completed_projects": ["List", "of", "project", "names"],
    "sources": [{{
        "url": "Direct URL returned by Google Search",
        "source_type": "official_primary|government|court|hoa|property_manager|developer|regulatory|official_project",
        "supports": "Short fact supported by this exact source"
    }}]
}}
"""
    
    try:
        response = client.models.generate_content(
            model=GEMINI_SEARCH_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=tool_config,
                temperature=0.0,
            ),
        )

        if response.text:
            raw_text = response.text
            clean_text = raw_text.replace("```json", "").replace("```", "").strip()
            try:
                data = json.loads(clean_text)
                if isinstance(data, list):
                    data = data[0] if data else {}
                grounded_sources = _official_sources(
                    _source_records(data), _grounding_urls(response),
                )
                data["sources"] = grounded_sources
                if not grounded_sources:
                    data["reputation_summary"] = "No official source verified."
                    data["years_of_experience"] = 0
                    data["completed_projects"] = []
                    if is_unknown:
                        data["name"] = "Unknown"
                if data.get("name") and data.get("name") != "Unknown":
                    logger.info(f"   > ✅ Search Success. Found Developer: {data['name']}")
                else:
                    logger.info("   > ⚠️ Search yielded no specific developer name.")
                return data
            except json.JSONDecodeError:
                logger.error(f"   > ❌ Failed to parse JSON from search result: {clean_text[:100]}...")

    except Exception as e:
        logger.error(f"   > ❌ Gemini Search Error: {e}")

    return {
        "name": clean_name if not is_unknown else "Unknown",
        "reputation_summary": "No official source verified.",
        "years_of_experience": 0,
        "completed_projects": [],
        "sources": [],
    }

# --- Standard Helper Functions ---

def get_usd_mxn_rate(file_path="data/exchange_rate.json") -> float:
    try:
        if not os.path.exists(file_path):
            return 20.0
        with open(file_path, 'r') as f:
            data = json.load(f)
            rate = data.get("rates", {}).get("MXN")
            if rate:
                return float(rate)
        return 20.0
    except Exception:
        return 20.0


def calculate_valuation_metrics(payload: Dict[str, Any]) -> Dict[str, Any]:
    mxn_to_usd = get_usd_mxn_rate() # Defaults to 20.0 if file missing
    unit_prices = payload.get('unit_prices', [])
    
    calculated_pps_values = []
    
    if unit_prices and isinstance(unit_prices, list):
        for unit in unit_prices:
            # 1. Exclude explicitly sold/reserved legacy records. Pricing
            # references from MCP intentionally have no availability status.
            status = str(unit.get('availability', '')).lower()
            if 'sold' in status or 'reserved' in status:
                continue

            # 2. Extract Price
            pricing_opts = unit.get('pricing_options', [])
            if not pricing_opts or not isinstance(pricing_opts, list):
                continue
            
            raw_price = pricing_opts[0].get('price')
            if raw_price is None:
                continue
                
            try:
                price_usd = float(raw_price)
                # Handle Currency
                currency = unit.get('currency', 'USD')
                if currency == 'MXN':
                    price_usd = price_usd / mxn_to_usd
            except (ValueError, TypeError):
                continue

            # 3. Extract Area (The Logic Fix)
            area_m2 = 0.0
            raw_m2 = unit.get('total_m2')
            raw_sqft = unit.get('total_sqft')

            try:
                if raw_m2 is not None and float(raw_m2) > 0:
                    area_m2 = float(raw_m2)
                elif raw_sqft is not None and float(raw_sqft) > 0:
                    # Fallback: Convert SqFt to M2
                    area_m2 = float(raw_sqft) * 0.092903
            except (ValueError, TypeError):
                continue

            # 4. Calculate PPS
            if price_usd > 0 and area_m2 > 0:
                pps = price_usd / area_m2
                calculated_pps_values.append(pps)

    # 5. Aggregate Results
    if not calculated_pps_values:
        # Fallback to listing level summary if units fail
        return {
            "pps_m2_display": "Contact for Data", 
            "pps_m2_avg": 0,
            "pps_m2_min": 0
        }

    avg_pps = sum(calculated_pps_values) / len(calculated_pps_values)
    min_pps = min(calculated_pps_values) # Entry level efficiency
    
    return {
        "pps_m2_display": f"${avg_pps:,.0f} USD/m²", # Use Average for the display
        "pps_m2_avg": round(avg_pps, 2),
        "pps_m2_min": round(min_pps, 2)
    }

def format_price(payload: Dict[str, Any]) -> str:
    if payload.get('price_usd_range_display'):
        return payload.get('price_usd_range_display')
    p_min = payload.get('price_usd_min')
    if p_min:
        return f"${float(p_min):,.0f} USD"
    return "Price on Request"

def parse_inventory_data(payload: Dict[str, Any]) -> str:
    unit_prices = payload.get('unit_prices') or []
    if not isinstance(unit_prices, list):
        unit_prices = []
    lines = []

    total_units = payload.get("total_units")
    try:
        total_units = int(total_units) if total_units is not None else None
        if total_units is not None and total_units <= 0:
            total_units = None
    except (TypeError, ValueError):
        total_units = None

    representative_typologies = any(
        isinstance(unit, dict) and unit.get("_representative_typology")
        for unit in unit_prices
    )

    if total_units is not None:
        source = str(payload.get("total_units_source") or "").strip()
        source_text = f' (source: "{source}")' if source else ""
        lines.append(f"Project Inventory: {total_units} total units{source_text}.")

    sold_global = payload.get('sold_percentage')
    if sold_global is not None:
        lines.append(f"Project Status: {sold_global}% Sold.")

    if unit_prices:
        if representative_typologies:
            has_price_sqm = any(
                isinstance(unit, dict)
                and unit.get("_pricing_source") == "price_per_sqm"
                for unit in unit_prices
            )
            lines.append(
                (
                    "Bedroom types with current price-per-square-meter data "
                    if has_price_sqm
                    else "Representative bedroom type used for price calculation "
                ) + "(not a count of available units):"
            )
            for unit in unit_prices:
                if not isinstance(unit, dict):
                    continue
                bedrooms = unit.get("bedrooms")
                label = f"{bedrooms} Bed" if bedrooms is not None else "Unit type"
                size = unit.get("total_m2")
                size_text = f"; reference size {size}m2" if size else ""
                lines.append(f"- {label}{size_text}")
            return "\n".join(lines)

        # Unit-level availability was part of the retired price-list flow.
        # Ignore unmarked rows rather than presenting stale data as current.

    inv_data = payload.get('inventory_analysis_summary', [])
    if isinstance(inv_data, str) and inv_data.strip():
        lines.append(f"Source project description: {inv_data.strip()}")
    # Do not turn legacy unit-level inventory snapshots into current facts.
    # The MCP contract now exposes total units and priced bedroom types only.

    return "\n".join(lines) if lines else "Detailed inventory data unavailable."




# --- Core Logic ---
def detect_listing_type(payload: Dict[str, Any]) -> str:
    """
    Resolve the listing subtype without treating missing data as presale.

    MCP records store the canonical type under development.status, while older
    Qdrant records use the flat listing_type key. Prefer explicit typed fields
    and keep presale ahead of resale (the word "presale" contains "resale").
    """
    payload = payload if isinstance(payload, dict) else {}
    development = payload.get("development")
    development = development if isinstance(development, dict) else {}
    structured = payload.get("structured")
    structured = structured if isinstance(structured, dict) else {}
    candidates = (
        payload.get("listing_type"),
        development.get("listing_type"),
        structured.get("listing_type"),
        payload.get("status"),
        development.get("status"),
        structured.get("status"),
    )

    has_generic_development_type = False
    for candidate in candidates:
        raw_type = str(candidate or "").strip().casefold()
        if not raw_type:
            continue
        if re.search(r"\b(?:pre[\s-]?sale|pre[\s-]?venta|preventa|off[\s-]?plan)\b", raw_type):
            return "PRESALE"
        if re.search(r"\b(?:re[\s-]?sale|reventa|second[\s-]?hand|pre[\s-]?owned)\b", raw_type):
            return "RESALE"
        if raw_type in {"development", "new development", "new build", "new construction"}:
            has_generic_development_type = True

    tags = payload.get("tags")
    if isinstance(tags, list):
        tag_text = " ".join(str(tag or "") for tag in tags).casefold()
        if re.search(r"\b(?:pre[\s-]?sale|pre[\s-]?venta|preventa)\b", tag_text):
            return "PRESALE"
        if re.search(r"\b(?:re[\s-]?sale|reventa)\b", tag_text):
            return "RESALE"
    return "DEVELOPMENT" if has_generic_development_type else "UNKNOWN"

def _city_key(value: object) -> str:
    """Accent- and punctuation-insensitive city key (Cancún == Cancun)."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def load_city_research(city: str, data_dir: Path | None = None) -> dict:
    """Read existing city research with its date, source register and gaps."""
    slug = re.sub(r"[^a-z0-9]+", "-", _city_key(city).replace(" ", "-")).strip("-")
    root = data_dir or Path(__file__).resolve().parents[1] / "data"
    path = root / f"{slug}_city_research.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if _city_key(data.get("city_name")) != _city_key(city):
            return {}
        keys = ("city_name", "generated_at", "market_state", "market_thesis",
                "deep_market_context", "investment_position", "neighborhood_analysis",
                "tailwinds", "headwinds", "gaps", "sources")
        return {"local_research_file": str(path),
                **{key: data[key] for key in keys if key in data}}
    except (OSError, ValueError, TypeError):
        return {}


_UNBACKED_RETURN_DISCLAIMER = (
    "Return underwriting requires verified rent, occupancy, and operating "
    "costs; no numeric return is established."
)


_LEADING_CONNECTOR_RE = re.compile(
    r"^(However|But|Yet|Still|Moreover|Furthermore|That said|Even so)\s*,\s*",
    re.IGNORECASE,
)


def _drop_leading_connector(text: str) -> str:
    """Remove a conjunction left dangling by the sentence before it."""
    match = _LEADING_CONNECTOR_RE.match(text)
    if not match:
        return text
    remainder = text[match.end():]
    return remainder[:1].upper() + remainder[1:] if remainder else text


def _panel_label_and_body(element) -> tuple[str, str]:
    """Split a panel's preserved <strong> label from the text it introduces."""
    label = element.find("strong", recursive=False)
    label_text = label.get_text(" ", strip=True) if label else ""
    text = element.get_text(" ", strip=True)
    if label_text and text.startswith(label_text):
        text = text[len(label_text):].strip()
    return label_text, text


def _sanitize_unbacked_returns(markup: str, metrics: list[dict]) -> str:
    """Remove numeric return claims unsupported by quoted listing metrics.

    Only the offending sentences are replaced. Dropping the whole panel also
    discarded the qualitative argument around an unsupported figure, which
    turned every investment section into the same disclaimer.
    """
    soup = BeautifulSoup(markup, "html.parser")
    supported = " ".join(str(m.get("value", "")) for m in metrics
                         if isinstance(m, dict) and m.get("source_quote"))
    # The memo template nests a labelled panel inside an <li>:

    #     <li><span>emoji</span><div><strong>Financial Logic</strong>…</div></li>

    # Replacing the outer <li> would delete the label and make the required
    # section disappear. Process only the deepest block so _set_rewritten_element
    # can preserve its own <strong> label.
    for element in soup.find_all(["p", "li", "div"]):
        if element.name != "p" and element.find(["p", "li", "div"]):
            continue
        _label, text = _panel_label_and_body(element)
        if not re.search(r"\b(yields?|roi|returns?|appreciation|occupanc(?:y|ies))\b",
                         text, re.I):
            continue
        percentages = re.findall(r"\d+(?:\.\d+)?\s*%", text)
        unsupported = [value for value in percentages if value not in supported]
        if unsupported:
            sentences = re.split(r"(?<=[.!?])\s+", text)
            kept = [sentence for sentence in sentences
                    if not any(value in sentence for value in unsupported)]
            replacement = " ".join(kept).strip()
            if replacement and kept[:1] != sentences[:1]:
                # The surviving sentence opened by referring back to the
                # removed claim ("However, these are market-wide figures").
                replacement = _drop_leading_connector(replacement)
            _set_rewritten_element(soup, element,
                                   replacement or _UNBACKED_RETURN_DISCLAIMER)
        elif (re.search(r"\bappreciation\b", text, re.I)
              and not re.search(r"\b(?:no|not|without|unverified|unproven)\b[^.!?]{0,50}\bappreciation\b", text, re.I)
              and not re.search(r"\bappreciation\b[^.!?]{0,50}\b(?:no|not|without|unverified|unproven)\b", text, re.I)):
            cleaned = re.sub(
                r"[^.!?]*\bappreciation\b[^.!?]*[.!?]?",
                "Property-specific appreciation is unverified. ",
                text, flags=re.IGNORECASE,
            )
            # The removed clause may have started immediately after a period.
            cleaned = re.sub(r"(?<=[.!?])(?=[A-Z])", " ", cleaned).strip()
            _set_rewritten_element(soup, element, cleaned)
    return str(soup)


def _finalize_asset_language(markup: str, entry_basis: str) -> str:
    """Render entry arithmetic and remove unverified inventory-superiority wording.

    This writer has no matched inventory dataset. Preserve the asset argument
    and its styling rather than replacing whole panels with disclaimers.
    """
    soup = BeautifulSoup(markup, "html.parser")
    for item in soup.find_all("li"):
        label = item.find("strong")
        if label and label.get_text(" ", strip=True).casefold() == "entry basis:":
            item.clear()
            item.append(label)
            item.append(" " + entry_basis)
    for node in list(soup.find_all(string=True)):
        if node.parent.name in {"style", "script"}:
            continue
        text = str(node)
        # Without same-building/similar resale comparables, replace—not just
        # qualify—any automatic fair/discounted/premium price verdict.
        text = re.sub(
            r"[^.!?]*\b(?:within a plausible range|fairly priced|fair value|"
            r"below market|above market|underpriced|overpriced|discounted asking)\b"
            r"[^.!?]*[.!?]?",
            "\u00a0Matched resale comparables are needed to assess the asking price; no relative-value conclusion is made. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r",?\s*(?:potentially\s+)?justifying\s+(?:a\s+)?premium[^.!?]*",
            "; their effect on achievable price is unverified without matched comparables",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\b(?:could|may|might)\s+justify\s+(?:a\s+)?premium\b[^.!?]*[.!?]?",
            "\u00a0Documented features may appeal to buyers, but any price premium is unverified without matched comparables. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bpotentially\s+supporting\s+a\s+premium\s+rental\s+rate\b",
            "supporting rental positioning, though a rate premium is unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r",?\s*(?:(?:could|may|might)\s+)?(?:potentially\s+)?"
            r"(?:justify|justifying)\s+(?:a\s+)?rental\s+premium[^.!?]*",
            "; no rental-rate premium is established without matched rental comparables",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bbut they are not useful to this listing\b",
            "; their effect on rent or resale pricing is unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bdriving future appreciation\b",
            "but appreciation for this unit is unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"[^.!?]*(?:could|may|might|will|likely)\s+[^.!?]*\bappreciation\b[^.!?]*[.!?]?",
            "\u00a0Citywide trends inform context but do not establish this unit's future price path. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"[^.!?]*\b(?:unit|property|apartment|condo)\b[^.!?]*\b(?:not|unconfirmed|unverified)\s+beachfront\b[^.!?]*[.!?]?",
            "",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bbut\s+(?:(?:they|these amenities)\s+)?(?:are|is)\s+not useful in (?:the )?market\b",
            "but their effect on rent or resale pricing is unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bbut these are standard features in the market and do not imply a premium without comparable evidence\b",
            "but their relative effect requires comparison with similar listings",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bsupports strong buyer interest\b",
            "may broaden potential buyer fit",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\b(?:potentially\s+)?differentiating it from smaller units in the area\.\s*"
            r"However, this is a buyer-fit mechanism, not a claim of differentiation or uniqueness\.?",
            "may suit buyers seeking more space; relative advantage requires matched listings.",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r",?\s*though a rate premium is unverified if the market holds\b",
            "; any rental-rate premium remains unverified without unit-level comparables",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bpresents a compelling resale opportunity\b",
            "is a resale unit for further underwriting",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bmarket data point\b",
            "asking-price basis",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bthe asset's potential is real\b",
            "the case remains conditional",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bwith potential for stable occupancy if the condominium is well-managed\b",
            "; occupancy and net returns require unit-level rental evidence and verified operating costs",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bThe softening market could impact exit liquidity, but the unit's location and features may mitigate this\b",
            "The softening market could pressure exit liquidity; the effect of this unit's location and features is unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bmay appeal to buyer segment\b",
            "may appeal to a defined buyer segment",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bThese features serve a specific buyer segment, not a broad market\b",
            "These features may suit buyers seeking additional space; comparable listings are needed to assess relative advantage",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bThese features are practical but not useful;[^.!?]*[.!?]?",
            "These features may suit buyers who prioritize space and convenience; "
            "comparable listings are needed to assess relative appeal. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bare differentiators for (families|buyers|long-term renters|renters)\b",
            r"may appeal to \1",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bsupports strong rental and resale demand\b",
            "may appeal to buyers, but unit-level rental performance and resale comparables are unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bthese features\b[^.!?]*\bnot assumed to be "
            r"(?:rare|scarce|unique)(?:\s+(?:or|and)\s+(?:rare|scarce|unique))*"
            r"[^.!?]*[.!?]?",
            "Documented features may broaden buyer fit; their relative value is "
            "unverified without matched comparables. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bcould serve as a solid core holding\b",
            "may warrant further consideration",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\b(?:could|may|might)\s+attract\s+(?:a\s+)?premium(?:\s+from)?\b",
            "may appeal to",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"[^.!?]*\b(?:strong|high|consistent|stable)\s+(?:tourist\s+and\s+)?"
            r"(?:short[- ]term\s+)?rental\s+demand\b[^.!?]*[.!?]?",
            "\u00a0Citywide tourism context supports rental positioning as a hypothesis; "
            "unit-level occupancy and ADR remain unverified. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"[^.!?]*\bcould serve as a stable income-generating asset\b[^.!?]*[.!?]?",
            "\u00a0Rental use remains a scenario to evaluate; no unit-level income evidence is available. ",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\b(?:long-term\s+)?appreciation potential\b",
            "long-term appreciation is unverified",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\bstable demand base\b", "potential demand positioning",
            text, flags=re.IGNORECASE,
        )
        text = re.sub(
            r"\b(?:could|may|might)\s+generate\s+(?:strong|substantial|high)\s+"
            r"(?:vacation\s+)?rental\s+income\b[^.!?]*",
            "Rental income potential remains untested without unit-level operating data.",
            text, flags=re.IGNORECASE,
        )
        # Inventory claims can appear without the word 'rare'. Remove only
        # the unsupported supply clause, keeping the documented feature logic.
        text = re.sub(r",?\s*a segment that may be underserved[^.!?]*", "", text, flags=re.I)
        text = re.sub(r"[^.!?]*\blimited new supply\b[^.!?]*[.!?]?", "", text, flags=re.I)
        text = re.sub(r"\s+in a market where[^.!?]*\b(?:rare|scarce|unique)\b[^.!?]*",
                      "", text, flags=re.I)
        text = re.sub(r"not assumed to be (?:rare|scarce|unique)",
                      "assessed on buyer utility", text, flags=re.I)
        text = re.sub(r"\b(?:rare|scarce|unique)\s+(?:opportunity|offering)\b",
                      "offering", text, flags=re.I)
        text = re.sub(r"\b(?:rare|scarce|unique)\b", "useful", text, flags=re.I)
        text = re.sub(r"\b(?:rarity|scarcity)\b", "differentiation", text, flags=re.I)
        if text != str(node):
            node.replace_with(text)
    return str(soup)


def _normalize_rating(value) -> str:
    """Map the model's free-text stance onto the four-value rubric."""
    text = str(value or "").strip().casefold()
    if text.startswith("attractive"):
        return "Attractive"
    if text.startswith("fair"):
        return "Fair"
    if text.startswith("weak"):
        return "Weak"
    if text.startswith("insufficient"):
        return "Insufficient evidence"
    return "Insufficient evidence"


def _missing_brief_sections(data: dict, listing_type: str) -> list[str]:
    """Require the original memo's full Bull/Bear structure before publishing."""
    analysis = BeautifulSoup(str(data.get("analysis_html") or ""), "html.parser")
    summary = BeautifulSoup(str(data.get("executive_summary_html") or ""), "html.parser")
    analysis_text = analysis.get_text(" ", strip=True).casefold()
    summary_text = summary.get_text(" ", strip=True).casefold()
    required_analysis = [
        "analyst verdict", "bull case:", "bear case:", "valuation & yield logic",
        "entry basis:", "rental demand:", "asset differentiation:",
        "location maturity", "diligence gaps", "status:",
    ]
    risk_heading = (
        "asset condition & legal" if listing_type == "RESALE"
        else "developer profile & status" if listing_type in {"PRESALE", "DEVELOPMENT"}
        else "asset type & status"
    )
    required_analysis.append(risk_heading)
    required_summary = ["asset profile", "financial logic", "location alpha", "risk assessment"]
    missing = [f"analysis: {section}" for section in required_analysis
               if section not in analysis_text]
    missing.extend(f"summary: {section}" for section in required_summary
                   if section not in summary_text)
    return missing


def generate_investment_brief(development_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    # 0. Detect Listing Type (Now strict on listing_type field)
    listing_type = detect_listing_type(development_payload)
    is_resale = (listing_type == "RESALE")
    is_presale = (listing_type == "PRESALE")
    is_development = (listing_type == "DEVELOPMENT")

    # 1. Prepare Data & Handle Developer Extraction
    dev_name = development_payload.get("development_name", "Property")
    city = development_payload.get("city", "Tulum")
    city_research = load_city_research(city)
    source_description = str(
        development_payload.get("project_description")
        or development_payload.get("description")
        or (
            development_payload.get("inventory_analysis_summary")
            if isinstance(development_payload.get("inventory_analysis_summary"), str)
            else ""
        )
    ).strip()
    source_facts = _source_facts_from_description(source_description, dev_name)

    source_total_units = development_payload.get("total_units")
    if source_total_units in (None, "", "unknown"):
        source_total_units = source_facts.get("total_units")
    try:
        source_total_units = int(source_total_units) if source_total_units is not None else None
        if source_total_units is not None and source_total_units <= 0:
            source_total_units = None
    except (TypeError, ValueError):
        source_total_units = None
    source_total_units_source = str(
        development_payload.get("total_units_source")
        or source_facts.get("total_units_source")
        or ""
    ).strip() or None
    supplied_projects = development_payload.get("completed_projects")
    if not isinstance(supplied_projects, list):
        supplied_projects = []
    supplied_projects = [
        str(project).strip() for project in supplied_projects if str(project).strip()
    ]
    supplied_experience = development_payload.get("developer_experience_years")
    try:
        supplied_experience = (
            int(supplied_experience) if supplied_experience is not None else None
        )
        if supplied_experience is not None and supplied_experience < 0:
            supplied_experience = None
    except (TypeError, ValueError):
        supplied_experience = None
    
    # --- Status Logic ---
    q_delivery_text = str(development_payload.get('delivery_status_text', '')).strip()
    q_delivery_date = str(development_payload.get('delivery_date', '')).strip()
    
    is_immediate = False
    is_future_presale = False
    is_unknown = True 

    check_string = (q_delivery_text + " " + q_delivery_date).lower()
    
    if any(x in check_string for x in['immediate', 'inmediata', 'ready', 'entrega inmediata']):
        is_immediate = True
        is_unknown = False
    elif any(char.isdigit() for char in check_string): 
        is_future_presale = True
        is_unknown = False
    
    if is_unknown or "request" in check_string or "n/a" in check_string:
        is_unknown = True 
        unit_prices = development_payload.get('unit_prices',[])
        for u in unit_prices:
            avail = str(u.get('availability', '')).lower()
            if 'immediate' in avail or 'inmediata' in avail or 'ready' in avail:
                is_immediate = True
                is_unknown = False
                break

    # Contextual instruction
    if is_resale:
        status_instruction = (
            "✅ RESALE / SECONDARY MARKET ASSET detected.\n"
            "INSTRUCTION: This is a single existing property; do not assume zero risk.\n"
            "IGNORE 'Sales Velocity' or 'Sold Percentage' (it is a single unit, so 0% sold is normal).\n"
            "SCORING: Focus on Location, Price/m2 vs Market, and Turnkey Value/Condition.\n"
            "REQUIRED OUTPUT: Use documented availability only; resale does not establish title readiness."
        )
        is_immediate = True 
    elif is_presale:
        status_instruction = (
            "LISTING TYPE IS PRESALE. Assess contract, payment, construction, and delivery evidence. "
            + (f"Use the supplied delivery date '{q_delivery_date}' as the source baseline."
               if q_delivery_date else
               "No source delivery date is established; leave it unknown unless official Search evidence verifies it.")
        )
    elif is_development and is_immediate:
        status_instruction = (
            "✅ INTERNAL DATA CONFIRMS: Project is 'Immediate Delivery' (Fully Built).\n"
            "INSTRUCTION: The building exists. Execution/Construction Risk is ZERO.\n"
            "SCORING OVERRIDE: Score Execution Risk 18-20/20.\n"
            "REQUIRED OUTPUT: Set 'delivery_date_display' to 'Immediate'."
        )
    elif is_development and is_future_presale:
        status_instruction = (
            f"ℹ️ INTERNAL DATA INDICATES PRE-SALE: Status '{q_delivery_text}' / Date '{q_delivery_date}'.\n"
            "INSTRUCTION: Assess 'Execution Risk' normally.\n"
            f"REQUIRED OUTPUT: Use this internal date '{q_delivery_date}' as the baseline for 'delivery_date_display' unless Search proves a delay."
        )
    elif is_development:
        status_instruction = (
            "❓ INTERNAL DATA MISSING/VAGUE: Status is 'Unknown' or 'Upon Request'.\n"
            "INSTRUCTION: Use only the supplied SEARCH EVIDENCE to assess the 'Delivery Date'.\n"
            "   - IF SEARCH EVIDENCE SHOWS COMPLETED: Set 'delivery_date_display' to 'Immediate'.\n"
            "   - IF SEARCH EVIDENCE SHOWS A FUTURE DATE: Set 'delivery_date_display' to 'MM/YYYY'.\n"
            "   - OTHERWISE: keep the date unknown and say that official evidence was unavailable."
        )
    else:
        status_instruction = (
            "LISTING TYPE IS UNKNOWN. Do not assume resale, presale, completed inventory, or a delivery stage. "
            "Use only source facts and verified Search evidence; otherwise state that status is unavailable."
        )

    # --- DEVELOPER IDENTIFICATION ---
    supplied_developer_name = (
        _usable_developer_name(development_payload.get("developer_name"))
        or _usable_developer_name(development_payload.get("developer"))
    )
    developer_profile_struct = {
        "name": (
            supplied_developer_name
            or source_facts.get("developer_name")
            or "Unknown Developer"
        ),
        "reputation_summary": "Pending Analysis",
        "years_of_experience": (
            supplied_experience
            if supplied_experience is not None
            else source_facts.get("developer_experience_years") or 0
        ),
        "completed_projects": _project_names(
            supplied_projects or source_facts.get("completed_projects") or []
        ),
    }
    
    developer_profile_sources = []
    raw_profile_sources = development_payload.get("developer_profile_urls")
    if isinstance(raw_profile_sources, str):
        raw_profile_sources = [raw_profile_sources]
    if not isinstance(raw_profile_sources, list):
        raw_profile_sources = []
    for profile_source in raw_profile_sources:
        if profile_source and profile_source not in developer_profile_sources:
            developer_profile_sources.append(profile_source)
    developer_profile_url = development_payload.get("developer_profile_url")
    if developer_profile_url and developer_profile_url not in developer_profile_sources:
        developer_profile_sources.insert(0, developer_profile_url)
    logger.info(f"   > 🔍 Initial Developer Name: {developer_profile_struct['name']} (Type: {listing_type})")

    # PDF Extraction
    profile_summaries = []
    for profile_source in developer_profile_sources:
        pdf_data = analyze_developer_from_url(profile_source)
        if pdf_data:
            if pdf_data.get("name") and "Unknown" not in pdf_data.get("name"):
                developer_profile_struct["name"] = pdf_data["name"]
            summary = str(pdf_data.get("reputation_summary") or "").strip()
            if summary and summary not in profile_summaries:
                profile_summaries.append(summary)
            profile_projects = pdf_data.get("completed_projects")
            if isinstance(profile_projects, list):
                for project in profile_projects:
                    project = _project_name(project)
                    if (project and project not in developer_profile_struct["completed_projects"]):
                        developer_profile_struct["completed_projects"].append(project)
            raw_pdf_years = pdf_data.get("years_of_experience")
            if isinstance(raw_pdf_years, (int, float)):
                developer_profile_struct["years_of_experience"] = max(
                    developer_profile_struct["years_of_experience"], int(raw_pdf_years),
                )
            logger.info(f"     -> Updated Developer from profile: {developer_profile_struct['name']}")
    if profile_summaries:
        developer_profile_struct["reputation_summary"] = " ".join(profile_summaries)

    # Build the initial developer context from supplied/local evidence only.
    # External search is performed once below and covers the whole brief.
    if is_resale and "Unknown" in developer_profile_struct["name"]:
        developer_context_string = (
            "ASSET TYPE: Resale / Existing Inventory. "
            "Developer identity is secondary to building condition. "
            "Treat 'Unknown Developer' as Neutral, NOT Negative. "
            "Focus risk assessment on Age of Building and Context."
        )
    else:
        if developer_profile_struct["reputation_summary"] == "Pending Analysis":
            developer_profile_struct["reputation_summary"] = "No official source verified."
        project_evidence = ", ".join(developer_profile_struct["completed_projects"][:8])
        developer_context_string = (
            f"Name: {developer_profile_struct['name']}. "
            f"Track Record Summary: {developer_profile_struct['reputation_summary']}. "
            f"Years Experience: {developer_profile_struct['years_of_experience']}. "
            f"SOURCE-REPORTED COMPLETED PROJECTS (from supplied project materials; "
            f"not independently verified): {project_evidence}. "
        )

    logger.info(f"   > 🏗️  Final Developer Profile: {developer_profile_struct['name']}")
    
    # --- Metrics & Visuals ---
    val_metrics = calculate_valuation_metrics(development_payload)
    pps_m2 = val_metrics["pps_m2_display"]
    pps_avg_val = val_metrics.get("pps_m2_avg", 0)
    pps_min_val = val_metrics.get("pps_m2_min", 0)

    market_comparison = development_payload.get("market_comparison") or {}
    market_position = "not available"
    try:
        market_price = float(market_comparison.get("price_pps"))
        market_benchmark = float(market_comparison.get("benchmark_pps"))
    except (TypeError, ValueError):
        market_price = market_benchmark = 0
    if market_price and market_benchmark:
        delta = market_comparison.get("delta_pct")
        try:
            delta_text = f"{float(delta):+.1f}%"
        except (TypeError, ValueError):
            delta_text = "unknown change"
        market_position = (
            f"${market_price:,.0f}/m² vs "
            f"{market_comparison.get('benchmark_scope') or 'regional benchmark'} "
            f"${market_benchmark:,.0f}/m² ({delta_text}; "
            f"{market_comparison.get('category') or 'unclassified'})"
        )

    price_display = format_price(development_payload)
    sold_raw = development_payload.get('sold_percentage')
    
    if is_resale:
        sold_display = "Single Unit Listing" 
    elif is_presale:
        sold_display = "Presale / development listing"
    elif is_development:
        sold_display = f"{sold_raw}% Sold" if sold_raw is not None else "Sales status unavailable"
    else:
        sold_display = "Sales status unavailable"
    
    inventory_payload = dict(development_payload)
    inventory_payload["total_units"] = source_total_units
    inventory_payload["total_units_source"] = source_total_units_source
    inventory_context = parse_inventory_data(inventory_payload)
    location_features = development_payload.get('location_features',[])
    location_str = ", ".join(location_features)
    # Broad asking-price aggregates and other neighborhoods are not unit
    # comparables. Feed the writer the relevant qualitative city context.
    writer_city_context = {key: city_research[key] for key in (
        "city_name", "generated_at", "local_research_file", "market_state",
        "investment_position", "headwinds", "tailwinds", "gaps", "sources",
    ) if key in city_research}
    writer_city_context["neighborhood_analysis"] = {
        name: text for name, text in city_research.get("neighborhood_analysis", {}).items()
        if name.casefold() in location_str.casefold()
    }

    # One bounded Gemini call supplies only search evidence. The final brief is
    # written by the configured MCP text model below.
    search_result = _search_investment_evidence(
        dev_name, city, listing_type, location_str, price_display,
        developer_context_string,
    )
    search_data = search_result["data"]
    research_sources = search_result["sources"]
    official_search_sources = search_result["official_sources"]
    if not research_sources and not city_research:
        # Without grounded retrieval, the writer would be operating from
        # generic priors rather than research. Leave the listing unchanged so
        # callers can retain a separate source-facts-only summary.
        logger.warning(
            "Skipping investment rating for %s: no grounded Search sources were returned.",
            dev_name,
        )
        return None

    if official_search_sources:
        search_name = str(search_data.get("developer_name") or "").strip()
        if "Unknown" in developer_profile_struct["name"] and search_name \
                and search_name.lower() != "unknown":
            developer_profile_struct["name"] = search_name
        search_summary = str(search_data.get("developer_summary") or "").strip()
        if search_summary and search_summary.lower() != "no official source verified.":
            developer_profile_struct["reputation_summary"] = search_summary
        search_years = search_data.get("years_of_experience")
        if isinstance(search_years, (int, float)) and search_years > developer_profile_struct["years_of_experience"]:
            developer_profile_struct["years_of_experience"] = int(search_years)
        search_projects = _project_names(search_data.get("completed_projects"))
        if search_projects:
            developer_profile_struct["completed_projects"] = search_projects[:8]

    if not (is_resale and "Unknown" in developer_profile_struct["name"]):
        project_evidence = ", ".join(developer_profile_struct["completed_projects"][:8])
        developer_context_string = (
            f"Name: {developer_profile_struct['name']}. "
            f"Track Record Summary: {developer_profile_struct['reputation_summary']}. "
            f"Years Experience: {developer_profile_struct['years_of_experience']}. "
            f"COMPLETED PROJECTS REPORTED BY SUPPLIED PROFILE OR OFFICIAL SEARCH: {project_evidence}. "
        )

    visual_data = development_payload.get('visual_intelligence_summary', {})
    visual_context = (
        f"Style: {', '.join(str(item) for item in (visual_data.get('identified_styles') or []))}. "
        f"Features: {', '.join(str(item) for item in (visual_data.get('identified_features') or []))}."
    )

    now = datetime.now()

    search_context = json.dumps({
        "developer_name": search_data.get("developer_name") if official_search_sources else "Unknown",
        "developer_summary": search_data.get("developer_summary") if official_search_sources else "No official source verified.",
        "years_of_experience": search_data.get("years_of_experience") if official_search_sources else 0,
        "completed_projects": _project_names(search_data.get("completed_projects")) if official_search_sources else [],
        "market_context": search_data.get("market_context") or "unavailable",
        "rental_context": search_data.get("rental_context") or "unavailable",
        "sources": research_sources,
    }, ensure_ascii=False)
    
    # --- TEMPLATES ---
    entry_basis_text = (
        f"Source-stated entry price: {price_display or 'not published'}. "
        f"Sampled price/m² (not a unit price): {pps_m2}. "
        "Relative value requires matched comparable evidence."
    )
    if is_resale:
        risk_block_title = "🛡️ Asset Condition & Legal"
        risk_block_instruction = (
            "For this existing unit, reconcile the condominium fee schedule, reserve budget "
            "and recent assessment minutes with the buyer's holding-cost model; inspect "
            "physical condition and review title documents before setting an offer."
        )
        footer_delivery_text = q_delivery_text or "Availability to verify"
    elif is_presale or is_development:
        risk_block_title = "🏗️ Developer Profile & Status"
        risk_block_instruction = "[Summary of Developer Reputation. State explicitly if 'Immediate Delivery' or 'Pre-Sale'.]"
        footer_delivery_text = "Check Contract"
    else:
        risk_block_title = "📋 Asset Type & Status"
        risk_block_instruction = "[Listing type is unverified. State the missing evidence; do not assume construction or resale risk.]"
        footer_delivery_text = "Verify Listing Type"

    html_template_strict = f"""
<div class="report-container">
    <div style="border-bottom: 2px solid #cbd5e1; padding-bottom: 15px; margin-bottom: 25px;">
        <h3 style="color: #0f172a; font-size: 24px; margin: 0;">Investment Memo: {dev_name}</h3>
        <div style="display: flex; justify-content: space-between; margin-top: 10px;">
            <span style="color: #64748b; font-size: 13px;">Market: <strong>{city}</strong> | Zone: <strong>{location_str}</strong></span>
            <span style="background: #0f172a; color: #fff; padding: 4px 12px; border-radius: 4px; font-size: 12px; font-weight: 700; letter-spacing: 1px;">[INSERT RATING NAME]</span>
        </div>
    </div>
    <div style="background: #f8fafc; padding: 20px; border-radius: 8px; border-left: 5px solid #0f172a; margin-bottom: 30px;">
        <h3 style="margin: 0 0 10px 0; color: #0f172a; font-size: 14px; text-transform: uppercase; font-weight: 700;">Analyst Verdict</h3>
        <div style="font-size: 15px; line-height: 1.6; margin-bottom: 15px; color: #2d3748; width: 100%; max-width: none; box-sizing: border-box;">
            [GENERATE 2 DISTINCT PARAGRAPHS (<p> tags) analyzing the investment logic. Be sophisticated and data-driven.]
        </div>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; font-size: 13px;">
              <div style="background: #f0fdf4; padding: 10px; border-radius: 4px; color: #166534;"><strong>Bull Case:</strong> [Asset-specific upside mechanism and the conditions needed for it to work]</div>
              <div style="background: #fef2f2; padding: 10px; border-radius: 4px; color: #991b1b;"><strong>Bear Case:</strong> [Evidence-based counter-thesis and what would invalidate the investment; unknowns are checks, not alleged defects]</div>
        </div>
    </div>
    <div style="margin-bottom: 30px;">
        <h3 style="font-size: 14px; color: #334155; margin-bottom: 15px; font-weight: 700; text-transform: uppercase;">💰 Valuation & Yield Logic</h3>
        <div style="background: #eff6ff; padding: 20px; border-radius: 8px; border: 1px solid #dbeafe;">
            <ul style="padding-left: 20px; margin: 0; color: #1e40af; font-size: 13px; line-height: 1.7;">
                <li><strong>Entry Basis:</strong> {entry_basis_text}</li>
                <li><strong>Rental Demand:</strong>[Insert findings on Rental Demand/ADR].</li>
                <li><strong>Asset Differentiation:</strong>[Explain how documented layout, parking, storage or amenities serve a buyer segment. Do not infer rarity or supply constraints.]</li>
            </ul>
        </div>
    </div>
    <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 20px;">
        <div style="background: #f8fafc; padding: 20px; border-radius: 8px; border: 1px solid #cbd5e1;">
            <h4 style="margin: 0 0 10px 0; font-size: 12px; text-transform: uppercase; color: #475569; font-weight: 800;">📍 Location Maturity</h4>
            <p style="margin: 0; font-size: 13px; color: #334155; line-height: 1.5;">
                [Is the zone Established or Developing? What infrastructure is coming?]
            </p>
        </div>
        <div style="background: #fffbeb; padding: 20px; border-radius: 8px; border: 1px solid #fcd34d;">
            <h4 style="margin: 0 0 10px 0; font-size: 12px; text-transform: uppercase; color: #b45309; font-weight: 800;">{risk_block_title}</h4>
            <p style="margin: 0; font-size: 13px; color: #334155; line-height: 1.5;">
                {risk_block_instruction}
            </p>
        </div>
    </div>
    <div style="background: #f8fafc; padding: 20px; border-radius: 8px; border: 1px solid #cbd5e1; margin-bottom: 20px;">
        <h4 style="margin: 0 0 10px 0; font-size: 12px; text-transform: uppercase; color: #475569; font-weight: 800;">Diligence Gaps</h4>
        <ul style="margin: 0; padding-left: 20px; font-size: 13px; color: #334155; line-height: 1.6;">
            <li>[One line per missing fact that could change the view. Do not repeat these in the verdict or Bull/Bear cases.]</li>
        </ul>
    </div>
    <div style="border-top: 1px solid #e2e8f0; padding-top: 15px; font-size: 11px; color: #64748b; text-align: center;">
        Status: <strong>{sold_display}</strong> | Est. Completion: <strong>{footer_delivery_text}</strong><br>
        *Analysis based on current market listings.
    </div>
</div>
"""
    summary_template_strict = """
<div style="border-left: 4px solid #ff6314; padding-left: 18px; margin-bottom: 24px;">
    <p style="margin: 0; font-size: 15px; font-weight: 500; color: #1e293b; line-height: 1.6;">[The Hook: 2-3 sentences strategic overview.]
    </p>
</div>        
<ul style="list-style: none; padding-left: 0; margin: 0;">
    <li style="margin-bottom: 14px; font-size: 15px; color: #475569; display: flex; align-items: flex-start;">
        <span style="margin-right: 10px; font-size: 18px;">💎</span>
        <div>
            <strong style="color: #0f172a; font-weight: 700; display: block; margin-bottom: 2px;">Asset Profile</strong>[Documented listing type and configuration only.]
        </div>
    </li>
    <li style="margin-bottom: 14px; font-size: 15px; color: #475569; display: flex; align-items: flex-start;">
        <span style="margin-right: 10px; font-size: 18px;">📈</span>
        <div>
            <strong style="color: #0f172a; font-weight: 700; display: block; margin-bottom: 2px;">Financial Logic</strong>[The "Why". Specific yield projections or value logic.]
        </div>
    </li>
    <li style="margin-bottom: 14px; font-size: 15px; color: #475569; display: flex; align-items: flex-start;">
        <span style="margin-right: 10px; font-size: 18px;">📍</span>
        <div>
            <strong style="color: #0f172a; font-weight: 700; display: block; margin-bottom: 2px;">Location Alpha</strong>
            [Distance to key landmarks, infrastructure status.]
        </div>
    </li>
    <li style="margin-bottom: 14px; font-size: 15px; color: #475569; display: flex; align-items: flex-start;">
        <span style="margin-right: 10px; font-size: 18px;">🛡️</span>
        <div>
            <strong style="color: #0f172a; font-weight: 700; display: block; margin-bottom: 2px;">Risk Assessment</strong>[One sentence summary of risk.]
        </div>
    </li>
</ul>
"""

    developer_name_lock = ""
    if development_payload.get("developer_name_locked") and supplied_developer_name:
        developer_name_lock = (
            f"\n    **DEVELOPER NAME IS FIXED:** The developer is exactly "
            f"\"{supplied_developer_name}\". Use that exact string in "
            f"developer_name_final and wherever the developer is named. Do not "
            f"expand, translate, or replace it with a search result.\n"
        )

    master_prompt = f"""
    You are a **Private Equity Real Estate Analyst** assessing a listing in **{city}, Mexico**.
    Listing Type: **{listing_type}**.
    Subject: **{dev_name}**.
    {developer_name_lock}
    **BALANCE CONTRACT:**
    - Analyze the facts you have. Do not make missing data the thesis.
    - Open with the strongest verified merits: location, price positioning, unit mix, amenities, delivery class.
    - Then the verified risks: market supply, execution, cost structure, liquidity.
    - Put missing developer, comparable or unit-level evidence in the "Diligence Gaps" section only. Do not repeat it in the summary, Bull Case or Bear Case.
    - Include at least two verified positives and two verified risks. If the facts cannot support two of either, use the rating "Insufficient evidence" and name what is missing.
    - A source-stated price, unit mix, location and amenities are enough for a Fair or Weak view. Missing comparables or developer verification lowers confidence; it does not automatically make the asset "Insufficient evidence".
    - If the entry price or the sampled price/m² is absent, the rating MUST be "Insufficient evidence". Do not rate a listing without a price.
    - Start from the MCP Price Position when it is present: Value Opportunity = Attractive, Market Price = Fair, Prime Collection = Weak. Move one step only with a specific verified reason (execution, location, unit mix) and state that reason.
    - Do not open with "conditional", "unverified", "no data" or "requires verification" unless a verified red flag exists.

    **ASSET DATA:**
    - **Zone/Location:** {location_str}
    - **Entry Price (source-stated):** {price_display or 'not published'}
    - **Sampled Price/m² (not a unit price):** {pps_m2}
    - **MCP Price Position (screening):** {market_position}
    - **Commercial Status:** {sold_display}
    - **Inventory Mix:** {inventory_context}
    - **Visuals:** {visual_context}
    - **Developer/Origin Intel:** {developer_context_string}
    - **Documented Asset Facts:** {json.dumps(development_payload.get('asset_facts', {}), ensure_ascii=False)}
    - **Source-Reported Investment Metrics:** {json.dumps(development_payload.get('investment_metrics', []), ensure_ascii=False)}
    - **Documented Operating Costs:** {json.dumps(development_payload.get('operating_costs', []), ensure_ascii=False)}

    **EXISTING CITY RESEARCH (dated background, not unit-level evidence):**
    {json.dumps(writer_city_context, ensure_ascii=False)}
    Use this actual city and neighborhood research to reason about buyer fit,
    rental positioning, competing supply and exit liquidity. Attribute dated
    findings and preserve its gaps. City-wide asking-price snapshots are NOT
    matched resale comparables, closed-sale evidence or appreciation forecasts.
    Write a substantive conditional thesis, Bull Case and Bear Case, including
    what would change the verdict. Do not replace analysis with a checklist.
    No numeric rent, yield, occupancy, ROI or appreciation forecast unless a
    quoted listing metric explicitly establishes it; attribute it as source-reported.
    No automatic premium/value verdict without matched comparable evidence.
    Retain the supplied Entry Basis text verbatim. Discuss documented features
    through utility and buyer fit, never through unverified rarity, uniqueness,
    scarcity or an assumed rental-rate premium. In the Bear Case, explain how
    competing offerings or actual ownership costs could undermine the thesis;
    do not allege above-market pricing without comparables.
    A convertible third bedroom is not a lock-off or separate rental unit.
    Do not infer independent entrances or subdivision potential.
    Never convert city MXN benchmarks using an assumed exchange rate. Do not
    compare city-wide medians to this unit. Do not transfer zoning permissions,
    infrastructure projects or demand findings from another neighborhood to
    the subject neighborhood or property. Near the beach at neighborhood
    level does not establish that this unit is beachfront or directly adjacent.
    It also does not establish that the unit is NOT beachfront: omit either claim
    unless the supplied unit evidence states it. Keep prose focused on the asset,
    not explanations of writing rules or generic investment disclaimers.
    Rental demand is a positioning hypothesis, never ensured income. Missing
    records are underwriting gaps, not proof of elevated asset risk. For resale,
    delivery_date_display must remain unknown unless supplied availability verifies it.

    **⚠️ SCORING RULES (ADAPTIVE):**
    
    **IF LISTING TYPE IS 'RESALE':**
    1. Treat this as an individual unit offering, not development-wide sales inventory. Do not invent sold percentage or sales-velocity conclusions.
    2. Do not assume zero risk, building age, condition, title readiness, rental readiness, or furnished status from the Resale label alone.
    3. Discuss condition, title, condominium records, and operating costs only as due-diligence checks unless the supplied evidence verifies a specific fact.
    4. Compare price/m² with the market only when grounded, comparable evidence is supplied; otherwise state that no comparison was verified.

     **IF LISTING TYPE IS 'PRESALE':**
     1. Assess contract, payment schedule, construction, developer, and delivery evidence.
     2. Do not treat a presale as completed or as a resale; apply the source-backed delivery status: {status_instruction}
    
     **IF LISTING TYPE IS 'DEVELOPMENT':**
     1. **Execution Risk is Key:** Vet the developer heavily.
     2. **Sales Velocity Matters:** Low sales on an old pre-sale is a red flag.
     3. **Delivery Date:** {status_instruction}
     4. **Developer Capability:**
        - If completed projects are listed as source-reported, describe them as reported unless the supplied official search evidence verifies them.
         - A missing official verification is a verification gap, not evidence that the developer has no completed projects. Never write that a named developer is unknown or has no track record when the Asset Data names the developer or reports prior projects.
         - IF the developer has a proven track record but the specific project date is unknown, classify as "Timing Risk" (Medium), NOT "Scam Risk" (High).

     **IF LISTING TYPE IS 'UNKNOWN':**
     Do not infer that the offering is a resale or development/presale. Do not assign delivery-stage or sales-velocity risk based on missing type data; state the evidence gap.

     **INVENTORY DATA LIMITATION:**
     Current MCP inventory data contains the development-wide total units and
     bedroom types with price-per-square-meter data. It does not contain
     individual available-unit counts. Never count pricing rows, bedroom types,
     or legacy unit records as available inventory, and never claim "only two
     units", "limited inventory", or similar scarcity unless a current source
     explicitly provides that fact.

    ---

    **STEP 1: THE RESEARCH PHASE (Evidence supplied by a separate Search pass)**
     Gemini Search has already run one bounded retrieval pass. Do not call a
     search tool from this writing request. Use only the following grounded
     evidence and the ASSET DATA:

    SEARCH EVIDENCE:
    {search_context}

     **EVIDENCE AND SOURCE POLICY:**
     - Treat the supplied ASSET DATA as the source of truth for price, unit mix,
       delivery, construction status, amenities, and developer identity. Do not
       replace it with a search result or model memory.
     - Market and rental-demand context may use dated, reputable secondary
       sources, but label estimates as estimates and do not invent precision.
     - Adverse claims about a developer, HOA, property manager, debt, maintenance
       failure, lockout, lawsuit, fraud, misconduct, or resident access require
       a direct official primary source for this exact project: a government,
       court, regulatory, HOA, property-manager, official developer, or official
       project record. A review, Reddit/forum post, social post, blog, search
       snippet, anonymous "intelligence" or evidence about another project is
       never sufficient.
     - If that official source is unavailable, omit the allegation and say that
       no official evidence was verified. Never infer mismanagement from silence,
       generic complaints, or the existence of an HOA.
     - Never use words such as "documented", "confirmed", "intelligence
       indicates", "hostile control", "toxic", "locked out", or "significant
       debts" unless the exact official source supports the exact claim.
     - Use only URLs present in SEARCH EVIDENCE. Do not invent citations or
       claim that a source supports a fact it does not state.

    ---

    **STEP 2: THE OUTPUT (JSON ONLY)**
    
    Return a Single Valid JSON Object.
    
    **JSON SCHEMA:**
    {{
        "analysis_html": "STRING (The Investment Thesis HTML)",
        "executive_summary_html": "STRING (The Executive Summary HTML)",
         "metadata": {{
              "rating_tier": "One of: Attractive, Fair, Weak, Insufficient evidence. Start from the MCP Price Position when supplied (Value Opportunity = Attractive, Market Price = Fair, Prime Collection = Weak); it compares the sampled price/m² with the regional type median. Without it, compare the sampled price/m² with the most specific benchmark in the supplied research: the same unit type and zone first, then the zone range or median, then the city median. Move one step from the anchor only with a specific verified reason (execution, location, unit mix) and name it. Insufficient evidence = no source price or no size to compute price/m². This is a screening comparison, not an appraisal. Missing developer verification lowers confidence; it is not by itself Insufficient evidence. Add a one-line rationale and a confidence level (high/medium/low).",
              "alpha_score": "Integer (0-100) only when sufficient comparable and operating evidence exists; otherwise null",
             "delivery_date_display": "String (e.g., 'Immediate' or 'August 2027')",
             "developer_name_final": "String (The verified developer name or 'N/A' for Resale)"
         }},
         "research_sources": [
             {{
                 "url": "Direct URL returned by Google Search",
                 "source_type": "official_primary|government|court|hoa|property_manager|developer|regulatory|official_project|reputable_secondary",
                 "supports": "Short factual claim supported by this exact source"
             }}
         ]
     }}

    **IMPORTANT HTML INSTRUCTIONS:**
    1. For `analysis_html`, you MUST use the exact HTML structure below.
       - The placeholders like[GENERATE 2 DISTINCT PARAGRAPHS] are instructions for YOU to write content.
       - For "Entry Basis", if the provided ref value (e.g., "Contact for Data") is useless, CALCULATE the Price/m2 yourself using the Price USD / Size m2 data found in the context.
       - Do not change the outer <div> classes or styles.

    TEMPLATE FOR ANALYSIS_HTML:
    {html_template_strict}

    2. For `executive_summary_html`, you MUST use the exact HTML structure below.
    
    TEMPLATE FOR EXECUTIVE_SUMMARY_HTML:
    {summary_template_strict}

    **SCORING LOGIC:**
    - **90-100:** Built, Top Location, Top Developer (or Prime Resale).
    - **80-89:** Strong Pre-sale, Known Developer (or Good Resale Value).
    - Unknowns alone do not establish high risk or overpricing. Use a conditional stance and null score when evidence is insufficient.
    - Never describe the asking price as premium, discounted, above market or fair without matched comparables. Never claim scarcity, unique features, beachfront or not beachfront without unit-level evidence. Describe location and layout as potential buyer-fit mechanisms.
    - Replace every template instruction with prose; never echo instructions such as 'do not assign'.
    
    Output ONLY valid JSON. Escape any quotes inside the HTML strings properly.
    """

    logger.info(f"--- Investment Analyst: Performing JSON-Based Due Diligence on {dev_name} (Type: {listing_type}) ---")

    # Gemini has already supplied the compact Search evidence above. Keep the
    # long HTML/JSON generation on the configured MCP text model instead.
    raw_text = call_deepseek_text(
        master_prompt, max_tokens=max(DEEPSEEK_BRIEF_MAX_TOKENS, 8000), json_mode=True,
    )

    try:
        if not raw_text:
            logger.error("❌ DeepSeek returned empty response.")
            return None

        # 5. Clean & Parse JSON
        clean_json = raw_text.replace("```json", "").replace("```", "").strip()
        
        # Safely extract just the JSON object in case the writer appended text.
        match = re.search(r'\{.*\}', clean_json, re.DOTALL)
        if match:
            clean_json = match.group(0)
            
        try:
            data = json.loads(clean_json)
        except json.JSONDecodeError as first_error:
            # Streaming responses occasionally contain the complete analysis
            # but malformed JSON escaping around long HTML attributes. Ask the
            # same writer for a format-only repair rather than falling back to
            # the brochure summary; preserve the existing prose verbatim.
            repair_prompt = f"""Re-encode the following investment-brief response as one valid JSON object. Preserve the existing wording and HTML; do not add, remove, summarize, or change any substantive claim. Escape quotes and newlines correctly. Return only JSON with the same keys.

INVALID RESPONSE:
{raw_text}
"""
            repaired = call_deepseek_text(
                repair_prompt, max_tokens=DEEPSEEK_BRIEF_MAX_TOKENS,
                json_mode=True,
            )
            repaired = (repaired or "").replace("```json", "").replace("```", "").strip()
            repaired_match = re.search(r"\{[\s\S]*\}", repaired)
            if repaired_match:
                repaired = repaired_match.group(0)
            try:
                data = json.loads(repaired)
            except json.JSONDecodeError:
                logger.error(
                    "Brief JSON repair failed after %s: %s",
                    first_error, repaired[:200],
                )
                return None

        missing_sections = _missing_brief_sections(data, listing_type)
        if missing_sections:
            logger.warning(
                "Investment writer omitted required memo sections for %s: %s; requesting one completion pass.",
                dev_name, missing_sections,
            )
            completion_prompt = f"""The previous valid JSON draft omitted required sections: {", ".join(missing_sections)}.

Rewrite the memo as a complete output, preserving useful prior analysis and completing every missing section. Do not return a source-only summary.

REQUIRED ANALYSIS SECTIONS: Analyst Verdict with two paragraphs; Bull Case; Bear Case; Valuation & Yield Logic with Entry Basis, Rental Demand and Asset Differentiation; Location Maturity; {risk_block_title}; Status.
REQUIRED SUMMARY SECTIONS: Asset Profile, Financial Logic, Location Alpha, Risk Assessment.

ASSET DATA:
{json.dumps(development_payload, ensure_ascii=False)}

DATED CITY RESEARCH:
{json.dumps(writer_city_context, ensure_ascii=False)}

GROUNDED SEARCH EVIDENCE:
{search_context}

Keep the original visual structure and concise writing. No unsupported price-premium, rarity, guaranteed demand, or numeric-return claims. Do not replace analysis with disclaimers. Return ONLY a valid JSON object with the original schema: analysis_html, executive_summary_html, metadata, research_sources.

PREVIOUS DRAFT:
{json.dumps(data, ensure_ascii=False)}
"""
            repaired_text = call_deepseek_text(
                completion_prompt,
                max_tokens=max(DEEPSEEK_BRIEF_MAX_TOKENS, 8000),
                json_mode=True,
            )
            repaired_text = (repaired_text or "").replace("```json", "").replace("```", "").strip()
            repaired_match = re.search(r"\{[\s\S]*\}", repaired_text)
            if repaired_match:
                repaired_text = repaired_match.group(0)
            try:
                repaired_data = json.loads(repaired_text)
            except (TypeError, ValueError) as exc:
                logger.error("Investment memo completion JSON invalid: %s", exc)
                return None
            still_missing = _missing_brief_sections(repaired_data, listing_type)
            if still_missing:
                logger.error(
                    "Investment memo completion remains incomplete for %s: %s",
                    dev_name, still_missing,
                )
                return None
            data = repaired_data

        final_html = data.get("analysis_html", "")
        summary_html = data.get("executive_summary_html", "")
        metadata = data.get("metadata", {})
        
        rating = _normalize_rating(metadata.get("rating_tier"))
        score = metadata.get("alpha_score", 0)
        delivery_date = metadata.get("delivery_date_display", "N/A")
        final_dev_name = (
            _usable_developer_name(metadata.get("developer_name_final"))
            or developer_profile_struct["name"]
        )
        
        developer_profile_struct['name'] = final_dev_name

        final_html = _clean_and_validate_html(final_html, "Investment Thesis", apply_wrapper=True)
        summary_html = _clean_and_validate_html(summary_html, "Executive Summary", apply_wrapper=True)
        final_html = _sanitize_unbacked_returns(final_html, development_payload.get("investment_metrics") or [])
        summary_html = _sanitize_unbacked_returns(summary_html, development_payload.get("investment_metrics") or [])
        final_html = _finalize_asset_language(final_html, entry_basis_text)
        summary_html = _finalize_asset_language(summary_html, entry_basis_text)
        official_adverse_sources = _official_sources(
            research_sources, search_result["grounding_urls"], adverse=True,
        )
        final_html, thesis_sanitized = _sanitize_unverified_adverse_claims(
            final_html, official_adverse_sources,
        )
        summary_html, summary_sanitized = _sanitize_unverified_adverse_claims(
            summary_html, official_adverse_sources,
        )
        if is_resale:
            # The condition panel is a concrete underwriting task, not an
            # invitation for allegations or repeated source-policy boilerplate.
            soup = BeautifulSoup(final_html, "html.parser")
            for heading in soup.find_all("h4"):
                if "Asset Condition & Legal" in heading.get_text():
                    paragraph = heading.find_next_sibling("p")
                    if paragraph is not None:
                        _set_rewritten_element(soup, paragraph, risk_block_instruction)
            final_html = str(soup)
        unit_prices = development_payload.get("unit_prices") or []
        representative_typologies = isinstance(unit_prices, list) and any(
            isinstance(unit, dict) and unit.get("_representative_typology")
            for unit in unit_prices
        )
        final_html, thesis_source_claims_sanitized = _sanitize_contradictory_source_claims(
            final_html,
            developer_profile_struct,
            source_description,
            source_total_units,
            representative_typologies,
        )
        summary_html, summary_source_claims_sanitized = _sanitize_contradictory_source_claims(
            summary_html,
            developer_profile_struct,
            source_description,
            source_total_units,
            representative_typologies,
        )

        return {
            "html": final_html,
            "summary_html": summary_html,
            "rating": rating,
            "rating_score": score,
            "rating_reason": "Analysis complete.", 
            "developer_name": final_dev_name,
            "developer_details": developer_profile_struct,
            "delivery_date": delivery_date,
            "calculated_pps_avg": pps_avg_val,
            "calculated_pps_min": pps_min_val,
            "total_units": source_total_units,
            "total_units_source": source_total_units_source,
            "research_sources": research_sources,
            "city_research": city_research,
            "unverified_adverse_claims_removed": (
                thesis_sanitized or summary_sanitized
            ),
            "source_claims_sanitized": (
                thesis_source_claims_sanitized or summary_source_claims_sanitized
            ),
        }

    except json.JSONDecodeError as e:
        logger.error(f"❌ JSON Parse Failed: {e}")
        logger.error(f"Raw Output start: {raw_text[:200]}...")
        return None
    except Exception as e:
        logger.error(f"❌ General Error during generation: {e}")
        return None


# --- Main Execution ---
def main(args):
    client = get_qdrant_client()
    
    payload_selector = [
        "development_name", "city", "sold_percentage", "developer_name",
        "price_usd_min", "total_area_m2_min", "price_usd_range_display",
        "inventory_analysis_summary", "location_features", 
        "visual_intelligence_summary", "developer_profile_url", "unit_prices",
        "total_units", "total_units_source", "project_description", "description",
        "completed_projects", "developer_experience_years",
        "delivery_status_text", "delivery_date", "listing_type"
    ]

    search_filter = None
    if args.development:
        search_filter = models.Filter(
            must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development))]
        )
    
    records, _ = client.scroll(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
        scroll_filter=search_filter,
        limit=args.limit,
        with_payload=payload_selector
    )

    if not records:
        logger.info("No records found.")
        return

    for record in records:
        try:
            result = generate_investment_brief(record.payload)
            if result:
                logger.info(f"✅ Rated {record.payload.get('development_name')}: {result['rating']} ({result['rating_score']}/100)")
                
                # Update Qdrant
                client.set_payload(
                    collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                    points=[record.id],
                    payload={
                        "investment_thesis_html": result['html'],
                        "investment_summary_html": result['summary_html'],
                        "investment_confidence_tier": result['rating'],
                        "investment_rating_score": result['rating_score'],
                        "investment_thesis_updated_at": datetime.now().isoformat(),
                        "developer_name": result['developer_name'],
                        "developer_details": result['developer_details'], # Saves as Struct
                        "delivery": result['delivery_date'],
                        "delivery_date": result['delivery_date'],
                        "delivery_status_text": result['delivery_date'],
                        "price_per_m2_avg_usd": result['calculated_pps_avg'],
                        "price_per_m2_min_usd": result['calculated_pps_min']
                    }
                )
            else:
                logger.warning("⚠️ Skipping update due to generation failure.")
        except Exception as e:
            logger.error(f"Error processing {record.id}: {e}")

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--development', type=str, default=None)
    parser.add_argument('--limit', type=int, default=1)
    args = parser.parse_args()
    main(args)
