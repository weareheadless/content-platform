from webflow.home_market_desk import build_home_market_desk


def _package(city="Playa del Carmen", slug="playa-del-carmen", as_of="2026-09-21T11:30:00Z"):
    return {
        "schema_version": "city-brochure.v1",
        "city": {"name": city, "slug": slug},
        "as_of": as_of,
        "market_state": "Selective growth",
        "availability": {"state": "partial", "priced_developments": 118, "total_developments": 185},
        "metrics": {"median_price_sqm": {"value": 68550, "currency": "MXN", "unit": "MXN/m²"}},
        "research": {
            "research_status": "grounded",
            "market_thesis": "<p>Buyer choice has widened in selected areas.</p><script>alert(1)</script>",
            "tailwinds": ["Transit investment supports access."],
            "headwinds": ["Full unit-level inventory is not available."],
            "gaps": ["Utility details remain incomplete."],
        },
        "research_manifest": {"confidence": "High", "source_count": 43, "grounding_source_count": 32},
        "validation": {"publication_ready": True},
        "shortlist": [
            {
                "property_listing_id": "listing-1",
                "development_name": "Casa Centro",
                "public_url": "https://www.casamigo.net/property/casa-centro",
                "image_url": "https://cdn.casamigo.net/casa.jpg",
                "image_alt": "Casa Centro exterior",
                "neighborhood": "Centro",
                "price_usd_min": 150000,
                "price_usd_max": 220000,
                "price_source": "webflow_api_default_price",
                "price_per_sqm": 4200,
                "change_label": "New this week",
                "opportunity_category": "Value Opportunity",
            },
            {
                "property_listing_id": "bad-url",
                "development_name": "Unsafe Link",
                "public_url": "javascript:alert(1)",
                "image_url": "https://cdn.casamigo.net/unsafe.jpg",
                "price_usd_min": 100000,
                "price_usd_max": 120000,
            },
        ],
    }


def test_home_market_desk_exposes_buyer_fields_not_partial_inventory_claims():
    pulse = {
        "as_of": "2026-09-24T17:00:00Z",
        "coverage": {"active_developments": 723, "priced_developments": 314, "history_developments": 352},
        "metrics": [{
            "scope": "city", "city": "Playa del Carmen", "currency": "MXN", "unit_type": "1_bed",
            "median_price_sqm": 70000, "p25_price_sqm": 65000, "p75_price_sqm": 76000,
            "development_count": 12, "total_developments": 185, "fresh_development_count": 12,
            "trend_state": "insufficient_history", "matched_developments": 1, "change_percent": None,
        }],
    }
    result = build_home_market_desk(
        {"playa-del-carmen": _package()},
        {"results": [{"slug": "playa-del-carmen", "publication_ready": True}]},
        pulse,
        now="2026-09-25T00:00:00Z",
    )
    city = result["cities"][0]
    assert result["regional"]["active_developments"] == 723
    assert city["brief_status"] == "current"
    assert city["pricing_coverage"] == {"priced": 118, "total": 185, "percent": 64}
    assert city["listings"][0]["price_usd_min"] == 150000
    assert city["listings"][0]["brief_label"] == "New to this brief"
    assert "availability" not in city["listings"][0]
    assert "unit" not in city["listings"][0]
    assert city["pulse_metrics"][0]["change_percent"] is None
    assert "<script" not in city["thesis"]
    assert all(item["url"].startswith("https://www.casamigo.net/") for item in city["listings"])


def test_home_market_desk_suppresses_a_stale_city_shortlist():
    packages = {
        "playa-del-carmen": _package(),
        "puerto-morelos": _package("Puerto Morelos", "puerto-morelos", "2026-09-10T00:00:00Z"),
    }
    result = build_home_market_desk(
        packages,
        {"failed": [{"slug": "puerto-morelos", "status": "failed"}]},
        {"coverage": {}, "metrics": []},
        now="2026-09-25T00:00:00Z",
    )
    playa = next(city for city in result["cities"] if city["slug"] == "playa-del-carmen")
    puerto = next(city for city in result["cities"] if city["slug"] == "puerto-morelos")
    assert playa["brief_status"] == "current"
    assert playa["listings"]
    assert puerto["brief_status"] == "refresh_failed"
    assert puerto["listings"] == []


def test_home_market_desk_keeps_a_fresh_shortlist_when_the_latest_run_failed():
    """A failed Monday must not blank a city whose package is still usable."""
    result = build_home_market_desk(
        {"playa-del-carmen": _package()},
        {"failed": [{"slug": "playa-del-carmen", "status": "failed"}]},
        {"coverage": {}, "metrics": []},
        now="2026-09-25T00:00:00Z",
    )
    city = result["cities"][0]
    # The package is four days old and grounded, so the city is current even
    # though the latest run's summary records a failure for it.
    assert city["brief_status"] == "current"
    assert [item["name"] for item in city["listings"]] == ["Casa Centro"]


def test_home_market_desk_tolerates_one_missed_weekly_run():
    result = build_home_market_desk(
        {"playa-del-carmen": _package(as_of="2026-09-14T00:00:00Z")},
        {"results": [{"slug": "playa-del-carmen", "publication_ready": True}]},
        {"coverage": {}, "metrics": []},
        now="2026-09-25T00:00:00Z",
    )
    city = result["cities"][0]
    assert city["age_days"] == 11
    assert city["brief_status"] == "current"
    assert city["listings"]


def test_home_market_desk_can_fill_brochure_layout_with_four_valid_developments():
    package = _package()
    package["shortlist"] = [
        {
            "property_listing_id": f"listing-{index}",
            "development_name": f"Casa {index}",
            "public_url": f"https://www.casamigo.net/property/casa-{index}",
            "image_url": f"https://cdn.casamigo.net/casa-{index}.jpg",
            "price_usd_min": 150000 + index * 1000,
        }
        for index in range(1, 7)
    ]
    result = build_home_market_desk(
        {"playa-del-carmen": package},
        {"results": [{"slug": "playa-del-carmen", "publication_ready": True}]},
        {"coverage": {}, "metrics": []},
        now="2026-09-25T00:00:00Z",
    )
    listings = result["cities"][0]["listings"]
    assert len(listings) == 4
    assert [item["id"] for item in listings] == ["listing-1", "listing-2", "listing-3", "listing-4"]


def test_listing_images_are_served_from_the_site_data_host():
    from webflow.home_market_desk import self_hosted_image

    assert self_hosted_image(
        'https://cdn.prod.website-files.com/686dd0050aa32faae1548349/abc_10.webp'
    ) == 'https://static.casamigo.net/assets/casamigo/webflow/686dd0050aa32faae1548349/abc_10.webp'
    assert self_hosted_image(
        'https://cdn.prod.website-files.com/686dd0040aa32faae15482d1%2Fabc.webp'
    ) == 'https://static.casamigo.net/assets/casamigo/webflow/686dd0040aa32faae15482d1/abc.webp'
    assert self_hosted_image('https://static.casamigo.net/property-images/wire/a.webp') == (
        'https://static.casamigo.net/property-images/wire/a.webp')
    assert self_hosted_image('') == ''


def test_gallery_images_are_self_hosted_without_changing_shape():
    from webflow.home_market_desk import self_hosted_gallery

    mapped = self_hosted_gallery([
        'https://cdn.prod.website-files.com/acc/two.webp',
        {'url': 'https://cdn.prod.website-files.com/acc/three.webp', 'alt': 'Three'},
        {'url': 'https://static.casamigo.net/property-images/wire/keep.webp'},
    ])
    assert mapped[0] == 'https://static.casamigo.net/assets/casamigo/webflow/acc/two.webp'
    assert mapped[1] == {'url': 'https://static.casamigo.net/assets/casamigo/webflow/acc/three.webp', 'alt': 'Three'}
    assert mapped[2]['url'] == 'https://static.casamigo.net/property-images/wire/keep.webp'
    assert self_hosted_gallery('not-a-list') == 'not-a-list'


def test_article_html_asset_links_are_self_hosted():
    from webflow.home_market_desk import self_hosted_html

    html = ('<a href="https://cdn.prod.website-files.com/acc/doc.pdf">doc</a>'
            '<img src="https://cdn.prod.website-files.com/acc%2Fphoto.webp">')
    mapped = self_hosted_html(html)
    assert 'cdn.prod.website-files.com' not in mapped
    assert 'https://static.casamigo.net/assets/casamigo/webflow/acc/doc.pdf' in mapped
    assert 'https://static.casamigo.net/assets/casamigo/webflow/acc/photo.webp' in mapped
    assert self_hosted_html('<p>plain</p>') == '<p>plain</p>'


def test_home_desk_source_hash_ignores_per_request_timestamps():
    from webflow.home_market_desk import home_desk_source_hash

    payload = build_home_market_desk(
        {"playa-del-carmen": _package()},
        {"results": [{"slug": "playa-del-carmen", "publication_ready": True}]},
        {"as_of": "2026-09-24T17:00:00Z", "coverage": {}, "metrics": []},
        now="2026-09-25T00:00:00Z",
    )
    same = {**payload, "generated_at": "2026-09-26T00:00:00Z", "pulse_as_of": "2026-09-26T00:00:00Z"}
    changed = {**payload, "cities": [{**payload["cities"][0], "thesis": "A different brief."}]}
    assert home_desk_source_hash(payload) == home_desk_source_hash(same)
    assert home_desk_source_hash(payload) != home_desk_source_hash(changed)


def test_home_market_desk_attaches_spanish_city_and_listing_copy():
    from webflow.home_market_desk import attach_spanish_translations

    payload = build_home_market_desk(
        {"playa-del-carmen": _package()},
        {"results": [{"slug": "playa-del-carmen", "publication_ready": True}]},
        {"as_of": "2026-09-24T17:00:00Z", "coverage": {}, "metrics": []},
        now="2026-09-25T00:00:00Z",
    )
    localized = attach_spanish_translations(payload, {
        "source_hash": "abc",
        "translated_at": "2026-09-25T01:00:00Z",
        "cities": {
            "playa-del-carmen": {
                "market_state": "Crecimiento selectivo",
                "thesis": "La oferta se ha ampliado.",
                "tailwinds": ["La inversión en transporte mejora el acceso."],
                "headwinds": ["No hay inventario completo por unidad."],
                "known_gaps": ["Faltan detalles de servicios."],
                "research_confidence": "Alta",
                "listings": {"listing-1": {"brief_label": "Nuevo en este resumen"}},
            }
        },
    })
    city = localized["cities"][0]
    assert city["market_state"] == "Selective growth"
    assert city["translations"]["es"]["market_state"] == "Crecimiento selectivo"
    assert city["translations"]["es"]["thesis"] == "La oferta se ha ampliado."
    assert city["listings"][0]["translations"]["es"]["brief_label"] == "Nuevo en este resumen"
    assert localized["translations"]["es"]["source_hash"] == "abc"
