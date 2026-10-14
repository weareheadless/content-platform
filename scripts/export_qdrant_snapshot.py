#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-off export of Qdrant collections to JSONL (payloads only, no vectors).

Safety net for the Qdrant decommission: writes one file per collection under
``--dest`` (default /mnt/storage/qdrant_export/<UTC date>/). Read-only.

Usage:
  python scripts/export_qdrant_snapshot.py --dest /mnt/storage/qdrant_export/2026-10-06
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp_server import config  # noqa: E402,F401  (loads /REAIupdate/.env)

COLLECTIONS = [
    "development_events",
    "seo_optimized_listings",
    "city_investment_briefs",
    "market_trends_history",
    "rivieramaya-reai",
    "file_processing_state",
    "rivieramaya-guide",
    "marketing_content",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default_dest = Path("/mnt/storage/mcp_storage/qdrant_export") / datetime.now(timezone.utc).strftime("%Y-%m-%d")
    parser.add_argument("--dest", type=Path, default=default_dest)
    parser.add_argument("--batch", type=int, default=256)
    args = parser.parse_args()

    url = os.getenv("QDRANT_URL")
    key = os.getenv("QDRANT_API_KEY")
    if not url or not key:
        raise SystemExit("QDRANT_URL / QDRANT_API_KEY not set")
    from qdrant_client import QdrantClient

    client = QdrantClient(url=url, api_key=key, timeout=180)
    args.dest.mkdir(parents=True, exist_ok=True)
    summary = {}
    for name in COLLECTIONS:
        try:
            if not client.collection_exists(name):
                summary[name] = {"status": "missing"}
                continue
        except Exception as exc:
            summary[name] = {"status": "error", "error": str(exc)}
            continue
        out = args.dest / f"{name}.jsonl"
        count = 0
        offset = None
        with out.open("w", encoding="utf-8") as handle:
            while True:
                points, offset = client.scroll(
                    collection_name=name, limit=args.batch, offset=offset,
                    with_payload=True, with_vectors=False,
                )
                for point in points:
                    handle.write(json.dumps(
                        {"id": str(point.id), "payload": point.payload or {}},
                        ensure_ascii=False, default=str) + "\n")
                    count += 1
                if offset is None:
                    break
        summary[name] = {"status": "ok", "points": count,
                         "file": str(out), "bytes": out.stat().st_size}
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
