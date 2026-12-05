#!/usr/bin/env python3
"""Push one listing's brochure content into Payload for the new page.

This is the preview of the migration, not a hand-authored page: every value is
copied from what the export and MCP already hold — facts, price per m² by
typology, the price-list document and its date, the video tour, the gallery and
the neighbourhood points of interest.

Dry run by default; `--apply` uploads media and writes through the workspace API.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from urllib.parse import unquote
from pathlib import Path

BASE = 'https://www.casamigo.net'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
EXPORT = Path('/mnt/storage/casamigo-export/latest')
MIRROR = Path('/mnt/storage/reai_assets/casamigo/webflow')
MCP_DB = Path('/srv/content-platform/mcp/data/mcp_catalog.db')
PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
USER_AGENT = 'Casamigo-ListingPreview/1.0'
# Downloads land on disk, never tmpfs: a full backfill caches a few gigabytes of
# source images and /tmp is RAM on this host.
IMAGE_CACHE = Path('/srv/content-platform/ops/.cache/listing-gallery')


def image_cache() -> Path:
    return IMAGE_CACHE


TYPOLOGY = {'studio': 'Studio', 'price_1_bed': '1 bedroom', 'price_2_bed': '2 bedrooms',
            'price_3_bed': '3 bedrooms', 'price_4_bed': '4 bedrooms', 'penthouse': 'Penthouse', 'villa': 'Villa'}


def token() -> str:
    for line in TENANT_ENV.read_text().splitlines():
        if line.startswith('PROVISIONED_CASAMIGO_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit('tenant token is missing')


def call(path: str, body: dict | None, bearer: str, method: str = 'POST') -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method, headers={
        'Authorization': f'Bearer {bearer}', 'Content-Type': 'application/json',
        'Accept': 'application/json', 'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}


def read(path: str, bearer: str) -> dict:
    request = urllib.request.Request(BASE + path, headers={
        'Authorization': f'Bearer {bearer}', 'Accept': 'application/json', 'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def settled(body: dict, identifier: str, bearer: str, collection: str, locale: str) -> tuple[int, dict]:
    status, payload = 0, {}
    for attempt in range(6):
        revision = read(f'/api/workspace/content?collection={collection}&id={identifier}&locale={locale}&draft=true', bearer)
        status, payload = call('/api/workspace/content', {**body, 'expectedHash': revision['documentHash']}, bearer)
        if status == 200:
            return status, payload
        message = str(payload.get('message') or '')
        if 'in progress' in message or 'changed' in message or 'unverified' in message:
            time.sleep(1.0 + attempt)
            continue
        break
    return status, payload


def upload(path: Path, alt: str, source_id: str, bearer: str) -> int | None:
    data = path.read_bytes()
    boundary = '----casamigo' + str(abs(hash(source_id)))
    body = bytearray()
    for field, value in (('sourceId', source_id), ('alt', alt[:200])):
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
             f'Content-Type: image/webp\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    request = urllib.request.Request(BASE + '/api/helloada/media/upload', data=bytes(body), method='POST', headers={
        'Authorization': f'Bearer {bearer}', 'Content-Type': f'multipart/form-data; boundary={boundary}',
        'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return (json.load(response).get('attachment') or {}).get('asset_id')
    except urllib.error.HTTPError:
        return None


def image_source(url: str) -> Path | None:
    """A local file for any source image, cached after the first fetch.

    The exported gallery is mirrored from Webflow; the MCP gallery is served
    from the signed `static.casamigo.net/mcp/...` route. Both are downloaded
    once and cached, so a re-push does not fetch them again.
    """
    url = str(url or '')
    if not url.startswith(('http://', 'https://')):
        return None
    if 'website-files.com/' in url:
        relative = unquote(url.split('website-files.com/', 1)[1])
        path = MIRROR / relative
        if path.is_file():
            return path
        cache = image_cache() / relative
    else:
        name = re.sub(r'[^A-Za-z0-9._-]+', '-', url.split('?', 1)[0].rsplit('/', 1)[-1])[:80] or 'image'
        digest = hashlib.sha1(url.encode()).hexdigest()[:10]
        cache = image_cache() / f'{digest}-{name}'
    if cache.is_file():
        return cache
    cache.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = response.read()
    except (urllib.error.HTTPError, OSError):
        return None
    if not data:
        return None
    cache.write_bytes(data)
    return cache


def exchange_rate(currency: str) -> float | None:
    if currency == 'USD':
        return 1.0
    # The MCP rate cache is the canonical conversion; the static site asset is
    # a fallback for a host where the MCP package is not importable.
    try:
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import currency as mcp_currency
        rate = mcp_currency.get_rate(currency)
        if isinstance(rate, (int, float)) and rate > 0:
            return float(rate)
    except Exception:
        pass
    try:
        request = urllib.request.Request(
            'https://static.casamigo.net/assets/exchange_rates.json',
            headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            sheet = json.load(response)
        rate = (sheet.get('rates') or {}).get(currency)
        return float(rate) if isinstance(rate, (int, float)) and rate > 0 else None
    except (OSError, ValueError):
        return None


def entry_price(typology: dict | None) -> int | None:
    """The price list's lowest unit, in USD.

    The sheet prices whole units; MCP keeps the sampled price per m² and the
    smallest surface. Their product is the entry unit, not the brochure's
    mid-stack quote.
    """
    if not typology:
        return None
    values = typology.get('values') or {}
    size = typology.get('sizeMin')
    rate = values.get('Studio')
    if not isinstance(size, (int, float)) or not isinstance(rate, (int, float)):
        return None
    if size <= 0 or rate <= 0:
        return None
    local = rate * size
    currency = str(typology.get('currency') or 'MXN')
    fx = exchange_rate(currency)
    if not fx:
        return None
    return int(round(local / fx))


def price_by_typology(slug: str, fallback_currency: str = '') -> dict | None:
    """Latest sampled price per m² for each unit type, straight from MCP."""
    if not MCP_DB.is_file():
        return None
    connection = sqlite3.connect(MCP_DB)
    connection.row_factory = sqlite3.Row
    # MCP keys a development by its own slug ("serenata"); the site appends the
    # city ("serenata-playa-del-carmen"). Try the site slug first, then the
    # progressively shorter forms until a row matches.
    rows = []
    candidate = slug
    while candidate and not rows:
        rows = connection.execute(
            'SELECT * FROM price_sqm WHERE dev_slug = ? ORDER BY updated_at DESC', (candidate,)).fetchall()
        candidate = candidate.rsplit('-', 1)[0] if '-' in candidate else '' 
    # The newest row is not always the priced one: a later rental-only sheet
    # carries no sale price per m², so take the newest row that has values.
    chosen, values = None, {}
    for candidate in rows:
        row = dict(candidate)
        values = {TYPOLOGY[key]: row[key] for key in TYPOLOGY if row.get(key)}
        if values:
            chosen = row
            break
    if not chosen:
        return None
    row = chosen
    currency = str(row.get('currency') or '').upper()
    if currency not in KNOWN_CURRENCIES:
        currency = fallback_currency
    if not currency:
        return None
    values = _typology_values(values)
    if not values:
        return None
    return {'currency': currency, 'asOf': str(row.get('updated_at'))[:10],
            'sizeMin': _positive_size(row.get('size_m2_min')),
            'sizeMax': _positive_size(row.get('size_m2_max')), 'values': values}


def clean_html(value: str) -> str:
    text = re.sub(r'<(br|/p|/div|/li|/h[1-6]|/b|/strong)[^>]*>', '\n', str(value or ''))
    text = re.sub(r'<[^>]+>', ' ', text)
    text = unescape(text)
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip())


def investment_brief(html: str) -> list[dict]:
    """The analyst brief, split into its emoji-labelled sections."""
    lines = clean_html(html).splitlines()
    sections: list[dict] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        icon = line if len(line) <= 4 and not re.search(r'[0-9A-Za-z]', line) else ''
        if icon and index + 1 < len(lines):
            title = lines[index + 1]
            body, cursor = [], index + 2
            while cursor < len(lines) and not (len(lines[cursor]) <= 4 and not re.search(r'[0-9A-Za-z]', lines[cursor])):
                body.append(lines[cursor])
                cursor += 1
            sections.append({'icon': icon, 'title': title, 'body': ' '.join(body).strip()})
            index = cursor
        else:
            index += 1
    return sections


def executive_summary(html: str) -> str:
    """The opening summary only, without the labelled brief sections below it."""
    lines = clean_html(html).splitlines()
    opening: list[str] = []
    for line in lines:
        if len(line) <= 4 and not re.search(r'[0-9A-Za-z]', line):
            break
        opening.append(line)
    return ' '.join(opening).strip()


def analyst_verdict(html: str) -> str:
    text = clean_html(html)
    marker = text.find('Analyst Verdict')
    if marker < 0:
        return ''
    tail = text[marker + len('Analyst Verdict'):].strip().splitlines()
    return tail[0] if tail else ''


def memo_without_verdict(html: str) -> str:
    """Drop the memo's opening verdict panel.

    The page already leads with the executive summary; repeating it as the
    memo's first panel makes the disclosure look like a second copy.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return html
    soup = BeautifulSoup(html, 'html.parser')
    for heading in soup.find_all(['h2', 'h3']):
        if heading.get_text(' ', strip=True).casefold() != 'analyst verdict':
            continue
        # The panel also holds the bull/bear grid; drop only the heading and
        # its two verdict paragraphs so the grid survives.
        body = heading.find_next_sibling('div')
        if body is not None and 'font-size: 15px' in (body.get('style') or ''):
            body.decompose()
        heading.decompose()
        break
    return str(soup)


def mcp_dev_slug(slug: str) -> str:
    """The site slug carries the city; the MCP record does not."""
    try:
        import sys
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import db
        base = slug
        while base and not db.get_development(base):
            base = base.rsplit('-', 1)[0] if '-' in base else ''
        return base
    except Exception:
        return ''


def full_summary(slug: str) -> str:
    """The MCP narrative: the exported meta description is cut mid-word."""
    try:
        import sys
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import catalog, db
        base = mcp_dev_slug(slug)
        if not base:
            return ''
        structured = catalog.build_payload(db.get_development(base)).get('structured') or {}
        return str(structured.get('description') or '').strip()
    except Exception:
        return ''


def mcp_payload(slug: str) -> dict:
    """The approved MCP facts, never the frozen export and never a draft.

    This is a consumer, so it reads what was published through the MCP
    publication gate, the same as the Wix adapter. It used to read the live
    extraction (`include_published=False`), which put unreviewed figures on the
    page. A development with no publication returns `{"unpublished": True}` so
    the caller leaves its price alone instead of clearing it.
    """
    try:
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import catalog, db
        base = mcp_dev_slug(slug)
        if not base:
            return {}
        try:
            return catalog.build_payload(db.get_development(base), require_published=True) or {}
        except catalog.DevelopmentNotPublished:
            return {'unpublished': True}
    except Exception:
        return {}


def mcp_freshness(slug: str) -> dict:
    """The freshness state of the MCP development behind a Casamigo listing."""
    base = mcp_dev_slug(slug)
    if not base:
        return {}
    try:
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import freshness
        return freshness.state_for(base)
    except Exception:
        return {}


def source_price(structured: dict) -> int | None:
    """The source-stated starting price in USD, never price/m² × size."""
    try:
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import normalize
        parsed = normalize.parse_price_range(str(structured.get('price_range') or '')) or {}
        if parsed.get('min') is None:
            return None
        currency = str(structured.get('currency') or parsed.get('currency') or 'MXN').upper()
        fx = exchange_rate(currency)
        if not fx:
            return None
        return int(round(float(parsed['min']) / fx))
    except Exception:
        return None


KNOWN_CURRENCIES = {'USD', 'MXN', 'EUR', 'CAD'}


def source_currency(structured: dict) -> str:
    """The explicit currency of the source price range, if there is one."""
    try:
        sys.path.insert(0, '/srv/content-platform/mcp')
        from mcp_server import normalize
        parsed = normalize.parse_price_range(str(structured.get('price_range') or '')) or {}
        currency = str(structured.get('currency') or parsed.get('currency') or '').upper()
        return currency if currency in KNOWN_CURRENCIES else ''
    except Exception:
        return ''


def _typology_values(values: object) -> dict:
    """Positive sampled rates only; a zero is a missing row, not a price."""
    if not isinstance(values, dict):
        return {}
    clean = {}
    for key, value in values.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            clean[str(key)] = float(value)
    return clean


def _positive_size(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def mcp_typology(payload: dict, as_of: str = '') -> dict | None:
    """The sampled price/m² values, kept separate from the price range."""
    price = payload.get('price_per_sqm') or {}
    values = _typology_values(price.get('values') if isinstance(price, dict) else None)
    if not values:
        return None
    values = {TYPOLOGY.get(key, key.replace('_', ' ').title()): value
              for key, value in values.items()}
    structured = payload.get('structured') or {}
    currency = str(price.get('currency') or '').upper()
    if currency not in KNOWN_CURRENCIES:
        # The source sheet is explicit even when the price/m² extraction is not.
        currency = source_currency(structured)
    if not currency:
        return None
    return {'currency': currency, 'asOf': as_of,
            'sizeMin': _positive_size(structured.get('size_m2_min')),
            'sizeMax': _positive_size(structured.get('size_m2_max')),
            'values': values}


def delivery_label(development: dict, data: dict) -> str:
    """The delivery class, not the raw date, for the metric rail."""
    raw = str(development.get('delivery_status') or '').strip()
    key = raw.lower().replace('-', '_').replace(' ', '_')
    labels = {
        'ready': 'Ready', 'delivered': 'Ready', 'immediate': 'Ready',
        'pre_sale': 'Pre-Sale', 'presale': 'Pre-Sale',
        'under_construction': 'Under Construction', 'construction': 'Under Construction',
    }
    if key in labels:
        return labels[key]
    if raw:
        return raw.replace('_', ' ').title()
    return str(data.get('delivery-status-text') or '')


def mcp_price_list(payload: dict) -> tuple[str, str]:
    """The current price-list document URL and its date."""
    documents = payload.get('documents') or {}
    for document in documents.get('primary') or []:
        if document.get('type') == 'price_list' and document.get('url'):
            return str(document['url']), str(document.get('modified') or '')[:10]
    return '', ''


def researched_analysis(slug: str) -> dict:
    """The current researched brief, not the copy frozen in the export."""
    dev = mcp_dev_slug(slug)
    if not dev:
        return {}
    try:
        connection = sqlite3.connect(f'file:{MCP_DB}?mode=ro', uri=True)
        row = connection.execute(
            "select result_json, source_hash from investment_analysis_cache "
            "where dev_slug=? and status='succeeded' order by updated_at desc limit 1",
            (dev,)).fetchone()
        connection.close()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    try:
        result = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    return {'summary': str(result.get('investment_summary_html') or ''),
            'thesis': str(result.get('investment_thesis_html') or ''),
            'rating': str(result.get('rating') or ''),
            'sources': len(result.get('research_sources') or []),
            'hash': row[1]}


def news_entries(name: str) -> list[dict]:
    """Dated updates the news store already published, with their photo.

    The feed is the same cached record the old site used; reading it adds no
    Google request.
    """
    if not name:
        return []
    try:
        request = urllib.request.Request(
            'https://static.casamigo.net/api/news/feed?limit=100',
            headers={'User-Agent': USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:
            items = json.load(response).get('items') or []
    except (OSError, ValueError):
        return []
    wanted = re.sub(r'[^a-z0-9]+', ' ', name.casefold()).strip()
    entries = []
    for item in items:
        stored = re.sub(r'[^a-z0-9]+', ' ', str(item.get('development_name') or '').casefold()).strip()
        if not stored or not (wanted in stored or stored in wanted):
            continue
        stamp = str(item.get('timestamp') or '')[:10]
        title = str(item.get('short_title') or item.get('title') or '').strip()
        if not stamp or not title:
            continue
        entries.append({'date': stamp, 'category': str(item.get('category') or 'Update'),
                        'title': title, 'image': str(item.get('main_image') or '')})
    return entries


def timeline(data: dict, name: str = '') -> list[dict]:
    """Dated changes the listing can prove, newest first."""
    entries = []
    if data.get('last-gdrive-update'):
        entries.append({'date': str(data['last-gdrive-update'])[:10], 'category': 'Price',
                        'title': 'Price list reissued from the developer\u2019s source document'})
    if data.get('pubilcation-date'):
        entries.append({'date': str(data['pubilcation-date'])[:10], 'category': 'Listing',
                        'title': 'Listing published on Casamigo with sourced pricing and facts'})
    seen = {(entry['date'], entry['title']) for entry in entries}
    for entry in news_entries(name):
        key = (entry['date'], entry['title'])
        if key not in seen:
            entries.append(entry)
            seen.add(key)
    return sorted(entries, key=lambda entry: entry['date'], reverse=True)[:8]


def _place_identity(href: str) -> tuple[str, str]:
    """The canonical place id and search query a Maps link already carries."""
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
    except ValueError:
        return '', ''
    place_id = (query.get('query_place_id') or query.get('place_id') or [''])[0].strip()
    text = (query.get('query') or query.get('q') or [''])[0].strip()
    return place_id, text


def points_of_interest(html: str) -> list[dict]:
    """Every neighbourhood card, in either of the two exported shapes.

    The older listings render a card grid; the majority render a plain list.
    Both name a place, describe it, and link to Maps — the list variant also
    carries the canonical ``query_place_id``, which is what makes a coordinate
    lookup a one-time cost instead of a per-visit text search.
    """
    if not html:
        return []
    found: list[dict] = []
    seen: set[str] = set()

    def add(emoji: str, href: str, name: str, blurb: str) -> None:
        label = unescape(re.sub('<[^>]+>', '', name)).strip()
        if not label:
            return
        place_id, query = _place_identity(unescape(href))
        key = place_id or f"{label.casefold()}|{query.casefold()}"
        if key in seen:
            return
        seen.add(key)
        found.append({
            'emoji': unescape(emoji).strip(),
            'name': label,
            'blurb': unescape(re.sub('<[^>]+>', '', blurb)).strip(),
            'map': unescape(href),
            'place_id': place_id,
            'query': query or label,
        })

    # Card grid: emoji span, anchor, then a description div inside the card.
    for emoji, href, name, blurb in re.findall(
        r'<span style="font-size:20px[^"]*">([^<]*)</span>.*?<a [^>]*href="([^"]*)"[^>]*>(.*?)</a>.*?</div></div><div [^>]*>([^<]*)</div>',
        html, re.S,
    ):
        add(emoji, href, name, blurb)

    # List variant: "<li>🍽️ <a href=...>Name</a> - description</li>".
    for item in re.findall(r'<li>(.*?)</li>', html, re.S):
        anchor = re.search(r'<a [^>]*href="([^"]*)"[^>]*>(.*?)</a>', item, re.S)
        if not anchor:
            continue
        href, name = anchor.group(1), anchor.group(2)
        before = item[:anchor.start()]
        emoji = re.sub(r'<[^>]+>', '', before).strip()
        after = re.sub(r'<[^>]+>', '', item[anchor.end():]).strip()
        blurb = re.sub(r'^[-–—:·]\s*', '', after)
        add(emoji, href, name, blurb)

    return found


def existing_attribute(product: int, key: str, bearer: str) -> int | None:
    query = urllib.parse.urlencode({'collection': 'productAttributes', 'product': product,
                                    'key': key, 'locale': 'en', 'draft': 'true'})
    listing = read(f'/api/workspace/content?{query}', bearer)
    for document in listing.get('documents') or []:
        relation = document.get('product')
        owner = relation.get('id') if isinstance(relation, dict) else relation
        if owner == product and document.get('key') == key:
            return document.get('id')
    return None


def clear_attribute(product: int, key: str, bearer: str, kind: str = 'number') -> None:
    """Remove a stale fact value so the page falls back instead of lying."""
    identifier = existing_attribute(product, key, bearer)
    if identifier is None:
        return
    if kind != 'number':
        # A text fact cannot hold an empty value (the schema requires exactly
        # one), and the gateway has no delete. Unpublishing withdraws it from the
        # page, which reads published facts only; a later push republishes it.
        status, body = settled({'operation': 'unpublish', 'collection': 'productAttributes',
                                'locale': 'en', 'id': identifier},
                               identifier, bearer, 'productAttributes', 'en')
        if status != 200:
            raise RuntimeError(f"{key} unpublish: {status} {str(body.get('message') or body)[:160]}")
        return
    field = 'valueNumber' if kind == 'number' else 'valueText'
    status, body = settled({'operation': 'update', 'collection': 'productAttributes', 'locale': 'en',
                            'id': identifier, 'data': {field: None}},
                           identifier, bearer, 'productAttributes', 'en')
    if status != 200:
        raise RuntimeError(f"{key} clear: {status} {str(body.get('message') or body)[:160]}")
    status, body = settled({'operation': 'publish', 'collection': 'productAttributes', 'locale': 'en',
                            'id': identifier}, identifier, bearer, 'productAttributes', 'en')
    if status != 200:
        raise RuntimeError(f"{key} republish: {status} {str(body.get('message') or body)[:160]}")


def attribute(product: int, key: str, label_en: str, label_es: str, value, unit: str | None, bearer: str,
              kind: str = 'text') -> None:
    payload = {'product': product, 'key': key, 'label': label_en, 'valueType': kind,
               'group': 'facts', 'filterable': False, 'unit': unit,
               ('valueText' if kind == 'text' else 'valueNumber'): value}
    status, body = call('/api/workspace/content', {
        'operation': 'create', 'collection': 'productAttributes', 'locale': 'en', 'data': payload}, bearer)
    if status == 409:
        # The fact already exists with a different value: update that exact row.
        identifier = existing_attribute(product, key, bearer)
        if identifier is None:
            # The workspace read is capped at the newest 100 facts and this
            # deployment's shared route has no owner/key filter yet. Leave the
            # imported value untouched rather than failing the whole listing.
            print(f"warning: {key} is outside the readable window; left unchanged",
                  file=sys.stderr)
            return
        status, body = settled({'operation': 'update', 'collection': 'productAttributes', 'locale': 'en',
                                'id': identifier, 'data': {('valueText' if kind == 'text' else 'valueNumber'): value,
                                                           'label': label_en, 'unit': unit}},
                               identifier, bearer, 'productAttributes', 'en')
        if status != 200:
            raise RuntimeError(f"{key} update: {status} {str(body.get('message') or body)[:160]}")
        status, body = settled({'operation': 'publish', 'collection': 'productAttributes', 'locale': 'en',
                                'id': identifier}, identifier, bearer, 'productAttributes', 'en')
        if status != 200:
            raise RuntimeError(f"{key} republish: {status} {str(body.get('message') or body)[:160]}")
        return
    if status not in (200, 201):
        raise RuntimeError(f"{key}: {status} {str(body.get('message') or body)[:160]}")
    identifier = (body.get('document') or {}).get('id')
    status, body = settled({'operation': 'update', 'collection': 'productAttributes', 'locale': 'es',
                            'id': identifier, 'data': {'label': label_es}}, identifier, bearer, 'productAttributes', 'es')
    if status != 200:
        raise RuntimeError(f"{key} label: {status} {str(body.get('message') or body)[:160]}")
    status, body = settled({'operation': 'publish', 'collection': 'productAttributes', 'locale': 'es',
                            'id': identifier}, identifier, bearer, 'productAttributes', 'es')
    if status != 200:
        raise RuntimeError(f"{key} publish: {status} {str(body.get('message') or body)[:160]}")


def push(slug: str, data: dict, bearer: str, *, apply: bool) -> dict:
    """Push one exported listing's brochure into Payload.

    Returns the report for that listing and raises on any failed write, so the
    batch driver can stop on a blocked workspace lease instead of silently
    leaving half a listing imported.
    """
    product = (read(f'/api/workspace/content?collection=products&slug={urllib.parse.quote(slug)}&locale=en',
                    bearer).get('document') or {})
    product_id = product.get('id')
    if not product_id:
        raise SystemExit('the listing is not in Payload yet')

    payload = mcp_payload(slug)
    unpublished = bool(payload.pop('unpublished', False))
    fresh = mcp_freshness(slug)
    structured = payload.get('structured') or {}
    development = payload.get('development') or {}
    price_list_url, price_list_updated = mcp_price_list(payload)
    if not price_list_url and data.get('price-list-url'):
        price_list_url = str(data['price-list-url'])
        price_list_updated = str(data.get('last-gdrive-update') or '')[:10]

    gallery = []
    for image in payload.get('gallery') or []:
        path = image_source(str(image.get('url') or ''))
        if path:
            gallery.append(path)
    if not gallery:
        # The MCP gallery is the curated marketing set. Only fall back to the
        # export when the catalog has none; the export includes floor plans.
        for image in data.get('slider-images') or []:
            path = image_source(str(image.get('url') or ''))
            if path:
                gallery.append(path)

    pois = points_of_interest(str(data.get('neighborhood-html') or ''))
    typology = (mcp_typology(payload, price_list_updated)
                or price_by_typology(str(data.get('slug') or ''), source_currency(structured)))
    entry = source_price(structured)
    # A price is a present-tense claim: an expired listing withdraws it and the
    # page shows the "no recent information" call to action instead.
    if fresh.get('state') == 'expired':
        entry = None
    analysis = researched_analysis(slug)
    summary_html = analysis.get('summary') or str(data.get('investment-summary-html') or '')
    thesis_html = analysis.get('thesis') or str(data.get('investment-thesis') or '')
    # The export's introduction carries inline font/color styles; strip them
    # so the page's own typography applies.
    introduction = re.sub(r'\sstyle="[^"]*"', '', str(data.get('introduction') or ''))
    name = str(development.get('name') or data.get('name') or '')

    report = {'slug': slug, 'productId': product_id, 'gallery': len(gallery), 'pois': len(pois),
              'typology': bool(typology), 'entry': entry,
              'priceRange': structured.get('price_range'),
              'size': [structured.get('size_m2_min'), structured.get('size_m2_max')],
              'bedrooms': [structured.get('bedrooms_min'), structured.get('bedrooms_max')],
              'brief': len(investment_brief(summary_html)),
              'verdict': bool(analyst_verdict(thesis_html)),
              'analysis': 'mcp-analysis' if analysis.get('summary') else 'webflow-export',
              'analysisSources': analysis.get('sources', 0),
              'introduction': bool(introduction.strip()),
              'source': 'mcp' if structured else 'export',
              'timeline': len(timeline(data, name)), 'uploaded': 0, 'attributes': 0, 'applied': apply,
              'freshness': fresh.get('state'), 'asOf': fresh.get('as_of'),
              'price': ('withdrawn (expired)' if fresh.get('state') == 'expired'
                        else 'left as is (facts not published)' if unpublished else entry)}
    if apply:
        asset_ids = []
        for index, path in enumerate(gallery):
            asset = upload(path, f"{name} photo {index + 1}",
                           f"listing:{slug}:gallery:{index}", bearer)
            if asset:
                asset_ids.append(asset)
        report['uploaded'] = len(asset_ids)
        product_data = {}
        if asset_ids:
            product_data['gallery'] = asset_ids
            # The related cards and catalogue cards read featuredImage. The
            # cover importer owns that field (it respects the Webflow tagged
            # cover); only fill it when the product has none.
            if not product.get('featuredImage'):
                product_data['featuredImage'] = asset_ids[0]
        if unpublished and fresh.get('state') != 'expired':
            # No approved facts: the live price stays as it is. Clearing it here
            # would wipe a published price because a review has not happened yet.
            pass
        elif entry is not None:
            product_data['priceMinor'] = entry * 100
            product_data['currency'] = 'USD'
        else:
            # Clear a stale export price so the page shows "Price on request"
            # instead of an old number. The fact attribute is the first source
            # the page reads, so clear it as well.
            product_data['priceMinor'] = None
            product_data['currency'] = None
            clear_attribute(product_id, 'price-from', bearer)
        if product_data:
            status, body = settled({'operation': 'update', 'collection': 'products', 'locale': 'en',
                                    'id': product_id, 'data': product_data}, product_id, bearer, 'products', 'en')
            if status != 200:
                raise RuntimeError(f"product: {status} {str(body.get('message') or body)[:160]}")
            # The public listing reads the published revision. A draft-only
            # price or gallery update would leave the old values live.
            status, body = settled({'operation': 'publish', 'collection': 'products', 'locale': 'en',
                                    'id': product_id}, product_id, bearer, 'products', 'en')
            if status != 200:
                raise RuntimeError(f"product publish: {status} {str(body.get('message') or body)[:160]}")

        amenities = structured.get('amenities')
        if isinstance(amenities, list):
            amenities = ', '.join(str(item) for item in amenities)
        facts = [
            ('bedrooms-min', 'Bedrooms (minimum)', 'Recámaras (mínimo)', structured.get('bedrooms_min'), None, 'number'),
            ('bedrooms-max', 'Bedrooms (maximum)', 'Recámaras (máximo)', structured.get('bedrooms_max'), None, 'number'),
            ('size-m2-min', 'Surface (minimum)', 'Superficie (mínimo)', structured.get('size_m2_min'), 'm²', 'number'),
            ('size-m2-max', 'Surface (maximum)', 'Superficie (máximo)', structured.get('size_m2_max'), 'm²', 'number'),
            ('analyst-rating', 'Analyst rating', 'Calificación del analista', analysis.get('rating') or data.get('analyst-rating'), None, 'text'),
            ('delivery-status', 'Delivery', 'Entrega', delivery_label(development, data), None, 'text'),
            ('developer', 'Developer', 'Desarrollador', structured.get('developer_name') or data.get('developer'), None, 'text'),
            ('amenities', 'Amenities', 'Amenidades', amenities or data.get('amenities-search-field'), None, 'text'),
        ]
        # A rating or verdict is a present-tense judgement; it does not survive
        # expired evidence (freshness §11), so both are withdrawn, not kept.
        expired = fresh.get('state') == 'expired'
        if expired:
            clear_attribute(product_id, 'analyst-rating', bearer, 'text')
            clear_attribute(product_id, 'analyst-verdict', bearer, 'text')
            # The memo carries the rating as a badge in its own HTML.
            clear_attribute(product_id, 'investment-memo', bearer, 'text')
        for key, en, es, value, unit, kind in facts:
            if expired and key == 'analyst-rating':
                continue
            if value in (None, ''):
                continue
            attribute(product_id, key, en, es, value, unit, bearer, kind)
            report['attributes'] += 1
        if entry is not None:
            attribute(product_id, 'price-from', 'Price from', 'Precio desde',
                      entry, 'USD', bearer, 'number')
            report['attributes'] += 1
        # How recent the information is. The page turns this into its own
        # sentence in the reader's language ("no recent information, contact us
        # for an update"); a fresh listing clears both so no old notice lingers.
        state = fresh.get('state')
        if state in ('stale', 'expired'):
            attribute(product_id, 'information-status', 'Information status',
                      'Estado de la información', state, None, bearer)
            report['attributes'] += 1
            # An expired listing may have no dated evidence at all; the site
            # rejects an empty text fact, so the date is written only when known.
            if fresh.get('as_of'):
                attribute(product_id, 'information-as-of', 'Information as of',
                          'Información al', str(fresh['as_of']), None, bearer)
                report['attributes'] += 1
            else:
                clear_attribute(product_id, 'information-as-of', bearer, 'text')
        else:
            clear_attribute(product_id, 'information-status', bearer, 'text')
            clear_attribute(product_id, 'information-as-of', bearer, 'text')
        if price_list_url:
            attribute(product_id, 'price-list-url', 'Price list', 'Lista de precios',
                      price_list_url, None, bearer)
            report['attributes'] += 1
        if price_list_updated:
            attribute(product_id, 'price-list-updated', 'Price list updated', 'Lista actualizada',
                      price_list_updated, None, bearer)
            report['attributes'] += 1
        if data.get('video-tour-url-2'):
            attribute(product_id, 'video-tour', 'Video tour', 'Recorrido en video',
                      str(data['video-tour-url-2']), None, bearer)
            report['attributes'] += 1
        if typology:
            attribute(product_id, 'price-per-sqm-by-typology', 'Price per m² by typology',
                      'Precio por m² por tipología', json.dumps(typology, ensure_ascii=False),
                      f"{typology['currency']}/m²", bearer)
            report['attributes'] += 1
        if pois:
            attribute(product_id, 'neighbourhood-pois', 'Neighbourhood points of interest',
                      'Puntos de interés del barrio', json.dumps(pois, ensure_ascii=False), None, bearer)
            report['attributes'] += 1
        brief = investment_brief(summary_html)
        if brief:
            attribute(product_id, 'investment-brief', 'Investment brief', 'Resumen de inversión',
                      json.dumps(brief, ensure_ascii=False), None, bearer)
            report['attributes'] += 1
        verdict = analyst_verdict(thesis_html)
        if verdict and not expired:
            attribute(product_id, 'analyst-verdict', 'Analyst verdict', 'Veredicto del analista',
                      verdict, None, bearer)
            report['attributes'] += 1
        summary = (executive_summary(summary_html)
                   or full_summary(str(data.get('slug') or '')))
        if summary:
            attribute(product_id, 'summary-full', 'Full summary', 'Resumen completo', summary, None, bearer)
            report['attributes'] += 1
        if introduction.strip():
            attribute(product_id, 'introduction-html', 'Introduction', 'Introducción',
                      introduction, None, bearer)
            report['attributes'] += 1
        for key, label_en, label_es, value in (
            ('investment-memo', 'Full investment memo', 'Memo de inversión completo',
             memo_without_verdict(thesis_html)),
            ('closing-costs-html', 'Closing costs', 'Costos de cierre',
             str(data.get('closing-costs-html') or '')),
            ('hoa-estimation-html', 'Operating costs', 'Costos operativos',
             str(data.get('hoa-estimation-html-2') or '')),
            ('financing-plans-html', 'Financing', 'Financiamiento',
             str(data.get('financing-plans-html') or '')),
        ):
            if expired and key == 'investment-memo':
                continue
            if value.strip():
                attribute(product_id, key, label_en, label_es, value, None, bearer)
                report['attributes'] += 1
        entries = timeline(data, name)
        if entries:
            attribute(product_id, 'timeline', 'Change timeline', 'Cronología de cambios',
                      json.dumps(entries, ensure_ascii=False), None, bearer)
            report['attributes'] += 1

    return report


def exported_listings() -> dict[str, dict]:
    """Every published exported listing's field data, keyed by slug."""
    items = json.loads((EXPORT / 'cms/property.items.json').read_text())
    fields = {(item.get('fieldData') or {}).get('slug'): item.get('fieldData') or {}
              for item in items if not item.get('isArchived') and not item.get('isDraft')}
    fields.pop(None, None)
    return fields


def sync_enabled(slug: str, bearer: str) -> bool:
    """Only listings that already exist in Payload can be pushed."""
    try:
        found = read(f'/api/workspace/content?collection=products&slug={urllib.parse.quote(slug)}&locale=en',
                     bearer).get('document') or {}
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise
    return bool(found.get('id'))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--slug', help='one listing; omit to push every published listing')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=1,
                        help='concurrent listings; the workspace lease serialises writes, so 1 keeps it sane')
    parser.add_argument('--state', type=Path,
                        default=Path('/srv/content-platform/ops/.cache/listing-preview.json'),
                        help='finished slugs, so an interrupted run resumes instead of repeating uploads')
    args = parser.parse_args()

    by_slug = exported_listings()
    bearer = token()

    state = {'done': []}
    if args.state.is_file():
        state = json.loads(args.state.read_text())
    done = set(state.get('done') or [])

    if args.slug:
        targets = [args.slug]
        if args.slug not in by_slug:
            raise SystemExit(f'no exported listing named {args.slug}')
    else:
        targets = sorted(by_slug)

    report = {'listings': len(targets), 'pushed': [], 'skipped': [], 'unmatched': [],
              'failed': 0, 'errors': [], 'applied': args.apply}
    for slug in targets:
        if slug in done and args.apply:
            report['skipped'].append(slug)
            continue
        if not sync_enabled(slug, bearer):
            report['unmatched'].append(slug)
            continue
        try:
            result = push(slug, by_slug[slug], bearer, apply=args.apply)
        except SystemExit as error:
            report['unmatched'].append(f'{slug}: {error}')
            continue
        except Exception as error:  # noqa: BLE001 - reported, never swallowed
            report['failed'] += 1
            if len(report['errors']) < 10:
                report['errors'].append(f'{slug}: {error}')
            print(f'FAILED {slug}: {error}', file=sys.stderr)
            continue
        report['pushed'].append(result)
        if args.apply:
            done.add(slug)
            state['done'] = sorted(done)
            args.state.parent.mkdir(parents=True, exist_ok=True)
            args.state.write_text(json.dumps(state))
        print(f"[{len(report['pushed'])}/{len(targets)}] {slug} "
              f"gallery={result['gallery']} brief={result['brief']} intro={result['introduction']} "
              f"typo={result['typology']} pois={result['pois']}", flush=True)

    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: report[key] for key in ('listings', 'failed', 'applied')}, indent=2))
    print(f"pushed={len(report['pushed'])} skipped={len(report['skipped'])} "
          f"unmatched={len(report['unmatched'])} failed={report['failed']}")
    return 0 if report['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
