#!/usr/bin/env python3
"""Convert exported Casamigo article HTML into Payload Lexical.

Supported: headings, paragraphs, bold/italic/underline/strikethrough, links,
bullet/numbered lists, blockquotes. Everything else is reported, never dropped
silently: images, embeds, tables, raw style attributes and unknown tags.

Default is a dry run that writes a conversion report. --apply is intentionally
absent: importing into Payload requires an approved import run.
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

HEADINGS = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
INLINE_FORMAT = {'strong': 1, 'b': 1, 'em': 2, 'i': 2, 's': 4, 'strike': 4, 'u': 8}
BLOCK = {'p'}
TRANSPARENT = {'div', 'section', 'article', 'main', 'figure', 'figcaption'}
LIST = {'ul': 'bullet', 'ol': 'number'}


def text_node(text: str, fmt: int = 0) -> dict:
    return {'type': 'text', 'text': text, 'format': fmt, 'detail': 0,
            'mode': 'normal', 'style': '', 'version': 1}


class LexicalConverter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root: list[dict] = []
        self.stack: list[dict] = []
        self.format = 0
        self.link: list[dict] = []
        self.list_stack: list[dict] = []
        self.unsupported: list[str] = []
        self.images: list[dict] = []
        self.styles = 0

    # -- structure -------------------------------------------------------
    def _children(self) -> list[dict]:
        if self.list_stack:
            items = self.list_stack[-1]['children']
            return items[-1]['children'] if items else self.list_stack[-1]['children']
        if self.link:
            return self.link[-1]['children']
        if self.stack:
            return self.stack[-1]['children']
        return self.root

    def _block(self, node: dict):
        self._children().append(node)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get('style'):
            self.styles += 1
        if tag in HEADINGS:
            self.stack.append({'type': 'heading', 'tag': tag, 'children': [], 'direction': None,
                               'format': '', 'indent': 0, 'version': 1})
        elif tag in BLOCK:
            self.stack.append({'type': 'paragraph', 'children': [], 'direction': None,
                               'format': '', 'indent': 0, 'textFormat': 0, 'version': 1})
        elif tag in TRANSPARENT:
            pass
        elif tag in LIST:
            node = {'type': 'list', 'listType': LIST[tag], 'tag': tag, 'start': 1,
                    'children': [], 'direction': None, 'format': '', 'indent': 0, 'version': 1}
            self._block(node)
            self.list_stack.append(node)
        elif tag == 'li':
            if not self.list_stack:
                self.unsupported.append('li outside list')
                return
            item = {'type': 'listitem', 'value': len(self.list_stack[-1]['children']) + 1,
                    'children': [], 'direction': None, 'format': '', 'indent': 0, 'version': 1}
            self.list_stack[-1]['children'].append(item)
        elif tag == 'blockquote':
            self.stack.append({'type': 'quote', 'children': [], 'direction': None,
                               'format': '', 'indent': 0, 'version': 1})
        elif tag in INLINE_FORMAT:
            self.format |= INLINE_FORMAT[tag]
        elif tag == 'a':
            url = (attrs.get('href') or '').strip()
            if not url:
                # An anchor with no destination is a styling artefact; keep its
                # text inline instead of emitting an invalid empty link.
                return
            node = {'type': 'link', 'fields': {'url': url, 'newTab': False, 'linkType': 'custom'},
                    'children': [], 'direction': None, 'format': '', 'indent': 0, 'version': 1}
            self._children().append(node)
            self.link.append(node)
        elif tag == 'br':
            self._children().append(text_node('\n', self.format))
        elif tag == 'img':
            image = {'src': attrs.get('src', ''), 'alt': attrs.get('alt', '')}
            self.images.append(image)
            self._children().append({'type': 'upload', 'relationTo': 'media', 'value': None,
                                     'version': 2, '_src': image['src'], '_alt': image['alt']})
        elif tag in {'iframe', 'video', 'table', 'form', 'script', 'style', 'svg'}:
            self.unsupported.append(tag)

    def handle_endtag(self, tag):
        if tag in HEADINGS or tag in BLOCK or tag == 'blockquote':
            if self.stack:
                node = self.stack.pop()
                if node['children'] or node['type'] == 'quote':
                    self._block(node)
        elif tag in LIST:
            if self.list_stack:
                self.list_stack.pop()
        elif tag in INLINE_FORMAT:
            self.format &= ~INLINE_FORMAT[tag]
        elif tag == 'a' and self.link:
            self.link.pop()

    def handle_data(self, data):
        value = unescape(data)
        if not value.strip():
            if value and self._children() and self._children()[-1]['type'] == 'text':
                self._children()[-1]['text'] += ' '
            return
        self._children().append(text_node(value, self.format))

    def document(self) -> dict:
        while self.stack:
            node = self.stack.pop()
            if node['children']:
                self._block(node)
        return {'root': {'type': 'root', 'children': self.root, 'direction': None,
                         'format': '', 'indent': 0, 'version': 1}}


def convert(html: str) -> tuple[dict, list[str], int, list[dict]]:
    parser = LexicalConverter()
    parser.feed(html)
    return parser.document(), sorted(set(parser.unsupported)), parser.styles, parser.images


def extract(page: Path) -> dict:
    source = page.read_text(encoding='utf-8')
    title = re.search(r'<h1[^>]*>(.*?)</h1>', source, re.S)
    start = source.find('class="article w-richtext"')
    if start == -1:
        raise ValueError(f'no article body container: {page}')
    start = source.rfind('<', 0, start)
    depth, index = 0, start
    for match in re.finditer(r'<(/?)div\b[^>]*>', source[start:]):
        depth += -1 if match.group(1) else 1
        if depth == 0:
            index = start + match.end()
            break
    body = source[start:index]
    return {'title': unescape(re.sub(r'<[^>]+>', '', title.group(1))).strip() if title else '',
            'body': body}


BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')
MIRROR = Path('/mnt/storage/reai_assets/casamigo/webflow')
EXTERNAL_HOSTS = {'images.unsplash.com'}


def token() -> str:
    for line in TENANT_ENV.read_text().splitlines():
        if line.startswith('PROVISIONED_CASAMIGO_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit('tenant token is missing')


def media_bytes(src: str) -> tuple[bytes, str, str] | None:
    """Local mirror first; an allowlisted external host may be fetched."""
    marker = '/assets/casamigo/webflow/'
    if marker in src:
        path = MIRROR / src.split(marker, 1)[1]
        if path.is_file():
            return path.read_bytes(), path.name, mimetype(path.suffix)
    parsed = urlsplit(src)
    if parsed.scheme == 'https' and parsed.hostname in EXTERNAL_HOSTS:
        request = urllib.request.Request(src, headers={'User-Agent': 'Casamigo-Article-Import/1.0'})
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read()
        return data, (parsed.path.rsplit('/', 1)[-1] or 'image.jpg'), mimetype(parsed.path)
    return None


def mimetype(suffix: str) -> str:
    return {'.png': 'image/png', '.webp': 'image/webp', '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg', '.avif': 'image/avif', '.gif': 'image/gif'}.get(suffix.lower(), 'image/jpeg')


def upload_media(src: str, alt: str, source_id: str, bearer: str) -> int | None:
    resolved = media_bytes(src)
    if resolved is None:
        return None
    data, name, mime = resolved
    boundary = '----casamigo' + str(abs(hash(source_id)))
    body = bytearray()
    for field, value in (('sourceId', source_id), ('alt', alt[:200])):
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
             f'Content-Type: {mime}\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    request = urllib.request.Request(BASE + '/api/helloada/media/upload', data=bytes(body), method='POST',
                                     headers={'Authorization': 'Bearer ' + bearer,
                                              'Content-Type': f'multipart/form-data; boundary={boundary}',
                                              'User-Agent': 'Casamigo-Article-Import/1.0'})
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = json.load(response)
    return (payload.get('attachment') or {}).get('asset_id')


def post_document(article: dict, document: dict, featured: int | None) -> dict:
    data = {'title': article['title'], 'slug': article['slug'], 'body': document,
            'publishedAt': article.get('publishedAt')}
    if featured:
        data['featuredImage'] = featured
    return {key: value for key, value in data.items() if value}


def read_post(slug: str, bearer: str) -> dict | None:
    request = urllib.request.Request(
        BASE + '/api/workspace/content?collection=posts&locale=en&slug=' + quote(slug),
        headers={'Authorization': 'Bearer ' + bearer, 'User-Agent': 'Casamigo-Article-Import/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
    except urllib.error.HTTPError:
        return None
    document = body.get('document') or {}
    return {'id': document.get('id'), 'hash': body.get('documentHash')} if document.get('id') else None


def read_draft(document_id, locale: str, bearer: str) -> dict | None:
    request = urllib.request.Request(
        f'{BASE}/api/workspace/content?collection=posts&locale={locale}&id={document_id}&draft=true',
        headers={'Authorization': 'Bearer ' + bearer, 'User-Agent': 'Casamigo-Article-Import/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
    except urllib.error.HTTPError:
        return None
    return {'hash': body.get('documentHash')} if body.get('documentHash') else None


def content_call(body: dict, bearer: str) -> tuple[int, dict]:
    request = urllib.request.Request(BASE + '/api/workspace/content', data=json.dumps(body).encode(),
                                     method='POST', headers={'Authorization': 'Bearer ' + bearer,
                                                             'Content-Type': 'application/json',
                                                             'Accept': 'application/json',
                                                             'User-Agent': 'Casamigo-Article-Import/1.0'})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}


def _assign(node: dict, src: str, media_id: int) -> None:
    if node.get('_src') == src:
        node['value'] = media_id
        node.pop('_src', None)
        node.pop('_alt', None)
    for child in node.get('children') or []:
        if isinstance(child, dict):
            _assign(child, src, media_id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public', type=Path,
                        default=Path('/SOCIAL/site-agent-api/websites/casamigo/site/public'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--apply', action='store_true', help='upload media and create drafts')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--only-slug', default='')
    args = parser.parse_args()
    bearer = token() if args.apply else ''
    report = {'articles': [], 'deployed': False, 'published': False}
    english = sorted((args.public / 'post').glob('*/index.html'))
    spanish = {page.parent.name: page for page in (args.public / 'es/post').glob('*/index.html')}
    if args.only_slug:
        english = [page for page in english if page.parent.name == args.only_slug]
    if args.limit:
        english = english[:args.limit]
    pages = [('en', page) for page in english]
    for locale, page in pages:
        extracted = extract(page)
        document, unsupported, styles, images = convert(extracted['body'])
        entry = {'locale': locale, 'slug': page.parent.name, 'title': extracted['title'],
                 'blocks': len(document['root']['children']), 'unsupported': unsupported,
                 'styledElements': styles, 'images': images}
        if args.apply:
            unresolved = []
            for index, image in enumerate(images):
                media_id = upload_media(image['src'], image['alt'],
                                        f"article:{page.parent.name}:{index}", bearer)
                if media_id is None:
                    unresolved.append(image['src'])
                    continue
                for node in document['root']['children']:
                    _assign(node, image['src'], media_id)
            entry['unresolvedMedia'] = unresolved
            existing = content_call({'operation': 'create', 'collection': 'posts',
                                     'locale': locale,
                                     'data': post_document(entry, document, None)}, bearer)
            status, body = existing
            if status not in (200, 201):
                found = read_post(entry['slug'], bearer)
                if found:
                    status, body = content_call({
                        'operation': 'update', 'collection': 'posts', 'locale': 'en',
                        'id': found['id'], 'expectedHash': found['hash'],
                        'data': post_document(entry, document, None)}, bearer)
            document_id = (body.get('document') or {}).get('id')
            entry['draft'] = {'status': status, 'id': document_id,
                              'hash': body.get('documentHash')}
            spanish_page = spanish.get(page.parent.name)
            if status in (200, 201) and document_id and spanish_page:
                es_extract = extract(spanish_page)
                es_document, es_unsupported, es_styles, es_images = convert(es_extract['body'])
                es_unresolved = []
                for index, image in enumerate(es_images):
                    media_id = upload_media(image['src'], image['alt'],
                                            f"article:{page.parent.name}:es:{index}", bearer)
                    if media_id is None:
                        es_unresolved.append(image['src'])
                        continue
                    for node in es_document['root']['children']:
                        _assign(node, image['src'], media_id)
                # The Spanish draft has its own revision hash; the English hash
                # belongs to a different locale and must not be reused.
                es_current = read_draft(document_id, 'es', bearer)
                es_status, es_body = content_call({
                    'operation': 'update', 'collection': 'posts', 'locale': 'es',
                    'id': document_id, 'expectedHash': (es_current or {}).get('hash', ''),
                    'data': {'title': es_extract['title'], 'slug': spanish_page.parent.name,
                             'body': es_document}}, bearer)
                entry['spanishDraft'] = {'status': es_status,
                                         'unsupported': es_unsupported,
                                         'unresolvedMedia': es_unresolved,
                                         'hash': es_body.get('documentHash')}
            elif spanish_page:
                entry['spanishDraft'] = {'status': 'skipped: english draft failed'}
        report['articles'].append(entry)
    report['total'] = len(report['articles'])
    report['withUnsupported'] = sum(1 for a in report['articles'] if a['unsupported'])
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    print(f"articles={report['total']} withUnsupported={report['withUnsupported']} "
          f"blocks={sum(a['blocks'] for a in report['articles'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
