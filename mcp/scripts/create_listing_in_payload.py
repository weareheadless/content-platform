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


def image_documents(gallery: list[dict], slug: str = "") -> list[dict]:
    """The MCP gallery, with a source URL that can be fetched right now.

    The gallery's `url` is signed with a short expiry, so a job that reuses a
    pinned payload later gets HTTP 410 and a missing photo. That is the same bug
    the Wix adapter hits (`_fresh_media_url`); the fix is to re-sign from the
    local file, and only fall back to the stored URL while its signature is valid.
    """
    import re
    import time
    from mcp_server import db, links

    by_name = {str(doc.get("drive_name") or ""): doc
               for doc in db.get_documents(slug) if doc.get("local_path")} if slug else {}
    fresh = []
    for item in gallery:
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        doc = by_name.get(str(item.get("name") or "")) or {}
        local = str(doc.get("local_path") or "").strip()
        if local:
            signed = links.make_document_url(local)
            if signed.startswith("http"):
                fresh.append({**item, "url": signed})
                continue
        expiry = re.search(r"[?&]exp=(\d+)", url)
        if expiry and int(expiry.group(1)) <= time.time() + 60:
            continue
        fresh.append(item)
    return fresh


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
    images = image_documents(payload.get("gallery") or [], dev["slug"])

    price_minor, _ = payload_listing.usd_price(structured, dev)
    bearer = payload_listing.token()
    from mcp_server import freshness as freshness_module
    product = payload_listing.build_product(
        dev, payload, price_minor, payload_listing.listing_slug(dev, bearer),
        freshness=freshness_module.state_for(dev["slug"]))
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
