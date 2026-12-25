# -*- coding: utf-8 -*-
"""Project one catalog development to the day-one ingestion listing item.

This is the source side of ``docs/INGESTION-API.md`` §4.2 (contract b20db7f):
a pure, read-only projection of the existing catalog facts and the current
``price_sqm`` served price into the bilingual EN/ES replace item.

Nothing here calls a model, fetches media or writes the catalog.  Copy comes
only from the frozen ``read_write_check`` bundle when that bundle's source
fingerprint and flow version match the current source; a stale or missing
bundle is never reused and its missing fields are reported in
``missing_reasons``.  Media and construction updates are supplied by the caller
through ``media``, ``cover_index`` and ``construction_updates`` (camelCase
aliases ``coverIndex`` / ``constructionUpdates`` are accepted for the wire
names).  No placeholder media, price, translation or location is invented.
"""
from __future__ import annotations

import copy
import html
import json
import math
import re
import unicodedata
from datetime import date, datetime, timezone

from . import catalog, db, history_trend, places, price_sqm

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Same canonical sale-side vocabulary as `wix_service._property_types`; imported
# lazily inside `_property_types` so importing this module stays light.

_DELIVERY_STATUS = {
    "ready": "ready",
    "immediate": "ready",
    "inmediata": "ready",
    "inmediato": "ready",
    "under_construction": "under_construction",
    "construction": "under_construction",
    "pre_sale": "presale",
    "presale": "presale",
    "pre-sale": "presale",
    "preventa": "presale",
    "delivered": "delivered",
    "unknown": "unknown",
}

_STATUS_AVAILABLE = {
    "available", "disponible", "disponibles", "for sale", "en venta",
}
_STATUS_RESERVED = {
    "reserved", "reservado", "reservada", "reservados", "reservadas",
    "apartado", "apartada", "apartados", "apartadas",
}
_STATUS_SOLD = {
    "sold", "vendido", "vendida", "vendidos", "vendidas",
}


def _clean_text(value) -> str | None:
    text = str(value or "").strip()
    return text or None


def _plain_text(value) -> str | None:
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _number(value) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return int(parsed) if parsed.is_integer() else parsed


def _positive_int(value) -> int | None:
    parsed = _number(value)
    if parsed is None:
        return None
    try:
        number = int(parsed)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


_READY_MARKERS = {"inmediata", "inmediato", "immediate", "now", "ready",
                  "listo", "disponible", "entrega inmediata"}


def delivery_stated_ready(raw) -> bool:
    """True only when the source's own delivery text says ready now."""
    return str(raw or "").strip().lower() in _READY_MARKERS


def delivery_display(dev: dict, *, today=None) -> str | None:
    """The source-stated delivery for a listing row: `immediate`, `YYYY-MM`
    (a planned month) or None. A planned month is shown as planned whether or
    not it has passed; the site words it as "planned", never "delivered"."""
    raw = (dev or {}).get("delivery")
    if delivery_stated_ready(raw):
        return "immediate"
    date_text = _date_text((dev or {}).get("delivery_date"))
    if date_text and str(raw or "").strip():
        return date_text[:7]
    return None


def _date_text(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if _DATE_RE.match(text[:10]) and len(text) >= 10:
        return text[:10]
    return None


def _rfc3339(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def _property_types(value) -> list[str]:
    try:
        from . import wix_service
        return list(wix_service._property_types(value))
    except Exception:
        return []


def _fold_token(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _unit_availability(value) -> str | None:
    key = _fold_token(value)
    if not key or key.startswith("no ") or key.startswith("not "):
        return None
    if key in _STATUS_AVAILABLE:
        return "available"
    if key in _STATUS_RESERVED:
        return "reserved"
    if key in _STATUS_SOLD:
        return "sold"
    return None


def _unit_type(value) -> str | None:
    raw = _clean_text(value)
    if not raw:
        return None
    canonical = price_sqm._canonical_unit_type(raw)
    return canonical or raw


def _unit_bedrooms(unit_type: str | None) -> int | None:
    if not unit_type:
        return None
    match = re.match(r"^(\d+)_bed$", unit_type)
    return int(match.group(1)) if match else None


def _point(dev):
    try:
        lat, lng = float(dev["gmaps_lat"]), float(dev["gmaps_lng"])
    except (KeyError, TypeError, ValueError):
        return None
    if -90 <= lat <= 90 and -180 <= lng <= 180 and (lat or lng):
        return lat, lng


def _map_location(dev, town, area):
    conn = db.get_conn()
    point = _point(dev)
    if point:
        event = conn.execute("""SELECT event_type, source, details_json FROM change_events
            WHERE dev_slug=? AND event_type IN ('location_saved','location_resolved','location_rejected')
            ORDER BY occurred_at DESC, id DESC LIMIT 1""", (dev["slug"],)).fetchone()
        if event and event[0] == "location_saved" and event[1] == "operations":
            details = json.loads(event[2] or "{}")
            if (details.get("latitude"), details.get("longitude")) == point:
                return "exact", *point
        # Centre of the enclosing 0.001-degree grid cell, not a building pin.
        return "place", *(round(v, 3) for v in point)
    if town:
        # Use the observed area centroid, falling back to the town for sparse areas.
        local, city = set(), set()
        for row in conn.execute("""SELECT location, zone, gmaps_lat, gmaps_lng FROM developments
                WHERE lifecycle_state='active' AND gmaps_lat IS NOT NULL AND gmaps_lng IS NOT NULL"""):
            other = dict(row)
            coords = _point(other)
            if not coords:
                continue
            geo = places.geography(other)
            if geo["city"]["place_id"] == town:
                city.add(coords)
                if area and geo["neighbourhood"]["place_id"] == area:
                    local.add(coords)
        points = local or city
        if points:
            return "place", *(round(math.fsum(axis) / len(points), 3) for axis in zip(*points))
    return "none", None, None


def _latest_source_timestamp(slug: str, dev: dict) -> str | None:
    stamps: list[datetime] = []
    for doc in db.get_documents(slug):
        parsed = _rfc3339(doc.get("modified_time"))
        if parsed:
            try:
                stamps.append(datetime.strptime(parsed, "%Y-%m-%dT%H:%M:%SZ")
                              .replace(tzinfo=timezone.utc))
            except ValueError:
                continue
    if stamps:
        return max(stamps).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _rfc3339(dev.get("updated_at"))


def _current_frozen_bundle(slug: str) -> tuple[dict | None, int | None, str | None, bool]:
    """The frozen copy bundle for the current source, else the reason's context.

    Returns ``(bundle, revision_id, fingerprint, any_frozen_revision_seen)``.
    Only the existing local publication table is read; no content flow runs.
    """
    from . import operations_service

    fingerprint = operations_service.listing_source_fingerprint(slug)
    rows = db.get_conn().execute(
        """SELECT id, generated_content_json FROM publication_revisions
            WHERE dev_slug=? AND target='mcp' AND status='succeeded'
              AND generated_content_json IS NOT NULL
            ORDER BY id DESC""",
        (slug,),
    ).fetchall()
    any_frozen = bool(rows)
    flow = operations_service.READ_WRITE_CHECK_FLOW
    version = operations_service.READ_WRITE_CHECK_FLOW_VERSION
    for row in rows:
        try:
            frozen = json.loads(row["generated_content_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(frozen, dict):
            continue
        if (frozen.get("flow") == flow
                and str(frozen.get("flow_version")) == str(version)
                and frozen.get("source_fingerprint") == fingerprint):
            return copy.deepcopy(frozen), int(row["id"]), fingerprint, any_frozen
    return None, None, fingerprint, any_frozen


def _copy_from_frozen(name: str | None, frozen: dict | None,
                      price_notices: dict[str, list[str]],
                      miss) -> dict:
    copy_out: dict = {}
    for locale in ("en", "es"):
        title = _clean_text(name)
        summary = None
        brief = None
        notices: list[str] = []
        if frozen is not None:
            blocks = frozen if locale == "en" else frozen.get("es")
            if isinstance(blocks, dict):
                summary = _plain_text(blocks.get("intro_html"))
                description = _plain_text(blocks.get("description_html"))
                amenities = _plain_text(blocks.get("amenities_html"))
                parts = [part for part in (description, amenities) if part]
                brief = " ".join(parts) if parts else None
                if locale == "en":
                    notice = _clean_text(frozen.get("notice"))
                else:
                    notice = _clean_text(frozen.get("noticeEs"))
                if notice:
                    notices.append(notice)
            elif locale == "es":
                miss(f"copy.{locale}.summary", "frozen_copy_spanish_missing")
                miss(f"copy.{locale}.brief", "frozen_copy_spanish_missing")
        if frozen is not None:
            if summary is None:
                miss(f"copy.{locale}.summary", "frozen_copy_intro_missing")
            if brief is None:
                miss(f"copy.{locale}.brief", "frozen_copy_description_missing")
        if title is None:
            miss(f"copy.{locale}.title", "source_name_missing")
        for notice in price_notices.get(locale) or []:
            if notice not in notices:
                notices.append(notice)
        copy_out[locale] = {
            "title": title,
            "summary": summary,
            "brief": brief,
            "notices": notices,
        }
    return copy_out


def _unit_inventory(candidates: list[dict], miss_reason: str | None,
                    miss) -> list[dict]:
    inventory: list[dict] = []
    for candidate in candidates:
        # A list with no stated currency (the reader's "UNKNOWN") has none on
        # the wire: Atlas rejects any value outside its currency set.
        currency = _clean_text(candidate.get("currency"))
        currency = currency.upper() if currency and currency.upper() in _WIRE_CURRENCIES else None
        sheet_date = _date_text(candidate.get("as_of")) or _date_text(
            candidate.get("list_date"))
        sheet_basis = _clean_text(candidate.get("date_basis"))
        for row in candidate.get("units") or []:
            if not isinstance(row, dict):
                continue
            unit_type = _unit_type(row.get("type"))
            availability = _unit_availability(row.get("status"))
            price = _number(price_sqm._unit_price(row.get("price")))
            size = _number(price_sqm._unit_area(row.get("area_m2")))
            bathrooms = _number(row.get("bathrooms"))
            inventory.append({
                "unitType": unit_type,
                "bedrooms": _unit_bedrooms(unit_type),
                "bathrooms": bathrooms,
                "sizeM2": size,
                "price": price,
                "currency": currency,
                "sheetDate": sheet_date,
                "sheetDateBasis": sheet_basis,
                "availability": availability,
            })
    if not inventory and miss_reason:
        miss("facts.price.unitInventory", miss_reason)
    return inventory


_WIRE_CURRENCIES = {"USD", "MXN", "CAD", "EUR"}


def _amenities(structured: dict) -> list[str] | None:
    """Source amenity keys as extracted; null when the documents state none."""
    seen: list[str] = []
    for value in structured.get("amenities") or []:
        text = str(value or "").strip()[:100]
        if text and text not in seen:
            seen.append(text)
    return seen[:50] or None


def _price_history(slug: str, identity=()) -> list[dict] | None:
    """Dated asking prices from every stored list reading, oldest first.

    One reading per document version (latest reader wins). A list is dated by
    its printed date, else the Drive modified time of that version, else when
    it first appeared (§3). Lists sharing a date and currency (towers, phases)
    give one point: the lowest from-price and, when ranges are printed, the
    highest price. Nothing is converted or computed beyond min/max.
    """
    conn = db.get_conn()
    modified = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT drive_file_id, md5, modified_time FROM documents WHERE dev_slug=?", (slug,))}
    readings: dict[tuple, dict] = {}
    rows = conn.execute(
        """SELECT drive_file_id, source_md5, currency, type_ranges_json, captured_at AS seen
             FROM price_sqm_history WHERE dev_slug=?
           UNION ALL
           SELECT drive_file_id, source_md5, currency, type_ranges_json, updated_at AS seen
             FROM price_sqm WHERE dev_slug=?""", (slug, slug)).fetchall()
    first_seen: dict[tuple, str] = {}
    for file_id, md5, currency, ranges_json, seen in rows:
        key = (file_id, md5)
        if seen and (key not in first_seen or str(seen) < first_seen[key]):
            first_seen[key] = str(seen)
        try:
            ranges = json.loads(ranges_json or "{}")
        except ValueError:
            continue
        types = ranges.get("types") if isinstance(ranges, dict) else None
        if not isinstance(types, dict) or not types:
            continue
        if key not in readings or str(seen or "") > readings[key]["seen"]:
            readings[key] = {"ranges": ranges, "types": types,
                             "currency": currency, "seen": str(seen or "")}
    points: dict[tuple, dict] = {}
    for key, reading in readings.items():
        ranges = reading["ranges"]
        day = (_date_text(ranges.get("as_of"))
               or _date_text(str(modified.get(key) or "")[:10])
               or _date_text(first_seen.get(key, "")[:10]))
        for kind, value in reading["types"].items():
            if not isinstance(value, dict):
                continue
            currency = str(value.get("currency") or ranges.get("currency")
                           or reading["currency"] or "").upper()
            low, high = value.get("min_price"), value.get("max_price")
            if not day or currency not in _WIRE_CURRENCIES or not isinstance(low, (int, float)) or low <= 0:
                continue
            point = points.setdefault((day, currency), {"date": day, "price": low,
                                                        "priceMax": None, "currency": currency})
            point["price"] = min(point["price"], low)
            # The top of the range is the highest printed price of any type,
            # including a type with one price (min == max).
            top = high if isinstance(high, (int, float)) and high > low else low
            point["top"] = max(point.get("top") or top, top)
    # Older lists read only for the trend add dated points; a granular reading
    # of the same document version, or of the same day and currency, wins.
    granular_md5 = {key[1] for key in readings if key[1]}
    for point in history_trend.price_points(conn, slug, exclude_md5=granular_md5,
                                            identity=identity):
        points.setdefault((point["date"], point["currency"]), point)
    ordered = sorted(points.values(), key=lambda p: (p["date"], p["currency"]))
    for point in ordered:
        top = point.pop("top", None)
        if top is not None:
            point["priceMax"] = top if top > point["price"] else None
    return ordered[-200:] or None


def _price_per_sqm(groups: list, currency: str | None) -> dict | None:
    """Per-type from-price per m² of the served lists, in the served currency.

    Code computes it from printed price and area (§3). `indicative` is true
    when any served list is older than 90 days.
    """
    if not currency or currency.upper() not in _WIRE_CURRENCIES:
        return None
    values: dict[str, float] = {}
    stale = False
    for group in groups:
        stale = stale or bool(group.get("stale"))
        for kind, value in (group.get("types") or {}).items():
            if not isinstance(value, dict) or str(value.get("currency") or "").upper() != currency.upper():
                continue
            ends = [v for v in (value.get("price_sqm_min"), value.get("price_sqm_max"))
                    if isinstance(v, (int, float)) and v > 0]
            if ends:
                values[kind] = round(min([values.get(kind, min(ends))] + ends), 2)
    if not values:
        return None
    return {"currency": currency.upper(), "indicative": stale,
            "values": dict(list(sorted(values.items()))[:20])}


def price_per_sqm_range(groups: list, currency: str | None) -> dict | None:
    """Lowest and highest price per m² over every served list, in ``currency``.

    The same code-computed per-type figures `_price_per_sqm` reads, taken at
    both ends: a site shows the span ("from / to"), Atlas the per-type values.
    """
    if not currency:
        return None
    ends: list[float] = []
    for group in groups or []:
        for value in (group.get("types") or {}).values():
            if (not isinstance(value, dict)
                    or str(value.get("currency") or "").upper() != currency.upper()):
                continue
            ends.extend(v for v in (value.get("price_sqm_min"), value.get("price_sqm_max"))
                        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0)
    if not ends:
        return None
    return {"from": round(min(ends), 2), "to": round(max(ends), 2),
            "currency": currency.upper()}


def available_units(inventory: list[dict]) -> dict | None:
    """Units the served lists mark available, per type, with the list dates.

    A list counts only when it states a status for every unit it prints: an
    unmarked row is not evidence that the unit is free, and a list that leaves
    rows unmarked cannot say how many are.
    """
    by_sheet: dict[str | None, list[dict]] = {}
    for row in inventory or []:
        if isinstance(row, dict):
            by_sheet.setdefault(row.get("sheetDate"), []).append(row)
    per_type: dict[str, int] = {}
    dates: list[str] = []
    printed = 0
    for sheet_date, rows in by_sheet.items():
        if not sheet_date or any(
                row.get("availability") not in {"available", "reserved", "sold"}
                for row in rows):
            continue
        dates.append(sheet_date)
        printed += len(rows)
        for row in rows:
            if row.get("availability") == "available":
                kind = str(row.get("unitType") or "unknown")
                per_type[kind] = per_type.get(kind, 0) + 1
    if not dates:
        return None
    return {
        "available": sum(per_type.values()),
        "printed": printed,
        "byType": dict(sorted(per_type.items())),
        "asOf": max(dates),
        "asOfMin": min(dates),
    }


def _all_price_candidates(slug: str, today: date) -> list[dict]:
    """Current price/availability rows in the same candidate shape price_sqm uses."""
    rows = db.price_sqm_candidates(slug)
    candidates = [
        candidate for candidate in (
            price_sqm._candidate_from_row(row, today) for row in rows
        ) if candidate
    ]
    candidates.sort(key=lambda item: item.get("sort_key") or (), reverse=True)
    return candidates


# Owner D2 (2026-12-22): every listing publishes with a code-computed confidence
# score instead of being held for a missing fact. The levels and thresholds are
# read_write_check.compute_confidence's, fed from the projected facts.
SOURCE_EXPIRED = "source_expired_not_shared"
SOURCE_EXPIRED_REASON = "source no longer shared"

_CONFIDENCE_REASONS_ES = {
    SOURCE_EXPIRED_REASON: "la fuente ya no se comparte",
    "price display missing": "sin precio publicado",
    "fewer than 2 of size_m2, bedrooms, delivery verified":
        "menos de 2 de superficie, recámaras y entrega verificados",
    "sources may be outdated": "las fuentes pueden estar desactualizadas",
    "price list older than 90 days": "lista de precios de más de 90 días",
    "availability not stated": "disponibilidad no indicada",
    "no current price list": "sin lista de precios vigente",
}


def expired_confidence(confidence: dict) -> dict:
    """An expired source's confidence: low, and the expiry is the first reason."""
    reasons = [SOURCE_EXPIRED_REASON] + [
        r for r in (confidence or {}).get("reasons") or [] if r != SOURCE_EXPIRED_REASON]
    return {**(confidence or {}), "level": "low", "reasons": reasons[:5],
            "reasonsEs": [_CONFIDENCE_REASONS_ES.get(r, r) for r in reasons[:5]]}


def listing_confidence(facts: dict, *, today: date | None = None) -> dict:
    """``{"level", "reasons", "reasonsEs", "sourcesNewest"}`` for projected facts."""
    from . import read_write_check

    price = facts.get("price") if isinstance(facts.get("price"), dict) else {}
    verified = {
        "size_m2": facts.get("sizeM2Min") or facts.get("sizeM2Max"),
        "bedrooms": facts.get("bedroomsMin") if facts.get("bedroomsMin") is not None
        else facts.get("bedroomsMax"),
        "bathrooms": facts.get("bathrooms"),
        "delivery": facts.get("deliveryDate") or (
            facts.get("deliveryStatus") if facts.get("deliveryStatus") == "delivered"
            else None),
        "total_units": facts.get("totalUnits"),
        "developer": facts.get("developer"),
        "amenities": facts.get("amenities"),
        "unit_types": facts.get("unitTypes"),
    }
    has_price = price.get("from") is not None
    availability = None
    if facts.get("availability"):
        availability = {"status_basis": "stated",
                        "as_of": price.get("sheetDateMax")}
    _statuses, confidence = read_write_check.compute_confidence(
        verified, [],
        price_display="price" if has_price else "",
        sources_newest=facts.get("updatedFromSourceAt"),
        availability=availability,
        price_source="availability" if has_price else "none",
        now=today,
    )
    reasons = list(confidence.get("reasons") or [])
    return {
        "level": confidence.get("level"),
        "reasons": reasons,
        "reasonsEs": [_CONFIDENCE_REASONS_ES.get(r, r) for r in reasons],
        "sourcesNewest": confidence.get("sources_newest"),
    }


def project_listing(
    slug: str,
    revision: int,
    *,
    media=None,
    cover_index: int | None = None,
    construction_updates: list[dict] | None = None,
    coverIndex: int | None = None,
    constructionUpdates: list[dict] | None = None,
    today: date | None = None,
    site_id: str | None = None,
) -> dict:
    """Return ``{"item": <§4.2 item>, "missing_reasons": [...], ...}``.

    ``revision`` is the source-owned positive integer revision for the slug.
    Media inputs are copied verbatim; nothing is fetched or inferred.  A
    ``media`` mapping may also carry ``media`` / ``cover_index`` /
    ``construction_updates`` (or camelCase) keys, which are used when the
    matching argument is omitted.
    """
    slug = str(slug or "").strip()
    if not slug:
        raise ValueError("slug is required")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision <= 0:
        raise ValueError("revision must be a positive integer")
    if coverIndex is not None:
        if cover_index is not None:
            raise ValueError("pass cover_index or coverIndex, not both")
        cover_index = coverIndex
    if constructionUpdates is not None:
        if construction_updates is not None:
            raise ValueError("pass construction_updates or constructionUpdates, not both")
        construction_updates = constructionUpdates

    if isinstance(media, dict):
        bundle = media
        media = bundle.get("media", bundle.get("items"))
        if cover_index is None:
            cover_index = bundle.get("cover_index", bundle.get("coverIndex"))
        if construction_updates is None:
            construction_updates = bundle.get(
                "construction_updates", bundle.get("constructionUpdates"))
    if media is None:
        media_list: list = []
    elif isinstance(media, (list, tuple)):
        media_list = [copy.deepcopy(item) for item in media]
    else:
        raise TypeError("media must be a list of media entries or a mapping")
    if construction_updates is None:
        construction_updates_list: list = []
    elif isinstance(construction_updates, (list, tuple)):
        construction_updates_list = [copy.deepcopy(item) for item in construction_updates]
    else:
        raise TypeError("construction_updates must be a list")
    if cover_index is not None:
        if isinstance(cover_index, bool) or not isinstance(cover_index, int) or cover_index < 0:
            raise ValueError("cover_index must be a non-negative integer or None")

    dev = db.get_development(slug)
    if not dev:
        raise ValueError(f"unknown development: {slug}")

    # Source projection uses the fresh catalog composition, not a stored
    # consumer snapshot: facts are the source's current evidence; only the
    # frozen copy bundle is gated on being current for this source fingerprint.
    payload = catalog.build_payload(dev, include_published=False)
    structured = payload.get("structured") if isinstance(
        payload.get("structured"), dict) else {}
    development = payload.get("development") if isinstance(
        payload.get("development"), dict) else {}
    from . import wix_content
    if wix_content.is_rental_listing({**dev, **development}, structured):
        raise ValueError("rental_listing")

    missing: list[dict] = []
    seen_missing: set[str] = set()

    def miss(field: str, reason: str | None) -> None:
        if field in seen_missing:
            return
        seen_missing.add(field)
        missing.append({"field": field, "reason": reason or "not_stated"})

    name = _clean_text(development.get("name") or dev.get("name"))
    developer = _clean_text(
        development.get("developer")
        or structured.get("developer_name")
        or dev.get("developer")
    )
    if developer is None:
        miss("facts.developer", "developer_not_stated")

    raw_property_type = (
        structured.get("property_type")
        or development.get("property_type")
        or dev.get("property_type")
    )
    property_types = _property_types(raw_property_type)
    if not property_types:
        miss("facts.propertyTypes",
             f"property_type_not_mapped:{raw_property_type}" if raw_property_type
             else "property_type_not_stated")

    geo = payload.get("geography") if isinstance(payload.get("geography"), dict) else {}
    if not geo:
        geo = places.geography(dev, structured)
    city = geo.get("city") if isinstance(geo.get("city"), dict) else {}
    town_slug = _clean_text(city.get("place_id")) if city.get("status") == "resolved" else None
    if town_slug is None:
        issues = geo.get("issues") or []
        reason = next((str(item) for item in issues if "city" in str(item)),
                      "town_not_resolved")
        miss("facts.townSlug", reason)
    neighbourhood = geo.get("neighbourhood") if isinstance(
        geo.get("neighbourhood"), dict) else {}
    neighbourhood_slug = (
        _clean_text(neighbourhood.get("place_id"))
        if neighbourhood.get("status") == "resolved" else None
    )
    area = places.default_vocabulary().get(neighbourhood_slug)
    if not town_slug or not area or area.parent_id != town_slug:
        neighbourhood_slug = None
    location_precision, lat, lng = _map_location(dev, town_slug, neighbourhood_slug)
    if neighbourhood_slug and re.fullmatch(r"region-\d+", neighbourhood_slug):
        neighbourhood_slug = None
        miss("facts.neighbourhoodSlug", "internal_region_only")
    if neighbourhood_slug is None:
        raw_geo = geo.get("raw") if isinstance(geo.get("raw"), dict) else {}
        if raw_geo.get("zone") or raw_geo.get("region"):
            status = _clean_text(neighbourhood.get("status")) or "unresolved"
            miss("facts.neighbourhoodSlug", f"neighbourhood_{status}")
        else:
            miss("facts.neighbourhoodSlug", "neighbourhood_not_stated")

    # Google Maps IDs do not identify published CMS places. Use townSlug
    # until a verified destination place mapping exists.
    miss("facts.placeId", "published_place_id_unmapped")

    coordinate_reason = "place_centroid_unavailable"
    if location_precision == "none":
        miss("facts.locationPrecision", "location_not_stated")
    if lat is None:
        miss("facts.lat", coordinate_reason)
    if lng is None:
        miss("facts.lng", coordinate_reason)

    # ── price: the existing price_sqm served price and unit rows ────────────
    today_value = today or datetime.now(timezone.utc).date()
    psqm = price_sqm.current_prices(slug, today=today_value)
    served, _superseded, _blocked = price_sqm._served_candidates(
        slug, today_value)
    all_candidates = _all_price_candidates(slug, today_value)
    price_info = psqm.get("price") if isinstance(psqm.get("price"), dict) else {}
    groups = [group for group in (psqm.get("groups") or [])
              if isinstance(group, dict)]

    price_from = _number(price_info.get("min_price"))
    price_to = _number(price_info.get("max_price"))
    price_currency = _clean_text(psqm.get("currency") or price_info.get("currency"))
    price_reason = _clean_text(psqm.get("reason")) or "no_current_price_list"
    dated_groups = []
    for group in groups:
        group_date = _date_text(group.get("list_date")) or _date_text(group.get("as_of"))
        if group_date:
            dated_groups.append((group_date, _clean_text(group.get("date_basis"))))
    if dated_groups:
        sheet_min = min(item[0] for item in dated_groups)
        sheet_max = max(item[0] for item in dated_groups)
        bases = {item[1] for item in dated_groups if item[1]}
        if len(bases) == 1:
            sheet_basis = next(iter(bases))
        else:
            sheet_basis = max(dated_groups, key=lambda item: item[0])[1]
    else:
        sheet_min = sheet_max = sheet_basis = None

    if price_from is None:
        miss("facts.price.from", price_reason)
    if price_to is None:
        miss("facts.price.to", price_reason)
    if price_currency is None:
        miss("facts.price.currency", price_reason)
    if sheet_min is None:
        miss("facts.price.sheetDateMin", price_reason)
    if sheet_max is None:
        miss("facts.price.sheetDateMax", price_reason)
    if sheet_basis is None:
        miss("facts.price.sheetDateBasis", price_reason)

    inventory_candidates = served
    inventory_missing_reason = (
        price_reason if price_from is None else "no_current_unit_rows")
    if not inventory_candidates:
        inventory_candidates = [
            candidate for candidate in all_candidates
            if candidate.get("units")
        ][:1]
        if inventory_candidates:
            inventory_missing_reason = None
    unit_inventory = _unit_inventory(
        inventory_candidates, inventory_missing_reason, miss)

    price_notices: dict[str, list[str]] = {"en": [], "es": []}
    for group in groups:
        notice = group.get("notice")
        if isinstance(notice, dict):
            for locale in ("en", "es"):
                text = _clean_text(notice.get(locale))
                if text and text not in price_notices[locale]:
                    price_notices[locale].append(text)

    # ── listing availability: evidenced only ───────────────────────────────
    typed = payload.get("typed_facts") if isinstance(
        payload.get("typed_facts"), dict) else {}
    typed_delivery = typed.get("delivery") if isinstance(
        typed.get("delivery"), dict) else {}
    raw_delivery_status = (
        structured.get("delivery_status")
        or dev.get("delivery_status")
        or typed_delivery.get("state")
    )
    if raw_delivery_status is None:
        delivery_status = None
        miss("facts.deliveryStatus", "delivery_status_not_stated")
    else:
        delivery_key = str(raw_delivery_status).strip().lower().replace(" ", "_")
        delivery_status = _DELIVERY_STATUS.get(delivery_key)
        if delivery_status is None:
            if str(raw_delivery_status).strip().lower() == "unknown":
                delivery_status = "unknown"
            else:
                miss("facts.deliveryStatus",
                     f"delivery_status_unmapped:{raw_delivery_status}")

    delivery_date = _date_text(dev.get("delivery_date"))
    if delivery_date is None:
        planned = typed_delivery.get("planned") or development.get("delivery_date")
        delivery_date = _date_text(planned)
    if delivery_date is None:
        miss("facts.deliveryDate", "delivery_date_not_stated")
    # `normalize.parse_delivery` calls a project "ready" once its planned month
    # has passed. That is an inference from the calendar, not a statement: no
    # source said it was delivered. Only an explicit marker ("Inmediata") says
    # ready; a passed planned date keeps the date and leaves the status unknown.
    if (delivery_status == "ready" and delivery_date
            and not delivery_stated_ready(dev.get("delivery"))):
        delivery_status = None
        miss("facts.deliveryStatus", "planned_date_passed_delivery_unconfirmed")

    unit_availabilities = [
        item.get("availability") for item in unit_inventory
        if item.get("availability") in {"available", "reserved", "sold"}
    ]
    if delivery_status == "delivered":
        listing_availability = "delivered"
    elif unit_availabilities and "available" in unit_availabilities:
        listing_availability = "available"
    elif unit_availabilities and all(
            value == "sold" for value in unit_availabilities):
        listing_availability = "sold_out"
    else:
        fallback = next(
            (candidate for candidate in all_candidates
             if any(_unit_availability(row.get("status"))
                    for row in candidate.get("units") or []
                    if isinstance(row, dict))),
            None,
        )
        fallback_statuses = [
            _unit_availability(row.get("status"))
            for row in ((fallback or {}).get("units") or [])
            if isinstance(row, dict)
        ]
        fallback_statuses = [status for status in fallback_statuses if status]
        if fallback_statuses and all(status == "sold" for status in fallback_statuses):
            listing_availability = "sold_out"
        elif fallback_statuses and "available" in fallback_statuses:
            listing_availability = "available"
        else:
            listing_availability = None
            miss("facts.availability", "listing_availability_not_evidenced")

    bedrooms_min = _positive_int(structured.get("bedrooms_min"))
    bedrooms_max = _positive_int(structured.get("bedrooms_max"))
    if bedrooms_min is None:
        miss("facts.bedroomsMin", "bedrooms_not_stated")
    if bedrooms_max is None:
        miss("facts.bedroomsMax", "bedrooms_not_stated")
    size_min = _number(structured.get("size_m2_min", payload.get("size_m2_min")))
    size_max = _number(structured.get("size_m2_max", payload.get("size_m2_max")))
    if size_min is None:
        miss("facts.sizeM2Min", "size_m2_not_stated")
    if size_max is None:
        miss("facts.sizeM2Max", "size_m2_not_stated")
    bathrooms = _number(structured.get("bathrooms"))
    if bathrooms is None:
        miss("facts.bathrooms", "bathrooms_not_stated")
    lot_min = _number(structured.get("lot_area_m2_min", payload.get("lot_area_m2_min")))
    lot_max = _number(structured.get("lot_area_m2_max", payload.get("lot_area_m2_max")))
    if lot_min is None:
        miss("facts.lotAreaM2Min", "lot_area_not_stated")
    if lot_max is None:
        miss("facts.lotAreaM2Max", "lot_area_not_stated")
    total_units = _positive_int(structured.get("total_units"))
    if total_units is None:
        miss("facts.totalUnits", "total_units_not_stated")

    raw_unit_types = structured.get("unit_types")
    if isinstance(raw_unit_types, (list, tuple)):
        unit_types = ", ".join(str(item).strip() for item in raw_unit_types
                               if str(item).strip()) or None
    else:
        unit_types = _clean_text(raw_unit_types)
    if unit_types is None:
        miss("facts.unitTypes", "unit_types_not_stated")
    financing_plan = _clean_text(structured.get("financing_plan"))
    if financing_plan is None:
        miss("facts.financingPlan", "financing_plan_not_stated")
    updated_from_source_at = _latest_source_timestamp(slug, dev)
    if updated_from_source_at is None:
        miss("facts.updatedFromSourceAt", "source_timestamp_not_stated")

    # ── copy: legacy frozen bundle, or per-site frozen text ────────────────
    frozen, frozen_revision_id, fingerprint, any_frozen = _current_frozen_bundle(slug)
    if site_id is None and frozen is None:
        copy_reason = "frozen_copy_not_current" if any_frozen else "frozen_copy_missing"
        for locale in ("en", "es"):
            for field in ("summary", "brief"):
                miss(f"copy.{locale}.{field}", copy_reason)
    copy_out = _copy_from_frozen(
        name, frozen, price_notices, miss if site_id is None else (lambda _field, _reason: None))

    if not media_list:
        miss("media", "no_media_supplied")
    if cover_index is None:
        miss("coverIndex", "no_cover_index_supplied")

    facts = {
        "developer": developer,
        "propertyTypes": property_types,
        "townSlug": town_slug,
        "neighbourhoodSlug": neighbourhood_slug,
        "locationPrecision": location_precision,
        "lat": lat,
        "lng": lng,
        "price": {
            "from": price_from,
            "to": price_to,
            "currency": price_currency,
            "sheetDateMin": sheet_min,
            "sheetDateMax": sheet_max,
            "sheetDateBasis": sheet_basis,
            "unitInventory": unit_inventory,
        },
        "deliveryStatus": delivery_status,
        "deliveryDate": delivery_date,
        "bedroomsMin": bedrooms_min,
        "bedroomsMax": bedrooms_max,
        "sizeM2Min": size_min,
        "sizeM2Max": size_max,
        "bathrooms": bathrooms,
        "lotAreaM2Min": lot_min,
        "lotAreaM2Max": lot_max,
        "totalUnits": total_units,
        "availability": listing_availability,
        "unitTypes": unit_types,
        "financingPlan": financing_plan,
        "amenities": _amenities(structured),
        "priceHistory": _price_history(slug, identity=(name, slug, town_slug)),
        "pricePerSqm": _price_per_sqm(groups, price_currency),
        "updatedFromSourceAt": updated_from_source_at,
    }
    # An expired source (the developer stopped sharing: the Drive folder no
    # longer answers, or it left the root crawl) states no current price or
    # availability, the same rule the Susi row follows (`freshness`,
    # owner 2026-12-22). Everything priced is withheld with the reason; the
    # descriptive facts stay, and the confidence says why it is low.
    from . import freshness as freshness_module
    source_freshness = freshness_module.state_for(slug)
    source_expired = (
        source_freshness.get("state") == freshness_module.EXPIRED
        and source_freshness.get("source_state") in {"stale", "unreachable"})
    def expire(field):
        # The expiry is the reason, even where another one was recorded first.
        for entry in missing:
            if entry["field"] == field:
                entry["reason"] = SOURCE_EXPIRED
                return
        miss(field, SOURCE_EXPIRED)

    if source_expired:
        for key in ("from", "to", "currency", "sheetDateMin", "sheetDateMax",
                    "sheetDateBasis"):
            facts["price"][key] = None
            expire(f"facts.price.{key}")
        facts["price"]["unitInventory"] = []
        expire("facts.price.unitInventory")
        for key in ("availability", "priceHistory", "pricePerSqm"):
            facts[key] = None
            expire(f"facts.{key}")
    # Market numbers (contract 924ffbb0): sent as computed, omitted (null) when
    # stale or below threshold, with the reason recorded.
    from . import market_position
    market_conn = db.get_conn()
    if source_expired:
        facts["salesProgress"] = facts["pricePosition"] = None
        expire("facts.salesProgress")
        expire("facts.pricePosition")
    else:
        facts["salesProgress"] = market_position.wire_sales_progress(
            market_position.sales_progress(market_conn, slug, today=today_value))
        if facts["salesProgress"] is None:
            miss("facts.salesProgress", "no_current_whole_project_list")
        facts["pricePosition"] = market_position.wire_price_position(
            market_position.price_position(
                slug, market_position.cohort_for(market_conn, today=today_value)))
        if facts["pricePosition"] is None:
            miss("facts.pricePosition", "no_cohort_of_5_or_no_price_per_sqm")
    confidence = listing_confidence(facts, today=today_value)
    if source_expired:
        confidence = expired_confidence(confidence)
    facts["confidence"] = confidence if confidence.get("sourcesNewest") else None
    if facts["confidence"] is None:
        miss("facts.confidence", "no_dated_source")
    if facts["pricePerSqm"] is None and not source_expired:
        miss("facts.pricePerSqm", "no_priced_unit_with_area")
    if site_id is not None:
        from . import site_text
        site_copy = site_text.frozen_site_text(slug, name or "", facts, site_id)
        for locale in ("en", "es"):
            if site_copy and isinstance(site_copy.get(locale), dict):
                copy_out[locale]["summary"] = site_copy[locale].get("summary")
                copy_out[locale]["brief"] = site_copy[locale].get("brief")
            else:
                for field in ("summary", "brief"):
                    miss(f"copy.{locale}.{field}", "site_text_missing")
    item = {
        "externalId": slug,
        "revision": revision,
        "withdrawn": False,
        "replacementSourceId": None,
        "facts": facts,
        "copy": copy_out,
        "media": media_list,
        "coverIndex": cover_index,
        "constructionUpdates": construction_updates_list,
    }
    # Site columns that are a different cut of the same facts (Susi `Listings`,
    # plan §6 Phase 3b). Withheld with the price when the source expired.
    site_facts = {"pricePerSqmRange": None, "availableUnits": None}
    if not source_expired:
        site_facts = {
            "pricePerSqmRange": (price_per_sqm_range(groups, price_currency)
                                 if facts["pricePerSqm"] else None),
            "availableUnits": available_units(facts["price"]["unitInventory"]),
        }
    return {
        "item": item,
        "site_facts": site_facts,
        "missing_reasons": missing,
        "confidence": confidence,
        "frozen_copy": {
            "current": frozen is not None,
            "revision_id": frozen_revision_id,
            "revision_seen": any_frozen,
            "source_fingerprint": fingerprint,
        },
    }
