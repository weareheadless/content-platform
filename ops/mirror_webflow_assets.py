#!/usr/bin/env python3
"""Serve the exported Webflow assets from the site's own data host.

Cancelling Webflow removes ``cdn.prod.website-files.com``, which currently
serves almost every image, font and script in the exported pages. This mirrors
the exported bytes to the tenant's static host and rewrites the references, so
the presentation no longer depends on Webflow's CDN.

The mirror preserves the original path shape, which keeps the rewrite a pure
prefix change. ``--check`` reports what would change without writing.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
from urllib.parse import unquote, urlsplit

EXPORT = Path('/mnt/storage/casamigo-export/latest')
MIRROR_ROOT = Path('/mnt/storage/reai_assets/casamigo/webflow')
PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
MIRROR_URL = 'https://static.casamigo.net/assets/casamigo/webflow'
WEBFLOW_HOST = 'https://cdn.prod.website-files.com'
RUNTIME = {
    'https://d3e54v103j8qbb.cloudfront.net/js/jquery-3.5.1.min.dc5e7f18c8.js':
        f'{MIRROR_URL}/runtime/jquery-3.5.1.min.js',
}
ASSET_URL = re.compile(r'https://cdn\.prod\.website-files\.com(/[^\s"\'<>),&]+)?')
TEXT_SUFFIXES = {'.html', '.css', '.js', '.xml'}


def mirrored_path(rest: str) -> str:
    """Map a Webflow asset URL path to its mirror path (decoding %2F)."""
    path = unquote(rest.split('?', 1)[0]).lstrip('/')
    return path


def rewrite(text: str, present: set[str]) -> tuple[str, int, set[str]]:
    changed = 0
    missing: set[str] = set()

    def replace(match: re.Match) -> str:
        nonlocal changed
        rest = match.group(1)
        if not rest:
            changed += 1
            return MIRROR_URL
        path = mirrored_path(rest)
        if path not in present:
            missing.add(path)
            return match.group(0)
        changed += 1
        return f'{MIRROR_URL}/{path}'

    updated = ASSET_URL.sub(replace, text)
    for original, replacement in RUNTIME.items():
        if original in updated:
            updated = updated.replace(original, replacement)
            changed += 1
    return updated, changed, missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--export', type=Path, default=EXPORT)
    parser.add_argument('--public', type=Path, default=PUBLIC)
    parser.add_argument('--mirror', type=Path, default=MIRROR_ROOT)
    args = parser.parse_args()

    assets = [item for item in json.loads((args.export / 'assets.json').read_text(encoding='utf-8'))
              if item.get('status') == 'ok']
    present = {item['path'] for item in assets}
    # The mirror may also hold files the export could not download (Webflow's
    # own CMS placeholder, for example); what exists on disk is what is served.
    if args.mirror.is_dir():
        present |= {path.relative_to(args.mirror).as_posix()
                    for path in args.mirror.rglob('*') if path.is_file()}
    copied = 0
    if args.apply:
        for item in assets:
            source = args.export / 'assets' / item['path']
            target = args.mirror / item['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.stat().st_size == source.stat().st_size:
                continue
            shutil.copyfile(source, target)
            copied += 1

    files = changed = 0
    unresolved: dict[str, list[str]] = {}
    for page in sorted(args.public.rglob('*')):
        if not page.is_file() or page.suffix not in TEXT_SUFFIXES:
            continue
        text = page.read_text(encoding='utf-8')
        updated, count, missing = rewrite(text, present)
        if missing:
            unresolved[str(page.relative_to(args.public))] = sorted(missing)[:5]
        if not count:
            continue
        files += 1
        changed += count
        if args.apply and updated != text:
            page.write_text(updated, encoding='utf-8')

    print(f'assets={len(assets)} copied={copied} files={files} references={changed}')
    if unresolved:
        print(f'unresolved in {len(unresolved)} files, for example:')
        for name, paths in list(unresolved.items())[:5]:
            print(' ', name, paths)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
