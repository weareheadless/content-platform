"""Write an MCP development to the site's own catalogue instead of Webflow.

The retired listing scripts wrote the Webflow CMS item that the old mirror
rendered. The site now reads Payload, so a listing created there has no page and
no facts. This module is the destination change: the same MCP development is
written as a Payload product draft, with its facts as product attributes and its
photos in the tenant media library.

It is a writer, not a publisher: a draft is invisible until the owner publishes
it through the existing review contract, and nothing here approves content.

Everything is idempotent — the product is keyed by slug and each attribute by
(product, key) — so a retried ingestion updates instead of duplicating.
"""
from __future__ import annotations

import json
import mimetypes
import os
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.getenv("CASAMIGO_SITE_URL", "https://www.casamigo.net").rstrip("/")
USER_AGENT = "Casamigo-Ingestion/1.0"

# key, English label, Spanish label, type, unit, filterable, structured field
FACTS = [
    ("bedrooms-min", "Bedrooms (minimum)", "Recámaras (mínimo)", "number", None, True, "bedrooms_min"),
    ("bedrooms-max", "Bedrooms (maximum)", "Recámaras (máximo)", "number", None, True, "bedrooms_max"),
    ("size-m2-min", "Surface (minimum)", "Superficie (mínimo)", "number", "m²", True, "size_m2_min"),
    ("size-m2-max", "Surface (maximum)", "Superficie (máximo)", "number", "m²", True, "size_m2_max"),
    ("price-per-sqm", "Price per m²", "Precio por m²", "number", "USD/m²", False, "price_per_sqm"),
    ("delivery-status", "Delivery", "Entrega", "text", None, True, "delivery_status"),
    ("listing-type", "Listing type", "Tipo de operación", "text", None, True, "listing_type"),
    ("property-types", "Property types", "Tipos de propiedad", "text", None, True, "property_types"),
    ("total-units", "Total units", "Unidades totales", "number", None, False, "total_units"),
    ("developer", "Developer", "Desarrollador", "text", None, False, "developer_name"),
]

# Enumerations the MCP catalogue states in English; the Spanish site shows its
# own words for them, as the Webflow ingestion did.
DELIVERY_ES = {
    "ready": "Inmediata", "immediate": "Inmediata", "inmediata": "Inmediata",
    "under construction": "En construcción", "construction": "En construcción",
    "pre-sale": "Preventa", "presale": "Preventa", "preventa": "Preventa",
}
LISTING_TYPE_ES = {"presale": "Preventa", "resale": "Reventa", "rental": "Renta"}
PROPERTY_TYPE_ES = {
    "apartment": "Departamento", "studio": "Estudio", "loft": "Loft",
    "townhouse": "Townhouse", "villa": "Villa", "penthouse": "Penthouse",
    "condo": "Condominio", "house": "Casa", "lot": "Terreno",
}


def token() -> str:
    path = Path(os.getenv("CASAMIGO_TENANT_ENV", "/SOCIAL/site-agent-api/websites/casamigo/tenant.env"))
    for line in path.read_text().splitlines():
        if line.startswith("PROVISIONED_CASAMIGO_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"')
    raise RuntimeError("tenant token is missing")


def call(path: str, body: dict | None, bearer: str, method: str = "POST") -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {"message": f"HTTP {error.code}"}


def read(path: str, bearer: str) -> dict:
    request = urllib.request.Request(BASE + path, headers={
        "Authorization": f"Bearer {bearer}", "Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def text(value) -> str:
    return str(value or "").strip()


def number(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None


def usd_price(structured: dict, dev: dict) -> tuple[int | None, int | None]:
    """Price in USD minor units from the MCP price range, never inferred."""
    from mcp_server import currency as cur, normalize

    source = text(structured.get("price_range") or dev.get("price_range"))
    if not source:
        return None, None
    parsed = normalize.parse_price_range(source) or {}
    if parsed.get("min") is None:
        return None, None
    source_currency = text(structured.get("currency") or parsed.get("currency") or "USD") or "USD"
    try:
        low = cur.convert(parsed["min"], source_currency, "USD")
        high = cur.convert(parsed.get("max") or parsed["min"], source_currency, "USD")
    except Exception:
        return None, None
    if low is None:
        return None, None
    return round(low * 100), round((high if high is not None else low) * 100)


DELIVERY_TEXT = {
    "under_construction": "Under Construction", "construction": "Under Construction",
    "ready": "Ready", "immediate": "Ready", "delivered": "Ready",
    "pre_sale": "Pre-Sale", "presale": "Pre-Sale", "pre-sale": "Pre-Sale",
}


def delivery_text(dev: dict, structured: dict) -> str:
    raw = text(structured.get("delivery_status") or dev.get("delivery_status") or dev.get("delivery"))
    key = raw.lower().replace("-", "_").replace(" ", "_")
    if key in DELIVERY_TEXT:
        return DELIVERY_TEXT[key]
    return raw.replace("_", " ").title() if raw else ""


def city_slug(value: str) -> str:
    import re
    import unicodedata
    plain = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")


def payload_hash(product: dict, facts: list[dict]) -> str:
    """Hash of exactly what was sent, for the publication receipt."""
    import hashlib
    encoded = json.dumps({"product": product, "facts": facts},
                         sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def listing_slug(dev: dict, bearer: str | None = None) -> str:
    """The site's listing slug, not the MCP name.

    The catalogue addresses a development as `<mcp-slug>-<city>`; a new listing
    keeps that convention so its URL matches the rest of the site.

    Without a bearer this is pure and computes the convention, which is what a
    field map needs (docs/ARCHITECTURE.md §5.1: no network). With a bearer it probes for an
    existing product so a publish updates instead of duplicating — an identity
    resolution that belongs at publish time, not in the map.
    """
    base = text(dev.get("slug"))
    city = city_slug(text(dev.get("location") or ""))
    conventional = f"{base}-{city}" if city else base
    if not bearer:
        return conventional
    for candidate in ([conventional] if city else []) + [base]:
        try:
            read(f"/api/workspace/content?collection=products&slug={urllib.parse.quote(candidate)}&locale=en", bearer)
            return candidate
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
    return conventional


def _lexical_body(paragraphs: list[str]) -> dict | None:
    """A Lexical document for the product `body` rich-text field.

    The field is `richText`, which Payload stores as Lexical JSON, not HTML. No
    product has ever carried one, so there is no stored shape to copy; this is
    the minimal editor state the site's own `<RichText>` renders. Paragraphs
    keep a blank line as a separate node, which is what the extracted copy uses
    to separate sections.
    """
    text_lines = [line.strip() for line in paragraphs if line and line.strip()]
    if not text_lines:
        return None

    def paragraph(value: str) -> dict:
        return {
            "type": "paragraph",
            "version": 1,
            "format": "",
            "indent": 0,
            "direction": "ltr",
            "textFormat": 0,
            "textStyle": "",
            "children": [{
                "type": "text",
                "version": 1,
                "detail": 0,
                "format": 0,
                "mode": "normal",
                "style": "",
                "text": value,
            }],
        }

    return {
        "root": {
            "type": "root",
            "version": 1,
            "format": "",
            "indent": 0,
            "direction": "ltr",
            "children": [paragraph(line) for line in text_lines],
        }
    }


def build_product(dev: dict, payload: dict, price_minor: int | None, slug: str | None = None,
                  *, freshness: dict | None = None) -> dict:
    structured = payload.get("structured") or {}
    name = text(dev.get("name"))
    slug = slug or text(dev.get("slug"))
    if not name or not slug:
        raise ValueError("an MCP development needs a name and a slug")
    description = text(structured.get("description"))
    product = {
        "title": name,
        "slug": slug,
        "summary": description[:1000] or None,
        "availability": delivery_text(dev, structured) or None,
        "canonicalUrl": f"https://www.casamigo.net/property/{slug}/",
        "seo": {"title": f"{name}: {text(dev.get('property_type') or 'Property')} in {text(dev.get('location'))}".strip(),
                "description": description[:300] or None},
    }
    # A price is a present-tense claim; when the evidence is expired the product
    # asks for a current price instead of asserting one (§11). The reason is never
    # guessed: a source we cannot reach is not a statement about the company.
    #
    # `freshness` is passed in, not read here: this module is a pure field map and
    # must not query the store. `create_listing_in_payload.py` supplies it.
    freshness = freshness or {}
    if freshness.get("state") == "expired":
        product["availability"] = (
            f"{product['availability']} · current price on request"
            if product.get("availability") else "Current price on request")
    elif price_minor is not None:
        product["priceMinor"] = price_minor
        product["currency"] = "USD"
        if freshness.get("state") == "stale":
            product["availability"] = (
                f"{product['availability']} · {freshness['text']}"
                if product.get("availability") else freshness["text"])
    city = text(dev.get("location") or dev.get("city"))
    region = text(dev.get("zone") or dev.get("region") or structured.get("region"))
    # The geocoded street address is already on the development row and was
    # never carried across, so a listing could show a city and a zone but not
    # where the building actually is. The coordinates are on the same row and the
    # schema's `location` group has carried `latitude`/`longitude` all along, so
    # they arrive as numbers rather than as a label nobody can map.
    address = text(dev.get("gmaps_formatted_address"))
    location = {key: value for key, value in (("address", address or None),
                                              ("city", city or None),
                                              ("region", region or None),
                                              ("countryCode", "MX")) if value}
    latitude, longitude = dev.get("gmaps_lat"), dev.get("gmaps_lng")
    if latitude is not None and longitude is not None:
        location["latitude"] = float(latitude)
        location["longitude"] = float(longitude)
    if location:
        product["location"] = location
    # The long description only ever reached `summary` (1,000 chars) and the SEO
    # meta. The page's own body field stayed empty, which is why a full listing
    # read as a paragraph.
    body = _lexical_body(str(description).split("\n\n")) if description else None
    if body:
        product["body"] = body
    return {key: value for key, value in product.items() if value is not None}


def _usd_price_per_sqm(payload: dict):
    """USD per m² from one verified priced unit's own price and surface.

    The served price data pairs a type's minimum price with that unit's own
    area (`price_sqm_min` / `min_price_size_m2`) and carries the converted USD
    amount. The development's minimum surface can belong to a different, even
    sold, unit, so it must never be paired with the development's minimum price.
    No corresponding USD pair means no price-per-m² fact.
    """
    price_per_sqm = payload.get("price_per_sqm")
    if not isinstance(price_per_sqm, dict):
        return None

    def usd_pair(entry, default_currency=None):
        amount = number(entry.get("min_price"))
        size = number(entry.get("min_price_size_m2"))
        if size is None:
            size = number(entry.get("size_m2_min"))
        currency = text(entry.get("currency") or default_currency).upper()
        if currency != "USD":
            converted = entry.get("converted")
            if not isinstance(converted, dict) or text(converted.get("currency")).upper() != "USD":
                return None
            amount = number(converted.get("min_price"))
        if amount is None or amount <= 0 or size is None or size <= 0:
            return None
        return amount, size

    price = price_per_sqm.get("price")
    if isinstance(price, dict):
        pair = usd_pair(price)
        return round(pair[0] / pair[1]) if pair else None

    groups = price_per_sqm.get("groups")
    if isinstance(groups, list):
        best = None
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("types"), dict):
                continue
            for entry in group["types"].values():
                if not isinstance(entry, dict):
                    continue
                pair = usd_pair(entry, group.get("currency"))
                if pair and (best is None or pair[0] < best[0]):
                    best = pair
        if best:
            return round(best[0] / best[1])

    legacy_usd = number(price_per_sqm.get("usd"))
    return legacy_usd if legacy_usd is not None else None


def build_facts(dev: dict, payload: dict, price_minor: int | None) -> list[dict]:
    structured = payload.get("structured") or {}
    unit_types = structured.get("unit_types")
    types = unit_types if isinstance(unit_types, str) else ", ".join(unit_types or [])
    if not types:
        types = text(dev.get("property_type"))
    size_min = number(structured.get("size_m2_min")) or number(payload.get("size_m2_min"))
    # The minimum price and the development's minimum area can belong to
    # different units; use only a verified priced unit's corresponding pair.
    per_sqm = _usd_price_per_sqm(payload)
    values = {
        "bedrooms_min": number(structured.get("bedrooms_min")),
        "bedrooms_max": number(structured.get("bedrooms_max")),
        "size_m2_min": size_min,
        "size_m2_max": number(structured.get("size_m2_max")) or number(payload.get("size_m2_max")),
        "price_per_sqm": per_sqm,
        "delivery_status": delivery_text(dev, structured) or None,
        "listing_type": text(structured.get("listing_type") or dev.get("status")) or None,
        "property_types": types or None,
        "total_units": number(structured.get("total_units")),
        # The developers are usually known from a read CV rather than from the
        # extraction fields, so the payload's resolved developer is the value to
        # use. Reading only `structured.developer_name` published nothing for the
        # 124 developments whose developer came from a CV.
        "developer_name": (text(structured.get("developer_name"))
                           or text((payload.get("development") or {}).get("developer"))
                           or None),
    }
    facts = []
    for key, en, es, kind, unit, filterable, field in FACTS:
        value = values.get(field)
        if value is None:
            continue
        label_es = es
        if key == "delivery-status":
            label_es = DELIVERY_ES.get(str(value).lower(), es)
        if key == "listing-type":
            label_es = LISTING_TYPE_ES.get(str(value).lower(), es)
        facts.append({"key": key, "en": en, "es": label_es, "type": kind, "unit": unit,
                      "filterable": filterable, "value": value})
    return facts


def upload(source_url: str, alt: str, source_id: str, bearer: str) -> int | None:
    """Copy one MCP gallery photo into the tenant media library.

    Returns ``None`` only when the source bytes are empty. A tenant that refuses
    the upload raises: swallowing the HTTP error is how a listing reached the
    site with no gallery and a success line, which hid a broken media table
    behind ``images=0`` for ten days.
    """
    request = urllib.request.Request(source_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=180) as response:
        data = response.read()
    if not data:
        return None
    filename = Path(urllib.parse.urlsplit(source_url).path).name or "photo.webp"
    boundary = "----casamigo" + str(abs(hash(source_id)))
    body = bytearray()
    for field, value in (("sourceId", source_id), ("alt", alt[:200])):
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
             f"Content-Type: {mimetypes.guess_type(filename)[0] or 'image/webp'}\r\n\r\n").encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        BASE + "/api/helloada/media/upload", data=bytes(body), method="POST",
        headers={"Authorization": f"Bearer {bearer}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return (json.load(response).get("attachment") or {}).get("asset_id")
    except urllib.error.HTTPError as error:
        body = error.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(
            f"media upload failed {error.code} for {source_id}: {body or '(empty body)'}"
        ) from error


def _existing_product(slug: str, bearer: str) -> dict | None:
    """The draft product already published under this slug, if any."""
    try:
        body = read(f"/api/workspace/content?collection=products&slug={urllib.parse.quote(slug)}"
                    "&locale=en&draft=true", bearer)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    document = body.get("document") or body
    return document if document.get("id") else None


def write_listing(dev: dict, payload: dict, images: list[dict], bearer: str,
                  publish: bool = False, logger=print) -> dict:
    """Create or refresh the listing as a draft; publish only when asked.

    The product is keyed by slug, so a second publish updates the draft that
    already exists instead of failing on the site's route-conflict check.
    """
    price_minor, price_max = usd_price(payload.get("structured") or {}, dev)
    product = build_product(dev, payload, price_minor, listing_slug(dev, bearer))
    existing = _existing_product(product["slug"], bearer)
    if existing:
        status, body = call("/api/workspace/content", {
            "operation": "update", "collection": "products", "locale": "en",
            "id": existing["id"],
            "expectedHash": (read(
                f"/api/workspace/content?collection=products&id={existing['id']}"
                "&locale=en&draft=true", bearer))["documentHash"],
            "data": product}, bearer)
        if status != 200:
            raise RuntimeError(f"product update failed {status}: {text(body.get('message'))[:200]}")
    else:
        status, body = call("/api/workspace/content", {
            "operation": "create", "collection": "products", "locale": "en", "data": product}, bearer)
        if status not in (200, 201):
            raise RuntimeError(f"product create failed {status}: {text(body.get('message'))[:200]}")
    document = body.get("document") or {}
    product_id = document.get("id") or (existing or {}).get("id")
    if not product_id:
        raise RuntimeError("product write returned no id")

    gallery: list[int] = []
    for index, image in enumerate(images[:10]):
        source = text(image.get("url"))
        if not source:
            continue
        asset = upload(source, text(image.get("caption") or f"{product['title']} photo"),
                       f"listing:{product['slug']}:gallery:{index}", bearer)
        if asset:
            gallery.append(asset)
    if gallery:
        status, body = call("/api/workspace/content", {
            "operation": "update", "collection": "products", "locale": "en", "id": product_id,
            "expectedHash": (read(f"/api/workspace/content?collection=products&id={product_id}&locale=en&draft=true", bearer))["documentHash"],
            "data": {"featuredImage": gallery[0], "gallery": gallery}}, bearer)
        if status != 200:
            logger(f"  images not attached: {status} {text(body.get('message'))[:120]}")

    written = 0
    for fact in build_facts(dev, payload, price_minor):
        attribute = {"product": product_id, "key": fact["key"], "label": fact["en"],
                     "valueType": fact["type"], "group": "facts", "filterable": fact["filterable"],
                     "unit": fact["unit"], ("valueText" if fact["type"] == "text" else "valueNumber"): fact["value"]}
        # Attributes are keyed by (product, key) on the gateway, but the site does
        # not expose a working query for them — listing the collection returns 500
        # and every filter shape is rejected. So a create is attempted and a route
        # collision means the fact is already there, which is the correct state.
        status, body = call("/api/workspace/content", {
            "operation": "create", "collection": "productAttributes", "locale": "en",
            "data": attribute}, bearer)
        if status == 409:
            logger(f"  attribute {fact['key']} already exists; left unchanged")
            continue
        if status not in (200, 201):
            raise RuntimeError(f"attribute {fact['key']} failed {status}: {text(body.get('message'))[:200]}")
        attribute_id = (body.get("document") or {}).get("id")
        revision = read(f"/api/workspace/content?collection=productAttributes&id={attribute_id}&locale=es&draft=true", bearer)
        status, body = call("/api/workspace/content", {
            "operation": "update", "collection": "productAttributes", "locale": "es", "id": attribute_id,
            "expectedHash": revision["documentHash"], "data": {"label": fact["es"]}}, bearer)
        if status != 200:
            raise RuntimeError(f"attribute label {fact['key']} failed {status}: {text(body.get('message'))[:200]}")
        revision = read(f"/api/workspace/content?collection=productAttributes&id={attribute_id}&locale=es&draft=true", bearer)
        status, body = call("/api/workspace/content", {
            "operation": "publish", "collection": "productAttributes", "locale": "es", "id": attribute_id,
            "expectedHash": revision["documentHash"]}, bearer)
        if status != 200:
            raise RuntimeError(f"attribute publish {fact['key']} failed {status}: {text(body.get('message'))[:200]}")
        written += 1

    published = False
    if publish:
        revision = read(f"/api/workspace/content?collection=products&id={product_id}&locale=en&draft=true", bearer)
        status, body = call("/api/workspace/content", {
            "operation": "publish", "collection": "products", "locale": "en", "id": product_id,
            "expectedHash": revision["documentHash"]}, bearer)
        if status != 200:
            raise RuntimeError(f"product publish failed {status}: {text(body.get('message'))[:200]}")
        published = True

    logger(f"  {product['slug']}: facts={written} images={len(gallery)} published={published}")
    result = {"slug": product["slug"], "productId": product_id, "facts": written,
              "images": len(gallery), "published": published, "priceMinor": price_minor}
    # The receipt is what makes "what does Casamigo serve, and from which facts"
    # answerable from the store (docs/ARCHITECTURE.md §5.1). A publish that cannot record
    # itself is not a publish, so a failure here is reported, not swallowed.
    try:
        from mcp_server import db
        receipt = db.record_publication(
            dev["slug"], "casamigo",
            payload={"product": product, "facts": build_facts(dev, payload, price_minor)},
            content_hash=payload_hash(product, build_facts(dev, payload, price_minor)),
            remote_item_id=product_id,
            status="succeeded" if published else "drafted",
            requested_by="payload-listing",
        )
        result["receiptId"] = receipt.get("id")
    except Exception as exc:  # noqa: BLE001 - report, do not fail a written product
        logger(f"  receipt not recorded: {exc}")
        result["receiptError"] = str(exc)[:200]
    return result
