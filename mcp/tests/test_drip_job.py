# -*- coding: utf-8 -*-
"""Isolated tests for the daily per-site drip job."""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import tempfile
import os
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (
    config,
    db,
    drip_job,
    drip_preview,
    drip_vision,
    ingestion_client,
    susi_validate,
    site_text,
    susi_preview,
    wix_service,
)

SITE = "costa-atlas-demo"
TOKEN = "test-token-not-secret"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _item(slug: str, revision: int = 1) -> dict:
    return {
        "externalId": slug,
        "revision": revision,
        "withdrawn": False,
        "replacementSourceId": None,
        "facts": {
            "developer": "Developer",
            "townSlug": "tulum",
        },
        "copy": {
            "en": {"title": slug, "summary": "English summary.",
                   "brief": "English brief.", "notices": []},
            "es": {"title": slug, "summary": "Resumen en español.",
                   "brief": "Texto en español.", "notices": []},
        },
        "media": [{
            "sha256": _sha(slug),
            "url": f"https://static.example.org/{slug}.webp",
            "kind": "property",
            "category": "render",
            "is_real_estate": True,
            "score": 0.5,
            "rank": 1,
            "order": 0,
            "caption": {"en": "View", "es": None},
            "alt": {"en": "View", "es": None},
            "source_page": f"https://evidence.example.org/{slug}",
            "captured_at": "2025-08-11T14:36:53Z",
            "captured_at_basis": "camera",
            "usage_provenance": {
                "basis": "developer_shared",
                "reviewed_mapping_ref": None,
                "shareability": "publicly_shareable",
                "reviewed_at": "2025-12-01T00:00:00Z",
            },
        }],
        "coverIndex": 0,
        "constructionUpdates": [],
    }


def _accepted_item_receipt(item: dict, override: dict | None = None) -> dict:
    override = override or {}
    media = list(item.get("media") or []) + list(item.get("constructionUpdates") or [])
    media_outcome = override.get("media_outcome", "accepted")
    media_reason = override.get("media_reason")
    receipt = {
        "externalId": item["externalId"],
        "outcome": override.get("outcome", "accepted"),
        "warnings": list(override.get("warnings") or []),
        "reason": override.get("reason"),
        "wouldWriteRevision": override.get(
            "wouldWriteRevision", item.get("revision")),
        "semanticHash": ingestion_client.semantic_item_hash(item),
        "media": [
            {"sha256": entry["sha256"], "outcome": media_outcome,
             "reason": media_reason}
            for entry in media
        ],
    }
    if override.get("omit_media"):
        receipt["media"] = []
    return receipt


class FakeClient:
    def __init__(self, ledger, overrides=None):
        self.ledger = ledger
        self.site_id = SITE
        self.source = ingestion_client.DEFAULT_SOURCE
        self.base_url = ingestion_client.DEFAULT_API_BASE
        self.overrides = overrides or {}
        self.dry_run_calls = []
        self.dry_run_receipts = []
        self.submit_calls = []

    def dry_run(self, items, *, mode="replace", sent_at=None):
        items = copy.deepcopy(list(items))
        self.dry_run_calls.append(
            {"items": items, "mode": mode, "sent_at": sent_at})
        receipt = {
            "dryRun": True,
            "siteId": self.site_id,
            "source": self.source,
            "mode": mode,
            "sentAt": sent_at,
            "bodyHash": ingestion_client.body_hash(
                ingestion_client.build_batch_envelope(
                    items, mode=mode, sent_at=sent_at)),
            "items": [
                _accepted_item_receipt(
                    item, self.overrides.get(item["externalId"]))
                for item in items
            ],
        }
        self.dry_run_receipts.append(receipt)
        return copy.deepcopy(receipt)

    def submit_reviewed_replace(self, items, *, sent_at, receipt, missing_by_id=None):
        self.submit_calls.append({
            "items": copy.deepcopy(list(items)),
            "sent_at": sent_at,
            "receipt": copy.deepcopy(receipt),
        })
        return {"ok": True, "items": [
            {"externalId": item["externalId"], "outcome": "accepted"}
            for item in items
        ]}


class DripJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "test.db"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.patchers = [
            mock.patch.object(db, "get_conn", return_value=self.conn),
            mock.patch.object(config, "DATA_DIR", self.tmp_path / "data"),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        drip_vision.initialize(self.conn)
        self.ledger = ingestion_client.RevisionLedger(self.conn, site_id=SITE)
        self.preview_calls = []
        self.item_overrides = {}

    def add_dev(self, slug, *, status="Presale", lifecycle="active"):
        now = "2026-12-22T00:00:00+00:00"
        self.conn.execute(
            """INSERT INTO developments
               (slug, name, status, property_type, lifecycle_state,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, slug.title(), status, "Condo", lifecycle, now, now))
        self.conn.commit()

    def fake_preview(self, slug, *, ledger=None, withdraw=False,
                     replacement=None, site_id=None, write_text=True):
        self.preview_calls.append({
            "slug": slug, "site_id": site_id, "write_text": write_text})
        previous = ledger.current(slug) if ledger is not None else None
        revision = (previous["revision"] + 1) if previous else 1
        override = self.item_overrides.get(slug, {})
        item = _item(slug, revision)
        override.get("mutate", lambda value: None)(item)
        changed = override.get("changed", True)
        result = {
            "item": item,
            "changed": changed,
            "missing_reasons": list(override.get("missing_reasons") or []),
        }
        return result

    def patch_preview(self):
        patcher = mock.patch.object(
            drip_preview, "preview", side_effect=self.fake_preview)
        patcher.start()
        self.addCleanup(patcher.stop)

    def record_change(self, slug, revision, recorded_at):
        item = _item(slug, revision)
        self.ledger.record_item(item, recorded_at=recorded_at)

    def test_rate_limit_defers_the_rest_and_writes_the_report(self):
        for slug in ("n-a", "n-b", "n-c"):
            self.add_dev(slug)
        self.patch_preview()
        client = FakeClient(self.ledger)
        calls = {"n": 0}
        original = client.submit_reviewed_replace

        def limited(items, **kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise ingestion_client.IngestionAPIError(
                    429, "rate_limited", "rate_limited",
                    {"error": "rate_limited", "retryAfter": 3500})
            return original(items, **kwargs)

        client.submit_reviewed_replace = limited
        one_per_batch = lambda entries, stamp: [[e] for e in entries]
        with mock.patch.object(drip_job, "_chunks", side_effect=one_per_batch):
            report = drip_job.run(SITE, client=client, live=True,
                                  today="2026-12-22", limits={"new": 3})
        outcomes = [item["outcome"] for item in report["items"]]
        self.assertEqual(outcomes, ["sent", "deferred_rate_limited",
                                    "deferred_rate_limited"])
        self.assertEqual(calls["n"], 2)  # the third batch is not attempted
        self.assertEqual(report["rate_limited"]["retry_after"], 3500)
        self.assertIsNone(self.ledger.current("n-b"))
        self.assertTrue(Path(report["report_paths"]["json"]).exists())
        self.assertEqual(drip_job.summarize(report)["deferred"], 2)

    def test_todays_earlier_sends_count_against_the_daily_quota(self):
        for slug in ("n-a", "n-b", "n-c", "c-1", "c-2"):
            self.add_dev(slug)
        self.record_change("c-1", 1, "2026-12-20T00:00:00Z")
        self.record_change("c-2", 1, "2026-12-20T00:00:00Z")
        # An earlier run today sent one new listing and one update.
        self.record_change("n-a", 1, "2026-12-22T11:20:00Z")
        self.record_change("c-1", 2, "2026-12-22T11:20:00Z")
        self.patch_preview()
        client = FakeClient(self.ledger)
        report = drip_job.run(SITE, client=client, live=False, today="2026-12-22",
                              limits={"recovery": 0, "change": 1, "new": 2})
        self.assertEqual(report["sent_earlier_today"], {"new": 1, "update": 1})
        self.assertEqual(report["counts"]["change"]["selected"], 0)
        self.assertEqual(report["counts"]["new"]["selected"], 1)

    def test_cadence_caps_per_class_and_deterministic_order(self):
        for slug in ("n-a", "n-b", "n-c"):
            self.add_dev(slug)
        for slug in ("c-1", "c-2", "c-3"):
            self.add_dev(slug)
        self.add_dev("rental-one", status="Rental")
        self.record_change("c-1", 2, "2026-12-20T00:00:00Z")
        self.record_change("c-2", 1, "2026-12-19T00:00:00Z")
        self.record_change("c-3", 3, "2026-12-21T00:00:00Z")
        self.patch_preview()
        client = FakeClient(self.ledger)
        report = drip_job.run(
            SITE, client=client, live=False, today="2026-12-22",
            limits={"recovery": 1, "change": 2, "new": 2})
        self.assertEqual(report["counts"]["change"], {
            "candidates": 3, "selected": 2, "held": 0, "clean": 2, "sent": 0})
        self.assertEqual(report["counts"]["new"], {
            "candidates": 3, "selected": 2, "held": 0, "clean": 2, "sent": 0})
        self.assertEqual(report["counts"]["recovery"], {
            "candidates": 0, "selected": 0, "held": 0, "clean": 0, "sent": 0})
        change_slugs = [item["slug"] for item in report["items"]
                        if item["class"] == "change"]
        new_slugs = [item["slug"] for item in report["items"]
                     if item["class"] == "new"]
        self.assertEqual(change_slugs, ["c-2", "c-1"])
        self.assertEqual(new_slugs, ["n-a", "n-b"])
        # Rentals are never candidates and unchanged ledger rows are not changes.
        self.assertNotIn("rental-one", [c["slug"] for c in self.preview_calls])
        self.assertIn("no delivery/receipt status", report["recovery_note"])
        self.assertEqual(len(client.dry_run_calls), 1)
        self.assertEqual(len(client.dry_run_calls[0]["items"]), 4)
        self.assertEqual(client.submit_calls, [])

    def test_new_order_prefers_media_then_cover_then_slug(self):
        for slug in ("a-low", "b-many", "c-many", "d-cover"):
            self.add_dev(slug)
        ranks = {
            "a-low": (1, False),
            "b-many": (5, False),
            "c-many": (5, True),
            "d-cover": (2, True),
        }
        with mock.patch.object(
                drip_job, "_media_rank", side_effect=lambda _conn, slug: ranks[slug]):
            self.patch_preview()
            client = FakeClient(self.ledger)
            report = drip_job.run(
                SITE, client=client, live=False, today="2026-12-22",
                limits={"recovery": 0, "change": 0, "new": 3})
        self.assertEqual(
            [item["slug"] for item in report["items"]],
            ["c-many", "b-many", "d-cover"])
        self.assertEqual(report["counts"]["new"]["candidates"], 4)
        self.assertEqual(report["counts"]["new"]["selected"], 3)

    def test_incomplete_item_held_with_reason_and_never_dry_run(self):
        self.add_dev("good")
        self.add_dev("bad")

        def break_item(item):
            item["copy"]["en"]["summary"] = None
            item["facts"]["townSlug"] = None

        self.item_overrides["bad"] = {
            "mutate": break_item,
            "missing_reasons": [
                {"field": "copy.en.summary", "reason": "site_text_missing"},
                {"field": "facts.townSlug", "reason": "town_not_resolved"},
            ],
        }
        self.patch_preview()
        client = FakeClient(self.ledger)
        report = drip_job.run(
            SITE, client=client, live=False, today="2026-12-22",
            limits={"recovery": 0, "change": 0, "new": 2})
        self.assertEqual(len(client.dry_run_calls), 1)
        self.assertEqual(
            [item["externalId"] for item in client.dry_run_calls[0]["items"]],
            ["good"])
        by_slug = {item["slug"]: item for item in report["items"]}
        self.assertEqual(by_slug["good"]["outcome"], "clean")
        self.assertEqual(by_slug["bad"]["outcome"], "held_incomplete")
        self.assertIn("copy.en.summary is null", by_slug["bad"]["held_reason"])
        self.assertIn("facts.townSlug is null", by_slug["bad"]["held_reason"])
        self.assertEqual(
            by_slug["bad"]["missing_reasons"],
            [{"field": "copy.en.summary", "reason": "site_text_missing"},
             {"field": "facts.townSlug", "reason": "town_not_resolved"}])
        self.assertEqual(report["counts"]["new"]["held"], 1)
        self.assertEqual(report["counts"]["new"]["clean"], 1)

    def test_unclean_receipt_held_and_live_false_never_submits(self):
        self.add_dev("good")
        self.add_dev("bad")
        self.item_overrides["bad"] = {"warnings": ["location_downgrade"]}
        self.patch_preview()
        client = FakeClient(self.ledger, overrides={
            "bad": {"warnings": ["location_downgrade"]},
        })
        report = drip_job.run(
            SITE, client=client, live=False, today="2026-12-22",
            limits={"recovery": 0, "change": 0, "new": 2})
        by_slug = {item["slug"]: item for item in report["items"]}
        self.assertEqual(by_slug["good"]["outcome"], "clean")
        self.assertEqual(by_slug["bad"]["outcome"], "held_unclean")
        self.assertEqual(by_slug["bad"]["warnings"], ["location_downgrade"])
        self.assertIn("location_downgrade", by_slug["bad"]["held_reason"])
        self.assertEqual(client.submit_calls, [])
        self.assertEqual(by_slug["good"]["outcome"], "clean")
        self.assertEqual(report["counts"]["new"]["sent"], 0)
        self.assertIsNone(self.ledger.current("good"))

    def test_adopt_clear_of_agreed_legacy_fields_only_is_clean(self):
        for slug in ("agreed", "beyond"):
            self.add_dev(slug)
        self.patch_preview()
        client = FakeClient(self.ledger, overrides={
            "agreed": {"warnings": ["field_cleared_on_adopt:freshness,freshness_as_of,memo,town"]},
            "beyond": {"warnings": ["field_cleared_on_adopt:freshness,size_m2_min", "location_downgrade"]},
        })
        report = drip_job.run(
            SITE, client=client, live=False, today="2026-12-22",
            limits={"recovery": 0, "change": 0, "new": 2})
        by_slug = {item["slug"]: item for item in report["items"]}
        self.assertEqual(by_slug["agreed"]["outcome"], "clean")
        self.assertEqual(by_slug["beyond"]["outcome"], "held_unclean")
        self.assertFalse(ingestion_client.warnings_acceptable(["location_downgrade"]))
        self.assertFalse(ingestion_client.warnings_acceptable(["field_cleared_on_adopt"]))
        self.assertFalse(ingestion_client.warnings_acceptable(None))
        self.assertTrue(ingestion_client.warnings_acceptable([]))

    def test_spent_selection_budget_stops_picking_and_reports_it(self):
        for slug in ("a-one", "b-two"):
            self.add_dev(slug)
        self.patch_preview()
        with mock.patch.dict(os.environ, {"DRIP_SELECT_BUDGET_SECONDS": "-1"}):
            report = drip_job.run(SITE, client=FakeClient(self.ledger), live=False,
                                  today="2026-12-21",
                                  limits={"recovery": 0, "change": 0, "new": 2})
        self.assertEqual(report["items"], [])
        self.assertTrue(report["selection_budget_spent"])

    def test_new_item_held_yesterday_and_unchanged_is_skipped(self):
        for slug in ("a-held", "b-next", "c-last"):
            self.add_dev(slug)
        self.patch_preview()
        client = FakeClient(self.ledger, overrides={
            "a-held": {"warnings": ["location_downgrade"]}})
        first = drip_job.run(SITE, client=client, live=False, today="2026-12-21",
                             limits={"recovery": 0, "change": 0, "new": 1})
        self.assertEqual([i["slug"] for i in first["items"]], ["a-held"])
        second = drip_job.run(SITE, client=FakeClient(self.ledger), live=False,
                              today="2026-12-22",
                              limits={"recovery": 0, "change": 0, "new": 1})
        self.assertEqual([i["slug"] for i in second["items"]], ["b-next"])
        self.assertEqual(second["skipped_held"], ["a-held"])
        # A changed item is tried again.
        self.item_overrides["a-held"] = {
            "mutate": lambda item: item["facts"].update({"sizeM2Min": 80})}
        third = drip_job.run(SITE, client=FakeClient(self.ledger), live=False,
                             today="2026-12-23",
                             limits={"recovery": 0, "change": 0, "new": 1})
        self.assertEqual([i["slug"] for i in third["items"]], ["a-held"])

    def test_batches_split_at_contract_media_limit(self):
        for slug in ("m-1", "m-2", "m-3"):
            self.add_dev(slug)
        self.patch_preview()
        client = FakeClient(self.ledger)
        limits = dict(ingestion_client.BATCH_LIMITS["replace"], media=2)
        with mock.patch.dict(ingestion_client.BATCH_LIMITS, {"replace": limits}):
            report = drip_job.run(
                SITE, client=client, live=False, today="2026-12-22",
                limits={"recovery": 0, "change": 0, "new": 3})
        self.assertEqual([[i["externalId"] for i in call["items"]]
                          for call in client.dry_run_calls],
                         [["m-1", "m-2"], ["m-3"]])
        self.assertEqual(report["counts"]["new"]["clean"], 3)
        self.assertEqual(len(report["receipt_body_hashes"]), 2)

    def test_live_sends_only_clean_subset_after_second_dry_run(self):
        self.add_dev("clean-a")
        self.add_dev("clean-b")
        self.add_dev("unclean-c")
        self.patch_preview()
        overrides = {"unclean-c": {"warnings": ["field_cleared_on_adopt"]}}
        client = FakeClient(self.ledger, overrides=overrides)
        report = drip_job.run(
            SITE, client=client, live=True, today="2026-12-22",
            limits={"recovery": 0, "change": 0, "new": 3})
        self.assertEqual(len(client.dry_run_calls), 2)
        self.assertEqual(
            [item["externalId"] for item in client.dry_run_calls[0]["items"]],
            ["clean-a", "clean-b", "unclean-c"])
        self.assertEqual(
            [item["externalId"] for item in client.dry_run_calls[1]["items"]],
            ["clean-a", "clean-b"])
        self.assertEqual(len(client.submit_calls), 1)
        submitted = client.submit_calls[0]
        self.assertEqual(
            [item["externalId"] for item in submitted["items"]],
            ["clean-a", "clean-b"])
        self.assertEqual(submitted["sent_at"], client.dry_run_calls[1]["sent_at"])
        self.assertEqual(submitted["receipt"], client.dry_run_receipts[1])
        by_slug = {item["slug"]: item for item in report["items"]}
        self.assertEqual(by_slug["clean-a"]["outcome"], "sent")
        self.assertEqual(by_slug["clean-b"]["outcome"], "sent")
        self.assertEqual(by_slug["unclean-c"]["outcome"], "held_unclean")
        self.assertEqual(report["counts"]["new"]["clean"], 2)
        self.assertEqual(report["counts"]["new"]["sent"], 2)
        self.assertEqual(report["receipt_body_hash"],
                         client.dry_run_receipts[0]["bodyHash"])
        self.assertEqual(report["live_receipt_body_hash"],
                         client.dry_run_receipts[1]["bodyHash"])
        # Accepted items are recorded in the ledger; the held one is not.
        for slug in ("clean-a", "clean-b"):
            current = self.ledger.current(slug)
            self.assertIsNotNone(current)
            self.assertEqual(current["revision"], 1)
            self.assertEqual(current["semantic_hash"],
                             ingestion_client.semantic_item_hash(_item(slug, 1)))
        self.assertIsNone(self.ledger.current("unclean-c"))

    def test_report_files_written_with_counts_and_site_text_usage(self):
        self.add_dev("one")
        self.add_dev("two")
        self.item_overrides["two"] = {
            "mutate": lambda item: item.update({"coverIndex": None}),
        }
        now = "2026-12-22T10:00:00+00:00"
        self.conn.executemany(
            """INSERT INTO model_calls
               (called_at, provider, model, purpose, list_cost, ok)
               VALUES (?,?,?,?,?,?)""",
            [
                (now, "p", "m", "site_text", 0.25, 1),
                ("2026-12-22T11:00:00Z", "p", "m", "site_text", 0.5, 1),
                ("2026-12-22T12:00:00Z", "p", "m", "price_list", 9.0, 1),
                ("2026-12-21T12:00:00Z", "p", "m", "site_text", 4.0, 1),
            ])
        self.conn.commit()
        self.patch_preview()
        client = FakeClient(self.ledger)
        report = drip_job.run(
            SITE, client=client, live=False, today="2026-12-22",
            limits={"recovery": 0, "change": 0, "new": 2})
        json_path = (self.tmp_path / "data" / "reports"
                     / f"drip-{SITE}-2026-12-22.json")
        md_path = json_path.with_suffix(".md")
        self.assertTrue(json_path.is_file())
        self.assertTrue(md_path.is_file())
        saved = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["site_id"], SITE)
        self.assertEqual(saved["date"], "2026-12-22")
        self.assertEqual(saved["counts"]["new"], {
            "candidates": 2, "selected": 2, "held": 1, "clean": 1, "sent": 0})
        self.assertEqual(saved["counts"]["total"]["held"], 1)
        self.assertEqual(saved["counts"]["total"]["clean"], 1)
        self.assertEqual(saved["site_text"]["model_calls"], 2)
        self.assertAlmostEqual(saved["site_text"]["list_cost"], 0.75)
        self.assertEqual(saved["receipt_body_hash"],
                         client.dry_run_receipts[0]["bodyHash"])
        self.assertEqual(len(saved["items"]), 2)
        markdown = md_path.read_text(encoding="utf-8")
        self.assertIn(SITE, markdown)
        self.assertIn("| new | 2 | 2 | 1 | 1 | 0 |", markdown)
        self.assertIn("one", markdown)
        self.assertIn("coverIndex is null", markdown)
        self.assertIn("0.75", markdown)
        self.assertEqual(report["report_paths"]["json"], str(json_path))
        self.assertEqual(report["report_paths"]["md"], str(md_path))


class SusiDripLaneTests(unittest.TestCase):
    """The Wix lane: same cadence, no ingestion client, preview-gated writes."""

    SITE = drip_job.SUSI_SITE_ID

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.conn = sqlite3.connect(self.tmp_path / "test.db")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.patchers = [
            mock.patch.object(db, "get_conn", return_value=self.conn),
            mock.patch.object(config, "DATA_DIR", self.tmp_path / "data"),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        drip_vision.initialize(self.conn)
        self.frozen = {
            "en": {
                "summary": "Frozen English summary of the development in Tulum.",
                "brief": "Frozen English brief in Tulum.",
            },
            "es": {
                "summary": "Resumen en español del desarrollo en Tulum.",
                "brief": "Texto breve en español en Tulum.",
            },
        }
        self.sync_calls = []
        self.readback_calls = []
        self.preview_defects = {}
        self.frozen_result = (self.frozen, "Test Dev")
        self.sync_result = None
        self.sync_side_effect = None
        self.row_findings = {}
        self.live_findings = []
        self.live_calls = []
        self.publish_calls = []
        self.preview_all = mock.patch.object(
            susi_preview, "preview_all", side_effect=self.fake_preview_all)
        self.preview_all.start()
        self.addCleanup(self.preview_all.stop)
        for patcher in (
            mock.patch.object(drip_job, "_susi_text_for",
                              side_effect=lambda *a, **k: self.frozen_result),
            mock.patch.object(
                drip_job, "_susi_projection",
                side_effect=lambda slug, revision, site_id, day: {
                    "confidence": {"level": "medium"},
                    "item": {
                        "externalId": slug, "revision": revision,
                        "withdrawn": False, "replacementSourceId": None,
                        "facts": {}, "copy": {}, "media": [],
                        "coverIndex": None, "constructionUpdates": [],
                    },
                }),
            mock.patch.object(wix_service, "_headers", return_value={}),
            mock.patch.object(wix_service, "sync_development",
                              side_effect=self.fake_sync),
            mock.patch.object(wix_service, "_read_linked_item",
                              side_effect=self.fake_readback),
            mock.patch.object(susi_validate, "check_row",
                              side_effect=lambda dev, remote, **k: list(
                                  self.row_findings.get(dev.get("slug"), []))),
            mock.patch.object(susi_validate, "check_live",
                              side_effect=self.fake_check_live),
            mock.patch.object(wix_service, "set_listing_published",
                              side_effect=self.fake_set_published),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_check_live(self, row, **kwargs):
        self.live_calls.append(row.get("slug"))
        return list(self.live_findings)

    def fake_set_published(self, slug, item_id, published, *, confirmation):
        self.publish_calls.append((slug, item_id, published))
        return {"status": "succeeded", "item_id": item_id, "published": published}

    def add_dev(self, slug, *, status="Presale", lifecycle="active"):
        now = "2026-12-22T00:00:00+00:00"
        self.conn.execute(
            """INSERT INTO developments
               (slug, name, status, property_type, lifecycle_state,
                created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, "Test Dev", status, "Condo", lifecycle, now, now))
        self.conn.commit()

    def add_link(self, slug, item_id):
        db.save_wix_link(
            slug, site_id="site-1", collection_id="Listings",
            item_id=item_id, link_state="linked",
        )

    def fake_preview_all(self, *, snapshot_path=None, conn=None, slugs=None,
                         remote_items=None, remote_source=None):
        slug = (slugs or [None])[0]
        return {"rows": [{
            "slug": slug,
            "defects": list(self.preview_defects.get(slug, [])),
            "action": "update" if self._linked(slug) else "create",
        }]}

    def _linked(self, slug):
        link = db.get_wix_link(slug)
        return bool(link)

    def fake_sync(self, slug, **kwargs):
        self.sync_calls.append({"slug": slug, **kwargs})
        if self.sync_side_effect:
            return self.sync_side_effect(slug, **kwargs)
        if kwargs.get("dry_run"):
            return {"status": "dry_run", "action": "create" if not self._linked(slug) else "update"}
        return {"status": "succeeded", "action": "created",
                "item_id": f"item-{slug}", "published": False, "draft": True}

    def fake_readback(self, item_id, headers):
        self.readback_calls.append(item_id)
        return {"id": item_id, "data": {
            "title": "Test Dev", "published": False, "_publishStatus": "DRAFT",
            "confidence": "high",
        }}

    def run_lane(self, *, live=False, limits=None, remote_items=None, only_slug=None):
        return drip_job.run_susi(
            self.SITE, live=live, today="2026-12-22",
            limits=limits or {"change": 3, "new": 2, "recovery": 0},
            write_text=True, remote_items=remote_items or [],
            live_wait=0, sleep=lambda seconds: None, only_slug=only_slug,
        )

    def test_scoped_delivery_excludes_other_eligible_rows(self):
        self.add_dev("other")
        self.add_dev("selected")
        report = self.run_lane(only_slug="selected")
        self.assertEqual([item["slug"] for item in report["items"]], ["selected"])
        self.assertEqual([call["slug"] for call in self.sync_calls], ["selected"])

    def test_a_validated_hidden_row_is_published_and_checked_live(self):
        self.add_dev("clean-a")
        report = self.run_lane(live=True, limits={"change": 0, "new": 1, "recovery": 0})
        self.assertEqual(self.publish_calls, [("clean-a", "item-clean-a", True)])
        item = report["items"][0]
        self.assertEqual(item["outcome"], "accepted")
        self.assertTrue(item["published_now"])
        self.assertEqual(item["validation"], [])
        self.assertEqual(item["live_check"], "ok")
        self.assertEqual(len(self.live_calls), 1)

    def test_a_row_with_findings_stays_hidden(self):
        self.add_dev("bad")
        self.row_findings = {"bad": ["priceOnRequest: row says False, record says True"]}
        report = self.run_lane(live=True, limits={"change": 0, "new": 1, "recovery": 0})
        self.assertEqual(self.publish_calls, [])
        item = report["items"][0]
        self.assertEqual(item["outcome"], "held_validation")
        self.assertIn("priceOnRequest", item["held_reason"])
        self.assertFalse(item["accepted"])
        self.assertTrue(item["sent"])

    def test_a_published_row_missing_from_the_live_page_is_hidden_again(self):
        self.add_dev("gone")
        self.live_findings = ["/real-estate-listings/gone: HTTP 301"]
        report = self.run_lane(live=True, limits={"change": 0, "new": 1, "recovery": 0})
        self.assertEqual(self.publish_calls, [("gone", "item-gone", True),
                                              ("gone", "item-gone", False)])
        item = report["items"][0]
        self.assertEqual(item["outcome"], "held_live_check")
        self.assertIn("HTTP 301", item["held_reason"])
        self.assertFalse(item["accepted"])

    def test_a_hidden_linked_row_is_recovery_even_when_unchanged(self):
        self.add_dev("waiting")
        self.add_link("waiting", "item-waiting")
        remote = {"id": "item-waiting", "data": {"slug": "waiting---tulum",
                                                 "published": False}}
        report = self.run_lane(limits={"change": 0, "new": 0, "recovery": 1},
                               remote_items=[remote])
        self.assertEqual([(i["slug"], i["class"]) for i in report["items"]],
                         [("waiting", "recovery")])
        self.assertEqual(report["counts"]["recovery"]["candidates"], 1)

    def test_a_live_row_with_findings_is_a_change_candidate(self):
        self.add_dev("stale")
        self.add_link("stale", "item-stale")
        self.row_findings = {"stale": ["description: states a year ('2026')"]}
        remote = {"id": "item-stale", "data": {"slug": "stale---tulum", "published": True}}
        with mock.patch.object(db, "get_latest_publication_revision",
                               return_value={"revision": 1}):
            report = self.run_lane(limits={"change": 1, "new": 0, "recovery": 0},
                                   remote_items=[remote])
        self.assertEqual([(i["slug"], i["class"]) for i in report["items"]],
                         [("stale", "change")])

    def test_without_a_publication_only_a_withdrawn_row_is_selected(self):
        # A current source with no publication cannot be written (it needs
        # `publish_listing`); an expired one is withdrawn (D4) and can.
        self.add_dev("legacy")
        self.add_link("legacy", "item-legacy")
        self.row_findings = {"legacy": ["description: row carries text; a withdrawn row has none",
                                        "city: row 'tulum', record 'tankah'"]}
        with mock.patch.object(db, "get_latest_publication_revision", return_value=None), \
             mock.patch("mcp_server.wix_service.is_withdrawn", return_value=False):
            self.assertEqual(drip_job._susi_row_findings("legacy", {}), [])
        with mock.patch.object(db, "get_latest_publication_revision", return_value=None), \
             mock.patch("mcp_server.wix_service.is_withdrawn", return_value=True):
            self.assertEqual(drip_job._susi_row_findings("legacy", {}),
                             self.row_findings["legacy"])

    def test_preview_and_delivery_split_the_same_story_once(self):
        from mcp_server import susi_preview
        copy = {"en": {"summary": "First.\n\nSecond & third."},
                "es": {"summary": "Primero.\r\n\r\nSegundo."}}
        generated = drip_job._susi_generated_content(copy, "Test")
        self.assertEqual(generated, susi_preview._generated_content_from_frozen(copy, "Test"))
        self.assertEqual(generated["intro_html"], "First.")
        self.assertEqual(generated["description_html"], "<p>Second &amp; third.</p>")
        self.assertEqual(generated["es"]["intro_html"], "Primero.")
        self.assertEqual(generated["es"]["description_html"], "<p>Segundo.</p>")

    def test_failing_prose_is_replaced_as_a_set(self):
        self.add_dev("legacy")
        self.add_link("legacy", "item-legacy")
        remote = {"id": "item-legacy", "data": {
            "slug": "legacy---tulum", "title": "Legacy", "published": True,
            "summary": "Legacy summary from 250,000 USD with strong appreciation",
            "description": "<p>Legacy description.</p>",
            "metaDescription": "Legacy meta",
            "summaryEs": "Resumen existente", "descriptionEs": "Descripción existente",
            "metaDescriptionEs": "Meta existente", "titleEs": "Legado",
        }}
        self.run_lane(limits={"change": 1, "new": 0, "recovery": 0},
                      remote_items=[remote])
        generated = self.sync_calls[0]["generated_content_override"]
        self.assertEqual(generated["intro_html"], self.frozen["en"]["summary"])
        self.assertEqual(generated["meta_description"], self.frozen["en"]["brief"])
        self.assertEqual(generated["es"]["intro_html"], self.frozen["es"]["summary"])
        self.assertEqual(generated["es"]["meta_description"], self.frozen["es"]["brief"])
        self.assertEqual(generated["es"]["seo_title"], "Test Dev")

    def test_dry_run_writes_nothing(self):
        self.add_dev("new-one")
        report = self.run_lane(live=False, limits={"change": 0, "new": 1,
                                                   "recovery": 0})
        self.assertEqual(len(self.sync_calls), 1)
        call = self.sync_calls[0]
        self.assertEqual(call["slug"], "new-one")
        self.assertIs(call["dry_run"], True)
        self.assertEqual(call["confirmation"],
                         wix_service.confirmation_token("new-one"))
        generated = call["generated_content_override"]
        self.assertEqual(generated["intro_html"], self.frozen["en"]["summary"])
        self.assertNotIn("description_html", generated)
        self.assertNotIn("description_html", generated["es"])
        self.assertEqual(generated["meta_description"],
                         self.frozen["en"]["brief"])
        self.assertEqual(self.readback_calls, [])
        self.assertIsNone(db.get_wix_link("new-one"))
        self.assertIsNone(ingestion_client.RevisionLedger(
            self.conn, site_id=self.SITE).current("new-one"))
        item = report["items"][0]
        self.assertEqual(item["outcome"], "clean")
        self.assertEqual(item["confidence"], "medium")
        self.assertFalse(item["sent"])

    def test_a_preview_defect_holds_the_slug(self):
        self.add_dev("bad")
        self.preview_defects["bad"] = [{
            "kind": "b", "detail": "explicit clear of non-empty 'summary'"}]
        report = self.run_lane()
        self.assertEqual(self.sync_calls, [])
        item = report["items"][0]
        self.assertEqual(item["outcome"], "held_defect")
        self.assertIn("explicit clear", item["held_reason"])
        self.assertEqual(report["counts"]["new"]["held"], 1)
        self.assertEqual(report["counts"]["new"]["clean"], 0)

    def test_live_calls_sync_once_per_clean_slug_and_reads_back(self):
        self.add_dev("clean-a")
        self.add_dev("clean-b")
        report = self.run_lane(live=True, limits={"change": 0, "new": 2,
                                                  "recovery": 0})
        self.assertEqual(
            [call["slug"] for call in self.sync_calls],
            ["clean-a", "clean-b"])
        for call in self.sync_calls:
            self.assertIs(call["dry_run"], False)
            self.assertEqual(call["confirmation"],
                             wix_service.confirmation_token(call["slug"]))
        self.assertEqual(len(self.readback_calls), 2)
        by_slug = {item["slug"]: item for item in report["items"]}
        for slug in ("clean-a", "clean-b"):
            self.assertEqual(by_slug[slug]["outcome"], "accepted")
            self.assertTrue(by_slug[slug]["accepted"])
            self.assertTrue(by_slug[slug]["sent"])
        self.assertEqual(report["counts"]["new"]["sent"], 2)
        saved = json.loads(
            (self.tmp_path / "data" / "reports"
             / "drip-susimacdonald-2026-12-22.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["items"][0]["confidence"], "high")
        self.assertTrue((self.tmp_path / "data" / "reports"
                         / "drip-susimacdonald-2026-12-22.md").is_file())

    def test_the_checked_text_replaces_a_rows_existing_text(self):
        self.add_dev("existing")
        self.add_link("existing", "item-existing")
        remote = {"id": "item-existing", "data": {
            "slug": "existing---tulum", "title": "Existing",
            "summary": "Existing English summary",
            "description": "Existing English description",
            "metaDescription": "Existing English meta",
            "summaryEs": "Resumen existente",
            "descriptionEs": "Descripción existente",
            "metaDescriptionEs": "Meta existente",
            "titleEs": "Título existente",
        }}
        report = self.run_lane(
            limits={"change": 1, "new": 0, "recovery": 0},
            remote_items=[remote])
        self.assertEqual(len(self.sync_calls), 1)
        # Written whole (owner, 2026-12-23): nothing on the live row is kept.
        generated = self.sync_calls[0]["generated_content_override"]
        self.assertEqual(generated["intro_html"], self.frozen["en"]["summary"])
        self.assertEqual(generated["meta_description"], self.frozen["en"]["brief"])
        es = generated["es"]
        self.assertEqual(es["intro_html"], self.frozen["es"]["summary"])
        self.assertEqual(es["meta_description"], self.frozen["es"]["brief"])
        self.assertNotIn("existente", json.dumps(generated, ensure_ascii=False))
        self.assertEqual(report["items"][0]["outcome"], "clean")

    def test_an_expiry_only_row_is_not_held_for_text(self):
        # No publication and an expired source: the write carries only the
        # expiry fields (D4), so a missing text must not hold it.
        self.add_dev("gone")
        self.add_link("gone", "item-gone")
        self.frozen_result = (None, "Gone")
        remote = {"id": "item-gone", "data": {"slug": "gone---tulum", "published": True}}
        with mock.patch.object(db, "get_latest_publication_revision", return_value=None), \
             mock.patch("mcp_server.wix_service.expired_source_update",
                               return_value=True):
            report = self.run_lane(limits={"change": 1, "new": 0, "recovery": 0},
                                   remote_items=[remote])
        self.assertEqual(len(self.sync_calls), 1)
        self.assertNotEqual(report["items"][0]["outcome"], "held_incomplete")

    def test_missing_site_text_holds_the_slug_incomplete(self):
        self.add_dev("no-text")
        self.frozen_result = (None, "Test Dev")
        report = self.run_lane()
        self.assertEqual(self.sync_calls, [])
        item = report["items"][0]
        self.assertEqual(item["outcome"], "held_incomplete")
        self.assertEqual(item["held_reason"], "site_text_missing")


class PreviewSiteTextTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)

    def test_preview_writes_missing_site_text_once_and_respects_flags(self):
        first_item = {
            "copy": {"en": {"title": "Jade"}},
            "facts": {"townSlug": "tulum", "bedroomsMin": 1},
        }
        final_item = {"externalId": "jade", "revision": 1, "withdrawn": False,
                      "facts": {"townSlug": "tulum"}, "copy": {}, "media": []}
        project = mock.Mock(side_effect=[{"item": first_item},
                                         {"item": final_item}])
        with mock.patch.object(drip_preview.db, "get_development",
                               return_value={"lifecycle_state": "active",
                                             "name": "Jade"}):
            with mock.patch.object(drip_preview.db, "get_conn",
                                   return_value=self.conn):
                with mock.patch.object(drip_preview.drip_evidence,
                                       "manifest_rows",
                                       return_value=([], [])):
                    with mock.patch.object(drip_preview.ingestion_projection,
                                           "project_listing", project):
                        with mock.patch.object(site_text, "frozen_site_text",
                                               return_value=None) as frozen:
                            with mock.patch.object(site_text, "write_site_text",
                                                   return_value={"copy": {}}) as write:
                                result = drip_preview.preview(
                                    "jade", site_id=SITE, write_text=True)
        self.assertEqual(result["changed"], True)
        frozen.assert_called_once_with(
            "jade", "Jade", {"townSlug": "tulum", "bedroomsMin": 1}, SITE)
        write.assert_called_once_with(
            "jade", "Jade", {"townSlug": "tulum", "bedroomsMin": 1}, SITE)
        self.assertEqual(project.call_count, 2)
        self.assertEqual(project.call_args_list[0].args, ("jade", 1))
        self.assertEqual(project.call_args_list[1].kwargs["site_id"], SITE)

        # write_text=False only projects once with the site id and writes nothing.
        project.reset_mock()
        project.side_effect = [{"item": final_item}]
        with mock.patch.object(drip_preview.db, "get_development",
                               return_value={"lifecycle_state": "active",
                                             "name": "Jade"}):
            with mock.patch.object(drip_preview.db, "get_conn",
                                   return_value=self.conn):
                with mock.patch.object(drip_preview.drip_evidence,
                                       "manifest_rows",
                                       return_value=([], [])):
                    with mock.patch.object(drip_preview.ingestion_projection,
                                           "project_listing", project):
                        with mock.patch.object(site_text, "frozen_site_text") as frozen:
                            with mock.patch.object(site_text, "write_site_text") as write:
                                drip_preview.preview(
                                    "jade", site_id=SITE, write_text=False)
        frozen.assert_not_called()
        write.assert_not_called()
        self.assertEqual(project.call_count, 1)
        self.assertEqual(project.call_args.kwargs["site_id"], SITE)




class DripSummaryTest(unittest.TestCase):
    def test_summary_counts_holds_mix_coverage_and_spend(self):
        report = {
            "live": True, "catalog_size": 10,
            "counts": {"total": {"candidates": 4}},
            "items": [
                {"slug": "a", "outcome": "accepted", "accepted": True, "confidence": "high"},
                {"slug": "b", "outcome": "held_wix_error", "confidence": "low",
                 "held_reason": "sync_development failed: Wix sync is blocked: no mapping"},
            ],
            "preview_held": [{"slug": "c", "reason": "origin_unreachable"}],
            "spend_today": {"price_reread": {"calls": 3, "list_cost": 0.12}},
        }
        summary = drip_job.summarize(report)
        self.assertEqual((summary["sent"], summary["accepted"]), (1, 1))
        self.assertEqual(summary["held_by_reason"],
                         {"Wix sync is blocked": 1, "preview: origin_unreachable": 1})
        self.assertEqual(summary["confidence_mix"], {"high": 1, "low": 1})
        self.assertEqual((summary["current_on_site"], summary["outstanding"]), (7, 3))
        self.assertEqual(summary["spend_today_usd"], 0.12)
        self.assertIn("## Summary", drip_job._render_markdown({
            **report, "site_id": "s", "date": "2026-12-22", "generated_at": "t",
            "limits": {}, "counts": {"total": {"candidates": 4}}}))


if __name__ == "__main__":
    unittest.main()
