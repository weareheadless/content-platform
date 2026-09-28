# -*- coding: utf-8 -*-
"""
Human-in-the-loop Google Maps backfill for the MCP catalog.

The lean pipeline deliberately does NOT auto-geocode. When the Webflow sync
finds a development with no coordinates, it blocks and points here. A human
pins the development on Google Maps, copies the lat,lng (and optionally the
formatted address), and runs:

    python scripts/backfill_gmaps.py --dev aak --lat 20.2100 --lng -87.4630 \
        --address "Region 15, Tulum, Quintana Roo"

Coordinates are stored once in the MCP catalog (developments.gmaps_*) and are
reused by every subsequent sync — never re-entered.

Usage:
  python scripts/backfill_gmaps.py --dev aak --lat 20.21 --lng -87.46
  python scripts/backfill_gmaps.py --dev aak --lat ... --lng ... --address "..."
  python scripts/backfill_gmaps.py --dev aak --clear          # remove coords
  python scripts/backfill_gmaps.py --pending                   # list devs missing coords
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402
load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env")

from mcp_server import config, db  # noqa: E402

config.ensure_dirs()
db.init_db()


def _resolve(slug_or_name: str) -> dict | None:
    if dev := db.get_development(slug_or_name):
        return dev
    if dev := db.get_development_by_name(slug_or_name):
        return dev
    return None


def _pending() -> list[dict]:
    devs = db.list_developments(limit=100000)
    return [d for d in devs if not (d.get("gmaps_lat") and d.get("gmaps_lng"))]


def main() -> None:
    parser = argparse.ArgumentParser(description="Human Google Maps backfill for MCP")
    parser.add_argument("--dev", help="Development slug or name")
    parser.add_argument("--lat", type=float, help="Latitude (e.g. 20.2100)")
    parser.add_argument("--lng", type=float, help="Longitude (e.g. -87.4630)")
    parser.add_argument("--address", help="Optional formatted address")
    parser.add_argument("--clear", action="store_true", help="Remove stored coords")
    parser.add_argument("--pending", action="store_true",
                        help="List developments missing coordinates")
    args = parser.parse_args()

    if args.pending:
        pend = _pending()
        print(f"{len(pend)} developments missing Google Maps coordinates:")
        for d in pend:
            print(f"  {d.get('slug'):24} {d.get('name')}")
        return

    if not args.dev:
        parser.error("--dev is required (or use --pending)")

    dev = _resolve(args.dev)
    if not dev:
        print(f"Development not found in MCP catalog: {args.dev}", file=sys.stderr)
        sys.exit(1)
    slug = dev["slug"]

    if args.clear:
        db.clear_development_gmaps(slug)
        print(f"Cleared Google Maps data for '{slug}'.")
        return

    if args.lat is None or args.lng is None:
        parser.error("--lat and --lng are required (or --clear)")

    db.set_development_gmaps(slug, args.lat, args.lng, args.address)
    print(f"Saved Google Maps data for '{slug}':")
    print(f"  lat      = {args.lat}")
    print(f"  lng      = {args.lng}")
    print(f"  address  = {args.address or '(none)'}")


if __name__ == "__main__":
    main()
