# -*- coding: utf-8 -*-
"""S7 (§3b): scheduled freshness and delivery.

Freshness is deterministic but nothing republished when a listing crossed the
90/365-day thresholds or its Drive source stopped being shared. These tests pin
the bounded, dry-run-by-default scheduler:

* fresh→stale republishes the notice once and keeps the price;
* stale→expired (source removed) withdraws the price;
* an unchanged listing is a no-op;
* a semantic change is skipped as `pending_review`;
* a refused review is skipped;
* replay does not duplicate a revision or job;
* an older revision cannot overwrite a newer one;
* a dry run writes nothing and the cap bounds one pass.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from mcp_server import (catalog, config, db, extract_info, freshness,
                        freshness_schedule, operations_service, price_sqm,
                        wix_service)
from publication_flow_stub import flow_result

_WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_catalog_jobs.py"
_spec = importlib.util.spec_from_file_location("run_catalog_jobs_freshness", _WORKER_PATH)
run_catalog_jobs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_catalog_jobs)

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        patch_data = mock.patch.object(config, "DATA_DIR", Path(self.dir.name))
        patch_data.start()
        self.addCleanup(patch_data.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        self.slug = "freshness-test"
        db.insert_development(
            {"slug": self.slug, "name": "Freshness Test",
             "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields(self.slug, {"data_state": "current"})
        self._revision = 0
        # These fixtures are about the freshness classifier and pass, not about
        # the readiness gate; a minimal approved payload would otherwise block on
        # missing gallery/description. The gate has its own tests.
        validate = mock.patch.object(
            operations_service, "validate_mcp_payload",
            return_value={"valid": True, "blockers": [], "warnings": [], "checks": {}},
        )
        validate.start()
        self.addCleanup(validate.stop)

    # -- fixtures ---------------------------------------------------------

    def _insert_document(self, *, modified_time="2026-06-01T00:00:00Z",
                         drive_file_id="d1", md5="hash-1"):
        text = "Two bedroom residences from 500,000 USD.\n"
        text_path = Path(self.dir.name) / f"{drive_file_id}.txt"
        text_path.write_text(text, encoding="utf-8")
        db.upsert_document({
            "dev_slug": self.slug, "drive_file_id": drive_file_id,
            "drive_name": "pricelist.pdf", "doc_type": "price_list", "md5": md5,
            "modified_time": modified_time,
            "local_path": f"docs/{drive_file_id}.pdf",
            "text_path": str(text_path), "text_chars": len(text),
        })
        self._price_list(drive_file_id=drive_file_id)

    def _extract(self, data, *, drive_file_id="d1"):
        extract_info.store_extraction(
            self.slug, drive_file_id, "price_list", data, "test-model",
        )

    def _price_list(self, *, drive_file_id="d1", currency="USD",
                    as_of="2026-11-19", low=500_000, high=None,
                    size_min=90, size_max=120):
        """Publish the stored price list the listing's price is read from.

        Plan §3: the price is the newest *current* `price_sqm` row whose
        document still exists, so a fixture states what the folder holds instead
        of writing a `price_range` string on an extraction.
        """
        high = low if high is None else high
        envelope = {
            "as_of": as_of, "as_of_quote": as_of,
            "scope": None, "scope_quote": None,
            "currency": currency, "currency_basis": "printed", "input": "text",
            "discounts": [],
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {"2_bed": {
                "min_price": low, "min_price_unit": "2 Bedroom",
                "min_price_size_m2": size_min,
                "max_price": high, "max_price_unit": "2 Bedroom",
                "max_price_size_m2": size_max,
                "size_min_m2": size_min, "size_max_m2": size_max,
                "units_priced": 1,
            }},
        }
        db.upsert_price_sqm(self.slug, drive_file_id, currency, {},
                            source_md5=db.get_document_by_drive_id(self.slug, drive_file_id)["md5"],
                            type_ranges_json=json.dumps(envelope))

    def _approve(self, payload):
        self._revision += 1
        conn = db.get_conn()
        now = db._now()
        cur = conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, generated_payload_json, overrides_json,
                effective_payload_json, validation_json, content_hash, status,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (self.slug, "mcp", self._revision, "{}", "{}", json.dumps(payload),
             "{}", f"hash-{self._revision}", "published", now, now),
        )
        conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash,
                payload_json, status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (self.slug, "mcp", cur.lastrowid, self._revision,
             f"hash-{self._revision}", json.dumps(payload, sort_keys=True),
             "succeeded", now),
        )
        conn.commit()

    def _approving_decision(self, payload, *, slug=None, decision="approve"):
        """Store an approving review decision for this exact payload (§3c S8)."""
        slug = slug or self.slug
        db.save_listing_review_decision({
            "dev_slug": slug,
            "input_hash": "legacy-input-hash",
            "review_version": "listing-review-1",
            "decision": decision,
            "payload": {"decision": decision, "fields": [], "reason": "test"},
            "model": "test",
            "created_at": db._now(),
        })

    def _link(self):
        db.save_wix_link(self.slug, site_id=config.WIX_LISTINGS_SITE_ID,
                         collection_id=config.WIX_LISTINGS_COLLECTION,
                         item_id="item-1", link_state="linked")

    def _receipt(self, fields):
        """Record the delivered Wix field map (the live state the page shows)."""
        db.record_publication(
            self.slug, "wix", payload=fields, content_hash="wix-hash-1",
            remote_item_id="item-1", status="succeeded",
        )

    def _fresh_approved(self):
        """Approve the payload the fresh composition produces (no fact delta)."""
        dev = db.get_development(self.slug)
        payload = catalog.build_payload(dev, include_published=False)
        self._approve(payload)
        # No stored review decision is needed: freshness updates publish through
        # READ -> WRITE -> CHECK (owner decision 2026-12-18).
        return payload

    def _receipt_fields(self, payload, *, notice="", price_from=500000,
                        price_on_request=False):
        """The Wix field map the sync would have written for this payload.

        ``build_listings_fields`` drops empty values, so a fresh listing carries
        no ``notice`` key — the same shape the delivery writes.
        """
        dev = db.get_development(self.slug)
        fields = wix_service.build_listings_fields(dev, payload)
        fields["slug"] = fields.get("slug") or self.slug
        if price_from is None:
            fields.pop("priceFrom", None)
        else:
            fields["priceFrom"] = price_from
        if notice:
            fields["notice"] = notice
            fields["noticeEs"] = notice
        else:
            fields.pop("notice", None)
            fields.pop("noticeEs", None)
        fields["priceOnRequest"] = price_on_request
        return fields


class ClassifierTest(_Base):
    def test_fresh_to_stale_is_a_freshness_delta_and_keeps_the_price(self):
        self._insert_document(modified_time="2026-06-01T00:00:00Z")  # stale at NOW
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        approved = self._fresh_approved()
        self._receipt(self._receipt_fields(approved, notice=""))

        verdict = freshness_schedule.classify(self.slug, now=NOW)
        self.assertEqual(verdict["kind"], "freshness")
        self.assertIn("notice", verdict["freshness"])
        self.assertIn("noticeEs", verdict["freshness"])
        self.assertNotIn("priceFrom", verdict["freshness"])
        self.assertEqual(verdict["semantic"], [])
        self.assertFalse(verdict["price_loss"])

    def test_stale_to_expired_withdraws_the_price(self):
        self._insert_document(modified_time="2026-06-01T00:00:00Z")
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        approved = self._fresh_approved()
        self._receipt(self._receipt_fields(
            approved, notice="Last seen price on 2026-06-01.", price_from=500000))

        # The Drive source stops being shared: the page must withdraw the price.
        db.mark_development_source_stale(
            self.slug, reason="the folder was removed", as_of="2026-12-01",
            canonical_source="test",
        )
        verdict = freshness_schedule.classify(self.slug, now=NOW)
        self.assertEqual(verdict["kind"], "freshness")
        self.assertIn("priceFrom", verdict["freshness"])
        self.assertIn("priceOnRequest", verdict["freshness"])
        self.assertTrue(verdict["price_loss"])

    def test_an_unchanged_listing_is_a_no_op(self):
        self._insert_document(modified_time="2026-11-25T00:00:00Z")  # fresh at NOW
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        approved = self._fresh_approved()
        self._receipt(self._receipt_fields(approved, notice="", price_from=500000))
        verdict = freshness_schedule.classify(self.slug, now=NOW)
        self.assertEqual(verdict["kind"], "none")
        self.assertEqual(verdict["freshness"], [])
        self.assertEqual(verdict["semantic"], [])

    def test_a_semantic_fact_change_is_semantic_not_freshness(self):
        self._insert_document(modified_time="2026-06-01T00:00:00Z")
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        approved = self._fresh_approved()
        self._receipt(self._receipt_fields(approved, notice=""))

        # The next list prices the same units higher: the candidate follows it,
        # and that is a semantic change that must never be auto-published.
        self._price_list(low=650_000, as_of="2026-11-28")
        verdict = freshness_schedule.classify(self.slug, now=NOW)
        self.assertEqual(verdict["kind"], "semantic")
        self.assertIn("price_range", verdict["semantic"])


class PassTest(_Base):
    def setUp(self):
        super().setUp()
        self._insert_document(modified_time="2026-06-01T00:00:00Z")
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        self.approved = self._fresh_approved()
        self._link()
        self._receipt(self._receipt_fields(self.approved, notice=""))

    def test_an_explicit_dry_run_writes_nothing(self):
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", False):
            report = freshness_schedule.run_pass(
                slugs=[self.slug], now=NOW, dry_run=True)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["counts"].get("freshness"), 1)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(db.get_job_by_idempotency_key(
            freshness_schedule.freshness_idempotency_key(
                self.slug, 1, freshness.STALE)), None)
        # No new approved revision, no delivery obligation.
        self.assertEqual(
            db.get_latest_publication_revision(self.slug, "mcp")["id"], 1)

    def test_classification_is_read_only_and_model_free(self):
        from mcp_server import wix_content

        with mock.patch.object(
                wix_content, "get_or_generate",
                side_effect=AssertionError("copy generation must not run")) as gen, \
             mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                side_effect=AssertionError("a model call must not run")) as brief:
            verdict = freshness_schedule.classify(self.slug, now=NOW)
        self.assertEqual(verdict["kind"], "freshness")
        gen.assert_not_called()
        brief.assert_not_called()

    def test_a_disabled_scheduler_is_a_no_op_not_a_dry_run(self):
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", False), \
             mock.patch.object(freshness_schedule, "classify",
                               wraps=freshness_schedule.classify) as classify, \
             mock.patch.object(operations_service, "build_mcp_generated_payload",
                               wraps=operations_service.build_mcp_generated_payload) as build:
            report = freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
        self.assertEqual(report.get("skipped"), "disabled")
        self.assertEqual(report["queued"], 0)
        self.assertEqual(report["counts"], {})
        classify.assert_not_called()
        build.assert_not_called()

    def test_census_still_classifies_when_the_scheduler_is_disabled(self):
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", False), \
             mock.patch.object(freshness_schedule, "classify",
                               wraps=freshness_schedule.classify) as classify:
            report = freshness_schedule.census(slugs=[self.slug])
        classify.assert_called()
        self.assertEqual(report["freshness_only"], 1)
        self.assertEqual(report["pending_review"], 0)

    def test_enabled_queues_one_update_with_the_freshness_trigger(self):
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", True):
            report = freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["counts"].get("queued"), 1)
        jobs = [j for j in db.list_jobs(dev_slug=self.slug)
                if j["job_type"] == "auto_update_listing"]
        self.assertEqual(len(jobs), 1)
        progress = json.loads(jobs[0]["progress_json"])
        self.assertEqual(progress["trigger"], "freshness_ageing")
        self.assertEqual(progress["reason"], "freshness_ageing")
        self.assertEqual(
            jobs[0]["idempotency_key"],
            freshness_schedule.freshness_idempotency_key(
                self.slug, 1, freshness.STALE))

    def test_replay_does_not_duplicate_a_revision_or_job(self):
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", True):
            first = freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
            second = freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
        self.assertEqual(first["counts"].get("queued"), 1)
        self.assertEqual(second["counts"].get("already_queued"), 1)
        jobs = [j for j in db.list_jobs(dev_slug=self.slug)
                if j["job_type"] == "auto_update_listing"]
        self.assertEqual(len(jobs), 1)

    def test_the_cap_bounds_one_pass(self):
        # A second development with its own freshness delta.
        db.insert_development(
            {"slug": "second", "name": "Second", "location": "Tulum"},
            lifecycle_state="active", canonical_source="test",
        )
        db.update_development_fields("second", {"data_state": "current"})
        text_path = Path(self.dir.name) / "d2.txt"
        text_path.write_text("Two bedroom residences from 500,000 USD.\n", encoding="utf-8")
        db.upsert_document({
            "dev_slug": "second", "drive_file_id": "d2",
            "drive_name": "pricelist.pdf", "doc_type": "price_list", "md5": "h2",
            "modified_time": "2026-06-01T00:00:00Z",
            "local_path": "docs/d2.pdf", "text_path": str(text_path), "text_chars": 40,
        })
        extract_info.store_extraction(
            "second", "d2", "price_list",
            {"price_range": "500,000 USD", "currency": "USD"}, "test-model")
        dev = db.get_development("second")
        payload = catalog.build_payload(dev, include_published=False)
        self._approving_decision(payload, slug="second")
        conn = db.get_conn()
        now = db._now()
        cur = conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, generated_payload_json, overrides_json,
                effective_payload_json, validation_json, content_hash, status,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            ("second", "mcp", 1, "{}", "{}", json.dumps(payload), "{}", "h2",
             "published", now, now),
        )
        conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash,
                payload_json, status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            ("second", "mcp", cur.lastrowid, 1, "h2",
             json.dumps(payload, sort_keys=True), "succeeded", now),
        )
        conn.commit()
        db.save_wix_link("second", site_id=config.WIX_LISTINGS_SITE_ID,
                         collection_id=config.WIX_LISTINGS_COLLECTION,
                         item_id="item-2", link_state="linked")
        db.record_publication("second", "wix",
                              payload=self._receipt_fields(payload, notice=""),
                              content_hash="wix-hash-2",
                              remote_item_id="item-2", status="succeeded")

        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", True):
            report = freshness_schedule.run_pass(
                slugs=[self.slug, "second"], cap=1, now=NOW)
        self.assertEqual(report["counts"].get("queued"), 1)
        self.assertEqual(report["counts"].get("capped"), 1)
        self.assertEqual(report["queued"], 1)


class ReviewBoundaryTest(_Base):
    def setUp(self):
        super().setUp()
        self._insert_document(modified_time="2026-06-01T00:00:00Z")
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        dev = db.get_development(self.slug)
        self.approved = catalog.build_payload(dev, include_published=False)
        self._approve(self.approved)
        self._link()
        self._receipt(self._receipt_fields(self.approved, notice=""))

    def _store_decision(self, decision):
        db.save_listing_review_decision({
            "dev_slug": self.slug,
            "input_hash": "legacy-input-hash",
            "review_version": "listing-review-1",
            "decision": decision,
            "payload": {"decision": decision, "reason": "legacy decision"},
            "model": "test",
            "created_at": db._now(),
        })

    def test_a_stored_refusal_no_longer_blocks_the_freshness_update(self):
        # The retired review decision is not consulted on the automatic path.
        self._store_decision("refuse")
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", True):
            report = freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
        self.assertEqual(report["counts"].get("queued"), 1)
        self.assertEqual(report["counts"].get("refused", 0), 0)

    def test_a_needs_evidence_decision_no_longer_blocks_the_update(self):
        self._store_decision("needs_evidence")
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", True):
            report = freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
        self.assertEqual(report["counts"].get("queued"), 1)
        self.assertEqual(report["counts"].get("review_blocked", 0), 0)
        self.assertEqual(
            len([j for j in db.list_jobs(dev_slug=self.slug)
                 if j["job_type"] == "auto_update_listing"]), 1)

class SupersessionTest(_Base):
    def setUp(self):
        super().setUp()
        self._insert_document(modified_time="2026-06-01T00:00:00Z")
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        self.approved = self._fresh_approved()
        self._link()
        self._receipt(self._receipt_fields(self.approved, notice=""))

    def test_an_older_source_revision_is_superseded(self):
        # A newer approved revision exists by the time the decision is applied.
        self._approve({"development": {"name": "newer"}, "structured": {}})
        result = operations_service.queue_freshness_update(
            self.slug, source_revision=1, freshness_state=freshness.STALE)
        self.assertEqual(result["status"], "superseded")
        self.assertEqual(
            [j for j in db.list_jobs(dev_slug=self.slug)
             if j["job_type"] == "auto_update_listing"], [])

    def test_the_worker_refuses_a_superseded_freshness_job(self):
        job = {
            "id": 9090, "dev_slug": self.slug, "job_type": "auto_update_listing",
            "progress_json": json.dumps({
                "trigger": "freshness_ageing", "source_revision": 1,
                "mcp_draft_id": 1, "mcp_revision": 1, "mcp_content_hash": "hash-1",
            }),
        }
        self._approve({"development": {"name": "newer"}, "structured": {}})
        progress = run_catalog_jobs._run_auto_update_listing(job)
        self.assertEqual(progress["stage"], "freshness_superseded")
        self.assertEqual(progress["freshness"]["status"], "superseded")


class DeliveryTest(_Base):
    """The queued freshness update creates one revision and one obligation."""

    def setUp(self):
        super().setUp()
        self._insert_document(modified_time="2026-06-01T00:00:00Z")
        self._extract({"price_range": "500,000 USD", "currency": "USD"})
        self.approved = self._fresh_approved()
        self._link()
        self._receipt(self._receipt_fields(self.approved, notice=""))

    def test_completing_the_job_records_a_revision_and_a_wix_obligation(self):
        with mock.patch.object(config, "FRESHNESS_SCHEDULE_ENABLED", True):
            freshness_schedule.run_pass(slugs=[self.slug], now=NOW)
        job = [j for j in db.list_jobs(dev_slug=self.slug)
               if j["job_type"] == "auto_update_listing"][0]
        job = db.get_job(job["id"])
        with mock.patch.object(
                operations_service.investment_analysis_service, "run_stage",
                return_value={"status": "reused"}), \
             mock.patch.object(
                 operations_service.read_write_check, "run",
                 return_value=flow_result()), \
             mock.patch.object(wix_service, "sync_blockers", return_value=[]):
            progress = run_catalog_jobs._run_auto_update_listing(job)
        revision_id = progress["mcp_publication"]["publication_revision"]["id"]
        deliveries = {d["target"]: d for d in db.list_publication_deliveries(
            self.slug, revision_id)}
        self.assertIn("wix", deliveries)
        self.assertEqual(deliveries["wix"]["state"], "pending")
        # The revision carries the approved facts unchanged (a freshness delta
        # adds no fact).
        revision = db.get_publication_revision_by_id(revision_id)
        # Only the selected public sheet may supply the refreshed signed URL.
        sheet, = self.approved["documents"]["primary"]
        self.assertEqual((sheet["drive_file_id"], sheet["type"]), ("d1", "price_list"))
        descriptor = revision["payload"]["price_list_document"]
        self.assertEqual(descriptor["url"].split("?")[0], sheet["url"].split("?")[0])
        expected = {**self.approved, "structured": {
            **self.approved["structured"], "price_source": "price_list",
            "price_source_document_id": "d1", "price_as_of": "2026-11-19"},
            "price_list_document": {**sheet, "url": descriptor["url"]}}
        self.assertEqual(revision["payload"], expected)
        # The delivery derives the notice from the current freshness state, so
        # the pinned revision now writes the stale notice while keeping the price.
        dev = db.get_development(self.slug)
        delivered = wix_service.build_listings_fields(dev, revision["payload"])
        self.assertTrue(str(delivered.get("notice") or "").strip())
        self.assertEqual(delivered.get("priceFrom"), 500000)


if __name__ == "__main__":
    unittest.main()
