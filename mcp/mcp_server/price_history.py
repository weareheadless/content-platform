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
from typing import Any

from . import currency, db, normalize

log = logging.getLogger(__name__)

TABLE = "listing_price_history"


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
# A step larger than this in one typology between consecutive approvals is far
# more likely a misread than a repricing; it is kept but marked, and left out of
# the headline change.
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


def _median(values: list[float]) -> float | None:
    values = sorted(values)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def per_sqm_change(before: dict, now: dict) -> dict:
    """Change between two points, per typology present in both.

    Returns the median change in the developer's own currency (`native`), the
    same in USD at each point's stored rate (`usd`), and the typologies whose
    step is too large to trust (`suspect`).
    """
    native, usd, suspect = [], [], []
    for key, point in now.items():
        prior = before.get(key)
        if not prior or prior.get("currency") != point.get("currency") or not prior.get("value"):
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
    source = " ".join(str(structured.get("price_range") or dev.get("price_range") or "").split())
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


def _last(dev_slug: str) -> dict | None:
    row = db.get_conn().execute(
        f"SELECT * FROM {TABLE} WHERE dev_slug=? ORDER BY approved_at DESC, id DESC LIMIT 1",
        (dev_slug,),
    ).fetchone()
    return dict(row) if row else None


def _native(points: dict) -> dict:
    return {key: (point.get("currency"), point.get("value")) for key, point in points.items()}


def _changed(before: dict | None, now: dict) -> bool:
    """Whether a typology's price per m² moved, in the developer's own currency.

    The range is not compared: it moves when units sell out or a phase is added,
    which says what is left, not what it costs. Conversion drift is not compared
    either: a rate that moves is not a repricing.
    """
    if before is None:
        return True
    try:
        prior = json.loads(before.get("price_per_sqm") or "{}")
        prior_sources = json.loads(before.get("source_documents") or "[]")
    except ValueError:
        return True
    # Same price lists as the last point: a re-reading, not a new price, even
    # when the extracted figures wobble.
    if now["source_documents"] and now["source_documents"] == prior_sources:
        return False
    return _native(prior) != _native(now["price_per_sqm"])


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
    before = _last(dev_slug)
    if not _changed(before, now):
        return None
    change = {"native": None, "usd": None, "compared": 0, "suspect": []}
    if before:
        try:
            change = per_sqm_change(json.loads(before.get("price_per_sqm") or "{}"),
                                    now["price_per_sqm"])
        except ValueError:
            pass
    conn = db.get_conn()
    cursor = conn.execute(
        f"""INSERT INTO {TABLE}
              (dev_slug, approved_at, revision_id, price_range, currency,
               price_min, price_max, price_min_usd, price_max_usd, exchange_rate,
               price_per_sqm, size_m2_min, size_m2_max,
               change_pct, change_pct_usd, compared_typologies, suspect_typologies,
               source_documents)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (dev_slug, approved_at, revision_id, now["price_range"], now["currency"],
         now["price_min"], now["price_max"], now["price_min_usd"], now["price_max_usd"],
         now["exchange_rate"], json.dumps(now["price_per_sqm"], sort_keys=True),
         now["size_m2_min"], now["size_m2_max"],
         change["native"], change["usd"], change["compared"],
         json.dumps(change["suspect"]), json.dumps(now["source_documents"])),
    )
    conn.commit()
    return {**now, "id": cursor.lastrowid, "approved_at": approved_at,
            "change_pct": change["native"], "change_pct_usd": change["usd"],
            "suspect_typologies": change["suspect"]}


def history(dev_slug: str) -> list[dict]:
    """Every recorded price for a development, oldest first."""
    rows = db.get_conn().execute(
        f"SELECT * FROM {TABLE} WHERE dev_slug=? ORDER BY approved_at, id", (dev_slug,)
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        for key, default in (("price_per_sqm", {}), ("suspect_typologies", []),
                             ("source_documents", [])):
            try:
                item[key] = json.loads(item.get(key) or json.dumps(default))
            except ValueError:
                item[key] = default
        out.append(item)
    return out


def summary(dev_slug: str) -> dict:
    """What a listing page shows: price per m² by typology, first to last.

    The headline is the median change across typologies present in both the
    first and the last point, in the developer's own currency and in USD.
    Steps marked suspect are excluded from the headline, so one misread price
    list does not read as a market move.
    """
    rows = history(dev_slug)
    if not rows:
        return {}
    first, last = rows[0], rows[-1]
    trusted = [row for row in rows if not row["suspect_typologies"]]
    change = per_sqm_change(first["price_per_sqm"], last["price_per_sqm"]) \
        if len(rows) > 1 else {"native": None, "usd": None, "compared": 0, "suspect": []}
    series = {}
    for row in rows:
        for key, point in row["price_per_sqm"].items():
            series.setdefault(key, []).append({
                "approved_at": row["approved_at"], "value": point.get("value"),
                "currency": point.get("currency"), "usd": point.get("usd"),
                "suspect": key in row["suspect_typologies"],
            })
    return {
        "first_at": first["approved_at"],
        "last_at": last["approved_at"],
        "change_pct": change["native"],
        "change_pct_usd": change["usd"],
        # Whether the change is larger than re-reading one sheet can produce.
        # A page shows a direction only when this is true.
        "clear_change": (change["native"] is not None
                         and abs(change["native"]) >= NOISE_FLOOR_PCT),
        "compared_typologies": change["compared"],
        "points": len(rows),
        "trusted_points": len(trusted),
        "per_sqm": series,
    }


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
