# -*- coding: utf-8 -*-
"""
MCP Catalog — unified sync core.

Owns EVERYTHING about "is this development complete, and if not, fill it".
This is the single implementation of gap-detection + fill logic; the
orchestration scripts (scanner, smart re-extract, extract_price_data) are
thin triggers over it, so they can't drift from each other.

Fields covered per development:
  - price_range / price_sqm / unit surface — one 3-question LLM call per price list
  - amenities / description / unit_types / delivery — one full-doc LLM call
  - image captions           — vision, capped at IMAGE_CAPTION_MAX per dev
  - delivery                 — extracted from docs and written back to the
                               developments row (raw + derived date/status)

Design notes (hard-won, do NOT regress):
  1. NO_PRICE_SIZE_DATA marker is CONDITIONAL — only added when the source
     text genuinely lacks price OR size markers. A doc that HAS data but got
     an empty LLM result is a RETRYABLE failure, not no-data.
  2. Weak vision estimates are re-extracted (is_weak_price_sqm).
  3. Existing good values are never clobbered — only stored when needs_* was
     True for that field. _do_llm_extraction preserves an existing
     price_range/currency from the price path.
  4. no_price_range marker stops repeat attempts on docs with no range.
  5. Currency always goes through resolve_currency before storing price/sqm.
  6. price_sqm_history is captured only when values CHANGED (or on first
     fill = baseline), identically across every path.
"""
import logging
import re
import time
from pathlib import Path

from . import catalog, config, db, extract_info, extractor, image_caption, normalize, price_sqm
from . import webflow_service

log = logging.getLogger(__name__)

# Seconds to sleep between LLM calls (rate-limit politeness).
DELAY = float(config.__dict__.get("SMART_REX_DELAY", "0.5"))


# ── Gap detection ──────────────────────────────────────────────────────────

def _has_local_pdf(doc: dict) -> bool:
    """True if the doc has a local PDF the vision model can read directly."""
    lp = doc.get("local_path")
    return bool(lp) and Path(lp).exists() and str(lp).lower().endswith(".pdf")


def _vision_tried_for(slug: str, doc: dict) -> bool:
    """True if the vision model already had its one direct shot at this doc."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    return bool(ext and ext.get("data") and ext["data"].get("vision_tried"))


def _no_price_range_marked(slug: str, doc: dict) -> bool:
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    return bool(ext and ext.get("data") and ext["data"].get("no_price_range"))


def _no_price_size_marked(slug: str, doc: dict) -> bool:
    sqm = db.get_price_sqm(slug, doc["drive_file_id"])
    return bool(sqm and price_sqm.NO_PRICE_SIZE_MARKER in (sqm.get("notes") or ""))


def _mark_vision_tried(slug: str, doc: dict) -> None:
    """Record that the vision model got its one shot at this doc.

    Set after a one-time vision override so marker-blocked docs are retried
    exactly once via vision, then stay skipped (cost control). Preserves any
    price_range/currency the override managed to extract.
    """
    existing = extract_info.get_extraction(slug, doc["drive_file_id"])
    data = dict(existing["data"]) if existing and existing.get("data") else {}
    data["vision_tried"] = True
    extract_info.store_extraction(
        slug, doc["drive_file_id"], doc.get("doc_type"),
        data, config.LLM_TEXT_MODEL,
    )


def needs_price_range(slug: str, doc: dict) -> bool:
    """True if a price_list doc is missing price_range."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    if ext and ext.get("data"):
        if ext["data"].get("vision_tried"):
            # The vision model already had its one direct shot — no data was
            # recoverable. Skip (bounds vision spend on scanned PDFs).
            return False
        if ext["data"].get("no_price_range"):
            # The TEXT path found nothing. A scanned PDF may still be readable
            # to the vision model — allow ONE vision attempt, then skip.
            if _has_local_pdf(doc):
                return True
            return False
        pr = ext["data"].get("price_range")
        if pr and str(pr).strip() and str(pr) not in ("null", "None"):
            return False
    return True


def needs_price_sqm(slug: str, doc: dict) -> bool:
    """True if a price_list doc is missing price/sqm or surface values."""
    if _vision_tried_for(slug, doc):
        # Vision already had its one direct shot. If it recovered a price
        # range, the doc HAS price data — the price/sqm just wasn't computed
        # (e.g. an earlier bug in the vision path). Re-attempt so the doc gets
        # its price/sqm. Only skip when vision found NOTHING (no range, no
        # sqm) — that's a genuinely data-less doc and re-running is wasteful.
        ext = extract_info.get_extraction(slug, doc["drive_file_id"])
        has_range = bool(
            ext and ext.get("data")
            and (ext["data"].get("price_range") or "").strip()
            and str(ext["data"].get("price_range")) not in ("null", "None")
        )
        if not has_range:
            return False
    sqm = db.get_price_sqm(slug, doc["drive_file_id"])
    if sqm:
        has_price = False
        for col in db.PRICE_SQM_COLUMNS:
            if sqm.get(col) is not None:
                has_price = True
                break
        has_surface = (sqm.get("size_m2_min") is not None
                       or sqm.get("size_m2_max") is not None)
        if has_price:
            # Has a value — but re-extract weak vision estimates (rough
            # last-resort answers) or missing surface ranges.
            return price_sqm.is_weak_price_sqm(sqm) or not has_surface
        # A row marked NO_PRICE_SIZE_DATA was already determined to have no
        # prices/sizes — don't re-attempt it on every run (cost control),
        # UNLESS a scanned PDF could still be readable to the vision model
        # (one direct shot, then skip).
        if price_sqm.NO_PRICE_SIZE_MARKER in (sqm.get("notes") or ""):
            if _has_local_pdf(doc):
                return True
            return False
    return True


def needs_amenities(slug: str, doc: dict) -> bool:
    """True if an extractable doc is missing amenities."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    if ext and ext.get("data"):
        if ext["data"].get("no_amenities"):
            # The doc was already read in full and contained no amenities —
            # don't re-send it to the LLM on every smart re-extract run.
            return False
        am = ext["data"].get("amenities")
        if am and len(am) > 0:
            return False
    return True


def needs_description(slug: str, doc: dict) -> bool:
    """True if a doc is missing description."""
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    if ext and ext.get("data"):
        desc = ext["data"].get("description")
        if desc and len(desc) > 20:
            return False
    return True


def _doc_readable(doc: dict) -> bool:
    """True if a doc has a local source the extractor can read."""
    tp = doc.get("text_path")
    if tp and Path(tp).exists():
        return True
    lp = doc.get("local_path")
    return bool(lp) and Path(lp).exists()


def _financing_contributor(slug: str, doc: dict) -> bool:
    """True if this doc can still contribute a financing/payment plan.

    A brochure / price_list / financing_plan doc contributes when it is
    readable, hasn't already yielded a plan, and hasn't already been read and
    found no plan (the no_financing_plan marker).
    """
    if doc.get("doc_type") not in ("brochure", "price_list", "financing_plan"):
        return False
    if not _doc_readable(doc):
        return False
    ext = extract_info.get_extraction(slug, doc["drive_file_id"])
    data = dict(ext["data"]) if ext and ext.get("data") else {}
    if (data.get("financing_plan") or "").strip():
        return False
    if data.get("no_financing_plan"):
        return False
    return True


def needs_financing_plan(slug: str, doc: dict | None = None) -> bool:
    """True if a dev is still missing a financing plan worth trying to find.

    Financing plans ('esquema de pago') can live in a dedicated financing_plan
    doc, a brochure, or a price list. We extract from ALL of those, so a dev is
    considered missing financing only when NO contributing doc has one — that
    way a plan found in a brochure fills a dev whose financing_plan PDF was
    unreadable, and we never re-attempt a plan that truly doesn't exist.

    Once every readable contributing doc has been tried and found no plan (the
    no_financing_plan marker), this returns False so smart re-extract stops
    re-sending API requests for devs that genuinely have no payment plan.
    """
    docs = [doc for doc in db.get_documents(slug) if doc.get("publicly_shareable", 1)]
    for d in docs:
        if d.get("doc_type") not in ("brochure", "price_list", "financing_plan"):
            continue
        ext = extract_info.get_extraction(slug, d.get("drive_file_id"))
        data = dict(ext["data"]) if ext and ext.get("data") else {}
        if (data.get("financing_plan") or "").strip():
            return False  # a plan exists somewhere → filled
        if not data.get("no_financing_plan") and _doc_readable(d):
            return True  # at least one contributing doc is still untried
    return False


def needs_image_caption(doc: dict) -> bool:
    """True if an image doc is missing its caption."""
    if not (doc.get("mime_type") or "").startswith("image/"):
        return False
    caption = doc.get("caption")
    return not caption or not caption.strip()


# Keywords that mark a raw delivery string as a REAL delivery value (vs junk
# that should be re-extracted). Also any string containing a year counts.
_DELIVERY_KEYWORDS = (
    "inmediat", "now", "ready", "listo", "disponible",
    "pre-sale", "preventa", "pre sale", "entrega",
)


def _looks_like_delivery(raw: str) -> bool:
    """True if a raw delivery string is a usable delivery value.

    A year (e.g. "may-2026", "Q3 2027", "2027") or an explicit immediacy /
    pre-sale keyword marks a real delivery. Junk like "someday!!" is not a
    usable delivery and should be re-extracted from docs.
    """
    if not raw:
        return False
    if re.search(r"\d{4}", raw):
        return True
    low = raw.lower()
    return any(k in low for k in _DELIVERY_KEYWORDS)


def needs_delivery(dev: dict) -> bool:
    """True if the development has no usable raw delivery value.

    A raw value that is a REAL delivery (has a year or an explicit
    immediacy/pre-sale keyword) is considered filled; empty or junk values
    are worth trying to extract from docs.
    """
    raw = (dev.get("delivery") or "").strip()
    return not _looks_like_delivery(raw)


_LISTING_TYPE_SOURCE_TYPES = {"brochure", "price_list", "availability_map"}


def needs_listing_type(dev: dict, docs: list[dict] | None = None) -> bool:
    """Check whether a primary source still needs a resale/presale pass."""
    for doc in docs if docs is not None else db.get_documents(dev.get("slug")):
        if doc.get("doc_type") not in _LISTING_TYPE_SOURCE_TYPES or not _doc_readable(doc):
            continue
        extraction = extract_info.get_extraction(dev["slug"], doc.get("drive_file_id"))
        data = (extraction or {}).get("data") or {}
        fingerprint = doc.get("md5") or doc.get("modified_time")
        if (not data.get("listing_type_checked")
                or (fingerprint and data.get("listing_type_source_fingerprint") != fingerprint)):
            return True
    return False


# ── Shared store helpers ───────────────────────────────────────────────────

def _merge_price_range(slug: str, doc: dict, pr: str, currency: str | None) -> None:
    """Merge a found price_range into the existing extraction record."""
    existing = extract_info.get_extraction(slug, doc["drive_file_id"])
    data = dict(existing["data"]) if existing and existing.get("data") else {}
    data["price_range"] = pr
    data.pop("no_price_range", None)
    if currency and currency != "unknown":
        data["currency"] = currency
    extract_info.store_extraction(
        slug, doc["drive_file_id"], doc.get("doc_type"),
        data, config.LLM_TEXT_MODEL,
    )


def _mark_no_price_range(slug: str, doc: dict) -> None:
    """Mark a price_list doc as having no extractable price range."""
    existing = extract_info.get_extraction(slug, doc["drive_file_id"])
    data = dict(existing["data"]) if existing and existing.get("data") else {}
    data["no_price_range"] = True
    extract_info.store_extraction(
        slug, doc["drive_file_id"], doc.get("doc_type"),
        data, config.LLM_TEXT_MODEL,
    )


def _capture_history_if_changed(dev: dict, doc: dict, result: dict) -> bool:
    """Append a price/sqm history snapshot only when values changed.

    First fill = baseline snapshot. Unchanged re-runs get NO snapshot, so
    charts aren't polluted by OCR noise / unchanged re-extractions. Shared
    by every price path (scanner, smart scan, bulk) so all historise
    identically.
    """
    normalized = dict(result)
    price_sqm.normalize_size_range(normalized)
    pps = {k: v for k, v in (normalized.get("price_per_sqm") or {}).items()
           if v and v > 0}
    size_min = normalized.get("size_m2_min")
    size_max = normalized.get("size_m2_max")
    if not pps and size_min is None and size_max is None:
        return False
    slug = dev["slug"]
    drive_file_id = doc["drive_file_id"]
    prev = db.get_price_sqm(slug, drive_file_id)

    effective_pps = dict(pps)
    effective_size_min = size_min
    effective_size_max = size_max
    if prev:
        for key, col in db.UNIT_TYPE_TO_COL.items():
            if effective_pps.get(key) is None and prev.get(col) is not None:
                effective_pps[key] = prev[col]
        if effective_size_min is None:
            effective_size_min = prev.get("size_m2_min")
        if effective_size_max is None:
            effective_size_max = prev.get("size_m2_max")

    def _snapshot(currency: str | None) -> None:
        price_sqm.capture_history(
            slug, dev.get("name"), drive_file_id,
            zone=dev.get("zone"), location=dev.get("location"),
            currency=currency,
            pps=effective_pps,
            notes=normalized.get("notes"), source_md5=doc.get("md5"),
            size_m2_min=effective_size_min, size_m2_max=effective_size_max,
        )

    if prev is None:
        _snapshot(normalized.get("currency"))
        return True
    changed = any(
        (prev.get(col) or None) != (effective_pps.get(key) or None)
        for key, col in db.UNIT_TYPE_TO_COL.items()
    )
    changed = changed or (
        (prev.get("size_m2_min") or None) != (effective_size_min or None)
        or (prev.get("size_m2_max") or None) != (effective_size_max or None)
    )
    if changed:
        _snapshot(normalized.get("currency") or prev.get("currency"))
    return changed


def _apply_delivery(dev: dict, result: dict | None) -> bool:
    """Write a delivery extracted from a full-doc result back to the dev.

    Conservative (avoid churn between seed and doc sources):
      - nothing to write if the result has no delivery string;
      - never clobber an existing raw that is a REAL delivery (has a year or
        an explicit immediacy/pre-sale keyword);
      - otherwise persist the RAW string + derived date/status.
    """
    if not result:
        # The document was not read (no answer, or nothing to read).
        return False
    raw = (result.get("delivery") or "").strip()
    if not raw:
        return False
    current = (dev.get("delivery") or "").strip()
    if current:
        if raw.lower() == current.lower():
            return False
        if _looks_like_delivery(current):
            return False  # existing value is a real delivery — keep it
    db.set_development_delivery_raw(dev["slug"], raw)
    db.update_development_delivery(dev["slug"], *normalize.parse_delivery(raw))
    log.info(f"[{dev['slug']}] delivery set: {raw}")
    return True


def _apply_listing_type(dev: dict, listing_type: str | None,
                        evidence: list[dict] | None = None) -> bool:
    """Fill a generic/missing canonical type from a unanimous source result.

    Existing specific Resale/Presale/Rental values remain authoritative. A
    conflicting source result is recorded for review in the event stream, not
    used to silently flip the canonical listing.
    """
    normalized = extract_info.normalize_listing_type(listing_type)
    if normalized not in {"Resale", "Presale"}:
        return False
    current = extract_info.normalize_listing_type(dev.get("status"))
    if current in {"Resale", "Presale", "Rental"}:
        if current != normalized:
            db.record_change_event(
                "listing_type_source_conflict", "warning", "extraction",
                f"Source listing type conflicts with canonical type for {dev['slug']}",
                dev_slug=dev["slug"],
                details={"canonical": current, "source": normalized,
                         "evidence": evidence or []},
                dedupe_key=f"listing_type_conflict:{dev['slug']}:{current}:{normalized}",
            )
        return False
    if not db.update_development_fields(
        dev["slug"], {"status": normalized}, allow_empty=False,
    ):
        return False
    db.record_change_event(
        "listing_type_extracted", "info", "extraction",
        f"Source documents classified {dev['slug']} as {normalized}",
        dev_slug=dev["slug"],
        details={"listing_type": normalized, "evidence": evidence or []},
        dedupe_key=f"listing_type_extracted:{dev['slug']}:{normalized}",
    )
    log.info(f"[{dev['slug']}] listing type set from source: {normalized}")
    return True


def _do_listing_type_extraction(dev: dict, doc: dict) -> dict:
    """Persist source-rule listing classification without a full LLM pass."""
    slug = dev["slug"]
    existing = extract_info.get_extraction(slug, doc.get("drive_file_id"))
    data = dict((existing or {}).get("data") or {})
    text_path = doc.get("text_path")
    text = ""
    if text_path and Path(text_path).is_file():
        text = Path(text_path).read_text(encoding="utf-8", errors="ignore")
    data.update(extract_info._listing_type_facts(text))
    data["listing_type_checked"] = True
    data["listing_type_source_fingerprint"] = (
        doc.get("md5") or doc.get("modified_time")
    )
    extract_info.store_extraction(
        slug, doc["drive_file_id"], doc.get("doc_type"), data,
        (existing or {}).get("model") or "source_rules",
    )
    return data


# ── Fill helpers (the actual work) ─────────────────────────────────────────

def _do_price_data(dev: dict, doc: dict, force: bool = False,
                   force_sqm: bool = False) -> dict | None:
    """Fill missing price data with ONE LLM call (3 questions).

    The LLM answers price range, price/sqm, and unit surface range in a single
    call. Each is stored only if it was actually missing (or forced), so
    existing good values are never overwritten. Docs with no extractable data
    are marked so they aren't re-attempted on every run.

    force: re-extract BOTH fields even when data exists (bulk --force).
    force_sqm: re-extract price/sqm even when a value exists (scanner event
        path on a changed price list) but keep price_range gap-only — the
        scanner's full-doc pass owns range updates there.
    """
    slug = dev["slug"]
    text_path = doc.get("text_path")
    local_path = doc.get("local_path")
    has_text = bool(text_path) and Path(text_path).exists()
    if not has_text and not (local_path and Path(local_path).exists()):
        # Nothing to read: no text file AND no PDF for the vision fallback.
        return None
    extra_docs = [
        (d.get("doc_type"), d.get("text_path"))
        for d in db.get_documents(slug)
        if d.get("doc_type") in price_sqm.EXTRA_SIZE_DOC_TYPES
        and d.get("text_path") and Path(d["text_path"]).exists()
    ]
    needs_range = force or needs_price_range(slug, doc)
    needs_sqm = force or force_sqm or needs_price_sqm(slug, doc)
    if not (needs_range or needs_sqm):
        return None

    # One-time vision override: a doc the TEXT path marked no-data (garbled /
    # absent text), but with a local PDF the vision model can read directly.
    # Give it ONE direct vision shot, then record vision_tried so it stays
    # skipped (no unbounded expensive vision retries).
    override_vision = (
        not force and not force_sqm
        and _has_local_pdf(doc)
        and not _vision_tried_for(slug, doc)
        and (_no_price_range_marked(slug, doc) or _no_price_size_marked(slug, doc))
    )

    try:
        if override_vision:
            log.info(f"[{slug}] marker + PDF present — one-time vision price attempt: {doc.get('drive_name')}")
            result = price_sqm._extract_price_data_via_vision(
                dev.get("name") or slug, local_path)
            used_vision = True
        else:
            result = price_sqm._extract_price_sqm_with_fallback(
                dev.get("name") or slug, slug, text_path or "", extra_docs,
                pdf_path=local_path,
            )
            # The fallback goes to vision when the text file is missing OR when
            # the text path yielded no price data but a PDF exists (image-only
            # floormaps/scans). Detect that via the VISION_USED marker so the
            # attempt is bounded to one shot (mark vision_tried).
            used_vision = not has_text or (
                result is not None
                and price_sqm.VISION_USED_MARKER in (result.get("notes") or "")
            )
    except extractor.ProviderUnavailable:
        # No model answered. Leave the document unmarked so the next run asks
        # again; marking it would record a billing outage as "no price".
        log.warning(f"[{slug}] no vision provider answered; {doc.get('drive_name')} left for the next run")
        return None
    if not result:
        if used_vision:
            _mark_vision_tried(slug, doc)
        return None
    price_sqm.normalize_size_range(result)

    # 1. Price range — only if missing (or forced).
    if needs_range:
        pr = result.get("price_range")
        if pr and str(pr).strip() and str(pr) != "null":
            _merge_price_range(slug, doc, pr, result.get("currency"))
            log.info(f"[{slug}] price_range: {pr}")
        else:
            _mark_no_price_range(slug, doc)
            log.info(f"[{slug}] no price_range found — marked for skip")

    # 2. Price/sqm and unit surface — only if missing/weak (or forced).
    if needs_sqm:
        pps = {k: v for k, v in (result.get("price_per_sqm") or {}).items()
               if v and v > 0}
        if pps:
            currency, warning = price_sqm.resolve_currency(
                slug, doc["drive_file_id"],
                result.get("currency"), result.get("price_per_sqm") or {},
            )
            if warning:
                log.warning(f"[{slug}] {warning}")
            result["currency"] = currency
        else:
            # Only mark as permanently-no-data when the source genuinely lacks
            # price OR size data. If the doc HAS both but the LLM returned
            # empty, it's a retryable failure — leave it unmarked so it is
            # re-attempted next run instead of being skipped forever.
            src_text = (Path(text_path).read_text(encoding="utf-8", errors="ignore")
                        if text_path and Path(text_path).exists() else "")
            extra_texts = []
            for _doc_type, extra_path in extra_docs:
                try:
                    extra_texts.append(Path(extra_path).read_text(
                        encoding="utf-8", errors="ignore"))
                except Exception:
                    pass
            source_texts = [src_text, *extra_texts]
            has_p = any(price_sqm._text_has_price_markers(value)
                        for value in source_texts)
            has_s = any(price_sqm._text_has_size_markers(value)
                        for value in source_texts)
            if not (has_p and has_s):
                result["notes"] = (result.get("notes") or "") + f" | {price_sqm.NO_PRICE_SIZE_MARKER}"
        if pps or result.get("size_m2_min") is not None or result.get("size_m2_max") is not None:
            _capture_history_if_changed(dev, doc, result)
        price_sqm.store_price_sqm(
            slug, doc["drive_file_id"], result,
            source_md5=doc.get("md5"),
        )
        log.info(f"[{slug}] price/sqm: {pps}")
    if used_vision:
        _mark_vision_tried(slug, doc)
    return result


def _do_llm_extraction(dev: dict, doc: dict) -> dict | None:
    """Run full LLM extraction for amenities/description/unit_types/delivery.

    Preserves the price path's decisions on this doc:
      - existing price_range/currency (the price extraction call is authoritative);
      - the no_price_range marker — without it, a doc the price path already
        determined has no extractable range gets re-attempted EVERY run.
    """
    slug = dev["slug"]
    text_path = doc.get("text_path")
    local_path = doc.get("local_path")
    has_text = bool(text_path) and Path(text_path).exists()
    if not has_text and not (local_path and Path(local_path).exists()):
        return None
    doc_dict = {
        "doc_type": doc.get("doc_type"),
        "text_path": text_path,
        "local_path": local_path,
    }
    try:
        result = extract_info.extract_document_info(
            dev.get("name") or slug, doc_dict,
        )
    except extractor.ProviderUnavailable:
        log.warning(f"[{slug}] no vision provider answered; {doc.get('drive_name')} left for the next run")
        return None
    if result:
        result["listing_type_source_fingerprint"] = (
            doc.get("md5") or doc.get("modified_time")
        )
        # Negative markers — the full-doc pass just READ this doc, so if the
        # model found no financing plan and no amenities, record it. Without
        # these, gap detection re-sends the same doc to the LLM on every smart
        # re-extract run (unbounded API spend on unchanged files).
        if not (result.get("financing_plan") or "").strip():
            result["no_financing_plan"] = True
        if not result.get("amenities"):
            result["no_amenities"] = True
        existing = extract_info.get_extraction(slug, doc["drive_file_id"])
        if existing and existing.get("data"):
            edata = existing["data"]
            if edata.get("price_range"):
                # Keep the price path's authoritative price_range/currency.
                result["price_range"] = edata["price_range"]
                if edata.get("currency"):
                    result["currency"] = edata["currency"]
            elif not result.get("price_range") and edata.get("no_price_range"):
                # The price path already decided this doc has no extractable
                # range — do NOT let this store wipe that marker (the full-doc
                # result has no price_range, so the doc must stay skipped).
                result["no_price_range"] = True
            if edata.get("vision_tried"):
                # Preserve the one-time-vision flag too — this store must not
                # wipe it, or marker-blocked scanned PDFs get re-sent to the
                # vision model on every run (unbounded vision spend).
                result["vision_tried"] = True
        extract_info.store_extraction(
            slug, doc["drive_file_id"], doc.get("doc_type"),
            result, config.LLM_TEXT_MODEL,
        )
    return result


# ── Orchestration ──────────────────────────────────────────────────────────

def sync_development(dev: dict, dry_run: bool = False,
                     force_price: bool = False,
                     force_full: bool = False,
                     image_caption_limit: int | None = None) -> dict:
    """Check EVERY field for one development and fill what's missing.

    Steps:
      1. prices: one 3-question call per price list -> extracted + price_sqm
         (+ history on change).
      2. full doc: amenities/description/unit_types (+ delivery) -> extracted.
      3. delivery: from the full-doc result -> developments.delivery +
         parse_delivery date/status.
      4. captions: caption_development_images (capped at IMAGE_CAPTION_MAX).

    Args:
        force_price: force re-extract price data even when present.
        force_full: force re-extract the full doc (amenities/description/
            unit_types/delivery) even when present.

    Returns stats {price_range, price_sqm, amenities, description, delivery,
    captions}.
    """
    slug = dev["slug"]
    # Fresh read so callers that already touched the row (e.g. the scanner's
    # ingest pass applying delivery) aren't re-attempted on stale state.
    fresh = db.get_development(slug)
    if fresh is not None:
        dev = fresh

    stats = {"price_range": 0, "price_sqm": 0, "amenities": 0,
             "description": 0, "delivery": 0, "listing_type": 0,
             "financing_plan": 0, "captions": 0}
    docs = [doc for doc in db.get_documents(slug) if doc.get("publicly_shareable", 1)]
    if not docs:
        return stats

    # Skip docs the relevance audit flagged as NOT belonging to this dev
    # (other-project material / junk). They must never feed price, amenities,
    # description, or delivery extraction. Developer docs (relevance
    # 'developer') ARE kept — they feed developer credibility, not listing data.
    docs = [d for d in docs if d.get("relevance") != "mismatch"]

    # Some older crawls stored payment-only sheets as price_list because their
    # folder was named "Lista de precios". Apply the content-aware refinement
    # before deciding which extraction path to run.
    for doc in docs:
        refined_type = catalog.effective_document_type(slug, doc)
        if refined_type != doc.get("doc_type"):
            db.update_document_type(slug, doc["drive_file_id"], refined_type)
            doc["doc_type"] = refined_type

    want_delivery = needs_delivery(dev)
    want_listing_type = needs_listing_type(dev, docs)
    want_financing = needs_financing_plan(dev["slug"])
    delivery_tried = False
    listing_type_tried = False
    financing_tried = False

    for doc in docs:
        doc_type = doc.get("doc_type", "")
        text_path = doc.get("text_path")

        # ── Price data (range + /sqm) — ONE LLM call fills both gaps ──
        if doc_type in ("price_list", "availability_map") and (
            force_price or needs_price_range(slug, doc) or needs_price_sqm(slug, doc)
        ):
            if dry_run:
                if force_price or needs_price_range(slug, doc):
                    log.info(f"[{slug}] WOULD fill price_range: {doc.get('drive_name')}")
                    stats["price_range"] += 1
                if force_price or needs_price_sqm(slug, doc):
                    log.info(f"[{slug}] WOULD fill price/sqm: {doc.get('drive_name')}")
                    stats["price_sqm"] += 1
            else:
                _do_price_data(dev, doc, force=force_price)
                if not needs_price_range(slug, doc):
                    stats["price_range"] += 1
                if not needs_price_sqm(slug, doc):
                    stats["price_sqm"] += 1

        # ── Full-doc extraction (amenities/description/unit_types/delivery) ──
        # financing is included too: a financing_plan doc, a brochure, or a
        # price_list can each carry the payment plan.
        if doc_type in extract_info.EXTRACT_TYPES and (
            force_full or needs_amenities(slug, doc) or needs_description(slug, doc)
            or (want_delivery and not delivery_tried)
            or (want_financing and not financing_tried
                and _financing_contributor(slug, doc))
        ):
            if dry_run:
                if needs_amenities(slug, doc):
                    log.info(f"[{slug}] WOULD fill amenities: {doc.get('drive_name')}")
                    stats["amenities"] += 1
                if needs_description(slug, doc):
                    log.info(f"[{slug}] WOULD fill description: {doc.get('drive_name')}")
                    stats["description"] += 1
                if want_delivery and not delivery_tried:
                    log.info(f"[{slug}] WOULD extract delivery: {doc.get('drive_name')}")
                    stats["delivery"] += 1
                    delivery_tried = True
                if want_financing and not financing_tried and _financing_contributor(slug, doc):
                    log.info(f"[{slug}] WOULD extract financing plan: {doc.get('drive_name')}")
                    stats["financing_plan"] += 1
                    financing_tried = True
            else:
                result = _do_llm_extraction(dev, doc)
                if not needs_amenities(slug, doc):
                    stats["amenities"] += 1
                if not needs_description(slug, doc):
                    stats["description"] += 1
                if want_delivery and not delivery_tried:
                    delivery_tried = True
                    if _apply_delivery(dev, result):
                        stats["delivery"] += 1
                if want_financing and not financing_tried:
                    financing_tried = True
                    if not needs_financing_plan(dev["slug"], {}):
                        stats["financing_plan"] += 1

        if (want_listing_type and not listing_type_tried
                and doc_type in _LISTING_TYPE_SOURCE_TYPES and _doc_readable(doc)):
            if dry_run:
                log.info(f"[{slug}] WOULD classify listing type: {doc.get('drive_name')}")
            else:
                result = _do_listing_type_extraction(dev, doc)
                if result.get("listing_type"):
                    stats["listing_type"] += 1
            listing_type_tried = True

        time.sleep(DELAY)

    if not dry_run and (want_listing_type or force_full):
        current_dev = db.get_development(slug) or dev
        structured = catalog._build_structured(slug, db.get_documents(slug))
        if _apply_listing_type(
            current_dev, structured.get("listing_type"),
            structured.get("listing_type_evidence") or [],
        ):
            stats["listing_type"] = max(1, stats["listing_type"])

    # ── Image captions + category (once per dev, capped) ──
    if not dry_run:
        n = (image_caption.caption_development_images(slug)
             if image_caption_limit is None else
             image_caption.caption_development_images(slug, max_images=image_caption_limit))
        if n > 0:
            stats["captions"] += n
            log.info(f"[{slug}] captioned {n} images")
    else:
        n = 0
        for idoc in docs:
            if n >= config.IMAGE_CAPTION_MAX:
                break
            if needs_image_caption(idoc):
                n += 1
                stats["captions"] += 1
                log.info(f"[{slug}] WOULD caption: {idoc.get('drive_name')}")

    return stats


def sync_catalog(dev_slug: str | None = None, dry_run: bool = False,
                 force_price: bool = False, limit: int | None = None,
                 force_full: bool = False, start: str | None = None) -> dict:
    """Run sync_development over all devs (or one). Returns aggregate stats.

    Args:
        dev_slug: Single dev slug, or None for all.
        dry_run: Just log what would be done.
        force_price: Re-extract price data even when already present.
        limit: Max devs to process (None = all). Useful for test batches.
        force_full: Re-extract full doc (amenities/description/unit_types/
            delivery) even when already present.
        start: With dev_slug=None, resume the run starting from this dev slug
            (inclusive) instead of the top of the list.
    """
    db.init_db()
    totals = {"price_range": 0, "price_sqm": 0, "amenities": 0,
              "description": 0, "delivery": 0, "listing_type": 0,
              "financing_plan": 0, "captions": 0}

    if dev_slug:
        dev = db.get_development(dev_slug)
        targets = [dev] if dev else []
        if not targets:
            log.error(f"Development '{dev_slug}' not found")
            return totals
    else:
        targets = db.list_developments(limit=100000)
        if start:
            start_dev = db.get_development(start) or db.get_development_by_name(start)
            if not start_dev:
                log.error(f"Development '{start}' not found — nothing to process")
                return totals
            started = False
            targets = [d for d in targets if (started := started or d["slug"] == start_dev["slug"])]
        if limit:
            targets = targets[:limit]
        log.info(f"sync_catalog: processing {len(targets)} devs"
                 f"{f' (limit={limit})' if limit else ''}")

    for dev in targets:
        try:
            s = sync_development(dev, dry_run=dry_run, force_price=force_price,
                                 force_full=force_full)
            for k in totals:
                totals[k] += s.get(k, 0)
            # Reconcile only explicitly linked Webflow items. The linked MCP
            # record is updated here; the scanner queues the durable automatic
            # Property Listing update for items that already passed their first
            # publication gate. New listings still require operator review.
            #
            # IMPORTANT: only reconcile devs that were actually crawled/processed
            # (have documents). A dev with NO documents has no data to show —
            # creating an empty Webflow item for it pollutes the CMS with
            # hundreds of blank listings (and, if localization isn't enabled,
            # non-localized items that can't be fixed later). We check the
            # document count directly (not the stats) so a dev whose data is
            # already filled still gets its linked Webflow item reconciled.
            if not dry_run and db.get_documents(dev["slug"]):
                try:
                    wf = webflow_service.patch_linked_content(dev["slug"])
                    if wf.get("status") not in {"unlinked", "unchanged", "disabled"}:
                        log.info(f"[{dev.get('slug')}] webflow: {wf.get('status')}")
                except Exception as e:
                    log.exception(f"[{dev.get('slug')}] webflow sync failed: {e}")
        except Exception as e:
            log.exception(f"[{dev.get('slug')}] sync failed: {e}")

    return totals
