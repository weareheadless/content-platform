#!/usr/bin/env python3
"""Translate the public home market desk into Mexican Spanish.

The English payload stays the canonical projection. This script reads the same
public endpoint, translates only the visible city-brief fields, and records the
English source hash with the result. The API applies the file only while that
hash matches, so a weekly brief change can never be paired with last week's
Spanish copy.

Run it after the Monday city refresh. A missing or stale file is not fatal: the
Spanish page falls back to the English brief rather than showing a partial
translation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/REAIupdate")
DEFAULT_API = "http://127.0.0.1:8002/api/news/home-market-desk"
DEFAULT_OUTPUT = ROOT / "data" / "home_market_desk_es.json"
BATCH_SIZE = 20
CONFIDENCE = {"High": "Alta", "Medium": "Media", "Low": "Baja", "Grounded": "Fundamentado"}
CATEGORY = {
    "Value Opportunity": "Oportunidad de Valor",
    "Prime Collection": "Colección Prime",
    "Market Price": "Precio de Mercado",
    "New to this brief": "Nuevo en este resumen",
    "Updated in this brief": "Actualizado en este resumen",
}


def load_environment() -> None:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")


def fetch_payload(url: str) -> dict:
    separator = "&" if "?" in url else "?"
    request = urllib.request.Request(
        f"{url}{separator}refresh=1&_={int(time.time())}",
        headers={"Accept": "application/json", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        payload = json.load(response)
    if not isinstance(payload, dict) or not isinstance(payload.get("cities"), list):
        raise RuntimeError("The public market desk did not return a city payload")
    return payload


def strip_translations(value):
    """Return the English payload without any previously attached translations."""
    if isinstance(value, dict):
        return {key: strip_translations(item) for key, item in value.items() if key != "translations"}
    if isinstance(value, list):
        return [strip_translations(item) for item in value]
    return value


def source_hash(payload: dict) -> str:
    from webflow.home_market_desk import home_desk_source_hash

    return home_desk_source_hash(payload)


def collect_entries(payload: dict) -> list[tuple[tuple, str]]:
    entries: list[tuple[tuple, str]] = []
    for city in payload.get("cities") or []:
        if not isinstance(city, dict) or city.get("brief_status") != "current":
            continue
        slug = str(city.get("slug") or "")
        if not slug:
            continue
        for key in ("market_state", "thesis"):
            text = city.get(key)
            if isinstance(text, str) and text.strip():
                entries.append(((slug, key), text.strip()))
        for key in ("tailwinds", "headwinds", "known_gaps"):
            values = city.get(key) or []
            if not isinstance(values, list):
                continue
            for index, text in enumerate(values):
                if isinstance(text, str) and text.strip():
                    entries.append(((slug, key, index), text.strip()))
        for listing in city.get("listings") or []:
            if not isinstance(listing, dict):
                continue
            listing_id = str(listing.get("id") or "")
            if not listing_id:
                continue
            for key in ("brief_label", "editorial_category", "image_alt"):
                text = listing.get(key)
                if not isinstance(text, str) or not text.strip():
                    continue
                value = CATEGORY.get(text.strip(), text.strip()) if key in {"brief_label", "editorial_category"} else text.strip()
                entries.append(((slug, "listings", listing_id, key), value))
    return entries


def translate_values(values: list[str], *, model: str | None, depth: int = 0) -> list[str]:
    from webflow.city_research_gemini import translate_text_batch_to_spanish

    try:
        return translate_text_batch_to_spanish(values, model=model, localize=True)
    except Exception:
        if len(values) <= 1 or depth >= 3:
            raise
        middle = len(values) // 2
        return (
            translate_values(values[:middle], model=model, depth=depth + 1)
            + translate_values(values[middle:], model=model, depth=depth + 1)
        )


def build_result(payload: dict, translated: dict[tuple, str], *, model: str | None) -> dict:
    cities: dict[str, dict] = {}
    for key, value in translated.items():
        slug = key[0]
        city = cities.setdefault(slug, {})
        if len(key) == 2:
            city[key[1]] = value
        elif len(key) == 3 and key[1] == "listings":
            continue
        elif len(key) == 4 and key[1] == "listings":
            _, _, listing_id, field = key
            city.setdefault("listings", {}).setdefault(listing_id, {})[field] = value
        else:
            city.setdefault(key[1], []).append(value)
    for city in payload.get("cities") or []:
        if not isinstance(city, dict):
            continue
        slug = str(city.get("slug") or "")
        raw = city.get("research_confidence")
        if slug and isinstance(raw, str) and raw.strip():
            cities.setdefault(slug, {})["research_confidence"] = CONFIDENCE.get(raw.strip(), raw.strip())
    return {
        "schema_version": 1,
        "source_hash": source_hash(payload),
        "source_generated_at": payload.get("generated_at"),
        "translated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "model": model or "configured-translation-model",
        "cities": cities,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--model", help="Override the translation model")
    parser.add_argument("--force", action="store_true", help="Translate even when the source hash is unchanged")
    parser.add_argument("--dry-run", action="store_true", help="Print the strings that would be translated")
    args = parser.parse_args(argv)

    load_environment()
    payload = strip_translations(fetch_payload(args.api))
    current_hash = source_hash(payload)
    entries = collect_entries(payload)

    if args.output.is_file() and not args.force:
        try:
            existing = json.loads(args.output.read_text(encoding="utf-8"))
            if existing.get("source_hash") == current_hash:
                print(json.dumps({"status": "unchanged", "source_hash": current_hash, "strings": len(entries)}, ensure_ascii=False))
                return 0
        except (OSError, json.JSONDecodeError):
            pass

    if args.dry_run:
        print(json.dumps({"source_hash": current_hash, "strings": len(entries), "values": [value for _, value in entries]}, ensure_ascii=False, indent=2)[:12000])
        return 0

    translated: dict[tuple, str] = {}
    values = [value for _, value in entries]
    for start in range(0, len(values), BATCH_SIZE):
        batch = values[start:start + BATCH_SIZE]
        output = translate_values(batch, model=args.model)
        if len(output) != len(batch):
            raise RuntimeError(f"Translation returned {len(output)} values for {len(batch)} inputs")
        for (key, _), value in zip(entries[start:start + BATCH_SIZE], output):
            translated[key] = value
        print(f"translated {min(start + BATCH_SIZE, len(values))}/{len(values)}", file=sys.stderr, flush=True)

    result = build_result(payload, translated, model=args.model)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(args.output)
    print(json.dumps({
        "status": "written",
        "output": str(args.output),
        "source_hash": result["source_hash"],
        "cities": len(result["cities"]),
        "strings": len(translated),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
