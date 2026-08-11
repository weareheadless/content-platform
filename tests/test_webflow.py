# -*- coding: utf-8 -*-
"""Tests for the Webflow CMS sync (mcp_server/webflow.py).

Verifies:
  - unconfigured -> everything is a no-op (skipped)
  - upsert creates when the mcp-slug is new, updates when it exists
  - the field payload carries the right text fields (incl. listing-url)
  - sync_catalog dry-run reports created/updated without writing
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, webflow  # noqa: E402


def _fake_dev(slug="purple-savage", name="Purple Savage"):
    return {
        "slug": slug, "name": name, "location": "Playa del Carmen",
        "property_type": "Condo", "zone": "Centro", "marketer": "CIELO MAYA",
        "delivery": "nov-2027", "delivery_status": "under_construction",
        "last_verified": "2026-08-10",
    }


def _fake_payload():
    return {
        "development": {"name": "Purple Savage", "delivery": "nov-2027",
                        "delivery_status": "under_construction"},
        "structured": {
            "price_range": "2,350,000 - 5,320,000 MXN", "currency": "MXN",
            "unit_types": "Studio, 1 & 2 Bed", "amenities": ["pool", "gym"],
            "description": "56-unit development", "confidence": 0.6,
        },
        "documents": {"primary": [], "secondary": [], "other": []},
        "gallery": [], "construction_updates": [], "videos": [],
        "stats": {},
    }


class WebflowConfigTest(unittest.TestCase):
    def test_unconfigured_is_noop(self):
        with mock.patch.object(config, "WEBFLOW_ENABLED", False), \
             mock.patch.object(config, "WEBFLOW_API_KEY", ""), \
             mock.patch.object(config, "WEBFLOW_COLLECTION_ID", ""):
            self.assertFalse(webflow.configured())
            self.assertEqual(webflow.upsert_development_item(_fake_dev()), "skipped")
            self.assertEqual(webflow.sync_catalog(), {"created": 0, "updated": 0, "skipped": 0})

    def test_configured_requires_all_parts(self):
        with mock.patch.object(config, "WEBFLOW_ENABLED", True), \
             mock.patch.object(config, "WEBFLOW_API_KEY", "k"), \
             mock.patch.object(config, "WEBFLOW_COLLECTION_ID", ""):
            self.assertFalse(webflow.configured())


def _fake_get(fields=None, items=None):
    """A requests.get mock that dispatches on URL (collection vs items)."""
    items = items or []
    total = len(items)

    def _get(url, **kwargs):
        if url.endswith("/items"):
            return mock.Mock(**{
                "raise_for_status.return_value": None,
                "json.return_value": {"items": items,
                                      "pagination": {"total": total}},
            })
        return mock.Mock(**{
            "raise_for_status.return_value": None,
            "json.return_value": {"fields": fields or []},
        })

    return _get


class UpsertWebflowTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(config, "WEBFLOW_ENABLED", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(config, "WEBFLOW_API_KEY", "test-key")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(config, "WEBFLOW_COLLECTION_ID", "col_123")
        patcher.start()
        self.addCleanup(patcher.stop)
        # Reset caches between tests.
        webflow._items_cache = None
        webflow._items_cache_ts = 0.0
        webflow._collection_fields_cache = None
        webflow._collection_fields_ts = 0.0

    def test_creates_when_slug_is_new(self):
        dev = _fake_dev()
        fields = [{"name": "MCP Slug", "key": "mcp-slug"},
                  {"name": "Listing URL", "key": "listing-url"}]
        with mock.patch.object(webflow.requests, "get", side_effect=_fake_get(fields=fields)), \
             mock.patch.object(webflow.requests, "post") as m_post:
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "created")
        m_post.assert_called_once()
        body = m_post.call_args.kwargs["json"]
        self.assertIn("fieldData", body)
        fd = body["fieldData"]
        self.assertEqual(fd["name"], "Purple Savage")
        self.assertEqual(fd["mcp-slug"], "purple-savage")
        self.assertEqual(fd["listing-url"], "https://static.casamigo.net/listing/purple-savage")
        self.assertEqual(fd["delivery-status"], "under_construction")
        self.assertEqual(fd["price-range"], "2,350,000 - 5,320,000 MXN")

    def test_updates_when_slug_exists(self):
        dev = _fake_dev()
        items = [{"id": "item_42", "fieldData": {"mcp-slug": "purple-savage"}}]
        with mock.patch.object(webflow.requests, "get", side_effect=_fake_get(items=items)), \
             mock.patch.object(webflow.requests, "patch") as m_patch, \
             mock.patch.object(webflow.requests, "post") as m_post:
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "updated")
        m_patch.assert_called_once()
        m_post.assert_not_called()
        self.assertEqual(
            m_patch.call_args.args[0].endswith("/items/item_42"), True)

    def test_sync_catalog_dry_run_reports_without_writing(self):
        dev = _fake_dev()
        with mock.patch.object(webflow, "configured", return_value=True), \
             mock.patch.object(webflow, "db") as m_db, \
             mock.patch.object(webflow.requests, "get", side_effect=_fake_get()), \
             mock.patch.object(webflow.requests, "post") as m_post:
            m_db.list_developments.return_value = [dev]
            m_db.get_documents.return_value = [{"id": 1}]  # has docs
            stats = webflow.sync_catalog(dry_run=True)

        self.assertEqual(stats["created"], 1)
        m_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
