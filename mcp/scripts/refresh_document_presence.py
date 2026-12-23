# -*- coding: utf-8 -*-
"""Is each file-imported development's source still shared? (D4)

A development with no Drive folder of its own (imported file by file:
`dev_data`, `sub_development`) is reached by no folder scan and no root crawl,
so a document the developer withdrew kept counting as dated evidence. This asks
Drive for every stored document by id: when every one is refused (403/404 or
trashed) the development is marked `stale`, the D4 route, and the sites say the
listing has expired; one document served again lifts that mark.

    python scripts/refresh_document_presence.py            # report
    python scripts/refresh_document_presence.py --apply

Never deletes a document and never unpublishes a listing.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_server import db, source_presence  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="record the states; without it, report only")
    parser.add_argument("--slug", action="append", default=None,
                        help="limit to these developments (repeatable)")
    args = parser.parse_args()
    db.init_db()
    result = source_presence.refresh_from_documents(
        slugs=set(args.slug) if args.slug else None, dry_run=not args.apply)
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
