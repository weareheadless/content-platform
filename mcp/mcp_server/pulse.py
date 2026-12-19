"""Public, read-only market analytics. No config, credentials or news imports.

The public projection intentionally contains no development/file identifiers,
source paths, notes or document URLs. Prices are asking-price observations, not
sales or inventory. Each development has equal weight within a unit/currency.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import csv
import io
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import median
import tempfile
import unicodedata

DEFAULT_DB = Path("/MCP/data/mcp_catalog.db")
CURRENCIES = {"USD", "MXN", "CAD", "EUR"}
UNITS = {"general": "general", "studio": "studio", "1_bed": "price_1_bed",
         "2_bed": "price_2_bed", "3_bed": "price_3_bed", "4_bed": "price_4_bed",
         "penthouse": "penthouse", "villa": "villa"}
METHODOLOGY = (
    "Coverage is the active Casamigo MCP catalog, not the entire property market. "
    "Prices are asking prices per m²; currencies and unit types are never combined. "
    "Current distributions use the latest valid source per development/currency/unit, including carried-forward observations when a listing has not been refreshed. "
    "Freshness is reported separately so an older list is not mistaken for a newly checked price. "
    "A directional change is only reported when the same development and source file can be paired "
    "across the comparison window; sparse pairs remain explicitly unavailable. "
    "Observation dates are catalog capture times, not transaction or source publication dates. "
    "Pricing coverage does not establish availability, absorption, sales or investment returns."
)


def timestamp(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed).astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def iso(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def key(value):
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    return " ".join(text.lower().split())


def positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def quantile(values, fraction):
    """Linear-interpolated quantile for small, already in-memory groups."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(ordered[lower], 2)
    weight = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * weight, 2)


def bounded(value, name, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer from 1 to {maximum}")
    return value


def build_pulse(db_path=DEFAULT_DB, *, as_of=None, days=7, freshness_days=90,
                min_observations=3, weeks=12):
    """Build a deterministic snapshot in one read transaction; never create a DB.

    Historical replay uses history only; mutable current price_sqm rows are not
    used to fill gaps in an earlier snapshot. Geography/lifecycle are the current
    catalog classification and are explicitly labelled as such.
    """
    bounded(days, "days", 365)
    bounded(freshness_days, "freshness_days", 730)
    bounded(min_observations, "min_observations", 1000)
    bounded(weeks, "weeks", 52)
    end = timestamp(as_of) if as_of is not None else datetime.now(timezone.utc)
    if end is None:
        raise ValueError("as_of must be an ISO timestamp")
    boundary = end - timedelta(days=days)
    fresh = end - timedelta(days=freshness_days)
    history_start = (end - timedelta(weeks=weeks - 1)).date()
    history_start -= timedelta(days=history_start.weekday())
    path = Path(db_path).resolve()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        developments = [dict(row) for row in connection.execute(
            "SELECT slug, location, zone FROM developments WHERE lifecycle_state='active' ORDER BY slug")]
        # Rows of a removed document are marked `expired_at` (kept, not shown);
        # a catalog the migration has not reached has no such column yet.
        history_columns = {r[1] for r in connection.execute(
            "PRAGMA table_info(price_sqm_history)")}
        live = "h.expired_at IS NULL" if "expired_at" in history_columns else "1=1"
        history = [dict(row) for row in connection.execute(
            "SELECT h.* FROM price_sqm_history h JOIN developments d ON d.slug=h.dev_slug "
            "WHERE d.lifecycle_state='active' AND " + live + " ORDER BY h.id")]
    finally:
        connection.close()

    # Canonical current geography prevents spelling/diacritic duplicate groups.
    devs = {row["slug"]: row for row in developments}
    scopes = {("global", "", ""): {"scope": "global", "city": None, "zone": None, "label": "All catalog markets"}}
    memberships = {}
    scope_members = defaultdict(set)
    for dev in developments:
        city, zone = key(dev["location"]), key(dev["zone"])
        member = [("global", "", "")]
        if city:
            member.append(("city", city, ""))
            scopes.setdefault(member[-1], {"scope": "city", "city": str(dev["location"]).strip(), "zone": None,
                                            "label": str(dev["location"]).strip()})
            if zone:
                member.append(("zone", city, zone))
                scopes.setdefault(member[-1], {"scope": "zone", "city": scopes[("city", city, "")]["city"],
                    "zone": str(dev["zone"]).strip(), "label": str(dev["zone"]).strip()})
        memberships[dev["slug"]] = member
        for scope in member:
            scope_members[scope].add(dev["slug"])

    source_latest, source_baseline, weekly, latest_rows = {}, {}, {}, {}
    excluded = defaultdict(int)
    latest_at = None
    history_developments = set()
    recent_history_developments = set()
    history_counts = defaultdict(int)
    for row in history:
        at = timestamp(row.get("captured_at"))
        if at is None or at > end:
            excluded["invalid_or_future_timestamp_rows"] += 1
            continue
        row_key = (row["dev_slug"], row.get("drive_file_id"))
        order = (at, row.get("id") or 0)
        if row_key not in latest_rows or order > latest_rows[row_key]:
            latest_rows[row_key] = order
        currency = str(row.get("currency") or "").strip().upper()
        if currency not in CURRENCIES:
            excluded["unknown_currency_rows"] += 1
            continue
        source = row.get("drive_file_id")
        if not source:
            excluded["missing_source_rows"] += 1
            continue
        history_developments.add(row["dev_slug"])
        if at >= end - timedelta(days=30):
            recent_history_developments.add(row["dev_slug"])
        history_counts[row["dev_slug"]] += 1
        week = (at.date() - timedelta(days=at.weekday())).isoformat()
        for unit, column in UNITS.items():
            value = row.get(column)
            if not positive(value):
                continue
            observation = {"slug": row["dev_slug"], "source": source, "value": float(value), "at": at,
                           "order": (at, row.get("id") or 0)}
            source_key = (row["dev_slug"], currency, unit, source)
            if source_key not in source_latest or observation["order"] > source_latest[source_key]["order"]:
                source_latest[source_key] = observation
            if at <= boundary and (source_key not in source_baseline or observation["order"] > source_baseline[source_key]["order"]):
                source_baseline[source_key] = observation
            if at.date() >= history_start:
                wk = (row["dev_slug"], currency, unit, week)
                if wk not in weekly or observation["order"] > weekly[wk]["order"]:
                    weekly[wk] = observation
            latest_at = max(latest_at, at) if latest_at else at

    # Select one source BEFORE pairing: don't pick a superseded source just
    # because it has a baseline. A new source without a baseline has no delta.
    latest = {}
    for (slug, currency, unit, _source), observation in source_latest.items():
        if observation["order"] != latest_rows[(slug, _source)]:
            continue
        k = (slug, currency, unit)
        if k not in latest or observation["order"] > latest[k]["order"]:
            latest[k] = observation
    current_groups, paired_groups, weekly_groups = defaultdict(list), defaultdict(list), defaultdict(list)
    priced = set()
    fresh_priced = set()
    stale_priced = set()
    scope_priced, scope_fresh_priced, scope_stale_priced = defaultdict(set), defaultdict(set), defaultdict(set)
    for (slug, currency, unit), current in latest.items():
        is_fresh = current["at"] >= fresh
        priced.add(slug)
        if is_fresh:
            fresh_priced.add(slug)
        else:
            stale_priced.add(slug)
        baseline = source_baseline.get((slug, currency, unit, current["source"]))
        for scope in memberships[slug]:
            scope_priced[scope].add(slug)
            if is_fresh:
                scope_fresh_priced[scope].add(slug)
            else:
                scope_stale_priced[scope].add(slug)
            group = (*scope, currency, unit)
            current_groups[group].append(current)
            # A carried-forward observation belongs in the current landscape,
            # but it must not create a fresh directional signal.
            if is_fresh and baseline and boundary < current["at"] <= end and baseline["at"] >= boundary - timedelta(days=freshness_days):
                paired_groups[group].append((baseline, current))
    for (slug, currency, unit, week), observation in weekly.items():
        for scope in memberships[slug]:
            weekly_groups[(*scope, currency, unit, week)].append(observation["value"])

    metrics = []
    for group, observations in sorted(current_groups.items()):
        scope, currency, unit = group[:3], group[3], group[4]
        pairs = paired_groups[group]
        values = [p["value"] for p in observations]
        fresh_count = sum(observation["at"] >= fresh for observation in observations)
        carried_forward_count = len(observations) - fresh_count
        enough = len(observations) >= min_observations
        comparable = len(pairs) >= min_observations
        baseline_value = median(p[0]["value"] for p in pairs) if comparable else None
        current_value = median(p[1]["value"] for p in pairs) if comparable else None
        freshness_state = (
            "fresh" if carried_forward_count == 0 else
            "carried_forward" if fresh_count == 0 else
            "mixed"
        )
        metrics.append({**scopes[scope], "currency": currency, "unit_type": unit,
            "development_count": len(observations), "total_developments": len(scope_members[scope]),
            "fresh_development_count": fresh_count,
            "carried_forward_development_count": carried_forward_count,
            "median_price_sqm": round(median(values), 2) if enough else None,
            "p25_price_sqm": quantile(values, 0.25) if enough else None,
            "p75_price_sqm": quantile(values, 0.75) if enough else None,
            "min_price_sqm": round(min(values), 2) if enough else None,
            "max_price_sqm": round(max(values), 2) if enough else None,
            "matched_developments": len(pairs),
            "baseline_median_price_sqm": round(baseline_value, 2) if comparable else None,
            "matched_median_price_sqm": round(current_value, 2) if comparable else None,
            "change_percent": round(median((b["value"] / a["value"] - 1) * 100 for a, b in pairs), 2) if comparable else None,
            "coverage_state": "observed" if enough else "insufficient_sample",
            "freshness_state": freshness_state,
            "change_state": "observed" if comparable else "insufficient_comparable_history",
            # Three paired developments can be useful as an early signal, but
            # it is not strong enough to headline as a market direction.
            "trend_state": "directional" if len(pairs) >= max(5, min_observations) else "insufficient_history",
            "observed_at": iso(max(p["at"] for p in observations))})
    series = [{**scopes[k[:3]], "currency": k[3], "unit_type": k[4], "week_start": k[5],
               "development_count": len(values),
               "median_price_sqm": round(median(values), 2) if len(values) >= min_observations else None}
              for k, values in sorted(weekly_groups.items())]
    directional_groups = sum(row["trend_state"] == "directional" for row in metrics)
    available_currencies = sorted({row["currency"] for row in metrics if row["development_count"]})
    available_units = sorted({row["unit_type"] for row in metrics if row["development_count"]})
    return {"schema_version": 1, "source": "Casamigo MCP catalog", "as_of": iso(end),
        "source_cutoff": iso(latest_at), "window_start": iso(boundary), "window_days": days,
        "freshness_days": freshness_days, "min_observations": min_observations,
        "geography_basis": "current active catalog", "methodology": METHODOLOGY,
        "coverage": {"active_developments": len(devs), "priced_developments": len(priced),
            "fresh_priced_developments": len(fresh_priced),
            "carried_forward_priced_developments": len(stale_priced - fresh_priced),
            "unpriced_developments": len(devs) - len(priced), "stale_only_developments": len(stale_priced - fresh_priced),
            "cities": sum(s[0] == "city" for s in scopes), "history_rows": len(history),
            "history_developments": len(history_developments),
            "recent_history_developments_30d": len(recent_history_developments),
            "repeat_history_developments": sum(count >= 2 for count in history_counts.values()),
            "directional_trend_groups": directional_groups,
            "excluded": dict(sorted(excluded.items()))},
        "available_currencies": available_currencies,
        "available_units": available_units,
        "markets": [{**scopes[s], "total_developments": len(scope_members[s]),
                     "priced_developments": len(scope_priced[s]),
                     "fresh_priced_developments": len(scope_fresh_priced[s]),
                     "carried_forward_priced_developments": len(scope_stale_priced[s] - scope_fresh_priced[s])}
                    for s in sorted(scopes)],
        "metrics": metrics, "weekly_observations": series}


CSV_FIELDS = ("scope", "city", "zone", "currency", "unit_type", "total_developments",
              "development_count", "fresh_development_count", "carried_forward_development_count",
              "median_price_sqm", "matched_developments",
              "baseline_median_price_sqm", "matched_median_price_sqm", "change_percent",
              "coverage_state", "freshness_state", "change_state", "observed_at")


def to_csv(payload):
    output = io.StringIO(newline="")
    fields = ("as_of", "window_start", "window_days", "freshness_days", *CSV_FIELDS)
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in payload["metrics"]:
        record = {**{name: payload[name] for name in fields[:4]}, **row}
        # Spreadsheet formula injection also applies to externally sourced city names.
        record = {k: "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
                  for k, v in record.items()}
        writer.writerow(record)
    return output.getvalue()


def write_json(payload, destination):
    """Atomic refresh: invalid JSON/build failures leave the previous export intact."""
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    path = Path(destination)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".pulse-", delete=False) as handle:
            name = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        # NamedTemporaryFile defaults to owner-only permissions.  Pulse exports
        # are public assets; preserve the atomic write while making the final
        # file readable by the static web server and other users.
        os.chmod(path, 0o664)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)
