# -*- coding: utf-8 -*-
"""
MCP Catalog — price/sqm computed from transcribed unit rows.

Derives a REPRESENTATIVE price-per-sqm for each unit type (studio, 1-bed,
2-bed, penthouse, villa) from a price list without storing a per-unit
inventory of the development.

The model transcribes the sheet's unit rows; this module does the arithmetic.
Every stored per-m² figure is the median of (list price / total area) over the
transcribed AVAILABLE units of that type, so two reads of one sheet produce the
same number. The model never picks a "typical" unit or returns a per-m² value
of its own. This gives a market-level signal (price/sqm by unit type per
development) without the cost/fragility of parsing every unit by hand.

Results are stored in the dedicated `price_sqm` table (current state) plus
`price_sqm_history` (append-only snapshots for charts / quant analysis). The
same extraction retains the observed unit surface range in square meters.
"""
import functools
import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path
from collections import Counter
from statistics import median

from . import (config, currency as currency_mod, db, extract_info, extractor,
               image_data_url, price_history)

log = logging.getLogger(__name__)

# Canonical unit-type keys used across the price/sqm schema (matches the
# fixed columns in the `price_sqm` / `price_sqm_history` tables).
CANONICAL_TYPES = [
    "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "villa", "general",
]

# Doc types that may carry unit sizes (m²) even when the price list does not.
EXTRA_SIZE_DOC_TYPES = {
    "brochure", "technical_specs", "availability_map", "master_plan",
}

# Version stamped into the stored type_ranges_json envelope by the backfill
# runner (as "<reader>@<version>") so a resume can tell which reader wrote it.
PRICE_READER_VERSION = "2027-01-01"

# Namespace in `source_suppressions` for an explicitly reviewed corrupt price
# reading. The key binds the suppression to the document content hash so a
# changed source stops matching; it never marks the document itself as a
# mismatch, and the stored row/history stay untouched.
PRICE_READING_SUPPRESSION_SOURCE = "price_sqm_reading"


def _price_suppression_key(dev_slug: str, drive_file_id: str,
                           source_md5: str) -> str:
    return f"{dev_slug}:{drive_file_id}:{source_md5}"


def _price_suppression_reason(dev_slug, drive_file_id, source_md5,
                              conn=None, *, content_hash=False) -> str | None:
    """The active reviewed-reading suppression reason for this source hash."""
    dev_slug = str(dev_slug or "").strip()
    drive_file_id = str(drive_file_id or "").strip()
    source_md5 = str(source_md5 or "").strip()
    if not (dev_slug and drive_file_id and source_md5):
        return None
    # Copies can replay the very same answer. A timestamp, by contrast, is
    # scoped to one Drive ID and cannot suppress an unrelated sheet.
    conn = conn or db.get_conn()
    if content_hash:
        row = conn.execute(
            """SELECT reason FROM source_suppressions WHERE source=?
               AND substr(source_key,1,length(?)+1)=?||':'
               AND substr(source_key,-length(?)-1)=':'||? ORDER BY source_key LIMIT 1""",
            (PRICE_READING_SUPPRESSION_SOURCE, dev_slug, dev_slug, source_md5, source_md5),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT reason FROM source_suppressions
                WHERE source=? AND source_key=?""",
            (PRICE_READING_SUPPRESSION_SOURCE,
             _price_suppression_key(dev_slug, drive_file_id, source_md5)),
        ).fetchone()
    if not row:
        return None
    return str(row[0] or "reviewed corrupt price reading").strip()


def suppress_price_reading(dev_slug: str, drive_file_id: str,
                           source_md5: str, *, reason: str,
                           actor: str | None = None) -> dict:
    """Suppress one explicitly reviewed corrupt stored price reading.

    Bound to the stored row's ``source_md5`` (a different source hash no longer
    matches), reversible through ``release_price_reading_suppression``, and
    keeps the price row and its history intact. It is a price-path decision only
    and never changes ``documents.relevance`` or any other document metadata.
    """
    dev_slug = str(dev_slug or "").strip()
    drive_file_id = str(drive_file_id or "").strip()
    source_md5 = str(source_md5 or "").strip()
    reason = str(reason or "").strip()
    if not (dev_slug and drive_file_id and source_md5):
        raise ValueError("dev_slug, drive_file_id and source_md5 are required")
    if not reason:
        raise ValueError("a reviewed suppression needs a reason")
    row = db.get_price_sqm(dev_slug, drive_file_id)
    if not row:
        raise ValueError("price reading does not exist")
    stored_hash = str(row.get("source_md5") or "").strip()
    if not stored_hash or stored_hash != source_md5:
        raise ValueError(
            "source_md5 does not match the stored price reading's source hash")
    db.set_source_suppression(
        PRICE_READING_SUPPRESSION_SOURCE,
        _price_suppression_key(dev_slug, drive_file_id, source_md5),
        reason,
        created_by=actor,
    )
    return {
        "dev_slug": dev_slug,
        "drive_file_id": drive_file_id,
        "source_md5": source_md5,
        "reason": reason,
        "suppressed": True,
    }


def release_price_reading_suppression(dev_slug: str, drive_file_id: str,
                                      source_md5: str) -> bool:
    """Reverse a reviewed price-reading suppression; returns whether one existed."""
    dev_slug = str(dev_slug or "").strip()
    drive_file_id = str(drive_file_id or "").strip()
    source_md5 = str(source_md5 or "").strip()
    if not (dev_slug and drive_file_id and source_md5):
        raise ValueError("dev_slug, drive_file_id and source_md5 are required")
    with db.transaction() as conn:
        cur = conn.execute(
            """DELETE FROM source_suppressions
                WHERE source=? AND source_key=?""",
            (PRICE_READING_SUPPRESSION_SOURCE,
             _price_suppression_key(dev_slug, drive_file_id, source_md5)),
        )
    return cur.rowcount > 0


def _has_any_value(pps: dict) -> bool:
    """True if any price_per_sqm value is a positive number."""
    for v in (pps or {}).values():
        if isinstance(v, (int, float)) and v > 0:
            return True
    return False


def _text_has_price_markers(text: str) -> bool:
    """True if the text plausibly contains prices ($ or a currency word)."""
    return bool(re.search(
        r"\$|MX\$|\b(USD|MXN|MX|pesos|dólares|dolares|dollars|euros|EUR|CAD)\b",
        text or "", re.IGNORECASE))


def _text_has_size_markers(text: str) -> bool:
    """True if the text plausibly contains sizes (m2 / m² / sq.ft / metros)."""
    return bool(re.search(
        r"\b\d[\d.,]*\s*(m2|m²|mt2|mts2|sqm|sq2|sq\.?\s*m|sq\.?\s?ft|sqft|ft[2²]|"
        r"square\s*(?:feet|foot|meters|metres)|metros|mts)\b",
        text or "", re.IGNORECASE))


def _text_has_size_context(text: str) -> bool:
    """True if size units and plausible numeric values coexist in the text.

    OCR tables often put the unit only in the column header (for example
    ``Total sqft``), leaving the numeric cells unit-less. That is enough to
    justify an LLM fallback, but not enough to substantiate an LLM-derived
    price/sqm value in the stricter guard above.
    """
    if _text_has_size_markers(text):
        return True
    has_unit = bool(_SURFACE_UNIT_KEYWORDS.search(text or ""))
    has_number = bool(re.search(r"\b\d{2,5}(?:[.,]\d{1,3})?\b", text or ""))
    return has_unit and has_number


def _coerce_size(value) -> float | None:
    """Return a plausible square-meter value from an LLM or table result."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 < number <= 10_000:
        return None
    return round(number, 2)


# Unit types that can carry a per-m² figure. `general` is deliberately absent:
# a figure without a typology is not a typology and must never be stored as one.
UNIT_TYPES = tuple(unit_type for unit_type in CANONICAL_TYPES if unit_type != "general")

# Statuses that make a unit's asking price useless as a current-market reading.
_UNAVAILABLE_STATUSES = frozenset({
    "sold", "reserved", "vendido", "vendida", "reservado", "reservada",
    "apartado", "apartada",
})

_UNIT_TYPE_ALIAS = re.compile(
    r"^(\d)[\s_-]*(?:bed|bedroom|bdrs?|br)s?$", re.I)


def _canonical_unit_type(value) -> str | None:
    """Normalize a transcribed type label to a canonical key, or None."""
    if not isinstance(value, str):
        return None
    key = value.strip().lower().replace(" ", "_").replace("-", "_")
    if key.startswith("price_"):
        key = key[len("price_"):]
    if key in UNIT_TYPES:
        return key
    match = _UNIT_TYPE_ALIAS.match(key)
    if match:
        candidate = f"{match.group(1)}_bed"
        if candidate in UNIT_TYPES:
            return candidate
    return None


def _positive_number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:
        return None
    return number


def _unit_price(value) -> float | None:
    """Read a transcribed list price, tolerating a formatted string."""
    if isinstance(value, str):
        parsed = _parse_price_cell(value)
        if parsed is None:
            parsed = _parse_surface_cell(value, "")
        return parsed if parsed is not None and parsed > 0 else None
    return _positive_number(value)


def _unit_area(value) -> float | None:
    """Read a transcribed total unit area in m², tolerating a formatted string."""
    if isinstance(value, str):
        value = _parse_surface_cell(value, "")
    return _coerce_size(value)


def _status_is_unavailable(status) -> bool:
    if not isinstance(status, str):
        return False
    return status.strip().lower() in _UNAVAILABLE_STATUSES


def _plausible_per_sqm(value: float) -> bool:
    """True when a price/m² figure sits inside a known market band.

    The bands (USD 1k–15k, MXN 20k–300k, from `price_history`) do not overlap
    at any plausible exchange rate, so a figure outside both is a misread (a
    lot price, a total price, a per-sq-ft figure) rather than an unusual market.
    """
    return any(
        low <= value <= high
        for low, high in price_history.PER_SQM_BANDS.values()
    )


# The fields of one transcribed unit row, in the order the prompt asks for
# them. A row is an array of these values; the older object form is still read.
# The first five are always present (padded with null); ``currency`` and
# ``seller`` (reader 2026-12-25) only when the answer gives them.
UNIT_ROW_FIELDS = ("unit", "type", "price", "area_m2", "status")
UNIT_ROW_EXTRA_FIELDS = ("currency", "seller", "price_options")
UNKNOWN_UNIT_CURRENCY = "unknown"


def normalize_unit_rows(units) -> list[dict]:
    """Return transcribed unit rows as dicts, from either answer shape.

    The prompt asks for objects. Legacy readers used the compact array form
    ``[unit, type, price, area_m2, status, currency, seller]``; a 5-item row
    (older readers) has no currency or seller, and an answer still in the
    older object form is accepted unchanged. Anything else is dropped.
    """
    if not isinstance(units, (list, tuple)):
        return []
    rows: list[dict] = []
    for unit in units:
        if isinstance(unit, dict):
            rows.append(unit)
        elif isinstance(unit, (list, tuple)):
            row = {
                field: (unit[index] if index < len(unit) else None)
                for index, field in enumerate(UNIT_ROW_FIELDS)
            }
            for offset, field in enumerate(UNIT_ROW_EXTRA_FIELDS):
                index = len(UNIT_ROW_FIELDS) + offset
                if index < len(unit):
                    row[field] = unit[index]
            rows.append(row)
    return rows


def _is_resale(unit: dict) -> bool:
    return str(unit.get("seller") or "").strip().lower() == "resale"


def pricing_rows(units) -> list[dict]:
    """The rows a list's own price is computed from.

    A unit the reader marked as a resale by an owner ("Reventa") is not the
    developer's price: when the list also prices units of the developer (or
    units with no stated seller), the resale rows are left out of the ranges
    and price/m². A list where every priced unit is a resale keeps them: that
    is the only price the document states.
    """
    rows = normalize_unit_rows(units)
    if not any(_is_resale(unit) for unit in rows):
        return rows
    if any(not _is_resale(unit) and not unit.get("price_held") and
           (_unit_price(unit.get("price")) is not None or unit.get("price_options"))
           for unit in rows):
        return [unit for unit in rows if not _is_resale(unit)]
    return rows


def _unit_currency_word(value) -> str | None:
    """A unit's stated currency: a code, ``"unknown"``, or None (not given).

    None means the row carries no currency of its own, so its price is in the
    document's currency. Any word that is not a supported code (the reader's
    "unknown", or anything else) is unknown, and that price is held.
    """
    text = str(value or "").strip()
    if not text or text.lower() in ("null", "none"):
        return None
    return _reader_currency(text) or UNKNOWN_UNIT_CURRENCY


def unify_unit_currencies(result: dict, units: list[dict]) -> list[dict]:
    """Express every priced unit in the list's currency, or hold its price.

    The reader names the currency printed for each unit (plan §9: the AI
    reads); code only converts, with ``currency.convert``. A unit in another
    currency keeps its printed figure in ``printed_price``/``printed_currency``
    and its ``price`` becomes the converted amount. A unit whose currency the
    reader could not tell, or that cannot be converted, keeps its printed
    figure and has no price (``price_held``), so it never feeds a range. When
    the list's currency is unknown, the currency of most priced units is used.
    """
    named = Counter(
        _reader_currency(unit.get("currency")) for unit in units
        if (_unit_price(unit.get("price")) is not None or unit.get("price_options"))
        and _reader_currency(unit.get("currency")))
    target = _reader_currency(result.get("currency"))
    if target is None and named:
        target = named.most_common(1)[0][0]
        result["currency"] = target
    out: list[dict] = []
    converted = held = 0
    for unit in units:
        price = _unit_price(unit.get("price"))
        word = _unit_currency_word(unit.get("currency"))
        if unit.get("price_options") and word and word != target:
            options = []
            for option in unit["price_options"]:
                value = (currency_mod.convert(option["amount"], word, target)
                         if target and word != UNKNOWN_UNIT_CURRENCY else None)
                if value is None:
                    break
                options.append({**option, "converted_amount": round(value, 2),
                                "converted_currency": target})
            if len(options) != len(unit["price_options"]):
                out.append({**unit, "price": None, "printed_price": price,
                            "price_held": "option_currency_unavailable"})
                held += 1
                continue
            unit = {**unit, "price_options": options}
            if price is None:
                converted += 1
        if price is None or word is None or word == target:
            out.append(unit)
            continue
        value = None
        if word != UNKNOWN_UNIT_CURRENCY and target is not None:
            value = currency_mod.convert(price, word, target)
        if value is None:
            reason = ("currency_unknown" if word == UNKNOWN_UNIT_CURRENCY
                      or target is None else "currency_unconvertible")
            out.append({**unit, "price": None, "printed_price": price,
                        "printed_currency": None if word == UNKNOWN_UNIT_CURRENCY else word,
                        "price_held": reason})
            held += 1
            continue
        out.append({**unit, "price": round(value, 2), "printed_price": price,
                    "printed_currency": word})
        converted += 1
    notes = []
    if converted:
        result["units_converted"] = converted
        result["units_converted_rate_as_of"] = currency_mod.rate_as_of()
        notes.append(f"{converted} unit price(s) converted to {target}")
    if held:
        result["units_price_held"] = held
        notes.append(f"{held} unit price(s) held: currency not stated")
    if notes:
        prior = (result.get("notes") or "").strip()
        result["notes"] = " | ".join([prior] + notes if prior else notes)
    return out


def price_sqm_from_units(units) -> tuple[dict[str, float], dict[str, int]]:
    """Median price per m² per unit type, computed from transcribed unit rows.

    Each usable unit contributes list price / total area. Units are skipped
    when their type is not canonical (including ``general``), when price or
    area is not a positive number, when the unit is sold/reserved, or when the
    resulting figure is outside every known market band. Returns the rounded
    median per type and the number of units each median was computed from.
    Rows may be the compact array form or the older object form.
    """
    observations: dict[str, list[float]] = {}
    for unit in pricing_rows(units):
        unit_type = _canonical_unit_type(unit.get("type"))
        if unit_type is None or _status_is_unavailable(unit.get("status")):
            continue
        price = _unit_price(unit.get("price"))
        area = _unit_area(unit.get("area_m2"))
        if price is None or area is None:
            continue
        per_sqm = price / area
        if not _plausible_per_sqm(per_sqm):
            continue
        observations.setdefault(unit_type, []).append(per_sqm)
    values = {
        unit_type: round(median(samples), 2)
        for unit_type, samples in observations.items()
    }
    counts = {
        unit_type: len(samples)
        for unit_type, samples in observations.items()
    }
    return values, counts


UNKNOWN_TYPE = "unknown"


def _group_type(value) -> str:
    """The group a priced unit belongs to: its canonical type, else "unknown".

    The reader decides the type from the document's own names and bedroom
    counts; a unit it could not type is still a priced unit and keeps its own
    "unknown" group, so the list can still state a price range.
    """
    return _canonical_unit_type(value) or UNKNOWN_TYPE


def _live_options(unit, today):
    """Full prices available on the requested date, in their original currency."""
    return [opt for opt in unit.get("price_options", [])
            if opt["kind"] != "struck" and
            (not opt.get("valid_until") or opt["valid_until"] >= today.isoformat())]


def type_ranges_from_units(units, *, today=None) -> dict[str, dict]:
    """Per-type min/max price with size, size range and priced unit count.

    Population is the transcribed rows with a positive list price, excluding
    units marked sold or reserved (the same exclusion as
    ``price_sqm_from_units``). A unit with no printed area still counts for the
    price range (its size is null); a unit with no usable type is grouped under
    ``"unknown"``. Returns ``{type: {min_price, min_price_unit,
    min_price_size_m2, max_price, max_price_unit, max_price_size_m2,
    size_min_m2, size_max_m2, units_priced}}``. Rows may be compact arrays or
    legacy objects.
    """
    today = today or datetime.now(timezone.utc).date()
    groups = {}
    for unit in pricing_rows(units):
        if _status_is_unavailable(unit.get("status")):
            continue
        price = _unit_price(unit.get("price"))
        amounts = [price] if price is not None else []
        if "price_options" in unit:
            live = _live_options(unit, today)
            if unit.get("price_held") or not live:
                continue
            if unit.get("printed_price", price) not in [o["amount"] for o in live]:
                # When there is no single advertised price, the endpoints
                # describe the printed plans, not a fabricated default plan.
                amounts = [o.get("converted_amount", o["amount"]) for o in live]
        if not amounts:
            continue
        area = _unit_area(unit.get("area_m2"))
        groups.setdefault(_group_type(unit.get("type")), []).append(
            (unit, min(amounts), area, max(amounts)))
    order = {name: index for index, name in enumerate(UNIT_TYPES)}
    ranges: dict[str, dict] = {}
    for unit_type in sorted(groups, key=lambda name: order.get(name, len(order))):
        rows = groups[unit_type]
        min_row = min(rows, key=lambda row: row[1])
        max_row = max(rows, key=lambda row: row[3])
        sizes = [row[2] for row in rows if row[2] is not None]
        ranges[unit_type] = {
            "min_price": min_row[1],
            "min_price_unit": min_row[0].get("unit"),
            "min_price_size_m2": min_row[2],
            "max_price": max_row[3],
            "max_price_unit": max_row[0].get("unit"),
            "max_price_size_m2": max_row[2],
            "size_min_m2": min(sizes) if sizes else None,
            "size_max_m2": max(sizes) if sizes else None,
            "units_priced": len(rows),
        }
    return ranges


def normalize_size_range(data: dict) -> dict:
    """Normalize the optional unit surface range in an extraction result."""
    if not isinstance(data, dict):
        return data
    minimum = _coerce_size(data.get("size_m2_min"))
    maximum = _coerce_size(data.get("size_m2_max"))
    if minimum is None and maximum is None:
        data.pop("size_m2_min", None)
        data.pop("size_m2_max", None)
        return data
    if minimum is None:
        minimum = maximum
    if maximum is None:
        maximum = minimum
    if minimum > maximum:
        minimum, maximum = maximum, minimum
    data["size_m2_min"] = minimum
    data["size_m2_max"] = maximum
    return data


# ── The served price: the newest current price list ─────────────────────────
#
# Plan §3: prices come from the newest *current* price list, grouped by the part
# of the development the list covers. Every figure in a group comes from one
# list; nothing is mixed across lists, nothing falls back to an older or removed
# list, a brochure, an availability map or a stored figure, and no list is
# preferred for its currency. This module is the single place that decision is
# made; every consumer reads `current_prices`.
#
# The dated notice is duplicated from `read_write_check.availability_price_notice`
# on purpose: price_sqm cannot import read_write_check (that module imports
# wix_content, which imports catalog, which imports this one). Keep the wording
# identical to `AVAILABILITY_STALE_DAYS`'s notice.
PRICE_NOTICE_TEMPLATES = {
    "en": "Prices as of {as_of}; may have changed",
    "es": "Precios a {as_of}; pueden haber cambiado",
}


def decode_type_ranges(raw) -> dict | None:
    """Decode the ``type_ranges_json`` envelope. None when absent/invalid."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _decode_units(raw) -> list:
    """Decode the ``units_json`` list of transcribed rows, or [] when absent."""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _as_date(value) -> date | None:
    """Parse a printed list date or a timestamp into a date.

    Handles the shapes the reader prints (``YYYY``, ``YYYY-MM``,
    ``YYYY-MM-DD``) and the ISO timestamps stored on `documents.created_at`.
    Anything else — a month name, a partial date — is not a date: the list's
    date then falls back to first appearance.
    """
    text = str(value or "").strip()
    if not text:
        return None
    head = text.replace("/", "-").split("T")[0].split(" ")[0]
    parts = head.split("-")
    try:
        year = int(parts[0])
        month = int(parts[1]) if len(parts) > 1 else 1
        day = int(parts[2]) if len(parts) > 2 else 1
        return date(year, month, day)
    except (TypeError, ValueError, IndexError):
        return None


def _scope_key(scope) -> str:
    """Grouping key for a list's coverage; "" is the whole development."""
    return re.sub(r"\s+", " ", str(scope or "").strip()).casefold()


def _other_currency(currency: str | None) -> str | None:
    """The currency a figure is *also* shown in.

    MXN and USD are the two currencies this catalogue publishes in, so each is
    shown in the other. Any other supported currency is shown in USD. An
    unknown currency has no counterpart (and no rate).
    """
    code = str(currency or "").strip().upper()
    if code == "MXN":
        return "USD"
    if code in currency_mod.SUPPORTED:
        return "USD" if code != "USD" else "MXN"
    return None


def _price_sqm(min_price, min_size, max_price, max_size) -> tuple:
    """Price per m² at both ends of a type's range, from its own price/size pair."""
    def ratio(price, size):
        try:
            price = float(price)
            size = float(size)
        except (TypeError, ValueError):
            return None
        if price <= 0 or size <= 0:
            return None
        return round(price / size, 2)

    return ratio(min_price, min_size), ratio(max_price, max_size)


def _converted_amounts(amounts: dict, source: str | None,
                       target: str | None) -> dict | None:
    """Convert the named amounts into the counterpart currency, never failing."""
    if not target:
        return None
    converted = {"currency": target}
    for name, amount in amounts.items():
        value = None
        if amount is not None and source:
            value = currency_mod.convert(float(amount), source, target)
        converted[name] = value
    return converted


_CURRENCY_WORDS = {
    "USD": re.compile(r"\bUSD\b|US\s?\$|\bd[oó]lar", re.I),
    "MXN": re.compile(r"\bMXN\b|\bM\.?\s?N\.?\b|\bpesos?\b", re.I),
}


def _currency_contradiction(quote, currency) -> str | None:
    """The reader's own currency quote names the other currency only.

    The same kind of check as numbers-in-the-document: the stated currency must
    agree with the text the reader quoted for it. A contradiction is unclear,
    so the list's price is withheld (never converted or guessed).
    """
    if not isinstance(quote, str) or currency not in _CURRENCY_WORDS:
        return None
    other = "MXN" if currency == "USD" else "USD"
    if _CURRENCY_WORDS[other].search(quote) and not _CURRENCY_WORDS[currency].search(quote):
        return "currency_contradicts_quote"
    return None


def _candidate_from_row(row: dict, today: date, conn=None) -> dict | None:
    """One servable price observation from a `price_sqm` row, or None.

    A row is a candidate only when its document is still in the folder (the
    join in `db.price_sqm_candidates`), it has not been audited as a mismatch,
    it is a price list or an availability map, and the stored envelope came
    from the current reader. A legacy row with values but no envelope cannot
    say what it read, when the list was printed, or what it covers, so it
    cannot be served as current.

    A candidate states a price only when its envelope priced at least one
    available unit. An availability map — or a price list whose units are all
    sold or reserved — is still a candidate: its unit statuses can override the
    statuses of an older priced list (the overlay in
    `_apply_availability_overlay`), and that is evidence about the units, never
    about the price.

    A reviewed, source-hash-bound suppression keeps a corrupt reading from
    serving and blocks fallback in its coverage group; the row and history stay
    stored, and the blocked reason is distinct from having no current list.
    """
    if not db.is_price_document(row):
        return None
    doc_type = str(
        row.get("source_doc_type_override") or row.get("source_doc_type") or ""
    ).strip()
    envelope = decode_type_ranges(row.get("type_ranges_json"))
    if not envelope or not envelope.get("reader"):
        return None
    types = {}
    for unit_type, entry in (envelope.get("types") or {}).items():
        if not isinstance(entry, dict):
            continue
        if entry.get("min_price") is None and entry.get("max_price") is None:
            continue
        types[str(unit_type)] = entry

    printed = _as_date(envelope.get("as_of"))
    # Owner decision 2026-12-19: with no printed date, the list's date is the
    # Drive file's modified time (when the developer last updated it), not when
    # our crawler first saw it.
    drive_date = _as_date(row.get("source_modified_time"))
    first_seen = _as_date(row.get("source_created_at"))
    if printed is not None:
        list_date, date_basis = printed, "printed"
    elif drive_date is not None:
        list_date, date_basis = drive_date, "drive_modified"
    elif first_seen is not None:
        list_date, date_basis = first_seen, "first_seen"
    else:
        list_date = _as_date(row.get("updated_at"))
        date_basis = "first_seen"
    if list_date is None:
        return None

    currency_code = str(
        envelope.get("currency") or row.get("currency") or ""
    ).strip().upper() or None
    source_md5 = str(row.get("source_md5") or "").strip() or None
    suppressed = _price_suppression_reason(
        row.get("dev_slug"), row.get("drive_file_id"), source_md5, conn,
        content_hash=bool(row.get("document_md5")),
    ) or _currency_contradiction(envelope.get("currency_quote"), currency_code)
    if envelope.get("status_needs_image") and not suppressed:
        suppressed = "Unit availability depends on unverified page colours"
    units = normalize_unit_rows(_decode_units(row.get("units_json")))
    if any(u.get("price_options") for u in units):
        types = type_ranges_from_units(units, today=today)
        if not types and not suppressed:
            suppressed = "No current available price options"
    return {
        # The stored row, kept so a consumer that needs what only the row holds
        # (the extraction `notes` with a type's unit count) can read it without
        # deciding the price a second time. `_served_group` never copies it out.
        "row": row,
        "drive_file_id": row.get("drive_file_id"),
        "drive_name": row.get("source_drive_name"),
        "source_md5": source_md5,
        "suppressed": suppressed,
        "doc_type": doc_type,
        # The transcribed unit rows. They are what an availability overlay is
        # applied to, so a candidate that states only statuses can still move a
        # newer/older priced list's units.
        "units": units,
        "today": today,
        "scope": str(envelope.get("scope") or "").strip() or None,
        "scope_key": _scope_key(envelope.get("scope")),
        "currency": currency_code,
        "currency_basis": envelope.get("currency_basis"),
        "list_date": list_date,
        "date_basis": date_basis,
        "as_of": (str(envelope.get("as_of")).strip() if printed else
                  list_date.isoformat()),
        "discounts": envelope.get("discounts") or [],
        "types": types,
        # At least one available unit carries a price: only such a document can
        # be a price source for its coverage group.
        "priced": bool(types),
        "stale": (today - list_date).days > config.PRICE_SQM_STALE_DAYS,
        "sort_key": (
            list_date,
            str(row.get("source_modified_time") or ""),
            _as_date(row.get("source_created_at")) or date.min,
            str(row.get("updated_at") or ""),
        ),
    }


def _served_group(candidate: dict) -> dict:
    """Render one servable list: per-type figures, price/m² and the FX figures."""
    currency_code = candidate["currency"]
    other = _other_currency(currency_code)
    group = {
        "scope": candidate["scope"],
        "currency": currency_code,
        "currency_basis": candidate["currency_basis"],
        "as_of": candidate["as_of"],
        "date_basis": candidate["date_basis"],
        "list_date": candidate["list_date"].isoformat(),
        "stale": candidate["stale"],
        "source": {
            "drive_file_id": candidate["drive_file_id"],
            "drive_name": candidate["drive_name"],
        },
        "availability_from": list(candidate.get("availability_from") or []),
        "discounts": candidate["discounts"],
        "notice": None,
        "fx_rate": None,
        "fx_as_of": None,
        "types": {},
    }
    options = [
        {**opt, "unit": unit.get("unit"), "type": unit.get("type"),
         "currency": unit.get("currency") or currency_code}
        for unit in pricing_rows(candidate.get("units"))
        if not unit.get("price_held") and not _status_is_unavailable(unit.get("status"))
        for opt in _live_options(unit, candidate["today"])
    ]
    if options:
        group["price_options"] = options
        group["source"]["document_hash"] = candidate["source_md5"]
    if candidate["stale"]:
        group["notice"] = {
            "en": PRICE_NOTICE_TEMPLATES["en"].format(as_of=candidate["as_of"]),
            "es": PRICE_NOTICE_TEMPLATES["es"].format(as_of=candidate["as_of"]),
        }
        group["fx_as_of"] = currency_mod.rate_as_of()
    for unit_type, entry in candidate["types"].items():
        min_price, max_price = entry.get("min_price"), entry.get("max_price")
        psqm_min, psqm_max = _price_sqm(
            min_price, entry.get("min_price_size_m2"),
            max_price, entry.get("max_price_size_m2"),
        )
        converted = None
        if other:
            if group["fx_rate"] is None:
                group["fx_rate"] = currency_mod.convert(1.0, currency_code, other)
                group["fx_as_of"] = group["fx_as_of"] or currency_mod.rate_as_of()
            converted = _converted_amounts(
                {"min_price": min_price, "max_price": max_price,
                 "price_sqm_min": psqm_min, "price_sqm_max": psqm_max},
                currency_code, other,
            )
        group["types"][unit_type] = {
            "currency": currency_code,
            "min_price": min_price,
            "min_price_unit": entry.get("min_price_unit"),
            "min_price_size_m2": entry.get("min_price_size_m2"),
            "max_price": max_price,
            "max_price_unit": entry.get("max_price_unit"),
            "max_price_size_m2": entry.get("max_price_size_m2"),
            "size_m2_min": entry.get("size_min_m2"),
            "size_m2_max": entry.get("size_max_m2"),
            "units_priced": entry.get("units_priced"),
            "price_sqm_min": psqm_min,
            "price_sqm_max": psqm_max,
            "converted": converted,
        }
    return group


def _size_span(groups: list[dict]) -> tuple:
    """The unit surface range the served lists' priced units state.

    A size is not a price, so taking it from every served group (rather than
    only the newest) cannot mix columns across lists: it describes the units the
    shown figures were read from.
    """
    low = high = None
    for group in groups:
        for entry in group["types"].values():
            for value in (entry.get("size_m2_min"), entry.get("size_m2_max")):
                value = _coerce_size(value)
                if value is None:
                    continue
                low = value if low is None or value < low else low
                high = value if high is None or value > high else high
    return low, high


def _development_price(groups: list[dict]) -> dict:
    """The development's own range: min/max across the served types.

    With more than one scope (two towers, two phases) the range spans every
    served type. Figures from a scope in another currency are converted into
    the newest list's currency; a scope whose rate is unavailable is named in
    ``omitted_scopes`` rather than mixed in at a guessed rate.
    """
    currency_code = groups[0]["currency"]
    other = _other_currency(currency_code)
    low = high = None
    low_size = high_size = None
    unit_types: list[str] = []
    omitted: list[str] = []
    for group in groups:
        needs_conversion = group["currency"] != currency_code
        for unit_type, entry in group["types"].items():
            amounts = [entry["min_price"], entry["max_price"]]
            if needs_conversion:
                amounts = [currency_mod.convert(a, group["currency"], currency_code)
                           if a is not None else None for a in amounts]
                if all(a is None for a in amounts):
                    scope = group["scope"] or "development"
                    if scope not in omitted:
                        omitted.append(scope)
                    continue
            for amount, size in ((amounts[0], entry["min_price_size_m2"]),
                                 (amounts[1], entry["max_price_size_m2"])):
                if amount is None:
                    continue
                if low is None or amount < low:
                    low, low_size = amount, size
                if high is None or amount > high:
                    high, high_size = amount, size
            if unit_type not in unit_types:
                unit_types.append(unit_type)
    return {
        "min_price": low,
        "max_price": high,
        "currency": currency_code,
        "size_m2_min": low_size,
        "size_m2_max": high_size,
        "types": sorted(unit_types),
        "converted": _converted_amounts(
            {"min_price": low, "max_price": high}, currency_code, other),
        "omitted_scopes": omitted,
    }


def _unit_label_key(label) -> str:
    """Match key for a printed unit label: casefolded, whitespace collapsed."""
    return re.sub(r"\s+", " ", str(label or "").strip()).casefold()


def _apply_availability_overlay(source: dict, candidates: list[dict]) -> None:
    """Mark the price source's units with newer availability evidence.

    Every candidate newer than the price source in the same coverage group — or
    covering the whole development, which speaks for every part of it — that
    lists a unit with the same printed label overrides that unit's status. The
    newest such document wins per unit, so a sold unit stays sold even when an
    older map called it available. Only the statuses are taken: the price, the
    area and the type always come from the price source's own rows, and the
    per-type figures are then recomputed from those rows.

    ``source["availability_from"]`` names the documents that moved at least one
    status; ``source["types"]`` is recomputed only when one did.
    """
    newer = [
        c for c in candidates
        if c is not source
        and not c.get("suppressed")
        and c["units"]
        and c["sort_key"] > source["sort_key"]
        and (c["scope_key"] == source["scope_key"] or c["scope_key"] == "")
    ]
    source["availability_from"] = []
    if not newer or not source["units"]:
        return
    units = [dict(unit) for unit in source["units"]]
    indexes: dict[str, list[int]] = {}
    for index, unit in enumerate(units):
        key = _unit_label_key(unit.get("unit"))
        if key:
            indexes.setdefault(key, []).append(index)
    overridden: set[int] = set()
    used: list[str] = []
    for candidate in sorted(newer, key=lambda c: c["sort_key"], reverse=True):
        changed = False
        for unit in candidate["units"]:
            key = _unit_label_key(unit.get("unit"))
            status = _unit_status(unit.get("status"))
            if not key or status is None:
                continue
            for index in indexes.get(key, ()):
                if index in overridden:
                    continue
                units[index]["status"] = status
                overridden.add(index)
                changed = True
        file_id = candidate.get("drive_file_id")
        if changed and file_id and file_id not in used:
            used.append(file_id)
    if not overridden:
        return
    source["units"] = units
    source["types"] = type_ranges_from_units(units, today=source.get("today"))
    # A price source is chosen for pricing at least one available unit; a
    # status overlay can mark every remaining one sold, and then this list no
    # longer states a price at all.
    source["priced"] = bool(source["types"])
    source["availability_from"] = used


def history_withheld(dev_slug: str, conn=None) -> bool:
    """Can an unkeyed aggregate contain a rejected reading?

    Approval history names files, and trends have independent version hashes.
    Neither can exclude a specific Drive file/version reliably. Keep these
    aggregates stored but off the wire while a suppression exists. This does
    not block a clean new version or another tower's current prices.
    """
    conn = conn or db.get_conn()
    prefix = f"{dev_slug}:"
    if conn.execute(
        """SELECT 1 FROM source_suppressions
           WHERE source=? AND substr(source_key, 1, ?)=? LIMIT 1""",
        (PRICE_READING_SUPPRESSION_SOURCE, len(prefix), prefix),
    ).fetchone():
        return True
    for currency, raw in conn.execute(
        """SELECT currency, type_ranges_json FROM price_sqm WHERE dev_slug=?
           UNION ALL
           SELECT currency, type_ranges_json FROM price_sqm_history WHERE dev_slug=?""",
        (dev_slug, dev_slug),
    ):
        envelope = decode_type_ranges(raw) or {}
        if envelope.get("status_needs_image"):
            return True
        if _currency_contradiction(envelope.get("currency_quote"),
                                   str(envelope.get("currency") or currency or "").upper()):
            return True
    return False


def _copy_reading(c: dict) -> tuple:
    # Excerpt wording and transcription order aren't inventory facts.
    units = [{k: v for k, v in u.items() if k != "quote"} for u in c["units"]]
    for unit in units:
        if unit.get("price_options"):
            unit["price_options"] = sorted(unit["price_options"],
                                           key=lambda o: json.dumps(o, sort_keys=True))
    units.sort(key=lambda u: json.dumps(u, sort_keys=True))
    return (c["scope_key"], c["currency"], c["currency_basis"],
            c["as_of"] if c["date_basis"] == "printed" else None,
            c["types"], units, c["discounts"], c["suppressed"])


def _original_drive_dates(dev_slug: str, rows: list[dict], conn) -> None:
    """Cap copy dates using generated snapshots, never their prices or overrides."""
    earliest = {}
    for row in rows:
        digest, stamp = row.get("document_md5"), row.get("source_modified_time")
        if digest and stamp:
            earliest[digest] = min(stamp, earliest.get(digest, stamp))
    if not earliest:
        return
    for digest, stamp in conn.execute(
        """SELECT json_extract(j.value,'$.md5'), min(json_extract(j.value,'$.modified_time'))
             FROM publication_drafts p, json_each(
                 CASE WHEN json_valid(p.generated_payload_json) THEN p.generated_payload_json END,
                 '$._source_manifest') j
            WHERE p.dev_slug=? AND p.target='mcp' AND j.type='object'
              AND json_extract(j.value,'$.doc_type') IN ('price_list','availability_map')
              AND json_extract(j.value,'$.publicly_shareable')=1
              AND json_extract(j.value,'$.drive_file_id') != ''
              AND json_extract(j.value,'$.modified_time') GLOB '????-??-??T??:??:??*Z'
              AND julianday(json_extract(j.value,'$.modified_time')) IS NOT NULL
            GROUP BY json_extract(j.value,'$.md5')""", (dev_slug,)):
        if digest in earliest and stamp < earliest[digest]:
            for row in rows:
                if row.get("document_md5") == digest:
                    row["source_modified_time"] = stamp


def _price_candidates(dev_slug: str, today: date, conn=None) -> list[dict]:
    rows = db.price_sqm_candidates(dev_slug, conn)
    _original_drive_dates(dev_slug, rows, conn or db.get_conn())
    candidates = [c for c in (_candidate_from_row(row, today, conn) for row in rows) if c]
    # A copy's Drive timestamps cannot resolve contradictory readings of the
    # same bytes. Keep each affected scope blocked at its own list date.
    # Native sheet timestamps, unlike MD5s, are local to one Drive ID.
    copies = {}
    for candidate in candidates:
        digest = candidate["row"].get("document_md5")
        if digest:
            copies.setdefault(digest, []).append(candidate)
    redundant = set()
    for group in copies.values():
        if len(group) < 2 or not any(c["priced"] or c["units"] for c in group):
            continue
        first = _copy_reading(group[0])
        if any(_copy_reading(c) != first for c in group[1:]):
            for c in group:
                c["suppressed"] = c["suppressed"] or "Conflicting readings of identical source bytes"
        else:
            # Keep the original evidence and its date together. A re-upload
            # cannot refresh a notice or outrank a newer inventory update.
            original = min(group, key=lambda c: (c["sort_key"], c["drive_file_id"]))
            redundant.update(c["drive_file_id"] for c in group if c is not original)
    return [c for c in candidates if c["drive_file_id"] not in redundant]


def _served_candidates(dev_slug: str, today: date,
                       conn=None) -> tuple[list[dict], list[dict], list[dict]]:
    return _resolve_candidates(_price_candidates(dev_slug, today, conn))


def _resolve_candidates(candidates: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """The servable groups of one development, newest coverage group first.

    ``(ordered, superseded, blocked)``: `ordered` holds one price source per
    coverage group — the newest list that prices at least one available unit,
    with newer availability evidence applied to its units — newest group first;
    `superseded` names the per-part lists a strictly newer whole-development
    list replaced; `blocked` names coverage groups whose newest reviewed source
    is suppressed (no fallback to older data). A group whose last priced unit a
    newer document marked sold states no current price and is left out.
    """
    # The price source of a coverage group is its newest candidate that prices
    # at least one available unit, or a reviewed-suppressed candidate (which
    # blocks the group rather than letting an older list serve in its place).
    # A status-only availability map never states a price; it is evidence about
    # the units, applied below.
    sources: dict[str, dict] = {}
    for candidate in candidates:
        if not (candidate["priced"] or candidate.get("suppressed")):
            continue
        key = candidate["scope_key"]
        current = sources.get(key)
        if current is None or candidate["sort_key"] > current["sort_key"]:
            sources[key] = candidate

    whole = sources.get("")
    superseded: list[dict] = []
    if whole:
        superseded = [
            c for key, c in sources.items()
            if key and c["sort_key"][0] < whole["sort_key"][0]
        ]
        for candidate in superseded:
            sources.pop(candidate["scope_key"], None)

    ordered = sorted(sources.values(), key=lambda c: c["sort_key"], reverse=True)
    evidence_candidates = [
        c for c in candidates if not c.get("suppressed")
    ]
    served: list[dict] = []
    blocked: list[dict] = []
    for candidate in ordered:
        if candidate.get("suppressed"):
            blocked.append({
                "scope": candidate["scope"],
                "drive_file_id": candidate["drive_file_id"],
                "drive_name": candidate["drive_name"],
                "source_md5": candidate.get("source_md5"),
                "reason": candidate["suppressed"],
            })
            continue
        _apply_availability_overlay(candidate, evidence_candidates)
        # Newer availability evidence can mark the last available unit of a
        # list sold; the list then states no current price, and the group stops
        # being served rather than serving an empty range.
        if candidate["priced"]:
            served.append(candidate)
    return served, superseded, blocked


def listing_prices(dev_slug: str, *, today: date, conn=None) -> tuple[dict, list[dict]]:
    """Resolve the headline and inventory together from one set of readings.

    When no group states a price, only status evidence can be used. Never
    fall back through a suppression to an older map of the same units. A
    whole-project map overlaps every tower, and vice versa.
    """
    candidates = _price_candidates(dev_slug, today, conn)
    served, superseded, blocked = _resolve_candidates(candidates)
    prices = _prices_from_selection(dev_slug, served, superseded, blocked)
    if served:
        return prices, served

    rejected = [c for c in candidates if c.get("suppressed")]
    for candidate in sorted(candidates, key=lambda c: c["sort_key"], reverse=True):
        if candidate.get("suppressed") or candidate["priced"] or not candidate["units"]:
            continue
        key = candidate["scope_key"]
        if any((not key or not bad["scope_key"] or key == bad["scope_key"])
               and candidate["sort_key"] <= bad["sort_key"] for bad in rejected):
            continue
        # An amount beside a reserved/sold unit is not a current asking price.
        return prices, [{**candidate, "currency": None,
                         "units": [{**u, "price": None} for u in candidate["units"]]}]
    return prices, []


def _empty_prices(dev_slug: str, blocked: list[dict] | None = None) -> dict:
    """The answer for a development with no current price list."""
    blocked = list(blocked or [])
    reason = "no current price list"
    if blocked:
        details = "; ".join(dict.fromkeys(
            str(item.get("reason") or "").strip()
            for item in blocked if str(item.get("reason") or "").strip()
        ))
        reason = (f"price reading suppressed: {details}" if details
                  else "price reading suppressed")
    return {
        "dev_slug": dev_slug,
        "price": None,
        "reason": reason,
        "blocked": blocked,
        "stale": False,
        "as_of": None,
        "currency": None,
        "fx_rate": None,
        "fx_as_of": None,
        "size_m2_min": None,
        "size_m2_max": None,
        "groups": [],
        "superseded": [],
        "availability_from": [],
    }


def current_prices(dev_slug: str, *, today: date | None = None,
                   conn=None) -> dict:
    """The price a development is served from, by plan §3.

    Candidates are the development's `price_sqm` rows whose document is still in
    the folder, has not been audited as a mismatch, is a price list or an
    availability map, and whose envelope came from the current reader (the
    repaired read). Grouped by the part of the development the document covers,
    the price source is the newest document that prices at least one available
    unit — by the printed date, else by first appearance in the folder — and a
    whole-development list supersedes the per-part lists only when it is newer
    than every one of them.

    Newer availability evidence then marks the source's units: a candidate
    printed after the price source, covering the same part or the whole
    development, overrides the status of every unit it names, newest such
    document winning per unit. The price, area and type still come from the
    price source; only the status moves, and the per-type figures are
    recomputed from the source's own rows. `availability_from` names the
    documents that moved a status.

    A figure is never taken from an older or removed list, a brochure, a stored
    range string or an earlier run; an availability map states a price only
    through its own printed unit prices, and a list is never preferred for its
    currency. With no current priced document there is no price.

    An explicitly reviewed, source-hash-bound suppression of a corrupt reading
    is reported under `blocked` and is never bypassed with an older list; with
    no other served group the reason names the suppression instead of "no
    current price list".

    Every amount stays in the currency the list printed. The same figures are
    also converted once into the counterpart currency (`converted` per type,
    `fx_rate`/`fx_as_of` per group) so a consumer never does its own FX; a
    missing rate leaves those fields null and never fails the read.

    ``conn`` reads the candidates from that connection (a read-only one for the
    catalog checks) instead of the thread-local catalog connection.
    """
    today = today or datetime.now(timezone.utc).date()
    return _prices_from_selection(dev_slug, *_served_candidates(dev_slug, today, conn))


def _prices_from_selection(dev_slug: str, ordered: list[dict], superseded: list[dict],
                           blocked: list[dict]) -> dict:
    if not ordered:
        return _empty_prices(dev_slug, blocked)

    groups = [_served_group(candidate) for candidate in ordered]
    price = _development_price(groups)
    size_min, size_max = _size_span(groups)
    availability_from: list[str] = []
    for group in groups:
        for file_id in group["availability_from"]:
            if file_id not in availability_from:
                availability_from.append(file_id)
    return {
        "dev_slug": dev_slug,
        "price": price,
        "reason": None,
        "blocked": blocked,
        "stale": any(group["stale"] for group in groups),
        "as_of": groups[0]["as_of"],
        "currency": price["currency"],
        "fx_rate": groups[0]["fx_rate"],
        "fx_as_of": groups[0]["fx_as_of"],
        "size_m2_min": size_min,
        "size_m2_max": size_max,
        "groups": groups,
        "superseded": [
            {"scope": c["scope"], "list_date": c["list_date"].isoformat(),
             "drive_file_id": c["drive_file_id"]}
            for c in superseded
        ],
        "availability_from": availability_from,
    }


def current_rows(dev_slug: str, *, today: date | None = None,
                 conn=None) -> list[dict]:
    """The stored `price_sqm` row behind each served group, newest group first.

    For consumers that need what only the row holds — the extraction `notes`,
    which carry a type's unit count (`price_history.method_for`). The served
    figures are `current_prices`' own decision; these rows are the same
    candidates, not a second one. A row also carries `group_scope` and
    `group_list_date` so a caller can name the part of the development it
    read.
    """
    today = today or datetime.now(timezone.utc).date()
    ordered, _superseded, _blocked = _served_candidates(dev_slug, today, conn)
    return [
        {**candidate["row"], "group_scope": candidate["scope"],
         "group_list_date": candidate["list_date"].isoformat()}
        for candidate in ordered
    ]


def current_columns(dev_slug: str, *, today: date | None = None,
                    conn=None) -> dict:
    """The served price in the flat per-unit-type shape older consumers read.

    `price_per_sqm` has always been a flat map of unit-type column -> one
    price/m² figure, which cannot carry two coverage groups (two towers, two
    phases) or a per-type price range. This is therefore a lossy projection of
    `current_prices`: `values` holds the newest served group's own price/m² per
    type, exactly as that list was read — never pooled with another list — and
    the full projection (every group, ranges, the converted figures and the
    dated notice) rides beside it under the same keys `current_prices` returns.

    The size range spans the served lists; it describes the units the prices
    came from and is not a price, so taking it from another served part of the
    same development is not mixing columns across lists.
    """
    today = today or datetime.now(timezone.utc).date()
    ordered, superseded, blocked = _served_candidates(dev_slug, today, conn)
    if not ordered:
        return {**_empty_prices(dev_slug, blocked), "values": {},
                "notice": None, "scope": None, "source": None,
                "date_basis": None}
    groups = [_served_group(candidate) for candidate in ordered]
    price = _development_price(groups)
    newest = groups[0]
    # The flat column has always held a price per m², while a type's stored
    # `min_price` is a whole-unit price: the column is therefore the type's one
    # per-m² figure — the midpoint of the range ends this list printed — and
    # only for the types *this* list prices. A column the newest list no longer
    # states is absent, not carried over from an earlier sheet.
    values: dict = {}
    for unit_type, entry in newest["types"].items():
        column = db.UNIT_TYPE_TO_COL.get(unit_type)
        if not column:
            continue
        low, high = entry.get("price_sqm_min"), entry.get("price_sqm_max")
        if low is None and high is None:
            continue
        if low is None:
            low = high
        if high is None:
            high = low
        values[column] = round((float(low) + float(high)) / 2, 2)
    size_min, size_max = _size_span(groups)
    return {
        "values": values,
        "currency": newest["currency"],
        "price": price,
        "reason": None,
        "blocked": blocked,
        "stale": any(group["stale"] for group in groups),
        "as_of": newest["as_of"],
        "date_basis": newest["date_basis"],
        "scope": newest["scope"],
        "groups": groups,
        "superseded": [
            {"scope": c["scope"], "list_date": c["list_date"].isoformat(),
             "drive_file_id": c["drive_file_id"]}
            for c in superseded
        ],
        "availability_from": list(newest.get("availability_from") or []),
        # The state of the list(s) this column set came from: only the newest
        # group's dated notice can describe the figures in `values`. A second
        # scope's notice is on its own group.
        "notice": newest["notice"],
        "fx_rate": newest["fx_rate"],
        "fx_as_of": newest["fx_as_of"],
        "source": newest["source"],
        "size_m2_min": size_min,
        "size_m2_max": size_max,
    }


def served_flat_row(dev_slug: str, *, today: date | None = None,
                    conn=None) -> dict | None:
    """The served price as one legacy-shaped `price_sqm` row, or None.

    For the SQL readers that still want the old flat columns (`studio` ...
    `general`, `currency`, `size_m2_min/max`, `updated_at`). Every figure is
    `current_columns`' own — the newest served list's, never pooled with
    another list or a removed one — so a reader that aggregates (an average
    price per m² per zone) sees only served, repaired figures. None when the
    development has no current priced list. `price_as_of`, `price_stale` and
    `price_notice` carry the 90-day state beside the figures.
    """
    flat = current_columns(dev_slug, today=today, conn=conn)
    if flat.get("price") is None:
        return None
    rows = current_rows(dev_slug, today=today, conn=conn)
    row = {"dev_slug": dev_slug}
    for column in db.UNIT_TYPE_TO_COL.values():
        row[column] = flat["values"].get(column)
    row.update({
        "drive_file_id": (flat.get("source") or {}).get("drive_file_id"),
        "currency": flat.get("currency"),
        "size_m2_min": flat.get("size_m2_min"),
        "size_m2_max": flat.get("size_m2_max"),
        "updated_at": rows[0].get("updated_at") if rows else None,
        "price_as_of": flat.get("as_of"),
        "price_stale": bool(flat.get("stale")),
        "price_notice": flat.get("notice"),
    })
    return row


def served_flat_rows(conn, *, today: date | None = None) -> dict[str, dict]:
    """`served_flat_row` for every development that has a stored price row."""
    slugs = [r[0] for r in conn.execute(
        "SELECT DISTINCT dev_slug FROM price_sqm ORDER BY dev_slug").fetchall()]
    out: dict[str, dict] = {}
    for slug in slugs:
        row = served_flat_row(slug, today=today, conn=conn)
        if row is not None:
            out[slug] = row
    return out


# Marker appended to notes when values are rejected (no price+size data).
NO_PRICE_SIZE_MARKER = "NO_PRICE_SIZE_DATA"

# Marker set on a result that came from the vision fallback (image-only PDF
# read directly by the vision model). Lets callers bound the attempt to one
# shot (mark vision_tried) so marker-blocked scanned PDFs aren't re-sent to
# the vision model on every run.
VISION_USED_MARKER = "VISION_USED"

# Marker set on a result whose answer never finished inside the top output
# budget (finish='length', empty or truncated JSON). The sheet was NOT read:
# no per-m² figure is stored from it and the document is left for the next run,
# never recorded as "this sheet has no price".
UNITS_TRUNCATED_MARKER = "units_truncated"


def _reject_invented_psqm(result: dict, text: str,
                          extra_doc_texts: list[str] | None = None) -> dict:
    """Drop price/sqm values the model invented (no price or size data anywhere).

    price/sqm = unit price / unit size — it is only computable when the sources
    the model actually saw contain BOTH. The LLM occasionally estimates "from
    typical market rates" when there is no price/size data; that fabricated
    data must never be stored. The doc is marked NO_PRICE_SIZE_DATA so callers
    can skip it on later runs.

    A result carrying transcribed ``units`` is already substantiated: every
    stored figure was computed from a row whose price and area were verified
    against the text, so it is returned untouched.

    text: price list text. extra_doc_texts: texts of the extra docs passed to
    Tier 2 (brochure/technical_specs/availability_map) — sizes may legitimately
    come from those.
    """
    pps = result.get("price_per_sqm") or {}
    if not _has_any_value(pps):
        return result
    if result.get("units"):
        return result
    all_text = [text or ""] + list(extra_doc_texts or [])
    has_prices = any(_text_has_price_markers(x) for x in all_text)
    has_sizes = any(_has_non_land_size_context(x) for x in all_text)
    if has_prices and has_sizes:
        return result
    missing = "prices" if not has_prices else "sizes"
    log.warning(
        f"rejecting price/sqm: no {missing} data in price list or extra docs "
        f"(prices={has_prices}, sizes={has_sizes}) — values would be invented"
    )
    result["price_per_sqm"] = {}
    result["notes"] = f"{NO_PRICE_SIZE_MARKER}: no {'prices' if not has_prices else 'sizes'} in doc"
    return result


PRICE_DATA_PROMPT = """You are a real-estate analyst. Below is a price list for "{dev_name}".

Answer exactly these questions from this document:

1) PRICE RANGE — the minimum and maximum unit price.
   Format: "11,014,764 - 40,853,686 MXN", or "from 11,014,764 MXN" if all units cost the same.
   If the document has NO unit prices, use null.

2) UNIT ROWS — transcribe EVERY unit that prints a full price, even if only
   promotional or financing-dependent. Exclude deposits and instalments as
   prices. Include the exact printed expiry in condition_quote (area_m2 null when
   no total area is printed for it; when the total area is printed once for its
   prototype or type elsewhere in the document, use that figure), and also the
   units that print a sale status with no price. A unit
   with no price (sold, reserved, or not yet priced) cannot produce a price per
   square meter; when the document states its status it is still wanted, and it
   is transcribed with price null and area_m2 only when an area is printed for
   it. A unit that HAS a price and is marked sold or reserved is still wanted:
   its status is what excludes it from the computation.
    Each row is an object with unit, type, price, area_m2, status, currency, seller,
    and price_options. price_options is a list of every printed full unit price
    for this unit, including list, promotion, financing, cash, struck/historical,
    and other alternatives. Use condition_quotes for additional exact excerpts
    when plan terms, sale limits or exclusions appear separately. Each option has amount (plain number), kind
    ("list"|"promotion"|"financing"|"cash"|"struck"|"other"), condition
    (plain-language summary or null), quote (the exact printed price quote,
    including the amount), condition_quote (the exact printed condition text or
    null), and valid_until (ISO date or null). Include conditional prices even
    when eligibility or dates limit them. A struck-through price is historical
    only and must never be treated as current.
   - unit: the unit label exactly as printed;
   - type: one of "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "villa",
     "unknown". Use the document's own unit names, plan names and stated bedroom
     counts: a unit with no separate bedroom (studio, estudio, loft, suite,
     0 recámaras) is "studio"; a bedroom count gives the n_bed type. Unit and plan
     codes count too: LO or LOFT is "studio", ST or STUDIO is "studio"; PH, PH-1, PH-2,
     PH 1 Rec + RT, Pent house and Penthouse are all "penthouse". A unit's type is only what the document prints for that
     unit: a bedroom count (a recámaras / bedrooms / BR / REC column or "2 REC"),
     "studio"/"estudio"/"loft", "penthouse"/"PH", "villa"/"house"/"townhouse"/"lot".
     NEVER decide a type from the floor or level (top floor, roof, "N4"), from the
     size or price, from the position in the building, or from a model or plan name
     that carries no bedroom count ("SMART 60", "SMART 60 MINI", "Tipo C", "Zenit",
     "Aurora", "Eclipse"): such a unit is "unknown", even when its siblings with a
     printed count are typed. When the document has a bedroom-count column, that count
     gives the n_bed type, even for a top-floor unit, unless the row itself is
     labelled penthouse/PH. When nothing printed tells
     the type, use "unknown" (the unit is still transcribed);
    - price: the single current printed full unit price as a plain number, in
      that unit's own currency. Never use a struck-through/historical amount,
      derive an amount, or choose among alternative plans. If a clearly
      advertised current offer replaces a struck-through price, use that offer.
      If there is no single advertised current price, use null and retain all
      printed amounts in price_options;
   - area_m2: the TOTAL surface of that unit in square meters — interior plus terrace
     or balcony when the document gives a total; never a lot/land area. If the document
     uses square feet/sq ft, convert using 1 sq ft = 0.092903 m². Use null when no
     total area is printed for that unit: never add interior and exterior (or any
     other columns) together yourself. Never supply an area the document does not
     print. Read footnotes and column notes: when the area column is redefined as
     something other than the unit's total area (patio, terrace, lot, exterior
     measures — for example "(M2)* = patios exteriores"), use the unit's total area
     if the document prints one, otherwise null;
   - status: "available" (disponible, libre, available), "sold" (vendido, sold),
     "reserved" (apartado, reservado, bloqueado, blocked, reserved), or null when the
     document does not say. When statuses are shown by colour and the legend that says
     what each colour means is stated in the document, apply that legend to each unit's
     colour and keep the legend's wording in notes. When a colour has no stated legend
     the status is null (never guessed).
     When statuses are shown only by colour and the colours cannot be read from the
     text, the status is null for those units and `status_needs_image` is true. A
     legend word (such as "VENDIDO") printed in the text states no unit's status by
     itself: never infer a unit's status from text that does not state it.
   - currency: the currency of THAT unit's price, as the document prints it for
     the unit's row, its price column header or its table ("MXN", "USD", "CAD",
     "EUR"; "M.N." and "pesos" are MXN, "dólares" and "US$" are USD). When the
     whole document prices in one currency, every row carries that currency.
     When the document prints prices in more than one currency (for example
     some rows marked "Mxn" in a "PRECIO USD" table) each row carries the one
     printed for it. A row in a table whose price column names a currency
     ("PRECIO USD") is in that currency, also when the row's cells are shifted
     into the next column, unless the row itself marks another one ("Mxn").
     Use "unknown" only when the row prints no currency of its own and its
     figure cannot be in the currency its table names (for example millions in
     a USD column, beside rows marked "Mxn"), or when nothing printed names a
     currency for it at all in a list that mixes currencies;
   - seller: "developer" when the row marks the unit as offered by the developer
     ("Desarrollador", "Developer", "Preventa directa"), "resale" when it marks
     the unit as a resale by an owner ("Reventa", "Resale", "Owner"), null when
     the document does not say who sells it.
   Commercial premises (local comercial, retail space, office) and parking or storage
   units are not residential units: do not transcribe them.
   Transcribe rows only: do not summarise, average, choose a typical unit, or return a
   price per square meter. If no unit prints a price and no unit prints a status, return
   an empty list.

3) UNIT SURFACE RANGE — the minimum and maximum surface area of an individual
    unit, in square meters. Prefer the total unit area when the document provides
    it. Include sold/reserved units when their area is visible. Do not use the
    development's land area or shared amenities (pool, garden, terrace, etc.).
    If the document uses square feet/sq ft, convert using 1 sq ft = 0.092903 m²
    before returning the values.
    If only one unit surface is visible, use that value for both min and max. If
   no unit surfaces are visible, use null for both.

4) PRINTED DATE — the date printed on the price list itself, as ISO
   "YYYY-MM-DD" or "YYYY-MM" when only the month and year are printed. Never
   use the file name, the Drive date, or the delivery date. If no date is
   printed on the document, use null. Also give `as_of_quote`: the exact text
   printed on the page that the date came from.

5) SCOPE — the part of the development this list covers, as printed (for
   example "Torre Luna", "Tower D", "Fase 2", "Edificio A"), or null when the
   list covers the whole development. Also give `scope_quote`: the exact text
   printed on the page that names that part.

Return ONLY JSON:
{{
  "price_range": "..." or null,
  "currency": "MXN or USD or unknown",
  "currency_quote": "exact printed text that states the currency" or null,
   "units": [
     {{"unit": "<unit label>", "type": "studio|1_bed|2_bed|3_bed|4_bed|penthouse|villa|unknown",
       "price": number or null, "area_m2": number or null,
       "status": "available|sold|reserved" or null,
       "currency": "MXN|USD|CAD|EUR|unknown", "seller": "developer|resale" or null,
       "price_options": [{{"amount": number,
         "kind": "list|promotion|financing|cash|struck|other",
         "condition": "summary" or null, "quote": "exact printed quote including amount",
         "condition_quote": "exact printed condition" or null,
         "condition_quotes": ["additional exact condition excerpts"],
         "valid_until": "YYYY-MM-DD" or null}}]}}
   ],
  "status_needs_image": true or false,
  "size_m2_min": number or null,
  "size_m2_max": number or null,
  "as_of": "YYYY-MM-DD or YYYY-MM" or null,
  "as_of_quote": "exact printed text" or null,
  "scope": "printed part/phase/tower" or null,
  "scope_quote": "exact printed text" or null,
  "discounts": [{{"description": "...", "condition": "..." or null, "quote": "exact printed text"}}],
  "notes": "one short sentence on data quality"
}}

Rules:
- NEVER invent values. If price or size data is missing, say so in notes and leave
  the field empty/null.
- Do NOT count deposits or reservation fees as unit prices. Do capture every
  printed full unit price under price_options, including conditional financing,
  cash, promotion and discount prices, with exact quote and condition text.
- Do not infer which plan is preferred or choose the highest/lowest alternative.
  Use price only when one current price is explicitly advertised as the unit's
  current price; otherwise price is null while price_options retains them.
- Struck-through prices are historical only (kind "struck"), never current.
  When an explicitly advertised current offer replaces a struck price, set price
  to that offer and retain both options. Preserve discounts in "discounts".
- Record every discount, promotion or payment-plan discount the document states
  in "discounts", each with the exact text it came from.
- Currency: "currency" is the currency of the list's prices; when units are
  priced in more than one currency, the currency of most priced units, and each
  row carries its own. Put in "currency_quote" the exact printed text that states it (for
  example "MXN", "USD", "M.N.", "pesos", "dólares", "US$", "Precio (MXN)"). A bare
  "$" states no currency. When nothing printed states it, set "currency_quote"
  to null, give the currency the prices imply for this market (whole units
  priced in the hundreds of thousands are USD; in the millions, MXN), and say
  in notes that it was inferred.
- NUMBER FORMATS: write every number in your answer as a plain number (2500000,
  4931380.5), never with separators or currency signs. In the document the thousands
  separator may be a space (2 500 000), a dot (2.500.000), a comma (2,500,000) or an
  apostrophe, and the decimal mark follows the document's own convention (a comma
  or a dot); read each figure the way that document prints it, and transcribe the
  value it prints without rounding.
- `status_needs_image`: true when the status of any priced unit cannot be read from
  the text — shown by colour you could not read, or a status word (RESERVADA,
  VENDIDO) printed in the text but not on that unit's row — so those statuses are
  null; otherwise false.

DOCUMENT TEXT:
{text}"""


SIZE_RANGE_PROMPT = """You are a real-estate analyst. Below is property inventory text for "{dev_name}".

Extract only the minimum and maximum surface area of an individual unit, in square meters.
Prefer total unit area or built/construction area. Include available, sold, and reserved units
when their area is visible. Exclude land/lote/terreno area, pools, gardens, terraces, balconies,
parking, and other shared or auxiliary areas. If only one unit area is visible, use it for both
values. If the source uses square feet/sq ft, convert using 1 sq ft = 0.092903 m².
If no individual unit area is visible, use null for both values.

Return ONLY JSON:
{{
  "size_m2_min": number or null,
  "size_m2_max": number or null
}}

NEVER infer or estimate a value that is not present in the text.

DOCUMENT TEXT:
{text}"""


def extract_price_data(dev_name: str, price_list_path: str,
                       extra_doc_paths: list[tuple[str, str]] | None = None,  # ignored
                       dev_slug: str | None = None,
                       drive_file_id: str | None = None) -> dict | None:
    """Send a price list to the LLM and ask it to transcribe:
    (1) the price range, (2) the unit rows, (3) the minimum/maximum unit
    surface range, (4) the printed date with its quote, and (5) the scope
    (tower/phase/part) with its quote.

    The model does not compute price/m². Every stored figure is the median of
    list price / total area over the transcribed available units of that type,
    after dropping any unit whose price or area is absent from the source text.
    The model's own amounts and currency are kept (plan §9: no deterministic
    table/column override); per-type min/max price/size ranges are computed from
    the substantiated units, and as_of/scope are kept only when their quote
    appears in the source text.

    Returns {"price_range", "currency", "price_per_sqm", "units",
    "type_ranges", "size_m2_min", "size_m2_max", "as_of", "as_of_quote",
    "scope", "scope_quote", "input", "notes"} or None.

    An answer that never finished inside the top output budget returns a result
    whose notes carry ``UNITS_TRUNCATED_MARKER`` and no price/m² figure: the
    sheet was not read, which callers must not record as "no price".
    """
    from pathlib import Path

    if not price_list_path or not Path(price_list_path).exists():
        return None
    text = Path(price_list_path).read_text(encoding="utf-8", errors="ignore").strip()
    if len(text) < 50:
        return None

    # One reading per document (plan §3): the model sees, and every quote and
    # number is verified against, THIS document's text only. ``extra_doc_paths``
    # (brochures, specs, maps of the same development) used to be appended to
    # the prompt and to the text quotes were checked against, so a sibling's
    # prices, areas, plans, extras and scope were credited to this file
    # (2026-12-20 hand check: buongiorno, baikal, akua-reserve, alba, aldea-om).
    # The argument is kept so callers keep working; it is ignored.
    source_text = text
    prompt = PRICE_DATA_PROMPT.format(
        dev_name=dev_name,
        text=_bounded_text(source_text),
    )
    truncation: dict = {}
    result = _call_llm_json(
        prompt,
        truncated=truncation,
        purpose="price_list",
        dev_slug=dev_slug,
        ref=drive_file_id,
    )
    if isinstance(result, dict):
        # The model transcribes; the arithmetic is ours. Its own price_per_sqm
        # (the old contract) is discarded, and unit rows whose price or area is
        # not literally in the source are dropped before they can reach a median.
        result = _apply_transcribed_units(
            result, source_text=source_text, vision=False)
    elif truncation.get("truncated"):
        log.warning("truncated price list held for %s", dev_name)
        result = {
            "price_range": None,
            "currency": None,
            "price_per_sqm": {},
            "units": [],
            "notes": f"{UNITS_TRUNCATED_MARKER}: answer truncated",
        }
    if result and _has_any_value(result.get("price_per_sqm")):
        # Safety net: only keep values computable from real price+size data
        # (the prompt already refuses to invent; this catches the edge case).
        result = _reject_invented_psqm(result, text, [])
    if result:
        # Normalization must not turn a missing or unprinted bound into a range.
        numbers = _numbers_in_text(source_text)
        if not all(_coerce_size(result.get(field)) in numbers
                   for field in ("size_m2_min", "size_m2_max")):
            result.pop("size_m2_min", None)
            result.pop("size_m2_max", None)
        normalize_size_range(result)
        result.setdefault("input", "text")
    return result


def _extract_price_sqm_with_fallback(
    dev_name: str, dev_slug: str,
    price_list_path: str,
    extra_doc_paths: list[tuple[str, str]],
    pdf_path: str | None = None,
    drive_file_id: str | None = None,
) -> dict | None:
    """Extract price data from a price list with ONE LLM call.

    The model answers the price range, transcribes the unit rows, and reports
    the unit surface range, printed date and scope. Price/m² and per-type
    ranges are computed here from those rows.

    Choose the input before the first request. An empty or ambiguous answer
    is never permission for a second transcription.
    """
    if pdf_path and Path(pdf_path).is_file() and (
            not price_list_path or not Path(price_list_path).is_file() or
            len(Path(price_list_path).read_text(encoding="utf-8", errors="ignore").strip()) < 50):
        vision_result = _tag_vision(_extract_price_data_via_vision(
            dev_name, pdf_path, dev_slug=dev_slug,
            drive_file_id=drive_file_id))
        if vision_result is not None:
            vision_result["input"] = "image"
        return vision_result
    return extract_price_data(
        dev_name, price_list_path, extra_doc_paths,
        dev_slug=dev_slug, drive_file_id=drive_file_id,
    )


def _answer_object(parsed):
    """The answer object of a vision reply: a dict, or a list holding one."""
    if isinstance(parsed, dict):
        return parsed
    if isinstance(parsed, list):
        objects = [item for item in parsed if isinstance(item, dict)]
        if len(objects) == 1:
            return objects[0]
    return None


def _tag_vision(result: dict | None) -> dict | None:
    """Tag a vision-fallback result so callers can bound it to one shot."""
    if result:
        normalize_size_range(result)
        result["notes"] = (result.get("notes") or "") + f" | {VISION_USED_MARKER}"
    return result


# ── Vision price-data fallback (image-only price lists) ────────────────────
#
# Same three questions as PRICE_DATA_PROMPT, but asked of the vision model on
# rendered PDF pages. Used only when the text layer is empty/unusable — the
# "if OCR is not possible, the LLM must do it" path for prices and sizes.

_VISION_PRICE_DATA_PROMPT = """You are a real-estate analyst. Below are rendered pages of a PRICE LIST for "{dev_name}".

Answer exactly these questions from the pages:

1) PRICE RANGE — the minimum and maximum unit price.
   Format: "11,014,764 - 40,853,686 MXN", or "from 11,014,764 MXN" if all units cost the same.
   If the pages have NO unit prices, use null.

2) UNIT ROWS — transcribe EVERY unit that prints a full price, even if only
   promotional or financing-dependent. Exclude deposits and instalments as
   prices. Include the exact printed expiry in condition_quote (area_m2 null when
   no total area is printed for it; when the total area is printed once for its
   prototype or type elsewhere in the document, use that figure), and also the
   units that print a sale status with no price. A unit
   with no price (sold, reserved, or not yet priced) cannot produce a price per
   square meter; when the pages state its status it is still wanted, and it is
   transcribed with price null and area_m2 only when an area is printed for it.
   A unit that HAS a price and is marked sold or reserved is still wanted: its
   status is what excludes it from the computation.
    Each row is an object with unit, type, price, area_m2, status, currency, seller,
    and price_options. price_options is a list of every printed full unit price
    for this unit, including list, promotion, financing, cash, struck/historical,
    and other alternatives. Use condition_quotes for additional exact excerpts
    when plan terms, sale limits or exclusions appear separately. Each option has amount (plain number), kind
    ("list"|"promotion"|"financing"|"cash"|"struck"|"other"), condition
    (plain-language summary or null), quote (the exact printed price quote,
    including the amount), condition_quote (the exact printed condition text or
    null), and valid_until (ISO date or null). Include conditional prices even
    when eligibility or dates limit them. A struck-through price is historical
    only and must never be treated as current.
   - unit: the unit label exactly as printed;
   - type: one of "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "villa",
     "unknown". Use the pages' own unit names, plan names and stated bedroom
     counts: a unit with no separate bedroom (studio, estudio, loft, suite,
     0 recámaras) is "studio"; a bedroom count gives the n_bed type. Unit and plan
     codes count too: LO or LOFT is "studio", ST or STUDIO is "studio"; PH, PH-1, PH-2,
     PH 1 Rec + RT, Pent house and Penthouse are all "penthouse". A unit's type is only what the pages prints for that
     unit: a bedroom count (a recámaras / bedrooms / BR / REC column or "2 REC"),
     "studio"/"estudio"/"loft", "penthouse"/"PH", "villa"/"house"/"townhouse"/"lot".
     NEVER decide a type from the floor or level (top floor, roof, "N4"), from the
     size or price, from the position in the building, or from a model or plan name
     that carries no bedroom count ("SMART 60", "SMART 60 MINI", "Tipo C", "Zenit",
     "Aurora", "Eclipse"): such a unit is "unknown", even when its siblings with a
     printed count are typed. When the pages has a bedroom-count column, that count
     gives the n_bed type, even for a top-floor unit, unless the row itself is
     labelled penthouse/PH. When nothing printed tells
     the type, use "unknown" (the unit is still transcribed);
    - price: the single current printed full unit price as a plain number, in
      that unit's own currency. Never use a struck-through/historical amount,
      derive an amount, or choose among alternative plans. If a clearly
      advertised current offer replaces a struck-through price, use that offer.
      If there is no single advertised current price, use null and retain all
      printed amounts in price_options;
   - area_m2: the TOTAL surface of that unit in square meters — interior plus terrace
     or balcony when the pages give a total; never a lot/land area. If the pages
     use square feet/sq ft, convert using 1 sq ft = 0.092903 m². Use null when no
     total area is printed for that unit (never add interior and exterior or any
     other columns together yourself). Never supply an area the pages do not
     print. Read footnotes and column notes: when the area column is redefined as
     something other than the unit's total area (patio, terrace, lot, exterior
     measures — for example "(M2)* = patios exteriores"), use the unit's total area
     if the pages print one, otherwise null;
   - status: "available" (disponible, libre, available), "sold" (vendido, sold),
     "reserved" (apartado, reservado, bloqueado, blocked, reserved), or null when the
     pages do not say. When statuses are shown by colour and the legend that says
     what each colour means is stated in the pages, apply that legend to each unit's
     colour and keep the legend's wording in notes. When a colour has no stated legend
     the status is null (never guessed).
     A legend word (such as "VENDIDO") printed away from a unit states no unit's
     status by itself: look at the unit's own cell or row.
   - currency: the currency of THAT unit's price, as the document prints it for
     the unit's row, its price column header or its table ("MXN", "USD", "CAD",
     "EUR"; "M.N." and "pesos" are MXN, "dólares" and "US$" are USD). When the
     whole document prices in one currency, every row carries that currency.
     When the document prints prices in more than one currency (for example
     some rows marked "Mxn" in a "PRECIO USD" table) each row carries the one
     printed for it. A row in a table whose price column names a currency
     ("PRECIO USD") is in that currency, also when the row's cells are shifted
     into the next column, unless the row itself marks another one ("Mxn").
     Use "unknown" only when the row prints no currency of its own and its
     figure cannot be in the currency its table names (for example millions in
     a USD column, beside rows marked "Mxn"), or when nothing printed names a
     currency for it at all in a list that mixes currencies;
   - seller: "developer" when the row marks the unit as offered by the developer
     ("Desarrollador", "Developer", "Preventa directa"), "resale" when it marks
     the unit as a resale by an owner ("Reventa", "Resale", "Owner"), null when
     the document does not say who sells it.
   Commercial premises (local comercial, retail space, office) and parking or storage
   units are not residential units: do not transcribe them.
   Transcribe rows only: do not summarise, average, choose a typical unit, or return a
   price per square meter. If no unit prints a price and no unit prints a status,
   return an empty list.

3) UNIT SURFACE RANGE — the minimum and maximum surface area of an individual
    unit, in square meters. Prefer total unit area when available; exclude land
    area and shared amenities. If the pages use square feet/sq ft, convert using
    1 sq ft = 0.092903 m² before returning the values. If only one unit surface
    is visible, use it for both min and max. If none is visible, use null for both.

4) PRINTED DATE — the date printed on the price list itself, as ISO
   "YYYY-MM-DD" or "YYYY-MM" when only the month and year are printed. Never
   use the file name, the Drive date, or the delivery date. If no date is
   printed on the pages, use null. Also give `as_of_quote`: the exact text
   printed on the page that the date came from.

5) SCOPE — the part of the development this list covers, as printed (for
   example "Torre Luna", "Tower D", "Fase 2", "Edificio A"), or null when the
   list covers the whole development. Also give `scope_quote`: the exact text
   printed on the page that names that part.

Return ONLY JSON:
{{
  "price_range": "..." or null,
  "currency": "MXN or USD or unknown",
  "currency_quote": "exact printed text that states the currency" or null,
   "units": [
     {{"unit": "<unit label>", "type": "studio|1_bed|2_bed|3_bed|4_bed|penthouse|villa|unknown",
       "price": number or null, "area_m2": number or null,
       "status": "available|sold|reserved" or null,
       "currency": "MXN|USD|CAD|EUR|unknown", "seller": "developer|resale" or null,
       "price_options": [{{"amount": number,
         "kind": "list|promotion|financing|cash|struck|other",
         "condition": "summary" or null, "quote": "exact printed quote including amount",
         "condition_quote": "exact printed condition" or null,
         "condition_quotes": ["additional exact condition excerpts"],
         "valid_until": "YYYY-MM-DD" or null}}]}}
   ],
  "status_needs_image": true or false,
  "size_m2_min": number or null,
  "size_m2_max": number or null,
  "as_of": "YYYY-MM-DD or YYYY-MM" or null,
  "as_of_quote": "exact printed text" or null,
  "scope": "printed part/phase/tower" or null,
  "scope_quote": "exact printed text" or null,
  "discounts": [{{"description": "...", "condition": "..." or null, "quote": "exact printed text"}}],
  "notes": "one short sentence on data quality"
}}

Rules:
- NEVER invent values. If price or size data is missing, say so in notes and leave
  the field empty/null.
- Do NOT count deposits or reservation fees as unit prices. Do capture every
  printed full unit price under price_options, including conditional financing,
  cash, promotion and discount prices, with exact quote and condition text.
- Do not infer which plan is preferred or choose the highest/lowest alternative.
  Use price only when one current price is explicitly advertised as the unit's
  current price; otherwise price is null while price_options retains them.
- Struck-through prices are historical only (kind "struck"), never current.
  When an explicitly advertised current offer replaces a struck price, set price
  to that offer and retain both options. Preserve discounts in "discounts".
- Record every discount, promotion or payment-plan discount the document states
  in "discounts", each with the exact text it came from.
- Currency: "currency" is the currency of the list's prices; when units are
  priced in more than one currency, the currency of most priced units, and each
  row carries its own. Put in "currency_quote" the exact printed text that states it (for
  example "MXN", "USD", "M.N.", "pesos", "dólares", "US$", "Precio (MXN)"). A bare
  "$" states no currency. When nothing printed states it, set "currency_quote"
  to null, give the currency the prices imply for this market (whole units
  priced in the hundreds of thousands are USD; in the millions, MXN), and say
  in notes that it was inferred.
- NUMBER FORMATS: write every number in your answer as a plain number (2500000,
  4931380.5), never with separators or currency signs. In the document the thousands
  separator may be a space (2 500 000), a dot (2.500.000), a comma (2,500,000) or an
  apostrophe, and the decimal mark follows the document's own convention (a comma
  or a dot); read each figure the way that document prints it, and transcribe the
  value it prints without rounding.
- `status_needs_image`: true only when unit statuses are shown by colour that you
  could not read from the pages, so the statuses of those units are null; otherwise false.
"""


def _vision_price_pages_parsed(dev_name: str, pages: list[Path], *,
                               dev_slug: str | None = None,
                               drive_file_id: str | None = None) -> dict | None:
    """Ask the vision model the price questions about one batch of pages."""
    prompt = _VISION_PRICE_DATA_PROMPT.format(dev_name=dev_name)
    parts: list[dict] = [{"type": "text", "text": prompt}]
    for p in pages:
        try:
            url = image_data_url.data_url_for_path(p)
        except Exception:
            continue
        parts.append({"type": "image_url", "image_url": {"url": url}})
    if len(parts) <= 1:
        return None

    return _price_vision_answer(parts, dev_slug, drive_file_id)


def _price_vision_answer(parts, dev_slug, drive_file_id):
    parsed = _answer_object(extract_info._vision_answer(
        parts, purpose="price_list", dev_slug=dev_slug, ref=drive_file_id, timeout=600))
    if parsed is None:
        raise extractor.ProviderUnavailable("no usable vision answer")
    return parsed


def _present_text(value) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().casefold() not in ("", "unknown", "none", "null")


def _unit_row_dedupe_key(unit: dict) -> tuple:
    """Identity of a transcribed row for cross-batch deduplication."""
    label = str(unit.get("unit") or "").strip().casefold()
    unit_type = _canonical_unit_type(unit.get("type"))
    if unit_type is None:
        unit_type = str(unit.get("type") or "").strip().casefold()
    price = _unit_price(unit.get("price"))
    area = _unit_area(unit.get("area_m2"))
    return (
        label,
        unit_type,
        price if price is not None else repr(unit.get("price")),
        area if area is not None else repr(unit.get("area_m2")),
    )


def _merge_vision_price_batches(parsed_batches: list[dict]) -> dict:
    """Merge per-batch vision answers into one result.

    Units are concatenated with identical [unit, type, price, area] rows
    deduplicated; as_of/scope/currency/discounts come from the first batch that
    has them; notes are joined.
    """
    merged: dict = {
        "price_range": None,
        "currency": None,
        "units": [],
        "size_m2_min": None,
        "size_m2_max": None,
        "as_of": None,
        "as_of_quote": None,
        "scope": None,
        "scope_quote": None,
        "discounts": [],
        "notes": "",
    }
    seen_extras: set[str] = set()
    seen_units: dict[tuple, dict] = {}
    taken: set[str] = set()
    notes: list[str] = []
    size_mins: list[float] = []
    size_maxs: list[float] = []
    for parsed in parsed_batches:
        if not isinstance(parsed, dict):
            continue
        if parsed.get("status_needs_image") in (True, "true", "True"):
            merged["status_needs_image"] = True
        for unit in normalize_unit_rows(parsed.get("units")):
            key = _unit_row_dedupe_key(unit)
            if key in seen_units:
                prior = seen_units[key]
                if unit.get("price_options") or prior.get("price_options"):
                    if (not key[0] or any(unit.get(k) != prior.get(k)
                                          for k in ("currency", "seller", "status"))):
                        merged["status_needs_image"] = True
                        continue
                    options = list(prior.get("price_options") or [])
                    for option in unit.get("price_options") or []:
                        if option not in options:
                            options.append(option)
                    prior["price_options"] = options
                continue
            seen_units[key] = dict(unit)
            merged["units"].append(seen_units[key])
        if "price_range" not in taken and _present_text(parsed.get("price_range")):
            merged["price_range"] = parsed["price_range"]
            taken.add("price_range")
        if "currency" not in taken and _present_text(parsed.get("currency")):
            merged["currency"] = parsed["currency"]
            merged["currency_quote"] = parsed.get("currency_quote")
            taken.add("currency")
        if "as_of" not in taken and _present_text(parsed.get("as_of")):
            merged["as_of"] = parsed["as_of"]
            merged["as_of_quote"] = parsed.get("as_of_quote")
            taken.add("as_of")
        if "scope" not in taken and _present_text(parsed.get("scope")):
            merged["scope"] = parsed["scope"]
            merged["scope_quote"] = parsed.get("scope_quote")
            taken.add("scope")
        for extra_key in ("unit_details", "payment_plans", "other_costs"):
            extra = parsed.get(extra_key)
            if not isinstance(extra, list):
                continue
            for item in extra:
                marker = extra_key + json.dumps(item, sort_keys=True, default=str)
                if marker in seen_extras:
                    continue
                seen_extras.add(marker)
                merged.setdefault(extra_key, []).append(item)
        discounts = parsed.get("discounts")
        if ("discounts" not in taken and isinstance(discounts, list)
                and discounts):
            merged["discounts"] = discounts
            taken.add("discounts")
        size_min = _coerce_size(parsed.get("size_m2_min"))
        size_max = _coerce_size(parsed.get("size_m2_max"))
        if size_min is not None:
            size_mins.append(size_min)
        if size_max is not None:
            size_maxs.append(size_max)
        note = parsed.get("notes")
        if isinstance(note, str) and note.strip():
            notes.append(note.strip())
    if size_mins:
        merged["size_m2_min"] = min(size_mins)
    if size_maxs:
        merged["size_m2_max"] = max(size_maxs)
    merged["notes"] = " | ".join(notes)
    return merged


def _extract_price_data_batches_raw(
        dev_name: str, pdf: Path, *, all_pages: bool = False,
        dev_slug: str | None = None,
        drive_file_id: str | None = None) -> dict | None:
    """Raw (not yet applied) vision answer for a PDF's rendered pages."""
    max_pages = 20 if all_pages else 3
    pages = extractor.render_pdf_pages(pdf, max_pages=max_pages, dpi=150)
    if not pages:
        return None
    pages = pages[:max_pages]
    if not all_pages:
        return _vision_price_pages_parsed(
            dev_name, pages, dev_slug=dev_slug, drive_file_id=drive_file_id)
    parsed_batches: list[dict] = []
    for start in range(0, len(pages), 4):
        parsed = _vision_price_pages_parsed(
            dev_name, pages[start:start + 4], dev_slug=dev_slug,
            drive_file_id=drive_file_id)
        if isinstance(parsed, dict):
            parsed_batches.append(parsed)
    if not parsed_batches:
        return None
    return _merge_vision_price_batches(parsed_batches)


def _extract_price_data_via_vision(dev_name: str, pdf_path: str,
                                   dev_slug: str | None = None,
                                   drive_file_id: str | None = None,
                                   all_pages: bool = False) -> dict | None:
    """Price extraction via the vision model directly on rendered pages.

    Fallback for image-only price lists (no usable text layer): render up to
    a few pages and ask the vision model the same questions (price_range +
    unit rows + unit surface range + printed date + scope). Price/m² is
    computed here from the transcribed rows, with no text to check them
    against. Returns the same schema as extract_price_data with input
    ``"image"``, or None.

    With ``all_pages=True`` every page is rendered (capped at 20) and sent in
    batches of up to 4 pages per model call; the batch answers are merged
    before the transcribed rows are applied.

    If the "PDF" is actually an image (a price list shared as .png/.jpg/.webp),
    there's nothing to render — send the image directly to the vision model.
    """
    if not config.VISION_API_KEY:
        log.warning("VISION_API_KEY not set — skipping vision price fallback")
        return None
    pdf = Path(pdf_path)
    if not pdf.exists():
        return None

    # A price list shared as a single image: send it directly (no pdftoppm).
    if pdf.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        return _extract_price_data_from_image(
            dev_name, pdf, dev_slug=dev_slug, drive_file_id=drive_file_id)

    parsed = _extract_price_data_batches_raw(
        dev_name, pdf, all_pages=all_pages, dev_slug=dev_slug,
        drive_file_id=drive_file_id)
    if parsed is None:
        return None
    return _apply_transcribed_units(parsed, source_text=None, vision=True)


def extract_price_data_image_checked(
        dev_name: str, pdf_path: str, *,
        source_text: str | None = None,
        dev_slug: str | None = None,
        drive_file_id: str | None = None) -> dict | None:
    """Read every page image (capped at 20), then check against layout text.

    Evaluation mode: the vision reader transcribes all pages in batches of up
    to 4. When ``source_text`` (the PDF's layout text) is non-empty, unit rows
    whose price or area is absent from the text are dropped with
    ``_units_substantiated_by_text`` and the as_of/scope quotes are validated
    against it before ``_apply_transcribed_units`` computes the stored figures.
    ``input`` is ``"image_checked"`` when text was checked, else ``"image"``.
    """
    if not config.VISION_API_KEY:
        log.warning("VISION_API_KEY not set — skipping vision price fallback")
        return None
    pdf = Path(pdf_path)
    if not pdf.exists():
        return None
    if pdf.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        parsed = _vision_price_image_parsed(
            dev_name, pdf, dev_slug=dev_slug, drive_file_id=drive_file_id)
    else:
        parsed = _extract_price_data_batches_raw(
            dev_name, pdf, all_pages=True, dev_slug=dev_slug,
            drive_file_id=drive_file_id)
    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        return _apply_transcribed_units(
            parsed, source_text=(source_text or None), vision=True)
    text = (source_text or "").strip()
    read_units = normalize_unit_rows(parsed.get("units"))
    checked_units = (_units_substantiated_by_text(read_units, source_text)
                     if text else [])
    if text and read_units and not checked_units:
        # The text layer carries none of the figures the image shows (the
        # price table is a picture inside the PDF): there is nothing to check
        # against, so this is an unchecked image read, like an image file.
        text = ""
        note = "text layer holds none of the prices; image read unchecked"
        parsed["notes"] = " | ".join(
            part for part in ((parsed.get("notes") or "").strip(), note) if part)
    if text:
        parsed["units"] = checked_units
        parsed = _substantiate_as_of(parsed, source_text)
        parsed = _substantiate_scope(parsed, source_text)
        result = _apply_transcribed_units(
            parsed, source_text=source_text, vision=True)
        if isinstance(result, dict):
            result["input"] = "image_checked"
        return result
    result = _apply_transcribed_units(parsed, source_text=None, vision=True)
    if isinstance(result, dict):
        result["input"] = "image"
    return result


def _vision_price_image_parsed(dev_name: str, image_path: Path, *,
                               dev_slug: str | None = None,
                               drive_file_id: str | None = None) -> dict | None:
    """Raw (not yet applied) vision answer for a single image file."""
    if not image_path.exists():
        return None
    try:
        url = image_data_url.data_url_for_path(image_path)
    except Exception:
        return None

    prompt = _VISION_PRICE_DATA_PROMPT.format(dev_name=dev_name)
    parts: list[dict] = [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": url}},
    ]

    return _price_vision_answer(parts, dev_slug, drive_file_id)


def _extract_price_data_from_image(dev_name: str, image_path: Path,
                                   dev_slug: str | None = None,
                                   drive_file_id: str | None = None) -> dict | None:
    """Price extraction from a SINGLE image (price list as .png/.jpg/.webp).

    Some developments share their price list as a single image rather than a
    PDF. There's nothing to render with pdftoppm — send the image directly to
    the vision model and ask the same questions (price_range + unit rows +
    unit surface range + printed date + scope). Price/m² is computed here from
    the transcribed rows.
    """
    parsed = _vision_price_image_parsed(
        dev_name, image_path, dev_slug=dev_slug, drive_file_id=drive_file_id)
    if parsed is None:
        return None
    return _apply_transcribed_units(parsed, source_text=None, vision=True)


PRICE_TEXT_MAX_CHARS = 120000


def _compact_layout(text: str) -> str:
    """Shrink layout text without losing its columns.

    `pdftotext -layout` pads columns with long runs of spaces. Two spaces still
    separate the columns, so longer runs are cut to two, line ends trimmed and
    blank lines dropped. A 70,000-character list typically halves.
    """
    lines = []
    for line in (text or "").splitlines():
        line = re.sub(r" {3,}", "  ", line.rstrip())
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


def _bounded_text(text: str, max_chars: int = PRICE_TEXT_MAX_CHARS) -> str:
    """Return the whole price list, compacted, for the reader.

    The reader transcribes every priced unit and per-type min/max is computed
    from those rows, so it must see the whole list. The old 6,000-character
    stratified sample (from when the prompt asked for a few representative
    units) hid most units of any long list. Only a list still longer than
    ``max_chars`` after compaction falls back to the stratified sample.
    """
    text = _compact_layout(text)
    if len(text) <= max_chars:
        return text

    # Split into N evenly-spaced chunks and take a window from each.
    n_chunks = 4
    chunk_size = len(text) // n_chunks
    parts = []
    for i in range(n_chunks):
        start = i * chunk_size
        end = (i + 1) * chunk_size if i < n_chunks - 1 else len(text)
        # Take a window from the middle of each chunk (avoids cutting a row).
        window = text[start:end]
        parts.append(window[:max_chars // n_chunks])

    joined = "\n\n".join(parts)
    return joined[:max_chars]


def _call_llm_json(prompt: str, *, truncated: dict | None = None,
                   purpose: str | None = None,
                   dev_slug: str | None = None,
                   ref: str | None = None) -> dict | None:
    """Provider fallback belongs to the chain; never restart it on empty output."""
    content, finish = extractor.chat_completion(
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"}, timeout=600,
        purpose=purpose, dev_slug=dev_slug, ref=ref,
    )
    if finish == "length":
        if truncated is not None:
            truncated["truncated"] = True
        return None
    if not content:
        raise extractor.ProviderUnavailable("no price reader answer")
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise extractor.ProviderUnavailable("invalid price reader answer") from exc
    if not isinstance(result, dict) or not result:
        raise extractor.ProviderUnavailable("empty price reader answer")
    return result


# ── Markdown table parser (Tier 3a) ──────────────────────────────────────────
#
# When Zerox OCR successfully transcribes a price list as markdown tables
# (columns preserved), we can extract price/m² pairs deterministically
# without any LLM call. This is now the PRIMARY fallback since we force OCR
# on all price_list PDFs.

# Column header keywords that identify a size/m² column (Spanish + English).
_M2_COL_KEYWORDS = re.compile(
    r"(construccion|construcción|construction|m2|m²|mt2|mts2|superficie|"
    r"built|sup\b|tamaño|tamano|size|sqm|sq2|sq\.?\s*ft|sqft|ft[2²]|"
    r"sq\.?\s*m|square\s*(?:feet|foot|meters|metres)|metros|mts"
    r"|square|lote|lot|terreno|area|interior)",
    re.I,
)
_SURFACE_UNIT_KEYWORDS = re.compile(
    r"(?:m2|m²|mt2|mts2|sqm|sq2|sq\.?\s*m|sq\.?\s*ft|sqft|ft[2²]|"
    r"square\s*(?:feet|foot|meters|metres)|metros|mts)",
    re.I,
)
_SURFACE_SQFT_KEYWORDS = re.compile(
    r"(?:sq\.?\s*ft|sqft|ft[2²]|square\s*(?:feet|foot)|pies?\s*cuadrados?)",
    re.I,
)
# Column header keywords that identify a price column.
_PRICE_COL_KEYWORDS = re.compile(
    r"(precio|price|venta|costo|cost|valor|value|amount|importe|"
    r"list\s*price|precio\s*lista|pesos|d[oó]lares|dollars|euros|"
    r"usd|mxn|cad|eur|mn|[$€£¥])",
    re.I,
)
_PRICE_WORD_KEYWORDS = re.compile(
    r"(precio|price|venta|costo|cost|valor|value|amount|importe|"
    r"list\s*price|precio\s*lista)",
    re.I,
)
_PRICE_CURRENCY_KEYWORDS = re.compile(
    r"(?:pesos|d[oó]lares|dollars|euros|usd|mxn|cad|eur|mn|[$€£¥])",
    re.I,
)
_AGGREGATE_ROW_MARKERS = re.compile(
    r"\b(?:total(?:es)?|sub[- ]?total(?:es)?|grand\s+total|"
    r"summary|resumen|promedio|average|avg)\b",
    re.I,
)
_SURFACE_NUMBER = re.compile(r"(?<![A-Za-z])\d[\d.,]*")
_SIZE_WITH_UNIT = re.compile(
    r"\d[\d.,]*\s*(?:m2|m²|mt2|mts2|sqm|sq2|sq\.?\s*m|sq\.?\s*ft|sqft|ft[2²]|"
    r"square\s*(?:feet|foot|meters|metres)|metros|mts)",
    re.I,
)
_EXPLICIT_TOTAL_LABEL = re.compile(
    r"\b(?:total(?:es|s)?|total\s+area|superficie\s+total|"
    r"construction|construccion|construcción|built)\b",
    re.I,
)
_EXPLICIT_UNIT_LABEL = re.compile(
    r"\b(?:unit|apartment|condo|suite|studio|villa|penthouse|"
    r"interior|inside|surface|superficie|area|área|modelo|model|unidad|"
    r"departamento|rec[aá]mara|bedroom)\b",
    re.I,
)
_EXPLICIT_EXCLUDED_LABEL = re.compile(
    r"\b(?:land|lote|lot|terreno|ground|terrace|terraza|balc[oó]n|"
    r"balcony|pool|piscina|garden|jard[ií]n|parking|estacionamiento|"
    r"amenit(?:y|ies)|common|shared|roof\s+garden|exterior|outdoor|"
    r"rooftop|roof|airport|aeropuerto|pista|runway|highway|carretera|"
    r"distance|distancia|minutes|minutos|kilomet(?:er|ro)s?)\b",
    re.I,
)
_EXPLICIT_AUX_ABBREVIATION = re.compile(
    r"(?<![A-Za-z])(?:t|terr|ext)\.(?![A-Za-z])", re.I,
)
_EXPLICIT_TRAVEL_LABEL = re.compile(
    r"\b(?:airport|aeropuerto|pista|runway|highway|carretera|"
    r"distance|distancia|minutes|minutos|kilomet(?:er|ro)s?)\b", re.I,
)


def _split_table_row(row: str) -> list[str]:
    """Split a markdown table row into cell values.

    Handles leading/trailing pipes and trims whitespace.
    """
    s = row.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _find_price_column(headers: list[str]) -> int | None:
    """Return the index of the column most likely containing prices.

    Checks header keywords and `$` signs, then falls back to scanning for `$`
    or numeric patterns in header text.
    """
    best_idx = None
    best_score = 0
    for idx, h in enumerate(headers):
        lower = h.lower()
        has_price_word = bool(_PRICE_WORD_KEYWORDS.search(lower))
        has_currency = bool(_PRICE_CURRENCY_KEYWORDS.search(lower))
        has_total = bool(re.search(r"\btotal(?:es)?\b", lower))
        has_per_area = bool(re.search(
            r"(?:/|per|por)\s*m[²2]?|\bm[²2]\b", lower,
        ))
        if not _PRICE_COL_KEYWORDS.search(h) and not (has_total and has_currency):
            continue
        if has_price_word:
            score = 5
        elif has_total and has_currency:
            score = 4
        elif has_currency:
            score = 3
        else:
            score = 1
        # Prefer a total unit price over a price-per-area column when both are
        # present. This also prevents "M2 TOTAL" from being mistaken for price.
        if has_per_area:
            score -= 2
        elif has_total:
            score += 1
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _find_price_column_from_rows(headers: list[str], lines: list[str],
                                  start: int) -> int | None:
    """Find a price column from row values when the header is unlabeled."""
    scores = [0] * len(headers)
    for line in lines[start:]:
        row = line.strip()
        if not row.startswith("|") or re.match(r"^\|[\s:|-]+\|$", row):
            break
        cells = _split_table_row(row)
        for idx, cell in enumerate(cells[:len(headers)]):
            if re.search(
                    r"[$€£¥]|\b(?:mxn|usd|cad|eur|mn|pesos|d[oó]lares|"
                    r"dollars|euros)\b", cell, re.I):
                scores[idx] += 3
            elif _parse_price_cell(cell) is not None:
                scores[idx] += 1
    if not scores:
        return None
    best_idx = max(range(len(scores)), key=scores.__getitem__)
    return best_idx if scores[best_idx] >= 3 else None


def _markdown_table_header(lines: list[str], index: int) -> tuple[list[str], int, int, int] | None:
    """Find a price-table header and its first data row.

    Some OCR exporters preserve a grouped heading row before the real header:

    ``| ONE BEDROOM | ... |``
    ``| :--- | ... |``
    ``| # Depto | ... | Precio lista |``

    The old parser treated the grouped heading as the header and skipped the
    real table.  Accept both the ordinary ``header -> separator -> data``
    shape and this grouped ``heading -> separator -> header -> data`` shape.
    """
    if index >= len(lines) or not lines[index].strip().startswith("|"):
        return None

    candidates: list[tuple[int, int]] = [(index, index + 2)]
    if (index + 2 < len(lines)
            and re.match(r"^\|[\s:|-]+\|$", lines[index + 1].strip())):
        candidates.append((index + 2, index + 3))

    for header_index, data_start in candidates:
        if header_index >= len(lines):
            continue
        header_line = lines[header_index].strip()
        if not header_line.startswith("|"):
            continue
        if header_index + 1 >= len(lines):
            continue
        if header_index != index + 2 and not re.match(
                r"^\|[\s:|-]+\|$", lines[header_index + 1].strip()):
            continue
        headers = _split_table_row(header_line)
        if len(headers) < 2:
            continue
        m2_col = _find_surface_column(headers)
        price_col = _find_price_column(headers)
        if price_col is None:
            price_col = _find_price_column_from_rows(headers, lines, data_start)
        if m2_col is not None and price_col is not None:
            return headers, m2_col, price_col, data_start
    return None


def _parse_price_cell(s: str, is_european: bool = False) -> float | None:
    """Parse a number from a table cell, handling currency formats.

    Handles:
      - US: 7,276,933.78  /  $7,276,933.78  /  $ 7,276,933.78
      - EUR: 7.276.933,78  /  € 7.276.933,78
      - EUR: 653,15 / 278.000 (with is_european=True)
      - Plain: 7276933.78
      - With text: "$ 7,276,933.78 MXN"
    """
    s = s.strip()
    if not s:
        return None
    # Strip markdown bold/italic markers.
    s = re.sub(r"\*+", "", s).strip()
    # Remove common currency symbols and labels.
    s = re.sub(r"[$€£¥]|MXN|USD|CAD|EUR|MX|US|pesos|dolares", "", s, flags=re.I).strip()
    if not s:
        return None

    try:
        if is_european:
            # European format: dots are thousands, comma is decimal.
            # Strip all dots (thousands), replace comma with dot.
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            parts_after_comma = s.rsplit(",", 1)[1] if "," in s else ""
            # European: last comma part is exactly 2 digits (decimal)
            # or dots are present before the comma
            if (re.match(r"^\d{2}$", parts_after_comma) and "." not in s):
                # European format: "653,15" or "1.653,15"
                s = s.replace(".", "").replace(",", ".")
            elif s.rfind(",") > s.rfind(".") and "." in s:
                # European with dots: "7.276.933,78"
                s = s.replace(".", "").replace(",", ".")
            else:
                # US format: commas are thousands "7,276,933.78"
                s = s.replace(",", "")
        return float(s)
    except (ValueError, TypeError):
        pass
    return None


def _find_surface_column(headers: list[str]) -> int | None:
    """Return the column most likely to contain total unit surface."""
    price_col = _find_price_column(headers)
    best_idx = None
    best_score = 0
    for idx, header in enumerate(headers):
        if idx == price_col:
            continue
        if not _M2_COL_KEYWORDS.search(header):
            continue
        lower = header.lower()
        has_explicit_unit = bool(_SURFACE_UNIT_KEYWORDS.search(lower))
        has_strong_surface_semantics = bool(re.search(
            r"\b(construccion|construcción|construction|built|superficie)\b",
            lower,
        ))
        if not (has_explicit_unit or has_strong_surface_semantics):
            continue
        if re.search(r"\b(land|lote|lot|terreno|ground)\b", lower):
            continue
        if re.search(
                r"\b(terrace|terraza|balc[oó]n|pool|piscina|garden|jard[ií]n|"
                r"parking|estacionamiento|amenit(?:y|ies)|common|shared)\b",
                lower,
        ):
            continue
        if re.search(r"\b(total(?:es)?|constru|superficie|built)\b", lower):
            score = 4
        elif re.search(r"m[2²]|sqm|sq\.?\s*ft|sqft", lower):
            score = 3
        else:
            score = 2
        if re.search(r"\b(interior)\b", lower):
            score -= 1
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _parse_surface_cell(cell: str, header: str,
                        is_european: bool = False) -> float | None:
    """Parse an m² or square-foot value and normalize it to m²."""
    raw_cell = cell or ""
    number_matches = list(_SURFACE_NUMBER.finditer(raw_cell))
    if not number_matches:
        return None

    # When OCR includes both a count and a parenthesized area, or both m² and
    # ft², use the number immediately before the first m² unit. Otherwise use
    # the number immediately before the first explicit unit, or the only/last
    # numeric token in a unit-less cell.
    chosen = None
    unit_matches = list(_SURFACE_UNIT_KEYWORDS.finditer(raw_cell))
    for unit_match in unit_matches:
        if _SURFACE_SQFT_KEYWORDS.search(unit_match.group()):
            if any(not _SURFACE_SQFT_KEYWORDS.search(m.group())
                   for m in unit_matches[unit_matches.index(unit_match) + 1:]):
                continue
        prior = [m for m in number_matches if m.start() < unit_match.start()]
        if prior:
            chosen = prior[-1].group()
            break
    if chosen is None:
        chosen = number_matches[-1].group()

    token = chosen
    try:
        if "," in token and "." in token:
            if token.rfind(",") > token.rfind("."):
                # European decimal comma: 1.234,56
                token = token.replace(".", "").replace(",", ".")
            else:
                # US thousands comma: 1,234.56
                token = token.replace(",", "")
        elif "," in token:
            parts = token.split(",")
            if len(parts) == 2 and len(parts[1]) in (1, 2):
                # Common Spanish/French area decimal: 141,3 / 82,10.
                token = token.replace(",", ".")
            else:
                token = token.replace(",", "")
        elif "." in token and token.count(".") > 1:
            token = token.replace(".", "")
        value = float(token)
    except (TypeError, ValueError):
        return None
    if value is None:
        return None
    if _SURFACE_SQFT_KEYWORDS.search(f"{header} {cell}"):
        value *= 0.092903
    return value


_NUMBER_TOKEN = re.compile(r"\d[\d.,]*")


# A number printed with space, thin-space or apostrophe thousands separators:
# `2 500 000`, `2'500'000`, `1 234 567.89`.
_SPACED_NUMBER = re.compile(
    r"(?<![\d.,])\d{1,3}(?:[ \u00a0\u202f\u2009'´’]\d{3})+(?:[.,]\d{1,3})?(?![\d])")
# `$ 4, 990, 000.00`: commas followed by a space.
_COMMA_SPACED_NUMBER = re.compile(
    r"(?<![\d.,])\d{1,3}(?:,[ \u00a0]\d{3})+(?:\.\d{1,3})?(?![\d])")
_GROUPED_DIGITS = re.compile(r"^\d{1,3}(?:[.,]\d{3})+$")


def _token_values(token: str) -> list[float]:
    """Every value one printed number token can mean (verification only).

    The same amount is printed `2,500,000`, `2.500.000`, `2 500 000` or the
    mixed `4,931.380`; the decimal convention differs between documents. All
    readings are returned so a transcribed number is matched to the source
    however the source spells it. A reading only widens what counts as "printed
    in the document"; it never supplies a value.
    """
    values: list[float] = []
    compact = re.sub(r"[\s\u00a0\u202f\u2009'´’]", "", token)
    for parsed in (_parse_price_cell(compact), _parse_surface_cell(compact, "")):
        if parsed is not None:
            values.append(parsed)
    if _GROUPED_DIGITS.match(compact):
        # Every separator groups thousands, whichever character it is.
        values.append(float(re.sub(r"[.,]", "", compact)))
    return values


def _numbers_in_text(text: str) -> list[float]:
    """Every number a document states, in the spellings documents use."""
    numbers: list[float] = []
    for match in _NUMBER_TOKEN.finditer(text or ""):
        numbers.extend(_token_values(match.group()))
    for pattern in (_SPACED_NUMBER, _COMMA_SPACED_NUMBER):
        for match in pattern.finditer(text or ""):
            numbers.extend(_token_values(match.group()))
    return numbers


def _number_appears_in_text(value: float, numbers: list[float]) -> bool:
    tolerance = max(0.01, abs(value) * 1e-6)
    return any(abs(number - value) <= tolerance for number in numbers)


def _unit_status(value) -> str | None:
    """Read a transcribed sale status, or None when the row states none."""
    if not isinstance(value, str):
        return None
    status = value.strip()
    return status or None


_OPTION_NUMBER = re.compile(
    rf"{_COMMA_SPACED_NUMBER.pattern}|{_SPACED_NUMBER.pattern}|\d+(?:[.,]\d+)*")


def _option_amount_matches(amount, quote, text):
    # A suffix like 599,000 is not evidence for a second price in $2´599,000.
    quote = _normalize_whitespace(quote)
    source = text if text is not None else quote
    start = source.find(quote)
    while start >= 0:
        end = start + len(quote)
        left = start
        while left and (source[left - 1].isdigit() or source[left - 1] in " .,´’'"):
            left -= 1
        for match in _OPTION_NUMBER.finditer(source, left):
            if match.start() >= end:
                break
            if (match.start() >= start and match.end() <= end
                    and amount in _token_values(match.group())):
                return True
        start = source.find(quote, start + 1)
    return False


def _checked_options(unit, text):
    """Bind each full amount and its terms to the reader's own excerpts."""
    if "price_options" not in unit:
        return unit
    options = []
    raw = unit["price_options"]
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in (
                "list", "promotion", "financing", "cash", "struck", "other"):
            continue
        amount = _positive_number(item.get("amount"))
        quote = _quote_text(item.get("quote"))
        terms = _quote_text(item.get("condition_quote"))
        extra = item.get("condition_quotes") or []
        if not isinstance(extra, list) or any(not _quote_text(q) for q in extra):
            continue
        excerpts = [q for q in (quote, terms, *extra) if q]
        until = item.get("valid_until")
        if not amount or not quote or not _option_amount_matches(amount, quote, text):
            continue
        if (item.get("condition") or item["kind"] in ("financing", "cash")) and not (terms or extra):
            continue
        if text is not None and any(_normalize_whitespace(q) not in text
                                    for q in excerpts):
            continue
        if until is not None:
            expiry = _as_date(until)
            if not expiry or expiry.isoformat() != until:
                continue
            forms = (expiry.strftime(fmt) for fmt in
                     ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"))
            if not any(form in q for form in forms for q in excerpts):
                continue
        options.append({"amount": amount, "kind": item["kind"], "quote": quote,
                        "condition_quote": terms, "condition_quotes": extra, "valid_until": until,
                        "condition": _quote_text(item.get("condition"))})
    row = {**unit, "price_options": options}
    live = _live_options(row, datetime.now(timezone.utc).date())
    if _unit_price(row.get("price")) not in [opt["amount"] for opt in live]:
        row["price"] = None
    return row


def _units_substantiated_by_text(units: list[dict], text: str) -> list[dict]:
    """Keep only unit rows the source text actually supports.

    The model transcribes; it must not round, estimate, or infer. A priced row
    is kept only when its price appears in the document; an area that does
    not appear is set to null (the row still counts for the price range). A
    status-only row — no printed price, transcribed so its sale status can mark
    the unit unavailable — is kept for that status, and only an area it prints
    has to appear in the text.
    """
    numbers = _numbers_in_text(text)
    kept = []
    for unit in units:
        price = _unit_price(unit.get("price"))
        area = _unit_area(unit.get("area_m2"))
        status = _unit_status(unit.get("status"))
        if price is None:
            # No price: the row is evidence of a status (sold/reserved/
            # available) and nothing else. It must state one, and any area it
            # prints must still be in the text.
            if status is None and not unit.get("price_options"):
                continue
            if area is not None and not _number_appears_in_text(area, numbers):
                if not unit.get("price_options"):
                    continue
                unit = {**unit, "area_m2": None}
            kept.append(unit)
            continue
        if not _number_appears_in_text(price, numbers):
            continue
        if area is None or not _number_appears_in_text(area, numbers):
            # An area the document does not print is not the unit's area: the
            # row keeps its (printed) price for the price range and carries no
            # size, so it cannot produce a price per m².
            if unit.get("area_m2") is not None:
                unit = {**unit, "area_m2": None}
        kept.append(unit)
    return kept


def _has_priced_unit_rows(result: dict) -> bool:
    """True when a result contains at least one transcribed priced row."""
    if not isinstance(result, dict):
        return False
    for unit in normalize_unit_rows(result.get("units")):
        if _unit_price(unit.get("price")) is not None or unit.get("price_options"):
            return True
    return False


def _normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _substantiate_as_of(result: dict, source_text: str | None) -> dict:
    """Keep as_of only when its quote is in the text and contains the year.

    When source text exists, ``as_of_quote`` must appear verbatim after
    whitespace normalisation and the year digits (4- or 2-digit) must appear in
    that quote; otherwise as_of becomes null. With no source text (vision),
    the model's answer is kept.
    """
    as_of = result.get("as_of")
    quote = result.get("as_of_quote")
    if source_text is None:
        if as_of is not None and isinstance(as_of, str):
            result["as_of"] = as_of.strip() or None
        return result
    text_norm = _normalize_whitespace(source_text)
    quote_norm = _normalize_whitespace(quote) if isinstance(quote, str) else ""
    valid = bool(quote_norm and quote_norm in text_norm and as_of)
    if valid:
        as_of_str = str(as_of).strip()
        if not re.match(r"^\d{4}-\d{2}(?:-\d{2})?$", as_of_str):
            valid = False
        else:
            year = as_of_str[:4]
            if not re.search(rf"(?<!\d)(?:{year}|{year[2:]})(?!\d)", quote_norm):
                valid = False
    if valid:
        result["as_of"] = str(as_of).strip()
        result["as_of_quote"] = quote
    else:
        result["as_of"] = None
        result["as_of_quote"] = None
    return result


def _substantiate_scope(result: dict, source_text: str | None) -> dict:
    """Keep scope only when scope_quote appears verbatim in the source text."""
    scope = result.get("scope")
    quote = result.get("scope_quote")
    if source_text is None:
        if isinstance(scope, str):
            result["scope"] = scope.strip() or None
        return result
    text_norm = _normalize_whitespace(source_text)
    quote_norm = _normalize_whitespace(quote) if isinstance(quote, str) else ""
    valid = bool(
        isinstance(scope, str) and scope.strip()
        and quote_norm and quote_norm in text_norm
    )
    if valid:
        result["scope"] = scope.strip()
        result["scope_quote"] = quote
    else:
        result["scope"] = None
        result["scope_quote"] = None
    return result


def _substantiate_currency(result: dict, source_text: str | None) -> dict:
    """Record whether the currency is printed or inferred.

    ``currency_basis`` is "printed" when ``currency_quote`` appears verbatim in
    the source text (on the vision path, when the model gave a quote, since
    there is no text to check), else "inferred": the currency is the reader's
    judgement from the figures and is kept, flagged. A bare "$" is no quote.
    """
    quote = result.get("currency_quote")
    quote = quote.strip() if isinstance(quote, str) else ""
    if quote.strip("$ ").strip() == "":
        quote = ""
    if quote and source_text is not None:
        if _normalize_whitespace(quote) not in _normalize_whitespace(source_text):
            quote = ""
    if quote and _reader_currency(result.get("currency")) is None:
        # A quote with no currency the reader committed to states nothing the
        # store can use: the currency is unknown, so it is not "printed".
        quote = ""
    result["currency_quote"] = quote or None
    result["currency_basis"] = "printed" if quote else "inferred"
    return result


CURRENCY_CODES = ("USD", "MXN", "CAD", "EUR")


def _reader_currency(value) -> str | None:
    """A currency code the reader named, or None for unknown/blank."""
    code = str(value or "").strip().upper()
    return code if code in CURRENCY_CODES else None


# ── Printed extras (areas split, private features, HOA, plans, other costs) ──
#
# Filled ONLY when the document prints them; never inferred or summed. The one
# check (plan §9): each number the model gives must appear in the document's own
# text; a value that fails is dropped to null and counted in the notes, and the
# model's answer is kept in ``extras_unverified``. The quote is stored as given.
# On a vision read with no text, numbers are kept as read from the image (the
# result's ``input`` says so). These never feed type ranges, sizes,
# current_prices or the catalog checks.

UNIT_DETAIL_FIELDS = ("unit", "type", "interior_m2", "terrace_m2", "land_m2",
                      "private_features", "hoa_amount", "hoa_currency",
                      "hoa_period", "quote")

# Fixed vocabulary of private features; a word outside it is dropped.
PRIVATE_FEATURES = ("private_pool", "plunge_pool", "private_rooftop",
                    "rooftop_rights", "private_garden", "storage")
_PARKING_FEATURE = re.compile(r"^parking_spaces:(\d{1,2})$")
HOA_PERIODS = ("month", "year", "quarter", "per_m2_month")
COST_KINDS = ("closing", "notary", "trust", "deposit", "reservation", "other")

EXTRAS_PROMPT_TEXT = """
6) PRINTED EXTRAS — only what this document prints, each with printed text as
   proof; never infer, estimate, add or compute them. Use an empty list when the
   document prints none. A unit row's area_m2 stays the printed TOTAL even when you
   also give interior/terrace here. A quote is exact printed text; it may join up
   to 3 exact fragments with " … " (for example a column header … the unit's row),
   each printed verbatim and in reading order.
   - "unit_details": one row per unit that prints any of:
     [unit, type, interior_m2, terrace_m2, land_m2, private_features, hoa_amount,
      hoa_currency, hoa_period, quote]
     interior_m2 = interior/built area; terrace_m2 = terrace, balcony or patio
     (a roof garden or rooftop area is NOT terrace: record private_rooftop, no
     area); land_m2 = lot/garden/terreno of that unit (each only as its own
     printed figure, never a sum). private_features, from private_pool,
     plunge_pool, private_rooftop, rooftop_rights, private_garden, storage,
     parking_spaces:<n>: a feature named in that unit's row or type ("1 Rec. Plunge
     Pool", "Jardín / Pool") counts, and so does a column (Alberca/Piscina, Jardín,
     Roof, Bodega) holding a value above 0 in that unit's row (blank, "-" or 0 =
     none); then quote "<column header> … <the unit's row>". Use the document's
     own header word: Piscina/Pool/Alberca = private_pool, Plunge/Chapoteadero =
     plunge_pool, Jardín = private_garden, Bodega = storage, Roof/Azotea =
     private_rooftop. Community amenity lists
     are not private features. A figure or feature stated for a unit TYPE only
     (per-type list or table): one row with unit null and type set (e.g. "2_bed").
     One statement covering EVERY unit ("Todas las unidades cuentan con alberca
     privada"): one row with unit null and type "all". hoa_*: cuota de
     mantenimiento, only with an amount (month|year|quarter|per_m2_month).
   - "payment_plans": one per plan/scheme (esquema, formas u opción de pago):
     {{"name", "stages": [{{"pct", "when", "count", "label"}}], "discount_pct",
     "quote"}}. stages = the printed payments IN ORDER, each with its printed
     percentage; when = signing (enganche, depósito, down payment) | reservation |
     construction (durante construcción, hitos de obra) | monthly | delivery
     (entrega, finiquito at delivery) | deed (contra escritura) | other;
     count = number of payments of a monthly/construction stage ("12 MSI" is 12);
     label = the printed word ("Enganche", "Finiquito"). Never compute a missing
     percentage (pct null if not printed). Example: "Enganche 30% / Saldo 40%
     durante construcción / Finiquito 30% hasta entrega" = 3 stages: signing 30,
     construction 40, delivery 30. discount_pct = the discount printed for that plan.
     Plans are not unit prices: record them here, not only in "discounts".
   - "other_costs": closing, notary, trust (fideicomiso), deposit or reservation
     amounts, e.g. "Apartado $100,000" or "Con $50,000 se aparta la unidad" =
     reservation: {{"kind": "closing|notary|trust|deposit|reservation|other",
     "amount", "currency", "pct", "quote"}}.
"""

EXTRAS_JSON_TEXT = """  "unit_details": [["<unit or null>", "<type or null>", interior, terrace, land,
     ["private_pool"], hoa_amount, "MXN|USD", "month", "exact printed text"]],
  "payment_plans": [{{"name": "...", "stages": [{{"pct": number or null,
     "when": "signing|reservation|construction|monthly|delivery|deed|other",
     "count": number or null, "label": "printed word"}}],
     "discount_pct": number or null, "quote": "exact printed text"}}],
  "other_costs": [{{"kind": "closing", "amount": number or null,
     "currency": "MXN|USD" or null, "pct": number or null, "quote": "exact printed text"}}],
"""


def _with_extras(prompt: str) -> str:
    """Add the printed-extras question and answer fields to a price prompt."""
    assert prompt.count("Return ONLY JSON:") == 1
    assert prompt.count('  "notes": "one short sentence on data quality"') == 1
    prompt = prompt.replace(
        "Return ONLY JSON:", EXTRAS_PROMPT_TEXT.lstrip("\n") + "\nReturn ONLY JSON:", 1)
    return prompt.replace(
        '  "notes": "one short sentence on data quality"',
        EXTRAS_JSON_TEXT + '  "notes": "one short sentence on data quality"', 1)


PRICE_DATA_PROMPT = _with_extras(PRICE_DATA_PROMPT)
_VISION_PRICE_DATA_PROMPT = _with_extras(_VISION_PRICE_DATA_PROMPT)


def _extras_number(value, source_text: str | None, *,
                   allow_zero: bool = False) -> float | None:
    """A printed number: valid and, with source text, present in the document.

    The only check on the extras (plan §9): a number the model gives must appear
    in the document's own text. On a vision read there is no text, so the number
    is kept as read from the image. The quote is stored as the model gave it.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = _unit_price(value)
    number = _positive_number(value) if not allow_zero else (
        0.0 if value == 0 else _positive_number(value))
    if number is None:
        return None
    if source_text is not None and not _number_appears_in_text(
            number, _numbers_in_text(source_text)):
        return None
    return number


def _quote_text(quote) -> str | None:
    """The model's quote as given (unchecked), or None when blank."""
    return quote.strip() if isinstance(quote, str) and quote.strip() else None


def normalize_unit_detail_rows(rows) -> list[dict]:
    """Unit detail rows as dicts, from the compact array or the object form."""
    if not isinstance(rows, (list, tuple)):
        return []
    out: list[dict] = []
    for row in rows:
        if isinstance(row, dict):
            out.append(row)
        elif isinstance(row, (list, tuple)):
            out.append({
                field: (row[index] if index < len(row) else None)
                for index, field in enumerate(UNIT_DETAIL_FIELDS)
            })
    return out


def _vocabulary_features(raw, source_text: str | None) -> tuple[list[str], int]:
    """Features from the fixed vocabulary; parking needs its count in the text."""
    if raw is None:
        return [], 0
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return [], 1
    kept: list[str] = []
    dropped = 0
    for item in raw:
        name = str(item or "").strip().lower()
        ok = name in PRIVATE_FEATURES
        match = _PARKING_FEATURE.match(name)
        if match:
            ok = _extras_number(float(match.group(1)), source_text) is not None
        if ok and name not in kept:
            kept.append(name)
        elif not ok:
            dropped += 1
    return kept, dropped


def _sanitize_unit_details(raw, source_text: str | None) -> tuple[list[dict], int]:
    """Unit/type/all detail entries and how many values were dropped.

    A row with unit null and type "all" is a statement covering every unit: it
    is kept once as ``{"applies_to": "all", ...}`` (features and HOA only, never
    areas) and is never copied onto the unit rows. The only check is that each
    number appears in the document; the quote is kept as given.
    """
    entries: list[dict] = []
    dropped = 0
    for row in normalize_unit_detail_rows(raw):
        quote = _quote_text(row.get("quote"))
        label = row.get("unit")
        label = str(label).strip() if label not in (None, "") else None
        raw_type = str(row.get("type") or "").strip().casefold()
        applies_all = raw_type == "all" and not label
        unit_type = None if applies_all else _canonical_unit_type(row.get("type"))
        entry: dict = {}
        for key in ("interior_m2", "terrace_m2", "land_m2"):
            if row.get(key) is None:
                continue
            number = None if applies_all else _extras_number(row.get(key), source_text)
            if number is None or _coerce_size(number) is None:
                dropped += 1
            else:
                entry[key] = number
        features, lost = _vocabulary_features(row.get("private_features"), source_text)
        dropped += lost
        if features:
            entry["private_features"] = features
        if row.get("hoa_amount") is not None:
            amount = _extras_number(row.get("hoa_amount"), source_text)
            if amount is None:
                dropped += 1
            else:
                entry["hoa_amount"] = amount
                currency = _reader_currency(row.get("hoa_currency"))
                if currency:
                    entry["hoa_currency"] = currency
                period = str(row.get("hoa_period") or "").strip().lower()
                if period in HOA_PERIODS:
                    entry["hoa_period"] = period
        if not entry:
            continue
        if not label and not unit_type and not applies_all:
            dropped += len(entry)
            continue
        entry["quote"] = quote
        if applies_all:
            entry["applies_to"] = "all"
        if label:
            entry["unit"] = label
        if unit_type:
            entry["type"] = unit_type
        entries.append(entry)
    return entries, dropped


PLAN_WHENS = ("signing", "reservation", "construction", "monthly", "delivery",
              "deed", "other")


def plan_stages(plan) -> list[dict]:
    """The stages of a stored payment plan, from the stage shape or the older
    ``down_payment_pct`` / ``balance_on_delivery_pct`` shape (still decodable)."""
    if not isinstance(plan, dict):
        return []
    if isinstance(plan.get("stages"), list):
        return [stage for stage in plan["stages"] if isinstance(stage, dict)]
    stages = []
    if plan.get("down_payment_pct") is not None:
        stages.append({"pct": plan["down_payment_pct"], "when": "signing"})
    if plan.get("balance_on_delivery_pct") is not None:
        stages.append({"pct": plan["balance_on_delivery_pct"], "when": "delivery"})
    return stages


def _sanitize_plan_stages(raw_stages, source_text) -> tuple[list[dict], int]:
    stages: list[dict] = []
    dropped = 0
    for stage in raw_stages:
        if not isinstance(stage, dict):
            dropped += 1
            continue
        pct = count = None
        if stage.get("pct") is not None:
            pct = _extras_number(stage.get("pct"), source_text, allow_zero=True)
            if pct is None or pct > 100:
                pct = None
                dropped += 1
        if stage.get("count") is not None:
            count = _extras_number(stage.get("count"), source_text)
            if count is None or count != int(count) or count > 120:
                count = None
                dropped += 1
        if pct is None and count is None:
            continue
        when = str(stage.get("when") or "other").strip().lower()
        entry = {"when": when if when in PLAN_WHENS else "other"}
        if pct is not None:
            entry["pct"] = pct
        if count is not None:
            entry["count"] = int(count)
        label = stage.get("label")
        if isinstance(label, str) and label.strip():
            entry["label"] = label.strip()
        stages.append(entry)
    return stages, dropped


def _sanitize_payment_plans(raw, source_text: str | None) -> tuple[list[dict], int]:
    """Verified payment plans: ordered printed stages plus the plan's discount.

    Every stage percentage and count must appear in the document; the label and
    the quote are kept as given. Nothing is computed: stages that do not sum to
    100 are kept as printed (the caller notes it). A row in the older
    down-payment/delivery shape is converted to stages.
    """
    if not isinstance(raw, (list, tuple)):
        return [], 0
    plans: list[dict] = []
    dropped = 0
    for row in raw:
        if not isinstance(row, dict):
            dropped += 1
            continue
        quote = _quote_text(row.get("quote"))
        raw_stages = row.get("stages")
        if not isinstance(raw_stages, (list, tuple)):
            raw_stages = plan_stages(row)
        stages, lost = _sanitize_plan_stages(raw_stages, source_text)
        dropped += lost
        discount = None
        if row.get("discount_pct") is not None:
            discount = _extras_number(
                row.get("discount_pct"), source_text, allow_zero=True)
            if discount is None or discount > 100:
                discount = None
                dropped += 1
        if not stages and discount is None:
            if not raw_stages and row.get("discount_pct") is None:
                dropped += 1
            continue
        name = row.get("name")
        plan = {"name": name.strip() if isinstance(name, str) and name.strip() else None}
        if stages:
            plan["stages"] = stages
        if discount is not None:
            plan["discount_pct"] = discount
        plan["quote"] = quote
        plans.append(plan)
    return plans, dropped


def _sanitize_other_costs(raw, source_text: str | None) -> tuple[list[dict], int]:
    if not isinstance(raw, (list, tuple)):
        return [], 0
    costs: list[dict] = []
    dropped = 0
    for row in raw:
        if not isinstance(row, dict):
            dropped += 1
            continue
        quote = _quote_text(row.get("quote"))
        cost: dict = {}
        for key in ("amount", "pct"):
            if row.get(key) is None:
                continue
            number = _extras_number(row.get(key), source_text)
            if number is None or (key == "pct" and number > 100):
                dropped += 1
            else:
                cost[key] = number
        if not cost:
            dropped += 1 if row.get("amount") is None and row.get("pct") is None else 0
            continue
        kind = str(row.get("kind") or "other").strip().lower()
        currency = _reader_currency(row.get("currency")) if "amount" in cost else None
        costs.append({
            "kind": kind if kind in COST_KINDS else "other",
            **cost, "currency": currency, "quote": quote,
        })
    return costs, dropped


def _detail_label_key(label) -> str:
    """Unit label key for attaching details: footnote asterisks ("102 *") ignored."""
    return re.sub(r"[\s*]+$", "", _unit_label_key(label))


def _attach_unit_details(units: list[dict], details: list[dict]
                         ) -> tuple[list[dict], list[dict]]:
    """Put unit-labelled details on the matching transcribed row.

    Returns the rows (a row with no detail stays exactly as it was) and the
    details that belong to a type or to a unit with no kept row.
    """
    rows = [dict(unit) for unit in units]
    used: set[int] = set()
    left: list[dict] = []
    for detail in details:
        label_key = _detail_label_key(detail.get("unit")) if detail.get("unit") else ""
        matches = ([index for index, unit in enumerate(rows)
                    if _detail_label_key(unit.get("unit")) == label_key]
                   if label_key else [])
        if not matches:
            left.append(detail)
            continue
        # A free row with that label first (labels can repeat across levels),
        # else merge what the row does not have yet.
        target = next((index for index in matches if index not in used), matches[0])
        fresh = target not in used
        used.add(target)
        for key, value in detail.items():
            if key in ("unit", "type"):
                continue
            if fresh or key not in rows[target]:
                rows[target][key] = value
    return rows, left


def apply_printed_extras(result: dict, units: list[dict],
                         source_text: str | None) -> list[dict]:
    """Verify the model's printed extras and store them on the result.

    Returns the unit rows (with their details). Sets ``type_extras``,
    ``payment_plans`` and ``other_costs`` on the result only when non-empty, and
    records the number of dropped values in the notes.
    """
    raw_answer = {
        "unit_details": result.get("unit_details"),
        "payment_plans": result.get("payment_plans"),
        "other_costs": result.get("other_costs"),
    }
    details, d1 = _sanitize_unit_details(result.pop("unit_details", None), source_text)
    plans, d2 = _sanitize_payment_plans(result.get("payment_plans"), source_text)
    costs, d3 = _sanitize_other_costs(result.get("other_costs"), source_text)
    units, loose = _attach_unit_details(units, details)
    for key in ("type_extras", "payment_plans", "other_costs"):
        result.pop(key, None)
    if loose:
        result["type_extras"] = loose
    if plans:
        result["payment_plans"] = plans
    if costs:
        result["other_costs"] = costs
    dropped = d1 + d2 + d3
    off = []
    for plan in plans:
        pcts = [stage.get("pct") for stage in plan.get("stages") or []]
        if pcts and None not in pcts and abs(sum(pcts) - 100) > 0.5:
            off.append(f"{plan.get('name') or 'plan'}={sum(pcts):g}")
    if off:
        notes = (result.get("notes") or "").strip()
        result["notes"] = (
            f"{notes} | payment plan stages not summing to 100, kept as printed: "
            f"{', '.join(off)}").strip(" |")
    result.pop("extras_unverified", None)
    if dropped:
        notes = (result.get("notes") or "").strip()
        result["notes"] = (
            f"{notes} | printed extras: {dropped} value(s) dropped, "
            f"number not in the document").strip(" |")
        # Keep the model's own extras answer, unverified and never served, so a
        # later fix to the check can re-verify it against the stored text with
        # no second read (2026-12-20: the same list gave quotes that verified
        # 39/39 on one call and 14/39 on the next).
        result["extras_unverified"] = {
            key: value for key, value in raw_answer.items()
            if isinstance(value, list) and value
        } or None
    return units


def reader_stamp(input_kind: str | None) -> str:
    """The envelope's reader label: same labels as the backfill script."""
    reader = "image_checked" if input_kind == "image_checked" else "text"
    return f"{reader}@{PRICE_READER_VERSION}"


def encode_type_ranges(data: dict | None) -> str | None:
    """Serialize the per-type range envelope stored in ``type_ranges_json``.

    Envelope: ``{"as_of", "as_of_quote", "scope", "scope_quote", "currency",
    "input", "discounts", "types"}``, plus ``"reader"`` when the payload sets
    it (``"<reader>@<PRICE_READER_VERSION>"``). Returns None when the payload
    carries none of these fields.
    """
    if not isinstance(data, dict):
        return None
    fields = ("type_ranges", "as_of", "as_of_quote", "scope", "scope_quote",
              "input")
    if not any(data.get(field) is not None for field in fields):
        if not isinstance(data.get("units"), list):
            return None
    types = data.get("type_ranges")
    if types is None and isinstance(data.get("units"), list):
        types = type_ranges_from_units(data["units"])
    envelope = {
        "as_of": data.get("as_of"),
        "as_of_quote": data.get("as_of_quote"),
        "scope": data.get("scope"),
        "scope_quote": data.get("scope_quote"),
        "currency": data.get("currency"),
        "currency_quote": data.get("currency_quote"),
        "currency_basis": data.get("currency_basis"),
        "input": data.get("input"),
        "discounts": data.get("discounts") if isinstance(data.get("discounts"), list) else [],
        "types": types or {},
    }
    for key in ("payment_plans", "other_costs", "type_extras"):
        if isinstance(data.get(key), list) and data[key]:
            envelope[key] = data[key]
    if isinstance(data.get("extras_unverified"), dict) and data["extras_unverified"]:
        envelope["extras_unverified"] = data["extras_unverified"]
    for key in ("units_converted", "units_converted_rate_as_of", "units_price_held"):
        if data.get(key):
            envelope[key] = data[key]
    if data.get("status_needs_image") is True:
        # The statuses are colour-only and no image read supplied them: the
        # sold/reserved split of this list is unproven.
        envelope["status_needs_image"] = True
    if data.get("reader") is not None:
        envelope["reader"] = data.get("reader")
    return json.dumps(envelope, ensure_ascii=False)


def encode_units(data: dict | None) -> str | None:
    """Serialize the transcribed unit rows stored in ``units_json``."""
    if isinstance(data, dict) and isinstance(data.get("units"), list):
        return json.dumps(data["units"], ensure_ascii=False)
    return None


def _apply_transcribed_units(result: dict, *, source_text: str | None,
                             vision: bool) -> dict:
    """Replace any model per-m² arithmetic with the median of its unit rows.

    ``source_text`` is the document the model read (None on the vision path,
    where there is no text to check against). A model answer that carries no
    ``units`` and no legacy ``price_per_sqm`` is left untouched. Keeps the
    substantiated unit rows, computes per-type ranges, and verifies the printed
    date and scope quotes against the source text.
    """
    if not isinstance(result, dict):
        return result
    if (not isinstance(result.get("units"), list)
            and "price_per_sqm" not in result
            and "as_of" not in result
            and "scope" not in result):
        return result
    units = normalize_unit_rows(result.get("units"))
    normalized = _normalize_whitespace(source_text) if source_text is not None else None
    units = [_checked_options(unit, normalized) for unit in units]
    if source_text is not None:
        units = _units_substantiated_by_text(units, source_text)
    # The printed figures are checked above; only then does code convert a
    # unit priced in another currency (or hold one whose currency is unknown).
    units = unify_unit_currencies(result, units)
    values, counts = price_sqm_from_units(units)
    result["type_ranges"] = type_ranges_from_units(units)
    # Printed extras are stored beside the rows and never feed any figure above.
    result["units"] = apply_printed_extras(result, units, source_text)
    result["input"] = "image" if vision else "text"
    result["status_needs_image"] = result.get("status_needs_image") in (True, "true", "True")
    result = _substantiate_as_of(result, source_text)
    result = _substantiate_scope(result, source_text)
    result = _substantiate_currency(result, source_text)
    # Any legacy model figure is discarded: only transcribed rows are stored.
    result["price_per_sqm"] = values
    marker = "computed from units (vision)" if vision else "computed from units"
    detail = ", ".join(
        f"{unit_type}={counts[unit_type]}"
        for unit_type in UNIT_TYPES if unit_type in counts
    )
    note = f"{marker}: {detail}" if detail else "no unit rows"
    notes = (result.get("notes") or "").strip()
    result["notes"] = f"{notes} | {note}".strip(" |")
    return result


def _is_aggregate_table_row(cells: list[str]) -> bool:
    """Return True for section totals and summary rows, not individual units."""
    return any(_AGGREGATE_ROW_MARKERS.search(cell or "") for cell in cells)


def extract_size_range_from_explicit_text(
        text: str, *, require_total: bool = False) -> dict | None:
    """Extract explicitly labelled inline unit sizes without using the LLM.

    This covers OCR layouts where measurements are written as cells or prose
    rather than a price table. Total/construction values win over interior,
    terrace, or auxiliary values; land and amenity measurements are ignored.
    """
    total_values = []
    unit_values = []
    lines = (text or "").splitlines()
    for line_index, line in enumerate(lines):
        cells = line.split("|") if "|" in line else [line]
        for cell in cells:
            matches = list(_SIZE_WITH_UNIT.finditer(cell))
            if not matches:
                continue
            for index, match in enumerate(matches):
                previous_end = matches[index - 1].end() if index else 0
                next_start = matches[index + 1].start() if index + 1 < len(matches) else len(cell)
                label_before = cell[previous_end:match.start()]
                label_after = cell[match.end():next_start]
                # Text after a measurement often labels the NEXT measurement
                # on the same OCR line (e.g. "interior 37 m2, terrace 5 m2,
                # total 42 m2"). Only the final value may use a trailing label.
                descriptor = f"{label_before} "
                if index + 1 == len(matches):
                    descriptor += label_after
                nearby_lines = []
                if len(matches) == 1 and line_index:
                    previous_line = lines[line_index - 1].strip()
                    if (previous_line.endswith(":")
                            or _EXPLICIT_TOTAL_LABEL.search(previous_line)):
                        nearby_lines.insert(0, lines[line_index - 1])
                if len(matches) == 1:
                    nearby_lines.extend(lines[line_index + 1:line_index + 2])
                nearby = " ".join(nearby_lines)
                has_direct_label = bool(
                    _EXPLICIT_TOTAL_LABEL.search(descriptor)
                    or _EXPLICIT_UNIT_LABEL.search(descriptor)
                    or _EXPLICIT_EXCLUDED_LABEL.search(descriptor)
                    or _EXPLICIT_AUX_ABBREVIATION.search(descriptor)
                )
                # Nearby labels help classify OCR layouts where a label is on
                # the line immediately before the measurement. Keep this
                # context for land/auxiliary/global-area guards in both modes;
                # only total promotion below remains strict-mode-only.
                semantic_descriptor = f"{descriptor} {nearby}"
                is_total = bool(_EXPLICIT_TOTAL_LABEL.search(label_before))
                if index + 1 == len(matches):
                    is_total = is_total or bool(_EXPLICIT_TOTAL_LABEL.search(label_after))
                if require_total and not has_direct_label:
                    is_total = is_total or bool(_EXPLICIT_TOTAL_LABEL.search(nearby))
                is_land = bool(re.search(
                    r"\b(?:land|lote|lot|terreno|ground)\b",
                    semantic_descriptor, re.I,
                ))
                is_excluded = bool(
                    _EXPLICIT_EXCLUDED_LABEL.search(semantic_descriptor)
                    or _EXPLICIT_AUX_ABBREVIATION.search(semantic_descriptor)
                )
                compact_semantic = re.sub(
                    r"[^a-z]+", "", semantic_descriptor.lower(),
                )
                is_global_area = bool(re.search(
                    r"\b(?:of|for)\s+(?:the\s+)?(?:construction|development|project)\b|"
                    r"\b(?:how\s+many|what)\s+(?:m2|m²|sqm|square\s+meters?)\b",
                    semantic_descriptor, re.I,
                )) or (
                    not _EXPLICIT_UNIT_LABEL.search(descriptor)
                    and any(
                        label in compact_semantic
                        for label in (
                            "landarea", "constructionarea", "totalcommonareas",
                            "superficiedeconstruction", "superficiedeconstruccion",
                            "superficiedeconstruccin", "surfaceofconstruction",
                        )
                    )
                )
                if is_land or is_global_area or (is_excluded and not is_total):
                    continue
                if _EXPLICIT_TRAVEL_LABEL.search(
                        " ".join(lines[max(0, line_index - 3):line_index + 1])):
                    continue
                value = _parse_surface_cell(match.group(), cell)
                value = _coerce_size(value)
                if value is None:
                    continue
                if is_total:
                    total_values.append(value)
                elif (_EXPLICIT_UNIT_LABEL.search(descriptor)
                      or len(matches) == 1):
                    unit_values.append(value)
    values = total_values or ([] if require_total else unit_values)
    if not values:
        return None
    return {
        "size_m2_min": round(min(values), 2),
        "size_m2_max": round(max(values), 2),
    }


def _has_non_land_size_context(text: str) -> bool:
    """Return True when size evidence can plausibly describe an individual unit."""
    if not _text_has_size_context(text):
        return False
    lines = (text or "").splitlines()
    for line_index, line in enumerate(lines):
        if not _SIZE_WITH_UNIT.search(line):
            continue
        context = " ".join(lines[max(0, line_index - 3):line_index + 1])
        if _EXPLICIT_TRAVEL_LABEL.search(context):
            continue
        if re.search(r"\b(?:land|lote|lot|terreno|ground)\b", context, re.I):
            continue
        compact_context = re.sub(r"[^a-z]+", "", context.lower())
        if any(label in compact_context for label in (
                "landarea", "constructionarea", "totalcommonareas",
                "superficiedeconstruction", "superficiedeconstruccion",
                "superficiedeconstruccin", "surfaceofconstruction")):
            continue
        if _EXPLICIT_UNIT_LABEL.search(line) or _EXPLICIT_TOTAL_LABEL.search(line):
            return True
        if not _EXPLICIT_EXCLUDED_LABEL.search(line):
            return True
    # OCR tables can place the unit only in a header and numbers in later
    # cells. Individual-unit labels in the same source are enough to justify
    # an LLM fallback; a land-only source is not.
    compact_text = re.sub(r"[^a-z]+", "", (text or "").lower())
    if any(label in compact_text for label in (
            "landarea", "constructionarea", "totalcommonareas",
            "superficiedeconstruction", "superficiedeconstruccion",
            "superficiedeconstruccin", "surfaceofconstruction")):
        return False
    return bool(re.search(
        r"\b(?:unit|apartment|condo|suite|studio|villa|penthouse|"
        r"interior|construction|built|bedroom|modelo|model|unidad|"
        r"departamento|rec[aá]mara)\b",
        text or "", re.I,
    )) and not bool(re.search(
        r"\b(?:land|lote|lot|terreno|ground)\b", text or "", re.I,
    ))


def _parse_markdown_tables(text: str) -> list[tuple[str, list[str], float, float, str]]:
    """Extract (unit_label, all_cells, m2, price, currency) tuples from tables.

    Walks through text looking for markdown table blocks. For each, identifies
    m² and price columns from the header, then parses every data row.
    Returns all cell values so callers can scan any column for unit-type info.
    """
    results: list[tuple[str, list[str], float, float, str]] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        table = _markdown_table_header(lines, i)
        if table is None:
            i += 1
            continue
        headers, m2_col, price_col, data_start = table

        # Detect currency from the header line or surrounding text.
        currency = _detect_currency_from_text(" | ".join(headers))

        # Detect European number format (comma=decimal, dot=thousands) from
        # the first few data cells in numeric columns. This is needed for
        # tables like adhonai where "653,15" = 653.15 and "$ 278.000" = 278000.
        is_european = _detect_european_format(lines, data_start, m2_col, price_col)

        # Parse data rows until we hit a non-row line or another separator.
        j = data_start
        while j < len(lines):
            row = lines[j].strip()
            if not row.startswith("|"):
                break
            if re.match(r"^\|[\s:|-]+\|$", row):
                break  # Another separator = new table.
            cells = _split_table_row(row)
            if len(cells) != len(headers):
                j += 1
                continue
            if _is_aggregate_table_row(cells):
                j += 1
                continue
            if m2_col < len(cells) and price_col < len(cells):
                m2_val = _parse_surface_cell(
                    cells[m2_col], headers[m2_col], is_european=is_european,
                )
                price_val = _parse_price_cell(cells[price_col], is_european=is_european)
                if m2_val is not None and price_val is not None and 10 <= m2_val <= 2000 and 10000 <= price_val <= 1e10:
                    label = cells[0].strip() if len(cells) > 0 else ""
                    results.append((label, cells, m2_val, price_val, currency))
            j += 1
        i = j
    return results


_UNIT_TYPE_PATTERNS = (
    ("studio", re.compile(r"\b(?:studio|estudio)\b", re.I)),
    ("4_bed", re.compile(
        r"\b(?:4|four)\s*(?:bed(?:room)?s?|bdrs?|br|rec[aá]maras?)\b", re.I)),
    ("3_bed", re.compile(
        r"\b(?:3|three)\s*(?:bed(?:room)?s?|bdrs?|br|rec[aá]maras?)\b", re.I)),
    ("2_bed", re.compile(
        r"\b(?:2|two)\s*(?:bed(?:room)?s?|bdrs?|br|rec[aá]maras?)\b", re.I)),
    ("1_bed", re.compile(
        r"\b(?:1|one)\s*(?:bed(?:room)?s?|bdrs?|br|rec[aá]maras?)\b", re.I)),
    ("penthouse", re.compile(r"\bpenthouse\b", re.I)),
    ("villa", re.compile(r"\bvillas?\b", re.I)),
)


def _unit_type_from_markdown_cells(cells: list[str]) -> str | None:
    """Infer a canonical unit type from a markdown-table row."""
    text = " ".join(cells)
    for unit_type, pattern in _UNIT_TYPE_PATTERNS:
        if pattern.search(text):
            return unit_type
    return None


def extract_price_sqm_from_markdown(text: str) -> dict[str, float] | None:
    """Compute representative price/m² values from labelled table rows.

    When OCR preserves a unit-type label, a table gives us stronger evidence
    than an LLM estimate: each row has an explicit unit price and total area.
    Median values are returned per canonical unit type.  Unlabelled rows are
    ignored rather than guessed as ``general``.
    """
    values: dict[str, list[float]] = {}
    for _label, cells, m2_value, price_value, _currency in _parse_markdown_tables(text):
        unit_type = _unit_type_from_markdown_cells(cells)
        if unit_type is None or m2_value <= 0 or price_value <= 0:
            continue
        values.setdefault(unit_type, []).append(price_value / m2_value)
    if not values:
        return None
    return {
        unit_type: round(median(observations), 2)
        for unit_type, observations in values.items()
    }


def markdown_unit_counts(text: str) -> dict[str, int] | None:
    """How many labelled table rows each unit type's deterministic median used.

    Mirrors ``extract_price_sqm_from_markdown``'s row selection so a history
    point can state the counts behind a deterministic figure when the model
    path did not transcribe unit rows.
    """
    counts: dict[str, int] = {}
    for _label, cells, m2_value, price_value, _currency in _parse_markdown_tables(text or ""):
        unit_type = _unit_type_from_markdown_cells(cells)
        if unit_type is None or m2_value <= 0 or price_value <= 0:
            continue
        counts[unit_type] = counts.get(unit_type, 0) + 1
    return counts or None


def extract_size_range_from_markdown(text: str) -> dict | None:
    """Extract the min/max total unit surface from markdown price tables.

    Unlike ``_parse_markdown_tables``, this keeps rows whose price is sold or
    reserved, because their visible surface is still valid for the development
    range. A price column is required to avoid treating unrelated m² tables as
    unit inventory.
    """
    sizes = []
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines):
        table = _markdown_table_header(lines, i)
        if table is None:
            i += 1
            continue
        headers, surface_col, price_col, data_start = table
        is_european = _detect_european_format(
            lines, data_start, surface_col, price_col,
        )
        j = data_start
        while j < len(lines):
            row = lines[j].strip()
            if not row.startswith("|") or re.match(r"^\|[\s:|-]+\|$", row):
                break
            cells = _split_table_row(row)
            if len(cells) != len(headers):
                j += 1
                continue
            if _is_aggregate_table_row(cells):
                j += 1
                continue
            if surface_col < len(cells):
                value = _parse_surface_cell(
                    cells[surface_col], headers[surface_col], is_european,
                )
                if value is not None and 10 <= value <= 10_000:
                    sizes.append(value)
            j += 1
        i = j
    if not sizes:
        return None
    return {
        "size_m2_min": round(min(sizes), 2),
        "size_m2_max": round(max(sizes), 2),
    }


def extract_size_range_only(dev_name: str, text: str,
                            extra_texts: list[str] | None = None) -> dict | None:
    """Extract only unit surface range without asking for price fields.

    Markdown tables are handled without an API call. For other text layouts,
    one small JSON request is made only when the source contains a size marker.
    Image-only PDFs are intentionally left to the normal vision path so this
    backfill remains cheap and predictable.
    """
    primary = text or ""

    # Resolve the primary price list on its own before considering any extra
    # document. This prevents a brochure's amenity or lot area from widening a
    # range that is already present in the price list.
    primary_range = extract_size_range_from_markdown(primary)
    if primary_range:
        return primary_range
    primary_range = extract_size_range_from_explicit_text(primary)
    if primary_range:
        return primary_range

    # Ask the LLM only about the primary price list. Combining a price list with
    # all brochures, maps, and payment plans lets unrelated areas leak into the
    # answer. Extra documents may contribute only deterministic, explicitly
    # labelled totals or exact price/surface tables.
    if _has_non_land_size_context(primary):
        llm_sources = [primary]
    else:
        extra_ranges: list[tuple[int, dict]] = []
        for source in extra_texts or []:
            if not _has_non_land_size_context(source):
                continue
            table_range = extract_size_range_from_markdown(source)
            source_range = table_range
            if not source_range:
                source_range = extract_size_range_from_explicit_text(
                    source, require_total=True,
                )
            if source_range:
                # Exact price/surface tables are strongest; explicit total
                # measurements are also safe, while unstructured LLM guesses
                # from extras are intentionally not accepted.
                score = 3 if table_range else 4
                extra_ranges.append((score, source_range))
        if extra_ranges:
            _, best_range = max(extra_ranges, key=lambda item: item[0])
            return best_range
        llm_sources = []

    for source in llm_sources:
        result = _call_llm_json(
            SIZE_RANGE_PROMPT.format(
                dev_name=dev_name,
                text=_bounded_text(source),
            ),
        )
        if not isinstance(result, dict):
            continue
        normalize_size_range(result)
        if result.get("size_m2_min") is not None:
            return {
                "size_m2_min": result["size_m2_min"],
                "size_m2_max": result["size_m2_max"],
            }
    return None


def _detect_currency_from_text(text: str) -> str:
    """Guess currency from a snippet of document text."""
    t = text.lower()
    if "$" in text:
        # If explicit MXN or USD mention overrides.
        if "usd" in t or "dolar" in t:
            return "USD"
        if "mxn" in t or "peso" in t:
            return "MXN"
        # Default to MXN for Riviera Maya.
        return "MXN"
    if "usd" in t or "dolar" in t:
        return "USD"
    if "mxn" in t or "peso" in t:
        return "MXN"
    return "unknown"


def _detect_european_format(lines: list[str], start: int,
                              m2_col: int, price_col: int) -> bool:
    """Heuristic: check if a table uses European number format (`,`=decimal).

    Looks at the first data rows to see if m2 and price cells use European
    number conventions (comma as decimal separator, dot as thousands separator,
    or exactly one dot with exactly 3+ digits after it as a price value that
    would be implausible in US format).
    """
    european_hits = 0
    us_hits = 0
    for k in range(start, min(start + 5, len(lines))):
        row = lines[k].strip()
        if not row.startswith("|"):
            break
        cells = _split_table_row(row)
        if m2_col < len(cells):
            cell = re.sub(r"\*+|[$€£¥]|MXN|USD|CAD|EUR", "", cells[m2_col], flags=re.I).strip()
            if "," in cell and "." not in cell:
                parts = cell.rsplit(",", 1)
                if re.match(r"^\d{2}$", parts[1]):
                    european_hits += 2
        if price_col < len(cells):
            cell = re.sub(r"\*+|[$€£¥]|MXN|USD|CAD|EUR", "", cells[price_col], flags=re.I).strip()
            if cell:
                if "." in cell and "," not in cell and cell.count(".") == 1:
                    parts = cell.split(".")
                    if len(parts) == 2 and len(parts[1]) >= 3:
                        european_hits += 2
    return european_hits > us_hits


def is_weak_price_sqm(row: dict | None) -> bool:
    """True if a stored price_sqm row is a weak vision estimate worth re-extracting.

    Weak = the row came from the vision fallback (notes contain 'vision') and
    has not already been re-extracted once (bounded via the REEXTRACTED marker,
    so we never loop on docs the LLM can't improve).
    """
    if not row:
        return False
    notes = (row.get("notes") or "").lower()
    return "vision" in notes and "reextracted" not in notes


def store_price_sqm(dev_slug: str, drive_file_id: str, data: dict,
                    source_md5: str | None = None, *, commit: bool = True) -> None:
    """Store the CURRENT price/sqm state in the dedicated `price_sqm` table.

    This is the "latest" row the MCP serves. History (for charts) is captured
    separately via capture_price_sqm_history when the value changes.
    """
    normalize_size_range(data)
    pps = data.get("price_per_sqm") or {}
    db.upsert_price_sqm(
        dev_slug, drive_file_id,
        currency=data.get("currency"),
        values=pps,
        notes=data.get("notes"),
        source_md5=source_md5,
        size_m2_min=data.get("size_m2_min"),
        size_m2_max=data.get("size_m2_max"),
        type_ranges_json=encode_type_ranges(data),
        units_json=encode_units(data),
        commit=commit,
    )


def resolve_currency(dev_slug: str, drive_file_id: str,
                     llm_currency: str | None, pps: dict) -> str | None:
    """Resolve the currency for a price/sqm extraction.

    Priority:
      1. Reuse the currency detected by a current, non-vision-only extraction
         for the same document.
      2. Post-check: if the LLM's price/sqm magnitude is implausible for the
         currency it guessed, flag it (e.g. ~$258/m2 in USD is almost certainly
         a sq-ft / wrong-currency artifact). We don't silently rewrite — we
         return the reused currency and let the caller decide.
      3. Fall back to the LLM's own guess.

    Returns (currency, warning) where warning is a human note if the LLM's
    guess looks inconsistent with the reused currency.
    """
    # 1. Reuse extract_info's currency for the same file, if present.
    reused = None
    try:
        from . import document_reads
        doc = db.get_document_by_drive_id(dev_slug, drive_file_id)
        ext = document_reads.matching_extraction(doc) if doc else None
        data = (ext or {}).get("data") or {}
        detected = _reader_currency(data.get("currency"))
        if (detected and data.get("listing_type_basis") != "unverified_vision_only"
                and not extract_info.legacy_vision_only_matches(dev_slug, [doc], [ext])):
            reused = detected
    except Exception:
        reused = None

    llm = _reader_currency(llm_currency)

    # 2. Post-check: magnitude sanity. A price/sqm that is absurdly low for
    #    USD (e.g. < 500) or absurdly high for MXN (e.g. > 500k) suggests the
    #    currency was mis-detected (often a sq-ft vs m2 or unit-price vs
    #    price/sqm confusion).
    warning = None
    if llm:
        vals = [v for v in pps.values() if isinstance(v, (int, float)) and v > 0]
        if vals:
            med = sorted(vals)[len(vals) // 2]
            if llm == "USD" and med < 500:
                warning = (f"price/sqm ~{med:,.0f} USD/m2 is implausibly low — "
                           "currency may be mis-detected (sq-ft or wrong unit)")
            elif llm == "MXN" and med > 500_000:
                warning = (f"price/sqm ~{med:,.0f} MXN/m2 is implausibly high — "
                           "currency may be mis-detected")

    # 3. Decide: reuse wins if we have it; else LLM guess.
    if reused:
        return reused, warning
    return llm or "unknown", warning


def apply_reader_currency(result: dict, dev_slug: str,
                          drive_file_id: str) -> str | None:
    """Set ``result["currency"]`` for storage; returns a warning or None.

    The store path's one currency decision, so the `price_sqm.currency` column,
    the envelope and the history row all carry the same code:

    - a currency the reader quoted from the document (``currency_basis``
      "printed" with a named currency) always wins, and so does the reader's
      currency when its unit prices were converted into it or every priced
      unit row names it;
    - when the reader's currency is only inferred or unknown, the older
      `extract_info` currency for the same file may fill in (`resolve_currency`)
      and the basis stays "inferred".
    """
    reader = _reader_currency(result.get("currency"))
    pps = result.get("price_per_sqm") or {}
    unit_currencies = {
        _reader_currency(unit.get("currency"))
        for unit in (result.get("units") or [])
        if isinstance(unit, dict) and _unit_price(unit.get("price")) is not None}
    if reader and (result.get("units_converted") or result.get("units_price_held")
                   or unit_currencies == {reader}):
        # The unit prices were converted into (or held against) this currency,
        # or the reader named it on every priced row: another document's
        # currency cannot relabel them.
        _, warning = resolve_currency(dev_slug, drive_file_id, reader, pps)
        result["currency"] = reader
        return warning
    if result.get("currency_basis") == "printed" and reader:
        _, warning = resolve_currency(dev_slug, drive_file_id, reader, pps)
        result["currency"] = reader
        return warning
    currency, warning = resolve_currency(
        dev_slug, drive_file_id, result.get("currency"), pps)
    result["currency"] = currency
    return warning


def capture_history(dev_slug: str, dev_name: str | None, drive_file_id: str,
                    zone: str | None, location: str | None, currency: str | None,
                    pps: dict, notes: str | None = None,
                    source_md5: str | None = None,
                    captured_at: str | None = None,
                    size_m2_min: float | None = None,
                    size_m2_max: float | None = None,
                    type_ranges_json: str | None = None,
                    units_json: str | None = None, *, commit: bool = True) -> None:
    """Append a price/sqm snapshot to history (for charts / quant analysis).

    Callers decide whether a snapshot is warranted (e.g. only when the value
    changed vs the last snapshot for this file). Each row is timestamped and
    stamped with the dev's zone/location so we can aggregate "avg 1-bed
    price/m2 in Playa del Carmen" over time.
    """
    db.capture_price_sqm_history(
        dev_slug, dev_name, drive_file_id, zone, location, currency,
        pps, notes=notes, source_md5=source_md5, captured_at=captured_at,
        size_m2_min=size_m2_min, size_m2_max=size_m2_max,
        type_ranges_json=type_ranges_json, units_json=units_json, commit=commit,
    )
