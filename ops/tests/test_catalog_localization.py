from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from ops import import_webflow_cms_to_payload as importer


def test_product_localization_uses_shared_export_id_not_translated_slug():
    primary = [{'id': 'shared-id', 'fieldData': {'name': 'Xexen', 'slug': 'xexen-xakah-tulum'}}]
    spanish = [{'id': 'shared-id', 'fieldData': {'name': 'Xexen', 'slug': 'xexen-y-xakah-tulum'}}]
    document, = importer.localized_products(spanish, {}, primary)
    assert document['lookupSlug'] == 'xexen-xakah-tulum'
    assert document['data']['slug'] == 'xexen-y-xakah-tulum'
    assert 'canonicalUrl' not in document['data'], 'The shared canonical override is not localized'


def test_category_localization_keeps_translated_fields_without_overwriting_shared_fields():
    primary = [{'id': 'category-id', 'fieldData': {'name': 'Category', 'slug': 'category'}}]
    spanish = [{'id': 'category-id', 'fieldData': {
        'name': 'Categoría', 'slug': 'categoria', 'description': '<p>Descripción</p>'}}]
    document, = importer.localized_categories(spanish, primary)
    assert document['lookupSlug'] == 'category'
    assert document['data'] == {'title': 'Categoría', 'slug': 'categoria', 'description': 'Descripción'}


def test_missing_cross_locale_identity_fails_instead_of_guessing_by_name():
    with pytest.raises(ValueError, match='primary identity'):
        importer.localized_products([{'id': 'missing', 'fieldData': {'name': 'X', 'slug': 'x'}}], {}, [])


def test_catalog_auth_error_is_not_reported_as_a_missing_document():
    with patch.object(importer.urllib.request, 'urlopen',
                      side_effect=HTTPError('https://example.invalid', 401, 'Unauthorized', {}, None)):
        with pytest.raises(RuntimeError, match='HTTP 401'):
            importer.read_document('https://example.invalid', 'unusable', 'products', 'en', slug='x')


def test_archived_and_draft_items_are_never_imported():
    primary = [
        {'id': 'live', 'fieldData': {'name': 'Live', 'slug': 'live'}},
        {'id': 'archived', 'isArchived': True, 'fieldData': {'name': 'Archived', 'slug': 'archived'}},
        {'id': 'draft', 'isDraft': True, 'fieldData': {'name': 'Draft', 'slug': 'draft'}},
    ]
    documents = importer.products(primary, {})
    assert [document['data']['slug'] for document in documents] == ['live']
    spanish = [
        {'id': 'live', 'fieldData': {'name': 'Live', 'slug': 'live'}},
        {'id': 'archived', 'isArchived': True, 'fieldData': {'name': 'Archivado', 'slug': 'archivado'}},
    ]
    localized = importer.localized_products(spanish, {}, primary)
    assert [document['lookupSlug'] for document in localized] == ['live']


def test_spanish_pass_never_writes_the_shared_location_group():
    primary = [{'id': 'shared', 'fieldData': {'name': 'Petrus', 'slug': 'petrus'}}]
    spanish = [{'id': 'shared', 'fieldData': {'name': 'Petrus', 'slug': 'petrus', 'city-2': 'other-city'}}]
    document, = importer.localized_products(spanish, {'other-city': {'name': 'Playa del Carmen'}}, primary)
    assert 'location' not in document['data'], 'location is shared, so a localized pass must not overwrite it'
