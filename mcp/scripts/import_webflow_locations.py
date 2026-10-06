#!/usr/bin/env python3
"""Import existing Webflow coordinates into MCP without geocoding.

Only conservative matches are accepted: exact public slug/city slug, an exact
development name, a verified name variant, or a name fully corroborated by one
of the development's document filenames. Generic listing suffixes such as
"Residences" and "Beach" are allowed, but arbitrary fuzzy token matches are
rejected and ambiguous matches are skipped. Existing MCP coordinates are never
overwritten unless --overwrite is supplied. The default is a dry run.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

from mcp_server import config, db
import sync_webflow_lean as webflow

config.ensure_dirs()
db.init_db()


def _number(value: object) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _valid_coords(lat: float | None, lng: float | None) -> bool:
    return lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180


_VARIANT_CONNECTORS = {"and", "by", "y"}
_VARIANT_SUFFIXES = {
    "beach", "condos", "ii", "prime", "residences", "townhouses", "villas",
}
_VARIANT_TOKEN_ALIASES = {"xpuha": {"xpu", "ha"}}


def _identity_tokens(value: str | None) -> set[str]:
    """Return name tokens while ignoring only grammatical connectors."""
    return set(_identity_token_list(value))


def _identity_token_list(value: str | None) -> list[str]:
    """Return identity tokens in source order for document-name matching."""
    # Location words stay here: "Musa del Carmen" and "Musa del Puerto" are
    # different developments even though both locations are filtered by the
    # normal Webflow slug matcher.
    tokens = re.findall(r"[a-z0-9]+", (value or "").lower())
    expanded = []
    for token in tokens:
        if token in _VARIANT_CONNECTORS:
            continue
        expanded.extend(_VARIANT_TOKEN_ALIASES.get(token, (token,)))
    return expanded


def _variant_score(dev: dict, item: dict) -> int:
    """Score only explicit-safe name variants, never arbitrary token overlap."""
    fd = item.get("fieldData") or {}
    dev_tokens = _identity_tokens(dev.get("name"))
    listing_tokens = _identity_tokens(fd.get("name"))
    if not dev_tokens or not listing_tokens:
        return 0
    if dev_tokens == listing_tokens:
        # Handles harmless word-order/connective differences such as
        # "Cosmos by Amari" vs "Amari Cosmos".
        return 90
    if (dev_tokens < listing_tokens and listing_tokens - dev_tokens <= _VARIANT_SUFFIXES) or (
        listing_tokens < dev_tokens and dev_tokens - listing_tokens <= _VARIANT_SUFFIXES
    ):
        return 80
    return 0


def _document_variant_score(dev: dict, item: dict, document_names: list[str]) -> int:
    """Accept a listing only when all of its identity words occur in one doc."""
    listing_tokens = _identity_token_list((item.get("fieldData") or {}).get("name"))
    if len(set(listing_tokens)) < 2:
        return 0
    for document_name in document_names:
        document_tokens = _identity_token_list(document_name)
        position = 0
        for token in document_tokens:
            if position < len(listing_tokens) and token == listing_tokens[position]:
                position += 1
        if position == len(listing_tokens):
            return 70
    return 0


def _find_item(
    dev: dict, items: list[dict], document_names: list[str] | None = None
) -> tuple[dict | None, str]:
    """Find one safe Property Listings match and explain why it was chosen."""
    document_names = document_names or []
    scored = []
    for item in items:
        fd = item.get("fieldData") or {}
        score = webflow.match_score(
            dev.get("name") or "", dev["slug"], fd.get("name"), fd.get("slug")
        )
        # match_score=100 is an exact name; 85 is an exact slug/city slug.
        # Safe variants use 90 (same identity tokens), 80 (approved suffix),
        # or 70 (the listing name is present in one MCP document filename).
        if score < 85:
            score = max(
                _variant_score(dev, item),
                _document_variant_score(dev, item, document_names),
            )
        if score >= 85 or score in {70, 80}:
            scored.append((score, item))
    best_score = max((score for score, _ in scored), default=0)
    top = [item for score, item in scored if score == best_score]
    if len(top) > 1:
        if best_score == 80:
            coords = []
            for item in top:
                fd = item.get("fieldData") or {}
                pair = (_number(fd.get("latitude")), _number(fd.get("longitude")))
                if not _valid_coords(*pair):
                    break
                coords.append(pair)
            if coords and len(set(coords)) == 1:
                return top[0], "safe-suffix"
        return None, "ambiguous"
    if not top:
        return None, "unmatched"
    if best_score == 100:
        return top[0], "exact-name"
    if best_score == 90:
        return top[0], "exact-variant"
    if best_score == 80:
        return top[0], "safe-suffix"
    if best_score == 70:
        return top[0], "document-variant"
    return top[0], "exact-slug"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write matches to MCP")
    parser.add_argument("--overwrite", action="store_true",
                        help="Overwrite existing MCP coordinates")
    parser.add_argument("--dev", action="append", help="Limit to development slug(s)")
    args = parser.parse_args()

    collection_id = os.getenv("WEBFLOW_COLLECTION_ID")
    if not collection_id or not os.getenv("WEBFLOW_API_KEY"):
        parser.error("WEBFLOW_API_KEY and WEBFLOW_COLLECTION_ID are required")

    active_items = [it for it in webflow.fetch_all_items(collection_id)
                    if not it.get("isArchived") and not it.get("isDraft")]
    selected = set(args.dev or [])
    stats = {"matched": 0, "imported": 0, "skipped_existing": 0,
             "invalid": 0, "unmatched": 0, "ambiguous": 0}
    unmatched: list[str] = []
    ambiguous: list[str] = []

    for dev in db.list_developments(limit=100000):
        if selected and dev["slug"] not in selected:
            continue
        document_names = [
            value
            for doc in db.get_documents(dev["slug"])
            for value in (doc.get("drive_name"), doc.get("drive_path"))
            if value
        ]
        item, match_kind = _find_item(dev, active_items, document_names)
        if not item:
            stats[match_kind] += 1
            target = ambiguous if match_kind == "ambiguous" else unmatched
            target.append(f"{dev['slug']} ({match_kind})")
            continue

        stats["matched"] += 1
        fd = item.get("fieldData") or {}
        lat, lng = _number(fd.get("latitude")), _number(fd.get("longitude"))
        if not _valid_coords(lat, lng):
            stats["invalid"] += 1
            print(f"INVALID {dev['slug']}: {fd.get('latitude')}, {fd.get('longitude')}")
            continue
        if dev.get("gmaps_lat") is not None and dev.get("gmaps_lng") is not None and not args.overwrite:
            stats["skipped_existing"] += 1
            continue

        stats["imported"] += 1
        print(f"{'IMPORT' if args.apply else 'WOULD IMPORT'} {dev['slug']} [{match_kind}]: {lat}, {lng}")
        if args.apply:
            db.set_development_gmaps(dev["slug"], lat, lng,
                                     fd.get("gmaps-formatted-address"))

    print(f"Summary: {stats}")
    if unmatched:
        print("Unmatched: " + ", ".join(unmatched[:30]))
    if ambiguous:
        print("Ambiguous: " + ", ".join(ambiguous[:30]))


if __name__ == "__main__":
    main()
