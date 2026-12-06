# -*- coding: utf-8 -*-
"""An approved fact set reaches the consumer that is already live.

The gap this closes was structural, not a bug: `sync_wix_listing` was only
enqueued by a Webflow publication, Webflow publishing stopped 2026-09-07, and so
nothing updated a live Wix listing when the catalog published new facts. Every
surface reported healthy while the item drifted.

The rules are deliberately narrow, and these tests pin them:

- an MCP publication updates a listing that already exists on Wix;
- it never creates one — 392 developments have facts and no Wix link, and a batch
  must not put them live silently;
- a blocked or disabled integration is reported, never raised, because the
  publication is already recorded.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import config, operations_service, wix_service


class _Base(unittest.TestCase):
    def setUp(self):
        from mcp_server import db
        self.db = db
        self.slug = "mcp-wix-trigger-test"
        if not db.get_development(self.slug):
            db.insert_development({"slug": self.slug, "name": "Trigger Test"},
                                  lifecycle_state="active", canonical_source="test")
        db.update_development_fields(self.slug, {
            "lifecycle_state": "active", "data_state": "current",
        })
        self.job = {"dev_slug": self.slug, "requested_by": "test", "progress_json": "{}"}
        self.revision = {"id": 7, "payload": {"development": {}, "structured": {}}}

    def tearDown(self):
        from mcp_server import db
        with db.transaction() as conn:
            conn.execute("DELETE FROM pipeline_jobs WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM wix_links WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM developments WHERE slug=?", (self.slug,))


class UpdateOnlyTest(_Base):
    def test_a_development_with_no_wix_listing_is_not_published(self):
        """A publication updates; it never creates. The first publish is explicit."""
        result = operations_service._queue_wix_sync_after_mcp_publish(self.job, self.revision)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("no live Wix listing", result["reason"])
        self.assertEqual(
            [j for j in self.db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "sync_wix_listing"], [])

    def test_a_draft_link_is_not_treated_as_live(self):
        self.db.save_wix_link(self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
                              collection_id=config.WIX_LISTINGS_COLLECTION,
                              item_id="i", link_state="draft")
        result = operations_service._queue_wix_sync_after_mcp_publish(self.job, self.revision)
        self.assertEqual(result["status"], "skipped")


class RetiredCollectionTest(_Base):
    """A row from the retired Editor `Recipes` collection is not a live listing.

    `wix_links` still holds 12 rows pointing at `Recipes`, and two are
    `link_state='linked'`. The item id is not in Headless `Listings`, so a write
    aimed at it falls through to slug search and can create a second item there.
    """

    def test_a_recipes_link_is_skipped_not_used_to_create_a_listings_item(self):
        self.db.save_wix_link(self.slug, site_id=config.WIX_SITE_ID,
                              collection_id="Recipes", item_id="recipes-item-1",
                              link_state="linked")
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service._queue_wix_sync_after_mcp_publish(
                self.job, self.revision)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(
            result["reason"],
            "linked to a retired Wix collection, not the live listings")
        self.assertEqual(
            [j for j in self.db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "sync_wix_listing"], [])

    def test_a_listings_link_on_another_site_is_skipped(self):
        self.db.save_wix_link(self.slug, site_id="some-other-site",
                              collection_id=config.WIX_LISTINGS_COLLECTION,
                              item_id="item-1", link_state="linked")
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service._queue_wix_sync_after_mcp_publish(
                self.job, self.revision)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(
            [j for j in self.db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "sync_wix_listing"], [])


class QueueTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.save_wix_link(self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
                              collection_id=config.WIX_LISTINGS_COLLECTION,
                              item_id="item-1", link_state="linked")

    def test_a_published_fact_set_queues_one_wix_update(self):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service._queue_wix_sync_after_mcp_publish(
                self.job, self.revision)
        self.assertEqual(result["status"], "queued")
        jobs = [j for j in self.db.list_jobs(dev_slug=self.slug)
                if j["job_type"] == "sync_wix_listing"]
        self.assertEqual(len(jobs), 1)
        progress = self.db._decode_json(jobs[0]["progress_json"])
        self.assertEqual(progress["trigger"], "mcp_publication")
        self.assertEqual(progress["wix_item_id"], "item-1")

    def test_the_same_revision_does_not_queue_twice(self):
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            operations_service._queue_wix_sync_after_mcp_publish(self.job, self.revision)
            again = operations_service._queue_wix_sync_after_mcp_publish(
                self.job, self.revision)
        self.assertIn(again["status"], {"already_queued", "already_active"})
        self.assertEqual(
            len([j for j in self.db.list_jobs(dev_slug=self.slug)
                 if j["job_type"] == "sync_wix_listing"]), 1)

    def test_a_blocked_integration_is_reported_not_raised(self):
        with mock.patch.object(wix_service, "sync_blockers",
                               return_value=["Wix is not configured"]):
            result = operations_service._queue_wix_sync_after_mcp_publish(
                self.job, self.revision)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("not configured", result["reason"])


if __name__ == "__main__":
    unittest.main()
