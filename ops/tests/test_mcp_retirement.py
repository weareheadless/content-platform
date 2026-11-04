import xml.etree.ElementTree as ET
from ops.retire_casamigo_mcp import is_retired, retire_sitemap, SITEMAP, XHTML


def test_retirement_is_exact_and_does_not_drop_unrelated_routes():
    for url in ['/mcp/', '/mcp/example/', '/es/mcp/example/', 'https://www.casamigo.net/es/mcp/example/']:
        assert is_retired(url)
    for url in ['/properties/', '/mcp-other/', '/es/mcp-other/', 'https://external.test/mcp/a/']:
        assert not is_retired(url)


def test_sitemap_removes_both_locales_and_their_alternates():
    source = f'''<urlset xmlns="{SITEMAP}" xmlns:xhtml="{XHTML}">
<url><loc>https://www.casamigo.net/mcp/example/</loc><xhtml:link rel="alternate" hreflang="es" href="https://www.casamigo.net/es/mcp/example/"/></url>
<url><loc>https://www.casamigo.net/es/mcp/example/</loc></url>
<url><loc>https://www.casamigo.net/properties/</loc><xhtml:link rel="alternate" hreflang="es" href="https://www.casamigo.net/es/properties/"/><xhtml:link rel="alternate" hreflang="x-default" href="https://www.casamigo.net/mcp/example/"/></url>
</urlset>'''
    result, removed, alternates = retire_sitemap(source)
    assert (removed, alternates) == (2, 1)
    root = ET.fromstring(result)
    assert len(root) == 1
    assert root[0].find(f'{{{SITEMAP}}}loc').text == 'https://www.casamigo.net/properties/'
    assert root[0].find(f'{{{XHTML}}}link').get('href') == 'https://www.casamigo.net/es/properties/'
    assert retire_sitemap(result)[1:] == (0, 0)
