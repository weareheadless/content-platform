# -*- coding: utf-8 -*-
"""AI adjudication of map-point candidates.

Programmatic heuristics repeatedly failed to distinguish a development from a
same-name business or a neighbouring project, so the decision is made by an AI
agent and the code only enforces structure:

- candidates are gathered by code (Google Places text search over several
  queries plus geocoding of source-stated addresses) — the model never invents
  coordinates, it may only pick one candidate's ``place_id`` or choose none;
- one model call adjudicates the candidates against the development's own
  source excerpts, aliases and the nearby pinned developments;
- code validates the response shape, one schema repair retry, the chosen
  ``place_id`` belongs to the candidates, and an accept needs ``high``
  confidence plus a non-empty quote;
- the one non-structural gate kept is the same-pin rule: a pin within 20 m of
  another active development's pin is refused unless the pair is parent/unit
  and the model's reason explicitly says they are the same site.

An unavailable provider chain is "retry later", never "no location": no case or
pin is written. Decisions are cached on the case by an input hash over the
candidates, source excerpts and prompt version.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from . import db

log = logging.getLogger(__name__)

PROMPT_VERSION = "location-review-prompt-2"
AGENT_NAME = "location-agent"
PLACES_URL = "https://maps.googleapis.com/maps/api/place/textsearch/json"
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
MAX_CANDIDATES = 5
NEARBY_KM = 0.3
SAME_PIN_KM = 0.020
MAX_TOKENS = 4000
TIMEOUT = 300

LOCATION_CASE_TYPES = ("location_proposed", "location_unresolved")

# Deliberately narrow street-address pattern, shared with the historic resolver:
# "Calle 38 Norte", "Av. Tulum 1028", "Carretera Tulum-Boca Paila km 7".
_ADDRESS_RE = re.compile(
    r"(?i)\b((?:av(?:enida)?\.?|calle|carr(?:etera)?\.?|boulevard|blvd\.?)\s+"
    r"[A-Z0-9ÁÉÍÓÚÑ][^\n,.;]{2,60}?)(?=[,.;\n]|\s{2,}|\d{3,5}\s*$)"
)
_COORD_RE = re.compile(r"(-?\d{1,2}\.\d{2,})\s*[,%2C]?\s*(-?\d{1,3}\.\d{2,})")
# Anything in a document that could locate a property: address tokens, a
# colonia/lote/manzana, a landmark, a distance, a map link or coordinates.
_LOCATION_HINT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:ubicad[oa]s?|direcci[oó]n|domicilio|colonia|col\.|lote|manzana|"
    r"mz\.?|mza\.?|solar|supermanzana|esquina|frente\s+a|cerca\s+de|junto\s+a|"
    r"al\s+lado\s+de|entre\s+\d+|a\s+\d+\s*(?:minutos?|min\b|km\b|metros?\b)|"
    r"carretera|carr\.|calle|avenida|av\.|boulevard|blvd\.|km\.?\s*\d)\b"
    r"|(?:maps\.app\.goo\.gl|google\.[^/\s]+/maps|maps\.google\.[^/\s]+)"
    r"|-?\d{1,2}\.\d{2,}\s*,?\s*-?\d{1,3}\.\d{2,}"
    r")"
)


class ProviderUnavailable(RuntimeError):
    """No model provider in the chain could answer; retry later."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fold(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, a)))


def api_key() -> str | None:
    try:
        from dotenv import load_dotenv

        load_dotenv("/MCP/.env")
        load_dotenv("/REAIupdate/.env")
    except ImportError:  # the key may already be in the environment
        pass
    return os.getenv("GOOGLE_GEOCODING_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY")


# ---------------------------------------------------------------------------
# Candidate gathering (code only)
# ---------------------------------------------------------------------------

def places_text_search(query: str, key: str) -> list[dict]:
    """Google Places text search, normalized to the candidate shape."""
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
        place_id = str(item.get("place_id") or "")
        if lat is None or lng is None or not place_id:
            continue
        results.append(_candidate({
            "place_id": place_id,
            "name": item.get("name") or "",
            "address": item.get("formatted_address") or "",
            "latitude": float(lat),
            "longitude": float(lng),
            "types": list(item.get("types") or []),
        }))
    return results


def geocode_address(address: str, key: str) -> dict | None:
    """Geocode a source-stated address into one candidate, or None."""
    import requests

    response = requests.get(GEOCODE_URL, params={
        "address": address, "region": "mx", "language": "es", "key": key,
    }, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "OK":
        return None
    result = (payload.get("results") or [None])[0] or {}
    location = ((result.get("geometry") or {}).get("location") or {})
    place_id = str(result.get("place_id") or "")
    if location.get("lat") is None or location.get("lng") is None or not place_id:
        return None
    formatted = result.get("formatted_address") or address
    return _candidate({
        "place_id": place_id,
        "name": result.get("name") or formatted,
        "address": formatted,
        "latitude": float(location["lat"]),
        "longitude": float(location["lng"]),
        "types": list(result.get("types") or []),
    })


def _candidate(item: dict) -> dict:
    return {
        "place_id": str(item.get("place_id") or ""),
        "name": str(item.get("name") or ""),
        "address": str(item.get("formatted_address") or item.get("address") or ""),
        "latitude": float(item.get("latitude")),
        "longitude": float(item.get("longitude")),
        "types": sorted({str(t) for t in (item.get("types") or [])}),
    }


def _doc_texts(slug: str, limit: int = 8) -> list[tuple[str, str]]:
    texts = []
    for doc in db.get_documents(slug)[:limit]:
        path = doc.get("text_path")
        if not path:
            continue
        try:
            texts.append((str(doc.get("drive_name") or ""),
                          Path(path).read_text(errors="ignore")[:12000]))
        except OSError:
            continue
    return texts


def source_excerpts(dev: dict) -> list[dict]:
    """Short document excerpts that could locate the development."""
    excerpts: list[dict] = []
    seen: set[str] = set()

    def add(document: str, text: str) -> None:
        cleaned = " ".join(str(text or "").split())
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        excerpts.append({"document": document, "excerpt": cleaned[:500]})

    if dev.get("gmaps_url"):
        add("development.gmaps_url", str(dev["gmaps_url"]))
    if dev.get("gmaps_formatted_address"):
        add("development.gmaps_formatted_address",
            str(dev["gmaps_formatted_address"]))

    for name, text in _doc_texts(dev["slug"]):
        doc_added = 0
        for match in _LOCATION_HINT_RE.finditer(text):
            start = max(0, match.start() - 180)
            end = min(len(text), match.end() + 240)
            add(name or "document", text[start:end])
            doc_added += 1
            if doc_added >= 4:
                break
        if len(excerpts) >= 12:
            break
    return excerpts[:12]


def _aliases(slug: str, dev: dict | None = None) -> list[str]:
    raw = None
    try:
        overrides = db.get_development_fact_overrides(slug) or {}
        entry = overrides.get("aliases")
        if isinstance(entry, dict):
            raw = entry.get("value")
    except Exception:  # noqa: BLE001 - aliases are optional evidence
        raw = None
    if raw is None and dev:
        raw = dev.get("aliases")
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item or "").strip()]
    return []


def _quoted_addresses(dev: dict, excerpts: list[dict]) -> list[str]:
    addresses: list[str] = []
    candidates = [str(dev.get("gmaps_formatted_address") or "")]
    candidates.extend(str(item.get("excerpt") or "") for item in excerpts)
    for text in candidates:
        for match in _ADDRESS_RE.finditer(text):
            value = " ".join(match.group(1).split())
            if value and value not in addresses:
                addresses.append(value)
    return addresses[:3]


def gather_candidates(dev: dict, key: str, *, excerpts: list[dict] | None = None,
                      stored_candidates: list[dict] | None = None) -> list[dict]:
    """Collect up to five distinct candidate places from Places and geocoding."""
    if excerpts is None:
        excerpts = source_excerpts(dev)
    city = str(dev.get("location") or "").strip()
    zone = str(dev.get("zone") or "").strip()
    name = str(dev.get("name") or dev.get("slug") or "").strip()
    marketer = str(dev.get("marketer") or dev.get("developer") or "").strip()

    addresses = _quoted_addresses(dev, excerpts)
    queries: list[str] = []
    for address in addresses:
        queries.append(", ".join(filter(None, [address, zone, city, "Quintana Roo"])))
    if name:
        queries.append(", ".join(filter(None, [name, city, "Quintana Roo"])))
        if zone:
            queries.append(", ".join(filter(None, [name, zone, city])))
        if marketer:
            queries.append(", ".join(filter(None, [name, marketer, city])))

    found: list[dict] = []

    def add(candidate: dict | None) -> None:
        if not candidate or not candidate.get("place_id"):
            return
        if any(existing["place_id"] == candidate["place_id"] for existing in found):
            return
        if len(found) >= MAX_CANDIDATES:
            return
        found.append(_candidate(candidate))

    for address in addresses:
        try:
            add(geocode_address(address, key))
        except Exception as exc:  # noqa: BLE001 - keep the other queries
            log.warning("geocode %r failed: %s", address, exc)
    for query in queries:
        try:
            results = places_text_search(query, key)
        except Exception as exc:  # noqa: BLE001 - keep the other queries
            log.warning("places search %r failed: %s", query, exc)
            continue
        for candidate in results:
            add(candidate)

    # A previously proposed candidate stays available when a fresh lookup finds
    # fewer results (for example a key or quota issue) instead of losing it.
    for candidate in stored_candidates or []:
        if len(found) >= MAX_CANDIDATES:
            break
        if candidate.get("place_id") and candidate.get("latitude") is not None \
                and candidate.get("longitude") is not None:
            add(candidate)
    return found


# ---------------------------------------------------------------------------
# Packet, nearby pins, prompt
# ---------------------------------------------------------------------------

def nearby_pins(candidate: dict, dev_slug: str, others: list[dict],
                *, radius_km: float = NEARBY_KM) -> list[dict]:
    result = []
    for other in others:
        if other.get("slug") == dev_slug:
            continue
        if other.get("lifecycle_state", "active") != "active":
            continue
        lat, lng = other.get("gmaps_lat"), other.get("gmaps_lng")
        if lat is None or lng is None:
            continue
        distance = km(candidate["latitude"], candidate["longitude"],
                      float(lat), float(lng))
        if distance <= radius_km:
            result.append({
                "slug": other.get("slug"),
                "name": other.get("name") or other.get("slug"),
                "distance_m": round(distance * 1000),
            })
    result.sort(key=lambda item: item["distance_m"])
    return result[:5]


def build_packet(dev: dict, candidates: list[dict], excerpts: list[dict],
                 others: list[dict]) -> dict:
    nearby = {
        candidate["place_id"]: nearby_pins(candidate, dev["slug"], others)
        for candidate in candidates
    }
    return {
        "prompt_version": PROMPT_VERSION,
        "development": {
            "slug": dev.get("slug"),
            "name": dev.get("name"),
            "aliases": _aliases(dev["slug"], dev),
            "city": dev.get("location"),
            "zone": dev.get("zone"),
            "developer_or_marketer": dev.get("marketer") or dev.get("developer"),
            "property_type": dev.get("property_type"),
            "parent_slug": dev.get("parent_slug"),
        },
        "candidates": candidates,
        "nearby_pins": nearby,
        "source_excerpts": excerpts,
    }


def input_hash(packet: dict) -> str:
    """Stable hash over candidates, source excerpts and prompt version."""
    payload = {
        "prompt_version": packet.get("prompt_version") or PROMPT_VERSION,
        "development": packet.get("development"),
        "candidates": packet.get("candidates"),
        "source_excerpts": packet.get("source_excerpts"),
        "nearby_pins": packet.get("nearby_pins"),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_prompt(packet: dict) -> str:
    development = json.dumps(packet.get("development") or {}, ensure_ascii=False,
                             indent=2)
    candidates = json.dumps(packet.get("candidates") or [], ensure_ascii=False,
                            indent=2)
    nearby = json.dumps(packet.get("nearby_pins") or {}, ensure_ascii=False,
                        indent=2)
    excerpts = json.dumps(packet.get("source_excerpts") or [], ensure_ascii=False,
                          indent=2)
    return (
        "You are the map-location adjudicator for a real-estate catalogue in "
        "Quintana Roo, Mexico. Decide whether one of the Google Places "
        "candidates is the map location of this exact property development.\n\n"
        "Rules:\n"
        "- You may only choose a candidate by its place_id from the candidate "
        "list below. Never invent, estimate or return coordinates, names or "
        "place ids that are not in the candidate list.\n"
        "- Accept ONLY when the candidate is clearly this same development or "
        "its exact site: its name/address matches the development name or one "
        "of its reviewed aliases, and the source excerpts support the same "
        "place.\n"
        "- Reject a same-name business elsewhere (real-estate office, "
        "restaurant, shop, hotel, club, etc.).\n"
        "- Reject a neighbouring development, even with a similar name or a "
        "nearby pin. The nearby_pins map lists other catalogued developments "
        "within about 300 m of each candidate; if the candidate belongs to a "
        "neighbouring development, reject it.\n"
        "- Reject a city centroid, a neighbourhood/area, a street or any other "
        "generic result.\n"
        "- If in doubt, reject. No location is better than a wrong pin.\n"
        "- If this development is a unit/phase that legitimately shares the "
        "exact site of its parent or another unit, the reason must explicitly "
        "say they are the same site (unit/parent).\n\n"
        "Development (reviewed aliases are included):\n"
        f"{development}\n\n"
        "Candidates (choose place_id only from this list):\n"
        f"{candidates}\n\n"
        "Nearby other developments within ~300 m of each candidate:\n"
        f"{nearby}\n\n"
        "Source excerpts mentioning location (with document names):\n"
        f"{excerpts}\n\n"
        "Return strict JSON only, without prose or a code fence. The object "
        "must have exactly these fields:\n"
        '{"decision":"accept"|"reject","place_id":"<candidate place_id>"|null,'
        '"confidence":"high"|"medium"|"low","reason":"<short explanation>",'
        '"quote":"<exact source text or candidate field supporting the match>"}\n'
        'If decision is "reject", place_id must be null. An accept requires '
        'confidence "high" and a non-empty quote.'
    )


# ---------------------------------------------------------------------------
# Model call and structural enforcement
# ---------------------------------------------------------------------------

def _review_providers():
    """The provider(s) for a reviewer model, when `MCP_REVIEW_MODEL` is set.

    The host chain runs a reasoning model whose thinking can consume the whole
    output budget; a review needs a model that answers directly. A shared
    pipeline setting, not a per-tenant one.
    """
    from . import llm_chain

    model = os.getenv("MCP_REVIEW_MODEL", "").strip()
    if not model:
        return None
    wanted = os.getenv("MCP_REVIEW_PROVIDER", "openrouter").strip().lower()
    providers = [
        llm_chain.Provider(name=item.name, base_url=item.base_url,
                           api_key=item.api_key, model=model)
        for item in llm_chain.chain()
        if not wanted or item.name == wanted
    ]
    return providers or None


def _response_text(response: dict) -> tuple[str, str | None]:
    """The answer text and finish reason from a chat completion response."""
    choice = (response.get("choices") or [{}])[0] or {}
    message = choice.get("message") or {}
    text = message.get("content") or ""
    if not text.strip():
        reasoning = message.get("reasoning_content") or ""
        start, end = reasoning.find("{"), reasoning.rfind("}")
        candidate = reasoning[start:end + 1] if start != -1 and end > start else ""
        try:
            json.loads(candidate)
            text = candidate
        except ValueError:
            text = ""
    return text, choice.get("finish_reason")


def _call_model(prompt: str) -> tuple[str, dict]:
    from . import llm_chain

    providers = _review_providers()
    try:
        response, provider = llm_chain.chat(
            messages=[{"role": "user", "content": prompt}],
            payload={
                "max_tokens": MAX_TOKENS,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
            },
            timeout=TIMEOUT,
            providers=providers,
        )
    except llm_chain.LLMUnavailable as exc:
        raise ProviderUnavailable(str(exc)) from exc
    text, _finish = _response_text(response)
    return text, {"provider": provider.name, "model": provider.model}


def _parse_json(text: str | None) -> dict | None:
    """Parse a model answer that may be fenced or padded with prose."""
    if not text or not text.strip():
        return None
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate).strip()
    try:
        parsed = json.loads(candidate)
    except ValueError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            parsed = json.loads(candidate[start:end + 1])
        except ValueError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _shape_error(parsed: object) -> str | None:
    if not isinstance(parsed, dict):
        return "answer is not a JSON object"
    if parsed.get("decision") not in ("accept", "reject"):
        return 'decision must be "accept" or "reject"'
    if parsed.get("confidence") not in ("high", "medium", "low"):
        return 'confidence must be "high", "medium" or "low"'
    place_id = parsed.get("place_id")
    if place_id is not None and not isinstance(place_id, str):
        return "place_id must be a string or null"
    if "place_id" not in parsed:
        return "place_id is required"
    if not isinstance(parsed.get("reason", ""), str):
        return "reason must be a string"
    if not isinstance(parsed.get("quote", ""), str):
        return "quote must be a string"
    if "quote" not in parsed:
        return "quote is required (use an empty string on reject)"
    return None


def _normalize(parsed: dict, candidates: list[dict]) -> dict:
    """Enforce only structure: candidate id, high confidence, non-empty quote."""
    ids = {candidate["place_id"] for candidate in candidates}
    decision = parsed.get("decision")
    confidence = parsed.get("confidence")
    place_id = parsed.get("place_id")
    reason = str(parsed.get("reason") or "").strip()
    quote = str(parsed.get("quote") or "").strip()

    if decision == "accept":
        if not place_id or place_id not in ids:
            return {
                "decision": "reject",
                "place_id": None,
                "confidence": confidence,
                "reason": (f"agent selected place_id {place_id!r} which is not "
                           "one of the supplied candidates"),
                "quote": quote,
            }
        if confidence != "high":
            return {
                "decision": "reject",
                "place_id": None,
                "confidence": confidence,
                "reason": (f"agent accepted with {confidence or 'unknown'} "
                           "confidence; only high confidence writes a pin"),
                "quote": quote,
            }
        if not quote:
            return {
                "decision": "reject",
                "place_id": None,
                "confidence": confidence,
                "reason": "agent accepted without a supporting quote",
                "quote": "",
            }
        return {
            "decision": "accept",
            "place_id": place_id,
            "confidence": confidence,
            "reason": reason or "candidate matches this development",
            "quote": quote,
        }
    return {
        "decision": "reject",
        "place_id": None,
        "confidence": confidence,
        "reason": reason or "agent rejected all candidates",
        "quote": quote,
    }


def _reason_states_same_site(reason: str) -> bool:
    text = _fold(reason).casefold()
    return bool(re.search(
        r"\b(?:same\s+(?:site|development|project|building|tower|property|lot)|"
        r"mismo\s+(?:sitio|desarrollo|proyecto|edificio|torre|predio)|"
        r"part\s+of\s+(?:the\s+)?same|unit\s+of|unidad\s+de|parent\s*/?\s*unit|"
        r"parent\s+and\s+unit|misma\s+torre|shared\s+site)\b",
        text,
    ))


def enforce_same_pin_rule(dev: dict, decision: dict, candidates: list[dict],
                          others: list[dict]) -> dict:
    """Refuse a pin within 20 m of another active pin, except same-site units."""
    if decision.get("decision") != "accept":
        return decision
    chosen = next((candidate for candidate in candidates
                   if candidate["place_id"] == decision.get("place_id")), None)
    if not chosen:
        return decision
    for other in others:
        if other.get("slug") == dev.get("slug"):
            continue
        if other.get("lifecycle_state", "active") != "active":
            continue
        lat, lng = other.get("gmaps_lat"), other.get("gmaps_lng")
        if lat is None or lng is None:
            continue
        if km(chosen["latitude"], chosen["longitude"],
              float(lat), float(lng)) >= SAME_PIN_KM:
            continue
        parent_unit_pair = (
            other.get("parent_slug") == dev.get("slug")
            or dev.get("parent_slug") == other.get("slug")
        )
        if parent_unit_pair and _reason_states_same_site(decision.get("reason") or ""):
            continue
        return {
            **decision,
            "decision": "reject",
            "place_id": None,
            "reason": (f"candidate pin is within 20 m of active development "
                       f"{other.get('slug')!r} and is not an explicitly "
                       "same-site parent/unit pair; refusing duplicate pin"),
        }
    return decision


def _run_model(packet: dict) -> tuple[dict, dict]:
    """One adjudication call, with one schema-repair retry.

    Raises ProviderUnavailable when no provider answered; that means retry
    later, never "no location".
    """
    prompt = build_prompt(packet)
    text, meta = _call_model(prompt)
    parsed = _parse_json(text)
    error = _shape_error(parsed) if parsed is not None else "answer is not valid JSON"
    if error:
        repair_prompt = (
            prompt
            + "\n\nYour previous answer was invalid: "
            + error
            + ".\nPrevious answer:\n" + str(text or "")[:2000]
            + "\nReturn only one valid JSON object with the exact required fields."
        )
        text, meta = _call_model(repair_prompt)
        parsed = _parse_json(text)
        error = _shape_error(parsed) if parsed is not None else "answer is not valid JSON"
        if error:
            parsed = {
                "decision": "reject",
                "place_id": None,
                "confidence": "low",
                "reason": f"agent answer was structurally invalid after one repair: {error}",
                "quote": "",
            }
    candidates = packet.get("candidates") or []
    decision = _normalize(parsed, candidates)
    decision.update({
        "input_hash": packet.get("input_hash"),
        "model": meta.get("model"),
        "provider": meta.get("provider"),
        "decided_at": _now(),
    })
    return decision, meta


def stored_inputs(cases: list[dict]) -> tuple[list[dict], dict | None]:
    """Candidates and the last adjudication carried by existing cases."""
    candidates: list[dict] = []
    decision: dict | None = None
    for case in cases:
        raw = case.get("evidence_json")
        try:
            evidence = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (TypeError, ValueError):
            continue
        if not isinstance(evidence, dict):
            continue
        for key in ("candidates",):
            for item in evidence.get(key) or []:
                if isinstance(item, dict) and item.get("place_id"):
                    candidates.append(item)
        candidate = evidence.get("candidate")
        if isinstance(candidate, dict) and candidate.get("place_id"):
            candidates.append(candidate)
        adjudication = evidence.get("adjudication")
        if isinstance(adjudication, dict) and adjudication.get("input_hash"):
            decision = adjudication
    return candidates, decision


def prepare_packet(dev: dict, key: str, others: list[dict], *,
                   stored_candidates: list[dict] | None = None) -> dict:
    excerpts = source_excerpts(dev)
    candidates = gather_candidates(dev, key, excerpts=excerpts,
                                   stored_candidates=stored_candidates)
    packet = build_packet(dev, candidates, excerpts, others)
    packet["input_hash"] = input_hash(packet)
    return packet


def adjudicate(dev: dict, key: str, others: list[dict], *,
               stored_candidates: list[dict] | None = None,
               stored_decision: dict | None = None) -> tuple[dict, dict]:
    """Decide one development from its packet.

    Returns (packet, decision). A decision carries ``unavailable`` True when
    the provider chain could not answer; callers must leave everything as-is.
    A cached decision with the same input hash returns without a model call.
    """
    packet = prepare_packet(dev, key, others,
                            stored_candidates=stored_candidates)
    digest = packet["input_hash"]
    if stored_decision and stored_decision.get("input_hash") == digest:
        cached = dict(stored_decision)
        cached["cached"] = True
        cached.setdefault("input_hash", digest)
        candidates = packet.get("candidates") or []
        cached = enforce_same_pin_rule(dev, cached, candidates, others)
        return packet, cached
    try:
        decision, _meta = _run_model(packet)
        if decision.get("decision") == "accept":
            # In doubt, no location: an acceptance must be reproduced by a
            # second independent adjudication choosing the same place.
            second, _meta2 = _run_model(packet)
            if not (second.get("decision") == "accept"
                    and second.get("place_id") == decision.get("place_id")):
                decision = {
                    **decision, "decision": "reject", "place_id": None,
                    "confidence": "low",
                    "reason": ("two independent adjudications disagreed "
                               f"(first: accept {decision.get('place_id')}; "
                               f"second: {second.get('decision')} "
                               f"{second.get('place_id')}: "
                               f"{str(second.get('reason') or '')[:200]})"),
                }
    except ProviderUnavailable as exc:
        return packet, {
            "unavailable": True,
            "input_hash": digest,
            "reason": f"provider chain unavailable: {str(exc)[:300]}",
        }
    candidates = packet.get("candidates") or []
    decision = enforce_same_pin_rule(dev, decision, candidates, others)
    return packet, decision


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def _adjudication_evidence(decision: dict) -> dict:
    return {
        "input_hash": decision.get("input_hash"),
        "decision": decision.get("decision"),
        "place_id": decision.get("place_id"),
        "confidence": decision.get("confidence"),
        "reason": decision.get("reason"),
        "quote": decision.get("quote"),
        "model": decision.get("model"),
        "provider": decision.get("provider"),
        "decided_at": decision.get("decided_at"),
    }


def maps_url(candidate: dict) -> str:
    place_id = quote(str(candidate.get("place_id") or ""), safe="")
    return (f"https://www.google.com/maps/search/?api=1"
            f"&query={candidate.get('latitude')},{candidate.get('longitude')}"
            f"&query_place_id={place_id}")


def resolution_json(decision: dict) -> dict:
    return {
        "decision": decision.get("decision"),
        "place_id": decision.get("place_id"),
        "reason": decision.get("reason"),
        "quote": decision.get("quote"),
        "model": decision.get("model"),
        "provider": decision.get("provider"),
        "decided_at": decision.get("decided_at"),
    }


def _compact_candidates(candidates: list[dict]) -> list[dict]:
    return [dict(candidate) for candidate in candidates or []]


def persist_accept(dev: dict, decision: dict, packet: dict,
                   open_cases: list[dict]) -> dict:
    candidates = packet.get("candidates") or []
    chosen = next((candidate for candidate in candidates
                   if candidate["place_id"] == decision.get("place_id")), None)
    if not chosen:
        raise ValueError("accepted decision has no matching candidate")
    db.set_development_gmaps(
        dev["slug"], chosen["latitude"], chosen["longitude"],
        chosen.get("address") or None, maps_url(chosen),
    )
    resolution = resolution_json(decision)
    evidence = {
        "candidate": chosen,
        "candidates": _compact_candidates(candidates),
        "adjudication": _adjudication_evidence(decision),
    }
    resolved_ids = set()
    for case in open_cases:
        if case.get("id") is None:
            continue
        db.resolve_review_case(case["id"], resolution, resolved_by=AGENT_NAME)
        resolved_ids.add(case["id"])
    if not resolved_ids:
        created = db.open_review_case(
            "location_proposed", "low",
            f"Map point resolved by location agent for {dev.get('name') or dev['slug']}",
            dev_slug=dev["slug"], evidence=evidence,
            dedupe_key=f"location_agent:{dev['slug']}",
        )
        db.resolve_review_case(created["id"], resolution, resolved_by=AGENT_NAME)
    db.record_change_event(
        "location_resolved", "info", "resolve_locations",
        f"Map point resolved by location agent for {dev['slug']}",
        dev_slug=dev["slug"],
        details={
            "latitude": chosen["latitude"], "longitude": chosen["longitude"],
            "place_id": chosen["place_id"],
            "model": decision.get("model"), "provider": decision.get("provider"),
        },
        dedupe_key=(f"location_resolved:{dev['slug']}:{chosen['place_id']}:"
                    f"{chosen['latitude']}:{chosen['longitude']}"),
    )
    return resolution


def persist_reject(dev: dict, decision: dict, packet: dict,
                   open_cases: list[dict]) -> dict:
    candidates = packet.get("candidates") or []
    excerpts = packet.get("source_excerpts") or []
    first_excerpt = excerpts[0] if excerpts else {}
    evidence = {
        "candidate": candidates[0] if candidates else None,
        "candidates": _compact_candidates(candidates),
        "document": first_excerpt.get("document"),
        "quote": decision.get("quote") or first_excerpt.get("excerpt"),
        "reason": decision.get("reason"),
        "adjudication": _adjudication_evidence(decision),
    }
    # A previously proposed case is closed as rejected; the open case that
    # remains is location_unresolved, carrying the agent's reason.
    resolution = resolution_json(decision)
    for case in open_cases:
        if case.get("case_type") == "location_proposed" and case.get("id") is not None:
            db.resolve_review_case(case["id"], resolution, resolved_by=AGENT_NAME)
    summary = (f"Location unresolved for {dev.get('name') or dev['slug']}: "
               f"{decision.get('reason') or 'agent rejected all candidates'}")
    updated = db.open_review_case(
        "location_unresolved", "medium", summary[:500],
        dev_slug=dev["slug"], evidence=evidence,
        dedupe_key=f"location_unresolved:{dev['slug']}",
    )
    return updated


def persist(dev: dict, decision: dict, packet: dict, open_cases: list[dict]) -> dict:
    if decision.get("decision") == "accept":
        return persist_accept(dev, decision, packet, open_cases)
    return persist_reject(dev, decision, packet, open_cases)
