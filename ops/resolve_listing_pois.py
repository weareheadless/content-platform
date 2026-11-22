#!/usr/bin/env python3
"""Resolve every neighbourhood POI to coordinates once, then never again.

The listing map draws one pin per point of interest. Resolving those pins in the
browser means a billed Google Places request per place per visitor, which is
both slow and open-ended. This script moves that work to one durable pass:

* the catalogue already carries the canonical ``query_place_id`` for 100% of
  POIs, so each place is a Place Details lookup rather than a text search;
* 868 distinct places cover 2,993 references, so dedupe removes 71% of calls;
* every result is written to a SQLite cache that survives restarts, so a second
  run and every later re-push costs no Google request at all;
* the resolved coordinate is stored with the POI itself, which lets the page
  draw its pins with no Places call on any visit.

Only a place missing from the cache is ever requested. ``--refresh`` is the one
way to spend again, for a place whose coordinates are known to have moved.

Dry run by default; ``--apply`` writes the cached coordinates into Payload.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, '/srv/content-platform')

from ops.push_listing_preview import (  # noqa: E402
    EXPORT,
    MCP_DB,
    attribute,
    existing_attribute,
    exported_listings,
    points_of_interest,
    settled,
    token,
)

CACHE_DB = Path('/srv/content-platform/ops/.cache/poi-places.db')
ENV_FILE = Path('/srv/content-platform/reaiupdate/.env')
DETAILS_URL = 'https://maps.googleapis.com/maps/api/place/details/json'
USER_AGENT = 'Casamigo-POI/1.0'
# Place Details on a field mask this small is billed once per requested place
# and the cache makes that a one-time cost for the whole catalogue.
FIELDS = 'place_id,name,formatted_address,geometry/location'


def api_key() -> str:
    """The key that is actually authorised for Places, never a guess.

    The host keeps several Google keys; only the geocoding profile has Place
    Details enabled, so the name is explicit rather than "first GOOGLE_* var".
    """
    from_env = os.getenv('GOOGLE_GEOCODING_API_KEY')
    if from_env:
        return from_env.strip()
    for line in ENV_FILE.read_text().splitlines():
        if line.startswith('GOOGLE_GEOCODING_API_KEY='):
            return line.split('=', 1)[1].strip().strip('"').strip("'")
    raise SystemExit('GOOGLE_GEOCODING_API_KEY is not configured')


def open_cache() -> sqlite3.Connection:
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(CACHE_DB)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS places (
            place_id    TEXT PRIMARY KEY,
            name        TEXT,
            address     TEXT,
            latitude    REAL,
            longitude   REAL,
            resolved_at TEXT NOT NULL,
            source      TEXT NOT NULL
        )
        """
    )
    # A place Google reports as gone must not be retried on every run: each
    # retry is a billed request that cannot succeed.
    columns = {row[1] for row in connection.execute('PRAGMA table_info(places)')}
    if 'missing_at' not in columns:
        connection.execute('ALTER TABLE places ADD COLUMN missing_at TEXT')
    connection.execute('CREATE INDEX IF NOT EXISTS places_name ON places(name)')
    connection.commit()
    return connection


def cached(connection: sqlite3.Connection, place_id: str) -> dict | None:
    row = connection.execute(
        'SELECT name, address, latitude, longitude FROM places WHERE place_id = ?',
        (place_id,),
    ).fetchone()
    if not row or row[2] is None or row[3] is None:
        return None
    return {'name': row[0] or '', 'address': row[1] or '', 'lat': row[2], 'lng': row[3]}


def lookup(place_id: str, key: str) -> tuple[str, dict | None]:
    """One Place Details request, for a place the cache has never seen."""
    query = urllib.parse.urlencode({'place_id': place_id, 'fields': FIELDS, 'key': key})
    request = urllib.request.Request(f'{DETAILS_URL}?{query}', headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except (urllib.error.HTTPError, OSError, ValueError):
        return 'transient', None
    status = payload.get('status')
    if status == 'OVER_QUERY_LIMIT':
        raise RuntimeError('Place Details quota is exhausted; stopping instead of burning requests')
    if status != 'OK':
        return str(status), None
    result = payload.get('result') or {}
    location = (result.get('geometry') or {}).get('location') or {}
    latitude, longitude = location.get('lat'), location.get('lng')
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return 'no-location', None
    return 'OK', {
        'name': str(result.get('name') or ''),
        'address': str(result.get('formatted_address') or ''),
        'lat': float(latitude),
        'lng': float(longitude),
    }


def store_missing(connection: sqlite3.Connection, place_id: str, status: str) -> None:
    connection.execute(
        'INSERT OR IGNORE INTO places (place_id, name, address, resolved_at, source, missing_at) '
        'VALUES (?, NULL, NULL, ?, ?, ?)',
        (place_id, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), f'missing:{status}',
         time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())),
    )
    connection.commit()


def store(connection: sqlite3.Connection, place_id: str, resolved: dict, source: str) -> None:
    connection.execute(
        'INSERT OR REPLACE INTO places (place_id, name, address, latitude, longitude, resolved_at, source) '
        'VALUES (?, ?, ?, ?, ?, ?, ?)',
        (place_id, resolved['name'], resolved['address'], resolved['lat'], resolved['lng'],
         time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), source),
    )
    connection.commit()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--refresh', action='store_true',
                        help='re-request places already cached; spends one billed lookup each')
    parser.add_argument('--limit', type=int, default=0,
                        help='stop after this many billed lookups, to bound spend on a first run')
    parser.add_argument('--output', type=Path,
                        default=Path('/srv/content-platform/ops/.cache/poi-resolution-report.json'))
    args = parser.parse_args()

    listings = exported_listings()
    connection = open_cache()
    key = api_key()

    # One pass over the catalogue collects the distinct places; the same place
    # appears in many listings, so this is where the 71% saving comes from.
    wanted: dict[str, dict] = {}
    per_listing: dict[str, list[dict]] = {}
    for slug, data in sorted(listings.items()):
        pois = points_of_interest(str(data.get('neighborhood-html') or ''))
        if not pois:
            continue
        per_listing[slug] = pois
        for poi in pois:
            place_id = poi.get('place_id') or ''
            if place_id and place_id not in wanted:
                wanted[place_id] = poi

    def settled_previously(place_id: str) -> bool:
        row = connection.execute(
            'SELECT missing_at FROM places WHERE place_id = ?', (place_id,)).fetchone()
        return bool(row and row[0])

    missing = [pid for pid in wanted
               if args.refresh or (cached(connection, pid) is None and not settled_previously(pid))]
    cached_before = len(wanted) - len(missing)
    print(f'listings with POIs : {len(per_listing)}')
    print(f'distinct places    : {len(wanted)}')
    print(f'already cached     : {cached_before}')
    print(f'to resolve         : {len(missing)}')
    if args.limit:
        missing = missing[:args.limit]
        print(f'limited this run   : {len(missing)}')

    spent = 0
    failed = 0
    for index, place_id in enumerate(missing, start=1):
        try:
            status, resolved = lookup(place_id, key)
        except RuntimeError as error:
            print(f'stopping: {error}', file=sys.stderr)
            break
        spent += 1
        if resolved:
            store(connection, place_id, resolved, 'place_details')
        else:
            failed += 1
            # A definite miss is permanent; a transient failure is retried later.
            if status not in ('transient',):
                store_missing(connection, place_id, status)
        if index % 50 == 0:
            print(f'  resolved {index}/{len(missing)} (failed {failed})', flush=True)

    report = {'listings': len(per_listing), 'places': len(wanted),
              'cachedBefore': cached_before, 'requested': spent,
              'failed': failed, 'applied': args.apply, 'updated': 0}

    if args.apply:
        bearer = token()
        for slug, pois in per_listing.items():
            enriched = []
            for poi in pois:
                point = cached(connection, poi.get('place_id') or '')
                item = dict(poi)
                if point:
                    item['lat'] = round(point['lat'], 6)
                    item['lng'] = round(point['lng'], 6)
                    item['address'] = point['address']
                enriched.append(item)
            resolved_count = sum(1 for item in enriched if 'lat' in item)
            product = (__import__('ops.push_listing_preview', fromlist=['read']).read(
                f'/api/workspace/content?collection=products&slug={urllib.parse.quote(slug)}&locale=en',
                bearer).get('document') or {})
            product_id = product.get('id')
            if not product_id:
                continue
            identifier = existing_attribute(product_id, 'neighbourhood-pois', bearer)
            payload = json.dumps(enriched, ensure_ascii=False)
            if identifier is None:
                attribute(product_id, 'neighbourhood-pois', 'Neighbourhood points of interest',
                          'Puntos de interés del barrio', payload, None, bearer)
            else:
                status, body = settled(
                    {'operation': 'update', 'collection': 'productAttributes', 'locale': 'en',
                     'id': identifier, 'data': {'valueText': payload}},
                    identifier, bearer, 'productAttributes', 'en')
                if status != 200:
                    raise RuntimeError(f'{slug} pois update: {status} {str(body)[:160]}')
                status, body = settled(
                    {'operation': 'publish', 'collection': 'productAttributes', 'locale': 'en',
                     'id': identifier}, identifier, bearer, 'productAttributes', 'en')
                if status != 200:
                    raise RuntimeError(f'{slug} pois publish: {status} {str(body)[:160]}')
            report['updated'] += 1
            if report['updated'] % 25 == 0:
                print(f"  written {report['updated']}/{len(per_listing)} (last {slug}: {resolved_count} pins)",
                      flush=True)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
