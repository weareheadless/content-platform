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

# Canonical amenity vocabulary. Each canonical value maps to its EN/ES synonyms
# (lowercased). Matching is case-insensitive.
AMENITY_SYNONYMS: dict[str, list[str]] = {
    "pool": ["pool", "swimming pool", "infinity pool", "alberca", "piscina"],
    "gym": ["gym", "fitness center", "gimnasio"],
    "spa": ["spa"],
    "rooftop": ["rooftop", "roof terrace", "azotea", "terraza"],
    "beach_club": ["beach club", "club de playa"],
    "parking": ["parking", "garage", "estacionamiento"],
    "security": ["security", "gated", "seguridad", "vigilancia"],
    "elevator": ["elevator", "lift", "elevador"],
    "jacuzzi": ["jacuzzi", "hot tub"],
    "yoga": ["yoga"],
    "restaurant": ["restaurant", "bar", "restaurante"],
}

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
