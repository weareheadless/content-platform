#!/usr/bin/env python3
"""Create or refresh one MCP development in the site's Payload catalogue.

The destination change for ingestion: instead of the Webflow CMS item that only
the retired mirror could render, the development becomes a Payload product draft
with its facts and photos, ready for the owner to review and publish.

Usage:
  python scripts/create_listing_in_payload.py --dev zonna --dry-run
  python scripts/create_listing_in_payload.py --dev zonna
  python scripts/create_listing_in_payload.py --dev zonna --confirm-publish
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import catalog, db, payload_listing  # noqa: E402


def image_documents(gallery: list[dict]) -> list[dict]:
    """The MCP gallery, already filtered to marketing renders and photos."""
    return [item for item in gallery if str(item.get("url") or "").strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", required=True, help="MCP development slug")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--confirm-publish", action="store_true",
                        help="publish the product after writing it; without this it stays a draft")
    args = parser.parse_args()

    dev = db.get_development(args.dev) if hasattr(db, "get_development") else None
    if not dev:
        print(f"no MCP development named {args.dev}", file=sys.stderr)
        return 2
    # A publish is a consumer: it reads approved facts or refuses (§5.7).
    try:
        payload = catalog.build_payload(dev, require_published=True)
    except catalog.DevelopmentNotPublished as exc:
        print(f"{exc}\nrun: python scripts/publish_mcp_facts.py --dev {dev['slug']} --apply",
              file=sys.stderr)
        return 3
    structured = payload.get("structured") or {}
    images = image_documents(payload.get("gallery") or [])

    price_minor, _ = payload_listing.usd_price(structured, dev)
    bearer = payload_listing.token()
    product = payload_listing.build_product(dev, payload, price_minor, payload_listing.listing_slug(dev, bearer))
    facts = payload_listing.build_facts(dev, payload, price_minor)

    if args.dry_run:
        print(json.dumps({"product": product, "facts": facts,
                          "images": len(images), "publish": args.confirm_publish},
                         indent=2, ensure_ascii=False)[:4000])
        return 0

    result = payload_listing.write_listing(
        dev, payload, images, bearer, publish=args.confirm_publish)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
