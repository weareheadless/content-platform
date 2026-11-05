#!/usr/bin/env python3
"""Give the property cards responsive image variants.

The cards show their photo at 303 px on a 1440 px screen (184–430 px across the
breakpoints), but every card points at the source's full-size file, which is up
to 1600 px wide. A 24-card first screen therefore pulls megabytes of pixels the
layout throws away.

For each card image this writes 400 w and 800 w webp variants from the same
mirrored original, uploads them to the CDN bucket and adds `srcset`/`sizes` to
the tag. The original stays the largest candidate, so nothing is upscaled and a
device that needs the full file still gets it.

Dry run by default; `--apply` writes files, uploads and edits the pages.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote

from PIL import Image

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
PAGES = (PUBLIC / 'properties/index.html', PUBLIC / 'es/properties/index.html')
MIRROR = Path('/mnt/storage/reai_assets/casamigo/webflow')
CDN = 'https://cdn.casamigo.net/assets/casamigo/webflow/'
BUCKET = 'casamigo-cdn'
WRANGLER = '/var/tmp/casa-dev/node_modules/wrangler/bin/wrangler.js'
WIDTHS = (400, 800)
QUALITY = 78
# Measured card image widths: 356 px at 390, 430 at 480, 336 at 768, 365 at
# 834, 184 at 1024, 257 at 1280, 303 at 1440. Each value rounds up so the
# browser never under-asks.
SIZES = '(max-width: 479px) 92vw, (max-width: 767px) 90vw, (max-width: 991px) 44vw, (max-width: 1279px) 19vw, 22vw'
TAG = re.compile(r'<img\b[^>]*class="reveal-image"[^>]*>')


def card_sources() -> list[str]:
    seen: list[str] = []
    for page in PAGES:
        for match in TAG.finditer(page.read_text(errors='replace')):
            src = re.search(r'src="([^"]+)"', match.group(0))
            if src and src.group(1).startswith(CDN) and src.group(1) not in seen:
                seen.append(src.group(1))
    return seen


def mirror_path(url: str) -> Path:
    relative = unquote(url[len(CDN):].split('?')[0])
    if not relative or '..' in relative:
        raise SystemExit(f'Refusing an image path outside the mirror: {url}')
    return MIRROR / relative


def variant_url(url: str, width: int) -> str:
    stem, _, _ = url[len(CDN):].rpartition('.')
    return f'{CDN}{stem}-{width}w.webp'


def remote_ok(url: str) -> bool:
    request = urllib.request.Request(url, method='HEAD')
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200 and response.headers.get('content-type', '').startswith('image/')
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return False


def upload(url: str, path: Path) -> None:
    key = url[len(CDN):]
    result = subprocess.run(
        ['node', WRANGLER, 'r2', 'object', 'put', f'{BUCKET}/assets/casamigo/webflow/{key}',
         '--file', str(path), '--content-type', 'image/webp',
         '--cache-control', 'public, max-age=31536000, immutable', '--remote'],
        capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f'Upload failed for {key}: {(result.stderr or result.stdout)[-300:]}')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int, default=0, help='Only handle the first N images')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()

    sources = card_sources()
    if args.limit:
        sources = sources[:args.limit]
    counts = {'images': 0, 'skippedSmall': 0, 'variants': 0, 'created': 0, 'uploaded': 0, 'alreadyRemote': 0}
    plan: dict[str, tuple[int, list[tuple[int, str]]]] = {}

    for url in sources:
        path = mirror_path(url)
        if not path.is_file():
            raise SystemExit(f'Card image is missing from the mirror: {url}')
        with Image.open(path) as image:
            natural_width, natural_height = image.size
            targets = [width for width in WIDTHS if width < natural_width]
            if not targets:
                counts['skippedSmall'] += 1
                continue
            counts['images'] += 1
            entries: list[tuple[int, str]] = []
            for width in targets:
                height = max(1, round(natural_height * width / natural_width))
                variant = path.with_name(f'{path.stem}-{width}w.webp')
                if not variant.is_file():
                    counts['created'] += 1
                    if args.apply:
                        image.resize((width, height), Image.LANCZOS).save(
                            variant, 'webp', quality=QUALITY, method=6)
                if args.apply and not remote_ok(variant_url(url, width)):
                    upload(variant_url(url, width), variant)
                    counts['uploaded'] += 1
                entries.append((width, variant_url(url, width)))
            counts['variants'] += len(entries)
            plan[url] = (natural_width, entries)

    counts['pages'] = 0
    if args.apply:
        for page in PAGES:
            html = page.read_text(errors='replace')

            def rewrite(match: re.Match) -> str:
                tag = match.group(0)
                if 'srcset=' in tag:
                    return tag
                src = re.search(r'src="([^"]+)"', tag)
                entry = plan.get(src.group(1)) if src else None
                if not entry:
                    return tag
                natural_width, variants = entry
                candidates = ', '.join(f'{url} {width}w' for width, url in variants)
                candidates += f', {src.group(1)} {natural_width}w'
                extra = f' srcset="{candidates}" sizes="{SIZES}"'
                return tag[:-1].rstrip('/').rstrip() + extra + (' />' if tag.endswith('/>') else '>')

            updated = TAG.sub(rewrite, html)
            if updated != html:
                counts['pages'] += 1
                page.write_text(updated)

    args.output.write_text(json.dumps({**counts, 'applied': args.apply}, indent=2) + '\n')
    print(json.dumps({**counts, 'applied': args.apply}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
