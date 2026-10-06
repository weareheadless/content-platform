# -*- coding: utf-8 -*-
"""Tests for the Webflow CMS sync (mcp_server/webflow.py).

Verifies:
  - unconfigured -> everything is a no-op (skipped)
  - upsert creates when the mcp-slug is new, updates when it exists
  - the field payload carries the right text fields (incl. listing-url)
    - sync_catalog delegates to the durable-link-only service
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


def _bulk_create_resp(item_id="item_new", es=False):
    """A create response that returns locale variants (bulk endpoint).

    When es=True, includes an ES variant (localization produced it).
    """
    variants = [{"id": item_id, "cmsLocaleId": "prim"}]
    if es:
        variants.append({"id": item_id, "cmsLocaleId": "es_1"})
    return mock.Mock(status_code=202, json=lambda: {"items": variants})


def _fake_get(fields=None, mcp_items=None, prop_items=None):
    """A requests.get mock that dispatches on URL.

    Distinguishes the MCP collection items endpoint (col_123) from the
    Property Listings items endpoint (prop_123) so the listing-reference
    resolution can be tested.
    """
    mcp_items = mcp_items or []
    prop_items = prop_items or []

    def _items_response(items):
        return mock.Mock(**{
            "raise_for_status.return_value": None,
            "json.return_value": {"items": items,
                                  "pagination": {"total": len(items)}},
        })

    def _get(url, **kwargs):
        if url.endswith("/items"):
            if "/collections/prop_123/items" in url:
                return _items_response(prop_items)
            return _items_response(mcp_items)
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
        patcher = mock.patch.object(config, "WEBFLOW_PROPERTY_COLLECTION_ID", "prop_123")
        patcher.start()
        self.addCleanup(patcher.stop)
        # Reset caches between tests.
        webflow._items_cache = None
        webflow._items_cache_ts = 0.0
        webflow._collection_fields_cache = None
        webflow._collection_fields_ts = 0.0
        webflow._property_items_cache = None
        webflow._property_items_ts = 0.0
        # Isolate the ES-locale sync: default to a no-op so the primary
        # EN create/update assertions (single post/patch) hold. Individual
        # tests override this to verify ES behavior.
        self._es_patcher = mock.patch.object(webflow, "_sync_es_locale")
        self._es_patcher.start()
        self.addCleanup(self._es_patcher.stop)
        self._es_fields_patcher = mock.patch.object(webflow, "_es_item_fields",
                                                    return_value={})
        self._es_fields_patcher.start()
        self.addCleanup(self._es_fields_patcher.stop)
        # Deterministic locales for the create/reference-patch path.
        self._locales_patcher = mock.patch.object(webflow, "_locales",
                                                  return_value=("prim", "es_1"))
        self._locales_patcher.start()
        self.addCleanup(self._locales_patcher.stop)

    def test_creates_when_slug_is_new(self):
        dev = _fake_dev()
        fields = [{"name": "MCP Slug", "key": "mcp-slug"},
                  {"name": "Listing Reference", "key": "listing-reference"}]
        prop_items = [{"id": "prop_1", "fieldData": {
            "slug": "purple-savage-playa-del-carmen", "name": "Purple Savage"}}]
        with mock.patch.object(webflow.requests, "get",
                               side_effect=_fake_get(fields=fields, prop_items=prop_items)), \
             mock.patch.object(webflow.requests, "post", return_value=_bulk_create_resp()) as m_post, \
             mock.patch.object(webflow.requests, "patch") as m_patch, \
             mock.patch.object(webflow.catalog, "build_payload", return_value=_fake_payload()):
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "created")
        m_post.assert_called_once()
        self.assertTrue(
            m_post.call_args.args[0].endswith("/items/bulk"))
        body = m_post.call_args.kwargs["json"]
        self.assertIn("fieldData", body)
        fd = body["fieldData"]
        self.assertEqual(fd["name"], "Purple Savage")
        self.assertEqual(fd["mcp-slug"], "purple-savage")
        # the create omits the listing-reference (primary-locale-only); it's
        # set via a separate PATCH to the primary variant
        self.assertNotIn("listing-reference", fd)
        self.assertNotIn("listing-url", fd)
        self.assertEqual(fd["delivery-status"], "under_construction")
        self.assertEqual(fd["price-range"], "2,350,000 - 5,320,000 MXN")
        # the separate primary-locale PATCH sets the reference on the primary
        prim_patch = next(c for c in m_patch.call_args_list
                          if c.kwargs.get("json", {}).get("cmsLocaleId") == "prim")
        self.assertEqual(prim_patch.kwargs["json"]["fieldData"]["listing-reference"], "prop_1")

    def test_listing_reference_name_fallback(self):
        # listing slug doesn't start with the dev slug, but the name matches
        dev = _fake_dev()
        prop_items = [{"id": "prop_9", "fieldData": {
            "slug": "ps-residences-tulum", "name": "Purple Savage"}}]
        with mock.patch.object(webflow.requests, "get",
                               side_effect=_fake_get(prop_items=prop_items)), \
             mock.patch.object(webflow.requests, "post", return_value=_bulk_create_resp()) as m_post, \
             mock.patch.object(webflow.requests, "patch") as m_patch:
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "created")
        create_fd = m_post.call_args.kwargs["json"]["fieldData"]
        self.assertNotIn("listing-reference", create_fd)
        # reference set on primary variant PATCH
        prim_patch = next(c for c in m_patch.call_args_list
                          if c.kwargs.get("json", {}).get("cmsLocaleId") == "prim")
        self.assertEqual(prim_patch.kwargs["json"]["fieldData"]["listing-reference"], "prop_9")

    def test_no_listing_reference_when_no_match(self):
        # no property listing matches -> reference omitted entirely
        dev = _fake_dev()
        with mock.patch.object(webflow.requests, "get", side_effect=_fake_get()), \
             mock.patch.object(webflow.requests, "post", return_value=_bulk_create_resp()) as m_post:
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "created")
        fd = m_post.call_args.kwargs["json"]["fieldData"]
        self.assertNotIn("listing-reference", fd)

    def test_list_unit_types_and_amenities_coerced_to_text(self):
        # extraction can return unit_types/amenities as a list OR a string;
        # Webflow text fields only accept a string
        dev = _fake_dev()
        payload = _fake_payload()
        payload["structured"]["unit_types"] = ["2-bedroom", "3-bedroom"]
        payload["structured"]["amenities"] = "pool, gym"  # string this time
        payload["structured"]["financing_plan"] = "20% down, 36 monthly payments"
        with mock.patch.object(webflow, "catalog") as m_cat, \
             mock.patch.object(webflow.requests, "get", side_effect=_fake_get()), \
             mock.patch.object(webflow.requests, "post", return_value=_bulk_create_resp()) as m_post:
            m_cat.build_payload.return_value = payload
            webflow.upsert_development_item(dev)

        fd = m_post.call_args.kwargs["json"]["fieldData"]
        self.assertEqual(fd["unit-types"], "2-bedroom, 3-bedroom")
        self.assertEqual(fd["amenities"], "pool, gym")
        self.assertEqual(fd["financing-plan"], "20% down, 36 monthly payments")

    def test_plan_limit_409_is_skipped_not_error(self):
        # Webflow plan cap -> POST 409 with the "CMS Database allowed" message.
        # This is not a code-fixable error: upsert returns 'skipped'.
        dev = _fake_dev()
        resp = mock.Mock(
            status_code=409,
            text='{"message":"Conflict: You\'ve created all the items in your '
                 'CMS Database allowed on your current plan. Add CMS Hosting '
                 'to create more."}')
        with mock.patch.object(webflow.requests, "get", side_effect=_fake_get()), \
             mock.patch.object(webflow.requests, "post", return_value=resp) as m_post:
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "skipped")
        m_post.assert_called_once()

    def test_updates_when_slug_exists(self):
        dev = _fake_dev()
        items = [{"id": "item_42", "fieldData": {"mcp-slug": "purple-savage"}}]
        with mock.patch.object(webflow.requests, "get",
                               side_effect=_fake_get(mcp_items=items)), \
             mock.patch.object(webflow.requests, "patch") as m_patch, \
             mock.patch.object(webflow.requests, "post") as m_post:
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "updated")
        m_patch.assert_called_once()
        m_post.assert_not_called()
        self.assertEqual(
            m_patch.call_args.args[0].endswith("/items/item_42"), True)

    def test_update_omits_empty_mcp_fields_to_preserve_historical_content(self):
        dev = {"slug": "legacy", "name": "Legacy", "location": None}
        items = [{"id": "item_legacy", "fieldData": {"mcp-slug": "legacy"}}]
        payload = {
            "structured": {
                "price_range": None,
                "unit_types": [],
                "amenities": [],
                "financing_plan": None,
                "description": None,
            }
        }
        with mock.patch.object(webflow.requests, "get",
                               side_effect=_fake_get(mcp_items=items)), \
             mock.patch.object(webflow.requests, "patch") as m_patch, \
             mock.patch.object(webflow.catalog, "build_payload", return_value=payload):
            status = webflow.upsert_development_item(dev)

        self.assertEqual(status, "updated")
        fields = m_patch.call_args.kwargs["json"]["fieldData"]
        self.assertEqual(fields["name"], "Legacy")
        self.assertEqual(fields["mcp-slug"], "legacy")
        self.assertNotIn("location", fields)
        self.assertNotIn("price-range", fields)
        self.assertNotIn("unit-types", fields)
        self.assertNotIn("amenities", fields)
        self.assertNotIn("financing-plan", fields)
        self.assertNotIn("description", fields)

    def test_sync_catalog_delegates_to_linked_only_service(self):
        expected = {"created": 0, "updated": 0, "skipped": 1}
        with mock.patch("mcp_server.webflow_service.sync_linked_catalog",
                        return_value=expected) as sync_linked:
            stats = webflow.sync_catalog(dry_run=True)

        self.assertEqual(stats, expected)
        sync_linked.assert_called_once_with(dry_run=True)


class SpanishLocaleTest(unittest.TestCase):
    """Deterministic EN->ES translation tables (no LLM)."""

    def setUp(self):
        patcher = mock.patch.object(config, "WEBFLOW_COLLECTION_ID", "col_123")
        patcher.start()
        self.addCleanup(patcher.stop)
        # Reset the shared caches: UpsertWebflowTest populates _items_cache
        # with mocked indexes, and a stale index would make create-path tests
        # here fall into the update path.
        webflow._items_cache = None
        webflow._items_cache_ts = 0.0
        webflow._collection_fields_cache = None
        webflow._collection_fields_ts = 0.0
        webflow._property_items_cache = None
        webflow._property_items_ts = 0.0
        webflow._es_locale_cache = None
        webflow._es_locale_ts = 0.0

    def test_public_slug_appends_city_once(self):
        # normal case: slug + location suffix
        self.assertEqual(webflow.public_slug(
            {"slug": "acacia", "location": "Playa del Carmen"}), "acacia-playa-del-carmen")
        # slug already ends with the city -> no doubling
        self.assertEqual(webflow.public_slug(
            {"slug": "404-tulum", "location": "Tulum"}), "404-tulum")
        self.assertEqual(webflow.public_slug(
            {"slug": "zenit-cancun", "location": "Cancun"}), "zenit-cancun")
        # no location -> plain slug
        self.assertEqual(webflow.public_slug({"slug": "aak", "location": None}), "aak")

    def test_property_type_translation(self):
        self.assertEqual(webflow._es_property_type("Condo"), "Departamento")
        self.assertEqual(webflow._es_property_type("Villa"), "Villa")
        self.assertEqual(webflow._es_property_type(""), "")

    def test_unit_types_translation(self):
        self.assertEqual(webflow._es_unit_types("Studio, 1 & 2 Bed"),
                         "Estudio, 1 Recámara & 2 Recámaras")
        self.assertEqual(webflow._es_unit_types("Penthouse"), "Penthouse")

    def test_delivery_status_translation(self):
        self.assertEqual(webflow._es_delivery_status("under_construction"),
                         "En construcción")
        self.assertEqual(webflow._es_delivery_status("ready"), "Listo")

    def test_amenities_translation(self):
        self.assertEqual(webflow._es_amenities(["pool", "gym", "rooftop"]),
                         "Alberca, Gimnasio, Terraza en azotea")

    def test_es_item_fields_maps_to_spanish(self):
        dev = _fake_dev()
        payload = _fake_payload()
        payload["structured"]["amenities"] = ["pool", "jacuzzi"]
        with mock.patch.object(webflow, "catalog") as m_cat:
            m_cat.build_payload.return_value = payload
            es = webflow._es_item_fields(dev)
        self.assertEqual(es["property-type"], "Departamento")
        self.assertEqual(es["unit-types"], "Estudio, 1 Recámara & 2 Recámaras")
        self.assertEqual(es["amenities"], "Alberca, Jacuzzi")
        self.assertEqual(es["delivery-status"], "En construcción")

    def test_es_variant_id_extracts_es_variant(self):
        # Create Items response with one variant per locale -> ES one is found.
        resp = {"items": [
            {"id": "item_1", "cmsLocaleId": "prim"},
            {"id": "item_1", "cmsLocaleId": "es_1"},
        ]}
        with mock.patch.object(webflow, "_locales", return_value=("prim", "es_1")):
            self.assertEqual(webflow._es_variant_id(resp), "item_1")

    def test_es_variant_id_none_when_localization_disabled(self):
        # Create only returned the primary variant -> no ES content can be written.
        resp = {"items": [{"id": "item_1", "cmsLocaleId": "prim"}]}
        with mock.patch.object(webflow, "_locales", return_value=("prim", "es_1")):
            self.assertIsNone(webflow._es_variant_id(resp))

    def test_es_sync_patches_and_publishes_when_localized(self):
        patch_resp = mock.Mock(status_code=200)
        pub_resp = mock.Mock(status_code=200)
        with mock.patch.object(webflow, "_locales", return_value=("prim", "es_1")), \
             mock.patch.object(webflow.requests, "patch", return_value=patch_resp) as m_patch, \
             mock.patch.object(webflow.requests, "post", return_value=pub_resp) as m_post:
            webflow._sync_es_locale("item_1", {"unit-types": "1 Recámara"},
                                    localized_create=True)
        self.assertEqual(m_patch.call_count, 1)
        patch_item = m_patch.call_args.kwargs["json"]["items"][0]
        self.assertEqual(patch_item["id"], "item_1")
        self.assertEqual(patch_item["cmsLocaleId"], "es_1")
        self.assertEqual(list(patch_item["fieldData"].keys())[0], "unit-types")
        # publish ES variant (locale-scoped)
        self.assertEqual(m_post.call_count, 1)
        pub_item = m_post.call_args.kwargs["json"]["items"][0]
        self.assertEqual(pub_item["id"], "item_1")
        self.assertEqual(pub_item["cmsLocaleIds"], ["es_1"])

    def test_es_sync_skips_when_not_localized(self):
        # localication not enabled -> no ES update/publish calls.
        with mock.patch.object(webflow, "_locales", return_value=("prim", "es_1")), \
             mock.patch.object(webflow.requests, "patch") as m_patch, \
             mock.patch.object(webflow.requests, "post") as m_post:
            webflow._sync_es_locale("item_1", {"unit-types": "X"}, localized_create=False)
        m_patch.assert_not_called()
        m_post.assert_not_called()

    def test_create_with_locales_sets_localized_create(self):
        # Create returns ES variant -> upsert passes localized_create=True.
        dev = _fake_dev()
        with mock.patch.object(webflow, "_locales", return_value=("prim", "es_1")), \
             mock.patch.object(webflow, "_es_item_fields", return_value={"unit-types": "X"}), \
             mock.patch.object(webflow.requests, "get", side_effect=_fake_get()), \
             mock.patch.object(webflow.requests, "post", return_value=_bulk_create_resp(es=True)), \
             mock.patch.object(webflow, "_sync_es_locale") as m_es:
            webflow.upsert_development_item(dev)
        self.assertEqual(m_es.call_args.kwargs["localized_create"], True)


if __name__ == "__main__":
    unittest.main()
