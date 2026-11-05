#!/usr/bin/env python3
"""Keep Spanish pages pointing at Spanish routes.

The export localised the Spanish property pages' own links, but cards and
navigation copied from the English presentation kept `/property/...` and
`/properties`. A reader on a Spanish page who opened a listing landed on the
English document.

This rewrites those internal links on every page under `/es/` to their Spanish
route. A listing with no Spanish page keeps its English link — the source did
the same rather than showing a dead card — and the run reports how many those
are. The language switcher (`href="/"`) and anything already under `/es/` are
left alone.

Dry run by default; `--apply` rewrites the committed pages in place.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
ES = PUBLIC / 'es'
# `/blog` is served by Payload from the request locale, so its links are
# deliberately not rewritten here.
PATTERN = re.compile(r'href="(/(?:property/[^"]*|properties|about-us|weekly-brief))"')


def target_exists(url: str) -> bool:
    path = PUBLIC / 'es' / url.lstrip('/')
    return (path / 'index.html').is_file() or path.is_dir() or path.with_suffix('.html').is_file()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    counts = {'pages': 0, 'rewritten': 0, 'keptEnglish': 0}
    untranslated: set[str] = set()

    for page in sorted(ES.rglob('*.html')):
        text = page.read_text(errors='replace')
        if not PATTERN.search(text):
            continue

        def replace(match: re.Match) -> str:
            url = match.group(1)
            if not target_exists(url):
                counts['keptEnglish'] += 1
                untranslated.add(url)
                return match.group(0)
            counts['rewritten'] += 1
            return f'href="/es{url}"'

        updated = PATTERN.sub(replace, text)
        if updated != text:
            counts['pages'] += 1
            if args.apply:
                page.write_text(updated)

    if untranslated:
        counts['untranslatedSample'] = sorted(untranslated)[:5]

    args.output.write_text(json.dumps({**counts, 'applied': args.apply}, indent=2) + '\n')
    print(json.dumps({**counts, 'applied': args.apply}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
