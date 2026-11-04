#!/usr/bin/env python3
"""Stage exact MCP route retirement in a local tenant source tree only.

No network, database writes or deployment. A listed file is deleted only when
its bytes match the committed inventory, or that exact file's reviewed
navigation-only transformation. Unknown changes stop before any deletion.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'reaiupdate'))
from lib.site_navigation import same_origin_navigation

SITEMAP = 'http://www.sitemaps.org/schemas/sitemap/0.9'
XHTML = 'http://www.w3.org/1999/xhtml'


def is_retired(value):
    url = urlsplit(value)
    if url.netloc and url.hostname not in ('www.casamigo.net', 'casamigo.net'):
        return False
    path = url.path.rstrip('/')
    return any(path == base or path.startswith(base + '/') for base in ('/mcp', '/es/mcp'))


def retire_sitemap(source):
    root = ET.fromstring(source)
    removed = alternates = 0
    for entry in list(root):
        loc = entry.find(f'{{{SITEMAP}}}loc')
        if loc is not None and is_retired(loc.text or ''):
            root.remove(entry)
            removed += 1
            continue
        for link in list(entry.findall(f'{{{XHTML}}}link')):
            if is_retired(link.get('href', '')):
                entry.remove(link)
                alternates += 1
    ET.register_namespace('', SITEMAP)
    ET.register_namespace('xhtml', XHTML)
    return ET.tostring(root, encoding='unicode'), removed, alternates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    site = args.site.resolve()
    manifest = json.loads((site / 'helloada-frontend.json').read_text())
    removals = sorted({file for route, file in manifest['routes'].items() if is_retired(route)})
    # Complete preflight before mutating any file.
    for file in removals:
        target = site / 'public' / file.lstrip('/')
        if target.is_symlink() or not target.resolve().is_relative_to((site / 'public').resolve()):
            raise ValueError(f'Unsafe source path: {file}')
        current = target.read_bytes()
        if hashlib.sha256(current).hexdigest() == manifest['files'][file]:
            continue
        original = subprocess.check_output(['git', '-C', str(site), 'show', 'HEAD:public' + file])
        if (hashlib.sha256(original).hexdigest() != manifest['files'][file]
                or same_origin_navigation(original.decode()).encode() != current):
            raise ValueError(f'Unrecognized local changes: {file}')
    sitemap_path = site / 'public' / 'sitemap.xml'
    sitemap, removed, alternates = retire_sitemap(sitemap_path.read_text())
    if args.apply:
        for file in removals:
            (site / 'public' / file.lstrip('/')).unlink()
        sitemap_path.write_text(sitemap + '\n')
    report = {'scope': 'local source only', 'applied': args.apply,
              'removedHtml': removals, 'removedSitemapUrls': removed,
              'removedAlternateLinks': alternates,
              'inventoryRefreshRequired': True, 'deployed': False}
    args.report.write_text(json.dumps(report, indent=2) + '\n')
    print(f'HTML routes: {len(removals)}; sitemap URLs: {removed}; alternate links: {alternates}; applied: {args.apply}')


if __name__ == '__main__':
    main()
