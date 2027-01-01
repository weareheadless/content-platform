# -*- coding: utf-8 -*-
"""Tests for the MCP-native Pulse wire (generation + feed shape)."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mcp_server import config, db, wire, wire_health


class _WireDbTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.path = Path(handle.name)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.patcher = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.patcher.start()
        db.init_db()
        self.assertTrue(db.insert_development(
            {"slug": "aldea-kalan", "name": "Aldea Kalan", "location": "Tulum"},
            lifecycle_state="active", seed_policy="protected",
            canonical_source="test",
        ))
        self.patcher_config = mock.patch.object(config, "WIRE_ENABLED", True)
        self.patcher_config.start()
        # Documents in the fixture have no files on disk; supply text directly.
        self.patcher_text = mock.patch.object(
            wire, "_document_text", return_value="Extracted document text")
        self.patcher_text.start()

    def tearDown(self):
        self.patcher_text.stop()
        self.patcher_config.stop()
        self.patcher.stop()
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)

    def add_event(self, event_type, *, details=None, summary="x",
                  dev_slug="aldea-kalan"):
        return db.record_change_event(
            event_type, "info", "scanner", summary,
            dev_slug=dev_slug, details=details or {},
        )

    def add_document(self, file_id, *, name="Price list.pdf", doc_type="price_list",
                      mime="application/pdf", local_path="/tmp/source.pdf",
                      fresh_tag=None, is_real_estate=1,
                      dev_slug="aldea-kalan"):
        db.upsert_document({
            "dev_slug": dev_slug, "drive_file_id": file_id,
            "drive_name": name, "doc_type": doc_type, "mime_type": mime,
            "local_path": local_path, "fresh_tag": fresh_tag,
            "is_real_estate": is_real_estate,
        })

    def add_development(self, slug, name):
        self.assertTrue(db.insert_development(
            {"slug": slug, "name": name, "location": "Tulum"},
            lifecycle_state="active", seed_policy="protected",
            canonical_source="test",
        ))

    def test_gallery_categories_never_copy_nonpublic_or_developer_sources(self):
        sources = (
            ("developer", "developer", "construction"),
            ("review", "review", "construction"),
            ("mismatch", "mismatch", "showroom"),
            ("valid", "listing", "construction"),
            ("legacy-null", None, None),
        )
        for category in ("Construction", "Showroom"):
            with self.subTest(category=category):
                docs = []
                for file_id, relevance, tag in sources:
                    doc = {
                        "dev_slug": "aldea-kalan",
                        "drive_file_id": f"{file_id}-{category}",
                        "drive_name": f"{file_id}.jpg",
                        "doc_type": "other",
                        "mime_type": "image/jpeg",
                        "fresh_tag": tag,
                        "local_path": f"/private/{file_id}.jpg",
                        "relevance": relevance,
                        "publicly_shareable": 1,
                    }
                    docs.append(doc)
                changed_group = {"events": [
                    {"event_type": "images_changed",
                     "details": {"file_id": doc["drive_file_id"],
                                 "mime_type": "image/jpeg"}}
                    for doc in docs
                ]}
                copied_ids = []

                def copy_image(_slug, document, *, dry_run=False):
                    copied_ids.append(document["drive_file_id"])
                    return {"url": f"mock:{document['drive_file_id']}",
                            "alt": document["drive_name"]}

                with mock.patch.object(db, "get_document_by_drive_id",
                                       side_effect=lambda _slug, file_id:
                                       next((d for d in docs
                                             if d["drive_file_id"] == file_id), None)), \
                     mock.patch.object(db, "get_documents", return_value=docs), \
                     mock.patch.object(wire, "_copy_image", side_effect=copy_image):
                    result = wire._copy_gallery(
                        "aldea-kalan", changed_group, category=category,
                        dry_run=False,
                    )

                allowed = {f"valid-{category}", f"legacy-null-{category}"}
                self.assertEqual(set(copied_ids), allowed)
                self.assertEqual(len(result), len(allowed))

    def generate(self, **kwargs):
        with mock.patch.object(wire, "_llm_items", return_value=[
            {"category": "Price", "short_title": "Aldea Kalan Price Update",
             "twitter_copy": "New price list."},
        ]) as llm, mock.patch.object(wire, "_copy_gallery", return_value=[
            {"url": "https://cdn.example/wire/photo-1.webp", "alt": "Photo 1"},
            {"url": "https://cdn.example/wire/photo-2.webp", "alt": "Photo 2"},
        ]), \
                mock.patch.object(wire, "_copy_pdf", return_value={
                    "url": "https://cdn.example/wire/doc.pdf", "name": "doc.pdf"}), \
                mock.patch.object(wire, "_property_url", return_value=(
                    "https://www.casamigo.net/property/aldea-kalan")):
            result = wire.generate_pending(**kwargs)
        return result, llm


class WireGenerationTest(_WireDbTest):
    def test_generate_creates_item_and_advances_cursor(self):
        event = self.add_event("price_list_added", details={
            "file_id": "abc", "name": "Price list.pdf", "doc_type": "price_list"})
        self.add_document("abc")
        result, llm = self.generate()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["items_created"], 1)
        self.assertEqual(result["llm_calls"], 1)
        self.assertEqual(llm.call_count, 1)
        self.assertEqual(result["cursor_after"], event["id"])
        self.assertEqual(db.count_wire_items(), 1)
        item = db.list_wire_items(days=1)[0]
        self.assertEqual(item["short_title"], "Aldea Kalan Price Update")
        self.assertEqual(item["category"], "Price")
        self.assertEqual(item["source_event_id"], event["id"])
        self.assertEqual(item["pdf_url"], "https://cdn.example/wire/doc.pdf")
        self.assertEqual(len(item["gallery"]), 2)
        self.assertEqual(item["property_url"],
                         "https://www.casamigo.net/property/aldea-kalan")

    def test_multiple_document_categories_in_one_scan_group_are_all_persisted(self):
        self.add_event("price_list_added", details={
            "file_id": "price", "name": "Price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        self.add_event("file_added", details={
            "file_id": "specs", "name": "Technical specs.pdf",
            "doc_type": "technical_specs", "mime_type": "application/pdf",
        })
        self.add_document("price", name="Price list.pdf", doc_type="price_list")
        self.add_document("specs", name="Technical specs.pdf", doc_type="technical_specs")
        items = [
            {"category": "Price", "short_title": "Price update", "twitter_copy": "New price list."},
            {"category": "General", "short_title": "Technical specs update", "twitter_copy": "New specs."},
        ]
        with mock.patch.object(wire, "_llm_items", return_value=items), \
             mock.patch.object(wire, "_copy_pdf", return_value={
                 "url": "https://cdn.example/wire/source.pdf", "name": "source.pdf"}), \
             mock.patch.object(wire, "_copy_gallery", return_value=[]):
            result = wire.generate_pending()

        self.assertEqual(result["items_created"], 2)
        self.assertEqual({row["category"] for row in db.list_wire_items(days=1)},
                         {"Price", "General"})

    def test_rerun_after_cursor_is_idle(self):
        self.add_event("price_list_added", details={"file_id": "a"})
        self.add_document("a")
        self.generate()
        result, llm = self.generate()
        self.assertEqual(result["status"], "idle")
        self.assertEqual(result["llm_calls"], 0)
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(db.count_wire_items(), 1)

    def test_non_newsworthy_events_advance_without_llm(self):
        event = self.add_event("file_added", details={
            "file_id": "x", "doc_type": "other", "name": "notes.txt"})
        result, llm = self.generate()
        self.assertEqual(result["llm_calls"], 0)
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(result["cursor_after"], event["id"])
        self.assertEqual(db.count_wire_items(), 0)

    def test_failure_holds_cursor_then_retry_recovers(self):
        event = self.add_event("price_list_added", details={"file_id": "a"})
        self.add_document("a")
        with mock.patch.object(wire, "_llm_items", return_value=None):
            failed = wire.generate_pending()
        self.assertEqual(failed["items_created"], 0)
        self.assertEqual(failed["cursor_after"], 0)
        self.assertIsNone(failed["stopped_on"])
        self.assertEqual(failed["blocked_on"], "aldea-kalan")
        outcome = db.get_wire_event_outcome(event["id"])
        self.assertEqual(outcome["status"], "blocked")
        self.assertEqual(outcome["reason"], "wire_content_generation_failed")
        result, _ = self.generate()
        self.assertEqual(result["cursor_after"], event["id"])
        self.assertEqual(db.count_wire_items(), 1)

    def test_disabled_generator_is_a_noop(self):
        with mock.patch.object(config, "WIRE_ENABLED", False):
            result = wire.generate_pending()
        self.assertEqual(result["status"], "disabled")

    def test_dry_run_makes_no_writes_and_no_calls(self):
        self.add_event("price_list_added", details={"file_id": "a"})
        result, llm = self.generate(dry_run=True)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(db.count_wire_items(), 0)
        self.assertEqual(db.get_wire_state(wire.CURSOR_KEY, "0"), "0")

    def test_image_only_group_creates_card_without_llm(self):
        self.add_event("images_added", details={
            "file_id": "img1", "fresh_tag": "construction", "name": "IMG_1.jpg",
            "mime_type": "image/jpeg", "is_real_estate": 1})
        self.add_document("img1", name="IMG_1.jpg", doc_type="other",
                          mime="image/jpeg", fresh_tag="construction")
        with mock.patch.object(wire, "_copy_gallery", return_value=[
                    {"url": "https://cdn.example/wire/x1.jpg", "alt": "IMG_1"},
                    {"url": "https://cdn.example/wire/x2.jpg", "alt": "IMG_2"},
                ]), \
                mock.patch.object(wire, "_llm_items") as llm, \
                mock.patch.object(wire, "_image_category", return_value="Construction"):
            result = wire.generate_pending()
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(result["items_created"], 1)
        item = db.list_wire_items(days=1)[0]
        self.assertEqual(item["category"], "Construction")
        self.assertEqual(item["main_image"], "https://cdn.example/wire/x1.jpg")
        self.assertEqual(len(item["gallery"]), 2)

    def test_event_category_mapping(self):
        self.assertEqual(wire._event_category(
            {"event_type": "price_list_changed", "details": {}}), "Price")
        self.assertEqual(wire._event_category(
            {"event_type": "images_added", "details": {"fresh_tag": "construction"}}),
            "Construction")
        self.assertEqual(wire._event_category(
            {"event_type": "images_added", "details": {"fresh_tag": None,
                                                           "is_real_estate": 1}}),
            "General")
        self.assertEqual(wire._event_category(
            {"event_type": "file_added",
             "details": {"doc_type": "availability_map"}}), "Inventory")
        self.assertEqual(wire._event_category(
            {"event_type": "file_added", "details": {"doc_type": "other",
                                                        "name": "LISTA EN PESOS 2025.pdf"}}),
            "Price")

    def test_missing_source_document_holds_cursor_for_retry(self):
        event = self.add_event("price_list_added", details={
            "file_id": "not-ingested", "name": "price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        with mock.patch.object(wire, "_llm_items") as llm:
            result = wire.generate_pending()
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(result["cursor_after"], 0)
        self.assertIsNone(result["stopped_on"])
        self.assertEqual(result["blocked_events"][0]["event_id"], event["id"])
        self.assertEqual(db.get_wire_event_outcome(event["id"])["reason"],
                         "source_document_missing")
        self.assertEqual(result["items_created"], 0)

    def test_explicitly_ineligible_tagged_photo_is_audited_and_later_dev_publishes(self):
        self.add_development("origin-by-wolf", "Origin by Wolf")
        photo_event = self.add_event("images_added", dev_slug="origin-by-wolf", details={
            "file_id": "showroom-photo", "name": "Showroom.jpg",
            "doc_type": "other", "mime_type": "image/jpeg",
            "fresh_tag": "showroom", "is_real_estate": 1,
        })
        self.add_document(
            "showroom-photo", dev_slug="origin-by-wolf", name="Showroom.jpg",
            doc_type="other", mime="image/jpeg", fresh_tag="showroom",
            is_real_estate=0,
        )
        later_event = self.add_event("price_list_added", details={
            "file_id": "price", "name": "Price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        self.add_document("price")

        with mock.patch.object(wire, "_copy_gallery", return_value=[{
                "url": "https://cdn.example/wire/price-photo.webp", "alt": "Price",
        }]) as copy_gallery, \
                mock.patch.object(wire, "_copy_pdf", return_value={
                    "url": "https://cdn.example/wire/price.pdf", "name": "price.pdf"}), \
                mock.patch.object(wire, "_property_url", return_value=None), \
                mock.patch.object(wire, "_llm_items", return_value=[{
                    "category": "Price", "short_title": "Price update",
                    "twitter_copy": "New price list.",
                }]):
            result = wire.generate_pending()

        outcome = db.get_wire_event_outcome(photo_event["id"])
        self.assertEqual(outcome["status"], "excluded")
        self.assertEqual(outcome["reason"], "document_marked_not_real_estate")
        self.assertEqual(outcome["details"]["event_is_real_estate"], 1)
        self.assertEqual(outcome["details"]["document"]["is_real_estate"], 0)
        self.assertEqual(result["cursor_after"], later_event["id"])
        self.assertEqual(result["items_created"], 1)
        self.assertEqual(db.count_wire_items(), 1)
        self.assertTrue(all(call.args[0] != "origin-by-wolf"
                            for call in copy_gallery.call_args_list))

    def test_retryable_missing_event_does_not_block_later_work_and_is_idempotent(self):
        self.add_development("later-dev", "Later Development")
        missing_event = self.add_event("price_list_added", details={
            "file_id": "late-file", "name": "Price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        later_event = self.add_event("price_list_added", dev_slug="later-dev", details={
            "file_id": "later-price", "name": "Price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        self.add_document("later-price", dev_slug="later-dev")

        first, _ = self.generate()
        self.assertEqual(first["items_created"], 1)
        self.assertEqual(first["cursor_after"], missing_event["id"] - 1)
        self.assertEqual(db.get_wire_event_outcome(missing_event["id"])["status"],
                         "blocked")
        self.assertEqual(db.get_wire_event_outcome(later_event["id"])["status"],
                         "processed")

        self.add_document("late-file")
        retried, _ = self.generate()
        self.assertEqual(retried["items_created"], 1)
        self.assertEqual(retried["cursor_after"], later_event["id"])
        self.assertEqual(db.get_wire_event_outcome(missing_event["id"])["status"],
                         "processed")
        self.assertEqual(db.count_wire_items(), 2)

        idle, _ = self.generate()
        self.assertEqual(idle["status"], "idle")
        self.assertEqual(db.count_wire_items(), 2)

    def test_development_local_llm_failure_does_not_stop_later_development(self):
        self.add_development("later-dev", "Later Development")
        failed_event = self.add_event("price_list_added", details={
            "file_id": "first-price", "name": "Price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        self.add_document("first-price")
        later_event = self.add_event("price_list_added", dev_slug="later-dev", details={
            "file_id": "later-price", "name": "Price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        self.add_document("later-price", dev_slug="later-dev")
        generated_items = [{
            "category": "Price", "short_title": "Later price update",
            "twitter_copy": "New price list.",
        }]

        with mock.patch.object(wire, "_llm_items",
                               side_effect=[None, generated_items]), \
                mock.patch.object(wire, "_copy_pdf", return_value={
                    "url": "https://cdn.example/wire/price.pdf", "name": "price.pdf"}), \
                mock.patch.object(wire, "_copy_gallery", return_value=[]), \
                mock.patch.object(wire, "_property_url", return_value=None):
            first = wire.generate_pending()

        self.assertEqual(first["items_created"], 1)
        self.assertEqual(first["cursor_after"], failed_event["id"] - 1)
        self.assertEqual(db.get_wire_event_outcome(failed_event["id"])["status"],
                         "blocked")
        self.assertEqual(db.get_wire_event_outcome(later_event["id"])["status"],
                         "processed")

        recovered, _ = self.generate()
        self.assertEqual(recovered["cursor_after"], later_event["id"])
        self.assertEqual(db.get_wire_event_outcome(failed_event["id"])["status"],
                         "processed")
        self.assertEqual(db.get_wire_event_outcome(failed_event["id"])["last_blocked_reason"],
                         "wire_content_generation_failed")
        self.assertEqual(db.count_wire_items(), 2)

    def test_textless_pdf_still_creates_linked_card_without_llm(self):
        self.add_event("price_list_added", details={
            "file_id": "scan", "name": "Lista en pesos.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        self.add_document("scan", name="Lista en pesos.pdf", local_path="/tmp/scan.pdf")
        with mock.patch.object(wire, "_document_text", return_value=""), \
             mock.patch.object(wire, "_llm_items") as llm, \
             mock.patch.object(wire, "_copy_pdf", return_value={
                 "url": "https://cdn.example/wire/scan.pdf", "name": "scan.pdf"}), \
             mock.patch.object(wire, "_copy_gallery", return_value=[]):
            result = wire.generate_pending()
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(result["items_created"], 1)
        item = db.list_wire_items(days=1)[0]
        self.assertEqual(item["category"], "Price")
        self.assertEqual(item["pdf_url"], "https://cdn.example/wire/scan.pdf")
        self.assertIn("source PDF", item["twitter_summary"])

    def test_repair_creates_missing_construction_photo_card(self):
        event = self.add_event("images_added", details={
            "file_id": "construction-1", "name": "construction_progress.jpg",
            "doc_type": "other", "mime_type": "image/jpeg",
            "fresh_tag": "construction", "is_real_estate": 1,
        })
        self.add_document(
            "construction-1", name="construction_progress.jpg", doc_type="other",
            mime="image/jpeg", fresh_tag="construction",
        )
        gallery = [
            {"url": "https://cdn.example/wire/construction-1.webp", "alt": "Photo 1"},
            {"url": "https://cdn.example/wire/construction-2.webp", "alt": "Photo 2"},
        ]
        with mock.patch.object(wire, "_copy_gallery", return_value=gallery):
            cards = wire.repair_missing_photo_cards()

        self.assertEqual(cards, [{
            "dev_slug": "aldea-kalan", "category": "Construction",
            "source_event_id": event["id"], "gallery_count": 2,
        }])
        item = db.list_wire_items(days=1)[0]
        self.assertEqual(item["category"], "Construction")
        self.assertEqual(len(item["gallery"]), 2)

    def test_photo_repair_does_not_publish_currently_ineligible_event_image(self):
        event = self.add_event("images_added", details={
            "file_id": "excluded-photo", "name": "showroom.jpg",
            "doc_type": "other", "mime_type": "image/jpeg",
            "fresh_tag": "showroom", "is_real_estate": 1,
        })
        self.add_document(
            "excluded-photo", name="showroom.jpg", doc_type="other",
            mime="image/jpeg", fresh_tag="showroom", is_real_estate=0,
        )
        with mock.patch.object(wire, "_copy_gallery") as copy_gallery:
            cards = wire.repair_missing_photo_cards()

        self.assertEqual(cards, [])
        self.assertEqual(db.count_wire_items(), 0)
        self.assertEqual(copy_gallery.call_count, 0)
        outcome = db.get_wire_event_outcome(event["id"])
        self.assertEqual(outcome["status"], "excluded")
        self.assertEqual(outcome["reason"], "document_marked_not_real_estate")

    def test_wire_health_alerts_only_after_unresolved_event_age_threshold(self):
        event = self.add_event("price_list_added", details={
            "file_id": "stuck", "name": "Price list.pdf",
        })
        db.set_wire_state(wire.CURSOR_KEY, "0")
        occurred_at = db.get_conn().execute(
            "SELECT occurred_at FROM change_events WHERE id=?", (event["id"],),
        ).fetchone()["occurred_at"]
        old_at = wire_health._parse_timestamp(occurred_at)
        now = old_at + timedelta(hours=2)
        with mock.patch.object(config, "WIRE_ENABLED", True), \
                mock.patch.object(config, "WIRE_HEALTH_ALERT_AFTER_HOURS", 1), \
                mock.patch.object(config, "WIRE_HEALTH_EMAIL_ENABLED", True), \
                mock.patch.object(wire_health, "_send_alert", return_value=True) as send:
            report = wire_health.check_and_alert(now=now)
            again = wire_health.check_and_alert(now=now + timedelta(minutes=15))

        self.assertEqual(report["status"], "alert")
        self.assertEqual(report["backlog_count"], 1)
        self.assertEqual(report["oldest_pending"]["id"], event["id"])
        self.assertEqual(report["alert_delivery"], "sent")
        self.assertEqual(again["alert_delivery"], "already_sent_for_this_blocker")
        send.assert_called_once()

    def test_wire_health_clears_alert_state_when_backlog_resolves(self):
        event = self.add_event("price_list_added", details={"file_id": "done"})
        db.set_wire_state(wire.CURSOR_KEY, "0")
        db.set_wire_event_outcome(
            event["id"], "aldea-kalan", "processed", reason="not_news",
        )
        db.set_wire_state(config.WIRE_HEALTH_ALERT_SIGNATURE_KEY, "previous-signature")
        with mock.patch.object(config, "WIRE_ENABLED", True):
            report = wire_health.check_and_alert()
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(db.get_wire_state(config.WIRE_HEALTH_ALERT_SIGNATURE_KEY, ""), "")

    def test_only_complete_drive_snapshot_can_exclude_a_missing_source_event(self):
        absent = self.add_event("file_added", details={
            "file_id": "removed-source", "name": "Old price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        present = self.add_event("file_added", details={
            "file_id": "current-source", "name": "Current price list.pdf",
            "doc_type": "price_list", "mime_type": "application/pdf",
        })
        partial = SimpleNamespace(
            status="partial", files=[], folder_id="folder-1",
        )
        self.assertEqual(
            wire.reconcile_missing_sources_from_snapshot("aldea-kalan", partial), [],
        )
        self.assertIsNone(db.get_wire_event_outcome(absent["id"]))

        complete = SimpleNamespace(
            status="complete", files=[{"id": "current-source"}],
            folder_id="folder-1",
        )
        resolved = wire.reconcile_missing_sources_from_snapshot(
            "aldea-kalan", complete, run_id=42,
        )
        self.assertEqual(resolved, [{"event_id": absent["id"], "file_id": "removed-source"}])
        outcome = db.get_wire_event_outcome(absent["id"])
        self.assertEqual(outcome["status"], "excluded")
        self.assertEqual(outcome["reason"], "file_absent_from_complete_drive_snapshot")
        self.assertEqual(outcome["details"]["scanner_run_id"], 42)
        self.assertIsNone(db.get_wire_event_outcome(present["id"]))


class WirePropertyUrlTest(_WireDbTest):
    """Casamigo property URLs resolve from the migrated export snapshot."""

    def setUp(self):
        super().setUp()
        self._reset_caches()
        self._tmpdirs = []

    def tearDown(self):
        self._reset_caches()
        for directory in self._tmpdirs:
            for child in Path(directory).glob("*"):
                child.unlink(missing_ok=True)
            Path(directory).rmdir()
        super().tearDown()

    def _reset_caches(self):
        wire._CASAMIGO_SLUG_CACHE = None
        wire._PROPERTY_URL_CACHE = {}

    def _write_export(self, items):
        directory = Path(tempfile.mkdtemp())
        self._tmpdirs.append(str(directory))
        path = directory / "property.items.json"
        path.write_text(json.dumps(items), encoding="utf-8")
        return path

    def test_known_id_resolves_to_property_url(self):
        export = self._write_export([
            {"id": "item-1", "fieldData": {"slug": "magia-102g"}},
        ])
        db.save_webflow_link(
            "aldea-kalan", "property_listings", "collection", "item-1",
        )
        with mock.patch.object(config, "MCP_CASAMIGO_EXPORT_ITEMS", str(export)):
            url = wire._property_url("aldea-kalan")
        self.assertEqual(url, "https://www.casamigo.net/property/magia-102g")

    def test_unknown_id_resolves_to_none(self):
        export = self._write_export([
            {"id": "item-1", "fieldData": {"slug": "magia-102g"}},
        ])
        db.save_webflow_link(
            "aldea-kalan", "property_listings", "collection", "item-2",
        )
        with mock.patch.object(config, "MCP_CASAMIGO_EXPORT_ITEMS", str(export)):
            url = wire._property_url("aldea-kalan")
        self.assertIsNone(url)

    def test_archived_and_draft_items_are_skipped(self):
        export = self._write_export([
            {"id": "item-1", "fieldData": {"slug": "archived"}, "isArchived": True},
            {"id": "item-2", "fieldData": {"slug": "draft"}, "isDraft": True},
            {"id": "item-3", "fieldData": {"slug": "live"}, "isArchived": False,
             "isDraft": False},
        ])
        db.save_webflow_link(
            "aldea-kalan", "property_listings", "collection", "item-1",
        )
        with mock.patch.object(config, "MCP_CASAMIGO_EXPORT_ITEMS", str(export)):
            archived_url = wire._property_url("aldea-kalan")
        self.assertIsNone(archived_url)
        self._reset_caches()
        db.save_webflow_link(
            "aldea-kalan", "property_listings", "collection", "item-3",
        )
        with mock.patch.object(config, "MCP_CASAMIGO_EXPORT_ITEMS", str(export)):
            live_url = wire._property_url("aldea-kalan")
        self.assertEqual(live_url, "https://www.casamigo.net/property/live")

    def test_missing_file_resolves_to_none(self):
        db.save_webflow_link(
            "aldea-kalan", "property_listings", "collection", "item-1",
        )
        with mock.patch.object(
            config, "MCP_CASAMIGO_EXPORT_ITEMS",
            "/nonexistent/path/property.items.json",
        ):
            url = wire._property_url("aldea-kalan")
        self.assertIsNone(url)


class WireFeedTest(_WireDbTest):
    def _insert(self, title, *, days_ago=0, category="Price", dev="Aldea Kalan"):
        moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
        db.insert_wire_item({
            "source": "test", "source_point_id": title,
            "development_name": dev, "category": category,
            "short_title": title, "twitter_summary": "copy",
            "published_at": moment.isoformat(),
        })

    def test_feed_shape_matches_news_feed(self):
        self._insert("A")
        self._insert("B", category="Promo")
        self._insert("Old", days_ago=60)
        feed = wire.fetch_feed(days=30, limit=50)
        for key in ("count", "development_count", "days", "limit", "has_more",
                    "category_counts", "items"):
            self.assertIn(key, feed)
        self.assertEqual(feed["count"], 2)
        self.assertEqual(feed["development_count"], 1)
        self.assertEqual(feed["category_counts"], {"Price": 1, "Promo": 1})
        item = feed["items"][0]
        for key in ("short_title", "development_name", "city", "category",
                    "twitter_summary", "html_body", "main_image", "image_alt",
                    "gallery", "pdf_url", "property_url", "slug", "timestamp"):
            self.assertIn(key, item)

    def test_feed_has_more_and_category_filter(self):
        for index in range(5):
            self._insert(f"P{index}")
        self._insert("Promo", category="Promo")
        feed = wire.fetch_feed(days=30, limit=3)
        self.assertTrue(feed["has_more"])
        self.assertEqual(feed["count"], 3)
        only_promo = wire.fetch_feed(days=30, limit=50, category="promo")
        self.assertEqual(only_promo["count"], 1)
        self.assertEqual(only_promo["items"][0]["category"], "Promo")


if __name__ == "__main__":
    unittest.main()
