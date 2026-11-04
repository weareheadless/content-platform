#!/usr/bin/env python3
"""Write the verified collection criteria onto the twelve Payload categories.

Criteria come from the exported collection items (city, region, delivery,
price floor/ceiling). Membership itself is derived by the shared predicate, so
nothing is curated here. Dry run unless --apply.
"""
from __future__ import annotations

import argparse
import json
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
                                              'User-Agent': 'Casamigo-Criteria/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}


def criteria() -> list[dict]:
    cities = {item['id']: item['fieldData'].get('name')
              for item in json.loads((EXPORT / 'cms/cities.items.json').read_text())}
    documents = []
    for item in json.loads((EXPORT / 'cms/collections.items.json').read_text()):
        data = item['fieldData']
        floor = data.get('price-min') or 0
        ceiling = data.get('price-2') or 0
        documents.append({
            'slug': data['slug'],
            'criteria': {
                **({'city': cities[data['city']]} if data.get('city') in cities else {}),
                **({'region': data['region']} if data.get('region') else {}),
                **({'availability': data['delivery-2']} if data.get('delivery-2') else {}),
                **({'priceMinMinor': int(round(float(floor) * 100))} if floor else {}),
                **({'priceMaxMinor': int(round(float(ceiling) * 100))} if ceiling else {}),
            },
        })
    return documents


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    bearer = token()
    status, body = call('/api/workspace/content?collection=productCategories&locale=en&limit=100', bearer=bearer)
    if status != 200:
        raise SystemExit(f'cannot read categories: {status} {body}')
    by_slug = {item['slug']: item for item in body['documents']}
    results = []
    for document in criteria():
        category = by_slug.get(document['slug'])
        if not category:
            results.append({'slug': document['slug'], 'status': 'missing'})
            continue
        if not args.apply:
            results.append({'slug': document['slug'], 'criteria': document['criteria'], 'status': 'dry-run'})
            continue
        status, draft = call(f"/api/workspace/content?collection=productCategories&locale=en&id={category['id']}&draft=true", bearer=bearer)
        if status != 200:
            results.append({'slug': document['slug'], 'status': f'read {status}'})
            continue
        status, updated = call('/api/workspace/content', {
            'operation': 'update', 'collection': 'productCategories', 'locale': 'en',
            'id': category['id'], 'expectedHash': draft.get('documentHash'),
            'data': {'criteria': document['criteria']},
        }, bearer=bearer)
        results.append({'slug': document['slug'], 'status': status, 'message': str(updated.get('message'))[:120]})
    args.output.write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps(results, indent=2)[:1200])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
