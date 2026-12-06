"""Grounded Gemini research boundary for the City Intelligence release.

This module owns the qualitative city-market research that used to be performed
inside ``generate_city_page.py``.  It intentionally has no Qdrant, MCP, or
Webflow dependency: callers provide the structured snapshot context separately
and receive a small, provenance-preserving research packet.

The Google Search tool is part of the contract.  A plain Gemini response without
grounding metadata is retained as an unverified draft and must not be promoted
as the final research release.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Iterable, Mapping
from urllib.request import Request, urlopen
from urllib.parse import urlsplit, urlunsplit


# Match the legacy city generator's .env behavior, but resolve the file from
# this repository so the research CLI works regardless of the caller's cwd.
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
except ImportError:
    pass


RESEARCH_PACKET_VERSION = "city-market-research.v1"
PROMPT_VERSION = "city-market-research-prompt.v8"
# The neighborhood vocabulary is the model's knowledge, not the catalog's zone
# strings (which carry rows like "Unspecified").  It is resolved once per city,
# cached, and then refreshed by the grounded research pass.
TAXONOMY_VERSION = "city-neighborhood-taxonomy.v1"
# One call per city, cached, so this can afford the stronger model: the cheaper
# flash model conflates neighbouring Riviera Maya towns (Aldea Zama and La
# Veleta are Tulum) and misplaces colonias, and search grounding does not fix it.
TAXONOMY_MODEL = os.getenv("GEMINI_CITY_TAXONOMY_MODEL", "gemini-2.5-pro")
DEFAULT_TAXONOMY_CACHE = (
    Path(__file__).resolve().parents[1] / "data" / "city_neighborhood_taxonomy.json"
)
DEFAULT_NEWS_DAYS = 30
MAX_NEWS_DAYS = 30
DEFAULT_MODEL = os.getenv(
    "GEMINI_CITY_BRIEF_MODEL",
    os.getenv("MCP_GEMINI_SEARCH_MODEL", "gemini-2.5-flash"),
)

OFFICIAL_HOST_SUFFIXES = (".gov", ".gob.mx", ".gov.mx")
UNTRUSTED_HOSTS = frozenset(
    {
        "reddit.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "yelp.com",
        "tripadvisor.com",
        "airbnb.com",
        "google.com",
    }
)

# Recent-news cards are for investable local developments, not travel discovery.
# Keep this block deliberately conservative: a current accommodation listicle is
# still not an economic or real-estate news item just because it mentions the
# city and has a fresh timestamp.
NEWS_EXCLUDED_RE = re.compile(
    r"\b(?:airbnb|tripzilla|expedia|booking(?:\.com)?|"
    r"tripadvisor|viator|travel guide|gu[ií]a de viaje|where to stay|"
    r"vacation rental|holiday rental|accommodation|lodging|top\s+\d+|"
    r"best\s+\d+|stays?|reservar tickets|tours?|facebook|instagram|"
    r"linkedin|youtube|real estate curators|l'agence|mdos club)\b",
    re.IGNORECASE,
)
NEWS_HOSPITALITY_RE = re.compile(
    r"\b(?:hotel(?:es)?|hotels?|resort(?:s)?|habitaciones|rooms?)\b",
    re.IGNORECASE,
)
NEWS_PUBLIC_INVESTMENT_CONTEXT_RE = re.compile(
    r"\b(?:infrastructure|infraestruct|public works|obras?|road|roads|"
    r"highway|carretera|coastal road|lagoon road|access|acceso|utilities|"
    r"servicios|water|agua|sewer|drainage|pluvial|investment|inversi[oó]n|"
    r"government|gobierno|municip|ayuntamiento|policy|pol[ií]tica|zoning|"
    r"zonific|pdu|poel|employment|empleo|workforce|labor|laboral|economic|"
    r"econom[ií]a|development|desarrollo)\b",
    re.IGNORECASE,
)
NEWS_INVESTOR_SIGNAL_RE = re.compile(
    r"\b(?:land|tierra|regulariz|titul|legal cert|property|real estate|"
    r"inmobili|predio|parcela|parcel|land bank|landbank|low[- ]density|"
    r"uso de suelo|zoning|zonific|poel|pdu|tren maya|railway|rail|"
    r"passenger|pasaj|station|estaci[oó]n|seat|ocupaci[oó]n|"
    r"infrastructure|infraestruct|public works|obras?|drainage|pluvial|"
    r"utilities|servicios|water|agua|investment|inversi[oó]n|economic|"
    r"econom[ií]a|employment|empleo|workforce|labor|laboral|training|"
    r"upskill|capacitaci[oó]n|english language|programa|government|"
    r"gobierno|municip|ayuntamiento|community|comunidad|development|"
    r"desarrollo|tourism investment|turismo|habitaciones)\w*\b",
    re.IGNORECASE,
)
NEWS_NON_NEWS_TYPES = frozenset(
    {
        "research",
        "travel blog",
        "tourism portal",
        "tourism guide",
        "real estate portal",
        "property portal",
        "travel",
    }
)

BACALAR_NEWS_LEADS = """
For Bacalar, use these as search leads—not as facts to repeat without verification:
- AGEPRO, the Bacalar municipality, and Maya Balam: land regularization, services,
  titling, or legal certainty. The requester specifically flagged a Quinta Fuerza
  report from September 10–11, so verify that report at its original publisher or
  an official AGEPRO/Quintana Roo source;
- Tren Maya / Bacalar / Chetumal: current service, passenger, or commercial-impact
  reporting from an official operator or reputable local outlet. The requester
  flagged a September 9–10 report about low passenger counts and commercial
  impact; verify every number and do not repeat it if the source cannot be found;
- PEIIQRO or the Quintana Roo education authority in Nicolás Bravo: workforce,
  language, or human-capital initiatives. Verify the requester’s September 11
  official-government lead;
- low-density land banking or per-square-metre pricing: include only if confirmed
  by an independent news or government source; exclude property-club marketing
  such as MDOS CLUB;
- current public works, utilities, zoning, or infrastructure affecting Bacalar.
Search the original publisher or government site and return its direct article URL.
""".strip()


class GeminiResearchError(RuntimeError):
    """Raised when a Gemini research request cannot produce a packet."""


def _value(value: Any, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse the ISO timestamp shapes returned by grounded search."""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = _clean_text(value)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            # Search providers sometimes return a date-only value. Treat it as
            # UTC midnight, but do not guess at natural-language dates.
            try:
                parsed = datetime.strptime(text, "%Y-%m-%d")
            except ValueError:
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _news_window_days(value: Any) -> int:
    """Cap article recency at one month even if a caller requests a wider window."""
    try:
        return min(MAX_NEWS_DAYS, max(1, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_NEWS_DAYS


def _canonical_url(value: Any) -> str:
    if not value:
        return ""
    try:
        parsed = urlsplit(str(value).strip())
    except (TypeError, ValueError):
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme.lower(), host, path, parsed.query, ""))


def _source_id(url: str, title: str | None = None) -> str:
    key = url or title or "unknown"
    return f"gemini:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"


def _source_type(url: str, requested: Any = None) -> str:
    requested_text = _clean_text(requested)
    if requested_text:
        return requested_text
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    if host.endswith(OFFICIAL_HOST_SUFFIXES) or ".gov." in host:
        return "Regulatory"
    return "Research"


def _source_quality(url: str) -> str:
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    if _is_search_grounding_url(url):
        return "Search grounding"
    if host in UNTRUSTED_HOSTS or any(host.endswith("." + blocked) for blocked in UNTRUSTED_HOSTS):
        return "Untrusted"
    if host.endswith(OFFICIAL_HOST_SUFFIXES) or ".gov." in host:
        return "Official"
    return "Secondary"


def _is_search_grounding_url(url: Any) -> bool:
    """Return whether a URL is Google's temporary grounding redirect."""
    parsed = urlsplit(str(url or ""))
    host = parsed.netloc.lower().removeprefix("www.")
    return host in {"vertexaisearch.cloud.google.com", "vertexaisearch.google.com"} and (
        parsed.path.startswith("/grounding-api-redirect/")
        or "grounding" in parsed.path
    )


def _resolve_grounding_url(url: Any) -> str:
    """Resolve a Gemini grounding redirect to the publisher's final URL.

    Grounding metadata intentionally exposes temporary Google redirect URLs. They
    are useful evidence, but not publishable article links. Following the redirect
    lets the release keep the evidence while presenting the original publisher URL.
    """
    candidate = _canonical_url(url)
    if not candidate or not _is_search_grounding_url(candidate):
        return candidate
    try:
        request = Request(candidate, headers={"User-Agent": "CASAMIGO city intelligence/1.0"})
        with urlopen(request, timeout=8) as response:
            resolved = _canonical_url(response.geturl())
        return resolved if resolved and not _is_search_grounding_url(resolved) else ""
    except Exception:
        return ""


def _promote_grounded_recent_news(
    raw: Mapping[str, Any],
    *,
    reference_at: datetime,
    news_days: int,
) -> list[dict[str, Any]]:
    """Recover dated article sources Gemini found but omitted from recent_news.

    Gemini sometimes places relevant, dated article evidence in ``sources`` while
    leaving ``recent_news`` empty. Only dated News/Official rows that pass the same
    investor filter and resolve to a direct publisher URL are promoted.
    """
    nested = raw.get("research_packet")
    values = nested if isinstance(nested, Mapping) else raw
    supplied = values.get("sources") or values.get("evidence") or []
    if not isinstance(supplied, list):
        return []
    cutoff = reference_at - timedelta(days=_news_window_days(news_days))
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in supplied:
        if not isinstance(item, Mapping):
            continue
        source = _source_from_mapping(item)
        if not source:
            continue
        source_type = _clean_text(item.get("source_type") or item.get("type") or source.get("source_type"))
        if not source_type or source_type.casefold() not in {"news", "official"}:
            continue
        published = _parse_timestamp(
            item.get("published_at") or item.get("publication_date") or item.get("date")
        )
        if published is None or published < cutoff or published > reference_at:
            continue
        if not _is_investor_news_candidate(item, source):
            continue
        direct_url = _resolve_grounding_url(source.get("public_url"))
        if not direct_url or _is_search_grounding_url(direct_url):
            continue
        quality = _source_quality(direct_url)
        if quality in {"Untrusted", "Search grounding"}:
            continue
        key = direct_url or str(source.get("title") or "")
        if key in seen:
            continue
        seen.add(key)
        promoted = dict(item)
        promoted["url"] = direct_url
        promoted["public_url"] = direct_url
        promoted["published_at"] = published.isoformat().replace("+00:00", "Z")
        promoted["source_quality"] = quality
        promoted.setdefault("source_type", source_type)
        promoted.setdefault("publisher", source.get("publisher"))
        promoted.setdefault("relevance_note", source.get("relevance_note"))
        result.append(promoted)
    return result


def _is_investor_news_candidate(raw: Mapping[str, Any], source: Mapping[str, Any]) -> bool:
    """Reject consumer travel/listicle material before it reaches the brochure."""
    text = " ".join(
        str(raw.get(key) or "")
        for key in (
            "title",
            "headline",
            "publisher",
            "source",
            "organization",
            "category",
            "topic",
            "relevance_note",
            "note",
            "summary",
        )
    )
    if NEWS_EXCLUDED_RE.search(text):
        return False
    # A public-works or investment article may mention hotels as the affected
    # asset base. Reject accommodation-only material, not every article that
    # happens to use the word "hotel".
    if NEWS_HOSPITALITY_RE.search(text) and not NEWS_PUBLIC_INVESTMENT_CONTEXT_RE.search(text):
        return False
    source_type = _clean_text(raw.get("source_type") or raw.get("type") or source.get("source_type"))
    if source_type and source_type.casefold() in NEWS_NON_NEWS_TYPES:
        return False
    return bool(NEWS_INVESTOR_SIGNAL_RE.search(text))


def _source_from_mapping(raw: Mapping[str, Any], *, fallback_title: str | None = None) -> dict[str, Any] | None:
    url = _canonical_url(
        raw.get("public_url")
        or raw.get("url")
        or raw.get("link")
        or raw.get("uri")
    )
    title = _clean_text(raw.get("title") or raw.get("name") or fallback_title)
    if not url and not title:
        return None
    source_id = _clean_text(
        raw.get("source_id") or raw.get("internal_id") or raw.get("id")
    ) or _source_id(url, title)
    row: dict[str, Any] = {
        "internal_id": source_id,
        "title": title or url,
        "source_type": _source_type(url, raw.get("source_type") or raw.get("type")),
        "source_quality": _source_quality(url) if url else "Unverified",
    }
    if url:
        row["public_url"] = url
    for output_key, aliases in {
        "publisher": ("publisher", "source", "organization"),
        "published_at": ("published_at", "publication_date", "date"),
        "relevance_note": ("relevance_note", "investor_summary", "note", "summary"),
    }.items():
        text = _clean_text(next((raw.get(key) for key in aliases if raw.get(key)), None))
        if text:
            row[output_key] = text
    return row


def _grounding_sources(response: Any) -> list[dict[str, Any]]:
    """Extract Google Search grounding chunks from SDK objects or test doubles."""
    roots = [response]
    candidates = _value(response, "candidates") or []
    if not isinstance(candidates, (list, tuple)):
        candidates = [candidates]
    roots.extend(candidates)

    result: list[dict[str, Any]] = []
    for root in roots:
        metadata = _value(root, "grounding_metadata") or _value(root, "groundingMetadata")
        if not metadata:
            continue
        chunks = _value(metadata, "grounding_chunks") or _value(metadata, "groundingChunks") or []
        for chunk in chunks:
            web = _value(chunk, "web") or _value(chunk, "source")
            if not web:
                continue
            source = _source_from_mapping(
                {
                    "url": _value(web, "uri") or _value(web, "url"),
                    "title": _value(web, "title") or _value(web, "name"),
                }
            )
            if source:
                result.append(source)
    return result


def _unique_sources(sources: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in sources:
        source = _source_from_mapping(raw)
        if not source:
            continue
        key = str(source.get("public_url") or source.get("internal_id"))
        if key in seen:
            continue
        seen.add(key)
        result.append(source)
    return result


def _parse_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    text = str(value or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        # Gemini occasionally surrounds valid JSON with one sentence.  Extract
        # only the outer object rather than accepting arbitrary prose as data.
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise GeminiResearchError("Gemini returned no JSON object") from exc
        try:
            parsed = json.loads(text[start : end + 1])
        except (TypeError, ValueError, json.JSONDecodeError) as nested_exc:
            raise GeminiResearchError("Gemini returned invalid research JSON") from nested_exc
    if not isinstance(parsed, Mapping):
        raise GeminiResearchError("Gemini research response must be a JSON object")
    return dict(parsed)


# A Spanish translation failure aborts the whole City refresh, so a provider
# capacity spike (Gemini 503 UNAVAILABLE / 429 RESOURCE_EXHAUSTED) must be
# retried here instead of being treated as a content failure.
TRANSLATION_ATTEMPTS = max(1, int(os.getenv("CITY_BRIEF_TRANSLATION_ATTEMPTS", "4") or 4))
_TRANSIENT_MODEL_ERROR_TOKENS = (
    "unavailable",
    "resource_exhausted",
    "resourceexhausted",
    "deadline_exceeded",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "too many requests",
    "overloaded",
    "temporarily",
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "connection error",
    " 429",
    " 500",
    " 502",
    " 503",
    " 504",
)
_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


def _is_transient_model_error(exc: BaseException) -> bool:
    """True for provider-side capacity or transport errors that are worth retrying."""
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in _TRANSIENT_STATUS_CODES:
        return True
    text = f" {str(exc).casefold()} "
    return any(token in text for token in _TRANSIENT_MODEL_ERROR_TOKENS)


def translate_text_batch_to_spanish(
    values: list[str],
    *,
    api_key: str | None = None,
    client: Any = None,
    model: str | None = None,
    localize: bool = False,
) -> list[str]:
    """Translate one bounded batch of visible City Brief text to Mexican Spanish.

    ``localize=True`` asks for a rewrite in a Mexican writer's own voice rather
    than a translation: same facts, natural Mexican phrasing and vocabulary.

    The caller sends plain strings rather than HTML so markup and link targets
    cannot be rewritten by the model. Missing translations fail closed.
    """
    if not values:
        return []
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise TypeError("values must be a list of strings")
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise GeminiResearchError("google-genai is required to translate the City Brief") from exc

    resolved_api_key = api_key or os.getenv("GEMINI_API_KEY")
    if client is None:
        if not resolved_api_key:
            raise GeminiResearchError("GEMINI_API_KEY is required to generate the Spanish City Brief")
        client = genai.Client(api_key=resolved_api_key)
    inputs = {str(index): value for index, value in enumerate(values)}
    prompt = f"""
Translate every value in this JSON object into clear, professional Mexican Spanish
for a Riviera Maya real-estate investment brief. Return only a JSON object with
exactly the same string keys and one translated string per key.

Rules:
- Preserve all numbers, dates, prices, percentages, units, and meaning exactly.
- Keep development names, city/neighborhood names, brand names, and official
  organization names unchanged unless they have a well-known Spanish form.
- Do not add, remove, summarize, or qualify claims; translate only.
- Some values may be short labels, single words, or article descriptions.

JSON:
{json.dumps(inputs, ensure_ascii=False)}
""".strip()
    if localize:
        prompt = f"""
You are a Mexican real-estate writer who lives in the Riviera Maya. Rewrite every
value in this JSON object in Mexican Spanish, as you would have written it
yourself for Mexican and Latin American readers of a property-investment guide.
It must read as original Spanish written by a Mexican, never as a translation.
Return only a JSON object with exactly the same string keys and one string per key.

Rules:
- Write naturally: restructure sentences, change word order and rhythm freely.
  Avoid calques and anglicisms ("aplicar" for apply, "basado en", "hacer
  sentido", "en orden de", stacked passives, English punctuation habits).
- Use Mexican vocabulary, not Spain's: departamento, recámara, predio,
  fraccionamiento, enganche, escrituración, fideicomiso, plusvalía, preventa,
  reventa, renta vacacional; never piso, ordenador, coger, vosotros.
- You are the local advisor, not a buyer: write about buyers in the third person
  ("los compradores extranjeros"), never "nosotros" for them.
- Address the reader as usted: warm, direct and professional, like a trusted
  local advisor, not a brochure.
- Keep every fact exact: numbers, dates, prices, currencies, percentages, units.
- Keep development names, city/neighborhood names, brand names and official
  organization names unchanged unless they have a well-known Spanish form.
- Do not add claims, opinions or information that is not in the source, and do
  not drop any.
- Values are fragments of one document, split around links and emphasis; a value
  may start or end mid-sentence. Keep each one joinable with its neighbours and
  keep short labels short.

JSON:
{json.dumps(inputs, ensure_ascii=False)}
""".strip()
    last_error: Exception | None = None
    for attempt in range(TRANSLATION_ATTEMPTS):
        try:
            response = client.models.generate_content(
                model=model or DEFAULT_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.4 if localize else 0,
                ),
            )
            translated = _parse_json_object(_value(response, "text"))
            break
        except GeminiResearchError:
            # A response-shape failure is retried by the caller with smaller
            # sub-batches; it is not a provider capacity problem.
            raise
        except Exception as exc:
            last_error = exc
            if attempt + 1 >= TRANSLATION_ATTEMPTS or not _is_transient_model_error(exc):
                raise GeminiResearchError(f"Spanish City Brief translation failed: {exc}") from exc
            time.sleep(min(20, 2 ** (attempt + 1)))
    else:  # pragma: no cover - the loop raises on its final attempt
        raise GeminiResearchError(f"Spanish City Brief translation failed: {last_error}") from last_error

    result = []
    for key in inputs:
        value = translated.get(key)
        if not isinstance(value, str) or not value.strip():
            raise GeminiResearchError(f"Spanish City Brief translation omitted text key {key}")
        result.append(value.strip())
    return result


def _city_key(city_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(city_name or "").strip().casefold()).strip("-")


def build_taxonomy_prompt(city_name: str, *, year: int | None = None) -> str:
    """Build the ungrounded neighborhood-taxonomy prompt without calling Gemini.

    This pass answers a knowledge question ("which neighborhoods matter here for
    a property investor?") so the grounded pass can refresh those places instead
    of researching a city in the abstract or inheriting the catalog's zone
    strings.
    """
    current_year = year or datetime.now(timezone.utc).year
    return f"""
You are a senior real-estate analyst who knows {city_name}, Quintana Roo, Mexico.
As of {current_year}, list the neighborhoods, colonias, and gated communities that
actually matter to a property investor in {city_name}.

Answer from your own knowledge of the city. Do not search, do not invent places
that do not exist, and do not list portal categories, postal zones, or a whole
municipality. Prefer the 6 to 10 places a buyer, broker, or appraiser would
compare against each other, and say in one short line what each one is and who
buys there. Use the name locals use.

Return a RAW JSON OBJECT only:
{{"neighborhoods": [{{"name": "Neighborhood", "role": "one short line"}}]}}
""".strip()


def _normalize_taxonomy(raw: Mapping[str, Any]) -> list[dict[str, str]]:
    rows = raw.get("neighborhoods")
    if not isinstance(rows, list):
        return []
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        if isinstance(row, str):
            name, role = row, ""
        elif isinstance(row, Mapping):
            name = _clean_text(row.get("name")) or ""
            role = _clean_text(row.get("role") or row.get("why") or "") or ""
        else:
            continue
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        normalized.append({"name": name, "role": role})
    return normalized[:12]


def load_neighborhood_taxonomy(
    city_name: str,
    *,
    cache_path: Path | str = DEFAULT_TAXONOMY_CACHE,
) -> dict[str, Any] | None:
    """Read the cached taxonomy for a city, if it is current."""
    path = Path(cache_path)
    if not path.exists():
        return None
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cached, Mapping) or cached.get("version") != TAXONOMY_VERSION:
        return None
    entry = (cached.get("cities") or {}).get(_city_key(city_name))
    if not isinstance(entry, Mapping) or not entry.get("neighborhoods"):
        return None
    return dict(entry)


def resolve_neighborhood_taxonomy(
    city_name: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    client: Any = None,
    cache_path: Path | str = DEFAULT_TAXONOMY_CACHE,
    refresh: bool = False,
    write_cache: bool = True,
) -> dict[str, Any]:
    """Return the investor-relevant neighborhood list for a city, cached per city.

    The list is deliberately sticky: it is regenerated only when asked, so a
    weekly research refresh updates facts about these places instead of
    renaming the page's neighborhoods every week.
    """
    if not refresh:
        cached = load_neighborhood_taxonomy(city_name, cache_path=cache_path)
        if cached is not None:
            return cached

    resolved_model = model or TAXONOMY_MODEL
    client, types = _gemini_client(api_key, client)
    response = client.models.generate_content(
        model=resolved_model,
        contents=build_taxonomy_prompt(city_name),
        config=types.GenerateContentConfig(temperature=0.2),
    )
    neighborhoods = _normalize_taxonomy(_parse_json_object(_value(response, "text")))
    if not neighborhoods:
        raise GeminiResearchError(f"Gemini returned no neighborhoods for {city_name}")

    entry = {
        "city": city_name,
        "version": TAXONOMY_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "model": resolved_model,
        "neighborhoods": neighborhoods,
    }
    if write_cache:
        _write_taxonomy_cache(city_name, entry, cache_path=cache_path)
    return entry


def _write_taxonomy_cache(
    city_name: str,
    entry: Mapping[str, Any],
    *,
    cache_path: Path | str,
) -> None:
    path = Path(cache_path)
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = {}
    if not isinstance(cached, Mapping) or cached.get("version") != TAXONOMY_VERSION:
        cached = {"version": TAXONOMY_VERSION, "cities": {}}
    cities = dict(cached.get("cities") or {})
    cities[_city_key(city_name)] = dict(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps({"version": TAXONOMY_VERSION, "cities": cities}, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def build_research_prompt(
    city_name: str,
    neighborhood_names: Iterable[str] = (),
    *,
    market_context: Mapping[str, Any] | None = None,
    year: int | None = None,
    news_days: int = DEFAULT_NEWS_DAYS,
) -> str:
    """Build the preserved city-market research prompt without calling Gemini."""
    current_year = year or datetime.now(timezone.utc).year
    neighborhoods = [str(name).strip() for name in neighborhood_names if str(name).strip()]
    neighborhood_text = ", ".join(neighborhoods[:18]) or city_name
    context = dict(market_context or {})
    context_json = json.dumps(context, ensure_ascii=False, sort_keys=True, default=str)
    resolved_news_days = _news_window_days(news_days)
    news_cutoff = (
        datetime.now(timezone.utc) - timedelta(days=resolved_news_days)
    ).date().isoformat()
    city_focus = (
        f"\n\n{BACALAR_NEWS_LEADS}\n"
        if city_name.strip().casefold() == "bacalar"
        else ""
    )
    return f"""
You are a senior real-estate market analyst preparing a grounded city-market brief
for institutional investors, international buyers, retirees, and local brokers.
Research **{city_name}, Quintana Roo, Mexico** using Google Search grounding.
The current research year is {current_year}. Do not invent facts, citations,
statistics, absorption rates, availability, or legal conclusions.

The structured MCP snapshot is supplied only as quantitative context. Treat it as
the numeric source of truth, do not replace its values, and do not turn missing MCP
fields into a market risk or a market opportunity:
{context_json}

Neighborhoods that matter to investors in {city_name}: {neighborhood_text}
Update these places from the search. Do not add or rename neighborhoods: this
list is the page's vocabulary, so report anything outside it in "gaps" instead.

Search and compare:
1. Government and official planning/regulatory sources: PDU or zoning changes,
   SEDETUS housing indicators, PIMUS/mobility, infrastructure and public works.
2. Market reality: tourism and economic demand, hotel/vacation-rental context,
   buyer segments, construction/supply cycle, and credible market commentary.
3. Neighborhood updates: for each neighborhood above, what changed that an
   investor should know — price direction, supply, infrastructure, services,
   regulation — with the source, the period the source states, and the same
   qualifier the source uses (asking price is not a sale price). Skip a
   neighborhood when the search adds nothing new about it.
     4. Recent local news for investors: search specifically for reported developments
   in local politics, municipal and Quintana Roo government, land regularization,
   infrastructure and utilities, public works, Tren Maya/economic performance,
   zoning/POEL/PDU, construction, workforce, tourism investment, and real-estate
    conditions. Only include items published or updated on/after {news_cutoff}
    (the last {resolved_news_days} days). Prefer primary government sources,
    local political/news outlets, and credible local reporting.
     {city_focus}
     Run a separate search for each city-specific lead and return every distinct,
     eligible article you can verify. Aim for 3–5 recent_news items when the search
     supports them; never pad the list with weak, duplicated, undated, or indirect
     sources. A hotel or tourism reference is allowed only when the article reports
     public infrastructure, policy, investment, employment, or measurable economic
     impact—not accommodation promotion.
    HARD EXCLUSIONS: never include Airbnb or hotel pages, accommodation or travel
   guides, "best/top" lists, vacation-rental roundups, property listings,
   developer marketing, generic SEO pages, or undated background research. A
   tourism item is eligible only when it reports a public policy, investment,
   infrastructure, employment, or measurable economic development event.
     Every recent_news item must have a real publisher, canonical public article URL,
     an exact publication date, and a concise investor relevance note. Do not
     treat a Google grounding redirect as the publisher's canonical URL. If no item
     passes all date, source, and relevance checks, return an empty recent_news
     array and explain the gap. Before returning an empty array, inspect the dated
     article sources you found: an eligible dated article belongs in recent_news
     even when the Google grounding metadata also contains a temporary redirect.

Return a RAW JSON OBJECT only. Every **TAILWIND**, **HEADWIND**, and material research
claim must identify one or more source URLs when possible. Keep research claims
distinct from MCP metrics. Use this shape:
{{
  "market_state": "1-3 word posture",
  "market_thesis": "short current city-market thesis",
  "investment_position": "concise investor posture and next actions",
  "deep_market_context": "detailed market analysis",
  "regulatory_outlook": "planning, infrastructure, and regulatory analysis",
  "tailwinds": [{{"text": "city-market force", "source_urls": ["https://..."]}}],
   "headwinds": [{{"text": "city-market risk", "source_urls": ["https://..."]}}],
   "neighborhood_analysis": {{"Neighborhood": {{"text": "specific interpretation", "source_urls": ["https://..."]}}}},
     "recent_news": [{{"title": "headline", "publisher": "publisher", "url": "https://canonical-publisher-article", "published_at": "YYYY-MM-DD", "category": "Policy|Infrastructure|Economy|Tourism|Real estate|Construction", "relevance_note": "2-3 sentences: what changed, the evidence or measurable detail, and the direct investor implication or risk", "source_type": "News|Official"}}],
   "sources": [{{"title": "source title", "publisher": "publisher", "url": "https://...", "published_at": "date", "source_type": "Research", "relevance_note": "why it matters"}}],
  "confidence": "High|Medium|Low",
  "gaps": ["claim that could not be verified"]
}}
""".strip()


def _claim_list(value: Any, sources: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    source_by_url = {
        str(source.get("public_url")): str(source.get("internal_id"))
        for source in sources
        if source.get("public_url") and source.get("internal_id")
    }
    all_source_ids = [str(source.get("internal_id")) for source in sources if source.get("internal_id")]
    result: list[dict[str, Any]] = []
    if not isinstance(value, list):
        return result
    # Preserve every model-supplied force.  The page no longer hides the
    # remainder behind a modal, so truncating here would silently lose claims
    # before rendering.
    for raw in value:
        if isinstance(raw, Mapping):
            text = _clean_text(raw.get("text") or raw.get("claim") or raw.get("content") or raw.get("summary"))
            raw_ids = raw.get("source_ids") or raw.get("evidence_ids") or []
            raw_urls = raw.get("source_urls") or raw.get("urls") or []
            ids = [str(item) for item in raw_ids if str(item).strip()]
            ids.extend(source_by_url[str(url)] for url in raw_urls if str(url) in source_by_url)
        else:
            text = _clean_text(raw)
            ids = []
        if not text:
            continue
        result.append({"text": text, "source_ids": sorted(set(ids or all_source_ids))})
    return result


def _normalize_neighborhood_analysis(value: Any, sources: list[Mapping[str, Any]]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    if not isinstance(value, Mapping):
        return {}, {}
    source_by_url = {
        str(source.get("public_url")): str(source.get("internal_id"))
        for source in sources
        if source.get("public_url") and source.get("internal_id")
    }
    all_ids = [str(source.get("internal_id")) for source in sources if source.get("internal_id")]
    text_map: dict[str, str] = {}
    claim_map: dict[str, dict[str, Any]] = {}
    for name, raw in value.items():
        if isinstance(raw, Mapping):
            text = _clean_text(raw.get("text") or raw.get("analysis") or raw.get("content"))
            ids = [str(item) for item in raw.get("source_ids") or [] if str(item).strip()]
            ids.extend(source_by_url[str(url)] for url in raw.get("source_urls") or [] if str(url) in source_by_url)
        else:
            text = _clean_text(raw)
            ids = []
        if text:
            key = str(name).strip()
            text_map[key] = text
            claim_map[key] = {"text": text, "source_ids": sorted(set(ids or all_ids))}
    return text_map, claim_map


def _news_list(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _normalize_recent_news(
    value: Any,
    sources: list[Mapping[str, Any]],
    *,
    reference_at: datetime,
    news_days: int,
) -> list[dict[str, Any]]:
    """Keep only dated, recent news from the model response."""
    source_by_url = {
        str(source.get("public_url")): str(source.get("internal_id"))
        for source in sources
        if source.get("public_url") and source.get("internal_id")
    }
    cutoff = reference_at - timedelta(days=_news_window_days(news_days))
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in _news_list(value):
        published = _parse_timestamp(
            raw.get("published_at") or raw.get("publication_date") or raw.get("date")
        )
        observed = _parse_timestamp(raw.get("observed_at") or raw.get("timestamp"))
        # Article recency is based on its publication date, never on the date
        # the pipeline happened to rediscover or ingest an old URL.
        if published is None or published < cutoff or published > reference_at:
            continue
        timestamp = published
        source = _source_from_mapping(raw)
        if not source:
            continue
        if not _is_investor_news_candidate(raw, source):
            continue
        if not source.get("publisher"):
            continue
        url = str(source.get("public_url") or "")
        # Google grounding chunks are evidence for the answer, not publishable
        # article links. Recent-news cards require a direct canonical URL from
        # the publisher and must not promote social/consumer travel sources.
        if not url or _is_search_grounding_url(url):
            continue
        if source.get("source_quality") in {"Untrusted", "Search grounding"}:
            continue
        key = url or f"{source.get('title')}|{timestamp.isoformat()}"
        if key in seen:
            continue
        seen.add(key)
        row: dict[str, Any] = {
            "title": source["title"],
            "source_type": _clean_text(raw.get("source_type") or raw.get("type")) or "News",
            "internal_id": source["internal_id"],
            "published_at": published.isoformat().replace("+00:00", "Z"),
            "observed_at": (
                observed or timestamp
            ).isoformat().replace("+00:00", "Z"),
            "source_quality": source.get("source_quality") or "Unverified",
        }
        for key_name, aliases in {
            "publisher": ("publisher", "source", "organization"),
            "public_url": ("public_url", "url", "link", "uri"),
            "relevance_note": ("relevance_note", "note", "summary"),
            "investor_summary": ("investor_summary", "relevance_note", "note", "summary"),
            "category": ("category", "topic"),
            "development_name": ("development_name", "listing"),
        }.items():
            text = _clean_text(
                next((raw.get(alias) for alias in aliases if raw.get(alias)), None)
            )
            if text:
                row[key_name] = text
        if row.get("public_url"):
            row["public_url"] = _canonical_url(row["public_url"])
            source_id = source_by_url.get(row["public_url"])
            if source_id:
                row["source_ids"] = [source_id]
        result.append(row)
    return sorted(
        result,
        key=lambda item: item.get("published_at") or item.get("observed_at") or "",
        reverse=True,
    )


def normalize_city_research(
    raw: Mapping[str, Any],
    *,
    city_name: str,
    model: str = DEFAULT_MODEL,
    generated_at: Any = None,
    grounding_sources: Iterable[Mapping[str, Any]] = (),
    news_days: int = DEFAULT_NEWS_DAYS,
) -> dict[str, Any]:
    """Normalize a Gemini JSON response or fixture into a provenance packet."""
    if not isinstance(raw, Mapping):
        raise TypeError("research response must be a mapping")
    nested = raw.get("research_packet")
    values = dict(nested) if isinstance(nested, Mapping) else dict(raw)
    grounding_source_list = [
        item for item in grounding_sources if isinstance(item, Mapping)
    ]
    supplied_sources = values.get("sources") or values.get("evidence") or []
    if not isinstance(supplied_sources, list):
        supplied_sources = []
    raw_news = values.get("recent_news")
    if not isinstance(raw_news, list):
        raw_news = values.get("news")
    if not isinstance(raw_news, list):
        raw_news = values.get("researched_news")
    news_source_rows = [
        source
        for source in (_source_from_mapping(item) for item in _news_list(raw_news))
        if source
    ]
    sources = _unique_sources(
        [item for item in supplied_sources if isinstance(item, Mapping)]
        + grounding_source_list
        + news_source_rows
    )
    grounding_count = len(grounding_source_list)
    # Supplied URLs are useful provenance, but they do not prove that Gemini's
    # answer was produced with Google Search grounding.  Only SDK grounding
    # chunks can promote a packet to the grounded state.
    status = "grounded" if grounding_count else "unverified_draft"
    neighborhood_text, neighborhood_claims = _normalize_neighborhood_analysis(
        values.get("neighborhood_analysis"), sources
    )
    generated = _clean_text(generated_at) or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    reference_at = _parse_timestamp(generated) or datetime.now(timezone.utc)
    recent_news = _normalize_recent_news(
        raw_news,
        sources,
        reference_at=reference_at,
        news_days=news_days,
    )
    packet = {
        "research_packet_version": RESEARCH_PACKET_VERSION,
        "research_status": status,
        "city_name": city_name,
        "provider": "Google Gemini",
        "model": model,
        "prompt_version": PROMPT_VERSION,
        "generated_at": generated,
        "grounding_source_count": grounding_count,
        "market_state": _clean_text(values.get("market_state") or values.get("market_outlook")),
        "market_thesis": _clean_text(values.get("market_thesis") or values.get("macro_analysis")),
        "investment_position": _clean_text(values.get("investment_position") or values.get("conclusion")),
        "deep_market_context": _clean_text(values.get("deep_market_context") or values.get("macro_analysis")),
        "regulatory_outlook": _clean_text(values.get("regulatory_outlook")),
        "tailwinds": _claim_list(values.get("tailwinds"), sources),
        "headwinds": _claim_list(values.get("headwinds"), sources),
        "neighborhood_tags": dict(values.get("neighborhood_tags") or {}) if isinstance(values.get("neighborhood_tags"), Mapping) else {},
        "neighborhood_analysis": neighborhood_text,
        "neighborhood_claims": neighborhood_claims,
        "news": recent_news,
        "news_window_days": _news_window_days(news_days),
        "sources": sources,
        "source_count": len(sources),
        "source_ids": [str(source.get("internal_id")) for source in sources if source.get("internal_id")],
        "confidence": _clean_text(values.get("confidence") or values.get("confidence_state")) or ("Medium" if grounding_count else "Unverified"),
        "gaps": [str(item).strip() for item in values.get("gaps") or [] if str(item).strip()],
    }
    return packet


def revalidate_recent_news(
    packet: Mapping[str, Any],
    *,
    reference_at: Any = None,
    news_days: int = DEFAULT_NEWS_DAYS,
) -> dict[str, Any]:
    """Reapply the strict publication-date window to a previously normalized packet."""
    if not isinstance(packet, Mapping):
        raise TypeError("research packet must be a mapping")
    result = dict(packet)
    reference = _parse_timestamp(reference_at or result.get("generated_at")) or datetime.now(timezone.utc)
    sources = result.get("sources") or result.get("evidence") or []
    if not isinstance(sources, list):
        sources = []
    candidate_news = result.get("news")
    if not isinstance(candidate_news, list):
        candidate_news = result.get("recent_news")
    result["news"] = _normalize_recent_news(
        candidate_news,
        [source for source in sources if isinstance(source, Mapping)],
        reference_at=reference,
        news_days=_news_window_days(news_days),
    )
    result["news_window_days"] = _news_window_days(news_days)
    return result


def _gemini_client(api_key: str | None, client: Any) -> tuple[Any, Any]:
    """Return (client, types) under the explicit GEMINI_API_KEY contract."""
    try:
        if client is None:
            from google import genai
            from google.genai import types

            resolved_api_key = api_key or os.getenv("GEMINI_API_KEY")
            if not resolved_api_key:
                raise GeminiResearchError("GEMINI_API_KEY is required for Gemini research")
            # The Google SDK prefers GOOGLE_API_KEY when both variables are
            # present. The city workflow's explicit contract is
            # GEMINI_API_KEY, so suppress the alternate name only while the
            # client is constructed, then restore the caller's environment.
            alternate_key = os.environ.pop("GOOGLE_API_KEY", None)
            try:
                client = genai.Client(api_key=resolved_api_key)
            finally:
                if alternate_key is not None:
                    os.environ["GOOGLE_API_KEY"] = alternate_key
        else:
            from google.genai import types
    except ImportError as exc:
        raise GeminiResearchError("google-genai is required for Gemini research") from exc
    return client, types


def research_city_market(
    city_name: str,
    neighborhood_names: Iterable[str] | None = None,
    *,
    market_context: Mapping[str, Any] | None = None,
    api_key: str | None = None,
    model: str = DEFAULT_MODEL,
    client: Any = None,
    news_days: int = DEFAULT_NEWS_DAYS,
    taxonomy_cache_path: Path | str = DEFAULT_TAXONOMY_CACHE,
    refresh_taxonomy: bool = False,
) -> dict[str, Any]:
    """Run the preserved Gemini Google Search research workflow.

    When no neighborhood names are supplied, the investor-relevant list comes
    from the cached taxonomy for the city rather than from the catalog's zone
    strings.
    """
    client, types = _gemini_client(api_key, client)
    neighborhoods = [str(name).strip() for name in neighborhood_names or () if str(name).strip()]
    if not neighborhoods:
        neighborhoods = [
            str(row.get("name"))
            for row in resolve_neighborhood_taxonomy(
                city_name,
                client=client,
                cache_path=taxonomy_cache_path,
                refresh=refresh_taxonomy,
            ).get("neighborhoods", [])
            if isinstance(row, Mapping) and row.get("name")
        ]
    prompt = build_research_prompt(
        city_name,
        neighborhoods,
        market_context=market_context,
        news_days=news_days,
    )
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            temperature=0.1,
        ),
    )
    text = _value(response, "text")
    raw = _parse_json_object(text)
    sources = _grounding_sources(response)
    promoted_news = _promote_grounded_recent_news(
        raw,
        reference_at=datetime.now(timezone.utc),
        news_days=news_days,
    )
    if promoted_news:
        existing_news = raw.get("recent_news") or raw.get("news") or []
        if not isinstance(existing_news, list):
            existing_news = []
        raw["recent_news"] = [*existing_news, *promoted_news]
    return normalize_city_research(
        raw,
        city_name=city_name,
        model=model,
        grounding_sources=sources,
        news_days=news_days,
    )
