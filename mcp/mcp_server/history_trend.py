"""Trend-only readings and deterministic metrics for historical price lists.

The AI reads one document at a time and says what part of the development it
covers (`scope`). Code only checks that the numbers appear in the document and
does the arithmetic, per series (one series = one development + one scope), so
a Tower A list is never compared with a Tower B list.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date

COUNTS = ("sold", "reserved", "available")


def check_numbers(reading, text):
    """Drop numeric claims not evidenced in source text; do not interpret layout."""
    if text is None:
        reading["unverified_image"] = True
        return reading
    normalized_text = re.sub(r"[\s,.$€£¥]", "", text).lower()
    dropped = []

    def verified(value):
        if value is None:
            return None
        token = re.sub(r"[\s,.$€£¥]", "", str(value)).lower()
        if token and token in normalized_text:
            return value
        dropped.append(value)
        return None

    for typ in reading.get("types", []):
        for field in ("price_min", "price_max", "area_min_m2", "area_max_m2"):
            typ[field] = verified(typ.get(field))
    for field in ("units_printed",) + COUNTS:
        reading[field] = verified(reading.get(field))
    if dropped:
        reading["dropped"] = dropped
    return reading


def series_key(scope) -> str:
    """Same scope words, same series. No list of scope names is maintained."""
    text = unicodedata.normalize("NFKD", str(scope or "")).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    return text if text and text not in {"whole project", "whole", "all", "project"} else "whole"


def has_data(point) -> bool:
    return bool(point.get("types")) or any(point.get(k) is not None for k in COUNTS)


def sold_share(point):
    """Sold over the units the list prints; else over the three printed counts."""
    sold = point.get("sold")
    if sold is None:
        return None, None
    printed = point.get("units_printed")
    if printed:
        return sold / printed, "units_printed"
    if all(point.get(k) is not None for k in COUNTS):
        total = sum(point[k] for k in COUNTS)
        return (sold / total, "status_counts") if total else (None, None)
    return None, None


def counted(point) -> bool:
    """Only lists that state unit status per unit count toward sales."""
    return point.get("status_basis") == "stated" and point.get("sold") is not None


def _denominator(point):
    if point.get("units_printed"):
        return point["units_printed"]
    if all(point.get(k) is not None for k in COUNTS):
        return sum(point[k] for k in COUNTS)
    return None


def _series_metrics(ordered):
    for p in ordered:
        p["sold_share"], p["sold_share_basis"] = sold_share(p) if counted(p) else (None, None)
    steps = []
    counted_points = [p for p in ordered if counted(p) and _denominator(p)]
    for earlier, later in zip(counted_points, counted_points[1:]):
        days = (date.fromisoformat(later["date"]) - date.fromisoformat(earlier["date"])).days
        if days <= 0:
            continue
        a, b = _denominator(earlier), _denominator(later)
        # Same inventory only: a different unit count is a different list
        # (another phase, a partial sheet, or an older list re-shared).
        inconsistent = later["sold"] < earlier["sold"] or abs(b - a) / a > .05
        steps.append({"from": earlier["date"], "to": later["date"], "days": days,
                      "sold_from": earlier["sold"], "sold_to": later["sold"],
                      "velocity": None if inconsistent else (later["sold"] - earlier["sold"]) / (days / 30.44),
                      "inconsistent": inconsistent})
    price_change = {}
    kinds = sorted({t.get("unit_type") for p in ordered for t in p.get("types", [])} - {None, "unknown"})
    for kind in kinds:
        eligible = [(p, t) for p in ordered for t in p.get("types", [])
                    if t.get("unit_type") == kind and t.get("price_min")]
        if len(eligible) < 2:
            continue
        (p0, t0), (p1, t1) = eligible[0], eligible[-1]
        if p0["date"] == p1["date"] or p0.get("currency") != p1.get("currency"):
            continue
        price_change[kind] = {"from": p0["date"], "to": p1["date"], "currency": p0.get("currency"),
                              "change_pct": (t1["price_min"] - t0["price_min"]) / t0["price_min"] * 100}
    return steps, price_change


def metrics(points):
    """Dedupe by content, group into series by scope, compute per series."""
    unique = {}
    for p in points:
        unique.setdefault(p.get("md5"), p)
    series: dict[str, list] = {}
    for p in sorted(unique.values(), key=lambda p: p["date"]):
        p["series"] = series_key(p.get("scope"))
        series.setdefault(p["series"], []).append(p)
    out = {}
    for key, ordered in series.items():
        steps, price_change = _series_metrics(ordered)
        out[key] = {"points": ordered, "velocity": steps, "price_change_by_type": price_change,
                    "velocity_note": None if steps else "fewer than two comparable points"}
    return {"series": out, "points": [p for s in out.values() for p in s["points"]]}


def parse_reading(value):
    return json.loads(value) if isinstance(value, str) else (value or {})


READER = "history_trend@2026-12-22"
WIRE_CURRENCIES = ("USD", "MXN", "CAD", "EUR")


def store_readings(conn, inventory_rows, cache: dict) -> int:
    """Record cached trend reads in `history_readings`, keyed by document version.

    `inventory_rows` are the inventory CSV rows (slug, md5, detected, current);
    `cache` maps md5 to its checked reading. Rows without a reading are skipped.
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    stored = 0
    with conn:
        for row in inventory_rows:
            reading = cache.get(row["md5"])
            if reading is None:
                continue
            conn.execute(
                """INSERT OR REPLACE INTO history_readings
                   (md5, dev_slug, detected, is_current, reading_json, reader, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (row["md5"], row["slug"], row.get("detected") or None,
                 1 if str(row.get("current", "")).lower() == "true" else 0,
                 json.dumps(reading, ensure_ascii=False), READER, now))
            stored += 1
    return stored


def covers_whole(scope, identity=()) -> bool:
    """The reader's scope names the whole development.

    "whole project", or only words of the development's own identity (its name
    and town), e.g. "LIK-XELBA" or "Casa Makram Tulum". A tower, phase or unit
    name adds a word outside the identity and stays a part.
    """
    key = series_key(scope)
    if key == "whole":
        return True
    known = set()
    for value in identity:
        known.update(series_key(value).split())
    return bool(known) and set(key.split()) <= known


def price_points(conn, slug: str, exclude_md5=(), identity=()) -> list[dict]:
    """Dated from-prices from history reads, for `facts.priceHistory`.

    Only checked numbers (text-verified; image-only reads are skipped), only
    whole-project lists (series rule: development-level figures use whole-project
    lists only), only a stated currency, dated by detection. History never sets
    the current price; this is the dated record only. Current lists and lists
    that also have a granular reading (`exclude_md5`) are left to that reading.
    """
    excluded = set(exclude_md5 or ())
    points = []
    for md5, detected, raw in conn.execute(
            "SELECT md5, detected, reading_json FROM history_readings"
            " WHERE dev_slug=? AND is_current=0", (slug,)):
        if md5 in excluded or not detected:
            continue
        reading = parse_reading(raw)
        currency = str(reading.get("currency") or "").upper()
        if (reading.get("unverified_image") or currency not in WIRE_CURRENCIES
                or not covers_whole(reading.get("scope"), identity)):
            continue
        lows = [t.get("price_min") for t in reading.get("types") or []]
        highs = [t.get("price_max") for t in reading.get("types") or []]
        lows = [v for v in lows if isinstance(v, (int, float)) and v > 0]
        highs = [v for v in highs if isinstance(v, (int, float)) and v > 0]
        if not lows:
            continue
        low, high = min(lows), max(highs + lows)
        points.append({"date": str(detected)[:10], "price": low,
                       "priceMax": high if high > low else None, "currency": currency})
    return points
