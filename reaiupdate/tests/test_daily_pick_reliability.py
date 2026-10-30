from intelligence import generate_daily_pickv2 as alpha
from unittest.mock import patch


def _candidate(**overrides):
    candidate = {
        "dev_name": "Luna",
        "webflow_id": "listing-id",
        "property_url": "",
        "images": [
            "https://static.casamigo.net/photo-1.webp",
            "https://static.casamigo.net/photo-2.webp",
            "https://static.casamigo.net/photo-3.webp",
        ],
        "unit_price_usd": 461319,
        "size_m2": 106,
        "price_m2": 4370,
        "market_m2": 4813,
        "delta_pct": -9.2,
        "u_type": "1 Bed",
        "city": "Playa del Carmen",
    }
    candidate.update(overrides)
    return candidate


def _copy():
    return {
        "en": {"title": "Luna: Value Play", "body": "A strong value entry.", "cta": "View Full Analysis"},
        "es": {"title": "Luna: oportunidad de valor", "body": "Una oportunidad atractiva.", "cta": "Ver análisis"},
    }


def test_property_url_canonicalizer_rejects_homepage_and_non_property_routes():
    assert alpha.canonical_property_url("https://www.casamigo.net/property/luna-playa-del-carmen") == (
        "https://www.casamigo.net/property/luna-playa-del-carmen"
    )
    assert alpha.canonical_property_url("https://www.casamigo.net/") == ""
    assert alpha.canonical_property_url("https://www.casamigo.net/pulse") == ""
    assert alpha.canonical_property_url("#") == ""


def test_candidate_derives_property_url_from_active_webflow_slug_and_requires_gallery():
    candidate = _candidate()
    listing = {"isArchived": False, "isDraft": False, "fieldData": {"slug": "luna-playa-del-carmen"}}

    assert alpha.prepare_alpha_candidate(candidate, listing)
    assert candidate["property_url"] == "https://www.casamigo.net/property/luna-playa-del-carmen"
    assert len(candidate["images"]) == 3

    one_photo = _candidate(images=["https://static.casamigo.net/only.webp"])
    assert not alpha.prepare_alpha_candidate(one_photo, listing)


def test_candidate_uses_canonical_webflow_gallery_over_catalog_image_mirrors():
    candidate = _candidate()
    listing = {
        "isArchived": False,
        "isDraft": False,
        "fieldData": {
            "slug": "luna-playa-del-carmen",
            "slider-images": [
                {"url": "https://cdn.prod.website-files.com/site/asset1_LOBBY.webp"},
                {"url": "https://cdn.prod.website-files.com/site/asset2_BEDROOM.webp"},
            ],
        },
    }

    assert alpha.prepare_alpha_candidate(candidate, listing)
    assert candidate["images"] == [
        "https://cdn.prod.website-files.com/site/asset1_LOBBY.webp",
        "https://cdn.prod.website-files.com/site/asset2_BEDROOM.webp",
    ]


def test_widget_generates_four_real_slides_and_a_canonical_cta():
    candidate = _candidate(property_url="https://www.casamigo.net/property/luna-playa-del-carmen")
    widget = alpha.generate_html_widget(candidate, _copy(), lang="en")

    assert widget.count('class="swiper-slide"') == 3
    assert 'href="https://www.casamigo.net/property/luna-playa-del-carmen"' in widget
    assert 'href="#"' not in widget
    assert "new Swiper" in widget


def test_richtext_readback_accepts_whitespace_normalization_but_checks_slides_and_cta():
    candidate = _candidate(property_url="https://www.casamigo.net/property/luna-playa-del-carmen")
    expected = alpha.generate_html_widget(candidate, _copy(), lang="es")

    assert alpha.alpha_html_readback_matches(expected.replace("\n", "\r\n"), expected)
    assert not alpha.alpha_html_readback_matches(expected.replace("photo-2.webp", "wrong.webp"), expected)
    assert not alpha.alpha_html_readback_matches(expected.replace("href=\"https://www.casamigo.net/property/luna-playa-del-carmen\"", 'href="#"'), expected)

    rewritten = expected
    for index in range(1, 4):
        rewritten = rewritten.replace(
            f"https://static.casamigo.net/photo-{index}.webp",
            f"https://cdn.prod.website-files.com/686dd0050aa32faae1548349/"
            f"6ac7053b29db2c2ab83277c{index}_photo-{index}.webp",
        )
    assert alpha.alpha_html_readback_matches(rewritten, expected)


def test_staged_locale_readback_normalizes_reference_and_requires_ready_status():
    expected_html = alpha.generate_html_widget(
        _candidate(property_url="https://www.casamigo.net/property/luna-playa-del-carmen"),
        _copy(),
        lang="en",
    )
    expected = {
        "name": "Analyst Pick - Luna",
        "listing-reference": "listing-id",
        "custom-html-embed": expected_html,
    }
    fields = {
        "name": "Analyst Pick - Luna",
        "listing-reference": {"id": "listing-id"},
        "custom-html-embed": expected_html,
    }

    assert alpha.staged_locale_matches(fields, False, expected)
    assert not alpha.staged_locale_matches(fields, True, expected)


def test_stage_payload_explicitly_sets_ready_state_and_uses_locale_id():
    html = alpha.generate_html_widget(
        _candidate(property_url="https://www.casamigo.net/property/luna-playa-del-carmen"),
        _copy(),
        lang="en",
    )
    expected_fields = {
        "name": "Analyst Pick - Luna",
        "listing-reference": "listing-id",
        "custom-html-embed": html,
    }

    class Response:
        def __init__(self, payload=None):
            self.payload = payload or {}

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    with patch.object(alpha.requests, "patch", return_value=Response()) as patch_request, patch.object(
        alpha.requests,
        "get",
        return_value=Response({"items": [{"isDraft": False, "fieldData": expected_fields}]}),
    ):
        assert alpha.update_webflow_item_content_with_retry(
            "spotlight-id", "listing-id", html, "Analyst Pick - Luna", "locale-es"
        )

    staged = patch_request.call_args.kwargs["json"]["items"][0]
    assert staged["cmsLocaleId"] == "locale-es"
    assert staged["isDraft"] is False


def test_listing_locale_variant_check_requires_referenced_item_in_locale():
    alpha._LISTING_LOCALE_CACHE.clear()

    class Response:
        def __init__(self, status_code):
            self.status_code = status_code

    with patch.object(alpha.requests, "get", return_value=Response(404)):
        assert not alpha.webflow_listing_has_locale("listing-id", "locale-es")

    with patch.object(alpha.requests, "get", return_value=Response(200)):
        assert alpha.webflow_listing_has_locale("listing-id", "locale-en")

    alpha._LISTING_LOCALE_CACHE.clear()
