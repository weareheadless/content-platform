# -*- coding: utf-8 -*-
"""The susimacdonald Headless adapter maps catalog facts onto the live schema.

These tests pin the three decisions that would silently damage the live site if
they drifted:

1. the slug shape, because a changed slug creates a second Wix item and orphans
   the first (the site's routes are `/<name>---<city>`),
2. the price convention, because the collection states sale prices in USD and
   rentals in MXN per month,
3. what the adapter is allowed to overwrite, because `summary` and
   `metaDescription` hold written prose while the catalog holds the developer's
   raw description.
"""
from __future__ import annotations

from mcp_server import wix_headless


DEV = {
    "slug": "canopia-villa",
    "name": "Canopia Villa",
    "location": "Tulum",
    "zone": "Region 15",
    "property_type": "Villa",
    "gmaps_lat": 20.2119,
    "gmaps_lng": -87.4631,
}

PAYLOAD = {
    "structured": {
        "price_range": "12,500,000 - 13,000,000",
        "currency": "MXN",
        "bedrooms_min": 4,
        "bedrooms_max": 4,
        "bathrooms": 4.5,
        "description": "A five-villa development with private pools.",
    },
    "size_m2_max": 429.27,
    "size_m2_min": 380.0,
}


def test_slug_matches_the_live_route_shape():
    assert wix_headless.legacy_slug("Canopia Villa", "Tulum") == "canopia-villa---tulum"
    assert wix_headless.legacy_slug("AAK G01", "Playa del Carmen") == "aak-g01---playa-del-carmen"


def test_city_is_a_kebab_slug():
    data = wix_headless.listing_data(DEV, PAYLOAD)
    assert data["city"] == "tulum"


def test_sale_price_is_converted_to_usd():
    data = wix_headless.listing_data(DEV, PAYLOAD)
    assert data["currency"] == "USD"
    # Converted, not copied: the source is MXN and the live collection is USD.
    assert data["priceFrom"] is not None and data["priceFrom"] < 12_500_000
    assert data["priceFrom"] > 500_000


def test_rental_keeps_mxn_per_month():
    dev = {**DEV, "slug": "rental", "name": "Casa Rental"}
    payload = {
        "structured": {
            "price_range": "24,000",
            "currency": "MXN",
            "listing_type": "Rental",
        },
    }
    data = wix_headless.listing_data(dev, payload)
    assert data["currency"] == "MXN"
    assert data["priceFrom"] == 24_000


def test_generated_prose_is_not_overwritten():
    data = wix_headless.listing_data(DEV, PAYLOAD)
    assert "summary" not in data
    assert "metaDescription" not in data
    assert "description" not in data


def test_property_types_exclude_unit_typologies():
    payload = {
        "structured": {**PAYLOAD["structured"], "unit_types": "4-Bedroom Villas, Penthouse"},
        "size_m2_max": 429.27,
    }
    data = wix_headless.listing_data(DEV, payload)
    assert data["propertyTypes"] == ["villa"]


def test_missing_facts_stay_missing():
    """A development with no numbers must not invent them."""
    data = wix_headless.listing_data(
        {"slug": "x", "name": "X", "location": "Tulum"}, {},
    )
    assert data["bedsFrom"] is None
    assert data["baths"] is None
    assert data["builtArea"] is None
    assert data["priceOnRequest"] is True


def test_authoritative_fields_exclude_prose():
    for prose in ("summary", "metaDescription", "description", "saleStatus", "featured"):
        assert prose not in wix_headless.AUTHORITATIVE_FIELDS


def test_deposit_sheet_withholds_the_price():
    """A sheet that lists down-payments must not publish one as the price."""
    assert wix_headless.price_is_a_deposit(
        "Only 30% down-payment (enganche) amounts are listed, not full unit prices, "
        "so price range and price/m² cannot be computed"
    )
    assert wix_headless.price_is_a_deposit(
        "Only one unit type has both price and size; prices are for 30% down payment, "
        "not full price."
    )


def test_real_prices_survive_a_deposit_mention():
    """A note that merely mentions deposits beside real prices is not a deposit."""
    assert not wix_headless.price_is_a_deposit(
        "most are priced at 3,550,000 MXN ... and the $50,000 apartado / 30% enganche "
        "are deposits, not unit prices."
    )
    assert not wix_headless.price_is_a_deposit(
        "Prices listed appear to be total unit prices for specific payment plans, "
        "not down payments"
    )
    assert not wix_headless.price_is_a_deposit("")
