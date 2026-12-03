# -*- coding: utf-8 -*-
"""Record what each live Wix listing currently publishes, so a sync preserves it.

The sync now treats identity, classification, published prose and the published
price as the target's decisions (`docs/listing-content-architecture.md` §5.6). To
do that it needs to know the source range each published price came from — the
`pinned_price_source`. This script reads the live collection, matches each item to
its development, and records the pin. It writes nothing to Wix.

A *new* listing is unaffected: with no pin the price is computed from the current
sheet and then frozen.

Usage:
    python scripts/pin_wix_identity.py            # report
    python scripts/pin_wix_identity.py --apply
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import validate_wix_sync as audit  # noqa: E402
from mcp_server import catalog, config, db, wix_service  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    items = audit.live_items()
    by_slug: dict[str, dict] = {}
    for item in items:
        data = item.get("data") or {}
        slug = str(data.get("slug") or "").strip()
        if slug:
            by_slug[slug] = {**data, "_id": item.get("id") or item.get("_id")}

    devs = [d for d in db.list_developments(limit=100_000)
            if d.get("lifecycle_state") == "active"]
    by_dev_slug = {d["slug"]: d for d in devs}

    # Adopt the live items that predate the link table (they came from the manual
    # migration). Match by slug first — the catalog slug is the live slug's first
    # segment — and fall back to an exact title that resolves to exactly one
    # development. An ambiguous match is left alone: linking the wrong item is
    # worse than an unpinned one.
    by_title: dict[str, list[dict]] = {}
    for dev in devs:
        key = " ".join(str(dev.get("name") or "").casefold().split())
        if key:
            by_title.setdefault(key, []).append(dev)

    adopted = 0
    pending: list[tuple[dict, dict]] = []
    for live_slug, live in by_slug.items():
        existing = db.get_conn().execute(
            "SELECT dev_slug FROM wix_links WHERE item_id=? AND site_id=?",
            (str(live.get("_id")), config.WIX_LISTINGS_SITE_ID),
        ).fetchone()
        if existing:
            continue
        base = str(live_slug).split("---")[0]
        dev = by_dev_slug.get(base)
        if dev is None:
            key = " ".join(str(live.get("title") or "").casefold().split())
            candidates = by_title.get(key) or []
            if len(candidates) != 1:
                continue
            dev = candidates[0]
        pending.append((dev, live))

    print(f"live items with no link row, resolvable: {len(pending)}")
    if not args.apply:
        for dev, live in pending[:8]:
            print(f"  {dev['slug']:24s} -> {live.get('slug')}")
        print("\ndry run; re-run with --apply to adopt them and record the pins")
        return 0

    for dev, live in pending:
        db.save_wix_link(
            dev["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id=str(live.get("_id")),
            link_state="linked", last_sync_status="adopted_from_live",
            last_sync_error=None, last_synced_at=None,
            pinned={
                "slug": live.get("slug"), "city": live.get("city"),
                "sale_status": live.get("saleStatus"),
                "currency": live.get("currency"),
            },
        )
        adopted += 1
    if adopted:
        print(f"adopted {adopted} live items that had no link row")

    rows = []
    for dev in devs:
        link = db.get_wix_link(dev["slug"])
        live = None
        if link:
            live = next((data for data in by_slug.values()
                         if str(data.get("_id") or "") == str(link.get("item_id") or "")), None)
        if live is None:
            continue
        try:
            payload = catalog.build_payload(dev)
        except Exception:  # noqa: BLE001 - a development with no payload keeps its pin
            continue
        source = wix_service._price_source_range(payload.get("structured") or {}, dev)
        rows.append({"dev": dev, "live": live, "link": link, "source": source})

    print(f"linked live items matched: {len(rows)}")
    missing_slug = [r for r in rows if not (r["link"].get("pinned_slug") or "").strip()]
    missing_price = [r for r in rows if not (r["link"].get("pinned_price_source") or "").strip()]
    print(f"  without a pinned slug   : {len(missing_slug)}")
    print(f"  without a price source  : {len(missing_price)}")

    if not args.apply:
        for row in rows[:8]:
            print(f"  {row['dev']['slug']:24s} source={row['source']!r:34s} "
                  f"published={row['live'].get('priceFrom')}")
        print("\ndry run; re-run with --apply to record the pins")
        return 0

    written = 0
    for row in rows:
        live, link = row["live"], row["link"]
        db.save_wix_link(
            row["dev"]["slug"], site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION,
            item_id=str(link["item_id"]),
            link_state=str(link.get("link_state") or "linked"),
            last_sync_status=link.get("last_sync_status"),
            last_sync_error=link.get("last_sync_error"),
            last_synced_at=link.get("last_synced_at"),
            pinned={
                "slug": live.get("slug"),
                "city": live.get("city"),
                "sale_status": live.get("saleStatus"),
                "currency": live.get("currency"),
                "price_source": row["source"],
            },
        )
        written += 1

    print(f"\n{written} links pinned. Re-run validate_wix_sync.py to confirm.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
