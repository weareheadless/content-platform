# -*- coding: utf-8 -*-
"""Tests for the MCP-native Pulse wire (generation + feed shape)."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from mcp_server import config, db, wire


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

    def add_event(self, event_type, *, details=None, summary="x"):
        return db.record_change_event(
            event_type, "info", "scanner", summary,
            dev_slug="aldea-kalan", details=details or {},
        )

    def add_document(self, file_id, *, name="Price list.pdf", doc_type="price_list",
                     mime="application/pdf", local_path="/tmp/source.pdf",
                     fresh_tag=None, is_real_estate=1):
        db.upsert_document({
            "dev_slug": "aldea-kalan", "drive_file_id": file_id,
            "drive_name": name, "doc_type": doc_type, "mime_type": mime,
            "local_path": local_path, "fresh_tag": fresh_tag,
            "is_real_estate": is_real_estate,
        })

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
        self.assertEqual(failed["stopped_on"], "aldea-kalan")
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
        self.assertEqual(result["stopped_on"], "aldea-kalan")
        self.assertEqual(result["items_created"], 0)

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
