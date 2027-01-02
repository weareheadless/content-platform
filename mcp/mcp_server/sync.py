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

Gap checks describe coverage. Only a new source version or a named operator
job can authorize a paid read, including after an empty or interrupted answer.
"""
import logging
import time
from pathlib import Path

from . import catalog, config, db, document_reads, extract_info, extractor, image_caption, normalize, price_sqm
from . import scan_service

log = logging.getLogger(__name__)

# Seconds to sleep between LLM calls (rate-limit politeness).
DELAY = float(config.__dict__.get("SMART_REX_DELAY", "0.5"))


# ── Gap detection ──────────────────────────────────────────────────────────

def _vision_tried_for(slug: str, doc: dict) -> bool:
    """True if the vision model already had its one direct shot at this doc."""
    ext = document_reads.matching_extraction(doc)
    return bool(ext and ext.get("data") and ext["data"].get("vision_tried"))


def _mark_vision_tried(slug: str, doc: dict) -> None:
    """Record the input used, preserving the extracted price and currency."""
    existing = document_reads.matching_extraction(doc)
    data = dict(existing["data"]) if existing and existing.get("data") else {}
    data["vision_tried"] = True
    extract_info.store_extraction(
        slug, doc["drive_file_id"], doc.get("doc_type"),
        data, config.LLM_TEXT_MODEL, source=doc,
    )


def needs_price_range(slug: str, doc: dict) -> bool:
    """True if a price_list doc is missing price_range."""
    ext = document_reads.matching_extraction(doc)
    if ext and ext.get("data"):
        if ext["data"].get("vision_tried"):
            # The vision model already had its one direct shot — no data was
            # recoverable. Skip (bounds vision spend on scanned PDFs).
            return False
        if ext["data"].get("no_price_range"):
            return False
        pr = ext["data"].get("price_range")
        if pr and str(pr).strip() and str(pr) not in ("null", "None"):
            return False
    return True


def needs_price_sqm(slug: str, doc: dict) -> bool:
    """True if a price_list doc is missing price/sqm or surface values."""
    if _vision_tried_for(slug, doc):
        # A range without a computed price/m² remains a coverage gap.
        ext = document_reads.matching_extraction(doc)
        has_range = bool(
            ext and ext.get("data")
            and (ext["data"].get("price_range") or "").strip()
            and str(ext["data"].get("price_range")) not in ("null", "None")
        )
        if not has_range:
            return False
    sqm = db.get_price_sqm(slug, doc["drive_file_id"])
    if sqm and sqm.get("source_md5") == document_reads.version(doc):
        has_price = False
        for col in db.PRICE_SQM_COLUMNS:
            if sqm.get(col) is not None:
                has_price = True
                break
        has_surface = (sqm.get("size_m2_min") is not None
                       or sqm.get("size_m2_max") is not None)
        if has_price:
            return price_sqm.is_weak_price_sqm(sqm) or not has_surface
        if price_sqm.NO_PRICE_SIZE_MARKER in (sqm.get("notes") or ""):
            return False
    return True


def needs_amenities(slug: str, doc: dict) -> bool:
    """True if an extractable doc is missing amenities."""
    ext = document_reads.matching_extraction(doc)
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
    ext = document_reads.matching_extraction(doc)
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
    ext = document_reads.matching_extraction(doc)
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
    docs = [doc for doc in db.get_documents(slug) if db.public_source(doc)]
    for d in docs:
        if d.get("doc_type") not in ("brochure", "price_list", "financing_plan"):
            continue
        ext = document_reads.matching_extraction(d)
        data = dict(ext["data"]) if ext and ext.get("data") else {}
        if (data.get("financing_plan") or "").strip():
            return False  # a plan exists somewhere → filled
        if not data.get("no_financing_plan") and _doc_readable(d):
            return True  # at least one contributing doc is still untried
    return False


def needs_image_caption(doc: dict) -> bool:
    """True if an image doc is missing its caption."""
    if not db.public_source(doc) or not (doc.get("mime_type") or "").startswith("image/"):
        return False
    caption = doc.get("caption")
    return not caption or not caption.strip()


def needs_delivery(dev: dict) -> bool:
    """True only when raw delivery is empty; nonempty values lack provenance."""
    return not (dev.get("delivery") or "").strip()


_LISTING_TYPE_SOURCE_TYPES = {"brochure", "price_list", "availability_map"}


def needs_listing_type(dev: dict, docs: list[dict] | None = None) -> bool:
    """Check whether a primary source still needs a resale/presale pass."""
    for doc in docs if docs is not None else db.get_documents(dev.get("slug")):
        if (str(doc.get("relevance") or "").strip().lower() == "developer"
                or doc.get("doc_type") not in _LISTING_TYPE_SOURCE_TYPES
                or not _doc_readable(doc)):
            continue
        extraction = document_reads.matching_extraction(doc)
        data = (extraction or {}).get("data") or {}
        fingerprint = doc.get("md5") or doc.get("modified_time")
        if data.get("listing_type_basis") == "unverified_vision_only":
            continue
        if (not data.get("listing_type_checked")
                or (fingerprint and data.get("listing_type_source_fingerprint") != fingerprint)):
            return True
    return False


# ── Shared store helpers ───────────────────────────────────────────────────

def store_price_reading(dev: dict, doc: dict, result: dict, *, _conn=None) -> None:
    """Commit the current row, unit history and range together, after the paid call."""
    slug, fid = doc["dev_slug"], doc["drive_file_id"]
    def apply(conn):
        if not document_reads.current(doc):
            raise RuntimeError("Source changed during price reading")
        _capture_history_if_changed(dev, doc, result)
        price_sqm.store_price_sqm(slug, fid, result,
                                  source_md5=document_reads.version(doc), commit=False)
        existing = document_reads.matching_extraction(doc)
        data = dict((existing or {}).get("data") or {})
        pr = result.get("price_range")
        if not result.get("status_needs_image") and pr and str(pr).strip() not in ("", "null"):
            data["price_range"] = pr
            data.pop("no_price_range", None)
        else:
            data.pop("price_range", None)
            data["no_price_range"] = True
        if result.get("currency") and result["currency"] != "unknown":
            data["currency"] = result["currency"]
        if result.get("input") == "image":
            data["vision_tried"] = True
        extract_info.store_extraction(slug, fid, doc["doc_type"], data,
                                      config.LLM_TEXT_MODEL, source=doc, transaction=conn)
    if _conn is not None:
        apply(_conn)
    else:
        with db.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            apply(conn)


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
    if not pps and size_min is None and size_max is None and not normalized.get("units"):
        return False
    slug = doc["dev_slug"]
    drive_file_id = doc["drive_file_id"]
    prev = db.get_price_sqm(slug, drive_file_id)
    if prev and prev.get("source_md5") != document_reads.version(doc):
        prev = None

    effective_pps = dict(pps)
    effective_size_min = size_min
    effective_size_max = size_max
    if prev:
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
            notes=normalized.get("notes"), source_md5=doc.get("md5") or doc.get("modified_time"),
            size_m2_min=effective_size_min, size_m2_max=effective_size_max,
            type_ranges_json=price_sqm.encode_type_ranges(normalized),
            units_json=price_sqm.encode_units(normalized), commit=False,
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
        or prev.get("currency") != normalized.get("currency")
        or prev.get("units_json") != price_sqm.encode_units(normalized)
        or prev.get("type_ranges_json") != price_sqm.encode_type_ranges(normalized)
    )
    if changed:
        _snapshot(normalized.get("currency"))
    return changed


def delivery_mapping_snapshot(dev: dict, *, expected_revision: int | None = None) -> tuple | None:
    """Capture an eligible root before sync or scanner processes its sources."""
    mapping = scan_service.mapping_for_scan(dev)
    if not mapping or mapping["folder_id"] != dev.get("drive_folder_id"):
        return None
    state = db.get_drive_scan_state(dev["slug"]) or {}
    revision = mapping["revision"]
    scan_revision = state.get("mapping_revision")
    if (state.get("pending_remap") is not None
            or scan_revision not in (None, revision)
            or expected_revision not in (None, revision)):
        return None
    return (mapping.get("id"), revision, mapping["folder_id"],
            mapping["mapping_state"], mapping["folder_kind"], scan_revision)


def _apply_delivery(dev: dict, result: dict | None, source: dict, mapping: tuple | None) -> bool:
    """Atomically apply only a current, listing-eligible source delivery.

    Nonempty values are never replaced: the catalog has no provenance that can
    distinguish operator input from an older source-derived value.
    """
    if not result or not mapping or result.get("listing_type_basis") == "unverified_vision_only":
        return False
    value = result.get("delivery")
    raw = value.strip() if isinstance(value, str) else ""
    slug = dev.get("slug")
    fid = source.get("drive_file_id")
    if (not raw or not slug or source.get("dev_slug") != slug or not fid
            or not source.get("doc_type") or not document_reads.key(source)):
        return False
    delivery_date, delivery_status = normalize.parse_delivery(raw)
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        live_dev = db.get_development(slug)
        if (not live_dev or not needs_delivery(live_dev)
                or delivery_mapping_snapshot(live_dev) != mapping
                or not document_reads.current(source)):
            return False
        live = db.get_document_by_drive_id(slug, fid)
        if str(live.get("relevance") or "").strip().lower() == "developer":
            return False
        conn.execute(
            "UPDATE developments SET delivery=?, delivery_date=?, delivery_status=?, updated_at=? WHERE slug=?",
            (raw, delivery_date, delivery_status, db._now(), slug),
        )
    log.info(f"[{slug}] delivery set: {raw}")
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
    existing = document_reads.matching_extraction(doc)
    data = dict((existing or {}).get("data") or {})
    if data.get("listing_type_basis") == "unverified_vision_only":
        # Catalog reads deterministic type evidence independently. A text-only
        # metadata refresh cannot verify or relabel the underlying narrative.
        return data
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
        (existing or {}).get("model") or "source_rules", source=doc,
    )
    return data


# ── Fill helpers (the actual work) ─────────────────────────────────────────

def _do_price_data(dev: dict, doc: dict, *, force_id=None) -> dict | None:
    """Reserve this version before choosing one input for the whole reading."""
    slug = dev["slug"]
    text_path = doc.get("text_path")
    local_path = doc.get("local_path")
    has_text = bool(text_path) and Path(text_path).exists()
    if not has_text and not (local_path and Path(local_path).exists()):
        # Nothing to read: no text file AND no PDF for the vision fallback.
        return None
    if not document_reads.reserve(doc, force_id=force_id):
        receipt = _consume_read_receipt(dev, doc, force_id=force_id)
        if receipt is not None:
            return receipt
        document_reads.replay(doc)
        return None
    try:
        result = price_sqm._extract_price_sqm_with_fallback(
            dev.get("name") or slug, slug, text_path or "", [],
            pdf_path=local_path, drive_file_id=doc["drive_file_id"])
        used_vision = not has_text or (result or {}).get("input") == "image"
    except extractor.ProviderUnavailable:
        log.warning("[%s] no provider answer; reservation retained for %s", slug, doc.get("drive_name"))
        return None
    if not result:
        if used_vision and document_reads.current(doc):
            _mark_vision_tried(slug, doc)
        return None
    price_sqm.normalize_size_range(result)
    if price_sqm.UNITS_TRUNCATED_MARKER in (result.get("notes") or ""):
        log.warning("[%s] truncated price reading held for %s", slug, doc.get("drive_name"))
        return None
    if not document_reads.save_pending(doc, result, force_id=force_id):
        return None
    return document_reads.consume_pending(
        doc, lambda conn, receipt: _apply_price_result(dev, doc, receipt, conn),
        force_id=force_id)


def _apply_price_result(dev: dict, doc: dict, result: dict, conn) -> dict | None:
    """Apply an already parsed price receipt (or fresh result) atomically."""
    slug = dev["slug"]
    text_path = doc.get("text_path")
    has_text = bool(text_path) and Path(text_path).exists()
    used_vision = not has_text or (result or {}).get("input") == "image"
    price_sqm.normalize_size_range(result)
    truncated = price_sqm.UNITS_TRUNCATED_MARKER in (result.get("notes") or "")
    if truncated:
        log.warning("[%s] truncated price reading held for %s", slug, doc.get("drive_name"))
        return None

    pps = {k: v for k, v in (result.get("price_per_sqm") or {}).items() if v and v > 0}
    warning = price_sqm.apply_reader_currency(result, slug, doc["drive_file_id"])
    if warning:
        log.warning(f"[{slug}] {warning}")
    if not pps:
        src_text = Path(text_path).read_text(encoding="utf-8", errors="ignore") if has_text else ""
        if not (price_sqm._text_has_price_markers(src_text)
                and price_sqm._text_has_size_markers(src_text)):
            result["notes"] = (result.get("notes") or "") + f" | {price_sqm.NO_PRICE_SIZE_MARKER}"
    result.setdefault("reader", price_sqm.reader_stamp(result.get("input")))
    store_price_reading(dev, doc, result, _conn=conn)
    log.info(f"[{slug}] price/sqm: {pps}")
    return result


def _do_llm_extraction(dev: dict, doc: dict, *, force_id=None) -> dict | None:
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
        "dev_slug": slug,
        "drive_file_id": doc["drive_file_id"],
        "doc_type": doc.get("doc_type"),
        "text_path": text_path,
        "local_path": local_path,
    }
    try:
        result = extract_info.extract_document_info(
            dev.get("name") or slug, doc_dict,
        )
    except extractor.ProviderUnavailable:
        log.warning("[%s] no provider answer; reservation retained for %s", slug, doc.get("drive_name"))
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
        existing = document_reads.matching_extraction(doc)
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
        if not document_reads.save_pending(doc, result, force_id=force_id):
            return None
        return document_reads.consume_pending(
            doc, lambda conn, receipt: _apply_narrative_result(dev, doc, receipt, conn),
            force_id=force_id)
    return result


def _apply_narrative_result(dev: dict, doc: dict, result: dict, conn) -> bool:
    """Apply a parsed narrative receipt inside the receipt transaction."""
    stored = dict(result)
    model = stored.pop("_reader_model", None) or config.LLM_TEXT_MODEL
    result.pop("_reader_model", None)
    if not document_reads.current(doc):
        raise RuntimeError("Source changed during narrative reading")
    extract_info.store_extraction(
        dev["slug"], doc["drive_file_id"], doc.get("doc_type"),
        stored, model, source=doc, transaction=conn,
    )
    return True


# ── Orchestration ──────────────────────────────────────────────────────────

def _consume_read_receipt(dev: dict, doc: dict, *, force_id=None):
    """Apply only an exact source/role receipt; never sends a provider request."""
    if (doc.get("doc_type_override") or doc.get("doc_type")) in document_reads.PRICE_TYPES:
        return document_reads.consume_pending(
            doc, lambda conn, receipt: _apply_price_result(dev, doc, receipt, conn),
            force_id=force_id)
    return document_reads.consume_pending(
        doc, lambda conn, receipt: _apply_narrative_result(dev, doc, receipt, conn),
        force_id=force_id)


def _replay_document(dev: dict, doc: dict, *, force_id=None):
    receipt = _consume_read_receipt(dev, doc, force_id=force_id)
    if receipt is None:
        document_reads.replay(doc)
    return receipt


def read_new_document(dev: dict, doc: dict, *, force_id=None) -> tuple[bool, dict | None]:
    """Scanner and maintenance entry point. Return (attempted, answer)."""
    if doc.get("doc_type") not in extract_info.EXTRACT_TYPES:
        return False, None
    role = catalog.effective_document_type(dev["slug"], doc)
    if role != doc["doc_type"]:
        if not db.update_document_type(dev["slug"], doc["drive_file_id"], role, source=doc):
            return False, None
        doc = dict(doc, doc_type=role)
    if role not in extract_info.EXTRACT_TYPES:
        return False, None
    if role in document_reads.PRICE_TYPES and not db.is_price_document(doc):
        return False, None
    if not _doc_readable(doc):
        if document_reads.known(db.get_conn(), doc):
            return False, _replay_document(dev, doc, force_id=force_id)
        return False, None
    if role in document_reads.PRICE_TYPES:
        if not force_id and document_reads.known(db.get_conn(), doc):
            return False, _replay_document(dev, doc)
        return True, _do_price_data(dev, doc, force_id=force_id)
    if not document_reads.reserve(doc, force_id=force_id):
        return False, _replay_document(dev, doc, force_id=force_id)
    return True, _do_llm_extraction(dev, doc, force_id=force_id)


def sync_development(dev: dict, dry_run: bool = False,
                     force_price: bool = False,
                     force_full: bool = False,
                     image_caption_limit: int | None = None,
                     changed_only: bool = False,
                     force_id: str | None = None) -> dict:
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
        changed_only: scanner follow-up. Ingest already handled each changed
            document. Missing fields never authorize another model call here.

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
    delivery_mapping = delivery_mapping_snapshot(dev) if needs_delivery(dev) else None
    docs = [doc for doc in db.get_documents(slug) if db.public_source(doc)]
    if not docs:
        return stats

    # Some older crawls stored payment-only sheets as price_list because their
    # folder was named "Lista de precios". Apply the content-aware refinement
    # before deciding which extraction path to run.
    for doc in docs:
        refined_type = catalog.effective_document_type(slug, doc)
        if not dry_run and refined_type != doc.get("doc_type"):
            if not db.update_document_type(slug, doc["drive_file_id"], refined_type, source=doc):
                raise RuntimeError("Source changed during document classification")
            doc["doc_type"] = refined_type

    want_delivery = delivery_mapping is not None
    want_listing_type = needs_listing_type(dev, docs)
    want_financing = needs_financing_plan(dev["slug"])
    delivery_tried = False
    listing_type_tried = False
    financing_tried = False

    for doc in docs:
        # Company evidence is handled separately from property maintenance.
        if str(doc.get("relevance") or "").strip().lower() == "developer":
            continue
        doc_type = doc.get("doc_type", "")
        pricing = doc_type in document_reads.PRICE_TYPES
        request = force_id if (force_price if pricing else force_full) else None
        extractable = doc_type in extract_info.EXTRACT_TYPES
        eligible = (extractable and not changed_only and _doc_readable(doc)
                    and (bool(request) or not document_reads.known(db.get_conn(), doc)))
        if extractable and not eligible and not dry_run and document_reads.known(db.get_conn(), doc):
            result = _replay_document(dev, doc, force_id=request)
            if not delivery_tried and _apply_delivery(dev, result, doc, delivery_mapping):
                delivery_tried = True
                stats["delivery"] += 1

        # ── Price data (range + /sqm) — ONE LLM call fills both gaps ──
        if eligible and pricing:
            if dry_run:
                if force_price or needs_price_range(slug, doc):
                    log.info(f"[{slug}] WOULD fill price_range: {doc.get('drive_name')}")
                    stats["price_range"] += 1
                if force_price or needs_price_sqm(slug, doc):
                    log.info(f"[{slug}] WOULD fill price/sqm: {doc.get('drive_name')}")
                    stats["price_sqm"] += 1
            else:
                attempted, result = read_new_document(dev, doc, force_id=request)
                if attempted and result:
                    if not needs_price_range(slug, doc):
                        stats["price_range"] += 1
                    if not needs_price_sqm(slug, doc):
                        stats["price_sqm"] += 1

        # ── Full-doc extraction (amenities/description/unit_types/delivery) ──
        if eligible and not pricing:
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
                _, result = read_new_document(dev, doc, force_id=request)
                if not needs_amenities(slug, doc):
                    stats["amenities"] += 1
                if not needs_description(slug, doc):
                    stats["description"] += 1
                if want_delivery and not delivery_tried:
                    if _apply_delivery(dev, result, doc, delivery_mapping):
                        delivery_tried = True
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
    if changed_only:
        pass  # drip_vision owns image review on the scanner path
    elif not dry_run:
        n = (image_caption.caption_development_images(slug)
             if image_caption_limit is None else
             image_caption.caption_development_images(slug, max_images=image_caption_limit))
        if n > 0:
            stats["captions"] += n
            log.info(f"[{slug}] captioned {n} images")
    else:
        n = 0
        caption_limit = (config.IMAGE_CAPTION_MAX if image_caption_limit is None
                         else max(0, image_caption_limit))
        for idoc in docs:
            if n >= caption_limit:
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
    totals = {"price_range": 0, "price_sqm": 0, "amenities": 0,
              "description": 0, "delivery": 0, "listing_type": 0,
              "financing_plan": 0, "captions": 0}
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    if limit == 0:
        return totals
    db.init_db()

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
        except Exception as e:
            log.exception(f"[{dev.get('slug')}] sync failed: {e}")

    return totals
