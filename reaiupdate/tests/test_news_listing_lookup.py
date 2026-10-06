from unittest.mock import patch

from lib.news_store import _news_key, fetch_news_for_listing


def test_news_key_handles_listing_urls_and_accents():
    assert _news_key("https://www.casamigo.net/property/las-palmas-tulum/") == "las-palmas-tulum"
    assert _news_key("https://casamigo.net/property/café-bahia") == "cafe-bahia"


def test_fetch_news_for_listing_matches_url_exactly_and_uses_name_fallback():
    items = [
        {"development_name": "Maia", "property_url": "https://www.casamigo.net/property/maia"},
        {"development_name": "Maia Residences", "property_url": "https://www.casamigo.net/property/maia-residences"},
        {"development_name": "Café Bahia", "property_url": "", "timestamp": "2026-09-23T00:00:00Z"},
    ]
    with patch("lib.news_store._scroll_events", return_value=items):
        assert [item["development_name"] for item in fetch_news_for_listing(object(), "maia")] == ["Maia"]
        assert [item["development_name"] for item in fetch_news_for_listing(object(), "cafe-bahia")] == ["Café Bahia"]
