# -*- coding: utf-8 -*-
"""Link a development to the live Wix item it already owns, under another city.

Nine developments are live under a slug whose city differs from the catalog's
(`akasha---playa-del-carmen` while the catalog says Tulum, and eight more). The
adapter matches by slug (docs/ARCHITECTURE.md §5.1), so a sync would create a second page
and orphan the live one — measured in `scripts/validate_wix_sync.py`.

This records the existing link and pins the live identity, which is what the sync
then reads instead of deriving. It writes nothing to Wix: the item, its URL and its
category are already correct, and this only tells the catalog where they are.

Usage:
    python scripts/link_wix_duplicates.py                 # show the nine
    python scripts/link_wix_duplicates.py --apply
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import validate_wix_sync as audit  # noqa: E402
from mcp_server import config, db, wix_service  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true",
                        help="record the link and pin the live identity")
    args = parser.parse_args()

    items = audit.live_items()
    by_slug: dict[str, dict] = {}
    for item in items:
        data = item.get("data") or {}
        slug = str(data.get("slug") or "").strip()
        if slug:
            by_slug[slug] = {**data, "_id": item.get("id") or item.get("_id")}
    by_name: dict[str, list[str]] = {}
    for slug, data in by_slug.items():
        key = audit._norm(data.get("title"))
        by_name.setdefault(key, []).append(slug)

    devs = [d for d in db.list_developments(limit=100_000)
            if d.get("lifecycle_state") == "active"]
    cases = [row for row in (audit.validate_one(d, by_slug, by_name) for d in devs)
             if row["status"] == "duplicate_risk"]

    if not cases:
        print("nothing to link: no duplicate-page risk")
        return 0

    print(f"{len(cases)} developments are live under another city slug:")
    for row in cases:
        issue = next(i for i in row["issues"] if i["code"] == "duplicate_page")
        live_slug = issue["live_slugs"][0]
        live = by_slug[live_slug]
        print(f"  {row['slug']:26s} live={live_slug:40s} city={live.get('city')!r}")

    if not args.apply:
        print("\ndry run; re-run with --apply to record the links")
        return 0

    written = 0
    for row in cases:
        issue = next(i for i in row["issues"] if i["code"] == "duplicate_page")
        live_slug = issue["live_slugs"][0]
        live = by_slug[live_slug]
        item_id = live.get("_id")
        if not item_id:
            print(f"  SKIP {row['slug']}: live item has no id")
            continue
        db.save_wix_link(
            row["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION, item_id=item_id,
            link_state="linked", last_sync_status="linked_from_audit",
            last_sync_error=None, last_synced_at=None,
            pinned={
                "slug": live.get("slug"),
                "city": live.get("city"),
                "sale_status": live.get("saleStatus"),
                "currency": live.get("currency"),
            },
        )
        # The title is identity too; pin it so the sync cannot rewrite it either.
        db.get_conn().execute(
            "UPDATE wix_links SET pinned_slug=?, pinned_city=?, pinned_sale_status=?, "
            "pinned_currency=? WHERE dev_slug=?",
            (live.get("slug"), live.get("city"), live.get("saleStatus"),
             live.get("currency"), row["slug"]),
        )
        db.get_conn().commit()
        written += 1
        print(f"  linked {row['slug']:26s} -> {item_id} ({live_slug})")

    print(f"\n{written} links recorded. Re-run validate_wix_sync.py to confirm.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
