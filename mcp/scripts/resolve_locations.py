# -*- coding: utf-8 -*-
"""Resolve a map point from the sources, or say what is missing.

The pipeline's last manual step is the map point, and it became manual because an
automatic geocoder could not tell one development from a neighbour with a similar
name — so a wrong pin looked like a success (`docs/listing-content-architecture.md`
§5.9). This is the bounded version of that automation: it proposes from the
development's own sources, and it only records a coordinate it can corroborate.

Three outcomes, and only the middle one needs a human:

    resolve   the source states an address or a map link, and the lookup agrees
    propose   a plausible candidate exists but is not provable — a review case with
              the candidate and the quote
    escalate  nothing in the sources locates it

Every resolved coordinate carries its evidence, the same way extraction records
`fact_evidence`. A value without evidence is a guess, which is what the human
step existed to avoid.

Usage:
    python scripts/resolve_locations.py --pending
    python scripts/resolve_locations.py --dev bellenty-villas
    python scripts/resolve_locations.py --apply --limit 25
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import db, operations_service  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("resolve_locations")

PLACES_URL = "https://maps.googleapis.com/maps/api/place/textsearch/json"
# A quoted street address in a brochure: "Calle 38 Norte", "Av. Tulum 1028",
# "Carretera Tulum-Boca Paila km 7". Deliberately narrow — this is the signal that
# is safe to corroborate, not prose that mentions a neighbourhood.
_ADDRESS_RE = re.compile(
    r"(?i)\b((?:av(?:enida)?\.?|calle|carr(?:etera)?\.?|boulevard|blvd\.?)\s+"
    r"[A-Z0-9ÁÉÍÓÚÑ][^\n,.;]{2,60}?)(?=[,.;\n]|\s{2,}|\d{3,5}\s*$)"
)
_KM_RE = re.compile(r"(?i)\bkm\.?\s*(\d{1,3}(?:\.\d+)?)\b")
_COORD_RE = re.compile(r"(-?\d{1,2}\.\d{2,})\s*[,%2C]?\s*(-?\d{1,3}\.\d{2,})")


def api_key() -> str | None:
    return os.getenv("GOOGLE_GEOCODING_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY")


def _doc_texts(slug: str, limit: int = 6) -> list[tuple[str, str]]:
    """A few source texts per development, with the document name."""
    texts = []
    for doc in db.get_documents(slug)[:limit]:
        path = doc.get("text_path")
        if not path:
            continue
        try:
            texts.append((str(doc.get("drive_name") or ""), Path(path).read_text(errors="ignore")[:6000]))
        except OSError:
            continue
    return texts


def evidence(dev: dict) -> dict:
    """What in this development's own sources could locate it."""
    found: dict = {"address": None, "coords": None, "km": None, "document": None}

    # A map link in the row is already an operator's decision.
    url = str(dev.get("gmaps_url") or "")
    if match := _COORD_RE.search(url):
        found["coords"] = (float(match.group(1)), float(match.group(2)))
        found["document"] = "development.gmaps_url"
        return found

    for name, text in _doc_texts(dev["slug"]):
        if match := _COORD_RE.search(text):
            found["coords"] = (float(match.group(1)), float(match.group(2)))
            found["document"] = name
            return found
        if not found["address"] and (match := _ADDRESS_RE.search(text)):
            found["address"] = " ".join(match.group(1).split())
            found["document"] = name
        if not found["km"] and (match := _KM_RE.search(text)):
            found["km"] = match.group(0)
            if not found["document"]:
                found["document"] = name
    return found


def search(query: str, key: str) -> list[dict]:
    import requests

    response = requests.get(PLACES_URL, params={
        "query": query, "region": "mx", "language": "es", "key": key,
    }, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") not in ("OK", "ZERO_RESULTS"):
        raise RuntimeError(f"places returned {payload.get('status')}")
    results = []
    for item in payload.get("results") or []:
        geometry = (item.get("geometry") or {}).get("location") or {}
        lat, lng = geometry.get("lat"), geometry.get("lng")
        if lat is None or lng is None:
            continue
        results.append({
            "name": item.get("name") or "",
            "address": item.get("formatted_address") or "",
            "latitude": float(lat), "longitude": float(lng),
            "place_id": item.get("place_id") or "",
        })
    return results


def _mentions(candidate: dict, dev: dict) -> bool:
    """Whether a candidate result actually names this development.

    The false positives that made this manual are name collisions — a beach club
    and a condo development sharing a word. A candidate counts only when the
    development's own name appears in the result's name or address.
    """
    name = " ".join(str(dev.get("name") or "").casefold().split())
    haystack = " ".join(f"{candidate['name']} {candidate['address']}".casefold().split())
    tokens = [t for t in re.split(r"\W+", name) if len(t) > 3]
    if not tokens:
        return False
    return all(token in haystack for token in tokens)


def _echoes_address(candidate: dict, address: str | None) -> bool:
    """Whether the lookup returned the street the source quoted.

    This is the corroboration that turns a proposal into a resolution: the
    brochure says "Calle 38 Norte" and Maps returns a place on "Calle 38 Norte".
    Two independent sources agreeing on a street is a fact; one source guessing is
    not.
    """
    quoted = " ".join(str(address or "").casefold().split())
    if not quoted:
        return False
    returned = " ".join(f"{candidate['name']} {candidate['address']}".casefold().split())
    return quoted in returned


def resolve(dev: dict, key: str) -> dict:
    """One development: a resolution, a proposal, or an escalation."""
    found = evidence(dev)
    city = str(dev.get("location") or "").strip()
    zone = str(dev.get("zone") or "").strip()

    if found["coords"]:
        lat, lng = found["coords"]
        return {"outcome": "resolve", "latitude": lat, "longitude": lng,
                "evidence": {"document": found["document"],
                             "quote": f"{lat},{lng}"}}

    queries = []
    if found["address"]:
        queries.append(", ".join(filter(None, [found["address"], zone, city, "Quintana Roo"])))
    queries.append(", ".join(filter(None, [dev.get("name"), zone, city, "Quintana Roo"])))

    for query in queries:
        candidates = search(query, key)
        for candidate in candidates:
            if _mentions(candidate, dev):
                return {
                    "outcome": "resolve" if found["address"] else "propose",
                    "latitude": candidate["latitude"],
                    "longitude": candidate["longitude"],
                    "address": candidate["address"],
                    "candidate": candidate,
                    "evidence": {"document": found["document"], "quote": found["address"] or query},
                }
            if _echoes_address(candidate, found["address"]):
                return {
                    "outcome": "resolve",
                    "latitude": candidate["latitude"],
                    "longitude": candidate["longitude"],
                    "address": candidate["address"],
                    "candidate": candidate,
                    "evidence": {"document": found["document"],
                                 "quote": found["address"]},
                }
        if candidates:
            # A result exists but nothing proves it is this development.
            return {
                "outcome": "propose",
                "candidate": candidates[0],
                "evidence": {"document": found["document"],
                             "quote": found["address"] or query},
                "reason": "candidates found but none names this development",
            }

    return {"outcome": "escalate", "evidence": {"document": found["document"],
                                                "quote": found["address"] or found["km"]}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG")
    parser.add_argument("--pending", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    if args.dev:
        devs = []
        for slug in args.dev:
            dev = db.get_development(slug)
            if not dev:
                raise SystemExit(f"unknown development: {slug}")
            devs.append(dev)
    else:
        devs = [d for d in db.list_developments(limit=100_000)
                if d.get("lifecycle_state") == "active" and d.get("gmaps_lat") is None]
        devs = [d for d in devs if (d.get("location") or "").strip()]
        if args.limit:
            devs = devs[: args.limit]

    print(f"active developments without a map point: {len(devs)}")
    if args.pending:
        for dev in devs[:25]:
            print(f"  {dev['slug']:30s} {dev.get('location') or '?':16s} "
                  f"{(dev.get('zone') or '?')[:22]}")
        return 0

    key = api_key()
    if not key:
        log.error("GOOGLE_GEOCODING_API_KEY is not configured")
        return 2

    resolved = proposed = escalated = 0
    for dev in devs:
        try:
            result = resolve(dev, key)
        except Exception as exc:  # noqa: BLE001 - report and continue
            log.error("failed %s: %s", dev["slug"], exc)
            continue
        outcome = result["outcome"]
        if outcome == "resolve":
            resolved += 1
            log.info("RESOLVE  %-28s %s", dev["slug"],
                     (result.get("address") or "")[:60])
            if args.apply:
                db.set_development_gmaps(
                    dev["slug"], result["latitude"], result["longitude"],
                    result.get("address") or None,
                )
        elif outcome == "propose":
            proposed += 1
            candidate = result.get("candidate") or {}
            log.info("PROPOSE  %-28s %s", dev["slug"],
                     (candidate.get("address") or candidate.get("name") or "")[:60])
            if args.apply:
                db.open_review_case(
                    "location_proposed", "medium",
                    f"Map point proposed for {dev.get('name') or dev['slug']}",
                    dev_slug=dev["slug"],
                    evidence={"candidate": candidate, **result.get("evidence", {})},
                    dedupe_key=f"location_proposed:{dev['slug']}",
                )
        else:
            escalated += 1
            log.info("ESCALATE %-28s %s", dev["slug"],
                     (result.get("evidence") or {}).get("quote") or "no evidence")
            if args.apply:
                db.open_review_case(
                    "location_unresolved", "medium",
                    f"No source locates {dev.get('name') or dev['slug']}",
                    dev_slug=dev["slug"], evidence=result.get("evidence"),
                    dedupe_key=f"location_unresolved:{dev['slug']}",
                )

    print(f"\nresolved {resolved}, proposed {proposed}, escalated {escalated}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
