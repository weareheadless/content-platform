#!/usr/bin/env python3
"""Build a City Intelligence package and optional Webflow dry-run plan.

This command is intentionally non-publishing.  It reads JSON fixtures or
exported snapshot payloads, writes local JSON output, and never contacts
Qdrant, Gemini, or Webflow.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from webflow.city_intelligence_package import build_city_intelligence_package  # noqa: E402
from webflow.city_intelligence_mcp import (  # noqa: E402
    DEFAULT_MCP_DB,
    DEFAULT_NEWS_LOG,
    build_mcp_city_payload,
)
from webflow.city_intelligence_webflow import (  # noqa: E402
    LIVE_COLLECTIONS,
    LIVE_SCHEMA,
    build_sync_plan,
)
from webflow.city_research_gemini import (  # noqa: E402
    RESEARCH_PACKET_VERSION,
    normalize_city_research,
)


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build a versioned City Intelligence Content Package. "
            "This command never writes to Webflow or publishes a site."
        )
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--payload", type=Path, help="Snapshot payload JSON")
    source.add_argument(
        "--mcp-city",
        help="Build the payload from the MCP SQLite catalog for this city",
    )
    parser.add_argument("--research", type=Path, help="Optional research JSON")
    parser.add_argument(
        "--require-grounded-research",
        action="store_true",
        help="Fail unless --research contains a Google-grounded research packet",
    )
    parser.add_argument("--listings", type=Path, help="Optional Property Listings JSON array")
    parser.add_argument("--city", help="Override the city name")
    parser.add_argument("--snapshot-id", help="Override the immutable snapshot key")
    parser.add_argument("--as-of", help="Override snapshot timestamp")
    parser.add_argument(
        "--now",
        help="Reference time for MCP news lookback (does not override snapshot source timestamps)",
    )
    parser.add_argument(
        "--mcp-db",
        type=Path,
        default=DEFAULT_MCP_DB,
        help=f"MCP catalog path (default: {DEFAULT_MCP_DB})",
    )
    parser.add_argument(
        "--news-log",
        type=Path,
        default=DEFAULT_NEWS_LOG,
        help=f"Weekly news JSONL path (default: {DEFAULT_NEWS_LOG})",
    )
    parser.add_argument(
        "--news-days",
        type=int,
        default=15,
        help="News lookback window when using --mcp-city (default: 15)",
    )
    parser.add_argument("--output", type=Path, help="Write package JSON to this path")
    parser.add_argument(
        "--sync-plan",
        type=Path,
        help="Also write a non-executing Webflow sync plan to this path",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    payload = (
        _read_json(args.payload)
        if args.payload
        else build_mcp_city_payload(
            args.mcp_city,
            db_path=args.mcp_db,
            news_path=args.news_log,
            now=args.now,
            news_days=args.news_days,
        )
    )
    research = _read_json(args.research) if args.research else {}
    if not isinstance(research, dict):
        raise SystemExit("--research must contain a JSON object")
    resolved_city = args.city or payload.get("city_name") or payload.get("city")
    if research and research.get("research_packet_version") != RESEARCH_PACKET_VERSION:
        if not resolved_city:
            raise SystemExit("--city is required when normalizing a research fixture")
        research = normalize_city_research(
            research,
            city_name=str(resolved_city),
            news_days=args.news_days,
        )
    if args.require_grounded_research and (
        research.get("research_status") != "grounded"
        or int(research.get("source_count") or 0) <= 0
        or int(research.get("grounding_source_count") or 0) <= 0
    ):
        raise SystemExit(
            "--require-grounded-research needs a research packet with Google grounding metadata and sources"
        )
    listings = _read_json(args.listings) if args.listings else []
    if listings and not isinstance(listings, list):
        raise SystemExit("--listings must contain a JSON array")

    package = build_city_intelligence_package(
        payload,
        research,
        city_name=args.city,
        property_listings=listings,
        snapshot_id=args.snapshot_id,
        as_of=args.as_of,
    )
    if args.output:
        _write_json(args.output, package)
    else:
        print(json.dumps(package, ensure_ascii=False, indent=2, sort_keys=True))

    if args.sync_plan:
        plan = build_sync_plan(
            package,
            collections=LIVE_COLLECTIONS,
            schema=LIVE_SCHEMA,
        )
        _write_json(args.sync_plan, plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
