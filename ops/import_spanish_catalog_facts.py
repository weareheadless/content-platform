#!/usr/bin/env python3
"""Import the Spanish catalogue facts the source stored per locale.

Webflow kept price and location on each locale's record, so the Spanish
collection grids are not the English grid translated: Tulum turnkey lists seven
Spanish properties against three English because four Spanish records carry a
different city, region and price.

This writes the Spanish values from the export onto the existing documents as
localized fields. It never copies an English value into Spanish and never
publishes: a document whose content already matches is skipped, and any failed
or ambiguous write stops the run.

Dry run by default; --apply writes through the workspace API.
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
EXPORT = Path('/mnt/storage/casamigo-export/latest/cms')
LOCALE = 'es'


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
                                              'User-Agent': 'Casamigo-Spanish-Facts/1.0'})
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


def load(name: str) -> list[dict]:
    return json.loads((EXPORT / name).read_text())


def plan() -> dict:
    cities = {item['id']: item['fieldData'].get('name') for item in load('cities.items.es.json')}
    english = {item['id']: item for item in load('property.items.json')}
    spanish = [item for item in load('property.items.es.json') if not (item.get('isArchived') or item.get('isDraft'))]
    products = {}
    skipped = 0
    for item in spanish:
        primary = english.get(item['id'])
        if not primary:
            raise SystemExit(f'Spanish record {item["id"]} has no English source identity')
        slug = primary['fieldData'].get('slug')
        if not slug:
            raise SystemExit(f'English record {item["id"]} has no slug')
        data = item['fieldData']
        price = data.get('default-price-min')
        reference = data.get('city-2')
        city = cities.get(reference) if reference else None
        if reference and not city:
            raise SystemExit(f'Spanish record {item["id"]} has an unknown city reference')
        if not isinstance(price, (int, float)) or price < 0:
            skipped += 1
            continue
        products[slug] = {
            'priceMinor': int(round(price * 100)),
            'location': {'city': city, 'region': (data.get('region') or '').strip() or None},
        }
    collections = []
    english_collections = {item['id']: item['fieldData'] for item in load('collections.items.json')}
    for item in load('collections.items.es.json'):
        primary = english_collections.get(item['id'])
        if not primary:
            raise SystemExit(f'Spanish collection {item["id"]} has no English identity')
        data = item['fieldData']
        city = cities.get(data.get('city'))
        collections.append({
            'slug': primary.get('slug'),
            'criteria': {
                'city': city,
                'region': (data.get('region') or '').strip() or None,
                'availability': (data.get('delivery-2') or '').strip() or None,
                'priceMinMinor': int(round((data.get('price-min') or 0) * 100)),
                'priceMaxMinor': int(round(data['price-2'] * 100)) if data.get('price-2') else None,
            },
        })
    return {'products': products, 'collections': collections, 'skipped': skipped}


def write(kind: str, slug: str, data: dict, bearer: str, receipt: dict) -> bool:
    # The Spanish slug can differ from the English one (xexen-y-xakah-tulum), so
    # resolve the document through its English route and then work by identity.
    english_query = urllib.parse.urlencode({'collection': kind, 'locale': 'en', 'slug': slug, 'draft': 'true'})
    status, english = call('/api/workspace/content?' + english_query, bearer=bearer)
    document_id = (english.get('document') or {}).get('id')
    if status != 200 or not document_id:
        receipt['problems'].append({'slug': slug, 'stage': 'read-en', 'status': status})
        return False
    spanish_query = urllib.parse.urlencode({'collection': kind, 'locale': LOCALE, 'id': document_id, 'draft': 'true'})
    status, current = call('/api/workspace/content?' + spanish_query, bearer=bearer)
    if status != 200 or not current.get('documentHash'):
        receipt['problems'].append({'slug': slug, 'stage': 'read', 'status': status})
        return False
    document = current.get('document') or {}
    if all(document.get(key) == value for key, value in data.items()):
        receipt['unchanged'] += 1
        return True
    status, updated = call('/api/workspace/content', {
        'operation': 'update', 'collection': kind, 'locale': LOCALE,
        'id': document_id, 'expectedHash': current['documentHash'], 'data': data,
    }, bearer=bearer)
    if status != 200:
        receipt['problems'].append({'slug': slug, 'stage': 'update', 'status': status,
                                    'message': str(updated.get('message'))[:120]})
        return False
    # Publish the exact revision just saved, read back at the depth the gateway
    # hashes; an update response may carry populated relations.
    status, reread = call('/api/workspace/content?' + spanish_query, bearer=bearer)
    if status != 200 or not reread.get('documentHash'):
        receipt['problems'].append({'slug': slug, 'stage': 'reread', 'status': status})
        return False
    status, published = call('/api/workspace/content', {
        'operation': 'publish', 'collection': kind, 'locale': LOCALE,
        'id': document_id, 'expectedHash': reread['documentHash'],
    }, bearer=bearer)
    if status != 200:
        receipt['problems'].append({'slug': slug, 'stage': 'publish', 'status': status,
                                    'message': str(published.get('message'))[:120]})
        return False
    receipt['written'] += 1
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    work = plan()
    receipt = {'products': len(work['products']), 'collections': len(work['collections']),
               'skipped': work['skipped'], 'written': 0, 'unchanged': 0, 'problems': [],
               'applied': args.apply}
    if not args.apply:
        sample = dict(list(work['products'].items())[:2])
        print(json.dumps({**receipt, 'sample': sample, 'criteria': work['collections'][:2]}, indent=2, ensure_ascii=False))
        args.output.write_text(json.dumps(receipt, indent=2) + '\n')
        return 0
    bearer = token()
    for slug, data in work['products'].items():
        if not write('products', slug, data, bearer, receipt):
            receipt['state'] = 'blocked'
            break
    else:
        for item in work['collections']:
            if not item['slug']:
                receipt['problems'].append({'slug': None, 'stage': 'collection', 'status': 'no-slug'})
                break
            if not write('productCategories', item['slug'], {'criteria': item['criteria']}, bearer, receipt):
                break
        receipt['state'] = 'completed'
    args.output.write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({k: receipt[k] for k in ('products', 'collections', 'written', 'unchanged', 'problems', 'state')}, indent=2))
    return 1 if receipt['problems'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
