import pytest

from ops.verify_category_membership import matches, matrix

CITY = 'city-tulum'


def product(**overrides):
    fields = {
        'slug': 'aak-g01-tulum',
        'city-2': CITY,
        'region': 'Region 15',
        'delivery-status-text': 'Ready',
        'default-price-min': 140803,
    }
    fields.update(overrides)
    return {'fieldData': fields, 'isArchived': False, 'isDraft': False}


def category(**overrides):
    fields = {'slug': 'region-15', 'city': CITY, 'region': 'Region 15', 'price-min': 0, 'price-2': 1000000}
    fields.update(overrides)
    return {'fieldData': fields}


def test_city_region_and_price_bounds():
    assert matches(product(), category())
    assert not matches(product(**{'city-2': 'other'}), category())
    assert not matches(product(region='Aldea Zama'), category())
    assert not matches(product(**{'default-price-min': 250000}), category(region=None, **{'price-2': 200000}))
    assert not matches(product(**{'default-price-min': 200000}), category(region=None, **{'price-2': 200000})), (
        'price-2 is exclusive; the observed grids exclude a product priced exactly at the ceiling')


def test_price_floor_is_inclusive_and_missing_price_never_matches_a_bounded_category():
    assert matches(product(**{'default-price-min': 150000}), category(region=None, **{'price-min': 150000}))
    assert not matches(product(**{'default-price-min': 149999}), category(region=None, **{'price-min': 150000}))
    assert not matches(product(**{'default-price-min': None}), category(region=None, **{'price-min': 100000}))


def test_delivery_is_case_insensitive_and_optional():
    assert matches(product(**{'delivery-status-text': 'immediate'}), category(region=None, **{'delivery-2': 'Immediate'}))
    assert not matches(product(**{'delivery-status-text': 'Ready'}), category(region=None, **{'delivery-2': 'Immediate'}))
    assert matches(product(**{'delivery-status-text': None}), category(region=None))


def test_archived_and_draft_products_never_match():
    archived = product()
    archived['isArchived'] = True
    draft = product()
    draft['isDraft'] = True
    assert not matches(archived, category())
    assert not matches(draft, category())


def test_property_type_is_not_a_filter():
    typed = category(**{'type-2': ['villa']})
    assert matches(product(**{'available-property-types': ['apartment']}), typed), (
        'The rendered grids do not filter by property type')


def test_matrix_reports_exact_and_diff():
    products = [product(), product(slug='second', **{'city-2': 'other'})]
    categories = [category()]
    truth = {'region-15': {'slugs': ['aak-g01-tulum']}}
    result = matrix(products, categories, truth)
    assert result['exact'] == 1
    row = result['rows'][0]
    assert row['members'] == ['aak-g01-tulum']
    assert row['missing'] == [] and row['extra'] == [] and row['exact'] is True
