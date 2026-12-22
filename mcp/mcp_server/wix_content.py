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

from bs4 import BeautifulSoup

from . import wix_writer

from . import catalog, config, currency, db, extract_info, facts, rental_listing


class WixContentError(RuntimeError):
    """Raised when the legacy-quality Wix copy could not be generated."""


_LEGACY_WRITER = None


def _legacy_writer_module():
    """The Wix writer, which MCP now owns.

    It used to be loaded by file path out of REAI_ROOT. That made a live consumer
    depend on a tree being deleted, so the writer moved to `mcp_server.wix_writer`.
    The name is kept because the prompts and the mapping are still the original
    ones; only the boundary changed.
    """
    return wix_writer


def legacy_field_mapping() -> dict:
    """Return the canonical destination mapping (logical field -> Wix column)."""
    return dict(wix_writer.FIELD_MAPPING)


_MXN_AMOUNT_RE = re.compile(
    r"(?i)(?:MX\$|\$)?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:MXN|pesos?)\b"
)


def _round_usd(value: float) -> int:
    if value >= 100_000:
        step = 1_000
    elif value >= 10_000:
        step = 100
    else:
        step = 10
    return int(round(value / step) * step)


def _price_numbers(value: str) -> list[float]:
    numbers = []
    for match in re.finditer(r"\d[\d,]*(?:\.\d+)?", value or ""):
        try:
            numbers.append(float(match.group(0).replace(",", "")))
        except ValueError:
            continue
    return numbers


def _declared_price_currency(value: str, declared: str | None = None) -> str:
    text = str(value or "").upper()
    if "USD" in text or "US$" in text:
        return "USD"
    if "MXN" in text or "MX$" in text:
        return "MXN"
    code = str(declared or "").upper()
    return code if code in currency.SUPPORTED else ""


def usd_price_display(structured: dict) -> str | None:
    """Return the listed sale price in USD, converting MXN at the cached rate.

    Source prices are kept in the Wix listing in USD. When the source only has
    an MXN range, convert with the shared USD-based rate cache and round to a
    readable increment. Unknown currencies are never guessed.
    """
    structured = structured or {}
    explicit_usd = str(structured.get("price_usd_range_display") or "").strip()
    if (explicit_usd
            and _declared_price_currency(explicit_usd, structured.get("currency")) == "USD"):
        return explicit_usd if "USD" in explicit_usd.upper() else f"{explicit_usd} USD"
    source = str(structured.get("price_range") or "").strip()
    if not source:
        return None
    code = _declared_price_currency(source, structured.get("currency"))
    if code == "USD":
        return source if "USD" in source.upper() else f"{source} USD"
    if code != "MXN":
        return source
    numbers = _price_numbers(source)
    if not numbers:
        return source
    converted = []
    for number in numbers[:2]:
        value = currency.convert(number, "MXN", "USD")
        if value is None:
            return source
        converted.append(_round_usd(value))
    prefix = "From " if re.search(r"(?i)\b(?:from|desde|starting at)\b", source) else ""
    if len(converted) == 1:
        body = f"${converted[0]:,}"
    else:
        body = f"${converted[0]:,} - ${converted[1]:,}"
    return f"{prefix}{body} USD"


def listed_price_display(structured: dict) -> str | None:
    """The price as *this listing* states it, in the currency it states.

    A unit's asking price is a contract in its own currency: converting it for
    display makes the published figure depend on the exchange rate rather than
    on the sheet, and the prose would then disagree with the delivered field
    (`aak-g01`: `MXN 2,600,000` in the price field, `$148,800 USD` in prose). A
    development keeps the house USD convention. Both read the one typed fact in
    `structured.price`; neither re-parses the display string for its currency.
    """
    structured = structured or {}
    if str(structured.get("subject_kind") or "") == "unit":
        return facts.price_display(facts.structured_price(structured))
    return usd_price_display(structured)


def _convert_mxn_mentions(value: str) -> str:
    """Convert explicit MXN amounts in source prose so the writer never sees MXN."""
    def replace(match):
        try:
            amount = float(match.group(1).replace(",", ""))
        except ValueError:
            return match.group(0)
        usd = currency.convert(amount, "MXN", "USD")
        if usd is None:
            return match.group(0)
        return f"${_round_usd(usd):,} USD"

    return _MXN_AMOUNT_RE.sub(replace, value or "")


def add_paragraph_spacing(value: str) -> str:
    """Insert a blank paragraph between adjacent content paragraphs.

    Wix strips inline margins from imported rich text, so rely on an explicit
    spacer paragraph (which Wix preserves) instead of CSS.
    """
    if not value:
        return value
    soup = BeautifulSoup(value, "html.parser")
    for paragraph in list(soup.find_all("p")):
        if not paragraph.get_text(strip=True) and not paragraph.find("img"):
            continue
        sibling = paragraph.find_next_sibling()
        if sibling is None or sibling.name != "p":
            continue
        if not sibling.get_text(strip=True) and not sibling.find("img"):
            continue
        spacer = soup.new_tag("p")
        spacer.string = "\u00a0"
        paragraph.insert_after(spacer)
    return str(soup)


def _structured_aliases(structured: dict | None) -> list[str]:
    """Reviewed alternate names under which the same development appears in sources."""
    overrides = (structured or {}).get("manual_fact_overrides") or {}
    raw = (overrides.get("aliases") or {}).get("value") if isinstance(overrides, dict) else None
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    if not isinstance(raw, (list, tuple)):
        return []
    return list(dict.fromkeys(
        str(item).strip() for item in raw if str(item or "").strip()))


def _source_text(dev: dict, payload: dict) -> str:
    """Build detailed, public-safe prose input from current MCP document rows."""
    pieces = []
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = is_rental_listing(dev, structured)
    rent_display = rental_listing.format_monthly_rent(structured.get("rental_price")) if rental else None
    price_value = (
        rent_display if rental
        else (listed_price_display(structured)
              or structured.get("price_range") or development.get("price_range"))
    )
    aliases = _structured_aliases(structured)
    unproven = _withheld_spec_names(
        structured=structured, payload=payload, dev_slug=dev.get("slug"))
    for label, value, field in (
        ("Catalog description", structured.get("description"), None),
        ("Development summary", development.get("summary"), None),
        ("Unit types", structured.get("unit_types"), "unit_types"),
        ("Monthly rent" if rental else "Price range", price_value, None),
        ("Delivery", development.get("delivery") or structured.get("delivery"), "delivery"),
        ("Amenities", ", ".join(str(item) for item in (structured.get("amenities") or []))
         if isinstance(structured.get("amenities") or [], list)
         else str(structured.get("amenities") or ""), "amenities"),
        ("Financing", structured.get("financing_plan"), None),
    ):
        if field and field in unproven:
            continue
        if value:
            pieces.append(f"{label}: {value}")

    if pieces:
        header = []
        name_value = dev.get("name") or development.get("name")
        if name_value:
            header.append(f"Development name: {name_value}")
        if aliases:
            header.append(f"Also known as: {', '.join(aliases)}")
        pieces[:0] = header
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
    text = "\n\n".join(pieces)[:24000]
    if not rental:
        original_price = str(structured.get("price_range") or "").strip()
        usd_price = listed_price_display(structured)
        if original_price and usd_price and original_price != usd_price:
            text = text.replace(original_price, usd_price)
        if str(structured.get("subject_kind") or "") != "unit":
            # A unit's prose keeps its stated currency; converting it would put
            # a second currency on the same page as the delivered price.
            text = _convert_mxn_mentions(text)
    return text


# ── Transparency for unproven spec facts ──────────────────────────────────
# Owner decision 2026-12-15: a spec fact the evidence cannot establish is
# published as "N/A" (English) / "N/D" (Spanish), never silently dropped and
# never guessed. A review omission or a `needs_evidence` dispute makes the fact
# unknown exactly like an absent value.
_SPEC_NA_EN = "N/A"
_SPEC_NA_ES = "N/D"
_AMENITIES_WITHHELD_DESCRIPTION_INSTRUCTION = (
    "IMPORTANT INSTRUCTION: Amenities are withheld as unproven for this listing. "
    "Do not mention, list, describe or enumerate any amenities, facilities, services "
    "or shared areas in the description; describe only the property's location, "
    "configuration, delivery and other verified facts. Ignore any amenity list in "
    "the source documents."
)

_SPEC_SIZE_FIELDS = frozenset({
    "size_m2", "size_m2_min", "size_m2_max", "area", "areas", "built_area",
})
_SPEC_LOT_FIELDS = frozenset({
    "lot_area", "lot_area_m2", "lot_area_m2_min", "lot_area_m2_max",
    "area", "areas",
})
_SPEC_BED_BOUND_FIELDS = frozenset({
    "bedrooms", "bedrooms_min", "bedrooms_max",
})
_SPEC_BED_FIELDS = _SPEC_BED_BOUND_FIELDS | {"unit_types"}
_SPEC_BATH_FIELDS = frozenset({
    "bathrooms", "bathrooms_min", "bathrooms_max",
})
_SPEC_PARKING_FIELDS = frozenset({
    "garage_spaces", "garage_spaces_min", "garage_spaces_max",
    "parking", "parking_spaces",
})
_SPEC_DELIVERY_FIELDS = frozenset({"delivery", "delivery.planned"})
_SPEC_OMISSION_ALIASES = {
    "area": ("size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max"),
    "areas": ("size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max"),
    "size_m2": ("size_m2_min", "size_m2_max"),
    "size_m2_min": ("size_m2_min", "size_m2_max"),
    "size_m2_max": ("size_m2_min", "size_m2_max"),
    "lot_area": ("lot_area_m2_min", "lot_area_m2_max"),
    "lot_area_m2": ("lot_area_m2_min", "lot_area_m2_max"),
    "lot_area_m2_min": ("lot_area_m2_min", "lot_area_m2_max"),
    "lot_area_m2_max": ("lot_area_m2_min", "lot_area_m2_max"),
    "bedrooms": ("bedrooms_min", "bedrooms_max"),
    "bedrooms_min": ("bedrooms_min", "bedrooms_max"),
    "bedrooms_max": ("bedrooms_min", "bedrooms_max"),
    "bathrooms": ("bathrooms",),
    "bathrooms_min": ("bathrooms_min", "bathrooms_max"),
    "bathrooms_max": ("bathrooms_min", "bathrooms_max"),
    "parking": ("garage_spaces", "garage_spaces_min", "garage_spaces_max"),
    "garage_spaces": ("garage_spaces", "garage_spaces_min", "garage_spaces_max"),
    "garage_spaces_min": ("garage_spaces_min", "garage_spaces_max"),
    "garage_spaces_max": ("garage_spaces_min", "garage_spaces_max"),
}
_LOT_PROPERTY_TYPE_TOKENS = frozenset({
    "house", "houses", "villa", "villas", "lot", "lots", "land",
    "casa", "casas", "terreno", "terrenos", "lote", "lotes",
})


def _canonical_spec_omission(name) -> str:
    text = str(name or "").strip().casefold()
    changed = True
    while changed:
        changed = False
        for prefix in ("structured.", "development.", "payload."):
            if text.startswith(prefix):
                text = text[len(prefix):]
                changed = True
    return text.strip().replace(" ", "_")


def _spec_omission_names(raw) -> set[str]:
    if isinstance(raw, str):
        raw = [raw]
    names = set()
    for item in raw or ():
        key = _canonical_spec_omission(item)
        if key:
            names.add(key)
    return names


def _withheld_spec_names(*, structured=None, payload=None, omitted=None,
                         dev_slug=None) -> set[str]:
    """Canonical field names whose spec value is unknown/withheld.

    Reads the review's `_review_omitted_fields` marker, an explicit omitted
    list, and any `needs_evidence` dispute. Returns concrete field names (a
    paired bound or its alias withholds the whole field).
    """
    names: set[str] = set()
    names |= _spec_omission_names(omitted)
    containers = []
    for source in (structured, payload):
        if isinstance(source, dict):
            containers.append(source)
            if isinstance(source.get("development"), dict):
                containers.append(source["development"])
    for container in containers:
        for key in ("_review_omitted_fields", "review_omitted_fields"):
            if key in container:
                names |= _spec_omission_names(container.get(key))
    if not dev_slug and isinstance(payload, dict):
        dev_slug = payload.get("dev_slug")
    if not dev_slug and isinstance(structured, dict):
        dev_slug = structured.get("dev_slug")
    if dev_slug:
        try:
            from . import dispute_corrections
            names |= set(dispute_corrections.withheld_dispute_fields(dev_slug) or ())
        except Exception:  # noqa: BLE001 - additive; never break rendering
            pass
    expanded = set(names)
    for name in list(names):
        expanded.update(_SPEC_OMISSION_ALIASES.get(name, ()))
    return expanded


def _spec_field_withheld(names: set[str], fields) -> bool:
    return bool(names & set(fields))


def _amenities_withheld(*, structured=None, payload=None, dev_slug=None) -> bool:
    """Whether the amenities fact is withheld (dispute or review omission)."""
    return "amenities" in _withheld_spec_names(
        structured=structured, payload=payload, dev_slug=dev_slug)


def _amenities_na_block(name: str, *, spanish: bool = False) -> str:
    """The deterministic amenities heading block for a withheld facts set."""
    heading = (f"Amenidades en {name}" if spanish
               else f"Amenities at {name}")
    value = _SPEC_NA_ES if spanish else _SPEC_NA_EN
    return (f"<h2>{html.escape(heading)}</h2>"
            f"<ul><li>{html.escape(value)}</li></ul>")


def _structured_is_rental(structured: dict | None) -> bool:
    structured = structured or {}
    values = [structured.get("listing_type"), structured.get("status")]
    development = structured.get("development")
    if isinstance(development, dict):
        values.extend((development.get("listing_type"),
                       development.get("status")))
    return any(
        re.sub(r"[^a-z]+", " ", str(value or "").casefold()).strip()
        in {"rental", "rent", "for rent", "long term rental",
            "short term rental", "renta"}
        for value in values
    )


def _property_type_allows_lot(property_type) -> bool:
    if isinstance(property_type, (list, tuple, set)):
        property_type = " ".join(str(item) for item in property_type)
    tokens = re.findall(r"[a-záéíóúüñ]+", str(property_type or "").casefold())
    return any(token in _LOT_PROPERTY_TYPE_TOKENS for token in tokens)


def _spec_row(label: str, value) -> str:
    return (f"<li><strong>{label}:</strong> "
            f"{html.escape(str(value))}</li>")


def legacy_source_payload(dev: dict, payload: dict) -> dict:
    """Normalize the MCP catalog into the source keys consumed by the old writer."""
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    rental = is_rental_listing(dev, structured)
    spec_withheld = _withheld_spec_names(
        structured=structured, payload=payload, dev_slug=dev.get("slug"),
    )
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
        if rental else (listed_price_display(structured)
                        or structured.get("price_range") or development.get("price_range"))
    )
    documents = db.get_documents(dev["slug"])
    display_name = (
        rental_listing.extract_rental_property_name(dev, documents)
        if rental else dev.get("name") or dev.get("slug")
    )
    image_evidence = []
    seen_image_captions = set()
    for doc in documents:
        caption = " ".join(str(doc.get("caption") or "").split())
        if (not caption or not doc.get("publicly_shareable", 1)
                or doc.get("is_real_estate") == 0
                or not str(doc.get("local_path") or "").lower().endswith(
                    (".webp", ".jpg", ".jpeg", ".png")
                )):
            continue
        key = caption.casefold()
        if key in seen_image_captions:
            continue
        seen_image_captions.add(key)
        image_evidence.append({
            "category": str(doc.get("caption_category") or "photo"),
            "caption": caption,
        })
    summary = structured.get("description") or development.get("summary") or ""
    aliases = _structured_aliases(structured)
    if aliases:
        summary = (f"{summary} {display_name} is also known as "
                   f"{', '.join(aliases)}.").strip()
    if not rental:
        original_price = str(structured.get("price_range") or "").strip()
        if original_price and price_display and original_price != price_display:
            summary = summary.replace(original_price, price_display)
        summary = _convert_mxn_mentions(summary)
    source = {
        "development_name": display_name,
        "city": dev.get("location") or development.get("location") or "",
        "region": (development.get("zone") or structured.get("zone")
                   or dev.get("zone") or structured.get("region") or ""),
        "summary": summary,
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
        "subject_kind": structured.get("subject_kind"),
        "property_type": (dev.get("property_type")
                          or development.get("property_type")),
        "delivery": (dev.get("delivery")
                     or development.get("delivery")
                     or structured.get("delivery")),
        "dev_slug": dev.get("slug"),
        "available_property_types": [dev.get("property_type") or development.get("property_type")]
        if (dev.get("property_type") or development.get("property_type")) else [],
        "bedrooms": structured.get("bedrooms"),
        "bedrooms_min": structured.get("bedrooms_min"),
        "bedrooms_max": structured.get("bedrooms_max"),
        "bathrooms": structured.get("bathrooms"),
        "bathrooms_min": structured.get("bathrooms_min"),
        "bathrooms_max": structured.get("bathrooms_max"),
        "garage_spaces": structured.get("garage_spaces"),
        "garage_spaces_min": structured.get("garage_spaces_min"),
        "garage_spaces_max": structured.get("garage_spaces_max"),
        "listing_type": (
            "Rental" if rental else extract_info.normalize_listing_type(
                structured.get("listing_type") or dev.get("listing_type")
                or development.get("status") or dev.get("status")
            )
        ),
        "seo_title": structured.get("seo_title") or development.get("seo_title"),
        "images": images,
        "image_evidence": image_evidence,
        # Rental imports write only to Wix. They must not read/link a CasaMigo
        # Property Listing as a backlink.
        "property_url": None if rental else _casamigo_property_url(dev["slug"]),
        "gmaps_formatted_address": dev.get("gmaps_formatted_address"),
        "gmaps_url": dev.get("gmaps_url"),
        "gmaps_lat": dev.get("gmaps_lat"),
        "gmaps_lng": dev.get("gmaps_lng"),
        "source_hash": _source_hash(dev, payload),
    }
    if spec_withheld:
        if "amenities" in spec_withheld:
            source["amenities_list"] = []
        if _spec_field_withheld(spec_withheld, _SPEC_SIZE_FIELDS):
            source.update({"size_m2_min": None, "size_m2_max": None})
        if _spec_field_withheld(spec_withheld, _SPEC_LOT_FIELDS):
            source.update({"lot_area_m2_min": None, "lot_area_m2_max": None})
        if _spec_field_withheld(spec_withheld, _SPEC_BED_BOUND_FIELDS):
            source.update({"bedrooms": None, "bedrooms_min": None,
                           "bedrooms_max": None})
        if "unit_types" in spec_withheld:
            source["unit_types"] = ""
        if _spec_field_withheld(spec_withheld, _SPEC_BATH_FIELDS):
            source.update({"bathrooms": None, "bathrooms_min": None,
                           "bathrooms_max": None})
        if _spec_field_withheld(spec_withheld, _SPEC_PARKING_FIELDS):
            source.update({"garage_spaces": None, "garage_spaces_min": None,
                           "garage_spaces_max": None,
                           "parking": None, "parking_spaces": None})
        if _spec_field_withheld(spec_withheld, _SPEC_DELIVERY_FIELDS):
            source["delivery"] = None
        if "property_type" in spec_withheld:
            source.update({"property_type": None,
                           "available_property_types": []})
    return source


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
        "writer_version": wix_writer.WRITER_VERSION,
        "name": dev.get("name"), "location": dev.get("location"),
        "zone": ((payload.get("development") or {}).get("zone")
                 or (payload.get("structured") or {}).get("zone")
                 or dev.get("zone")),
        "status": dev.get("status"),
        "property_type": dev.get("property_type"),
        "gmaps_url": dev.get("gmaps_url"),
        "gmaps_lat": dev.get("gmaps_lat"),
        "gmaps_lng": dev.get("gmaps_lng"),
        "structured": payload.get("structured") or {},
        # The top-level range is the resolved one (a settled reading beats
        # `price_sqm`); it feeds the generated "Built Area" bullet. Without it
        # here, correcting the resolved range left the cached copy at the old
        # unit-sheet value (`acacia` 70–130 vs a cached 31–59).
        "size_m2_min": payload.get("size_m2_min"),
        "size_m2_max": payload.get("size_m2_max"),
        "source_text": details,
        "withheld_spec_fields": sorted(_withheld_spec_names(
            structured=payload.get("structured") or {}, payload=payload,
            dev_slug=dev.get("slug"))),
    }
    if rental:
        material["rental_image_evidence"] = [
            {
                "category": str(doc.get("caption_category") or "photo"),
                "caption": " ".join(str(doc.get("caption") or "").split()),
            }
            for doc in db.get_documents(dev["slug"])
            if doc.get("publicly_shareable", 1)
            and doc.get("is_real_estate") != 0
            and doc.get("caption")
            and str(doc.get("local_path") or "").lower().endswith(
                (".webp", ".jpg", ".jpeg", ".png")
            )
        ]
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


def _canonicalize_rental_price_copy(value: str, rental_price: dict) -> str:
    """Keep every generated price mention in the exact Wix display format."""
    low = rental_price.get("amount")
    high = rental_price.get("amount_max")
    if low is None:
        return value
    low_text = f"{float(low):,.2f}".rstrip("0").rstrip(".")
    currency = re.escape(str(rental_price.get("currency") or "MXN").upper())
    currency_code = r"(?:USD|MXN|CAD|EUR|GBP)"
    amount = rf"(?:{currency_code}\s*)?(?:[$€£]\s*)?"
    if high is None:
        pattern = (
            amount + re.escape(low_text) + rf"\s*(?:{currency_code})?"
            + r"(?:\s*(?:per\s+month|/\s*month|monthly|al\s+mes|por\s+mes))?"
        )
        return re.sub(pattern, rental_listing.format_monthly_rent(rental_price), value, flags=re.I)
    high_text = f"{float(high):,.2f}".rstrip("0").rstrip(".")
    pattern = (
        amount + re.escape(low_text) + rf"\s*(?:{currency}\s*)?"
        + r"(?:to|through|a|hasta|[-–—])\s*"
        + amount + re.escape(high_text) + rf"\s*(?:{currency_code})?"
        + r"(?:\s*(?:per\s+month|/\s*month|monthly|al\s+mes|por\s+mes))?"
    )
    return re.sub(pattern, rental_listing.format_monthly_rent(rental_price), value, flags=re.I)


def _remove_unsupported_area_claims(value: str, *, has_built_area: bool,
                                    has_lot_area: bool) -> str:
    """Do not let prose generation introduce unextracted surface measurements."""
    if has_built_area and has_lot_area:
        return value
    labels = []
    if not has_built_area:
        labels.extend(("Built\\s+Area", "Construction\\s+Area", "Surface\\s+Area"))
    if not has_lot_area:
        labels.extend(("Lot\\s+Area", "Lot\\s+Size", "Land\\s+Area"))
    if labels:
        label_pattern = "|".join(labels)

        def _drop_claim(match):
            item = match.group(0)
            # A transparency row (N/A / N/D) states that the evidence does not
            # establish the measurement; it is not an unsupported area claim.
            if re.search(r"(?i)>\s*(?:N/A|N/D)\s*<", item):
                return item
            return ""

        value = re.sub(
            rf"(?is)<li\b[^>]*>.*?(?:{label_pattern}).*?</li>",
            _drop_claim, value,
        )
    if not has_built_area:
        value = re.sub(
            r"(?is)<p\b[^>]*>[^<]*(?:\d[\d,.]*\s*(?:m²|sqm|"
            r"sq\.?\s*ft\.?|square\s+(?:meters?|feet))).*?</p>",
            "", value,
        )
    return value


def _remove_duplicate_rent_from_terms(value: str) -> str:
    """The monthly rent belongs in specifications, not twice in Rental Terms."""
    section = re.compile(
        r"(?is)(<h2\b[^>]*>\s*Rental Terms\s*</h2>\s*<ul\b[^>]*>)"
        r"(.*?)</ul>"
    )

    def clean(match):
        items = re.sub(
            r"(?is)<li\b[^>]*>.*?\b(?:monthly\s+rent|rent\s+range|"
            r"rent\s+per\s+month|price\s+range|rental\s+rate|"
            r"long[- ]term\s+rental|short[- ]term\s+rental)\b.*?</li>",
            "", match.group(2),
        )
        return match.group(1) + items + "</ul>"

    return section.sub(clean, value)


def _clean_rental_amenities(value: str) -> str:
    """Keep location and unit specifications out of the shared-amenities list."""
    value = re.sub(
        r"(?is)<p\b[^>]*>\s*[^<]*(?:property\s+)?amenities[^<]*</p>\s*"
        r"(?=<h2\b[^>]*>\s*Amenities\b)",
        "", value or "",
    )
    section = re.compile(
        r"(?is)(<h2\b[^>]*>\s*Amenities\s*</h2>\s*<ul\b[^>]*>)"
        r"(.*?)</ul>"
    )

    def clean(match):
        items = []
        for item in re.findall(r"(?is)<li\b[^>]*>.*?</li>", match.group(2)):
            plain = html.unescape(re.sub(r"(?is)<[^>]+>", " ", item))
            location_detail = re.search(
                r"(?i)Playa del Carmen|Luis Donaldo Colosio|Fifth Avenue|"
                r"Quinta Avenida|\b\d+\s*meters?\b|beach access",
                plain,
            )
            unit_detail = re.search(
                r"(?i)King[- ]size bed|kitchenette|ensuite jacuzzi|"
                r"jacuzzi in (?:the )?bathroom|studio bathroom|dedicated workspace|"
                r"private bedroom|private balcony|in[- ]unit|laundry center|"
                r"two tvs|two televisions|pet[- ]friendly|no pets|"
                r"fully furnished|furnished and equipped",
                plain,
            )
            shared_jacuzzi = re.search(r"(?i)(?:shared|rooftop|common).*jacuzzi", plain)
            if location_detail or (unit_detail and not shared_jacuzzi):
                continue
            items.append(item)
        return match.group(1) + "".join(items) + "</ul>"

    return section.sub(clean, value)


def _remove_shared_amenity_sentences(value: str) -> str:
    """Keep the long property description focused on the unit/location pass."""
    shared_terms = re.compile(
        r"(?i)\b(?:pool|swimming pool|gym|spa|parking garage|underground parking|"
        r"lobby|rooftop bar|shared jacuzzi|security cameras|keycard access|"
        r"community laundry)\b"
    )
    unit_terms = re.compile(
        r"(?i)\b(?:unit|studio|apartment|bedroom|bathroom|ensuite|private|"
        r"kitchenette|balcony|dedicated high[- ]speed internet)\b"
    )
    paragraphs = re.compile(r"(?is)(<p\b[^>]*>)(.*?)(</p>)")

    def clean(match):
        parts = re.split(r"(?<=[.!?])\s+", match.group(2))
        kept = []
        for part in parts:
            plain = re.sub(r"(?is)<[^>]+>", " ", part)
            if shared_terms.search(plain) and not unit_terms.search(plain):
                continue
            if plain.strip():
                kept.append(part)
        return match.group(1) + " ".join(kept) + match.group(3) if kept else ""

    return paragraphs.sub(clean, value or "")


def _clean_rental_terms(value: str) -> str:
    section = re.compile(
        r"(?is)(<h2\b[^>]*>\s*Rental Terms\s*</h2>\s*<ul\b[^>]*>)"
        r"(.*?)</ul>"
    )

    def clean(match):
        items = re.findall(r"(?is)<li\b[^>]*>.*?</li>", match.group(2))
        kept = [item for item in items if not re.search(
            r"(?is)\b(?:not\s+specified|not\s+stated|not\s+provided|"
            r"no\s+deposit|move[- ]in\s+date)\b", item,
        )]
        return match.group(1) + "".join(kept) + "</ul>"

    return section.sub(clean, value or "")


def _ensure_rental_terms(value: str, terms: list[dict]) -> str:
    """Restore source-stated terms the prose model may omit from its bullet list."""
    section = re.compile(
        r"(?is)(<h2\b[^>]*>\s*Rental Terms\s*</h2>\s*<ul\b[^>]*>)"
        r"(.*?)</ul>"
    )
    match = section.search(value or "")
    if not match:
        return value or ""
    body = match.group(2)
    normalized_body = re.sub(
        r"[^a-z0-9]+", " ",
        html.unescape(re.sub(r"(?is)<[^>]+>", " ", body)).casefold(),
    ).strip()
    additions = []
    for term in terms or []:
        if not isinstance(term, dict) or not term.get("value"):
            continue
        label = str(term.get("label") or "Rental term")
        value_text = " ".join(str(term.get("value") or "").split())
        normalized_value = re.sub(r"[^a-z0-9]+", " ", value_text.casefold()).strip()
        present = bool(normalized_value and normalized_value in normalized_body)
        if label.casefold() == "lease term" and not present:
            duration = re.search(r"(?i)\b(\d+)\s*(months?|years?|mes(?:es)?|a[nñ]os?)\b", value_text)
            if duration:
                source_unit = duration.group(2).casefold()
                unit_pattern = (
                    r"months?" if source_unit.startswith(("month", "mes"))
                    else r"years?" if source_unit.startswith(("year", "año", "ano"))
                    else re.escape(source_unit)
                )
                present = bool(re.search(
                    rf"\b{duration.group(1)}\s*[- ]?{unit_pattern}\b",
                    normalized_body,
                ))
        if label.casefold() == "included costs/utilities" and not present:
            present = all(word in normalized_body for word in (
                "water" if re.search(r"(?i)water|agua", value_text) else "included",
                "maintenance" if re.search(r"(?i)maintenance|mantenimiento", value_text) else "water",
            ))
        if label.casefold() == "excluded costs/utilities" and not present:
            present = ("electricity" in normalized_body and "separate" in normalized_body)
        if not present:
            additions.append(
                f"<li><strong>{html.escape(label)}:</strong> "
                f"{html.escape(value_text)}</li>"
            )
    if not additions:
        return value or ""
    replacement = match.group(1) + body + "".join(additions) + "</ul>"
    return (value or "")[:match.start()] + replacement + (value or "")[match.end():]


def _remove_unsupported_sauna_claims(value: str, source_facts: str) -> str:
    if re.search(r"(?i)\bsauna\b", source_facts or ""):
        return value
    return re.sub(r"(?i)\s*(?:,\s*)?(?:plus\s+|and\s+)?sauna\b", "", value or "")


def _new_rental_writer():
    """Reuse the original Wix rewriter, changing only its listing context/last section."""
    legacy = _legacy_writer_module()

    class RentalGeminiRewriter(legacy.GeminiRewriter):
        def _get_type_context(self, listing_type: str) -> str:
            if str(listing_type or "").strip().casefold() == "rental":
                return (
                    "CONTEXT: This is a RENTAL listing for prospective tenants. "
                    "Focus on the unit, its verified features, location, monthly rent, "
                    "and lease terms. Do not write investment, appreciation, yield, "
                    "ROI, resale, or presale copy. Preserve qualifiers such as 'select "
                    "units' and 'depending on the unit'. Photo captions establish what "
                    "is visible in a photograph, not that the same view or feature is "
                    "included in every rental. Never claim immediate occupancy, verified "
                    "availability, or move-in readiness unless the source says so."
                )
            return super()._get_type_context(listing_type)

        def generate_intro_html(self, dev_name, city, summary, listing_type):
            if str(listing_type or "").strip().casefold() != "rental":
                return super().generate_intro_html(dev_name, city, summary, listing_type)
            layout = getattr(self, "rental_layout_description", "rental unit")
            result = self._generate(f"""
                {self.style_guide}
                {self._get_type_context(listing_type)}

                TASK: Write the original Wix concise introduction (maximum 80 words)
                for "{dev_name}" in {city}.
                REQUIREMENTS:
                - Wrap everything in <div style="text-align: center;">.
                - Start with a specific, factual <h2> heading.
                - Do not put the city or neighborhood in the heading; those have
                  their own Wix location fields.
                - Do not use optional unit features (such as ocean views or private
                  gardens) as an unqualified heading claim.
                - Write exactly three separate <p> paragraphs, each one concise sentence:
                  (1) location and proximity facts, (2) {layout} in-unit features only,
                  and
                  (3) monthly rent and lease length if stated.
                - Keep shared amenities out of the intro; they belong in the final
                  amenities section.
                - Use only SOURCE DATA. Preserve unit-select and price-range qualifiers.
                  Do not generalize a photographed view to every unit.
                - Do not add availability, investment returns, demand claims,
                  appreciation, or promotional fluff.
                - Do not name or cite source documents.
                SOURCE DATA: {summary}
            """)
            if result and "<div" not in result:
                return f'<div style="text-align: center;">{result}</div>'
            return result

        def generate_specs_and_roi(
            self, dev_name, amenities, specs_summary, size_range, roi_info,
            listing_type, source_facts="", lot_area_range="",
        ):
            if str(listing_type or "").strip().casefold() != "rental":
                return self._generate(f"""
                {self.style_guide}
                {self._get_type_context(listing_type)}

                TASK: Write a 2-part factual property section for "{dev_name}".

                **CURRENCY RULE:** The pricing provided is ALREADY in USD. Use it exactly as written. Do not convert.

                SECTION 1: Amenities
                - H2 Title: "Amenities at {dev_name}"
                - Format: HTML <ul> list with <li> items.
                - Group related items into categories (Wellness, Social, Services).
                - Use a MAXIMUM of 6-8 bullet points total.
                - Do NOT use asterisks (**). Use <strong> for bolding.
                - Use standard, relevant emojis for categories (e.g., 🏊 for Wellness, 👮 for Security).
                - Source: {', '.join(amenities)}
                - Exact source evidence: {source_facts}
                - Do not expand a generic amenity into a more specific facility. Omit amenities
                  whose details are not present in the source text.
                - Do not add unsupported qualifiers such as "turnkey" unless the source facts
                  use that exact word.

                SECTION 2: Property Specifications
                - H2 Title: "Property Specifications"
                - Format: HTML <ul> list with <li> items.
                - Bullet 1: Area: "{size_range}". (Condition: If this value is empty, do NOT create this bullet point).
                - Land Area: "{lot_area_range}". Include as a separate bullet only when explicitly supplied; never merge it with the surface area.
                - Bullet 2: Pricing: {specs_summary}
                - Do NOT print a raw listing class (such as ForSale) or a call-to-action row.
                - Do NOT include an investment analysis, ROI, yield, rental-demand,
                  appreciation, or market-potential section. That content belongs to a
                  different site and must not appear in this Wix listing.
                """)
            return self._generate(f"""
                {self.style_guide}
                {self._get_type_context(listing_type)}

                TASK: Write the final rental-details section for "{dev_name}" using
                the same three-section HTML structure as the original Wix writer.
                Return HTML only. Never name or cite a source document.
                Do not print "SECTION 1", "SECTION 2", or "SECTION 3" as visible labels.
                Output exactly three <h2> sections, each followed by one <ul>;
                don't add a project-overview paragraph or repeat the location description.

                SECTION 1: Amenities
                - Use an H2 and a grouped HTML <ul> with at most 6 useful bullets.
                - Group related facts (for example: Interior, Building, Security).
                - Emojis may follow the original house style, but keep wording concise.
                - Include only the amenities listed here and supported by exact source facts.
                - List shared/building amenities here only. Do not put the location,
                  studio layout, bed, kitchenette, private bathroom, or rent in this list.
                - Do not turn a dry steam room into a sauna unless the source explicitly
                  calls it a sauna.
                - Preserve qualifiers such as "select units"; don't apply a view or
                  private garden to every unit because it appears in some photographs.
                AMENITY LABELS: {', '.join(amenities or [])}
                EXACT SOURCE FACTS: {source_facts}

                SECTION 2: Property Specifications
                - Use an H2 and a short HTML <ul>.
                - Use the supplied typology, bed, bath, and in-unit features verbatim.
                - Include the monthly rent exactly as supplied, with the currency suffix;
                  do not convert currency or change the range.
                - Add built area only if the supplied built-area value is non-empty.
                - Keep built area separate from lot area. Never infer a bedroom count
                  from a studio or infer any dimensions.
                SPECIFICATIONS AND MONTHLY RENT: {specs_summary}
                BUILT AREA: {size_range or "not provided"}
                LOT AREA: {lot_area_range or "not provided"}

                SECTION 3: Rental Terms
                - Use an H2 and an HTML <ul> for the source-stated lease duration,
                  pet policy, included costs/utilities, and excluded costs/utilities.
                - Do not repeat the monthly rent here; it already appears in Section 2.
                - Use only the supplied terms; don't add deposits, move-in dates,
                  availability, or other policies that aren't given.
                - Do NOT write an investment analysis, ROI, rental-demand, yield,
                  appreciation, or sales section.
                - Finish with one brief tenant-oriented CTA to ask about current
                  availability or arrange a viewing.
                RENTAL TERMS: {roi_info}
            """)

        def generate_long_description(self, dev_name, city, details, listing_type):
            if str(listing_type or "").strip().casefold() != "rental":
                return super().generate_long_description(
                    dev_name, city, details, listing_type,
                )
            layout = getattr(self, "rental_layout_description", "rental unit")
            return self._generate(f"""
                {self.style_guide}
                {self._get_type_context(listing_type)}

                TASK: Write the original Wix detailed property description for
                "{dev_name}" in {city}, maximum 180 words.
                REQUIREMENTS:
                - Start with one descriptive HTML <h2> heading.
                - Do not repeat the city or neighborhood in the heading; keep place
                  details in the body and the dedicated location field.
                - Write exactly two separate <p> paragraphs: first location and
                  design; second the {layout} layout and visible interior details.
                - Focus on architecture, location, unit layout, finishes, and interior
                  features. Do not list shared amenities, rental terms, monthly price,
                  or use a CTA here; those belong in the separate details section.
                - Use direct, factual language. Do not use phrases such as "new
                  standard", "stands apart", or "immediate occupancy".
                - Mention a view or private garden only as a feature of select units
                  when the source says so. A photo of one balcony does not establish
                  the view available from every unit.
                - The building is 650 meters from the beach; do not imply that the
                  property itself is directly on the beach or add a negative
                  disclaimer about direct access.
                - Do not invent a floor area, bedroom count, occupancy/availability,
                  "move-in ready" claim, or description such as "verified listing".
                - Source document filenames and citations are internal; never print them.
                SOURCE DATA: {details}
            """)

    return RentalGeminiRewriter(
        api_key=config.TEXT_API_KEY,
        model_name=config.TEXT_MODEL_ACTUAL,
        base_url=config.TEXT_BASE_URL,
        extra_body=(
            {"thinking": {"type": "disabled"}}
            if config.TEXT_DISABLE_THINKING else None
        ),
    )


def _sale_type_context(listing_type: str) -> str:
    """Replace legacy sales copy that encouraged unsupported value claims."""
    if listing_type == "Resale":
        return (
            "CONTEXT: This is an existing residential unit currently offered for sale. "
            "Use only facts stated in SOURCE DATA. Do not call it an investment "
            "opportunity, established asset, or established value; do not imply "
            "appreciation, demand, occupancy, or neighborhood proximity unless the "
            "source explicitly states that exact claim. Preserve delivery and "
            "turnkey qualifiers exactly as sourced."
        )
    if listing_type == "ForSale":
        # Finished and still the developer's stock. It is not a presale (nothing is
        # being built) and not a resale (no owner is selling), and writing it as
        # either is the defect this class exists to stop (§5.10).
        return (
            "CONTEXT: This development is completed and the developer is selling its "
            "remaining unsold units. It is not a presale: do not describe construction, "
            "a future delivery schedule, or pre-completion payment plans unless the "
            "source explicitly states them. It is not a resale: no owner is selling. "
            "Use only facts stated in SOURCE DATA; describe what exists now and do not "
            "imply appreciation, demand, or investment returns."
        )
    if listing_type == "Presale":
        return (
            "CONTEXT: This is a presale listing. Use only facts stated in SOURCE DATA. "
            "Do not claim current occupancy, immediate delivery, appreciation, demand, "
            "or investment returns unless the source explicitly states the exact claim."
        )
    return "CONTEXT: Use only facts stated in SOURCE DATA; do not infer sale status or value."


def _rental_long_description_source(
    dev: dict, payload: dict, source: dict, image_evidence: list[dict],
) -> str:
    """Give the legacy long-description pass unit/location facts, not terms/amenities."""
    structured = payload.get("structured") or {}
    rental_price = structured.get("rental_price") or {}
    source_id = str(rental_price.get("source_id") or "")
    document_text = ""
    for doc in db.get_documents(str(dev.get("slug") or "")):
        if (not source_id or str(doc.get("drive_file_id") or "") != source_id
                or not doc.get("publicly_shareable", 1)
                or doc.get("relevance") == "mismatch"):
            continue
        text_path = doc.get("text_path")
        if text_path:
            try:
                document_text = rental_listing.extract_info.public_document_text(
                    Path(text_path).read_text(encoding="utf-8", errors="ignore"),
                )
            except OSError:
                document_text = ""
        break
    english = re.search(r"(?im)^\s*(?:english\s+version|english)\s*$", document_text)
    if english:
        document_text = document_text[english.end():]

    # The original long-description pass is explicitly the architecture/location
    # pass. Stop before the source's amenity/security/rental-terms sections, then
    # add the photographed unit scenes that the vision review actually saw.
    stop_section = re.compile(
        r"(?im)^\s*(?:(?:[^\n:]{0,80}\s)?amenities|amenidades|"
        r"total\s+security|security\s+and\s+peace|seguridad\s+total|"
        r"rental\s+rate\s+terms|rental\s+terms|condiciones\s+de\s+la\s+tarifa|"
        r"version\s+corta|social\s+media\s+edition|edici[oó]n\s+para\s+redes)\b.*$"
    )
    if document_text:
        stop = stop_section.search(document_text)
        if stop:
            document_text = document_text[:stop.start()]
        document_text = re.sub(
            r"(?im)^\s*(?:lease\s+term|price\s+range|policies|"
            r"contrato|rango\s+de\s+precios|pol[ií]ticas)\s*:\s*.*$",
            "", document_text,
        )
    if not document_text.strip():
        document_text = str(source.get("summary") or "")
        sentences = re.split(r"(?<=[.!?])\s+|\n+", document_text)
        document_text = " ".join(
            sentence for sentence in sentences
            if sentence.strip() and not re.search(
                r"(?i)\b(?:amenities include|rental terms|priced at|per month|"
                r"hoa fees|pet policy|no pets|not included|included)\b", sentence,
            )
        )

    interior_evidence = [
        f"- {item.get('caption')}" for item in image_evidence
        if str(item.get("category") or "").casefold() in {
            "interior", "showroom", "floor_plan",
        } and item.get("caption")
    ][:16]
    if interior_evidence:
        document_text += "\n\nVisually reviewed unit photographs:\n" + "\n".join(interior_evidence)
    source_details = str(source.get("details") or "")
    if re.search(r"(?i)ocean\s+views?[^.\n]*select", source_details):
        document_text += (
            "\nSource qualifier: ocean views are available only from select premium units; "
            "do not apply the view to every studio or balcony."
        )
    if re.search(r"(?i)private\s+gardens?[^.\n]*select|select[^.\n]*private\s+gardens?",
                 source_details):
        document_text += (
            "\nSource qualifier: private gardens are available only on select ground-floor units."
        )
    return document_text.strip()[:16000]


def _rental_layout_phrase(unit_labels: list[str], structured: dict) -> str:
    value = " ".join(str(item) for item in unit_labels)
    if re.search(r"(?i)\bstudios?\b", value):
        return "studio apartment"
    bedrooms = structured.get("bedrooms_min")
    try:
        count = int(bedrooms) if bedrooms is not None else None
    except (TypeError, ValueError):
        count = None
    if count is None:
        match = re.search(r"(?i)\b(\d+)\s*[- ]?bed(?:room)?s?\b", value)
        count = int(match.group(1)) if match else None
    if count is not None and count > 0:
        number_words = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}
        count_text = number_words.get(count, str(count))
        return f"{count_text}-bedroom apartment"
    return "rental unit"


def generate_rental_content(dev: dict, payload: dict) -> dict:
    """Run the legacy Wix copy workflow with rental-specific context and terms."""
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
    unit_types = structured.get("unit_types") or ""
    if isinstance(unit_types, list):
        unit_labels = [str(item).strip() for item in unit_types if str(item).strip()]
    else:
        unit_labels = [str(unit_types).strip()] if str(unit_types).strip() else []
    if not unit_labels and structured.get("bedrooms_min") == 0:
        unit_labels = ["Studio"]
    layout = ", ".join(unit_labels)
    property_label = (
        "Studio" if any("studio" in item.casefold() for item in unit_labels)
        else unit_labels[0] if len(unit_labels) == 1
        else "Rental Units"
    )
    layout_phrase = _rental_layout_phrase(unit_labels, structured)
    specs = []
    if layout:
        specs.append(f"Layout: {layout}")
    for label, key in (("Bathrooms", "bathrooms"), ("Parking spaces", "garage_spaces")):
        if structured.get(key) is not None:
            specs.append(f"{label}: {structured[key]}")
    source_fact_text = " ".join((
        str(structured.get("description") or ""),
        str(source.get("details") or ""),
    ))
    unit_features = []
    for pattern, label in (
        (r"(?i)king[- ]size\s+bed", "King-size bed"),
        (r"(?i)kitchenette", "Kitchenette"),
        (r"(?i)ensuite\s+jacuzzi|jacuzzi\s+in\s+(?:the\s+)?(?:private\s+)?bathroom",
         "Ensuite jacuzzi"),
        (r"(?i)dedicated\s+high[- ]speed\s+internet", "Dedicated high-speed internet"),
    ):
        if re.search(pattern, source_fact_text):
            unit_features.append(label)
    if unit_features:
        specs.append("In-unit features: " + ", ".join(unit_features))
    built_area = _format_fact_range(
        structured.get("size_m2_min"), structured.get("size_m2_max"),
    )
    lot_area = _format_fact_range(
        structured.get("lot_area_m2_min"), structured.get("lot_area_m2_max"),
    )
    size_range = f"{built_area} m²" if built_area else ""
    lot_area_range = f"{lot_area} m²" if lot_area else ""
    specs.append(f"Monthly rent: {rent}")
    specs_summary = "; ".join(specs)
    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenities = [part.strip() for part in amenities.split(",") if part.strip()]
    rental_terms = structured.get("rental_terms") or []
    rental_term_evidence = "\n".join(
        f"{term.get('label')}: {term.get('value')}"
        for term in rental_terms if isinstance(term, dict) and term.get("value")
    )
    image_evidence = [
        item for item in (source.get("image_evidence") or [])
        if isinstance(item, dict) and item.get("caption")
    ]
    image_priority = {"interior": 0, "showroom": 0, "floor_plan": 1,
                      "exterior": 2, "amenity": 3, "render": 4}
    image_evidence.sort(key=lambda item: (
        image_priority.get(str(item.get("category") or "").casefold(), 5),
        str(item.get("caption") or "").casefold(),
    ))
    visual_lines = [
        f"- [{item.get('category')}] {item.get('caption')}"
        for item in image_evidence[:40]
    ]
    visual_evidence = (
        "Visual review of listing photographs (only what is visible):\n"
        + "\n".join(visual_lines)
        if visual_lines else ""
    )
    full_rental_evidence = re.sub(
        r"(?im)^\s*Public source document\s*\([^\n)]*\):\s*",
        "Additional verified listing details:\n",
        str(source.get("details") or ""),
    )
    if visual_evidence:
        full_rental_evidence += "\n\n" + visual_evidence
    summary = _rental_safe_description(
        structured.get("description") or source.get("summary") or "",
    )
    if summary:
        summary += f" Monthly rent: {rent}."
    lease_term = next((
        str(term.get("value")) for term in rental_terms
        if isinstance(term, dict)
        and str(term.get("label") or "").casefold() == "lease term"
        and term.get("value")
    ), None)
    if lease_term:
        summary += f" Lease term: {lease_term}."
    if not re.search(
        r"(?i)\bstudios?\b|\b(?:one|two|three|four|five|\d+)\s*[- ]?bedrooms?\b",
        summary,
    ):
        summary += f" Documented layout: {layout_phrase}."
    details = _rental_long_description_source(dev, payload, source, image_evidence)
    if not details:
        details = summary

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

    try:
        rewriter = _new_rental_writer()
        rewriter.rental_layout_description = layout_phrase
        intro = rewriter.generate_intro_html(
            html.unescape(name), html.unescape(city), summary, "Rental",
        )
        long_description = rewriter.generate_long_description(
            html.unescape(name), html.unescape(city), details, "Rental",
        )
        amenities_html = rewriter.generate_specs_and_roi(
            html.unescape(name), amenities, specs_summary, size_range,
            rental_term_evidence, "Rental", source_facts=full_rental_evidence,
            lot_area_range=lot_area_range,
        )
    except Exception as exc:
        raise WixContentError(
            f"Original Wix rental copy generation failed ({exc.__class__.__name__})"
        ) from exc
    if not all(str(value or "").strip() for value in (intro, long_description, amenities_html)):
        raise WixContentError("Original Wix rental writer returned empty copy")
    intro = _clean_html(intro, centered=True)
    long_description = _clean_html(long_description)
    amenities_html = _clean_html(amenities_html)
    intro = _repair_rich_text_blocks(intro)
    long_description = _repair_rich_text_blocks(long_description)
    amenities_html = _repair_rich_text_blocks(amenities_html)
    amenities_html = _normalize_rental_sections(amenities_html)
    long_description = _remove_shared_amenity_sentences(long_description)
    display_name = str(source.get("development_name") or "Rental property")
    title_locations = [
        dev.get("location"), dev.get("zone"), structured.get("region"),
        source.get("region"),
    ]
    intro = _remove_locations_from_headings(
        intro, name=display_name, locations=title_locations,
    )
    intro = _polish_rental_intro(
        intro, name=display_name, layout_phrase=layout_phrase,
    )
    intro = _clean_rental_intro_unit_paragraph(intro)
    long_description = _remove_locations_from_headings(
        long_description, name=display_name, locations=title_locations,
    )
    long_description = _ensure_long_description_heading(
        long_description, name=display_name, property_label=property_label,
    )
    long_description = _polish_rental_long_description(
        long_description, name=display_name, property_label=property_label,
    )
    intro = _preserve_rental_unit_qualifiers(intro)
    long_description = _preserve_rental_unit_qualifiers(long_description)
    intro = _remove_unsupported_sauna_claims(intro, full_rental_evidence)
    long_description = _remove_unsupported_sauna_claims(long_description, full_rental_evidence)
    intro = _remove_unverified_availability_claims(intro)
    long_description = _remove_unverified_availability_claims(long_description)
    has_built_area = bool(size_range)
    has_lot_area = bool(lot_area_range)
    intro, long_description, amenities_html = (
        _canonicalize_rental_price_copy(value, rental_price)
        for value in (intro, long_description, amenities_html)
    )
    intro, long_description, amenities_html = (
        _remove_unsupported_area_claims(
            value, has_built_area=has_built_area, has_lot_area=has_lot_area,
        )
        for value in (intro, long_description, amenities_html)
    )
    amenities_html = _remove_duplicate_rent_from_terms(amenities_html)
    amenities_html = _clean_rental_terms(amenities_html)
    amenities_html = _ensure_rental_terms(amenities_html, rental_terms)
    amenities_html = _clean_rental_amenities(amenities_html)
    amenities_html = _preserve_rental_unit_qualifiers(amenities_html)
    amenities_html = _remove_unsupported_sauna_claims(amenities_html, full_rental_evidence)
    map_url = source.get("gmaps_url")
    if map_url:
        amenities_html += (
            '<p><a href="' + html.escape(str(map_url), quote=True)
            + '" target="_blank" rel="noopener">View location on Google Maps</a></p>'
        )
    source_hash = _source_hash(dev, payload)
    return {
        "seo_title": seo_title,
        "meta_description": meta_description,
        "intro_html": intro,
        "description_html": long_description,
        "amenities_html": amenities_html,
        "source_hash": source_hash,
    }


def _drop_duplicate_opening_heading(intro: str, description: str) -> str:
    """Remove a description heading that repeats the intro heading verbatim."""
    def heading_text(match: "re.Match") -> str:
        text = html.unescape(re.sub(r"(?is)<[^>]+>", "", match.group(1)))
        return " ".join(text.split()).casefold()

    primary = re.search(r"(?is)<h2\b[^>]*>(.*?)</h2>", str(intro or ""))
    secondary = re.match(r"(?is)^\s*<h2\b[^>]*>(.*?)</h2>\s*", str(description or ""))
    if not primary or not secondary:
        return description or ""
    if heading_text(primary) != heading_text(secondary):
        return description
    return description[secondary.end():]


def _clean_html(value: str, *, centered: bool = False) -> str:
    text = (value or "").strip().replace("```html", "").replace("```", "").strip()
    text = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"^##\s+(.*?)$", r"<h2>\1</h2>", text, flags=re.MULTILINE)
    text = re.sub(r"(?i)^\s*(?:here is|sure,|certainly)[^\n]*\n", "", text)
    text = re.sub(
        r"(?is)<p(?:\s[^>]*)?>\s*SECTION\s+[123]\s*:\s*"
        r"(?:Amenities|Asset\s+Specifications|Property\s+Specifications|Rental\s+Terms|"
        r"Investment\s+Analysis\s*&\s*Market\s+Potential)\s*</p>\s*",
        "", text,
    )
    for heading in (
        "(?:Turnkey\\s+)?Amenities[^<]*",
        "(?:Asset|Property) Specifications[^<]*",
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


def _remove_locations_from_headings(value: str, *, name: str,
                                    locations: list[str]) -> str:
    """Keep city/neighborhood in body and location fields, not generated titles."""
    def clean(match):
        heading = match.group(2)
        for location in sorted({str(item).strip() for item in locations if str(item).strip()},
                               key=len, reverse=True):
            heading = re.sub(
                rf"(?i)\s*(?:[-–—,:|]\s*)?(?:in\s+)?{re.escape(html.escape(location))}\b",
                "", heading,
            )
        heading = re.sub(r"\s+", " ", heading).strip(" -–—,:|")
        heading = re.sub(r"(?i)\s+(?:in|at|near)$", "", heading).strip()
        heading = re.sub(
            r"(?i)\s+(?:with\s+)?(?:ocean[- ]view(?:\s+balcon(?:y|ies))?|"
            r"balcon(?:y|ies)\s+with\s+ocean[- ]view|private\s+gardens?)\s*$",
            "", heading,
        ).strip(" -–—,:|")
        if name and name.casefold() not in html.unescape(heading).casefold():
            heading = f"{html.escape(name)}: {heading}"
        return match.group(1) + heading + match.group(3)

    return re.sub(r"(?is)(<h2\b[^>]*>)(.*?)(</h2>)", clean, value or "")


def _ensure_long_description_heading(value: str, *, name: str,
                                    property_label: str = "Studio") -> str:
    """Enforce the legacy H2 format if the language model returns a name-only p."""
    text = value or ""
    first = re.match(r"(?is)^\s*<p\b[^>]*>(.*?)</p>\s*", text)
    if first:
        plain = html.unescape(re.sub(r"(?is)<[^>]+>", "", first.group(1))).strip()
        tagline = bool(re.search(
            r"(?i)\b(?:new\s+standard|luxury\s+living|resort\s+living|"
            r"lifestyle|welcome\s+to|for\s+rent)\b", plain,
        ))
        if name and (plain.casefold() == name.casefold()
                     or (name.casefold() in plain.casefold() and tagline)):
            text = text[first.end():]
    if not re.search(r"(?is)<h2\b", text):
        title = html.escape(f"{name}: {property_label} Design and Location")
        text = f'<h2 style="margin-bottom: 16px;">{title}</h2>' + text
    return text


def _polish_rental_long_description(value: str, *, name: str,
                                    property_label: str = "Studio") -> str:
    """Apply the legacy title convention and remove unsupported stock phrasing."""
    title = html.escape(f"{name}: {property_label} Design and Location")
    text = re.sub(
        r"(?is)(<h2\b[^>]*>).*?(</h2>)",
        lambda match: match.group(1) + title + match.group(2),
        value or "", count=1,
    )
    text = re.sub(
        rf"(?i){re.escape(name)}\s+introduces\s+a\s+new\s+residential\s+address\s+in",
        f"{name} is in", text,
    )
    text = re.sub(r"(?i)\s+(?:within|in)\s+a\s+compact\s+footprint\b", "", text)
    text = re.sub(r"(?i)\s*Layout details, including[^.]*\.", "", text)
    text = re.sub(
        r"(?i)\s*The location supports direct beach access for those who prioritize "
        r"proximity to the shore\.?", "", text,
    )
    text = re.sub(r"(?i),?\s*not directly on the beach\b", "", text)
    text = re.sub(
        r"(?i),?\s*with select units offering additional features", "", text,
    )
    return text


def _polish_rental_intro(value: str, *, name: str,
                        layout_phrase: str = "studio apartment") -> str:
    """Use a clear, location-free display heading on the tenant intro."""
    layout_title = str(layout_phrase or "rental unit").replace(" apartment", "")
    layout_title = layout_title.replace(" ", "-").title()
    title = html.escape(f"{name}: Long-Term {layout_title} Rentals")
    return re.sub(
        r"(?is)(<h2\b[^>]*>).*?(</h2>)",
        lambda match: match.group(1) + title + match.group(2),
        value or "", count=1,
    )


def _clean_rental_intro_unit_paragraph(value: str) -> str:
    """Keep the intro's unit paragraph from drifting into shared amenities."""
    paragraphs = list(re.finditer(r"(?is)(<p\b[^>]*>)(.*?)(</p>)", value or ""))
    if len(paragraphs) < 2:
        return value or ""
    match = paragraphs[1]
    body = re.sub(
        r"(?i)(?:,?\s*(?:and|with|plus)\s+|,\s*)(?:24[- ]?hour\s+security|"
        r"security|underground\s+parking|parking\s+garage|parking|"
        r"rooftop\s+(?:pool|bar|jacuzzi)|pool|gym|spa|lobby|shared\s+amenities?)"
        r"[^.!?]*(?=[.!?]|$)",
        "", match.group(2),
    )
    body = re.sub(r"\s+([,;])", r"\1", body)
    return value[:match.start(2)] + body + value[match.end(2):]


def _preserve_rental_unit_qualifiers(value: str) -> str:
    """Keep shared/optional views and gardens from becoming universal claims."""
    return re.sub(
        r"(?i)private\s+gardens?\s+(?:for|on|in)\s+(?:(?:the|all)\s+)?"
        r"ground[- ]floor\s+units?",
        "private gardens available on select ground-floor units",
        value or "",
    )


def _remove_unverified_availability_claims(value: str) -> str:
    return re.sub(
        r"(?i)\s+(?:for\s+immediate\s+(?:lease|occupancy|move[- ]in)|"
        r"available\s+immediately|move[- ]in\s+ready)\b", "", value or "",
    )


def _repair_rich_text_blocks(value: str) -> str:
    """Repair paragraph wrappers the LLM sometimes puts around H2/list blocks."""
    text = value or ""
    text = re.sub(r"(?is)<p\b[^>]*>\s*(?=<h2\b|<ul\b)", "", text)
    text = re.sub(r"(?is)</h2>\s*</p>", "</h2>", text)
    text = re.sub(r"(?is)</ul>\s*</p>", "</ul>", text)
    text = re.sub(r"(?is)</p>\s*</p>", "</p>", text)
    text = re.sub(r"(?is)<p\b[^>]*>\s*</p>", "", text)
    return text


def _normalize_rental_sections(value: str) -> str:
    """Map the legacy rewriter's final output to Amenities/Specs/Terms fields."""
    text = re.sub(
        r"(?is)^\s*<p\b[^>]*>[^<]{1,120}</p>\s*(?=<h2\b)", "", value or "", count=1,
    )
    index = 0

    def heading(match):
        nonlocal index
        current = html.unescape(re.sub(r"(?is)<[^>]+>", "", match.group(2))).casefold()
        if index == 0:
            label = "Amenities"
        elif index == 1:
            label = "Property Specifications"
        else:
            label = "Rental Terms"
        index += 1
        return match.group(1) + label + match.group(3)

    return re.sub(r"(?is)(<h2\b[^>]*>)(.*?)(</h2>)", heading, text)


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
    omitted=None, property_type=None, delivery=None,
) -> str:
    """Make typed property facts explicit and replace stale labelled rows.

    A spec fact the evidence cannot establish (missing, omitted by review, or
    withheld by a `needs_evidence` dispute) is published as "N/A" for a sale
    listing rather than silently dropped. Rentals keep their previous omission
    behaviour. Lot Area is a core row only for a house/villa/lot/land; a condo
    omits it when missing.
    """
    structured = structured or {}
    rental = _structured_is_rental(structured)
    omitted_names = _withheld_spec_names(structured=structured, omitted=omitted)

    def withheld(fields) -> bool:
        return _spec_field_withheld(omitted_names, fields)

    if property_type is None:
        property_type = (
            structured.get("property_type")
            or (structured.get("development") or {}).get("property_type")
            or next(iter(structured.get("available_property_types") or []), None)
        )
    if delivery is None:
        delivery = (
            structured.get("delivery")
            or (structured.get("development") or {}).get("delivery")
        )

    facts: list[str] = []

    rendered_area = None if withheld(_SPEC_SIZE_FIELDS) else _format_fact_range(
        structured.get("size_m2_min"), structured.get("size_m2_max"))
    if rendered_area is not None:
        facts.append(_spec_row("Area", f"{rendered_area} m²"))
    elif not rental:
        facts.append(_spec_row("Area", _SPEC_NA_EN))

    rendered_lot = None if withheld(_SPEC_LOT_FIELDS) else _format_fact_range(
        structured.get("lot_area_m2_min"), structured.get("lot_area_m2_max"))
    show_lot_missing = (not rental) and _property_type_allows_lot(property_type)
    if rendered_lot is not None:
        facts.append(_spec_row("Lot Area", f"{rendered_lot} m²"))
    elif show_lot_missing:
        facts.append(_spec_row("Lot Area", _SPEC_NA_EN))

    unit_types = str(structured.get("unit_types") or "")
    if "unit_types" in omitted_names:
        unit_types = ""
    studio = _studio_label(unit_types)
    if withheld(_SPEC_BED_BOUND_FIELDS):
        bed_low, bed_high = None, None
    else:
        bed_low, bed_high = (structured.get("bedrooms_min"),
                             structured.get("bedrooms_max"))
    try:
        if bed_low is not None or bed_high is not None:
            low_number = int(bed_low if bed_low is not None else bed_high)
            high_number = int(bed_high if bed_high is not None else bed_low)
            if low_number == 0 and high_number > 0:
                bed_low, low_number = 1, 1
            elif low_number <= 0 and high_number <= 0:
                bed_low = bed_high = None
    except (TypeError, ValueError):
        pass
    rendered = _format_fact_range(bed_low, bed_high)
    explicit = (_seo_bedroom_label(unit_types).replace(" BR", "").strip()
                if unit_types.strip() else "")
    if explicit and (studio or rendered is None):
        rendered = explicit.replace("-", "–")
    extras = _extra_layout_labels(unit_types)
    layout_parts = []
    if studio:
        layout_parts.append(studio)
    if rendered is not None:
        layout_parts.append(f"{rendered} Bedrooms")
    layout_parts.extend(extras)
    layout_rendered = False
    if studio or extras:
        # A single row states the whole inventory; a separate "Layout: Studio"
        # row reads as if the development were only studios.
        facts.append(_spec_row("Layout", ", ".join(layout_parts)))
        layout_rendered = True
    elif rendered is not None:
        facts.append(_spec_row("Bedrooms", rendered))
        layout_rendered = True
    elif not rental:
        facts.append(_spec_row("Bedrooms", _SPEC_NA_EN))

    development = str(structured.get("subject_kind") or "").strip().casefold() == "development"
    for label, key, group in (
        ("Bathrooms", "bathrooms", _SPEC_BATH_FIELDS),
        ("Garage Spaces", "garage_spaces", _SPEC_PARKING_FIELDS),
    ):
        bath_rendered = None
        if not withheld(group):
            low, high = structured.get(f"{key}_min"), structured.get(f"{key}_max")
            if isinstance(low, (int, float)) and isinstance(high, (int, float)):
                bath_rendered = f"{low:g} - {high:g}" if low != high else f"{low:g}"
            elif development:
                # One unit's count is not the development's fact.
                bath_rendered = None
            else:
                bath_rendered = _format_fact_range(structured.get(key))
        if bath_rendered is not None:
            facts.append(_spec_row(label, bath_rendered))
        elif not rental:
            facts.append(_spec_row(label, _SPEC_NA_EN))

    if not rental:
        delivery_value = None if withheld(_SPEC_DELIVERY_FIELDS) else (
            str(delivery).strip() if delivery not in (None, "") else None)
        facts.append(_spec_row("Delivery", delivery_value or _SPEC_NA_EN))

    heading = re.search(
        r"(?is)<h2\b[^>]*>\s*(?:Asset Specifications|Property Details|"
        r"Property Specifications)[^<]*</h2>",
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
            if rental:
                if structured.get("size_m2_min") is not None or structured.get("size_m2_max") is not None:
                    replacement_patterns.append(
                        r"(?is)<li\b[^>]*>.*?(?:\bArea\b|Built\s+Area|Construction\s+Area|"
                        r"Interior\s+Area|Surface\s+Area).*?</li>"
                    )
                if structured.get("lot_area_m2_min") is not None or structured.get("lot_area_m2_max") is not None:
                    replacement_patterns.append(
                        r"(?is)<li\b[^>]*>.*?(?:Lot\s+Area|Lot\s+Size|Land\s+Area|"
                        r"Área de terreno).*?</li>"
                    )
                if (structured.get("bedrooms_min") is not None
                        or structured.get("bedrooms_max") is not None
                        or layout_rendered or studio or extras):
                    replacement_patterns.append(
                        r"(?is)<li\b[^>]*>.*?\b(?:Bedrooms?|Layout)\b.*?</li>"
                    )
                if structured.get("bathrooms") is not None or structured.get("bathrooms_min") is not None:
                    replacement_patterns.append(r"(?is)<li\b[^>]*>.*?\bBathrooms?\b.*?</li>")
                if (structured.get("garage_spaces") is not None
                        or structured.get("garage_spaces_min") is not None):
                    replacement_patterns.append(
                        r"(?is)<li\b[^>]*>.*?(?:Garage\s+Spaces?|Parking\s+Spaces?).*?</li>"
                    )
            else:
                # Every canonical row is re-emitted (with N/A when unknown), so
                # any stale row under the same label is replaced, never kept.
                replacement_patterns.extend((
                    r"(?is)<li\b[^>]*>.*?(?:\bArea\b|Built\s+Area|Construction\s+Area|"
                    r"Interior\s+Area|Surface\s+Area).*?</li>",
                    r"(?is)<li\b[^>]*>.*?(?:Lot\s+Area|Lot\s+Size|Land\s+Area|"
                    r"Área de terreno).*?</li>",
                    r"(?is)<li\b[^>]*>.*?\b(?:Bedrooms?|Layout)\b.*?</li>",
                    r"(?is)<li\b[^>]*>.*?\bBathrooms?\b.*?</li>",
                    r"(?is)<li\b[^>]*>.*?(?:Garage\s+Spaces?|Parking\s+Spaces?).*?</li>",
                    r"(?is)<li\b[^>]*>.*?\bDelivery\b.*?</li>",
                ))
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


def _studio_label(unit_types: str) -> str | None:
    """The studio-type layout the inventory names (Studio or Loft)."""
    text = str(unit_types or "")
    if re.search(r"(?i)\blofts?\b", text):
        return "Loft"
    if re.search(r"(?i)\bstudios?\b", text):
        return "Studio"
    return None


def _layout_label(unit_types: str, bedrooms_min=None, bedrooms_max=None) -> str:
    """The complete layout range: studio and/or bedroom counts together.

    A development that sells studios beside 1- and 2-bedroom units is not
    '1-2 BR'; saying just that drops the studio from the title and meta.
    """
    parts = []
    studio = _studio_label(unit_types)
    if studio:
        parts.append(studio)
    beds = _seo_bedroom_label(unit_types, bedrooms_min, bedrooms_max)
    if beds:
        parts.append(beds)
    return ", ".join(parts)


def _named_property_type(unit_types: str) -> str | None:
    """The building type the inventory itself names, when it is not a condo.

    A phrase like "4 Bedroom 2-Story Penthouse" names a layout, not the whole
    development's type, so only a single class word with no bedroom counts
    (e.g. "Villas") overrides the catalog property type.
    """
    text = str(unit_types or "")
    if re.search(r"(?i)\b\d+\s*(?:bed(?:room)?s?|rec[aá]maras?)\b", text):
        return None
    matches = [
        label for pattern, label in (
            (r"(?i)\b(?:town\s?houses?|casas?\s+adosadas?)\b", "Townhouse"),
            (r"(?i)\bpenthouses?\b", "Penthouse"),
            (r"(?i)\bvillas?\b", "Villa"),
            (r"(?i)\b(?:houses?|casas?)\b", "House"),
            (r"(?i)\b(?:lofts?)\b", "Loft"),
        ) if re.search(pattern, text)
    ]
    return matches[0] if len(matches) == 1 else None


def _bedroom_counts_from_types(unit_types: str) -> list[int]:
    text = str(unit_types or "")
    counts: set[int] = set()
    for match in re.finditer(
            r"(?i)(\d+)\s*[-–]\s*(\d+)\s*bed(?:room)?s?", text):
        low, high = int(match.group(1)), int(match.group(2))
        if 0 <= low <= high <= 20:
            counts.update(range(low, high + 1))
    for match in re.finditer(
            r"(?i)(\d+)\s*(?:&|and|y)\s*(\d+)\s*bed(?:room)?s?", text):
        low, high = sorted((int(match.group(1)), int(match.group(2))))
        if 0 <= low <= high <= 20:
            counts.update(range(low, high + 1))
    for match in re.finditer(r"(?i)(\d+)\s*[- ]?\s*bed(?:room)?s?", text):
        value = int(match.group(1))
        if 0 <= value <= 20:
            counts.add(value)
    return sorted(counts)


def _bedroom_label_from_counts(counts: list[int]) -> str:
    if not counts:
        return ""
    if len(counts) == 1:
        return f"{counts[0]} BR"
    if counts == list(range(counts[0], counts[-1] + 1)):
        return f"{counts[0]}-{counts[-1]} BR"
    # Discrete layouts with a gap (1, 2 and 4) are not a 1-4 range: that
    # would advertise a 3-bedroom product the development does not sell.
    return ", ".join(str(value) for value in counts) + " BR"


def _extra_layout_labels(unit_types: str) -> list[str]:
    text = str(unit_types or "")
    labels: list[str] = []
    for pattern, label in (
        (r"(?i)\b(?:local(?:es)?|commercial\s+(?:units?|spaces?)|retail)\b",
         "Commercial Unit"),
        (r"(?i)\b(?:oficinas?|offices?)\b", "Office"),
        (r"(?i)\b(?:bodegas?|storage)\b", "Storage"),
    ):
        if re.search(pattern, text) and label not in labels:
            labels.append(label)
    return labels


def _seo_bedroom_label(unit_types: str, bedrooms_min=None, bedrooms_max=None) -> str:
    match = re.search(
        r"(?i)(\d+)\s*[- ]?\s*bed(?:room)?s?\s*\(\s*convertible\s+to\s+(\d+)\s*\)",
        unit_types,
    )
    if match:
        return f"{match.group(1)}-{match.group(2)} BR"
    beds = _bedroom_counts_from_types(unit_types)
    studio_present = bool(re.search(r"(?i)\b(?:studios?|lofts?)\b", str(unit_types or "")))
    if beds and (
            (bedrooms_min is None and bedrooms_max is None)
            or studio_present):
        # The inventory's own bedroom layouts win over a loose min/max bound,
        # especially when a studio sits beside a single bedroom count.
        return _bedroom_label_from_counts(beds)
    if bedrooms_min is not None or bedrooms_max is not None:
        try:
            low = int(bedrooms_min if bedrooms_min is not None else bedrooms_max)
            high = int(bedrooms_max if bedrooms_max is not None else bedrooms_min)
            if 0 <= low <= high <= 20:
                # Zero bedrooms is a studio, named as a layout of its own; the
                # bedroom range starts at the smallest real bedroom count.
                if low == 0:
                    if high == 0:
                        return ""
                    low = 1
                return f"{low} BR" if low == high else f"{low}-{high} BR"
        except (TypeError, ValueError):
            pass
    if beds:
        return _bedroom_label_from_counts(beds)
    return ""


def _seo_title(dev: dict, source: dict) -> str:
    structured_type = (_named_property_type(source.get("unit_types"))
                       or str(dev.get("property_type") or "Condo").strip())
    beds = _layout_label(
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
    # A reader-facing sentence, so the class is spelled the way the market writes
    # it: "forsale" is an internal value, and printing it produced
    # "Akua forsale condo in Tulum".
    status = {
        "presale": "presale", "resale": "resale",
        "forsale": "move-in ready", "for-sale": "move-in ready",
        "rental": "rental",
    }.get(str(source.get("listing_type") or "").strip().casefold(), "")
    size_text = _format_fact_range(
        source.get("size_m2_min"), source.get("size_m2_max"))
    lot_text = _format_fact_range(
        source.get("lot_area_m2_min"), source.get("lot_area_m2_max"))
    unit_types = str(source.get("unit_types") or "")
    beds = _layout_label(
        unit_types, source.get("bedrooms_min"), source.get("bedrooms_max"),
    )
    if beds:
        beds = beds.replace(" BR", "BR")
    # A count that differs by layout is stated as a range (the structure may
    # hold bounds, which the copy gate reads ahead of the scalar). For a
    # development a scalar is one unit's fact and is not published as the
    # property's own count.
    development = str(source.get("subject_kind") or "").strip().casefold() == "development"
    bathroom_value = None
    bath_min, bath_max = source.get("bathrooms_min"), source.get("bathrooms_max")
    has_bath_range = isinstance(bath_min, (int, float)) and isinstance(bath_max, (int, float))
    if has_bath_range:
        bathroom_value = (f"{bath_min:g}-{bath_max:g}" if bath_min != bath_max
                          else f"{bath_min:g}")
    if bathroom_value is None and not development:
        bathroom_value = source.get("bathrooms")
    if bathroom_value is None and not development:
        bathroom_match = re.search(
            r"(?i)(\d+(?:\.\d+)?)\s*(?:full\s*)?bathrooms?", details,
        )
        bathroom_value = bathroom_match.group(1) if bathroom_match else None
    bathroom_label = f"{bathroom_value}BA" if bathroom_value is not None else None
    balcony_match = re.search(r"(?i)(\d+(?:\.\d+)?)\s*m²\s+(?:private\s+)?balcony", details)
    parking_match = re.search(r"(?i)(\d+)\s+(?:assigned\s+)?parking\s+spaces", details)
    parking_value = None
    parking_min, parking_max = source.get("garage_spaces_min"), source.get("garage_spaces_max")
    has_parking_range = isinstance(parking_min, (int, float)) and isinstance(parking_max, (int, float))
    if has_parking_range:
        parking_value = (f"{parking_min:g}-{parking_max:g}"
                         if parking_min != parking_max else f"{parking_min:g}")
    elif not development:
        parking_value = source.get("garage_spaces")
    if parking_value is None and not development and not parking_match:
        parking_match = re.search(r"(?im)^\s*Parking:\s*(\d+)\b", details)
    elif development:
        parking_match = None
    storage_match = re.search(r"(?i)(\d+(?:\.\d+)?)\s*m²\s+(?:private\s+)?storage", details)
    pools = bool(re.search(r"(?i)(?:two\s+(?:swimming\s+)?pools|dos\s+albercas)", details))
    has_gym = bool(re.search(r"(?i)\bgym\b|gimnasio", details))
    has_security = bool(re.search(r"(?i)(?:24[- ]hour|24/7)\s+security|security\s+24\s+hours", details))

    type_word = (_named_property_type(unit_types)
                 or str(dev.get("property_type") or "condo")).lower()
    opening = " ".join(part for part in (name, status, type_word, "in", city) if part)
    facts = []
    if size_text:
        facts.append(f"{size_text} m²")
    if lot_text:
        facts.append(f"{lot_text} m² lot")
    if beds:
        facts.append(beds)
    if bathroom_label is not None:
        facts.append(bathroom_label)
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


def strip_investment_analysis_html(value: str) -> str:
    """Remove investment/ROI analysis sections from Wix marketing copy.

    The researched investment thesis belongs to CasaMigo (Webflow), not the Wix
    listing. The legacy writer always emits an "Investment Analysis & Market
    Potential" block, so strip any such section even if a model still returns it.
    """
    if not value:
        return value
    pattern = re.compile(
        r"(?is)<h[1-4]\b[^>]*>\s*(?:"
        r"investment\s+analysis(?:\s*(?:&(?:amp;)?|and)\s*market\s+potential)?|"
        r"market\s+potential|"
        r"rental\s+and\s+roi\s+evidence|"
        r"source-reported\s+rental\s*/\s*roi\s+metrics|"
        r"investment\s+highlights|"
        r"roi(?:\s+evidence)?"
        r")\s*</h[1-4]>.*?(?=<h[1-4]\b|$)"
    )
    return pattern.sub("", value)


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
    listing_type = extract_info.resolve_listing_type(source.get("listing_type"))
    if listing_type not in {"Resale", "Presale", "ForSale"}:
        raise WixContentError(
            "Only sale listings can be written to Wix; this listing is "
            f"{listing_type or 'unclassified'}"
        )
    amenities = source["amenities_list"]
    structured = payload.get("structured") or {}
    amenities_withheld = _amenities_withheld(
        structured=structured, payload=payload, dev_slug=dev.get("slug"))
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
    specs = f"Price: {price}"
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
        # The legacy writer's default Resale context says to emphasize
        # "established value", which is not evidence for this listing. Keep the
        # same automated editorial methods but replace that unsafe instruction.
        rewriter._get_type_context = _sale_type_context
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
    approved_figures = " ".join(
        str(value) for value in (
            source.get("size_m2_min"), source.get("size_m2_max"),
            source.get("lot_area_m2_min"), source.get("lot_area_m2_max"),
            source.get("bedrooms_min"), source.get("bedrooms_max"),
            source.get("bathrooms"), source.get("garage_spaces"),
            source.get("unit_types"),
        ) if value not in (None, "")
    )
    description_details = details
    if amenities_withheld:
        description_details = (
            f"{details}\n\n{_AMENITIES_WITHHELD_DESCRIPTION_INSTRUCTION}")
    long_desc = rewriter.generate_long_description(
        name, city, description_details, listing_type, approved_figures,
    )
    if amenities_withheld:
        # Do not let the model write an amenity inventory for a withheld fact:
        # render the heading as N/A and keep the deterministic specifications.
        price_row = (_spec_row("Price", price) if price else "")
        specs_html = (
            _amenities_na_block(str(name))
            + "<h2>Property Specifications</h2>"
            + f"<ul>{price_row}</ul>"
        )
    else:
        specs_html = rewriter.generate_specs_and_roi(
            name, amenities, specs, size, roi, listing_type,
            source_facts=details, lot_area_range=lot_size,
        )
    if not all(str(value or "").strip() for value in (intro, seo_title, meta, long_desc, specs_html)):
        raise WixContentError("Original Wix writer returned empty copy; refusing a shallow replacement")

    intro = _convert_mxn_mentions(add_paragraph_spacing(
        strip_investment_analysis_html(_clean_html(intro, centered=True))
    ))
    long_desc = _convert_mxn_mentions(add_paragraph_spacing(
        strip_investment_analysis_html(_clean_html(long_desc))
    ))
    long_desc = _drop_duplicate_opening_heading(intro, long_desc)
    specs_html = _convert_mxn_mentions(
        strip_investment_analysis_html(_clean_html(specs_html))
    )
    fact_structured = dict(payload.get("structured") or {})
    for key in (
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "bedrooms_min", "bedrooms_max", "bathrooms", "garage_spaces",
    ):
        if fact_structured.get(key) is None and payload.get(key) is not None:
            fact_structured[key] = payload[key]
    spec_withheld = _withheld_spec_names(
        structured=fact_structured, payload=payload, dev_slug=dev.get("slug"),
    )
    for key in list(fact_structured):
        if _canonical_spec_omission(key) in spec_withheld:
            fact_structured.pop(key, None)
    development = payload.get("development") or {}
    spec_property_type = None if "property_type" in spec_withheld else (
        dev.get("property_type") or development.get("property_type")
        or fact_structured.get("property_type"))
    spec_delivery = None if _spec_field_withheld(
        spec_withheld, _SPEC_DELIVERY_FIELDS) else (
        dev.get("delivery") or development.get("delivery")
        or fact_structured.get("delivery"))
    specs_html = ensure_property_fact_bullets(
        specs_html, fact_structured, include_financial=False,
        omitted=spec_withheld, property_type=spec_property_type,
        delivery=spec_delivery,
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
