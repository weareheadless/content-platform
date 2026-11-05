#!/usr/bin/env python3
"""Complete the properties grid with every listing the source publishes.

The migration captured only Webflow's first CMS page (100 cards), while the
source list paginates at 100: 361 English and 284 Spanish listings. Finsweet's
infinite loader then re-fetched `?page=2` from the static host, which answers
with page 1 again, so the grid repeated the first cards instead of adding the
rest.

This script copies the exact card markup for every page from the still-live
source, points its assets at the CDN, localises the Spanish card links and
splices the complete list into the committed page. Presentation stays the
source's own markup: no card is re-rendered or restyled here.

Dry run by default; `--apply` rewrites the two properties pages in place.
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
SOURCE = 'https://casamigov2.webflow.io'
SOURCE_HOST = 'https://cdn.prod.website-files.com/'
CDN_HOST = 'https://cdn.casamigo.net/assets/casamigo/webflow/'
LIST_CLASS = 'collection-list-11'
USER_AGENT = 'casamigo-catalogue/1.0'
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}

TARGETS = {
    'en': {'page': '/properties', 'file': PUBLIC / 'properties/index.html', 'prefix': ''},
    'es': {'page': '/es/properties', 'file': PUBLIC / 'es/properties/index.html', 'prefix': '/es'},
}


def fetch(url: str) -> str:
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=90) as response:
        if response.status != 200:
            raise SystemExit(f'{url} answered {response.status}')
        return response.read().decode('utf-8', 'replace')


class ElementScanner(HTMLParser):
    """Offsets of the first element matching a predicate.

    A tag-depth count over raw text breaks on markup inside `<script>` or
    `<style>`, which is exactly what the card embeds contain. HTMLParser keeps
    those as data, so the element stack stays true to the document.
    """

    def __init__(self, text: str, match) -> None:
        super().__init__(convert_charrefs=False)
        self.text = text
        self.match = match
        self.lines = [0]
        for index, character in enumerate(text):
            if character == '\n':
                self.lines.append(index + 1)
        self.stack: list[str] = []
        self.depth: int | None = None
        self.inner: tuple[int, int] | None = None
        self.outer: tuple[int, int] | None = None
        self.opened: int | None = None

    def position(self) -> int:
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in VOID:
            return
        if self.depth is None and tag == 'div' and self.match(dict(attrs)):
            self.depth = len(self.stack)
            opened = self.position()
            start = opened + len(self.get_starttag_text() or '')
            self.inner = (start, start)
            self.opened = opened
        self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        return

    def handle_endtag(self, tag: str) -> None:
        if not self.stack:
            return
        # Tolerate stray end tags rather than mis-pairing the whole document.
        if self.stack[-1] != tag:
            if tag not in self.stack:
                return
            while self.stack and self.stack[-1] != tag:
                self.stack.pop()
        self.stack.pop()
        if self.depth is not None and self.inner and len(self.stack) == self.depth:
            self.inner = (self.inner[0], self.position())
            self.outer = (self.opened or 0, self.position() + len(tag) + 3)
            self.depth = -1


def scan(html: str, match) -> tuple[int, int, int, int]:
    scanner = ElementScanner(html, match)
    scanner.feed(html)
    scanner.close()
    if not scanner.inner or not scanner.outer or scanner.depth != -1 or scanner.inner[1] <= scanner.inner[0]:
        raise SystemExit('The requested element is missing or incomplete')
    return scanner.outer[0], scanner.outer[1], scanner.inner[0], scanner.inner[1]


def list_bounds(html: str) -> tuple[int, int]:
    _, _, start, end = scan(html, lambda attrs: (
        LIST_CLASS in (attrs.get('class') or '').split() and attrs.get('fs-list-element') == 'list'))
    return start, end


def pagination_bounds(html: str) -> tuple[int, int] | None:
    try:
        start, end, _, _ = scan(html, lambda attrs: 'w-pagination-wrapper' in (attrs.get('class') or '').split())
    except SystemExit:
        return None
    return start, end


def card_count(fragment: str) -> int:
    return len(re.findall(r'class="[^"]*cms_list-item[^"]*"', fragment))


def rewrite(fragment: str, prefix: str) -> tuple[str, dict]:
    counts = {'assets': fragment.count(SOURCE_HOST), 'links': 0}
    fragment = fragment.replace(SOURCE_HOST, CDN_HOST)
    if prefix:
        # The source serves Spanish cards with English detail links; the
        # migrated Spanish page keeps its own localised routes.
        fragment, counts['links'] = re.subn(r'href="/(property|collections|cities|blog)/', rf'href="{prefix}/\1/', fragment)
    return fragment, counts


def harvest(page_path: str, prefix: str) -> tuple[str, dict]:
    fragments: list[str] = []
    pages = 0
    while True:
        pages += 1
        url = f'{SOURCE}{page_path}' + (f'?bfa4e0c0_page={pages}' if pages > 1 else '')
        html = fetch(url)
        start, end = list_bounds(html)
        fragment = html[start:end]
        count = card_count(fragment)
        if count == 0:
            raise SystemExit(f'{url} returned no cards')
        fragments.append(fragment)
        if count < 100:
            break
        if pages > 20:
            raise SystemExit('Source pagination did not terminate')
    combined = ''.join(fragments)
    combined, counts = rewrite(combined, prefix)
    return combined, {'pages': pages, 'cards': card_count(combined), **counts}


def strip_network_pagination(html: str) -> tuple[str, dict]:
    """Remove the loader that re-fetches a page the static host cannot paginate."""
    counts = {'loadAttribute': 0, 'paginationWrapper': 0}
    updated, n = re.subn(r'\s+fs-list-load="infinite"', '', html)
    counts['loadAttribute'] = n
    bounds = pagination_bounds(updated)
    if bounds:
        updated = updated[:bounds[0]] + updated[bounds[1]:]
        counts['paginationWrapper'] = 1
    return updated, counts


def balanced(html: str) -> bool:
    """Div nesting only: the export relies on the browser closing inline tags."""
    class Balance(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.depth = 0
            self.ok = True

        def handle_starttag(self, tag, attrs):
            if tag == 'div':
                self.depth += 1

        def handle_endtag(self, tag):
            if tag != 'div':
                return
            self.depth -= 1
            if self.depth < 0:
                self.ok = False

    parser = Balance()
    parser.feed(html)
    parser.close()
    return parser.ok and parser.depth == 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report: dict = {'applied': args.apply, 'locales': {}}

    for locale, target in TARGETS.items():
        page_file: Path = target['file']
        html = page_file.read_text()
        if not balanced(html):
            raise SystemExit(f'{page_file} is not balanced before the splice; refusing to edit it')
        fragment, stats = harvest(target['page'], target['prefix'])
        existing = card_count(html)
        start, end = list_bounds(html)
        updated = html[:start] + fragment + html[end:]
        updated, strip = strip_network_pagination(updated)
        if not balanced(updated):
            raise SystemExit(f'{page_file} would not be balanced after the splice; refusing to write it')
        report['locales'][locale] = {**stats, 'existingCards': existing, 'file': str(page_file), **strip}
        if args.apply:
            page_file.write_text(updated)

    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
