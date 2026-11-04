"""Same-origin navigation for preserved Casamigo presentation.

Only navigational HTML attributes are changed. SEO link elements, structured
data, external providers, asset URLs and arbitrary script strings are not.
"""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit, urlunsplit


def internal_path(value: str) -> str:
    try:
        url = urlsplit(value)
        if (url.scheme not in ('http', 'https', '') or not url.netloc
                or url.hostname not in ('casamigo.net', 'www.casamigo.net')
                or url.username or url.password or url.port not in (None, 80, 443)):
            return value
    except ValueError:
        return value
    # Do not let an unusual double-slash pathname become a protocol-relative URL.
    if url.path.startswith('//'):
        return value
    return urlunsplit(('', '', url.path or '/', url.query, url.fragment))


_ATTRIBUTE = re.compile(r'''(?P<name>[^\s=<>/]+)(?P<space>\s*=\s*)(?P<value>"[^"]*"|'[^']*'|[^\s<>]+)''')
_NAVIGATION = {'a': {'href'}, 'area': {'href'}, 'form': {'action'},
               'button': {'formaction'}, 'input': {'formaction'}}


class _Navigation(HTMLParser):
    def __init__(self, source: str):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.starts = [0] + [match.end() for match in re.finditer('\n', source)]
        self.edits = []

    def handle_starttag(self, tag, attrs):
        allowed = _NAVIGATION.get(tag)
        if not allowed:
            return
        original = self.get_starttag_text()

        def replace(match):
            if match['name'].lower() not in allowed:
                return match.group(0)
            token = match['value']
            quote = token[0] if token[:1] in ('"', "'") else ''
            value = token[1:-1] if quote else token
            updated = internal_path(value)
            return match['name'] + match['space'] + quote + updated + quote

        updated = _ATTRIBUTE.sub(replace, original)
        if updated != original:
            line, column = self.getpos()
            start = self.starts[line - 1] + column
            self.edits.append((start, start + len(original), updated))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def same_origin_navigation(source: str) -> str:
    parser = _Navigation(source)
    parser.feed(source)
    parser.close()
    for start, end, replacement in reversed(parser.edits):
        source = source[:start] + replacement + source[end:]
    return source
