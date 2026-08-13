# -*- coding: utf-8 -*-
"""Webflow CMS sync — keeps the "Developments" collection in sync with the MCP
catalog AS PART OF the ingestion pipeline.

Every scanner cycle upserts a Webflow CMS item for each development whose data
changed (create when the MCP slug is new, patch the text fields when data
changes). `scripts/sync_webflow.py --all` is the one-time/scheduled backfill
that creates every missing item.

Only TEXT fields are synced (the SEO/marketing shell). Gallery images stay in
the dynamic iframe — they are served via signed, expiring URLs, so they must
not be stored as Webflow CMS images.

No-op unless WEBFLOW_ENABLED=true and WEBFLOW_API_KEY / WEBFLOW_COLLECTION_ID
are set.

Expected Webflow collection fields (name — used for the API key lookup):
  Name, MCP Slug, Location, Zone, Property Type, Delivery, Delivery Status,
  Marketer, Price Range, Price Sqm, Unit Types, Amenities, Description,
  Listing URL, Last Verified
"""
import logging
import time

import requests

from . import catalog, config, db

log = logging.getLogger(__name__)

API_BASE = "https://api.webflow.com/v2"
INDEX_TTL_SECONDS = 300

# ── Deterministic EN -> ES (Mexico) lookup tables ───────────────────────────
# No LLM calls. Used to populate the secondary (ES) Webflow locale for the
# enumerable fields. Price/currency are NOT translated (the site's currency
# selector handles display), and proper nouns (name/location/zone/marketer)
# stay identical (Webflow inherits them from the primary locale).

_ES_PROPERTY_TYPES = {
    "condo": "Departamento", "condo-hotel": "Condohotel",
    "condohotel": "Condohotel", "house": "Casa", "villa": "Villa",
    "villas": "Villas", "apartments": "Departamentos",
    "apartment": "Departamento", "townhouse": "Casa en condominio",
    "townhouses": "Casas en condominio", "penthouse": "Penthouse",
    "residences": "Residencias", "residential": "Residencial",
    "hotel": "Hotel", "hotel condos": "Condohotel",
    "homes": "Residencias", "estate": "Finca", "condos": "Departamentos",
}

_ES_UNIT_TYPES = {
    "studio": "Estudio", "1 bed": "1 Recámara", "1 bedroom": "1 Recámara",
    "1 beds": "1 Recámara", "2 bed": "2 Recámaras",
    "2 bedroom": "2 Recámaras", "2 beds": "2 Recámaras",
    "3 bed": "3 Recámaras", "3 bedroom": "3 Recámaras",
    "3 beds": "3 Recámaras", "4 bed": "4 Recámaras",
    "4 bedroom": "4 Recámaras", "4 beds": "4 Recámaras",
    "penthouse": "Penthouse", "penthouses": "Penthouse",
    "villa": "Villa", "villas": "Villas", "loft": "Loft",
    "bungalow": "Bungalow", "bungalows": "Bungalows",
    "apartment": "Departamento", "apartments": "Departamentos",
    "ph": "PH", "duplex": "Dúplex",
    "townhouse": "Casa en condominio", "townhouses": "Casas en condominio",
    "room": "Recámara", "rooms": "Recámaras",
    "residential": "Residencial", "residential units": "Unidades residenciales",
    "units": "Unidades", "unit": "Unidad",
}

_ES_DELIVERY_STATUS = {
    "ready": "Listo", "under_construction": "En construcción",
    "under_constuction": "En construcción", "pre_sale": "Pre-venta",
    "presale": "Pre-venta", "pre-construction": "Pre-construcción",
}

# Canonical amenity -> Spanish label (matches normalize.CANONICAL_AMENITIES).
_ES_AMENITIES = {
    "pool": "Alberca", "gym": "Gimnasio", "spa": "Spa",
    "sauna": "Sauna", "rooftop": "Terraza en azotea",
    "beach_club": "Club de playa", "cenote": "Cenote",
    "parking": "Estacionamiento", "security": "Seguridad",
    "elevator": "Elevador", "jacuzzi": "Jacuzzi", "yoga": "Yoga",
    "restaurant": "Restaurante", "outdoor_kitchen": "Cocina exterior",
    "private_garden": "Jardín privado", "terrace": "Terraza",
    "co_working": "Co-working", "bbq": "Asador",
    "kids_area": "Área infantil", "concierge": "Conserjería",
    "laundry": "Lavandería", "storage": "Bodega",
    "pet_friendly": "Admite mascotas", "wifi": "Wi-Fi",
    "air_conditioning": "Aire acondicionado", "furnished": "Amueblado",
    "ocean_view": "Vista al mar", "jungle_view": "Vista a la selva",
    "golf": "Golf", "tennis": "Tenis", "paddle": "Pádel",
    "cinema": "Cine", "lounge": "Salón", "fire_pit": "Fogata",
    "hammock": "Hamaca", "bike_storage": "Estacionamiento de bicicletas",
    "ev_charging": "Carga para vehículos eléctricos",
    "water_treatment": "Tratamiento de agua", "solar": "Energía solar",
    "backup_generator": "Planta de luz", "smart_home": "Casa inteligente",
    "security_24_7": "Seguridad 24/7",
}


def _es_property_type(value: str) -> str:
    """Map an EN property-type to Spanish (deterministic)."""
    if not value:
        return ""
    key = value.strip().lower()
    return _ES_PROPERTY_TYPES.get(key, value)


def _es_unit_types(value: str) -> str:
    """Map EN unit-types text like 'Studio, 1 & 2 Bed' to Spanish.

    Handles the common 'N & N Bed' / 'N, N & N Bed' patterns (e.g. '1 & 2 Bed'
    -> '1 Recámara & 2 Recámaras') plus single tokens. Unknown tokens are kept
    as-is (proper nouns / numbers). Deterministic, no LLM.
    """
    if not value:
        return ""
    text = str(value)
    # 'N & N Bed' / 'N, N & N Bed' -> 'N Recámara & N Recámaras' (translate
    # both numbers + the trailing Bed/Beds word, pluralized by the last one).
    import re as _re
    m = _re.search(r"(\d+)\s*&\s*(\d+)\s*(bed|beds|bedroom|bedrooms)\b", text, _re.IGNORECASE)
    if m:
        first = int(m.group(1))
        last = int(m.group(2))
        plural = "Recámaras" if last > 1 else "Recámara"
        singular = "Recámara" if first > 1 else "Recámara"
        text = (text[:m.start(1)] + str(first) + " " + singular
                + text[m.end(1):m.start(2)] + str(last) + " " + plural
                + text[m.end(3):])
    words = text.split()
    out = []
    for w in words:
        low = w.lower().rstrip(",&;/-/")
        core = low.rstrip(",") if low.endswith(",") else low
        trans = _ES_UNIT_TYPES.get(core)
        if trans is None:
            out.append(w)
        else:
            suffix = "," if w.endswith(",") else ""
            out.append(trans + suffix)
    return " ".join(out)


def _es_delivery_status(value: str) -> str:
    return _ES_DELIVERY_STATUS.get((value or "").strip().lower(), value or "")


def _es_amenities(amenities) -> str:
    """Map canonical amenity list -> Spanish, comma-joined (deterministic)."""
    if not amenities:
        return ""
    if isinstance(amenities, str):
        amenities = [a.strip() for a in amenities.split(",")]
    labels = []
    for a in amenities:
        a = (a or "").strip().lower()
        labels.append(_ES_AMENITIES.get(a, a))
    return ", ".join(labels)


# Map a location -> a short city token used in the public slug suffix
# (e.g. "Playa del Carmen" -> "playa-del-carmen"). Locations not listed fall
# back to a slugified location.
_CITY_TOKENS = {
    "tulum": "tulum",
    "playa del carmen": "playa-del-carmen",
    "cancun": "cancun",
    "puerto morelos": "puerto-morelos",
    "puerto aventuras": "puerto-aventuras",
    "tulum country": "tulum-country",
    "tankah": "tankah",
    "bacalar": "bacalar",
    "cozumel": "cozumel",
    "soliman": "soliman",
    "holbox": "holbox",
    "mahahual": "mahahual",
    "isla mujeres": "isla-mujeres",
    "chemuyil": "chemuyil",
}


def _location_suffix(location: str) -> str:
    """Return the city token for a location (slugified fallback)."""
    if not location:
        return ""
    key = location.strip().lower()
    if key in _CITY_TOKENS:
        return _CITY_TOKENS[key]
    # slugify fallback
    import re as _re
    return _re.sub(r"[^a-z0-9]+", "-", key).strip("-")


# Spanish locale id (secondary locale, subdirectory /es) for the site.
# Fetched once via the site lookup; falls back to this known value.
# (EN primary = 686dd0050aa32faae1548317, ES = 698ba3bd41a34267b5d685ad.)
_ES_LOCALE_DEFAULT = "698ba3bd41a34267b5d685ad"


def _locales() -> tuple[str, str]:
    """Return (primary_locale_id, es_locale_id).

    Looks up the site's locales (cached for INDEX_TTL_SECONDS); falls back to
    the known primary/ES ids if the lookup fails.
    """
    global _es_locale_cache, _es_locale_ts
    now = time.monotonic()
    if _es_locale_cache is not None and now - _es_locale_ts < INDEX_TTL_SECONDS:
        return _es_locale_cache
    primary = "686dd0050aa32faae1548317"
    es = _ES_LOCALE_DEFAULT
    try:
        resp = requests.get(
            f"{API_BASE}/sites/{config.WEBFLOW_SITE_ID}",
            headers=_headers(), timeout=30)
        resp.raise_for_status()
        locales = resp.json().get("locales") or {}
        primary = (locales.get("primary") or {}).get("cmsLocaleId") or primary
        for lo in locales.get("secondary", []):
            if (lo.get("tag") or "").lower() == "es":
                es = lo.get("cmsLocaleId") or es
    except Exception as e:
        log.warning(f"webflow: could not fetch locales: {e}")
    _es_locale_cache = (primary, es)
    _es_locale_ts = now
    return _es_locale_cache


def _es_item_fields(dev: dict) -> dict:
    """Spanish (ES) text payload for the enumerable fields.

    Free-text fields (description, financing_plan) are intentionally NOT
    translated here (no LLM calls per the requirement) — Webflow keeps them
    from the primary locale. Price/currency are also left alone (the site's
    currency selector handles display).
    """
    payload = catalog.build_payload(dev)
    structured = payload.get("structured") or {}
    fields = {
        "property-type": _es_property_type(dev.get("property_type")),
        "unit-types": _es_unit_types(structured.get("unit_types")),
        "delivery-status": _es_delivery_status(dev.get("delivery_status")),
        "amenities": _es_amenities(structured.get("amenities")),
    }
    return {k: v for k, v in fields.items() if v}


_es_locale_cache: tuple | None = None
_es_locale_ts = 0.0

_collection_fields_cache: dict | None = None
_collection_fields_ts = 0.0
_items_cache: dict[str, str] | None = None  # mcp-slug -> item_id
_items_cache_ts = 0.0
_property_items_cache: list | None = None  # [(listing_slug, name, item_id)]
_property_items_ts = 0.0


def configured() -> bool:
    """True when the Webflow CMS sync is enabled and wired up."""
    return bool(config.WEBFLOW_ENABLED and config.WEBFLOW_API_KEY
                and config.WEBFLOW_COLLECTION_ID)


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {config.WEBFLOW_API_KEY}",
        "api-version": "2.0.0",
        "Content-Type": "application/json",
        "accept": "application/json",
    }


def _collection_fields() -> dict:
    """Map friendly collection field name (lowercased) -> Webflow field key.

    Fetched once per TTL. On failure we fall back to using the friendly name
    itself (which matches the slugified field key), so sync still works.
    """
    global _collection_fields_cache, _collection_fields_ts
    now = time.monotonic()
    if _collection_fields_cache is not None and now - _collection_fields_ts < INDEX_TTL_SECONDS:
        return _collection_fields_cache
    fields: dict[str, str] = {}
    try:
        resp = requests.get(
            f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}",
            headers=_headers(), timeout=30)
        resp.raise_for_status()
        for f in resp.json().get("fields", []):
            # v2 API returns fields with `slug` (not `key`) and `displayName`
            # (not `name`). Map both the display name and the slug so lookups
            # work no matter which spelling the caller uses.
            key = f.get("key") or f.get("slug") or ""
            if not key:
                continue
            display = (f.get("displayName") or f.get("name") or "").lower()
            if display:
                fields[display] = key
            fields[key.lower()] = key
    except Exception as e:
        log.warning(f"webflow: could not fetch collection fields: {e}")
    _collection_fields_cache = fields
    _collection_fields_ts = now
    return fields


def _field_key(friendly: str) -> str:
    fields = _collection_fields()
    return fields.get(friendly.lower()) or friendly


def needs_item(dev: dict) -> bool:
    """True if a development has no Webflow CMS item yet.

    The item index is keyed by mcp-slug (the raw dev slug). A dev that already
    has an item is considered present even if its public slug needs updating
    (that's handled by the normal upsert update path).
    """
    try:
        index = _items_index()
        return dev.get("slug") not in index
    except Exception as e:
        log.warning(f"webflow: needs_item check failed for {dev.get('slug')}: {e}")
        return True  # be safe: don't skip a dev we couldn't verify


def _items_index(force: bool = False) -> dict[str, str]:
    """Fetch the collection's items once per TTL -> {mcp-slug: item_id}."""
    global _items_cache, _items_cache_ts
    now = time.monotonic()
    if not force and _items_cache is not None and now - _items_cache_ts < INDEX_TTL_SECONDS:
        return _items_cache
    index: dict[str, str] = {}
    offset = 0
    try:
        while True:
            resp = requests.get(
                f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items",
                headers=_headers(),
                params={"limit": 100, "offset": offset},
                timeout=30)
            resp.raise_for_status()
            data = resp.json()
            for it in data.get("items", []):
                fd = it.get("fieldData") or {}
                key = fd.get("mcp-slug") or fd.get("slug") or ""
                if key:
                    index[key] = it["id"]
            items = data.get("items") or []
            offset += len(items)
            total = (data.get("pagination") or {}).get("total") or 0
            if not items or offset >= total:
                break
    except Exception as e:
        log.warning(f"webflow: could not list items: {e}")
    _items_cache = index
    _items_cache_ts = now
    return index


def _property_index() -> list:
    """Fetch the Property Listings collection items once per TTL.

    Returns [(listing_slug, listing_name, item_id), ...]. Used to resolve the
    `listing-reference` field — a development links to a listing that ALREADY
    exists in the Property collection, never a fabricated URL.
    """
    global _property_items_cache, _property_items_ts
    now = time.monotonic()
    if _property_items_cache is not None and now - _property_items_ts < INDEX_TTL_SECONDS:
        return _property_items_cache
    index: list = []
    offset = 0
    try:
        while True:
            resp = requests.get(
                f"{API_BASE}/collections/{config.WEBFLOW_PROPERTY_COLLECTION_ID}/items",
                headers=_headers(),
                params={"limit": 100, "offset": offset},
                timeout=30)
            resp.raise_for_status()
            data = resp.json()
            for it in data.get("items", []):
                fd = it.get("fieldData") or {}
                index.append((fd.get("slug") or "", fd.get("name") or "", it["id"]))
            items = data.get("items") or []
            offset += len(items)
            total = (data.get("pagination") or {}).get("total") or 0
            if not items or offset >= total:
                break
    except Exception as e:
        log.warning(f"webflow: could not list property listings: {e}")
        return _property_items_cache or []
    _property_items_cache = index
    _property_items_ts = now
    return index


def _resolve_listing_reference(dev: dict) -> str | None:
    """Find the Property Listings item id for this development, or None.

    Best-effort match (a listing may simply not exist for this dev yet):
      1. listing slug == dev slug (exact)
      2. listing name == dev name (case-insensitive)
      3. listing slug starts with '<dev-slug>-'
    """
    slug = dev["slug"]
    name = (dev.get("name") or "").strip().lower()
    exact = by_name = by_prefix = None
    for pslug, pname, pid in _property_index():
        if pslug and pslug == slug:
            exact = pid
        if by_prefix is None and pslug and pslug.startswith(f"{slug}-"):
            by_prefix = pid
        if by_name is None and name and pname and pname.lower() == name.lower():
            by_name = pid
    return exact or by_name or by_prefix


def _price_sqm_text(dev: dict) -> str:
    """Inline price/sqm per unit type, e.g. 'Studio ~65,000 | 1 Bed ~70,000'."""
    seen: dict[str, float] = {}
    try:
        for r in db.get_price_sqm_for_dev(dev["slug"]):
            for col in db.PRICE_SQM_COLUMNS:
                if r.get(col) is not None:
                    seen[col] = r[col]
    except Exception:
        pass
    parts = []
    for col in db.PRICE_SQM_COLUMNS:
        if col in seen:
            label = catalog._PRICE_SQM_LABELS.get(col, col)
            parts.append(f"{label} ~{seen[col]:,.0f}")
    return " | ".join(parts)


def _as_text(value) -> str:
    """Coerce an extracted value (str or list) to display text.

    The extracted `unit_types`/`amenities` can be either a string or a list
    depending on the source doc — Webflow text fields only accept a string.
    """
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value or "")


def public_slug(dev: dict) -> str:
    """The public Webflow slug for a development: '<dev-slug>-<city>'.

    E.g. acacia (Playa del Carmen) -> 'acacia-playa-del-carmen'. The suffix
    disambiguates same-named developments across cities and is what the site
    URL /mcp/{slug} (and /es/mcp/{slug}) uses. `mcp-slug` stays the raw dev
    slug and remains the stable identity field for sync/dedup.

    The suffix is only appended when the dev slug does NOT already end with the
    location token (e.g. '404-tulum' already contains 'tulum', so it stays
    '404-tulum' — NOT '404-tulum-tulum'). It's also skipped if the slug already
    ends with ANY known city token (a dev slug that embeds a different city
    doesn't need a second suffix).
    """
    slug = dev.get("slug")
    if not slug:
        return ""
    suffix = _location_suffix(dev.get("location"))
    if not suffix:
        return slug
    # Skip if the slug already ends with this location's token.
    if slug.endswith(suffix):
        return slug
    # Skip if the slug already ends with ANY known city token (e.g. a dev slug
    # like 'tulum-condos' or 'cancun-beach') — don't stack a second city.
    if any(slug.endswith(tok) for tok in _CITY_TOKENS.values()):
        return slug
    return f"{slug}-{suffix}"


def _item_fields(dev: dict) -> dict:
    """Build the friendly field payload for a development (friendly keys)."""
    slug = dev["slug"]
    pslug = public_slug(dev)
    payload = catalog.build_payload(dev)
    structured = payload.get("structured") or {}
    fields = {
        "name": dev.get("name") or slug,
        "slug": pslug,
        "mcp-slug": slug,
        "location": dev.get("location") or "",
        "zone": dev.get("zone") or "",
        "property-type": dev.get("property_type") or "",
        "delivery": dev.get("delivery") or "",
        "delivery-status": dev.get("delivery_status") or "",
        "marketer": dev.get("marketer") or "",
        "price-range": structured.get("price_range") or "",
        "price-sqm": _price_sqm_text(dev),
        "unit-types": _as_text(structured.get("unit_types")),
        "amenities": _as_text(structured.get("amenities")),
        "financing-plan": _as_text(structured.get("financing_plan")),
        "description": structured.get("description") or "",
        "last-verified": dev.get("last_verified") or "",
    }
    # Link to an EXISTING Property listing — never a fabricated URL. When no
    # listing matches, the reference is simply omitted (may not exist yet).
    ref = _resolve_listing_reference(dev)
    if ref:
        fields["listing-reference"] = ref
    return fields


def _es_variant_id(items_response: dict) -> str | None:
    """Extract the ES-locale variant id from a Create Items response.

    Per Webflow localization docs, creating with `cmsLocaleIds` returns an
    `items` array — one variant per locale, all sharing the same itemId. We
    pick the variant whose cmsLocaleId is the ES locale. Returns None if the
    response has no such variant (e.g. localization not enabled -> only the
    primary variant is returned, so there is no ES content to write).
    """
    es_locale = _locales()[1]
    for it in items_response.get("items") or []:
        if it.get("cmsLocaleId") == es_locale:
            return it.get("id")
    return None


def _sync_es_locale(item_id: str, es_fields: dict, localized_create: bool = False) -> None:
    """Push Spanish (ES) text to the secondary locale for an item.

    ES text fields are the enumerable ones (property type, unit types,
    delivery status, amenities) — translated deterministically, no LLM.

    Webflow localization (documented two-step flow):
      1. Items are CREATED with `cmsLocaleIds: [primary, es]` so the API
         returns one variant per locale, all linked by the shared item_id.
      2. Translating ES = Update Item: PATCH (collection-level) /items with
         {id: <item_id>, cmsLocaleId: es, fieldData: ES}.
      3. Publish is locale-scoped.
    If localization is not enabled (create only returned the primary variant),
    `localized_create` is False and we skip — adding a secondary locale to an
    existing item is NOT supported via the API; it must be enabled in the
    Designer. Failures are non-fatal (primary EN is authoritative).
    """
    if not es_fields or not localized_create:
        log.info("webflow: es-locale sync skipped (localization not enabled or "
                 "no es content)")
        return
    primary_locale, es_locale = _locales()
    cid = config.WEBFLOW_COLLECTION_ID
    try:
        # Update the ES variant (same item_id, target cmsLocaleId) via the
        # collection-level Update Items endpoint.
        patch = requests.patch(
            f"{API_BASE}/collections/{cid}/items",
            headers=_headers(),
            json={"items": [{"id": item_id, "cmsLocaleId": es_locale,
                             "fieldData": {_field_key(k): v for k, v in es_fields.items()}}]},
            timeout=30)
        if patch.status_code not in (200, 202):
            log.warning(f"webflow: es update failed ({patch.status_code}): {patch.text[:160]}"
                        " — enable localization on the collection in the Designer "
                        "to add the secondary locale")
        # Publish the ES variant so /es/ resolves (locale-scoped).
        pub = requests.post(
            f"{API_BASE}/collections/{cid}/items/publish",
            headers=_headers(),
            json={"items": [{"id": item_id, "cmsLocaleIds": [es_locale]}]},
            timeout=30)
        if pub.status_code not in (200, 202):
            log.warning(f"webflow: es publish failed ({pub.status_code}): {pub.text[:160]}")
    except Exception as e:
        log.warning(f"webflow: es locale sync failed for {item_id}: {e}")


def upsert_development_item(dev: dict, dry_run: bool = False) -> str:
    """Create or update the Webflow CMS item for a development.

    Also pushes Spanish (ES) text to the secondary locale (deterministic
    lookup translations, no LLM calls) and publishes both locales. Returns
    'created' | 'updated' | 'skipped' (skipped when not configured).
    """
    global _items_cache_ts
    if not configured():
        return "skipped"
    slug = dev["slug"]
    index = _items_index()
    existing = index.get(slug)
    fields = {_field_key(k): v for k, v in _item_fields(dev).items()}
    es_fields = _es_item_fields(dev)
    if dry_run:
        return "created" if existing is None else "updated"
    def _with_retry(method, url, **kw):
        """One retry after a short pause on 429 (rate limit)."""
        resp = method(url, **kw)
        if resp.status_code == 429:
            time.sleep(1.0)
            resp = method(url, **kw)
        return resp

    try:
        localized_create = False
        if existing:
            resp = _with_retry(
                requests.patch,
                f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items/{existing}",
                headers=_headers(), json={"fieldData": fields}, timeout=30)
            resp.raise_for_status()
            item_id = existing
        else:
            # Create the item across locales via the BULK create endpoint
            # (POST /items/bulk). Per Webflow localization docs, passing
            # cmsLocaleIds here returns ONE variant per locale (all sharing
            # the itemId). We use bulk (not POST /items) because that is the
            # endpoint that actually generates the locale variants.
            primary_locale, es_locale = _locales()
            # The listing-reference points to a primary-locale Property item.
            # It is NOT valid for the ES variant (no ES Property item exists),
            # so including it in the bulk create (which applies one fieldData
            # to ALL variants) makes Webflow reject the ES variant with
            # "Referenced item not found". We therefore omit it from the
            # create and set it on the PRIMARY variant only afterward.
            create_fields = {k: v for k, v in fields.items() if k != "listing-reference"}
            create_payload = {"isArchived": False, "isDraft": False, "fieldData": create_fields}
            create_payload["cmsLocaleIds"] = [primary_locale, es_locale]
            resp = _with_retry(
                requests.post,
                f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items/bulk",
                headers=_headers(),
                json=create_payload,
                timeout=30)
            if resp.status_code == 409 and "CMS Database allowed" in resp.text:
                # Webflow plan limit reached — the collection can't grow. This
                # is not an error we can fix in code; skip quietly so the
                # scanner doesn't log an exception for the same dev every cycle.
                log.warning("webflow: CMS item plan limit reached — skipping "
                            f"{slug} (add Webflow CMS hosting to create more)")
                return "skipped"
            resp.raise_for_status()
            variants = resp.json().get("items") or [resp.json()]
            item_id = (variants[0] if isinstance(variants[0], dict) else {}).get("id") or resp.json().get("id")
            # Set the listing-reference on the PRIMARY variant only (it's a
            # primary-locale Property reference, invalid for ES).
            if "listing-reference" in fields:
                try:
                    requests.patch(
                        f"{API_BASE}/collections/{config.WEBFLOW_COLLECTION_ID}/items/{item_id}",
                        headers=_headers(),
                        json={"cmsLocaleId": primary_locale,
                              "fieldData": {"listing-reference": fields["listing-reference"]}},
                        timeout=30).raise_for_status()
                except Exception as e:
                    log.warning(f"webflow: could not set listing-reference for {slug}: {e}")
            # Was an ES variant in the create response? (localization enabled)
            localized_create = _es_variant_id(resp.json()) is not None
            # The index is now stale — refresh on next lookup.
            _items_cache_ts = 0.0
        # Push the Spanish locale text + publish (best-effort, non-fatal).
        _sync_es_locale(item_id, es_fields, localized_create=localized_create)
        return "created" if existing is None else "updated"
    except Exception as e:
        log.warning(f"webflow: upsert failed for {slug}: {e}")
        raise


def sync_catalog(dry_run: bool = False) -> dict:
    """Backfill: create/update Webflow items for every dev with documents.

    Returns counts {created, updated, skipped}. With dry_run=True it only
    reports what would happen (no API writes).
    """
    if not configured():
        return {"created": 0, "updated": 0, "skipped": 0}
    stats = {"created": 0, "updated": 0, "skipped": 0}
    for dev in db.list_developments(limit=100000):
        docs = db.get_documents(dev["slug"])
        if not docs:
            continue  # nothing to show yet — will be created when ingested
        try:
            stats[upsert_development_item(dev, dry_run=dry_run)] += 1
        except Exception as e:
            log.warning(f"webflow: {dev['slug']} failed: {e}")
    return stats
