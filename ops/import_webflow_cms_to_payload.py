#!/usr/bin/env python3
"""Import the exported Webflow CMS catalogue into a tenant's Payload workspace.

The export keeps the source collection shapes verbatim; this maps the
catalogue facts (identity, pricing, location, taxonomy) onto the shared
catalog contract and writes them through the tenant's own workspace API, so
every document still goes through the same authoring validation, draft and
publication path the owner uses.

Only structured facts are imported. Webflow's HTML bodies are presentation,
not Payload rich text; they stay in the exported pages until an explicit
HTML-to-Lexical conversion is reviewed.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

EXPORT = Path('/mnt/storage/casamigo-export/latest')
CMS = EXPORT / 'cms'
SITE = 'https://www.casamigo.net'
DEFAULT_TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
DEFAULT_BASE_URL = 'https://helloada-casamigo.weareheadless.workers.dev'
TOKEN_VAR = 'PROVISIONED_CASAMIGO_TOKEN'


def load_items(name: str) -> list[dict]:
    path = CMS / f'{name}.items.json'
    return json.loads(path.read_text(encoding='utf-8'))


def by_id(items: list[dict]) -> dict[str, dict]:
    return {str(item['id']): item.get('fieldData') or {} for item in items}


def token(path: Path) -> str:
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.startswith(TOKEN_VAR + '='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit(f'{TOKEN_VAR} is missing from {path}')


_TAGS = re.compile(r'<[^>]+>')


def text(value) -> str:
    """Plain text for a textarea field; Webflow descriptions are HTML."""
    raw = html.unescape(_TAGS.sub(' ', str(value or '')))
    return ' '.join(raw.split())


def slugify(value: str) -> str:
    cleaned = ''.join(character.lower() if character.isalnum() else '-' for character in value)
    return '-'.join(part for part in cleaned.split('-') if part) or 'item'


def money(value) -> int | None:
    if value in (None, ''):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if amount <= 0:
        return None
    return int(round(amount * 100))


def categories(items: list[dict]) -> list[dict]:
    documents = []
    for item in items:
        data = item.get('fieldData') or {}
        name = str(data.get('name') or '').strip()
        slug = str(data.get('slug') or '').strip() or slugify(name)
        if not name or not slug:
            continue
        documents.append({
            'collection': 'productCategories',
            'data': {
                'title': name,
                'slug': slug,
                'description': text(data.get('description'))[:2000] or None,
                'canonicalUrl': f'{SITE}/collections/{slug}/',
            },
        })
    return documents


def products(items: list[dict], cities: dict[str, dict]) -> list[dict]:
    documents = []
    for item in items:
        # Webflow does not serve archived or draft items; importing them would
        # publish listings the source never showed.
        if item.get('isArchived') or item.get('isDraft'):
            continue
        data = item.get('fieldData') or {}
        name = str(data.get('name') or '').strip()
        slug = str(data.get('slug') or '').strip()
        if not name or not slug:
            continue
        city = cities.get(str(data.get('city-2') or ''), {})
        price = data.get('default-price-min')
        price_minor = money(price)
        location = {
            'city': str(city.get('name') or '').strip() or None,
            'region': str(data.get('region') or '').strip() or None,
            'countryCode': 'MX',
        }
        if data.get('latitude') not in (None, ''):
            location['latitude'] = float(data['latitude'])
        if data.get('longitude') not in (None, ''):
            location['longitude'] = float(data['longitude'])
        summary = text(data.get('meta-description-2')) or None
        document = {
            'title': name,
            'slug': slug,
            'summary': summary[:1000] if summary else None,
            'price': float(price) if price not in (None, '') else None,
            'location': {key: value for key, value in location.items() if value is not None},
            'availability': str(data.get('delivery-status-text') or '').strip() or None,
            'canonicalUrl': f'{SITE}/property/{slug}/',
            'seo': {
                'title': text(data.get('seo-title-2')) or None,
                'description': summary[:300] if summary else None,
            },
        }
        if price_minor is not None:
            document['priceMinor'] = price_minor
            document['currency'] = 'USD'
        documents.append({'collection': 'products', 'data': {k: v for k, v in document.items() if v is not None}})
    return documents


def call(base_url: str, bearer: str, body: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        base_url.rstrip('/') + '/api/workspace/content',
        data=json.dumps(body).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + bearer, 'Content-Type': 'application/json',
                 'Accept': 'application/json', 'User-Agent': 'Casamigo-Catalogue-Import/1.0'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode('utf-8'))
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}


def primary_slugs(items: list[dict]) -> dict[str, str]:
    """Export records share one id across locales; that id is the only safe join."""
    return {str(item.get('id')): str((item.get('fieldData') or {}).get('slug') or '').strip()
            for item in items}


def localized_products(items: list[dict], cities: dict[str, dict],
                       primary: list[dict]) -> list[dict]:
    """Spanish facts joined to the English document by shared export id.

    Webflow lets a localized record carry its own slug (one property is
    ``xexen-y-xakah-tulum`` in Spanish and ``xexen-xakah-tulum`` in English).
    The translated slug is written to the localized ``slug`` field so the
    Spanish route stays canonical, while ``lookupSlug`` identifies the English
    document that already owns the shared fields.
    """
    english = primary_slugs(primary)
    documents = []
    for item in items:
        if item.get('isArchived') or item.get('isDraft'):
            continue
        data = item.get('fieldData') or {}
        slug = str(data.get('slug') or '').strip()
        name = str(data.get('name') or '').strip()
        if not slug or not name:
            continue
        lookup = english.get(str(item.get('id')))
        if not lookup:
            raise ValueError(
                f'Spanish record {item.get("id")} has no primary identity; refusing to guess by name')
        if lookup == slug:
            lookup = slug
        summary = text(data.get('meta-description-2')) or None
        city = cities.get(str(data.get('city-2') or ''), {})
        document = {
            'title': name,
            'slug': slug,
            'summary': summary[:1000] if summary else None,
            'availability': str(data.get('delivery-status-text') or '').strip() or None,
            'seo': {
                'title': text(data.get('seo-title-2')) or None,
                'description': summary[:300] if summary else None,
            },
        }
        # `location` is shared, not localized: writing it from the Spanish record
        # overwrote the English city (two products changed city this way).
        documents.append({'lookupSlug': lookup, 'slug': slug,
                          'data': {k: v for k, v in document.items() if v is not None}})
    return documents


def localized_categories(items: list[dict], primary: list[dict]) -> list[dict]:
    """Translated category copy; canonicalUrl is shared and is never rewritten here."""
    english = primary_slugs(primary)
    documents = []
    for item in items:
        if item.get('isArchived') or item.get('isDraft'):
            continue
        data = item.get('fieldData') or {}
        name = str(data.get('name') or '').strip()
        slug = str(data.get('slug') or '').strip()
        if not name or not slug:
            continue
        lookup = english.get(str(item.get('id')))
        if not lookup:
            raise ValueError(
                f'Spanish category {item.get("id")} has no primary identity; refusing to guess by name')
        document = {
            'title': name,
            'slug': slug,
            'description': text(data.get('description'))[:2000] or None,
        }
        documents.append({'lookupSlug': lookup, 'slug': slug,
                          'data': {k: v for k, v in document.items() if v is not None}})
    return documents


def read_document(base_url: str, bearer: str, collection: str, locale: str, **params) -> dict | None:
    """Return a document, or ``None`` only when the workspace says it is absent.

    Authentication, authorization, WAF and gateway failures must not be read as
    a missing document: that is how earlier import runs under-counted.
    """
    query = urllib.parse.urlencode({'collection': collection, 'locale': locale, **params})
    request = urllib.request.Request(
        base_url.rstrip('/') + '/api/workspace/content?' + query,
        headers={'Authorization': 'Bearer ' + bearer, 'Accept': 'application/json',
                 'User-Agent': 'Casamigo-Catalogue-Import/1.0'},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(
            f'cannot read {collection}/{locale} {params}: HTTP {error.code}') from error


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--collection', choices=('categories', 'products'), required=True)
    parser.add_argument('--spanish-pass', action='store_true',
                        help='write the exported Spanish facts onto the existing English documents')
    parser.add_argument('--locale', default='en')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--apply', action='store_true', help='write through the workspace API')
    parser.add_argument('--base-url', default=DEFAULT_BASE_URL)
    parser.add_argument('--tenant-env', type=Path, default=DEFAULT_TENANT_ENV)
    args = parser.parse_args()

    if args.spanish_pass:
        return spanish_pass(args)

    if args.collection == 'categories':
        documents = categories(load_items('collections'))
    else:
        documents = products(load_items('property'), by_id(load_items('cities')))

    selected = documents[args.offset:args.offset + args.limit if args.limit else None]
    print(f'{args.collection}: {len(selected)} of {len(documents)} documents, locale={args.locale}, apply={args.apply}')

    if not args.apply:
        print(json.dumps(selected[:2], indent=2, ensure_ascii=False)[:3000])
        return 0

    bearer = token(args.tenant_env)
    created = published = failed = 0
    for index, document in enumerate(selected, start=1):
        status, body = call(args.base_url, bearer, {
            'operation': 'create', 'collection': document['collection'],
            'locale': args.locale, 'data': document['data'],
        })
        if status not in (200, 201):
            failed += 1
            print(f'  [{index}] create failed {status}: {str(body.get("message") or body)[:200]}')
            continue
        created += 1
        document_id = str((body.get('document') or {}).get('id') or '')
        document_hash = str(body.get('documentHash') or '')
        if not document_id or not document_hash:
            failed += 1
            print(f'  [{index}] create returned no document identity')
            continue
        status, body = call(args.base_url, bearer, {
            'operation': 'publish', 'collection': document['collection'],
            'locale': args.locale, 'id': document_id, 'expectedHash': document_hash,
        })
        if status != 200:
            failed += 1
            print(f'  [{index}] publish failed {status}: {str(body.get("message") or body)[:200]}')
            continue
        published += 1
        if index % 25 == 0:
            print(f'  [{index}] created={created} published={published} failed={failed}')
    print(f'done: created={created} published={published} failed={failed}')
    return 0 if failed == 0 else 1


def spanish_pass(args) -> int:
    collection = 'productCategories' if args.collection == 'categories' else 'products'
    if args.collection == 'categories':
        documents = localized_categories(
            json.loads((CMS / 'collections.items.es.json').read_text(encoding='utf-8')),
            load_items('collections'),
        )
    else:
        documents = localized_products(
            json.loads((CMS / 'property.items.es.json').read_text(encoding='utf-8')),
            by_id(load_items('cities')),
            load_items('property'),
        )
    selected = documents[args.offset:args.offset + args.limit if args.limit else None]
    print(f'spanish pass: {collection}: {len(selected)} of {len(documents)} documents, apply={args.apply}')
    if not args.apply:
        print(json.dumps(selected[:2], indent=2, ensure_ascii=False)[:2000])
        return 0
    bearer = token(args.tenant_env)
    updated = published = missing = failed = 0
    for index, document in enumerate(selected, start=1):
        english = read_document(args.base_url, bearer, collection, 'en', slug=document['lookupSlug'])
        identifier = str(((english or {}).get('document') or {}).get('id') or '')
        if not identifier:
            missing += 1
            continue
        spanish = read_document(args.base_url, bearer, collection, 'es', id=identifier, draft='true')
        expected = str((spanish or {}).get('documentHash') or '')
        if not expected:
            failed += 1
            print(f'  [{index}] no Spanish draft hash for {document["lookupSlug"]}')
            continue
        status, body = call(args.base_url, bearer, {
            'operation': 'update', 'collection': collection, 'locale': 'es',
            'id': identifier, 'expectedHash': expected, 'data': document['data'],
        })
        if status != 200:
            failed += 1
            print(f'  [{index}] update failed {status}: {str(body.get("message") or body)[:160]}')
            continue
        updated += 1
        status, body = call(args.base_url, bearer, {
            'operation': 'publish', 'collection': collection, 'locale': 'es',
            'id': identifier, 'expectedHash': str(body.get('documentHash') or ''),
        })
        if status != 200:
            failed += 1
            print(f'  [{index}] publish failed {status}: {str(body.get("message") or body)[:160]}')
            continue
        published += 1
        if index % 50 == 0:
            print(f'  [{index}] updated={updated} published={published} missing={missing} failed={failed}')
    print(f'done: updated={updated} published={published} missing={missing} failed={failed}')
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
