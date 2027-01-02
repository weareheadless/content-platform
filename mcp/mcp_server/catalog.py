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
import sqlite3
from pathlib import Path

from . import classifier, config, db, developer, developer_entity, facts, links
from . import document_reads, extract_info
from . import normalize
from . import places
from . import price_sqm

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
    dev = db.get_development_by_name(q, include_inactive=False)
    if dev:
        return dev

    # Substring match (fuzzy).
    conn = db.get_conn()
    rows = conn.execute(
        """SELECT * FROM developments
           WHERE lifecycle_state = 'active'
             AND (lower(name) LIKE ? OR slug LIKE ?) LIMIT 5""",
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


def _filter_private_source_files(slug: str, payload: dict) -> dict:
    """Remove private and disputed files from current and pinned payloads."""
    private = [doc for doc in db.get_documents(slug) if not db.public_source(doc)]
    if not private:
        return payload
    private_names = {d["drive_name"] for d in private if d.get("drive_name")}
    private_ids = {d["drive_file_id"] for d in private if d.get("drive_file_id")}

    def visible(entry):
        return (entry.get("name") not in private_names
                and entry.get("drive_file_id") not in private_ids)

    payload = dict(payload)
    if payload.get("price_list_document") and not visible(payload["price_list_document"]):
        payload.pop("price_list_document")
    documents = payload.get("documents")
    if isinstance(documents, dict):
        documents = payload["documents"] = dict(documents)
        for key, entries in documents.items():
            if isinstance(entries, list):
                documents[key] = [
                    entry for entry in entries
                    if visible(entry)
                ]
    for key in ("gallery", "construction_updates", "videos"):
        entries = payload.get(key)
        if isinstance(entries, list):
            payload[key] = [
                entry for entry in entries
                if visible(entry)
            ]
    return payload


def search_by_criteria(location: str | None = None, max_price: float | None = None,
                       min_price: float | None = None, bedrooms: int | None = None,
                       amenities: list[str] | None = None,
                       currency: str = "USD",
                       delivery_status: str | None = None,
                       property_type: str | None = None,
                       *, page: int | None = None, page_size: int | None = None,
                       sort_by: str | None = None, sort_order: str | None = None,
                       facets: bool | list[str] | None = None,
                       facet_filters: dict | None = None) -> list[dict] | dict:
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
    any documents digitized). When any of the keyword-only search controls are
    supplied, returns the structured response from `search_catalog` instead.
    The default list return keeps existing MCP and Python callers compatible.
    """
    structured_requested = any(value is not None for value in (
        page, page_size, sort_by, sort_order, facets, facet_filters,
    ))
    if structured_requested:
        return search_catalog(
            location=location, max_price=max_price, min_price=min_price,
            bedrooms=bedrooms, amenities=amenities, currency=currency,
            delivery_status=delivery_status, property_type=property_type,
            page=page or 1, page_size=page_size or 20,
            sort_by=sort_by or "price", sort_order=sort_order or "asc",
            facets=True if facets is None else facets,
            facet_filters=facet_filters,
        )

    results, _ = _collect_search_results(
        location=location, max_price=max_price, min_price=min_price,
        bedrooms=bedrooms, amenities=amenities, currency=currency,
        delivery_status=delivery_status, property_type=property_type,
    )
    # Keep the historical list ordering: raw minimum price, with no price last.
    results.sort(key=lambda r: _parse_price_range(r.get("price_range"))[0] or float("inf"))
    return results


_DEFAULT_FACETS = (
    "location", "zone", "property_type", "delivery_status", "currency",
    "bedrooms", "amenities",
)


def search_catalog(location: str | None = None, max_price: float | None = None,
                   min_price: float | None = None, bedrooms: int | None = None,
                   amenities: list[str] | None = None,
                   currency: str = "USD",
                   delivery_status: str | None = None,
                   property_type: str | None = None,
                   *, page: int = 1, page_size: int = 20,
                   sort_by: str = "price", sort_order: str = "asc",
                   facets: bool | list[str] = True,
                   facet_filters: dict | None = None) -> dict:
    """Search the catalog and return a faceted, paginated response.

    `total` and facet counts describe all matching developments before
    pagination. Facets are mappings of known value to count; missing values are
    omitted rather than presented as real values. Amenity values use the
    canonical vocabulary from :mod:`normalize` when the extracted value is
    recognized. `unknown_data_count` counts matching developments with no
    useful structured fields, so it does not claim that partially missing
    fields are known.

    `facet_filters` accepts exact, case-insensitive values for basic facets and
    ORs values within one facet while ANDing separate facets. The existing
    `amenities` argument remains an AND filter for compatibility.
    """
    if isinstance(facets, dict):
        # Be forgiving for handlers that use `facets` for selected facet values.
        facet_filters = facets
        facets = True

    if (sort_order or "asc").lower() not in ("asc", "desc"):
        raise ValueError("sort_order must be 'asc' or 'desc'")
    if (sort_by or "price").lower() not in {
        "price", "price_range", "name", "location", "zone", "property_type",
        "delivery_status", "bedrooms",
    }:
        raise ValueError(f"unsupported sort_by: {sort_by}")

    results, unknown_data_count = _collect_search_results(
        location=location, max_price=max_price, min_price=min_price,
        bedrooms=bedrooms, amenities=amenities, currency=currency,
        delivery_status=delivery_status, property_type=property_type,
        facet_filters=facet_filters,
    )
    results = [_canonicalize_search_result(result) for result in results]
    _sort_results(results, sort_by, sort_order, currency)

    facet_fields = _DEFAULT_FACETS if facets is True else (facets or [])
    facet_data = _build_facets(results, facet_fields)

    page = max(1, int(page))
    page_size = max(1, int(page_size))
    start = (page - 1) * page_size
    return {
        "total": len(results),
        "page": page,
        "page_size": page_size,
        "results": results[start:start + page_size],
        "facets": facet_data,
        "unknown_data_count": unknown_data_count,
    }


def _collect_search_results(location: str | None = None,
                            max_price: float | None = None,
                            min_price: float | None = None,
                            bedrooms: int | None = None,
                            amenities: list[str] | None = None,
                            currency: str = "USD",
                            delivery_status: str | None = None,
                            property_type: str | None = None,
                            facet_filters: dict | None = None) -> tuple[list[dict], int]:
    """Apply filters to the whole catalog and return rows plus unknown count."""
    from . import currency as cur

    conn = db.get_conn()
    devs = conn.execute(
        "SELECT * FROM developments WHERE lifecycle_state = 'active'"
    ).fetchall()
    results = []
    unknown_data_count = 0

    for dev_row in devs:
        dev = dict(dev_row)
        slug = dev["slug"]
        docs = db.get_documents(slug)
        structured = _build_structured(slug, docs, dev)

        searchable_location = " ".join(
            str(dev.get(field) or "") for field in ("location", "zone")
        ).lower()
        if location and location.lower() not in searchable_location:
            continue
        if property_type and property_type.lower() not in (dev.get("property_type") or "").lower():
            continue
        if delivery_status and delivery_status.lower() != (dev.get("delivery_status") or "").lower():
            continue

        if bedrooms is not None:
            if not structured or not _matches_bedrooms(
                    (structured.get("unit_types") or "").lower(), bedrooms):
                continue

        if amenities:
            if not structured:
                continue
            dev_amenities = [str(a).lower() for a in (structured.get("amenities") or [])]
            if not all(any(str(need).lower() in a for a in dev_amenities)
                       for need in amenities):
                continue

        if max_price is not None or min_price is not None:
            if not structured:
                continue
            parsed = normalize.parse_price_range(structured.get("price_range"))
            pmin, pmax = parsed["min"], parsed["max"]
            if pmin is None:
                continue
            llm_cur = (structured.get("currency") or "").upper()
            src_cur = llm_cur if llm_cur in ("USD", "MXN", "CAD", "EUR") else parsed["currency"]
            pmin_c = cur.convert(pmin, src_cur, currency)
            pmax_c = cur.convert(pmax, src_cur, currency)
            if pmin_c is None:
                continue
            if max_price is not None and pmin_c > max_price:
                continue
            if min_price is not None and (pmax_c is None or pmax_c < min_price):
                continue

        result = {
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
            "_unknown_data": not _has_known_structured_data(structured),
        }
        if facet_filters and not _matches_facet_filters(result, facet_filters):
            continue
        results.append(result)

    # Unknown data is useful context for the caller, but only for the final
    # relevant catalog, not for rows excluded by a filter or facet selection.
    unknown_data_count = sum(1 for result in results if result.pop("_unknown_data"))
    return results, unknown_data_count


def _has_known_structured_data(structured: dict) -> bool:
    """Return whether extraction contains a useful field, not just metadata."""
    fields = ("price_range", "unit_types", "amenities", "region", "description",
              "financing_plan")
    return any(structured.get(field) not in (None, "", []) for field in fields)


def _canonicalize_search_result(result: dict) -> dict:
    result = dict(result)
    if result.get("amenities") is not None:
        raw = result["amenities"]
        if isinstance(raw, str):
            raw = [raw]
        result["amenities"] = normalize.normalize_amenities(raw)
    return result


def _facet_values(result: dict, field: str) -> list[str]:
    if field == "amenities":
        return result.get("amenities") or []
    if field == "bedrooms":
        return [str(value) for value in _bedroom_values(result.get("unit_types"))]
    value = result.get(field)
    if value is None or value == "":
        return []
    return [str(value)]


def _build_facets(results: list[dict], fields) -> dict:
    facets = {}
    for field in fields:
        counts = {}
        for result in results:
            for value in _facet_values(result, field):
                counts[value] = counts.get(value, 0) + 1
        facets[field] = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0].lower())))
    return facets


def _matches_facet_filters(result: dict, facet_filters: dict) -> bool:
    for field, selected in facet_filters.items():
        selected_values = selected if isinstance(selected, (list, tuple, set)) else [selected]
        if field == "amenities":
            canonical = normalize.normalize_amenities(selected_values)
            selected_values = canonical or selected_values
        selected_values = {str(value).lower() for value in selected_values}
        values = {value.lower() for value in _facet_values(
            _canonicalize_search_result(result), field
        )}
        if not values.intersection(selected_values):
            return False
    return True


def _bedroom_values(unit_types: str | None) -> list[int]:
    if not unit_types:
        return []
    text = str(unit_types).lower()
    values = [int(value) for value in re.findall(
        r"\b(\d+)\b(?=[^a-z]*(?:bed|bedroom|bedrooms|recamara|recamaras)\b)",
        text,
    )]
    if values:
        return sorted(set(values))
    return []


def _sort_results(results: list[dict], sort_by: str, sort_order: str,
                  currency: str) -> None:
    """Sort in place while keeping rows with unknown sort data at the end."""
    from . import currency as cur

    field = (sort_by or "price").lower()
    descending = (sort_order or "asc").lower() == "desc"
    known = []
    unknown = []
    for result in results:
        value = None
        if field in ("price", "price_range"):
            parsed = normalize.parse_price_range(result.get("price_range"))
            source = (result.get("currency") or "").upper()
            if source not in ("USD", "MXN", "CAD", "EUR"):
                source = parsed["currency"] or "USD"
            value = cur.convert(parsed["min"], source, currency) if parsed["min"] is not None else None
        elif field == "bedrooms":
            values = _bedroom_values(result.get("unit_types"))
            value = min(values) if values else None
        else:
            value = result.get(field)
            if isinstance(value, str):
                value = value.lower()
        (unknown if value is None else known).append((value, result))
    known.sort(key=lambda item: item[0], reverse=descending)
    results[:] = [result for _, result in known] + [result for _, result in unknown]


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
        structured = _build_structured(slug, docs, dev)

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


def _developer_source(doc: dict) -> bool:
    return str(doc.get("relevance") or "").strip().lower() == "developer"


def is_marketing_image(doc: dict) -> bool:
    """Return whether an image is eligible for a public marketing gallery."""
    return (db.public_source(doc) and not _developer_source(doc)
            and doc.get("is_real_estate", 1) != 0
            and doc.get("fresh_tag") != "construction")


def effective_document_type(slug: str, doc: dict) -> str:
    """Return the document type after applying any available extraction evidence."""
    manual_type = doc.get("doc_type_override")
    if manual_type:
        return manual_type
    doc_type = doc.get("doc_type") or "other"
    if doc_type == "video_tour" and str(doc.get("mime_type") or "").startswith("image/"):
        # Stored by the older classifier from a "PHOTOS & VIDEOS" folder name:
        # a still image is a photo (`classifier.classify_file`).
        return "other"
    if doc_type != "price_list":
        return doc_type
    try:
        # Correct legacy rows immediately when the filename is an explicit
        # financing document, even before its extraction has been refreshed.
        filename_type = classifier.classify_file(
            doc.get("drive_name") or "",
            doc.get("drive_path") or "",
            doc.get("mime_type") or "",
        )
        if filename_type in ("price_list", "financing_plan"):
            return filename_type
        extraction = document_reads.matching_extraction(dict(doc, dev_slug=slug))
        data = extraction.get("data") if extraction else None
        text = ""
        text_path = doc.get("text_path")
        if text_path and Path(text_path).exists():
            text = Path(text_path).read_text(encoding="utf-8", errors="ignore")
        return classifier.refine_document_type(doc_type, data, text)
    except Exception:
        # A legacy/partially initialized catalog must remain readable even when
        # extraction metadata is unavailable.
        return doc_type


def freshest_document(slug: str, doc_type: str) -> dict | None:
    """Newest stored document of `doc_type` for a development (or None).

    Orders by best-available timestamp — real Drive modified_time, falling
    back to ingestion time via _construction_timestamp — so a freshly
    uploaded price list wins over an older one regardless of filename.
    Only docs with a local file qualify (no local_path -> nothing to serve).
    """
    docs = []
    for doc in db.get_documents(slug):
        if not doc.get("local_path") or not db.public_source(doc):
            continue
        effective_type = effective_document_type(slug, doc)
        if effective_type == doc_type:
            docs.append({**doc, "doc_type": effective_type})
    if not docs:
        return None
    return max(docs, key=_construction_timestamp)


class DevelopmentNotPublished(RuntimeError):
    """A read required approved facts, but this development has no publication.

    Raised instead of extracting on read. Extraction belongs to ingestion
    (`docs/ARCHITECTURE.md` §4.1): a publisher that extracts
    produces a different answer depending on when it ran, so the same listing
    could be written twice in one day with different facts. The caller reports
    "not published" and the ingestion worker publishes the facts the catalog
    already has.
    """

    def __init__(self, dev_slug: str):
        self.dev_slug = dev_slug
        super().__init__(
            f"{dev_slug} has no approved MCP publication; publish it from "
            "ingestion before reading it for a consumer"
        )


def _operator_resale_status(row: dict | None) -> bool:
    """Whether an operator-entered `Resale` status outranks a class reading."""
    return str((row or {}).get("status") or "").strip().casefold() in {
        "resale", "re-sale", "reventa",
    }


def _class_withheld(withheld: dict | None, development_row: dict | None,
                    structured: dict | None) -> bool:
    """Whether the listing-type/sale-class projection is currently withheld."""
    if "listing_type" not in (withheld or {}):
        return False
    if _operator_resale_status(development_row):
        return False
    return not facts.withholding_overridden(structured, "listing_type")


def _delivery_withheld(withheld: dict | None, structured: dict | None) -> bool:
    if "delivery" not in (withheld or {}):
        return False
    return not facts.withholding_overridden(structured, "delivery")


def _apply_withholdings(slug: str, payload: dict, *,
                        dev: dict | None = None,
                        withheld: dict | None = None) -> dict:
    """Read overlay: clear fields projected from a reviewed withholding.

    Pure with respect to stored data: copies the payload blocks it masks and
    never alters a frozen publication revision. An operator override still
    wins (an explicit fact override, or an operator `Resale` status for the
    classification projection). A withholding whose source manifest, mapping
    revision or review identity moved is ignored by
    `facts.active_withholding_groups`, so stale claims do not resurface.
    """
    if not isinstance(payload, dict):
        return payload
    if withheld is None:
        withheld = facts.active_withholding_groups(slug)
    if not withheld:
        return payload
    development_row = dev if isinstance(dev, dict) else (
        db.get_development(slug) or {}
    )
    structured = payload.get("structured") if isinstance(
        payload.get("structured"), dict) else {}
    delivery_withheld = _delivery_withheld(withheld, structured)
    class_withheld = _class_withheld(withheld, development_row, structured)
    if not delivery_withheld and not class_withheld:
        return payload
    result = dict(payload)
    if delivery_withheld:
        development = result.get("development")
        if isinstance(development, dict):
            development = dict(development)
            for key in facts.WITHHOLDING_PROJECTIONS["delivery"]["development"]:
                if key in development:
                    development[key] = None
            result["development"] = development
        typed = result.get("typed_facts")
        if isinstance(typed, dict):
            typed = dict(typed)
            for key in facts.WITHHOLDING_PROJECTIONS["delivery"]["typed_facts"]:
                if key in typed:
                    typed[key] = None
            result["typed_facts"] = typed
    if class_withheld:
        development = result.get("development")
        if isinstance(development, dict):
            development = dict(development)
            for key in facts.WITHHOLDING_PROJECTIONS["listing_type"]["development"]:
                if key in development:
                    development[key] = None
            result["development"] = development
        structured = result.get("structured")
        if isinstance(structured, dict):
            structured = dict(structured)
            for key in ("listing_type", "sale_class"):
                if key in structured:
                    structured[key] = None
            for key in ("listing_type_evidence", "sale_class_evidence",
                        "listing_type_conflicts"):
                if key in structured:
                    structured[key] = []
            result["structured"] = structured
    return result


def _apply_sale_class(slug: str, payload: dict) -> dict:
    """Overlay the document-read sale class on a pinned payload.

    A publication is an immutable snapshot of what was sent, so it cannot carry a
    class that was read afterwards. Sale class is a *reading* of the same source
    documents, not a new extraction: re-running it does not make the payload stale,
    but leaving it out of the pinned copy makes the adapter disagree with the
    catalogue. Measured on `akua`: the catalogue said `completed`, the pinned
    payload had no class, and the site would have been told `presale`.

    Applied on read rather than by rewriting the publication, so a re-read never
    looks like a republish. A current reviewed withholding of the listing
    type/sale class suppresses the overlay and clears any pinned class fields,
    exactly as an operator `Resale` status already outranks the reader.
    """
    withheld = facts.active_withholding_groups(slug)
    development_row = db.get_development(slug) or {}
    payload = _apply_withholdings(slug, payload, dev=development_row,
                                  withheld=withheld)
    structured = payload.get("structured") if isinstance(
        payload.get("structured"), dict) else {}
    if _class_withheld(withheld, development_row, structured):
        return payload
    fact = db.get_development_sale_class(slug)
    if not fact or not fact.get("sale_class"):
        return payload
    structured = dict(payload.get("structured") or {})
    if _operator_resale_status(development_row):
        return payload
    structured["listing_type"] = {
        "presale": "Presale", "completed": "ForSale", "resale": "Resale",
    }.get(str(fact["sale_class"]).casefold())
    structured["sale_class"] = fact["sale_class"]
    structured["sale_class_evidence"] = fact.get("evidence") or []
    result = dict(payload)
    result["structured"] = structured
    return result


# The structured keys that make up the one typed price and its display form.
CURRENT_PRICE_KEYS = (
    "price", "price_range", "currency", "currency_source",
    "price_rejected", "price_reason", "price_observations",
)


def _current_property_details(documents, extractions):
    """Collect quoted bilingual facts from all current public property sources."""
    rows = {e.get("drive_file_id"): e for e in extractions}
    details = {}
    for doc in sorted(documents, key=lambda d: d.get("modified_time") or "", reverse=True):
        role = doc.get("doc_type_override") or doc.get("doc_type")
        row = rows.get(doc.get("drive_file_id"))
        if (role not in ("brochure", "technical_specs", "finishes_list", "master_plan")
                or not doc.get("publicly_shareable", 1)
                or doc.get("is_real_estate") == 0
                or (doc.get("relevance") or "listing") != "listing"
                or not row or row.get("doc_type") != role or not document_reads.version(doc)
                or row.get("document_hash") != document_reads.version(doc)):
            continue
        for item in row["data"].get("property_details") or []:
            if (not isinstance(item, dict) or not isinstance(item.get("source_quote"), str)
                    or not item["source_quote"].strip()):
                continue
            identity = tuple(item.get(k) for k in ("kind", "en", "es"))
            if all(isinstance(s, str) and s.strip() for s in identity):
                details.setdefault(identity, dict(item, source_id=row["drive_file_id"],
                                                  document_hash=row["document_hash"],
                                                  source_kind=role))
    return list(details.values())


def _current_brochure(documents, extractions):
    """Use only the latest brochure version. A tie must agree on the ask."""
    docs = [d for d in documents if (d.get("doc_type_override") or d.get("doc_type")) == "brochure"
            and d.get("is_real_estate") != 0
            and d.get("publicly_shareable", 1) and (d.get("relevance") or "listing") == "listing"]
    if not docs:
        return {}
    latest = max(d.get("modified_time") or "" for d in docs)
    readings = {e["drive_file_id"]: e for e in extractions if e.get("drive_file_id")}
    rows = []
    for doc in docs:
        if (doc.get("modified_time") or "") != latest:
            continue
        row = readings.get(doc.get("drive_file_id"))
        if (not row or row.get("doc_type", "brochure") != "brochure"
                or not document_reads.version(doc) or document_reads.version(doc) != row.get("document_hash")):
            return {}
        rows.append(row)
    asks = [(row["data"].get("resale_ask") or {}) for row in rows]
    if len({(a.get("amount"), a.get("currency")) for a in asks}) != 1:
        return {}
    return rows[0]


def with_current_price(dev: dict, payload: dict, *, draft=None) -> dict:
    """The payload with today's price fact in place of the one it was frozen with.

    A publication freezes the facts it approved, but the price is a present-tense
    claim: plan §3 and D1 say it is the newest *current* price list's, decided
    by `price_sqm.current_prices`, and the Atlas projection already reads it that
    way. A Susi row written from the frozen copy kept a figure its source no
    longer supports — a brochure or availability-map amount from the old chain,
    or a superseded list (`costera`, `magia-102g`) — and missed a list read after
    publication (`kolmena`). So a site write takes the price from the same
    composition the draft uses; prose, identity and every other fact stay the
    approved ones. The price never enters listing text, so frozen copy stays
    valid.

    A unit subject keeps its approved price: its operator-stated asking price is
    the evidence, and the draft composes the same one. A rental carries a
    monthly rent, never a sale price, and is left alone.
    """
    if not isinstance(payload, dict) or not isinstance(dev, dict) or not dev.get("slug"):
        return payload
    structured = payload.get("structured") if isinstance(payload.get("structured"), dict) else {}
    subject_kind = str(structured.get("subject_kind")
                       or db.subject_identity(dev).get("subject_kind")
                       or "development")
    approved = structured.get("price") or {}
    if subject_kind == "unit" and (not _operator_resale_status(dev) or (
            approved.get("source_kind") == "operator" and approved.get("scope") == "unit")):
        return payload
    from . import wix_content
    if wix_content.is_rental_listing(dev, structured):
        return payload
    if draft is None:
        draft = build_payload(dev, include_published=False)
    draft_structured = draft.get("structured") if isinstance(draft.get("structured"), dict) else {}
    result = dict(payload)
    merged = dict(structured)
    for key in CURRENT_PRICE_KEYS:
        if key in draft_structured:
            merged[key] = draft_structured[key]
        else:
            merged.pop(key, None)
    price = merged.get("price") or {}
    if price.get("source_kind") == "operator" and (
            subject_kind != "unit" or price.get("scope") != "unit"):
        # A manual development range cannot replace a missing current list.
        merged.update(price=None, price_range=None, price_observations=[],
                      price_reason="no current price list")
        price = {}
    merged.update(price_source=price.get("source_kind") or "none",
                  price_as_of=str(price.get("observed_at") or "")[:10] or None,
                  price_source_document_id=price.get("source_id"))
    merged.pop("price_usd_range_display", None)
    result["structured"] = merged
    result["price_per_sqm"] = draft.get("price_per_sqm") or {}
    # A pinned URL can now point at an older sheet or a different source.
    # Only project the current price's own public document from the draft.
    if price.get("source_kind") == "price_list" and price.get("source_id"):
        result["price_list_document"] = next((
            dict(doc) for doc in (draft.get("documents") or {}).get("primary") or []
            if doc.get("type") in ("price_list", "availability_map")
            and doc.get("drive_file_id") == price["source_id"]
        ), None)
    else:
        result.pop("price_list_document", None)
    development = result["development"] = dict(result.get("development") or {})
    if merged.get("price_range") or "price_range" in development:
        development["price_range"] = merged.get("price_range") or None
    if price.get("amount_min") is None and "price_history" in development:
        development["price_history"] = {}
    return result


def current_sale_payload(dev: dict, payload: dict, state: dict, *, draft=None) -> dict:
    """Keep every public price projection in sync without modifying the revision."""
    from . import freshness

    current = with_current_price(dev, payload, draft=draft)
    structured = dict(current.get("structured") or {})
    development = dict(current.get("development") or {})
    result = {**current, "structured": structured, "development": development}
    price = structured.get("price") or {}
    expired = state["state"] == freshness.EXPIRED
    if expired or price.get("amount_min") is None:
        price = {}
        structured.update(price=None, price_range=None, price_usd_range_display=None,
                          currency=None, currency_source=None, price_observations=[],
                          price_rejected=[])
        if expired:
            structured["price_reason"] = ("source_expired_not_shared"
                if state.get("source_state") in ("stale", "unreachable") else "undated_source")
        result["price_per_sqm"] = {}
        result.pop("price_list_document", None)
        structured["investment_metrics"] = []
        for group in (structured, development, result):
            for key in ("available_units", "sales_progress", "inventory", "availability",
                        "sold_percentage", "price_by_typology", "market_comparison"):
                group.pop(key, None)
        development["price_history"] = {}
    structured.update(price_source=price.get("source_kind") or "none",
                      price_source_document_id=price.get("source_id"),
                      price_as_of=str(price.get("observed_at") or "")[:10] or None)
    development["price_range"] = structured.get("price_range")
    if isinstance(result.get("typed_facts"), dict):
        typed = facts.structured_price(structured, subject_kind=structured.get("subject_kind"))
        result["typed_facts"] = {**result["typed_facts"], "price": typed,
                                 "price_status": typed.get("status")}
    return result


def _apply_price_history(slug: str, payload: dict) -> dict:
    """Overlay the current computed price history on a pinned payload.

    A publication is an immutable snapshot, so the history it carries is
    whatever had been recorded at approval time. History is a *reading* of the
    approvals we already hold, not a new fact about the development: a later
    approval appends a point to the same record, so re-reading it does not make
    the pinned payload stale and does not need a re-approval to stay current.
    Without this overlay the site would show the chart as it looked on the day
    the page was last published, forever.

    Applied on read rather than by rewriting the publication, so a re-read never
    looks like a republish.
    """
    development = payload.get("development")
    if not isinstance(development, dict):
        return payload
    result = dict(payload)
    withdrawn = (payload.get("structured") or {}).get("price_source") == "none"
    result["development"] = {**development, "price_history": {} if withdrawn else _price_history(slug)}
    return result


def _preferred_price_list(priced: list[dict], modified) -> dict:
    """The price sheet a listing should be quoted from.

    The newest readable sheet wins — plan §3 forbids preferring a list for its
    currency, so a newer peso price list beats an older dollar one. A sheet whose
    currency could not be read is not preferred over a readable one, but is
    still considered when nothing else exists.
    """
    def currency(extraction: dict) -> str:
        data = extraction.get("data") or {}
        value = str(data.get("currency") or "").strip().upper()
        if value in {"USD", "MXN", "EUR", "CAD"}:
            return value
        # "5,005,000 - 8,917,350 MXN" carries its currency in the range text.
        from . import normalize

        parsed = normalize.parse_price_range(str(data.get("price_range") or "")) or {}
        return str(parsed.get("currency") or "").strip().upper()

    # An unlabelled figure that cannot be a unit price is not a candidate at all.
    plausible = [e for e in priced if currency(e) or _looks_like_a_sale_price(e)]
    priced = plausible or priced
    readable = [e for e in priced if currency(e)]
    # A sheet whose currency could not be read is the last resort even when it
    # is the newest: quoting an unknown currency as the listing's price is worse
    # than quoting an older readable one.
    #
    # A tie on the modification time is broken by the file id, never by the
    # currency: the same set of sheets must always choose the same one, whatever
    # order they arrive in.
    return max(readable or priced,
               key=lambda e: (modified(e), str(e.get("drive_file_id") or "")))


def _looks_like_a_sale_price(extension: dict) -> bool:
    """Whether a price range is a whole unit price, at any plausible rate.

    A sheet with no readable currency that says "from 1,000" is a rent or a
    per-m² figure, not a listing's starting price; the same figure in pesos is a
    deposit. Below 300,000 in an unstated currency it is never the sale price of
    a unit in this market.
    """
    from . import normalize

    data = extension.get("data") or {}
    parsed = normalize.parse_price_range(str(data.get("price_range") or "")) or {}
    low = parsed.get("min")
    return low is not None and float(low) >= 300_000


def _price_history(slug: str) -> dict:
    """The recorded price points and the headline change for a listing page."""
    try:
        from . import price_history

        summary = price_history.summary(slug)
        if not summary:
            return {}
        # Estimates are excluded entirely: only a figure computed from the
        # price list's own unit rows is shown.
        points = [
            {"date": price_history.point_date(row),
             "sheet_date": row.get("sheet_date"),
             "approved_at": row["approved_at"], "price_range": row["price_range"],
             "currency": row.get("currency"), "price_min": row.get("price_min"),
             "price_min_usd": row.get("price_min_usd"),
             "method": row.get("method"), "unit_counts": row.get("unit_counts")}
            for row in price_history.history(slug)
            if row.get("method") == "computed"
        ]
        return {**summary, "history": points}
    except Exception:  # noqa: BLE001 - history never blocks a listing read
        log.exception("price history not available for %s", slug)
        return {}


def build_payload(dev: dict, lead_id: int | None = None, *,
                  include_published: bool = True,
                  require_published: bool = False) -> dict:
    """Assemble the full payload for a development.

    Public, non-lead reads use the last approved MCP publication when one
    exists. Draft generation passes ``include_published=False`` so preview
    composition never accidentally reads its own published snapshot.

    ``require_published=True`` is the consumer read path (publication, adapters):
    it returns the approved facts or raises, and never falls through to a live
    extraction. Without it the behaviour is unchanged, because the draft and
    ingestion paths legitimately compose facts that are not published yet.
    """
    if include_published and lead_id is None:
        try:
            published = db.get_latest_publication_revision(dev["slug"], "mcp")
        except sqlite3.OperationalError as exc:
            # The publication tables are additive; a legacy process may call
            # the catalog before the migration has run.
            if "no such table" not in str(exc):
                raise
            published = None
        if published and isinstance(published.get("payload"), dict):
            from . import freshness, wix_content
            payload = {k: v for k, v in published["payload"].items() if k != "_source_manifest"}
            if "structured" in payload and not wix_content.is_rental_listing(dev, payload["structured"]):
                payload = current_sale_payload(dev, payload, freshness.state_for(dev["slug"]))
            return _filter_private_source_files(
                dev["slug"], _apply_price_history(
                    dev["slug"], _apply_sale_class(dev["slug"], payload)))
        if require_published:
            raise DevelopmentNotPublished(dev["slug"])
    elif require_published:
        raise DevelopmentNotPublished(dev["slug"])
    slug = dev["slug"]
    withheld_groups = facts.active_withholding_groups(slug)
    docs = [
        {**doc, "doc_type": effective_document_type(slug, doc)}
        for doc in db.get_documents(slug)
        if db.public_source(doc)
    ]

    # Split documents vs images vs videos.
    #
    # A file is a DOCUMENT if it has a document doc_type (brochure, price_list,
    # availability_map, financing_plan, developer_profile, technical_specs,
    # finishes_list, master_plan, promo) — regardless of whether it's a PDF or
    # an image. A price list / brochure is often shared as a single
    # .png/.jpg/.webp; those must appear in the official documents list, not
    # the gallery. "other" is a document only when it's a PDF (an unclassified
    # doc); "other" images are gallery photos.
    DOC_DOC_TYPES = DOC_TYPES - {"video_tour"}
    media = [d for d in docs if d.get("local_path") and not _developer_source(d)]
    evidence = [d for d in docs if d.get("doc_type") in DOC_DOC_TYPES
                 or (d.get("doc_type") == "video_tour"
                     and not (d.get("local_path") or "").lower().endswith(
                         (".mp4", ".mov", ".webm", ".avi", ".mpeg")))
                 or (d.get("doc_type") == "other"
                     and (d.get("local_path") or "").lower().endswith(".pdf"))]
    documents = [d for d in evidence if d.get("local_path")]
    images = [d for d in media if d not in documents
              and not d.get("local_path", "").lower().endswith((".mp4", ".mov", ".webm", ".avi", ".mpeg"))]
    videos = [d for d in media if d["local_path"].lower().endswith((".mp4", ".mov", ".webm", ".avi", ".mpeg"))]

    # Group documents by type.
    by_type: dict[str, list[dict]] = {}
    for d in documents:
        # Keep company documents accessible without relabeling their stored
        # extraction role or presenting them as primary listing evidence.
        shown = {**d, "doc_type": "developer_profile"} if _developer_source(d) else d
        by_type.setdefault(shown.get("doc_type", "other"), []).append(shown)

    # Primary docs: the ones users care about most.
    primary_types = ["brochure", "price_list", "availability_map", "financing_plan", "promo"]
    primary_docs = []
    for t in primary_types:
        for d in by_type.get(t, []):
            primary_docs.append({
                "type": t,
                "drive_file_id": d.get("drive_file_id"),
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
            "drive_file_id": d.get("drive_file_id"),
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
                "drive_file_id": d.get("drive_file_id"),
                "label": _doc_label(d),
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "size_bytes": d.get("size_bytes"),
                "modified": d.get("modified_time"),
            })

    # Build structured source facts before gallery selection so a documented
    # resale can use the unit-listing image policy even when the canonical
    # status field is blank or a generic "Development" label.
    structured = _build_structured(slug, evidence, dev)
    canonical_listing_type = extract_info.normalize_listing_type(dev.get("status"))
    listing_type = (
        canonical_listing_type
        if canonical_listing_type in {"Resale", "Presale", "Rental"}
        else structured.get("listing_type") or canonical_listing_type
    )
    if _class_withheld(withheld_groups, dev, structured):
        listing_type = None

    # Image gallery — split marketing images from construction-progress shots.
    # Construction images keep their timestamps so users can see the
    # development's evolution over time.
    gallery_candidates = []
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
                "drive_file_id": d.get("drive_file_id"),
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "caption": d.get("caption"),
                "category": d.get("caption_category"),
                "timestamp": _construction_timestamp(d),
            })
        elif is_marketing_image(d):
            gallery_candidates.append({
                "drive_file_id": d.get("drive_file_id"),
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "caption": d.get("caption"),
                "category": d.get("caption_category"),
                "caption_category": d.get("caption_category"),
                "fresh_tag": d.get("fresh_tag"),
                "is_real_estate": d.get("is_real_estate", 1),
                "path": d.get("drive_path"),
            })
    rental_listing = listing_type == "Rental"
    resale_listing = listing_type == "Resale"
    gallery = classifier.select_gallery_images(
        gallery_candidates,
        limit=(config.LISTING_GALLERY_IMAGE_LIMIT if resale_listing
               else 13 if rental_listing else 10),
        fill_to_limit=rental_listing or resale_listing,
        rental=rental_listing,
        interior_first=resale_listing,
    )
    # Internal ranking metadata is not part of the public MCP payload.
    gallery = [{key: value for key, value in image.items()
                if key not in {"caption_category", "fresh_tag", "is_real_estate", "path"}}
               for image in gallery]
    # Sort construction updates by timestamp (oldest first = evolution timeline).
    construction_updates.sort(key=lambda x: x.get("timestamp") or "")

    # Videos (presentation/tour videos only — classified as video_tour).
    video_list = []
    for d in videos:
        if d.get("doc_type") == "video_tour":
            video_list.append({
                "drive_file_id": d.get("drive_file_id"),
                "name": d.get("drive_name"),
                "url": links.make_document_url(d["local_path"], lead_id),
                "size_bytes": d.get("size_bytes"),
            })

    # Basic info from extracted text (if present).
    basic_info = _extract_basic_info([d for d in documents if not _developer_source(d)])

    # Representative price/sqm per unit type, as published: the newest *current*
    # price list's own figures (plan §3). One flat column map cannot carry two
    # covered parts or a per-type price range, so that projection is lossy by
    # shape alone; the full reading rides beside it under `groups` and `price`
    # and a consumer that needs scope, dates or the notice reads that.
    price_per_sqm: dict = {}
    psqm_currency = None
    psqm_view: dict = {}
    try:
        psqm_view = price_sqm.current_columns(slug)
        price_per_sqm = psqm_view.get("values") or {}
        psqm_currency = psqm_view.get("currency")
    except Exception:
        pass

    # The top-level size is the one resolved view from `_build_structured`: a
    # settled reading and the document/sampled observations were already
    # classified there, so nothing here re-decides authority.
    size_range = {
        "min": structured.get("size_m2_min"),
        "max": structured.get("size_m2_max"),
    }

    # A developer named by an explicit document field wins, then the attribution
    # persisted from a read developer CV. The CV branch is what makes the link
    # reachable at all: `developer_entity.rebuild()` proved the company from the
    # CV text and then discarded which development it belonged to, so 102
    # developments had a developer entity and no developer on their listing.
    public_developer = (
        developer.explicit_developer_name(dev)
        or structured.get("developer_name")
    )
    # Never attach a different company's slug to an explicit developer name.
    developer_record = None
    link = developer_entity.current_link(dev["slug"])
    if link:
        entity = db.get_conn().execute("SELECT name FROM developers WHERE slug=?",
                                       (link["developer_slug"],)).fetchone()
        if not entity or (public_developer and not developer_entity.same_developer(
                entity["name"], public_developer)):
            link = None
        else:
            public_developer = public_developer or entity["name"]
    if link:
        developer_record = {
            "name": public_developer,
            "slug": link.get("developer_slug"),
            "evidence": link.get("evidence_kind"),
            "as_of": link.get("as_of"),
        }

    subject = db.subject_identity(dev)
    payload = {
        "development": {
            "name": dev.get("name"),
            "location": dev.get("location"),
            "property_type": dev.get("property_type"),
            "delivery": dev.get("delivery"),
            "delivery_status": dev.get("delivery_status"),
            "zone": dev.get("zone"),
            "developer": public_developer,
            "developer_evidence": developer_record,
            "status": listing_type or dev.get("status"),
            "listing_type": listing_type,
            "last_verified": dev.get("last_verified"),
            "summary": dev.get("summary"),
            # The same resolved price fact the structured view carries: a
            # subject that may not state an amount shows none, and the display
            # text is derived from the typed fact, never from the row.
            "price_range": structured.get("price_range"),
            "unit_configs": dev.get("unit_configs"),
            # Listing subject identity (S11): what this row is selling.
            "subject_kind": subject.get("subject_kind"),
            "parent_slug": subject.get("parent_slug"),
            "unit_code": subject.get("unit_code"),
            # The asking price as published over time (mcp_server/price_history).
            # Empty when nothing has been approved yet; a consumer shows the
            # evolution only when there is more than one point to show.
            "price_history": _price_history(dev["slug"]),
        },
        "price_per_sqm": {
            "values": price_per_sqm,
            "currency": psqm_currency,
            # Everything the column map cannot carry: the scope the figures
            # came from, the list's date, staleness and its dated notice, the
            # per-type range (price/m² and converted figures) and the source
            # document. Empty when the development has no current price list.
            "price": psqm_view.get("price"),
            "scope": psqm_view.get("scope"),
            "as_of": psqm_view.get("as_of"),
            "date_basis": psqm_view.get("date_basis"),
            "stale": psqm_view.get("stale"),
            "notice": psqm_view.get("notice"),
            "groups": psqm_view.get("groups") or [],
            "superseded": psqm_view.get("superseded") or [],
            "reason": psqm_view.get("reason"),
        },
        "size_m2_min": size_range["min"],
        "size_m2_max": size_range["max"],
        "lot_area_m2_min": structured.get("lot_area_m2_min"),
        "lot_area_m2_max": structured.get("lot_area_m2_max"),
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
        # Canonical geography. The raw location/zone/region stay in
        # `development` and `structured`; this is the interpretation both
        # consumers should filter and label with, computed once here instead of
        # in each adapter. Unresolved values say so rather than guessing.
        "geography": places.geography(dev, structured),
        # Typed facts: the same values with a basis and a scope, so a consumer or
        # a reviewer can tell an asking price from a deposit and a unit area from
        # a parking space. Raw fields above are unchanged.
        "typed_facts": facts.typed_facts(
            structured, dev, as_of=_facts_as_of(dev, docs),
        ),
        "fact_readings": _fact_readings(dev["slug"]),
        "stats": {
            "total_documents": len(documents),
            "total_images": len(images),
            "unclassified": len(other_docs),
        },
    }
    payload = _apply_withholdings(slug, payload, dev=dev, withheld=withheld_groups)
    if include_published and lead_id is None:
        from . import freshness, wix_content
        if not wix_content.is_rental_listing(dev, payload["structured"]):
            return current_sale_payload(dev, payload, freshness.state_for(slug), draft=payload)
    return payload


# ── Candidate = approved base + evidence-backed deltas (§3a 6.3) ───────────
#
# `extracted` is one mutable row per document, so composing from current data
# can silently drop a fact an approved revision published (the live preview saw
# 74/86 listings change, several by loss: price dropped, currency flipped,
# bathrooms gone). The candidate builder is the one composition a draft and an
# automatic update use: it starts from the approved revision for every
# fact-owned field the fresh composition withholds, and lets fresh evidence win.

# The fact-owned fields a candidate protects. An empty named field set (rather
# than a per-tenant flag) keeps this identical for every listing.
CANDIDATE_FACT_FIELDS = (
    "size_m2_min", "size_m2_max",
    "lot_area_m2_min", "lot_area_m2_max",
    "bedrooms_min", "bedrooms_max",
    "bathrooms", "garage_spaces",
    "price_range", "currency", "listing_type",
)

# Fact-owned fields that also appear verbatim at the payload top level; a kept
# value must be written in both places so the payload stays internally consistent.
_CANDIDATE_MIRRORED_FIELDS = (
    "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
)

# Fields whose "withheld" state is an empty value rather than a resolved None.
_CANDIDATE_TEXT_FIELDS = ("price_range", "currency", "listing_type")

# Identity and classification are not ordinary facts: a consumer pins them (the
# Wix link stores `currency`/`sale_status`) and deriving them from the catalogue
# moved 128 prices (docs/ARCHITECTURE.md §5.3). A fresh value
# that differs from the approved revision is therefore held for review rather
# than auto-applied — the same guarantee `dispute_corrections.IDENTITY_FIELDS` gives.
_CANDIDATE_REVIEW_GATED_FIELDS = {
    "currency": "identity_change_requires_review",
    "listing_type": "classification_change_requires_review",
}
# A held currency means the price string must not move to the new currency's
# figure: a USD amount next to a pinned MXN currency is the §5.6 defect.
_CURRENCY_PENDING_PRICE_REASON = "currency_change_pending_review"


def _candidate_fresh_value(structured: dict, field: str):
    """The freshly composed value for a fact-owned field, or None if withheld."""
    value = structured.get(field)
    if field in _CANDIDATE_TEXT_FIELDS:
        return value if value not in (None, "", [], {}) else None
    return value


def build_candidate_payload(dev_slug: str) -> dict:
    """Compose the current payload, then keep approved facts fresh evidence lost.

    Returns the ordinary fresh payload when there is no approved MCP revision.
    Otherwise, for each fact-owned field: a fresh resolved value wins (recorded
    in `changed` when it differs from the approved one); a fresh *withheld* value
    keeps the approved revision's value, marked `pending_review` with the reason
    the fresh composition withheld it. The approved payload is the base, so a
    field an approved review omitted is never resurrected. The kept value is not
    presented as current: `structured["candidate_basis"]` records it, and the
    field's resolution is tagged `approved_pending_review`. An explicit current
    reviewed withholding is a decision, not an evidence gap: it stays omitted,
    including the other bound of an unresolved range.

    `currency` and `listing_type` are review-gated: a fresh value that *differs*
    from the approved revision is kept from the approved revision and recorded
    `identity_change_requires_review` / `classification_change_requires_review`,
    not auto-applied. If currency is held, `price_range` is held with it
    (`currency_change_pending_review`), so a converted amount is never written
    against the pinned currency. A fresh value equal to the approved one is
    unchanged, and with no approved value a fresh value resolves normally.

    Consumer reads (`build_payload(include_published=True)`) are unchanged; only
    draft generation and automatic updates call this.
    """
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    payload = build_payload(dev, include_published=False)
    approved = db.get_latest_publication_revision(dev_slug, "mcp")
    approved_payload = (approved or {}).get("payload")
    if not isinstance(approved_payload, dict):
        return payload
    approved_structured = approved_payload.get("structured")
    if not isinstance(approved_structured, dict):
        approved_structured = {}

    structured = payload.setdefault("structured", {})
    if not isinstance(structured, dict):
        return payload
    withheld_groups = facts.active_withholding_groups(dev_slug)
    class_withheld = _class_withheld(withheld_groups, dev, structured)
    unresolved_entries = [
        item for item in (structured.get("unresolved") or [])
        if isinstance(item, dict)
    ]
    unresolved_by_field = {
        str(item.get("field")): item
        for item in unresolved_entries
    }
    reviewed_withheld = {
        item.get("field") for item in unresolved_entries
        if item.get("status") == "withheld"
    }
    resolution = structured.setdefault("resolution", {})
    if not isinstance(resolution, dict):
        resolution = {}
        structured["resolution"] = resolution

    changed: list[str] = []
    withheld: list[str] = []
    kept_pending_review: list[dict] = []
    kept_fields: set[str] = set()

    def _approved_value(field: str):
        value = approved_structured.get(field)
        if value is None and field in _CANDIDATE_MIRRORED_FIELDS:
            value = approved_payload.get(field)
        return value

    def _keep(field: str, value, reason: str) -> None:
        structured[field] = value
        if field in _CANDIDATE_MIRRORED_FIELDS:
            payload[field] = value
        if field == "price_range":
            # The kept string must not outlive the fact it came from: keep the
            # approved typed price beside it, so the delivered qualifier and
            # amounts are the ones the approved revision published.
            approved_price = approved_structured.get("price")
            if isinstance(approved_price, dict) and approved_price.get("shape"):
                structured["price"] = dict(approved_price)
            else:
                # A legacy approved revision has no typed price. Re-typing the
                # retained string is part of the candidate, so it is dated by the
                # payload's evidence (the approved revision's date when it has
                # one, else this composition's), never by the build clock: a
                # clock here moved the review identity of unchanged evidence and
                # made the held listing impossible to review.
                evidence_date = (
                    (approved_payload.get("typed_facts") or {}).get("as_of")
                    or (payload.get("typed_facts") or {}).get("as_of")
                )
                structured["price"] = facts.structured_price({
                    "price_range": value,
                    "currency": approved_structured.get("currency"),
                    "currency_source": approved_structured.get("currency_source"),
                    "listing_type": approved_structured.get("listing_type"),
                }, as_of=evidence_date)
            # `currency` is its own fact-owned field and is recorded by its own
            # iteration; only the price fact (which carries its currency) is
            # replaced here.
            development = payload.get("development")
            if isinstance(development, dict):
                development["price_range"] = value
        resolution[field] = {
            "kind": "approved_pending_review",
            "reason": reason,
            "source": "approved MCP revision",
            "revision_id": (approved or {}).get("id"),
            "input_hash": None,
        }
        if field not in kept_fields:
            kept_fields.add(field)
            kept_pending_review.append({"field": field, "reason": reason})
        if field in changed:
            changed.remove(field)

    for field in CANDIDATE_FACT_FIELDS:
        fresh = _candidate_fresh_value(structured, field)
        approved_value = _approved_value(field)
        if field == "listing_type" and class_withheld:
            # A current reviewed withholding clears the classification in the
            # candidate too; never resurrect the approved revision's class.
            fresh = None
            approved_value = None
        if fresh is not None:
            if approved_value is None:
                changed.append(field)
                continue
            if facts.values_equal(fresh, approved_value):
                continue
            review_reason = _CANDIDATE_REVIEW_GATED_FIELDS.get(field)
            if review_reason:
                # Identity/classification moved: hold the approved value for
                # review instead of auto-applying the change.
                _keep(field, approved_value, review_reason)
                continue
            changed.append(field)
            continue
        withheld.append(field)
        if (approved_value is None or field in reviewed_withheld
                or facts.BOUND_COMPANIONS.get(field) in reviewed_withheld):
            # Never revive an approved value over an explicit omission. A
            # reviewed withholding of either bound leaves no publishable pair.
            continue
        _keep(field, approved_value, _candidate_withheld_reason(
            field, unresolved_by_field))

    # A held currency pins the price too: never write a freshly converted amount
    # next to the approved currency. Nothing to do when the fresh price is
    # unchanged.
    if "currency" in kept_fields:
        approved_price = _approved_value("price_range")
        fresh_price = _candidate_fresh_value(structured, "price_range")
        if (approved_price is not None and fresh_price is not None
                and not facts.values_equal(fresh_price, approved_price)):
            _keep("price_range", approved_price, _CURRENCY_PENDING_PRICE_REASON)

    # A kept field now has a value (pending review), so it is no longer an
    # unresolved field of the candidate; the fresh gap stays recorded in
    # `candidate_basis["withheld"]` and in the field's resolution.
    if kept_fields and isinstance(structured.get("unresolved"), list):
        structured["unresolved"] = [
            item for item in structured["unresolved"]
            if not (isinstance(item, dict) and str(item.get("field")) in kept_fields)
        ]

    structured["candidate_basis"] = {
        "revision_id": (approved or {}).get("id"),
        "kept_pending_review": kept_pending_review,
        "changed": changed,
        "withheld": withheld,
    }
    if changed or kept_pending_review:
        # Keep the typed view consistent with the values the candidate publishes.
        try:
            payload["typed_facts"] = facts.typed_facts(
                structured, dev,
                as_of=(payload.get("typed_facts") or {}).get("as_of"),
            )
        except Exception:  # noqa: BLE001 - additive view; never fail composition
            pass
    return _apply_withholdings(dev_slug, payload, dev=dev,
                               withheld=withheld_groups)


def _candidate_withheld_reason(field: str, unresolved_by_field: dict) -> str:
    entry = unresolved_by_field.get(field) or {}
    reason = entry.get("reason") or entry.get("status")
    if reason:
        return str(reason)
    return "no_observation"


def _fact_readings(slug: str) -> dict:
    try:
        return db.get_active_fact_readings(slug)
    except Exception:  # additive table; a legacy process may not have it yet
        return {}


def _facts_as_of(dev: dict, docs: list[dict]) -> str | None:
    """The date the typed facts are as of: the evidence, not the build.

    A generated payload is compared with the last approved one to decide whether
    anything changed. A `now()` timestamp inside the facts would make every scan
    look like a change and queue a pointless update, so the date is the newest
    source modification (or the row's creation date).
    """
    dates = [str(doc.get("modified_time") or "")[:10] for doc in docs]
    dates.append(str(dev.get("created_at") or "")[:10])
    dates = [value for value in dates if value]
    return max(dates) if dates else None


def _count_value(value):
    """A bedroom/bathroom/garage count as an int when whole, else its number."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _unit_type_bedroom_bounds(unit_types) -> tuple[int | None, int | None]:
    """Bedroom bounds named by the source's unit-type list.

    "Studio, 1 Bedroom" means 0–1; "1, 2 & 3 Bedrooms" means 1–3; a
    "convertible to 3" two-bedroom means 2–3. This is a development mix, not a
    single unit, so the resolver can compare a document value against it.
    """
    try:
        values = sorted({int(value) for value in extract_info.bedroom_values(unit_types)})
    except (TypeError, ValueError):
        values = []
    if not values:
        return None, None
    return min(values), max(values)


def _dimension_observation(*, document_name, file_id, unit_types=None,
                           quote=None, document_hash=None) -> dict:
    """Identity keys for one dimension observation, with its scope proved here.

    The catalogue is where a document's own unit-type list, filename and content
    hash are available together, so the scope is derived once here instead of
    leaving `facts.normalize_conflicts` to guess "development" from a filename.
    The keys are additive: `source_id` and `source_document` still identify the
    document, and `document_hash` is its content hash.
    """
    identity = {
        "source_document": document_name,
        "source_id": file_id or None,
        "unit_types": unit_types or None,
        "source_quote": quote if quote else None,
    }
    observation = {key: value for key, value in identity.items() if value is not None}
    observation["scope"] = facts.observation_scope(identity)
    if document_hash:
        observation["document_hash"] = str(document_hash)
    return observation


def _build_structured(slug: str, documents: list[dict],
                      dev: dict | None = None) -> dict:
    """Merge lightweight extraction results into a clean per-development view.

    Returns:
      {
        "price_range": str | None,     # e.g. "2,000,000 - 2,500,000 MXN"
        "currency": str | None,
        "unit_types": str | None,      # e.g. "1 Bedroom"
        "size_m2_min/max": float | None, # interior unit area (not balcony/storage)
        "bedrooms_min/max": int | None, # documented unit configurations
        "description": str | None,     # document summary
        "developer_name": str | None,  # explicit source-document identity
        "total_units": int | None,     # development-wide total, not availability
        "total_units_source": str | None,
        "completed_projects": [str],  # explicit developer track-record names
        "developer_experience_years": int | None,
        "confidence": float | None,    # 0-1 data quality signal
        "sources": [str],              # which docs contributed
      }
    """
    # Callers such as search, compare, validation, and server handlers pass
    # raw database rows rather than build_payload's normalized copy. Apply the
    # same effective type here so a legacy payment sheet cannot contribute as a
    # price list through one of those paths.
    # The caller already holds the row (build_payload/find/search); reuse it
    # rather than reading it again.
    development_row = dev if isinstance(dev, dict) else (db.get_development(slug) or {})
    public_documents = [
        {**doc, "doc_type": effective_document_type(slug, doc)}
        if doc.get("doc_type") == "price_list" else doc
        for doc in documents if db.public_source(doc)
    ]
    # An explicit developer verdict means the document is about the company,
    # not this development's listing. Keep it out of listing composition while
    # retaining the narrow developer identity/track-record fields below.
    developer_documents = [
        doc for doc in public_documents
        if _developer_source(doc)
    ]
    documents = [
        doc for doc in public_documents
        if not _developer_source(doc)
    ]

    extractions = extract_info.get_extractions_for_dev(slug)
    legacy_vision_ids = extract_info.legacy_vision_only_matches(
        slug, public_documents, extractions,
    )
    developer_document_by_id = {
        str(doc.get("drive_file_id")): doc for doc in developer_documents
        if doc.get("drive_file_id")
    }
    developer_extractions = [
        extraction for extraction in extractions
        if str(extraction.get("drive_file_id") or "") in developer_document_by_id
        and str(extraction.get("drive_file_id") or "") not in legacy_vision_ids
        and (extraction.get("data") or {}).get("listing_type_basis") != "unverified_vision_only"
        and document_reads.matches(
            developer_document_by_id[str(extraction.get("drive_file_id"))],
            extraction,
        )
    ]
    visible_file_ids = {
        str(doc.get("drive_file_id")) for doc in documents if doc.get("drive_file_id")
    }
    # A document can be reclassified or hidden after it was already extracted.
    # Do not let its stale extraction survive that review and leak into public
    # structured facts (notably internal investor studies/price sheets).
    extractions = [
        extraction for extraction in extractions
        if not extraction.get("drive_file_id")
        or str(extraction.get("drive_file_id")) in visible_file_ids
    ]
    if not extractions:
        # Deterministic facts can still be recovered from local source text;
        # keep the structured result useful even when LLM extraction failed.
        extractions = []

    # §3a 6.2 — evidence gaps are explicit. A document whose text cannot be read,
    # that has no extraction at all, or whose current extraction was produced
    # from a different document version is recorded here. A *stale* extraction
    # (its recorded `document_hash` differs from the document's current md5) is
    # never used to compose facts: a later re-ingest of changed content is new
    # evidence, not a silent rewrite of the facts that fed an approved revision.
    # A legacy NULL hash cannot establish which version supplied a fact.
    extraction_by_file_id = {
        str(e.get("drive_file_id")): e for e in extractions if e.get("drive_file_id")
    }
    evidence_gaps: list[dict] = []
    stale_file_ids: set[str] = set()
    for document in documents:
        file_id = str(document.get("drive_file_id") or "")
        if not file_id:
            continue
        name = document.get("drive_name")
        text_chars = document.get("text_chars")
        if not document.get("text_path") or (
                text_chars is not None and int(text_chars or 0) <= 0):
            evidence_gaps.append({
                "document_id": file_id, "name": name, "gap": "no_text",
                "detail": "the document has no readable text",
            })
        extraction = extraction_by_file_id.get(file_id)
        if extraction is None:
            evidence_gaps.append({
                "document_id": file_id, "name": name, "gap": "no_extraction",
                "detail": "the document has not been extracted",
            })
            continue
        if not document_reads.matches(document, extraction):
            stale_file_ids.add(file_id)
            evidence_gaps.append({
                "document_id": file_id, "name": name, "gap": "stale_extraction",
                "detail": "the reading lacks a matching source version or category",
            })
        elif ((extraction.get("data") or {}).get("listing_type_basis") == "unverified_vision_only"
              or file_id in legacy_vision_ids):
            # Keep the reading for replay/charge protection, not public facts.
            stale_file_ids.add(file_id)
            evidence_gaps.append({
                "document_id": file_id, "name": name, "gap": "unverified_vision_only",
                "detail": "the image reading needs independent source evidence",
            })
    if stale_file_ids:
        extractions = [
            e for e in extractions
            if str(e.get("drive_file_id") or "") not in stale_file_ids
        ]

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
    doc_type_by_id = {
        doc.get("drive_file_id"): doc.get("doc_type")
        for doc in documents
        if doc.get("drive_file_id")
    }

    def _extraction_type(extraction: dict) -> str:
        """Use the source document's refined type when extraction is legacy."""
        drive_file_id = extraction.get("drive_file_id")
        return doc_type_by_id.get(drive_file_id) or classifier.refine_document_type(
            extraction.get("doc_type") or "other", extraction.get("data") or {}
        )

    price_list_exts = [e for e in extractions if _extraction_type(e) == "price_list"]
    priced_exts = [e for e in price_list_exts if e["data"].get("price_range")]
    best_price_ext = None
    if priced_exts:
        # The sheet chosen here supplies only *descriptive* fields (unit types,
        # description, region, financing plan). The listing's price is not taken
        # from an extraction at all any more (plan §3): `price_sqm.current_prices`
        # decides which stored sheet is current, by date, never by currency.
        best_price_ext = _preferred_price_list(priced_exts, _modified)
        price_list = best_price_ext["data"]
    else:
        price_list = price_list_exts[0]["data"] if price_list_exts else None
    brochure_exts = [e for e in extractions if _extraction_type(e) == "brochure"]
    # Prefer the brochure that actually has amenities (a dev may have several
    # brochures — e.g. an Issuu link page with no content plus the real
    # amenities brochure). Fall back to the first brochure.
    brochure_ext = next((e for e in brochure_exts
                         if e["data"].get("amenities")), None) \
        or (brochure_exts[0] if brochure_exts else None)
    brochure = brochure_ext["data"] if brochure_ext else None
    secondary_amenity_sources = [
        e["data"] for e in extractions
        if _extraction_type(e) in {"technical_specs", "master_plan"}
    ]
    secondary_descriptions = [
        e["data"] for e in extractions
        if _extraction_type(e) in {"technical_specs", "master_plan"}
        and e["data"].get("description")
    ]

    # Some older extractions predate the explicit identity/unit fields. Recover
    # those facts from the same local source text so existing developments do
    # not lose facts that are already present in their brochure.
    fact_text_parts = []
    listing_type_observations = []
    source_listing_type_conflicts = []
    dimension_fields = (
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "bedrooms_min", "bedrooms_max", "bathrooms", "garage_spaces",
    )
    source_quotes = {
        "size_m2_min": "size_m2_source_quote",
        "size_m2_max": "size_m2_source_quote",
        "lot_area_m2_min": "lot_area_m2_source_quote",
        "lot_area_m2_max": "lot_area_m2_source_quote",
        "bedrooms_min": "bedrooms_source_quote",
        "bedrooms_max": "bedrooms_source_quote",
        "bathrooms": "bathrooms_source_quote",
        "garage_spaces": "garage_spaces_source_quote",
    }
    # Scope needs the document's own unit-type list, and content identity needs
    # its hash, so build both lookups once for the evidence collection below.
    unit_types_by_file_id = {}
    hash_by_file_id = {str(d["drive_file_id"]): document_reads.version(d)
                       for d in documents if d.get("drive_file_id")}
    for extraction in extractions:
        file_id = str(extraction.get("drive_file_id") or "")
        data = extraction.get("data") if isinstance(extraction.get("data"), dict) else {}
        if file_id and data.get("unit_types"):
            unit_types_by_file_id[file_id] = data.get("unit_types")

    dimension_evidence = []
    document_text_by_id = {}
    operating_costs = []
    investment_metrics = []
    for document in documents:
        if (document.get("doc_type") not in DOC_TYPES
                or not db.public_source(document)):
            continue
        text_path = document.get("text_path")
        if text_path and Path(text_path).exists():
            try:
                source_text = extract_info.public_document_text(
                    Path(text_path).read_text(encoding="utf-8", errors="ignore")
                )
                fact_text_parts.append(source_text)
                if document.get("drive_file_id"):
                    document_text_by_id[str(document["drive_file_id"])] = source_text
                source_facts = extract_info.extract_document_facts(
                    source_text, slug.replace("-", " "),
                )
                # Primary listing materials can determine the listing type.
                # A technical-spec sheet may do so only when it explicitly
                # pairs a singular unit-for-sale heading with a ready/turnkey
                # statement; a generic mention of another project's sale
                # status is not evidence about this unit.
                primary_listing_types = {
                    "brochure", "price_list", "availability_map",
                }
                ready_unit_spec = (
                    document.get("doc_type") == "technical_specs"
                    and source_facts.get("listing_type_basis")
                    == "unit_for_sale_ready_for_occupancy"
                )
                if ((document.get("doc_type") in primary_listing_types or ready_unit_spec)
                        and source_facts.get("listing_type")):
                    listing_type_observations.append({
                        "value": source_facts["listing_type"],
                        "basis": source_facts.get("listing_type_basis"),
                        "source_kind": "document",
                        "source_document": document.get("drive_name"),
                        "source_id": document.get("drive_file_id"),
                        "source_quote": source_facts.get("listing_type_source_quote"),
                        "supporting_quote": source_facts.get("listing_type_supporting_quote"),
                    })
                elif (document.get("doc_type") in primary_listing_types
                      and source_facts.get("listing_type_conflict")):
                    source_listing_type_conflicts.append({
                        "source_kind": "document",
                        "source_document": document.get("drive_name"),
                        "source_id": document.get("drive_file_id"),
                        "presale_quote": source_facts.get("listing_type_source_quote"),
                        "resale_quote": source_facts.get("listing_type_supporting_quote"),
                    })
                for field in dimension_fields:
                    value = source_facts.get(field)
                    if value is None:
                        continue
                    file_id = str(document.get("drive_file_id") or "")
                    dimension_evidence.append({
                        "field": field, "value": value,
                        "source_kind": "document",
                        **_dimension_observation(
                            document_name=document.get("drive_name"),
                            file_id=document.get("drive_file_id"),
                            unit_types=unit_types_by_file_id.get(file_id),
                            quote=source_facts.get(source_quotes[field]),
                            document_hash=hash_by_file_id.get(file_id),
                        ),
                    })
                for cost in source_facts.get("operating_costs") or []:
                    operating_costs.append({
                        **cost, "source_kind": "document",
                        "source_document": document.get("drive_name"),
                        "source_id": document.get("drive_file_id"),
                    })
            except OSError:
                pass
    fact_text_parts.extend(
        str(e["data"].get("description") or "")
        for e in extractions
        if isinstance(e.get("data"), dict) and e["data"].get("description")
    )
    document_facts = extract_info.extract_document_facts(
        "\n".join(fact_text_parts), slug.replace("-", " "),
    )
    document_names = {
        str(doc.get("drive_file_id")): doc.get("drive_name")
        for doc in documents if doc.get("drive_file_id")
    }
    for extraction in extractions:
        data = extraction.get("data") or {}
        file_id = str(extraction.get("drive_file_id") or "")
        listing_type_value = extract_info.normalize_listing_type(
            data.get("listing_type") if isinstance(data, dict) else None,
        )
        source_text = document_text_by_id.get(file_id)
        extraction_type = _extraction_type(extraction)
        ready_unit_spec = (
            extraction_type == "technical_specs"
            and data.get("listing_type_basis")
            == "unit_for_sale_ready_for_occupancy"
        )
        if (listing_type_value in {"Resale", "Presale", "ForSale"}
                and source_text
                and (extraction_type in {
                    "brochure", "price_list", "availability_map",
                } or ready_unit_spec)):
            normalized_source = " ".join(source_text.split()).casefold()
            quote = " ".join(str(data.get("listing_type_source_quote") or "").split())
            support = " ".join(str(data.get("listing_type_supporting_quote") or "").split())
            basis = str(data.get("listing_type_basis") or "")
            quotes_verified = bool(quote) and quote.casefold() in normalized_source
            if basis == "unit_for_sale_ready_for_occupancy":
                quotes_verified = (
                    quotes_verified and bool(support)
                    and support.casefold() in normalized_source
                )
            if quotes_verified:
                observation = {
                    "value": listing_type_value,
                    "basis": basis,
                    "source_kind": "extraction",
                    "source_document": document_names.get(file_id),
                    "source_id": file_id,
                    "source_quote": quote,
                    "supporting_quote": support or None,
                }
                if not any(
                    item.get("source_id") == file_id
                    and item.get("value") == listing_type_value
                    for item in listing_type_observations
                ):
                    listing_type_observations.append(observation)
        for field in dimension_fields:
            value = data.get(field) if isinstance(data, dict) else None
            if value is None:
                continue
            # Source text may have yielded the same deterministic fact. Avoid
            # duplicating an identical observation from the same document.
            duplicate = any(
                item.get("field") == field and item.get("source_id") == file_id
                and str(item.get("value")) == str(value)
                for item in dimension_evidence
            )
            if not duplicate:
                dimension_evidence.append({
                    "field": field, "value": value, "source_kind": "extraction",
                    **_dimension_observation(
                        document_name=document_names.get(file_id),
                        file_id=file_id,
                        unit_types=(data.get("unit_types")
                                    if isinstance(data, dict) else None),
                        quote=(data.get(source_quotes[field])
                               if isinstance(data, dict) else None),
                        document_hash=hash_by_file_id.get(file_id),
                    ),
                })
        for field, destination in (("operating_costs", operating_costs),
                                  ("investment_metrics", investment_metrics)):
            source_text = document_text_by_id.get(file_id)
            if not source_text:
                continue
            normalized_source = " ".join(str(source_text).split()).casefold()
            items = (data.get(field) or []) if isinstance(data, dict) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                quote = " ".join(str(item.get("source_quote") or "").split())
                if not quote or quote.casefold() not in normalized_source:
                    continue
                with_source = {
                    **item,
                    "source_kind": "extraction",
                    "source_document": document_names.get(file_id),
                    "source_id": file_id,
                    "source_quote": quote,
                }
                if with_source not in destination:
                    destination.append(with_source)
    manual_fact_overrides = db.get_development_fact_overrides(slug)
    for field, override in manual_fact_overrides.items():
        dimension_evidence.append({
            "field": field, "value": override.get("value"),
            "source_kind": "manual_override",
            "source_document": override.get("source_label"),
            "source_id": None,
            "source_quote": override.get("source_quote"),
            # An owner override is a development-level resolved fact, and it
            # takes precedence over an AI reading for the same field.
            "scope": "development",
            "updated_at": override.get("updated_at"),
        })

    def _dedupe_by_source(items: list[dict], identifying_fields: tuple[str, ...]) -> list[dict]:
        unique = []
        seen = set()
        for item in items:
            key = tuple(item.get(field) for field in identifying_fields)
            if key not in seen:
                seen.add(key)
                unique.append(item)
        return unique

    operating_costs = _dedupe_by_source(
        operating_costs, ("source_id", "type", "amount", "currency", "period"),
    )
    investment_metrics = _dedupe_by_source(
        investment_metrics, ("source_id", "metric", "value", "source_quote"),
    )
    operating_cost_conflicts = []
    for cost_type in sorted({str(item.get("type") or "") for item in operating_costs}):
        observations = [item for item in operating_costs if item.get("type") == cost_type]
        values = {(item.get("amount"), item.get("currency"), item.get("period"))
                  for item in observations}
        if len(values) > 1:
            operating_cost_conflicts.append({"type": cost_type, "observations": observations})

    def _first_fact(field: str):
        # A developer-role source may identify its company, but cannot supply
        # development inventory, amenities, narrative, price, or dimensions.
        sources = extractions
        if field in {"developer_name", "developer_experience_years"}:
            sources = [*extractions, *developer_extractions]
        for extraction in sources:
            data = extraction.get("data") or {}
            value = data.get(field) if isinstance(data, dict) else None
            if value not in (None, "", "unknown", []):
                return value
        return document_facts.get(field)

    developer_name = _first_fact("developer_name")
    total_units = _first_fact("total_units")
    try:
        total_units = int(total_units) if total_units is not None else None
        if total_units is not None and total_units <= 0:
            total_units = None
    except (TypeError, ValueError):
        total_units = None
    total_units_source = _first_fact("total_units_source")
    experience_years = _first_fact("developer_experience_years")
    try:
        experience_years = int(experience_years) if experience_years is not None else None
        if experience_years is not None and experience_years < 0:
            experience_years = None
    except (TypeError, ValueError):
        experience_years = None

    completed_projects = []
    current_name = re.sub(r"[^a-z0-9]+", "", slug.casefold())
    for extraction in [*extractions, *developer_extractions]:
        data = extraction.get("data") or {}
        projects = data.get("completed_projects") if isinstance(data, dict) else None
        if not isinstance(projects, list):
            continue
        for project in projects:
            value = " ".join(str(project or "").split()).strip(" ,.;:-")
            value_norm = re.sub(r"[^a-z0-9]+", "", value.casefold())
            if value and value_norm != current_name and value not in completed_projects:
                completed_projects.append(value)
    for project in document_facts.get("completed_projects", []):
        if project not in completed_projects:
            completed_projects.append(project)
    completed_projects = completed_projects[:8]

    # ── price: one typed fact about this listing's subject (S11) ─────────────
    # The old chain picked an amount by document type (price_list → avail_map →
    # brochure → operator) without asking *whose* price it is, so one unit could
    # publish its project's "from" figure and a starting price could publish as
    # an exact asking price. Each candidate is now a typed observation carrying
    # the scope its own source proves; `facts.resolve_price` decides once, and
    # refuses an observation whose scope cannot describe the subject.
    subject = db.subject_identity(development_row)
    subject_kind = subject.get("subject_kind") or "development"
    price_observations: list[dict] = []
    # A price observation is dated by its own source. When a fixture (or a
    # legacy row) carries no date, the payload date is used instead of `now()`:
    # a build-time timestamp inside the facts makes every composition look like
    # a change and would invalidate an approved review identity.
    default_price_date = _facts_as_of(development_row, documents)

    def _price_observation(raw, *, source_kind: str, data: dict | None = None,
                           document_name: str | None = None,
                           file_id: str | None = None,
                           observed_at: str | None = None,
                           scope: str = "development") -> dict | None:
        """One typed price observation, with the scope its source states.

        A development sheet prices the project. An operator's unit entry or a
        verified brochure ask can price an individual home. Currency provenance
        follows the source: an
        extraction's currency is `model`, a currency token in the text is
        `stated_in_text`, and an operator's token is `operator`.
        """
        text_value = str(raw or "").strip()
        if not text_value:
            return None
        data = data if isinstance(data, dict) else {}
        observed_at = observed_at or default_price_date
        parsed_text = normalize.parse_price_range(text_value)
        stated = bool(parsed_text.get("currency_explicit"))
        if source_kind == "operator":
            # The operator wrote the string: a currency token in it is evidence,
            # a parser default is not (S10).
            evidence = "operator" if stated else "default"
            currency_value = None
        else:
            currency_value = data.get("currency")
            if data.get("currency_basis") == "inferred":
                evidence = "inferred"
            elif str(currency_value or "").upper() in {"USD", "MXN", "CAD", "EUR"}:
                # The extractor read the whole document and decides the currency.
                evidence = "model"
            elif stated:
                evidence = None
            else:
                # The legacy parser default (`MXN`) stays untrusted: `facts`
                # types it `currency_unknown`, and the gate still sees a price.
                evidence = "default"
                currency_value = parsed_text.get("currency")
        fact = facts.build_price_fact(
            text_value,
            currency=currency_value,
            currency_evidence=evidence,
            listing_type=(data.get("listing_type")
                          or development_row.get("status")),
            source=source_kind,
            issued_at=observed_at,
            observed_at=observed_at,
            subject=file_id,
            scope=scope,
            subject_kind=subject_kind,
            source_kind=source_kind,
        )
        observation = {
            **fact.as_dict(),
            "source_kind": source_kind,
            "source_document": document_name,
            "source_id": file_id,
        }
        price_observations.append(observation)
        return observation

    # The listing's price is the newest *current* price list's own figures
    # (plan §3). `price_sqm.current_prices` is the one place that decides which
    # stored sheet is current, so no observation is built here from an
    # `extract_info` range string, a brochure or an availability map: those say
    # what the folder held, not what the development is priced at now, and a
    # removed or superseded sheet must never come back as a price. A development
    # with no current list simply has no extracted price (its operator entry can
    # still stand).
    current = price_sqm.current_prices(slug)
    current_price = current.get("price") or {}
    low = current_price.get("min_price")
    high = current_price.get("max_price")
    explicit_resale = _operator_resale_status(development_row)
    explicit_resale_development = explicit_resale and subject_kind != "unit"
    if (low is not None or high is not None) and not explicit_resale_development:
        low = low if low is not None else high
        high = high if high is not None else low
        groups = current.get("groups") or []
        newest_group = (groups or [{}])[0]
        list_currency = current_price.get("currency") or current.get("currency")
        # The string is a rendering of the stored figures, not the source of
        # them: the resolver reads its amounts and typed shape, and the currency
        # is the list's own field (evidence `model`, the reader of the sheet).
        low_text = f"{low:,.2f}".removesuffix(".00")
        high_text = f"{high:,.2f}".removesuffix(".00")
        raw = f"{low_text} - {high_text} {list_currency or ''}".strip()
        _price_observation(
            raw,
            source_kind="price_list",
            data={"currency": list_currency,
                  "currency_basis": "inferred" if any(
                      group.get("currency_basis") == "inferred" for group in groups) else None,
                  "listing_type": development_row.get("status")},
            document_name=(newest_group.get("source") or {}).get("drive_name"),
            file_id=(newest_group.get("source") or {}).get("drive_file_id"),
            observed_at=current.get("as_of") or None,
            scope="development",
        )

    reading = _current_brochure(documents, brochure_exts)
    read_data = reading.get("data") or {}
    ask = read_data.get("resale_ask")
    if (ask and explicit_resale
            and _modified(reading)
            and not read_data.get("listing_type_conflict")):
        from . import freshness
        if freshness.state_for(slug)["state"] != freshness.EXPIRED:
            file_id = reading["drive_file_id"]
            observation = _price_observation(
                f"{ask['amount']:,} {ask['currency']}", source_kind="brochure",
                 data={"listing_type": "Resale"},
                 document_name=document_names.get(file_id), file_id=file_id,
                 observed_at=_modified(reading)[:10], scope="unit")
            if observation:
                observation.update(source_quote=ask["source_quote"],
                                   document_hash=reading["document_hash"])
                if ask.get("source_pages"):
                    observation["source_pages"] = ask["source_pages"]

    # A manual row is an operator-authored asking price. On a unit subject that
    # entry is evidence about *this unit* (`scope="unit"`), so it outranks a
    # project-level figure instead of being deleted by it; on a development it
    # stays a last-resort observation (an extracted price always wins).
    operator_price = str(development_row.get("price_range") or "").strip()
    if (development_row.get("source") == "manual" and operator_price
            and not explicit_resale_development):
        operator_scope = "unit" if subject_kind == "unit" else "development"
        _price_observation(
            operator_price,
            source_kind="operator",
            document_name=slug,
            file_id=None,
            observed_at=(str(development_row.get("last_verified")
                            or development_row.get("created_at") or "")[:10] or None),
            scope=operator_scope,
        )
        dimension_evidence.append({
            "field": "price_range",
            "value": operator_price,
            "scope": operator_scope,
            "source_kind": "operator",
            "source_id": slug,
            "source_document": slug,
            "quote": (development_row.get("summary") or operator_price),
            # Dated by the operator's own evidence: the row's verification date,
            # else the date the row was entered. `updated_at` is a database write
            # time, not evidence — it moves whenever anything touches the row
            # and would re-key the review of an unchanged listing.
            "observed_at": (development_row.get("last_verified")
                            or development_row.get("created_at")),
        })

    # A technical-specification sheet is not a price source for a development
    # (S10: a project-wide "from" figure must never become a listing's asking
    # price). On a unit it is exactly the evidence that has to be refused, and
    # naming it is what lets the refusal say so instead of staying silent.
    if subject_kind == "unit":
        for extraction in extractions:
            if _extraction_type(extraction) != "technical_specs":
                continue
            data = extraction.get("data") or {}
            if not data.get("price_range"):
                continue
            file_id = str(extraction.get("drive_file_id") or "") or None
            _price_observation(
                data["price_range"],
                source_kind="technical_specs",
                data=data,
                document_name=document_names.get(file_id) if file_id else None,
                file_id=file_id,
                observed_at=_modified(extraction) or None,
            )
            break

    unit_types = None
    if brochure and brochure.get("unit_types"):
        unit_types = brochure["unit_types"]
    elif price_list and price_list.get("unit_types"):
        unit_types = price_list["unit_types"]

    # The resolved size/bedroom/lot view is one projection of typed observations:
    # a document range (scope from its own unit_types), the sampled price/sqm
    # range and operator overrides. There is no overlap/tolerance union, no
    # "publish the sampled range" branch and no filename typology; the resolver
    # applies the one precedence rule and every field below reads its output.
    # The surface range of the units the current price lists price. It is a
    # size, not a price, so it is read from the served groups themselves rather
    # than from an older sheet or a stored legacy column.
    sampled_min = current.get("size_m2_min")
    sampled_max = current.get("size_m2_max")
    for field, value in (("size_m2_min", sampled_min), ("size_m2_max", sampled_max)):
        if value is not None:
            dimension_evidence.append({
                "field": field, "value": value,
                "source_kind": "price_sqm",
                "source_document": "sampled price list units",
                "scope": "development",
            })

    # The unit-type list is the development's own bedroom mix; it is one typed
    # observation, so a document value outside the mix is a conflict the resolver
    # reports instead of a rule that silently substitutes the value or the mix.
    unit_bed_min, unit_bed_max = _unit_type_bedroom_bounds(unit_types)
    if unit_bed_min is not None:
        mix_scope = facts.observation_scope({"unit_types": unit_types})
        for field, value in (("bedrooms_min", unit_bed_min),
                             ("bedrooms_max", unit_bed_max)):
            dimension_evidence.append({
                "field": field, "value": value,
                "source_kind": "unit_types",
                "source_document": "unit type list",
                "source_quote": unit_types,
                "unit_types": unit_types,
                "scope": mix_scope,
            })

    dimension_conflicts = []
    for field in dimension_fields:
        observations = [item for item in dimension_evidence
                        if item.get("field") == field and item.get("value") is not None]
        values = []
        for item in observations:
            value = item.get("value")
            if not any(str(value) == str(existing) for existing in values):
                values.append(value)
        if len(values) > 1:
            dimension_conflicts.append({"field": field, "observations": observations})

    resolved_view = _apply_fact_readings(slug, {
        "fact_evidence": dimension_evidence,
        "manual_fact_overrides": manual_fact_overrides,
        # Price is resolved by the same single call: one amount, for one
        # subject, with its shape and currency typed once (S11).
        "price_observations": price_observations,
        "subject_kind": subject_kind,
    }, documents=documents)
    price_fact = resolved_view.get("price") or {}
    price_range = resolved_view.get("price_range")
    currency = resolved_view.get("currency")
    currency_source = resolved_view.get("currency_source") or "none"
    size_m2_min = resolved_view.get("size_m2_min")
    size_m2_max = resolved_view.get("size_m2_max")
    lot_area_m2_min = resolved_view.get("lot_area_m2_min")
    lot_area_m2_max = resolved_view.get("lot_area_m2_max")
    bedrooms_min = _count_value(resolved_view.get("bedrooms_min"))
    bedrooms_max = _count_value(resolved_view.get("bedrooms_max"))
    bathrooms = _count_value(resolved_view.get("bathrooms"))
    garage_spaces = _count_value(resolved_view.get("garage_spaces"))

    # Amenities prefer primary listing documents, then fall back to explicit
    # shared features documented in technical specs or a master plan.
    amenity_sources = [
        source for source in (brochure, price_list, *secondary_amenity_sources)
        if source
    ]
    # Every brochure of the development counts, not only the first one that
    # names an amenity: Aurora Towers' first brochure lists a BBQ and golf, its
    # second the pools, gym and spa, and the listing showed only the first two.
    brochure_amenities: list = []
    for extraction in brochure_exts:
        values = extraction["data"].get("amenities") or []
        if isinstance(values, str):
            values = [item.strip() for item in values.split(",") if item.strip()]
        for value in values if isinstance(values, list) else []:
            if value not in brochure_amenities:
                brochure_amenities.append(value)
    amenities = brochure_amenities or next(
        (source["amenities"] for source in amenity_sources if source.get("amenities")),
        [],
    )

    description = None
    if brochure and brochure.get("description"):
        description = brochure["description"]
    elif price_list and price_list.get("description"):
        description = price_list["description"]
    elif secondary_descriptions:
        # Technical specifications and master plans can carry the only
        # unit-specific description (e.g. a condo spec sheet). Use that as a
        # descriptive fallback, but deliberately do not take their
        # development-wide "from" price as the unit's current asking price.
        description = secondary_descriptions[0]["description"]
    elif any(_extraction_type(e) in {"technical_specs", "master_plan"}
             for e in extractions):
        # Some full extractions successfully recover the typed unit facts but
        # return an empty prose description. Keep readiness grounded by
        # composing a short factual summary from those same document-backed
        # fields instead of silently dropping the listing description. Never
        # promote a project-wide "from" price from this secondary source.
        dev = db.get_development(slug) or {}
        summary_parts = []
        configuration = []
        if bedrooms_min is not None:
            configuration.append(
                f"{bedrooms_min} bedroom" + ("s" if bedrooms_min != 1 else "")
            )
        if bathrooms is not None:
            configuration.append(
                f"{bathrooms:g} bathroom" + ("s" if bathrooms != 1 else "")
            )
        property_label = str(dev.get("property_type") or "residential unit").strip().lower()
        if configuration:
            summary_parts.append(
                f"The source documents a {' and '.join(configuration)} {property_label}"
            )
        elif unit_types:
            summary_parts.append(f"The source documents {unit_types} {property_label}")
        elif property_label:
            summary_parts.append(f"The source documents a {property_label}")
        if size_m2_min is not None and summary_parts:
            area = (f"{size_m2_min:g} m²" if size_m2_max in (None, size_m2_min)
                    else f"{size_m2_min:g}–{size_m2_max:g} m²")
            summary_parts[0] += f" offering {area} of interior space"
        if summary_parts:
            summary_parts[0] += "."
        if total_units:
            summary_parts.append(
                f"The development is documented as containing {int(total_units)} units."
            )
        location_parts = [str(value).strip() for value in (
            dev.get("zone"), dev.get("location"),
        ) if value]
        if location_parts:
            summary_parts.append("The listed location is " + ", ".join(location_parts) + ".")
        if any("furnish" in str(item).casefold() for item in amenities):
            summary_parts.append("The source describes the unit as furnished.")
        if any(item.get("value") == "Resale" for item in listing_type_observations):
            summary_parts.append(
                "The listing source classifies the specific unit as for sale and turnkey ready."
            )
        if summary_parts:
            description = " ".join(summary_parts)
    if description and manual_fact_overrides:
        description = str(description)

        def _fmt_measure(value) -> str:
            try:
                numeric = float(value)
                return str(int(numeric)) if numeric.is_integer() else f"{numeric:g}"
            except (TypeError, ValueError):
                return str(value)

        if manual_fact_overrides.get("size_m2_min") and size_m2_min is not None:
            built_text = f"{_fmt_measure(size_m2_min)} m² built area"
            description = re.sub(
                r"(?i)\b[\d,.]+\s*(?:sq\.?\s*ft\.?|ft\s*(?:2|²)|m\s*(?:2|²))\s*"
                r"(?:of\s+)?(?:built|constructed|construction)(?:\s+area)?\b",
                built_text, description,
            )
        if manual_fact_overrides.get("lot_area_m2_min") and lot_area_m2_min is not None:
            lot_text = f"{_fmt_measure(lot_area_m2_min)} m² lot"
            description = re.sub(
                r"(?i)\b[\d,.]+\s*(?:sq\.?\s*ft\.?|ft\s*(?:2|²)|m\s*(?:2|²))\s*"
                r"(?:private\s+)?(?:lot|land|plot|terrain)(?:\s+area)?\b",
                lot_text, description,
            )
        if manual_fact_overrides.get("bedrooms_min") and bedrooms_min is not None:
            def _replace_bedroom_label(match):
                return f"{bedrooms_min}-bedroom" if "-" in match.group(0) else f"{bedrooms_min} bedrooms"
            description = re.sub(
                r"(?i)\b\d+\s*[- ]?\s*bed(?:room)?s?\b",
                _replace_bedroom_label, description,
            )
        if manual_fact_overrides.get("bathrooms") and bathrooms is not None:
            def _replace_bathroom_label(match):
                return f"{bathrooms:g}-bathroom" if "-" in match.group(0) else f"{bathrooms:g} bathrooms"
            description = re.sub(
                r"(?i)\b\d+(?:[.,]\d+)?\s*[- ]?\s*(?:full\s*)?bathrooms?\b",
                _replace_bathroom_label, description,
            )
        if manual_fact_overrides.get("garage_spaces") and garage_spaces is not None:
            description = re.sub(
                r"(?i)\b\d+\s*[- ]?\s*(?:car|vehicle)?\s*garage\b",
                f"{garage_spaces}-car garage", description, count=1,
            )
        applied_facts = []
        if manual_fact_overrides.get("size_m2_min") and size_m2_min is not None:
            applied_facts.append(f"{_fmt_measure(size_m2_min)} m² built area")
        if manual_fact_overrides.get("lot_area_m2_min") and lot_area_m2_min is not None:
            applied_facts.append(f"{_fmt_measure(lot_area_m2_min)} m² lot area")
        if manual_fact_overrides.get("bedrooms_min") and bedrooms_min is not None:
            applied_facts.append(f"{bedrooms_min} bedrooms")
        if manual_fact_overrides.get("bathrooms") and bathrooms is not None:
            applied_facts.append(f"{_fmt_measure(bathrooms)} bathrooms")
        if manual_fact_overrides.get("garage_spaces") and garage_spaces is not None:
            applied_facts.append(f"{garage_spaces}-car garage")
        if applied_facts:
            source_label = next(
                (manual_fact_overrides[field].get("source_label")
                 for field in manual_fact_overrides
                 if manual_fact_overrides[field].get("source_label")),
                "owner-provided reference",
            )
            description += f" Owner-provided reference ({source_label}): " + ", ".join(applied_facts) + "."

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
        if (_extraction_type(e) == "financing_plan"
                and e["data"].get("financing_plan")):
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
    listing_type_values = {
        item.get("value") for item in listing_type_observations
        if item.get("value") in {"Resale", "Presale", "ForSale"}
    }
    listing_type = next(iter(listing_type_values)) if len(listing_type_values) == 1 else None
    listing_type_conflicts = list(source_listing_type_conflicts)
    if len(listing_type_values) > 1:
        listing_type_conflicts.extend(listing_type_observations)
    listing_type_evidence = (
        [item for item in listing_type_observations
         if item.get("value") == listing_type]
        if listing_type else []
    )

    # The sale class is a reading judgement, not a label lookup: rules on the same
    # catalogue produced both false resales (a salesbook's "on-resale prices") and
    # missed ones (a single-unit resale filed under an unclassified document). A
    # document-reading verdict replaces the rules only when it quotes the source,
    # and it names three classes because "built but unsold" is neither a presale
    # nor a resale (§5.9).
    #
    # A human-entered `Resale` is not overruled by the reader. Measured 2026-12-03,
    # every disagreement was a real case of both being true: a completed
    # development whose remaining stock is being resold by owners (`areia-tulum`,
    # `club-aqua`, `torre-48`). The reader was describing the building; the CRM was
    # describing the unit on offer. An operator statement wins, and the reading is
    # kept as evidence of what the building is.
    # The caller already holds the row (build_payload/find/search); reuse it
    # rather than reading it again.
    development_row = dev if isinstance(dev, dict) else (db.get_development(slug) or {})
    withheld_groups = facts.active_withholding_groups(slug)
    class_withheld = _class_withheld(
        withheld_groups, development_row,
        {"manual_fact_overrides": manual_fact_overrides},
    )
    if class_withheld:
        listing_type = None
        listing_type_evidence = []
        listing_type_conflicts = []
        sale_class_fact = None
    else:
        sale_class_fact = db.get_development_sale_class(slug)
    operator_resale = _operator_resale_status(development_row)
    if sale_class_fact and sale_class_fact.get("sale_class") and not operator_resale:
        listing_type = {
            "presale": "Presale", "completed": "ForSale", "resale": "Resale",
        }.get(str(sale_class_fact["sale_class"]).casefold(), listing_type)
        listing_type_evidence = [{
            "value": listing_type,
            "basis": f"document_reading_{sale_class_fact.get('confidence') or 'low'}",
            "source_kind": "document_reading",
            "source_document": (sale_class_fact.get("evidence") or [{}])[0].get("document"),
            "source_quote": (sale_class_fact.get("evidence") or [{}])[0].get("quote"),
            "reasoning": sale_class_fact.get("reasoning"),
        }]
        listing_type_conflicts = []

    result = {
        # The typed price is the fact; `price_range` is its own rendered display
        # text (None when the subject may not state a price), never an
        # independent computation.
        "price": price_fact or None,
        "property_details": _current_property_details(documents, extractions),
        "price_range": price_range,
        "currency": currency,
        "currency_source": currency_source,
        "price_rejected": resolved_view.get("price_rejected") or [],
        "price_reason": resolved_view.get("price_reason"),
        "subject_kind": subject_kind,
        "unit_types": unit_types,
        "size_m2_min": size_m2_min,
        "size_m2_max": size_m2_max,
        "lot_area_m2_min": lot_area_m2_min,
        "lot_area_m2_max": lot_area_m2_max,
        "bedrooms_min": bedrooms_min,
        "bedrooms_max": bedrooms_max,
        "bathrooms": bathrooms,
        "garage_spaces": garage_spaces,
        # The one resolved view and its provenance: every other size/bedroom
        # projection (top-level, typed facts, copy) reads these values.
        "resolution": resolved_view.get("resolution") or {},
        "unresolved": resolved_view.get("unresolved") or [],
        "operating_costs": operating_costs,
        "operating_cost_conflicts": operating_cost_conflicts,
        "investment_metrics": investment_metrics,
        "fact_evidence": dimension_evidence,
        "fact_conflicts": dimension_conflicts,
        "manual_fact_overrides": manual_fact_overrides,
        "developer_name": developer_name,
        "total_units": total_units,
        "total_units_source": total_units_source,
        "completed_projects": completed_projects,
        "developer_experience_years": experience_years,
        "listing_type": listing_type,
        "listing_type_evidence": listing_type_evidence,
        "listing_type_conflicts": listing_type_conflicts,
        "amenities": amenities,
        "region": region,
        "description": description,
        "financing_plan": financing_plan,
        "confidence": confidence,
        "sources": [_extraction_type(e) for e in extractions],
        # §3a 6.2: documents that could not contribute evidence (no text, no
        # extraction, or a stale extraction). Reported and countable; never a
        # hard gate by itself.
        "evidence_gaps": evidence_gaps,
    }
    if resolved_view.get("applied_readings"):
        result["applied_readings"] = resolved_view["applied_readings"]
    if resolved_view.get("suppressed_readings"):
        result["suppressed_readings"] = resolved_view["suppressed_readings"]
    return result


def _apply_fact_readings(slug: str, structured: dict, *,
                         documents: list[dict] | None = None) -> dict:
    """The single resolved view: readings over observations, once.

    Loads the active readings, drops the ones whose source content, mapping
    revision or interpretation version moved, then calls `facts.resolve_facts`
    exactly once and writes every resolved field plus its provenance, the
    unresolved fields and the suppressed readings into `structured`.

    Only development-scope readings for a readable field apply. A typology
    reading stays available in the payload for the consumer but does not replace
    the development value. A current owner override wins over an AI reading.
    A field's already-composed numeric value is treated by the resolver as its
    extracted observation, so overlaying a reading does not drop it.

    The typed price is part of the same call: `price_observations` +
    `subject_kind` in, `price` / `price_range` / `currency` / `currency_source`
    / `price_rejected` out. `price_range` is `facts.price_display(price)`.
    """
    structured.setdefault("fact_evidence", [])
    overrides = structured.get("manual_fact_overrides") or {}
    if documents is None:
        try:
            documents = db.get_documents(slug)
        except Exception:
            documents = []
    documents_by_id = {
        str(document.get("drive_file_id")): document
        for document in documents if document.get("drive_file_id")
    }
    try:
        mapping = db.get_current_drive_mapping(slug) or {}
        mapping_revision = mapping.get("revision")
    except Exception:
        mapping_revision = None
    source_manifest_hash = None
    try:
        from . import dispute_corrections
        # The reviewed manifest covers every document in the development (the
        # payload's `documents` list excludes images); recompute it from the
        # catalogue rows so a withholding's binding matches the review packet.
        source_manifest_hash = dispute_corrections.source_manifest_hash(slug)
    except Exception:  # noqa: BLE001 - legacy readings lack the manifest binding
        source_manifest_hash = None

    suppressed = []
    readings: dict[str, dict] = {}
    try:
        active = db.get_active_fact_readings(slug)
    except Exception:  # additive table; a legacy process may not have it yet
        active = {}
    for key, reading in (active or {}).items():
        field_name = reading.get("field_name")
        if reading.get("scope") != "development":
            continue
        if field_name not in facts.READABLE_FIELDS:
            continue
        current, reason = db.fact_reading_is_current(
            reading, documents_by_id=documents_by_id,
            mapping_revision=mapping_revision,
            source_manifest_hash=source_manifest_hash,
        )
        if not current:
            suppressed.append({"field": field_name, "reason": reason or "not current"})
            continue
        readings[key] = reading

    subject_kind = str(structured.get("subject_kind") or "development")
    resolved = facts.resolve_facts(
        structured, current_readings=readings, overrides=overrides,
        subject_kind=subject_kind,
    )
    for field_name, value in resolved["values"].items():
        structured[field_name] = value
    structured["resolution"] = resolved["provenance"]
    structured["unresolved"] = resolved["unresolved"]
    # One typed price, and the display string derived from it. A subject that
    # may not state the amount it was offered (a unit against a project price)
    # publishes no `price_range` at all rather than the other subject's figure.
    price = resolved.get("price") or {}
    structured["price"] = price or None
    structured["price_range"] = facts.price_display(price)
    structured["currency"] = price.get("currency")
    structured["currency_source"] = price.get("currency_source") or "none"
    structured["price_rejected"] = resolved.get("price_rejected") or []
    structured["price_reason"] = resolved.get("price_reason")

    applied = []
    for field_name, entry in resolved["provenance"].items():
        if entry.get("kind") != "reading":
            continue
        reading = next(
            (item for item in readings.values()
             if item.get("field_name") == field_name), None,
        )
        applied.append({
            "field": field_name,
            "value": resolved["values"].get(field_name),
            "source": (reading or {}).get("source_label") or entry.get("source"),
            "quote": (reading or {}).get("source_quote"),
            "reading_version": (reading or {}).get("reading_version"),
        })
    if applied:
        structured["applied_readings"] = applied
    suppressed.extend(resolved["suppressed"])
    if suppressed:
        structured["suppressed_readings"] = suppressed
    return structured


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
    if dev.get("developer"):
        meta.append(f"🏗️ Developer: {dev['developer']}")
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
    if (structured.get("price_range") or structured.get("unit_types")
            or structured.get("total_units") or structured.get("description")):
        lines.append("\n### ✨ Highlights")
        if structured.get("price_range"):
            cur = structured.get("currency")
            lines.append(f"- 💰 **Price range:** {structured['price_range']}"
                         f"{f' ({cur})' if cur and cur != 'unknown' else ''}")
        if structured.get("unit_types"):
            lines.append(f"- 🛏️ **Unit types:** {structured['unit_types']}")
        if structured.get("total_units"):
            source = structured.get("total_units_source")
            source_text = f' (source: "{source}")' if source else ""
            lines.append(
                f"- 🧮 **Total units:** {structured['total_units']}{source_text}"
            )
        if structured.get("developer_name") and not dev.get("developer"):
            lines.append(f"- 🏗️ **Source-identified developer:** {structured['developer_name']}")
        if structured.get("completed_projects"):
            projects = ", ".join(structured["completed_projects"][:8])
            lines.append(f"- 📚 **Developer projects reported in source materials:** {projects}")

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
                f"prices and project facts.*"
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
    if dev.get("developer"):
        lines.append(f"**Developer:** {dev['developer']}")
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
