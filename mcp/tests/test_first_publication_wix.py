# -*- coding: utf-8 -*-
"""Owner decision 2026-12-15: the first publication of a non-rental listing
creates the Wix Headless `Listings` item once and pins its id.

The delivery keeps every existing boundary:

- a consumer release hold records the new obligation as `held` and writes
  nothing;
- releasing the hold dispatches one job that creates the item, pins the new id
  in `wix_links`, and later publications use the normal pinned update path;
- a crash after the remote create and before the local pin retries by slug and
  updates the same item instead of creating a duplicate;
- rentals stay out of the sale publication target;
- a historical open fact dispute row no longer blocks dispatch or delivery.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from mcp_server import config, db, job_service, operations_service, wix_service
from publication_flow_stub import flow_result

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_first_pub", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)

SITE_ID = "site-id"
COLLECTION = "Listings"
REASON = "owner release decision 2026-12-15"

PAYLOAD = {
    "development": {"name": "New Listing", "location": "Tulum"},
    "structured": {"price_range": "$200,000 USD", "description": "Verified details"},
    "gallery": [],
    "documents": {"primary": [], "secondary": []},
}
GENERATED = {
    "seo_title": "New Listing in Tulum",
    "meta_description": "New listing details.",
    "intro_html": "<div><h2>New Listing</h2></div>",
    "description_html": "<h2>Description</h2>",
    "amenities_html": "<h2>Amenities</h2>",
}
FIELDS = {
    "title": "New Listing",
    "slug": "new-listing---tulum",
    "city": "tulum",
    "saleStatus": "presale",
    "currency": "USD",
    "description": "<h2>Description</h2>",
}


class _FakeWix:
    """In-memory Wix data API used by the delivery tests; never opens a socket."""

    def __init__(self, *, fail_verification_after_create: bool = False):
        self.items: dict[str, dict] = {}
        self.creates: list[dict] = []
        self.updates: list[dict] = []
        self.next_id = "new-1"
        self.fail_verification_after_create = fail_verification_after_create

    def _entry(self, item_id: str) -> dict:
        return {"id": item_id, "data": dict(self.items[item_id])}

    def __call__(self, method, url: str, *, headers: dict, **kwargs) -> dict:
        if url.endswith("/wix-data/v2/items/query"):
            body = kwargs.get("json") or {}
            query = body.get("query") or {}
            filters = query.get("filter") or {}
            matches = []
            if "slug" in filters:
                wanted = str(filters["slug"].get("$eq") or "")
                matches = [self._entry(item_id) for item_id, data in self.items.items()
                           if str(data.get("slug") or "") == wanted]
            elif "title" in filters:
                if self.creates and self.fail_verification_after_create:
                    raise RuntimeError("simulated crash after remote create")
                wanted = str(filters["title"] or "").casefold()
                matches = [self._entry(item_id) for item_id, data in self.items.items()
                           if str(data.get("title") or "").casefold() == wanted]
            return {"dataItems": matches}
        if method is wix_service.requests.post and url.endswith("/wix-data/v2/items"):
            body = kwargs.get("json") or {}
            self.creates.append(body)
            item_id = self.next_id
            data = dict(body["dataItem"]["data"])
            data["_publishStatus"] = "PUBLISHED"
            self.items[item_id] = data
            return {"dataItem": {"id": item_id, "data": dict(data)}}
        if method is wix_service.requests.put or method is wix_service.requests.get:
            item_id = unquote(url.rsplit("/", 1)[-1])
            if item_id not in self.items:
                raise wix_service.WixSyncError(
                    "Wix API returned HTTP 404", status_code=404)
            if method is wix_service.requests.put:
                body = kwargs.get("json") or {}
                self.updates.append(body)
                data = dict(body["dataItem"]["data"])
                data["_publishStatus"] = "PUBLISHED"
                self.items[item_id] = data
            return {"dataItem": {"id": item_id, "data": dict(self.items[item_id])}}
        raise AssertionError(f"unexpected Wix request: {method} {url}")


class _FirstPublicationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "new-listing"
        db.insert_development(
            {"slug": self.slug, "name": "New Listing", "location": "Tulum",
             "zone": "Region 15", "status": "Presale", "property_type": "Condo"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(self.slug, {"data_state": "current"})
        self._job_counter = 4300
        # The delivery mechanics, not the field map, are what these tests pin.
        field_map = mock.patch.object(
            wix_service, "listing_field_map",
            return_value=lambda dev, payload=None, *, generated_content=None,
            omitted=None: dict(FIELDS),
        )
        field_map.start()
        self.addCleanup(field_map.stop)

    @contextlib.contextmanager
    def wix_config(self):
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("WIX_SYNC_ENABLED", True),
                ("WIX_API_KEY", "test-key"),
                ("WIX_HEADLESS_ENABLED", True),
                ("WIX_SPANISH_ENABLED", False),
                ("WIX_LISTINGS_SITE_ID", SITE_ID),
                ("WIX_LISTINGS_COLLECTION", COLLECTION),
                ("WIX_HEADLESS_SITE_ID", SITE_ID),
                ("WIX_HEADLESS_LISTINGS_COLLECTION", COLLECTION),
                ("WIX_SITE_ID", SITE_ID),
                ("WIX_COLLECTION_ID", COLLECTION),
            ):
                stack.enter_context(mock.patch.object(config, name, value))
            yield

    def publish_revision(self, *, content_hash="hash-1", payload=None):
        payload = dict(payload or PAYLOAD)
        draft = db.save_publication_draft(
            self.slug, "mcp", generated_payload=payload, overrides={},
            effective_payload=payload, validation_result={"valid": True},
            content_hash=content_hash,
        )
        self._job_counter += 1
        job = {
            "id": self._job_counter, "dev_slug": self.slug, "requested_by": "test",
            "progress_json": json.dumps({
                "draft_id": draft["id"],
                "revision": draft["revision"],
                "content_hash": draft["content_hash"],
                "allow_incomplete_review": True,
                "override_reason": "test fixture",
            }),
        }
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow_result(bundle={**GENERATED, "es": {}})):
            result = operations_service.complete_mcp_publication(job)
        return result["publication_revision"]

    def wix_jobs(self):
        return [job for job in db.list_jobs(dev_slug=self.slug, limit=100)
                if job["job_type"] == "sync_wix_listing"]

    def run_job(self, job_id, fake):
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]), \
             mock.patch.object(wix_service, "_request", side_effect=fake), \
             mock.patch.object(wix_service, "_gallery_items", return_value=[]), \
             mock.patch.object(wix_service.db, "record_publication",
                               return_value={"id": 1}):
            return run_catalog_jobs.execute(db.get_job(job_id))

    def test_a_new_listing_records_a_held_wix_obligation_and_writes_nothing(self):
        db.set_delivery_hold("wix", reason=REASON, actor="owner")
        revision = self.publish_revision()
        delivery = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertIsNotNone(delivery)
        self.assertEqual(delivery["state"], "held")
        self.assertIn(REASON, delivery["last_error"])
        self.assertEqual(self.wix_jobs(), [])

        result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        wix = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertEqual(wix["status"], "already_held")
        self.assertEqual(self.wix_jobs(), [])

    def test_releasing_the_hold_creates_once_pins_and_later_updates_are_pinned(self):
        db.set_delivery_hold("wix", reason=REASON, actor="owner")
        revision = self.publish_revision()
        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            released = operations_service.release_delivery_hold("wix", actor="owner")
        self.assertEqual(released["status"], "released")
        self.assertEqual(len(released["released"]), 1)
        jobs = self.wix_jobs()
        self.assertEqual(len(jobs), 1)
        progress = db._decode_json(jobs[0]["progress_json"])
        self.assertTrue(progress.get("first_publication"))
        self.assertIsNone(progress.get("wix_item_id"))

        fake = _FakeWix()
        result = self.run_job(jobs[0]["id"], fake)
        self.assertEqual(result["stage"], "wix_sync_complete")
        self.assertEqual(result["wix_sync"]["action"], "created")
        self.assertEqual(result["wix_sync"]["item_id"], "new-1")
        link = db.get_wix_link(self.slug)
        self.assertEqual(link["item_id"], "new-1")
        self.assertEqual(link["link_state"], "linked")
        self.assertEqual(len(fake.creates), 1)
        created = fake.creates[0]["dataItem"]["data"]
        for field in ("slug", "city", "saleStatus", "currency"):
            self.assertIn(field, created)
        self.assertEqual(
            db.get_publication_delivery(self.slug, revision["id"], "wix")["state"],
            "verified",
        )
        job_service.succeed(jobs[0]["id"], progress=result)

        second = self.publish_revision(content_hash="hash-2")
        second_job = next(job for job in self.wix_jobs()
                          if job["id"] != jobs[0]["id"])
        second_progress = db._decode_json(second_job["progress_json"])
        self.assertEqual(second_progress["wix_item_id"], "new-1")
        self.assertFalse(second_progress.get("first_publication"))
        updated = self.run_job(second_job["id"], fake)
        self.assertEqual(updated["wix_sync"]["action"], "updated")
        self.assertEqual(updated["wix_sync"]["item_id"], "new-1")
        self.assertEqual(len(fake.creates), 1)
        self.assertEqual(
            db.get_wix_link(self.slug)["item_id"], "new-1")
        self.assertIsNotNone(
            db.get_publication_revision_by_id(second["id"]))

    def test_a_crash_between_create_and_pin_retries_without_a_duplicate(self):
        revision = self.publish_revision()
        jobs = self.wix_jobs()
        self.assertEqual(len(jobs), 1)
        fake = _FakeWix(fail_verification_after_create=True)
        with self.assertRaises(RuntimeError):
            self.run_job(jobs[0]["id"], fake)
        self.assertEqual(len(fake.creates), 1)
        self.assertIsNone(db.get_wix_link(self.slug))

        fake.fail_verification_after_create = False
        result = self.run_job(jobs[0]["id"], fake)
        self.assertEqual(result["stage"], "wix_sync_complete")
        self.assertEqual(result["wix_sync"]["action"], "updated")
        self.assertEqual(result["wix_sync"]["item_id"], "new-1")
        self.assertEqual(len(fake.creates), 1)
        link = db.get_wix_link(self.slug)
        self.assertEqual(link["item_id"], "new-1")
        self.assertEqual(link["link_state"], "linked")

    def test_a_rental_new_listing_gets_no_wix_obligation(self):
        rental_payload = {
            "development": {"name": "New Listing", "status": "Rental"},
            "structured": {"listing_type": "Rental"},
        }
        targets = operations_service._publication_delivery_targets(
            self.slug, rental_payload)
        self.assertEqual(targets, ["atlas"])

    def test_a_historical_open_fact_dispute_does_not_block_delivery(self):
        db.record_listing_dispute({
            "dev_slug": self.slug, "fingerprint": "fp-bathrooms",
            "field": "bathrooms", "claim": "bathrooms conflict",
            "status": "unresolved", "outcome": "unresolved",
            "reason": "sources disagree",
        })
        revision = self.publish_revision()
        self.assertEqual(
            db.get_publication_revision_by_id(revision["id"])["flow"],
            "read_write_check",
        )
        delivery = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertNotIn("fact_dispute", str(delivery.get("last_error") or ""))
        jobs = self.wix_jobs()
        self.assertEqual(len(jobs), 1)

        result = self.run_job(jobs[0]["id"], _FakeWix())
        self.assertEqual(result["stage"], "wix_sync_complete")
        self.assertEqual(result["wix_sync"]["action"], "created")
        self.assertEqual(
            db.get_publication_delivery(self.slug, revision["id"], "wix")["state"],
            "verified",
        )

    def test_a_retired_link_is_created_once_and_replaced_with_the_pinned_item(self):
        db.save_wix_link(
            self.slug, site_id="legacy-site", collection_id="Recipes",
            item_id="recipes-item-1", link_state="retired",
        )
        db.set_delivery_hold("wix", reason=REASON, actor="owner")
        revision = self.publish_revision()
        delivery = db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertIsNotNone(delivery)
        self.assertEqual(delivery["state"], "held")
        self.assertEqual(self.wix_jobs(), [])

        with self.wix_config(), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            released = operations_service.release_delivery_hold("wix", actor="owner")
        self.assertEqual(released["status"], "released")
        jobs = self.wix_jobs()
        self.assertEqual(len(jobs), 1)
        progress = db._decode_json(jobs[0]["progress_json"])
        self.assertTrue(progress.get("first_publication"))
        self.assertIsNone(progress.get("wix_item_id"))

        fake = _FakeWix()
        fake.items["recipes-item-1"] = {
            "title": "Old Editor item", "slug": "old-editor-item",
        }
        result = self.run_job(jobs[0]["id"], fake)
        self.assertEqual(result["stage"], "wix_sync_complete")
        self.assertEqual(result["wix_sync"]["action"], "created")
        self.assertEqual(result["wix_sync"]["item_id"], "new-1")
        self.assertEqual(len(fake.creates), 1)
        self.assertEqual(fake.updates, [])
        self.assertEqual(fake.items["recipes-item-1"],
                         {"title": "Old Editor item", "slug": "old-editor-item"})
        link = db.get_wix_link(self.slug)
        self.assertEqual(link["item_id"], "new-1")
        self.assertEqual(link["site_id"], SITE_ID)
        self.assertEqual(link["collection_id"], COLLECTION)
        self.assertEqual(link["link_state"], "linked")


if __name__ == "__main__":
    unittest.main()
