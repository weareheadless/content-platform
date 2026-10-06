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

    def generate(self, **kwargs):
        with mock.patch.object(wire, "_llm_items", return_value=[
            {"category": "Price", "short_title": "Aldea Kalan Price Update",
             "twitter_copy": "New price list."},
        ]) as llm, mock.patch.object(wire, "_first_image", return_value=None), \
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
        self.assertEqual(item["property_url"],
                         "https://www.casamigo.net/property/aldea-kalan")

    def test_rerun_after_cursor_is_idle(self):
        self.add_event("price_list_added", details={"file_id": "a"})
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
            "file_id": "img1", "fresh_tag": "construction", "name": "IMG_1.jpg"})
        with mock.patch.object(wire, "_document_text", return_value=""), \
                mock.patch.object(wire, "_llm_items") as llm, \
                mock.patch.object(wire, "_first_image", return_value={
                    "url": "https://cdn.example/wire/x.jpg", "alt": "IMG_1"}):
            result = wire.generate_pending()
        self.assertEqual(llm.call_count, 0)
        self.assertEqual(result["items_created"], 1)
        item = db.list_wire_items(days=1)[0]
        self.assertEqual(item["category"], "Construction")
        self.assertEqual(item["main_image"], "https://cdn.example/wire/x.jpg")

    def test_event_category_mapping(self):
        self.assertEqual(wire._event_category(
            {"event_type": "price_list_changed", "details": {}}), "Price")
        self.assertEqual(wire._event_category(
            {"event_type": "images_added", "details": {"fresh_tag": "construction"}}),
            "Construction")
        self.assertIsNone(wire._event_category(
            {"event_type": "images_added", "details": {"fresh_tag": None}}))
        self.assertEqual(wire._event_category(
            {"event_type": "file_added",
             "details": {"doc_type": "availability_map"}}), "Inventory")
        self.assertIsNone(wire._event_category(
            {"event_type": "file_added", "details": {"doc_type": "other"}}))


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
