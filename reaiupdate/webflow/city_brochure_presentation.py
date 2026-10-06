"""Normalize package data for the human-facing City Brief.

The package deliberately keeps more evidence than the page should show.  This
module is the small presentation boundary between those two concerns: public,
date-gated articles; city-only price observations; and availability signals
that are explicitly *not* treated as an exclusive inventory partition.

It is pure and deterministic so the same model can be embedded in generated
HTML, rendered into Webflow Rich Text, and exercised in fixture tests without
network or CMS access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit


PRESENTATION_VERSION = "city-brochure-presentation.v1"
MAX_PUBLIC_NEWS = 5
MAX_HISTORY_ROWS = 8
MAX_NEWS_DAYS = 30

_EXCLUDED_NEWS_RE = re.compile(
    r"\b(?:airbnb|tripzilla|expedia|booking(?:\.com)?|tripadvisor|viator|"
    r"travel guide|gu[ií]a de viaje|where to stay|vacation rental|holiday rental|"
    r"accommodation|lodging|top\s+\d+|best\s+\d+|stays?|reservar tickets|"
    r"tours?|facebook|instagram|linkedin|youtube|real estate curators|"
    r"l'agence|mdos club)\b",
    re.IGNORECASE,
)
_HOSPITALITY_RE = re.compile(
    r"\b(?:hotel(?:es)?|hotels?|resort(?:s)?|habitaciones|rooms?)\b",
    re.IGNORECASE,
)
_PUBLIC_CONTEXT_RE = re.compile(
    r"\b(?:infrastructure|infraestruct|public works|obras?|road|roads|highway|"
    r"carretera|coastal road|lagoon road|access|acceso|utilities|servicios|"
    r"water|agua|sewer|drainage|pluvial|investment|inversi[oó]n|government|"
    r"gobierno|municip|ayuntamiento|policy|pol[ií]tica|zoning|zonific|pdu|"
    r"poel|employment|empleo|workforce|labor|laboral|economic|econom[ií]a|"
    r"development|desarrollo)\b",
    re.IGNORECASE,
)
_INTERNAL_PUBLISHERS = frozenset(
    {
        "casamigo research pipeline",
        "casamigo mcp catalog",
        "casamigo mcp",
        "mcp catalog",
    }
)


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _positive_int(value: Any) -> int | None:
    number = _number(value)
    if number is None or number < 0:
        return None
    return int(number)


def _date(value: Any) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text += "T00:00:00+00:00"
    else:
        text = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _canonical_url(value: Any) -> str:
    parsed = urlsplit(_text(value))
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return ""
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit(("https", host, path, parsed.query, ""))


def _is_grounding_redirect(value: Any) -> bool:
    parsed = urlsplit(_text(value))
    host = parsed.netloc.lower().removeprefix("www.")
    return host in {"vertexaisearch.cloud.google.com", "vertexaisearch.google.com"} and (
        parsed.path.startswith("/grounding-api-redirect/") or "grounding" in parsed.path
    )


def _news_candidate(row: Mapping[str, Any], *, cutoff: datetime, reference: datetime) -> dict[str, Any] | None:
    title = _text(row.get("title") or row.get("headline"))
    publisher = _text(row.get("publisher") or row.get("source"))
    source_type = _text(row.get("source_type") or row.get("type")).casefold()
    url = _canonical_url(row.get("public_url") or row.get("url") or row.get("link"))
    published = _date(row.get("published_at") or row.get("publication_date") or row.get("date"))
    text = " ".join(
        _text(row.get(key))
        for key in (
            "title",
            "headline",
            "publisher",
            "source",
            "category",
            "relevance_note",
            "investor_summary",
            "summary",
        )
    )
    if (
        not title
        or not publisher
        or not url
        or _is_grounding_redirect(url)
        or source_type not in {"news", "official"}
        or published is None
        or published < cutoff
        or published > reference
        or publisher.casefold() in _INTERNAL_PUBLISHERS
        or _EXCLUDED_NEWS_RE.search(text)
        or (_HOSPITALITY_RE.search(text) and not _PUBLIC_CONTEXT_RE.search(text))
    ):
        return None
    result = {
        "title": title,
        "publisher": publisher,
        "source_type": _text(row.get("source_type") or row.get("type")) or "News",
        "public_url": url,
        "published_at": published.isoformat().replace("+00:00", "Z"),
    }
    for key in ("relevance_note", "investor_summary", "category", "confidence", "internal_id"):
        value = _text(row.get(key) or (row.get("source_id") if key == "internal_id" else ""))
        if value:
            result[key] = value
    return result


def _history_row(row: Mapping[str, Any], *, city_name: str) -> dict[str, Any] | None:
    scope_type = _text(row.get("scope_type")).casefold()
    scope_name = _text(row.get("scope_name") or row.get("name"))
    if scope_type != "city" or not scope_name or scope_name.casefold() != city_name.casefold():
        return None
    price = _number(row.get("price_sqm") or row.get("median_price_sqm") or row.get("current_price_sqm"))
    if price is None or price <= 0:
        return None
    result: dict[str, Any] = {
        "scope_type": "city",
        "scope_name": scope_name,
        "week": _text(row.get("week")),
        "price_sqm": price,
    }
    currency = _text(row.get("currency") or row.get("price_sqm_currency"))
    if currency:
        result["currency"] = currency.upper()
    observed = _date(row.get("as_of") or row.get("observed_at") or row.get("captured_at"))
    if observed:
        result["as_of"] = observed.isoformat().replace("+00:00", "Z")
    for key in ("observation_count", "development_count"):
        value = _positive_int(row.get(key) or row.get("observations" if key == "observation_count" else "developments"))
        if value is not None:
            result[key] = value
    return result


def _history_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (_text(row.get("as_of") or row.get("week")), _text(row.get("week")))


def _availability_model(availability: Mapping[str, Any]) -> dict[str, Any]:
    fields = (
        ("available_with_prices_developments", "With current pricing"),
        ("limited_developments", "Limited availability signal"),
        ("no_current_price_developments", "No current price or parsed list"),
        ("sold_out_developments", "Explicitly sold out"),
    )
    signals = [
        {"key": key, "label": label, "value": value}
        for key, label in fields
        if (value := _positive_int(availability.get(key))) is not None
    ]
    total = _positive_int(availability.get("total_developments"))
    signal_sum = sum(item["value"] for item in signals)
    # The MCP contract documents these as overlapping development-level signals:
    # limited/sold-out can still carry pricing and no-current-price is a proxy,
    # not a unit-level inventory state. Only an explicit future source flag may
    # authorize a composition bar.
    partition_verified = availability.get("availability_categories_exclusive") is True
    return {
        "state": _text(availability.get("state")) or "unverified",
        "total_developments": total,
        "signals": signals,
        "signal_sum": signal_sum,
        "partition_verified": partition_verified,
        "sum_matches_total": total is not None and signal_sum == total,
        "note": _text(availability.get("availability_note"))
        or "Development-level pricing and status signals are not a unit-level inventory feed.",
    }


def build_presentation_model(package: Mapping[str, Any]) -> dict[str, Any]:
    """Return the bounded, page-facing representation of a city package."""
    city = package.get("city") if isinstance(package.get("city"), Mapping) else {}
    city_name = _text(city.get("name") or package.get("city_name")) or "City"
    research = package.get("research") if isinstance(package.get("research"), Mapping) else {}
    reference = _date(
        package.get("generated_at")
        or package.get("as_of")
        or research.get("generated_at")
    ) or datetime.now(timezone.utc)
    try:
        window_days = min(MAX_NEWS_DAYS, max(1, int(package.get("news_window_days") or research.get("news_window_days") or MAX_NEWS_DAYS)))
    except (TypeError, ValueError):
        window_days = MAX_NEWS_DAYS

    candidates: list[Any] = []
    for candidate in (
        package.get("news"),
        research.get("news"),
        research.get("recent_news"),
        research.get("researched_news"),
    ):
        if isinstance(candidate, list):
            candidates.extend(candidate)
    recent_public_news: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    cutoff = reference - timedelta(days=window_days)
    for row in candidates:
        if not isinstance(row, Mapping):
            continue
        candidate = _news_candidate(row, cutoff=cutoff, reference=reference)
        if not candidate or candidate["public_url"] in seen_urls:
            continue
        seen_urls.add(candidate["public_url"])
        recent_public_news.append(candidate)
    recent_public_news.sort(key=lambda row: row["published_at"], reverse=True)
    recent_public_news = recent_public_news[:MAX_PUBLIC_NEWS]

    history_rows: list[dict[str, Any]] = []
    raw_history = package.get("price_sqm_history")
    if isinstance(raw_history, list):
        for row in raw_history:
            if not isinstance(row, Mapping):
                continue
            normalized = _history_row(row, city_name=city_name)
            if normalized:
                history_rows.append(normalized)
    history_rows.sort(key=_history_key)
    currencies = sorted({row["currency"] for row in history_rows if row.get("currency")})
    benchmark_rows = [
        dict(row)
        for row in raw_history or []
        if isinstance(row, Mapping)
        and _text(row.get("scope_type")).casefold() in {"market", "global"}
    ] if isinstance(raw_history, list) else []
    benchmark_rows.sort(key=_history_key)

    availability = package.get("availability") if isinstance(package.get("availability"), Mapping) else {}
    model = {
        "version": PRESENTATION_VERSION,
        "city": {"name": city_name, "slug": _text(city.get("slug"))},
        "recent_public_news": recent_public_news,
        "news_window_days": window_days,
        "history": {
            "city": history_rows,
            "display": history_rows[-MAX_HISTORY_ROWS:],
            "capture_count": len(history_rows),
            "available_from": history_rows[0].get("as_of") if history_rows else None,
            "available_to": history_rows[-1].get("as_of") if history_rows else None,
            "currencies": currencies,
            "mixed_currency": len(currencies) > 1,
            "benchmark": benchmark_rows[-1] if benchmark_rows else None,
            "note": "Changing catalog observations are not a repeat-sales index or a forecast.",
        },
        "availability": _availability_model(availability),
    }
    return model


__all__ = ["PRESENTATION_VERSION", "build_presentation_model"]
