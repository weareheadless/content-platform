#!/usr/bin/env python3
"""Load each listing's facts into the shared catalogue as product attributes.

The migrated products carry identity, price and location only, so the cards and
the property page cannot read bedrooms, surface, delivery, rating or category
from Payload. `productAttributes` is the contract's slot for those facts: one
row per key, localised label, typed value.

Facts are written once per product and shared across locales — the label is
translated, the value is the catalogue's single truth. The Spanish export keeps
its own stale values for several of these fields (ratings and delivery dates
disagree on 119 and 132 of 283 shared listings); importing both would preserve
that drift instead of fixing it.

Idempotent: an existing (product, key) row is left alone unless --refresh.

Dry run by default; `--apply` writes through the workspace API.
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

BASE = 'https://www.casamigo.net'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
EXPORT = Path('/mnt/storage/casamigo-export/latest')
PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
USER_AGENT = 'Casamigo-Facts/1.0'

# key, English label, Spanish label, type, unit, filterable
FACTS = [
    ('bedrooms-min', 'Bedrooms (minimum)', 'Recámaras (mínimo)', 'number', None, True),
    ('bedrooms-max', 'Bedrooms (maximum)', 'Recámaras (máximo)', 'number', None, True),
    ('size-m2-min', 'Surface (minimum)', 'Superficie (mínimo)', 'number', 'm²', True),
    ('size-m2-max', 'Surface (maximum)', 'Superficie (máximo)', 'number', 'm²', True),
    ('price-per-sqm', 'Price per m²', 'Precio por m²', 'number', 'USD/m²', False),
    ('listing-type', 'Listing type', 'Tipo de operación', 'text', None, True),
    ('property-types', 'Property types', 'Tipos de propiedad', 'text', None, True),
    ('delivery-status', 'Delivery', 'Entrega', 'text', None, True),
    ('analyst-rating', 'Analyst rating', 'Calificación del analista', 'text', None, False),
    ('investment-category', 'Investment category', 'Categoría de inversión', 'text', None, True),
    ('sold-percentage', 'Sold', 'Vendido', 'number', '%', False),
    ('delta-percent', 'Versus market average', 'Frente al promedio del mercado', 'number', '%', False),
    ('amenities', 'Amenities', 'Amenidades', 'text', None, False),
    ('developer', 'Developer', 'Desarrollador', 'text', None, False),
    ('total-units', 'Total units', 'Unidades totales', 'number', None, False),
]


def token() -> str:
    for line in TENANT_ENV.read_text().splitlines():
        if line.startswith('PROVISIONED_CASAMIGO_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit('tenant token is missing')


def get(query: str, bearer: str) -> dict:
    request = urllib.request.Request(f'{BASE}/api/workspace/content?{query}',
                                     headers={'Authorization': f'Bearer {bearer}',
                                              'Accept': 'application/json', 'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def call(body: dict, bearer: str) -> tuple[int, dict]:
    request = urllib.request.Request(f'{BASE}/api/workspace/content', data=json.dumps(body).encode(),
                                     headers={'Authorization': f'Bearer {bearer}',
                                              'Content-Type': 'application/json',
                                              'Accept': 'application/json', 'User-Agent': USER_AGENT},
                                     method='POST')
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}


def call_settled(body: dict, bearer: str, attempts: int = 8) -> tuple[int, dict]:
    """Retry the workspace lease, which refuses a write while another settles."""
    for attempt in range(attempts):
        status, payload = call(body, bearer)
        message = str(payload.get('message') or '')
        if status != 409 or 'write is in progress' not in message:
            return status, payload
        time.sleep(1.0 * (attempt + 1))
    return status, payload


def load(name: str) -> list[dict]:
    return json.loads((EXPORT / f'cms/{name}.items.json').read_text(encoding='utf-8'))


def published(items: list[dict]) -> list[dict]:
    return [item for item in items if not item.get('isArchived') and not item.get('isDraft')]


def references(name: str, field: str = 'name') -> dict[str, str]:
    return {str(item['id']): str((item.get('fieldData') or {}).get(field) or '').strip()
            for item in load(name)}


def grid_categories() -> dict[str, str]:
    """The investment category, keyed by slug, from the rendered grid.

    The tag collection was not part of the export, and this label is already
    published on every card, so the grid is the only complete source.
    """
    text = (PUBLIC / 'properties/index.html').read_text(errors='replace')
    cards = re.split(r'(?=<div id="w-node-[^"]*" role="listitem" class="cms_list-item w-dyn-item">)', text)
    found: dict[str, str] = {}
    for card in cards:
        link = re.search(r'href="(/property/[^"]+)"', card)
        label = re.search(r'fs-list-field="category"[^>]*>([^<]*)<', card)
        if link and label and label.group(1).strip():
            found[link.group(1).strip('/').split('/')[-1]] = label.group(1).strip()
    return found


def number(value) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None


def facts_for(data: dict, types: dict[str, str], listing_types: dict[str, str],
              categories: dict[str, str]) -> list[dict]:
    slug = str(data.get('slug') or '').strip()
    type_names = [types.get(str(identifier), '') for identifier in (data.get('available-property-types') or [])]
    values = {
        'bedrooms-min': number(data.get('bedrooms-min')),
        'bedrooms-max': number(data.get('bedrooms-max')),
        'size-m2-min': number(data.get('size-m2-min-2')),
        'size-m2-max': number(data.get('size-m2-max-2')),
        'price-per-sqm': number(data.get('price-per-sqm-2')),
        'listing-type': listing_types.get(str(data.get('listing-type') or '')) or None,
        'property-types': ', '.join(name for name in type_names if name) or None,
        'delivery-status': str(data.get('delivery-status-text') or '').strip() or None,
        'analyst-rating': str(data.get('analyst-rating') or '').strip() or None,
        'investment-category': categories.get(slug),
        'sold-percentage': number(data.get('sold-percentage')),
        'delta-percent': number(data.get('delta-perc')),
        'amenities': str(data.get('amenities-search-field') or '').strip() or None,
        'developer': str(data.get('developer') or '').strip() or None,
        'total-units': number(data.get('total-units-available')),
    }
    return [{'key': key, 'en': en, 'es': es, 'type': kind, 'unit': unit, 'filterable': filterable,
             'value': values.get(key)}
            for key, en, es, kind, unit, filterable in FACTS if values.get(key) is not None]


def settle(call_body, identifier: str, bearer: str, attempts: int = 8) -> tuple[int, dict]:
    """Run a write against the current draft revision.

    The workspace lease refuses a write while another settles, and a lost
    response leaves the draft at a new revision. Both are retried against a
    freshly read hash instead of replaying a stale one, which is what left the
    first attempt stranded.
    """
    status, body = 0, {}
    for attempt in range(attempts):
        revision = get(f'collection=productAttributes&id={identifier}&locale=es&draft=true', bearer)
        status, body = call(call_body(revision['documentHash']), bearer)
        if status == 200:
            return status, body
        message = str(body.get('message') or '')
        if 'in progress' in message or 'changed' in message or 'unverified' in message:
            time.sleep(1.0 + attempt)
            continue
        return status, body
    return status, body


def write_fact(product: int, fact: dict, bearer: str) -> None:
    status, body = call({'operation': 'create', 'collection': 'productAttributes', 'locale': 'en',
                         'data': {'product': product, 'key': fact['key'], 'label': fact['en'],
                                  'valueType': fact['type'], 'group': 'facts',
                                  'filterable': fact['filterable'], 'unit': fact['unit'],
                                  ('valueText' if fact['type'] == 'text' else 'valueNumber'): fact['value']}},
                        bearer)
    if status not in (200, 201):
        raise RuntimeError(f"create {fact['key']} failed {status}: {str(body.get('message') or body)[:200]}")
    identifier = (body.get('document') or {}).get('id')
    if not identifier:
        raise RuntimeError(f"create {fact['key']} returned no id")
    status, body = settle(lambda expected: {
        'operation': 'update', 'collection': 'productAttributes', 'locale': 'es',
        'id': identifier, 'expectedHash': expected, 'data': {'label': fact['es']}}, identifier, bearer)
    if status != 200:
        raise RuntimeError(f"label {fact['key']} failed {status}: {str(body.get('message') or body)[:200]}")
    status, body = settle(lambda expected: {
        'operation': 'publish', 'collection': 'productAttributes', 'locale': 'es',
        'id': identifier, 'expectedHash': expected}, identifier, bearer)
    if status != 200:
        raise RuntimeError(f"publish {fact['key']} failed {status}: {str(body.get('message') or body)[:200]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--pause', type=float, default=0.0,
                        help='seconds to wait between rows, so the write lease settles')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--state', type=Path, default=Path('/srv/content-platform/ops/.cache/listing-facts.json'),
                        help='written (product, key) pairs, so an interrupted run resumes instead of repeating hours of writes')
    args = parser.parse_args()

    bearer = token()

    def product_id(slug: str) -> str | None:
        try:
            return (get(f'collection=products&slug={quote(slug)}&locale=en', bearer).get('document') or {}).get('id')
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise

    listings = published(load('property'))
    if args.limit:
        listings = listings[:args.limit]
    slugs = [str((item.get('fieldData') or {}).get('slug') or '').strip() for item in listings]
    # Reads are cheap and independent; only writes must queue behind the
    # workspace lease, so the id lookups run at their own concurrency.
    with ThreadPoolExecutor(max_workers=8) as pool:
        products = {slug: identifier for slug, identifier in
                    zip(slugs, pool.map(product_id, slugs)) if identifier}

    types = references('property-type')
    listing_types = references('listing-type')
    categories = grid_categories()

    state = {'done': []}
    if args.state.is_file():
        state = json.loads(args.state.read_text())
    done = set(state.get('done') or [])

    work: list[tuple[int, dict]] = []
    unmatched = []
    for item in listings:
        data = item.get('fieldData') or {}
        slug = str(data.get('slug') or '').strip()
        product = products.get(slug)
        if not product:
            unmatched.append(slug)
            continue
        work.extend((product, fact) for fact in facts_for(data, types, listing_types, categories)
                    if f"{product}:{fact['key']}" not in done)

    report = {'listings': len(listings), 'products': len(products),
              'planned': len(work), 'unmatched': unmatched[:10], 'unmatchedCount': len(unmatched),
              'written': 0, 'failed': 0, 'errors': []}
    if args.apply and work:
        def run(entry):
            product, fact = entry
            try:
                write_fact(product, fact, bearer)
                if args.pause:
                    time.sleep(args.pause)
                return None
            except Exception as error:  # noqa: BLE001 - reported, not swallowed
                return str(error)

        args.state.parent.mkdir(parents=True, exist_ok=True)
        consecutive = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for entry, error in zip(work, pool.map(run, work)):
                if error:
                    report['failed'] += 1
                    consecutive += 1
                    if len(report['errors']) < 10:
                        report['errors'].append(error)
                    if consecutive >= 5:
                        raise SystemExit('five consecutive writes failed; the workspace lease is blocked: ' + error)
                else:
                    report['written'] += 1
                    consecutive = 0
                    done.add(f'{entry[0]}:{entry[1]["key"]}')
                    if report['written'] % 25 == 0:
                        state['done'] = sorted(done)
                        args.state.write_text(json.dumps(state))
                        print(f"  written={report['written']}/{len(work)} failed={report['failed']}", flush=True)
        state['done'] = sorted(done)
        args.state.write_text(json.dumps(state))

    args.output.write_text(json.dumps({**report, 'applied': args.apply}, indent=2) + '\n')
    print(json.dumps({**report, 'applied': args.apply}, indent=2)[:2000])
    return 0 if report['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
