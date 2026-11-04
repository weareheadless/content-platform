import pytest
from lib.site_navigation import internal_path, same_origin_navigation


@pytest.mark.parametrize(('source', 'expected'), [
    ('https://www.casamigo.net', '/'),
    ('https://casamigo.net/es/property/x?view=2#gallery', '/es/property/x?view=2#gallery'),
    ('//www.casamigo.net/properties/', '/properties/'),
    ('https://static.casamigo.net/assets/a.png', 'https://static.casamigo.net/assets/a.png'),
    ('https://casamigo.net.evil.test/a', 'https://casamigo.net.evil.test/a'),
    ('https://user@casamigo.net/a', 'https://user@casamigo.net/a'),
    ('https://casamigo.net:8443/a', 'https://casamigo.net:8443/a'),
    ('https://casamigo.net//external.test/a', 'https://casamigo.net//external.test/a'),
    ('mailto:hello@casamigo.net', 'mailto:hello@casamigo.net'),
    ('/es/#gallery', '/es/#gallery'),
])
def test_internal_path(source, expected):
    assert internal_path(source) == expected


def test_only_navigation_changes_and_bytes_are_otherwise_preserved():
    source = '''<!doctype html>
<html lang="en"><head>
<link rel="canonical" href="https://www.casamigo.net/properties/">
<link rel="alternate" hreflang="es" href="https://www.casamigo.net/es/properties/">
<script type="application/ld+json">{"url":"https://www.casamigo.net/properties/"}</script>
</head><body>
<A HREF = 'https://www.casamigo.net/es/properties/?x=1&amp;y=2#list'>ES</A>
<a href=https://casamigo.net/property/example>Example</a>
<form action="https://casamigo.net/search?q=x"><button formaction="https://casamigo.net/search">Go</button></form>
<img src="https://casamigo.net/logo.png"><a href="https://meetings.hubspot.com/example">Book</a>
<script>location.href = "https://casamigo.net/es/";</script>
</body></html>'''
    expected = source.replace("HREF = 'https://www.casamigo.net/es/properties/", "HREF = '/es/properties/")
    expected = expected.replace('href=https://casamigo.net/property/example', 'href=/property/example')
    expected = expected.replace('action="https://casamigo.net/search', 'action="/search')
    assert same_origin_navigation(source) == expected
    assert same_origin_navigation(expected) == expected


def test_does_not_rewrite_fake_links_in_script_or_comments():
    source = '''<!-- <a href="https://casamigo.net/"> -->
<script>const template = '<a href="https://casamigo.net/">';</script>'''
    assert same_origin_navigation(source) == source


def test_multiline_and_self_closing_navigation():
    source = '<area\n href="https://casamigo.net/es/#map" />\n<a href="https://casamigo.net/?q=1">X</a>'
    assert same_origin_navigation(source) == '<area\n href="/es/#map" />\n<a href="/?q=1">X</a>'
