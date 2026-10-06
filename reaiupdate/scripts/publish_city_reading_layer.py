#!/usr/bin/env python3
"""Publish the City Brief "reading layer" CSS to the static asset host.

The Cities template page (Webflow) links a single hosted stylesheet:

    https://static.casamigo.net/city-css/city-brochure-reading-layer.css

which is served by nginx from ``/mnt/storage/reai_assets/city/``. The source of
truth is the ``CITY READING LAYER`` block between the markers in
``templates/city_brochure.css``. This script extracts that block and writes it to
the served path (plus a content-hash copy for cache-busting / rollback), so a
CSS change is a one-command deploy instead of a Webflow edit.

Usage:
    /REAIupdate/reai-venv/bin/python scripts/publish_city_reading_layer.py
    ... --check        # verify the served file matches the repo, exit 1 if not
    ... --dest DIR     # override the destination directory
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE = REPO_ROOT / "templates" / "city_brochure.css"
DEFAULT_DEST = Path("/mnt/storage/reai_assets/city")
# Served at /city-css/reading-layer — extensionless on purpose: Cloudflare's
# default cache rules key on file extension, so this path stays DYNAMIC at the
# edge and updates go live within the 60s browser TTL instead of hours.
FILENAME = "reading-layer"
START = "/* BEGIN CITY READING LAYER"
END = "/* END CITY READING LAYER"


def extract_reading_layer(source: Path = SOURCE) -> str:
    text = source.read_text(encoding="utf-8")
    match = re.search(
        re.escape(START) + r".*?" + re.escape(END) + r"[^\n]*\*/",
        text,
        re.DOTALL,
    )
    if not match:
        raise SystemExit(f"reading-layer markers not found in {source}")
    return match.group(0) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the served file matches the repo; do not write.",
    )
    args = parser.parse_args()

    layer = extract_reading_layer(args.source)
    digest = hashlib.sha256(layer.encode("utf-8")).hexdigest()[:10]
    stable = args.dest / FILENAME
    versioned = args.dest / f"city-brochure-reading-layer.{digest}.css"

    if args.check:
        if not stable.exists():
            print(f"MISSING {stable}")
            return 1
        served = stable.read_text(encoding="utf-8")
        if served != layer:
            print(f"STALE {stable} (repo {digest})")
            return 1
        print(f"OK {stable} ({len(layer)} bytes, {digest})")
        return 0

    args.dest.mkdir(parents=True, exist_ok=True)
    stable.write_text(layer, encoding="utf-8")
    versioned.write_text(layer, encoding="utf-8")
    print(
        f"published {stable} and {versioned.name} "
        f"({len(layer)} bytes, {digest})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
