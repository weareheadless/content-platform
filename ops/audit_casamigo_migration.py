#!/usr/bin/env python3
"""Read-only acceptance inventory. Does not publish, import or contact Webflow.

An inventory or a successful GET is evidence, not browser/owner acceptance.
Only public URLs and aggregate counts are written to the report.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request


def route(url: str) -> str:
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    return '/' + path.strip('/') + '/' if path.strip('/') else '/'


def retired(path: str) -> bool:
    return path == '/mcp/' or path.startswith('/mcp/') or path == '/es/mcp/' or path.startswith('/es/mcp/')


def audit(export: Path, site: Path) -> dict:
    frontend = json.loads((site / 'helloada-frontend.json').read_text())
    originals = {route(url) for url in json.loads((export / 'sitemap-urls.json').read_text())}
    declared = {route(path) for path in frontend['routes']}
    expected = originals - {path for path in originals if retired(path)}
    assets = json.loads((export / 'assets.json').read_text())
    dependencies = Counter()
    forms = Counter()
    for page in (site / 'public').rglob('*.html'):
        html = page.read_text(encoding='utf-8')
        for url in re.findall(r'https?://[^\s<>"\x27)]+', html):
            host = urllib.parse.urlsplit(url).hostname or ''
            if ('website-files.com' in host or 'webflow.com' in host
                    or 'webflow.io' in host or host == 'd3e54v103j8qbb.cloudfront.net'):
                dependencies[host] += 1
        for action in re.findall(r'<form\b[^>]*\baction=["\x27]([^"\x27]*)', html, flags=re.I):
            forms[action] += 1
    mismatches = []
    for name, digest in frontend['files'].items():
        path = site / 'public' / name.lstrip('/')
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            mismatches.append(name)
    return {
        'generatedAt': datetime.now(timezone.utc).isoformat(),
        'scope': 'local declared source plus retained export; not authenticated browser acceptance',
        'readyForCutover': False,
        'routes': {
            'original': len(originals), 'declared': len(declared), 'required': len(expected),
            'declaredRequired': len(expected & declared),
            'missingRequired': sorted(expected - declared),
            'retiredOriginal': sorted(path for path in originals if retired(path)),
            'retiredStillDeclared': sorted(path for path in declared if retired(path)),
            'extraDeclared': sorted(declared - originals),
            'missingByPrefix': dict(Counter('/'.join(path.strip('/').split('/')[:2])
                                            for path in expected - declared)),
        },
        'sourceInventoryMismatches': mismatches,
        'cmsExportCounts': {p.name: len(json.loads(p.read_text()))
                            for p in sorted((export / 'cms').glob('*.items*.json'))},
        'assets': {
            'exported': len(assets), 'statusCounts': dict(Counter(a.get('status') for a in assets)),
            'failed': [{'url': a['url'], 'status': a.get('status')} for a in assets if a.get('status') != 'ok'],
            'webflowHostReferenceCountsInHtml': dict(dependencies),
            'formActions': dict(forms),
        },
        'unproven': ['complete CMS membership and localization', 'all required asset delivery independent of Webflow',
                     'all four generator entry points and visible consumers', 'desktop/mobile/reduced-motion interactions',
                     'authenticated owner edits and exact draft review', 'SEO and real-domain cutover acceptance'],
    }


def probe(origin: str, path: str) -> dict:
    request = urllib.request.Request(origin.rstrip('/') + path,
                                    headers={'User-Agent': 'Casamigo-Migration-Audit/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return {'path': path, 'status': response.status, 'finalUrl': response.url}
    except urllib.error.HTTPError as error:
        return {'path': path, 'status': error.code}
    except (OSError, ValueError) as error:
        return {'path': path, 'error': type(error).__name__}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', type=Path, default=Path('/mnt/storage/casamigo-export/latest'))
    parser.add_argument('--site', type=Path, default=Path('/SOCIAL/site-agent-api/websites/casamigo/site'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--probe-origin', help='Optional read-only GET of every required non-retired URL')
    args = parser.parse_args()
    report = audit(args.export, args.site)
    if args.probe_origin:
        parsed = urllib.parse.urlsplit(args.probe_origin)
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.path not in ('', '/'):
            parser.error('--probe-origin must be a public HTTPS origin')
        paths = sorted({route(url) for url in json.loads((args.export / 'sitemap-urls.json').read_text())
                        if not retired(route(url))})
        with ThreadPoolExecutor(max_workers=6) as executor:
            report['liveProbes'] = list(executor.map(lambda path: probe(args.probe_origin, path), paths))
        report['liveStatusCounts'] = dict(Counter(str(row.get('status', row.get('error')))
                                                 for row in report['liveProbes']))
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    print(json.dumps({key: value for key, value in report['routes'].items()
                      if not isinstance(value, (list, dict))}, sort_keys=True))
    print('Webflow references:', report['assets']['webflowHostReferenceCountsInHtml'])
    print('Live status counts:', report.get('liveStatusCounts', 'not probed'))
    print('Report:', args.output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
