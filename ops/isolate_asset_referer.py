#!/usr/bin/env python3
"""Keep the site's own asset requests independent of a foreign referer.

`static.casamigo.net` refuses requests whose `Referer` is another site (403),
while a request without a referer is served. The exported pages therefore load
their own images and scripts only when the browser sends a casamigo.net referer.
Subresource elements get `referrerpolicy="no-referrer"` so the presentation works
from any origin it is reviewed on, while links, forms and analytics keep their
referer.

Dry run by default. --apply rewrites only the tenant's local public/ files.
"""
from __future__ import annotations

import argparse
import json
from html.parser import HTMLParser
from pathlib import Path
import re

TARGETS = {'img', 'script', 'source', 'video', 'audio', 'iframe', 'embed', 'object'}
POLICY = 'referrerpolicy="no-referrer"'
TAG = re.compile(r'<(img|script|source|video|audio|iframe|embed|object)\b([^>]*)>', re.I)


class _Head(HTMLParser):
    """Only pages with a head boundary are rewritten."""

    def __init__(self):
        super().__init__()
        self.has_head = False

    def handle_starttag(self, tag, attrs):
        if tag == 'head':
            self.has_head = True


def _needs_policy(attributes: str) -> bool:
    if 'referrerpolicy' in attributes.lower():
        return False
    # Only elements that fetch something need the policy.
    return bool(re.search(r'\b(src|srcset|data-src|poster|href)\s*=', attributes, re.I))


def rewrite(source: str) -> tuple[str, int]:
    changed = 0

    def replace(match: re.Match) -> str:
        nonlocal changed
        tag, attributes = match.group(1), match.group(2)
        if not _needs_policy(attributes):
            return match.group(0)
        changed += 1
        return f'<{tag}{attributes} {POLICY}>'

    return TAG.sub(replace, source), changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = args.public.resolve()
    files = changed = 0
    for page in sorted(root.rglob('*.html')):
        if page.is_symlink():
            raise ValueError(f'Symlink refused: {page.relative_to(root)}')
        source = page.read_text(encoding='utf-8')
        head = _Head()
        head.feed(source)
        if not head.has_head:
            continue
        updated, count = rewrite(source)
        if not count:
            continue
        files += 1
        changed += count
        if args.apply and updated != source:
            page.write_text(updated, encoding='utf-8')
    report = {'scope': 'local source only', 'applied': args.apply,
              'files': files, 'elements': changed, 'deployed': False}
    args.report.write_text(json.dumps(report, indent=2) + '\n')
    print(f'files={files} elements={changed} applied={args.apply}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
