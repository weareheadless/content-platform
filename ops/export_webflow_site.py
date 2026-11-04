#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Export the whole Casamigo Webflow site to disk.

Captures, in one resumable run:

  1. Site metadata, static page inventory, and every CMS collection schema.
  2. Every CMS item in every collection (published and, where the API returns
     it, staged), plus the localized variants Webflow stores as siblings.
  3. The rendered HTML of every URL in sitemap.xml (the published truth).
  4. robots.txt, sitemap.xml, the 404 page, and every asset those pages
     reference from the Webflow CDN (images, fonts, CSS, JS bundles).
  5. A manifest.json with counts, bytes and hashes, plus a per-asset index.

This exists so the Webflow subscription can be cancelled without losing
content, generated embeds (city brochures, dashboards, MCP cards) or assets.
It only reads. It never writes to Webflow.

Usage:
    python ops/export_webflow_site.py                 # full export
    python ops/export_webflow_site.py --no-assets     # HTML + CMS only
    python ops/export_webflow_site.py --crawl-only    # resume an interrupted crawl
    python ops/export_webflow_site.py --force         # re-fetch everything

Env (read from /srv/content-platform/reaiupdate/.env if not already set):
    WEBFLOW_API_KEY, WEBFLOW_SITE_ID
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests

ENV_FILE = Path("/srv/content-platform/reaiupdate/.env")
DEFAULT_OUT = Path("/mnt/storage/casamigo-export")
SITE_ORIGIN = "https://www.casamigo.net"
API = "https://api.webflow.com/v2"

UA = "casamigo-export/1.0 (+content-platform ops)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})

ASSET_HOST_SUFFIXES = (
    "website-files.com",
    "webflow.com",
    "assets-global.website-files.com",
    "uploads-ssl.webflow.com",
)

ASSET_URL_RE = re.compile(
    r"""(?:https?:)?//[\w.\-]+(?:website-files\.com|webflow\.com)/[^\s"'<>()\\]+""",
    re.I,
)


def load_env() -> None:
    """Populate os.environ from the reaiupdate .env without clobbering it."""
    if not ENV_FILE.exists():
        return
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned or "index"


def path_to_file(rel_path: str) -> str:
    """Map a URL path to a filename that survives on any filesystem."""
    rel = rel_path.strip("/")
    if not rel:
        return "index.html"
    if rel.endswith("/"):
        rel += "index.html"
    elif "." not in rel.rsplit("/", 1)[-1]:
        rel += "/index.html"
    return rel.replace("\\", "/")


# --------------------------------------------------------------------------
# Webflow Data API
# --------------------------------------------------------------------------

class Webflow:
    def __init__(self, token: str, site_id: str) -> None:
        self.token = token
        self.site_id = site_id
        self.session = requests.Session()
        self.session.headers.update(
            {"Authorization": f"Bearer {token}", "accept": "application/json", "User-Agent": UA}
        )

    def get(self, path: str, **params) -> dict:
        url = f"{API}{path}"
        for attempt in range(6):
            resp = self.session.get(url, params=params, timeout=60)
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", "10"))
                log(f"  rate limited, sleeping {wait}s")
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"{resp.status_code} {url}: {resp.text[:300]}")
            return resp.json()
        raise RuntimeError(f"gave up on {url}")

    def paginate(self, path: str, limit: int = 100) -> list[dict]:
        items: list[dict] = []
        offset = 0
        while True:
            data = self.get(path, limit=limit, offset=offset)
            batch = data.get("items") or []
            items.extend(batch)
            total = (data.get("pagination") or {}).get("total")
            offset += len(batch)
            if not batch or total is None or offset >= total:
                break
            time.sleep(0.4)
        return items


def export_cms(wf: Webflow, out: Path, force: bool) -> dict:
    cms_dir = out / "cms"
    cms_dir.mkdir(parents=True, exist_ok=True)

    site = wf.get(f"/sites/{wf.site_id}")
    (out / "site.json").write_text(json.dumps(site, indent=2))

    pages: list[dict] = []
    try:
        raw_pages = wf.get(f"/sites/{wf.site_id}/pages")
        pages = raw_pages.get("pages") or raw_pages.get("items") or []
    except Exception as exc:  # pages endpoint needs a site token scope
        log(f"  static page inventory unavailable: {exc}")
    (out / "pages.json").write_text(json.dumps(pages, indent=2))
    log(f"  static pages: {len(pages)}")

    # Every locale must be captured: the primary item id differs from each
    # localized variant's id, so a single-locale read silently loses content.
    locales = []
    site_locales = site.get("locales") or {}
    primary = site_locales.get("primary") or {}
    if primary.get("cmsLocaleId"):
        locales.append({"tag": primary.get("tag"), "cmsLocaleId": primary["cmsLocaleId"], "primary": True})
    for secondary in site_locales.get("secondary") or []:
        if secondary.get("cmsLocaleId"):
            locales.append({"tag": secondary.get("tag"), "cmsLocaleId": secondary["cmsLocaleId"], "primary": False})
    (out / "locales.json").write_text(json.dumps(locales, indent=2))
    log(f"  locales: {[l['tag'] for l in locales]}")

    collections = wf.get(f"/sites/{wf.site_id}/collections").get("collections", [])
    (out / "collections.json").write_text(json.dumps(collections, indent=2))

    summary = {"collections": {}, "pages": len(pages)}
    for col in collections:
        slug = col.get("slug") or col["id"]
        schema_path = cms_dir / f"{safe_name(slug)}.schema.json"
        items_path = cms_dir / f"{safe_name(slug)}.items.json"

        if force or not schema_path.exists():
            schema = wf.get(f"/collections/{col['id']}")
            schema_path.write_text(json.dumps(schema, indent=2))
            time.sleep(0.3)
        else:
            schema = json.loads(schema_path.read_text())

        if force or not items_path.exists():
            items = wf.paginate(f"/collections/{col['id']}/items")
            items_path.write_text(json.dumps(items, indent=2))
        else:
            items = json.loads(items_path.read_text())

        # Localized variants are distinct item ids, so fetch each locale into
        # its own file rather than trusting the default read.
        locale_counts = {}
        for locale in locales:
            if locale["primary"]:
                locale_counts[locale["tag"]] = len(items)
                continue
            locale_path = cms_dir / f"{safe_name(slug)}.items.{locale['tag']}.json"
            if force or not locale_path.exists():
                localized = wf.paginate(
                    f"/collections/{col['id']}/items?cmsLocaleId={locale['cmsLocaleId']}"
                )
                locale_path.write_text(json.dumps(localized, indent=2))
            else:
                localized = json.loads(locale_path.read_text())
            locale_counts[locale["tag"]] = len(localized)
            log(f"    {slug} [{locale['tag']}]: {len(localized)} items")

        fields = (schema.get("fields") or [])
        summary["collections"][slug] = {
            "id": col["id"],
            "displayName": col.get("displayName"),
            "items": len(items),
            "localeItems": locale_counts,
            "fields": [f.get("slug") for f in fields],
        }
        log(f"  {slug}: {len(items)} items, {len(fields)} fields")

    return summary


# --------------------------------------------------------------------------
# Rendered HTML
# --------------------------------------------------------------------------

def fetch_sitemap_urls() -> list[str]:
    resp = SESSION.get(f"{SITE_ORIGIN}/sitemap.xml", timeout=60)
    resp.raise_for_status()
    locs = re.findall(r"<loc>([^<]+)</loc>", resp.text)
    seen: list[str] = []
    for loc in locs:
        loc = loc.strip()
        if loc not in seen:
            seen.append(loc)
    return seen


def fetch_page(url: str, html_dir: Path, force: bool) -> tuple[str, int, str]:
    parsed = urlparse(url)
    rel = parsed.path or "/"
    if parsed.query:
        rel = f"{rel}?{parsed.query}"
    target = html_dir / path_to_file(rel)
    if target.exists() and not force:
        return url, target.stat().st_size, "cached"
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(4):
        try:
            resp = SESSION.get(url, timeout=60)
            if resp.status_code >= 500:
                time.sleep(1.5 * (attempt + 1))
                continue
            target.write_bytes(resp.content)
            return url, len(resp.content), str(resp.status_code)
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return url, 0, "failed"


def crawl(urls: list[str], out: Path, force: bool, workers: int) -> list[dict]:
    html_dir = out / "html"
    html_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_page, u, html_dir, force): u for u in urls}
        for fut in as_completed(futures):
            url, size, status = fut.result()
            results.append({"url": url, "bytes": size, "status": status})
            done += 1
            if done % 100 == 0:
                log(f"  crawled {done}/{len(urls)}")
    results.sort(key=lambda r: r["url"])
    (out / "crawl.json").write_text(json.dumps(results, indent=2))
    failed = [r for r in results if r["status"] == "failed"]
    log(f"  crawled {len(results)} urls, {len(failed)} failed")
    return results


def collect_asset_urls(html_dir: Path) -> list[str]:
    urls: set[str] = set()
    for path in html_dir.rglob("*.html"):
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for match in ASSET_URL_RE.finditer(text):
            url = match.group(0)
            if url.startswith("//"):
                url = "https:" + url
            # Rendered HTML can contain srcset lists and HTML-escaped
            # attributes; split those into real URLs instead of saving a
            # comma-joined or quote-suffixed string that will 403.
            for part in re.split(r"[,\s]+", url):
                part = part.rstrip(".,;").replace("&quot;", "").replace("&amp;", "&")
                if "://" in part:
                    urls.add(part)
    return sorted(urls)


def download_asset(url: str, assets_dir: Path, max_bytes: int, force: bool) -> dict:
    parsed = urlparse(url)
    rel = unquote(parsed.path).strip("/")
    if not rel:
        rel = f"asset-{hashlib.sha1(url.encode()).hexdigest()[:12]}"
    target = assets_dir / rel
    if target.exists() and not force:
        return {"url": url, "path": str(target.relative_to(assets_dir)), "bytes": target.stat().st_size, "status": "cached"}
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(4):
        try:
            resp = SESSION.get(url, timeout=120, stream=True)
            if resp.status_code >= 500:
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                return {"url": url, "path": None, "bytes": 0, "status": f"http-{resp.status_code}"}
            length = int(resp.headers.get("content-length") or 0)
            if max_bytes and length > max_bytes:
                return {"url": url, "path": None, "bytes": length, "status": "skipped-too-large"}
            digest = hashlib.sha256()
            written = 0
            with target.open("wb") as handle:
                for chunk in resp.iter_content(65536):
                    handle.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
            return {"url": url, "path": str(target.relative_to(assets_dir)), "bytes": written, "sha256": digest.hexdigest(), "status": "ok"}
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return {"url": url, "path": None, "bytes": 0, "status": "failed"}


def export_assets(urls: list[str], out: Path, force: bool, workers: int, max_bytes: int) -> list[dict]:
    assets_dir = out / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(download_asset, u, assets_dir, max_bytes, force): u for u in urls}
        for fut in as_completed(futures):
            results.append(fut.result())
            done += 1
            if done % 100 == 0:
                log(f"  assets {done}/{len(urls)}")
    results.sort(key=lambda r: r["url"])
    (out / "assets.json").write_text(json.dumps(results, indent=2))
    total = sum(r["bytes"] for r in results)
    log(f"  assets {len(results)} files, {total / 1e9:.2f} GB")
    return results


def export_static_files(out: Path) -> None:
    for name in ("robots.txt", "sitemap.xml"):
        try:
            resp = SESSION.get(f"{SITE_ORIGIN}/{name}", timeout=30)
            (out / name).write_bytes(resp.content)
        except Exception as exc:
            log(f"  {name}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--asset-workers", type=int, default=8)
    parser.add_argument("--max-asset-bytes", type=int, default=0)
    parser.add_argument("--no-assets", action="store_true")
    parser.add_argument("--no-crawl", action="store_true")
    parser.add_argument("--crawl-only", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    load_env()
    token = os.environ.get("WEBFLOW_API_KEY")
    site_id = os.environ.get("WEBFLOW_SITE_ID")
    if not token or not site_id:
        log("WEBFLOW_API_KEY and WEBFLOW_SITE_ID are required")
        return 2

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = Path(args.out)
    if args.crawl_only:
        out = base / "latest"
        if not out.exists():
            log("no previous export to resume")
            return 2
    else:
        out = base / stamp
        out.mkdir(parents=True, exist_ok=True)
        latest = base / "latest"
        if latest.is_symlink() or latest.exists():
            latest.unlink()
        latest.symlink_to(out)
    log(f"exporting to {out}")

    manifest: dict = {
        "started_at": stamp,
        "site_origin": SITE_ORIGIN,
        "site_id": site_id,
    }

    if not args.crawl_only:
        log("cms")
        wf = Webflow(token, site_id)
        manifest["cms"] = export_cms(wf, out, args.force)

    urls: list[str] = []
    if not args.no_crawl or args.crawl_only:
        log("sitemap")
        urls = fetch_sitemap_urls()
        (out / "sitemap-urls.json").write_text(json.dumps(urls, indent=2))
        log(f"  {len(urls)} urls")
        log("crawl")
        manifest["crawl"] = crawl(urls, out, args.force, args.workers)
        export_static_files(out)

    if not args.no_assets and not args.no_crawl:
        log("assets")
        asset_urls = collect_asset_urls(out / "html")
        (out / "asset-urls.json").write_text(json.dumps(asset_urls, indent=2))
        log(f"  {len(asset_urls)} unique asset urls")
        manifest["assets"] = export_assets(
            asset_urls, out, args.force, args.asset_workers, args.max_asset_bytes
        )

    manifest["finished_at"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
