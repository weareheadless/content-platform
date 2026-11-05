#!/usr/bin/env python3
"""Restore each article's publication date from its source slug.

The source stores no date field; every article slug ends with its publication
day (`...-2026-04-20`). Without it `publishedAt` is empty, so the journal sorts
arbitrarily and shows no date. This sets the date on the published document and
publishes the exact reviewed revision. Dry run by default.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
DATE = re.compile(r'(\d{4}-\d{2}-\d{2})$')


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
                                              'User-Agent': 'Casamigo-Article-Dates/1.0'})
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    bearer = token()
    query = urllib.parse.urlencode({'collection': 'posts', 'locale': 'en', 'draft': 'true', 'limit': '100'})
    status, listing = call('/api/workspace/content?' + query, bearer=bearer)
    if status != 200:
        raise SystemExit(f'cannot list posts: HTTP {status}')
    receipt = {'documents': len(listing.get('documents') or []), 'updated': 0, 'unchanged': 0,
               'problems': [], 'applied': args.apply}
    for document in listing.get('documents') or []:
        slug = str(document.get('slug') or '')
        match = DATE.search(slug)
        if not match:
            receipt['problems'].append({'slug': slug, 'stage': 'date', 'status': 'no-date-in-slug'})
            continue
        published_at = f'{match.group(1)}T00:00:00.000Z'
        if document.get('publishedAt') == published_at:
            receipt['unchanged'] += 1
            continue
        if not args.apply:
            continue
        detail_query = urllib.parse.urlencode({'collection': 'posts', 'locale': 'en', 'id': document['id'], 'draft': 'true'})
        status, current = call('/api/workspace/content?' + detail_query, bearer=bearer)
        if status != 200 or not current.get('documentHash'):
            receipt['problems'].append({'slug': slug, 'stage': 'read', 'status': status})
            break
        status, updated = call('/api/workspace/content', {
            'operation': 'update', 'collection': 'posts', 'locale': 'en',
            'id': document['id'], 'expectedHash': current['documentHash'],
            'data': {'publishedAt': published_at},
        }, bearer=bearer)
        if status != 200:
            receipt['problems'].append({'slug': slug, 'stage': 'update', 'status': status,
                                        'message': str(updated.get('message'))[:120]})
            break
        status, reread = call('/api/workspace/content?' + detail_query, bearer=bearer)
        if status != 200 or not reread.get('documentHash'):
            receipt['problems'].append({'slug': slug, 'stage': 'reread', 'status': status})
            break
        status, published = call('/api/workspace/content', {
            'operation': 'publish', 'collection': 'posts', 'locale': 'en',
            'id': document['id'], 'expectedHash': reread['documentHash'],
        }, bearer=bearer)
        if status != 200:
            receipt['problems'].append({'slug': slug, 'stage': 'publish', 'status': status,
                                        'message': str(published.get('message'))[:120]})
            break
        receipt['updated'] += 1
    receipt['state'] = 'completed' if not receipt['problems'] else 'blocked'
    args.output.write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({k: receipt[k] for k in ('documents', 'updated', 'unchanged', 'problems', 'state')}, indent=2))
    return 1 if receipt['problems'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
