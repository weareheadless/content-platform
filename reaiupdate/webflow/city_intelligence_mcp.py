"""Read-only MCP-first source for aggregate City Intelligence snapshots.

The city page no longer needs per-unit inventory rows.  This adapter reads the
MCP SQLite catalog, derives development-level aggregate price/sqm observations,
keeps explicit price ranges when available, detects only *explicit* sold-out
claims, and produces weekly city/region price/sqm observations from history.

There are deliberately no Qdrant, Gemini, or Webflow imports here.  Gemini
research can be supplied separately through ``research_data`` and is merged by
the package builder; this module only owns the structured MCP data boundary.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import unicodedata
from typing import Any, Iterable, Mapping


DEFAULT_MCP_DB = Path("/MCP/data/mcp_catalog.db")
DEFAULT_NEWS_LOG = Path("/REAIupdate/data/news_alerts.jsonl")
MAX_RECENT_NEWS_DAYS = 30
MARKET_SCOPE_NAME = "All tracked cities"
MIN_MARKET_OBSERVATIONS = 10
MIN_MARKET_DEVELOPMENTS = 5

PRICE_COLUMNS = (
    "general",
    "studio",
    "price_1_bed",
    "price_2_bed",
    "price_3_bed",
    "price_4_bed",
    "penthouse",
    "villa",
)

_FULL_SOLD_OUT_RE = re.compile(
    r"(?:currently|fully|completely|entirely|100%|all)\s+sold\s*out"
    r"|(?:project|development|community|property)\b[^.]{0,90}\b"
    r"(?:is|are|remains|now)\s+sold\s*out",
    re.IGNORECASE,
)
_LIMITED_RE = re.compile(
    r"limited|sold|reserved|apartad|agotad|no\s+availability|"
    r"last\s+(?:unit|units)|few\s+(?:unit|units)|"
    r"(?:unit|units)\s+(?:left|remaining)",
    re.IGNORECASE,
)
_PRICE_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _normalise(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii")
    return " ".join(text.lower().split())


def _slug(value: Any) -> str:
    text = _normalise(value)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-") or "unknown"


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _number(value: Any) -> float | None:
    number = _float(value)
    return number


def _timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(value: Any) -> str | None:
    parsed = _timestamp(value)
    return parsed.isoformat().replace("+00:00", "Z") if parsed else None


def _max_timestamp(values: Iterable[Any]) -> str | None:
    parsed = [_timestamp(value) for value in values]
    parsed = [value for value in parsed if value is not None]
    if not parsed:
        return None
    return max(parsed).isoformat().replace("+00:00", "Z")


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _parse_price_range(value: Any) -> dict[str, Any] | None:
    """Parse the catalog's human-readable range without inventing currency."""
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return None
    numbers = []
    for match in _PRICE_NUMBER_RE.findall(text):
        try:
            number = float(match.replace(",", ""))
        except ValueError:
            continue
        # Years and tiny non-price figures are not useful price ranges.
        if number >= 10_000:
            numbers.append(number)
    if not numbers:
        return None
    upper = text.upper()
    currency = (
        "MXN" if "MXN" in upper or "PESO" in upper or "MX$" in upper
        else "USD" if re.search(r"\bUSD\b|\$", upper)
        else "CAD" if "CAD" in upper
        else "EUR" if "EUR" in upper or "EURO" in upper
        else "UNKNOWN"
    )
    return {
        "raw": text,
        "min": min(numbers),
        "max": max(numbers),
        "currency": currency,
    }


def _median(values: Iterable[float]) -> float | None:
    clean = sorted(value for value in values if _float(value) is not None)
    if not clean:
        return None
    middle = len(clean) // 2
    if len(clean) % 2:
        return float(clean[middle])
    return (float(clean[middle - 1]) + float(clean[middle])) / 2


def _connect(db_path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    return connection


def _served_prices():
    try:
        from reaiupdate.lib import served_price
    except ImportError:
        from lib import served_price
    return served_price


def _history_rows(connection: sqlite3.Connection):
    """Located price/m² history, minus rows of documents since removed.

    A removed document's history rows are marked ``expired_at`` and kept; they
    are history, not a figure to aggregate into a market statistic.
    """
    columns = {r[1] for r in connection.execute(
        "PRAGMA table_info(price_sqm_history)").fetchall()}
    expired = " AND expired_at IS NULL" if "expired_at" in columns else ""
    return connection.execute(
        "SELECT * FROM price_sqm_history WHERE location IS NOT NULL"
        + expired + " ORDER BY captured_at ASC"
    ).fetchall()


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _rows_for_city(
    connection: sqlite3.Connection, city_name: str
) -> list[dict[str, Any]]:
    city_key = _normalise(city_name)
    rows = connection.execute(
        """
        SELECT * FROM developments
        WHERE lifecycle_state = 'active'
          AND lower(trim(coalesce(location, ''))) = ?
        ORDER BY name
        """,
        (city_key,),
    ).fetchall()
    # The catalog stores ASCII city values, while callers may use Cancún.
    if rows:
        return [dict(row) for row in rows]
    all_rows = connection.execute(
        "SELECT * FROM developments WHERE lifecycle_state = 'active' ORDER BY name"
    ).fetchall()
    return [
        dict(row)
        for row in all_rows
        if _normalise(dict(row).get("location")) == city_key
    ]


def _documents_for_dev(
    connection: sqlite3.Connection, slug: str
) -> list[dict[str, Any]]:
    if not _table_exists(connection, "extracted"):
        return []
    rows = connection.execute(
        """
        SELECT e.dev_slug, e.drive_file_id, e.doc_type, e.data, e.created_at,
               d.modified_time, d.doc_type AS source_doc_type
        FROM extracted e
        LEFT JOIN documents d
          ON d.dev_slug = e.dev_slug AND d.drive_file_id = e.drive_file_id
        WHERE e.dev_slug = ?
        ORDER BY coalesce(d.modified_time, e.created_at) DESC
        """,
        (slug,),
    ).fetchall()
    return [dict(row) for row in rows]


def _structured_facts(
    connection: sqlite3.Connection, development: Mapping[str, Any]
) -> dict[str, Any]:
    slug = str(development.get("slug") or "")
    rows = _documents_for_dev(connection, slug)
    descriptions: list[str] = []
    ranges: list[tuple[int, str, dict[str, Any], str | None]] = []
    source_times: list[Any] = [development.get("last_verified"), development.get("updated_at")]
    document_types: set[str] = set()
    price_list_present = False

    priority = {"price_list": 0, "availability_map": 1, "brochure": 2}
    for row in rows:
        data = _json_object(row.get("data"))
        description = str(data.get("description") or "").strip()
        if description:
            descriptions.append(description)
        source_times.extend((row.get("modified_time"), row.get("created_at")))
        raw_range = data.get("price_range")
        parsed = _parse_price_range(raw_range)
        doc_type = str(row.get("source_doc_type") or row.get("doc_type") or "")
        normalized_doc_type = _normalise(doc_type)
        normalized_doc_type_label = normalized_doc_type.replace("_", " ").replace("-", " ")
        if normalized_doc_type:
            document_types.add(normalized_doc_type)
        if normalized_doc_type_label in {"price list", "pricelist"}:
            price_list_present = True
        if parsed and doc_type in priority:
            ranges.append((priority[doc_type], str(row.get("modified_time") or row.get("created_at") or ""), parsed, doc_type))

    development_range = _parse_price_range(development.get("price_range"))
    if development_range:
        ranges.append((-1, str(development.get("last_verified") or ""), development_range, "development"))
    ranges.sort(key=lambda item: (item[0], item[1]), reverse=False)
    # Within the same source type, the newest extraction wins.  A canonical
    # development value wins over extracted values when it is populated.
    selected_range = None
    if ranges:
        best_priority = min(item[0] for item in ranges)
        candidates = [item for item in ranges if item[0] == best_priority]
        selected_range = max(candidates, key=lambda item: item[1])[2]

    text = " ".join(descriptions)
    status = _normalise(development.get("status"))
    if status in {"sold out", "sold-out", "soldout", "fully sold"}:
        availability_state = "sold_out"
        availability_note = "Catalog status explicitly marks this development as sold out."
    elif _FULL_SOLD_OUT_RE.search(text):
        availability_state = "sold_out"
        availability_note = "Source documents explicitly describe the full development as sold out."
    elif _LIMITED_RE.search(text) or status in {"limited"}:
        availability_state = "limited"
        availability_note = "Source documents mention sold, reserved, or availability conditions; full inventory is not exposed."
    else:
        availability_state = "unknown"
        availability_note = None

    return {
        "price_range": selected_range,
        "availability_state": availability_state,
        "availability_note": availability_note,
        "price_list_present": price_list_present,
        "document_types": sorted(document_types),
        "source_cutoff": _max_timestamp(source_times),
        "descriptions": descriptions,
    }


def _price_sqm_facts(
    connection: sqlite3.Connection, slug: str
) -> dict[str, Any]:
    if not _table_exists(connection, "price_sqm"):
        return {"median": None, "currency": None, "source_cutoff": None}
    # Plan §3 / step 4: the development's served price (newest current list of
    # the repaired reader), not a column-by-column mix of every stored row.
    row = _served_prices().served_row(connection, slug)
    if row is None:
        return {"median": None, "currency": None, "observation_count": 0,
                "source_cutoff": None}
    latest: dict[str, float] = {}
    for column in PRICE_COLUMNS:
        value = _float(row.get(column))
        if value is not None:
            latest[column] = value
    currency = str(row["currency"]).upper() if row.get("currency") else None
    return {
        "median": _median(latest.values()),
        "currency": currency,
        "observation_count": len(latest),
        "source_cutoff": _max_timestamp((row.get("updated_at"),)),
    }


def _development_fact(
    connection: sqlite3.Connection, development: Mapping[str, Any]
) -> dict[str, Any]:
    slug = str(development.get("slug") or "")
    structured = _structured_facts(connection, development)
    pps = _price_sqm_facts(connection, slug)
    source_cutoff = _max_timestamp((structured.get("source_cutoff"), pps.get("source_cutoff")))
    price_range = structured.get("price_range")
    has_price_observation = pps.get("median") is not None
    has_price_range = (
        isinstance(price_range, Mapping)
        and bool(price_range.get("min"))
        and bool(price_range.get("max"))
    )
    price_available = has_price_observation or has_price_range
    availability_state = structured.get("availability_state") or "unknown"
    availability_note = structured.get("availability_note")
    if availability_state == "unknown":
        if price_available:
            availability_state = "available_with_prices"
            availability_note = (
                "Current price-per-square-meter or price-range observations are present; "
                "unit-level inventory is not exposed."
            )
        else:
            availability_state = "not_currently_priced"
            availability_note = (
                "No current price-per-square-meter observation or parsed price list was "
                "available in the MCP snapshot. This may indicate unavailable or sold-out "
                "inventory, but it is not a confirmed sold-out status."
            )
    elif availability_state == "limited" and price_available:
        availability_note = (
            f"{availability_note or 'Limited availability signal observed.'} "
            "Current pricing is also present."
        )
    return {
        "slug": slug,
        "name": development.get("name") or slug,
        "location": development.get("location"),
        "zone": development.get("zone") or "Unspecified",
        "price_sqm": pps.get("median"),
        "price_sqm_currency": pps.get("currency") or (structured.get("price_range") or {}).get("currency"),
        "price_range": price_range,
        "price_available": price_available,
        "price_list_present": bool(structured.get("price_list_present")),
        "availability_state": availability_state,
        "availability_note": availability_note,
        "source_cutoff": source_cutoff,
    }


def _bands(facts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for fact in facts:
        price_range = fact.get("price_range")
        if isinstance(price_range, Mapping) and price_range.get("min") and price_range.get("max"):
            grouped[str(price_range.get("currency") or "UNKNOWN").upper()].append(price_range)
    result = []
    for currency, ranges in sorted(grouped.items()):
        result.append(
            {
                "currency": currency,
                "min": min(float(item["min"]) for item in ranges),
                "max": max(float(item["max"]) for item in ranges),
                "development_count": len(ranges),
            }
        )
    return result


def _availability_summary(facts: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = list(facts)
    sold_out = sum(row.get("availability_state") == "sold_out" for row in rows)
    limited = sum(row.get("availability_state") == "limited" for row in rows)
    available_with_prices = sum(
        row.get("availability_state") == "available_with_prices" for row in rows
    )
    priced = sum(bool(row.get("price_available")) for row in rows)
    no_current_price = len(rows) - priced
    price_list = sum(bool(row.get("price_list_present")) for row in rows)
    explicit_statuses = sold_out + limited
    if not rows:
        state = "unverified"
    elif no_current_price or available_with_prices:
        # Pricing is a useful availability proxy, but it is not a complete
        # unit-level inventory feed. Keep aggregate coverage explicitly partial.
        state = "partial"
    else:
        state = "observed"
    result = {
        "state": state,
        "source": "MCP extracted source descriptions and development status",
        # These are development-level signals, not mutually exclusive unit
        # inventory states.  Keep the fact explicit so a presentation layer
        # cannot accidentally turn them into a percentage composition chart.
        "availability_categories_exclusive": False,
        "total_developments": len(rows),
        "priced_developments": priced,
        "available_with_prices_developments": available_with_prices,
        "no_current_price_developments": no_current_price,
        "price_list_developments": price_list,
        "observed_developments": explicit_statuses,
        "availability_note": (
            "Development-level pricing and source-status signals are available; "
            "MCP does not expose a complete unit-level availability feed."
        ),
    }
    if state != "unverified":
        result.update({"sold_out_developments": sold_out, "limited_developments": limited})
    return result


def _row_pps(row: Mapping[str, Any]) -> float | None:
    return _median(_float(row.get(column)) for column in PRICE_COLUMNS)


def _week_key(value: Any) -> str | None:
    parsed = _timestamp(value)
    if parsed is None:
        return None
    iso = parsed.date().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _weekly_updates(
    connection: sqlite3.Connection, city_name: str
) -> list[dict[str, Any]]:
    if not _table_exists(connection, "price_sqm_history"):
        return []
    city_key = _normalise(city_name)
    rows = _history_rows(connection)
    grouped: dict[tuple[str, str, str], list[tuple[float, str, str]]] = defaultdict(list)
    scope_names: dict[tuple[str, str], str] = {}
    for raw in rows:
        row = dict(raw)
        pps = _row_pps(row)
        week = _week_key(row.get("captured_at"))
        if pps is None or week is None:
            continue
        location = str(row.get("location") or "").strip()
        if not location:
            continue
        currency = str(row.get("currency") or "UNKNOWN").upper()
        zone = str(row.get("zone") or "Unspecified").strip() or "Unspecified"
        zone_key = _normalise(zone) or "unspecified"
        captured_at = str(row.get("captured_at") or "")
        development = str(row.get("dev_slug") or "").strip() or f"{location}:{captured_at}"

        # The city and zone series remain available for neighborhood context,
        # but the primary weekly signal must be broad enough to avoid treating
        # one or two development records as a market move. The market series
        # uses every tracked location in the catalog and keeps its currency
        # selection explicit below.
        grouped[("market", MARKET_SCOPE_NAME, currency)].append(
            (pps, captured_at, development)
        )
        scope_names.setdefault(("market", MARKET_SCOPE_NAME), MARKET_SCOPE_NAME)
        if _normalise(location) != city_key:
            continue
        scope_names.setdefault(("region", zone_key), zone)
        grouped[("city", city_name, currency)].append((pps, captured_at, development))
        grouped[("region", zone_key, currency)].append((pps, captured_at, development))

    buckets: dict[tuple[str, str, str, str], list[tuple[float, str, str]]] = defaultdict(list)
    for (scope_type, scope_name, currency), values in grouped.items():
        for pps, captured_at, development in values:
            week = _week_key(captured_at)
            if week:
                buckets[(scope_type, scope_name, currency, week)].append(
                    (pps, captured_at, development)
                )

    by_scope: dict[tuple[str, str, str], list[tuple[str, float, str, int, int]]] = defaultdict(list)
    for (scope_type, scope_name, currency, week), values in buckets.items():
        current = _median(value for value, _, _ in values)
        latest_at = max(timestamp for _, timestamp, _ in values)
        if current is not None:
            by_scope[(scope_type, scope_name, currency)].append(
                (
                    week,
                    current,
                    latest_at,
                    len(values),
                    len({development for _, _, development in values}),
                )
            )

    updates: list[dict[str, Any]] = []
    # Keep one currency per scope: the currency with the most historical
    # observations. Combining MXN and USD in one trend would create a false
    # weekly move rather than a market signal.
    selected_scopes: dict[tuple[str, str], tuple[str, list[tuple[str, float, str]]]] = {}
    for (scope_type, scope_name, currency), series in by_scope.items():
        key = (scope_type, scope_name)
        current = selected_scopes.get(key)
        if current is None or len(series) > len(current[1]):
            selected_scopes[key] = (currency, series)

    for (scope_type, scope_name), (currency, series) in selected_scopes.items():
        series.sort(key=lambda item: item[0])
        selected_index = len(series) - 1
        eligible_pair = True
        if scope_type == "market":
            eligible_pair = False
            # A late single-development capture must not become the apparent
            # regional weekly move. Use the most recent pair with enough
            # independent development coverage; if none exists, withhold the
            # change rather than turning a thin sample into a market signal.
            for index in range(len(series) - 1, 0, -1):
                current_candidate = series[index]
                previous_candidate = series[index - 1]
                if (
                    current_candidate[3] >= MIN_MARKET_OBSERVATIONS
                    and current_candidate[4] >= MIN_MARKET_DEVELOPMENTS
                    and previous_candidate[3] >= MIN_MARKET_OBSERVATIONS
                    and previous_candidate[4] >= MIN_MARKET_DEVELOPMENTS
                ):
                    selected_index = index
                    eligible_pair = True
                    break
        current_week, current, current_at, observation_count, development_count = series[selected_index]
        previous = series[selected_index - 1][1] if selected_index > 0 and eligible_pair else None
        change = ((current - previous) / previous * 100) if previous else None
        update = {
            "scope_type": scope_type,
            "scope_name": scope_names.get((scope_type, scope_name), scope_name),
            "week": current_week,
            "currency": currency,
            "current_price_sqm": round(current, 2),
            "previous_price_sqm": round(previous, 2) if previous is not None else None,
            "change_percent": round(change, 2) if change is not None else None,
            "as_of": _iso(current_at),
            "coverage_state": "observed" if eligible_pair and previous is not None else "partial",
            "observation_count": observation_count,
            "development_count": development_count,
        }
        if scope_type == "market" and selected_index != len(series) - 1:
            latest = series[-1]
            update.update(
                {
                    "latest_available_week": latest[0],
                    "latest_available_observation_count": latest[3],
                    "latest_available_development_count": latest[4],
                    "coverage_note": (
                        f"The latest captured week ({latest[0]}) was withheld from the change signal "
                        f"because it covered only {latest[4]} development(s)."
                    ),
                }
            )
        elif scope_type == "market" and not eligible_pair:
            update["coverage_note"] = (
                "Regional change withheld because the latest two captured weeks do not "
                f"each cover at least {MIN_MARKET_DEVELOPMENTS} developments."
            )
        updates.append(update)
    return sorted(updates, key=lambda item: (item["scope_type"], item["scope_name"]))


def _price_sqm_history(
    connection: sqlite3.Connection,
    city_name: str,
    *,
    max_weeks: int = 16,
) -> list[dict[str, Any]]:
    """Return weekly historical price/sqm observations without mixing currencies."""
    if not _table_exists(connection, "price_sqm_history"):
        return []
    city_key = _normalise(city_name)
    buckets: dict[tuple[str, str, str, str], dict[str, Any]] = defaultdict(
        lambda: {"values": [], "development_slugs": set(), "latest_at": None}
    )
    rows = _history_rows(connection)
    for raw in rows:
        row = dict(raw)
        location = str(row.get("location") or "").strip()
        if not location:
            continue
        value = _row_pps(row)
        week = _week_key(row.get("captured_at"))
        if value is None or week is None:
            continue
        currency = str(row.get("currency") or "UNKNOWN").upper()
        zone = str(row.get("zone") or "Unspecified").strip() or "Unspecified"
        scopes = [("market", MARKET_SCOPE_NAME)]
        if _normalise(location) == city_key:
            scopes.extend((("city", city_name), ("region", zone)))
        for scope_type, scope_name in scopes:
            bucket = buckets[(scope_type, scope_name, currency, week)]
            bucket["values"].append(value)
            if row.get("dev_slug"):
                bucket["development_slugs"].add(str(row["dev_slug"]))
            captured_at = _timestamp(row.get("captured_at"))
            latest_at = bucket.get("latest_at")
            if captured_at is not None and (latest_at is None or captured_at > latest_at):
                bucket["latest_at"] = captured_at

    by_scope_currency: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for (scope_type, scope_name, currency, week), bucket in buckets.items():
        current = _median(bucket["values"])
        if current is None:
            continue
        latest_at = bucket.get("latest_at")
        by_scope_currency[(scope_type, scope_name, currency)].append(
            {
                "scope_type": scope_type,
                "scope_name": scope_name,
                "week": week,
                "currency": currency,
                "price_sqm": round(current, 2),
                "observation_count": len(bucket["values"]),
                "development_count": len(bucket["development_slugs"]),
                "as_of": latest_at.isoformat().replace("+00:00", "Z") if latest_at else None,
            }
        )

    selected: dict[tuple[str, str], tuple[str, list[dict[str, Any]]]] = {}
    for (scope_type, scope_name, currency), series in by_scope_currency.items():
        key = (scope_type, scope_name)
        series.sort(key=lambda item: item["week"])
        current = selected.get(key)
        if current is None or len(series) > len(current[1]) or (
            len(series) == len(current[1]) and currency < current[0]
        ):
            selected[key] = (currency, series)

    result: list[dict[str, Any]] = []
    for _scope, (_currency, series) in selected.items():
        result.extend(series[-max(1, max_weeks) :])
    return sorted(
        result,
        key=lambda item: (item["scope_type"], item["scope_name"], item["week"]),
    )


def load_weekly_news(
    news_path: str | Path = DEFAULT_NEWS_LOG,
    *,
    city_name: str,
    development_names: Iterable[str],
    now: Any = None,
    days: int = 30,
) -> list[dict[str, Any]]:
    """Read the local news log without depending on the legacy Qdrant store."""
    path = Path(news_path)
    if not path.exists():
        return []
    current = _timestamp(now) or datetime.now(timezone.utc)
    news_days = min(MAX_RECENT_NEWS_DAYS, max(1, int(days)))
    cutoff = current.timestamp() - news_days * 86400
    city_key = _normalise(city_name)
    names = [_normalise(name) for name in development_names if _normalise(name)]
    result: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                raw = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            observed = _timestamp(raw.get("timestamp"))
            if observed is None or observed.timestamp() < cutoff:
                continue
            listing = _normalise(raw.get("listing"))
            raw_city = _normalise(raw.get("city") or raw.get("location"))
            city_matches = bool(raw_city and raw_city == city_key)
            development_matches = bool(
                listing and any(listing in name or name in listing for name in names)
            )
            if not city_matches and not development_matches:
                # Prefer an explicit city when available. Legacy alerts without
                # a city remain safe because they still require a development-name
                # match; a generic alert is never assigned by city alone.
                continue
            result.append(
                {
                    "title": raw.get("summary") or raw.get("listing") or "Market update",
                    "source_type": "News",
                    "publisher": "CASAMIGO research pipeline",
                    "relevance_note": raw.get("summary"),
                    "observed_at": observed.isoformat().replace("+00:00", "Z"),
                    "published_at": observed.isoformat().replace("+00:00", "Z"),
                    "internal_id": f"news:{_slug(raw.get('listing'))}:{observed.isoformat()}",
                    "development_name": raw.get("listing"),
                    "category": raw.get("category"),
                    "public_url": raw.get("public_url") or raw.get("url"),
                    "city": city_name,
                    "city_key": city_key,
                }
            )
    return sorted(result, key=lambda item: item["observed_at"], reverse=True)


def build_mcp_city_payload(
    city_name: str,
    *,
    db_path: str | Path = DEFAULT_MCP_DB,
    news_path: str | Path = DEFAULT_NEWS_LOG,
    now: Any = None,
    news_days: int = 30,
) -> dict[str, Any]:
    """Build the package input for one city from the MCP catalog only."""
    if not str(city_name or "").strip():
        raise ValueError("city_name is required")
    connection = _connect(db_path)
    try:
        developments = _rows_for_city(connection, city_name)
        facts = [_development_fact(connection, development) for development in developments]
        observed_pps = [fact for fact in facts if fact.get("price_sqm") is not None]
        currency_counts: dict[str, int] = defaultdict(int)
        for fact in observed_pps:
            currency_counts[str(fact.get("price_sqm_currency") or "UNKNOWN").upper()] += 1
        dominant_currency = max(currency_counts, key=currency_counts.get) if currency_counts else None
        dominant_pps = [
            fact["price_sqm"] for fact in observed_pps
            if str(fact.get("price_sqm_currency") or "UNKNOWN").upper() == dominant_currency
        ] if dominant_currency else []

        regions: dict[str, list[dict[str, Any]]] = defaultdict(list)
        region_names: dict[str, str] = {}
        for fact in facts:
            raw_region = str(fact.get("zone") or "Unspecified").strip() or "Unspecified"
            region_key = _normalise(raw_region) or "unspecified"
            region_names.setdefault(region_key, raw_region)
            regions[region_key].append(fact)
        region_rows = []
        for region_key, region_facts in sorted(regions.items()):
            region_name = region_names[region_key]
            region_observed = [fact for fact in region_facts if fact.get("price_sqm") is not None]
            region_counts: dict[str, int] = defaultdict(int)
            for fact in region_observed:
                region_counts[str(fact.get("price_sqm_currency") or "UNKNOWN").upper()] += 1
            region_currency = max(region_counts, key=region_counts.get) if region_counts else None
            region_pps = [
                fact["price_sqm"] for fact in region_observed
                if str(fact.get("price_sqm_currency") or "UNKNOWN").upper() == region_currency
            ] if region_currency else []
            availability = _availability_summary(region_facts)
            region_rows.append(
                {
                    "name": region_name,
                    "median_pps": _median(region_pps),
                    "price_sqm_currency": region_currency,
                    "count": len(region_facts),
                    "observation_count": len(region_observed),
                    "price_ranges": _bands(region_facts),
                    "availability_state": availability["state"],
                    "sold_out_developments": availability.get("sold_out_developments"),
                    "limited_developments": availability.get("limited_developments"),
                    "priced_developments": availability.get("priced_developments"),
                    "available_with_prices_developments": availability.get(
                        "available_with_prices_developments"
                    ),
                    "no_current_price_developments": availability.get(
                        "no_current_price_developments"
                    ),
                    "price_list_developments": availability.get("price_list_developments"),
                }
            )

        availability = _availability_summary(facts)
        source_cutoff = _max_timestamp(fact.get("source_cutoff") for fact in facts)
        weekly_updates = _weekly_updates(connection, city_name)
        price_history = _price_sqm_history(connection, city_name)
        development_names = [str(fact.get("name") or "") for fact in facts]
        weekly_news = load_weekly_news(
            news_path,
            city_name=city_name,
            development_names=development_names,
            now=now,
            days=news_days,
        )
        payload: dict[str, Any] = {
            "city_name": city_name,
            "snapshot_date": source_cutoff or _iso(now) or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "source_cutoff": source_cutoff,
            "source_health": (
                f"mcp:developments={len(facts)};price_sqm={len(observed_pps)};"
                f"price_ranges={sum(len(fact.get('price_range') or {}) > 0 for fact in facts)};"
                f"availability={availability['state']};history={len(price_history)}"
            ),
            "macro": {
                "city_median_pps": _median(dominant_pps),
                "city_median_pps_currency": dominant_currency,
                "active_developments": len(facts),
                "observed_developments": len(observed_pps),
                "sold_out_developments": availability.get("sold_out_developments", 0),
                "limited_availability_developments": availability.get("limited_developments", 0),
                "priced_developments": availability.get("priced_developments", 0),
                "available_with_prices_developments": availability.get(
                    "available_with_prices_developments", 0
                ),
                "no_current_price_developments": availability.get(
                    "no_current_price_developments", 0
                ),
                "price_list_developments": availability.get("price_list_developments", 0),
                "price_ranges": _bands(facts),
            },
            "regions": region_rows,
            "price_ranges": _bands(facts),
            "availability": availability,
            "weekly_updates": weekly_updates,
            "price_sqm_history": price_history,
            "news": weekly_news,
            "news_window_days": min(MAX_RECENT_NEWS_DAYS, max(1, int(news_days))),
            "sources": [
                {
                    "title": "MCP catalog aggregate observations",
                    "source_type": "Market Data",
                    "publisher": "CASAMIGO MCP catalog",
                    "internal_id": "mcp_catalog.db",
                    "observed_at": source_cutoff,
                    "confidence": "Medium" if observed_pps else "Unverified",
                    "relevance_note": "Development-level price/sqm, pricing availability, and catalog observations; no complete unit-level inventory feed is exposed.",
                },
                *weekly_news,
            ],
        }
        return payload
    finally:
        connection.close()
