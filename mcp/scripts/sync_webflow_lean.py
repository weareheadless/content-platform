# -*- coding: utf-8 -*-
"""
Lean Webflow sync — the POC for the simplified ingestion pipeline.

Reads the MCP catalog (already crawled + LLM-extracted by the casamigo
scanner) and pushes the handful of fields the live Property Listings page
actually needs into already-reviewed Webflow links — no Qdrant, no
price_updater, no manual JSON.

For each development it writes (when the MCP has data):
  * default-price-min / default-price-max   (USD — matches the site's schema)
   * price-per-sqm                            (Number — created on first run)
   * size-m2-min-2 / size-m2-max-2             (unit surface range, m²)
  * amenities-search-field                   (PlainText)
  * delivery, delivery-status-text, delivery-sort-date
  * latitude / longitude                     (from human backfill, never auto)

Google Maps is the ONE human-in-the-loop step: if a development has no
stored coordinates, the sync BLOCKS for it and points the operator at
`scripts/backfill_gmaps.py`. It never auto-geocodes.

Usage (POC):
  python scripts/sync_webflow_lean.py --dev 404-tulum --dry-run
  python scripts/sync_webflow_lean.py --dev 404-tulum
  python scripts/sync_webflow_lean.py                          # all matched
  python scripts/sync_webflow_lean.py --skip-gmaps              # don't block
  python scripts/sync_webflow_lean.py --confirm-publish         # publish changed items
"""
import argparse
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from dotenv import load_dotenv

# mcp_server/config.py runs its own load_dotenv("/MCP/.env", override=True) on
# import, which would clobber WEBFLOW_COLLECTION_ID to the MCP catalog. So we
# re-apply the site env AFTER the import to guarantee we target the live
# Property Listings collection.
from mcp_server import catalog, config, currency as cur, db, normalize, price_sqm  # noqa: E402
from mcp_server import webflow_service  # noqa: E402

config.ensure_dirs()
db.init_db()

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)  # WEBFLOW_* = casamigo.net site

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("sync_webflow_lean")

API_BASE = "https://api.webflow.com/v2"
PRICE_SQM_FIELD_NAME = "price-per-sqm"
PRICE_SQM_DISPLAY = "Price Per Sqm"


def _headers(json_body: bool = True) -> dict:
    h = {"Authorization": f"Bearer {os.getenv('WEBFLOW_API_KEY')}",
         "api-version": "2.0.0", "accept": "application/json"}
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _with_retry(method, url, **kw):
    resp = method(url, **kw)
    if resp.status_code == 429:
        time.sleep(1.5)
        resp = method(url, **kw)
    return resp


def _squash(s: str | None) -> str:
    return __import__("re").sub(r"[^a-z0-9]+", "", (s or "").lower())


def _tokens(s: str | None) -> set[str]:
    import re
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t}


_CITY_TOKENS = {"tulum", "playa", "del", "carmen", "cancun", "puerto", "morelos",
                "aventuras", "bacalar", "cozumel", "holbox", "mahahual", "soliman",
                "tankah", "chemuyil", "pdc", "mx", "isla", "mujeres", "akumal"}


def _core(s: str | None) -> set[str]:
    return _tokens(s) - _CITY_TOKENS


def match_score(dev_name: str, dev_slug: str, l_name: str | None, l_slug: str | None) -> int:
    """Same conservative matching as sync_webflow_listing_prices.py — never
    cross-match sibling developments (Amari vs Amari Cosmos)."""
    if _squash(dev_name) and _squash(dev_name) == _squash(l_name):
        return 100
    if not dev_slug or not l_slug:
        return 0
    if l_slug == dev_slug:
        return 85
    _CITY_SUFFIXES = ("playa-del-carmen", "tulum", "cancun", "puerto-morelos",
                      "puerto-aventuras", "bacalar", "cozumel", "soliman",
                      "holbox", "mahahual", "isla-mujeres", "chemuyil", "tankah", "akumal")
    if any(l_slug == f"{dev_slug}-{ct}" for ct in _CITY_SUFFIXES):
        return 85
    inter = (_core(dev_name) & _core(l_name)) or (_core(dev_slug) & _core(l_slug))
    if len(inter) >= 2:
        return 60
    return 0


def fetch_all_items(cid: str) -> list[dict]:
    items, offset = [], 0
    while True:
        r = _with_retry(requests.get, f"{API_BASE}/collections/{cid}/items",
                        headers=_headers(False), params={"limit": 100, "offset": offset},
                        timeout=30)
        r.raise_for_status()
        data = r.json()
        batch = data.get("items") or []
        items += batch
        offset += len(batch)
        if not batch or offset >= ((data.get("pagination") or {}).get("total") or 0):
            break
    return items


def collection_fields(cid: str) -> dict:
    """Return {slug: field} for a collection."""
    r = _with_retry(requests.get, f"{API_BASE}/collections/{cid}", headers=_headers(False),
                    timeout=30)
    r.raise_for_status()
    return {f.get("slug"): f for f in (r.json().get("fields") or [])}


def ensure_price_sqm_field(cid: str) -> str | None:
    """Create the price-per-sqm Number field if missing. Returns the actual slug.

    Webflow may deduplicate the slug (e.g. 'price-per-sqm-2') if 'price-per-sqm'
    was already used, so we always resolve the real slug from the returned field
    and reuse it on subsequent runs.
    """
    fields = collection_fields(cid)
    # Reuse an existing price-sqm field (match by display name, then slug prefix).
    for f in fields.values():
        if (f.get("displayName") or "").lower() == PRICE_SQM_DISPLAY.lower():
            return f["slug"]
        if (f.get("slug") or "").startswith(PRICE_SQM_FIELD_NAME):
            return f["slug"]
    r = _with_retry(requests.post, f"{API_BASE}/collections/{cid}/fields",
                    headers=_headers(), timeout=30,
                    json={"type": "Number", "displayName": PRICE_SQM_DISPLAY,
                          "isRequired": False})
    if r.status_code in (200, 201):
        slug = r.json().get("slug") or PRICE_SQM_FIELD_NAME
        log.info(f"Created '{PRICE_SQM_DISPLAY}' field (slug={slug}) on collection {cid}.")
        return slug
    log.warning(f"Could not create price-per-sqm field: {r.status_code} {r.text[:200]}")
    return PRICE_SQM_FIELD_NAME


def delivery_display(raw: str | None) -> str | None:
    """Human-facing delivery text from the raw string (matches webflow_sync)."""
    if not raw:
        return None
    low = raw.lower()
    if any(k in low for k in ("immediate", "inmediata", "ready", "entrega inmediata")):
        return "Immediate Delivery"
    return raw


def delivery_sort_date(iso: str | None) -> str | None:
    """Webflow DateTime wants an ISO string; parse_delivery returns YYYY-MM-DD."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%dT00:00:00.000Z")
    except ValueError:
        return None


def build_field_data(dev: dict, structured: dict, psqm_rows: list[dict],
                     psqm_slug: str = PRICE_SQM_FIELD_NAME) -> dict:
    """Assemble the Webflow fieldData to write for one development."""
    fd = {}

    # ── Price range (USD) ────────────────────────────────────────────────
    price_range = structured.get("price_range") or dev.get("price_range")
    if price_range:
        parsed = normalize.parse_price_range(price_range)
        src_cur = (structured.get("currency") or parsed["currency"] or "USD").upper()
        if parsed["min"] is not None:
            pmin = cur.convert(parsed["min"], src_cur, "USD")
            pmax = cur.convert(parsed.get("max") or parsed["min"], src_cur, "USD")
            if pmin:
                fd["default-price-min"] = round(pmin)
                fd["default-price-max"] = round(pmax if pmax else pmin)

    # ── Price per sqm ────────────────────────────────────────────────────
    # Prefer the per-unit-type values; fall back to a representative 'general'.
    merged_psqm = price_sqm.merge_rows(psqm_rows)
    psqm_val = None
    psqm_cur = merged_psqm.get("currency")
    for col in ("general", "villa", "penthouse", "price_4_bed",
                "price_3_bed", "price_2_bed", "price_1_bed", "studio"):
        v = merged_psqm.get(col)
        if v:
            psqm_val = v
            break
    if psqm_val and psqm_cur:
        usd = cur.convert(psqm_val, psqm_cur, "USD")
        if usd:
            fd[psqm_slug] = round(usd, 2)

    # Surface range is stored in m² and does not need currency conversion.
    size_range = price_sqm.latest_size_range(psqm_rows)
    if size_range["min"] is not None:
        fd["size-m2-min-2"] = size_range["min"]
        fd["size-m2-max-2"] = size_range["max"]

    # ── Amenities ────────────────────────────────────────────────────────
    if structured.get("amenities"):
        fd["amenities-search-field"] = ", ".join(
            normalize.normalize_amenities(structured["amenities"]) or structured["amenities"]
        )

    # MCP's zone maps to the site's Region field.
    if dev.get("zone"):
        fd["region"] = dev["zone"]

    # ── Delivery ─────────────────────────────────────────────────────────
    raw_delivery = dev.get("delivery")
    if raw_delivery:
        fd["delivery"] = delivery_display(raw_delivery)
        iso, status = normalize.parse_delivery(raw_delivery)
        fd["delivery-status-text"] = {
            "ready": "Ready", "under_construction": "Under Construction",
            "pre_sale": "Pre-Sale",
        }.get(status, dev.get("delivery_status") or "")
        sort_date = delivery_sort_date(iso)
        if sort_date:
            fd["delivery-sort-date"] = sort_date

    # ── Location (human backfill only) ───────────────────────────────────
    if dev.get("gmaps_lat") is not None and dev.get("gmaps_lng") is not None:
        fd["latitude"] = str(dev["gmaps_lat"])
        fd["longitude"] = str(dev["gmaps_lng"])

    return fd


def main() -> None:
    parser = argparse.ArgumentParser(description="Lean MCP -> Webflow sync (POC)")
    parser.add_argument("--dev", action="append", default=[], help="Dev slug(s); repeatable")
    parser.add_argument("--dry-run", action="store_true", help="Report only, no writes")
    parser.add_argument("--skip-gmaps", action="store_true",
                        help="Do not block on missing Google Maps coords")
    parser.add_argument("--confirm-publish", action="store_true",
                        help="Explicitly publish changed, already-linked listings")
    args = parser.parse_args()

    lcid = os.getenv("WEBFLOW_COLLECTION_ID")
    if not lcid or not os.getenv("WEBFLOW_API_KEY"):
        log.error("Need WEBFLOW_API_KEY / WEBFLOW_COLLECTION_ID (/REAIupdate/.env)")
        sys.exit(1)

    # ── Load Webflow listings ────────────────────────────────────────────
    listings = [it for it in fetch_all_items(lcid)
                if not it.get("isArchived") and not it.get("isDraft")]
    log.info(f"Webflow Property Listings (live): {len(listings)}")

    # ── Load MCP developments ────────────────────────────────────────────
    devs: list[dict] = []
    wanted = set(args.dev) or None
    for d in db.list_developments(limit=100000):
        if wanted and d["slug"] not in wanted:
            continue
        devs.append(d)
    if wanted:
        devs = [d for d in devs if d["slug"] in wanted] or devs
    log.info(f"MCP developments to consider: {len(devs)}")

    # ── Ensure price-per-sqm field exists once ───────────────────────────
    psqm_slug = PRICE_SQM_FIELD_NAME
    psqm_ready = args.dry_run

    stats = {"updated": 0, "current": 0, "blocked_gmaps": 0,
             "unlinked": 0, "not_ready": 0, "no_match": 0,
             "no_price_data": 0, "failed": 0}
    to_publish: list[str] = []

    for dev in devs:
        slug = dev["slug"]

        # Routine sync requires an explicitly reviewed durable link. Heuristic
        # matching belongs in the admin review workflow, not a live write path.
        link = db.get_webflow_link(slug, webflow_service.PROPERTY_COLLECTION)
        if (not link
                or link.get("link_state") not in webflow_service.REVIEWED_LINK_STATES
                or link.get("collection_id") != lcid):
            stats["unlinked"] += 1
            log.info(f"[{slug}] no reviewed Property Listings link — skipped")
            continue
        item = next((it for it in listings if it.get("id") == link.get("item_id")), None)
        if not item:
            stats["no_match"] += 1
            log.info(f"[{slug}] linked item is not an active live listing — skipped")
            continue
        cur_fd = item.get("fieldData") or {}

        scan_state = db.get_drive_scan_state(slug) or {}
        if (dev.get("data_state") != "current"
                or scan_state.get("source_health") != "healthy"):
            stats["not_ready"] += 1
            log.info(f"[{slug}] MCP data/source is not current and healthy — skipped")
            continue

        # Google Maps gate
        has_gmaps = dev.get("gmaps_lat") is not None and dev.get("gmaps_lng") is not None
        if not has_gmaps and not args.skip_gmaps:
            stats["blocked_gmaps"] += 1
            log.warning(f"[{slug}] BLOCKED: no Google Maps coords. Run:\n"
                        f"    python scripts/backfill_gmaps.py --dev {slug} "
                        f"--lat <lat> --lng <lng> [--address \"...\"]")
            continue

        if not psqm_ready:
            psqm_slug = ensure_price_sqm_field(lcid) or PRICE_SQM_FIELD_NAME
            psqm_ready = True

        # Build fields
        docs = db.get_documents(slug)
        structured = catalog._build_structured(slug, docs)
        psqm_rows = db.get_price_sqm_for_dev(slug)
        target = build_field_data(dev, structured, psqm_rows, psqm_slug)

        if not target:
            stats["no_price_data"] += 1
            log.info(f"[{slug}] no price/amenity/delivery data in MCP yet — skipped")
            continue

        # Diff against current
        changed = {k: v for k, v in target.items() if cur_fd.get(k) != v}
        if not changed:
            stats["current"] += 1
            log.info(f"[{slug}] up to date")
            continue

        if args.dry_run:
            stats["updated"] += 1
            log.info(f"[dry-run][{slug}] would update: {changed}")
            continue

        try:
            if args.confirm_publish:
                webflow_service.publish_preflight(slug, confirmation=True)
            pr = _with_retry(requests.patch,
                             f"{API_BASE}/collections/{lcid}/items/{item['id']}",
                             headers=_headers(),
                             json={"fieldData": changed},
                             timeout=30)
            pr.raise_for_status()
            stats["updated"] += 1
            to_publish.append(item["id"])
            log.info(f"[{slug}] updated: {list(changed)}")
        except Exception as e:
            stats["failed"] += 1
            log.warning(f"[{slug}] patch failed: {e}")

    # ── Publish changed items ────────────────────────────────────────────
    if args.confirm_publish and to_publish:
        for i in range(0, len(to_publish), 100):
            batch = to_publish[i:i + 100]
            try:
                r = _with_retry(requests.post,
                                f"{API_BASE}/collections/{lcid}/items/publish",
                                headers=_headers(), json={"itemIds": batch}, timeout=30)
                r.raise_for_status()
            except Exception as e:
                stats["failed"] += len(batch)
                log.warning(f"publish failed for batch of {len(batch)}: {e}")

    log.info(f"Done{'' if not args.dry_run else ' (DRY-RUN)'}: {stats}")


if __name__ == "__main__":
    main()
