# -*- coding: utf-8 -*-
"""Legacy Wix copy generation, with an MCP-backed source adapter.

The Wix collection content is deliberately generated with the same editorial
steps and output conventions as ``REAIupdate/webflow/wix_update.py``. This
module changes the source boundary (Qdrant payload -> current MCP catalog and
publicly-shareable extracted documents), not the Wix copy schema.
"""
from __future__ import annotations

import hashlib
import html
import importlib.util
import json
import re
from pathlib import Path

from . import catalog, config, db, rental_listing


class WixContentError(RuntimeError):
    """Raised when the legacy-quality Wix copy could not be generated."""


_LEGACY_WRITER = None


def _legacy_writer_module():
    """Load the original writer without importing its Qdrant-only CLI dependencies."""
    global _LEGACY_WRITER
    if _LEGACY_WRITER is not None:
        return _LEGACY_WRITER
    path = config.REAI_ROOT / "webflow" / "wix_update.py"
    if not path.is_file():
        raise WixContentError("The original Wix writer is not available in REAI_ROOT")
    spec = importlib.util.spec_from_file_location("casamigo_legacy_wix_update", path)
    if not spec or not spec.loader:
        raise WixContentError("Could not load the original Wix writer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _LEGACY_WRITER = module
    return module


def legacy_field_mapping() -> dict:
    """Return the canonical destination mapping from the original Wix script."""
    return dict(_legacy_writer_module().FIELD_MAPPING)


def _source_text(dev: dict, payload: dict) -> str:
    """Build detailed, public-safe prose input from current MCP document rows."""
    pieces = []
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = is_rental_listing(dev, structured)
    rent_display = rental_listing.format_monthly_rent(structured.get("rental_price")) if rental else None
    price_value = (
        rent_display if rental
        else structured.get("price_range") or development.get("price_range")
    )
    for label, value in (
        ("Catalog description", structured.get("description")),
        ("Development summary", development.get("summary")),
        ("Unit types", structured.get("unit_types")),
        ("Monthly rent" if rental else "Price range", price_value),
        ("Delivery", development.get("delivery") or structured.get("delivery")),
        ("Amenities", ", ".join(str(item) for item in (structured.get("amenities") or []))
         if isinstance(structured.get("amenities") or [], list)
         else str(structured.get("amenities") or "")),
        ("Financing", structured.get("financing_plan")),
    ):
        if value:
            pieces.append(f"{label}: {value}")

    manual = structured.get("manual_fact_overrides") or {}
    manual_quotes = list(dict.fromkeys(
        str(item.get("source_quote") or "").strip()
        for item in manual.values()
        if isinstance(item, dict) and item.get("source_quote")
    ))
    for quote in manual_quotes:
        pieces.append(f"Owner-provided reference (highest-priority reviewed source): {quote}")

    documents = db.get_documents(dev["slug"])
    eligible = []
    for doc in documents:
        if not doc.get("publicly_shareable", 1) or doc.get("relevance") == "mismatch":
            continue
        if catalog.effective_document_type(dev["slug"], doc) not in {
            "brochure", "price_list", "technical_specs", "financing_plan",
        }:
            continue
        text_path = doc.get("text_path")
        if not text_path or not Path(text_path).is_file():
            continue
        try:
            text = Path(text_path).read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        # Some otherwise public brochures append internal broker/commission or
        # tax-only appendices. Never pass those sections to public-copy generation.
        marker = re.search(
            r"(?im)^\s*(?:INFORMACI[ÓO]N\s+PARA\s+BROKERS?|BROKER(?:S)?\s+ONLY|"
            r"NOT\s+FOR\s+(?:PUBLIC|LISTING)|INTERNAL\s+ONLY)\b.*$",
            text,
        )
        if marker:
            text = text[:marker.start()].rstrip()
        manual = (payload.get("structured") or {}).get("manual_fact_overrides") or {}
        if manual:
            if manual.get("size_m2_min"):
                value = manual["size_m2_min"].get("value")
                text = re.sub(
                    r"(?i)\b[\d,.]+\s*(?:sq\.?\s*ft\.?|f\s*t\s*(?:2|²)|"
                    r"m\s*(?:2|²))\s*(?:of\s+)?(?:b\s*u\s*i\s*l\s*t|"
                    r"built|constructed|construction)(?:\s+area)?\b",
                    f"{value} m² built area", text,
                )
            if manual.get("lot_area_m2_min"):
                value = manual["lot_area_m2_min"].get("value")
                text = re.sub(
                    r"(?i)\b[\d,.]+\s*(?:sq\.?\s*ft\.?|f\s*t\s*(?:2|²)|"
                    r"m\s*(?:2|²))\s*(?:private\s+)?(?:l\s*o\s*t|lot|land|"
                    r"plot|terrain)(?:\s+area)?\b",
                    f"{value} m² lot area", text,
                )
            if manual.get("bathrooms"):
                value = manual["bathrooms"].get("value")
                text = re.sub(
                    r"(?i)\b\d+(?:[.,]\d+)?\s*(?:full\s*)?bathrooms?\b",
                    f"{value} bathrooms", text,
                )
        if text:
            eligible.append((str(doc.get("modified_time") or doc.get("created_at") or ""),
                             str(doc.get("drive_name") or "source document"), text))
    # Newest source first. A bounded input keeps the writer useful for larger
    # brochures without silently passing tax/private or unrelated records.
    for _modified, name, text in sorted(eligible, reverse=True):
        pieces.append(f"Public source document ({name}):\n{text[:10000]}")
    return "\n\n".join(pieces)[:24000]


def legacy_source_payload(dev: dict, payload: dict) -> dict:
    """Normalize the MCP catalog into the source keys consumed by the old writer."""
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = is_rental_listing(dev, structured)
    gallery = payload.get("gallery") or []
    price_values = (payload.get("price_per_sqm") or {}).get("values") or {}
    unit_prices = []
    for key, value in price_values.items():
        match = re.search(r"(?:price_)?(\d+)_bed", str(key), re.I)
        if match:
            unit_prices.append({"bedrooms": int(match.group(1)), "price": value})
    unit_types = structured.get("unit_types") or ""
    if unit_types and not unit_prices:
        unit_prices = [
            {"bedrooms": int(value)}
            for value in re.findall(r"(?i)(\d+)\s*(?:bed(?:room)?s?|rec[aá]maras?)", str(unit_types))
        ]
    images = [{"url": image.get("url"), "alt_text": image.get("caption") or image.get("name") or ""}
              for image in gallery if image.get("url")]
    details = _source_text(dev, payload)
    size_min = structured.get("size_m2_min")
    size_max = structured.get("size_m2_max")
    if size_min is None:
        size_min = payload.get("size_m2_min")
    if size_max is None:
        size_max = payload.get("size_m2_max")
    if size_min is None:
        size_match = re.search(
            r"(?im)^\s*(?:construction(?:\s+size)?|construcci[oó]n)\s*[:\-]\s*"
            r"([\d,]+(?:\.\d+)?)\s*(?:m(?:2|²)|sqm)\b", details,
        )
        if size_match:
            size_min = float(size_match.group(1).replace(",", ""))
            size_max = size_min
    rental_price = structured.get("rental_price") if rental else None
    price_display = (
        rental_listing.format_monthly_rent(rental_price)
        if rental else structured.get("price_range") or development.get("price_range")
    )
    documents = db.get_documents(dev["slug"])
    display_name = (
        rental_listing.extract_rental_property_name(dev, documents)
        if rental else dev.get("name") or dev.get("slug")
    )
    return {
        "development_name": display_name,
        "city": dev.get("location") or development.get("location") or "",
        "region": dev.get("zone") or development.get("zone") or structured.get("region") or "",
        "summary": structured.get("description") or development.get("summary") or "",
        "details": details,
        "amenities_list": structured.get("amenities") or [],
        "investment_highlights": structured.get("investment_highlights"),
        "unit_prices": unit_prices,
        "price_usd_range_display": price_display,
        "price_usd_range": price_display,
        "rental_price": rental_price,
        "unit_types": structured.get("unit_types") or "",
        "lot_area_m2_min": structured.get("lot_area_m2_min"),
        "lot_area_m2_max": structured.get("lot_area_m2_max"),
        "size_m2_min": size_min,
        "size_m2_max": size_max,
        "available_property_types": [dev.get("property_type") or development.get("property_type")]
        if (dev.get("property_type") or development.get("property_type")) else [],
        "bedrooms": structured.get("bedrooms"),
        "bedrooms_min": structured.get("bedrooms_min"),
        "bedrooms_max": structured.get("bedrooms_max"),
        "bathrooms": structured.get("bathrooms"),
        "garage_spaces": structured.get("garage_spaces"),
        "listing_type": (
            "Rental" if rental else
            dev.get("listing_type") or development.get("status") or dev.get("status")
        ),
        "seo_title": structured.get("seo_title") or development.get("seo_title"),
        "images": images,
        # Rental imports write only to Wix. They must not read/link a CasaMigo
        # Property Listing as a backlink.
        "property_url": None if rental else _casamigo_property_url(dev["slug"]),
        "gmaps_formatted_address": dev.get("gmaps_formatted_address"),
        "gmaps_url": dev.get("gmaps_url"),
        "gmaps_lat": dev.get("gmaps_lat"),
        "gmaps_lng": dev.get("gmaps_lng"),
        "source_hash": _source_hash(dev, payload),
    }


def _casamigo_property_url(dev_slug: str) -> str | None:
    """Return a URL only for a development with an existing Webflow listing link."""
    try:
        from . import wire
        return wire._property_url(dev_slug)
    except Exception:
        return None


def _source_hash(dev: dict, payload: dict) -> str:
    details = _source_text(dev, payload)
    rental = is_rental_listing(dev, payload.get("structured") or {})
    material = {
        "writer_version": "legacy-wix-writer-v11",
        "name": dev.get("name"), "location": dev.get("location"),
        "zone": dev.get("zone"), "status": dev.get("status"),
        "property_type": dev.get("property_type"),
        "gmaps_url": dev.get("gmaps_url"),
        "gmaps_lat": dev.get("gmaps_lat"),
        "gmaps_lng": dev.get("gmaps_lng"),
        "structured": payload.get("structured") or {},
        "source_text": details,
    }
    if not rental:
        material["webflow_link_id"] = (
            db.get_webflow_link(dev["slug"], "property_listings") or {}
        ).get("item_id")
    serialized = json.dumps(material, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def get_or_generate(dev: dict, payload: dict) -> dict:
    """Reuse content shown in preview when the underlying MCP source is unchanged."""
    source_hash = _source_hash(dev, payload)
    cached = db.get_wix_content_cache(dev["slug"], source_hash)
    if cached:
        return cached
    content = (
        generate_rental_content(dev, payload)
        if is_rental_listing(dev, payload.get("structured") or {})
        else generate_legacy_content(dev, payload)
    )
    # The hash is also returned by generation; check it to guard against a
    # source changing between the initial hash and the content read.
    if content.get("source_hash") != source_hash:
        raise WixContentError("MCP source changed during Wix copy generation; reload the preview")
    db.save_wix_content_cache(dev["slug"], source_hash, content)
    return content


def is_rental_listing(dev: dict, structured: dict | None = None) -> bool:
    """Detect rental intent without treating presale/resale text as a rental."""
    structured = structured or {}
    values = (structured.get("listing_type"), structured.get("status"),
              dev.get("listing_type"), dev.get("status"))
    return any(
        re.sub(r"[^a-z]+", " ", str(value or "").casefold()).strip()
        in {"rental", "rent", "for rent", "long term rental", "short term rental"}
        for value in values
    )


def _rental_safe_description(value: str) -> str:
    """Remove sales/investment prose so it cannot leak into a rental card."""
    sentences = re.split(r"(?<=[.!?])\s+|\n+", str(value or ""))
    safe = []
    sale_claim = re.compile(
        r"(?i)\b(?:for\s+sale|sale\s+price|purchase\s+price|asking\s+price|"
        r"precio\s+de\s+venta|en\s+venta|investment|investor|yield|roi|"
        r"appreciation|capital\s+gain|pre\s*sale|presale|resale)\b"
    )
    money = re.compile(
        r"(?i)(?:USD|MXN|CAD|EUR|GBP|US\$|[$€£])\s*"
        r"\d[\d,.]*(?:\s*(?:USD|MXN|CAD|EUR|GBP))?"
    )
    for sentence in sentences:
        sentence = " ".join(sentence.split())
        if not sentence or sale_claim.search(sentence):
            continue
        # Rental price is separately sourced and quoted in Rental Details.
        # Drop price sentences entirely rather than leaving broken prose after
        # removing a purchase amount from the middle of a sentence.
        if money.search(sentence):
            continue
        sentence = re.sub(r"\s+([,.;:])", r"\1", sentence)
        sentence = " ".join(sentence.split()).strip(" ,;:-")
        if sentence:
            safe.append(sentence)
    return " ".join(safe)


def generate_rental_content(dev: dict, payload: dict) -> dict:
    """Create rental-oriented Wix copy from source facts and a monthly rent quote.

    Unlike the legacy sale listing prompt, this deterministic variant contains
    no valuation, yield, appreciation, or speculative demand claims. It also
    deliberately avoids CasaMigo/Webflow backlinks and document hosting.
    """
    structured = payload.get("structured") or {}
    rental_price = structured.get("rental_price")
    rent = rental_listing.format_monthly_rent(rental_price)
    if not rent:
        raise WixContentError("a source-backed, unambiguous monthly rent is required for a Wix rental")
    source = legacy_source_payload(dev, payload)
    if not str(source.get("details") or "").strip():
        raise WixContentError("No shareable source text is available for rental copy")

    name = html.escape(str(source.get("development_name") or "Rental property"))
    city = html.escape(str(dev.get("location") or ""))
    property_type = html.escape(str(
        dev.get("property_type") or (payload.get("development") or {}).get("property_type")
        or "property"
    ).casefold())
    description = _rental_safe_description(structured.get("description") or "")
    description_html = (
        f"<h2>About {name}</h2><p>{html.escape(description)}</p>"
        if description else f"<h2>About {name}</h2>"
    )

    facts = []
    for label, low_key, high_key, suffix in (
        ("Bathrooms", "bathrooms", "bathrooms", ""),
        ("Built area", "size_m2_min", "size_m2_max", " m²"),
        ("Lot area", "lot_area_m2_min", "lot_area_m2_max", " m²"),
    ):
        value = _format_fact_range(structured.get(low_key), structured.get(high_key))
        if value is not None:
            facts.append(
                f"<li><strong>{html.escape(label)}:</strong> {html.escape(value)}{suffix}</li>"
            )
    unit_types = structured.get("unit_types") or ""
    if isinstance(unit_types, list):
        unit_labels = [str(item).strip() for item in unit_types if str(item).strip()]
    else:
        unit_labels = [str(unit_types).strip()] if str(unit_types).strip() else []
    if unit_labels:
        facts.append(
            f"<li><strong>Layout:</strong> {html.escape(', '.join(unit_labels))}</li>"
        )
    elif (structured.get("bedrooms_min") == 0
          and structured.get("bedrooms_max") == 0):
        facts.append("<li><strong>Layout:</strong> Studio</li>")
    if structured.get("garage_spaces") is not None:
        facts.append(
            f"<li><strong>Parking spaces:</strong> "
            f"{html.escape(str(structured['garage_spaces']))}</li>"
        )

    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenities = [part.strip() for part in amenities.split(",") if part.strip()]
    amenity_items = "".join(
        f"<li>{html.escape(str(item))}</li>"
        for item in amenities if str(item).strip()
    ) if isinstance(amenities, list) else ""
    seo_title = f"{source.get('development_name') or 'Rental'} for Rent"
    if len(seo_title) > 60:
        seo_title = seo_title[:60].rstrip(" -|,")
    meta_parts = [f"{source.get('development_name') or 'Rental property'} for rent"]
    if city:
        meta_parts.append(f"in {html.unescape(city)}")
    meta_parts.append(rent)
    if unit_labels:
        meta_parts.append(", ".join(unit_labels))
    meta_description = "; ".join(meta_parts)
    if len(meta_description) > 155:
        meta_description = meta_description[:152].rstrip(" ,;.") + "..."

    intro = (
        f'<div style="text-align: center;"><h2>{name} for Rent</h2>'
        f"<p>{property_type.title()} rental in {city or 'the stated location'}. "
        f"Monthly rent: <strong>{html.escape(rent)}</strong>.</p></div>"
    )
    rental_html = (
        "<h2>Rental Details</h2><ul>"
        f"<li><strong>Monthly rent:</strong> {html.escape(rent)}</li></ul>"
    )
    if facts:
        rental_html += "<h2>Property Details</h2><ul>" + "".join(facts) + "</ul>"
    description_already_covers_features = bool(re.search(
        r"(?i)\b(?:amenities|features|pool|jacuzzi|sky bar|private garden|"
        r"high-speed internet|security|laundry|gym|rooftop)\b", description,
    ))
    if amenity_items and not description_already_covers_features:
        rental_html += "<h2>Features and Amenities</h2><ul>" + amenity_items + "</ul>"
    rental_terms = structured.get("rental_terms") or []
    term_items = "".join(
        f"<li><strong>{html.escape(str(term.get('label') or 'Rental term'))}:</strong> "
        f"{html.escape(str(term.get('value') or ''))}</li>"
        for term in rental_terms if isinstance(term, dict) and term.get("value")
    )
    if term_items:
        rental_html += "<h2>Rental Terms</h2><ul>" + term_items + "</ul>"
    map_url = source.get("gmaps_url")
    if map_url:
        rental_html += (
            '<p><a href="' + html.escape(str(map_url), quote=True)
            + '" target="_blank" rel="noopener">View location on Google Maps</a></p>'
        )
    source_hash = _source_hash(dev, payload)
    return {
        "seo_title": seo_title,
        "meta_description": meta_description,
        "intro_html": intro,
        "description_html": description_html,
        "amenities_html": rental_html,
        "source_hash": source_hash,
    }


def _clean_html(value: str, *, centered: bool = False) -> str:
    text = (value or "").strip().replace("```html", "").replace("```", "").strip()
    text = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"^##\s+(.*?)$", r"<h2>\1</h2>", text, flags=re.MULTILINE)
    text = re.sub(r"(?i)^\s*(?:here is|sure,|certainly)[^\n]*\n", "", text)
    text = re.sub(
        r"(?is)<p(?:\s[^>]*)?>\s*SECTION\s+[123]\s*:\s*"
        r"(?:Amenities|Asset\s+Specifications|Investment\s+Analysis\s*&\s*Market\s+Potential)\s*</p>\s*",
        "", text,
    )
    for heading in (
        "Turnkey Amenities[^<]*",
        "Asset Specifications[^<]*",
        "Investment Analysis &amp; Market Potential",
        "Investment Analysis & Market Potential",
    ):
        text = re.sub(
            rf'(?is)<p style="margin-bottom: 16px;">\s*({heading})\s*</p>',
            r'<h2 style="margin-bottom: 16px;">\1</h2>', text,
        )
    # Preserve the visual spacing conventions used by the original Wix writer.
    text = text.replace("<p>", '<p style="margin-bottom: 16px;">')
    text = text.replace("<ul>", '<ul style="margin-bottom: 16px;">')
    text = text.replace("<h2>", '<h2 style="margin-bottom: 16px;">')
    if centered and "<div" not in text:
        text = f'<div style="text-align: center;">{text}</div>'
    return text


def _ensure_lot_area_bullet(value: str, lot_area: str) -> str:
    """Render land area separately in the Asset Specifications list."""
    if not lot_area:
        return value
    heading = re.search(r"(?i)<h2[^>]*>\s*Asset Specifications[^<]*</h2>", value)
    if not heading:
        return value
    list_end = value.find("</ul>", heading.end())
    if list_end < 0:
        return value
    section = value[heading.end():list_end]
    if re.search(r"(?i)lot\s+area|lot\s+size|land\s+area", section):
        return value
    item = f"<li><strong>Lot Area:</strong> {html.escape(lot_area)}</li>"
    return value[:list_end] + item + value[list_end:]


def _format_fact_range(low, high=None) -> str | None:
    def render(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return str(int(number)) if number.is_integer() else f"{number:g}"

    low_text, high_text = render(low), render(high)
    if low_text is None:
        low_text = high_text
    if high_text is None:
        high_text = low_text
    if low_text is None:
        return None
    return low_text if low_text == high_text else f"{low_text}–{high_text}"


def ensure_property_fact_bullets(
    value: str, structured: dict, *, include_financial: bool = True,
) -> str:
    """Make typed property facts explicit and replace stale labelled rows."""
    structured = structured or {}
    facts = []
    for label, low_key, high_key, suffix in (
        ("Built Area", "size_m2_min", "size_m2_max", " m²"),
        ("Lot Area", "lot_area_m2_min", "lot_area_m2_max", " m²"),
    ):
        rendered = _format_fact_range(structured.get(low_key), structured.get(high_key))
        if rendered is not None:
            facts.append(
                f"<li><strong>{label}:</strong> {html.escape(rendered)}{suffix}</li>"
            )
    unit_types = structured.get("unit_types") or ""
    if isinstance(unit_types, list):
        unit_types = " ".join(str(item) for item in unit_types)
    is_studio = bool(re.search(r"(?i)\bstudios?\b", str(unit_types)))
    if is_studio:
        facts.append("<li><strong>Layout:</strong> Studio</li>")
    else:
        rendered = _format_fact_range(
            structured.get("bedrooms_min"), structured.get("bedrooms_max"),
        )
        if rendered is not None:
            facts.append(f"<li><strong>Bedrooms:</strong> {html.escape(rendered)}</li>")
    for label, key in (("Bathrooms", "bathrooms"), ("Garage Spaces", "garage_spaces")):
        raw = structured.get(key)
        rendered = _format_fact_range(raw)
        if rendered is not None:
            facts.append(f"<li><strong>{label}:</strong> {html.escape(rendered)}</li>")

    heading = re.search(
        r"(?is)<h2\b[^>]*>\s*(?:Asset Specifications|Property Details)[^<]*</h2>",
        value or "",
    )
    if not heading:
        result = ((value or "") + "<h2>Asset Specifications</h2><ul>"
                  + "".join(facts) + "</ul>") if facts else (value or "")
        return (append_source_financial_evidence(result, structured)
                if include_financial else result)
    if facts:
        next_heading = re.search(r"(?is)<h2\b", value[heading.end():])
        end = heading.end() + next_heading.start() if next_heading else len(value)
        section = value[heading.end():end]
        list_open = re.search(r"(?is)<ul\b[^>]*>", section)
        list_close = section.find("</ul>", list_open.end()) if list_open else -1
        if not list_open or list_close < 0:
            value = value[:heading.end()] + "<ul>" + "".join(facts) + "</ul>" + value[end:]
        else:
            items = section[list_open.end():list_close]
            # Replace only a row whose label identifies the same dimension.
            # An unlabelled area could be a balcony, interior or lot and must
            # not be silently reclassified as the canonical built-area value.
            replacement_patterns = []
            if structured.get("size_m2_min") is not None or structured.get("size_m2_max") is not None:
                replacement_patterns.append(
                    r"(?is)<li\b[^>]*>.*?(?:Built\s+Area|Construction\s+Area|"
                    r"Interior\s+Area|Surface\s+Area).*?</li>"
                )
            if structured.get("lot_area_m2_min") is not None or structured.get("lot_area_m2_max") is not None:
                replacement_patterns.append(
                    r"(?is)<li\b[^>]*>.*?(?:Lot\s+Area|Lot\s+Size|Land\s+Area).*?</li>"
                )
            if (structured.get("bedrooms_min") is not None
                    or structured.get("bedrooms_max") is not None or is_studio):
                replacement_patterns.append(
                    r"(?is)<li\b[^>]*>.*?\b(?:Bedrooms?|Layout)\b.*?</li>"
                    if is_studio else r"(?is)<li\b[^>]*>.*?\bBedrooms?\b.*?</li>"
                )
            if structured.get("bathrooms") is not None:
                replacement_patterns.append(r"(?is)<li\b[^>]*>.*?\bBathrooms?\b.*?</li>")
            if structured.get("garage_spaces") is not None:
                replacement_patterns.append(
                    r"(?is)<li\b[^>]*>.*?(?:Garage\s+Spaces?|Parking\s+Spaces?).*?</li>"
                )
            for pattern in replacement_patterns:
                items = re.sub(pattern, "", items)
            section = (section[:list_open.end()] + items + "".join(facts)
                       + section[list_close:])
            value = value[:heading.end()] + section + value[end:]
    return (append_source_financial_evidence(value, structured)
            if include_financial else value)


def append_source_financial_evidence(value: str, structured: dict) -> str:
    """Insert exact source costs/returns before long prose that CMSs may truncate."""
    structured = structured or {}
    value = value or ""
    for title in (
        "Source-Reported Operating Costs", "Conflicting Operating Cost Sources",
        "Source-Reported Rental/ROI Metrics", "Rental and ROI Evidence",
    ):
        value = re.sub(
            rf"(?is)<h2\b[^>]*>\s*{re.escape(title)}\s*</h2>.*?"
            r"(?=<h2\b|$)", "", value,
        )

    costs = [item for item in (structured.get("operating_costs") or [])
             if isinstance(item, dict) and item.get("source_quote")]
    conflicts = structured.get("operating_cost_conflicts") or []
    conflict_types = {str(item.get("type") or "") for item in conflicts if isinstance(item, dict)}
    reported = [item for item in costs if str(item.get("type") or "") not in conflict_types]
    financial_sections = []

    def cost_text(item):
        amount = _format_fact_range(item.get("amount"))
        currency = str(item.get("currency") or "").strip()
        period = {"month": "month", "year": "year", "one_time": "one-time"}.get(
            str(item.get("period") or ""), ""
        )
        if not amount or not currency or not period:
            return None
        label = str(item.get("type") or "Operating cost").replace("_", " ").title()
        return (
            f"<li><strong>{html.escape(label)}:</strong> {html.escape(currency)} "
            f"{html.escape(amount)} per {html.escape(period)}"
            + (" (approximate, per source)" if item.get("approximate") else "")
            + f"<br><small>Source quote: {html.escape(str(item['source_quote']))}</small></li>"
        )

    if reported or conflicts:
        title = "Conflicting Operating Cost Sources" if conflicts else "Source-Reported Operating Costs"
        items = [content for item in reported if (content := cost_text(item))]
        if conflicts:
            for conflict in conflicts:
                if not isinstance(conflict, dict):
                    continue
                for item in conflict.get("observations") or []:
                    if isinstance(item, dict) and item.get("source_quote"):
                        rendered = cost_text(item)
                        if rendered:
                            items.append(rendered)
        section = f"<h2>{title}</h2><ul>" + "".join(items) + "</ul>"
        if conflicts:
            section += "<p>Source documents disagree on one or more operating costs; " \
                       "confirm with the association or administrator before relying on them.</p>"
        else:
            section += "<p>Reported amounts and periods are reproduced as stated; confirm them with the association/administrator.</p>"
        financial_sections.append(section)

    metrics = [item for item in (structured.get("investment_metrics") or [])
               if isinstance(item, dict) and item.get("source_quote") and item.get("value") is not None]
    if metrics:
        items = "".join(
            f"<li><strong>{html.escape(str(item.get('metric') or 'Source metric').replace('_', ' ').title())}: "
            f"{html.escape(str(item.get('value')))}</strong><br><small>Source quote: "
            f"{html.escape(str(item['source_quote']))}</small></li>"
            for item in metrics
        )
        financial_sections.append(
            "<h2>Source-Reported Rental/ROI Metrics</h2><ul>" + items + "</ul>"
            "<p>These figures are quoted from the source, not independently verified or forecast.</p>"
        )
    else:
        financial_sections.append(
            "<h2>Rental and ROI Evidence</h2><p>The supplied sources do not state verified "
            "rental history, occupancy, yield or ROI figures. No numeric return estimate is presented.</p>"
        )
    financial_content = "".join(financial_sections)
    if not financial_content:
        return value
    investment_heading = re.search(
        r"(?is)<h2\b[^>]*>\s*Investment\s+Analysis\s+&(?:amp;|)\s*Market\s+Potential\s*</h2>",
        value,
    )
    if investment_heading:
        return (value[:investment_heading.start()] + financial_content
                + value[investment_heading.start():])
    return value + financial_content


def _seo_bedroom_label(unit_types: str, bedrooms_min=None, bedrooms_max=None) -> str:
    if bedrooms_min is not None or bedrooms_max is not None:
        try:
            low = int(bedrooms_min if bedrooms_min is not None else bedrooms_max)
            high = int(bedrooms_max if bedrooms_max is not None else bedrooms_min)
            if 0 <= low <= high <= 20:
                return f"{low} BR" if low == high else f"{low}-{high} BR"
        except (TypeError, ValueError):
            pass
    match = re.search(
        r"(?i)(\d+)\s*[- ]?\s*bed(?:room)?s?\s*\(\s*convertible\s+to\s+(\d+)\s*\)",
        unit_types,
    )
    if match:
        return f"{match.group(1)}-{match.group(2)} BR"
    beds = re.findall(r"(?i)(\d+)\s*[- ]?\s*bed(?:room)?s?", unit_types)
    if beds:
        return f"{beds[0]} BR" if len(set(beds)) == 1 else f"{min(beds)}-{max(beds)} BR"
    return ""


def _seo_title(dev: dict, source: dict) -> str:
    structured_type = str(dev.get("property_type") or "Condo").strip()
    beds = _seo_bedroom_label(
        str(source.get("unit_types") or ""),
        source.get("bedrooms_min"), source.get("bedrooms_max"),
    )
    place = str(source.get("city") or "").strip()
    name = str(source.get("development_name") or "").strip()
    middle = " ".join(part for part in (beds, structured_type) if part)
    candidate = f"{name} | {middle} in {place}".strip(" |")
    if len(candidate) <= 60:
        return candidate
    candidate = f"{name} | {beds} in {place}".strip(" |") if beds else f"{name} in {place}"
    if len(candidate) <= 60:
        return candidate
    return candidate[:60].rstrip(" -|,")


def _seo_meta(dev: dict, source: dict) -> str:
    details = str(source.get("details") or "")
    name, city = source["development_name"], source["city"]
    status = str(source.get("listing_type") or "").strip().lower()
    size = source.get("size_m2_min")
    lot_size = source.get("lot_area_m2_min")
    unit_types = str(source.get("unit_types") or "")
    beds = _seo_bedroom_label(
        unit_types, source.get("bedrooms_min"), source.get("bedrooms_max"),
    )
    if beds:
        beds = beds.replace(" BR", "BR")
    bathroom_value = source.get("bathrooms")
    if bathroom_value is None:
        bathroom_match = re.search(
            r"(?i)(\d+(?:\.\d+)?)\s*(?:full\s*)?bathrooms?", details,
        )
        bathroom_value = bathroom_match.group(1) if bathroom_match else None
    balcony_match = re.search(r"(?i)(\d+(?:\.\d+)?)\s*m²\s+(?:private\s+)?balcony", details)
    parking_match = re.search(r"(?i)(\d+)\s+(?:assigned\s+)?parking\s+spaces", details)
    parking_value = source.get("garage_spaces")
    if parking_value is None and not parking_match:
        parking_match = re.search(r"(?im)^\s*Parking:\s*(\d+)\b", details)
    storage_match = re.search(r"(?i)(\d+(?:\.\d+)?)\s*m²\s+(?:private\s+)?storage", details)
    pools = bool(re.search(r"(?i)(?:two\s+(?:swimming\s+)?pools|dos\s+albercas)", details))
    has_gym = bool(re.search(r"(?i)\bgym\b|gimnasio", details))
    has_security = bool(re.search(r"(?i)(?:24[- ]hour|24/7)\s+security|security\s+24\s+hours", details))

    opening = " ".join(part for part in (name, status, str(dev.get("property_type") or "condo").lower(), "in", city) if part)
    facts = []
    if size is not None:
        facts.append(f"{size:g} m² built")
    if lot_size is not None:
        facts.append(f"{lot_size:g} m² lot")
    if beds:
        facts.append(beds)
    if bathroom_value is not None:
        facts.append(f"{bathroom_value}BA")
    if balcony_match:
        facts.append(f"{balcony_match.group(1)} m² balcony")
    if parking_value is not None:
        facts.append(f"{parking_value} parking")
    elif parking_match:
        facts.append(f"{parking_match.group(1)} parking")
    if storage_match:
        facts.append(f"{storage_match.group(1)} m² storage")
    amenities = []
    if pools:
        amenities.append("2 pools")
    if has_gym:
        amenities.append("gym")
    if has_security:
        amenities.append("24-hour security")
    value = f"{opening}: {', '.join(facts)}"
    if amenities:
        value += "; " + ", ".join(amenities)
    value += "."
    if len(value) <= 155:
        return value
    # Trim lower-priority details deterministically; never ask a model to
    # invent a more compelling SEO claim to meet the character limit.
    for remove in ("storage", "parking", "balcony", "amenities", "bathrooms"):
        if len(value) <= 155:
            break
        if remove == "amenities" and amenities:
            value = f"{opening}: {', '.join(facts)}."
            amenities = []
        elif remove == "storage":
            facts = [fact for fact in facts if "storage" not in fact]
        elif remove == "parking":
            facts = [fact for fact in facts if "parking" not in fact]
        elif remove == "balcony":
            facts = [fact for fact in facts if "balcony" not in fact]
        elif remove == "bathrooms":
            facts = [fact for fact in facts if not fact.endswith("BA")]
        value = f"{opening}: {', '.join(facts)}"
        if amenities:
            value += "; " + ", ".join(amenities)
        value += "."
    return value[:155].rstrip(" ,;.") + "."


def generate_legacy_content(dev: dict, payload: dict) -> dict:
    """Run the original writer's methods over MCP-normalized source data."""
    source = legacy_source_payload(dev, payload)
    name, city = source["development_name"], source["city"]
    summary = source["summary"] or source["details"]
    details = source["details"] or summary
    if not details.strip():
        raise WixContentError(
            "No shareable source text is available for detailed Wix copy; refusing to invent listing content"
        )
    listing_type = str(source["listing_type"] or "Presale").strip()
    amenities = source["amenities_list"]
    roi = source["investment_highlights"] or (
        "No market comparisons, rental-demand data, yield figures, or quantified ROI are present in the supplied source. "
        "Do not make return, demand, appreciation, or risk claims. State this limitation and summarize only verified listing facts."
    )
    size = ""
    low, high = source["size_m2_min"], source["size_m2_max"]
    if low is not None:
        size = f"{low} m²" if high is None or str(high) == str(low) else f"{low} m² - {high} m²"
    lot_low, lot_high = source.get("lot_area_m2_min"), source.get("lot_area_m2_max")
    lot_size = ""
    if lot_low is not None:
        lot_size = (f"{lot_low} m²" if lot_high is None or str(lot_high) == str(lot_low)
                    else f"{lot_low} m² - {lot_high} m²")
    price = source["price_usd_range_display"] or "Contact for Price"
    types = str((payload.get("structured") or {}).get("unit_types") or "").strip()
    if not types:
        types = ", ".join(sorted({f"{row['bedrooms']} Bedroom" for row in source["unit_prices"]})) or "Various Layouts"
    specs = f"Available Typologies: {types}. Price Range: {price}"
    legacy = _legacy_writer_module()
    try:
        rewriter = legacy.GeminiRewriter(
            api_key=config.TEXT_API_KEY,
            model_name=config.TEXT_MODEL_ACTUAL,
            base_url=config.TEXT_BASE_URL,
            extra_body=(
                {"thinking": {"type": "disabled"}}
                if config.TEXT_DISABLE_THINKING else None
            ),
        )
        intro = rewriter.generate_intro_html(name, city, summary, listing_type)
    except Exception as exc:
        raise WixContentError(f"Original Wix intro generation failed ({exc.__class__.__name__})") from exc
    # The original Qdrant payload often supplied a pre-written SEO title. MCP
    # does not have that field, so use a factual, deterministic fallback rather
    # than asking the prose model to invent a keyword claim.
    # Recompute SEO from current typed facts; a previous generated title may
    # have captured the old side of a reviewed dimensions conflict.
    seo_title = _seo_title(dev, source)
    seo_title = re.sub(r"\s+", " ", seo_title).strip().strip('"“”')[:60]
    meta = _seo_meta(dev, source)
    long_desc = rewriter.generate_long_description(name, city, details, listing_type)
    specs_html = rewriter.generate_specs_and_roi(
        name, amenities, specs, size, roi, listing_type,
        source_facts=details, lot_area_range=lot_size,
    )
    if not all(str(value or "").strip() for value in (intro, seo_title, meta, long_desc, specs_html)):
        raise WixContentError("Original Wix writer returned empty copy; refusing a shallow replacement")

    intro = _clean_html(intro, centered=True)
    long_desc = _clean_html(long_desc)
    specs_html = _clean_html(specs_html)
    fact_structured = dict(payload.get("structured") or {})
    for key in (
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "bedrooms_min", "bedrooms_max", "bathrooms", "garage_spaces",
    ):
        if fact_structured.get(key) is None and payload.get(key) is not None:
            fact_structured[key] = payload[key]
    specs_html = ensure_property_fact_bullets(
        specs_html, fact_structured, include_financial=False,
    )
    property_url = source.get("property_url")
    if property_url:
        backlink = (
            '<p style="margin-top: 24px; font-size: 14px; border-top: 1px solid #eee; padding-top: 16px;">'
            '<strong>Source Analysis:</strong> For detailed inventory lists and updated pricing, visit the '
            f'<a href="{html.escape(property_url, quote=True)}" target="_blank" rel="noopener" '
            'style="text-decoration: underline; color: #000;">'
            f'complete valuation report for {html.escape(name)}</a>.</p>'
        )
        specs_html += backlink
    return {
        "seo_title": seo_title,
        "meta_description": meta,
        "intro_html": intro,
        "description_html": long_desc,
        "amenities_html": specs_html,
        "source_hash": source["source_hash"],
    }
