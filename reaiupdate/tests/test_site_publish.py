import json
from unittest.mock import patch

import pytest

from lib import site_publish


def test_dataset_replaces_complete_file_atomically(tmp_path, monkeypatch):
    monkeypatch.setattr(site_publish, 'DATA_ROOT', tmp_path)
    path = tmp_path / 'market-ticker.json'
    path.write_text('{"previous":true}')
    replace = site_publish.os.replace

    def inspect_replace(source, target):
        assert path.read_text() == '{"previous":true}'
        assert json.loads(source.read_text())['data'] == {'en': 'English', 'es': 'Español'}
        assert source.parent == target.parent == tmp_path
        replace(source, target)

    with patch.object(site_publish.os, 'replace', side_effect=inspect_replace) as operation:
        site_publish.write_dataset('market-ticker', {'en': 'English', 'es': 'Español'})
    operation.assert_called_once()
    assert json.loads(path.read_text())['data']['es'] == 'Español'
    assert list(tmp_path.iterdir()) == [path]


def test_failed_replace_preserves_previous_dataset_and_cleans_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(site_publish, 'DATA_ROOT', tmp_path)
    path = tmp_path / 'daily-pick.json'
    path.write_text('{"previous":true}')
    with patch.object(site_publish.os, 'replace', side_effect=OSError('disk failure')):
        with pytest.raises(OSError):
            site_publish.write_dataset('daily-pick', {'en': 'new'})
    assert path.read_text() == '{"previous":true}'
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize('name', ['../escape', '/absolute', '', 'a/b'])
def test_dataset_names_cannot_escape_root(name, tmp_path, monkeypatch):
    monkeypatch.setattr(site_publish, 'DATA_ROOT', tmp_path)
    with pytest.raises(ValueError):
        site_publish.write_dataset(name, {})
    assert list(tmp_path.iterdir()) == []


def test_explicit_site_mode_ignores_loaded_webflow_key(monkeypatch):
    monkeypatch.setenv('WEBFLOW_API_KEY', 'unusable-test-key')
    monkeypatch.setenv('PUBLISH_TARGET', 'site')
    assert not site_publish.webflow_configured()


def test_locale_fragments_merge_instead_of_overwriting(tmp_path, monkeypatch):
    monkeypatch.setattr(site_publish, 'DATA_ROOT', tmp_path)
    site_publish.write_localized_dataset('daily-pick', 'en', {'html': 'English'})
    site_publish.write_localized_dataset('daily-pick', 'es', {'html': 'Español'})
    assert site_publish.read_dataset('daily-pick') == {
        'en': {'html': 'English'}, 'es': {'html': 'Español'}}


def test_locale_merge_preserves_other_fragment_on_failed_write(tmp_path, monkeypatch):
    monkeypatch.setattr(site_publish, 'DATA_ROOT', tmp_path)
    site_publish.write_localized_dataset('daily-pick', 'en', {'html': 'English'})
    with patch.object(site_publish.os, 'replace', side_effect=OSError('disk failure')):
        with pytest.raises(OSError):
            site_publish.write_localized_dataset('daily-pick', 'es', {'html': 'Español'})
    assert site_publish.read_dataset('daily-pick') == {'en': {'html': 'English'}}


@pytest.mark.parametrize('locale', ['spanish', 'e', '', 'EN'])
def test_locale_codes_are_validated(locale, tmp_path, monkeypatch):
    monkeypatch.setattr(site_publish, 'DATA_ROOT', tmp_path)
    with pytest.raises(ValueError):
        site_publish.write_localized_dataset('daily-pick', locale, {})

