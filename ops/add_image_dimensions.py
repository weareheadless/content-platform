#!/usr/bin/env python3
"""Give every mirrored image its intrinsic size so the page cannot reflow.

The export's `<img>` tags carry no `width`/`height`, so each of the 15,643
mirrored images reflows the grid as it decodes — the "not fluid" scroll on the
properties and city pages. The dimensions are read from the local mirror (the
same bytes the CDN serves), never guessed.

Dry run by default; `--apply` edits the committed presentation in place.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote

from PIL import Image

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
MIRROR = Path('/mnt/storage/reai_assets/casamigo/webflow')
CDN = 'https://cdn.casamigo.net/assets/casamigo/webflow/'
TAG = re.compile(r'<img\b[^>]*>', re.IGNORECASE)


def mirror_path(url: str) -> Path | None:
    if not url.startswith(CDN):
        return None
    relative = unquote(url[len(CDN):].split('?')[0])
    if not relative or '..' in relative:
        return None
    return MIRROR / relative


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    sizes: dict[str, tuple[int, int] | None] = {}
    counts = {'pages': 0, 'changed': 0, 'images': 0, 'sized': 0, 'unknown': 0, 'already': 0}

    def dimensions(url: str) -> tuple[int, int] | None:
        if url in sizes:
            return sizes[url]
        path = mirror_path(url)
        value = None
        if path and path.is_file():
            try:
                with Image.open(path) as image:
                    value = image.size
            except Exception:
                value = None
        sizes[url] = value
        return value

    for page in sorted(PUBLIC.rglob('*.html')):
        text = page.read_text(errors='replace')
        if 'cdn.casamigo.net' not in text:
            continue
        counts['pages'] += 1
        changed = False

        def fix(match: re.Match) -> str:
            nonlocal changed
            tag = match.group(0)
            src = re.search(r'src="([^"]+)"', tag)
            if not src or not src.group(1).startswith(CDN):
                return tag
            counts['images'] += 1
            declared = {name: int(value) for name, value in
                        re.findall(r'\b(width|height)="(\d+)"', tag) if int(value) > 0}
            if 'width' in declared and 'height' in declared:
                counts['already'] += 1
                return tag
            size = dimensions(src.group(1))
            if not size:
                counts['unknown'] += 1
                return tag
            natural_width, natural_height = size
            # Keep a dimension the source already declares and complete it from
            # the image's own ratio. Replacing a declared width with the file's
            # full width would stretch the image; adding the natural height
            # alone would distort it.
            if 'width' in declared:
                width = declared['width']
                height = max(1, round(width * natural_height / natural_width))
                extra = f' height="{height}"'
            elif 'height' in declared:
                height = declared['height']
                width = max(1, round(height * natural_width / natural_height))
                extra = f' width="{width}"'
            else:
                width, height = natural_width, natural_height
                extra = f' width="{width}" height="{height}"'
            if 'decoding=' not in tag:
                extra += ' decoding="async"'
            updated = tag[:-1].rstrip('/').rstrip() + extra + (' />' if tag.endswith('/>') else '>')
            counts['sized'] += 1
            changed = True
            return updated

        updated = TAG.sub(fix, text)
        if changed:
            counts['changed'] += 1
            if args.apply:
                page.write_text(updated)
    result = {**counts, 'uniqueImages': len(sizes), 'applied': args.apply}
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
