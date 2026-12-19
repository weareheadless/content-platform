"""MCP-first city catalogue for the weekly city research.

This module is the *provider* side of the boundary:

    MCP catalog (facts) ──► weekly research ──► research packet
                                                     │
                                        ┌────────────┴────────────┐
                                        ▼                         ▼
                                  Wix adapter                Casamigo adapter
                                (city guides + blog)      (market desk / pages)

It reads only the MCP SQLite catalog.  It never calls Webflow, the Casamigo
Payload API or Wix: those are consumers, and reading them here would make the
research depend on a tenant's rendering state.

The shortlist rows it returns are shaped for
``reaiupdate.webflow.city_brochure_selector.normalize_listing``.  Only listings
that can actually be published are returned (public route, image, price and a
current catalogue timestamp); an empty list is a legitimate "no current
inventory in this city" state, not a source failure.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

DEFAULT_MCP_DB = Path("/MCP/data/mcp_catalog.db")
DEFAULT_EXCHANGE_RATES = Path("/MCP/data/exchange_rates.json")
PROPERTY_BASE_URL = "https://www.casamigo.net/property"
DEFAULT_MAX_AGE_DAYS = 30

# The tracked weekly cities.  ``city_key`` makes "Cancún" and "Cancun" the
# same provider city; the display name keeps the catalog's accented form.
TRACKED_CITIES = (
    "Akumal",
    "Bacalar",
    "Cozumel",
    "Puerto Aventuras",
    "Puerto Morelos",
    "Tulum",
    "Playa del Carmen",
    "Cancún",
)

_PRICE_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def city_key(value: Any) -> str:
    """Accent- and case-insensitive city identity ('Cancún' == 'Cancun')."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.casefold().split())


def _slug(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-") or "city"


def _iso(value: Any) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _age_days(value: Any, now: datetime) -> float | None:
    parsed = _iso(value)
    if not parsed:
        return None
    return (now - datetime.fromisoformat(parsed.replace("Z", "+00:00"))).total_seconds() / 86400


def _connect(db_path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _rates(path: Path) -> dict[str, float]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return {
            str(key).upper(): float(value)
            for key, value in (payload.get("rates") or {}).items()
            if isinstance(value, (int, float))
        }
    except (OSError, ValueError):
        return {}


def _to_usd(amount: float, currency: str, rates: Mapping[str, float]) -> float | None:
    currency = (currency or "USD").upper()
    if currency == "USD":
        return amount
    rate = rates.get(currency)
    return amount / rate if rate else None


def _price(text: Any, currency: Any, rates: Mapping[str, float]) -> tuple[float | None, float | None]:
    """Parse a source price range and convert it to the shortlist's USD unit."""
    raw = str(text or "")
    numbers = [
        float(match.replace(",", ""))
        for match in _PRICE_NUMBER_RE.findall(raw)
        if float(match.replace(",", "")) > 0
    ]
    if not numbers:
        return None, None
    code = str(currency or "").upper()
    if not code:
        for candidate in ("USD", "MXN", "CAD", "EUR"):
            if candidate in raw.upper():
                code = candidate
                break
    converted = [value for value in (_to_usd(number, code, rates) for number in numbers) if value]
    if not converted:
        return None, None
    return min(converted), max(converted)


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    try:
        parsed = json.loads(str(value or ""))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def list_cities(
    db_path: str | Path = DEFAULT_MCP_DB,
    requested: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the tracked cities that exist in the MCP catalog.

    ``requested`` narrows the list; an unknown requested city raises so a typo
    cannot silently shrink the weekly run.
    """
    connection = _connect(db_path)
    try:
        brief_names = [
            str(row["city_name"]).strip()
            for row in connection.execute("SELECT city_name FROM city_briefs ORDER BY city_name")
            if str(row["city_name"] or "").strip()
        ]
        location_names = [
            str(row["location"]).strip()
            for row in connection.execute(
                """SELECT DISTINCT location FROM developments
                   WHERE lifecycle_state='active' AND location IS NOT NULL AND location != ''"""
            )
            if str(row["location"] or "").strip()
        ]
    finally:
        connection.close()

    known: dict[str, str] = {}
    for name in (*location_names, *brief_names, *TRACKED_CITIES):
        known.setdefault(city_key(name), name)

    wanted = [str(value).strip() for value in requested or () if str(value).strip()]
    if not wanted:
        wanted = list(TRACKED_CITIES)

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    missing: list[str] = []
    for name in wanted:
        key = city_key(name)
        canonical = known.get(key)
        if not canonical:
            missing.append(name)
            continue
        if key in seen:
            continue
        seen.add(key)
        rows.append({"id": f"mcp:{_slug(canonical)}", "name": canonical, "slug": _slug(canonical)})
    if missing:
        raise SystemExit(f"cities not present in the MCP catalog: {', '.join(missing)}")
    return rows


def _latest_revisions(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = connection.execute(
        """SELECT dev_slug, payload_json, created_at, published_at, rowid
           FROM publication_revisions
           WHERE target='mcp' AND status='succeeded'
           ORDER BY rowid ASC"""
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        latest[str(row["dev_slug"])] = {
            "payload": _json_object(row["payload_json"]),
            "created_at": row["created_at"],
            "published_at": row["published_at"],
        }
    return latest


def public_slugs(db_path: str | Path = DEFAULT_MCP_DB) -> dict[str, str]:
    """``{dev_slug: public route slug}`` for every development in the catalog."""
    connection = _connect(db_path)
    try:
        return _public_slugs(connection)
    finally:
        connection.close()


def _public_slugs(connection: sqlite3.Connection) -> dict[str, str]:
    """The site's public route slug for a development.

    The new Casamigo site preserved the exported product routes, and the MCP
    catalog already stores that slug in its own tenant draft.  This is a local
    catalog read, not a Webflow API call.
    """
    rows = connection.execute(
        """SELECT p.dev_slug, p.effective_payload_json, p.revision
           FROM publication_drafts p
           WHERE p.target='webflow' AND p.revision=(
               SELECT MAX(q.revision) FROM publication_drafts q
               WHERE q.dev_slug=p.dev_slug AND q.target='webflow')"""
    ).fetchall()
    slugs: dict[str, str] = {}
    for row in rows:
        fields = _json_object(row["effective_payload_json"]).get("fields") or {}
        slug = str((fields or {}).get("slug") or "").strip()
        if slug:
            slugs[str(row["dev_slug"])] = slug
    return slugs


def _price_sqm(connection: sqlite3.Connection) -> dict[str, float]:
    """Served ``general`` price/m² per development (plan §3 / step 4).

    Only the newest current list of the repaired reader counts; a development
    with no current priced list, or whose list states no ``general`` figure, is
    absent.
    """
    try:
        from reaiupdate.lib import served_price
    except ImportError:
        from lib import served_price
    values: dict[str, float] = {}
    for slug, row in served_price.served_rows(connection).items():
        try:
            value = float(row.get("general"))
        except (TypeError, ValueError):
            continue
        if value > 0:
            values[slug] = value
    return values


def city_listings(
    city_name: str,
    *,
    db_path: str | Path = DEFAULT_MCP_DB,
    now: Any = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    exchange_rates: str | Path = DEFAULT_EXCHANGE_RATES,
    image_limit: int = 1,
) -> list[dict[str, Any]]:
    """Return publishable MCP developments for one city as shortlist rows.

    A row is returned only when the provider can support the public contract:
    a canonical Casamigo route, an https image, a price (or an explicit price
    on request) and a catalogue timestamp inside the freshness window.
    """
    reference = datetime.fromisoformat(str(now).replace("Z", "+00:00")) if now else datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    rates = _rates(Path(exchange_rates))
    target = city_key(city_name)

    from reaiupdate.lib import sql_source  # local import keeps the module import cheap

    connection = _connect(db_path)
    try:
        developments = connection.execute(
            """SELECT slug, name, location, zone, property_type, lifecycle_state,
                      last_verified, updated_at
               FROM developments
               WHERE lifecycle_state='active' AND location IS NOT NULL"""
        ).fetchall()
        revisions = _latest_revisions(connection)
        slugs = _public_slugs(connection)
        pps = _price_sqm(connection)
    finally:
        connection.close()

    rows: list[dict[str, Any]] = []
    for development in developments:
        if city_key(development["location"]) != target:
            continue
        slug = str(development["slug"] or "").strip()
        if not slug:
            continue
        revision = revisions.get(slug) or {}
        payload = revision.get("payload") or {}
        structured = payload.get("structured") if isinstance(payload.get("structured"), Mapping) else {}
        currency = structured.get("currency") or (payload.get("development") or {}).get("currency")
        minimum, maximum = _price(structured.get("price_range"), currency, rates)
        if minimum is None:
            continue
        public_slug = slugs.get(slug)
        if not public_slug:
            continue
        images = sql_source.dev_images(slug, limit=image_limit)
        if not images:
            continue
        updated = _iso(development["last_verified"]) or _iso(development["updated_at"]) or _iso(revision.get("created_at"))
        age = _age_days(updated, reference)
        if age is None or age > max_age_days or age < -1:
            continue
        row: dict[str, Any] = {
            "id": slug,
            "slug": slug,
            "name": str(development["name"] or slug),
            "location": str(development["location"]),
            "neighborhood": str(development["zone"] or "Unspecified"),
            "development_name": str(development["name"] or slug),
            "listing-url": f"{PROPERTY_BASE_URL}/{public_slug}",
            "main-image": {"url": images[0], "alt": f"{development['name'] or slug} in {city_name}"},
            "price_usd_min": minimum,
            "price_usd_max": maximum,
            "price_source": "mcp_catalog_price_range",
            "last_updated": updated,
            "published": True,
            "isDraft": False,
            "isArchived": False,
        }
        if pps.get(slug):
            row["price_per_sqm"] = pps[slug]
        rows.append(row)
    return rows
