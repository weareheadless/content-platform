#!/usr/bin/env python3
"""Reconcile the imported catalogue with the source's publication state.

Two corrections, both driven by the export:

1. Webflow marks some listings archived or draft; those were imported and
   published, so they are withdrawn with the gateway's exact-revision
   `unpublish` operation (content and history are preserved).
2. The Spanish pass used to write the shared `location` group from the Spanish
   record, which moved 65 products to the wrong city or region. Their English
   city/region is restored.

Dry run by default; --apply writes through the workspace API.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
EXPORT = Path('/mnt/storage/casamigo-export/latest')


def token() -> str:
    for line in TENANT_ENV.read_text().splitlines():
        if line.startswith('PROVISIONED_CASAMIGO_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit('tenant token is missing')


def call(path: str, body: dict | None = None, bearer: str = '') -> tuple[int, dict]:
    data = json.dumps(body).encode() if body else None
    request = urllib.request.Request(BASE + path, data=data, method='POST' if body else 'GET',
                                     headers={'Authorization': 'Bearer ' + bearer,
                                              'Content-Type': 'application/json',
                                              'User-Agent': 'Casamigo-Reconcile/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}
    except (TimeoutError, OSError) as error:
        return 0, {'message': type(error).__name__}


def plan() -> dict:
    cities = {item['id']: item['fieldData'].get('name')
              for item in json.loads((EXPORT / 'cms/cities.items.json').read_text())}
    english = {item['fieldData']['slug']: item['fieldData']
               for item in json.loads((EXPORT / 'cms/property.items.json').read_text())
               if item['fieldData'].get('slug')}
    hidden = [item['fieldData']['slug']
              for item in json.loads((EXPORT / 'cms/property.items.json').read_text())
              if (item.get('isArchived') or item.get('isDraft')) and item['fieldData'].get('slug')]
    spanish = {}
    for item in json.loads((EXPORT / 'cms/property.items.es.json').read_text()):
        spanish.setdefault(item['fieldData'].get('slug'), item['fieldData'])
    misplaced = []
    for slug, record in spanish.items():
        source = english.get(slug)
        if not source:
            continue
        wanted = (cities.get(source.get('city-2')), source.get('region'))
        translated = (cities.get(record.get('city-2')), record.get('region'))
        if wanted != translated:
            misplaced.append({'slug': slug, 'city': wanted[0], 'region': wanted[1]})
    return {'hidden': hidden, 'misplaced': misplaced}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    bearer = token()
    work = plan()
    result = {'hidden': len(work['hidden']), 'misplaced': len(work['misplaced']),
              'withdrawn': 0, 'repaired': 0, 'problems': [], 'applied': args.apply}

    def write(slug: str, data: dict, operation: str) -> bool:
        for attempt in range(3):
            status, current = call(f'/api/workspace/content?collection=products&locale=en&slug={slug}&draft=true', bearer=bearer)
            if status != 200:
                time.sleep(3)
                continue
            document = current.get('document') or {}
            status, updated = call('/api/workspace/content', {
                'operation': 'update', 'collection': 'products', 'locale': 'en',
                'id': document.get('id'), 'expectedHash': current.get('documentHash'), 'data': data,
            }, bearer=bearer)
            if status == 200:
                status, published = call('/api/workspace/content', {
                    'operation': operation, 'collection': 'products', 'locale': 'en',
                    'id': document.get('id'), 'expectedHash': updated.get('documentHash'),
                }, bearer=bearer)
                if status == 200:
                    return True
                result['problems'].append({'slug': slug, 'stage': operation, 'status': status,
                                           'message': str(published.get('message'))[:120]})
                return False
            if status in (0, 409):
                time.sleep(4)
                continue
            result['problems'].append({'slug': slug, 'stage': 'update', 'status': status,
                                       'message': str(updated.get('message'))[:120]})
            return False
        return False

    for slug in work['hidden']:
        if not args.apply:
            continue
        if write(slug, {}, 'unpublish'):
            result['withdrawn'] += 1
    for item in work['misplaced']:
        if not args.apply:
            continue
        location = {key: value for key, value in
                    {'city': item['city'], 'region': item['region'], 'countryCode': 'MX'}.items() if value}
        if write(item['slug'], {'location': location}, 'publish'):
            result['repaired'] += 1
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
    return 0 if not result['problems'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
