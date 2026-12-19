"""Read-only weekly price/sqm trend calculations.

The history table stores one snapshot per source price list, not one row per
development.  This module reduces that history to comparable development-level
observations before calculating a city/zone delta:

* the baseline is the latest known value on or before ``as_of - days``;
* the current value must have been observed inside the requested window;
* both observations must use the same known currency;
* a development contributes at most once per group/currency/unit type.

That last rule is important: averaging raw history rows would overweight
developments that have several price-list files or frequent revisions.  Rows
with an unknown, mixed, or missing currency are excluded rather than silently
combining incomparable values.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import fmean, median

from . import db


KNOWN_CURRENCIES = frozenset({"CAD", "EUR", "MXN", "USD"})
GROUPINGS = frozenset({"location", "zone", "location_zone"})
ALL_UNIT_TYPES = tuple(db.UNIT_TYPE_TO_COL)


def _parse_timestamp(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _label(value) -> str | None:
    text = str(value or "").strip()
    return text or None


def _currency(value) -> str | None:
    text = str(value or "").strip().upper()
    return text if text in KNOWN_CURRENCIES else None


def _group(row: dict, group_by: str) -> tuple[str, str | None, str | None] | None:
    location = _label(row.get("location"))
    zone = _label(row.get("zone"))
    if group_by == "location":
        return (location, location, None) if location else None
    if group_by == "zone":
        return (zone, None, zone) if zone else None
    if location and zone:
        return (f"{location} | {zone}", location, zone)
    return None


def _validate_unit_type(unit_type: str | None) -> str | None:
    if unit_type in (None, "", "all"):
        return None
    if unit_type not in db.UNIT_TYPE_TO_COL:
        allowed = ", ".join(ALL_UNIT_TYPES)
        raise ValueError(f"unsupported unit_type; use one of: {allowed}")
    return unit_type


def _validate_currency(currency: str | None) -> str | None:
    if currency in (None, "", "all"):
        return None
    normalized = str(currency).strip().upper()
    if normalized not in KNOWN_CURRENCIES:
        allowed = ", ".join(sorted(KNOWN_CURRENCIES))
        raise ValueError(f"unsupported currency; use one of: {allowed}")
    return normalized


def _mean(values: list[float]) -> float:
    return float(fmean(values))


def _summary(group_key: str, location: str | None, zone: str | None,
             currency: str, unit_type: str, pairs: list[dict],
             min_observations: int) -> dict | None:
    if len(pairs) < min_observations:
        return None
    baseline = [item["baseline_value"] for item in pairs]
    current = [item["current_value"] for item in pairs]
    baseline_mean = _mean(baseline)
    current_mean = _mean(current)
    delta = current_mean - baseline_mean
    delta_pct = (delta / baseline_mean * 100.0) if baseline_mean else None
    pair_delta_pcts = [
        (item["current_value"] - item["baseline_value"])
        / item["baseline_value"] * 100.0
        for item in pairs if item["baseline_value"]
    ]
    if delta > 0:
        direction = "up"
    elif delta < 0:
        direction = "down"
    else:
        direction = "flat"
    return {
        "group_key": group_key,
        "location": location,
        "zone": zone,
        "currency": currency,
        "unit_type": unit_type,
        "observations": len(pairs),
        "development_slugs": sorted({item["dev_slug"] for item in pairs}),
        "baseline_mean": baseline_mean,
        "current_mean": current_mean,
        "delta": delta,
        "delta_pct": delta_pct,
        "baseline_median": float(median(baseline)),
        "current_median": float(median(current)),
        "median_delta": float(median(current)) - float(median(baseline)),
        "median_delta_pct": float(median(pair_delta_pcts)) if pair_delta_pcts else None,
        "direction": direction,
        "baseline_observed_at": max(item["baseline_at"] for item in pairs),
        "current_observed_at": max(item["current_at"] for item in pairs),
    }


def weekly_price_deltas(*, days: int = 7, as_of: str | datetime | None = None,
                        group_by: str = "location_zone",
                        unit_type: str | None = None,
                        currency: str | None = None,
                        min_observations: int = 1) -> dict:
    """Return comparable weekly price/sqm changes grouped by geography.

    ``price_sqm_history`` is append-only and only records changed values (or a
    first baseline).  Consequently this report deliberately returns only
    developments with a baseline and a fresh observation in the requested
    window; it does not turn stale data into a claim that prices are unchanged.
    """
    if isinstance(days, bool) or int(days) != days or not 1 <= int(days) <= 3650:
        raise ValueError("days must be an integer between 1 and 3650")
    days = int(days)
    if group_by not in GROUPINGS:
        raise ValueError("group_by must be location, zone, or location_zone")
    if isinstance(min_observations, bool) or int(min_observations) != min_observations:
        raise ValueError("min_observations must be a positive integer")
    min_observations = int(min_observations)
    if min_observations < 1:
        raise ValueError("min_observations must be a positive integer")

    selected_unit = _validate_unit_type(unit_type)
    selected_currency = _validate_currency(currency)
    end = _parse_timestamp(as_of) or datetime.now(timezone.utc)
    baseline_boundary = end - timedelta(days=days)

    # Candidate key is development + geography + currency + unit.  This lets a
    # development have several source files without counting every file as a
    # separate market observation.
    candidates: dict[tuple, dict[str, dict]] = {}
    history_rows = 0
    eligible_rows = 0
    excluded_missing_group = 0
    excluded_unusable_currency = 0
    excluded_currency_filter = 0
    conn = db.get_conn()
    # Rows of a removed document are marked `expired_at` (kept as history,
    # never aggregated into a trend).
    rows = conn.execute(
        "SELECT * FROM price_sqm_history WHERE "
        + db.history_live_clause(conn)).fetchall()
    for raw in rows:
        history_rows += 1
        row = dict(raw)
        captured = _parse_timestamp(row.get("captured_at"))
        if captured is None or captured > end:
            continue
        row_currency = _currency(row.get("currency"))
        if row_currency is None:
            excluded_unusable_currency += 1
            continue
        if selected_currency and row_currency != selected_currency:
            excluded_currency_filter += 1
            continue
        grouped = _group(row, group_by)
        if grouped is None:
            excluded_missing_group += 1
            continue
        group_key, location, zone = grouped
        eligible_rows += 1
        for current_unit, column in db.UNIT_TYPE_TO_COL.items():
            if selected_unit and current_unit != selected_unit:
                continue
            value = row.get(column)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                continue
            if captured <= baseline_boundary:
                slot = "baseline"
            else:
                slot = "current"
            key = (group_key, location, zone, row_currency, current_unit, row.get("dev_slug"))
            candidate = {
                "dev_slug": row.get("dev_slug"),
                "value": float(value),
                "captured_at": captured,
                "row_id": row.get("id") or 0,
            }
            existing = candidates.setdefault(key, {}).get(slot)
            if existing is None or (candidate["captured_at"], candidate["row_id"]) > (
                existing["captured_at"], existing["row_id"]
            ):
                candidates[key][slot] = candidate

    grouped_pairs: dict[tuple, list[dict]] = defaultdict(list)
    for (group_key, location, zone, row_currency, current_unit, dev_slug), slots in candidates.items():
        baseline = slots.get("baseline")
        current = slots.get("current")
        if not baseline or not current:
            continue
        grouped_pairs[(group_key, location, zone, row_currency, current_unit)].append({
            "dev_slug": dev_slug,
            "baseline_value": baseline["value"],
            "current_value": current["value"],
            "baseline_at": _iso(baseline["captured_at"]),
            "current_at": _iso(current["captured_at"]),
        })

    groups = []
    for key, pairs in grouped_pairs.items():
        item = _summary(*key, pairs, min_observations)
        if item is not None:
            groups.append(item)
    groups.sort(key=lambda item: (-abs(item["delta_pct"] or 0), item["group_key"], item["unit_type"], item["currency"]))

    return {
        "as_of": _iso(end),
        "baseline_at": _iso(baseline_boundary),
        "window_days": days,
        "group_by": group_by,
        "unit_type": selected_unit or "all",
        "currency": selected_currency or "all_known",
        "groups": groups,
        "coverage": {
            "history_rows": history_rows,
            "eligible_rows": eligible_rows,
            "paired_development_units": sum(len(items) for items in grouped_pairs.values()),
            "excluded_unusable_currency_rows": excluded_unusable_currency,
            "excluded_currency_filter_rows": excluded_currency_filter,
            "excluded_missing_group_rows": excluded_missing_group,
        },
    }


# A shorter name is useful to scripts and keeps the public API discoverable.
price_deltas = weekly_price_deltas
