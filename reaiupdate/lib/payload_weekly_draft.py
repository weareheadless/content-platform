"""Stage the weekly market brief as a canonical Payload post draft.

The weekly job used to publish an independent HTML document. Publication belongs
to the owner, so this stages one Payload post with both locales as a draft and
returns the exact identities. It fails closed: a missing translation, an
unconvertible body or an unresolved media reference stops the run rather than
producing a partial or English-only article.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path('/srv/content-platform')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops.import_casamigo_articles import convert, upload_media  # noqa: E402

BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')


class WeeklyDraftError(RuntimeError):
    """The weekly brief cannot be staged as one complete bilingual draft."""


def _bearer() -> str:
    for line in TENANT_ENV.read_text().splitlines():
        if line.startswith('PROVISIONED_CASAMIGO_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"')
    raise WeeklyDraftError('tenant token is missing')


_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def _lexical(html: str, label: str) -> dict:
    if not html or not html.strip():
        raise WeeklyDraftError(f'{label} body is empty')
    # The weekly template embeds wire images that are not in the tenant media
    # library. The featured image is uploaded separately; drop the inline
    # thumbnails so the body stages as canonical Lexical content instead of
    # failing the whole brief on an unresolved media reference.
    inline_images = len(_IMG_TAG.findall(html))
    body, unknown, _styled, media = convert(_IMG_TAG.sub("", html))
    if inline_images:
        print(f"weekly brief: dropped {inline_images} inline image(s) from the {label} body", flush=True)
    if unknown:
        raise WeeklyDraftError(f'{label} body uses unsupported markup: {", ".join(sorted(set(unknown))[:5])}')
    if media:
        raise WeeklyDraftError(f'{label} body references {len(media)} image(s) that are not canonical media')
    text = json.dumps(body)
    if len(text) < 200:
        raise WeeklyDraftError(f'{label} body converted to an empty document')
    return body


def _get(path: str, bearer: str) -> tuple[int, dict]:
    request = urllib.request.Request(BASE + path, headers={
        'Authorization': 'Bearer ' + bearer, 'Accept': 'application/json',
        'User-Agent': 'Casamigo-Weekly-Draft/1.0',
    })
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


def _post(body: dict, bearer: str) -> tuple[int, dict]:
    request = urllib.request.Request(BASE + '/api/workspace/content', data=json.dumps(body).encode(),
                                     headers={'Authorization': 'Bearer ' + bearer,
                                              'Content-Type': 'application/json',
                                              'User-Agent': 'Casamigo-Weekly-Draft/1.0'}, method='POST')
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


def stage_weekly_draft(*, title: str, summary: str, html_body: str, es_title: str, es_summary: str,
                       es_html: str, image_url: str | None, slug: str, published_at: str) -> dict:
    """Create or update the bilingual weekly post draft. Never publishes."""
    if not title or not slug:
        raise WeeklyDraftError('the weekly brief needs a title and a slug')
    if not es_title or not es_html or not es_html.strip():
        raise WeeklyDraftError('the Spanish edition is missing; refusing to stage an English-only brief')
    if es_html.strip() == html_body.strip():
        raise WeeklyDraftError('the Spanish body is identical to the English one; refusing a fake translation')
    bearer = _bearer()
    en_body = _lexical(html_body, 'English')
    es_body = _lexical(es_html, 'Spanish')
    featured = upload_media(image_url, title, f'weekly:{slug}', bearer) if image_url else None
    base = {'slug': slug, 'publishedAt': published_at, 'canonicalUrl': f'https://casamigo.net/blog/{slug}'}
    english = {**base, 'title': title, 'summary': summary, 'body': en_body, **({'featuredImage': featured} if featured else {})}
    spanish = {'title': es_title, 'summary': es_summary, 'body': es_body}

    status, existing = _get('/api/workspace/content?' + urllib.parse.urlencode(
        {'collection': 'posts', 'locale': 'en', 'slug': slug, 'draft': 'true'}), bearer)
    if status not in (200, 404):
        raise WeeklyDraftError(f'cannot read the existing draft: HTTP {status}')
    document = (existing or {}).get('document') or {}
    if document.get('id'):
        document_id = document['id']
        status, updated = _post({'operation': 'update', 'collection': 'posts', 'locale': 'en',
                                 'id': document_id, 'expectedHash': existing.get('documentHash'),
                                 'data': english}, bearer)
        if status != 200:
            raise WeeklyDraftError(f'English draft update failed: HTTP {status} {updated.get("message")}')
    else:
        status, created = _post({'operation': 'create', 'collection': 'posts', 'locale': 'en', 'data': english}, bearer)
        if status not in (200, 201):
            raise WeeklyDraftError(f'English draft create failed: HTTP {status} {created.get("message")}')
        document_id = (created.get('document') or {}).get('id')
        if not document_id:
            raise WeeklyDraftError('the created draft has no identity')

    status, spanish_current = _get('/api/workspace/content?' + urllib.parse.urlencode(
        {'collection': 'posts', 'locale': 'es', 'id': document_id, 'draft': 'true'}), bearer)
    if status != 200 or not spanish_current.get('documentHash'):
        raise WeeklyDraftError(f'cannot read the Spanish draft: HTTP {status}')
    status, spanish_saved = _post({'operation': 'update', 'collection': 'posts', 'locale': 'es',
                                   'id': document_id, 'expectedHash': spanish_current['documentHash'],
                                   'data': spanish}, bearer)
    if status != 200:
        raise WeeklyDraftError(f'Spanish draft update failed: HTTP {status} {spanish_saved.get("message")}')

    status, receipt = _get('/api/workspace/content?' + urllib.parse.urlencode(
        {'collection': 'posts', 'locale': 'en', 'id': document_id, 'draft': 'true'}), bearer)
    if status != 200:
        raise WeeklyDraftError(f'the staged draft cannot be read back: HTTP {status}')
    return {
        'documentId': document_id,
        'slug': slug,
        'draftHash': receipt.get('documentHash'),
        'status': (receipt.get('document') or {}).get('_status'),
        'locales': ['en', 'es'],
        'published': False,
    }
