# -*- coding: utf-8 -*-
"""Tests for the unified sync core (mcp_server.sync).

Covers:
  - needs_delivery: populated vs empty raw delivery.
  - _apply_delivery: sets raw + derived date/status via parse_delivery;
    never clobbers a parseable existing value.
  - Marker logic: an empty LLM result on a doc WITH price+size is a retryable
    failure (NOT marked NO_PRICE_SIZE); a doc WITHOUT data IS marked.
  - _do_price_data: reserves each version once, historises only on change.
  - _do_llm_extraction: preserves the price path's price_range/currency.
  - sync_development: fills delivery from a full-doc result end-to-end.
"""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from mcp_server import config, db, document_reads, extract_info, price_sqm, sync


def _make_temp_db():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    path = Path(tmp.name)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    conn.close()
    return path


class _WithTempDb(unittest.TestCase):
    def setUp(self):
        self._path = _make_temp_db()
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        db.init_db()
        self._delay = mock.patch.object(sync, "DELAY", 0)
        self._delay.start()

    def tearDown(self):
        self._delay.stop()
        self._patcher.stop()
        self._conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self._path) + suffix).unlink(missing_ok=True)

    def _insert_dev(self, slug="test-dev", delivery=None, *, folder_id=None):
        self._conn.execute(
            """INSERT INTO developments
               (slug, name, location, delivery, drive_folder_id, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, "Test Dev", "Tulum", delivery, folder_id,
             "2026-08-01T00:00:00+00:00", "2026-08-01T00:00:00+00:00"),
        )
        self._conn.commit()

    def _insert_doc(self, slug, fid, doc_type, text_path=None, mime_type=None):
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5,
                                      text_path, mime_type, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (slug, fid, doc_type, "abc", text_path, mime_type,
             "2026-08-01T00:00:00+00:00"),
        )
        self._conn.commit()


class NeedsDeliveryTest(unittest.TestCase):
    def test_empty_raw_needs_delivery(self):
        self.assertTrue(sync.needs_delivery({"delivery": ""}))
        self.assertTrue(sync.needs_delivery({"delivery": None}))
        self.assertTrue(sync.needs_delivery({}))

    def test_parseable_raw_does_not_need_delivery(self):
        self.assertFalse(sync.needs_delivery({"delivery": "may-2026"}))
        self.assertFalse(sync.needs_delivery({"delivery": "Inmediata"}))
        self.assertFalse(sync.needs_delivery({"delivery": "2027-06-01"}))


class ListingTypeSyncTest(_WithTempDb):
    def test_listing_type_refresh_preserves_vision_only_payload(self):
        slug = "test-dev"
        self._insert_dev(slug)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text("Apartamento en venta.", encoding="utf-8")
            self._insert_doc(slug, "vision", "brochure", text_path=str(path))
            doc = db.get_document_by_drive_id(slug, "vision")
            data = {
                "description": "A rendered pool scene.",
                "amenities": ["pool"],
                "listing_type_basis": "unverified_vision_only",
            }
            extract_info.store_extraction(slug, "vision", "brochure", data, "vision-model",
                                          source=doc)
            self.assertFalse(sync.needs_listing_type({"slug": slug}, [doc]))
            with mock.patch.object(extract_info, "_listing_type_facts") as facts:
                self.assertEqual(sync._do_listing_type_extraction({"slug": slug}, doc), data)
            facts.assert_not_called()
            self.assertEqual(document_reads.matching_extraction(doc)["data"], data)

    def test_source_classification_fills_generic_canonical_type(self):
        slug = "test-dev"
        self._insert_dev(slug)
        text = (
            "Departamento en Venta en Condominio Example. "
            "Unidad lista para uso habitacional. "
            "This is a bright two-bedroom apartment with assigned parking."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text(text, encoding="utf-8")
            self._insert_doc(slug, "brochure", "brochure", text_path=str(path))
            model_result = {
                "price_range": None, "currency": "unknown", "unit_types": None,
                "amenities": [], "description": "A source-backed unit description.",
                "delivery": "Inmediata", "financing_plan": None, "confidence": 0.9,
            }
            with mock.patch.object(
                extract_info, "_call_llm_json", return_value=model_result,
            ), mock.patch.object(
                sync.image_caption, "caption_development_images", return_value=0,
            ):
                stats = sync.sync_development(db.get_development(slug))

        self.assertEqual(stats["listing_type"], 1)
        self.assertEqual(db.get_development(slug)["status"], "Resale")
        extraction = extract_info.get_extraction(slug, "brochure")
        self.assertEqual(extraction["data"]["listing_type"], "Resale")
        self.assertTrue(extraction["data"]["listing_type_checked"])

    def test_source_classification_does_not_overwrite_specific_canonical_type(self):
        self._insert_dev()
        db.update_development_fields("test-dev", {"status": "Resale"})

        changed = sync._apply_listing_type(
            db.get_development("test-dev"), "Presale",
            [{"source_quote": "Preventa"}],
        )

        self.assertFalse(changed)
        self.assertEqual(db.get_development("test-dev")["status"], "Resale")
        events = db.list_change_events(dev_slug="test-dev", limit=10)
        self.assertIn("listing_type_source_conflict", {
            event.get("event_type") for event in events
        })

    def test_listing_type_backfill_does_not_call_full_llm_extractor(self):
        slug = "test-dev"
        self._insert_dev(slug, delivery="Inmediata")
        db.update_development_fields(slug, {"status": "Resale"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text(
                "Departamento en Venta en Condominio Example. "
                "Unidad lista para uso habitacional. Bright two-bedroom apartment.",
                encoding="utf-8",
            )
            self._insert_doc(slug, "brochure", "brochure", text_path=str(path))
            extract_info.store_extraction(
                slug, "brochure", "brochure",
                {"amenities": ["pool"], "description": "A sufficiently long source description.",
                 "financing_plan": "20% down, balance on delivery", "delivery": "Inmediata"},
                "test",
            )
            with mock.patch.object(sync, "_do_llm_extraction") as full, mock.patch.object(
                sync.image_caption, "caption_development_images", return_value=0,
            ):
                stats = sync.sync_development(db.get_development(slug))

        full.assert_not_called()
        self.assertEqual(stats["listing_type"], 1)
        self.assertEqual(
            extract_info.get_extraction(slug, "brochure")["data"]["listing_type"],
            "Resale",
        )
        self.assertTrue(
            extract_info.get_extraction(slug, "brochure")["data"]["listing_type_checked"],
        )

    def test_unknown_listing_type_is_only_rechecked_until_source_was_read(self):
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text("Apartment for sale; type not stated.", encoding="utf-8")
            self._insert_doc("test-dev", "brochure", "brochure", text_path=str(path))
            dev = db.get_development("test-dev")
            docs = db.get_documents("test-dev")

            self.assertTrue(sync.needs_listing_type(dev, docs))
            extract_info.store_extraction(
                "test-dev", "brochure", "brochure",
                {"listing_type": None, "listing_type_checked": True,
                 "listing_type_source_fingerprint": "abc"}, "test",
            )
            self.assertFalse(sync.needs_listing_type(dev, docs))

    def test_specific_canonical_type_does_not_skip_first_source_extraction(self):
        self._insert_dev()
        db.update_development_fields("test-dev", {"status": "Resale"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "brochure.txt"
            path.write_text(
                "Departamento en Venta en Condominio Example. "
                "Unidad lista para uso habitacional.", encoding="utf-8",
            )
            self._insert_doc("test-dev", "brochure", "brochure", text_path=str(path))
            dev = db.get_development("test-dev")
            docs = db.get_documents("test-dev")

            self.assertTrue(sync.needs_listing_type(dev, docs))
            extract_info.store_extraction(
                "test-dev", "brochure", "brochure",
                {"listing_type": "Resale", "listing_type_checked": True,
                 "listing_type_source_fingerprint": "abc"}, "test",
            )
            self.assertFalse(sync.needs_listing_type(dev, docs))


class StoreExtractionClassificationTest(_WithTempDb):
    def test_payment_only_price_list_is_persisted_as_financing_plan(self):
        slug = "test-dev"
        self._insert_dev(slug)
        with tempfile.TemporaryDirectory() as tmp:
            text_path = Path(tmp) / "discounts.txt"
            text_path.write_text(
                "ESQUEMA DE PAGOS\n30% enganche\n70% contra entrega",
                encoding="utf-8",
            )
            self._insert_doc(slug, "payment", "price_list", text_path=str(text_path))
            extract_info.store_extraction(
                slug,
                "payment",
                "price_list",
                {"price_range": None, "financing_plan": "30/70"},
                "test",
            )

        self.assertEqual(
            db.get_document_by_drive_id(slug, "payment")["doc_type"],
            "financing_plan",
        )
        self.assertEqual(
            extract_info.get_extraction(slug, "payment")["doc_type"],
            "financing_plan",
        )


class ScannerChangedOnlyTest(_WithTempDb):
    def test_scanner_followup_never_buys_missing_fields(self):
        self._insert_dev("test-dev", delivery=None)
        for kind in ("brochure", "technical_specs", "price_list", "financing_plan"):
            self._insert_doc("test-dev", kind, kind)
        dev = db.get_development("test-dev")
        with mock.patch.object(sync, "_do_llm_extraction") as read, \
                mock.patch.object(sync, "_do_price_data") as price, \
                mock.patch.object(sync, "DELAY", 0):
            for _ in range(2):
                sync.sync_development(dev, changed_only=True)
        read.assert_not_called()
        price.assert_not_called()

    def test_scanner_sync_skips_price_gap_reread_and_legacy_captions(self):
        slug = "test-dev"
        self._insert_dev(slug, delivery="May 2026")
        self._insert_doc(slug, "old-list", "price_list")
        dev = db.get_development(slug)
        with mock.patch.object(sync, "_do_price_data") as price, \
                mock.patch.object(sync.image_caption, "caption_development_images") as caption:
            sync.sync_development(dev, changed_only=True)
        price.assert_not_called()
        caption.assert_not_called()


class ApplyDeliveryTest(_WithTempDb):
    def _source(self, relevance=None):
        self._conn.execute(
            "UPDATE developments SET drive_folder_id='folder-1' WHERE slug='test-dev'")
        self._conn.commit()
        self._insert_doc("test-dev", "source-1", "brochure")
        if relevance is not None:
            self._conn.execute(
                "UPDATE documents SET relevance=? WHERE dev_slug=? AND drive_file_id=?",
                (relevance, "test-dev", "source-1"),
            )
            self._conn.commit()
        return db.get_document_by_drive_id("test-dev", "source-1")

    def _other_connection(self):
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        return conn

    def _snapshot(self):
        mapping = sync.delivery_mapping_snapshot(db.get_development("test-dev"))
        self.assertIsNotNone(mapping)
        return mapping

    def test_real_replay_receipt_shape_and_delivery_application(self):
        self._insert_dev(delivery=None)
        source = self._source()
        snapshot = self._snapshot()
        self.assertTrue(document_reads.reserve(source))
        self.assertTrue(document_reads.save_pending(source, {"delivery": "may-2026"}))
        before_replay = [tuple(row) for row in self._conn.execute(
            "SELECT content_key,dev_slug,drive_file_id,requested_at,applied FROM document_read_requests")]
        replay = sync._replay_document(db.get_development("test-dev"), source)
        self.assertEqual(replay, {"delivery": "may-2026"})
        self.assertEqual(set(replay), {"delivery"})
        after_replay = [tuple(row) for row in self._conn.execute(
            "SELECT content_key,dev_slug,drive_file_id,requested_at,applied FROM document_read_requests")]
        self.assertEqual(after_replay[0][:4], before_replay[0][:4])
        self.assertEqual(after_replay[0][4], 1)
        self.assertTrue(sync._apply_delivery(db.get_development("test-dev"), replay, source, snapshot))
        row = db.get_development("test-dev")
        self.assertEqual(row["delivery"], "may-2026")
        self.assertEqual(row["delivery_date"], "2026-05-01")
        self.assertEqual(row["delivery_status"], "ready")
        self.assertEqual([tuple(r) for r in self._conn.execute(
            "SELECT content_key,dev_slug,drive_file_id,requested_at,applied FROM document_read_requests")],
            after_replay)

    def test_sync_consumes_saved_delivery_without_a_provider(self):
        self._insert_dev(delivery=None)
        source = self._source()
        raw = f"dic-{datetime.now(timezone.utc).year + 2}"
        self.assertTrue(document_reads.reserve(source))
        self.assertTrue(document_reads.save_pending(source, {"delivery": raw}))
        with mock.patch.object(sync, "read_new_document", side_effect=AssertionError("new read")), \
             mock.patch.object(sync.image_caption, "caption_development_images"):
            first = sync.sync_development(db.get_development("test-dev"), changed_only=True)
            second = sync.sync_development(db.get_development("test-dev"), changed_only=True)
        self.assertEqual((first["delivery"], second["delivery"]), (1, 0))
        row = db.get_development("test-dev")
        self.assertEqual(row["delivery"], raw)
        self.assertEqual(row["delivery_status"], "under_construction")
        self.assertEqual(self._conn.execute(
            "SELECT count(*) FROM document_read_requests").fetchone()[0], 1)

    def test_fresh_operator_delivery_wins_race_after_read(self):
        self._insert_dev(delivery=None)
        source = self._source()
        stale_dev = db.get_development("test-dev")
        snapshot = self._snapshot()
        other = self._other_connection()
        try:
            other.execute("UPDATE developments SET delivery='jun-2028' WHERE slug='test-dev'")
            other.commit()
        finally:
            other.close()
        self.assertFalse(sync._apply_delivery(stale_dev, {"delivery": "may-2029"}, source, snapshot))
        self.assertEqual(db.get_development("test-dev")["delivery"], "jun-2028")

    def test_source_version_role_mapping_and_verdict_changes_block_delivery(self):
        for change in ("version", "role", "mapping", "developer", "mismatch", "review"):
            with self.subTest(change=change):
                self._insert_dev(delivery=None)
                source = self._source()
                stale_dev = db.get_development("test-dev")
                snapshot = self._snapshot()
                other = self._other_connection()
                try:
                    if change == "version":
                        other.execute("UPDATE documents SET md5='new-hash' WHERE dev_slug=? AND drive_file_id=?",
                                      ("test-dev", "source-1"))
                    elif change == "role":
                        other.execute("UPDATE documents SET doc_type='floor_plan' WHERE dev_slug=? AND drive_file_id=?",
                                      ("test-dev", "source-1"))
                    elif change == "mapping":
                        other.execute("""INSERT INTO development_drive_mappings
                            (dev_slug,folder_id,folder_url,mapping_state,folder_kind,source,
                             revision,is_current,created_at,updated_at)
                            VALUES (?,?,?,?,?,?,1,1,?,?)""",
                            ("test-dev", "folder-1", "https://drive.google.com/folder-1",
                             "verified", "development", "test", db._now(), db._now()))
                    else:
                        other.execute("UPDATE documents SET relevance=? WHERE dev_slug=? AND drive_file_id=?",
                                      (change, "test-dev", "source-1"))
                    other.commit()
                finally:
                    other.close()
                try:
                    self.assertFalse(sync._apply_delivery(
                        stale_dev, {"delivery": "may-2029"}, source, snapshot))
                    self.assertIsNone(db.get_development("test-dev")["delivery"])
                finally:
                    self._conn.execute("DELETE FROM documents WHERE dev_slug='test-dev'")
                    self._conn.execute("DELETE FROM development_drive_mappings WHERE dev_slug='test-dev'")
                    self._conn.execute("DELETE FROM developments WHERE slug='test-dev'")
                    self._conn.commit()

    def test_same_folder_scan_revision_change_blocks_delivery(self):
        self._insert_dev(delivery=None)
        source = self._source()
        self._conn.execute("INSERT INTO drive_scan_state (dev_slug,mapping_revision,updated_at) VALUES (?,?,?)",
                           ("test-dev", 0, db._now()))
        self._conn.commit()
        snapshot = self._snapshot()
        other = self._other_connection()
        try:
            other.execute("UPDATE drive_scan_state SET mapping_revision=2 WHERE dev_slug='test-dev'")
            other.commit()
        finally:
            other.close()
        self.assertFalse(sync._apply_delivery(db.get_development("test-dev"),
                                              {"delivery": "may-2029"}, source, snapshot))

    def test_existing_values_are_never_overwritten(self):
        self._insert_dev(delivery="someday!!")
        source = self._source()
        self.assertFalse(sync._apply_delivery(db.get_development("test-dev"),
                                              {"delivery": "may-2026"}, source, self._snapshot()))
        self.assertEqual(db.get_development("test-dev")["delivery"], "someday!!")

    def test_missing_source_delivery_or_verified_evidence_is_noop(self):
        self._insert_dev(delivery=None)
        source = self._source()
        self.assertFalse(sync._apply_delivery(db.get_development("test-dev"),
                                              {"delivery": "may-2026"}, {}, self._snapshot()))
        self.assertFalse(sync._apply_delivery(db.get_development("test-dev"),
                                              {"delivery": None}, source, self._snapshot()))
        self.assertFalse(sync._apply_delivery(
            db.get_development("test-dev"),
            {"delivery": "may-2026", "listing_type_basis": "unverified_vision_only"},
            source, self._snapshot()))
        self.assertIsNone(db.get_development("test-dev")["delivery"])


class MarkerLogicTest(_WithTempDb):
    """The NO_PRICE_SIZE marker must only be set when the source genuinely
    lacks price/size data — a transient LLM failure on a data-bearing doc is
    a retryable failure, not no-data."""

    def _do_price_data(self, slug, fid, text, result=None):
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text(text, encoding="utf-8")
            self._insert_doc(slug, fid, "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, fid)
            dev = db.get_development(slug)
            payload = result or {"price_range": None, "currency": "MXN",
                                 "price_per_sqm": {}, "notes": "empty"}
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                   return_value=payload):
                sync._do_price_data(dev, doc)
        return db.get_price_sqm(slug, fid)

    def test_doc_with_data_is_not_marked(self):
        self._insert_dev()
        row = self._do_price_data(
            "test-dev", "fid1",
            "PRICE LIST\nD1 68 m2 $2,000,000 MXN\nD2 90 m2 $3,000,000 MXN",
        )
        self.assertIsNotNone(row)
        self.assertNotIn(price_sqm.NO_PRICE_SIZE_MARKER, (row["notes"] or ""))
        # Still considered missing -> re-attempted next run.
        doc = db.get_document_by_drive_id("test-dev", "fid1")
        self.assertTrue(sync.needs_price_sqm("test-dev", doc))

    def test_scanner_read_is_stamped_with_the_current_reader(self):
        self._insert_dev()
        row = self._do_price_data(
            "test-dev", "fid-stamp", "PRICE LIST\nD1 68 m2 $2,000,000 MXN",
            result={"currency": "MXN", "price_per_sqm": {}, "input": "text",
                    "units": [["D1", "1_bed", 2000000, 68.0, "disponible"]]},
        )
        envelope = json.loads(row["type_ranges_json"])
        self.assertEqual(envelope["reader"], f"text@{price_sqm.PRICE_READER_VERSION}")

    def test_doc_without_data_is_marked(self):
        self._insert_dev()
        row = self._do_price_data(
            "test-dev", "fid1",
            "payment plan 60% during construction, 30% on delivery",
        )
        self.assertIsNotNone(row)
        self.assertIn(price_sqm.NO_PRICE_SIZE_MARKER, (row["notes"] or ""))
        # Marked -> skipped on later runs (cost control).
        doc = db.get_document_by_drive_id("test-dev", "fid1")
        self.assertFalse(sync.needs_price_sqm("test-dev", doc))

    def test_truncated_read_is_unread_not_no_price(self):
        """An answer that ran out of budget is not "this sheet has no price"."""
        self._insert_dev()
        payload = {"price_range": None, "currency": None, "price_per_sqm": {},
                   "units": [],
                   "notes": f"{price_sqm.UNITS_TRUNCATED_MARKER}: truncated"}
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text(
                "PRICE LIST\nD1 68 m2 $2,000,000 MXN\nD2 90 m2 $3,000,000 MXN",
                encoding="utf-8")
            self._insert_doc("test-dev", "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id("test-dev", "fid1")
            dev = db.get_development("test-dev")
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                   return_value=payload):
                result = sync._do_price_data(dev, doc)

        self.assertIsNone(result)
        self.assertIsNone(db.get_price_sqm("test-dev", "fid1"))
        # A visible gap cannot trigger another purchase.
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback") as read:
            sync._do_price_data(dev, doc)
            read.assert_not_called()
        self.assertTrue(sync.needs_price_sqm("test-dev", doc))
        self.assertTrue(sync.needs_price_range("test-dev", doc))

    def test_truncated_read_does_not_clear_an_existing_value(self):
        self._insert_dev()
        db.upsert_price_sqm("test-dev", "fid1", "MXN", {"studio": 73500})
        payload = {"price_range": None, "currency": "MXN", "price_per_sqm": {},
                   "units": [],
                   "notes": f"{price_sqm.UNITS_TRUNCATED_MARKER}: truncated"}
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text(
                "PRICE LIST\nD1 68 m2 $2,000,000 MXN\nD2 90 m2 $3,000,000 MXN",
                encoding="utf-8")
            self._insert_doc("test-dev", "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id("test-dev", "fid1")
            dev = db.get_development("test-dev")
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                   return_value=payload):
                result = sync._do_price_data(dev, doc, force_id="job:1")

        self.assertIsNone(result)
        self.assertEqual(db.get_price_sqm("test-dev", "fid1")["studio"], 73500)


class DoPriceDataTest(_WithTempDb):
    def test_fills_only_missing_fields(self):
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("$2,000,000 MXN\n68 m2", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            # Both fields already present -> nothing to do, no LLM call.
            extract_info.store_extraction(
                slug, "fid1", "price_list",
                {"price_range": "2,000,000 MXN", "currency": "MXN"}, "test")
            db.upsert_price_sqm(
                slug, "fid1", "MXN", {"studio": 73500},
                source_md5=doc["md5"], size_m2_min=68, size_m2_max=68,
            )
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback") as m:
                result = sync._do_price_data(dev, doc)
            self.assertIsNone(result)
            m.assert_not_called()

    def test_missing_sqm_does_not_repurchase_existing_range(self):
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("$2,000,000 MXN\n68 m2", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            extract_info.store_extraction(
                slug, "fid1", "price_list",
                {"price_range": "2,000,000 MXN", "currency": "MXN"}, "test")
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback") as read:
                sync._do_price_data(dev, doc)
            read.assert_not_called()
        # Existing range preserved (needs_range was False).
        ext = extract_info.get_extraction(slug, "fid1")
        self.assertEqual(ext["data"]["price_range"], "2,000,000 MXN")
        self.assertIsNone(db.get_price_sqm(slug, "fid1"))

    def test_weak_legacy_vision_estimate_is_held(self):
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("$2,000,000 MXN\n68 m2", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            db.upsert_price_sqm(slug, "fid1", "MXN", {"studio": 73500},
                                notes="vision estimate")
            self.assertTrue(sync.needs_price_sqm(slug, doc))
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback") as read:
                sync._do_price_data(dev, doc)
            read.assert_not_called()
        row = db.get_price_sqm(slug, "fid1")
        self.assertEqual(row["studio"], 73500)
        self.assertEqual(db.get_price_sqm_history(dev_slug=slug), [])

    def test_history_captured_only_on_change(self):
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("$2,000,000 MXN\n68 m2", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)

            def payload(value):
                return {"price_range": None, "currency": "MXN",
                        "price_per_sqm": {"studio": value}, "notes": "computed"}

            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                   return_value=payload(73500)):
                sync._do_price_data(dev, doc)  # first fill -> baseline
            self.assertEqual(len(db.get_price_sqm_history(dev_slug=slug)), 1)

            # Unchanged re-run (forced) -> NO new snapshot.
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                   return_value=payload(73500)):
                sync._do_price_data(dev, doc, force_id="job:1")
            self.assertEqual(len(db.get_price_sqm_history(dev_slug=slug)), 1)

            # Changed value -> new snapshot.
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                   return_value=payload(90000)):
                sync._do_price_data(dev, doc, force_id="job:2")
            self.assertEqual(len(db.get_price_sqm_history(dev_slug=slug)), 2)
            self.assertEqual(
                db.get_price_sqm_history(dev_slug=slug, unit_type="studio")[0]["value"],
                90000)


class DoLlmExtractionTest(_WithTempDb):
    def _read_forced(self, dev, doc):
        from mcp_server import document_reads
        self.assertTrue(document_reads.reserve(doc, force_id="test"))
        return sync._do_llm_extraction(dev, doc, force_id="test")

    def test_preserves_price_path_price_range_and_currency(self):
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "brochure.txt"
            tp.write_text("A brochure with lots of text about amenities.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "brochure", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            extract_info.store_extraction(
                slug, "fid1", "brochure",
                {"price_range": "2,000,000 MXN", "currency": "MXN"}, "test")
            with mock.patch.object(
                extract_info, "extract_document_info",
                return_value={"price_range": "9,999,999 USD", "currency": "USD",
                              "amenities": ["pool"], "description": "A nice place",
                              "delivery": "may-2026"},
            ):
                self._read_forced(dev, doc)
        ext = extract_info.get_extraction(slug, "fid1")
        # The full-doc pass must NOT clobber the price path's values.
        self.assertEqual(ext["data"]["price_range"], "2,000,000 MXN")
        self.assertEqual(ext["data"]["currency"], "MXN")
        self.assertEqual(ext["data"]["amenities"], ["pool"])

    def test_preserves_no_price_range_marker(self):
        """The full-doc pass must NOT wipe the no_price_range marker — without
        it the doc would be re-attempted on every run."""
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("garbled unreadable text", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            # Price path already decided: no extractable range.
            extract_info.store_extraction(
                slug, "fid1", "price_list",
                {"price_range": None, "currency": "unknown",
                 "no_price_range": True}, "test")
            with mock.patch.object(
                extract_info, "extract_document_info",
                return_value={"price_range": None, "currency": "unknown",
                              "amenities": [], "description": "garbled",
                              "delivery": None},
            ):
                self._read_forced(dev, doc)
        ext = extract_info.get_extraction(slug, "fid1")
        self.assertTrue(ext["data"].get("no_price_range"))

    def test_full_doc_fallback_range_not_forced_to_marker(self):
        """If the full-doc pass finds a range via its fallbacks, keep it and
        don't force the no_price_range marker."""
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("$2,000,000 MXN\n68 m2", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            extract_info.store_extraction(
                slug, "fid1", "price_list",
                {"price_range": None, "currency": "unknown",
                 "no_price_range": True}, "test")
            with mock.patch.object(
                extract_info, "extract_document_info",
                return_value={"price_range": "2,000,000 MXN", "currency": "MXN",
                              "amenities": [], "description": "garbled",
                              "delivery": None},
            ):
                self._read_forced(dev, doc)
        ext = extract_info.get_extraction(slug, "fid1")
        self.assertEqual(ext["data"]["price_range"], "2,000,000 MXN")
        self.assertFalse(ext["data"].get("no_price_range"))

    def test_preserves_vision_tried_flag(self):
        """The full-doc pass must NOT wipe vision_tried, or scanned PDFs get
        re-sent to the vision model on every run (unbounded vision spend)."""
        slug = "test-dev"
        self._insert_dev()
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "price_list.txt"
            tp.write_text("Some text about the price list.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "price_list", text_path=str(tp))
            doc = db.get_document_by_drive_id(slug, "fid1")
            dev = db.get_development(slug)
            extract_info.store_extraction(
                slug, "fid1", "price_list",
                {"price_range": None, "currency": "unknown",
                 "no_price_range": True, "vision_tried": True}, "test")
            with mock.patch.object(
                extract_info, "extract_document_info",
                return_value={"price_range": None, "currency": "unknown",
                              "amenities": ["pool"], "description": "A description",
                              "delivery": None},
            ):
                self._read_forced(dev, doc)
        ext = extract_info.get_extraction(slug, "fid1")
        self.assertTrue(ext["data"].get("vision_tried"))
        self.assertTrue(ext["data"].get("no_price_range"))


class SyncDevelopmentTest(_WithTempDb):
    def test_dry_run_honors_image_caption_limit(self):
        self._insert_dev()
        for fid in ("photo-1", "photo-2"):
            self._insert_doc("test-dev", fid, "other", mime_type="image/jpeg")
        dev = db.get_development("test-dev")

        with mock.patch.object(config, "IMAGE_CAPTION_MAX", 5):
            unlimited = sync.sync_development(dev, dry_run=True)
            zero = sync.sync_development(dev, dry_run=True, image_caption_limit=0)
            one = sync.sync_development(dev, dry_run=True, image_caption_limit=1)

        self.assertEqual(unlimited["captions"], 2)
        self.assertEqual(zero["captions"], 0)
        self.assertEqual(one["captions"], 1)
        self.assertEqual(db.get_documents("test-dev")[0]["caption"], None)

    def test_availability_map_is_processed_by_forced_extraction(self):
        slug = "test-dev"
        self._insert_dev(delivery=None)
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "availability.txt"
            tp.write_text("Availability with unit sizes and USD prices.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "availability_map", text_path=str(tp))
            dev = db.get_development(slug)
            with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback", return_value={}) as price, \
                 mock.patch.object(
                     sync, "_do_llm_extraction",
                     return_value={"amenities": [], "description": "", "delivery": None},
                 ) as full, \
                 mock.patch.object(sync.image_caption, "caption_development_images", return_value=0):
                for _ in range(2):
                    sync.sync_development(dev, force_price=True, force_full=True, force_id="job:1")
        price.assert_called_once()
        full.assert_not_called()

    def test_technical_specs_are_processed_by_forced_full_extraction(self):
        slug = "test-dev"
        self._insert_dev(delivery=None)
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "technical-specs.txt"
            tp.write_text("Architectural plan with pool and gym.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "technical_specs", text_path=str(tp))
            dev = db.get_development(slug)
            with mock.patch.object(
                sync, "_do_llm_extraction",
                return_value={"amenities": ["pool"], "description": "", "delivery": None},
            ) as full, mock.patch.object(
                sync.image_caption, "caption_development_images", return_value=0,
            ):
                sync.sync_development(dev, force_full=True)

        full.assert_called_once()

    def test_fills_delivery_from_full_doc_result(self):
        slug = "test-dev"
        self._insert_dev(folder_id="folder-1")
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "brochure.txt"
            tp.write_text("A brochure stating entrega may-2026.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "brochure", text_path=str(tp))
            dev = db.get_development(slug)
            result = {"price_range": None, "currency": "unknown",
                      "amenities": ["pool"], "description": "A nice development",
                      "delivery": "may-2026"}
            with mock.patch.object(sync, "_do_llm_extraction", return_value=result), \
                 mock.patch.object(sync.image_caption, "caption_development_images",
                                   return_value=0):
                stats = sync.sync_development(dev)
        self.assertEqual(stats["delivery"], 1)
        row = db.get_development(slug)
        self.assertEqual(row["delivery"], "may-2026")
        self.assertEqual(row["delivery_date"], "2026-05-01")
        self.assertEqual(row["delivery_status"], "ready")

    def test_dry_run_counts_without_writing(self):
        slug = "test-dev"
        self._insert_dev(folder_id="folder-1")
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "brochure.txt"
            tp.write_text("A brochure with lots of text.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "brochure", text_path=str(tp))
            dev = db.get_development(slug)
            stats = sync.sync_development(dev, dry_run=True)
        self.assertEqual(stats["delivery"], 1)
        self.assertEqual(stats["amenities"], 1)
        self.assertEqual(stats["description"], 1)
        # Nothing written in dry-run.
        self.assertIsNone(db.get_development(slug)["delivery"])
        self.assertIsNone(extract_info.get_extraction(slug, "fid1"))

    def test_no_delivery_needed_skips_full_doc(self):
        # When delivery, amenities, description AND financing_plan are all
        # present, and the sale type is already canonical, the full-doc
        # extraction is skipped entirely.
        slug = "test-dev"
        self._insert_dev(delivery="may-2026")
        db.update_development_fields(slug, {"status": "Resale"})
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "brochure.txt"
            tp.write_text("A brochure with lots of text.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "brochure", text_path=str(tp))
            dev = db.get_development(slug)
            extract_info.store_extraction(
                slug, "fid1", "brochure",
                {"amenities": ["pool"], "description": "A long enough description",
                 "financing_plan": "20% down, 36 monthly payments",
                 "listing_type_checked": True,
                 "listing_type_source_fingerprint": "abc"},
                "test")
            with mock.patch.object(sync, "_do_llm_extraction") as m, \
                 mock.patch.object(sync.image_caption, "caption_development_images",
                                   return_value=0):
                stats = sync.sync_development(dev)
        self.assertEqual(stats["delivery"], 0)
        m.assert_not_called()

    def test_missing_financing_does_not_buy_another_read(self):
        slug = "test-dev"
        self._insert_dev(delivery="may-2026")
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "brochure.txt"
            tp.write_text("A brochure with lots of text.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "brochure", text_path=str(tp))
            dev = db.get_development(slug)
            extract_info.store_extraction(
                slug, "fid1", "brochure",
                {"amenities": ["pool"], "description": "A long enough description"},
                "test")  # note: NO financing_plan
            with mock.patch.object(sync, "_do_llm_extraction") as read, \
                 mock.patch.object(sync.image_caption, "caption_development_images",
                                   return_value=0):
                stats = sync.sync_development(dev)
        read.assert_not_called()
        self.assertEqual(stats["financing_plan"], 0)
        self.assertEqual(stats["delivery"], 0)
        self.assertEqual(stats["amenities"], 0)
        self.assertEqual(stats["description"], 0)

    def test_needs_financing_plan_respects_existing_value(self):
        slug = "test-dev"
        self._insert_dev(delivery=None)
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "brochure.txt"
            tp.write_text("A brochure.", encoding="utf-8")
            self._insert_doc(slug, "fid1", "brochure", text_path=str(tp))
            # No financing stored yet -> needs True.
            self.assertTrue(sync.needs_financing_plan(slug))
            # Store one -> needs False (won't re-attempt).
            extract_info.store_extraction(
                slug, "fid1", "brochure",
                {"amenities": ["pool"], "description": "A long enough description",
                 "financing_plan": "20% down, 36 monthly payments"},
                "test")
            self.assertFalse(sync.needs_financing_plan(slug))


class VisionReservationTest(_WithTempDb):
    """Vision can be the initial input. A gap cannot buy a second reading."""

    def _add_pdf_doc(self, slug, fid, doc_type="price_list"):
        import shutil
        tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmpdir, ignore_errors=True)
        pdf = tmpdir / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._insert_doc(slug, fid, doc_type, text_path=None)
        self._conn.execute(
            "UPDATE documents SET local_path=? WHERE dev_slug=? AND drive_file_id=?",
            (str(pdf), slug, fid))
        self._conn.commit()
        return db.get_document_by_drive_id(slug, fid)

    def test_marked_doc_cannot_trigger_vision(self):
        slug = "test-dev"
        self._insert_dev()
        doc = self._add_pdf_doc(slug, "fid1")
        dev = db.get_development(slug)
        # The text path already marked it no-data.
        extract_info.store_extraction(
            slug, "fid1", "price_list",
            {"price_range": None, "currency": "unknown",
             "no_price_range": True}, "test")
        self.assertFalse(sync.needs_price_range(slug, doc))
        with mock.patch.object(price_sqm, "_extract_price_data_via_vision",
                               return_value=None) as m:
            result = sync._do_price_data(dev, doc)
        self.assertIsNone(result)
        m.assert_not_called()

    def test_explicit_operator_job_can_recover_data_once(self):
        slug = "test-dev"
        self._insert_dev()
        doc = self._add_pdf_doc(slug, "fid1")
        dev = db.get_development(slug)
        extract_info.store_extraction(
            slug, "fid1", "price_list",
            {"price_range": None, "currency": "unknown",
             "no_price_range": True}, "test")
        with mock.patch.object(
            price_sqm, "_extract_price_data_via_vision",
            return_value={"price_range": "2,000,000 - 3,000,000 MXN",
                          "currency": "MXN",
                          "price_per_sqm": {"studio": 80000},
                          "notes": "from vision"}) as vision:
            for _ in range(2):
                sync._do_price_data(dev, doc, force_id="job:1")
            vision.assert_called_once()
        ext = extract_info.get_extraction(slug, "fid1")
        self.assertEqual(ext["data"]["price_range"], "2,000,000 - 3,000,000 MXN")
        self.assertFalse(ext["data"].get("no_price_range"))
        sqm = db.get_price_sqm(slug, "fid1")
        self.assertEqual(sqm["studio"], 80000)

    def test_image_only_doc_vision_bounded_to_once(self):
        """Image-only price list (no text, no markers): first sync tries the
        vision fallback once, then never retries."""
        slug = "test-dev"
        self._insert_dev()
        doc = self._add_pdf_doc(slug, "fid1")
        dev = db.get_development(slug)
        with mock.patch.object(price_sqm, "_extract_price_data_via_vision",
                               return_value=None) as m:
            sync._do_price_data(dev, doc)
        self.assertTrue(m.called)
        self.assertFalse(sync.needs_price_sqm(slug, doc))
        self.assertFalse(sync.needs_price_range(slug, doc))
        with mock.patch.object(price_sqm, "_extract_price_data_via_vision") as m2:
            sync._do_price_data(dev, doc)
        m2.assert_not_called()

    def test_missing_sqm_after_vision_is_only_a_coverage_gap(self):
        slug = "test-dev"
        self._insert_dev()
        doc = self._add_pdf_doc(slug, "fid1")
        dev = db.get_development(slug)
        # Vision recovered a range but no price/sqm (the Amanecer case).
        extract_info.store_extraction(
            slug, "fid1", "price_list",
            {"price_range": "2,000,000 - 3,100,000 MXN", "currency": "MXN",
             "vision_tried": True}, "test")
        self.assertFalse(sync.needs_price_range(slug, doc))
        self.assertTrue(sync.needs_price_sqm(slug, doc))
        with mock.patch.object(price_sqm, "_extract_price_data_via_vision") as vision:
            sync._do_price_data(dev, doc)
        vision.assert_not_called()
        self.assertIsNone(db.get_price_sqm(slug, "fid1"))


class ListCrawlTargetsResumeTest(_WithTempDb):
    """list_crawl_targets must resume interrupted/failed crawls, not just
    brand-new devs. A dev stopped mid-crawl (status 'scanning'/'failed') or
    with partial documents must be re-selected so the next run finishes it."""

    def _insert_dev_with_folder(self, slug="dev-a"):
        self._conn.execute(
            """INSERT INTO developments (slug, name, drive_folder_id, created_at, updated_at)
               VALUES (?,?,?,?,?)""",
            (slug, "Dev " + slug, "folder-" + slug,
             "2026-08-01T00:00:00+00:00", "2026-08-01T00:00:00+00:00"))
        self._conn.commit()

    def test_brand_new_dev_is_target(self):
        self._insert_dev_with_folder("dev-a")
        targets = db.list_crawl_targets(limit=10)
        slugs = {t["slug"] for t in targets}
        self.assertIn("dev-a", slugs)

    def test_done_dev_is_excluded(self):
        self._insert_dev_with_folder("dev-a")
        db.set_crawl_state("dev-a", "done")
        targets = db.list_crawl_targets(limit=10)
        slugs = {t["slug"] for t in targets}
        self.assertNotIn("dev-a", slugs)

    def test_interrupted_scanning_dev_is_resumed(self):
        """A dev stopped mid-crawl (status 'scanning') is re-selected."""
        self._insert_dev_with_folder("dev-a")
        db.set_crawl_state("dev-a", "scanning")
        targets = db.list_crawl_targets(limit=10)
        slugs = {t["slug"] for t in targets}
        self.assertIn("dev-a", slugs)

    def test_failed_dev_is_resumed(self):
        self._insert_dev_with_folder("dev-a")
        db.set_crawl_state("dev-a", "failed", error="boom")
        targets = db.list_crawl_targets(limit=10)
        slugs = {t["slug"] for t in targets}
        self.assertIn("dev-a", slugs)

    def test_dev_with_partial_documents_is_resumed(self):
        """A dev that has SOME documents (stopped mid-download) is re-selected
        so the md5-skip logic can finish the rest."""
        self._insert_dev_with_folder("dev-a")
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, created_at)
               VALUES (?,?,?,?)""",
            ("dev-a", "fid1", "brochure", "2026-08-01T00:00:00+00:00"))
        self._conn.commit()
        targets = db.list_crawl_targets(limit=10)
        slugs = {t["slug"] for t in targets}
        self.assertIn("dev-a", slugs)

    def test_dev_without_drive_folder_excluded(self):
        self._conn.execute(
            """INSERT INTO developments (slug, name, created_at, updated_at)
               VALUES (?,?,?,?)""",
            ("no-folder", "No Folder", "2026-08-01T00:00:00+00:00",
             "2026-08-01T00:00:00+00:00"))
        self._conn.commit()
        targets = db.list_crawl_targets(limit=10)
        slugs = {t["slug"] for t in targets}
        self.assertNotIn("no-folder", slugs)

    def test_limit_zero_returns_all(self):
        """limit=0 means 'all' (no cap) — must NOT be treated as 0 rows or
        silently capped at the default 20."""
        for i in range(25):
            self._insert_dev_with_folder(f"dev-{i:02d}")
        all_targets = db.list_crawl_targets(limit=0)
        self.assertEqual(len(all_targets), 25)

    def test_limit_caps_results(self):
        for i in range(25):
            self._insert_dev_with_folder(f"dev-{i:02d}")
        capped = db.list_crawl_targets(limit=5)
        self.assertEqual(len(capped), 5)


class SyncCatalogWebflowGuardTest(_WithTempDb):
    """sync_catalog only fills the local MCP catalog.

    The scanner queues the durable automatic listing update for already-live
    items, so there is no CMS write on this path and the module holds no
    integration client.
    """

    def test_sync_catalog_nonpositive_limits_never_dispatch(self):
        self._insert_dev("example")
        with mock.patch.object(sync, "sync_development") as run:
            for slug in (None, "example"):
                self.assertFalse(any(sync.sync_catalog(dev_slug=slug, limit=0).values()))
                with self.assertRaises(ValueError):
                    sync.sync_catalog(dev_slug=slug, limit=-1)
            run.assert_not_called()

    def test_sync_catalog_never_patches_webflow(self):
        self._insert_dev("has-docs")
        self._insert_doc("has-docs", "fid1", "brochure")
        with mock.patch.object(sync, "sync_development",
                               return_value={"price_range": 0, "price_sqm": 0,
                                             "amenities": 0, "description": 0,
                                             "delivery": 0, "financing_plan": 0,
                                             "captions": 0}):
            totals = sync.sync_catalog(dev_slug="has-docs")
        self.assertIsInstance(totals, dict)
        self.assertFalse(hasattr(sync, "webflow_service"))


if __name__ == "__main__":
    unittest.main()
