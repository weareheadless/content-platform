# -*- coding: utf-8 -*-
"""Validate catalog → Wix before writing anything.

This is the step the architecture doc requires before a batch
(`docs/listing-content-architecture.md` §5.6, U6). It reads the catalog and the
live collection, computes what a sync *would* do, and reports it. It never
writes.

Three questions it answers:

1. **Would a sync create a second page for a development that is already live?**
   The slug is `name---city`; if the catalog's city differs from the live item's,
   a blind sync creates a duplicate and orphans the original.
2. **Would it change identity or classification?** `slug`, `city`, `saleStatus`
   and `currency` are the target's decisions. They are now read from the live item
   on update, so a diff here means the pin is missing or the catalog disagrees.
3. **Would it move a price with no source change?** `priceFrom` is a USD
   conversion of an MXN figure. If only the rate moved, the write is noise.

Usage:
    python scripts/validate_wix_sync.py                  # all eligible
    python scripts/validate_wix_sync.py --dev jade
    python scripts/validate_wix_sync.py --json out.json
    python scripts/validate_wix_sync.py --fail-on-duplicates   # exit 1 for CI
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import catalog, config, db, wix_service  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("validate_wix_sync")

INVERSE_FIELDS = ("slug", "city", "saleStatus", "currency")


def _norm(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def live_items() -> list[dict]:
    """Every item in the configured collection, published and draft."""
    headers = wix_service._headers()
    items: list[dict] = []
    offset = 0
    while True:
        response = wix_service._request(
            wix_service.requests.post,
            f"{config.WIX_API_BASE}/wix-data/v2/items/query",
            headers=headers,
            json={
                "dataCollectionId": config.WIX_LISTINGS_COLLECTION,
                "consistentRead": True,
                "publishPluginOptions": {"includeDraftItems": True},
                "query": {"paging": {"limit": 100, "offset": offset}},
            },
        )
        batch = response.get("dataItems") or []
        items.extend(batch)
        if len(batch) < 100:
            return items
        offset += len(batch)


def validate_one(dev: dict, by_slug: dict[str, dict], by_name: dict[str, list[str]]) -> dict:
    """What a sync of this development would do, and what is wrong with it."""
    slug = dev["slug"]
    result: dict = {"slug": slug, "name": dev.get("name"), "issues": [], "warnings": []}

    blockers = wix_service.sync_blockers(slug)
    if blockers:
        result["status"] = "blocked"
        result["issues"] = [{"code": "sync_blocked", "detail": b} for b in blockers]
        return result

    # Whether a consumer read could resolve this development without extracting.
    # This is the U1 measure: a publisher that extracts on read produces a
    # different answer depending on when it ran (§5.7).
    published = db.get_latest_publication_revision(slug, "mcp")
    result["has_publication"] = published is not None
    if published is None:
        result["warnings"].append({
            "code": "extracts_on_read",
            "detail": "no approved MCP publication; the sync would extract to build the payload",
        })

    payload = catalog.build_payload(dev)
    result["payload_source"] = "approved_publication" if published else "extracted_on_read"

    fields = wix_service.build_listings_fields(dev, payload, generated_content={})
    candidate_slug = str(fields.get("slug") or "")
    result["candidate_slug"] = candidate_slug

    # A recorded link is authoritative: the live slug is the URL, and nine
    # developments are deliberately live under a different city than the
    # catalog's. Read by linked item id first, then by slug.
    link = db.get_wix_link(slug)
    live = None
    if link and link.get("site_id") == config.WIX_LISTINGS_SITE_ID:
        item_id = str(link.get("item_id") or "")
        live = next((data for data in by_slug.values()
                     if str(data.get("_id") or "") == item_id), None)
        if live is None:
            live = by_slug.get(str(link.get("pinned_slug") or ""))
    if live is None:
        live = by_slug.get(candidate_slug)

    if live is not None:
        result["status"] = "update"
        result["item_id"] = live.get("_id") or live.get("id")
        for field in INVERSE_FIELDS:
            want, have = fields.get(field), live.get(field)
            if have in (None, "", []) or want in (None, "", []):
                continue
            if field == "currency":
                same = str(want).upper() == str(have).upper()
            else:
                same = str(want).strip() == str(have).strip()
            if not same:
                # Not a planned change. On update the adapter keeps what the
                # target holds for these fields, so this is the catalog and the
                # live page disagreeing — worth knowing, and fixed in the
                # catalog if the catalog is wrong, never by a sync.
                result["warnings"].append({
                    "code": "catalog_disagrees", "field": field,
                    "live": have, "catalog": want,
                })
        # A price that moved without the source range moving.
        live_price, want_price = live.get("priceFrom"), fields.get("priceFrom")
        frozen = wix_service._price_is_frozen(
            live, str(link.get("pinned_price_source") or "")
            if link else "", wix_service._price_source_range(
                payload.get("structured") or {}, dev),
        )
        if frozen:
            result["warnings"].append({"code": "price_frozen", "live": live_price})
        elif isinstance(live_price, (int, float)) and isinstance(want_price, (int, float)) and live_price:
            drift = (float(want_price) - float(live_price)) / float(live_price)
            if abs(drift) > 0.001:
                result["warnings"].append({
                    "code": "price_would_move", "live": live_price,
                    "catalog": want_price, "percent": round(drift * 100, 2),
                })
        return result

    # Not live under the candidate slug. Is it live under the same name but a
    # different city? That is the duplicate-page case.
    same_name = by_name.get(_norm(fields.get("title")))
    if same_name:
        result["status"] = "duplicate_risk"
        result["issues"].append({
            "code": "duplicate_page", "candidate_slug": candidate_slug,
            "live_slugs": same_name,
            "detail": "a live item has this name under another city; a sync would create a second page",
        })
        return result

    result["status"] = "create"
    if not fields.get("priceFrom"):
        result["warnings"].append({"code": "no_price"})
    # Media is imported by the sync, not by the field map, so the field map never
    # carries a gallery. Ask the payload what the source actually offers.
    if not (payload.get("gallery") or []):
        result["warnings"].append({"code": "no_images"})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG")
    parser.add_argument("--json", metavar="PATH", help="write the full report")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--fail-on-duplicates", action="store_true",
                        help="exit 1 when a sync would create a duplicate page")
    args = parser.parse_args()

    if not wix_service.configured():
        log.error("Wix is not configured: %s", "; ".join(wix_service.missing_configuration()))
        return 2

    items = live_items()
    by_slug = {}
    for item in items:
        data = item.get("data") or {}
        item_slug = str(data.get("slug") or "").strip()
        if item_slug:
            by_slug[item_slug] = {**data, "_id": item.get("id") or item.get("_id")}
    by_name: dict[str, list[str]] = collections.defaultdict(list)
    for item_slug, data in by_slug.items():
        by_name[_norm(data.get("title"))].append(item_slug)

    if args.dev:
        devs = []
        for slug in args.dev:
            dev = db.get_development(slug)
            if not dev:
                raise SystemExit(f"unknown development: {slug}")
            devs.append(dev)
    else:
        devs = [d for d in db.list_developments(limit=args.limit or 100_000)
                if d.get("lifecycle_state") == "active"]

    rows = [validate_one(dev, by_slug, by_name) for dev in devs]
    counts = collections.Counter(row["status"] for row in rows)
    codes = collections.Counter(
        issue["code"] for row in rows for issue in row["issues"]
    )
    warning_codes = collections.Counter(
        warning["code"] for row in rows for warning in row["warnings"]
    )
    fields_moving = collections.Counter(
        warning.get("field") for row in rows for warning in row["warnings"]
        if warning["code"] == "catalog_disagrees"
    )

    print(f"live items in {config.WIX_LISTINGS_COLLECTION}: {len(by_slug)}")
    print(f"considered: {len(rows)}")
    published = sum(1 for row in rows if row.get("has_publication"))
    print(f"read from an approved publication: {published}")
    print(f"would extract on read: {len(rows) - published}")
    print()
    print("would do:")
    for status in ("update", "create", "duplicate_risk", "not_published", "blocked"):
        print(f"  {status:16s} {counts.get(status, 0):5d}")
    print()
    if codes:
        print("issues (blocking):")
        for code, count in codes.most_common():
            print(f"  {code:24s} {count:5d}")
    if warning_codes:
        print()
        print("warnings:")
        for code, count in warning_codes.most_common():
            print(f"  {code:24s} {count:5d}")
    if fields_moving:
        print()
        print("catalog disagrees with the live page (the live value is kept):")
        for field, count in fields_moving.most_common():
            print(f"  {field:16s} {count:5d}")

    duplicates = [row for row in rows if row["status"] == "duplicate_risk"]
    if duplicates:
        print()
        print("duplicate pages a sync would create:")
        for row in duplicates:
            issue = next(i for i in row["issues"] if i["code"] == "duplicate_page")
            print(f"  {issue['candidate_slug']:44s} live={issue['live_slugs'][0]}")

    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=1, ensure_ascii=False))
        print(f"\nreport written: {args.json}")

    if args.fail_on_duplicates and duplicates:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
