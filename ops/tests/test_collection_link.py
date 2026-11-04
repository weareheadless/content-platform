from unittest.mock import patch

import pytest

from ops import link_casamigo_collections as links


def test_failed_relationship_update_is_not_treated_as_success():
    with patch.object(links, 'call', return_value=(409, {'message': 'mismatch'})) as call:
        with pytest.raises(RuntimeError, match='HTTP 409'):
            links.stage_category('https://example.invalid', 'unusable', 194, 8, 'sha256:old')
    assert call.call_count == 1
    assert call.call_args.args[3]['operation'] == 'update'


def test_draft_write_requires_hash():
    with patch.object(links, 'call', return_value=(200, {})):
        with pytest.raises(RuntimeError):
            links.stage_category('https://example.invalid', 'unusable', 194, 8, 'sha256:old')


def test_read_auth_failure_is_not_a_missing_product():
    with patch.object(links, 'call', return_value=(403, {})):
        with pytest.raises(RuntimeError, match='HTTP 403'):
            links.lookup('https://example.invalid', 'unusable', 'products', 'example')


def test_read_not_found_remains_missing():
    with patch.object(links, 'call', return_value=(404, {})):
        assert links.lookup('https://example.invalid', 'unusable', 'products', 'example') is None
