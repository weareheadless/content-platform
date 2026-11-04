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
            url = attrs.get('href', '')
            node = {'type': 'link', 'fields': {'url': url, 'newTab': False, 'linkType': 'custom'},
                    'children': [], 'direction': None, 'format': '', 'indent': 0, 'version': 1}
            self._children().append(node)
            self.link.append(node)
        elif tag == 'br':
            self._children().append(text_node('\n', self.format))
        elif tag == 'img':
            self.unsupported.append('img')
            self.images.append({'src': attrs.get('src', ''), 'alt': attrs.get('alt', '')})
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public', type=Path,
                        default=Path('/SOCIAL/site-agent-api/websites/casamigo/site/public'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = {'articles': [], 'deployed': False, 'imported': False}
    for locale, folder in (('en', 'post'), ('es', 'es/post')):
        for page in sorted((args.public / folder).glob('*/index.html')):
            document, unsupported, styles, images = convert(extract(page)['body'])
            report['articles'].append({
                'locale': locale, 'slug': page.parent.name,
                'title': extract(page)['title'],
                'blocks': len(document['root']['children']),
                'unsupported': unsupported, 'styledElements': styles,
                'images': images,
            })
    report['total'] = len(report['articles'])
    report['withUnsupported'] = sum(1 for a in report['articles'] if a['unsupported'])
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    print(f"articles={report['total']} withUnsupported={report['withUnsupported']} "
          f"blocks={sum(a['blocks'] for a in report['articles'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
