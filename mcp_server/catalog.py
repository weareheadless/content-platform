# -*- coding: utf-8 -*-
"""
MCP Catalog — resolver.

Builds the payload for the MCP server's get_development_data tool:
  - development metadata (from the catalog DB)
  - classified documents with signed public links
  - unclassified ("other") documents surfaced as a lead opportunity
  - basic info extracted from brochure text (cheap LLM, optional)
"""
import logging
import re
from pathlib import Path

from . import config, db, links
from . import extract_info
from . import normalize

log = logging.getLogger(__name__)

# Doc types that are "documents" (PDFs) vs "images".
DOC_TYPES = set(config.DOC_TYPES) - {"other"}
IMAGE_TYPES = {"image"}

# Human-readable labels for the markdown payload.
DOC_TYPE_LABELS = {
    "brochure": "Brochure",
    "price_list": "Price List",
    "availability_map": "Availability Map",
    "financing_plan": "Financing Plan",
    "developer_profile": "Developer Profile",
    "technical_specs": "Technical Specs",
    "finishes_list": "Finishes List",
    "master_plan": "Master Plan",
    "video_tour": "Video Tour",
    "promo": "Promo",
    "other": "Other Documents",
}


def resolve_development(query: str) -> dict | None:
    """Resolve a user query to a development record.

    Tries: exact name -> slug -> substring match (case-insensitive).
    """
    q = (query or "").strip()
    if not q:
        return None

    # Exact name / slug.
    dev = db.get_development_by_name(q)
    if dev:
        return dev

    # Substring match (fuzzy).
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM developments WHERE lower(name) LIKE ? OR slug LIKE ? LIMIT 5",
        (f"%{q.lower()}%", f"%{db.slugify(q)}%"),
    ).fetchall()
    if rows:
        return dict(rows[0])
    return None


def _parse_price_range(price_range: str) -> tuple[float | None, float | None]:
    """Extract (min, max) numeric prices from a price_range string.

    Handles 'from 429,000 USD', '2,000,000 - 2,500,000 MXN', '450,000 - 1,200,000'.
    Returns (min, max) or (None, None) if no numbers found.
    """
    parsed = normalize.parse_price_range(price_range)
    return parsed["min"], parsed["max"]


def search_by_criteria(location: str | None = None, max_price: float | None = None,
                       min_price: float | None = None, bedrooms: int | None = None,
                       amenities: list[str] | None = None,
                       currency: str = "USD",
                       delivery_status: str | None = None,
                       property_type: str | None = None) -> list[dict]:
    """Search developments by criteria across the WHOLE catalog.

    Basic-field filters (location, property_type, delivery_status) are always
    applied against the development row, so search works even for the ~98% of
    developments without LLM extraction data.

    Structured filters (bedrooms, amenities, price) are applied ONLY when the
    development has structured data. A dev with no structured data simply
    doesn't match a price/bedroom/amenity filter (it's excluded from those
    filtered results, but still included when only basic filters are applied).

    Prices are compared in the given currency (default USD).

    Returns a list of matching developments with their key info, including
    `delivery_status`, `property_type`, and `has_docs` (whether the dev has
    any documents digitized).
    """
    from . import currency as cur

    # Load all developments.
    conn = db.get_conn()
    devs = conn.execute("SELECT * FROM developments").fetchall()
    results = []

    for dev_row in devs:
        dev = dict(dev_row)
        slug = dev["slug"]
        docs = db.get_documents(slug)
        structured = _build_structured(slug, docs)

        # ── Basic-field filters (always applied) ──
        if location:
            loc = (dev.get("location") or "").lower()
            if location.lower() not in loc:
                continue

        if property_type:
            pt = (dev.get("property_type") or "").lower()
            if property_type.lower() not in pt:
                continue

        if delivery_status:
            ds = (dev.get("delivery_status") or "").lower()
            if delivery_status.lower() != ds:
                continue

        # ── Structured filters (only when the dev has structured data) ──
        # Bedrooms filter (parse from unit_types like "1 Bedroom", "Studio, 1 & 2 Bed").
        if bedrooms is not None:
            if not structured:
                continue  # no structured data — can't match a bedroom filter
            ut = (structured.get("unit_types") or "").lower()
            if not _matches_bedrooms(ut, bedrooms):
                continue

        # Amenities filter.
        if amenities:
            if not structured:
                continue  # no structured data — can't match an amenity filter
            dev_amenities = [a.lower() for a in (structured.get("amenities") or [])]
            if not all(any(need.lower() in a for a in dev_amenities) for need in amenities):
                continue

        # Price filter (convert to target currency).
        if max_price is not None or min_price is not None:
            if not structured:
                continue  # no price data — can't filter reliably
            price_range = structured.get("price_range")
            parsed = normalize.parse_price_range(price_range)
            pmin, pmax = parsed["min"], parsed["max"]
            if pmin is None:
                continue  # no price data — can't filter reliably
            # Currency: the LLM is authoritative (it reads document context —
            # unit types, whether MXN appears for other reasons). Fall back to
            # the price string only when the LLM didn't provide a currency.
            llm_cur = (structured.get("currency") or "").upper()
            if llm_cur in ("USD", "MXN", "CAD", "EUR"):
                src_cur = llm_cur
            else:
                src_cur = parsed["currency"]
            # Convert min/max to target currency.
            pmin_c = cur.convert(pmin, src_cur, currency)
            pmax_c = cur.convert(pmax, src_cur, currency)
            if pmin_c is None:
                continue
            if max_price is not None and pmin_c > max_price:
                continue
            if min_price is not None and pmax_c < min_price:
                continue

        results.append({
            "slug": slug,
            "name": dev.get("name"),
            "location": dev.get("location"),
            "property_type": dev.get("property_type"),
            "delivery": dev.get("delivery"),
            "delivery_status": dev.get("delivery_status"),
            "zone": dev.get("zone"),
            "price_range": structured.get("price_range"),
            "currency": structured.get("currency"),
            "unit_types": structured.get("unit_types"),
            "amenities": structured.get("amenities"),
            "confidence": structured.get("confidence"),
            "has_docs": bool(docs),
        })

    # Sort by price (min) ascending; devs without a price sort last.
    results.sort(key=lambda r: _parse_price_range(r.get("price_range"))[0] or float("inf"))
    return results


def compare_developments(names: list[str], currency: str = "USD") -> dict:
    """Build a side-by-side comparison of multiple developments.

    Resolves each name via resolve_development. For each resolved dev, builds
    a comparison row with price (converted to the requested currency),
    delivery, unit types, amenities, and document counts.

    Names that don't resolve are collected separately in `not_found`.

    Returns:
        {
          "rows": [
            {
              "name", "location", "property_type",
              "price_range" (str, converted+formatted, or None),
              "currency",
              "delivery" (raw), "delivery_status",
              "unit_types", "amenities" (list),
              "doc_count" (int), "has_docs" (bool),
            }, ...
          ],
          "not_found": [names that didn't resolve],
        }
    """
    from . import currency as cur

    rows = []
    not_found = []
    for name in names or []:
        dev = resolve_development(name)
        if dev is None:
            not_found.append(name)
            continue

        slug = dev["slug"]
        docs = db.get_documents(slug)
        structured = _build_structured(slug, docs)

        # Price converted to the requested currency (same logic as
        # _search_by_criteria in server.py).
        price_display = None
        price_range = structured.get("price_range")
        if price_range:
            parsed = normalize.parse_price_range(price_range)
            pmin, pmax = parsed["min"], parsed["max"]
            # Currency: the LLM is authoritative (it reads document context).
            # Fall back to the price string only when the LLM didn't provide
            # a currency.
            llm_cur = (structured.get("currency") or "").upper()
            if llm_cur in ("USD", "MXN", "CAD", "EUR"):
                src_cur = llm_cur
            else:
                src_cur = parsed["currency"]
            if pmin is not None:
                pmin_c = cur.convert(pmin, src_cur, currency)
                pmax_c = cur.convert(pmax, src_cur, currency)
                if pmin_c is not None:
                    if pmax_c and pmax_c != pmin_c:
                        price_display = (
                            f"{cur.format_price(pmin_c, currency)} - "
                            f"{cur.format_price(pmax_c, currency)}"
                        )
                    else:
                        price_display = f"from {cur.format_price(pmin_c, currency)}"

        rows.append({
            "name": dev.get("name"),
            "location": dev.get("location"),
            "property_type": dev.get("property_type"),
            "price_range": price_display,
            "currency": currency,
            "delivery": dev.get("delivery"),
            "delivery_status": dev.get("delivery_status"),
            "unit_types": structured.get("unit_types"),
            "amenities": structured.get("amenities") or [],
            "doc_count": len(docs),
            "has_docs": bool(docs),
        })

    return {"rows": rows, "not_found": not_found}


def _matches_bedrooms(unit_types: str, bedrooms: int) -> bool:
    """Check if unit_types mentions the requested bedroom count."""
    if not unit_types:
        return False
    # "1 Bedroom", "2 Bedrooms", "Studio, 1 & 2 Bed", "4-Bed Villas"
    patterns = [
        rf"\b{bedrooms}\s*(?:bed|bedroom|bedrooms|recamara|recamaras)\b",
        rf"\b{bedrooms}\s*-\s*bed\b",
    ]
    for p in patterns:
        if re.search(p, unit_types):
            return True
    # Also handle ranges like "1-3" containing the number.
    if re.search(rf"\b{bedrooms}\b", unit_types):
        return True
    return False


def _doc_label(doc: dict) -> str:
    return DOC_TYPE_LABELS.get(doc.get("doc_type"), doc.get("doc_type", "Document"))


# Human labels for the price_sqm unit-type columns (DB column -> display).
_PRICE_SQM_LABELS = {
    "studio": "Studio", "price_1_bed": "1 Bed", "price_2_bed": "2 Beds",
    "price_3_bed": "3 Beds", "price_4_bed": "4 Beds", "penthouse": "Penthouse",
    "villa": "Villa", "general": "General",
}

# Delivery status -> emoji for the card.
_DELIVERY_ICONS = {"ready": "✅", "under_construction": "🚧", "pre_sale": "📋"}

# Google Drive backfills files with no real modifiedTime with a near-epoch
# default (1980-01-01, or 1970-01-01) — a meaningless fake date. Treated as
# "no timestamp" so the construction timeline falls back to when we ingested
# the image instead of showing 1980.
_DRIVE_EPOCH = ("1980", "1970")


def _construction_timestamp(doc: dict) -> str:
    """Best-available timestamp for a construction-progress photo.

    Prefers the Drive modified_time, but ignores Google's epoch fallback
    (1980/1970) — which has no real meaning — and falls back to when the file
    entered the catalog (extracted_at). The scanner re-checks/modifies these
    each cycle, so a real Drive modifiedTime is picked up when available.
    """
    mt = (doc.get("modified_time") or "").strip()
    if mt and not mt[:4] in _DRIVE_EPOCH:
        return mt
    return doc.get("extracted_at") or doc.get("created_at") or ""


def build_payload(dev: dict, lead_id: int | None = None) -> dict:
    """Assemble the full payload for a development."""
    slug = dev["slug"]
    docs = db.get_documents(slug)

    # Split documents vs images vs videos.
    #
    # A file is a DOCUMENT if it has a document doc_type (brochure, price_list,
    # availability_map, financing_plan, developer_profile, technical_specs,
    # finishes_list, master_plan, promo) — regardless of whether it's a PDF or
    # an image. A price list / brochure is often shared as a single
    # .png/.jpg/.webp; those must appear in the official documents list, not
    # the gallery. "other" is a document only when it's a PDF (an unclassified
    # doc); "other" images are gallery photos.
    DOC_DOC_TYPES = {
        "brochure", "price_list", "availability_map", "financing_plan",
        "developer_profile", "technical_specs", "finishes_list", "master_plan",
        "promo",
    }
    documents = [d for d in docs if d.get("doc_type") in DOC_DOC_TYPES
                 or (d.get("doc_type") == "other"
                     and d.get("local_path", "").lower().endswith(".pdf"))]
    images = [d for d in docs if d not in documents
              and not d.get("local_path", "").lower().endswith((".mp4", ".mov", ".webm", ".avi", ".mpeg"))]
    videos = [d for d in docs if d.get("local_path", "").lower().endswith((".mp4", ".mov", ".webm", ".avi", ".mpeg"))]

    # Group documents by type.
    by_type: dict[str, list[dict]] = {}
    for d in documents:
        by_type.setdefault(d.get("doc_type", "other"), []).append(d)

    # Primary docs: the ones users care about most.
    primary_types = ["brochure", "price_list", "availability_map", "financing_plan", "promo"]
    primary_docs = []
    for t in primary_types:
        for d in by_type.get(t, []):
            primary_docs.append({
                "type": t,
                "label": _doc_label(d),
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "size_bytes": d.get("size_bytes"),
                "modified": d.get("modified_time"),
            })

    # Other docs (unclassified) — lead opportunity.
    other_docs = []
    for d in by_type.get("other", []):
        other_docs.append({
            "type": "other",
            "label": "Other Document",
            "name": d.get("drive_name"),
            "url": links.make_document_url(d["local_path"], lead_id),
            "size_bytes": d.get("size_bytes"),
            "modified": d.get("modified_time"),
        })

    # Secondary docs (specs, finishes, master plan, developer profile).
    secondary_types = ["developer_profile", "technical_specs", "finishes_list", "master_plan", "video_tour"]
    secondary_docs = []
    for t in secondary_types:
        for d in by_type.get(t, []):
            secondary_docs.append({
                "type": t,
                "label": _doc_label(d),
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "size_bytes": d.get("size_bytes"),
                "modified": d.get("modified_time"),
            })

    # Image gallery — split marketing images from construction-progress shots.
    # Construction images keep their timestamps so users can see the
    # development's evolution over time.
    gallery = []
    construction_updates = []
    for d in images:
        # Skip images the vision classifier flagged as NOT real estate (a
        # person speaking, logo, event, document, etc.) — they don't belong
        # in the property gallery.
        if d.get("is_real_estate") == 0:
            continue
        fresh_tag = d.get("fresh_tag")
        if fresh_tag == "construction":
            construction_updates.append({
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "caption": d.get("caption"),
                "category": d.get("caption_category"),
                "timestamp": _construction_timestamp(d),
            })
        elif len(gallery) < 8:
            gallery.append({
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "caption": d.get("caption"),
                "category": d.get("caption_category"),
            })
    # Sort construction updates by timestamp (oldest first = evolution timeline).
    construction_updates.sort(key=lambda x: x.get("timestamp") or "")

    # Videos (presentation/tour videos only — classified as video_tour).
    video_list = []
    for d in videos:
        if d.get("doc_type") == "video_tour":
            video_list.append({
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "size_bytes": d.get("size_bytes"),
            })

    # Basic info from extracted text (if present).
    basic_info = _extract_basic_info(documents)

    # Structured extraction results (clean JSON from the cheap LLM).
    structured = _build_structured(slug, documents)

    # Representative price/sqm per unit type (from the dedicated price_sqm
    # table — merged across the dev's price lists, most recent wins).
    price_per_sqm: dict = {}
    psqm_currency = None
    try:
        for r in db.get_price_sqm_for_dev(slug):
            psqm_currency = psqm_currency or r.get("currency")
            for col in db.PRICE_SQM_COLUMNS:
                if r.get(col) is not None:
                    price_per_sqm[col] = r[col]
    except Exception:
        pass

    return {
        "development": {
            "name": dev.get("name"),
            "location": dev.get("location"),
            "property_type": dev.get("property_type"),
            "delivery": dev.get("delivery"),
            "delivery_status": dev.get("delivery_status"),
            "zone": dev.get("zone"),
            "marketer": dev.get("marketer"),
            "status": dev.get("status"),
            "last_verified": dev.get("last_verified"),
            "summary": dev.get("summary"),
            "price_range": dev.get("price_range"),
            "unit_configs": dev.get("unit_configs"),
        },
        "price_per_sqm": {"values": price_per_sqm, "currency": psqm_currency},
        "documents": {
            "primary": primary_docs,
            "secondary": secondary_docs,
            "other": other_docs,
        },
        "gallery": gallery,
        "construction_updates": construction_updates,
        "videos": video_list,
        "basic_info": basic_info,
        "structured": structured,
        "stats": {
            "total_documents": len(documents),
            "total_images": len(images),
            "unclassified": len(other_docs),
        },
    }


def _build_structured(slug: str, documents: list[dict]) -> dict:
    """Merge lightweight extraction results into a clean per-development view.

    Returns:
      {
        "price_range": str | None,     # e.g. "2,000,000 - 2,500,000 MXN"
        "currency": str | None,
        "unit_types": str | None,      # e.g. "1 Bedroom"
        "description": str | None,     # document summary
        "confidence": float | None,    # 0-1 data quality signal
        "sources": [str],              # which docs contributed
      }
    """
    extractions = extract_info.get_extractions_for_dev(slug)
    if not extractions:
        return {}

    # Map drive_file_id -> modified_time so we can prefer the most recently
    # updated price list (a dev may have several: 'pricelist june' replaced by
    # 'pricelist july', multiple phases, or USD/MXN duplicates).
    mod_by_file = {d.get("drive_file_id"): d.get("modified_time") for d in documents}

    def _modified(e: dict) -> str:
        return mod_by_file.get(e.get("drive_file_id")) or ""

    # Prefer price_list for price_range/currency, brochure for unit_types/description.
    # Pick the price_list extraction that actually has a price_range (a dev may
    # have several price_list docs — availability maps without prices, plus the
    # real price table). Among price lists WITH a price, prefer the most
    # recently modified (so a new 'july' price list wins over an old 'june'
    # one). Availability maps are also a valid price source (they often list
    # per-unit prices), so fall back to them.
    price_list_exts = [e for e in extractions if e["doc_type"] == "price_list"]
    priced_exts = [e for e in price_list_exts if e["data"].get("price_range")]
    if priced_exts:
        # Prefer the most recently modified priced price list.
        best_ext = max(priced_exts, key=lambda e: _modified(e))
        price_list = best_ext["data"]
    else:
        price_list = price_list_exts[0]["data"] if price_list_exts else None
    avail_maps = [e["data"] for e in extractions if e["doc_type"] == "availability_map"]
    avail_map = next((a for a in avail_maps if a.get("price_range")), None) \
        or (avail_maps[0] if avail_maps else None)
    brochures = [e["data"] for e in extractions if e["doc_type"] == "brochure"]
    # Prefer the brochure that actually has amenities (a dev may have several
    # brochures — e.g. an Issuu link page with no content plus the real
    # amenities brochure). Fall back to the first brochure.
    brochure = next((b for b in brochures if b.get("amenities")), None) \
        or (brochures[0] if brochures else None)

    price_range = None
    currency = None
    if price_list and price_list.get("price_range"):
        price_range = price_list["price_range"]
        currency = price_list.get("currency")
    elif avail_map and avail_map.get("price_range"):
        price_range = avail_map["price_range"]
        currency = avail_map.get("currency")
    elif brochure and brochure.get("price_range"):
        price_range = brochure["price_range"]
        currency = brochure.get("currency")

    # Currency resolution — the LLM is AUTHORITATIVE.
    #
    # Only the LLM reads the full document context: unit types (studio vs
    # villa/penthouse), whether "MXN" appears for OTHER reasons (HOA fees,
    # payment plans, taxes) while unit prices are in USD, etc. A price string
    # can mention a currency that is NOT the unit-price currency. So:
    #
    #   1. If the LLM provided a currency, trust it (it has context).
    #   2. Only if the LLM did NOT provide one, fall back to the price string
    #      (explicit token, else heuristic default).
    #
    # The string is a fallback, never an override of the LLM.
    if price_range:
        parsed = normalize.parse_price_range(price_range)
        detected = parsed["currency"]
        llm_cur = (currency or "").upper() if currency else None
        if llm_cur in ("USD", "MXN", "CAD", "EUR"):
            # LLM has context — it decides the currency.
            currency = llm_cur
        else:
            # No LLM currency — fall back to the string (explicit token, else
            # heuristic default).
            currency = detected

    unit_types = None
    if brochure and brochure.get("unit_types"):
        unit_types = brochure["unit_types"]
    elif price_list and price_list.get("unit_types"):
        unit_types = price_list["unit_types"]

    # Amenities (from brochure, fall back to price_list).
    amenities = []
    if brochure and brochure.get("amenities"):
        amenities = brochure["amenities"]
    elif price_list and price_list.get("amenities"):
        amenities = price_list["amenities"]

    description = None
    if brochure and brochure.get("description"):
        description = brochure["description"]
    elif price_list and price_list.get("description"):
        description = price_list["description"]

    # Region/neighborhood (from brochure, fall back to price_list).
    region = None
    if brochure and brochure.get("region"):
        region = brochure["region"]
    elif price_list and price_list.get("region"):
        region = price_list["region"]

    # Financing plan: prefer a dedicated financing_plan doc ('esquema de pago'),
    # then the brochure, then the price list (payment terms often appear in
    # the brochure even without a dedicated financing-plan document).
    financing_plan = None
    for e in extractions:
        if e["doc_type"] == "financing_plan" and e["data"].get("financing_plan"):
            financing_plan = e["data"]["financing_plan"]
            break
    if not financing_plan and brochure and brochure.get("financing_plan"):
        financing_plan = brochure["financing_plan"]
    if not financing_plan and price_list and price_list.get("financing_plan"):
        financing_plan = price_list["financing_plan"]

    # Confidence: worst of the contributing docs (honest signal).
    confidences = [e["data"].get("confidence") for e in extractions
                   if e["data"].get("confidence") is not None]
    confidence = min(confidences) if confidences else None

    return {
        "price_range": price_range,
        "currency": currency,
        "unit_types": unit_types,
        "amenities": amenities,
        "region": region,
        "description": description,
        "financing_plan": financing_plan,
        "confidence": confidence,
        "sources": [e["doc_type"] for e in extractions],
    }


def _extract_basic_info(documents: list[dict]) -> dict:
    """Pull basic info from the brochure text (cheap, no LLM).

    Returns dict with keys: bedrooms, price_hint, amenities, notes.
    """
    # Find the brochure with the most text.
    best = None
    for d in documents:
        if d.get("doc_type") == "brochure" and d.get("text_path"):
            text_path = Path(d["text_path"])
            if text_path.exists():
                text = text_path.read_text(encoding="utf-8", errors="ignore")
                if best is None or len(text) > best[1]:
                    best = (text, len(text))
    if not best:
        return {}

    text = best[0]
    info = {}

    # Bedrooms: "1, 2 & 3 Bedrooms" / "1 a 3 recámaras".
    m = re.search(r"(\d[\d,\s&/-]*)\s*(?:bedrooms?|recamaras?|recámaras?|dormitorios?)", text, re.IGNORECASE)
    if m:
        info["bedrooms"] = m.group(1).strip()

    # Price hint: "$450,000" / "USD 450,000" / "desde $450,000".
    m = re.search(r"(?:from|desde|starting at|usd|mxn)?\s*\$?\s?([\d,]{5,})\s*(?:usd|mxn|dlls)?", text, re.IGNORECASE)
    if m:
        info["price_hint"] = m.group(1).strip()

    # Amenities: common keywords.
    amenity_kws = ["pool", "alberca", "gym", "gimnasio", "rooftop", "spa", "beach club",
                   "parking", "estacionamiento", "lobby", "security", "seguridad",
                   "elevator", "elevador", "jacuzzi", "yoga", "restaurant", "restaurante"]
    found = [kw for kw in amenity_kws if kw in text.lower()]
    if found:
        info["amenities"] = found

    # Notes: first meaningful sentence.
    sentences = re.split(r"(?<=[.!?])\s+", text)
    for s in sentences:
        s = s.strip()
        if 20 < len(s) < 200 and not s.lower().startswith(("www", "http", "©", "copyright")):
            info["notes"] = s
            break

    return info


def format_markdown(payload: dict) -> str:
    """Render the payload as clean Markdown for the LLM to display."""
    dev = payload["development"]
    docs = payload["documents"]
    stats = payload["stats"]
    structured = payload.get("structured") or {}

    lines = []
    lines.append(f"## 🏠 {dev.get('name') or 'Development'}")

    meta = []
    if dev.get("location"):
        meta.append(f"📍 {dev['location']}")
    if dev.get("zone"):
        meta.append(f"🗺️ {dev['zone']}")
    if dev.get("property_type"):
        meta.append(f"🏢 {dev['property_type']}")
    if dev.get("delivery"):
        ds = dev.get("delivery_status")
        icon = _DELIVERY_ICONS.get(ds, "")
        label = (ds or "").replace("_", " ")
        meta.append(f"📅 {dev['delivery']}{f' · {icon} {label}' if label else ''}")
    if dev.get("marketer"):
        meta.append(f"🤝 {dev['marketer']}")
    if meta:
        lines.append(" | ".join(meta))
    if dev.get("status"):
        lines.append(f"**Status:** {dev['status']}")
    if dev.get("last_verified"):
        lines.append(f"*Last verified: {dev['last_verified']}*")
    if dev.get("summary"):
        lines.append(f"\n{dev['summary']}")

    # ── Structured data (lightweight summary) ──
    structured = payload.get("structured") or {}
    if structured.get("price_range") or structured.get("unit_types") or structured.get("description"):
        lines.append("\n### ✨ Highlights")
        if structured.get("price_range"):
            cur = structured.get("currency")
            lines.append(f"- 💰 **Price range:** {structured['price_range']}"
                         f"{f' ({cur})' if cur and cur != 'unknown' else ''}")
        if structured.get("unit_types"):
            lines.append(f"- 🛏️ **Unit types:** {structured['unit_types']}")

        # Price/sqm per unit type (the value-per-m² table).
        psqm = payload.get("price_per_sqm") or {}
        vals = psqm.get("values") or {}
        psqm_rows = [(col, vals[col]) for col in db.PRICE_SQM_COLUMNS if vals.get(col)]
        if psqm_rows:
            cur = psqm.get("currency") or structured.get("currency") or "MXN"
            if len(psqm_rows) >= 2:
                lines.append("\n**📐 Price per m²**")
                lines.append(f"| Unit | {cur}/m² |")
                lines.append("|---|---|")
                for col, v in psqm_rows:
                    lines.append(f"| {_PRICE_SQM_LABELS.get(col, col)} | ~{v:,.0f} |")
            else:
                col, v = psqm_rows[0]
                lines.append(f"- 📐 **Price/m² ({cur}):** ~{v:,.0f} "
                             f"({_PRICE_SQM_LABELS.get(col, col)})")
        if structured.get("amenities"):
            lines.append(f"- 🏊 **Amenities:** {', '.join(structured['amenities'])}")
        if structured.get("financing_plan"):
            lines.append(f"- 💳 **Financing plan:** {structured.get('financing_plan')}")
        if structured.get("description"):
            lines.append(f"- 📝 {structured['description']}")

        # Honest quality signal.
        conf = structured.get("confidence")
        if conf is not None and conf < 0.7:
            lines.append(
                f"\n> ⚠️ *Data quality: partial (confidence {conf:.0%}). "
                f"The official PDFs below are the source of truth for exact "
                f"prices and availability.*"
            )

    # ── Construction progress timeline ──
    if payload.get("construction_updates"):
        lines.append("\n### 🏗️ Construction Progress")
        for c in payload["construction_updates"]:
            stamp = (c.get("timestamp") or "")[:10]
            cap = c.get("caption") or c.get("name") or "photo"
            lines.append(f"- **{stamp}** — {cap} — [view]({c['url']})")

    # ── Documents ──
    if docs["primary"]:
        lines.append("\n### 📄 Official Documents")
        for d in docs["primary"]:
            lines.append(f"- **{d['label']}:** [{d['name'] or 'Download PDF'}]({d['url']})")

    if docs["secondary"]:
        lines.append("\n### 📁 Additional Documents")
        for d in docs["secondary"]:
            lines.append(f"- **{d['label']}:** [{d['name'] or 'Download PDF'}]({d['url']})")

    if docs["other"]:
        lines.append("\n### 📂 More Documents Available")
        lines.append(
            f"We also have **{len(docs['other'])} more documents** for {dev.get('name')} "
            f"(e.g. {docs['other'][0]['name']}). Leave your email and a Casamigo agent "
            f"will send them to you."
        )

    if payload.get("gallery"):
        lines.append("\n### 🖼️ Gallery")
        for g in payload["gallery"][:4]:
            alt = g.get("caption") or g.get("name") or "photo"
            lines.append(f"![{alt}]({g['url']})")
            if g.get("caption"):
                lines.append(f"*{g['caption']}*")

    if payload.get("videos"):
        lines.append("\n### 🎬 Video Tour")
        for v in payload["videos"]:
            lines.append(f"- **{v['name']}:** [Watch video]({v['url']})")

    lines.append(f"\n---\n*{stats['total_documents']} documents indexed · "
                 f"{stats['total_images']} images · last verified {dev.get('last_verified') or 'n/a'}*")
    return "\n".join(lines)


def format_no_data_markdown(dev: dict) -> str:
    """Render an honest 'no documents digitized' message for a development.

    Used when a development has no documents (and no gallery/videos) — instead
    of returning an empty payload, we show the basic row plus an honest note
    and a callback offer (never a dead end).

    Args:
        dev: The development record (dict from the catalog DB).

    Returns:
        Markdown with the basic dev info, an honest "not digitized yet" line,
        and a callback offer.
    """
    lines = []
    lines.append(f"## {dev.get('name') or 'Development'}")
    if dev.get("location"):
        lines.append(f"**Location:** {dev['location']}")
    if dev.get("property_type"):
        lines.append(f"**Type:** {dev['property_type']}")
    if dev.get("delivery"):
        delivery = dev["delivery"]
        if dev.get("delivery_status"):
            delivery = f"{delivery} ({dev['delivery_status']})"
        lines.append(f"**Delivery:** {delivery}")
    elif dev.get("delivery_status"):
        lines.append(f"**Delivery:** {dev['delivery_status']}")
    if dev.get("zone"):
        lines.append(f"**Zone:** {dev['zone']}")
    if dev.get("marketer"):
        lines.append(f"**Marketer:** {dev['marketer']}")
    if dev.get("summary"):
        lines.append(f"\n{dev['summary']}")

    lines.append(
        "\nWe don't have the official documents digitized for this development "
        "yet."
    )
    lines.append(
        "Leave your email and a Casamigo agent will get you the brochure and "
        "price list."
    )
    return "\n".join(lines)