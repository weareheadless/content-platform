# -*- coding: utf-8 -*-
"""Small local-only MCP catalog admin UI.

The UI searches Google for candidate places and lets a human confirm the point
before saving coordinates to MCP. Explicit sync actions can write Property
Listings items to Webflow; routine catalog jobs remain read-only for Webflow.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import catalog, config, db  # noqa: E402
from mcp_server import development_service, job_service, mapping_service  # noqa: E402
from mcp_server import operations_service, price_trends, scanner_report, validation, webflow_service, wix_service  # noqa: E402


app = FastAPI(title="MCP Admin")
_TEMPLATES = Path(__file__).resolve().parent / "templates" / "admin"
_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES)),
    autoescape=select_autoescape(["html"]),
)


@app.on_event("startup")
def _startup() -> None:
    # Initialize once per process. Individual requests still call _init for
    # compatibility with the existing local scripts and test harnesses.
    operations_service.initialize()


def _init() -> None:
    config.ensure_dirs()
    db.init_db()


def _ops_init() -> None:
    operations_service.initialize()


def _ops_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, db.RevisionConflict):
        return HTTPException(
            status_code=409,
            detail={"error": str(exc), "current_revision": exc.current_revision},
        )
    if isinstance(exc, operations_service.PublicationBlocked):
        return HTTPException(
            status_code=409,
            detail={
                "error": str(exc),
                "code": "publication_blocked",
                "dev_slug": exc.dev_slug,
                "blockers": exc.blockers,
            },
        )
    if isinstance(exc, (ValueError, wix_service.WixSyncError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail="Operations request failed")


def _has_coords(dev: dict) -> bool:
    return dev.get("gmaps_lat") is not None and dev.get("gmaps_lng") is not None


def _location_url(dev: dict) -> str | None:
    if not _has_coords(dev):
        return None
    return ("https://www.google.com/maps/search/?api=1&query="
            f"{dev['gmaps_lat']},{dev['gmaps_lng']}")


def _map_embed_url(dev: dict) -> str | None:
    if not _has_coords(dev):
        return None
    point = f"{dev['gmaps_lat']},{dev['gmaps_lng']}"
    return "https://www.google.com/maps?q=" + quote(point, safe=",") + "&z=17&output=embed"


def _dev_view(dev: dict) -> dict:
    docs = db.get_documents(dev["slug"])
    structured = catalog._build_structured(dev["slug"], docs) or {}
    scan_state = db.get_drive_scan_state(dev["slug"]) or {}
    mappings = db.list_drive_mappings(dev["slug"])
    review_cases = db.list_review_cases(dev_slug=dev["slug"], limit=100)
    webflow_links = db.list_webflow_links(dev_slug=dev["slug"])
    readiness = validation.validate_development(dev, structured)
    property_links = [
        link for link in webflow_links
        if link.get("collection_kind") == webflow_service.PROPERTY_COLLECTION
    ]
    mcp_links = [
        link for link in webflow_links
        if link.get("collection_kind") == webflow_service.MCP_COLLECTION
    ]
    property_pipeline_job = next(
        (
            job for job in db.list_jobs(dev_slug=dev["slug"], limit=25)
            if job.get("job_type") == webflow_service.PROPERTY_LISTING_PIPELINE_JOB
        ),
        None,
    )
    return {
        "dev": dev,
        "docs": docs,
        "structured": structured,
        "scan_state": scan_state,
        "mappings": mappings,
        "review_cases": review_cases,
        "webflow_links": webflow_links,
        "property_links": property_links,
        "mcp_links": mcp_links,
        "property_sync_configured": webflow_service.property_configured(),
        "property_listing_match": webflow_service.property_listing_match_data(dev["slug"]),
        "property_pipeline_job": property_pipeline_job,
        "readiness": readiness,
        "location_url": _location_url(dev),
        "map_embed_url": _map_embed_url(dev),
    }


def _json_value(row: dict, key: str):
    value = row.get(key)
    if not value:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _public_row(row: dict) -> dict:
    result = dict(row)
    for key in ("evidence_json", "resolution_json", "progress_json"):
        if key in result:
            result[key[:-5]] = _json_value(result, key)
            result.pop(key, None)
    return result


def _dashboard_path(q: str = "", view: str = "all") -> str:
    """Return the hidden legacy catalog-maintenance queue URL."""
    params = {}
    if (q or "").strip():
        params["q"] = q.strip()
    if view in {"ready", "blocked"}:
        params["view"] = view
    query = urlencode(params)
    return f"/catalog-maintenance?{query}" if query else "/catalog-maintenance"


def _dev_detail_path(slug: str, return_to: str = "/dashboard") -> str:
    """Open a legacy record while retaining the queue the operator came from."""
    safe_return = _return_path(return_to, "/dashboard")
    return (
        f"/dev/{quote(slug, safe='')}"
        f"?return_to={quote(safe_return, safe='')}"
    )


def _operations_detail_path(slug: str, return_to: str = "/operations") -> str:
    """Open the reviewed operations flow with a safe return queue."""
    safe_return = _return_path(return_to, "/operations")
    return (
        f"/operations/{quote(slug, safe='')}"
        f"?return_to={quote(safe_return, safe='')}"
    )


def _pipeline_state_map() -> dict[str, dict]:
    """Read the persisted operations projection without hydrating every draft."""
    states = {}
    page = 1
    try:
        while True:
            batch = db.list_pipeline_states(page=page, page_size=100)
            rows = batch.get("rows") or []
            for row in rows:
                slug = row.get("dev_slug") or row.get("slug")
                if slug:
                    states[slug] = row
            if not rows or len(states) >= int(batch.get("total") or 0):
                break
            page += 1
    except Exception:
        # The legacy queue should remain usable if the additive operations
        # projection is unavailable or is being initialized for the first time.
        return {}
    return states


def _dashboard_row(dev: dict, review_cases: list[dict] | None = None,
                   property_pipeline_job: dict | None = None, *,
                   publication_state: dict | None = None,
                   return_to: str = "/dashboard") -> dict:
    """Build the small set of decisions the operator needs in the queue."""
    slug = dev["slug"]
    docs = db.get_documents(slug)
    structured = catalog._build_structured(slug, docs) or {}
    validation_result = validation.validate_development(dev, structured)
    checks = validation_result.get("checks") or {}
    scan_state = db.get_drive_scan_state(slug) or {}
    mappings = db.list_drive_mappings(slug)
    current_mapping = next((m for m in mappings if m.get("is_current")), None)
    latest_mapping = mappings[0] if mappings else None
    mcp_link = db.get_webflow_link(slug, webflow_service.MCP_COLLECTION)
    property_link = db.get_webflow_link(slug, webflow_service.PROPERTY_COLLECTION)
    source_review_cases = [case for case in (review_cases or []) if case.get("case_type") in {
        "duplicate_root", "shared_parent", "identity_mismatch", "empty_source",
        "pipeline_failure", "unreachable_source",
    }]

    source_verified = bool(
        current_mapping
        and current_mapping.get("mapping_state") == "verified"
        and current_mapping.get("folder_kind") == "development_root"
    )
    source_health = scan_state.get("source_health") or "never_scanned"
    data_complete = bool(
        source_verified
        and source_health == "healthy"
        and dev.get("data_state") == "current"
        and docs
        and checks.get("price_or_description")
        and checks.get("amenities")
    )
    location_complete = _has_coords(dev)
    property_linked = bool(
        property_link
        and property_link.get("link_state") in webflow_service.REVIEWED_LINK_STATES
    )
    pipeline_status = (property_pipeline_job or {}).get("status")
    pipeline_active = pipeline_status in {"queued", "running"}
    lifecycle_ok = (dev.get("lifecycle_state") or "active") in {"candidate", "active"}
    # A missing Property Listing is an actionable create operation, not a
    # readiness failure. Data, location, and lifecycle remain the safety gate.
    ready = data_complete and location_complete and lifecycle_ok

    detail_href = _dev_detail_path(slug, return_to)
    operations_href = _operations_detail_path(slug, return_to)
    publication_action = (publication_state or {}).get("publication_action")
    if not isinstance(publication_action, dict):
        publication_action = {}

    fixes = []
    if not lifecycle_ok:
        fixes.append({"kind": "link", "label": "Review lifecycle", "href": f"{detail_href}#lifecycle"})

    if not source_verified:
        if source_review_cases:
            fixes.append({"kind": "link", "label": "Review source", "href": f"{detail_href}#drive"})
        elif latest_mapping and latest_mapping.get("mapping_state") in {"proposed", "verified"}:
            fixes.append({
                "kind": "form", "label": "Verify source",
                "action": f"/mapping/{latest_mapping['id']}/verify-promote",
            })
        else:
            fixes.append({"kind": "link", "label": "Connect Drive", "href": f"{detail_href}#drive"})
    elif source_health != "healthy" or dev.get("data_state") != "current" or not docs:
        fixes.append({
            "kind": "job", "label": "Refresh data", "action": f"/dev/{slug}/job",
            "job_type": "initial_ingest",
        })
    elif not checks.get("price_or_description") or not checks.get("amenities"):
        fixes.append({
            "kind": "job", "label": "Complete data", "action": f"/dev/{slug}/job",
            "job_type": "extract",
        })

    if not location_complete:
        fixes.append({"kind": "link", "label": "Set location", "href": f"{detail_href}#location"})
    if data_complete:
        data_detail = f"{len(docs)} documents / source healthy"
    elif not source_verified:
        if source_review_cases:
            data_detail = "Drive source needs review: " + ", ".join(
                sorted({case.get("case_type", "source") for case in source_review_cases})
            )
        else:
            data_detail = "Drive source is not verified"
    elif not docs:
        data_detail = "No ingested documents"
    elif source_health != "healthy":
        data_detail = f"Source is {source_health.replace('_', ' ')}"
    elif dev.get("data_state") != "current":
        data_detail = "Refresh required"
    else:
        missing = []
        if not checks.get("price_or_description"):
            missing.append("price/description")
        if not checks.get("amenities"):
            missing.append("amenities")
        data_detail = "Missing " + ", ".join(missing)

    if location_complete:
        location_detail = dev.get("gmaps_formatted_address") or "Coordinates confirmed"
    else:
        location_detail = "Coordinates needed"

    if pipeline_active:
        sync_detail = f"Full pipeline {pipeline_status}; worker will leave a staged draft"
    elif pipeline_status == "failed":
        sync_detail = "Full pipeline failed; retry is available"
    elif ready:
        sync_detail = "Property Listing linked" if property_linked else "Full pipeline will create a staged draft"
    elif property_linked:
        sync_detail = "Property Listing linked; blocked by readiness"
    elif not lifecycle_ok:
        sync_detail = "Lifecycle review required"
    else:
        sync_detail = "Blocked by readiness"

    return {
        "slug": slug,
        "name": dev.get("name") or slug,
        "location": dev.get("location") or dev.get("zone") or "No location label",
        "lifecycle_state": dev.get("lifecycle_state") or "active",
        "data_complete": data_complete,
        "data_label": "Complete" if data_complete else "Needs data",
        "data_detail": data_detail,
        "location_complete": location_complete,
        "location_label": "Complete" if location_complete else "Needs location",
        "location_detail": location_detail,
         "webflow_linked": property_linked,
        "mcp_linked": bool(
            mcp_link and mcp_link.get("link_state") in webflow_service.REVIEWED_LINK_STATES
        ),
        "ready": ready,
         "sync_label": (
             "Retry full pipeline" if property_link and property_link.get("link_state") == "sync_error"
             else "Retry full pipeline" if pipeline_status == "failed"
             else "Run full pipeline" if property_link else "Create complete listing"
         ),
        "sync_detail": sync_detail,
        "pipeline_status": pipeline_status,
        "pipeline_stage": (property_pipeline_job or {}).get("stage"),
        "pipeline_active": pipeline_active,
         "pipeline_job_id": (property_pipeline_job or {}).get("id"),
         "last_sync_status": (property_link or {}).get("last_sync_status"),
         "publication_action": publication_action,
         "detail_href": detail_href,
         "operations_href": operations_href,
         "fixes": fixes,
        "next_action": fixes[0]["label"] if fixes else "Ready to sync",
        "document_count": len(docs),
        "source_health": source_health,
        "source_review_cases": [_public_row(case) for case in source_review_cases],
        "webflow_link": property_link,
        "mcp_webflow_link": mcp_link,
    }


def _dashboard_context(request: Request | None, *, error: str | None = None,
                       notice: str | None = None, q: str = "",
                       view: str = "all") -> dict:
    safe_view = view if view in {"all", "ready", "blocked"} else "all"
    return_to = _dashboard_path(q, safe_view)
    pipeline_states = _pipeline_state_map()
    devs = db.list_developments(limit=100000, include_inactive=True)
    # Include the full review set so a row's action reflects its own case even
    # when many newer cases push it past the first page of the queue.
    cases = db.list_review_cases(status="open", limit=2000)
    jobs = db.list_jobs(limit=100000)
    property_match_enabled = webflow_service.property_configured()
    property_items = None
    property_links = None
    property_owner_map = None
    property_match_error = None
    if property_match_enabled:
        try:
            property_items = webflow_service._fetch_property_items()
            property_links = db.list_webflow_links(
                collection_kind=webflow_service.PROPERTY_COLLECTION,
                limit=100000,
            )
            property_owner_map = webflow_service._property_listing_owner_map(
                property_links,
            )
        except Exception:
            property_match_error = "Property Listings could not be loaded right now."
    lifecycle = {}
    health = {}
    data_state = {}
    all_rows = []
    cases_by_dev = {}
    pipeline_jobs_by_dev = {}
    for case in cases:
        if case.get("dev_slug"):
            cases_by_dev.setdefault(case["dev_slug"], []).append(case)
    for job in jobs:
        if (
            job.get("job_type") == webflow_service.PROPERTY_LISTING_PIPELINE_JOB
            and job.get("dev_slug")
            and job["dev_slug"] not in pipeline_jobs_by_dev
        ):
            pipeline_jobs_by_dev[job["dev_slug"]] = job
    for dev in devs:
        state = dev.get("lifecycle_state") or "active"
        lifecycle[state] = lifecycle.get(state, 0) + 1
        scan = db.get_drive_scan_state(dev["slug"]) or {}
        source_health = scan.get("source_health") or "never_scanned"
        dev["source_health"] = source_health
        health[source_health] = health.get(source_health, 0) + 1
        current = dev.get("data_state") or "absent"
        data_state[current] = data_state.get(current, 0) + 1
        all_rows.append(_dashboard_row(
            dev,
            cases_by_dev.get(dev["slug"], []),
            pipeline_jobs_by_dev.get(dev["slug"]),
            publication_state=pipeline_states.get(dev["slug"]),
            return_to=return_to,
        ))

    rows = list(all_rows)
    query = (q or "").strip().lower()
    if query:
        rows = [row for row in rows if query in " ".join(
            (row["name"], row["slug"], row["location"])
        ).lower()]
    if safe_view == "ready":
        rows = [row for row in rows if row["ready"]]
    elif safe_view == "blocked":
        rows = [row for row in rows if not row["ready"]]
    rows.sort(key=lambda row: (
        not row["ready"], not row["data_complete"],
        not row["location_complete"], row["name"].lower(),
    ))
    for row in rows:
        if not property_match_enabled:
            row["property_listing_match"] = {
                "status": "disabled", "dev_slug": row["slug"],
                "current": None, "candidates": [],
            }
        elif property_match_error:
            row["property_listing_match"] = {
                "status": "error", "dev_slug": row["slug"],
                "current": None, "candidates": [],
                "reason": property_match_error,
            }
        else:
            try:
                row["property_listing_match"] = webflow_service.property_listing_match_data(
                    row["slug"], property_items=property_items,
                    property_links=property_links, owner_map=property_owner_map,
                    limit=3,
                )
            except Exception:
                row["property_listing_match"] = {
                    "status": "error", "dev_slug": row["slug"],
                    "current": None, "candidates": [],
                    "reason": "Property Listing review is unavailable for this record.",
                }
    return {
        "request": request,
        "devs": devs,
        "rows": rows,
        "cases": cases,
        "jobs": jobs,
        "lifecycle": lifecycle,
        "health": health,
        "data_state": data_state,
        "ready_count": sum(row["ready"] for row in all_rows),
        "data_complete_count": sum(row["data_complete"] for row in all_rows),
        "location_complete_count": sum(row["location_complete"] for row in all_rows),
        "blocked_count": sum(not row["ready"] for row in all_rows),
        "q": q,
        "view": safe_view,
        "return_to": return_to,
        "all_url": _dashboard_path(q, "all"),
        "ready_url": _dashboard_path(q, "ready"),
        "blocked_url": _dashboard_path(q, "blocked"),
        "error": error,
        "notice": notice,
    }


async def _json_body(request: Request) -> dict:
    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="A JSON object is required.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="A JSON object is required.")
    return payload


def _form_values(body: bytes) -> dict[str, str]:
    values = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    return {key: (items[0] if items else "").strip() for key, items in values.items()}


def _redirect_error(path: str, exc: Exception) -> RedirectResponse:
    base, hash_mark, fragment = path.partition("#")
    separator = "&" if "?" in base else "?"
    suffix = f"#{fragment}" if hash_mark else ""
    return RedirectResponse(
        f"{base}{separator}error={quote(str(exc))}{suffix}", status_code=303,
    )


def _return_path(value: str | None, default: str) -> str:
    value = (value or default or "").strip()
    if not value.startswith("/") or value.startswith("//"):
        return default
    parsed = urlparse(value)
    if parsed.path not in {"/", "/dashboard", "/catalog-maintenance"}:
        return value

    legacy = parse_qs(parsed.query, keep_blank_values=True)
    params = {}
    for key in ("q", "city", "source_state", "mcp_state", "webflow_state",
                "missing_field", "recent_change", "page"):
        if legacy.get(key):
            params[key] = legacy[key][-1]
    view = (legacy.get("view") or [""])[-1]
    if view in {"ready", "blocked"}:
        params["mcp_state"] = view
    for key in ("notice", "error"):
        if legacy.get(key):
            params[key] = legacy[key][-1]
    query = urlencode(params)
    suffix = f"#{parsed.fragment}" if parsed.fragment else ""
    return f"/operations?{query}{suffix}" if query else f"/operations{suffix}"


def _property_review_redirect(path: str, key: str, message: str,
                             anchor: str = "") -> RedirectResponse:
    separator = "&" if "?" in path else "?"
    return RedirectResponse(
        f"{path}{separator}{key}={quote(message)}{anchor}", status_code=303,
    )


def _parse_location(body: bytes) -> tuple[float, float, str | None]:
    values = parse_qs(body.decode("utf-8"), keep_blank_values=True)

    def value(name: str) -> str:
        return (values.get(name) or [""])[0].strip()

    try:
        lat = float(value("latitude"))
        lng = float(value("longitude"))
    except ValueError as exc:
        raise ValueError("Latitude and longitude must be numbers.") from exc
    if not -90 <= lat <= 90:
        raise ValueError("Latitude must be between -90 and 90.")
    if not -180 <= lng <= 180:
        raise ValueError("Longitude must be between -180 and 180.")
    address = value("address") or None
    if address and len(address) > 500:
        raise ValueError("The confirmed address is limited to 500 characters.")
    return lat, lng, address


_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_COORD_PAIR = re.compile(
    rf"(?<![\d.])({_NUMBER})\s*[,;]\s*({_NUMBER})(?![\d.])"
)
_GOOGLE_DATA_COORDS = re.compile(rf"!3d({_NUMBER})!4d({_NUMBER})")
_OSM_HASH_COORDS = re.compile(rf"(?:^|[#?&])map=\d+(?:\.\d+)?/({_NUMBER})/({_NUMBER})")
_GOOGLE_SHORT_HOSTS = {"maps.app.goo.gl", "goo.gl"}


def _valid_coord_pair(lat: str, lng: str) -> tuple[float, float] | None:
    try:
        latitude, longitude = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return None
    return latitude, longitude


def extract_coords_from_map_url(value: str) -> tuple[float, float] | None:
    """Extract latitude/longitude from common Google, Apple, and OSM URLs."""
    decoded = str(value or "").strip()
    for _ in range(2):
        decoded = unquote(decoded)

    # Google Maps embeds coordinates as !3d<lat>!4d<lng> in its data path.
    match = _GOOGLE_DATA_COORDS.search(decoded)
    if match:
        coords = _valid_coord_pair(match.group(1), match.group(2))
        if coords:
            return coords

    # OpenStreetMap uses #map=<zoom>/<lat>/<lng>.
    match = _OSM_HASH_COORDS.search(decoded)
    if match:
        coords = _valid_coord_pair(match.group(1), match.group(2))
        if coords:
            return coords

    # Prefer coordinate-bearing query parameters used by Google and Apple.
    try:
        query = parse_qs(decoded.split("?", 1)[1], keep_blank_values=True)
    except IndexError:
        query = {}
    for key in ("query", "q", "ll", "center", "destination", "coordinates"):
        for candidate in query.get(key, []):
            match = _COORD_PAIR.search(candidate)
            if match:
                coords = _valid_coord_pair(match.group(1), match.group(2))
                if coords:
                    return coords

    # Covers Google /@lat,lng,zoomz, /maps/search/lat,lng, geo:lat,lng, and
    # plain coordinate pairs pasted into the field.
    match = _COORD_PAIR.search(decoded)
    if match:
        return _valid_coord_pair(match.group(1), match.group(2))
    return None


def _expand_google_short_url(value: str) -> str:
    """Follow a Google Maps short link so its final URL can be parsed."""
    try:
        host = (urlparse(value).hostname or "").lower()
        if host not in _GOOGLE_SHORT_HOSTS:
            return value
        response = requests.head(value, allow_redirects=True, timeout=10)
        return response.url or value
    except requests.RequestException:
        return value


_GOOGLE_PLACES_SEARCH_URL = "https://maps.googleapis.com/maps/api/place/textsearch/json"
_GOOGLE_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
_GOOGLE_SEARCH_CACHE: dict[str, tuple[float, list[dict]]] = {}
_GOOGLE_SEARCH_CACHE_TTL = 3600


def _google_api_key() -> str | None:
    # config imports the shared /REAIupdate/.env before this is called.
    return os.getenv("GOOGLE_GEOCODING_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY")


def _google_json(url: str, params: dict) -> dict:
    response = requests.get(url, params=params, timeout=15)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Google returned an unexpected response")
    return payload


def _google_place_result(item: dict) -> dict | None:
    location = (item.get("geometry") or {}).get("location") or {}
    coords = _valid_coord_pair(location.get("lat"), location.get("lng"))
    if not coords:
        return None
    address = item.get("formatted_address") or ""
    return {
        "name": item.get("name") or address,
        "address": address,
        "latitude": coords[0],
        "longitude": coords[1],
        "place_id": item.get("place_id") or "",
    }


def _google_geocode_result(item: dict) -> dict | None:
    location = (item.get("geometry") or {}).get("location") or {}
    coords = _valid_coord_pair(location.get("lat"), location.get("lng"))
    if not coords:
        return None
    address = item.get("formatted_address") or ""
    return {
        "name": address,
        "address": address,
        "latitude": coords[0],
        "longitude": coords[1],
        "place_id": item.get("place_id") or "",
    }


def _search_google(query: str) -> list[dict]:
    """Return Google Places candidates, falling back to Google Geocoding."""
    normalized = " ".join(query.split())
    cache_key = normalized.casefold()
    cached = _GOOGLE_SEARCH_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < _GOOGLE_SEARCH_CACHE_TTL:
        return cached[1]

    key = _google_api_key()
    if not key:
        raise RuntimeError("Google Maps API key is not configured")

    places = _google_json(_GOOGLE_PLACES_SEARCH_URL, {
        "query": normalized,
        "region": "mx",
        "language": "en",
        "key": key,
    })
    results = []
    if places.get("status") == "OK":
        results = [r for item in places.get("results") or []
                   if (r := _google_place_result(item))]

    # The existing key may have Geocoding enabled without Places enabled.
    # Falling back keeps the UI useful for addresses and named properties.
    if not results:
        geocoded = _google_json(_GOOGLE_GEOCODE_URL, {
            "address": normalized,
            "components": "country:MX",
            "language": "en",
            "key": key,
        })
        if geocoded.get("status") not in ("OK", "ZERO_RESULTS"):
            raise RuntimeError("Google search failed")
        results = [r for item in geocoded.get("results") or []
                   if (r := _google_geocode_result(item))]

    _GOOGLE_SEARCH_CACHE[cache_key] = (time.monotonic(), results)
    if len(_GOOGLE_SEARCH_CACHE) > 100:
        oldest = min(_GOOGLE_SEARCH_CACHE, key=lambda k: _GOOGLE_SEARCH_CACHE[k][0])
        _GOOGLE_SEARCH_CACHE.pop(oldest, None)
    return results


@app.get("/admin.css")
def admin_css() -> FileResponse:
    return FileResponse(_TEMPLATES / "admin.css", media_type="text/css")


@app.get("/admin.js")
def admin_js() -> FileResponse:
    return FileResponse(_TEMPLATES / "admin.js", media_type="application/javascript")


@app.get("/operations.js")
def operations_js() -> FileResponse:
    return FileResponse(_TEMPLATES / "operations.js", media_type="application/javascript")


@app.get("/operations-detail.js")
def operations_detail_js() -> FileResponse:
    return FileResponse(_TEMPLATES / "operations-detail.js", media_type="application/javascript")


@app.get("/api/parse-map-url")
def parse_map_url(url: str) -> dict:
    coords = extract_coords_from_map_url(url)
    if not coords:
        coords = extract_coords_from_map_url(_expand_google_short_url(url))
    if not coords:
        raise HTTPException(
            status_code=400,
            detail="No latitude/longitude pair found. Try a Google Maps URL with a visible pin or use place search.",
        )
    return {"latitude": coords[0], "longitude": coords[1]}


@app.get("/api/google-search")
def google_search(q: str) -> dict:
    normalized = " ".join(q.split())
    if not normalized:
        raise HTTPException(status_code=400, detail="A place name is required.")
    if len(normalized) > 200:
        raise HTTPException(status_code=400, detail="Search text is limited to 200 characters.")
    if not _google_api_key():
        raise HTTPException(status_code=503, detail="Google Maps search is not configured.")
    try:
        return {"results": _search_google(normalized)}
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail="Google Maps search is temporarily unavailable.") from exc


@app.get("/dashboard", response_class=HTMLResponse)
def admin_dashboard(request: Request, error: str | None = None,
                    notice: str | None = None, q: str = "",
                    view: str = "all") -> HTMLResponse:
    """Retain the old URL as a safe compatibility redirect."""
    legacy = _dashboard_path(q, view)
    if error or notice:
        params = {"error" if error else "notice": error or notice}
        legacy = f"{legacy}&{urlencode(params)}" if "?" in legacy else f"{legacy}?{urlencode(params)}"
    return RedirectResponse(_return_path(legacy, "/operations"), status_code=302)


@app.get("/catalog-maintenance", response_class=HTMLResponse)
def catalog_maintenance_page(request: Request, error: str | None = None,
                              notice: str | None = None, q: str = "",
                              view: str = "all") -> HTMLResponse:
    """Temporary, non-primary view for legacy catalog-only maintenance."""
    _init()
    return HTMLResponse(
        _env.get_template("dashboard.html").render(
            **_dashboard_context(
                request, error=error, notice=notice, q=q, view=view,
            )
        )
    )


@app.get("/api/dashboard")
def dashboard_api() -> dict:
    _init()
    context = _dashboard_context(None)
    return {
        "lifecycle": context["lifecycle"],
        "health": context["health"],
        "data_state": context["data_state"],
        "ready": context["ready_count"],
        "blocked": context["blocked_count"],
        "rows": context["rows"],
        "open_review_cases": [_public_row(case) for case in context["cases"]],
        "jobs": [_public_row(job) for job in context["jobs"]],
    }


@app.get("/api/developments")
def developments_api(include_inactive: bool = True) -> dict:
    _init()
    return {"developments": db.list_developments(
        limit=100000, include_inactive=include_inactive,
    )}


@app.get("/api/developments/{slug}")
def development_api(slug: str) -> dict:
    _init()
    dev = db.get_development(slug)
    if dev is None:
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    return _dev_view(dev)


@app.get("/api/review-cases")
def review_cases_api(status: str | None = "open", dev_slug: str | None = None) -> dict:
    _init()
    cases = db.list_review_cases(status=status, dev_slug=dev_slug, limit=1000)
    return {"cases": [_public_row(case) for case in cases]}


@app.get("/api/jobs")
def jobs_api(status: str | None = None, dev_slug: str | None = None) -> dict:
    _init()
    jobs = db.list_jobs(status=status, dev_slug=dev_slug, limit=1000)
    return {"jobs": [_public_row(job) for job in jobs]}


@app.post("/api/developments")
async def create_development_api(request: Request) -> JSONResponse:
    _init()
    payload = await _json_body(request)
    try:
        result = development_service.create_candidate(
            payload.get("name", ""), payload.get("drive_url", ""),
            slug=payload.get("slug"), metadata=payload.get("metadata") or {},
            actor=payload.get("actor") or "local-admin",
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(result, status_code=201)


@app.post("/api/developments/{slug}/lifecycle")
async def lifecycle_api(request: Request, slug: str) -> dict:
    _init()
    payload = await _json_body(request)
    try:
        return development_service.change_lifecycle(
            slug, payload.get("target", ""),
            actor=payload.get("actor") or "local-admin",
            reason=payload.get("reason"),
            confirmation=payload.get("confirmation"),
            replacements=payload.get("replacements") or [],
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/developments/{slug}/mappings")
async def propose_mapping_api(request: Request, slug: str) -> dict:
    _init()
    payload = await _json_body(request)
    try:
        return mapping_service.propose_mapping(
            slug, payload.get("drive_url", ""),
            source=payload.get("source") or "admin",
            actor=payload.get("actor"),
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/mappings/{mapping_id}/verify")
async def verify_mapping_api(request: Request, mapping_id: int) -> dict:
    _init()
    payload = await _json_body(request)
    try:
        return mapping_service.verify_mapping(
            mapping_id, actor=payload.get("actor") or "local-admin",
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/mappings/{mapping_id}/promote")
async def promote_mapping_api(request: Request, mapping_id: int) -> dict:
    _init()
    payload = await _json_body(request)
    try:
        return mapping_service.promote_mapping(
            mapping_id, actor=payload.get("actor") or "local-admin",
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/developments/{slug}/jobs")
async def enqueue_job_api(request: Request, slug: str) -> dict:
    _init()
    payload = await _json_body(request)
    try:
        return job_service.enqueue(
            payload.get("job_type", ""), slug,
            requested_by=payload.get("requested_by") or "local-admin",
            progress=payload.get("progress") or {},
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/webflow-links")
async def link_webflow_api(request: Request) -> dict:
    _init()
    payload = await _json_body(request)
    try:
        return webflow_service.link_existing(
            payload.get("dev_slug", ""), payload.get("collection_kind", ""),
            payload.get("collection_id", ""), payload.get("item_id", ""),
            match_method=payload.get("match_method") or "reviewed",
            actor=payload.get("actor") or "local-admin",
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/review-cases/{case_id}/resolve")
async def resolve_case_api(request: Request, case_id: int) -> dict:
    _init()
    payload = await _json_body(request)
    if not db.resolve_review_case(
        case_id, payload.get("resolution") or {},
        resolved_by=payload.get("resolved_by") or "local-admin",
    ):
        raise HTTPException(status_code=404, detail="Review case not found")
    return {"resolved": True, "id": case_id}


# ── Operations dashboard API ───────────────────────────────────────────────
# Operations is the canonical operator surface. Legacy form routes below stay
# available temporarily for bookmarks and compatibility while their controls
# migrate into this workflow.

@app.get("/api/ops/summary")
def ops_summary_api() -> dict:
    _ops_init()
    return operations_service.envelope(operations_service.summary())


@app.get("/operations", response_class=HTMLResponse)
def operations_page(request: Request) -> HTMLResponse:
    _ops_init()
    return HTMLResponse(_env.get_template("operations.html").render(
        request=request, error=request.query_params.get("error"),
        notice=request.query_params.get("notice"),
    ))


@app.get("/operations/{slug}", response_class=HTMLResponse)
def operations_development_page(request: Request, slug: str,
                                return_to: str | None = None) -> HTMLResponse:
    _ops_init()
    if not db.get_development(slug):
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    queue_return_to = _return_path(return_to, "/operations")
    return HTMLResponse(_env.get_template("operations-development.html").render(
        request=request, slug=slug, return_to=queue_return_to,
    ))


@app.get("/api/ops/developments")
def ops_developments_api(
    q: str = "", city: str | None = None, status: str | None = None,
    source_state: str | None = None, mcp_state: str | None = None,
    webflow_state: str | None = None, missing_field: str | None = None,
    recent_change: bool = False, sort: str = "name", direction: str = "asc",
    page: int = 1, page_size: int = 50,
) -> dict:
    _ops_init()
    try:
        result = operations_service.list_development_states(
            q=q.strip() or None, city=city, status=status,
            source_state=source_state, mcp_state=mcp_state,
            webflow_state=webflow_state, missing_field=missing_field,
            recent_change=recent_change, sort=sort, direction=direction,
            page=page, page_size=page_size,
        )
    except (TypeError, ValueError) as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.get("/api/ops/developments/{slug}/state")
def ops_development_state_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope({"state": operations_service.get_state(slug)})
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise _ops_http_error(exc) from exc
        raise


@app.get("/api/ops/developments/{slug}/location")
def ops_development_location_get_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope({
            "location": operations_service.get_location(slug),
        })
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.patch("/api/ops/developments/{slug}/location")
async def ops_development_location_patch_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.save_location(
            slug, payload.get("latitude"), payload.get("longitude"),
            payload.get("address"), actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.patch("/api/ops/developments/{slug}/source-facts")
async def ops_development_source_facts_patch_api(request: Request, slug: str) -> dict:
    """Save explicit owner/operator facts while retaining source-document evidence."""
    _ops_init()
    payload = await _json_body(request)
    try:
        return operations_service.envelope(
            operations_service.save_source_fact_overrides(
                slug, payload.get("facts") or {},
                source_label=payload.get("source_label") or "",
                source_quote=payload.get("source_quote") or "",
                actor=payload.get("actor") or "local-admin",
            )
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.get("/api/ops/developments/{slug}/timeline")
def ops_development_timeline_api(slug: str, limit: int = 200) -> dict:
    _ops_init()
    if not db.get_development(slug):
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    return operations_service.envelope({
        "events": db.list_change_events(dev_slug=slug, limit=limit),
        "jobs": operations_service.jobs(dev_slug=slug),
    })


@app.get("/api/ops/developments/{slug}/webflow-match")
def ops_webflow_match_api(slug: str, limit: int = 10) -> dict:
    _ops_init()
    try:
        return operations_service.envelope(
            operations_service.webflow_match_data(slug, limit=limit),
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.post("/api/ops/developments/{slug}/webflow-match/link")
async def ops_webflow_match_link_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.link_webflow_candidate(
            slug, payload.get("item_id", ""),
            replace=payload.get("replace_existing") is True,
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.post("/api/ops/developments/{slug}/webflow-stage")
async def ops_webflow_stage_api(request: Request, slug: str) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.stage_webflow_listing(
            slug, actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return JSONResponse(operations_service.envelope(result), status_code=202)


@app.post("/api/ops/developments/{slug}/webflow-match/decision")
async def ops_webflow_match_decision_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.decide_webflow_candidate(
            slug, payload.get("item_id", ""), payload.get("decision", ""),
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.get("/api/ops/events")
def ops_events_api(after_id: int = 0, limit: int = 100) -> dict:
    _ops_init()
    return operations_service.envelope({
        "events": db.list_change_events(after_id=after_id, limit=limit),
    })


@app.get("/api/ops/scanner")
def ops_scanner_api() -> dict:
    _ops_init()
    return operations_service.envelope({
        "active": db.get_active_scanner_run(),
        "latest": (db.list_scanner_runs(limit=1) or [None])[0],
    })


@app.get("/api/ops/scanner/daily")
def ops_scanner_daily_api(date: str | None = None) -> dict:
    """Return a read-only daily scanner/action summary."""
    _ops_init()
    try:
        return scanner_report.daily_summary(report_date=date)
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.get("/api/ops/price-trends")
def ops_price_trends_api(days: int = 7, as_of: str | None = None,
                         group_by: str = "location_zone",
                         unit_type: str | None = None,
                         currency: str | None = None,
                         min_observations: int = 1) -> dict:
    """Return read-only weekly price/sqm deltas by city, zone, or both."""
    _ops_init()
    try:
        result = price_trends.weekly_price_deltas(
            days=days, as_of=as_of, group_by=group_by,
            unit_type=unit_type, currency=currency,
            min_observations=min_observations,
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope({"price_trends": result})


@app.get("/api/ops/scanner/runs")
def ops_scanner_runs_api(limit: int = 50, offset: int = 0) -> dict:
    _ops_init()
    return operations_service.envelope({
        "runs": db.list_scanner_runs(limit=limit, offset=offset),
    })


@app.get("/api/ops/scanner/runs/{run_id}")
def ops_scanner_run_api(run_id: int) -> dict:
    _ops_init()
    try:
        return operations_service.envelope({"run": operations_service.scanner_run_detail(run_id)})
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.post("/api/ops/scanner/run")
async def ops_scanner_run_request_api(request: Request) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        run = operations_service.request_scanner_run(
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return JSONResponse(operations_service.envelope({"run": run}), status_code=202)


@app.get("/api/ops/basetotal/inbox")
def ops_basetotal_inbox_api() -> dict:
    _ops_init()
    return operations_service.envelope({"memberships": operations_service.source_inbox()})


@app.post("/api/ops/basetotal/{source_key}/add")
async def ops_basetotal_add_api(request: Request, source_key: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.add_source_membership(
            source_key, actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.post("/api/ops/basetotal/{source_key}/map")
async def ops_basetotal_map_api(request: Request, source_key: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.map_source_membership(
            source_key, payload.get("dev_slug", ""),
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.post("/api/ops/basetotal/{source_key}/ignore")
async def ops_basetotal_ignore_api(request: Request, source_key: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.ignore_source_membership(
            source_key, reason=payload.get("reason", ""),
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.get("/api/ops/jobs")
def ops_jobs_api(status: str | None = None, dev_slug: str | None = None,
                 after_event_id: int = 0) -> dict:
    _ops_init()
    return operations_service.envelope({
        "jobs": operations_service.jobs(
            status=status, dev_slug=dev_slug, after_event_id=after_event_id,
        ),
    })


@app.get("/api/ops/jobs/{job_id}")
def ops_job_api(job_id: int) -> dict:
    _ops_init()
    try:
        return operations_service.envelope({"job": operations_service.job_detail(job_id)})
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.get("/api/ops/jobs/{job_id}/events")
def ops_job_events_api(job_id: int, after_event_id: int = 0,
                       limit: int = 100) -> dict:
    _ops_init()
    if not db.get_job(job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    return operations_service.envelope({
        "events": db.get_job_events(job_id, after_event_id=after_event_id, limit=limit),
    })


@app.post("/api/ops/jobs/{job_id}/retry")
def ops_job_retry_api(job_id: int) -> dict:
    _ops_init()
    try:
        return operations_service.envelope({"job": operations_service.retry_job(job_id)})
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.get("/api/ops/developments/{slug}/drafts/mcp")
def ops_mcp_draft_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope(operations_service.get_mcp_draft(slug))
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.get("/api/ops/developments/{slug}/images")
def ops_development_images_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope(operations_service.get_mcp_image_review(slug))
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.get("/api/ops/developments/{slug}/documents")
def ops_development_documents_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope(
            operations_service.document_review(slug),
        )
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.patch("/api/ops/developments/{slug}/documents")
async def ops_development_documents_patch_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.set_document_categories(
            slug, payload.get("changes") or [],
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.patch("/api/ops/developments/{slug}/documents/{drive_file_id}/visibility")
async def ops_document_visibility_api(request: Request, slug: str,
                                      drive_file_id: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        return operations_service.envelope(
            operations_service.set_document_public_visibility(
                slug, drive_file_id,
                publicly_shareable=payload.get("publicly_shareable"),
                actor=payload.get("actor") or "local-admin",
            )
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.post("/api/ops/developments/{slug}/documents/extract")
async def ops_development_documents_extract_api(request: Request, slug: str) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.queue_extraction(
            slug, actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return JSONResponse(operations_service.envelope(result), status_code=202)


@app.get("/api/ops/developments/{slug}/documents/{drive_file_id}/file")
def ops_development_document_file_api(slug: str, drive_file_id: str) -> FileResponse:
    _ops_init()
    doc = db.get_document_by_drive_id(slug, drive_file_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    path = Path(doc.get("local_path") or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Document is not available locally")
    try:
        path.resolve().relative_to(config.STORAGE_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Document is outside catalog storage") from exc
    media_type = doc.get("mime_type") or mimetypes.guess_type(str(path))[0]
    return FileResponse(path, media_type=media_type or "application/octet-stream")


@app.post("/api/ops/developments/{slug}/drafts/mcp/generate")
async def ops_mcp_generate_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.generate_mcp_draft(
            slug, actor=payload.get("actor") or "local-admin",
            expected_revision=payload.get("revision"),
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope({"draft": result})


@app.patch("/api/ops/developments/{slug}/drafts/mcp/gallery")
async def ops_mcp_gallery_save_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.save_mcp_gallery(
            slug, revision=int(payload.get("revision", 0)),
            images=payload.get("images") or [],
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope(result)


@app.patch("/api/ops/developments/{slug}/drafts/mcp")
async def ops_mcp_save_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.save_mcp_draft(
            slug, revision=int(payload.get("revision", 0)),
            overrides=payload.get("overrides") or {},
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope({"draft": result})


@app.post("/api/ops/developments/{slug}/drafts/mcp/publish")
async def ops_mcp_publish_api(request: Request, slug: str) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.publish_mcp(
            slug, draft_id=int(payload.get("draft_id")),
            revision=int(payload.get("revision")),
            payload_hash=payload.get("content_hash") or payload.get("payload_hash", ""),
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return JSONResponse(operations_service.envelope(result), status_code=202)


@app.get("/api/ops/developments/{slug}/drafts/webflow")
def ops_webflow_draft_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope(operations_service.get_webflow_draft(slug))
    except ValueError as exc:
        raise _ops_http_error(exc) from exc


@app.post("/api/ops/developments/{slug}/drafts/webflow/generate")
async def ops_webflow_generate_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.generate_webflow_draft(
            slug, actor=payload.get("actor") or "local-admin",
            expected_revision=payload.get("revision"),
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope({"draft": result})


@app.patch("/api/ops/developments/{slug}/drafts/webflow")
async def ops_webflow_save_api(request: Request, slug: str) -> dict:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.save_webflow_draft(
            slug, revision=int(payload.get("revision", 0)),
            overrides=payload.get("overrides") or {},
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return operations_service.envelope({"draft": result})


@app.get("/api/ops/developments/{slug}/drafts/webflow/diff")
def ops_webflow_diff_api(slug: str) -> dict:
    _ops_init()
    try:
        draft = operations_service.get_webflow_draft(slug)
        link = db.get_webflow_link(slug, webflow_service.PROPERTY_COLLECTION)
        remote = None
        if link and webflow_service.property_configured():
            items = webflow_service._fetch_property_items()
            remote = next((item for item in items if item.get("id") == link.get("item_id")), None)
        proposed = (draft.get("effective_payload") or {}).get("fields") or {}
        current = (remote or {}).get("fieldData") or {}
        diff = {
            key: {"proposed": value, "current": current.get(key)}
            for key, value in proposed.items()
            if current.get(key) != value
        }
        return operations_service.envelope({"draft": draft, "remote": remote,
                                             "diff": diff})
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.post("/api/ops/developments/{slug}/drafts/webflow/publish")
async def ops_webflow_publish_api(request: Request, slug: str) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        result = operations_service.publish_webflow(
            slug, draft_id=int(payload.get("draft_id")),
            revision=int(payload.get("revision")),
            payload_hash=payload.get("content_hash") or payload.get("payload_hash", ""),
            confirmation=payload.get("confirmation"),
            actor=payload.get("actor") or "local-admin",
        )
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return JSONResponse(operations_service.envelope(result), status_code=202)


@app.post("/api/ops/developments/{slug}/publish-listing")
async def ops_publish_listing_api(request: Request, slug: str) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        kwargs = {
            "confirmation": payload.get("confirmation"),
            "actor": payload.get("actor") or "local-admin",
        }
        if payload.get("full_republish"):
            kwargs["full_republish"] = True
        result = operations_service.publish_listing(slug, **kwargs)
    except Exception as exc:
        raise _ops_http_error(exc) from exc
    return JSONResponse(operations_service.envelope(result), status_code=202)


@app.get("/api/ops/developments/{slug}/wix-preview")
def ops_wix_preview_api(slug: str) -> dict:
    _ops_init()
    try:
        return operations_service.envelope(wix_service.preview(slug))
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.post("/api/ops/developments/{slug}/wix-sync")
async def ops_wix_sync_api(request: Request, slug: str) -> JSONResponse:
    _ops_init()
    payload = await _json_body(request)
    try:
        job = job_service.enqueue(
            "sync_wix_listing", slug, requested_by=payload.get("actor") or "local-admin",
            progress={"confirmation": payload.get("confirmation")},
            idempotency_key=f"wix-sync:{slug}",
        )
        return JSONResponse(operations_service.envelope({"status": job["status"], "job": job}), status_code=202)
    except Exception as exc:
        raise _ops_http_error(exc) from exc


@app.post("/candidate")
async def create_candidate_form(request: Request):
    _init()
    values = _form_values(await request.body())
    try:
        result = development_service.create_candidate(
            values.get("name", ""), values.get("drive_url", ""),
            slug=values.get("slug") or None, actor="local-admin",
        )
        message = "Drive source candidate created" if result.get("created") else "Existing manual intake reopened"
        return RedirectResponse(
            f"/dev/{result['development']['slug']}?notice={quote(message)}&return_to=%2Foperations",
            status_code=303,
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error("/operations", exc)


@app.post("/dev/{slug}/mapping")
async def propose_mapping_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    return_to = _return_path(values.get("return_to"), f"/dev/{slug}")
    try:
        mapping_service.propose_mapping(
            slug, values.get("drive_url", ""), source="admin", actor="local-admin",
        )
        return RedirectResponse(f"{return_to}{'&' if '?' in return_to else '?'}notice=Mapping%20proposed", status_code=303)
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(return_to, exc)


@app.post("/mapping/{mapping_id}/verify")
async def verify_mapping_form(request: Request, mapping_id: int):
    _init()
    values = _form_values(await request.body())
    mapping = db.get_drive_mapping(mapping_id)
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    return_to = _return_path(values.get("return_to"), f"/dev/{mapping['dev_slug']}")
    try:
        mapping_service.verify_mapping(
            mapping_id, actor=values.get("actor") or "local-admin",
        )
        return RedirectResponse(f"{return_to}{'&' if '?' in return_to else '?'}notice=Mapping%20verified", status_code=303)
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(return_to, exc)


@app.post("/mapping/{mapping_id}/promote")
async def promote_mapping_form(request: Request, mapping_id: int):
    _init()
    values = _form_values(await request.body())
    mapping = db.get_drive_mapping(mapping_id)
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    return_to = _return_path(values.get("return_to"), f"/dev/{mapping['dev_slug']}")
    try:
        mapping_service.promote_mapping(
            mapping_id, actor=values.get("actor") or "local-admin",
        )
        return RedirectResponse(f"{return_to}{'&' if '?' in return_to else '?'}notice=Mapping%20promoted", status_code=303)
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(return_to, exc)


@app.post("/mapping/{mapping_id}/verify-promote")
async def verify_promote_mapping_form(request: Request, mapping_id: int):
    _init()
    values = _form_values(await request.body())
    mapping = db.get_drive_mapping(mapping_id)
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    return_to = _return_path(values.get("return_to"), "/dashboard")
    try:
        mapping_service.verify_mapping(
            mapping_id, actor=values.get("actor") or "local-admin",
        )
        mapping_service.promote_mapping(
            mapping_id, actor=values.get("actor") or "local-admin",
        )
        return RedirectResponse(
            f"{return_to}{'&' if '?' in return_to else '?'}notice={quote('Drive source connected')}", status_code=303,
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(return_to, exc)


@app.post("/dev/{slug}/job")
async def enqueue_job_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    progress = {}
    if values.get("job_type") == "verify_mapping":
        mappings = db.list_drive_mappings(slug)
        mapping = next((item for item in mappings if item.get("is_current")), None) or (mappings[0] if mappings else None)
        if mapping:
            progress["mapping_id"] = mapping["id"]
    if values.get("job_type") == "publish_webflow":
        progress["confirmation"] = values.get("confirmation")
    try:
        job_service.enqueue(
            values.get("job_type", ""), slug, requested_by="local-admin",
            progress=progress,
        )
        return_to = values.get("return_to") or f"/dev/{slug}"
        if not return_to.startswith("/") or return_to.startswith("//"):
            return_to = f"/dev/{slug}"
        separator = "&" if "?" in return_to else "?"
        return RedirectResponse(f"{return_to}{separator}notice=Job%20queued", status_code=303)
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(f"/dev/{slug}", exc)


@app.post("/dashboard/property-listings/sync")
async def sync_property_listings_form(request: Request):
    _init()
    values = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
    return_to = _return_path((values.get("return_to") or [""])[0], "/dashboard")
    slugs = list(dict.fromkeys(
        slug.strip() for slug in values.get("dev_slug", []) if slug.strip()
    ))
    if not slugs:
        return _redirect_error(return_to, ValueError("select at least one development"))
    queued = blocked = failed = 0
    for slug in slugs:
        try:
            reason = webflow_service.property_listing_pipeline_block_reason(slug)
            if reason:
                blocked += 1
                continue
            job_service.enqueue(
                webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
                slug,
                requested_by="local-admin",
                progress={"publish": False, "pipeline": "full_property_listing"},
            )
            queued += 1
        except (TypeError, ValueError, RuntimeError):
            failed += 1
    summary = [f"{queued} full pipeline job{'s' if queued != 1 else ''} queued"]
    if blocked:
        summary.append(f"{blocked} blocked")
    if failed:
        summary.append(f"{failed} failed to queue")
    return RedirectResponse(
        f"{return_to}{'&' if '?' in return_to else '?'}notice={quote('Property Listings: ' + ', '.join(summary))}",
        status_code=303,
    )


@app.post("/dashboard/property-listings/publish")
async def quick_publish_property_listings_form(request: Request):
    """Queue the same reviewed publication job used by the Operations desk."""
    _ops_init()
    values = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
    return_to = _return_path((values.get("return_to") or [""])[0], "/dashboard")
    slugs = list(dict.fromkeys(
        slug.strip() for slug in values.get("dev_slug", []) if slug.strip()
    ))
    if not slugs:
        return _redirect_error(return_to, ValueError("select at least one development"))

    queued = active = blocked = failed = 0
    for slug in slugs:
        try:
            result = operations_service.publish_listing(
                slug,
                confirmation=f"publish-listing:{slug}",
                actor="local-admin",
            )
            if result.get("status") == "already_active":
                active += 1
            else:
                queued += 1
        except operations_service.PublicationBlocked:
            blocked += 1
        except (TypeError, ValueError, RuntimeError):
            failed += 1

    summary = [f"{queued} publication job{'s' if queued != 1 else ''} queued"]
    if active:
        summary.append(f"{active} already active")
    if blocked:
        summary.append(f"{blocked} blocked")
    if failed:
        summary.append(f"{failed} failed to queue")
    return RedirectResponse(
        f"{return_to}{'&' if '?' in return_to else '?'}notice={quote('Listings: ' + ', '.join(summary))}",
        status_code=303,
    )


@app.post("/dev/{slug}/sync")
async def sync_webflow_form(request: Request, slug: str):
    _init()
    if not db.get_development(slug):
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    values = _form_values(await request.body())
    return_to = _return_path(values.get("return_to"), "/dashboard")
    try:
        reason = webflow_service.property_listing_pipeline_block_reason(slug)
        if reason:
            message = f"Property Listing pipeline is blocked: {reason}"
            return RedirectResponse(
                f"{return_to}{'&' if '?' in return_to else '?'}error={quote(message)}",
                status_code=303,
            )
        job = job_service.enqueue(
            webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
            slug,
            requested_by="local-admin",
            progress={"publish": False, "pipeline": "full_property_listing"},
        )
        message = (
            f"Full Property Listing pipeline queued (job {job['id']}); "
            "it will create all fields as a staged draft without publishing"
        )
        return RedirectResponse(
            f"{return_to}{'&' if '?' in return_to else '?'}notice={quote(message)}",
            status_code=303,
        )
    except Exception as exc:
        return _redirect_error(return_to, exc)


@app.post("/dev/{slug}/webflow-link")
async def link_webflow_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    return_to = _return_path(values.get("return_to"), f"/dev/{slug}")
    try:
        webflow_service.link_existing(
            slug,
            values.get("collection_kind") or webflow_service.MCP_COLLECTION,
            values.get("collection_id", ""),
            values.get("item_id", ""),
            match_method="reviewed",
            actor="local-admin",
        )
        return RedirectResponse(
            f"{return_to}{'&' if '?' in return_to else '?'}notice={quote('Webflow item linked')}", status_code=303,
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(f"{return_to}#webflow", exc)


@app.post("/dev/{slug}/property-listing/remap")
async def remap_property_listing_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    item_id = values.get("item_id", "")
    replace_existing = values.get("replace_existing") == "1"
    return_to = _return_path(values.get("return_to"), f"/dev/{slug}")
    anchor = "#webflow" if return_to == f"/dev/{slug}" else ""
    expected_confirmation = (
        f"replace:{slug}:{item_id}" if replace_existing
        else f"remap:{slug}:{item_id}"
    )
    if values.get("confirmation") != expected_confirmation:
        return _property_review_redirect(
            return_to, "error", f"Type {expected_confirmation} to confirm this remap",
            anchor,
        )
    try:
        result = webflow_service.remap_property_listing(
            slug, item_id, replace=replace_existing, actor="local-admin",
        )
        if result.get("reassigned_from"):
            message = f"Property Listing reassigned from {result['reassigned_from']}"
        else:
            message = "Property Listing remapped"
        return _property_review_redirect(return_to, "notice", message, anchor)
    except (TypeError, ValueError, RuntimeError) as exc:
        return _property_review_redirect(return_to, "error", str(exc), anchor)


@app.post("/dev/{slug}/property-listing/decision")
async def property_listing_decision_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    item_id = values.get("item_id", "")
    decision = values.get("decision", "")
    return_to = _return_path(values.get("return_to"), f"/dev/{slug}")
    anchor = "#webflow" if return_to == f"/dev/{slug}" else ""
    expected_confirmation = f"{decision}:{slug}:{item_id}"
    if decision not in {"distinct", "restore"}:
        return _property_review_redirect(
            return_to, "error", "Unknown Property Listing review decision", anchor,
        )
    if values.get("confirmation") != expected_confirmation:
        return _property_review_redirect(
            return_to, "error", f"Type {expected_confirmation} to confirm this decision",
            anchor,
        )
    try:
        # Use the operations boundary here as well as from the JS operations
        # desk. The low-level matcher records the decision, but the operations
        # handler also resolves/resumes a publication job paused on duplicate
        # review and refreshes the durable publication projection.
        result = operations_service.decide_webflow_candidate(
            slug, item_id, decision, actor="local-admin",
        )
        resumed = result.get("resumed_jobs") or []
        if result.get("status") == "excluded":
            message = (
                "Candidate marked as a separate listing; publication resumed"
                if resumed
                else "Candidate marked as a separate listing; the pipeline can create a new item"
            )
        else:
            message = "Candidate restored for review"
        return _property_review_redirect(return_to, "notice", message, anchor)
    except (TypeError, ValueError, RuntimeError) as exc:
        return _property_review_redirect(return_to, "error", str(exc), anchor)


@app.post("/dev/{slug}/archive")
async def archive_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    return_to = _return_path(values.get("return_to"), "/dashboard")
    try:
        development_service.archive_development(
            slug, reason=values.get("reason", ""), actor="local-admin",
            confirmation=values.get("confirmation"),
        )
        return RedirectResponse(
            f"{return_to}{'&' if '?' in return_to else '?'}notice=Development%20archived",
            status_code=303,
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(return_to, exc)


@app.post("/dev/{slug}/restore")
async def restore_form(request: Request, slug: str):
    _init()
    values = _form_values(await request.body())
    return_to = _return_path(values.get("return_to"), "/dashboard")
    try:
        development_service.change_lifecycle(
            slug, "candidate", actor="local-admin",
            confirmation=values.get("confirmation"),
        )
        return RedirectResponse(
            f"{return_to}{'&' if '?' in return_to else '?'}notice=Development%20restored",
            status_code=303,
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        return _redirect_error(return_to, exc)


@app.get("/", response_class=HTMLResponse)
def admin_index(request: Request, q: str = "", missing: int = 1,
                saved: int = 0) -> HTMLResponse:
    params = {}
    if q.strip():
        params["q"] = q.strip()
    if missing:
        params["missing_field"] = "location"
    if saved:
        params["notice"] = "Location saved"
    query = urlencode(params)
    return RedirectResponse(f"/operations?{query}" if query else "/operations", status_code=302)


@app.get("/dev/{slug}", response_class=HTMLResponse)
def admin_development(request: Request, slug: str, error: str | None = None,
                      saved: int = 0, notice: str | None = None,
                      return_to: str | None = None) -> HTMLResponse:
    _init()
    dev = db.get_development(slug)
    if dev is None:
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    queue_return_to = _return_path(return_to, "/dashboard")
    context = {
        "request": request, **_dev_view(dev), "error": error,
        "saved": bool(saved), "notice": notice,
        "return_to": queue_return_to,
        "detail_return_to": _dev_detail_path(slug, queue_return_to),
    }
    return HTMLResponse(_env.get_template("development.html").render(**context))


@app.post("/dev/{slug}/location")
async def save_location(request: Request, slug: str):
    _init()
    dev = db.get_development(slug)
    if dev is None:
        raise HTTPException(status_code=404, detail=f"Development '{slug}' not found")
    values = _form_values(await request.body())
    return_to = _return_path(values.get("return_to"), f"/dev/{slug}")
    try:
        lat, lng, address = _parse_location(await request.body())
    except ValueError as exc:
        return _redirect_error(return_to, exc)
    db.set_development_gmaps(slug, lat, lng, address)
    return RedirectResponse(
        f"{return_to}{'&' if '?' in return_to else '?'}saved=1", status_code=303,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("MCP_ADMIN_HOST", "127.0.0.1"),
        port=int(os.getenv("MCP_ADMIN_PORT", "8767")),
    )
