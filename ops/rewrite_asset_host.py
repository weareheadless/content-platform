#!/usr/bin/env python3
"""Point the site's file references at the Cloudflare CDN host.

Only URLs that were actually copied into the CDN bucket are rewritten, so a
dynamic dataset, an API route or a file that stayed on the VPS keeps its
original host. Paths never change.

Dry run by default; `--apply` rewrites the committed presentation in place.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
MANIFEST = Path('/tmp/opencode/upload-manifest.json')
SOURCE_HOST = 'https://static.casamigo.net'
CDN_HOST = 'https://cdn.casamigo.net'


def uploaded_keys() -> set[str]:
    return {row['key'] for row in json.loads(MANIFEST.read_text())}


def rewrite(text: str, keys: set[str], counts: dict) -> str:
    pattern = re.compile(re.escape(SOURCE_HOST) + r'/([A-Za-z0-9._~%!$\'()*+,;=:@/-]+)')

    def replace(match: re.Match) -> str:
        key = match.group(1).rstrip(';,.').split('?')[0]
        if key in keys:
            counts['rewritten'] += 1
            return f'{CDN_HOST}/{key}'
        counts['kept'] += 1
        return match.group(0)

    return pattern.sub(replace, text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    keys = uploaded_keys()
    counts = {'files': 0, 'changed': 0, 'rewritten': 0, 'kept': 0}
    changed = []
    for path in sorted(PUBLIC.rglob('*')):
        if not path.is_file() or path.suffix not in {'.html', '.css', '.js', '.json'}:
            continue
        text = path.read_text(errors='replace')
        if SOURCE_HOST not in text:
            continue
        counts['files'] += 1
        updated = rewrite(text, keys, counts)
        if updated != text:
            counts['changed'] += 1
            changed.append(str(path.relative_to(PUBLIC)))
            if args.apply:
                path.write_text(updated)
    result = {**counts, 'changedSample': changed[:5], 'applied': args.apply}
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
