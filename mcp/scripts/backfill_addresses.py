# -*- coding: utf-8 -*-
"""Fill the formatted address for developments whose map point is already trusted.

Measured 2026-12-02: 281 active developments have confirmed coordinates and no
formatted address. They are not blocked — `_has_confirmed_location` already passes
and Wix writes their pin — but every operator view calls them incomplete because
nothing ever filled the address.

That is arithmetic, not judgement: a confirmed point has one formatted address. So
this is a lookup with one correct answer, and it needs no human
(`docs/ARCHITECTURE.md` §4.3, A1). The pin is never changed; only
the address that describes it is recorded.

Usage:
    python scripts/backfill_addresses.py --pending
    python scripts/backfill_addresses.py --apply
    python scripts/backfill_addresses.py --apply --limit 50
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("backfill_addresses")

REVERSE_URL = "https://maps.googleapis.com/maps/api/geocode/json"


def api_key() -> str | None:
    return os.getenv("GOOGLE_GEOCODING_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY")


def pending() -> list[dict]:
    return [row for row in db.list_developments(limit=100_000)
            if row.get("lifecycle_state") == "active"
            and row.get("gmaps_lat") is not None
            and row.get("gmaps_lng") is not None
            and not str(row.get("gmaps_formatted_address") or "").strip()]


def reverse(lat: float, lng: float, key: str) -> str | None:
    """The formatted address for a confirmed point, or None."""
    import requests

    response = requests.get(REVERSE_URL, params={
        "latlng": f"{lat},{lng}", "key": key, "language": "es",
        "result_type": "street_address|route|sublocality|neighborhood",
    }, timeout=20)
    response.raise_for_status()
    payload = response.json()
    status = payload.get("status")
    if status == "ZERO_RESULTS":
        # A pin in the sea or an unaddressed lot legitimately has no address.
        return None
    if status != "OK":
        raise RuntimeError(f"geocoding returned {status}")
    for result in payload.get("results") or []:
        formatted = str(result.get("formatted_address") or "").strip()
        if formatted:
            return formatted
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--pending", action="store_true", help="list them and stop")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be zero or greater")

    rows = pending()
    print(f"trusted pins without a formatted address: {len(rows)}")
    if args.limit is not None:
        rows = rows[: args.limit]

    if args.pending:
        for row in rows[:25]:
            print(f"  {row['slug']:28s} {row.get('location') or '?':18s} "
                  f"({row['gmaps_lat']:.5f}, {row['gmaps_lng']:.5f})")
        return 0

    if args.limit == 0:
        print("limit is zero; nothing to process")
        return 0

    key = api_key()
    if not key:
        log.error("GOOGLE_GEOCODING_API_KEY is not configured")
        return 2

    if not args.apply:
        for row in rows[:10]:
            print(f"  would resolve {row['slug']} ({row['gmaps_lat']}, {row['gmaps_lng']})")
        print("\ndry run; re-run with --apply")
        return 0

    resolved = skipped = failed = 0
    for row in rows:
        try:
            address = reverse(float(row["gmaps_lat"]), float(row["gmaps_lng"]), key)
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the batch
            failed += 1
            log.error("failed %s: %s", row["slug"], exc)
            continue
        if not address:
            # Honest empty state: the pin is right, the place has no address.
            skipped += 1
            log.info("no address for %s (pin kept)", row["slug"])
            continue
        db.set_development_gmaps(
            row["slug"], float(row["gmaps_lat"]), float(row["gmaps_lng"]),
            address, map_url=row.get("gmaps_url"),
        )
        resolved += 1
        log.info("%-28s %s", row["slug"], address)

    print(f"\nresolved {resolved}, no address {skipped}, failed {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
