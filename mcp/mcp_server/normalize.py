# -*- coding: utf-8 -*-
"""
MCP Catalog — field normalization.

Single source of truth for how every extracted field is normalized (see
NORMALIZATION.md). Keeps all normalization in one documented module so it is
not scattered across the codebase.

Covers:
  - amenities  -> canonical vocabulary (EN/ES synonyms)
  - price      -> original amount + currency (MXN default)
  - delivery   -> ISO date + derived status (ready / under_construction / pre_sale)
  - location   -> captured as written (location_raw), never geocoded
"""
import logging
import re
from datetime import datetime, timezone

from . import currency

log = logging.getLogger(__name__)

# ── Amenities ──────────────────────────────────────────────────────────────

# Canonical amenity categories. This is the FIXED CHECKLIST the LLM maps any
# mentioned feature to, so "pool" and "plunge pool" both land in "pool" and
# comparative search works. Each category maps to its EN/ES synonyms.
AMENITY_SYNONYMS: dict[str, list[str]] = {
    "pool": ["pool", "swimming pool", "infinity pool", "plunge pool", "alberca", "piscina"],
    "gym": ["gym", "fitness center", "gimnasio"],
    "spa": ["spa"],
    "sauna": ["sauna", "temazcal", "temascal", "steam room", "sweat lodge", "hammam", "baño de vapor", "bano de vapor"],
    "rooftop": ["rooftop", "roof terrace", "azotea", "terraza"],
    "beach_club": ["beach club", "club de playa"],
    "cenote": ["cenote", "cenotes", "natural pool", "pozo natural"],
    "parking": ["parking", "garage", "estacionamiento"],
    "security": ["security", "gated", "seguridad", "vigilancia"],
    "elevator": ["elevator", "lift", "elevador"],
    "jacuzzi": ["jacuzzi", "hot tub"],
    "yoga": ["yoga", "yoga deck", "yoga studio", "estudio de yoga"],
    "restaurant": ["restaurant", "bar", "restaurante"],
    "outdoor_kitchen": ["outdoor kitchen", "cocina exterior", "cocina al aire libre"],
    "private_garden": ["private garden", "private yard", "jardin privado", "jardin"],
    "terrace": ["terrace", "covered terrace", "balcony", "balcon"],
    "co_working": ["co-working", "cowork", "co working", "espacio de cowork", "coworking"],
    "bbq": ["bbq", "barbecue", "asador", "parrilla"],
    "kids_area": ["kids area", "children's area", "playground", "area infantil", "juegos infantiles"],
    "concierge": ["concierge", "conserje"],
    "laundry": ["laundry", "lavanderia", "lavandería"],
    "storage": ["storage", "bodega", "almacen"],
    "pet_friendly": ["pet friendly", "pet-friendly", "petfriendly", "pet area"],
    "wifi": ["wifi", "wi-fi", "internet"],
    "air_conditioning": ["air conditioning", "a/c", "ac", "aire acondicionado", "clima"],
    "furnished": ["furnished", "amueblado", "fully furnished"],
    "ocean_view": ["ocean view", "sea view", "vista al mar", "vista al oceano"],
    "jungle_view": ["jungle view", "vista a la selva", "vista selva"],
    "golf": ["golf", "golf course", "campo de golf"],
    "tennis": ["tennis", "cancha de tenis"],
    "paddle": ["paddle", "padel", "cancha de padel"],
    "cinema": ["cinema", "movie theater", "cine", "sala de cine"],
    "lounge": ["lounge", "lobby", "salon", "salón"],
    "fire_pit": ["fire pit", "fogata", "chimenea exterior"],
    "hammock": ["hammock", "hamaca", "hammock area", "zona de hamacas"],
    "bike_storage": ["bike storage", "bicycle storage", "biciestacionamiento", "estacionamiento de bicicletas"],
    "ev_charging": ["ev charging", "electric vehicle charging", "cargador electrico", "carga para autos electricos"],
    "water_treatment": ["water treatment", "tratamiento de agua", "planta de tratamiento"],
    "solar": ["solar", "solar panels", "paneles solares", "energia solar"],
    "backup_generator": ["backup generator", "generator", "planta de luz", "generador"],
    "smart_home": ["smart home", "casa inteligente", "domotica"],
    "security_24_7": ["24/7 security", "security 24/7", "seguridad 24/7", "vigilancia 24/7"],
}

# The fixed checklist of canonical amenity categories (ordered). The LLM maps
# any mentioned feature to the closest category in this list, so variants
# collapse into one comparable category.
CANONICAL_AMENITIES: list[str] = list(AMENITY_SYNONYMS.keys())

# Build a lookup: synonym (lowercased) -> canonical value.
_AMENITY_LOOKUP: dict[str, str] = {}
for _canonical, _syns in AMENITY_SYNONYMS.items():
    for _s in _syns:
        _AMENITY_LOOKUP[_s] = _canonical


def canonical_amenity(text: str) -> str | None:
    """Map a free-text amenity (EN/ES) to a canonical value.

    Returns the canonical value if matched (case-insensitive), else None.
    """
    if not text:
        return None
    key = text.strip().lower()
    return _AMENITY_LOOKUP.get(key)


def normalize_amenities(amenities: list[str]) -> list[str]:
    """Canonicalize a list of amenities.

    Applies `canonical_amenity` to each, drops None, dedupes, preserves order.
    """
    out: list[str] = []
    seen: set[str] = set()
    for a in amenities or []:
        canon = canonical_amenity(a)
        if canon is None or canon in seen:
            continue
        seen.add(canon)
        out.append(canon)
    return out


# How a site names a canonical amenity, in English and Spanish. A fixed table,
# not a translation: the record stores the key, every site prints the same words.
AMENITY_LABELS: dict[str, tuple[str, str]] = {
    "pool": ("Pool", "Alberca"),
    "gym": ("Gym", "Gimnasio"),
    "spa": ("Spa", "Spa"),
    "sauna": ("Sauna / steam room", "Sauna / temazcal"),
    "rooftop": ("Rooftop", "Rooftop"),
    "beach_club": ("Beach club", "Club de playa"),
    "cenote": ("Cenote", "Cenote"),
    "parking": ("Parking", "Estacionamiento"),
    "security": ("Security", "Seguridad"),
    "elevator": ("Elevator", "Elevador"),
    "jacuzzi": ("Jacuzzi", "Jacuzzi"),
    "yoga": ("Yoga area", "Área de yoga"),
    "restaurant": ("Restaurant / bar", "Restaurante / bar"),
    "outdoor_kitchen": ("Outdoor kitchen", "Cocina exterior"),
    "private_garden": ("Garden", "Jardín"),
    "terrace": ("Terrace", "Terraza"),
    "co_working": ("Co-working", "Coworking"),
    "bbq": ("BBQ area", "Asadores"),
    "kids_area": ("Kids' area", "Área infantil"),
    "concierge": ("Concierge", "Concierge"),
    "laundry": ("Laundry", "Lavandería"),
    "storage": ("Storage", "Bodega"),
    "pet_friendly": ("Pet friendly", "Pet friendly"),
    "wifi": ("Wi-Fi", "Wi-Fi"),
    "air_conditioning": ("Air conditioning", "Aire acondicionado"),
    "furnished": ("Furnished", "Amueblado"),
    "ocean_view": ("Ocean view", "Vista al mar"),
    "jungle_view": ("Jungle view", "Vista a la selva"),
    "golf": ("Golf", "Golf"),
    "tennis": ("Tennis court", "Cancha de tenis"),
    "paddle": ("Padel court", "Cancha de pádel"),
    "cinema": ("Cinema room", "Sala de cine"),
    "lounge": ("Lounge / lobby", "Lounge / lobby"),
    "fire_pit": ("Fire pit", "Fogatero"),
    "hammock": ("Hammock area", "Zona de hamacas"),
    "bike_storage": ("Bike storage", "Biciestacionamiento"),
    "ev_charging": ("EV charging", "Carga para autos eléctricos"),
    "water_treatment": ("Water treatment", "Tratamiento de agua"),
    "solar": ("Solar panels", "Paneles solares"),
    "backup_generator": ("Backup generator", "Planta de luz"),
    "smart_home": ("Smart home", "Casa inteligente"),
    "security_24_7": ("24/7 security", "Seguridad 24/7"),
}


def amenity_labels(amenities) -> tuple[list[str], list[str]]:
    """English and Spanish labels for amenity keys, in order, without repeats.

    A value that is not a canonical key is mapped through `canonical_amenity`;
    one that still has no category is left out rather than printed in the
    source's own words on both pages.
    """
    english: list[str] = []
    spanish: list[str] = []
    seen: set[str] = set()
    for value in amenities or []:
        key = str(value or "").strip()
        key = key if key in AMENITY_LABELS else canonical_amenity(key)
        if not key or key in seen or key not in AMENITY_LABELS:
            continue
        seen.add(key)
        english.append(AMENITY_LABELS[key][0])
        spanish.append(AMENITY_LABELS[key][1])
    return english, spanish


# ── Property type ──────────────────────────────────────────────────────────

# The catalogue stores property type as the source wrote it: `Condo`, `Casas`,
# `Villa`, `Town`. Consumers filter on the value, so the observed strings have to
# collapse to one shared vocabulary rather than each adapter reinterpreting
# them. `Town` is the source's shorthand for a townhouse, not a municipality.
PROPERTY_TYPE_SYNONYMS: dict[str, list[str]] = {
    "condo": ["condo", "condos", "condominium", "apartment", "apartments",
              "departamento", "departamentos", "depto", "flat"],
    "house": ["house", "houses", "casa", "casas", "single family",
              "residencia", "residencias"],
    "villa": ["villa", "villas"],
    "townhouse": ["townhouse", "town house", "townhouses", "town",
                  "adosada", "adosado"],
    "land": ["land", "lot", "lots", "terreno", "terrenos", "lote"],
    "commercial": ["commercial", "local comercial", "retail", "office",
                   "oficina", "oficinas"],
}

CANONICAL_PROPERTY_TYPES: list[str] = list(PROPERTY_TYPE_SYNONYMS.keys())

_PROPERTY_TYPE_LOOKUP: dict[str, str] = {}
for _canonical_type, _type_syns in PROPERTY_TYPE_SYNONYMS.items():
    for _synonym in _type_syns:
        _PROPERTY_TYPE_LOOKUP[_synonym] = _canonical_type


def canonical_property_type(text: str | None) -> str | None:
    """Map an observed property type (EN/ES) to the shared vocabulary.

    Returns None for a value the vocabulary does not know. An unknown value is
    left for review; guessing "condo" from an unfamiliar string is how a
    townhouse becomes a condo in a filter.
    """
    key = str(text or "").strip().lower()
    if not key:
        return None
    return _PROPERTY_TYPE_LOOKUP.get(key)


# ── Delivery ───────────────────────────────────────────────────────────────

# Spanish + English month abbreviations -> month number (1-12).
_MONTHS: dict[str, int] = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12,
    "jan": 1, "apr": 4, "aug": 8, "sept": 9, "dec": 12,
}

# Matches month-year like "may-2026", "dic-2025", "jun-2027", "ene-2026".
_MONTH_YEAR_RE = re.compile(r"\b([a-z]{3,4})[-/.\s](\d{4})\b", re.IGNORECASE)
# Matches full ISO dates like "2026-05-01" or "2026-05".
_FULL_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})(?:-(\d{1,2}))?\b")

# Delivery statuses.
READY = "ready"
UNDER_CONSTRUCTION = "under_construction"
PRE_SALE = "pre_sale"


def _status_for_date(iso_date: str) -> str:
    """Derive delivery status from an ISO date vs today (UTC)."""
    today = datetime.now(timezone.utc).date()
    try:
        d = datetime.fromisoformat(iso_date).date()
    except ValueError:
        return PRE_SALE
    return READY if d <= today else UNDER_CONSTRUCTION


def parse_delivery(raw: str | None) -> tuple[str | None, str | None]:
    """Parse a raw delivery string into (iso_date, delivery_status).

    - "Inmediata" / "now" / "inmediata" -> (None, "ready")
    - month-year like "may-2026" -> ISO date "YYYY-MM-01" + status vs today
      (past -> "ready", future -> "under_construction")
    - full dates -> ISO date + status
    - no date / explicitly pre-sale -> (None, "pre_sale")
    - empty input -> (None, None)
    """
    if not raw:
        return None, None

    text = raw.strip()
    if not text:
        return None, None

    low = text.lower()

    # Explicit "ready now" markers.
    if low in {"inmediata", "now", "inmediato", "ready", "listo", "disponible"}:
        return None, READY

    # Explicit pre-sale marker.
    if "pre-sale" in low or "preventa" in low or "pre sale" in low:
        return None, PRE_SALE

    # Full ISO date first (more specific).
    m = _FULL_DATE_RE.search(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)
        iso = f"{year:04d}-{month:02d}-{day:02d}"
        return iso, _status_for_date(iso)

    # Month-year abbreviation.
    m = _MONTH_YEAR_RE.search(text)
    if m:
        month = _MONTHS.get(m.group(1).lower())
        year = int(m.group(2))
        if month:
            iso = f"{year:04d}-{month:02d}-01"
            return iso, _status_for_date(iso)

    # No date found.
    return None, PRE_SALE


# ── Price ──────────────────────────────────────────────────────────────────

def normalize_price(amount: float | None, currency_code: str | None) -> tuple[float | None, str | None]:
    """Normalize a single price to (amount_orig, currency_orig).

    MXN is the default currency. If the currency is None/empty/unknown it
    defaults to "MXN". If a supported currency is given it is kept as-is.
    Unsupported currencies default to "MXN". The caller decides MXN-vs-USD
    preference across a price list.
    """
    cur = (currency_code or "").strip().upper()
    if not cur or cur not in currency.SUPPORTED:
        cur = "MXN"
    return amount, cur


# ── Price range parsing (deterministic) ────────────────────────────────────

# Currency tokens (EN/ES) that may appear next to a price. Ordered so longer
# tokens match first (e.g. "MXN" before "M", "USD" before "US").
_CURRENCY_TOKENS: list[tuple[str, str]] = [
    ("mexican pesos", "MXN"), ("pesos mexicanos", "MXN"), ("pesos", "MXN"),
    ("mxn", "MXN"), ("mx$", "MXN"), ("usd", "USD"), ("dlls", "USD"),
    ("dolares", "USD"), ("dólares", "USD"), ("dollars", "USD"), ("us$", "USD"),
    ("cad", "CAD"), ("canadian", "CAD"), ("eur", "EUR"), ("euros", "EUR"),
    ("€", "EUR"), ("$", None),  # bare $ is ambiguous — resolved below
]

# Currency symbols that unambiguously map to a currency.
_SYMBOL_CURRENCY = {"$": None, "€": "EUR", "C$": "CAD", "US$": "USD", "MX$": "MXN"}

# A price number: 1,234,567 or 1234567 or 1.5 (millions) — with optional
# thousands separators. We capture the raw digits for later cleaning.
_PRICE_NUM_RE = re.compile(r"\d[\d,]*\.?\d*")

# Currency code/symbol that appears immediately before or after a price number.
_CURRENCY_BEFORE_RE = re.compile(r"(?i)(mxn|usd|cad|eur|mx\$|us\$|c\$|\$|€|dlls|pesos|dolares|dólares|dollars|euros)\s*$")
_CURRENCY_AFTER_RE = re.compile(r"^\s*(?i)(mxn|usd|cad|eur|mx\$|us\$|c\$|\$|€|dlls|pesos|dolares|dólares|dollars|euros)")


def _clean_number(raw: str) -> float:
    """Convert a raw price token like '1,234,567' or '1.5' to a float.

    Handles both comma-thousands (1,234,567) and dot-decimal (1.5 million).
    A single trailing dot is dropped; a single comma is treated as a
    thousands separator.
    """
    s = raw.strip()
    if not s:
        return 0.0
    # Drop trailing separators.
    s = s.rstrip(".,")
    if "," in s and "." in s:
        # Mixed: assume comma = thousands, dot = decimal (e.g. 1,234.56).
        s = s.replace(",", "")
    elif "," in s:
        # Only commas: could be thousands (1,234) or decimal (1,5 in ES).
        # If there's exactly one comma and it's followed by 1-2 digits and
        # the integer part is small, treat as decimal; else thousands.
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2 and len(parts[0]) <= 3:
            s = parts[0] + "." + parts[1]
        else:
            s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _detect_currency(price_range: str) -> tuple[str, bool]:
    """Detect the currency from a price_range string.

    Returns (currency_code, explicit) where `explicit` is True only when the
    currency was explicitly stated in the string (e.g. "USD", "MXN", "pesos",
    "$"). When `explicit` is False, the currency is a best-effort guess and
    the caller should prefer the LLM's `currency` field (which reads document
    context) over this heuristic.

    Returns a supported currency code (MXN/USD/CAD/EUR) or "MXN" as the
    default when no explicit currency is found.
    """
    if not price_range:
        return "MXN", False
    low = price_range.lower()

    # Explicit currency codes/symbols anywhere in the string.
    for token, code in _CURRENCY_TOKENS:
        if token in low:
            if code is not None:
                return code, True
            # Bare "$" — ambiguous symbol. It IS an explicit currency marker
            # (the author chose to write $), but the specific currency is
            # unknown. Treat as explicit-but-unspecified so the caller can
            # consult the LLM field; fall back to a scale heuristic.
            nums = [float(x.replace(",", "")) for x in _PRICE_NUM_RE.findall(price_range)]
            if nums and max(nums) >= 2_000_000:
                return "MXN", False
            return "USD", False

    # No explicit currency — default to MXN (the catalog's default currency).
    return "MXN", False


def parse_price_range(price_range: str | None) -> dict:
    """Deterministically parse a price_range string into structured parts.

    Returns:
        {
          "raw": str | None,          # original string
          "min": float | None,        # lowest price found
          "max": float | None,        # highest price found
          "currency": str,            # MXN/USD/CAD/EUR (default MXN)
          "currency_explicit": bool,  # True if currency was stated in the string
          "has_price": bool,          # whether any price was found
        }

    Handles:
      - 'from 429,000 USD'            -> min=max=429000, currency=USD, explicit=True
      - '2,000,000 - 2,500,000 MXN'   -> min=2M, max=2.5M, currency=MXN, explicit=True
      - '450,000 - 1,200,000'         -> min=450k, max=1.2M, currency=MXN, explicit=False
      - 'from $450,000'               -> min=max=450k, currency=USD, explicit=False
      - None / ''                     -> all None, has_price=False
    """
    if not price_range:
        return {"raw": price_range, "min": None, "max": None,
                "currency": "MXN", "currency_explicit": False, "has_price": False}

    currency_code, explicit = _detect_currency(price_range)
    nums = [_clean_number(m) for m in _PRICE_NUM_RE.findall(price_range)]
    # Handle "1.5M" / "2.2M" / "1.5 million" shorthand (multiply by 1e6).
    for m in re.finditer(r"(\d[\d,]*\.?\d*)\s*[mM](?:illion)?\b", price_range):
        nums.append(_clean_number(m.group(1)) * 1_000_000)
    # Drop implausible prices (e.g. a year like 2026, or a tiny number that
    # is clearly not a price). Keep numbers >= 10,000 (real-estate prices).
    prices = [n for n in nums if n >= 10_000]
    if not prices:
        return {"raw": price_range, "min": None, "max": None,
                "currency": currency_code, "currency_explicit": explicit,
                "has_price": False}

    return {
        "raw": price_range,
        "min": min(prices),
        "max": max(prices),
        "currency": currency_code,
        "currency_explicit": explicit,
        "has_price": True,
    }


# ── Location ───────────────────────────────────────────────────────────────

# Known Riviera Maya area names (case-insensitive). Kept simple per spec.
_AREA_NAMES = [
    "tulum", "playa del carmen", "puerto aventuras", "akumal", "cancun",
    "riviera maya", "cancún", "tulum beach", "xcaret", "puerto morelos",
    "isla mujeres", "holbox", "bacalar", "mahahual", "chemuyil",
]

# Optional region/zone suffix, e.g. "Region 10", "Centro", "Aldea Zama".
# Zone words must start with an uppercase letter or digit (case-sensitive) so
# we stop at the next lowercase word (e.g. "Centro is the heart" -> "Centro").
# Only the area-name alternation is matched case-insensitively.
_AREA_ALT = "|".join(re.escape(a) for a in _AREA_NAMES)
_LOCATION_RE = re.compile(
    r"(?i:" + _AREA_ALT + r")(?:,\s*[A-Z0-9][A-Za-z0-9]*(?:\s+[A-Z0-9][A-Za-z0-9]*)*)?"
)


def extract_location_raw(text: str | None) -> str | None:
    """Extract a location string from brochure text, as written (trimmed).

    Matches known Riviera Maya area names with an optional region/zone suffix.
    Returns None if no location is found.
    """
    if not text:
        return None
    m = _LOCATION_RE.search(text)
    if not m:
        return None
    return m.group(0).strip()


# ── Listing type ───────────────────────────────────────────────────────────
# Classification, not extraction: these read a label an operator or a source
# already stated. They lived in `extract_info`, which forced every consumer that
# needed to name a listing's category to import the document extractor. Moving
# them here is what lets the publish path import nothing that extracts
# (docs/ARCHITECTURE.md §4.1).

_PRESALE_LISTING_RE = re.compile(
    r"\b(?:pre[\s-]?sale|pre[\s-]?venta|preventa|off[\s-]?plan)\b",
    re.IGNORECASE,
)
_RESALE_LISTING_RE = re.compile(
    r"\b(?:re[\s-]?sale|reventa|reventas|second[\s-]?hand|pre[\s-]?owned|"
    r"used\s+(?:home|house|condo|condominium|apartment|property)|"
    r"propiedad\s+usada|de\s+segunda\s+mano)\b",
    re.IGNORECASE,
)

DEFAULT_LISTING_TYPE = "Presale"


def normalize_listing_type(value: object) -> str | None:
    """Normalize known sale-listing labels without guessing from delivery."""
    text = " ".join(str(value or "").strip().casefold().split())
    if not text:
        return None
    if _PRESALE_LISTING_RE.search(text) or text in {
        "preventa", "pre venta", "presale", "pre sale", "pre-sale",
    }:
        return "Presale"
    if _RESALE_LISTING_RE.search(text) or text in {"resale", "re sale", "re-sale"}:
        return "Resale"
    # A completed development still selling its own unsold units as new. It is not
    # a presale (nothing is being built) and not a resale (no owner is selling), and
    # the live site already carries it as its own state, `for-sale`.
    if text in {
        "forsale", "for sale", "for-sale", "completed", "ready", "delivered",
        "entregado", "inmediata", "entrega inmediata", "move in ready",
    }:
        return "ForSale"
    if text in {"development", "new development", "new build", "new construction"}:
        return "Development"
    if text in {"rental", "rent", "for rent", "long term rental", "short term rental"}:
        return "Rental"
    return None


def resolve_listing_type(value: object, *, default: str | None = None) -> str | None:
    """Return the listing type used for copy, defaulting to presale.

    Operators treat a listing with no presale/rental/resale category as a
    presale. Anything the source does state is preserved; only an unclassified
    value (or the non-sale "Development" label) falls back to the default.
    """
    normalized = normalize_listing_type(value)
    if normalized in {"Presale", "Resale", "Rental", "ForSale"}:
        return normalized
    resolved_default = normalize_listing_type(default or DEFAULT_LISTING_TYPE)
    return resolved_default if resolved_default in {"Presale", "Resale", "Rental"} else normalized
