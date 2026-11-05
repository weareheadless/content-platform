#!/usr/bin/env python3
"""Wire the paged renderer into the two properties pages.

The grid ships every published card so the document stays complete for search
engines and for readers without JavaScript; this adds the stylesheet rule and
the script that render it a page at a time. Idempotent: running it twice leaves
one copy of each.

Dry run by default; `--apply` edits the committed pages.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
PAGES = (PUBLIC / 'properties/index.html', PUBLIC / 'es/properties/index.html')
SCRIPT_TAG = '<script src="/assets/casamigo/properties-grid.js" defer></script>'
STYLE = (
    '<style>'
    '[data-grid-page-hidden]{display:none!important}'
    '.properties-grid-sentinel{height:1px}'
    '</style>'
)


def wire(html: str) -> tuple[str, dict]:
    counts = {'style': 0, 'script': 0}
    if 'data-grid-page-hidden' not in html:
        if '</head>' not in html:
            raise SystemExit('Page has no head boundary')
        html = html.replace('</head>', STYLE + '</head>', 1)
        counts['style'] = 1
    if SCRIPT_TAG not in html:
        if '</body>' not in html:
            raise SystemExit('Page has no body boundary')
        html = html.replace('</body>', SCRIPT_TAG + '\n</body>', 1)
        counts['script'] = 1
    return html, counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = {'applied': args.apply, 'pages': {}}
    for page in PAGES:
        html, counts = wire(page.read_text())
        report['pages'][str(page)] = counts
        if args.apply:
            page.write_text(html)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
