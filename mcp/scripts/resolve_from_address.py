# -*- coding: utf-8 -*-
"""Give a development a map point from the address on its own row.

`scripts/resolve_locations.py` resolves from documents and only saves a point it
can corroborate; that is the right default for the weekly run. Some developments
never get there — no map link, no street in a text file — while their catalogue
row already holds the address an operator read off the brochure
(`gmaps_formatted_address`). This turns that address into coordinates through the
Maps geocoder, and applies the same gates the document resolver applies: the
point must lie inside the development's own town, and must not sit on another
development's point.

Written for a first publication experiment: it is not on a schedule. An operator
runs it for named developments, sees the address and the point, and decides.
"""
from __future__ import annotations

import argparse
import importlib.util
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import db  # noqa: E402

log = logging.getLogger("resolve_from_address")
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"


def _resolver():
    """The document resolver, for its town table, gates and evidence format."""
    path = Path(__file__).resolve().parent / "resolve_locations.py"
    spec = importlib.util.spec_from_file_location("resolve_locations", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _key() -> str:
    for name in ("GOOGLE_GEOCODING_API_KEY", "GOOGLE_MAPS_API_KEY"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    raise SystemExit("no Google geocoding key in the environment")


def geocode(address: str, key: str) -> dict | None:
    import requests

    response = requests.get(GEOCODE_URL, params={
        "address": address, "region": "mx", "language": "es", "key": key,
    }, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "OK":
        log.warning("geocode %r: %s", address, payload.get("status"))
        return None
    result = (payload.get("results") or [None])[0] or {}
    location = ((result.get("geometry") or {}).get("location") or {})
    if location.get("lat") is None:
        return None
    return {"latitude": float(location["lat"]), "longitude": float(location["lng"]),
            "address": result.get("formatted_address") or address,
            "place_id": result.get("place_id") or "",
            "types": list(result.get("types") or [])}


def plan(dev_slug: str, key: str, others: list[dict]) -> dict:
    dev = db.get_development(dev_slug)
    if not dev:
        raise SystemExit(f"unknown development: {dev_slug}")
    if dev.get("gmaps_lat") is not None:
        return {"slug": dev_slug, "outcome": "has_pin",
                "latitude": dev["gmaps_lat"], "longitude": dev["gmaps_lng"]}
    address = (dev.get("gmaps_formatted_address") or "").strip()
    if not address:
        return {"slug": dev_slug, "outcome": "no_address"}
    found = geocode(address, key)
    if not found:
        return {"slug": dev_slug, "outcome": "not_found", "address": address}
    rl = _resolver()
    if not rl.in_town(dev, found["latitude"], found["longitude"]):
        return {"slug": dev_slug, "outcome": "outside_town", "address": address, **found}
    reason = rl.conflicts(dev, found["latitude"], found["longitude"], None, others)
    if reason:
        return {"slug": dev_slug, "outcome": "conflict", "reason": reason,
                "address": address, **found}
    return {"slug": dev_slug, "outcome": "resolve", "address": address, **found}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", required=True, metavar="SLUG")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    key = _key()
    others = [{"slug": d["slug"], "name": d.get("name"), "gmaps_lat": d.get("gmaps_lat"),
               "gmaps_lng": d.get("gmaps_lng")}
              for d in db.list_developments(limit=100_000)]
    resolved = 0
    for slug in args.dev:
        result = plan(slug, key, others)
        log.info("%-10s %-26s %s", result["outcome"], slug,
                 (result.get("address") or result.get("reason") or "")[:70])
        if result["outcome"] == "resolve" and args.apply:
            db.set_development_gmaps(slug, result["latitude"], result["longitude"],
                                     result["address"])
            db.record_change_event(
                "location_resolved", "info", "resolve_from_address",
                f"Map point geocoded from the recorded address for {slug}",
                dev_slug=slug,
                details={"latitude": result["latitude"], "longitude": result["longitude"],
                         "place_id": result.get("place_id"), "address": result["address"]},
                dedupe_key=f"location_resolved:{slug}:{result['latitude']}:{result['longitude']}",
            )
            for other in others:
                if other["slug"] == slug:
                    other["gmaps_lat"] = result["latitude"]
                    other["gmaps_lng"] = result["longitude"]
            resolved += 1
        elif result["outcome"] == "resolve":
            resolved += 1
    print(f"resolvable {resolved} of {len(args.dev)}; applied={args.apply}")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
