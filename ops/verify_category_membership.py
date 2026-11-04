#!/usr/bin/env python3
"""Reconcile Casamigo category membership against the rendered collection pages.

Membership is not stored in the source. Each collection carries filter criteria
and the page renders the matching products. The predicate below was derived from
the live rendered grids for all twelve collections (see --truth) and reproduces
every one of them exactly:

    published (not archived, not draft)
    city        == collection.city
    region      == collection.region            (when set)
    delivery    == collection.delivery-2        (when set, case-insensitive)
    price-min  <= product.default-price-min
    product.default-price-min < price-2         (strict upper bound)
    property type is NOT a filter

Read-only: it never writes to Payload, Webflow or the site.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def price(value):
    if value in (None, ''):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def matches(product: dict, category: dict) -> bool:
    """The verified membership predicate for one product/category pair."""
    fields = product.get('fieldData') or product
    category = category.get('fieldData') or category
    if product.get('isArchived') or product.get('isDraft'):
        return False
    if category.get('city') and fields.get('city-2') != category['city']:
        return False
    if category.get('region') and fields.get('region') != category['region']:
        return False
    delivery = category.get('delivery-2')
    if delivery and str(fields.get('delivery-status-text') or '').strip().lower() != str(delivery).strip().lower():
        return False
    lowest = price(fields.get('default-price-min'))
    floor = price(category.get('price-min')) or 0
    ceiling = price(category.get('price-2')) or 0
    if floor or ceiling:
        if lowest is None:
            return False
        if floor and lowest < floor:
            return False
        if ceiling and lowest >= ceiling:
            return False
    return True


def matrix(products: list[dict], categories: list[dict], truth: dict | None = None) -> dict:
    rows = []
    for category in categories:
        slug = (category.get('fieldData') or category)['slug']
        predicted = sorted({
            (product.get('fieldData') or product)['slug']
            for product in products
            if (product.get('fieldData') or product).get('slug') and matches(product, category)
        })
        row = {'slug': slug, 'predicted': len(predicted), 'members': predicted}
        if truth is not None:
            observed = sorted(truth[slug]['slugs'])
            row.update({
                'observed': len(observed),
                'missing': sorted(set(observed) - set(predicted)),
                'extra': sorted(set(predicted) - set(observed)),
                'exact': observed == predicted,
            })
        rows.append(row)
    return {'rows': rows,
            'exact': sum(1 for row in rows if row.get('exact')),
            'total': len(rows)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', type=Path, default=Path('/mnt/storage/casamigo-export/latest'))
    parser.add_argument('--truth', type=Path, help='JSON of rendered membership per collection slug')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cms = args.export / 'cms'
    products = json.loads((cms / 'property.items.json').read_text(encoding='utf-8'))
    categories = json.loads((cms / 'collections.items.json').read_text(encoding='utf-8'))
    truth = json.loads(args.truth.read_text(encoding='utf-8')) if args.truth else None
    result = matrix(products, categories, truth)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    for row in result['rows']:
        if 'exact' in row:
            print(f"{row['slug'][:52]:52} observed={row['observed']:3} predicted={row['predicted']:3} exact={row['exact']}")
        else:
            print(f"{row['slug'][:52]:52} predicted={row['predicted']:3}")
    if truth:
        print(f"exact {result['exact']}/{result['total']}")
    return 0 if truth is None or result['exact'] == result['total'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
