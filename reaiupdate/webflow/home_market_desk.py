"""Public-safe buyer-discovery projection from Pulse and City Brief packages."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import html
import json
import re
import unicodedata
from typing import Any, Mapping
from urllib.parse import unquote, urlparse


HOME_CITIES = (
    ("Playa del Carmen", "playa-del-carmen"),
    ("Tulum", "tulum"),
    ("Cancún", "cancun"),
    ("Puerto Morelos", "puerto-morelos"),
    ("Cozumel", "cozumel"),
    ("Bacalar", "bacalar"),
)
MAX_BRIEF_AGE_DAYS = 14

# The exported site's images now live on the tenant's own data host. The city
# packages are generated from the catalog, which can still carry the old
# Webflow CDN URL, so the public projection emits the self-hosted equivalent.
WEBFLOW_CDN = "https://cdn.prod.website-files.com"
SELF_HOSTED_ASSETS = "https://static.casamigo.net/assets/casamigo/webflow"


def self_hosted_html(value: str) -> str:
    """Rewrite Webflow CDN asset URLs embedded in generated article HTML."""
    if not value or WEBFLOW_CDN not in value:
        return value

    def replace(match: re.Match) -> str:
        rest = match.group(1) or ""
        path = unquote(rest.split("?", 1)[0]).lstrip("/")
        return f"{SELF_HOSTED_ASSETS}/{path}" if path else SELF_HOSTED_ASSETS

    return re.sub(r"https://cdn\.prod\.website-files\.com(/[^\s\"'<>),&]+)?", replace, value)


def self_hosted_gallery(gallery: Any) -> Any:
    """Apply the asset mapping to a gallery list without changing its shape."""
    if not isinstance(gallery, list):
        return gallery
    mapped = []
    for entry in gallery:
        if isinstance(entry, str):
            mapped.append(self_hosted_image(entry))
        elif isinstance(entry, dict):
            mapped.append({**entry, "url": self_hosted_image(str(entry.get("url", "")))})
        else:
            mapped.append(entry)
    return mapped


def self_hosted_image(url: str) -> str:
    """Map a Webflow CDN asset URL to the mirrored copy; leave others alone."""
    parsed = urlparse(url)
    if f"{parsed.scheme}://{parsed.netloc}" != WEBFLOW_CDN:
        return url
    path = unquote(parsed.path).lstrip("/")
    return f"{SELF_HOSTED_ASSETS}/{path}" if path else url


def _time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clean(value: Any, limit: int = 1000) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        value = value.get("text") or value.get("claim") or value.get("summary") or ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]*>", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _city_key(value: Any) -> str:
    text = unicodedata.normalize("NFKD", _clean(value).casefold())
    return "".join(character for character in text if not unicodedata.combining(character))


def _claims(value: Any, limit: int = 2) -> list[str]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        text = _clean(item, 350)
        if text:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def _listing(item: Mapping[str, Any]) -> dict[str, Any] | None:
    url = str(item.get("public_url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower().removeprefix("www.") != "casamigo.net":
        return None
    image = self_hosted_image(str(item.get("image_url") or "").strip())
    if urlparse(image).scheme != "https":
        return None
    name = _clean(item.get("development_name"), 120)
    if not name:
        return None
    minimum, maximum = item.get("price_usd_min"), item.get("price_usd_max")
    try:
        minimum = float(minimum) if minimum not in (None, "") else None
        maximum = float(maximum) if maximum not in (None, "") else None
    except (TypeError, ValueError):
        minimum = maximum = None
    if minimum is not None and minimum <= 0:
        minimum = None
    if maximum is not None and maximum <= 0:
        maximum = None
    if minimum is not None and maximum is not None and minimum > maximum:
        minimum, maximum = maximum, minimum
    raw_change = _clean(item.get("change_label"), 40)
    brief_label = {
        "New this week": "New to this brief",
        "Updated": "Updated in this brief",
    }.get(raw_change, "")
    return {
        "id": _clean(item.get("property_listing_id"), 80),
        "name": name,
        "url": url,
        "image_url": image,
        "image_alt": _clean(item.get("image_alt"), 240) or f"{name} property image",
        "neighborhood": _clean(item.get("neighborhood"), 100),
        "price_usd_min": minimum,
        "price_usd_max": maximum,
        "pricing_on_request": bool(item.get("pricing_on_request")),
        "price_source": _clean(item.get("price_source"), 80),
        "last_updated": _clean(item.get("last_updated"), 40),
        "brief_label": brief_label,
        "editorial_category": _clean(item.get("opportunity_category"), 60),
    }


def build_home_market_desk(
    packages: Mapping[str, Mapping[str, Any]],
    run_summary: Mapping[str, Any],
    pulse: Mapping[str, Any],
    *,
    now: Any = None,
) -> dict[str, Any]:
    """Build the limited, buyer-oriented home payload from the actual products."""
    reference = _time(now) or datetime.now(timezone.utc)
    results = {
        str(item.get("slug") or ""): item
        for item in run_summary.get("results", [])
        if isinstance(item, Mapping)
    }
    failed = {
        str(item.get("slug") or "")
        for item in run_summary.get("failed", [])
        if isinstance(item, Mapping)
    }
    pulse_metrics = pulse.get("metrics") if isinstance(pulse.get("metrics"), list) else []
    cities = []

    for default_name, slug in HOME_CITIES:
        package = packages.get(slug)
        if not isinstance(package, Mapping):
            cities.append({"city": default_name, "slug": slug, "brief_status": "missing", "listings": [], "neighborhoods": [], "pulse_metrics": []})
            continue

        city = package.get("city") if isinstance(package.get("city"), Mapping) else {}
        research = package.get("research") if isinstance(package.get("research"), Mapping) else {}
        manifest = package.get("research_manifest") if isinstance(package.get("research_manifest"), Mapping) else {}
        availability = package.get("availability") if isinstance(package.get("availability"), Mapping) else {}
        metrics = package.get("metrics") if isinstance(package.get("metrics"), Mapping) else {}
        validation = package.get("validation") if isinstance(package.get("validation"), Mapping) else {}
        run = results.get(slug, {})
        as_of = _time(package.get("as_of"))
        age_days = max(0, (reference - as_of).days) if as_of else None
        research_status = str(research.get("research_status") or manifest.get("status") or "missing")
        publication_ready = bool(validation.get("publication_ready", run.get("publication_ready", False)))
        # Status describes the package, not the last run's exit code: a targeted
        # recovery writes a fresh package without rewriting the weekly summary,
        # and a run can fail after a city was already published.
        fresh = age_days is not None and age_days <= MAX_BRIEF_AGE_DAYS
        usable = fresh and research_status == "grounded" and publication_ready
        if usable:
            status = "current"
        elif slug in failed or run.get("status") == "failed":
            status = "refresh_failed"
        elif not fresh:
            status = "stale"
        else:
            status = "unverified"

        city_pulse = []
        for metric in pulse_metrics:
            if not isinstance(metric, Mapping) or metric.get("scope") != "city":
                continue
            if _city_key(metric.get("city")) != _city_key(city.get("name") or default_name):
                continue
            city_pulse.append({
                key: metric.get(key)
                for key in (
                    "currency", "unit_type", "median_price_sqm", "p25_price_sqm", "p75_price_sqm",
                    "development_count", "total_developments", "fresh_development_count",
                    "carried_forward_development_count", "trend_state", "matched_developments",
                    "change_percent",
                )
            })
            if city_pulse[-1].get("trend_state") != "directional" or int(city_pulse[-1].get("matched_developments") or 0) < 3:
                city_pulse[-1]["change_percent"] = None

        median_metric = metrics.get("median_price_sqm") if isinstance(metrics.get("median_price_sqm"), Mapping) else {}
        priced = availability.get("priced_developments")
        total = availability.get("total_developments")
        coverage_pct = round((float(priced) / float(total)) * 100) if isinstance(priced, (int, float)) and isinstance(total, (int, float)) and total > 0 else None

        neighborhoods = []
        for row in package.get("neighborhoods") or []:
            if not isinstance(row, Mapping):
                continue
            currency = _clean(row.get("price_sqm_currency"), 10)
            neighborhoods.append({
                "name": _clean(row.get("name"), 80),
                "signal": _clean(row.get("signal"), 60),
                "price_sqm": row.get("median_price_sqm") if currency else None,
                "currency": currency or None,
                "observation_count": row.get("observation_count"),
            })
            if len(neighborhoods) >= 3:
                break

        # Two weekly runs (14 days) of slack: one missed Monday must not hide a
        # city that still has a grounded, published package.
        listings = []
        if usable:
            for item in package.get("shortlist") or []:
                if isinstance(item, Mapping) and (safe := _listing(item)):
                    listings.append(safe)
                if len(listings) == 4:
                    break

        cities.append({
            "city": _clean(city.get("name") or default_name, 100),
            "slug": slug,
            "as_of": _clean(package.get("as_of"), 40),
            "age_days": age_days,
            "brief_status": status,
            "market_state": _clean(package.get("market_state") or research.get("market_state"), 80),
            "thesis": _clean(research.get("market_thesis") or research.get("investment_position"), 900),
            "tailwinds": _claims(research.get("tailwinds"), 2),
            "headwinds": _claims(research.get("headwinds"), 2),
            "research_confidence": _clean(manifest.get("confidence") or research.get("confidence"), 30),
            "research_source_count": manifest.get("source_count") or research.get("source_count"),
            "grounding_source_count": manifest.get("grounding_source_count") or research.get("grounding_source_count"),
            "known_gaps": _claims(research.get("gaps"), 2),
            "pricing_coverage": {"priced": priced, "total": total, "percent": coverage_pct},
            "city_median_price_sqm": {
                "value": median_metric.get("value"),
                "currency": median_metric.get("currency"),
                "unit": median_metric.get("unit"),
            },
            "pulse_metrics": city_pulse,
            "neighborhoods": neighborhoods,
            "listings": listings,
            "browse_url": "https://www.casamigo.net/properties",
        })

    coverage = pulse.get("coverage") if isinstance(pulse.get("coverage"), Mapping) else {}
    return {
        "schema_version": 1,
        "generated_at": reference.isoformat().replace("+00:00", "Z"),
        "city_briefs_as_of": run_summary.get("generated_at"),
        "pulse_as_of": pulse.get("as_of"),
        "regional": {
            key: coverage.get(key)
            for key in ("active_developments", "priced_developments", "fresh_priced_developments", "history_developments")
        },
        "cities": cities,
    }


def _translation_source(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Project only the fields the Spanish translation actually covers."""
    source = []
    for city in payload.get("cities") or []:
        if not isinstance(city, Mapping):
            continue
        source.append({
            "slug": city.get("slug"),
            "market_state": city.get("market_state"),
            "thesis": city.get("thesis"),
            "tailwinds": city.get("tailwinds") or [],
            "headwinds": city.get("headwinds") or [],
            "known_gaps": city.get("known_gaps") or [],
            "research_confidence": city.get("research_confidence"),
            "listings": [
                {
                    "id": listing.get("id"),
                    "brief_label": listing.get("brief_label"),
                    "editorial_category": listing.get("editorial_category"),
                    "image_alt": listing.get("image_alt"),
                }
                for listing in (city.get("listings") or [])
                if isinstance(listing, Mapping)
            ],
        })
    return source


def home_desk_source_hash(payload: Mapping[str, Any]) -> str:
    """Hash the translated brief text, not per-request prices or timestamps."""
    canonical = json.dumps(
        _translation_source(payload),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def attach_spanish_translations(
    payload: Mapping[str, Any],
    translations: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach translated city and listing copy under ``translations.es``.

    The English shape stays intact so an older client, a stale translation or a
    missing key always renders English rather than a half-translated page.
    """
    localized = copy.deepcopy(dict(payload))
    city_values = translations.get("cities") if isinstance(translations.get("cities"), Mapping) else {}
    cities = localized.get("cities") if isinstance(localized.get("cities"), list) else []
    for city in cities:
        if not isinstance(city, dict):
            continue
        slug = str(city.get("slug") or "")
        values = city_values.get(slug) if isinstance(city_values.get(slug), Mapping) else {}
        translated_city = {
            key: values[key]
            for key in ("market_state", "thesis", "tailwinds", "headwinds", "known_gaps", "research_confidence")
            if values.get(key) not in (None, "", [])
        }
        if translated_city:
            city["translations"] = {"es": translated_city}
        listing_values = values.get("listings") if isinstance(values.get("listings"), Mapping) else {}
        for listing in city.get("listings") or []:
            if not isinstance(listing, dict):
                continue
            translated_listing = listing_values.get(str(listing.get("id") or ""))
            if isinstance(translated_listing, Mapping) and translated_listing:
                listing["translations"] = {"es": dict(translated_listing)}
    localized["translations"] = {
        "es": {
            "locale": "es-MX",
            "source_hash": translations.get("source_hash"),
            "translated_at": translations.get("translated_at"),
        }
    }
    return localized
