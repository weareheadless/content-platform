#!/usr/bin/env python3
"""Move the exported article URLs from /post/<slug> to the Payload /blog route.

Local source only: deletes the /post and /es/post pages, rewrites internal links
to /blog/<slug>, and updates sitemap entries. Publication must already be live.
"""
import argparse
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

SITEMAP = 'http://www.sitemaps.org/schemas/sitemap/0.9'
XHTML = 'http://www.w3.org/1999/xhtml'
LINK = re.compile(r'href="(/(?:es/)?post/[^"#?]+)"')


def move(public: Path, apply: bool) -> dict:
    pages = sorted(public.glob('post/*/index.html')) + sorted(public.glob('es/post/*/index.html'))
    slugs = {page.parent.name for page in pages}
    rewritten = 0
    for page in public.rglob('*.html'):
        source = page.read_text(encoding='utf-8')
        updated = LINK.sub(lambda m: 'href="' + m.group(1).replace('/es/post/', '/blog/').replace('/post/', '/blog/'), source)
        if updated != source:
            rewritten += 1
            if apply:
                page.write_text(updated, encoding='utf-8')
    sitemap_path = public / 'sitemap.xml'
    root = ET.fromstring(sitemap_path.read_text())
    removed = 0
    for entry in list(root):
        loc = entry.find(f'{{{SITEMAP}}}loc')
        if loc is not None and re.search(r'/(?:es/)?post/[^/]+/?$', loc.text or ''):
            root.remove(entry)
            removed += 1
            continue
        for link in list(entry.findall(f'{{{XHTML}}}link')):
            if re.search(r'/(?:es/)?post/[^/]+/?$', link.get('href', '')):
                entry.remove(link)
    # Publish the replacement article URLs: one canonical /blog entry per slug
    # with the Spanish locale declared as an alternate of the same route.
    existing = {(entry.find(f'{{{SITEMAP}}}loc').text or '').rstrip('/')
                for entry in root if entry.find(f'{{{SITEMAP}}}loc') is not None}
    added = 0
    for slug in sorted(slugs):
        base = f'https://www.casamigo.net/blog/{slug}'
        if base in existing:
            continue
        entry = ET.SubElement(root, f'{{{SITEMAP}}}url')
        ET.SubElement(entry, f'{{{SITEMAP}}}loc').text = base
        for language, href in (('es', base + '?locale=es'), ('x-default', base)):
            link = ET.SubElement(entry, f'{{{XHTML}}}link')
            link.set('rel', 'alternate')
            link.set('hreflang', language)
            link.set('href', href)
        added += 1
    if apply:
        ET.register_namespace('', SITEMAP)
        ET.register_namespace('xhtml', XHTML)
        sitemap_path.write_text(ET.tostring(root, encoding='unicode') + '\n')
        for page in pages:
            page.unlink()
        for directory in {page.parent for page in pages}:
            if not any(directory.iterdir()):
                directory.rmdir()
    return {'pages': len(pages), 'slugs': len(slugs), 'rewrittenFiles': rewritten,
            'sitemapRemoved': removed, 'sitemapAdded': added, 'applied': apply}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    result = move(args.public, args.apply)
    args.report.write_text(json.dumps(result, indent=2) + '\n')
    print(result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
