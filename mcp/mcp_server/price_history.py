# -*- coding: utf-8 -*-
"""The price of a development over time, as published.

A listing's price is one number at one moment. The same project's earlier price
is the only figure on the page that says something about the *market* rather than
about the developer: whether asking prices for this building went up, held, or were
cut. That is what gets shown, so the record has to be as trustworthy as the price
itself.

**Only an approved publication is history.** A scan's figure is a reading that may
be retried, corrected and overwritten within the hour; comparing two scans would
draw a line through the extractor's noise. A revision is the fact set a person (or
the publication gate) stood behind, so each one appends at most one row.

**Two currencies, each honest.** The developer quotes a price in MXN or USD. That
figure is kept exactly as delivered. The converted figure is stored beside it with
the rate used on that day, so a reader can convert without pretending the rate
never moved. The old table (`price_sqm_history`) mixes a fresh extraction with an
old price list and re-converts on every scan, which produced a line that wandered
daily while nothing changed; that is why this one records a rate.

**A row is written only when the price moved**, compared on the source range and
the per-typology figures — not on the conversion. A rate that drifts is not a
price change. The first publication writes the baseline row.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from . import currency, db, normalize

log = logging.getLogger(__name__)

TABLE = "listing_price_history"
# The day a point is dated by: its price list's stated date, and only for rows
# written before that was recorded, the day it was approved.
_EFFECTIVE_DATE = "COALESCE(NULLIF(sheet_date, ''), substr(approved_at, 1, 10))"


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number > 0 else None


def typologies(payload: dict) -> dict[str, float]:
    """Price per m² by unit type, from the payload's own shape, in any spelling.

    `price_per_sqm` has appeared as `{"values": {...}, "currency": "USD"}`,
    `{"usd": {...}}` and as a flat map over the years of this pipeline, and a
    consumer must read what was published, not what today's writer would emit.
    """
    per_sqm = payload.get("price_per_sqm") or {}
    values = {}
    if isinstance(per_sqm, dict):
        raw = per_sqm.get("values") or per_sqm.get("usd")
        if isinstance(raw, dict):
            values = raw
        else:
            # A flat map of unit type -> figure, possibly with scalar keys
            # ("currency", "notes") beside it.
            values = {key: value for key, value in per_sqm.items()
                      if isinstance(value, (int, float))}
    clean = {}
    for key, value in (values or {}).items():
        number = _number(value)
        if number is not None:
            clean[str(key)] = round(number, 2)
    return clean


# Price per m² bands in this market (Quintana Roo). They do not overlap at any
# plausible exchange rate (~17-21 MXN/USD), so the magnitude decides the currency
# where the label is missing ("unknown" on 84 revisions) or wrong (dk-42 once
# published 94,437 labelled USD). Anything outside both bands is a misread — a
# "$4/m²" general figure, a total price in the per-m² slot — and is dropped.
PER_SQM_BANDS = {"USD": (1_000.0, 15_000.0), "MXN": (20_000.0, 300_000.0)}
# Markers `price_sqm.extract_price_data` appends to a row's notes when its
# per-m² figures were computed from transcribed unit rows instead of estimated
# by the model. A point is `computed` only when every figure it records comes
# from such a row; anything else is a legacy `estimate` and is never displayed.
COMPUTED_MARKERS = ("computed from units", "deterministic markdown price/sqm")
# A typology is only compared when both points rest on at least this many units
# of it. A single apartment's price per m² is an anecdote about that apartment,
# not a price level for the development: bespoke's "−19.5%" compared one
# apartment with another. Points whose counts are unknown (the deterministic
# markdown table path) cannot prove the threshold and are excluded too.
MIN_UNITS_PER_TYPOLOGY = 3
# A step larger than this in one typology between consecutive approvals is far
# more likely a misread than a repricing; it is kept but marked, and left out of
# the headline change (owner decision 2026-12-06).
SUSPECT_STEP = 0.40
# Re-reading one unchanged price list gives price-per-m² figures up to ~4-5%
# apart (woha's 09-03 sheet: 116,404 then 121,377 MXN/m²), because the figure is
# the model's "typical unit" reading of a table. A change smaller than this is
# not distinguishable from that variation and is reported as no clear change.
NOISE_FLOOR_PCT = 5.0


def source_documents(payload: dict) -> list[str]:
    """The price lists a revision was built from: "name | date", sorted.

    A price changes when the developer issues a new sheet. This is what makes a
    point a point: a second reading of the same sheet is never a new price.
    """
    documents = payload.get("documents") or {}
    found = set()
    for group in ("primary", "secondary"):
        for doc in documents.get(group) or []:
            if doc.get("type") == "price_list":
                name = " ".join(str(doc.get("name") or doc.get("title") or "").split())
                found.add(f"{name} | {str(doc.get('modified') or '')[:10]}")
    return sorted(found)


def split_source(entry: str) -> tuple[str, str]:
    """Split a source_documents entry into its drive name and stated date."""
    name, separator, date = str(entry).rpartition(" | ")
    if not separator:
        return " ".join(str(entry).split()), ""
    return " ".join(name.split()), date.strip()[:10]


def document_for(docs: list[dict], name: str, date: str) -> tuple[dict | None, str]:
    """The document a source names, or why it cannot be resolved to one.

    ``documents`` holds the *current* version of each Drive file. A source
    resolves only when the file still carries the modified date the approval
    stated; a name that now has a different date is a file that was replaced
    after that approval, and the sheet it then held no longer exists here. The
    current file is never substituted for it.
    """
    matches = [doc for doc in docs
               if " ".join(str(doc.get("drive_name") or "").split()) == name]
    if not matches:
        return None, "no_document"
    if not date:
        # A source that states no date cannot be tied to a version of the file.
        return None, "replaced"
    exact = [doc for doc in matches
             if str(doc.get("modified_time") or "")[:10] == date]
    # Two files with the same name and date are two different files: the
    # approval read one of them and there is no way to tell which.
    return (exact[0], "ok") if len(exact) == 1 else (None, "replaced")


def _source_entry(doc: dict) -> str:
    return (f"{' '.join(str(doc.get('drive_name') or '').split())} | "
            f"{str(doc.get('modified_time') or '')[:10]}")


def point_sheet(dev_slug: str, sources: list[str],
                docs: list[dict]) -> tuple[str | None, dict | None, str]:
    """The one price list a point stands for, and its document when it survives.

    ``source_documents`` lists every price list the development had at that
    approval, so it does not say which sheet the figures came from: the newest
    stated date does. When several sources share it, the choice is the
    catalogue's own for a listing's price sheet (the newest sheet whose currency
    can be read — never one preferred for its currency), so a point and a
    listing agree.

    Returns the chosen ``"name | date"`` entry, its document when it can be
    resolved, and the resolution reason. The entry is the point's identity even
    when the file itself was replaced; the backfill treats anything but ``ok``
    as unreadable, while the approval writer still records the sheet its price
    was approved from.
    """
    dated = [(name, date) for name, date in map(split_source, sources) if date]
    if not dated:
        return None, None, "no_document"
    newest = max(date for _name, date in dated)
    tied = [(name, date) for name, date in dated if date == newest]
    resolved = []
    reasons = set()
    for name, date in tied:
        doc, reason = document_for(docs, name, date)
        reasons.add(reason)
        if doc is not None:
            resolved.append(doc)
    if not resolved:
        # The stated date still dates the point; with no surviving file the
        # entry is chosen deterministically for the record.
        name, date = sorted(tied)[0]
        return (f"{name} | {date}", None,
                "replaced" if "replaced" in reasons else "no_document")
    if len(resolved) == 1:
        return _source_entry(resolved[0]), resolved[0], "ok"

    from . import catalog

    # Only a row whose document still exists may speak for it; the storage
    # accessor also returns rows of removed files, whose currency is not
    # evidence about this sheet.
    currency = {row.get("drive_file_id"): row.get("currency")
                for row in db.price_sqm_candidates(dev_slug)}
    candidates = [{
        "drive_file_id": doc.get("drive_file_id"),
        "data": {"currency": currency.get(doc.get("drive_file_id"))},
        "modified_time": str(doc.get("modified_time") or ""),
        "document": doc,
    } for doc in resolved]
    chosen = catalog._preferred_price_list(candidates,
                                           lambda item: item["modified_time"])
    doc = chosen["document"]
    return _source_entry(doc), doc, "ok"


def point_date(row: dict) -> str:
    """The day a point is dated by: its price list's date, else its approval."""
    return str(row.get("sheet_date") or row.get("approved_at") or "")[:10]


def per_sqm_currency(value: float) -> str | None:
    for code, (low, high) in PER_SQM_BANDS.items():
        if low <= value <= high:
            return code
    return None


def per_sqm_points(payload: dict) -> dict[str, dict]:
    """Each typology's price per m²: {type: {value, currency, usd}} — clean only."""
    out = {}
    for key, value in typologies(payload).items():
        code = per_sqm_currency(value)
        if code is None:
            continue
        usd = currency.convert(value, code, "USD")
        out[key] = {"value": round(value, 2), "currency": code,
                    "usd": round(usd, 2) if usd is not None else None}
    return out


def is_computed_notes(notes: Any) -> bool:
    """Whether a price_sqm row's notes say its figures were computed."""
    text = str(notes or "").lower()
    return any(marker in text for marker in COMPUTED_MARKERS)


def unit_counts_from_notes(notes: Any) -> dict[str, int] | None:
    """The per-type unit counts stated by a "computed from units" note."""
    text = str(notes or "")
    match = re.search(r"computed from units(?:\s*\(vision\))?\s*:", text, re.I)
    if not match:
        return None
    detail = text[match.end():].split("|", 1)[0]
    counts: dict[str, int] = {}
    for part in detail.split(","):
        key, separator, value = part.strip().partition("=")
        if not separator:
            continue
        try:
            number = int(value.strip())
        except ValueError:
            continue
        # Notes name the canonical type ("2_bed"); the stored price_per_sqm
        # uses the price_sqm column ("price_2_bed"). Keep one key space.
        counts[db.UNIT_TYPE_TO_COL.get(key.strip(), key.strip())] = number
    return counts or None


def _stored_rows_newest_first(dev_slug: str) -> list[dict]:
    """A development's stored price/sqm rows, newest source first.

    Attribution only: this is what a recorded point's figure may be traced back
    to, never a figure that is served. The document timestamp is preferred over
    the extraction timestamp, which records when a reading ran, not when its
    sheet was published.
    """
    usable = [
        row for row in db.get_price_sqm_for_dev(dev_slug)
        if str(row.get("source_relevance") or "").strip().lower() not in ("review", "mismatch")
    ]

    def recency(row: dict) -> tuple[int, str, str]:
        source_time = str(row.get("source_modified_time") or "")
        updated_time = str(row.get("updated_at") or "")
        return (1 if source_time else 0, source_time or updated_time, updated_time)

    return sorted(usable, key=recency, reverse=True)


def _point_source_sets(dev_slug: str) -> list[dict[str, dict]]:
    """Candidate row for each price/sqm column, most trustworthy set first.

    A point is a historical record, not the served price: the figures were read
    from the list that was current when it was published. The served list is
    therefore tried first — its columns are one list's own figures — and the
    stored rows are the fallback that attributes a point recorded before a newer
    sheet replaced its own (backfill and `recompute`). Neither set serves a
    price; `price_sqm.current_prices` alone does that.
    """
    from . import price_sqm as price_sqm_module

    sets: list[dict[str, dict]] = []
    rows = price_sqm_module.current_rows(dev_slug)
    if rows:
        sets.append({column: rows[0] for column in db.PRICE_SQM_COLUMNS})
    by_column: dict[str, dict] = {}
    for row in _stored_rows_newest_first(dev_slug):
        for column in db.PRICE_SQM_COLUMNS:
            if row.get(column) is not None:
                by_column.setdefault(column, row)
    if by_column:
        sets.append(by_column)
    return sets


def method_for(dev_slug: str, points: dict) -> tuple[str, dict | None]:
    """Whether every recorded figure is computed, and its per-type unit counts.

    A figure whose source row is missing, carries no computed marker, or no
    longer holds the recorded value cannot be attributed: the whole point is
    then a legacy estimate.
    """
    for sources in _point_source_sets(dev_slug):
        counts: dict[str, int] = {}
        attributed = True
        for key, point in points.items():
            row = sources.get(key)
            if row is None or not is_computed_notes(row.get("notes")):
                attributed = False
                break
            try:
                if round(float(row.get(key)), 2) != round(float(point.get("value")), 2):
                    attributed = False
                    break
            except (TypeError, ValueError):
                attributed = False
                break
            for unit_type, number in (unit_counts_from_notes(row.get("notes")) or {}).items():
                counts[unit_type] = number
        if attributed:
            return "computed", (counts or None)
    return "estimate", None


def _median(values: list[float]) -> float | None:
    values = sorted(values)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def _enough_units(counts: dict | None, key: str) -> bool:
    """Whether a point's counts state at least MIN_UNITS_PER_TYPOLOGY for a type.

    Missing counts are unknown, not zero: a point that cannot say how many units
    it rests on cannot enter a comparison either.
    """
    number = (counts or {}).get(key)
    return isinstance(number, (int, float)) and number >= MIN_UNITS_PER_TYPOLOGY


def per_sqm_change(before: dict, now: dict, *,
                   before_counts: dict | None = None,
                   now_counts: dict | None = None) -> dict:
    """Change between two points, per typology comparable in both.

    Returns the median change in the developer's own currency (`native`), the
    same in USD at each point's stored rate (`usd`), and the typologies whose
    step is too large to trust (`suspect`).

    A typology enters the comparison only when both points rest on at least
    ``MIN_UNITS_PER_TYPOLOGY`` units of it. One apartment's figure says what
    that apartment costs, not what the development's price level did; unknown
    counts cannot prove the threshold and are excluded too. With no qualifying
    typology both changes are ``None``.

    A step over ``SUSPECT_STEP`` is flagged and kept OUT of the median. This is
    an owner decision (2026-12-06): a >40% move in one typology between two
    price lists is more likely a misread or a reclassified unit than a market
    move, and one such step must not become the headline. The flag lists it on
    the point, so a reader still sees which typology moved and by how much.
    `compared` counts only the typologies that entered the median.
    """
    native, usd, suspect = [], [], []
    for key, point in now.items():
        prior = before.get(key)
        if not prior or prior.get("currency") != point.get("currency") or not prior.get("value"):
            continue
        if not _enough_units(before_counts, key) or not _enough_units(now_counts, key):
            continue
        step = (point["value"] - prior["value"]) / prior["value"]
        if abs(step) > SUSPECT_STEP:
            suspect.append(key)
            continue
        native.append(step)
        if prior.get("usd") and point.get("usd"):
            usd.append((point["usd"] - prior["usd"]) / prior["usd"])
    pct = lambda v: round(v * 100, 2) if v is not None else None
    return {"native": pct(_median(native)), "usd": pct(_median(usd)),
            "compared": len(native), "suspect": suspect}


def snapshot(dev: dict, payload: dict) -> dict:
    """What a published payload says about this development's price."""
    structured = payload.get("structured") or {}
    source = " ".join(str(structured.get("price_range", dev.get("price_range")) or "").split())
    parsed = normalize.parse_price_range(source) if source else {}
    source_currency = (
        str(structured.get("currency") or parsed.get("currency") or "").strip().upper()
    )
    per_sqm = payload.get("price_per_sqm") or {}
    typed_currency = str((per_sqm.get("currency") if isinstance(per_sqm, dict) else "") or "").upper()
    # A per-sqm currency relabels the price only when the price itself states
    # none. dk-42 published "276,366.83 - 325,315.97 USD" with a per-sqm currency
    # of "unknown"; taking the latter would have converted the dollars as pesos.
    if not source_currency and typed_currency in currency.SUPPORTED:
        source_currency = typed_currency
    low = _number(parsed.get("min"))
    high = _number(parsed.get("max")) or low
    usd_low = usd_high = None
    rate = None
    if low is not None and source_currency in currency.SUPPORTED:
        rate = currency.get_rate(source_currency)
        usd_low = currency.convert(low, source_currency, "USD")
        usd_high = currency.convert(high, source_currency, "USD") if high is not None else None
    return {
        "price_range": source or None,
        "currency": source_currency or None,
        "price_min": low,
        "price_max": high,
        "price_min_usd": round(usd_low, 2) if usd_low is not None else None,
        "price_max_usd": round(usd_high, 2) if usd_high is not None else None,
        "exchange_rate": rate,
        "price_per_sqm": per_sqm_points(payload),
        "source_documents": source_documents(payload),
        "size_m2_min": _number(structured.get("size_m2_min") or payload.get("size_m2_min")),
        "size_m2_max": _number(structured.get("size_m2_max") or payload.get("size_m2_max")),
    }


def _last(dev_slug: str, *, method: str | None = None) -> dict | None:
    clause = " AND method=?" if method else ""
    params = (dev_slug, method) if method else (dev_slug,)
    row = db.get_conn().execute(
        f"SELECT * FROM {TABLE} WHERE dev_slug=?{clause} "
        f"ORDER BY {_EFFECTIVE_DATE} DESC, approved_at DESC, id DESC LIMIT 1",
        params,
    ).fetchone()
    return dict(row) if row else None


def previous_point(dev_slug: str, date: str, *,
                   method: str = "computed") -> dict | None:
    """The last point on or before a date, in price-list date order.

    Used by the backfill to apply the writer's "unchanged figures are not a new
    point" rule: the point a computed sibling is compared with is the one the
    series places immediately before it.
    """
    row = db.get_conn().execute(
        f"SELECT * FROM {TABLE} WHERE dev_slug=? AND method=? "
        f"AND {_EFFECTIVE_DATE} <= ? "
        f"ORDER BY {_EFFECTIVE_DATE} DESC, approved_at DESC, id DESC LIMIT 1",
        (dev_slug, method, date),
    ).fetchone()
    return dict(row) if row else None


def _native(points: dict) -> dict:
    return {key: (point.get("currency"), point.get("value")) for key, point in points.items()}


def _changed(before: dict | None, now: dict) -> bool:
    """Whether a point's price per m² moved, in the developer's own currency.

    The range is not compared: it moves when units sell out or a phase is added,
    which says what is left, not what it costs. Conversion drift is not compared
    either: a rate that moves is not a repricing.

    The same price lists as the last point are a re-reading, never a new price,
    even when the extracted figures wobble. With a different sheet, the figures
    (and the unit counts they rest on) decide: a sheet re-issued under a new
    name with the same prices and the same counts is the same point (polo-5ta's
    November sheet equalled September's to the cent).
    """
    if before is None:
        return True
    try:
        prior = json.loads(before.get("price_per_sqm") or "{}")
        prior_sources = json.loads(before.get("source_documents") or "[]")
        prior_counts = json.loads(before.get("unit_counts") or "null")
    except ValueError:
        return True
    # Same price lists as the last point: a re-reading, not a new price, even
    # when the extracted figures wobble.
    if now["source_documents"] and now["source_documents"] == prior_sources:
        return False
    if _native(prior) != _native(now["price_per_sqm"]):
        return True
    # The same per-m² figures from a different unit mix are a different point.
    now_counts = now.get("unit_counts")
    return (prior_counts is not None and now_counts is not None
            and prior_counts != now_counts)


def record(dev_slug: str, payload: dict, *, approved_at: str,
           revision_id: int | None = None) -> dict | None:
    """Append this approval's price if it differs from the last recorded one."""
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    now = snapshot(dev, payload)
    if not now["price_per_sqm"]:
        # No trustworthy price per m² was published: nothing comparable to
        # chart. The range alone is not a price point (see `_changed`).
        return None
    # One point, one sheet: record the newest dated price list the approval
    # carried, exactly as the backfill selects it, and date the point by it.
    source, _document, _reason = point_sheet(
        dev_slug, now["source_documents"], db.get_documents(dev_slug))
    sheet_date = split_source(source)[1] if source else ""
    if source:
        now["source_documents"] = [source]
    method, unit_counts = method_for(dev_slug, now["price_per_sqm"])
    now["unit_counts"] = unit_counts
    # A computed point is compared with the last computed point, not with a
    # legacy estimate: otherwise the first computed reading of an unchanged
    # sheet would be suppressed by an estimate for that same sheet. Estimates
    # keep the old whole-series comparison so a re-reading is still not a point.
    before = _last(dev_slug, method="computed") if method == "computed" \
        else _last(dev_slug)
    if not _changed(before, now):
        return None
    change = {"native": None, "usd": None, "compared": 0, "suspect": []}
    # Only computed points form the displayed series, so an estimate's change
    # is not meaningful and is left empty.
    if before and method == "computed":
        try:
            change = per_sqm_change(
                json.loads(before.get("price_per_sqm") or "{}"),
                now["price_per_sqm"],
                before_counts=json.loads(before.get("unit_counts") or "null"),
                now_counts=unit_counts)
        except ValueError:
            pass
    conn = db.get_conn()
    cursor = conn.execute(
        f"""INSERT INTO {TABLE}
              (dev_slug, approved_at, revision_id, price_range, currency,
               price_min, price_max, price_min_usd, price_max_usd, exchange_rate,
               price_per_sqm, size_m2_min, size_m2_max,
               change_pct, change_pct_usd, compared_typologies, suspect_typologies,
               source_documents, method, unit_counts, sheet_date)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (dev_slug, approved_at, revision_id, now["price_range"], now["currency"],
         now["price_min"], now["price_max"], now["price_min_usd"], now["price_max_usd"],
         now["exchange_rate"], json.dumps(now["price_per_sqm"], sort_keys=True),
         now["size_m2_min"], now["size_m2_max"],
         change["native"], change["usd"], change["compared"],
         json.dumps(change["suspect"]), json.dumps(now["source_documents"]),
         method, json.dumps(unit_counts, sort_keys=True) if unit_counts else None,
         sheet_date or None),
    )
    conn.commit()
    return {**now, "id": cursor.lastrowid, "approved_at": approved_at,
            "sheet_date": sheet_date or None,
            "change_pct": change["native"], "change_pct_usd": change["usd"],
            "suspect_typologies": change["suspect"], "method": method,
            "unit_counts": unit_counts}


def _current_sheet(item: dict, documents: list[dict]) -> bool:
    """Legacy approvals identify a sheet by name/day, without a content hash.

    Require one surviving version already exported at approval. A same-day
    replacement or a newer local export cannot stand in for that reading.
    """
    from . import freshness

    sources = item["source_documents"]
    if not isinstance(sources, list) or len(sources) != 1:
        return False
    name, day = split_source(sources[0])
    if not name or (item.get("sheet_date") and item["sheet_date"] != day):
        return False
    doc, _reason = document_for(documents, name, day)
    if not doc or not db.is_price_document(doc):
        return False
    # These legacy points hold neither a Drive ID nor a revision timestamp.
    # A Workspace export date alone cannot identify the approved sheet.
    if not doc.get("md5"):
        return False
    approved = freshness._parse(item["approved_at"])
    modified = freshness._parse(doc["modified_time"])
    exported = freshness._parse(doc["extracted_at"])
    return bool(approved and modified and exported and max(modified, exported) <= approved)


def history(dev_slug: str) -> list[dict]:
    """Surviving approved readings, oldest first. The audit table stays intact."""
    from . import freshness, price_sqm

    if (freshness.state_for(dev_slug)["state"] == freshness.EXPIRED
            or price_sqm.history_withheld(dev_slug)):
        return []
    rows = db.get_conn().execute(
        f"SELECT * FROM {TABLE} WHERE dev_slug=? "
        f"ORDER BY {_EFFECTIVE_DATE}, approved_at, id", (dev_slug,)
    ).fetchall()
    documents = db.price_documents(dev_slug) if rows else []
    out = []
    previous = None
    for row in rows:
        item = dict(row)
        for key, default in (("price_per_sqm", {}), ("suspect_typologies", []),
                             ("source_documents", []), ("unit_counts", None)):
            try:
                item[key] = json.loads(item.get(key) or json.dumps(default))
            except ValueError:
                item[key] = default
        if not _current_sheet(item, documents):
            continue
        # Stored changes may compare against a since-withdrawn point.
        if item["method"] == "computed":
            change = per_sqm_change(
                previous["price_per_sqm"] if previous else {}, item["price_per_sqm"],
                before_counts=previous.get("unit_counts") if previous else None,
                now_counts=item["unit_counts"])
            item.update(change_pct=change["native"], change_pct_usd=change["usd"],
                        compared_typologies=change["compared"],
                        suspect_typologies=change["suspect"])
            previous = item
        out.append(item)
    return out


def _displayable_typologies(rows: list[dict]) -> dict[str, list[dict]]:
    """The typologies a page may chart, and the points that can show them.

    A typology is displayable only when at least two points each rest on at
    least ``MIN_UNITS_PER_TYPOLOGY`` units of it. One point, or one apartment,
    cannot show a trend; unknown counts cannot prove the threshold.
    """
    by_key: dict[str, list[dict]] = {}
    for row in rows:
        counts = row.get("unit_counts") or {}
        for key in (row.get("price_per_sqm") or {}):
            if _enough_units(counts, key):
                by_key.setdefault(key, []).append(row)
    return {key: entries for key, entries in by_key.items() if len(entries) >= 2}


def summary(dev_slug: str) -> dict:
    """What a listing page shows: price per m² by typology, first to last.

    Only `computed` points are shown. Legacy estimates stay in the table for
    the record, but they were built from the model's own per-m² reading and
    must not draw a line or move a headline. The headline is the median change
    across typologies comparable in both the first and the last computed point;
    with fewer than two computed points, or with no typology resting on enough
    units in both, there is no change to report. Steps marked suspect are
    excluded from the headline and listed in the point's own
    `suspect_typologies`, so one misread price list does not read as a market move.

    `displayable_points` counts the computed points that share at least one
    qualifying typology with another point: the series a page may chart. A
    point dated by a sheet and resting on enough units is the only kind that can
    show a price move.
    """
    rows = [row for row in history(dev_slug) if row.get("method") == "computed"]
    if not rows:
        return {}
    first, last = rows[0], rows[-1]
    trusted = [row for row in rows if not row["suspect_typologies"]]
    change = per_sqm_change(
        first["price_per_sqm"], last["price_per_sqm"],
        before_counts=first.get("unit_counts"),
        now_counts=last.get("unit_counts"),
    ) if len(rows) > 1 else {"native": None, "usd": None, "compared": 0, "suspect": []}
    displayable = _displayable_typologies(rows)
    series = {}
    for key, entries in displayable.items():
        for row in entries:
            point = row["price_per_sqm"][key]
            series.setdefault(key, []).append({
                "date": point_date(row), "sheet_date": row.get("sheet_date"),
                "approved_at": row["approved_at"], "value": point.get("value"),
                "currency": point.get("currency"), "usd": point.get("usd"),
                "suspect": key in row["suspect_typologies"],
            })
    displayable_points = len({id(row) for entries in displayable.values()
                              for row in entries})
    return {
        "first_at": point_date(first),
        "last_at": point_date(last),
        "change_pct": change["native"],
        "change_pct_usd": change["usd"],
        # Whether the change is larger than re-reading one sheet can produce.
        # A page shows a direction only when this is true; with one point there
        # is no change at all.
        "clear_change": ((change["native"] is not None
                          and abs(change["native"]) >= NOISE_FLOOR_PCT)
                         if len(rows) > 1 else None),
        "compared_typologies": change["compared"],
        "points": len(rows),
        # The same count the listing payload publishes: a consumer charts a
        # series only when there are at least two computed points, and it reads
        # this number, not the length of any one list.
        "computed_points": len(rows),
        # How many of those points can actually be charted: they share at least
        # one typology resting on MIN_UNITS_PER_TYPOLOGY units in both points.
        "displayable_points": displayable_points,
        "trusted_points": len(trusted),
        "per_sqm": series,
    }


def recompute_computed_changes(dev_slug: str) -> int:
    """Recompute change fields across a development's computed points.

    Used after a backfill inserts computed siblings: every computed point is
    compared with the computed point before it, exactly as the writer does, so
    the stored change always describes the series a page displays. Estimate
    rows are not touched.
    """
    conn = db.get_conn()
    rows = conn.execute(
        f"SELECT id, price_per_sqm, unit_counts FROM {TABLE} "
        f"WHERE dev_slug=? AND method='computed' "
        f"ORDER BY {_EFFECTIVE_DATE}, approved_at, id", (dev_slug,)).fetchall()
    previous = previous_counts = None
    for row in rows:
        try:
            points = json.loads(row["price_per_sqm"] or "{}")
            counts = json.loads(row["unit_counts"] or "null")
        except ValueError:
            points, counts = {}, None
        if previous is None:
            change = {"native": None, "usd": None, "compared": 0, "suspect": []}
        else:
            change = per_sqm_change(previous, points, before_counts=previous_counts,
                                    now_counts=counts)
        conn.execute(
            f"UPDATE {TABLE} SET change_pct=?, change_pct_usd=?, "
            "compared_typologies=?, suspect_typologies=? WHERE id=?",
            (change["native"], change["usd"], change["compared"],
             json.dumps(change["suspect"]), row["id"]))
        previous, previous_counts = points, counts
    conn.commit()
    return len(rows)


def backfill(*, apply: bool = False, logger=print) -> dict:
    """Record every approved revision in order, so the past is not lost.

    The revisions are the store of record: each carries the payload exactly as it
    was published, which is a more reliable history than any table written beside
    it at the time.
    """
    conn = db.get_conn()
    revisions = conn.execute(
        """SELECT id, dev_slug, payload_json, created_at FROM publication_revisions
           WHERE target='mcp' AND status='succeeded' ORDER BY dev_slug, created_at, id"""
    ).fetchall()
    written = skipped = failed = 0
    for revision in revisions:
        try:
            payload = json.loads(revision["payload_json"] or "{}")
        except ValueError:
            failed += 1
            continue
        if apply:
            result = record(revision["dev_slug"], payload,
                            approved_at=revision["created_at"], revision_id=revision["id"])
            written += int(result is not None)
            skipped += int(result is None)
        else:
            dev = db.get_development(revision["dev_slug"])
            now = snapshot(dev or {"slug": revision["dev_slug"]}, payload)
            if not now["price_per_sqm"]:
                skipped += 1
            else:
                written += 1
    logger(f"price history: revisions={len(revisions)} rows={'written' if apply else 'would write'}={written} "
           f"unchanged={skipped} unreadable={failed}")
    return {"revisions": len(revisions), "written": written, "skipped": skipped, "failed": failed}
