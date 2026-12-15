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
    python scripts/resolve_locations.py --adjudicate-open --dry-run --limit 25
    python scripts/resolve_locations.py --audit [--apply]

Candidate gathering stays code (Google Places and geocoding of source-stated
addresses); the final accept/reject decision is made by the location AI agent
(`mcp_server.location_review`). Runs weekly from
`reaiupdate/bin/launch_basetotal_sync.sh` for developments that have never been
looked up (no pin, no review case) and for open location cases whose input hash
changed. `--audit` is a one-off operator check, not part of the schedule: a saved
location does not change.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import db, location_review, operations_service  # noqa: E402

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

# Where each catalogue town is, and how far from its centre a development in it can
# be. A resolved point outside its own town is not saved, whatever the lookup says:
# the earlier automatic run pinned `petrus` (Puerto Morelos) on "Petrus Condos" in
# Playa del Carmen, 30 km away, and that kind of wrong pin looks exactly like a right
# one on a listing page. A town not in this table is never resolved automatically.
TOWNS: dict[str, tuple[float, float, float]] = {
    # name: (lat, lng, radius_km)
    "tulum": (20.2114, -87.4654, 22.0),
    "tulum country": (20.2114, -87.4654, 30.0),
    "playa del carmen": (20.6296, -87.0739, 14.0),
    "cancun": (21.1619, -86.8515, 25.0),
    "puerto morelos": (20.8476, -86.8754, 15.0),
    "puerto aventuras": (20.4985, -87.2290, 8.0),
    "akumal": (20.3960, -87.3140, 8.0),
    "chemuyil": (20.3500, -87.3600, 8.0),
    "tankah": (20.2600, -87.4100, 8.0),
    "soliman": (20.2700, -87.3800, 8.0),
    "bacalar": (18.6779, -88.3953, 25.0),
    "mahahual": (18.7126, -87.7090, 20.0),
    "cozumel": (20.4230, -86.9223, 30.0),
    "holbox": (21.5240, -87.3780, 15.0),
    "isla mujeres": (21.2320, -86.7310, 15.0),
}
# Two differently named developments on the identical point means the lookup
# returned one place for both (an area plus-code, a developer's office, a
# neighbour), so at least one is wrong. 15 m is one point, not two adjacent lots.
# Phases and duplicate rows of one project ("narai" / "narai-tulum",
# "santamar" / "santamar-prime") legitimately share a point.
_SHARED_POINT_KM = 0.015
# Words that do not identify a development on their own.
_GENERIC_NAME_WORDS = {
    "villas", "villa", "residences", "residence", "residencial", "condos", "condo",
    "casa", "casas", "tower", "towers", "torre", "living", "homes", "home", "suites",
    "lofts", "loft", "tulum", "playa", "carmen", "cancun", "bacalar", "beach",
    "the", "fase", "phase", "etapa", "luxury", "boutique", "studios", "departamentos",
    # Neighbourhoods and areas: a place called "Villa Tulum Zama" is named after
    # Aldea Zama, which says where it is, not which development it is.
    "zama", "aldea", "veleta", "centro", "downtown", "ejidal", "playacar", "akumal",
    "mayakoba", "region", "puerto", "morelos", "aventuras", "cozumel", "holbox",
    "mahahual", "isla", "mujeres", "quintana", "roo", "del", "de", "la", "el", "by",
}
# Place types that are a business, not a residential development. A development
# name shared with a restaurant, shop or office is a collision, never a location.
_NOT_A_DEVELOPMENT = {
    "restaurant", "food", "bar", "cafe", "night_club", "store", "clothing_store",
    "gym", "spa", "health", "school", "church", "place_of_worship", "finance",
    "local_government_office", "travel_agency", "beauty_salon", "car_rental",
    "tourist_attraction", "park", "natural_feature", "hospital", "doctor",
}
# A lodging is accepted only when its own name says it is a residential project.
_PROPERTY_WORDS = {"condos", "condo", "residences", "residence", "residencial",
                   "living", "villas", "lofts", "towers", "tower", "torre", "homes"}


def exact_name(candidate: dict, dev: dict) -> bool:
    """Whether a place is unambiguously this development by name alone.

    The place's identifying words must equal the development's (town names and
    generic words removed: "Tuane Tulum" is "Tuane"; "Sunset Centro" is not
    "Sunset" plus nothing, because "Sunset" and the place both reduce to one word
    only when nothing else distinguishes them). Extra words mean a different or
    broader place: "Tok Desarrollos" is a developer's office, "Xibalba DK" another
    project. A business type disqualifies, and a lodging must call itself a
    residential project.
    """
    own = set(_identifying(str(dev.get("name") or "")))
    place = set(_identifying(candidate.get("name") or ""))
    if not own or own != place:
        return False
    types = set(candidate.get("types") or [])
    # A street, neighbourhood or locality that shares the name ("Selva Norte" is a
    # route in Tulum) is an area, not a building: only an establishment qualifies.
    if not types & {"establishment", "premise"}:
        return False
    if types & _NOT_A_DEVELOPMENT:
        return False
    if "lodging" in types:
        words = set(re.split(r"\W+", _fold(candidate.get("name") or "").casefold()))
        if not words & _PROPERTY_WORDS:
            return False
    return True


def _km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    import math

    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def in_town(dev: dict, lat: float, lng: float) -> bool:
    """Whether a point lies inside the development's own catalogue town."""
    town = TOWNS.get(" ".join(str(dev.get("location") or "").casefold().split()))
    if not town:
        return False
    return _km(town[0], town[1], lat, lng) <= town[2]


def _identifying(name: str) -> list[str]:
    return [t for t in re.split(r"\W+", _fold(name).casefold())
            if len(t) > 1 and t not in _GENERIC_NAME_WORDS]


def _fold(value: str) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def same_project(left: dict, right: dict) -> bool:
    """Whether two rows name one project: one's identifying words contain the other's."""
    a = set(_identifying(left.get("name") or left.get("slug") or ""))
    b = set(_identifying(right.get("name") or right.get("slug") or ""))
    if a and b and (a <= b or b <= a):
        return True
    # One name written two ways: "Dejavu" / "Deja Vu", "Ekabtulum" / "Ekab Tulum".
    joined_a, joined_b = "".join(sorted(a)), "".join(sorted(b))
    flat_a = re.sub(r"[^a-z0-9]", "", _fold(left.get("name") or "").casefold())
    flat_b = re.sub(r"[^a-z0-9]", "", _fold(right.get("name") or "").casefold())
    return bool(flat_a) and (flat_a == flat_b or joined_a == joined_b)


def conflicts(dev: dict, lat: float, lng: float, candidate: dict | None,
              others: list[dict]) -> str | None:
    """Why a point that passed the lookup must still go to a person, or None.

    `others` is every other development (slug, name, gmaps_lat, gmaps_lng).
    """
    for other in others:
        if other["slug"] == dev["slug"]:
            continue
        olat, olng = other.get("gmaps_lat"), other.get("gmaps_lng")
        if olat is not None and olng is not None and \
                _km(lat, lng, float(olat), float(olng)) <= _SHARED_POINT_KM \
                and not same_project(dev, other):
            return f"same point as {other['slug']}"
    if candidate:
        place = set(_identifying(candidate.get("name") or ""))
        own = set(_identifying(dev.get("name") or ""))
        for other in others:
            if other["slug"] == dev["slug"]:
                continue
            theirs = set(_identifying(other.get("name") or ""))
            # The place is named more completely by another development: "Petrus
            # Condos" is `petrus-condos`, not `petrus`.
            if theirs and theirs <= place and len(theirs) > len(own & place):
                return f"place name matches {other['slug']}"
            # Two catalogue rows the place cannot tell apart ("Petrus" and "Petrus
            # Condos" both reduce to "petrus"): which one it is, a person decides.
            if theirs and theirs == own and own <= place:
                return f"place name also fits {other['slug']}"
    return None


def api_key() -> str | None:
    try:
        from dotenv import load_dotenv

        load_dotenv("/MCP/.env")
        load_dotenv("/REAIupdate/.env")
    except ImportError:  # the key may already be in the environment
        pass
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
            "types": list(item.get("types") or []),
        })
    return results


def _mentions(candidate: dict, dev: dict) -> bool:
    """Whether a candidate result actually names this development.

    The false positives that made this manual are name collisions — a beach club
    and a condo development sharing a word. A candidate counts only when the
    development's own name appears in the result's name or address.
    """
    # The place's own name, not its address: "Calle Arrecife, selva escondido" is a
    # street, and a development called "Selva Escondida" is not on it by that fact.
    # Generic words ("Villas", "Tulum") identify nothing and do not count.
    tokens = _identifying(str(dev.get("name") or ""))
    if not tokens:
        return False
    place = set(_identifying(candidate.get("name") or ""))
    return all(token in place for token in tokens)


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


def resolve(dev: dict, key: str, others: list[dict] | None = None) -> dict:
    """One development, gated: a point is saved only if it is provably this one.

    Accuracy over filling: every "resolve" from the lookup must also lie inside the
    development's own town and must not collide with another development. Failing
    either turns it into a proposal with the candidate kept for a reviewer.
    """
    result = _resolve(dev, key)
    if result["outcome"] != "resolve":
        return result
    lat, lng = result["latitude"], result["longitude"]
    reason = None
    if not in_town(dev, lat, lng):
        reason = f"outside {dev.get('location') or 'an unknown town'}"
    else:
        reason = conflicts(dev, lat, lng, result.get("candidate"), others or [])
    if reason:
        candidate = dict(result.get("candidate") or {})
        candidate.setdefault("latitude", lat)
        candidate.setdefault("longitude", lng)
        return {"outcome": "propose", "candidate": candidate,
                "evidence": result.get("evidence"), "reason": reason}
    return result


def _resolve(dev: dict, key: str) -> dict:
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
                    "outcome": "resolve" if found["address"] or exact_name(candidate, dev)
                    else "propose",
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


def open_location_cases() -> dict[str, list[dict]]:
    """Open location review cases grouped by development slug."""
    rows = db.get_conn().execute(
        """SELECT * FROM catalog_review_cases
           WHERE status='open'
             AND case_type IN ('location_proposed', 'location_unresolved')
             AND dev_slug IS NOT NULL
           ORDER BY updated_at, id"""
    ).fetchall()
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        item = dict(row)
        grouped.setdefault(str(item["dev_slug"]), []).append(item)
    return grouped


def _cases_for(slug: str) -> list[dict]:
    return [
        case for case in db.list_review_cases(status="open", dev_slug=slug, limit=200)
        if case.get("case_type") in location_review.LOCATION_CASE_TYPES
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG")
    parser.add_argument("--pending", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the decision per slug and write nothing")
    parser.add_argument("--adjudicate-open", action="store_true",
                        help="adjudicate open location_proposed/location_unresolved "
                             "cases (never developments that already have a pin)")
    parser.add_argument("--audit", action="store_true",
                        help="check saved pins against the same rules; with --apply, "
                             "move a failing automatic pin to review")
    args = parser.parse_args()

    all_devs = db.list_developments(limit=100_000)
    others = [
        {"slug": d["slug"], "name": d.get("name"), "gmaps_lat": d.get("gmaps_lat"),
         "gmaps_lng": d.get("gmaps_lng"), "parent_slug": d.get("parent_slug"),
         "lifecycle_state": d.get("lifecycle_state")}
        for d in all_devs
    ]
    if args.audit:
        return audit(others, apply=args.apply)

    open_cases_map = open_location_cases()
    if args.dev:
        devs = []
        for slug in args.dev:
            dev = db.get_development(slug)
            if not dev:
                raise SystemExit(f"unknown development: {slug}")
            devs.append(dev)
    elif args.adjudicate_open:
        devs = []
        for slug in open_cases_map:
            dev = db.get_development(slug)
            if not dev or dev.get("lifecycle_state") != "active":
                continue
            if dev.get("gmaps_lat") is not None or dev.get("gmaps_lng") is not None:
                continue
            devs.append(dev)
        if args.limit:
            devs = devs[: args.limit]
    else:
        # Weekly run: (a) active developments without a pin and without any
        # location case, plus (b) open location cases (their input hash decides
        # inside the loop whether the model is called again).
        attempted = already_attempted()
        devs = [d for d in all_devs
                if d.get("lifecycle_state") == "active"
                and d.get("gmaps_lat") is None and d.get("gmaps_lng") is None
                and d["slug"] not in attempted]
        devs = [d for d in devs if (d.get("location") or "").strip()]
        seen = {d["slug"] for d in devs}
        for slug in open_cases_map:
            if slug in seen:
                continue
            dev = db.get_development(slug)
            if not dev or dev.get("lifecycle_state") != "active":
                continue
            if dev.get("gmaps_lat") is not None or dev.get("gmaps_lng") is not None:
                continue
            devs.append(dev)
            seen.add(slug)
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

    apply = bool(args.apply and not args.dry_run)
    accepted = rejected = unavailable = skipped = 0
    for dev in devs:
        if dev.get("gmaps_lat") is not None or dev.get("gmaps_lng") is not None:
            skipped += 1
            print(f"SKIP     {dev['slug']:30s} already has a map pin")
            continue
        cases = open_cases_map.get(dev["slug"]) or _cases_for(dev["slug"])
        stored_candidates, stored_decision = location_review.stored_inputs(cases)
        try:
            packet, decision = location_review.adjudicate(
                dev, key, others, stored_candidates=stored_candidates,
                stored_decision=stored_decision,
            )
        except Exception as exc:  # noqa: BLE001 - report and continue
            log.error("failed %s: %s", dev["slug"], exc)
            continue
        if decision.get("unavailable"):
            unavailable += 1
            print(f"DEFER    {dev['slug']:30s} provider unavailable; retry later: "
                  f"{(decision.get('reason') or '')[:120]}")
            continue
        outcome = decision.get("decision")
        cached = " (cached)" if decision.get("cached") else ""
        if outcome == "accept":
            accepted += 1
            print(f"ACCEPT{cached:9s} {dev['slug']:30s} "
                  f"place_id={decision.get('place_id')} "
                  f"confidence={decision.get('confidence')} "
                  f"reason={(decision.get('reason') or '')[:100]}")
            if apply:
                try:
                    location_review.persist(dev, decision, packet, cases)
                except Exception as exc:  # noqa: BLE001 - report and continue
                    log.error("failed to save %s: %s", dev["slug"], exc)
                    continue
                chosen = next((c for c in packet.get("candidates") or []
                               if c.get("place_id") == decision.get("place_id")), None)
                for other in others:
                    if other["slug"] == dev["slug"] and chosen:
                        other["gmaps_lat"] = chosen["latitude"]
                        other["gmaps_lng"] = chosen["longitude"]
        else:
            rejected += 1
            print(f"REJECT{cached:9s} {dev['slug']:30s} "
                  f"reason={(decision.get('reason') or '')[:120]}")
            if apply and not decision.get("cached"):
                try:
                    location_review.persist(dev, decision, packet, cases)
                except Exception as exc:  # noqa: BLE001 - report and continue
                    log.error("failed to save %s: %s", dev["slug"], exc)

    print(f"\naccepted {accepted}, rejected {rejected}, unavailable {unavailable}, "
          f"skipped {skipped}" + (" (dry run, nothing written)" if args.dry_run else ""))
    return 0


def already_attempted() -> set[str]:
    """Developments with an open location case (adjudicated through that case).

    A development with no pin whose cases are all resolved (for example a pin
    later withdrawn) is looked up again instead of being skipped forever.
    """
    return {
        str(row[0]) for row in db.get_conn().execute(
            "SELECT DISTINCT dev_slug FROM catalog_review_cases "
            "WHERE case_type IN ('location_proposed', 'location_unresolved') "
            "AND status = 'open' AND dev_slug IS NOT NULL"
        )
    }


def _operator_confirmed() -> set[str]:
    """Developments whose pin a person saved; an audit reports these, never clears."""
    return {
        str(row[0]) for row in db.get_conn().execute(
            "SELECT DISTINCT dev_slug FROM change_events WHERE event_type='location_saved'"
        )
    }


def audit(others: list[dict], *, apply: bool) -> int:
    """Check every saved pin in a known town against the resolver's own rules.

    A pin outside its development's town, or on the same spot as another
    development, is not trusted. With `--apply` an automatic pin that fails is
    cleared and a review case keeps it as the candidate, so nothing is lost and
    nothing wrong stays on a listing. A pin a person confirmed is only reported.
    """
    confirmed = _operator_confirmed()
    failing = []
    for dev in db.list_developments(limit=100_000):
        lat, lng = dev.get("gmaps_lat"), dev.get("gmaps_lng")
        town = " ".join(str(dev.get("location") or "").casefold().split())
        if lat is None or lng is None or town not in TOWNS:
            continue
        lat, lng = float(lat), float(lng)
        reason = None
        if not in_town(dev, lat, lng):
            reason = f"outside {dev.get('location')}"
        else:
            reason = conflicts(dev, lat, lng, None, others)
        if reason:
            failing.append((dev, reason))

    cleared = 0
    for dev, reason in failing:
        kept = dev["slug"] in confirmed
        print(f"  {'REPORT' if kept else 'REJECT'} {dev['slug']:30s} "
              f"{dev.get('location') or '?':16s} {reason}  "
              f"[{(dev.get('gmaps_formatted_address') or '')[:50]}]")
        if apply and not kept:
            db.open_review_case(
                "location_proposed", "medium",
                f"Map point needs confirming for {dev.get('name') or dev['slug']}",
                dev_slug=dev["slug"],
                evidence={"candidate": {
                    "latitude": dev.get("gmaps_lat"), "longitude": dev.get("gmaps_lng"),
                    "address": dev.get("gmaps_formatted_address")},
                    "reason": f"saved pin failed audit: {reason}"},
                dedupe_key=f"location_proposed:{dev['slug']}",
            )
            db.clear_development_gmaps(dev["slug"])
            db.record_change_event(
                "location_rejected", "warning", "resolve_locations",
                f"Map point removed for {dev['slug']}: {reason}", dev_slug=dev["slug"],
                details={"latitude": dev.get("gmaps_lat"),
                         "longitude": dev.get("gmaps_lng"), "reason": reason},
                dedupe_key=f"location_rejected:{dev['slug']}:{dev.get('gmaps_lat')}",
            )
            cleared += 1
    print(f"\naudited pins failing the rules: {len(failing)}, cleared {cleared}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
