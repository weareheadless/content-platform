# -*- coding: utf-8 -*-
"""Tests for the read-only Susi Wix write preview."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (
    db, llm_chain, site_text, susi_preview, wix_content, wix_service,
)


def _payload(**over):
    structured = {
        "property_type": "Condo",
        "developer_name": "DevCo",
        "bedrooms_min": 1,
        "bedrooms_max": 2,
        "size_m2_min": 50,
        "size_m2_max": 80,
        "bathrooms": 2,
        "total_units": 20,
        "unit_types": "1, 2 Bedroom",
        "amenities": ["pool", "gym"],
        "description": "A development in Tulum.",
        "currency": "USD",
        "listing_type": "Presale",
    }
    structured.update(over.pop("structured", {}))
    development = {
        "name": "Test Dev",
        "developer": "DevCo",
        "property_type": "Condo",
        "location": "Tulum",
    }
    development.update(over.pop("development", {}))
    geography = {
        "city": {"status": "resolved", "place_id": "tulum"},
        "neighbourhood": {"status": "missing", "place_id": None},
    }
    geography.update(over.pop("geography", {}))
    payload = {
        "structured": structured,
        "development": development,
        "geography": geography,
        "size_m2_min": 50,
        "size_m2_max": 80,
        "gallery": [],
    }
    payload.update(over)
    return payload


def _copy(en_summary=None, en_brief=None, es_summary=None, es_brief=None):
    return {
        "en": {
            "summary": en_summary or (
                " ".join(["Property"] * 55) + " in Tulum with shared amenities."
            ),
            "brief": en_brief or (
                " ".join(["Configuration"] * 15) + " in Tulum."
            ),
        },
        "es": {
            "summary": es_summary or (
                " ".join(["Proyecto"] * 55) + " en Tulum con amenidades."
            ),
            "brief": es_brief or (
                " ".join(["Configuración"] * 15) + " en Tulum."
            ),
        },
    }


class SusiPreviewTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "catalog.db"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self._previous_conn = getattr(db._local, "conn", None)
        db._local.conn = self.conn
        self.addCleanup(self._restore_conn)
        db.init_db()

    def _restore_conn(self):
        db._local.conn = self._previous_conn
        self.conn.close()

    def add_dev(self, slug, name="Test Dev", **extra):
        dev = {
            "slug": slug, "name": name, "location": "Tulum",
            "property_type": "Condo", "status": "Presale",
        }
        dev.update(extra)
        db.insert_development(dev, lifecycle_state="active",
                              canonical_source="test")
        return db.get_development(slug)

    def add_link(self, slug, item_id, collection="Listings",
                 link_state="linked"):
        db.save_wix_link(
            slug, site_id="site-1", collection_id=collection,
            item_id=item_id, link_state=link_state,
        )

    def write_snapshot(self, rows):
        path = Path(self.dir.name) / "Listings.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        return path

    def add_site_text(self, slug, name, payload, copy):
        dev = db.get_development(slug)
        # The facts are the projection's, which reads the same payload the
        # preview run is given.
        with mock.patch.object(susi_preview.catalog, "build_payload",
                               return_value=payload):
            facts = susi_preview._site_facts(dev, payload)
        subset = site_text.text_facts(facts)
        digest = site_text.input_hash(
            name, subset, site_text.load_brief("susimacdonald"),
        )
        self.conn.execute(
            """INSERT OR REPLACE INTO site_texts
               (dev_slug,site_id,input_hash,writer_version,brief_version,
                copy_json,model,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                slug, "susimacdonald", digest,
                site_text.WRITER_VERSION, "2026-12-22.1",
                json.dumps(copy, ensure_ascii=False), "test",
                "2026-12-22T00:00:00+00:00",
            ),
        )
        self.conn.commit()

    def run_preview(self, snapshot_rows, *, fields, payload=None, slugs=None):
        snapshot = self.write_snapshot(snapshot_rows)
        with mock.patch.object(
            susi_preview.catalog, "build_payload",
            return_value=payload or _payload(),
        ), mock.patch.object(
            susi_preview.wix_service, "build_listings_fields",
            return_value=fields,
        ):
            return susi_preview.preview_all(
                snapshot_path=snapshot, conn=self.conn, slugs=slugs,
            )

    def row_for(self, result, slug):
        return next(
            row for row in result["rows"] if row["slug"] == slug
        )

    # -- defect kinds -----------------------------------------------------

    def test_defect_a_identity_field_differs_when_remote_lacks_it(self):
        self.add_dev("dev-a")
        self.add_link("dev-a", "item-a")
        fields = {
            "slug": "new-slug", "city": "cancun",
            "saleStatus": "resale", "currency": "USD",
            "title": "Test Dev", "priceFrom": 100.0,
        }
        remote = {"id": "item-a", "data": {
            "title": "Old title", "priceFrom": 90.0,
        }}
        result = self.run_preview([remote], fields=fields)
        row = self.row_for(result, "dev-a")
        self.assertEqual(row["action"], "update")
        changed = {change["field"] for change in row["changes"]}
        # Only the URL is fixed on an existing row; the rest is the record's.
        for written in ("city", "saleStatus", "currency", "priceFrom"):
            self.assertIn(written, changed)
        kind_a = [d for d in row["defects"] if d["kind"] == "a"]
        self.assertEqual({d["field"] for d in kind_a}, {"slug"})

    def test_only_the_url_is_kept_from_the_remote(self):
        self.add_dev("dev-pin")
        self.add_link("dev-pin", "item-pin")
        fields = {
            "slug": "new-slug", "city": "cancun",
            "saleStatus": "resale", "currency": "USD",
            "title": "Test Dev", "priceFrom": 100.0,
        }
        remote = {"id": "item-pin", "data": {
            "slug": "old-slug", "city": "tulum",
            "saleStatus": "presale", "currency": "USD",
            "title": "Old title", "priceFrom": 90.0,
        }}
        result = self.run_preview([remote], fields=fields)
        row = self.row_for(result, "dev-pin")
        self.assertEqual(row["action"], "update")
        self.assertFalse(any(d["kind"] == "a" for d in row["defects"]))
        changed = {change["field"] for change in row["changes"]}
        self.assertNotIn("slug", changed)
        for written in ("city", "saleStatus", "priceFrom"):
            self.assertIn(written, changed)

    def test_a_value_the_record_withdrew_clears_without_a_defect(self):
        self.add_dev("dev-b")
        self.add_link("dev-b", "item-b")
        fields = {"title": "Test Dev", "notice": None}
        remote = {"id": "item-b", "data": {
            "title": "Test Dev", "notice": "Old notice", "currency": "USD",
        }}
        result = self.run_preview([remote], fields=fields)
        row = self.row_for(result, "dev-b")
        clear = [c for c in row["changes"] if c["field"] == "notice"]
        self.assertEqual(clear[0]["kind"], "clear")
        self.assertFalse(any(d["kind"] == "b" for d in row["defects"]))

    def test_defect_c_bare_string_media_entry(self):
        self.add_dev("dev-c")
        self.add_link("dev-c", "item-c")
        fields = {
            "title": "Test Dev",
            "heroImage": "wix:image://v1/abc/photo.webp#originWidth=1&originHeight=1",
            "gallery": ["wix:image://v1/def/photo.webp#originWidth=1&originHeight=1"],
        }
        remote = {"id": "item-c", "data": {
            "title": "Test Dev", "currency": "USD",
        }}
        result = self.run_preview([remote], fields=fields)
        row = self.row_for(result, "dev-c")
        kinds = [d["kind"] for d in row["defects"]]
        self.assertGreaterEqual(kinds.count("c"), 2)

    def test_media_objects_compare_by_url_or_id(self):
        self.add_dev("dev-media")
        self.add_link("dev-media", "item-media")
        uri = "wix:image://v1/abc/photo.webp#originWidth=1&originHeight=1"
        fields = {
            "title": "Test Dev",
            "heroImage": {"uri": uri, "url": "https://static.wixstatic.com/media/abc"},
            "gallery": [{"uri": uri, "url": "https://static.wixstatic.com/media/abc"}],
        }
        remote = {"id": "item-media", "data": {
            "title": "Test Dev", "currency": "USD",
            "heroImage": {"uri": uri, "url": "https://static.wixstatic.com/media/abc"},
            "gallery": [{"uri": uri,
                         "url": "https://static.wixstatic.com/media/abc"}],
        }}
        result = self.run_preview([remote], fields=fields)
        row = self.row_for(result, "dev-media")
        changed = {c["field"] for c in row["changes"]}
        self.assertNotIn("heroImage", changed)
        self.assertNotIn("gallery", changed)
        self.assertFalse(any(d["kind"] == "c" for d in row["defects"]))

    def test_defect_d_text_failing_check_text(self):
        dev = self.add_dev("dev-d")
        link_fields = {"title": "Test Dev", "slug": "dev-d---tulum",
                       "published": False}
        payload = _payload()
        bad = _copy(en_summary=" ".join(["Property"] * 55) + " costs 999 USD.")
        self.add_site_text("dev-d", "Test Dev", payload, bad)
        snapshot = self.write_snapshot([])
        with mock.patch.object(
            susi_preview.catalog, "build_payload", return_value=payload,
        ), mock.patch.object(
            susi_preview.wix_service, "build_listings_fields",
            return_value=link_fields,
        ):
            result = susi_preview.preview_all(
                snapshot_path=snapshot, conn=self.conn, slugs=["dev-d"],
            )
        row = self.row_for(result, "dev-d")
        self.assertEqual(row["action"], "create")
        self.assertTrue(any(d["kind"] == "d" for d in row["defects"]))
        self.assertTrue(any("999" in d["detail"] for d in row["defects"]))

    def test_defect_e_english_without_spanish(self):
        self.add_dev("dev-e")
        payload = _payload()
        copy = _copy()
        copy["es"] = {"summary": None, "brief": None}
        self.add_site_text("dev-e", "Test Dev", payload, copy)
        fields = {"title": "Test Dev", "slug": "dev-e---tulum",
                  "published": False}
        result = self.run_preview(
            [], fields=fields, payload=payload, slugs=["dev-e"],
        )
        row = self.row_for(result, "dev-e")
        self.assertTrue(any(d["kind"] == "e" for d in row["defects"]))

    def test_defect_f_and_g_create(self):
        self.add_dev("dev-f")
        fields = {"title": "Test Dev", "slug": "dev-f---tulum",
                  "published": True}
        remote = {"id": "item-existing", "data": {
            "slug": "dev-f---tulum", "title": "Other listing",
            "currency": "USD",
        }}
        result = self.run_preview(
            [remote], fields=fields, slugs=["dev-f"],
        )
        row = self.row_for(result, "dev-f")
        self.assertEqual(row["action"], "create")
        kinds = [d["kind"] for d in row["defects"]]
        self.assertIn("f", kinds)
        self.assertIn("g", kinds)
        published = [c for c in row["changes"] if c["field"] == "published"]
        self.assertEqual(published[0]["proposed"], False)

    def test_defect_h_price_currency_without_conversion(self):
        self.add_dev("dev-h")
        self.add_link("dev-h", "item-h")
        payload = _payload(structured={
            "subject_kind": "unit",
            "price": {"currency": "MXN", "amount_min": 2600000,
                      "shape": "exact", "subject_kind": "unit"},
        })
        fields = {"title": "Test Dev", "currency": "MXN",
                  "priceFrom": 2600000.0, "priceShape": "exact"}
        remote = {"id": "item-h", "data": {
            "title": "Test Dev", "currency": "USD", "priceFrom": 148800.0,
        }}
        result = self.run_preview([remote], fields=fields, payload=payload)
        row = self.row_for(result, "dev-h")
        self.assertTrue(any(d["kind"] == "h" for d in row["defects"]))

    # -- rules ------------------------------------------------------------

    def test_the_checked_text_replaces_existing_text(self):
        self.add_dev("dev-text")
        self.add_link("dev-text", "item-text")
        payload = _payload()
        self.add_site_text("dev-text", "Test Dev", payload, _copy())
        fields = {"title": "Test Dev"}
        remote = {"id": "item-text", "data": {
            "title": "Test Dev", "currency": "USD",
            "summary": "Existing summary",
            "summaryEs": "",
            "metaDescription": "Existing meta",
            "metaDescriptionEs": "",
        }}
        result = self.run_preview([remote], fields=fields, payload=payload)
        row = self.row_for(result, "dev-text")
        changed = {c["field"] for c in row["changes"]}
        self.assertIn("summary", changed)
        self.assertIn("metaDescription", changed)
        self.assertIn("summaryEs", changed)
        self.assertIn("metaDescriptionEs", changed)
        self.assertFalse(any(d["kind"] == "b" for d in row["defects"]))

    def test_a_fact_the_record_omits_clears_the_current_value(self):
        self.add_dev("dev-omit")
        self.add_link("dev-omit", "item-omit")
        fields = {"title": "Test Dev"}
        remote = {"id": "item-omit", "data": {
            "title": "Test Dev", "currency": "USD",
            "notice": "Current notice", "summary": "Current summary",
            "bedsFrom": 2, "bedsTo": 3,
        }}
        result = self.run_preview([remote], fields=fields)
        row = self.row_for(result, "dev-omit")
        self.assertEqual(
            {c["field"]: c["kind"] for c in row["changes"]},
            {"notice": "clear", "summary": "clear", "bedsFrom": "clear",
             "bedsTo": "clear", "currency": "clear"})
        self.assertFalse(any(d["kind"] == "b" for d in row["defects"]))

    def test_unmatched_remote_and_missing_from_snapshot(self):
        self.add_dev("dev-missing")
        self.add_link("dev-missing", "item-missing")
        self.add_dev("dev-matched")
        self.add_link("dev-matched", "item-matched")
        snapshot = [
            {"id": "item-matched", "data": {
                "slug": "matched---tulum", "title": "Matched",
                "currency": "USD",
            }},
            {"id": "item-orphan", "data": {
                "_id": "item-orphan", "slug": "orphan---tulum",
                "title": "Orphan",
            }},
        ]
        result = self.run_preview(
            snapshot,
            fields={"title": "Test Dev", "currency": "USD"},
        )
        unmatched = self.row_for(result, "orphan---tulum")
        self.assertEqual(unmatched["action"], "unmatched_remote")
        self.assertEqual(result["totals"]["unmatched_remote"], 1)
        self.assertEqual(
            [item["slug"] for item in result["missing_from_snapshot"]],
            ["dev-missing"],
        )

    def test_sync_dry_run_and_preview_produce_the_same_changes(self):
        self.add_dev("dev-sync")
        self.add_link("dev-sync", "item-sync")
        payload = _payload()
        remote_data = {
            "slug": "dev-sync---tulum",
            "city": "tulum",
            "saleStatus": "presale",
            "currency": "USD",
            "title": "Test Dev",
            "summary": "Existing summary",
            "description": "Existing description",
            "metaDescription": "Existing meta",
            "builtArea": 60.0,
            "address": "Old address",
        }
        item = {
            "id": "item-sync", "dataCollectionId": "Listings",
            "data": remote_data,
        }
        fresh = {
            "state": "fresh", "as_of": "2026-12-01", "age_days": 5,
            "document": "prices.pdf", "doc_type": "price_list",
            "reason": "", "verdict_allowed": True, "text": "Prices current.",
        }

        def fake_get(method, url, *, headers=None, json=None, **kwargs):
            return {"dataItem": item, "dataItems": [item]}

        with mock.patch.object(wix_service.config, "WIX_SYNC_ENABLED", True), \
             mock.patch.object(wix_service.catalog, "build_payload",
                               return_value=payload), \
             mock.patch.object(wix_service.config, "WIX_API_KEY", "test-key"), \
             mock.patch.object(wix_service.config, "WIX_HEADLESS_ENABLED", True), \
             mock.patch.object(wix_service.config, "WIX_LISTINGS_SITE_ID", "site-1"), \
             mock.patch.object(wix_service.config, "WIX_LISTINGS_COLLECTION", "Listings"), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service, "is_listing_target", return_value=True), \
             mock.patch.object(wix_service, "delivery_hold", return_value=None), \
             mock.patch.object(wix_service, "_gallery_items", return_value=[]), \
             mock.patch.object(wix_service, "_request", side_effect=fake_get), \
             mock.patch.object(wix_service.freshness_module, "state_for",
                               return_value=fresh):
            sync_result = wix_service.sync_development(
                "dev-sync",
                confirmation=wix_service.confirmation_token("dev-sync"),
                payload_override=payload,
                generated_content_override={},
                dry_run=True,
            )
        snapshot = self.write_snapshot([])
        with mock.patch.object(
            susi_preview.catalog, "build_payload", return_value=payload,
        ), mock.patch.object(
            wix_service.freshness_module, "state_for", return_value=fresh,
        ):
            preview_result = susi_preview.preview_all(
                snapshot_path=snapshot, conn=self.conn,
                remote_items=[item], remote_source="fixture",
            )
        row = self.row_for(preview_result, "dev-sync")
        sync_changes = {
            field: value["would_write"]
            for field, value in sync_result["changes"].items()
        }
        preview_changes = {
            change["field"]: change["proposed"]
            for change in row["changes"]
        }
        self.assertEqual(set(preview_changes), set(sync_changes))
        for field in sync_changes:
            self.assertEqual(preview_changes[field], sync_changes[field],
                             field)

    def test_no_model_or_network_function_is_called(self):
        self.add_dev("dev-safe")
        self.add_link("dev-safe", "item-safe")
        snapshot = self.write_snapshot([
            {"id": "item-safe", "data": {
                "slug": "safe---tulum", "title": "Safe",
                "currency": "USD",
            }},
        ])
        payload = _payload()
        raising = mock.Mock(side_effect=AssertionError("forbidden call"))
        mocks = []
        with mock.patch.object(llm_chain, "chain", raising) as m0, \
             mock.patch.object(wix_content, "get_or_generate", raising) as m1, \
             mock.patch.object(wix_service.requests, "get", raising) as m3, \
             mock.patch.object(wix_service.requests, "post", raising) as m4, \
             mock.patch.object(wix_service.requests, "put", raising) as m5, \
             mock.patch.object(wix_service.requests, "patch", raising) as m6, \
             mock.patch.object(susi_preview.catalog, "build_payload",
                               return_value=payload):
            mocks = [m0, m1, m3, m4, m5, m6]
            result = susi_preview.preview_all(
                snapshot_path=snapshot, conn=self.conn,
            )
        row = self.row_for(result, "dev-safe")
        self.assertEqual(row["action"], "update")
        for mocked in mocks:
            mocked.assert_not_called()


if __name__ == "__main__":
    unittest.main()
