#!/usr/bin/env python3
"""Backfill Spanish (es) translation content for existing Wix listings.

The site serves English as its primary locale and Spanish under /es. Listings
published before Spanish copy was generated fall back to English on their /es
pages, so this walks the Listings collection, finds CMS items with no `es`
translation content, regenerates the copy from MCP source data and writes it as
translation content for the same item.

Usage:
    PYTHONPATH=/MCP python scripts/backfill_wix_spanish.py --dry-run
    PYTHONPATH=/MCP python scripts/backfill_wix_spanish.py --limit 5
    PYTHONPATH=/MCP python scripts/backfill_wix_spanish.py --dev aak-g01
    PYTHONPATH=/MCP python scripts/backfill_wix_spanish.py --force --dev aak-g01

Only items linked to an MCP development are translated; legacy Wix items with no
catalog source are reported as unmapped and left untouched.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from mcp_server import (  # noqa: E402
    catalog, config, db, wix_content, wix_service, wix_translation,
)

log = logging.getLogger("backfill_wix_spanish")

PAGE_SIZE = 100


def iter_items() -> list[dict]:
    """Return every item in the Wix Listings collection."""
    items: list[dict] = []
    offset = 0
    headers = wix_service._headers()
    while True:
        payload = wix_service._request(
            requests.post,
            f"{config.WIX_API_BASE}/wix-data/v2/items/query",
            headers=headers,
            json={
                "dataCollectionId": config.WIX_COLLECTION_ID,
                "query": {"paging": {"limit": PAGE_SIZE, "offset": offset}},
            },
        )
        batch = payload.get("dataItems") or []
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items
        offset += PAGE_SIZE


def item_label(item: dict) -> str:
    data = item.get("data") or {}
    return str(data.get("title") or data.get("title1") or item.get("id") or "")


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def development_index() -> dict[str, list[str]]:
    """Map normalized development names to the slugs that carry them."""
    index: dict[str, list[str]] = {}
    for row in db.get_conn().execute("SELECT slug, name FROM developments"):
        key = _normalize_name(row["name"])
        if key:
            index.setdefault(key, []).append(row["slug"])
    return index


def match_development(label: str, index: dict[str, list[str]]) -> tuple[str | None, str]:
    """Return (slug, reason) for an exact normalized name match.

    Ambiguous names (two developments sharing a normalized name) are never
    linked automatically: writing one listing's copy onto another's page is
    worse than leaving it untranslated.
    """
    matches = index.get(_normalize_name(label)) or []
    if len(matches) == 1:
        return matches[0], "exact name match"
    if len(matches) > 1:
        return None, f"ambiguous: {', '.join(sorted(matches))}"
    return None, "no development with that name"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be written; no Wix writes")
    parser.add_argument("--dev", action="append", default=[],
                        help="Limit to dev slug(s); repeatable")
    parser.add_argument("--limit", type=int, default=0,
                        help="Stop after N listings")
    parser.add_argument("--force", action="store_true",
                        help="Rewrite listings that already have Spanish copy")
    parser.add_argument("--link-by-name", action="store_true",
                        help="Link Wix items with no MCP source to a development "
                             "by exact name match before translating")
    parser.add_argument("--rebuild-english", action="store_true",
                        help="Regenerate the English field set instead of reusing "
                             "the live CMS item's own values")
    parser.add_argument("--json", action="store_true",
                        help="Print the report as JSON")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not config.WIX_SPANISH_ENABLED:
        log.error("Spanish Wix copy is disabled (MCP_WIX_SPANISH_ENABLED)")
        return 2
    if not config.WIX_API_KEY or not config.WIX_SITE_ID:
        log.error("Wix credentials are not configured")
        return 2
    # Spanish content is a write to the same held consumer as the listing item,
    # so this direct CMS path honours the release hold too. It is not a batch
    # that may run "just for translations" while Wix is deliberately not being
    # written; a dry run still reports what a release would translate.
    hold = wix_service.delivery_hold()
    if hold and not args.dry_run:
        log.error(wix_service.delivery_hold_error(hold))
        return 2

    links = {
        str(row["item_id"]): row["dev_slug"]
        for row in db.get_conn().execute(
            "SELECT dev_slug, item_id FROM wix_links WHERE site_id=?",
            (config.WIX_SITE_ID,),
        )
    }
    wanted = {slug.strip() for slug in args.dev if slug.strip()}
    items = iter_items()
    index = development_index()
    linked_slugs = set(links.values())
    report: dict[str, list] = {
        "translated": [], "skipped": [], "unmapped": [], "failed": [],
        "linked": [], "conflicts": [],
    }
    done = 0

    for item in items:
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        slug = links.get(item_id)
        label = item_label(item)
        if wanted and slug not in wanted:
            continue
        if args.limit and done >= args.limit:
            break
        if not slug:
            if not args.link_by_name:
                report["unmapped"].append({"item_id": item_id, "label": label})
                continue
            slug, reason = match_development(label, index)
            if not slug:
                report["unmapped"].append({"item_id": item_id, "label": label,
                                           "reason": reason})
                continue
            if slug in linked_slugs:
                report["conflicts"].append({
                    "item_id": item_id, "label": label, "dev_slug": slug,
                    "reason": f"{slug} is already linked to another Wix item",
                })
                continue
            data = item.get("data") or {}
            is_draft = str(data.get("_publishStatus") or "").upper() == "DRAFT"
            if args.dry_run:
                log.info("[dry-run] would link %s -> %s (%s)", label, slug, item_id[:8])
            else:
                db.save_wix_link(
                    slug, site_id=config.WIX_SITE_ID,
                    collection_id=config.WIX_COLLECTION_ID, item_id=item_id,
                    link_state="draft" if is_draft else "linked",
                    last_sync_status="draft_saved" if is_draft else "linked",
                    last_synced_at=datetime.now(timezone.utc).isoformat(),
                )
                log.info("linked %s -> %s", label, slug)
            linked_slugs.add(slug)
            report["linked"].append({"dev_slug": slug, "item_id": item_id,
                                     "label": label, "reason": reason})
        dev = db.get_development(slug)
        if not dev:
            report["failed"].append({"dev_slug": slug, "item_id": item_id,
                                     "error": "development no longer exists"})
            continue
        if not args.force and wix_translation.existing_content(item_id):
            report["skipped"].append({"dev_slug": slug, "item_id": item_id,
                                      "reason": "already has Spanish copy"})
            continue
        try:
            payload = wix_service._rental_payload(
                dev, catalog.build_payload(dev),
            )
            # Prefer the live CMS item's own values for the language-neutral
            # fields, so Spanish matches the English listing exactly instead of
            # re-deriving (and paying to regenerate) English copy.
            remote = item.get("data") or {}
            fields = {
                key: remote[key]
                for key in wix_service.WIX_FIELD_BY_KEY.values()
                if isinstance(remote.get(key), str)
            } if remote and not args.rebuild_english else None
            if fields is None:
                english = wix_content.get_or_generate(dev, payload)
                fields = wix_service.build_fields(
                    dev, payload,
                    generated_content=english,
                )
            spanish = wix_translation.generate_spanish_content(dev, payload)
            values = wix_translation.translation_fields(
                fields, spanish,
                source=wix_content.legacy_source_payload(dev, payload),
            )
        except Exception as exc:  # noqa: BLE001 - one bad listing must not stop the run
            log.warning("%s: %s", slug, exc)
            report["failed"].append({"dev_slug": slug, "item_id": item_id,
                                     "error": str(exc)})
            continue

        if args.dry_run:
            log.info("[dry-run] %s (%s): %s", slug, item_id[:8], ", ".join(sorted(values)))
            if not args.json:
                for key in ("title2", "metaDescription", "shortDescription"):
                    log.info("  %s: %s", key, values.get(key))
            report["translated"].append({"dev_slug": slug, "item_id": item_id,
                                         "dry_run": True, "fields": values})
            done += 1
            continue

        try:
            result = wix_translation.sync_translation(
                dev, payload, item_id, fields=fields, content=spanish,
            )
        except wix_translation.WixTranslationError as exc:
            log.warning("%s: %s", slug, exc)
            report["failed"].append({"dev_slug": slug, "item_id": item_id,
                                     "error": str(exc)})
            continue
        log.info("%s (%s): %s fields, %s", slug, item_id[:8],
                 result["fields_written"], result.get("publish_status"))
        report["translated"].append({"dev_slug": slug, "item_id": item_id, **result})
        done += 1

    summary = {key: len(value) for key, value in report.items()}
    if args.json:
        print(json.dumps({"summary": summary, "report": report},
                         ensure_ascii=False, indent=2))
    else:
        log.info("Done%s: %s", " (DRY-RUN)" if args.dry_run else "", summary)
        for entry in report["failed"][:10]:
            log.info("  failed %s: %s", entry.get("dev_slug"), entry["error"])
        if report["unmapped"]:
            log.info("  %d Wix items have no MCP source and were left untouched",
                     len(report["unmapped"]))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
