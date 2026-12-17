# -*- coding: utf-8 -*-
"""An approved fact set reaches the consumer that is already live.

The gap this closes was structural, not a bug: `sync_wix_listing` was only
enqueued by a Webflow publication, Webflow publishing stopped 2026-09-07, and so
nothing updated a live Wix listing when the catalog published new facts. Every
surface reported healthy while the item drifted.

S3 replaces the single ad-hoc queue call with durable delivery obligations. The
rules are deliberately narrow, and these tests pin them:

- a delivery is queued only for a development already linked to the live
  Headless `Listings` collection — never a create;
- the same revision never queues twice;
- a blocked integration is recorded on the obligation, not raised, because the
  publication is already recorded;
- `atlas` is always recorded `blocked`: no adapter exists.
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

    def tearDown(self):
        from mcp_server import db
        with db.transaction() as conn:
            conn.execute("DELETE FROM pipeline_jobs WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM publication_deliveries WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM publication_revisions WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM publication_drafts WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM wix_links WHERE dev_slug=?", (self.slug,))
            conn.execute("DELETE FROM developments WHERE slug=?", (self.slug,))

    def _revision(self, payload=None, *, targets=None, states=None, errors=None,
                  content_hash="h1"):
        payload = payload or {"development": {}, "structured": {}}
        targets = targets or operations_service._publication_delivery_targets(
            self.slug, payload)
        states = states or operations_service._publication_delivery_states(targets)
        errors = errors or operations_service._publication_delivery_errors(targets)
        created = self.db.create_publication_with_deliveries(
            self.slug, "mcp", payload=payload, content_hash=content_hash,
            delivery_targets=targets, delivery_states=states,
            delivery_errors=errors,
        )
        return created["revision"]

    def _wix_jobs(self):
        return [j for j in self.db.list_jobs(dev_slug=self.slug)
                if j["job_type"] == "sync_wix_listing"]


class UpdateOnlyTest(_Base):
    def test_a_development_with_no_wix_listing_gets_a_first_publication_obligation(self):
        """Owner decision 2026-12-15: a first publication creates the Wix item once."""
        revision = self._revision()
        obligations = {o["target"]: o for o in self.db.list_publication_deliveries(
            self.slug, revision["id"])}
        self.assertIn("wix", obligations)
        self.assertEqual(obligations["wix"]["state"], "pending")
        self.assertEqual(obligations["atlas"]["state"], "blocked")
        self.assertIn("no Atlas consumer adapter configured",
                      obligations["atlas"]["last_error"])
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        self.assertEqual(result["status"], "dispatched")
        jobs = self._wix_jobs()
        self.assertEqual(len(jobs), 1)
        progress = self.db._decode_json(jobs[0]["progress_json"])
        self.assertTrue(progress.get("first_publication"))
        self.assertIsNone(progress.get("wix_item_id"))

    def test_a_draft_link_is_not_treated_as_live(self):
        self.db.save_wix_link(self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
                              collection_id=config.WIX_LISTINGS_COLLECTION,
                              item_id="i", link_state="draft")
        revision = self._revision()
        obligations = {o["target"]: o for o in self.db.list_publication_deliveries(
            self.slug, revision["id"])}
        self.assertNotIn("wix", obligations)


class RetiredCollectionTest(_Base):
    """A row from the retired Editor `Recipes` collection is treated like no link.

    `wix_links` still holds rows pointing at `Recipes`, and some are
    `link_state='linked'`. The item id is not in Headless `Listings`; a first
    publication creates the Headless item once and replaces the stale row.
    """

    def test_a_recipes_link_gets_a_first_publication_obligation(self):
        self.db.save_wix_link(self.slug, site_id=config.WIX_SITE_ID,
                              collection_id="Recipes", item_id="recipes-item-1",
                              link_state="linked")
        revision = self._revision()
        obligations = {o["target"]: o for o in self.db.list_publication_deliveries(
            self.slug, revision["id"])}
        self.assertIn("wix", obligations)
        self.assertEqual(obligations["wix"]["state"], "pending")
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        self.assertEqual(result["status"], "dispatched")
        jobs = self._wix_jobs()
        self.assertEqual(len(jobs), 1)
        progress = self.db._decode_json(jobs[0]["progress_json"])
        self.assertTrue(progress.get("first_publication"))
        self.assertIsNone(progress.get("wix_item_id"))

    def test_a_listings_link_on_another_site_gets_a_first_publication_obligation(self):
        self.db.save_wix_link(self.slug, site_id="some-other-site",
                              collection_id=config.WIX_LISTINGS_COLLECTION,
                              item_id="item-1", link_state="linked")
        revision = self._revision()
        obligations = {o["target"]: o for o in self.db.list_publication_deliveries(
            self.slug, revision["id"])}
        self.assertIn("wix", obligations)
        self.assertEqual(self._wix_jobs(), [])


class DispatchTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.save_wix_link(self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
                              collection_id=config.WIX_LISTINGS_COLLECTION,
                              item_id="item-1", link_state="linked")

    def test_a_published_fact_set_queues_one_wix_delivery(self):
        revision = self._revision()
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        self.assertEqual(result["status"], "dispatched")
        jobs = self._wix_jobs()
        self.assertEqual(len(jobs), 1)
        progress = self.db._decode_json(jobs[0]["progress_json"])
        self.assertEqual(progress["trigger"], "delivery_obligation")
        self.assertEqual(progress["wix_item_id"], "item-1")
        self.assertEqual(progress["mcp_publication_revision_id"], revision["id"])
        self.assertEqual(jobs[0]["idempotency_key"],
                         f"delivery:{revision['id']}:wix")

    def test_the_same_revision_does_not_queue_twice(self):
        revision = self._revision()
        with mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            operations_service.dispatch_deliveries(self.slug, revision["id"])
            again = operations_service.dispatch_deliveries(self.slug, revision["id"])
        self.assertEqual(len(self._wix_jobs()), 1)
        wix = next(item for item in again["deliveries"] if item["target"] == "wix")
        self.assertIn(wix["status"], {"already_queued", "already_active"})

    def test_a_blocked_integration_is_recorded_on_the_obligation(self):
        revision = self._revision()
        with mock.patch.object(wix_service, "sync_blockers",
                               return_value=["Wix is not configured"]):
            result = operations_service.dispatch_deliveries(self.slug, revision["id"])
        wix = next(item for item in result["deliveries"] if item["target"] == "wix")
        self.assertEqual(wix["status"], "blocked")
        obligation = self.db.get_publication_delivery(self.slug, revision["id"], "wix")
        self.assertEqual(obligation["state"], "blocked")
        self.assertIn("not configured", obligation["last_error"])
        self.assertEqual(self._wix_jobs(), [])


if __name__ == "__main__":
    unittest.main()
