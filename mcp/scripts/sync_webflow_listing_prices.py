# -*- coding: utf-8 -*-
"""
Populate the Property Listings `price-list-url` (Link) field from the MCP
catalog, for every development that has a price list.

The value written is the PERMANENT MCP route URL

    https://static.casamigo.net/MCP/{dev-slug}/doc/price-list

which 302s to a freshly-signed URL of the dev's newest price list on every
click (web/landing.py). So once set, the field never needs updating again:
new uploads picked up by the scanner are served by the same URL automatically.

Matching dev -> listing (best score wins):
  100  normalized dev name == normalized listing name
   90  dev-name tokens are a subset of listing-name tokens (city suffixes ignored)
   85  listing slug starts with the dev slug

Usage:
  python scripts/sync_webflow_listing_prices.py --dry-run
  python scripts/sync_webflow_listing_prices.py                 # all
  python scripts/sync_webflow_listing_prices.py --dev maia      # one dev
"""
import argparse
import logging
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from dotenv import load_dotenv

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)  # WEBFLOW_* = casamigo.net site

import os  # noqa: E402  (after dotenv)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("sync_webflow_listing_prices")

API_BASE = "https://api.webflow.com/v2"
LISTING_BASE_URL = os.getenv("MCP_LISTING_BASE_URL", "https://static.casamigo.net/MCP")
MCP_COLLECTION_ID = os.getenv("WEBFLOW_MCP_ID") or "6a7b4fdbd3d64f02ccc09963"

_CITY_TOKENS = {"tulum", "playa", "del", "carmen", "cancun", "puerto", "morelos",
                "aventuras", "bacalar", "cozumel", "holbox", "mahahual", "soliman",
                "tankah", "chemuyil", "pdc", "mx"}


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
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _tokens(s: str | None) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t}


def _core(s: str | None) -> set[str]:
    return _tokens(s) - _CITY_TOKENS


def match_score(dev_name: str, dev_slug: str, l_name: str | None, l_slug: str | None) -> int:
    if _squash(dev_name) and _squash(dev_name) == _squash(l_name):
        return 100
    # NOTE: deliberately NO fuzzy rules beyond these — sibling developments
    # ('Amari' vs 'Amari Cosmos', 'Akasha' vs 'Akasha Homes') would cross-match
    # via prefixes and put the wrong project's prices on a live page.
    if not dev_slug or not l_slug:
        return 0
    if l_slug == dev_slug:
        return 85
    # Prefix allowed ONLY as '<dev-slug>-<city>' (the site's public-slug scheme).
    _CITY_SUFFIXES = ("playa-del-carmen", "tulum", "cancun", "puerto-morelos",
                      "puerto-aventuras", "bacalar", "cozumel", "soliman",
                      "holbox", "mahahual", "isla-mujeres", "chemuyil",
                      "tankah", "akumal")
    if any(l_slug == f"{dev_slug}-{ct}" for ct in _CITY_SUFFIXES):
        return 85
    # Two shared non-city tokens (e.g. 'distrito' + 'arte') — weak signal,
    # but useful for compound brand names. Single-token overlap never matches.
    inter = (_core(dev_name) & _core(l_name)) or (_core(dev_slug) & _core(l_slug))
    if len(inter) >= 2:
        return 60
    return 0


def fetch_all(cid: str) -> list[dict]:
    items, offset = [], 0
    while True:
        r = _with_retry(requests.get, f"{API_BASE}/collections/{cid}/items",
                        headers=_headers(), params={"limit": 100, "offset": offset},
                        timeout=30)
        r.raise_for_status()
        data = r.json()
        batch = data.get("items") or []
        items += batch
        offset += len(batch)
        if not batch or offset >= ((data.get("pagination") or {}).get("total") or 0):
            break
    return items


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync MCP price lists into Property Listings price-list-url")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--dev", action="append", default=[], help="Limit to dev slug(s)")
    parser.add_argument("--confirm-publish", action="store_true",
                        help="Explicitly publish changed listings")
    args = parser.parse_args()

    lcid = os.getenv("WEBFLOW_COLLECTION_ID")
    if not lcid or not os.getenv("WEBFLOW_API_KEY"):
        log.error("Need WEBFLOW_API_KEY / WEBFLOW_COLLECTION_ID (/REAIupdate/.env)")
        sys.exit(1)

    # ── MCP devs that have a freshest price list ────────────────────────
    from mcp_server import catalog, config, db  # noqa: E402
    config.ensure_dirs()
    db.init_db()
    wanted = set(args.dev) or None
    devs: dict[str, dict] = {}
    for dev in db.list_developments(limit=100000):
        slug = dev["slug"]
        if wanted and slug not in wanted:
            continue
        doc = catalog.freshest_document(slug, "price_list")
        if not doc or not doc.get("local_path") or not Path(doc["local_path"]).exists():
            continue
        devs[slug] = {"name": dev.get("name") or slug,
                      "url": f"{LISTING_BASE_URL.rstrip('/')}/{slug}/doc/price-list"}
    log.info(f"MCP devs with price lists{' (filtered)' if wanted else ''}: {len(devs)}")

    # ── Listings ────────────────────────────────────────────────────────
    listings = [it for it in fetch_all(lcid)
                if not it.get("isArchived") and not it.get("isDraft")]
    log.info(f"Property Listings (live): {len(listings)}")

    stats = {"updated": 0, "current": 0, "no_mcp_price_list": 0, "ambiguous": 0, "failed": 0}
    no_match: list[str] = []
    to_publish: list[str] = []

    for it in listings:
        fd = it.get("fieldData") or {}
        l_name, l_slug = fd.get("name"), fd.get("slug")
        best, best_score, ties = None, 0, 0
        for ds, d in devs.items():
            sc = match_score(d["name"], ds, l_name, l_slug)
            if sc > best_score:
                best, best_score, ties = ds, sc, 1
            elif sc == best_score and sc >= 60:
                ties += 1
        if not best or best_score < 60 or ties > 1:
            stats["no_mcp_price_list"] += 1
            no_match.append(f"{l_name} ({l_slug})")
            continue
        target = devs[best]["url"]
        if fd.get("price-list-url") == target:
            stats["current"] += 1
            continue
        if args.dry_run:
            stats["updated"] += 1
            log.info(f"[dry-run] {l_name}: "
                     f"{(fd.get('price-list-url') or '∅')[:70]} -> {target}")
            continue
        try:
            pr = _with_retry(requests.patch,
                             f"{API_BASE}/collections/{lcid}/items/{it['id']}",
                             headers=_headers(),
                             json={"fieldData": {"price-list-url": target}},
                             timeout=30)
            pr.raise_for_status()
            stats["updated"] += 1
            to_publish.append(it["id"])
            log.info(f"updated {l_name} ({l_slug}) <- {best} [{best_score}]")
        except Exception as e:
            stats["failed"] += 1
            log.warning(f"patch failed for {l_name}: {e}")

    if not args.confirm_publish:
        to_publish = []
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
    if no_match:
        log.info(f"No MCP price list for {len(no_match)} listings: "
                 + ", ".join(no_match[:12]) + (" …" if len(no_match) > 12 else ""))


if __name__ == "__main__":
    main()
