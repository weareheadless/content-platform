import pytest

from ops.audit_casamigo_migration import retired, route
from ops.import_webflow_html_to_public import retired_path


@pytest.mark.parametrize('path', ['/mcp', '/mcp/', '/mcp/a/index.html',
                                 '/es/mcp', '/es/mcp/', '/es/mcp/a/index.html'])
def test_mcp_retirement_is_symmetric(path):
    assert retired_path(path)
    assert retired(route(path))


@pytest.mark.parametrize('path', ['/', '/es/', '/mcp-other/', '/es/mcp-other/', '/property/mcp/'])
def test_unrelated_routes_are_not_retired(path):
    assert not retired_path(path)
    assert not retired(route(path))


def test_url_normalization_preserves_localized_slug():
    assert route('https://www.casamigo.net/es/property/xexen-y-xakah-tulum?x=1') == (
        '/es/property/xexen-y-xakah-tulum/'
    )
