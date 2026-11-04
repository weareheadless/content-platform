#!/usr/bin/env python3
"""Link imported products to the collection category each one belongs to.

The collection pages are the published source of truth for membership: each
one lists the properties it contains. The catalog models a single category per
product, so only products that appear in exactly one collection are linked;
a product that appears in several keeps no category rather than being assigned
an arbitrary one.
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_SITE = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
DEFAULT_TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
DEFAULT_BASE_URL = 'https://helloada-casamigo.weareheadless.workers.dev'
TOKEN_VAR = 'PROVISIONED_CASAMIGO_TOKEN'
PROPERTY_LINK = re.compile(r'href="/property/([^"/?#]+)/?"')


def token(path: Path) -> str:
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith(TOKEN_VAR + '='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit(f'{TOKEN_VAR} is missing from {path}')


def membership(public: Path) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for page in sorted((public / 'collections').glob('*/index.html')):
        result[page.parent.name] = set(PROPERTY_LINK.findall(page.read_text(errors='ignore')))
    return result


def call(base_url: str, bearer: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode('utf-8') if body is not None else None
    request = urllib.request.Request(
        base_url.rstrip('/') + path,
        data=data,
        headers={'Authorization': 'Bearer ' + bearer, 'Accept': 'application/json',
                 'Content-Type': 'application/json',
                 'User-Agent': 'Casamigo-Collection-Link/1.0'},
        method='POST' if body is not None else 'GET',
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode('utf-8'))
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}


def lookup(base_url: str, bearer: str, collection: str, slug: str) -> dict | None:
    query = urllib.parse.urlencode({'collection': collection, 'locale': 'en', 'slug': slug})
    status, body = call(base_url, bearer, '/api/workspace/content?' + query)
    if status == 404:
        return None
    if status != 200:
        raise RuntimeError(f'cannot read {collection}/{slug}: HTTP {status}')
    return body.get('document')


def stage_category(base_url: str, bearer: str, product_id, category_id, expected: str) -> dict:
    status, body = call(base_url, bearer, '/api/workspace/content', {
        'operation': 'update', 'collection': 'products', 'locale': 'en',
        'id': product_id, 'expectedHash': expected,
        'data': {'category': category_id},
    })
    if status != 200 or not body.get('documentHash'):
        raise RuntimeError(f'category draft update failed for product {product_id}: HTTP {status}')
    return body


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--publish-reviewed', action='store_true',
                        help='Publish staged revisions only with explicit owner approval')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--site', type=Path, default=DEFAULT_SITE)
    parser.add_argument('--tenant-env', type=Path, default=DEFAULT_TENANT_ENV)
    parser.add_argument('--base-url', default=DEFAULT_BASE_URL)
    args = parser.parse_args()
    if args.publish_reviewed and not args.apply:
        parser.error('--publish-reviewed requires --apply')

    members = membership(args.site)
    counts: dict[str, int] = {}
    for slugs in members.values():
        for slug in slugs:
            counts[slug] = counts.get(slug, 0) + 1
    single = {slug: next(name for name, slugs in members.items() if slug in slugs)
              for slug, count in counts.items() if count == 1}
    print(f'{len(members)} collections, {len(counts)} listed properties, {len(single)} in exactly one')

    bearer = token(args.tenant_env)
    status, body = call(args.base_url, bearer, '/api/workspace/content?collection=productCategories&limit=100')
    if status != 200:
        raise SystemExit(f'cannot read categories: {status} {body}')
    category_ids = {str(item.get('slug')): item.get('id') for item in body.get('documents', [])}
    missing = sorted(set(single.values()) - set(category_ids))
    if missing:
        raise SystemExit(f'categories are missing from Payload: {missing}')

    selected = sorted(single.items())[:args.limit] if args.limit else sorted(single.items())
    linked = failed = 0
    for index, (slug, collection) in enumerate(selected, start=1):
        product = lookup(args.base_url, bearer, 'products', slug)
        if not product:
            failed += 1
            print(f'  [{index}] product not found: {slug}')
            continue
        current = product.get('category')
        current_id = current.get('id') if isinstance(current, dict) else current
        if current not in (None, '', 0, {}):
            if current_id != category_ids[collection]:
                failed += 1
                print(f'  [{index}] existing category conflicts for {slug}; refusing to overwrite')
                continue
            linked += 1
            continue
        if not args.apply:
            print(f'  would link {slug} -> {collection}')
            continue
        status, body = call(args.base_url, bearer,
                            '/api/workspace/content?collection=products&locale=en&id=' + str(product['id']) + '&draft=true')
        expected = str((body or {}).get('documentHash') or '')
        if status != 200 or not expected:
            failed += 1
            print(f'  [{index}] no draft hash for {slug}: {status}')
            continue
        try:
            staged = stage_category(args.base_url, bearer, product['id'], category_ids[collection], expected)
        except RuntimeError as error:
            failed += 1
            print(f'  [{index}] {error}')
            continue
        status, body = call(args.base_url, bearer,
                            '/api/workspace/content?collection=products&locale=en&id='
                            + str(product['id']) + '&draft=true')
        draft = (body or {}).get('document') or {}
        stored = draft.get('category')
        stored_id = stored.get('id') if isinstance(stored, dict) else stored
        if (status != 200 or stored_id != category_ids[collection]
                or body.get('documentHash') != staged['documentHash']):
            failed += 1
            print(f'  [{index}] draft did not take the category for {slug}: {status}')
            continue
        if not args.publish_reviewed:
            print(f'  [{index}] staged draft only: {slug}')
            continue
        status, body = call(args.base_url, bearer, '/api/workspace/content', {
            'operation': 'publish', 'collection': 'products', 'locale': 'en',
            'id': product['id'], 'expectedHash': str(body.get('documentHash') or ''),
        })
        if status != 200:
            failed += 1
            print(f'  [{index}] publish failed for {slug}: {status} {str(body.get("message"))[:120]}')
            continue
        linked += 1
        if index % 25 == 0:
            print(f'  [{index}] linked={linked} failed={failed}')
    print(f'done: linked={linked} failed={failed} (apply={args.apply})')
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
