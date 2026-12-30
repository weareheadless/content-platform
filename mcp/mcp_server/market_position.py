# -*- coding: utf-8 -*-
"""Computed market-position figures for a development (numbers only).

Every number here is derived by code from data already stored in the catalog:
whole-project sales readings in ``history_readings`` and the served price per m²
of the current price lists. Nothing is read from documents, no model is called,
and anything below its noise or sample threshold is null with a reason.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from statistics import median

from . import db, freshness, history_trend, ingestion_projection, places, price_sqm, wix_content

# A sales change is published only when both are true: at least 3 units sold
# more and at least 5 share points higher. Below that a reading difference is
# noise, not reported progress.
MIN_SOLD_DELTA = 3
MIN_SHARE_DELTA_PTS = 5
MIN_CHANGE_DAYS = 182
# Same inventory rule as history_trend._series_metrics.
MAX_DENOMINATOR_DRIFT = 0.05
MIN_COHORT_SIZE = 5
STALE_DAYS = 180


def _rows(conn, sql: str, params=()) -> list[dict]:
    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description] if cursor.description else []
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _development(conn, slug: str) -> dict | None:
    rows = _rows(conn, "SELECT * FROM developments WHERE slug = ?", (slug,))
    return rows[0] if rows else None


def _extracted_region(conn, slug: str) -> str | None:
    """The region a chosen brochure/price list states, for town resolution.

    Mirrors the preference in catalog._build_structured closely enough for the
    fallback case where the development's own location does not name a city:
    a brochure with amenities first, then any brochure, then a price list.
    """
    try:
        rows = _rows(conn, "SELECT doc_type, data FROM extracted WHERE dev_slug = ?",
                     (slug,))
    except Exception:
        return None
    brochures, price_lists = [], []
    for row in rows:
        data = row.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError):
                continue
        if not isinstance(data, dict):
            continue
        region = str(data.get("region") or "").strip()
        if not region:
            continue
        doc_type = str(row.get("doc_type") or "")
        if doc_type == "brochure":
            brochures.append((bool(data.get("amenities")), region))
        elif doc_type == "price_list":
            price_lists.append(region)
    for preferred in (True, False):
        for has_amenities, region in brochures:
            if has_amenities is preferred:
                return region
    return price_lists[0] if price_lists else None


def _town_slug(conn, dev: dict) -> str | None:
    geo = places.geography(dev)
    city = geo.get("city") if isinstance(geo.get("city"), dict) else {}
    if city.get("status") == "resolved" and city.get("place_id"):
        return city.get("place_id")
    region = _extracted_region(conn, dev.get("slug"))
    if region:
        geo = places.geography(dev, {"region": region})
        city = geo.get("city") if isinstance(geo.get("city"), dict) else {}
        if city.get("status") == "resolved" and city.get("place_id"):
            return city.get("place_id")
    return None


def _identity(conn, slug: str, dev: dict | None = None):
    dev = dev or _development(conn, slug)
    if not dev:
        return tuple(v for v in (slug,) if v), None
    town = _town_slug(conn, dev)
    identity = tuple(value for value in (dev.get("name"), slug, town) if value)
    return identity, town


def _denominator(point) -> int | None:
    printed = point.get("units_printed")
    if printed:
        return printed
    counts = ("sold", "reserved", "available")
    if all(point.get(key) is not None for key in counts):
        total = sum(point[key] for key in counts)
        return total or None
    return None


def _int(value) -> int:
    return int(round(float(value)))


def _points(conn, slug: str, identity, today: date) -> list[dict]:
    """Whole-development readings from history_readings, one point per md5."""
    points = []
    current = db.price_document_hashes(slug, conn)
    for row in _rows(conn,
                     "SELECT md5, detected, is_current, reading_json"
                     " FROM history_readings WHERE dev_slug = ?", (slug,)):
        detected = row.get("detected")
        if not detected or row.get("md5") not in current:
            continue
        day = str(detected)[:10]
        try:
            when = date.fromisoformat(day)
        except ValueError:
            continue
        if today is not None and when > today:
            continue
        reading = history_trend.parse_reading(row.get("reading_json"))
        if not isinstance(reading, dict) or reading.get("unverified_image"):
            continue
        if not history_trend.covers_whole(reading.get("scope"), identity):
            continue
        points.append({
            "md5": row.get("md5"),
            "date": day,
            "scope": reading.get("scope"),
            "currency": reading.get("currency"),
            "types": reading.get("types") or [],
            "units_printed": reading.get("units_printed"),
            "sold": reading.get("sold"),
            "reserved": reading.get("reserved"),
            "available": reading.get("available"),
            "status_basis": reading.get("status_basis"),
        })
    unique = {}
    for point in points:
        unique.setdefault(point.get("md5"), point)
    return sorted(unique.values(),
                  key=lambda point: (point["date"], str(point.get("md5") or "")))


def sales_progress(conn, slug: str, *, today: date) -> dict | None:
    """Sales share and a dated, noise-gated change from whole-project lists."""
    if (freshness.state_for(slug, conn=conn)["state"] == freshness.EXPIRED
            or price_sqm.history_withheld(slug, conn)):
        return None
    identity, _town = _identity(conn, slug)
    points = _points(conn, slug, identity, today)
    counted_points = [
        point for point in points
        if history_trend.counted(point) and _denominator(point)
        # A list cannot sell more units than it prints: the counts disagree with
        # each other, so the point is not used (the document is re-read instead).
        and point["sold"] <= _denominator(point)
    ]
    if not counted_points:
        return None
    latest = counted_points[-1]
    latest_date = date.fromisoformat(latest["date"])
    latest_den = _denominator(latest)
    latest_share, _basis = history_trend.sold_share(latest)
    if latest_share is None or latest_den is None:
        return None

    result = {
        "soldShare": round(latest_share, 3),
        "unitsPrinted": _int(latest_den),
        "sold": _int(latest["sold"]),
        "asOf": latest["date"],
        # Older than the served-price window: computed and reported, never sent.
        "stale": (today - latest_date).days > STALE_DAYS,
        "change": None,
        "changeNullReason": None,
    }

    cutoff = latest_date - timedelta(days=MIN_CHANGE_DAYS)
    earlier = [
        point for point in counted_points
        if date.fromisoformat(point["date"]) <= cutoff and _denominator(point)
    ]
    if not earlier:
        result["changeNullReason"] = "no_point_6_months_earlier"
        return result

    older = earlier[-1]
    older_den = _denominator(older)
    if abs(latest_den - older_den) / older_den > MAX_DENOMINATOR_DRIFT:
        result["changeNullReason"] = "different_inventory"
        return result
    if latest["sold"] < older["sold"]:
        result["changeNullReason"] = "sold_decreased"
        return result

    older_share, _basis = history_trend.sold_share(older)
    if older_share is None:
        result["changeNullReason"] = "no_point_6_months_earlier"
        return result
    sold_delta = _int(latest["sold"]) - _int(older["sold"])
    share_delta_pts = (latest_share - older_share) * 100
    if sold_delta < MIN_SOLD_DELTA or share_delta_pts < MIN_SHARE_DELTA_PTS:
        result["changeNullReason"] = "below_read_noise"
        return result

    older_date = date.fromisoformat(older["date"])
    days = (latest_date - older_date).days
    result["change"] = {
        "fromDate": older["date"],
        "fromSoldShare": round(older_share, 3),
        "soldDelta": sold_delta,
        "shareDeltaPts": round(share_delta_pts, 1),
        "months": round(days / 30.44, 1),
    }
    return result


def _cohort_entries(cohort):
    if isinstance(cohort, dict):
        for slug, entry in cohort.items():
            if isinstance(entry, dict):
                yield slug, entry
        return
    for entry in cohort or ():
        if isinstance(entry, dict) and entry.get("slug"):
            yield entry["slug"], entry


def price_position(slug: str, cohort) -> dict | None:
    """Per unit type, own price/m² against the town cohort median.

    ``cohort`` holds the precomputed entries of every active non-rental
    development (slug -> {"townSlug", "pricePerSqm"}). The median is built from
    peers in the same town and same unit type, never including the development
    itself, and a type is emitted only for a cohort of at least
    ``MIN_COHORT_SIZE`` peers. Owner D1 (2026-12-22): currency is never a
    blocker; every value is compared in USD at the daily fx-rates Worker rate,
    and the figure carries that rate's date.
    """
    from mcp_server import currency as currency_module

    def usd(value, code):
        if code == "USD":
            return float(value)
        converted = currency_module.convert(float(value), code, "USD")
        return float(converted) if converted is not None else None

    entries = dict(_cohort_entries(cohort))
    own = entries.get(slug)
    if not isinstance(own, dict):
        return None
    town = own.get("townSlug")
    pps = own.get("pricePerSqm")
    if not town or not isinstance(pps, dict):
        return None
    currency = str(pps.get("currency") or "").upper()
    values = pps.get("values") if isinstance(pps.get("values"), dict) else {}
    if not currency or not values:
        return None

    types: dict[str, dict] = {}
    skipped: list[dict] = []
    for kind in sorted(values):
        own_value = values.get(kind)
        if (not isinstance(own_value, (int, float)) or isinstance(own_value, bool)
                or own_value <= 0):
            continue
        own_usd = usd(own_value, currency)
        if own_usd is None:
            skipped.append({"unitType": kind, "reason": "no_exchange_rate"})
            continue
        peers: list[tuple[float, bool]] = []
        for other_slug, entry in entries.items():
            if other_slug == slug or not isinstance(entry, dict):
                continue
            if entry.get("townSlug") != town:
                continue
            other_pps = entry.get("pricePerSqm")
            if not isinstance(other_pps, dict):
                continue
            other_currency = str(other_pps.get("currency") or "").upper()
            if not other_currency:
                continue
            other_values = other_pps.get("values")
            if not isinstance(other_values, dict):
                continue
            other_value = other_values.get(kind)
            if (not isinstance(other_value, (int, float))
                    or isinstance(other_value, bool) or other_value <= 0):
                continue
            other_usd = usd(other_value, other_currency)
            if other_usd is None:
                continue
            peers.append((other_usd, bool(other_pps.get("indicative"))))
        if len(peers) < MIN_COHORT_SIZE:
            skipped.append({"unitType": kind, "reason": "cohort_below_5"})
            continue
        town_median = median([value for value, _ in peers])
        cohort_indicative = sum(1 for _, flag in peers if flag) > len(peers) / 2
        types[kind] = {
            "value": round(own_usd, 2),
            "currency": "USD",
            "statedValue": own_value,
            "statedCurrency": currency,
            "rateAsOf": currency_module.rate_as_of(),
            "townMedian": round(town_median, 2),
            "ratio": round(own_usd / town_median, 2) if town_median else None,
            "cohortSize": len(peers),
            "indicative": bool(pps.get("indicative")) or cohort_indicative,
        }
    return {"types": types, "skipped": skipped}


def _served_price_per_sqm(conn, slug: str, today: date) -> dict | None:
    """The same dict ingestion_projection puts in facts.pricePerSqm."""
    psqm = price_sqm.current_prices(slug, today=today, conn=conn)
    price = psqm.get("price") if isinstance(psqm.get("price"), dict) else {}
    currency = psqm.get("currency") or price.get("currency")
    groups = [group for group in (psqm.get("groups") or [])
              if isinstance(group, dict)]
    return ingestion_projection._price_per_sqm(groups, currency)


def build_cohort(conn, *, today: date) -> dict[str, dict]:
    """Every active non-rental development's town and served price/m²."""
    developments = _rows(
        conn,
        "SELECT * FROM developments WHERE lifecycle_state = 'active' ORDER BY slug",
    )
    cohort: dict[str, dict] = {}
    for dev in developments:
        slug = dev.get("slug")
        if (not slug or wix_content.is_rental_listing(dev, {})
                or freshness.state_for(slug, conn=conn)["state"] == freshness.EXPIRED):
            continue
        cohort[slug] = {
            "slug": slug,
            "name": dev.get("name"),
            "townSlug": _town_slug(conn, dev),
            "pricePerSqm": _served_price_per_sqm(conn, slug, today),
        }
    return cohort


_COHORT_CACHE: dict[tuple, dict] = {}


def cohort_for(conn, *, today: date) -> dict[str, dict]:
    """Reuse a cohort only for the same catalog snapshot and rate day."""
    key = (conn, today, conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0])
    if key not in _COHORT_CACHE:
        _COHORT_CACHE.clear()
        _COHORT_CACHE[key] = build_cohort(conn, today=today)
    return _COHORT_CACHE[key]


def wire_sales_progress(progress: dict | None) -> dict | None:
    """The ingestion contract's `facts.salesProgress`, or None when not sent."""
    if not isinstance(progress, dict) or progress.get("stale"):
        return None
    change = progress.get("change")
    wire_change = None
    if isinstance(change, dict):
        wire_change = {
            "fromShare": change.get("fromSoldShare"),
            "soldDelta": change.get("soldDelta"),
            "shareDeltaPts": change.get("shareDeltaPts"),
            "months": change.get("months"),
        }
    return {
        "soldShare": progress["soldShare"],
        "unitsPrinted": progress["unitsPrinted"],
        "sold": progress["sold"],
        "asOf": progress["asOf"],
        "stale": False,
        "change": wire_change,
        "changeNullReason": None if wire_change else progress.get("changeNullReason"),
    }


_WIRE_POSITION_KEYS = ("value", "currency", "townMedian", "ratio", "cohortSize",
                       "indicative", "statedValue", "statedCurrency", "rateAsOf")


def wire_price_position(position: dict | None) -> dict | None:
    """The ingestion contract's `facts.pricePosition`, or None when not sent."""
    types = (position or {}).get("types") if isinstance(position, dict) else None
    if not isinstance(types, dict) or not types:
        return None
    out = {}
    for kind in sorted(types)[:20]:
        entry = types[kind]
        if not isinstance(entry, dict) or not entry.get("townMedian"):
            continue
        wire = {key: entry.get(key) for key in _WIRE_POSITION_KEYS}
        if wire.get("rateAsOf"):
            wire["rateAsOf"] = str(wire["rateAsOf"])[:10]
        out[kind] = wire
    return {"types": out} if out else None


def build_all(conn, *, today: date) -> list[dict]:
    """One row per active non-rental development, cohort computed once."""
    cohort = build_cohort(conn, today=today)
    rows = []
    for slug, meta in cohort.items():
        rows.append({
            "slug": slug,
            "townSlug": meta["townSlug"],
            "sales_progress": sales_progress(conn, slug, today=today),
            "price_position": (
                price_position(slug, cohort)
                if meta["pricePerSqm"] else None
            ),
        })
    return rows
