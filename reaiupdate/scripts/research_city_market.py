#!/usr/bin/env python3
"""Run the grounded city-market research pass (Gemini or DeepSeek).

The command is read-only with respect to MCP and Webflow.  It writes a compact
research packet that can be passed to ``build_city_intelligence_package.py`` via
``--research``.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from webflow.city_intelligence_mcp import (  # noqa: E402
    DEFAULT_MCP_DB,
    DEFAULT_NEWS_LOG,
    build_mcp_city_payload,
)
from webflow.city_research_gemini import (  # noqa: E402
    DEFAULT_MODEL,
    GeminiResearchError,
    research_city_market,
)
from webflow.city_research_deepseek import (  # noqa: E402
    DeepSeekResearchError,
    research_city_market as research_city_market_deepseek,
)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Gemini Google Search-grounded city-market research pass."
    )
    parser.add_argument("city", help="City name, for example Playa del Carmen")
    parser.add_argument("--mcp-db", type=Path, default=DEFAULT_MCP_DB)
    parser.add_argument("--news-log", type=Path, default=DEFAULT_NEWS_LOG)
    parser.add_argument("--now", help="Reference time for the MCP context")
    parser.add_argument("--news-days", type=int, default=15)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--provider",
        choices=("gemini", "deepseek"),
        default=os.getenv("CITY_RESEARCH_PROVIDER", "gemini"),
        help="Research provider (default: $CITY_RESEARCH_PROVIDER or gemini)",
    )
    parser.add_argument(
        "--neighborhoods",
        help="Comma-separated neighborhood override (default: cached city taxonomy)",
    )
    parser.add_argument(
        "--refresh-taxonomy",
        action="store_true",
        help="Regenerate the cached investor-neighborhood list for this city first",
    )
    parser.add_argument("--output", type=Path, help="Write the normalized research packet here")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    payload = build_mcp_city_payload(
        args.city,
        db_path=args.mcp_db,
        news_path=args.news_log,
        now=args.now,
        news_days=args.news_days,
    )
    neighborhoods = [
        str(row.get("name"))
        for row in payload.get("regions") or []
        if isinstance(row, dict) and row.get("name")
    ]
    override = [
        name.strip()
        for name in str(args.neighborhoods or "").split(",")
        if name.strip()
    ]
    city_update = next(
        (
            row
            for row in payload.get("weekly_updates") or []
            if isinstance(row, dict) and row.get("scope_type") == "city"
        ),
        None,
    )
    market_context = {
        "snapshot_date": payload.get("snapshot_date"),
        "source_cutoff": payload.get("source_cutoff"),
        "source_health": payload.get("source_health"),
        "macro": payload.get("macro"),
        "city_weekly_update": city_update,
        "neighborhoods": neighborhoods,
        "recent_local_news": payload.get("news") or [],
        "recent_news_window_days": max(1, args.news_days),
    }
    try:
        if args.provider == "deepseek":
            packet = research_city_market_deepseek(
                args.city,
                override or None,
                market_context=market_context,
                news_days=args.news_days,
                refresh_taxonomy=args.refresh_taxonomy,
            )
        else:
            packet = research_city_market(
                args.city,
                override or None,
                market_context=market_context,
                model=args.model,
                news_days=args.news_days,
                refresh_taxonomy=args.refresh_taxonomy,
            )
    except (GeminiResearchError, DeepSeekResearchError) as exc:
        print(f"research_city_market: {exc}", file=sys.stderr)
        return 2
    if args.output:
        _write_json(args.output, packet)
    else:
        print(json.dumps(packet, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
