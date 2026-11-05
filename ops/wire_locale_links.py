#!/usr/bin/env python3
"""Load the Spanish link keeper on every page.

The script decides for itself whether it applies (it only acts when the document
language is Spanish), so it ships on every page rather than a subset that would
have to be maintained.

Idempotent. Dry run by default; `--apply` edits the committed pages.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
TAG = '<script src="/assets/casamigo/locale-links.js" defer></script>'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    counts = {'pages': 0, 'added': 0, 'skipped': 0}
    for page in sorted(PUBLIC.rglob('*.html')):
        text = page.read_text(errors='replace')
        if not text.rstrip().endswith('</html>'):
            continue
        counts['pages'] += 1
        if TAG in text:
            counts['skipped'] += 1
            continue
        if '</body>' not in text:
            raise SystemExit(f'Page has no body boundary: {page}')
        counts['added'] += 1
        if args.apply:
            page.write_text(text.replace('</body>', TAG + '\n</body>', 1))
    args.output.write_text(json.dumps({**counts, 'applied': args.apply}, indent=2) + '\n')
    print(json.dumps({**counts, 'applied': args.apply}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
