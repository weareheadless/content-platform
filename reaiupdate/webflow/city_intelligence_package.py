"""Build and validate the additive City Intelligence Content Package.

This module intentionally has no Qdrant, Gemini, Webflow, or environment
dependencies.  It is a pure boundary between the existing city snapshot
payloads and the future City Intelligence Webflow adapter.

The legacy city generator remains unchanged.  Callers can run this builder in
shadow mode against the same payloads without writing to Qdrant or Webflow.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape as html_escape
from html import unescape as html_unescape
import json
import re
import unicodedata
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .city_intelligence_fragments import (
    FRAGMENT_KEYS,
    FragmentValidationError,
    build_city_intelligence_fragments,
    build_semantic_force_lists,
    sanitize_fragment,
    validate_force_fragment_set,
    validate_fragment_set,
)


# v3 keeps the aggregate MCP contract and adds a first-class, provenance-aware
# Gemini research packet.  Qdrant remains outside the structured-data boundary;
# Gemini remains the qualitative city-market research source.
SCHEMA_VERSION = "city-intelligence.v3"
REVIEW_STATE = "unreviewed"
MAX_RECENT_NEWS_DAYS = 30
FRESHNESS_STATES = frozenset(
    {"current", "recent", "aging", "stale", "partial", "unverified"}
)
OPPORTUNITY_CATEGORIES = frozenset(
    {"Value Opportunity", "Prime Collection", "Emerging Market", "High Liquidity"}
)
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
    r"desarrollo|tourism investment|turismo|habitaciones)\b",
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


def _is_grounding_redirect(value: Any) -> bool:
    parsed = urlsplit(str(value or ""))
    host = parsed.netloc.lower().removeprefix("www.")
    return host in {"vertexaisearch.cloud.google.com", "vertexaisearch.google.com"} and (
        parsed.path.startswith("/grounding-api-redirect/")
        or "grounding" in parsed.path
    )


@dataclass(frozen=True)
class FreshnessPolicy:
    """Configurable age boundaries for a city snapshot.

    The legacy pipeline often stores only a date.  The default policy is
    deliberately conservative: a date-only snapshot becomes recent rather
    than being advertised as a live feed unless a timestamp is supplied.
    """

    current_hours: int = 24
    recent_days: int = 7
    aging_days: int = 30

    def __post_init__(self) -> None:
        if self.current_hours <= 0:
            raise ValueError("current_hours must be positive")
        if self.recent_days <= 0:
            raise ValueError("recent_days must be positive")
        if self.aging_days < self.recent_days:
            raise ValueError("aging_days must be >= recent_days")


class CityPackageValidationError(ValueError):
    """Raised when a package contains unsafe or structurally invalid data."""

    def __init__(self, issues: Sequence[Mapping[str, Any]]):
        self.issues = [dict(issue) for issue in issues]
        message = "; ".join(
            str(issue.get("message") or issue.get("code") or "invalid package")
            for issue in self.issues
        ) or "invalid city intelligence package"
        super().__init__(message)


def _is_mapping(value: Any) -> bool:
    return isinstance(value, Mapping)


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _as_number(value: Any) -> float | None:
    """Parse a number without turning missing or invalid values into zero."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("$", "").strip()
        if not cleaned:
            return None
        match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
        if match:
            try:
                return float(match.group(0))
            except ValueError:
                return None
    return None


def _positive_number(value: Any) -> float | None:
    number = _as_number(value)
    return number if number is not None and number > 0 else None


def _as_integer(value: Any) -> int | None:
    number = _positive_number(value)
    return int(number) if number is not None else None


def _as_nonnegative_integer(value: Any) -> int | None:
    number = _as_number(value)
    if number is None or number < 0:
        return None
    return int(number)


def _as_ratio(value: Any) -> float | None:
    """Normalize either a 0..1 ratio or a 0..100 percentage.

    Values outside those ranges are treated as unverified.  This is safer than
    clamping an upstream error into a plausible-looking percentage.
    """
    number = _as_number(value)
    if number is None:
        return None
    if 0 < number <= 1:
        return number
    if 1 < number <= 100:
        return number / 100.0
    return None


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def slugify(value: Any) -> str:
    """Create a stable ASCII key without a third-party dependency."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-") or "unknown"


def _json_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            text = f"{text}T00:00:00+00:00"
        else:
            text = text.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_datetime(value: Any) -> str | None:
    parsed = _parse_datetime(value)
    return parsed.isoformat().replace("+00:00", "Z") if parsed else None


def _clean_fragment(
    value: Any, *, max_chars: int | None = None
) -> tuple[str | None, list[str]]:
    if value is None:
        return None, []
    sanitized, dropped = sanitize_fragment(value)
    if not sanitized:
        return None, dropped
    if max_chars is not None and len(sanitized) > max_chars:
        # Some callers still opt into a bounded fragment for legacy consumers;
        # the City Brief neighborhood path deliberately passes no bound.
        plain = html_unescape(re.sub(r"<[^>]+>", " ", sanitized))
        plain = re.sub(r"\s+", " ", plain).strip()
        budget = max(1, max_chars - len("<p></p>"))
        clipped = plain[:budget].rstrip()
        if len(clipped) < len(plain):
            clipped = clipped.rsplit(" ", 1)[0].rstrip() or clipped
            clipped += "…"
        return f"<p>{html_escape(clipped, quote=False)}</p>", sorted(set([*dropped, "truncated"]))
    return sanitized, dropped


def _unwrap_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    nested = payload.get("market_stats")
    if isinstance(nested, Mapping):
        merged = dict(nested)
        for key, value in payload.items():
            if key != "market_stats" and key not in merged:
                merged[key] = value
        return merged
    return dict(payload)


def freshness_state(
    as_of: Any,
    *,
    now: Any = None,
    source_health: str | None = None,
    partial: bool = False,
    policy: FreshnessPolicy = FreshnessPolicy(),
) -> dict[str, Any]:
    """Classify snapshot freshness without allowing the LLM to assign it."""
    parsed_as_of = _parse_datetime(as_of)
    if parsed_as_of is None:
        return {"state": "unverified", "as_of": None, "age_seconds": None}

    parsed_now = _parse_datetime(now) or datetime.now(timezone.utc)
    age_seconds = (parsed_now - parsed_as_of).total_seconds()
    if age_seconds < 0:
        state = "unverified"
    elif age_seconds <= policy.current_hours * 3600:
        state = "current"
    elif age_seconds <= policy.recent_days * 86400:
        state = "recent"
    elif age_seconds <= policy.aging_days * 86400:
        state = "aging"
    else:
        state = "stale"

    if partial and state in {"current", "recent"}:
        state = "partial"
    if str(source_health or "").lower() in {"failed", "unavailable", "error"}:
        if state in {"current", "recent", "partial"}:
            state = "aging"

    return {
        "state": state,
        "as_of": _iso_datetime(parsed_as_of),
        "age_seconds": max(0, int(age_seconds)),
    }


def _metric(
    value: Any,
    *,
    unit: str,
    source: str,
    ratio: bool = False,
    integer: bool = False,
) -> dict[str, Any] | None:
    normalized = _as_ratio(value) if ratio else (
        _as_integer(value) if integer else _positive_number(value)
    )
    if normalized is None:
        return None
    result: dict[str, Any] = {"value": normalized, "unit": unit, "source": source}
    if ratio:
        result["display_percent"] = round(normalized * 100, 1)
    return result


def _build_metrics(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    macro = payload.get("macro") if isinstance(payload.get("macro"), Mapping) else {}
    currency = _clean_text(
        _first(macro, "city_median_pps_currency", "median_price_sqm_currency")
    )
    currency = currency.upper() if currency else None
    price_sqm_unit = f"{currency}/m²" if currency and currency != "UNKNOWN" else "m²"
    candidates = {
        "median_price_sqm": (
            _first(macro, "city_median_pps", "median_price_sqm", "median_pps"),
            {"unit": price_sqm_unit, "source": "development-observations"},
        ),
        "units_available": (
            _first(macro, "active_inventory", "units_available", "inventory"),
            {"unit": "units", "source": "development-observations", "integer": True},
        ),
        "total_tracked_units": (
            _first(macro, "total_inventory", "total_units", "tracked_units"),
            {"unit": "units", "source": "development-observations", "integer": True},
        ),
        "active_developments": (
            _first(macro, "active_developments", "development_count"),
            {"unit": "developments", "source": "development-observations", "integer": True},
        ),
        "observed_developments": (
            _first(macro, "observed_developments", "price_sqm_observations"),
            {"unit": "developments", "source": "development-observations", "integer": True},
        ),
        "sold_out_developments": (
            _first(macro, "sold_out_developments", "sold_out_count"),
            {"unit": "developments", "source": "availability-observations", "integer": True},
        ),
        "limited_availability_developments": (
            _first(
                macro,
                "limited_availability_developments",
                "limited_developments",
            ),
            {"unit": "developments", "source": "availability-observations", "integer": True},
        ),
        "observed_market_value_usd": (
            _first(macro, "market_value_observed_usd", "observed_market_value_usd"),
            {"unit": "USD", "source": "development-observations"},
        ),
        "sold_volume_observed_usd": (
            _first(macro, "sold_volume_observed_usd", "sold_volume_usd"),
            {"unit": "USD", "source": "development-observations"},
        ),
        "average_listing_price_usd": (
            _first(macro, "avg_listing_price_usd", "average_listing_price_usd"),
            {"unit": "USD", "source": "development-observations"},
        ),
    }
    metrics: dict[str, dict[str, Any]] = {}
    for key, (value, kwargs) in candidates.items():
        built = _metric(value, **kwargs)
        if built is not None:
            if key == "median_price_sqm" and currency:
                built["currency"] = currency
            metrics[key] = built
    return metrics


def _build_unit_economics(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return no unit-level rows for the MCP aggregate city contract.

    The legacy ``asset_classes`` shape describes unit-level economics and was
    the source of misleading ``unit_economics`` CMS rows.  The MCP adapter now
    supplies development-level price/sqm observations and price bands instead.
    The empty key remains in the package for a backwards-compatible consumer
    shape while the additive Webflow path is migrated.
    """
    del payload
    return []


def _build_price_ranges(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Keep verified aggregate price bands without coercing missing values."""
    macro = payload.get("macro") if isinstance(payload.get("macro"), Mapping) else {}
    raw_ranges = payload.get("price_ranges")
    if not isinstance(raw_ranges, list):
        raw_ranges = macro.get("price_ranges")
    if not isinstance(raw_ranges, list):
        return []

    ranges: list[dict[str, Any]] = []
    for raw in raw_ranges:
        if not isinstance(raw, Mapping):
            continue
        minimum = _positive_number(_first(raw, "min", "minimum", "price_min"))
        maximum = _positive_number(_first(raw, "max", "maximum", "price_max"))
        if minimum is None or maximum is None:
            continue
        if minimum > maximum:
            minimum, maximum = maximum, minimum
        currency = _clean_text(_first(raw, "currency", "price_currency")) or "UNKNOWN"
        row: dict[str, Any] = {
            "currency": currency.upper(),
            "min": minimum,
            "max": maximum,
        }
        count = _as_nonnegative_integer(
            _first(raw, "development_count", "observation_count", "count")
        )
        if count is not None:
            row["development_count"] = count
        coverage = _clean_text(_first(raw, "coverage_state", "coverage"))
        if coverage:
            row["coverage_state"] = coverage
        ranges.append(row)
    return ranges


def _build_availability(payload: Mapping[str, Any]) -> dict[str, Any]:
    raw = payload.get("availability")
    if not isinstance(raw, Mapping):
        return {}
    state = (_clean_text(raw.get("state")) or "unverified").lower()
    if state not in {"observed", "partial", "unverified"}:
        state = "unverified"
    result: dict[str, Any] = {
        "state": state,
        # The MCP adapter reports overlapping development-level signals.  A
        # source that can prove exclusive inventory states may override this
        # explicitly, but arithmetic coincidence is not enough.
        "availability_categories_exclusive": raw.get("availability_categories_exclusive") is True,
    }
    for output_key, aliases in {
        "sold_out_developments": ("sold_out_developments", "sold_out_count"),
        "limited_developments": ("limited_developments", "limited_availability_developments"),
        "observed_developments": ("observed_developments", "known_developments"),
        "total_developments": ("total_developments", "development_count"),
        "priced_developments": ("priced_developments", "price_observed_developments"),
        "available_with_prices_developments": (
            "available_with_prices_developments",
            "available_with_prices",
        ),
        "no_current_price_developments": (
            "no_current_price_developments",
            "unpriced_developments",
        ),
        "price_list_developments": ("price_list_developments", "price_list_count"),
    }.items():
        value = _as_nonnegative_integer(_first(raw, *aliases))
        if value is not None:
            result[output_key] = value
    source = _clean_text(raw.get("source"))
    if source:
        result["source"] = source
    note = _clean_text(raw.get("availability_note"))
    if note:
        result["availability_note"] = note
    return result


def _build_weekly_updates(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_updates = payload.get("weekly_updates")
    if not isinstance(raw_updates, list):
        return []
    updates: list[dict[str, Any]] = []
    for raw in raw_updates:
        if not isinstance(raw, Mapping):
            continue
        scope_name = _clean_text(_first(raw, "scope_name", "name"))
        week = _clean_text(raw.get("week"))
        current = _positive_number(
            _first(raw, "current_price_sqm", "current_pps", "price_per_sqm")
        )
        if not scope_name or not week or current is None:
            continue
        row: dict[str, Any] = {
            "scope_type": _clean_text(raw.get("scope_type")) or "region",
            "scope_name": scope_name,
            "week": week,
            "current_price_sqm": current,
        }
        previous = _positive_number(
            _first(raw, "previous_price_sqm", "previous_pps")
        )
        if previous is not None:
            row["previous_price_sqm"] = previous
        change = _as_number(_first(raw, "change_percent", "change_pct"))
        if change is not None:
            row["change_percent"] = change
            row["change_label"] = f"{change:+.2f}%"
        currency = _clean_text(_first(raw, "currency", "price_sqm_currency"))
        if currency:
            row["currency"] = currency.upper()
        as_of = _iso_datetime(_first(raw, "as_of", "observed_at"))
        if as_of:
            row["as_of"] = as_of
        coverage = _clean_text(_first(raw, "coverage_state", "coverage"))
        if coverage:
            row["coverage_state"] = coverage
        for output_key, aliases in {
            "observation_count": ("observation_count", "observations", "count"),
            "development_count": ("development_count", "developments"),
        }.items():
            count = _as_nonnegative_integer(_first(raw, *aliases))
            if count is not None:
                row[output_key] = count
        for output_key in (
            "latest_available_week",
            "coverage_note",
        ):
            value = _clean_text(raw.get(output_key))
            if value:
                row[output_key] = value
        for output_key in (
            "latest_available_observation_count",
            "latest_available_development_count",
        ):
            count = _as_nonnegative_integer(raw.get(output_key))
            if count is not None:
                row[output_key] = count
        updates.append(row)
    return updates


def _build_price_sqm_history(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize bounded historical MCP price/sqm observations for rendering."""
    raw_history = payload.get("price_sqm_history")
    if not isinstance(raw_history, list):
        raw_history = payload.get("price_history")
    if not isinstance(raw_history, list):
        return []

    history: list[dict[str, Any]] = []
    for raw in raw_history:
        if not isinstance(raw, Mapping):
            continue
        scope_name = _clean_text(_first(raw, "scope_name", "name"))
        week = _clean_text(raw.get("week"))
        price = _positive_number(
            _first(raw, "price_sqm", "median_price_sqm", "current_price_sqm")
        )
        if not scope_name or not week or price is None:
            continue
        row: dict[str, Any] = {
            "scope_type": _clean_text(raw.get("scope_type")) or "city",
            "scope_name": scope_name,
            "week": week,
            "price_sqm": price,
        }
        currency = _clean_text(_first(raw, "currency", "price_sqm_currency"))
        if currency:
            row["currency"] = currency.upper()
        for output_key, aliases in {
            "observation_count": ("observation_count", "observations", "count"),
            "development_count": ("development_count", "developments"),
        }.items():
            count = _as_nonnegative_integer(_first(raw, *aliases))
            if count is not None:
                row[output_key] = count
        as_of = _iso_datetime(_first(raw, "as_of", "observed_at", "captured_at"))
        if as_of:
            row["as_of"] = as_of
        coverage = _clean_text(_first(raw, "coverage_state", "coverage"))
        if coverage:
            row["coverage_state"] = coverage
        history.append(row)
    return sorted(
        history,
        key=lambda item: (item["scope_type"], item["scope_name"], item["week"]),
    )


def _build_news(
    payload: Mapping[str, Any],
    research_data: Mapping[str, Any],
    *,
    reference_at: Any = None,
    max_age_days: int = MAX_RECENT_NEWS_DAYS,
) -> list[dict[str, Any]]:
    # Keep the structured pipeline feed and grounded Gemini news additive.  An
    # empty MCP news list must not mask a useful recent-news list from research.
    raw_news: list[tuple[str, Any]] = []
    for origin, candidate in (
        ("mcp", payload.get("news")),
        ("research", research_data.get("news")),
        ("research", research_data.get("recent_news")),
        ("research", research_data.get("researched_news")),
    ):
        if isinstance(candidate, list):
            raw_news.extend((origin, item) for item in candidate)

    reference = _parse_datetime(reference_at) or datetime.now(timezone.utc)
    news_days = min(MAX_RECENT_NEWS_DAYS, max(1, int(max_age_days)))
    cutoff = reference - timedelta(days=news_days)
    news: list[dict[str, Any]] = []
    seen: set[str] = set()
    for origin, raw in raw_news:
        if not isinstance(raw, Mapping):
            continue
        title = _clean_text(_first(raw, "title", "headline", "summary"))
        if not title:
            continue
        candidate_text = " ".join(
            str(raw.get(key) or "")
            for key in ("title", "headline", "publisher", "source", "category", "relevance_note", "investor_summary", "summary")
        )
        if NEWS_EXCLUDED_RE.search(candidate_text):
            continue
        if NEWS_HOSPITALITY_RE.search(candidate_text) and not NEWS_PUBLIC_INVESTMENT_CONTEXT_RE.search(candidate_text):
            continue
        source_url = _clean_text(_first(raw, "public_url", "url", "link"))
        source_quality = _clean_text(_first(raw, "source_quality", "quality"))
        source_type = _clean_text(_first(raw, "source_type", "type"))
        publisher = _clean_text(_first(raw, "publisher", "source", "organization"))
        if source_url and _is_grounding_redirect(source_url):
            continue
        if source_quality and source_quality.casefold() in {"untrusted", "search grounding"}:
            continue
        if origin == "research":
            # Normalized Gemini news must remain a publishable, investor-relevant
            # article rather than merely a grounded search chunk.
            if not source_url or not publisher:
                continue
            if source_type and source_type.casefold() in NEWS_NON_NEWS_TYPES:
                continue
            if not NEWS_INVESTOR_SIGNAL_RE.search(candidate_text):
                continue
        published = _parse_datetime(
            _first(raw, "published_at", "publication_date", "date")
        )
        # An old URL re-discovered by this week's research is not a recent
        # article. The article's publication date, not observation time, owns
        # this filter. Undated stories stay out of the linked-news surface.
        if published is None or published < cutoff or published > reference:
            continue
        observed_at = _iso_datetime(_first(raw, "observed_at", "timestamp"))
        published_at = published.isoformat().replace("+00:00", "Z")
        identity = _clean_text(
            _first(raw, "internal_id", "source_id", "id", "public_url", "url", "link")
        ) or f"{title.casefold()}|{observed_at or published_at or ''}"
        if identity in seen:
            continue
        seen.add(identity)
        row: dict[str, Any] = {"title": title}
        for output_key, aliases in {
            "source_type": ("source_type", "type"),
            "publisher": ("publisher", "source", "organization"),
            "public_url": ("public_url", "url", "link"),
            "internal_id": ("internal_id", "source_id", "id"),
            "relevance_note": ("relevance_note", "note", "summary"),
            "investor_summary": ("investor_summary", "relevance_note", "note", "summary"),
            "development_name": ("development_name", "listing"),
            "category": ("category", "topic"),
            "source_quality": ("source_quality", "quality"),
        }.items():
            value = _clean_text(_first(raw, *aliases))
            if value:
                row[output_key] = value
        if observed_at:
            row["observed_at"] = observed_at
        if published_at:
            row["published_at"] = published_at
        confidence = _clean_text(_first(raw, "confidence", "confidence_state"))
        if confidence:
            row["confidence"] = confidence
        row.setdefault("source_type", "News")
        news.append(row)
    return sorted(
        news,
        key=lambda item: item.get("published_at") or item.get("observed_at") or "",
        reverse=True,
    )


def _price_range_summary(price_ranges: Iterable[Mapping[str, Any]]) -> str | None:
    parts: list[str] = []
    for price_range in price_ranges:
        if not isinstance(price_range, Mapping):
            continue
        currency = _clean_text(price_range.get("currency")) or "UNKNOWN"
        minimum = _positive_number(price_range.get("min"))
        maximum = _positive_number(price_range.get("max"))
        if minimum is None or maximum is None:
            continue
        count = _as_nonnegative_integer(price_range.get("development_count"))
        suffix = f" ({count} developments)" if count is not None else ""
        parts.append(f"{currency.upper()} {minimum:,.0f}–{maximum:,.0f}{suffix}")
    return "; ".join(parts) or None


def _city_weekly_update(
    weekly_updates: Iterable[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    for update in weekly_updates:
        if (
            isinstance(update, Mapping)
            and str(update.get("scope_type") or "").lower() == "city"
        ):
            return update
    return None


def _market_weekly_update(
    weekly_updates: Iterable[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Return the broad market benchmark used by the page-level readout."""
    for update in weekly_updates:
        if (
            isinstance(update, Mapping)
            and str(update.get("scope_type") or "").lower() in {"market", "global"}
        ):
            return update
    return None


def _build_neighborhoods(
    payload: Mapping[str, Any],
    research_data: Mapping[str, Any],
    weekly_updates: Iterable[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    regions = payload.get("regions")
    if not isinstance(regions, list):
        return []
    macro = payload.get("macro") if isinstance(payload.get("macro"), Mapping) else {}
    city_pps = _positive_number(_first(macro, "city_median_pps", "median_price_sqm"))
    analyses = research_data.get("neighborhood_analysis")
    tags = research_data.get("neighborhood_tags")
    analyses = analyses if isinstance(analyses, Mapping) else {}
    tags = tags if isinstance(tags, Mapping) else {}
    weekly_by_region = {
        str(update.get("scope_name")): update
        for update in (weekly_updates or [])
        if isinstance(update, Mapping)
        and str(update.get("scope_type") or "").lower() == "region"
        and update.get("scope_name")
    }

    rows: list[dict[str, Any]] = []
    for priority, raw in enumerate(regions):
        if not isinstance(raw, Mapping):
            continue
        name = _clean_text(_first(raw, "name", "neighborhood", "region"))
        if not name:
            continue
        median_pps = _positive_number(_first(raw, "median_pps", "price_per_sqm"))
        signal = _clean_text(_first(raw, "signal", "market_signal"))
        if not signal and median_pps is not None and city_pps:
            if median_pps <= city_pps * 0.9:
                signal = "Value context"
        if not signal:
            candidate_signal = _clean_text(tags.get(name))
            if candidate_signal and "velocity" not in candidate_signal.lower():
                signal = candidate_signal
        # Keep the complete grounded neighborhood interpretation. The page can
        # wrap long prose safely; clipping here made the visible brief end in
        # unexplained ellipses and discarded useful city-specific detail.
        interpretation, dropped = _clean_fragment(_first(analyses, name, slugify(name)))
        row: dict[str, Any] = {
            "name": name,
            "slug": slugify(name),
            "display_priority": priority,
        }
        currency = _clean_text(
            _first(raw, "price_sqm_currency", "median_price_sqm_currency", "currency")
        )
        if currency:
            row["price_sqm_currency"] = currency.upper()
        if signal:
            row["signal"] = signal
        if median_pps is not None:
            row["median_price_sqm"] = median_pps
        observation_count = _as_integer(_first(raw, "count", "observation_count"))
        if observation_count is not None:
            row["observation_count"] = observation_count
        ranges = _build_price_ranges({"price_ranges": raw.get("price_ranges")})
        if ranges:
            row["price_ranges"] = ranges
            row["price_range_summary"] = _price_range_summary(ranges)
        availability_state = _clean_text(raw.get("availability_state"))
        if availability_state:
            row["availability_state"] = availability_state.lower()
        for output_key, aliases in {
            "sold_out_developments": ("sold_out_developments", "sold_out_count"),
            "limited_developments": ("limited_developments", "limited_availability_developments"),
            "priced_developments": ("priced_developments", "price_observed_developments"),
            "available_with_prices_developments": (
                "available_with_prices_developments",
                "available_with_prices",
            ),
            "no_current_price_developments": (
                "no_current_price_developments",
                "unpriced_developments",
            ),
            "price_list_developments": ("price_list_developments", "price_list_count"),
        }.items():
            value = _as_nonnegative_integer(_first(raw, *aliases))
            if value is not None:
                row[output_key] = value
        weekly = weekly_by_region.get(name)
        if weekly:
            row["weekly_update"] = dict(weekly)
        if not signal and any(
            key in row for key in ("median_price_sqm", "price_ranges", "weekly_update")
        ):
            # The Webflow signal field is required.  For MCP-only regions with
            # measured price data but no editorial classification, use a
            # neutral structured-observation label rather than inventing a
            # value, liquidity, or growth thesis.
            row["signal"] = "Momentum"
        if interpretation:
            row["interpretation_html"] = interpretation
        if dropped:
            row["sanitized_tags"] = dropped
        if not any(
            key in row
            for key in (
                "signal",
                "median_price_sqm",
                "price_ranges",
                "weekly_update",
                "sold_out_developments",
                "limited_developments",
                "priced_developments",
                "available_with_prices_developments",
                "no_current_price_developments",
                "price_list_developments",
                "interpretation_html",
            )
        ):
            # Do not create empty CMS records for a zone with neither a
            # price/sqm observation, an availability signal, nor research.
            continue
        rows.append(row)
    return rows


def _normalize_category(value: Any) -> str | None:
    text = _clean_text(value)
    if not text:
        return None
    normalized = re.sub(r"[^a-z]+", " ", text.lower()).strip()
    # Webflow Option fields are returned as option IDs by the CMS API rather
    # than their display names. These IDs are the live Property Listings
    # ``investment-tag`` options resolved on 2026-09-09.
    option_ids = {
        "c1f97752919bf8a09dddb6bf9a4bde99": "Value Opportunity",
        "f853334e82cfd7485ab435e96309ac31": "Prime Collection",
        "cee11d900cb5c80c472bf1aa8a015669": "Emerging Market",
        "508c538f99946bf9201354eb40bf2dc0": "High Liquidity",
    }
    if text.lower() in option_ids:
        return option_ids[text.lower()]
    aliases = {
        "value opportunity": "Value Opportunity",
        "value": "Value Opportunity",
        "premium collection": "Prime Collection",
        "prime collection": "Prime Collection",
        "premium": "Prime Collection",
        "emerging market": "Emerging Market",
        "emerging zone": "Emerging Market",
        "high liquidity": "High Liquidity",
        "market mover": "High Liquidity",
        "market movers": "High Liquidity",
    }
    return aliases.get(normalized)


def _listing_score(listing: Mapping[str, Any], category: str | None) -> float:
    explicit = _as_number(_first(listing, "selection_score", "score", "rank_score"))
    if explicit is not None:
        return explicit
    stats = listing.get("market_stats")
    stats = stats if isinstance(stats, Mapping) else {}
    delta = _as_number(_first(listing, "delta_pct", "delta-perc"))
    if delta is None:
        delta = _as_number(_first(stats, "delta_pct", "delta-perc"))
    if category in {"Value Opportunity", "Prime Collection"} and delta is not None:
        return abs(delta)
    return 0.0


def _why_it_qualifies(
    listing: Mapping[str, Any], category: str | None
) -> str | None:
    existing = _clean_text(
        _first(listing, "why_it_qualifies", "selection_reason", "rationale")
    )
    if existing:
        return existing[:140]
    stats = listing.get("market_stats")
    stats = stats if isinstance(stats, Mapping) else {}
    delta = _as_number(_first(listing, "delta_pct", "delta-perc"))
    if delta is None:
        delta = _as_number(_first(stats, "delta_pct", "delta-perc"))
    if category == "Value Opportunity" and delta is not None and delta < 0:
        return f"{abs(delta):.0f}% below the selected market benchmark."
    if category == "Prime Collection" and delta is not None and delta > 0:
        return f"{delta:.0f}% above the selected market benchmark."
    return None


def select_opportunities(
    listings: Iterable[Mapping[str, Any]],
    *,
    city_name: str,
    snapshot_id: str,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Select snapshot-specific opportunities without using an LLM.

    The input list is expected to be a pre-filtered set of Property Listing
    records from the authoritative pipeline.  This function never writes to
    those records and never treats a missing numeric field as zero.
    """
    candidates: list[dict[str, Any]] = []
    for source_index, raw in enumerate(listings):
        if not isinstance(raw, Mapping):
            continue
        # ``list_collection_items`` returns Webflow records with their values
        # nested under ``fieldData``. Accept that live shape as well as the
        # flat export shape used by the legacy synchronizer.
        field_data = raw.get("fieldData")
        if isinstance(field_data, Mapping):
            source = dict(field_data)
            for identity_key in ("id", "name", "slug"):
                if raw.get(identity_key) is not None:
                    source.setdefault(identity_key, raw[identity_key])
        else:
            source = raw
        explicit_city = _clean_text(
            _first(source, "city", "city_name", "location_city")
        )
        if explicit_city and slugify(explicit_city) != slugify(city_name):
            continue

        stats = source.get("market_stats")
        stats = stats if isinstance(stats, Mapping) else {}
        category = _normalize_category(
            _first(
                source,
                "opportunity_category",
                "category",
                "primary_category",
                "investment-tag",
                "investment_tag",
            )
        )
        if category is None:
            category = _normalize_category(
                _first(stats, "primary_category", "category")
            )
        if category is None:
            continue

        listing_id = _clean_text(
            _first(source, "property_listing_id", "webflow_item_id", "item_id", "id")
        )
        listing_slug = _clean_text(_first(source, "slug", "property_slug"))
        name = _clean_text(_first(source, "name", "development_name", "title"))
        if not listing_id and not listing_slug:
            continue

        score = _listing_score(source, category)
        row: dict[str, Any] = {
            "snapshot_id": snapshot_id,
            "city_name": city_name,
            "property_listing_id": listing_id,
            "property_slug": listing_slug,
            "development_name": name,
            "opportunity_category": category,
            "selection_score": round(score, 4),
            "source_index": source_index,
        }
        why = _why_it_qualifies(source, category)
        if why:
            row["why_it_qualifies"] = why
        for output_key, aliases in {
            "price_usd_min": ("price_usd_min", "default_price_min", "price_min"),
            "price_usd_max": ("price_usd_max", "default_price_max", "price_max"),
            "price_per_sqm": ("price_per_sqm", "price-per-sqm-2", "price-per-sqm"),
            "bedrooms": ("bedrooms", "bedroom_count"),
            "size_m2_min": ("size_m2_min", "size-m2-min-2"),
            "size_m2_max": ("size_m2_max", "size-m2-max-2"),
        }.items():
            value = _positive_number(_first(source, *aliases))
            if value is not None:
                row[output_key] = int(value) if output_key == "bedrooms" else value
        for output_key, aliases in {
            "analyst_rating": (
                "analyst_rating",
                "analyst-rating",
                "investment_rating",
                "rating",
            ),
            "data_freshness": (
                "data_freshness",
                "data-freshness",
                "freshness_state",
                "source_health",
            ),
        }.items():
            value = _clean_text(_first(source, *aliases))
            if value:
                row[output_key] = value
        candidates.append(row)

    candidates.sort(
        key=lambda item: (
            -float(item.get("selection_score") or 0),
            item.get("opportunity_category") or "",
            item.get("development_name") or "",
            int(item.get("source_index") or 0),
        )
    )
    for rank, item in enumerate(candidates[: max(0, limit)], start=1):
        item["rank"] = rank
        item["featured"] = rank == 1
    return candidates[: max(0, limit)]


def _build_forces(research_data: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Keep market forces as claims with research provenance.

    Older fixtures use strings; they remain readable as unverified claims.  The
    Gemini adapter supplies mappings with source IDs, which are retained through
    the package and evidence ledger instead of being flattened away.
    """
    result: dict[str, list[dict[str, Any]]] = {"tailwinds": [], "headwinds": []}
    for key in result:
        values = research_data.get(key)
        if not isinstance(values, list):
            continue
        # Keep the complete research list.  The city page renders all forces
        # inline and must not lose claims at the package boundary.
        for value in values:
            if isinstance(value, Mapping):
                text = _clean_text(
                    _first(value, "text", "claim", "content", "summary")
                )
                source_ids = value.get("source_ids") or value.get("evidence_ids") or []
            else:
                text = _clean_text(value)
                source_ids = []
            if text:
                result[key].append(
                    {
                        "text": text,
                        "source_ids": [str(item) for item in source_ids if str(item).strip()],
                    }
                )
    return result


def _build_evidence(
    payload: Mapping[str, Any], research_data: Mapping[str, Any]
) -> list[dict[str, Any]]:
    raw_sources: list[Any] = []
    for source_container in (
        _first(payload, "sources", "evidence"),
        _first(research_data, "sources", "evidence"),
    ):
        if isinstance(source_container, list):
            raw_sources.extend(source_container)
    evidence: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, source in enumerate(raw_sources):
        if not isinstance(source, Mapping):
            continue
        title = _clean_text(_first(source, "title", "name", "source_title"))
        if not title:
            continue
        dedupe_key = str(
            _first(source, "internal_id", "source_id", "document_id", "id", "public_url", "url")
            or title
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        row: dict[str, Any] = {
            "title": title,
            "display_order": index,
        }
        for output_key, aliases in {
            "source_type": ("source_type", "type"),
            "publisher": ("publisher", "source", "organization"),
            "public_url": ("public_url", "url", "link"),
            "internal_id": ("internal_id", "document_id", "id"),
            "relevance_note": ("relevance_note", "note", "summary"),
            "confidence": ("confidence", "confidence_state"),
            "source_quality": ("source_quality", "quality"),
            "observed_at": ("observed_at", "observation_date", "date"),
            "last_verified": ("last_verified", "verified_at"),
            "published_at": ("published_at", "publication_date"),
        }.items():
            value = _clean_text(_first(source, *aliases))
            if value:
                row[output_key] = value
        evidence.append(row)
    return evidence


def _research_metadata(research_data: Mapping[str, Any]) -> dict[str, Any]:
    """Return bounded research provenance for the package manifest."""
    raw_sources = research_data.get("sources") or research_data.get("evidence") or []
    sources = raw_sources if isinstance(raw_sources, list) else []
    source_ids = [
        str(_first(source, "internal_id", "source_id", "id"))
        for source in sources
        if isinstance(source, Mapping)
        and _first(source, "internal_id", "source_id", "id")
    ]
    status = _clean_text(research_data.get("research_status"))
    if not status:
        status = "provided_unverified" if research_data else "missing"
    metadata = {
        "packet_version": _clean_text(research_data.get("research_packet_version")),
        "status": status,
        "provider": _clean_text(research_data.get("provider")),
        "model": _clean_text(research_data.get("model")),
        "prompt_version": _clean_text(research_data.get("prompt_version")),
        "generated_at": _iso_datetime(research_data.get("generated_at")),
        "grounding_source_count": int(research_data.get("grounding_source_count") or 0),
        "confidence": _clean_text(research_data.get("confidence")),
        "source_count": len(sources),
        "source_ids": source_ids,
        "gaps": [
            str(item).strip()
            for item in research_data.get("gaps") or []
            if str(item).strip()
        ],
    }
    return {key: value for key, value in metadata.items() if value not in (None, [], "")}


def _source_health(payload: Mapping[str, Any], research_data: Mapping[str, Any]) -> str | None:
    return _clean_text(
        _first(
            payload,
            "source_health",
            "source_health_state",
            "data_state",
            "source_warning",
        )
        or _first(
            research_data,
            "source_health",
            "source_health_state",
            "data_state",
        )
    )


def build_city_intelligence_package(
    payload: Mapping[str, Any],
    research_data: Mapping[str, Any] | None = None,
    *,
    city_name: str | None = None,
    property_listings: Iterable[Mapping[str, Any]] | None = None,
    snapshot_id: str | None = None,
    as_of: Any = None,
    source_cutoff: Any = None,
    generated_at: Any = None,
    now: Any = None,
    metadata: Mapping[str, Any] | None = None,
    freshness_policy: FreshnessPolicy = FreshnessPolicy(),
) -> dict[str, Any]:
    """Build a versioned package without mutating any external system."""
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    source_payload = dict(payload)
    normalized = _unwrap_payload(payload)
    research = dict(research_data or {})
    resolved_city = _clean_text(city_name or _first(normalized, "city_name", "city"))
    if not resolved_city:
        raise CityPackageValidationError(
            [{"code": "city_missing", "message": "city_name is required"}]
        )

    resolved_as_of = as_of
    if resolved_as_of is None:
        resolved_as_of = _first(normalized, "timestamp", "snapshot_date", "last_updated")
    resolved_as_of_iso = _iso_datetime(resolved_as_of)
    resolved_source_cutoff = _iso_datetime(source_cutoff) or resolved_as_of_iso
    resolved_generated_at = _iso_datetime(generated_at) or datetime.now(
        timezone.utc
    ).isoformat().replace("+00:00", "Z")
    source_hash = _json_hash(source_payload)
    resolved_snapshot_id = _clean_text(snapshot_id)
    if not resolved_snapshot_id:
        date_key = (resolved_as_of_iso or resolved_generated_at)[:10]
        resolved_snapshot_id = (
            f"{slugify(resolved_city)}-{date_key}-{source_hash[:10]}"
        )

    source_health = _source_health(normalized, research)
    availability = _build_availability(normalized)
    price_ranges = _build_price_ranges(normalized)
    weekly_updates = _build_weekly_updates(normalized)
    price_sqm_history = _build_price_sqm_history(normalized)
    news_window_days = min(
        MAX_RECENT_NEWS_DAYS,
        max(1, int(research.get("news_window_days") or normalized.get("news_window_days") or MAX_RECENT_NEWS_DAYS)),
    )
    news = _build_news(
        normalized,
        research,
        reference_at=resolved_generated_at or resolved_as_of_iso,
        max_age_days=news_window_days,
    )
    neighborhoods = _build_neighborhoods(normalized, research, weekly_updates)
    metrics = _build_metrics(normalized)
    forces = _build_forces(research)
    freshness = freshness_state(
        resolved_as_of_iso,
        now=now,
        source_health=source_health,
        partial=bool(
            _first(normalized, "partial", "partial_data", "coverage_partial")
        )
        or availability.get("state") in {"partial", "unverified"},
        policy=freshness_policy,
    )

    try:
        fragments = build_city_intelligence_fragments(research)
    except FragmentValidationError as exc:
        raise CityPackageValidationError(exc.issues) from exc
    semantic_force_lists = {
        key: value
        for key, value in build_semantic_force_lists(research).items()
        if value
    }

    opportunities = select_opportunities(
        property_listings or normalized.get("opportunities") or [],
        city_name=resolved_city,
        snapshot_id=resolved_snapshot_id,
    )

    market_state = _clean_text(
        _first(normalized, "market_state", "market_outlook")
        or _first(research, "market_state", "market_outlook")
    )
    if not market_state:
        # The CMS snapshot contract requires a non-empty market-state field,
        # but MCP-only runs do not have editorial research to support a market
        # outlook. Use an explicit coverage state rather than inventing one.
        market_state = (
            "Partial coverage"
            if availability.get("state") == "partial"
            else "Unverified"
        )
    known_gaps = []
    if not price_ranges:
        known_gaps.append("aggregate price ranges are not currently verified")
    if availability.get("state") in {"partial", "unverified"}:
        known_gaps.append(
            "development-level availability/pricing coverage is partial; unit-level availability is not currently provided by MCP"
        )
    if not price_sqm_history:
        known_gaps.append("historical price/sqm observations are not currently available")
    if not news:
        known_gaps.append("no matching researched-news items were found in the current window")
    research_manifest = _research_metadata(research)
    if research_manifest.get("status") != "grounded":
        known_gaps.append("grounded Gemini city-market research is not currently verified")
    known_gap_summary = "; ".join(known_gaps) or None
    price_range_summary = _price_range_summary(price_ranges)
    city_update = _city_weekly_update(weekly_updates)
    market_update = _market_weekly_update(weekly_updates)
    evidence = _build_evidence(normalized, research)
    evidence_keys = {
        str(row.get("internal_id"))
        for row in evidence
        if row.get("internal_id")
    }
    for news_item in news:
        internal_id = news_item.get("internal_id")
        if internal_id and str(internal_id) in evidence_keys:
            continue
        evidence.append(
            {
                "title": news_item["title"],
                "display_order": len(evidence),
                "source_type": news_item.get("source_type") or "News",
                "publisher": news_item.get("publisher"),
                "public_url": news_item.get("public_url"),
                "internal_id": internal_id,
                "relevance_note": news_item.get("relevance_note"),
                "confidence": news_item.get("confidence"),
                "observed_at": news_item.get("observed_at"),
            }
        )
    content = {
        "city": {"name": resolved_city, "slug": slugify(resolved_city)},
        "as_of": resolved_as_of_iso,
        "source_cutoff": resolved_source_cutoff,
        "freshness": freshness,
        "market_state": market_state,
        "metrics": metrics,
        "forces": forces,
        # The structured force claims remain canonical.  These two bounded
        # strings are only the Rich Text fallback serialization for Webflow.
        "force_fragments": semantic_force_lists,
        "fragments": fragments,
        # Kept as an empty compatibility key.  v3 never creates rows from the
        # legacy asset_classes shape; aggregate data lives in the fields below.
        "unit_economics": [],
        "neighborhoods": neighborhoods,
        "opportunities": opportunities,
        "price_ranges": price_ranges,
        "price_range_summary": price_range_summary,
        "availability": availability,
        "weekly_updates": weekly_updates,
        "price_sqm_history": price_sqm_history,
        "market_weekly_update": dict(market_update) if market_update else {},
        "city_weekly_update": dict(city_update) if city_update else {},
        "news": news,
        "news_window_days": news_window_days,
        "evidence": evidence,
        "research": research_manifest,
    }
    content_hash = _json_hash(content)
    package: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": resolved_snapshot_id,
        "city": content["city"],
        "as_of": content["as_of"],
        "source_cutoff": content["source_cutoff"],
        "freshness": content["freshness"],
        "market_state": content["market_state"],
        "metrics": content["metrics"],
        "forces": content["forces"],
        "force_fragments": content["force_fragments"],
        "fragments": content["fragments"],
        "unit_economics": content["unit_economics"],
        "neighborhoods": content["neighborhoods"],
        "opportunities": content["opportunities"],
        "price_ranges": content["price_ranges"],
        "price_range_summary": content["price_range_summary"],
        "availability": content["availability"],
        "weekly_updates": content["weekly_updates"],
        "price_sqm_history": content["price_sqm_history"],
        "market_weekly_update": content["market_weekly_update"],
        "city_weekly_update": content["city_weekly_update"],
        "news": content["news"],
        "news_window_days": content["news_window_days"],
        "evidence": content["evidence"],
        "research": content["research"],
        "metadata": {
            **dict(metadata or {}),
            "generated_at": resolved_generated_at,
            "source_payload_checksum": source_hash,
            "generated_content_checksum": content_hash,
            "review_state": REVIEW_STATE,
            "source_health": source_health,
            "known_gap_summary": known_gap_summary,
            "sanitized_fragment_tags": [],
        },
    }
    issues = validate_city_intelligence_package(package)
    package["validation"] = {
        "state": "valid" if not issues else "blocked",
        "issues": issues,
    }
    if issues:
        raise CityPackageValidationError(issues)
    return package


def validate_city_intelligence_package(
    package: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return deterministic safety issues; no network calls are performed."""
    issues: list[dict[str, Any]] = []
    if package.get("schema_version") != SCHEMA_VERSION:
        issues.append({"code": "schema_version", "message": "unsupported schema version"})
    if not _clean_text(package.get("snapshot_id")):
        issues.append({"code": "snapshot_id", "message": "snapshot_id is required"})
    city = package.get("city")
    if not isinstance(city, Mapping) or not _clean_text(city.get("name")):
        issues.append({"code": "city", "message": "city.name is required"})
    freshness = package.get("freshness")
    if not isinstance(freshness, Mapping) or freshness.get("state") not in FRESHNESS_STATES:
        issues.append({"code": "freshness", "message": "invalid freshness state"})

    research = package.get("research") or {}
    if not isinstance(research, Mapping):
        issues.append({"code": "research_shape", "message": "research manifest must be an object"})
    else:
        research_status = str(research.get("status") or "missing")
        if research_status not in {"grounded", "unverified_draft", "provided_unverified", "missing"}:
            issues.append({"code": "research_status", "message": "invalid research status"})
        source_count = research.get("source_count")
        source_ids = research.get("source_ids") or []
        if source_count is not None and int(source_count) != len(source_ids):
            issues.append({"code": "research_sources", "message": "research source count does not match source IDs"})
        if research_status == "grounded":
            if int(source_count or 0) <= 0:
                issues.append(
                    {
                        "code": "grounding_sources",
                        "message": "grounded research requires at least one source",
                    }
                )
            if int(research.get("grounding_source_count") or 0) <= 0:
                issues.append(
                    {
                        "code": "grounding_metadata",
                        "message": "grounded research requires Google grounding metadata",
                    }
                )

    fragments = package.get("fragments") or {}
    if not isinstance(fragments, Mapping):
        issues.append({"code": "fragments_shape", "message": "fragments must be an object"})
    else:
        issues.extend(validate_fragment_set(fragments))
        for fragment_name in FRAGMENT_KEYS:
            value = fragments.get(fragment_name)
            if not isinstance(value, str):
                continue
            lowered = value.lower()
            if any(token in lowered for token in ("<script", "style=", " onerror=", " onclick=")):
                issues.append(
                    {
                        "code": "unsafe_fragment",
                        "field": fragment_name,
                        "message": "fragment contains executable or inline styling markup",
                    }
                )

    force_fragments = package.get("force_fragments") or {}
    if not isinstance(force_fragments, Mapping):
        issues.append(
            {
                "code": "force_fragments_shape",
                "message": "force_fragments must be an object",
            }
        )
    else:
        issues.extend(validate_force_fragment_set(force_fragments))

    metrics = package.get("metrics") or {}
    if not isinstance(metrics, Mapping):
        issues.append({"code": "metrics", "message": "metrics must be an object"})
    else:
        for key, metric in metrics.items():
            if not isinstance(metric, Mapping):
                issues.append({"code": "metric_shape", "field": key, "message": "metric must be an object"})
                continue
            value = metric.get("value")
            if value is None:
                issues.append({"code": "metric_null", "field": key, "message": "null metrics must be omitted"})
            if value == 0:
                issues.append({"code": "metric_zero", "field": key, "message": "unknown values must not be represented as zero"})

    forces = package.get("forces") or {}
    if not isinstance(forces, Mapping):
        issues.append({"code": "forces_shape", "message": "forces must be an object"})
    else:
        grounded = isinstance(research, Mapping) and research.get("status") == "grounded"
        for force_name in ("tailwinds", "headwinds"):
            values = forces.get(force_name) or []
            if not isinstance(values, list):
                issues.append({"code": "force_shape", "field": force_name, "message": "market forces must be a list"})
                continue
            for index, force in enumerate(values):
                if isinstance(force, Mapping):
                    if not _clean_text(force.get("text")):
                        issues.append({"code": "force_text", "field": f"{force_name}.{index}", "message": "market force text is required"})
                    if grounded and not force.get("source_ids"):
                        issues.append({"code": "force_provenance", "field": f"{force_name}.{index}", "message": "grounded market forces require source IDs"})
                elif not _clean_text(force):
                    issues.append({"code": "force_text", "field": f"{force_name}.{index}", "message": "market force text is required"})

    snapshot_id = package.get("snapshot_id")
    for index, neighborhood in enumerate(package.get("neighborhoods") or []):
        if not isinstance(neighborhood, Mapping) or not neighborhood.get("slug"):
            issues.append({"code": "neighborhood_identity", "field": str(index), "message": "neighborhood requires a stable slug"})
    for index, opportunity in enumerate(package.get("opportunities") or []):
        if not isinstance(opportunity, Mapping):
            issues.append({"code": "opportunity_shape", "field": str(index), "message": "opportunity must be an object"})
            continue
        if opportunity.get("snapshot_id") != snapshot_id:
            issues.append({"code": "opportunity_snapshot", "field": str(index), "message": "opportunity snapshot mismatch"})
        if not opportunity.get("property_listing_id") and not opportunity.get("property_slug"):
            issues.append({"code": "opportunity_identity", "field": str(index), "message": "opportunity requires a listing id or slug"})
        if opportunity.get("opportunity_category") not in OPPORTUNITY_CATEGORIES:
            issues.append({"code": "opportunity_category", "field": str(index), "message": "unsupported opportunity category"})
        for key in ("price_usd_min", "price_usd_max", "price_per_sqm"):
            if opportunity.get(key) == 0:
                issues.append({"code": "opportunity_zero", "field": f"{index}.{key}", "message": "unknown opportunity values must not be zero"})
    return issues
