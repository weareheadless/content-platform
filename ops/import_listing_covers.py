#!/usr/bin/env python3
"""Give every listing a real cover image from the project media library.

The Payload catalogue has 361 published products and none of them carries a
cover image, so managed collection cards render without a photo. The REAI media
library holds a per-project folder with responsive widths (400/800/1200/1600w)
for most of those products.

This uploads one photo per product through the canonical media bridge with a
stable `sourceId`, sets the localized `featuredImage` and publishes that exact
revision. It never invents an image: a product with no matching folder is
reported and skipped. Dry run by default.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path('/srv/content-platform')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops.import_casamigo_articles import mimetype  # noqa: E402

BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
MEDIA = Path('/mnt/storage/reai_images_webp')
MIRROR = Path('/mnt/storage/reai_assets/casamigo/webflow')
PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
EXPORT = Path('/mnt/storage/casamigo-export/latest')
COVER_CACHE = Path('/tmp/opencode/listing-covers')
CITY_SUFFIX = re.compile(r'-(playa-del-carmen|tulum|puerto-morelos|puerto-aventuras|cozumel|cancun|cancún|bacalar|chemuyil)$')


def upload_file(path: str, alt: str, source_id: str, bearer: str) -> int | None:
    """Upload one local image through the canonical media bridge."""
    source = Path(path)
    if not source.is_file():
        return None
    data = source.read_bytes()
    if not data:
        return None
    boundary = '----casamigo' + str(abs(hash(source_id)))
    body = bytearray()
    for field, value in (('sourceId', source_id), ('alt', alt[:200])):
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{source.name}"\r\n'
             f'Content-Type: {mimetype(source.suffix)}\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    request = urllib.request.Request(BASE + '/api/helloada/media/upload', data=bytes(body), method='POST',
                                     headers={'Authorization': 'Bearer ' + bearer,
                                              'Content-Type': f'multipart/form-data; boundary={boundary}',
                                              'User-Agent': 'Casamigo-Listing-Covers/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            payload = json.load(response)
    except urllib.error.HTTPError:
        return None
    return (payload.get('attachment') or {}).get('asset_id')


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
                                              'User-Agent': 'Casamigo-Listing-Covers/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}
    except (TimeoutError, OSError) as error:
        return 0, {'message': type(error).__name__}


def published_slugs() -> list[str]:
    request = urllib.request.Request(BASE + '/sitemap.xml', headers={'User-Agent': 'Casamigo-Listing-Covers/1.0'})
    with urllib.request.urlopen(request, timeout=120) as response:
        sitemap = response.read().decode('utf-8', 'replace')
    # The sitemap also lists /es/property/<slug>; only English routes identify a
    # document, and a Spanish-only slug would 404 at locale=en.
    return sorted({match.group(1) for match in re.finditer(r'<loc>https://[^<]*?/property/([a-z0-9-]+)/?</loc>', sitemap)
                   if '/es/' not in match.group(0)})


def normalize(value: str) -> str:
    return CITY_SUFFIX.sub('', value.lower().replace('_', '-'))


def folder_candidates(slug: str) -> list[str]:
    """A unit listing inherits its development's photos.

    `aak-g01-tulum` is a unit of the `aak` development, so the folder match walks
    back through trailing unit codes instead of reporting "no image".
    """
    base = normalize(slug)
    parts = base.split('-')
    return [base] + ['-'.join(parts[:cut]) for cut in range(len(parts) - 1, 0, -1)]


def webflow_cover(slug: str) -> str | None:
    """Fall back to the photo the listing's own page displays."""
    page = PUBLIC / 'property' / slug / 'index.html'
    if not page.is_file():
        return None
    text = page.read_text(errors='replace')
    match = re.search(r'intel-gallery[\s\S]{0,4000}?src="(https://static\.casamigo\.net/assets/casamigo/webflow/[^"]+)"', text)
    if not match:
        return None
    relative = match.group(1).split('/assets/casamigo/webflow/', 1)[1]
    candidate = MIRROR / relative
    return str(candidate) if candidate.is_file() else None


def pick_cover(folder: str) -> str | None:
    files = [line for line in subprocess.run(['sudo', 'ls', '-1', str(MEDIA / folder)],
                                              capture_output=True, text=True).stdout.splitlines() if line]
    for width in ('1200w', '1600w', '800w', None):
        candidates = [f for f in files if (f.endswith(f'-{width}.webp') if width else
                                           f.endswith('.webp') and not re.search(r'-\d+w\.webp$', f))]
        if candidates:
            return str(MEDIA / folder / sorted(candidates)[0])
    return None


DOCUMENT_IMAGE = re.compile(
    r'(planta|plano|floor plan|price list|lista de precio|brochure|ficha|'
    r'cuenta|bank|document|site plan|master plan|map)', re.IGNORECASE)
MARKETING_IMAGE = re.compile(
    r'(fachada|exterior|render|pool|alberca|interior|sala|cocina|bedroom|'
    r'recamara|terraza|rooftop|amenity|jardin|gym|spa|balcony|vista|lobby)',
    re.IGNORECASE)


def export_fields() -> dict[str, dict]:
    """The Webflow export, keyed by site slug."""
    try:
        items = json.loads((EXPORT / 'cms/property.items.json').read_text())
    except (OSError, ValueError):
        return {}
    return {
        str(field.get('slug')): field
        for item in items
        if not item.get('isArchived') and not item.get('isDraft')
        for field in [item.get('fieldData') or {}]
        if field.get('slug')
    }


def _cover_candidates(field: dict) -> list[dict]:
    """The tagged cover first, then the square slots and the gallery."""
    candidates = []
    for key in ('thumbnail-image', 'square-image-5', 'square-image-1',
                'square-image-2', 'square-image-3', 'square-image-4'):
        value = field.get(key)
        if isinstance(value, dict) and value.get('url'):
            candidates.append({'url': str(value['url']), 'alt': str(value.get('alt') or ''), 'source': key})
    for key in ('slider-images', 'amenity-slider'):
        for value in field.get(key) or []:
            if isinstance(value, dict) and value.get('url'):
                candidates.append({'url': str(value['url']), 'alt': str(value.get('alt') or ''), 'source': key})
    return candidates


def _cover_score(candidate: dict) -> int:
    text = f"{candidate.get('url', '')} {candidate.get('alt', '')}"
    if DOCUMENT_IMAGE.search(text):
        return -1
    if MARKETING_IMAGE.search(text):
        return 1
    return 0


def pick_marketing_cover(folder: str) -> str | None:
    """A photo from the media library, never a plan or document.

    The tagged Webflow cover is not always a marketing image. When it is a
    floor plan, prefer a render or interior from the same project folder.
    """
    files = [line for line in subprocess.run(['sudo', 'ls', '-1', str(MEDIA / folder)],
                                              capture_output=True, text=True).stdout.splitlines() if line]
    candidates = [name for name in files if name.endswith('-1200w.webp')]
    scored = sorted(candidates, key=lambda name: (
        _cover_score({'url': name, 'alt': ''}), name), reverse=True)
    for name in scored:
        if _cover_score({'url': name, 'alt': ''}) > 0:
            return str(MEDIA / folder / name)
    return None


def choose_cover(slug: str, field: dict) -> dict | None:
    """Respect the tagged Webflow cover, but never prefer a plan over a photo."""
    candidates = _cover_candidates(field)
    if not candidates:
        return None
    tagged = next((item for item in candidates if item['source'] == 'thumbnail-image'), None)
    if tagged and _cover_score(tagged) >= 0:
        return tagged
    best = max(candidates, key=_cover_score)
    if _cover_score(best) >= 0:
        return best
    return tagged


def download_cover(url: str, slug: str) -> str | None:
    """Cache one cover locally so the media bridge upload can read it."""
    COVER_CACHE.mkdir(parents=True, exist_ok=True)
    suffix = Path(urllib.parse.urlparse(url).path).suffix or '.webp'
    path = COVER_CACHE / f"{slug}-{hashlib.sha1(url.encode()).hexdigest()[:10]}{suffix}"
    if path.is_file():
        return str(path)
    request = urllib.request.Request(url, headers={'User-Agent': 'Casamigo-Listing-Covers/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = response.read()
    except (urllib.error.HTTPError, OSError):
        return None
    if not data:
        return None
    path.write_bytes(data)
    return str(path)


def plan() -> dict:
    folders = [entry for entry in subprocess.run(['ls', '-1', str(MEDIA)], capture_output=True, text=True,
                                                 check=True).stdout.splitlines()
               if entry and not entry.endswith('.webp')]
    by_name = {normalize(folder): folder for folder in folders}
    slugs = published_slugs()
    fields = export_fields()
    covers, skipped = {}, []
    for slug in slugs:
        # The Webflow card used the tagged cover; use it first, then a marketing
        # image from the same listing, then the media library.
        chosen = choose_cover(slug, fields.get(slug) or {})
        if chosen and _cover_score(chosen) >= 0:
            local = download_cover(chosen['url'], slug)
            if local:
                covers[slug] = {'folder': chosen['source'], 'file': local}
                continue
        folder = next((by_name[c] for c in folder_candidates(slug) if c in by_name), None)
        # A tagged plan or document is not a card cover. Try a marketing image
        # from the project folder before falling back to the plan.
        source = pick_marketing_cover(folder) if folder else None
        if source:
            covers[slug] = {'folder': folder, 'file': source}
            continue
        if chosen:
            local = download_cover(chosen['url'], slug)
            if local:
                covers[slug] = {'folder': chosen['source'], 'file': local}
                continue
        source = pick_cover(folder) if folder else None
        if source:
            covers[slug] = {'folder': folder, 'file': source}
            continue
        fallback = webflow_cover(slug)
        if fallback:
            covers[slug] = {'folder': None, 'file': fallback}
        else:
            skipped.append(slug)
    return {'products': len(slugs), 'covers': covers, 'skipped': skipped}


def attach(slug: str, media_id: int, bearer: str, receipt: dict) -> bool:
    query = urllib.parse.urlencode({'collection': 'products', 'locale': 'en', 'slug': slug, 'draft': 'true'})
    status, current = call('/api/workspace/content?' + query, None, bearer)
    document = (current.get('document') or {})
    if status != 200 or not document.get('id'):
        receipt['problems'].append({'slug': slug, 'stage': 'read', 'status': status})
        return False
    document_id = document['id']
    for locale in ('en', 'es'):
        locale_query = urllib.parse.urlencode({'collection': 'products', 'locale': locale,
                                               'id': document_id, 'draft': 'true'})
        status, doc = call('/api/workspace/content?' + locale_query, None, bearer)
        if status != 200 or not doc.get('documentHash'):
            receipt['problems'].append({'slug': slug, 'stage': f'read-{locale}', 'status': status})
            return False
        # A product without a translation in this locale has no slug or title,
        # and publishing it would fail the required-field check. Its localized
        # image only matters where the product is actually published.
        if locale != 'en' and not str((doc.get('document') or {}).get('slug') or '').strip():
            continue
        existing = (doc.get('document') or {}).get('featuredImage')
        existing_id = existing.get('id') if isinstance(existing, dict) else existing
        if existing_id == media_id:
            continue
        status, updated = call('/api/workspace/content', {
            'operation': 'update', 'collection': 'products', 'locale': locale,
            'id': document_id, 'expectedHash': doc['documentHash'],
            'data': {'featuredImage': media_id},
        }, bearer)
        if status != 200:
            receipt['problems'].append({'slug': slug, 'stage': f'update-{locale}', 'status': status,
                                        'message': str(updated.get('message'))[:100]})
            return False
        status, reread = call('/api/workspace/content?' + locale_query, None, bearer)
        if status != 200 or not reread.get('documentHash'):
            receipt['problems'].append({'slug': slug, 'stage': f'reread-{locale}', 'status': status})
            return False
        status, published = call('/api/workspace/content', {
            'operation': 'publish', 'collection': 'products', 'locale': locale,
            'id': document_id, 'expectedHash': reread['documentHash'],
        }, bearer)
        if status != 200:
            receipt['problems'].append({'slug': slug, 'stage': f'publish-{locale}', 'status': status,
                                        'message': str(published.get('message'))[:100]})
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--slug', action='append', default=[], help='limit to these product slugs')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    bearer = token()
    work = plan()
    items = [(slug, cover) for slug, cover in work['covers'].items()
             if not args.slug or slug in args.slug][:args.limit or None]
    receipt = {'products': work['products'], 'covers': len(work['covers']), 'skipped': len(work['skipped']),
               'uploaded': 0, 'attached': 0, 'problems': [], 'applied': args.apply}
    if not args.apply:
        receipt['sample'] = dict(items[:3])
        receipt['skippedSample'] = work['skipped'][:5]
        args.output.write_text(json.dumps(receipt, indent=2) + '\n')
        print(json.dumps({k: receipt[k] for k in ('products', 'covers', 'skipped', 'sample', 'skippedSample')}, indent=2))
        return 0
    for slug, cover in items:
        # A stable sourceId made the first cover immutable. Include the chosen
        # file so a corrected cover creates a new asset instead of returning
        # the old one (for example, a bank-account image).
        cover_key = hashlib.sha1(str(cover['file']).encode()).hexdigest()[:10]
        media_id = upload_file(cover['file'], f'{slug} cover',
                               f'listing:{slug}:cover:{cover_key}', bearer)
        if not media_id:
            receipt['problems'].append({'slug': slug, 'stage': 'upload'})
            break
        receipt['uploaded'] += 1
        if not attach(slug, media_id, bearer, receipt):
            break
        receipt['attached'] += 1
        if receipt['attached'] % 25 == 0:
            print(f"attached {receipt['attached']} covers", flush=True)
    receipt['state'] = 'completed' if not receipt['problems'] else 'blocked'
    args.output.write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({k: receipt[k] for k in ('products', 'covers', 'uploaded', 'attached', 'problems', 'state')}, indent=2))
    return 1 if receipt['problems'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
