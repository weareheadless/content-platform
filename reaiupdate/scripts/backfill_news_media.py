#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Backfill images + document links for news posts created 2026-07-24..2026-07-30
whose media uploads failed with "Permission denied" on /var/www/reai_assets/news.

- Re-downloads the source images/PDFs from Google Drive for the affected devs
- Re-uploads them to nginx (requires the news dir to be writable by this user)
- Patches the existing Qdrant development_events points in place (no duplicates)

Usage:
    python scripts/backfill_news_media.py            # dry run (plans only)
    python scripts/backfill_news_media.py --apply    # upload + patch Qdrant
"""
import argparse
import logging
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/REAIupdate")

from dotenv import load_dotenv

load_dotenv()

from qdrant_client import QdrantClient, models  # noqa: E402

from lib.news_store import EVENTS_COLLECTION  # noqa: E402
from pipeline.news_processor import (  # noqa: E402
    authenticate_gdrive,
    download_gdrive_file,
    list_recent_files,
    save_image_to_nginx,
    save_pdf_to_nginx,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("backfill")

# (development, window_start, window_end) — window = when the affected post was created
AFFECTED = [
    ("Tree60", "2026-07-24", "2026-07-26"),
    ("The Curve", "2026-07-26", "2026-07-28"),
    ("Selva Escondida II", "2026-07-28", "2026-07-31"),
    ("Akua Signature", "2026-07-28", "2026-07-30"),
    ("Rio Tulum", "2026-07-28", "2026-07-30"),
]
MAX_IMAGES = 15
MAX_PDFS = 3


def _parse_ts(value):
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def load_event_records(qc, attempts=3):
    """Return list of (point_id, payload) from development_events, with retries."""
    for i in range(attempts):
        try:
            records, _ = qc.scroll(
                collection_name=EVENTS_COLLECTION,
                limit=3000,
                with_payload=True,
            )
            return [(str(r.id), r.payload or {}) for r in records]
        except Exception as e:
            log.warning(f"load_event_records attempt {i + 1}/{attempts} failed: {e}")
            time.sleep(5)
    return []


def find_posts(records, dev, start, end):
    s = datetime.fromisoformat(start + "T00:00:00+00:00")
    e = datetime.fromisoformat(end + "T23:59:59+00:00")
    ndev = dev.lower().strip()
    out = []
    for pid, payload in records:
        stored = (payload.get("development_name") or "").lower().strip()
        if not (ndev in stored or stored in ndev):
            continue
        ts = _parse_ts(payload.get("timestamp"))
        if ts and s <= ts <= e:
            out.append((pid, payload))
    return out


def has_media(payload):
    html = payload.get("html_body") or ""
    return bool(payload.get("main_image") or payload.get("gallery") or "<img" in html)


def build_slider(urls, alt):
    slides = "".join(
        '<div style="flex: 0 0 92%; margin-right: 12px; scroll-snap-align: center;">'
        f'<img src="{u}" alt="{alt}" style="width: 100%; height: 320px; object-fit: cover; '
        'border-radius: 8px; background: #f0f0f0;" loading="lazy" /></div>'
        for u in urls
    )
    return (
        '<div style="position: relative; margin-bottom: 20px;">'
        '<div class="reai-slider" style="display: flex; flex-wrap: nowrap; overflow-x: auto; '
        'scroll-snap-type: x mandatory; padding-bottom: 10px; scrollbar-width: none; '
        '-ms-overflow-style: none; -webkit-overflow-scrolling: touch; scroll-behavior: smooth;">'
        f"{slides}</div></div>"
    )


def patch_html_body(html, urls, alt, pdf_url):
    html = html or ""
    if urls and "<img" not in html:
        slider = build_slider(urls, alt)
        # Replace the empty slider container the processor left behind, else append.
        pattern = re.compile(
            r'<div style="position: relative; margin-bottom: 20px;">\s*'
            r'<div class="reai-slider"[^>]*>\s*</div>\s*</div>'
        )
        if pattern.search(html):
            html = pattern.sub(slider, html, count=1)
        else:
            html = html + slider
    if pdf_url and ".pdf" not in html.lower() and "View Document" not in html:
        html += (
            '<div style="margin-top: 16px;">'
            f'<a href="{pdf_url}" target="_blank" rel="noopener" '
            'style="display: inline-block; background: #f7f9fa; color: #536471; '
            'padding: 10px 18px; border-radius: 8px; text-decoration: none; '
            'font-weight: 600; font-size: 14px; border: 1px solid #e1e8ed;">'
            "📄 View Document</a></div>"
        )
    return html


def get_drive_id(qc, dev):
    """Targeted lookup of the dev's Google Drive folder id (no full-collection scroll)."""
    col = os.getenv("QDRANT_DEV_COLLECTION", "seo_optimized_listings")
    try:
        res, _ = qc.scroll(
            collection_name=col,
            scroll_filter=models.Filter(
                must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev))]
            ),
            limit=1,
            with_payload=True,
        )
        if res:
            drive_url = (res[0].payload or {}).get("drive_url") or ""
            m = re.search(r"/folders/([^/?]+)", drive_url)
            if m:
                return m.group(1)
    except Exception as e:
        log.warning(f"[{dev}] drive folder lookup failed: {e}")
    return None


def main():
    ap = argparse.ArgumentParser(description="Backfill news media for broken-window posts")
    ap.add_argument("--apply", action="store_true", help="Actually upload + patch Qdrant (default: dry run)")
    args = ap.parse_args()

    qc = QdrantClient(
        url=os.getenv("QDRANT_URL"),
        api_key=os.getenv("QDRANT_API_KEY"),
        timeout=120,
    )
    records = load_event_records(qc)
    gdrive = authenticate_gdrive()

    if args.apply:
        from pipeline.news_processor import IMAGE_STORAGE_PATH

        if not os.access(IMAGE_STORAGE_PATH, os.W_OK):
            log.error(
                f"Storage dir not writable by this user: {IMAGE_STORAGE_PATH}. "
                "Run: sudo chmod 775 /mnt/storage/reai_assets/news  (then re-run)"
            )
            sys.exit(1)

    tmp = Path(tempfile.mkdtemp(prefix="news_backfill_"))
    total_patched = 0

    for dev, start, end in AFFECTED:
        posts = find_posts(records, dev, start, end)
        if not posts:
            log.info(f"[{dev}] no affected posts in {start}..{end}")
            continue

        drive_id = get_drive_id(qc, dev)
        if not drive_id:
            log.warning(f"[{dev}] no Drive folder found in Qdrant metadata — skipping")
            continue

        pad_s = datetime.fromisoformat(start + "T00:00:00+00:00") - timedelta(days=1)
        pad_e = datetime.fromisoformat(end + "T23:59:59+00:00") + timedelta(days=1)
        imgs, pdfs = [], []
        try:
            files = list_recent_files(gdrive, drive_id, ignore_date=True)
            for f in files:
                mt = _parse_ts(f.get("modifiedTime"))
                if mt and pad_s <= mt <= pad_e:
                    if "image" in f.get("mimeType", ""):
                        imgs.append(f)
                    elif "pdf" in f.get("mimeType", ""):
                        pdfs.append(f)
        except Exception as e:
            log.warning(f"[{dev}] failed to list Drive files: {e}")

        log.info(f"[{dev}] {len(posts)} post(s) | {len(imgs)} images, {len(pdfs)} pdfs in window")

        for pid, payload in posts:
            if has_media(payload):
                log.info(f"[{dev}] post already has media — skipping ({payload.get('short_title', '')[:50]})")
                continue
            if not args.apply:
                log.info(f"  [DRY] would patch: {str(payload.get('timestamp', ''))[:10]} {payload.get('short_title', '')[:60]}")
                continue

            urls = []
            for f_meta in imgs[:MAX_IMAGES]:
                path = download_gdrive_file(gdrive, f_meta["id"], f_meta["name"], tmp)
                if path:
                    url = save_image_to_nginx(path)
                    if url:
                        urls.append(url)
                    else:
                        log.warning(f"[{dev}] image upload failed for {f_meta['name']}")

            pdf_url = ""
            for f_meta in pdfs[:MAX_PDFS]:
                path = download_gdrive_file(gdrive, f_meta["id"], f_meta["name"], tmp)
                if path:
                    url = save_pdf_to_nginx(path)
                    if url:
                        pdf_url = url
                        break

            alt = (payload.get("image_alt") or "").strip() or f"{dev} update"
            new_html = patch_html_body(payload.get("html_body", ""), urls, alt, pdf_url)

            new_payload = dict(payload)
            new_payload["html_body"] = new_html
            new_payload["main_image"] = urls[0] if urls else (payload.get("main_image") or "")
            new_payload["gallery"] = [{"url": u, "alt": alt} for u in urls] if urls else (payload.get("gallery") or [])
            new_payload["image_alt"] = alt
            if pdf_url:
                new_payload["pdf_url"] = pdf_url

            qc.upsert(
                collection_name=EVENTS_COLLECTION,
                points=[
                    models.PointStruct(
                        id=pid,
                        vector={"default": [0.0] * 1024},
                        payload=new_payload,
                    )
                ],
            )
            total_patched += 1
            log.info(f"  [APPLIED] patched: {str(new_payload.get('timestamp', ''))[:10]} "
                     f"{new_payload.get('short_title', '')[:60]} | {len(urls)} imgs, pdf={bool(pdf_url)}")

    log.info(f"Done. Patched {total_patched} post(s).")


if __name__ == "__main__":
    main()
