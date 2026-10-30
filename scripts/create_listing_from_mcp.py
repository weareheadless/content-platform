# -*- coding: utf-8 -*-
"""
Lean Property Listings CREATOR — POC for the simplified ingestion pipeline.

Reads a development from the MCP catalog (already crawled + LLM-extracted by
the casamigo scanner) and creates a complete "Property Listings" CMS item
only after an explicit publication confirmation — the replacement for the
heavy seo_listings_sync + webflow_sync ingestion path. No Qdrant, no
price_updater, no manual JSON.

What it writes for a new listing (matching the typical live listing shape):
  * name / slug
  * default-price-min / default-price-max (USD)
   * price-per-sqm (Number — the new field; auto-created if missing)
   * size-m2-min-2 / size-m2-max-2 (unit surface range, m²)
  * amenities-search-field + rich amenities HTML (3 categories)
  * introduction / vision-and-land / residences-html-2 (rich HTML)
  * investment-summary-html, investment-thesis-html (from MCP description)
  * seo-title-2 / meta-description-2
  * json-ld-data-9
  * latitude / longitude (only if human-backfilled in MCP — never auto)
  * delivery, delivery-status-text, delivery-sort-date
  * thumbnail-image, square-image-1..5, slider-images, amenity-slider
    (MCP images uploaded to Webflow assets)
  * price-list-url (permanent MCP route) + brochure
  * reference fields: city, listing_type, property_type,
    available_property_types, bedrooms, listing-documentation

The Admin full pipeline requires human-confirmed Google Maps coordinates. A
direct creator invocation omits latitude/longitude when MCP has no coordinates;
the Admin gate prevents that path from creating an incomplete listing.

Usage (POC):
  python scripts/create_listing_from_mcp.py --dev zonna --dry-run
  python scripts/create_listing_from_mcp.py --dev zonna --no-publish
  python scripts/create_listing_from_mcp.py --dev zonna --confirm-publish
  python scripts/create_listing_from_mcp.py --dev zonna --skip-images
"""
import argparse
import html
import json
import logging
import mimetypes
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from dotenv import load_dotenv

# mcp_server/config.py runs load_dotenv("/MCP/.env", override=True) on import,
# which would clobber WEBFLOW_COLLECTION_ID to the MCP catalog. Re-apply the
# site env AFTER the import to guarantee we target the live Property Listings
# collection.
from mcp_server import catalog, config, currency as cur, db, developer, extract_info, normalize, price_sqm  # noqa: E402
from mcp_server import brochure_html, publication_snapshot, webflow_service  # noqa: E402
from mcp_server.html_utils import (  # noqa: E402
    normalize_markdown_bold, unescape_html_entities,
)

config.ensure_dirs()
db.init_db()

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

# REAIupdate helpers (imported after env so their module-level reads win).
_REAI_ROOT = Path(os.getenv("REAI_ROOT") or "/REAIupdate")
if _REAI_ROOT.is_dir() and str(_REAI_ROOT) not in sys.path:
    # This worker runs with /MCP as its cwd; add the sibling dependency root
    # explicitly rather than relying on the launching shell's PYTHONPATH.
    sys.path.insert(0, str(_REAI_ROOT))
from lib import table_builder  # noqa: E402
from lib import prompts  # noqa: E402
from webflow import webflow_sync as ws  # noqa: E402

from mcp_server import extractor as mcp_extractor  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("create_listing_from_mcp")

API_BASE = ws.WEBFLOW_API_BASE_URL
PRICE_SQM_FIELD_NAME = "price-per-sqm"
PRICE_SQM_DISPLAY = "Price Per Sqm"
IMAGE_EXTENSIONS = {".gif", ".jpeg", ".jpg", ".png", ".webp"}

# Display-name -> slug for reference fields on the Property Listings item.
REF_BY_LABEL = {
    "city": "city", "Property Type": "property_type",
    "Available Property Types": "available_property_types",
    "Listing Type": "listing_type", "Bedrooms": "bedrooms",
    "Prices": "prices", "Listing Documentation": "listing_documentation",
}

# MCP source labels do not always use the same vocabulary as the live
# reference collections. These are conservative, one-to-one fallbacks; an
# unknown value remains unresolved instead of being guessed.
_REFERENCE_VALUE_ALIASES = {
    "city": {
        "cancun": ("Cancún",),
        "tulum country": ("Tulum",),
    },
    "property_type": {
        "casas": ("House",),
        "town": ("Townhouse",),
    },
    "listing_type": {
        "re-sale": ("Resale",),
        "re sale": ("Resale",),
        "pre-sale": ("Presale", "Pre-Sale"),
        "pre sale": ("Presale", "Pre-Sale"),
    },
}

LLM_MODEL = config.TEXT_MODEL_ACTUAL


def _llm(prompt: str, max_tokens: int = 1024, json_mode: bool = False) -> str | None:
    """Call the MCP's configured LLM (same provider/model as the scanner)."""
    try:
        content, _finish = mcp_extractor.chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=config.TEXT_MODEL_ACTUAL,
            max_tokens=max_tokens,
            response_format={"type": "json_object"} if json_mode else None,
            timeout=180,
            api_key=config.TEXT_API_KEY,
            base_url=config.TEXT_BASE_URL,
            extra_body={"thinking": {"type": "disabled"}} if config.TEXT_DISABLE_THINKING else None,
        )
        return content
    except Exception as e:
        log.warning(f"LLM call failed: {e}")
        return None


def _headers(json_body: bool = True) -> dict:
    h = {"Authorization": f"Bearer {os.getenv('WEBFLOW_API_KEY')}",
         "api-version": "2.0.0", "accept": "application/json"}
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _with_retry(method, url, **kw):
    resp = method(url, **kw)
    if resp.status_code == 429:
        time.sleep(1.5)
        resp = method(url, **kw)
    return resp


def fetch_all_items(cid: str) -> list[dict]:
    items, offset = [], 0
    while True:
        r = _with_retry(requests.get, f"{API_BASE}/collections/{cid}/items",
                        headers=_headers(False), params={"limit": 100, "offset": offset},
                        timeout=30)
        r.raise_for_status()
        data = r.json()
        batch = data.get("items") or []
        items += batch
        offset += len(batch)
        if not batch or offset >= ((data.get("pagination") or {}).get("total") or 0):
            break
    return items


def collection_fields(cid: str) -> dict:
    r = _with_retry(requests.get, f"{API_BASE}/collections/{cid}", headers=_headers(False),
                    timeout=30)
    r.raise_for_status()
    return {f.get("slug"): f for f in (r.json().get("fields") or [])}


def ensure_price_sqm_field(cid: str, *, allow_create: bool = True) -> str:
    """Create the price-per-sqm Number field if missing. Returns the real slug."""
    fields = collection_fields(cid)
    for f in fields.values():
        if (f.get("displayName") or "").lower() == PRICE_SQM_DISPLAY.lower():
            return f["slug"]
        if (f.get("slug") or "").startswith(PRICE_SQM_FIELD_NAME):
            return f["slug"]
    if not allow_create:
        return PRICE_SQM_FIELD_NAME
    r = _with_retry(requests.post, f"{API_BASE}/collections/{cid}/fields",
                    headers=_headers(), timeout=30,
                    json={"type": "Number", "displayName": PRICE_SQM_DISPLAY,
                          "isRequired": False})
    if r.status_code in (200, 201):
        slug = r.json().get("slug") or PRICE_SQM_FIELD_NAME
        log.info(f"Created '{PRICE_SQM_DISPLAY}' field (slug={slug}).")
        return slug
    raise RuntimeError(
        f"Could not create price-per-sqm field: {r.status_code} {r.text[:200]}"
    )


def upload_image(site_id: str, path: Path, name: str, mime: str) -> str | None:
    """Upload an image file to Webflow assets; returns the hosted URL."""
    data = path.read_bytes()
    md5 = hashlib_md5(data)
    r = _with_retry(requests.post, f"{API_BASE}/sites/{site_id}/assets",
                    headers=_headers(), json={"fileName": name, "fileHash": md5},
                    timeout=30)
    if r.status_code not in (200, 201, 202):
        log.warning(f"asset announce failed {r.status_code}: {r.text[:120]}")
        return None
    asset = r.json()
    det = dict(asset.get("uploadDetails") or {})
    if det:
        form = {k: (None, v) for k, v in det.items()}
        form["file"] = (name, data, mime)
        up = requests.post(asset["uploadUrl"], files=form, timeout=120)
        if up.status_code not in (200, 201, 204):
            log.warning(f"asset S3 upload failed {up.status_code}")
            return None
    for _ in range(6):
        lr = requests.get(f"{API_BASE}/sites/{site_id}/assets", headers=_headers(False),
                          timeout=30)
        mine = next((a for a in lr.json().get("assets", []) if a.get("id") == asset["id"]),
                    None)
        if mine and (mine.get("cdnUrl") or mine.get("hostedUrl") or mine.get("assetUrl")):
            return mine.get("cdnUrl") or mine.get("hostedUrl") or mine.get("assetUrl")
        time.sleep(3)
    return asset.get("hostedUrl")


def image_upload_metadata(doc: dict, path: Path, slug: str) -> tuple[str, str]:
    """Return a safe filename and MIME type for the bytes actually uploaded.

    The crawler compresses source images to WebP while retaining the original
    Drive name, which may have no extension (or may still say .png). Webflow
    validates the filename extension, so it must match the local output file.
    """
    source_name = str(doc.get("drive_name") or "").strip()
    source_path = Path(source_name).name
    source_suffix = Path(source_path).suffix.lower()
    local_suffix = path.suffix.lower()
    suffix = local_suffix if local_suffix in IMAGE_EXTENSIONS else source_suffix
    if suffix not in IMAGE_EXTENSIONS:
        suffix = ".webp"

    stem = Path(source_path).stem if source_suffix in IMAGE_EXTENSIONS else source_path
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")
    stem = stem or f"{slug}-image"
    stem = stem[: max(1, 99 - len(suffix))]

    mime = mimetypes.types_map.get(suffix) or "image/webp"
    return f"{stem}{suffix}", mime


def image_documents(docs: list[dict]) -> list[dict]:
    return [
        doc for doc in docs
        if (doc.get("mime_type") or "").startswith("image")
        and doc.get("local_path")
        and Path(doc["local_path"]).exists()
        and catalog.is_marketing_image(doc)
    ]


def select_image_documents(images: list[dict], limit: int = 10, *,
                           preserve_order: bool = False) -> list[dict]:
    """Choose a caption-ranked set, or honor an approved pinned gallery order."""
    images = [doc for doc in images if catalog.is_marketing_image(doc)]
    if preserve_order:
        return images[:limit]
    return catalog.classifier.select_gallery_images(images, limit=limit)


_IMAGE_FIELD_NAMES = (
    "thumbnail-image", "square-image-1", "square-image-2", "square-image-3",
    "square-image-4", "square-image-5", "slider-images", "amenity-slider",
)


def _image_entries(value) -> list[dict]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [entry for item in value for entry in _image_entries(item)]
    return []


def construction_image_fields(current: dict, docs: list[dict]) -> set[str]:
    """Find existing Webflow image fields whose alt text came from construction docs."""
    captions = {
        (doc.get("caption") or "").strip().casefold()
        for doc in docs
        if (doc.get("fresh_tag") == "construction"
            and (doc.get("caption") or "").strip())
    }
    if not captions:
        return set()
    return {
        field
        for field in _IMAGE_FIELD_NAMES
        if any((image.get("alt") or "").strip().casefold() in captions
               for image in _image_entries(current.get(field)))
    }


def replace_construction_image_fields(current: dict, candidates: dict,
                                      stale_fields: set[str]) -> dict:
    """Replace whole image fields when a stale construction image is present."""
    changed = {}
    for field in _IMAGE_FIELD_NAMES:
        if field in candidates:
            value = candidates[field]
        elif field in stale_fields:
            value = None
        else:
            continue
        if current.get(field) != value:
            changed[field] = value
    return changed


def replace_all_image_fields(current: dict, candidates: dict) -> dict:
    """Replace the managed listing gallery as one curation, clearing old slots."""
    return {
        field: candidates.get(field)
        for field in _IMAGE_FIELD_NAMES
        if current.get(field) != candidates.get(field)
    }


def _image_fields_need_repair(current: dict, selected: list[dict]) -> bool:
    if not selected:
        return False
    required_squares = min(5, len(selected))
    if not current.get("thumbnail-image"):
        return True
    if any(not current.get(f"square-image-{i}")
           for i in range(1, required_squares + 1)):
        return True
    slider = current.get("slider-images")
    if not isinstance(slider, list) or len(slider) < min(10, len(selected)):
        return True
    return (any(doc.get("caption_category") == "amenity" for doc in selected)
            and not current.get("amenity-slider"))


def upload_image_fields(site_id: str, slug: str, dev_name: str,
                        selected: list[dict]) -> dict:
    """Upload selected images and return the complete listing image fields."""
    image_urls = []
    uploaded_docs = []
    failed_images = []
    for doc in selected:
        image_path = Path(doc["local_path"])
        asset_name, asset_mime = image_upload_metadata(doc, image_path, slug)
        url = upload_image(site_id, image_path, asset_name, asset_mime)
        if url:
            image = {"url": url, "alt": doc.get("caption") or dev_name}
            image_urls.append(image)
            uploaded_docs.append((doc, image))
        else:
            failed_images.append(doc.get("drive_name")
                                 or doc.get("drive_file_id") or "unknown")
    log.info(f"Uploaded {len(image_urls)} gallery images")
    if failed_images:
        raise RuntimeError(
            f"image upload failed for {len(failed_images)}/{len(selected)} files: "
            + ", ".join(failed_images[:5])
        )

    fields = {}
    if image_urls:
        # `slider-images` is a MultiImage field. Preserve the full reviewed
        # gallery order rather than silently dropping selected photos after
        # slot six; square cards still use the first five.
        fields["slider-images"] = image_urls
        fields["thumbnail-image"] = image_urls[0]
        for i, image in enumerate(image_urls[:5]):
            fields[f"square-image-{i+1}"] = image
        amenity_images = [image for doc, image in uploaded_docs
                          if doc.get("caption_category") == "amenity"]
        if amenity_images:
            fields["amenity-slider"] = amenity_images[:6]
    return fields


def merge_missing_image_fields(current: dict, candidates: dict) -> dict:
    """Fill missing image slots and expand a partial slider without overwriting good data."""
    changed = {}
    for key, value in candidates.items():
        existing = current.get(key)
        if key in {"slider-images", "amenity-slider"}:
            if (not isinstance(existing, list)
                    or len(existing) < len(value)):
                changed[key] = value
        elif not existing:
            changed[key] = value
    return changed


def hashlib_md5(b: bytes) -> str:
    import hashlib
    return hashlib.md5(b).hexdigest()


def delivery_sort_date(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%dT00:00:00.000Z")
    except ValueError:
        return None


def typology_rows(psqm_rows: list[dict]) -> list[dict]:
    """Build a small typology table from MCP price/sqm rows (no per-unit inventory).

    Returns list of {name, bedrooms, size_m2 (None), price_min_usd, price_max_usd,
    price_sqm_usd, currency}.
    """
    rows = []
    merged = price_sqm.merge_rows(psqm_rows)
    for r in ([merged] if merged else []):
        curcode = (r.get("currency") or "MXN").upper()
        for col, label in (("studio", "Studio"), ("price_1_bed", "1 Bed"),
                           ("price_2_bed", "2 Beds"), ("price_3_bed", "3 Beds"),
                           ("price_4_bed", "4 Beds"), ("penthouse", "Penthouse"),
                           ("villa", "Villa")):
            v = r.get(col)
            if v:
                rows.append({"name": label, "bedrooms": _bed_from_col(col),
                             "price_sqm": cur.convert(v, curcode, "USD"),
                             "currency": curcode})
    return rows


def _bed_from_col(col: str) -> int | None:
    m = re.match(r"price_(\d)_bed", col)
    return int(m.group(1)) if m else (0 if col == "studio" else None)


def generate_html_sections(dev: dict, structured: dict) -> dict:
    """Generate the rich HTML sections (intro, vision, amenities, summary)."""
    dev_name = dev.get("name") or dev.get("slug")
    ptype = dev.get("property_type") or "Condominium"
    description = structured.get("description") or ""
    amenities = structured.get("amenities") or []
    unit_types = structured.get("unit_types") or ""

    common = {
        "general_writing_guide": _writing_guide(),
        "strategic_positioning_statement": json.dumps(
            {"development": dev_name, "property_type": ptype,
             "location": dev.get("location") or "Riviera Maya, Mexico",
             "highlights": amenities or unit_types}),
        "development_name": dev_name,
        "property_type": ptype,
        "property_details_text": (
            "Verified structured facts (these override conflicting prose): "
            + canonical_listing_summary(dev, structured)
            + "\nSource-provided details: " + description
        ),
        "developer_details_json": (
            json.dumps({"name": developer.explicit_developer_name(dev)})
            if developer.explicit_developer_name(dev) else "null"
        ),
        "available_property_types_json": json.dumps([ptype]),
        "has_developer_financing": False,
        "key_selling_propositions": amenities or [unit_types],
        "formatted_amenities": ", ".join(amenities) or unit_types or "amenities",
        "visual_analysis_context": unit_types or description,
    }

    out = {}
    canonical_type = extract_info.normalize_listing_type(dev.get("status"))
    listing_type = (
        canonical_type
        if canonical_type in {"Resale", "Presale", "Rental"}
        else extract_info.normalize_listing_type(structured.get("listing_type"))
        or canonical_type
    )
    if listing_type in {"Resale", "Presale"}:
        # Sale-type introductions stay deterministic and evidence-based. The
        # former generic investor prompt invented occupancy, tenant-retention,
        # appreciation, and market-value conclusions from amenities alone.
        out["introduction_html"] = brochure_html.format_overview_html(
            source_grounded_listing_introduction(
                dev, structured, listing_type=listing_type,
            ),
        )
    else:
        try:
            raw = _llm(prompts.prompt_section_introduction.format(**common), 1024)
            out["introduction_html"] = _wrap_html(raw, "Introduction")
        except Exception as e:
            log.warning(f"intro gen failed: {e}")
    try:
        raw = _llm(prompts.prompt_section_vision_from_arguments_html.format(**common), 2048)
        out["vision_and_concept_html"] = brochure_html.format_amenities_html(
            _wrap_html(raw, "Vision and Concept"),
            title="Vision & Land", kicker="Vision",
        )
    except Exception as e:
        log.warning(f"vision gen failed: {e}")
    try:
        raw = _llm(prompts.prompt_section_amenities_categorized.format(**common), 2048,
                   json_mode=True)
        data = json.loads(raw) if raw else {}
        out["wellness_and_recreation_html"] = brochure_html.format_amenities_html(
            _wrap_html(data.get("wellness_and_recreation_html", ""), "Wellness"),
            title="Wellness & Recreation",
        )
        out["services_and_comfort_html"] = brochure_html.format_amenities_html(
            _wrap_html(data.get("services_and_comfort_html", ""), "Services"),
            title="Services & Comfort",
        )
        out["social_and_entertainment_html"] = brochure_html.format_amenities_html(
            _wrap_html(data.get("social_and_entertainment_html", ""), "Social"),
            title="Social & Entertainment",
        )
    except Exception as e:
        log.warning(f"amenities gen failed: {e}")

    out["investment_summary_html"] = _wrap_html(description, "Overview")
    return out


_OVERVIEW_ALLOWED_TAGS = {"h2", "h3", "h4", "p", "ul", "ol", "li", "strong", "em", "br"}
_OVERVIEW_FORBIDDEN = re.compile(
    r"(?i)\b(?:investment|investor|roi|yield|appreciat\w*|rental|"
    r"occupancy|market|buyer|demand|price|pricing|growth|"
    r"luxury|exclusive|beautiful|serene|perfect|ideal|prime|sought[- ]after|unique|"
    r"the source|evidence|documents?|pdf)\b"
)
_OVERVIEW_BAD_SENTENCE = (
    re.compile(r"(?i)\bdesign language\b"),
    re.compile(r"(?i)\bconsistent with the surrounding environment\b"),
    re.compile(r"(?i)\bonly verified amenity\b"),
    re.compile(r"(?i)\b(?:the source|per the listing source|evidence|documents?|pdf)\b"),
    re.compile(r"(?i)\bcomprises? \d+ units total\b"),
    re.compile(r"(?i)\b(?:suited for|perfect for|ideal for|great for)\b"),
)


def _overview_square_feet(source_text: str) -> str | None:
    match = re.search(
        r"(?i)(\d[\d,]*)[ \t]*(?:sq\.?[ \t]*ft\.?|ft²|square[ \t]+feet)\b",
        source_text or "",
    )
    return match.group(1).replace(",", "") if match else None


def _overview_hoa(structured: dict) -> str | None:
    for cost in structured.get("operating_costs") or []:
        if not isinstance(cost, dict):
            continue
        if str(cost.get("type") or "").casefold() not in {
            "hoa", "hoa_fee", "maintenance", "maintenance_fee",
        }:
            continue
        amount = cost.get("amount")
        if amount in (None, ""):
            continue
        try:
            numeric = float(amount)
            amount_text = (
                f"{numeric:,.0f}" if numeric.is_integer() else f"{numeric:,.2f}"
            )
        except (TypeError, ValueError):
            amount_text = str(amount)
        currency = str(cost.get("currency") or "").upper()
        period = str(cost.get("period") or "").casefold()
        period_text = (
            " per month" if period in {"month", "monthly", "mes", "mensual"}
            else f" per {period}" if period else ""
        )
        return f"{currency} {amount_text}{period_text}".strip()
    return None


def _overview_unit_id(source_text: str) -> str | None:
    match = re.search(
        r"(?im)^\s*(?:unit\s+for\s+sale|unidad\s+en\s+venta)\s*:\s*"
        r"([a-z0-9-]+)", source_text or "",
    )
    return match.group(1).upper() if match else None


def _overview_development_name(dev: dict, structured: dict, source_text: str) -> str:
    for value in (structured.get("description"), source_text):
        match = re.search(
            r"(?i)\b([A-Z][A-Za-z0-9'’&.\-]*(?:\s+[A-Z][A-Za-z0-9'’&.\-]*){0,4})"
            r"\s+is\s+an?\s+\d+-unit",
            str(value or ""),
        )
        if match:
            return match.group(1).strip()
    name = str(dev.get("name") or "").strip()
    # "AAK G01" names the unit, not the development; do not repeat it as both.
    return re.sub(r"\s+[A-Z]?\d+[A-Z]?$", "", name).strip() or "Property"


def _overview_fact_rows(dev: dict, structured: dict, source_text: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    unit_id = _overview_unit_id(source_text)
    if unit_id:
        rows.append(("Unit identifier", unit_id))
    if re.search(r"(?i)\bground[- ]floor\b|\bplanta baja\b", source_text or ""):
        rows.append(("Floor", "Ground floor"))

    bedrooms = structured.get("bedrooms_max") or structured.get("bedrooms_min")
    if bedrooms is not None:
        try:
            value = int(bedrooms)
            rows.append(("Bedrooms", str(value)))
        except (TypeError, ValueError):
            pass
    bathrooms = structured.get("bathrooms")
    if bathrooms in (None, ""):
        bathrooms = structured.get("bathrooms_max") or structured.get("bathrooms_min")
    if bathrooms is not None:
        try:
            value = float(bathrooms)
            rows.append(("Bathrooms", str(int(value)) if value.is_integer() else f"{value:g}"))
        except (TypeError, ValueError):
            pass

    area = structured.get("size_m2_max") or structured.get("size_m2_min")
    if area is not None:
        try:
            numeric = float(area)
            area_text = f"{numeric:g} m²"
            square_feet = _overview_square_feet(source_text)
            if square_feet:
                area_text += f" ({square_feet} sq ft)"
            rows.append(("Interior area", area_text))
        except (TypeError, ValueError):
            pass

    if re.search(
        r"(?i)fully\s+furnished\s*(?:and|&)\s*equipped|"
        r"totalmente\s+amueblado\s+y\s+equipado", source_text or "",
    ):
        rows.append(("Furnishing", "Fully furnished and equipped"))
    elif "furnished" in {
        str(item).casefold() for item in (structured.get("amenities") or [])
    }:
        rows.append(("Furnishing", "Furnished"))

    delivery_parts = []
    if re.search(r"(?i)turnkey|turn\s*key|llave en mano", source_text or ""):
        delivery_parts.append("Turnkey ready")
    if str(dev.get("delivery") or "").strip().casefold() in {
        "inmediata", "immediate", "immediate delivery", "ready",
    }:
        delivery_parts.append("immediate delivery")
    if delivery_parts:
        rows.append(("Delivery", "; ".join(delivery_parts)))

    total_units = structured.get("total_units")
    if total_units is None:
        match = re.search(
            r"(?im)^\s*total\s+units\s+in\s+project\s*:\s*(\d+)\b", source_text or "",
        )
        total_units = int(match.group(1)) if match else None
    if total_units is not None:
        rows.append(("Development size", f"{int(total_units)} units"))

    hoa = _overview_hoa(structured)
    if hoa:
        rows.append(("HOA", hoa))
    return rows


def _overview_location_text(dev: dict, locality: str) -> str:
    location = ", ".join(str(value).strip() for value in (
        dev.get("zone"), dev.get("location"),
    ) if value)
    return " ".join(part for part in (location + "." if location else "", locality) if part)


def _sanitize_overview_html(value: str) -> str:
    value = str(value or "").strip()
    value = value.replace("```html", "").replace("```", "").strip()
    value = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", value)

    def replace_tag(match):
        closing, tag = match.group(1), match.group(2).lower()
        if tag not in _OVERVIEW_ALLOWED_TAGS:
            return ""
        if tag == "br":
            return "<br>"
        return f"</{tag}>" if closing else f"<{tag}>"

    return re.sub(
        r"(?is)<\s*(/?)\s*([a-z0-9]+)(?:\s[^>]*)?\s*/?>", replace_tag, value,
    ).strip()


def _clean_overview_paragraphs(value: str) -> str:
    def clean(match):
        sentences = re.split(r"(?<=[.!?])\s+", match.group(2))
        kept = [
            sentence for sentence in sentences
            if sentence.strip() and not any(
                pattern.search(sentence) for pattern in _OVERVIEW_BAD_SENTENCE
            )
        ]
        return match.group(1) + " ".join(kept) + match.group(3)

    value = re.sub(r"(?is)(<p\b[^>]*>)(.*?)(</p>)", clean, value)
    return re.sub(r"(?is)<p>\s*</p>", "", value)


def _overview_text(value: str) -> str:
    return " ".join(
        html.unescape(re.sub(r"(?is)<[^>]+>", " ", value or "")).split()
    )


def _overview_facts_html(rows: list[tuple[str, str]]) -> str:
    items = "".join(
        f"<li><strong>{html.escape(label)}:</strong> {html.escape(value)}</li>"
        for label, value in rows
    )
    return f"<h3>Property facts</h3><ul>{items}</ul>"


def llm_property_overview(dev: dict, structured: dict, *, listing_type: str,
                          source_text: str, locality: str) -> str | None:
    """Write detailed, source-grounded Overview copy; return None on any doubt."""
    rows = _overview_fact_rows(dev, structured, source_text)
    if len(rows) < 3:
        return None
    source_excerpt = str(source_text or "")[:7000]
    # Spanish duplicates add no new facts and tend to make the writer repeat itself.
    source_excerpt = source_excerpt.split("Estado:")[0]
    if not source_excerpt.strip():
        return None

    development = _overview_development_name(dev, structured, source_text)
    unit_id = _overview_unit_id(source_text) or str(dev.get("name") or "the unit")
    unit_label = unit_id or str(dev.get("name") or "The unit")
    hoa = _overview_hoa(structured)
    amenities = verified_overview_amenities(dev, structured, source_text=source_text)
    evidence = {
        "unit": unit_id,
        "development": development,
        "listing_type": listing_type,
        "property_type": dev.get("property_type"),
        "location": ", ".join(str(value).strip() for value in (
            dev.get("zone"), dev.get("location"),
        ) if value),
        "facts": [{"label": label, "value": value} for label, value in rows],
        "verified_amenities": amenities,
        "hoa": hoa,
        "locality_context": locality,
    }
    prompt = f"""You are a senior real-estate editor writing the Overview section of a property listing page. The reader wants a complete, specific, objective picture of the property. Do not pad, repeat, or add sales language.

EVIDENCE (authoritative facts):
{json.dumps(evidence, ensure_ascii=False, indent=2)}

SOURCE EXCERPTS (public listing documents; use only facts stated here):
{source_excerpt}

TASK
Write 400-550 words of HTML with this structure:
<h2>{unit_label} at {development}</h2>
<p>One opening paragraph: unit identity, development, configuration, interior size, floor, furnishing, delivery status, and development scale. Do not describe the neighborhood or zoning here.</p>
<h3>Unit and layout</h3>
<p>Ground-floor access, indoor-outdoor connection, interior configuration, and turnkey condition. Include the source's specific descriptions of the living space and natural aesthetic.</p>
<h3>Development and amenities</h3>
<p>30-unit development, jungle setting, scale, and verified amenities. State the HOA fee. If the only verified amenity is furnishing, write exactly "No shared amenities are documented for the development." Do not invent amenities.</p>
<h3>Property facts</h3>
<ul>One bullet per verified fact from EVIDENCE.facts.</ul>
<h3>Location</h3>
<p>Region 15 zoning and neighborhood context, then beach and town proximity.</p>

WRITING RULES
- Use only facts in the evidence or source excerpts. Omit anything not supported.
- Descriptive words used by the source (for example "boutique" or "jungle setting") may appear once. Do not add new hype adjectives.
- Use the unit identifier exactly as "{unit_id}" (never G01 style).
- Do not describe Region 15 or the neighborhood in the opening paragraph or Unit section; put all location detail only in the Location section.
- Do not repeat a sentence or fact across prose sections. The Property facts list may summarize hard numbers already stated.
- Use "immediate delivery" or "ready for immediate use", never "immediate occupancy" or "immediate availability".
- Do not infer lifestyle benefits. Never write "suited for", "perfect for", "ideal for", or "great for".
- Do not mention list price, price reductions, price per square meter, or pricing commentary. Price is displayed separately.
- Do not mention investment, investor, ROI, yield, appreciation, rental income, rental demand, occupancy, market, buyer-fit, resale/presale opportunity, or growth.
- Never write "the source", "evidence", "documents", "PDF", or a document filename.
- Every sentence must add a specific fact. No filler.
- HTML only: h2, h3, p, ul, li, strong, em, br. No markdown, styles, or links.
- Return only the HTML.
"""
    raw = _llm(prompt, max_tokens=1800)
    if not raw:
        return None
    value = _sanitize_overview_html(raw)
    value = re.sub(r"\bG0+1\b", "G1", value)
    value = re.sub(
        r"(?i)\bimmediate (?:availability|occupancy)\b",
        "immediate delivery", value,
    )
    value = _clean_overview_paragraphs(value)
    text = _overview_text(value)
    if len(re.findall(r"[A-Za-zÁÉÍÓÚáéíóúÑñ0-9]+", text)) < 120:
        return None
    if not re.search(r"(?is)<h2\b", value):
        return None
    if len(re.findall(r"(?is)<h3\b", value)) < 2:
        return None
    if _OVERVIEW_FORBIDDEN.search(text):
        return None
    if re.search(r"(?i)\b(?:suited for|perfect for|ideal for|great for)\b", text):
        return None

    facts_html = _overview_facts_html(rows)
    facts_pattern = re.compile(
        r"(?is)<h3[^>]*>\s*Property facts\s*</h3>\s*<ul\b[^>]*>.*?</ul>"
    )
    if facts_pattern.search(value):
        value = facts_pattern.sub(facts_html, value, count=1)
    else:
        value += facts_html

    location_text = _overview_location_text(dev, locality)
    if location_text and not re.search(
        r"(?is)<h3[^>]*>\s*Location\s*</h3>", value,
    ):
        value += f"<h3>Location</h3><p>{html.escape(location_text)}</p>"
    return value.strip()


def source_grounded_listing_introduction(dev: dict, structured: dict, *,
                                         listing_type: str) -> str:
    """Prefer a source-grounded LLM overview; fall back to deterministic copy."""
    source_text = overview_source_text(dev)
    locality = descriptive_locality_context(dev)
    generated = llm_property_overview(
        dev, structured or {}, listing_type=listing_type,
        source_text=source_text, locality=locality,
    )
    if generated:
        return generated
    return _deterministic_property_overview(
        dev, structured, listing_type=listing_type,
        source_text=source_text, locality=locality,
    )


def _deterministic_property_overview(dev: dict, structured: dict, *,
                                     listing_type: str,
                                     source_text: str | None = None,
                                     locality: str | None = None) -> str:
    """Fallback overview built only from structured facts and extracted text."""
    h = html.escape
    description = str((structured or {}).get("description") or "").strip()
    if not description:
        description = canonical_listing_summary(dev, structured or {})
    description = property_overview_description(description)
    if not description:
        description = canonical_listing_summary(dev, structured or {})
    description_lower = description.casefold()
    if source_text is None:
        source_text = overview_source_text(dev)
    if locality is None:
        locality = descriptive_locality_context(dev)
    details = []

    unit_match = re.search(
        r"(?im)^\s*(?:unit\s+for\s+sale|unidad\s+en\s+venta)\s*:\s*"
        r"([a-z0-9-]+)", source_text,
    )
    unit_id = unit_match.group(1).upper() if unit_match else None
    if unit_id and unit_id.casefold() not in description_lower:
        details.append(f"Unit identifier: {unit_id}.")

    floor_is_ground = bool(re.search(r"(?i)\bground[- ]floor\b|\bplanta baja\b", source_text))
    if floor_is_ground and not re.search(r"(?i)\bground[- ]floor\b|\bplanta baja\b", description):
        details.append("Floor: ground floor.")

    square_feet = re.search(
        r"(?im)^\s*square\s+feet\s*:\s*([\d,]+)\s*(?:sq\.?\s*ft\.?|ft²)",
        source_text,
    )
    if square_feet:
        value = square_feet.group(1).replace(",", "")
        metric_area = re.search(
            r"(?i)(\d[\d,]*(?:\.\d+)?)\s*(?:m²|m2|sqm|square\s+met(?:er|re)s?)",
            description,
        )
        if metric_area and value not in description:
            end = metric_area.end()
            description = f"{description[:end]} ({value} sq ft){description[end:]}"
        elif not metric_area and value not in description:
            details.append(f"Area: {value} sq ft.")

    unit_count = structured.get("total_units")
    if unit_count is None:
        unit_count_match = re.search(
            r"(?im)^\s*total\s+units\s+in\s+project\s*:\s*(\d+)\b", source_text,
        )
        unit_count = int(unit_count_match.group(1)) if unit_count_match else None
    if unit_count is not None and str(unit_count) not in description:
        details.append(f"Development size: {int(unit_count)} units.")

    equipped = bool(re.search(
        r"(?i)fully\s+furnished\s*(?:and|&)\s*equipped|"
        r"totalmente\s+amueblado\s+y\s+equipado", source_text,
    ))
    if equipped and not re.search(r"(?i)\bequipped\b|\nequipado\b", description):
        furnished_turnkey = re.compile(
            r"(?i)\bfully\s+furnished\s+(?:and|,)\s+turnkey\s+ready\b"
        )
        if furnished_turnkey.search(description):
            description = furnished_turnkey.sub(
                "fully furnished, equipped, and turnkey ready", description, count=1,
            )
        elif re.search(r"(?i)\bfully\s+furnished\b", description):
            description = re.sub(
                r"(?i)\bfully\s+furnished\b", "fully furnished and equipped",
                description, count=1,
            )
        else:
            details.append("Furnishing: fully furnished and equipped.")

    indoor_outdoor = bool(re.search(r"(?i)indoor\s*[-–]\s*outdoor", source_text))
    if indoor_outdoor and not re.search(r"(?i)indoor\s*[-–]\s*outdoor", description):
        details.append(
            "The layout is described as providing easy access and an indoor–outdoor connection."
        )

    source_text_flat = " ".join(source_text.split())
    proximity = any(
        re.search(r"(?i)\bminutes?\b", sentence)
        and re.search(r"(?i)\b(?:beach|playa)\b", sentence)
        and re.search(r"(?i)\b(?:town|centro|pueblo)\b", sentence)
        for sentence in re.split(r"[.]+", source_text_flat)
    )
    if proximity and not re.search(r"(?i)minutes? from (?:the )?beach", description):
        details.append("The beach and town are described as minutes away.")
    if (
        re.search(r"(?i)immediate\s+use|uso\s+inmediato", source_text)
        and not re.search(
            r"(?i)immediate\s+use|uso\s+inmediato|turnkey|ready\s+for\s+use",
            description,
        )
    ):
        details.append("Ready for immediate use.")

    description_lower = description.casefold()
    verified_amenities = verified_overview_amenities(
        dev, structured or {}, source_text=source_text,
    )
    described_amenities = [
        amenity for amenity in verified_amenities
        if not any(
            str(synonym).casefold() in description_lower
            for synonym in normalize.AMENITY_SYNONYMS.get(amenity, [amenity])
        )
    ]
    if described_amenities:
        details.append(
            "Additional source-verified amenities: "
            + ", ".join(str(item).replace("_", " ") for item in described_amenities) + "."
        )

    paragraphs = [f"<h3>{h(str(dev.get('name') or 'Property'))} Overview</h3>",
                  f"<p>{h(description)}</p>"]
    if details:
        paragraphs.append(
            "<h4>Documented unit and development details</h4><ul>"
            + "".join(f"<li>{h(detail)}</li>" for detail in details)
            + "</ul>"
        )
    location = ", ".join(str(value).strip() for value in (
        dev.get("zone"), dev.get("location"),
    ) if value)
    location_details = []
    if location and location.casefold() not in description_lower:
        location_details.append(location + ".")
    if locality:
        location_details.append(locality)
    if location_details:
        paragraphs.append(
            "<h4>Location</h4><p>" + h(" ".join(location_details)) + "</p>"
        )
    return "".join(paragraphs)


def property_overview_description(value: str) -> str:
    """Keep property prose while removing market/investment and sales claims."""
    excluded = re.compile(
        r"(?i)\b(?:investment|investor|ROI|yield|appreciat\w*|market|price|"
        r"pricing|rental|rent|occupancy|demand|return|buyer|sale opportunity)\b"
    )
    status_phrases = re.compile(r"(?i)\b(?:for sale|resale|pre[- ]?sale|presale)\b")
    sentences = [
        " ".join(sentence.split()).strip()
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", str(value or ""))
    ]
    kept = [
        status_phrases.sub("", sentence).strip()
        for sentence in sentences
        if sentence and not excluded.search(sentence)
    ]
    description = " ".join(" ".join(sentence.split()) for sentence in kept if sentence).strip()
    description = re.sub(
        r"(?i)\b(?:boutique|exclusive|stylish|beautifully\s+designed|beautiful|luxury)\b",
        "", description,
    )
    return " ".join(description.split())


def overview_source_text(dev: dict) -> str:
    """Read only public, listing-specific documents used to substantiate overview facts."""
    source_parts = []
    slug = str(dev.get("slug") or "")
    for document in db.get_documents(slug):
        if not document.get("publicly_shareable", 1) or document.get("relevance") == "mismatch":
            continue
        if catalog.effective_document_type(slug, document) not in {
            "brochure", "price_list", "availability_map", "technical_specs", "master_plan",
        }:
            continue
        text_path = document.get("text_path")
        if not text_path or not Path(text_path).is_file():
            continue
        try:
            source_parts.append(extract_info.public_document_text(
                Path(text_path).read_text(encoding="utf-8", errors="ignore"),
            ))
        except OSError:
            continue
    return "\n".join(source_parts)


def verified_overview_amenities(dev: dict, structured: dict,
                                source_text: str | None = None) -> list[str]:
    """Keep only amenities supported by this listing's shareable source text."""
    if source_text is None:
        source_text = overview_source_text(dev)
    if not source_text:
        return []
    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenities = [item.strip() for item in amenities.split(",") if item.strip()]
    return extract_info.verify_amenities(amenities, source_text)


def descriptive_locality_context(dev: dict) -> str:
    """Use short, neutral neighborhood facts, not investment analysis."""
    city = str(dev.get("location") or "").strip()
    zone = str(dev.get("zone") or "").strip()
    if not city:
        return ""
    city_slug = re.sub(r"[^a-z0-9]+", "-", city.casefold()).strip("-")
    research_path = Path(os.getenv("REAI_ROOT") or "/REAIupdate") / "data" / f"{city_slug}_city_research.json"
    try:
        research = json.loads(research_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if str(research.get("city_name") or "").casefold() != city.casefold():
        return ""

    neighborhoods = research.get("neighborhood_analysis") or {}
    neighborhood = next(
        (str(text).strip() for name, text in neighborhoods.items()
         if zone and str(name).casefold() == zone.casefold() and str(text).strip()),
        "",
    )
    if not neighborhood:
        return ""

    investment_terms = re.compile(
        r"(?i)\b(?:market|prices?|pricing|investment|investor|rental|rent|"
        r"yield|ROI|return|appreciat\w*|demand|occupancy|tourism|population|"
        r"entry point|affordable|hotspot|luxury|scarce|scarcity|supply|"
        r"buyer|resale|presale|premium|outperform|growth)\b"
    )
    locality_terms = re.compile(
        r"(?i)\b(?:residential|zone|zoning|infrastructure|services|"
        r"jungle|density|built out|street|corridor)\b"
    )
    safe_sentences = []
    for sentence in re.split(r"(?<=[.!?])\s+", neighborhood):
        sentence = " ".join(sentence.split()).strip(" .")
        sentence = re.sub(
            r"(?i)^(?:however|nevertheless|but)[,;:]?\s+", "", sentence,
        )
        if sentence:
            sentence = sentence[0].upper() + sentence[1:]
        if not sentence or len(sentence) > 260:
            continue
        if investment_terms.search(sentence) or not locality_terms.search(sentence):
            continue
        safe_sentences.append(sentence)
        if len(safe_sentences) >= 2:
            break
    return ". ".join(safe_sentences) + ("." if safe_sentences else "")


def _writing_guide() -> str:
    return ("Write concise, factual, investor-focused copy for a Riviera Maya "
            "real-estate development. No hype, no repetition, no invented "
            "specifics. 2-4 short paragraphs or bullet lists.")


def _is_description_fallback(value: str | None, description: str | None) -> bool:
    """Identify the old plain-description HTML fallback without fuzzy matching."""
    if not value or not description:
        return False
    value_text = re.sub(r"<[^>]*>", " ", unescape_html_entities(str(value)))
    description_text = unescape_html_entities(str(description))
    return " ".join(value_text.split()) == " ".join(description_text.split())


def _wrap_html(content: str | None, label: str) -> str:
    content = (content or "").strip()
    if not content or content.lower() in ("n/a", "none", "null"):
        return f"<p>Information for {label} is currently being updated.</p>"
    return normalize_markdown_bold(content)


def _format_measure_range(minimum, maximum=None) -> str | None:
    """Format a structured numeric range without adding unit assumptions."""
    def number(value):
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        if numeric < 0:
            return None
        return str(int(numeric)) if numeric.is_integer() else f"{numeric:g}"

    low, high = number(minimum), number(maximum)
    if low is None:
        low = high
    if high is None:
        high = low
    if low is None:
        return None
    return low if low == high else f"{low}–{high}"


def listing_size_range(structured: dict, psqm_rows: list[dict]) -> dict:
    """Prefer explicit catalog dimensions over typology rows for the listing."""
    structured = structured or {}
    low = structured.get("size_m2_min")
    high = structured.get("size_m2_max")
    if low is not None or high is not None:
        if low is None:
            low = high
        if high is None:
            high = low
        return {"min": low, "max": high}
    return price_sqm.latest_size_range(psqm_rows)


def listing_bedroom_range(structured: dict, psqm_rows: list[dict]) -> dict:
    """Use typed bedroom facts first; only derive a range when they are absent."""
    structured = structured or {}
    low, high = structured.get("bedrooms_min"), structured.get("bedrooms_max")
    if low is not None or high is not None:
        if low is None:
            low = high
        if high is None:
            high = low
        try:
            return {"min": int(low), "max": int(high)}
        except (TypeError, ValueError):
            pass
    values = _structured_bedroom_values(structured)
    if values:
        return {"min": min(values), "max": max(values)}
    values = _distinct_bedrooms(psqm_rows)
    return {"min": min(values), "max": max(values)} if values else {"min": None, "max": None}


def canonical_listing_summary(dev: dict, structured: dict) -> str:
    """Create SEO/schema copy from typed facts, never stale prose measurements."""
    structured = structured or {}
    name = str(dev.get("name") or dev.get("slug") or "Property").strip()
    location = str(dev.get("location") or dev.get("zone") or "").strip()
    property_type = str(dev.get("property_type") or "property").strip().lower()
    bed_range = listing_bedroom_range(structured, [])
    beds = _format_measure_range(bed_range.get("min"), bed_range.get("max"))
    bathrooms = _format_measure_range(structured.get("bathrooms"))
    built = _format_measure_range(
        structured.get("size_m2_min"), structured.get("size_m2_max"),
    )
    lot = _format_measure_range(
        structured.get("lot_area_m2_min"), structured.get("lot_area_m2_max"),
    )
    opening = [name]
    if beds:
        opening.append(f"{beds}-bedroom")
    if bathrooms:
        opening.append(f"{bathrooms}-bath")
    opening.append(property_type)
    if location:
        opening.extend(("in", location))
    facts = []
    if built:
        facts.append(f"{built} m² built area")
    if lot:
        facts.append(f"{lot} m² lot")
    if facts:
        return f"{' '.join(opening)}; " + " on ".join(facts) + "."
    return " ".join(opening) + "."


def listing_seo_title(dev: dict, structured: dict) -> str:
    """Generate a concise title using the same canonical bedroom facts."""
    name = str(dev.get("name") or dev.get("slug") or "Property").strip()
    location = str(dev.get("location") or "the Riviera Maya").strip()
    property_type = str(dev.get("property_type") or "Property").strip()
    bedroom_range = listing_bedroom_range(structured or {}, [])
    beds = _format_measure_range(bedroom_range.get("min"), bedroom_range.get("max"))
    bed_label = f"{beds}-Bed " if beds else ""
    title = f"{name}: {bed_label}{property_type} in {location}"
    if len(title) <= 60:
        return title
    short_name = name
    if property_type and short_name.casefold().endswith(property_type.casefold()):
        short_name = short_name[:-len(property_type)].rstrip(" -:|")
    suffix = f"{bed_label}{property_type} in {location}".strip()
    available_name = max(1, 60 - len(suffix) - 2)
    short_name = short_name[:available_name].rstrip(" -:|")
    return f"{short_name}: {suffix}"[:60].rstrip(" :,-")


def listing_meta_description(dev: dict, structured: dict, *, max_chars: int = 155) -> str:
    """Return an SEO description grounded in typed facts and within the limit."""
    summary = canonical_listing_summary(dev, structured)
    if len(summary) <= max_chars:
        return summary
    parts = []
    value = str(dev.get("name") or dev.get("slug") or "Property").strip()
    location = str(dev.get("location") or "").strip()
    beds = listing_bedroom_range(structured or {}, [])
    bed_label = _format_measure_range(beds.get("min"), beds.get("max"))
    if bed_label:
        value += f": {bed_label}-bedroom"
    if structured.get("bathrooms") is not None:
        value += f", {_format_measure_range(structured['bathrooms'])}-bath"
    value += f" {str(dev.get('property_type') or 'property').lower()}"
    if location:
        value += f" in {location}"
    parts.append(value)
    built = _format_measure_range(
        structured.get("size_m2_min"), structured.get("size_m2_max"),
    )
    lot = _format_measure_range(
        structured.get("lot_area_m2_min"), structured.get("lot_area_m2_max"),
    )
    if built:
        parts.append(f"{built} m² built")
    if lot:
        parts.append(f"{lot} m² lot")
    # Add the highest-priority complete facts first; never cut a measurement.
    result = parts[0]
    for part in parts[1:]:
        candidate = result + "; " + part
        if len(candidate) <= max_chars:
            result = candidate
    return result[:max_chars].rstrip(" ;,.") + ("." if result else "")


def build_json_ld(dev: dict, structured: dict, psqm_rows: list[dict],
                  price_min_usd: float | None, price_max_usd: float | None,
                  amenities: list[str]) -> dict:
    dev_name = dev.get("name") or dev.get("slug")
    jd = {
        "@context": "https://schema.org",
        "@type": ["ApartmentComplex", "Product"],
        "name": dev_name,
        "description": canonical_listing_summary(dev, structured),
    }
    properties = []
    for label, minimum_key, maximum_key in (
        ("Built area", "size_m2_min", "size_m2_max"),
        ("Lot area", "lot_area_m2_min", "lot_area_m2_max"),
    ):
        value = _format_measure_range(
            structured.get(minimum_key), structured.get(maximum_key),
        )
        if value:
            properties.append({
                "@type": "PropertyValue", "name": label,
                "value": value, "unitText": "m²",
            })
    bedroom_range = listing_bedroom_range(structured, psqm_rows)
    bedroom_value = _format_measure_range(bedroom_range.get("min"), bedroom_range.get("max"))
    if bedroom_value:
        properties.append({"@type": "PropertyValue", "name": "Bedrooms", "value": bedroom_value})
    bathroom_value = _format_measure_range(structured.get("bathrooms"))
    if bathroom_value:
        properties.append({"@type": "PropertyValue", "name": "Bathrooms", "value": bathroom_value})
    if properties:
        jd["additionalProperty"] = properties
    if amenities:
        jd["amenityFeature"] = [{"@type": "LocationFeatureSpecification", "name": a}
                                for a in amenities]
    if price_min_usd:
        jd["offers"] = {"@type": "AggregateOffer",
                        "priceCurrency": "USD",
                        "lowPrice": str(round(price_min_usd)),
                        "highPrice": str(round(price_max_usd or price_min_usd)),
                        "offerCount": str(len(typology_rows(psqm_rows)) or 1)}
    return jd


def build_core_listing_fields(dev: dict, structured: dict,
                              psqm_rows: list[dict],
                              *, psqm_slug: str | None = None,
                              source_documents: list[dict] | None = None,
                              clear_missing: bool = False) -> dict:
    """Build deterministic fields that must be repaired on existing listings."""
    structured = structured or {}
    fields = {}

    if dev.get("zone"):
        fields["region"] = dev["zone"]
    developer_name = developer.explicit_developer_name(dev)
    if developer_name:
        fields["developer"] = developer_name

    price_range = structured.get("price_range") or dev.get("price_range")
    parsed = normalize.parse_price_range(price_range) if price_range else {}
    source_currency = (structured.get("currency") or parsed.get("currency") or "MXN").upper()
    price_min_usd = price_max_usd = None
    if parsed.get("min") is not None:
        price_min_usd = cur.convert(parsed["min"], source_currency, "USD")
        price_max_usd = cur.convert(parsed.get("max") or parsed["min"], source_currency, "USD")
    if price_min_usd is not None:
        fields["default-price-min"] = round(price_min_usd)
        fields["default-price-max"] = round(price_max_usd or price_min_usd)
    elif clear_missing:
        fields["default-price-min"] = None
        fields["default-price-max"] = None

    psqm_usd = _first_psqm_usd(psqm_rows)
    if psqm_slug and psqm_usd is not None:
        fields[psqm_slug] = round(psqm_usd, 2)
    elif clear_missing:
        fields["price-per-sqm-2"] = None

    size_range = listing_size_range(structured, psqm_rows)
    if size_range["min"] is not None:
        fields["size-m2-min-2"] = size_range["min"]
        fields["size-m2-max-2"] = size_range["max"]
    elif clear_missing:
        fields["size-m2-min-2"] = None
        fields["size-m2-max-2"] = None

    bedroom_range = listing_bedroom_range(structured, psqm_rows)
    if bedroom_range["min"] is not None:
        fields["bedrooms-min"] = bedroom_range["min"]
        fields["bedrooms-max"] = bedroom_range["max"]
    elif clear_missing:
        fields["bedrooms-min"] = None
        fields["bedrooms-max"] = None

    amenities = structured.get("amenities") or []
    if isinstance(amenities, str):
        amenity_text = amenities
    else:
        amenity_text = ", ".join(str(item) for item in amenities)
    if amenity_text:
        fields["amenities-search-field"] = amenity_text
    elif clear_missing:
        fields["amenities-search-field"] = None

    raw_delivery = dev.get("delivery")
    if raw_delivery:
        fields["delivery"] = ws.normalize_delivery_date(raw_delivery)
        _iso, status = normalize.parse_delivery(raw_delivery)
        fields["delivery-status-text"] = {
            "ready": "Ready", "under_construction": "Under Construction",
            "pre_sale": "Pre-Sale",
        }.get(dev.get("delivery_status") or status,
             dev.get("delivery_status") or "")
        if _iso:
            fields["delivery-sort-date"] = f"{_iso}T00:00:00.000Z"

    if dev.get("gmaps_lat") is not None and dev.get("gmaps_lng") is not None:
        fields["latitude"] = str(dev["gmaps_lat"])
        fields["longitude"] = str(dev["gmaps_lng"])

    if source_documents is None:
        price_doc = catalog.freshest_document(dev["slug"], "price_list")
        brochure = catalog.freshest_document(dev["slug"], "brochure")
    else:
        price_doc = next(
            (doc for doc in source_documents
             if (doc.get("doc_type") or doc.get("type")) == "price_list"),
            None,
        )
        brochure = next(
            (doc for doc in source_documents
             if (doc.get("doc_type") or doc.get("type")) == "brochure"),
            None,
        )
    if price_doc:
        fields["price-list-url"] = (
            f"https://static.casamigo.net/MCP/{dev['slug']}/doc/price-list"
        )
    if brochure:
        brochure_url = brochure.get("public_url") or brochure.get("url")
        if brochure_url:
            fields["brochure"] = brochure_url

    fields["seo-title-2"] = listing_seo_title(dev, structured)
    fields["meta-description-2"] = listing_meta_description(dev, structured)
    fields["json-ld-data-9"] = json.dumps(build_json_ld(
        dev, structured, psqm_rows, price_min_usd, price_max_usd,
        list(structured.get("amenities") or []),
    ))

    clearable = {
        "default-price-min", "default-price-max", "price-per-sqm-2",
        "size-m2-min-2", "size-m2-max-2", "bedrooms-min", "bedrooms-max",
        "amenities-search-field",
    }
    return {key: value for key, value in fields.items()
            if value not in (None, "", [], {}) or (clear_missing and key in clearable)}


def webflow_reference_session():
    session = ws.create_session_with_retries()
    session.headers.update({"accept": "application/json",
                            "authorization": f"Bearer {os.getenv('WEBFLOW_API_KEY')}",
                            "content-type": "application/json"})
    return session


def resolve_reference_fields(dev: dict, psqm_rows: list[dict], session,
                             structured: dict | None = None) -> dict:
    """Resolve all CMS references used by the Property Listings template."""
    refs = {}
    city = dev.get("location")
    if city:
        city_id = _resolve_ref_with_aliases(
            os.getenv("WEBFLOW_CITIES_COLLECTION_ID"), city, session, "city",
        )
        if city_id:
            refs["city-2"] = city_id

    ptype = dev.get("property_type")
    if ptype:
        property_type_id = _resolve_ref_with_aliases(
            os.getenv("WEBFLOW_PROPERTY_TYPES_COLLECTION_ID"),
            ptype, session, "property_type",
        )
        if property_type_id:
            refs["available-property-types"] = [property_type_id]

    listing_type = dev.get("listing_type") or dev.get("status") or "Presale"
    listing_type_id = _resolve_ref_with_aliases(
        os.getenv("WEBFLOW_LISTING_TYPES_COLLECTION_ID"),
        str(listing_type), session, "listing_type",
    )
    if listing_type_id:
        refs["listing-type"] = listing_type_id

    bedrooms = sorted(set(_distinct_bedrooms(psqm_rows))
                      | set(_structured_bedroom_values(structured or {})))
    bedroom_collection_id = os.getenv("WEBFLOW_BEDROOMS_COLLECTION_ID")
    if bedrooms and bedroom_collection_id:
        bed_ids = ws.get_webflow_item_ids_by_field_list(
            bedroom_collection_id, "name", [str(bed) for bed in bedrooms], session,
        )
        if bed_ids:
            refs["bedrooms"] = bed_ids
    return refs


def _structured_bedroom_values(structured: dict) -> list[int]:
    """Return bedroom references from the extracted unit types/range."""
    values = set(extract_info.bedroom_values(structured.get("unit_types")))
    minimum, maximum = structured.get("bedrooms_min"), structured.get("bedrooms_max")
    try:
        minimum = int(minimum) if minimum is not None else None
        maximum = int(maximum) if maximum is not None else None
    except (TypeError, ValueError):
        minimum = maximum = None
    if minimum is not None and maximum is not None and 0 <= minimum <= maximum <= 20:
        values.update(range(minimum, maximum + 1))
    elif minimum is not None and 0 <= minimum <= 20:
        values.add(minimum)
    elif maximum is not None and 0 <= maximum <= 20:
        values.add(maximum)
    return sorted(values)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a Property Listings item from MCP data")
    parser.add_argument("--dev", required=True, help="MCP dev slug (e.g. zonna)")
    parser.add_argument("--dry-run", action="store_true", help="Report only, no writes")
    parser.add_argument("--skip-images", action="store_true",
                        help="Do not upload gallery images")
    parser.add_argument("--force-full", action="store_true",
                        help="Regenerate all rich listing sections on an existing item")
    parser.add_argument("--refresh-overview", action="store_true",
                        help="Refresh only the source-grounded Overview on an existing sale listing")
    parser.add_argument("--refresh-images", action="store_true",
                        help="Replace only the existing listing gallery with the curated image set")
    publish_group = parser.add_mutually_exclusive_group()
    publish_group.add_argument("--confirm-publish", action="store_true",
                               help="Confirm readiness and publish the new listing")
    publish_group.add_argument("--no-publish", action="store_true",
                               help="Write a staged draft without publishing")
    args = parser.parse_args()
    snapshot = publication_snapshot.load_payload()

    site_id = os.getenv("WEBFLOW_SITE_ID")
    lcid = os.getenv("WEBFLOW_PROPERTY_COLLECTION_ID") or config.WEBFLOW_PROPERTY_COLLECTION_ID
    if not all([site_id, lcid, os.getenv("WEBFLOW_API_KEY")]):
        log.error("Need WEBFLOW_SITE_ID / WEBFLOW_PROPERTY_COLLECTION_ID / WEBFLOW_API_KEY")
        sys.exit(1)
    if not args.dry_run and not (args.confirm_publish or args.no_publish):
        log.error("Pass --no-publish for a staged write or --confirm-publish to publish")
        sys.exit(1)
    if args.refresh_images and args.confirm_publish:
        log.error("Image-only refresh is never a publication operation")
        sys.exit(1)
    if args.refresh_images and args.skip_images:
        log.error("--refresh-images cannot be combined with --skip-images")
        sys.exit(1)
    if args.refresh_overview and (args.force_full or args.refresh_images):
        log.error("--refresh-overview cannot be combined with full or image refresh")
        sys.exit(1)

    dev = db.get_development(args.dev) or db.get_development_by_name(args.dev)
    if not dev:
        log.error(f"Development not found in MCP: {args.dev}")
        sys.exit(1)
    slug = dev["slug"]
    if snapshot:
        dev = {
            **dev,
            **{
                key: value for key, value in (snapshot.get("development") or {}).items()
                if value is not None
            },
        }

    # ── Check existing listing ───────────────────────────────────────────
    existing_items = fetch_all_items(lcid)
    existing, match_error = webflow_service._property_item_match(
        dev, existing_items, db.get_webflow_link(slug, webflow_service.PROPERTY_COLLECTION),
    )
    if match_error:
        log.error(f"Cannot create listing: {match_error}")
        sys.exit(1)
    if args.refresh_overview and not existing:
        log.error("--refresh-overview requires an existing Property Listing")
        sys.exit(1)
    if existing:
        existing_fields = existing.get("fieldData") or {}
        existing_docs = db.get_documents(slug)
        source_docs = publication_snapshot.filter_documents(
            existing_docs, snapshot, "gallery",
        )
        selected_images = select_image_documents(
            image_documents(source_docs),
            preserve_order=bool(snapshot and isinstance(snapshot.get("gallery"), list)),
        )
        stale_image_fields = construction_image_fields(existing_fields, source_docs)
        if args.refresh_images:
            if not selected_images:
                log.error("Image-only refresh found no usable, source-backed marketing images")
                sys.exit(1)
            log.info("Image-only refresh selected: %s", ", ".join(
                str(doc.get("drive_name") or doc.get("drive_file_id"))
                for doc in selected_images
            ))
            if args.dry_run:
                log.info("DRY RUN - would replace all managed listing image fields")
                return
            image_fields = upload_image_fields(site_id, slug, dev["name"], selected_images)
            changed = replace_all_image_fields(existing_fields, image_fields)
            if changed:
                patch = _with_retry(
                    requests.patch,
                    f"{API_BASE}/collections/{lcid}/items/{existing['id']}",
                    headers=_headers(), json={"fieldData": changed}, timeout=30,
                )
                if patch.status_code not in (200, 201, 202, 204):
                    raise RuntimeError(
                        f"image-only listing refresh failed {patch.status_code}: "
                        f"{patch.text[:400]}"
                    )
            log.info("Image-only refresh updated %d managed image fields", len(changed))
            return
        if args.refresh_overview and args.dry_run:
            log.info("DRY RUN - would refresh only the source-grounded Overview")
            return

        structured = publication_snapshot.structured(
            snapshot, catalog._build_structured(slug, existing_docs),
        )
        psqm_rows = publication_snapshot.price_sqm_rows(
            snapshot, db.get_price_sqm_for_dev(slug),
        )
        if args.refresh_overview:
            listing_type = extract_info.normalize_listing_type(dev.get("status"))
            if listing_type not in {"Resale", "Presale"}:
                listing_type = extract_info.normalize_listing_type(
                    structured.get("listing_type"),
                )
            if listing_type not in {"Resale", "Presale"}:
                log.error("--refresh-overview is supported only for sale listings")
                sys.exit(1)
            changed = {
                "introduction": brochure_html.format_overview_html(
                    source_grounded_listing_introduction(
                        dev, structured, listing_type=listing_type,
                    ),
                ),
            }
        else:
            psqm_slug = (ensure_price_sqm_field(lcid, allow_create=not args.dry_run)
                         if psqm_rows else None)
            changed = build_core_listing_fields(
                dev, structured, psqm_rows, psqm_slug=psqm_slug,
                clear_missing=True,
                source_documents=(
                    publication_snapshot.document_entries(snapshot, "price_list")
                    + publication_snapshot.document_entries(snapshot, "brochure")
                    if snapshot is not None else None
                ),
            )
            if "developer" not in changed:
                changed.update(developer.clear_legacy_marketer_developer(
                    dev, existing_fields,
                ))
            changed.update(resolve_reference_fields(
                dev, psqm_rows, webflow_reference_session(), structured=structured,
            ))

        missing_generated = {
            "introduction": "introduction_html",
            "vision-and-land": "vision_and_concept_html",
            "wellness-and-recreation-html": "wellness_and_recreation_html",
            "services-and-comfort-html": "services_and_comfort_html",
            "amenities": "social_and_entertainment_html",
            "investment-summary-html": "investment_summary_html",
        }
        # Older operations drafts replaced the rich introduction and summary
        # with the plain MCP description. Treat that exact fallback as missing
        # so a rerun repairs it without overwriting genuinely rich content.
        legacy_fallback = {
            field: _is_description_fallback(
                existing_fields.get(field), structured.get("description"),
            )
            for field in ("introduction", "investment-summary-html")
        }
        needs_generated = not args.refresh_overview and (args.force_full or any(
                not existing_fields.get(field) or legacy_fallback.get(field, False)
                for field in missing_generated
        ))
        if not args.dry_run and needs_generated:
            generated = generate_html_sections(dev, structured)
            for field, source in missing_generated.items():
                if ((args.force_full
                     or not existing_fields.get(field)
                     or legacy_fallback.get(field, False))
                        and generated.get(source)):
                    changed[field] = generated[source]

        if (not args.refresh_overview and not args.skip_images
                and (args.force_full or stale_image_fields
                     or _image_fields_need_repair(existing_fields, selected_images))):
            if args.dry_run:
                log.info("DRY RUN - existing listing has incomplete image fields")
            else:
                image_fields = upload_image_fields(site_id, slug, dev["name"], selected_images)
                if args.force_full and image_fields:
                    changed.update(replace_all_image_fields(existing_fields, image_fields))
                elif stale_image_fields:
                    changed.update(replace_construction_image_fields(
                        existing_fields, image_fields, stale_image_fields,
                    ))
                else:
                    changed.update(merge_missing_image_fields(existing_fields, image_fields))

        changed = {key: value for key, value in changed.items()
                   if existing_fields.get(key) != value}
        if args.dry_run:
            if changed:
                log.info(f"DRY RUN - existing listing fields to repair: {list(changed)}")
            else:
                log.info("DRY RUN - existing listing fields are complete")
            return
        if changed:
            patch = _with_retry(
                requests.patch,
                f"{API_BASE}/collections/{lcid}/items/{existing['id']}",
                headers=_headers(),
                json={"fieldData": changed},
                timeout=30,
            )
            if patch.status_code not in (200, 201, 202, 204):
                raise RuntimeError(
                    f"existing listing repair failed {patch.status_code}: "
                    f"{patch.text[:400]}"
                )
            log.info(f"Repaired existing listing fields: {list(changed)}")
        log.warning(f"Listing already exists (slug={existing.get('fieldData', {}).get('slug')}). "
                    "Skipping full create so the completion stage can update it safely.")
        return

    if args.confirm_publish:
        try:
            webflow_service.publish_preflight(slug, confirmation=args.confirm_publish)
        except ValueError as exc:
            log.error(f"Publication blocked: {exc}")
            sys.exit(1)

    # ── Gather MCP data ──────────────────────────────────────────────────
    docs = db.get_documents(slug)
    docs = publication_snapshot.filter_documents(docs, snapshot, "gallery")
    structured = publication_snapshot.structured(
        snapshot, catalog._build_structured(slug, docs),
    )
    psqm_rows = publication_snapshot.price_sqm_rows(
        snapshot, db.get_price_sqm_for_dev(slug),
    )
    price_range = structured.get("price_range") or dev.get("price_range")
    price_min_usd = price_max_usd = None
    src_cur = "USD"
    if price_range:
        parsed = normalize.parse_price_range(price_range)
        src_cur = (structured.get("currency") or parsed["currency"] or "USD").upper()
        if parsed["min"]:
            price_min_usd = cur.convert(parsed["min"], src_cur, "USD")
            price_max_usd = cur.convert(parsed.get("max") or parsed["min"], src_cur, "USD")
    psqm_slug = ensure_price_sqm_field(lcid, allow_create=not args.dry_run)
    psqm_usd = _first_psqm_usd(psqm_rows)

    log.info(f"Creating listing for '{dev['name']}' (slug={slug})")
    log.info(f"  price range: {price_range or 'n/a'} -> "
             f"USD {price_min_usd and round(price_min_usd)}-{price_max_usd and round(price_max_usd)}")
    log.info(f"  price/sqm USD: {psqm_usd}")

    # ── Generate rich content ────────────────────────────────────────────
    amenities = structured.get("amenities") or []
    html = generate_html_sections(dev, structured)
    seo_title = listing_seo_title(dev, structured)
    meta = listing_meta_description(dev, structured)
    json_ld = build_json_ld(dev, structured, psqm_rows, price_min_usd, price_max_usd, amenities)

    field_data = {
        "name": dev["name"],
        "slug": f"{slug}-{slugify(dev.get('location') or 'riviera-maya')}",
        "region": dev.get("zone"),
        "amenities-search-field": ", ".join(amenities) if amenities else None,
        "introduction": html.get("introduction_html"),
        "vision-and-land": html.get("vision_and_concept_html"),
        "wellness-and-recreation-html": html.get("wellness_and_recreation_html"),
        "services-and-comfort-html": html.get("services_and_comfort_html"),
        "amenities": html.get("social_and_entertainment_html"),
        "investment-summary-html": html.get("investment_summary_html"),
        "seo-title-2": seo_title,
        "meta-description-2": meta,
        "json-ld-data-9": json.dumps(json_ld),
        "delivery": ws.normalize_delivery_date(dev.get("delivery")),
    }
    if price_min_usd:
        field_data["default-price-min"] = round(price_min_usd)
        field_data["default-price-max"] = round(price_max_usd or price_min_usd)
    if psqm_usd:
        field_data[psqm_slug] = round(psqm_usd, 2)
    size_range = listing_size_range(structured, psqm_rows)
    if size_range["min"] is not None:
        field_data["size-m2-min-2"] = size_range["min"]
        field_data["size-m2-max-2"] = size_range["max"]
    bedroom_range = listing_bedroom_range(structured, psqm_rows)
    if bedroom_range["min"] is not None:
        field_data["bedrooms-min"] = bedroom_range["min"]
        field_data["bedrooms-max"] = bedroom_range["max"]

    raw_delivery = dev.get("delivery")
    if raw_delivery:
        iso, status = normalize.parse_delivery(raw_delivery)
        field_data["delivery-status-text"] = {
            "ready": "Ready", "under_construction": "Under Construction",
            "pre_sale": "Pre-Sale"}.get(status, dev.get("delivery_status") or "")
        sd = delivery_sort_date(iso)
        if sd:
            field_data["delivery-sort-date"] = sd

    if dev.get("gmaps_lat") is not None and dev.get("gmaps_lng") is not None:
        field_data["latitude"] = str(dev["gmaps_lat"])
        field_data["longitude"] = str(dev["gmaps_lng"])

    # ── Images ───────────────────────────────────────────────────────────
    images = image_documents(docs)
    selected_images = select_image_documents(
        images,
        preserve_order=bool(snapshot and isinstance(snapshot.get("gallery"), list)),
    )
    if not args.skip_images and not args.dry_run:
        image_fields = upload_image_fields(site_id, slug, dev["name"], selected_images)
        field_data.update(image_fields)
    elif args.dry_run and images:
        log.info("DRY RUN - skipping gallery asset uploads")

    # ── Price list / brochure links ──────────────────────────────────────
    price_doc = (
        publication_snapshot.document_entries(snapshot, "price_list")
        if snapshot is not None else catalog.freshest_document(slug, "price_list")
    )
    if price_doc:
        field_data["price-list-url"] = f"https://static.casamigo.net/MCP/{slug}/doc/price-list"
    bro_doc = (
        publication_snapshot.document_entries(snapshot, "brochure")
        if snapshot is not None else [catalog.freshest_document(slug, "brochure")]
    )
    if isinstance(bro_doc, list):
        bro_doc = next((doc for doc in bro_doc if isinstance(doc, dict)), None)
    if isinstance(bro_doc, dict):
        brochure_url = bro_doc.get("public_url") or bro_doc.get("url")
        if brochure_url:
            field_data["brochure"] = brochure_url

    # ── Reference fields ─────────────────────────────────────────────────
    refs = resolve_reference_fields(
        dev, psqm_rows, webflow_reference_session(), structured=structured,
    )

    if args.dry_run:
        log.info("=== DRY RUN — would create listing ===")
        for k, v in field_data.items():
            if v not in (None, "", [], {}):
                log.info(f"  {k}: {str(v)[:100]}")
        if refs:
            log.info(f"  references: {refs}")
        return

    # ── Create the listing item ──────────────────────────────────────────
    merged = {**field_data, **refs}
    r = _with_retry(requests.post, f"{API_BASE}/collections/{lcid}/items/bulk",
                    headers=_headers(),
                    json={"isArchived": False, "isDraft": bool(args.no_publish),
                          "fieldData": merged}, timeout=30)
    if r.status_code not in (200, 201, 202):
        raise RuntimeError(f"create failed {r.status_code}: {r.text[:400]}")
    item = (r.json().get("items") or [{}])[0]
    listing_id = item.get("id")
    if not listing_id:
        raise RuntimeError("Webflow created the listing without returning an item id")
    log.info(f"Created listing item {listing_id} for {dev['name']}")

    try:
        webflow_service.link_existing(
            slug, webflow_service.PROPERTY_COLLECTION, lcid, listing_id,
            match_method="explicit_create", actor="create_listing_from_mcp",
        )
    except ValueError as exc:
        raise RuntimeError(
            f"Could not persist the Webflow link; refusing publication: {exc}"
        ) from exc

    # ── Publish ──────────────────────────────────────────────────────────
    if args.confirm_publish:
        pr = _with_retry(requests.post, f"{API_BASE}/collections/{lcid}/items/publish",
                         headers=_headers(), json={"itemIds": [listing_id]}, timeout=30)
        if pr.status_code not in (200, 201, 204):
            raise RuntimeError(f"publish failed: {pr.status_code} {pr.text[:200]}")
        log.info(f"Published listing for {dev['name']}: {merged.get('slug')}")
    else:
        log.info(f"Created staged draft for {dev['name']}: {merged.get('slug')}")


def _resolve_ref(cid: str | None, slug: str, value: str, session) -> str | None:
    if not cid:
        return None
    return ws.get_webflow_item_id_by_field(cid, slug, value, session)


def _resolve_ref_with_aliases(cid: str | None, value: str, session,
                              reference_kind: str) -> str | None:
    """Resolve a reference by its source value, then approved taxonomy aliases."""
    candidates = (value, *_REFERENCE_VALUE_ALIASES.get(reference_kind, {}).get(
        str(value).strip().casefold(), (),
    ))
    for candidate in candidates:
        item_id = _resolve_ref(cid, "name", candidate, session)
        if item_id:
            return item_id
    return None


def _first_psqm_usd(psqm_rows: list[dict]) -> float | None:
    r = price_sqm.merge_rows(psqm_rows)
    curcode = (r.get("currency") or "MXN").upper()
    for col in ("general", "villa", "penthouse", "price_4_bed", "price_3_bed",
                "price_2_bed", "price_1_bed", "studio"):
        if r.get(col):
            return cur.convert(r[col], curcode, "USD")
    return None


def _distinct_bedrooms(psqm_rows: list[dict]) -> list[int]:
    beds = set()
    r = price_sqm.merge_rows(psqm_rows)
    for col in ("studio", "price_1_bed", "price_2_bed", "price_3_bed",
                "price_4_bed", "penthouse", "villa"):
        if r.get(col):
            b = _bed_from_col(col)
            if b is not None:
                beds.add(b)
    return sorted(beds)


def slugify(s: str | None) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "riviera-maya"


if __name__ == "__main__":
    main()
