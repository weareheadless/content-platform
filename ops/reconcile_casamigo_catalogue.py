#!/usr/bin/env python3
"""Reconcile the imported catalogue with the source's publication state.

Two corrections, both driven by the export:

1. Webflow marks some listings archived or draft; those were imported and
   published, so they are withdrawn with the gateway's exact-revision
   `unpublish` operation (content and history are preserved).
2. The Spanish pass used to write the shared `location` group from the Spanish
   record, which moved 65 products to the wrong city or region. Their English
   city/region is restored.

Dry run by default; --apply withdraws hidden records and stages location
corrections only. It never publishes location corrections. Review and publish
each exact draft through the existing owner workflow. Any failed or ambiguous
request stops the run; inspect its per-record receipt before doing more work.
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
import urllib.parse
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
    english = {item['id']: item
               for item in json.loads((EXPORT / 'cms/property.items.json').read_text())
               if item['fieldData'].get('slug')}
    hidden = [item['fieldData']['slug']
              for item in json.loads((EXPORT / 'cms/property.items.json').read_text())
              if (item.get('isArchived') or item.get('isDraft')) and item['fieldData'].get('slug')]
    spanish = {}
    for item in json.loads((EXPORT / 'cms/property.items.es.json').read_text()):
        source_id = item['id']
        if source_id in spanish:
            raise ValueError(f'duplicate Spanish source identity: {source_id}')
        spanish[source_id] = item['fieldData']
    misplaced = []
    for source_id, record in spanish.items():
        source = english.get(source_id)
        if not source:
            raise ValueError(f'Spanish record has no primary source identity: {source_id}')
        if source.get('isArchived') or source.get('isDraft'):
            continue
        source = source['fieldData']
        slug = source['slug']
        if source.get('city-2') and source['city-2'] not in cities:
            raise ValueError(f'unknown city for {slug}')
        wanted = (cities.get(source.get('city-2')), source.get('region'))
        translated = (cities.get(record.get('city-2')), record.get('region'))
        if wanted != translated:
            misplaced.append({'slug': slug, 'city': wanted[0], 'region': wanted[1]})
    return {'hidden': hidden, 'misplaced': misplaced}


def run(work: dict, bearer: str, output: Path) -> dict:
    """Apply one reviewed plan, with no retry or automatic publication."""
    if output.exists():
        raise FileExistsError('receipt already exists; inspect it instead of overwriting it')
    hidden = set(work['hidden'])
    if hidden & {item['slug'] for item in work['misplaced']}:
        raise ValueError('hidden listings cannot be location-repair targets')
    result = {'hidden': len(work['hidden']), 'misplaced': len(work['misplaced']),
              'withdrawn': 0, 'staged': 0, 'unchanged': 0, 'problems': [],
              'records': [], 'applied': True, 'state': 'running'}

    def save():
        temporary = output.with_name(output.name + '.pending')
        with temporary.open('w') as handle:
            handle.write(json.dumps(result, indent=2) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(output)

    # Retain the whole target list before the first network operation.
    for slug in work['hidden']:
        result['records'].append({'slug': slug, 'operation': 'unpublish', 'state': 'pending'})
    for item in work['misplaced']:
        result['records'].append({'slug': item['slug'], 'operation': 'update',
                                  'location': {'city': item['city'], 'region': item['region']}, 'state': 'pending'})
    save()
    for record in result['records']:
        try:
            query = urllib.parse.urlencode({'collection': 'products', 'locale': 'en',
                                            'slug': record['slug'], 'draft': 'true'})
            status, current = call('/api/workspace/content?' + query, bearer=bearer)
            if status != 200:
                raise RuntimeError(f'read HTTP {status}; no write attempted')
            document = current.get('document') or {}
            if not document.get('id') or not current.get('documentHash') or document.get('_status') not in ('draft', 'published'):
                raise RuntimeError('read returned an incomplete document identity/status')
            record.update(documentId=document['id'], expectedHash=current['documentHash'])
            data = None
            if record['operation'] == 'update':
                location = {**(document.get('location') or {}), **record['location']}
                if location == document.get('location'):
                    record['state'] = 'unchanged'
                    result['unchanged'] += 1
                    save()
                    continue
                data = {'location': location}
            # A draft may coexist with a published revision. Withdrawal is
            # always verified by the gateway, never inferred from this read.
            body = {'operation': record['operation'], 'collection': 'products', 'locale': 'en',
                    'id': document['id'], 'expectedHash': current['documentHash']}
            if data is not None:
                body['data'] = data
            record['state'] = 'write-intent'
            save()
            status, updated = call('/api/workspace/content', body, bearer=bearer)
            if status != 200:
                raise RuntimeError(f'write HTTP {status}; reconcile the exact operation before continuing')
            saved = updated.get('document') or {}
            if str(saved.get('id')) != str(document['id']) or saved.get('_status') != 'draft' or not updated.get('documentHash'):
                raise RuntimeError('write returned an unverified draft identity/status')
            if data is not None and any((saved.get('location') or {}).get(k) != v for k, v in data['location'].items()):
                raise RuntimeError('location readback did not preserve the requested fields')
            record.update(state='withdrawn' if data is None else 'staged', documentHash=updated['documentHash'])
            result['withdrawn' if data is None else 'staged'] += 1
            save()
        except Exception as error:
            record['state'] = 'unverified' if record['state'] == 'write-intent' else 'failed-before-write'
            # Never persist response bodies, owner data, or credentials.
            result['problems'].append({'slug': record['slug'], 'stage': record['operation'],
                                       'errorType': type(error).__name__})
            result['state'] = 'blocked'
            save()
            return result
    result['state'] = 'completed'
    save()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    work = plan()
    if args.apply:
        result = run(work, token(), args.output)
    else:
        result = {**work, 'applied': False}
        with args.output.open('x') as handle:
            handle.write(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
    return 1 if result.get('problems') else 0


if __name__ == '__main__':
    raise SystemExit(main())
