# -*- coding: utf-8 -*-
"""Canonical place identity: city, community, neighbourhood and street.

The catalogue stores location the way the source wrote it (`developments.location`
and `developments.zone`), and the structured payload adds `structured.region`.
Those are *observations*, not identities: the same neighbourhood arrives as
`Region 15`, `Región 15`, `Region 15, Tulum` and `Región 15 (Tulum)`, while a
street arrives in the neighbourhood field and the city arrives in the
neighbourhood field. Atlas filters on exact values and refuses to merge
spellings, so the interpretation has to be stored once, here, instead of being
re-derived by each consumer.

This module is the deterministic half of that. It reads a versioned vocabulary
(`mcp_server/places_vocabulary.json`), matches an observed string against it, and returns a
typed result with the evidence for the decision. It never invents a place: an
unknown value is `unresolved`, and a value that names a street or the city is
reported as such rather than promoted to a neighbourhood.

A model may later adjudicate the genuinely ambiguous cases (a name used in two
municipalities, a new colonia). It does not belong here: this resolver is pure,
has no network access and produces the same answer for the same input and
vocabulary version.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_VOCABULARY_PATH = (
    Path(__file__).resolve().parent / "places_vocabulary.json"
)

CITY = "city"
COMMUNITY = "community"
NEIGHBOURHOOD = "neighbourhood"
STREET = "street"

PLACE_TYPES = (CITY, COMMUNITY, NEIGHBOURHOOD, STREET)
AREA_TYPES = (COMMUNITY, NEIGHBOURHOOD)

# Words that name a street or an address, not an area. Matched on the normalized
# text, where punctuation is already a space, so "Av. Coba" reads as "av coba".
_STREET_MARKERS = re.compile(
    r"\b(calle|avenida|ave|av|blvd|boulevard|carretera|prolongacion|privada|"
    r"pasaje|andador|manzana|mza|lote|street|avenue|road|highway)\b"
)

# A prefix match shorter than this is noise ("la" matching "La Veleta").
_MIN_PREFIX = 4

# Statuses a resolution can report.
RESOLVED = "resolved"
AMBIGUOUS = "ambiguous"
UNRESOLVED = "unresolved"
EMPTY = "empty"
CITY_VALUE = "city_value"
STREET_VALUE = "street_value"
OTHER_CITY = "other_city"


def normalize(value) -> str:
    """Case-, accent- and punctuation-insensitive form used for matching.

    `Región 15` and `region 15` collapse to the same key; `SelvaZama` and
    `Selva Zamá` collapse to `selvazama` / `selva zama` respectively, which is
    why both spellings are listed as aliases.
    """
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def segments(value) -> list[str]:
    """Split an observed location into the parts a source separated.

    `Gonzalo Guerrero, Playa del Carmen` is two parts: the area and its city.
    `Región 15 (Tulum)` is the same two parts written with parentheses.
    """
    text = re.sub(r"[()\[\]]", ",", str(value or ""))
    parts = re.split(r"[,;/]|\s+[-\u2013\u2014]\s+", text)
    return [part.strip() for part in parts if part and part.strip()]


def is_street(value) -> bool:
    """Whether the value names a street or an address rather than an area."""
    return bool(_STREET_MARKERS.search(normalize(value)))


@dataclass(frozen=True)
class Place:
    id: str
    type: str
    label: str
    parent_id: str | None = None
    aliases: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "place_id": self.id,
            "type": self.type,
            "label": self.label,
            "parent_id": self.parent_id,
        }


@dataclass(frozen=True)
class Resolution:
    """One observed string resolved (or not) against the vocabulary."""

    raw: str | None
    status: str
    place: Place | None = None
    method: str | None = None
    candidates: tuple[Place, ...] = ()
    reason: str | None = None

    def as_dict(self) -> dict:
        return {
            "raw": self.raw,
            "status": self.status,
            "place_id": self.place.id if self.place else None,
            "label": self.place.label if self.place else None,
            "type": self.place.type if self.place else None,
            "parent_id": self.place.parent_id if self.place else None,
            "method": self.method,
            "reason": self.reason,
            "candidates": [place.id for place in self.candidates],
        }


class Vocabulary:
    """A versioned set of places and their aliases."""

    def __init__(self, version: str, places: list[Place], provenance: str = ""):
        self.version = version
        self.provenance = provenance
        self._places = list(places)
        self._by_id = {place.id: place for place in self._places}
        self._by_alias: dict[str, list[Place]] = {}
        for place in self._places:
            seen: set[str] = set()
            for alias in place.aliases:
                key = normalize(alias)
                if not key or key in seen:
                    continue
                seen.add(key)
                bucket = self._by_alias.setdefault(key, [])
                if place not in bucket:
                    bucket.append(place)

    # ── construction ───────────────────────────────────────────────────────
    @classmethod
    def from_dict(cls, data: dict) -> "Vocabulary":
        places = []
        for item in data.get("places") or []:
            place_type = str(item.get("type") or "")
            if place_type not in PLACE_TYPES:
                raise ValueError(f"unknown place type: {place_type!r}")
            if not item.get("id") or not item.get("label"):
                raise ValueError("a place needs an id and a label")
            places.append(Place(
                id=str(item["id"]),
                type=place_type,
                label=str(item["label"]),
                parent_id=item.get("parent"),
                aliases=tuple(item.get("aliases") or (item["label"],)),
            ))
        by_id = {place.id: place for place in places}
        for place in places:
            if place.parent_id and place.parent_id not in by_id:
                raise ValueError(
                    f"place {place.id!r} names an unknown parent {place.parent_id!r}"
                )
        return cls(
            version=str(data.get("version") or "unversioned"),
            places=places,
            provenance=str(data.get("provenance") or ""),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Vocabulary":
        source = Path(path) if path else DEFAULT_VOCABULARY_PATH
        return cls.from_dict(json.loads(source.read_text(encoding="utf-8")))

    # ── lookup ─────────────────────────────────────────────────────────────
    def get(self, place_id: str | None) -> Place | None:
        return self._by_id.get(place_id or "")

    def places(self, types=None, parent_id: str | None = None) -> list[Place]:
        types = _type_set(types)
        return [
            place for place in self._places
            if (types is None or place.type in types)
            and (parent_id is None or place.parent_id == parent_id)
        ]

    def _exact(self, key: str, types, parent_id: str | None) -> list[Place]:
        return [
            place for place in self._by_alias.get(key, ())
            if (types is None or place.type in types)
            and (parent_id is None or place.parent_id == parent_id)
        ]

    def _prefix(self, key: str, types, parent_id: str | None) -> list[Place]:
        """Longest alias that is a whole-word prefix of the observed string.

        `Aldea Zama Premium` resolves through `Aldea Zama`; `Tulum Country` does
        not resolve to `Tulum` because the city lookup does not use prefixes and
        the community alias is longer.
        """
        best_len = 0
        best: list[Place] = []
        for alias, bucket in self._by_alias.items():
            if len(alias) < _MIN_PREFIX or not key.startswith(alias):
                continue
            if len(key) > len(alias) and key[len(alias)] != " ":
                continue
            if len(alias) < best_len:
                continue
            scoped = [
                place for place in bucket
                if (types is None or place.type in types)
                and (parent_id is None or place.parent_id == parent_id)
            ]
            if not scoped:
                continue
            if len(alias) > best_len:
                best_len, best = len(alias), scoped
            elif len(alias) == best_len:
                best.extend(place for place in scoped if place not in best)
        return best

    def resolve(self, raw, place_type, parent_id: str | None = None, *,
                allow_prefix: bool | None = None) -> Resolution:
        """Resolve one observed string to a place of the requested type(s)."""
        if raw is None or not str(raw).strip():
            return Resolution(raw=raw, status=EMPTY)
        types = _type_set(place_type)
        key = normalize(raw)
        if not key:
            return Resolution(raw=raw, status=EMPTY)

        matches = self._exact(key, types, parent_id)
        method = "exact"
        if not matches:
            for segment in segments(raw):
                matches = self._exact(normalize(segment), types, parent_id)
                if matches:
                    method = "segment"
                    break

        if not matches and (allow_prefix if allow_prefix is not None
                            else CITY not in types):
            matches = self._prefix(key, types, parent_id)
            method = "prefix"

        if len(matches) == 1:
            return Resolution(raw=raw, status=RESOLVED, place=matches[0], method=method)
        if len(matches) > 1:
            return Resolution(
                raw=raw, status=AMBIGUOUS, method=method,
                candidates=tuple(matches),
                reason="matches more than one place",
            )
        return Resolution(raw=raw, status=UNRESOLVED, reason="no vocabulary match")

    def resolve_area(self, raw, city_id: str | None = None) -> Resolution:
        """Resolve a value that is supposed to name a neighbourhood.

        A value that names the city, or a street, is reported as such instead of
        being accepted as a neighbourhood. That distinction is the defect that
        put `Calle 38, Playa del Carmen` and `Tulum` into the neighbourhood
        field on the live site.
        """
        if raw is None or not str(raw).strip():
            return Resolution(raw=raw, status=EMPTY)

        area = self.resolve(raw, AREA_TYPES, parent_id=city_id)
        if area.status == RESOLVED:
            return area

        # Only the whole value naming a city counts as "the city itself".
        # `Calle 38, Playa del Carmen` mentions a city but names a street.
        whole_city = self._exact(normalize(raw), {CITY}, None)
        if len(whole_city) == 1:
            city = whole_city[0]
            if city_id and city.id != city_id:
                return Resolution(
                    raw=raw, status=OTHER_CITY, place=city, method="exact",
                    reason="the value names a different city",
                )
            return Resolution(
                raw=raw, status=CITY_VALUE, place=city, method="exact",
                reason="the value names the city itself",
            )

        if is_street(raw):
            street = self.resolve(raw, STREET, parent_id=city_id)
            return Resolution(
                raw=raw, status=STREET_VALUE,
                place=street.place if street.status == RESOLVED else None,
                method=street.method if street.status == RESOLVED else None,
                reason="the value names a street or address",
            )

        city = self.resolve(raw, CITY)
        if city.status == RESOLVED:
            if city_id and city.place.id != city_id:
                return Resolution(
                    raw=raw, status=OTHER_CITY, place=city.place, method=city.method,
                    reason="the value names a different city",
                )
            return Resolution(
                raw=raw, status=CITY_VALUE, place=city.place, method=city.method,
                reason="the value names the city itself",
            )

        if area.status == AMBIGUOUS:
            return area

        return Resolution(raw=raw, status=UNRESOLVED, reason="no vocabulary match")


def _type_set(types):
    if types is None:
        return None
    if isinstance(types, str):
        return {types}
    return set(types)


@lru_cache(maxsize=4)
def _cached(path: str, modified: float) -> Vocabulary:
    return Vocabulary.load(path)


def default_vocabulary() -> Vocabulary:
    """The checked-in vocabulary, reloaded when the file changes."""
    path = DEFAULT_VOCABULARY_PATH
    try:
        modified = path.stat().st_mtime
    except OSError:
        modified = 0.0
    return _cached(str(path), modified)


def vocabulary_version() -> str:
    return default_vocabulary().version


# ── Listing geography ──────────────────────────────────────────────────────

def geography(dev: dict, structured: dict | None = None, *,
              vocabulary: Vocabulary | None = None) -> dict:
    """Canonical city/community/neighbourhood/street for one development.

    Deterministic: the same raw values and vocabulary version always produce the
    same result. `issues` names what could not be resolved so a reviewer can see
    the problem instead of a plausible-looking guess.
    """
    vocab = vocabulary or default_vocabulary()
    structured = structured or {}
    raw_location = _clean(dev.get("location"))
    raw_zone = _clean(dev.get("zone"))
    raw_region = _clean(structured.get("region"))
    issues: list[str] = []

    city = vocab.resolve(raw_location, CITY)
    community = None
    if city.status != RESOLVED and raw_location:
        as_area = vocab.resolve(raw_location, AREA_TYPES)
        if as_area.status == RESOLVED and as_area.place.parent_id:
            community = as_area
            city = Resolution(
                raw=raw_location, status=RESOLVED,
                place=vocab.get(as_area.place.parent_id),
                method=f"location_is_{as_area.place.type}",
            )
            issues.append(f"location_is_{as_area.place.type}")
    if city.status == AMBIGUOUS:
        issues.append("city_ambiguous")
    elif city.status != RESOLVED:
        issues.append("city_unresolved" if raw_location else "city_missing")

    city_id = city.place.id if city.place else None
    zone = vocab.resolve_area(raw_zone, city_id)
    region = vocab.resolve_area(raw_region, city_id)

    # The city may only be visible through the area value ("Gonzalo Guerrero,
    # Playa del Carmen" with no city column), or the area value may name the
    # city itself. Adopt it, then re-scope.
    if city_id is None:
        for candidate in (zone, region):
            inferred = None
            if candidate.status == CITY_VALUE and candidate.place:
                inferred = candidate.place
            elif candidate.place and candidate.place.parent_id:
                inferred = vocab.get(candidate.place.parent_id)
            if inferred:
                city = Resolution(
                    raw=raw_location, status=RESOLVED, place=inferred,
                    method="inferred_from_area",
                )
                issues.append("city_inferred_from_area")
                city_id = inferred.id
                zone = vocab.resolve_area(raw_zone, city_id)
                region = vocab.resolve_area(raw_region, city_id)
                break

    # Owner 2026-12-25: with no stated location, take the town from the Google
    # formatted address, only when exactly one part names a vocabulary town.
    # Marked inferred; a stated location is never overwritten.
    if city_id is None and not raw_location:
        address = _clean(dev.get("gmaps_formatted_address"))
        found = {}
        for part in (address or "").split(","):
            part = re.sub(r"^\s*\d{5}\s+", "", part).strip()
            hit = vocab.resolve(part, CITY) if part else None
            if hit is not None and hit.status == RESOLVED and hit.place:
                found[hit.place.id] = hit.place
        if len(found) == 1:
            inferred = next(iter(found.values()))
            city = Resolution(raw=address, status=RESOLVED, place=inferred,
                              method="inferred_from_address")
            issues = [i for i in issues if i != "city_missing"]
            issues.append("city_inferred_from_address")
            city_id = inferred.id
            zone = vocab.resolve_area(raw_zone, city_id)
            region = vocab.resolve_area(raw_region, city_id)

    for name, result in (("zone", zone), ("region", region)):
        if result.status == CITY_VALUE:
            issues.append(f"{name}_is_city")
        elif result.status == STREET_VALUE:
            issues.append(f"{name}_is_street")
        elif result.status == OTHER_CITY:
            issues.append(f"{name}_names_other_city")
        elif result.status == AMBIGUOUS:
            issues.append(f"{name}_ambiguous")
        elif result.status == UNRESOLVED:
            issues.append(f"{name}_unresolved")

    resolved_areas = [
        (name, result) for name, result in (("zone", zone), ("region", region))
        if result.status == RESOLVED
    ]
    neighbourhood: Resolution
    sources: list[str] = []
    if resolved_areas:
        place_ids = {result.place.id for _, result in resolved_areas}
        if len(place_ids) == 1:
            neighbourhood = resolved_areas[0][1]
            sources = [name for name, _ in resolved_areas]
        else:
            neighbourhood = Resolution(
                raw=raw_zone or raw_region, status="conflict",
                reason="zone and region name different places",
                candidates=tuple(result.place for _, result in resolved_areas),
            )
            issues.append("neighbourhood_conflict")
    else:
        raw_any = raw_zone or raw_region
        # Keep the reason visible in the status: a street or the city itself in
        # the neighbourhood field is a finding, not an unexplained gap.
        detail = next(
            (result for result in (zone, region)
             if result.status in (STREET_VALUE, CITY_VALUE, OTHER_CITY, AMBIGUOUS)),
            None,
        )
        if detail is not None:
            neighbourhood = Resolution(
                raw=raw_any, status=detail.status, place=None,
                method=detail.method, reason=detail.reason,
                candidates=detail.candidates,
            )
        else:
            neighbourhood = Resolution(
                raw=raw_any, status=UNRESOLVED if raw_any else "missing",
            )
        if neighbourhood.status == UNRESOLVED:
            issues.append("neighbourhood_unresolved")

    street = None
    for result in (zone, region):
        if result.status == STREET_VALUE:
            street = result
            break

    # A resolved area of type `community` is the community, wherever it was
    # observed. `community` above only carries the value that came from the
    # location column; this fills it from the zone/region resolution.
    if community is None and neighbourhood.place and neighbourhood.place.type == COMMUNITY:
        community = Resolution(
            raw=neighbourhood.raw, status=RESOLVED,
            place=neighbourhood.place, method=neighbourhood.method,
        )

    return {
        "vocabulary_version": vocab.version,
        "city": city.as_dict(),
        "community": community.as_dict() if community else None,
        "neighbourhood": {
            **neighbourhood.as_dict(),
            "sources": sources,
        },
        "street": street.as_dict() if street else None,
        "raw": {"location": raw_location, "zone": raw_zone, "region": raw_region},
        "issues": issues,
    }


def _clean(value) -> str | None:
    text = str(value or "").strip()
    return text or None
