# -*- coding: utf-8 -*-
"""`scripts/ensure_wix_listing_fields.py`: idempotent field provisioning.

The script reads the live collection schema through the Wix Data collections
API. These tests mock that HTTP boundary and assert the one thing that matters:
a dry run never writes, and `--apply` creates only a field that is missing.
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ensure_wix_listing_fields.py"


def load_script():
    spec = importlib.util.spec_from_file_location("ensure_wix_listing_fields", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ensure_fields = load_script()


class EnsureWixListingFieldsTest(unittest.TestCase):
    def setUp(self):
        self.present = [{"key": "title"}, {"key": "slug"}]
        self.calls = []

        def fake_request(method, url, *, headers, **kwargs):
            self.calls.append((method, url, kwargs.get("json")))
            if method is ensure_fields.wix_service.requests.get:
                return {"collection": {"fields": self.present}}
            return {"field": (kwargs.get("json") or {}).get("field")}

        for patcher in (
            mock.patch.object(ensure_fields.wix_service, "_request",
                              side_effect=fake_request),
            mock.patch.object(ensure_fields.wix_service, "_headers",
                              return_value={"Authorization": "test"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _methods(self):
        return [call[0] for call in self.calls]

    def test_dry_run_reports_the_missing_field_and_posts_nothing(self):
        result = ensure_fields.ensure(apply=False, logger=lambda *_: None)
        self.assertEqual(result["planned"], ["priceHistory"])
        self.assertEqual(result["created"], [])
        self.assertEqual(result["already_present"], [])
        self.assertEqual(self._methods(),
                         [ensure_fields.wix_service.requests.get])

    def test_apply_posts_the_missing_field_to_the_collection(self):
        result = ensure_fields.ensure(apply=True, logger=lambda *_: None)
        self.assertEqual(result["created"], ["priceHistory"])
        self.assertEqual(result["planned"], [])
        posts = [call for call in self.calls
                 if call[0] is ensure_fields.wix_service.requests.post]
        self.assertEqual(len(posts), 1)
        _, url, body = posts[0]
        # `create-field` is the call that adds a field; the `/fields`
        # sub-resource answered 404 against the live collection.
        self.assertEqual(
            url, f"{ensure_fields.config.WIX_API_BASE}/data/v2/collections/create-field")
        self.assertEqual(body, {"dataCollectionId": str(ensure_fields.config.WIX_LISTINGS_COLLECTION), "field": {
            "key": "priceHistory",
            "displayName": "Price history",
            "type": "TEXT",
        }})

    def test_apply_is_idempotent_when_the_field_already_exists(self):
        self.present.append({"key": "priceHistory"})
        result = ensure_fields.ensure(apply=True, logger=lambda *_: None)
        self.assertEqual(result["already_present"], ["priceHistory"])
        self.assertEqual(result["created"], [])
        self.assertEqual(self._methods(),
                         [ensure_fields.wix_service.requests.get])


if __name__ == "__main__":
    unittest.main()
