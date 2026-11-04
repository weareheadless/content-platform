import json

import pytest

from ops import reconcile_casamigo_catalogue as reconcile


def test_plan_joins_translations_by_source_id_and_never_repairs_hidden(tmp_path, monkeypatch):
    cms = tmp_path / 'cms'
    cms.mkdir()
    records = {
        'cities': [{'id': 'a', 'fieldData': {'name': 'Tulum'}},
                   {'id': 'b', 'fieldData': {'name': 'Tankah'}}],
        'property': [
            {'id': 'live', 'fieldData': {'slug': 'english', 'city-2': 'a'}},
            {'id': 'hidden', 'isDraft': True, 'fieldData': {'slug': 'hidden', 'city-2': 'a'}},
        ],
        'property.items.es': [
            {'id': 'live', 'fieldData': {'slug': 'espanol', 'city-2': 'b'}},
            {'id': 'hidden', 'fieldData': {'slug': 'oculto', 'city-2': 'b'}},
        ],
    }
    for name, data in records.items():
        filename = f'{name}.json' if name.endswith('.es') else f'{name}.items.json'
        (cms / filename).write_text(json.dumps(data))
    monkeypatch.setattr(reconcile, 'EXPORT', tmp_path)
    work = reconcile.plan()
    assert work['hidden'] == ['hidden']
    assert work['misplaced'] == [{'slug': 'english', 'city': 'Tulum', 'region': None}]


def test_failed_read_is_durable_failure_not_success(tmp_path, monkeypatch):
    monkeypatch.setattr(reconcile, 'call', lambda *args, **kwargs: (503, {}))
    output = tmp_path / 'receipt.json'
    result = reconcile.run({'hidden': ['hidden'], 'misplaced': []}, 'unusable', output)
    assert result['problems']
    assert json.loads(output.read_text())['problems']


def test_withdraw_does_not_create_an_empty_draft_first(tmp_path, monkeypatch):
    calls = []
    def call(path, body=None, **kwargs):
        calls.append(body)
        if body is None:
            return 200, {'document': {'id': 1, '_status': 'published'}, 'documentHash': 'hash'}
        return 200, {'document': {'id': 1, '_status': 'draft'}, 'documentHash': 'after'}
    monkeypatch.setattr(reconcile, 'call', call)
    result = reconcile.run({'hidden': ['hidden'], 'misplaced': []}, 'unusable', tmp_path / 'receipt.json')
    assert [body['operation'] for body in calls if body] == ['unpublish']
    assert result['withdrawn'] == 1


def test_location_repairs_are_draft_only_and_preserve_other_fields(tmp_path, monkeypatch):
    calls = []
    document = {'id': 2, '_status': 'published', 'location': {'address': 'Owner address', 'city': 'Wrong'}}
    def call(path, body=None, **kwargs):
        calls.append(body)
        if body is None:
            return 200, {'document': document, 'documentHash': 'hash'}
        return 200, {'document': {**document, **body['data'], '_status': 'draft'}, 'documentHash': 'after'}
    monkeypatch.setattr(reconcile, 'call', call)
    result = reconcile.run({'hidden': [], 'misplaced': [{'slug': 'live', 'city': 'Tulum', 'region': None}]},
                           'unusable', tmp_path / 'receipt.json')
    writes = [body for body in calls if body]
    assert [body['operation'] for body in writes] == ['update']
    assert writes[0]['data']['location']['address'] == 'Owner address'
    assert writes[0]['data']['location']['region'] is None
    assert result['staged'] == 1


def test_ambiguous_write_stops_without_retry_or_next_record(tmp_path, monkeypatch):
    calls = []
    def call(path, body=None, **kwargs):
        calls.append(body)
        if body is None:
            return 200, {'document': {'id': 1, '_status': 'published'}, 'documentHash': 'hash'}
        return 0, {}
    monkeypatch.setattr(reconcile, 'call', call)
    output = tmp_path / 'receipt.json'
    result = reconcile.run({'hidden': ['first', 'second'], 'misplaced': []}, 'unusable', output)
    assert len(calls) == 2
    assert result['problems']
    assert result['records'][0]['state'] == 'unverified'
    assert json.loads(output.read_text())['records'][0]['documentId'] == 1


def test_existing_receipt_cannot_be_overwritten(tmp_path):
    output = tmp_path / 'receipt.json'
    output.write_text('original')
    with pytest.raises(FileExistsError):
        reconcile.run({'hidden': [], 'misplaced': []}, 'unusable', output)
    assert output.read_text() == 'original'


def test_write_intent_is_durable_before_sending_mutation(tmp_path, monkeypatch):
    output = tmp_path / 'receipt.json'
    def call(path, body=None, **kwargs):
        if body is None:
            return 200, {'document': {'id': 1, '_status': 'published'}, 'documentHash': 'hash'}
        record, = json.loads(output.read_text())['records']
        assert record['state'] == 'write-intent'
        assert record['expectedHash'] == 'hash'
        return 200, {'document': {'id': 1, '_status': 'draft'}, 'documentHash': 'after'}
    monkeypatch.setattr(reconcile, 'call', call)
    assert reconcile.run({'hidden': ['hidden'], 'misplaced': []}, 'unusable', output)['state'] == 'completed'
