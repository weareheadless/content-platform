"""Reservations, interruption and replay against isolated SQLite connections."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from mcp_server import (catalog, config, db, developer_entity, document_reads as reads,
                        extract_info, improve_drip, llm_chain, price_sqm, sync)

_REAL_LLM_CHAT = llm_chain.chat

_stage_spec = spec_from_file_location(
    "stage_susi_details", Path(__file__).resolve().parents[1] / "scripts/stage_susi_details.py")
stage = module_from_spec(_stage_spec)
_stage_spec.loader.exec_module(stage)


class DocumentReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "catalog.db"
        self.conn = self.connect()
        self.addCleanup(self.conn.close)
        self.local = threading.local()
        self.local.conn = self.conn
        for p in (patch.object(db, "get_conn", side_effect=lambda: self.local.conn),
                  patch.object(config, "DATA_DIR", self.root),
                  patch.object(improve_drip, "STATE_DIR", self.root / "improve"),
                  patch.object(llm_chain, "chat", side_effect=AssertionError("live call"))):
            p.start()
            self.addCleanup(p.stop)
        db.init_db()

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def doc(self, fid="a", digest="one", role="brochure", slug="dev"):
        doc = dict(dev_slug=slug, drive_file_id=fid, doc_type=role, drive_name=fid,
                   local_path="", md5=digest, modified_time="2026-12-12")
        db.upsert_document(doc)
        return doc

    def test_catalog_holds_scrubbed_vision_narrative_not_a_text_replacement(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        self.doc("vision", "vision-hash")
        source = db.get_document_by_drive_id("dev", "vision")
        vision = {
            "description": "A rendered pool scene.", "amenities": ["pool"],
            "financing_plan": None, "listing_type_basis": "unverified_vision_only",
        }
        extract_info.store_extraction("dev", "vision", "brochure", vision, "vision-model",
                                      source=source)
        current = dict(vision, listing_type_basis="insufficient_source_evidence",
                       listing_type_source_fingerprint="vision-hash", no_financing_plan=True)
        self.conn.execute("UPDATE extracted SET data=? WHERE dev_slug='dev' AND drive_file_id='vision'",
                          (json.dumps(current),))
        self.conn.commit()

        def structured():
            return catalog._build_structured("dev", db.get_documents("dev"))

        held = structured()
        self.assertNotIn("pool", held["amenities"])
        self.assertIn("unverified_vision_only", {e["gap"] for e in held["evidence_gaps"]})
        self.assertEqual(reads.matching_extraction(source)["data"], current)

        current.update(description="The brochure text names parking.", amenities=["parking"])
        self.conn.execute("UPDATE extracted SET data=? WHERE dev_slug='dev' AND drive_file_id='vision'",
                          (json.dumps(current),))
        self.conn.commit()
        verified = structured()
        self.assertIn("parking", verified["amenities"])
        self.assertNotIn("unverified_vision_only", {e["gap"] for e in verified["evidence_gaps"]})

    def test_caption_preview_excludes_held_images(self):
        photo = dict(mime_type="image/jpeg", publicly_shareable=1)
        self.assertTrue(sync.needs_image_caption(photo))
        for hold in (dict(relevance=" Review "), dict(relevance="mismatch"), dict(publicly_shareable=0)):
            self.assertFalse(sync.needs_image_caption(dict(photo, **hold)))

    def test_init_seeds_legacy_caption_receipts_idempotently(self):
        legacy = self.doc("legacy", "shared-bytes", role="other")
        db.update_document_caption("dev", "legacy", "exterior", "Building exterior")
        self.doc("existing", "existing-bytes", role="other")
        db.update_document_caption("dev", "existing", "interior", "Bedroom")
        self.doc("hashless", None, role="other")
        db.update_document_caption("dev", "hashless", "exterior", "Facade")
        self.doc("blank", "blank-bytes", role="other")
        db.update_document_caption("dev", "blank", "other", "   ")
        self.conn.execute(
            """INSERT INTO document_read_requests
               (content_key, dev_slug, drive_file_id, requested_at, pending_json)
               VALUES (?, ?, ?, ?, ?)""",
            ("md5:existing-bytes", "original-owner", "original-file", "fixed-time", '{"kept":1}'),
        )
        self.conn.commit()

        db.init_db()
        db.init_db()
        seeded = self.conn.execute(
            "SELECT * FROM document_read_requests WHERE content_key='md5:shared-bytes'"
        ).fetchone()
        self.assertEqual((seeded["dev_slug"], seeded["drive_file_id"]),
                         (legacy["dev_slug"], legacy["drive_file_id"]))
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM document_read_requests WHERE content_key='md5:shared-bytes'"
            ).fetchone()[0],
            1,
        )
        preserved = self.conn.execute(
            "SELECT dev_slug,drive_file_id,requested_at,pending_json "
            "FROM document_read_requests WHERE content_key='md5:existing-bytes'"
        ).fetchone()
        self.assertEqual(tuple(preserved), (
            "original-owner", "original-file", "fixed-time", '{"kept":1}',
        ))
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM document_read_requests WHERE content_key='md5:blank-bytes'"
        ).fetchone())
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM document_read_requests WHERE content_key='drive:hashless:2026-12-12'"
        ).fetchone())

        self.conn.execute("DELETE FROM documents WHERE dev_slug='dev' AND drive_file_id='legacy'")
        self.conn.commit()
        copied = self.doc("copied", "shared-bytes", role="other")
        self.assertFalse(reads.reserve(copied))

    def test_interrupted_photo_review_blocks_copy_and_reclassified_source(self):
        from mcp_server import drip_vision
        path = self.root / "test.jpg"
        path.write_bytes(b"isolated image")
        def image(fid, digest):
            doc = self.doc(fid, digest, "photo")
            db.upsert_document(dict(doc, local_path=str(path), mime_type="image/jpeg",
                                    is_real_estate=0))
            return db.get_document_by_drive_id("dev", fid)
        with patch.object(config, "STORAGE_DIR", self.root), \
             patch.object(drip_vision, "guard_processing"), \
             patch.object(drip_vision, "read_image", side_effect=TimeoutError) as reader:
            with self.assertRaises(TimeoutError):
                drip_vision.process(image("first", "original"))
            for doc in (image("copy", "original"), image("compressed", "another")):
                self.assertIs(drip_vision.process(doc), False)
            reader.assert_called_once()
        self.assertFalse(reads.reserve(self.doc("renamed", "original")))

    def test_prior_photo_derivative_protects_reclassified_source_alias(self):
        path = self.root / "alias.jpg"
        path.write_bytes(b"isolated image")

        def photo(fid, original):
            doc = self.doc(fid, original, "photo")
            db.upsert_document(dict(doc, local_path=str(path), mime_type="image/jpeg",
                                    is_real_estate=0))
            return db.get_document_by_drive_id("dev", fid)

        first = photo("first", "original-a")
        self.assertTrue(reads.reserve_photo(first, "derivative-paid"))
        reclassified = photo("reclassified", "original-b")
        self.assertFalse(reads.reserve_photo(reclassified, "derivative-paid"))
        self.assertTrue(reads.requested(self.conn, reclassified))
        self.assertFalse(reads.reserve(self.doc("ordinary-copy", "original-b")))

        photo("uncertain-source", "original-c")
        db.record_model_call(purpose="drip_vision", ref="derivative-uncertain", ok=0)
        uncertain_copy = photo("uncertain-copy", "original-d")
        self.assertFalse(reads.reserve_photo(uncertain_copy, "derivative-uncertain"))
        self.assertTrue(reads.requested(self.conn, uncertain_copy))
        self.assertFalse(reads.reserve(self.doc("ordinary-uncertain", "original-d")))

        new_bytes = photo("new-bytes", "original-e")
        self.assertTrue(reads.reserve_photo(new_bytes, "derivative-new"))

    def test_racing_photo_aliases_share_one_derivative_reservation(self):
        path = self.root / "racing.jpg"
        path.write_bytes(b"isolated image")
        docs = []
        for fid, original in (("race-a", "original-a"), ("race-b", "original-b")):
            doc = self.doc(fid, original, "photo")
            db.upsert_document(dict(doc, local_path=str(path), mime_type="image/jpeg",
                                    is_real_estate=0))
            docs.append(db.get_document_by_drive_id("dev", fid))

        barrier = threading.Barrier(2)

        def reserve(doc):
            self.local.conn = self.connect()
            try:
                barrier.wait(timeout=5)
                return reads.reserve_photo(doc, "shared-derivative")
            finally:
                self.local.conn.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(reserve, docs)), 1)
        for doc in docs:
            self.assertTrue(reads.requested(self.conn, doc))

    def test_photo_cache_replays_after_source_projection_loss(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        from PIL import Image
        from mcp_server import drip_vision
        path = self.root / "test.jpg"
        Image.new("RGB", (8, 8)).save(path)
        db.upsert_document(dict(self.doc(role="photo"), local_path=str(path),
                                mime_type="image/jpeg", is_real_estate=0))
        doc = db.get_document_by_drive_id("dev", "a")
        def fake(path, slug, *, expected_digest):
            with self.connect() as other:
                self.addCleanup(other.close)
                self.assertTrue(reads.requested(other, doc))
            return dict(sha256=expected_digest, category="other", is_real_estate=False,
                        caption={"en": "Test"})
        with patch.object(config, "STORAGE_DIR", self.root), \
             patch.object(drip_vision, "guard_processing"), \
             patch.object(drip_vision, "read_image", side_effect=fake) as reader:
            drip_vision.observe(doc, {})
            with self.conn:
                self.conn.execute("DELETE FROM document_read_requests")
            drip_vision.process(doc)
            self.assertTrue(reads.requested(self.conn, doc))
            with self.conn:
                self.conn.execute("DELETE FROM drip_image_sources")
            drip_vision.observe(doc, {})
            reader.assert_called_once()
            self.assertEqual(self.conn.execute("SELECT count(*) FROM drip_image_sources").fetchone()[0], 1)

    def test_photo_review_preserves_concurrent_caption_correction(self):
        from PIL import Image
        from mcp_server import drip_vision
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        path = self.root / "corrected.jpg"
        Image.new("RGB", (8, 8)).save(path)
        db.upsert_document(dict(self.doc(role="photo"), local_path=str(path),
                                mime_type="image/jpeg", is_real_estate=0))
        doc = db.get_document_by_drive_id("dev", "a")

        def review(path, slug, *, expected_digest):
            other = self.connect()
            self.addCleanup(other.close)
            with other:
                other.execute("UPDATE documents SET caption='Corrected' WHERE id=?", (doc["id"],))
            return dict(sha256=expected_digest, category="other", is_real_estate=False,
                        caption={"en": "Older review"})

        with patch.object(config, "STORAGE_DIR", self.root), \
             patch.object(drip_vision, "guard_processing"), \
             patch.object(drip_vision, "read_image", side_effect=review) as reader:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "Stale photo source"):
                    drip_vision.observe(doc, {})
                doc = db.get_document_by_drive_id("dev", "a")
            reader.assert_called_once()
        self.assertEqual(db.get_document_by_drive_id("dev", "a")["caption"], "Corrected")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM drip_image_sources").fetchone()[0], 0)

    def test_cached_photo_reuse_protects_alias_after_projection_removal(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        from PIL import Image
        from mcp_server import drip_vision
        path = self.root / "cached-alias.jpg"
        Image.new("RGB", (8, 8), color="blue").save(path)

        def photo(fid, original):
            doc = self.doc(fid, original, "photo")
            db.upsert_document(dict(doc, local_path=str(path), mime_type="image/jpeg",
                                    is_real_estate=0))
            return db.get_document_by_drive_id("dev", fid)

        result = dict(sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                      category="other", is_real_estate=False,
                      caption={"en": "Fixture photo"})
        with patch.object(config, "STORAGE_DIR", self.root), \
                patch.object(drip_vision, "guard_processing"), \
                patch.object(drip_vision, "read_image", return_value=result) as reader:
            drip_vision.observe(photo("first", "original-a"), {})
            drip_vision.observe(photo("reclassified", "original-b"), {})
            self.assertEqual(reader.call_count, 1)
            self.conn.execute("DELETE FROM drip_image_sources")
            self.conn.commit()
            self.assertFalse(reads.reserve(self.doc("ordinary-copy", "original-b")))
            reader.assert_called_once()

    def test_photo_review_rejects_drive_root_change_and_keeps_cached_review(self):
        from PIL import Image
        from mcp_server import drip_vision

        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        path = self.root / "root-change.jpg"
        Image.new("RGB", (8, 8), color="green").save(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        source = self.doc("root-change", "source-md5", "photo")
        db.upsert_document(dict(source, local_path=str(path), mime_type="image/jpeg",
                                is_real_estate=0))
        source = db.get_document_by_drive_id("dev", "root-change")
        self.conn.execute(
            "UPDATE developments SET drive_folder_id='original-root' WHERE slug='dev'"
        )
        self.conn.commit()
        wire_dir = self.root / "wire"
        wire_dir.mkdir()
        cached_review = dict(
            sha256=digest, category="exterior", is_real_estate=True,
            caption={"en": "Property exterior", "es": "Exterior de la propiedad"},
        )

        def provider_review(*_args, **_kwargs):
            self.conn.execute(
                "UPDATE developments SET drive_folder_id='replacement-root' WHERE slug='dev'"
            )
            self.conn.commit()
            return cached_review

        with patch.object(config, "STORAGE_DIR", self.root), \
             patch.object(config, "WIRE_IMAGE_DIR", self.root / "wire"), \
             patch.object(config, "WIRE_IMAGE_BASE_URL", "https://example.invalid/images"), \
             patch.object(drip_vision, "guard_processing"), \
             patch.object(drip_vision, "read_image", side_effect=provider_review):
            with self.assertRaisesRegex(RuntimeError, "Stale photo source"):
                drip_vision.process(source)

        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM drip_image_reviews WHERE sha256=?", (digest,)
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM drip_image_sources").fetchone()[0], 0)
        self.assertEqual(list(wire_dir.iterdir()), [])
        current = db.get_document_by_drive_id("dev", "root-change")
        self.assertEqual(db.get_development("dev")["drive_folder_id"], "replacement-root")
        self.assertIsNone(current["caption"])
        self.assertIsNone(current["caption_category"])

    def test_cached_photo_review_rejects_relevance_hold_during_reservation(self):
        from PIL import Image
        from mcp_server import drip_vision

        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        path = self.root / "held-during-reserve.jpg"
        Image.new("RGB", (8, 8), color="purple").save(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        source = self.doc("held-during-reserve", "held-md5", "photo")
        db.upsert_document(dict(source, local_path=str(path), mime_type="image/jpeg",
                                is_real_estate=0))
        source = db.get_document_by_drive_id("dev", "held-during-reserve")
        drip_vision.initialize(self.conn)
        cached_review = dict(
            sha256=digest, category="exterior", is_real_estate=True,
            caption={"en": "Property exterior", "es": "Exterior de la propiedad"},
        )
        self.conn.execute(
            "INSERT INTO drip_image_reviews(sha256, review) VALUES (?, ?)",
            (digest, json.dumps(cached_review)),
        )
        self.conn.commit()
        reserve = reads.reserve_photo
        wire_dir = self.root / "wire"
        wire_dir.mkdir()

        def reserve_then_hold(doc, review_digest, **kwargs):
            result = reserve(doc, review_digest, **kwargs)
            db.update_document_relevance("dev", doc["drive_file_id"], "review")
            return result

        with patch.object(config, "STORAGE_DIR", self.root), \
             patch.object(config, "WIRE_IMAGE_DIR", self.root / "wire"), \
             patch.object(config, "WIRE_IMAGE_BASE_URL", "https://example.invalid/images"), \
             patch.object(drip_vision, "guard_processing"), \
             patch.object(reads, "reserve_photo", side_effect=reserve_then_hold):
            with self.assertRaisesRegex(RuntimeError, "Stale photo source"):
                drip_vision.process(source)

        current = db.get_document_by_drive_id("dev", "held-during-reserve")
        self.assertEqual(current["relevance"], "review")
        self.assertIsNone(current["caption"])
        self.assertIsNone(current["caption_category"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM drip_image_sources"
        ).fetchone()[0], 0)
        self.assertEqual(list(wire_dir.iterdir()), [])
        self.assertEqual(self.conn.execute(
            "SELECT review FROM drip_image_reviews WHERE sha256=?", (digest,)
        ).fetchone()[0], json.dumps(cached_review))

    def test_committed_before_interruption_and_operator_job_idempotent(self):
        doc = self.doc()
        self.assertTrue(reads.reserve(doc))
        with self.connect() as other:
            self.addCleanup(other.close)
            self.assertTrue(reads.requested(other, doc))
        self.assertFalse(reads.claim(self.doc("copy", slug="elsewhere")))
        self.assertTrue(reads.claim(doc, force_id="job:1"))
        self.assertFalse(reads.claim(doc, force_id="job:1"))
        self.assertTrue(reads.claim(self.doc(digest="two")))
        self.assertFalse(reads.claim(self.doc()))

    def test_replaced_or_reclassified_source_cannot_inherit_an_inflight_answer(self):
        source = self.doc()
        self.assertTrue(reads.claim(source))
        for digest, role in (("two", "brochure"), ("one", "technical_specs")):
            self.doc(digest=digest, role=role)
            with self.assertRaisesRegex(RuntimeError, "Source changed"):
                extract_info.store_extraction("dev", "a", "brochure", {"total_units": 7},
                                              "test", source=source)
            self.assertIsNone(extract_info.get_extraction("dev", "a"))
            self.assertEqual(db.get_document_by_drive_id("dev", "a")["doc_type"], role)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM extraction_versions").fetchone()[0], 0)

    def test_normal_narrative_receipt_replays_after_apply_failure_without_second_call(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "narrative.txt"
        text.write_text("Fixture facts.")
        doc = dict(self.doc(role="brochure"), text_path=str(text))
        db.upsert_document(doc)
        payload = {"total_units": 7, "amenities": ["pool"]}
        expected = dict(payload, no_financing_plan=True)
        with patch.object(sync.catalog, "effective_document_type", return_value="brochure"), \
                patch.object(extract_info, "extract_document_info", return_value=dict(payload)) as call, \
                patch.object(extract_info, "store_extraction",
                             side_effect=RuntimeError("fault after receipt")):
            with self.assertRaisesRegex(RuntimeError, "fault after receipt"):
                sync.read_new_document(dev, doc)
        self.assertIsNone(extract_info.get_extraction("dev", "a"))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM extraction_versions").fetchone()[0], 0)
        copy = dict(doc, drive_file_id="copy", drive_name="copy")
        db.upsert_document(copy)
        self.assertIsNone(self.conn.execute(
            "SELECT pending_json FROM document_read_requests "
            "WHERE content_key=? AND drive_file_id='copy'", (reads.key(copy),)
        ).fetchone())
        with patch.object(sync.catalog, "effective_document_type", return_value="brochure"), \
                patch.object(extract_info, "extract_document_info",
                             side_effect=AssertionError("receipt must replay")):
            attempted, restored = sync.read_new_document(dev, doc)
        self.assertFalse(attempted)
        self.assertEqual(restored, expected)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(extract_info.get_extraction("dev", "a")["data"], expected)
        self.assertIsNone(self.conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE content_key=? "
            "AND drive_file_id=?", (reads.key(doc), doc["drive_file_id"])
        ).fetchone()[0])

    def test_timeout_holds_same_bytes_across_drive_id_replay_without_fallback(self):
        self._assert_timeout_replay(after_quota=False)

    def test_quota_then_backup_timeout_holds_same_bytes_on_replay(self):
        self._assert_timeout_replay(after_quota=True)

    def _assert_timeout_replay(self, *, after_quota):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "timeout-source.txt"
        text.write_text(
            "A residential project brochure containing source text for a fixture. "
            "The document describes layouts and shared spaces but gives no verified "
            "unit count, amenities, delivery date, or price."
        )
        original = dict(self.doc("archive-a", "same-bytes", role="brochure"),
                        text_path=str(text))
        db.upsert_document(original)
        provider = llm_chain.Provider(
            name="fake-provider", base_url="https://fake.invalid/v1",
            api_key="fake-key", model="fake-model",
        )
        backup = llm_chain.Provider(
            name="backup", base_url="https://backup.invalid/v1",
            api_key="fake-key", model="backup-model",
        )
        responses = [llm_chain.requests.Timeout("uncertain")]
        if after_quota:
            responses.insert(0, Mock(status_code=429, text="insufficient_quota"))
        with patch.object(sync.catalog, "effective_document_type",
                          return_value="brochure"), \
                patch.object(llm_chain, "chat", _REAL_LLM_CHAT), \
                patch.object(llm_chain, "chain", return_value=[provider, backup]), \
                patch.object(llm_chain.requests, "post", side_effect=responses) as post:
            with self.assertRaises(llm_chain.LLMUnavailable):
                sync.read_new_document(dev, original)

            # A retry discovers the same bytes under another Drive ID. The
            # committed content reservation must prevent a second paid attempt.
            alternate = dict(original, drive_file_id="archive-b", drive_name="archive-b")
            db.upsert_document(alternate)
            attempted, result = sync.read_new_document(dev, alternate)
            self.assertFalse(attempted)
            self.assertIsNone(result)

        self.assertEqual([call.kwargs["json"]["model"] for call in post.call_args_list],
                         [provider.model, backup.model] if after_quota else [provider.model])
        request = self.conn.execute(
            "SELECT content_key,dev_slug,drive_file_id,pending_json,applied "
            "FROM document_read_requests WHERE content_key=?",
            (reads.key(original),),
        ).fetchone()
        self.assertEqual(tuple(request), (reads.key(original), "dev", "archive-a", None, 0))
        self.assertIsNone(extract_info.get_extraction("dev", "archive-a"))
        self.assertIsNone(extract_info.get_extraction("dev", "archive-b"))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM extraction_versions"
        ).fetchone()[0], 0)

    def test_sync_applies_interrupted_receipts_without_calls_or_dry_run_writes(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "changed-only.txt"
        text.write_text("Fixture facts.")
        doc = dict(self.doc(role="brochure"), text_path=str(text))
        db.upsert_document(doc)
        payload = {"total_units": 9, "amenities": ["garden"]}
        with patch.object(sync.catalog, "effective_document_type", return_value="brochure"), \
                patch.object(extract_info, "extract_document_info",
                             return_value=dict(payload)) as call, \
                patch.object(extract_info, "store_extraction",
                             side_effect=RuntimeError("fault after receipt")):
            with self.assertRaisesRegex(RuntimeError, "fault after receipt"):
                sync.read_new_document(dev, doc)
        self.assertIsNone(extract_info.get_extraction("dev", "a"))

        with patch.object(extract_info, "extract_document_info",
                          side_effect=AssertionError("replay must not call provider")), \
                patch.object(sync.image_caption, "caption_development_images", return_value=0):
            sync.sync_development(dev, changed_only=True, dry_run=True)
            self.assertIsNone(extract_info.get_extraction("dev", "a"))
            sync.sync_development(dev)
            self.assertEqual(extract_info.get_extraction("dev", "a")["data"]["total_units"], 9)
            self.assertTrue(reads.reserve(doc, force_id="retry"))
            self.assertTrue(reads.save_pending(doc, {"total_units": 10}, force_id="retry"))
            sync.sync_development(dev, changed_only=True, force_full=True, force_id="retry")
        self.assertEqual(call.call_count, 1)
        self.assertEqual(extract_info.get_extraction("dev", "a")["data"]["total_units"], 10)
        self.assertIsNone(self.conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE content_key=? "
            "AND drive_file_id=?", (reads.key(doc), doc["drive_file_id"])
        ).fetchone()[0])

    def test_plan_only_receipt_survives_reader_change_and_duplicate_file(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "plans.txt"
        text.write_text("USD Unit A 40 m2: $100,000 cash only, $120,000 20% down.")
        doc = dict(self.doc(role="price_list"), text_path=str(text))
        db.upsert_document(doc)
        row = dict(unit="A", type="studio", area_m2=40, currency="USD", price=None,
                   price_options=[
                       dict(kind="cash", amount=100000, quote="$100,000",
                            condition_quote="cash only"),
                       dict(kind="financing", amount=120000, quote="$120,000",
                            condition_quote="20% down")])
        with patch.object(sync.catalog, "effective_document_type", return_value="price_list"), \
                patch.object(price_sqm, "_call_llm_json", return_value=dict(
                    currency="USD", currency_quote="USD", units=[row])) as call:
            with patch.object(db, "record_extraction_version", side_effect=RuntimeError("fault")):
                with self.assertRaisesRegex(RuntimeError, "fault"):
                    sync.read_new_document(dev, doc)
            with patch.object(price_sqm, "PRICE_READER_VERSION", "future"), \
                    patch.object(config, "LLM_TEXT_MODEL", "different-model"):
                self.assertFalse(sync.read_new_document(dev, doc)[0])
                copy = dict(self.doc("copy", role="price_list"), text_path=str(text))
                db.upsert_document(copy)
                self.assertFalse(sync.read_new_document(dev, copy)[0])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0], 1)
        for fid in ("a", "copy"):
            stored = json.loads(db.get_price_sqm("dev", fid)["units_json"])
            self.assertEqual([o["condition_quote"] for o in stored[0]["price_options"]],
                             ["cash only", "20% down"])

    def test_normal_price_receipt_replays_after_apply_failure_without_second_call(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "price.txt"
        text.write_text("Price list: USD. Unit size 40 m2.")
        doc = dict(self.doc(role="price_list"), text_path=str(text))
        db.upsert_document(doc)
        units = [["1", "studio", 100000, 40, "available"]]
        parsed = dict(currency="USD", price_per_sqm={"studio": 2500},
                      price_range="USD 100,000", units=units,
                      type_ranges=price_sqm.type_ranges_from_units(units))
        with patch.object(sync.catalog, "effective_document_type", return_value="price_list"), \
                patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                             return_value=dict(parsed)) as call, \
                patch.object(db, "record_extraction_version",
                             side_effect=RuntimeError("fault after receipt")):
            with self.assertRaisesRegex(RuntimeError, "fault after receipt"):
                sync.read_new_document(dev, doc)
        for table in ("extracted", "price_sqm", "price_sqm_history", "extraction_versions"):
            self.assertEqual(self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        with patch.object(sync.catalog, "effective_document_type", return_value="price_list"), \
                patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                             side_effect=AssertionError("receipt must replay")):
            attempted, restored = sync.read_new_document(dev, doc)
        self.assertFalse(attempted)
        self.assertEqual(restored["price_range"], parsed["price_range"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(db.get_price_sqm("dev", "a")["source_md5"], "one")
        self.assertEqual(reads.matching_extraction(doc)["data"]["price_range"],
                         parsed["price_range"])
        self.assertIsNone(self.conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE content_key=? "
            "AND drive_file_id=?", (reads.key(doc), doc["drive_file_id"])
        ).fetchone()[0])

    def test_forced_apply_invalidates_interleaved_ordinary_receipt(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "interleave.txt"
        text.write_text("Fixture.")
        doc = dict(self.doc(role="brochure"), text_path=str(text))
        db.upsert_document(doc)
        self.assertTrue(reads.reserve(doc))
        old = {"total_units": 3}
        new = {"total_units": 8}
        self.assertTrue(reads.save_pending(doc, old))
        self.assertTrue(reads.reserve(doc, force_id="job:forced"))
        self.assertTrue(reads.save_pending(doc, new, force_id="job:forced"))
        restored = reads.consume_pending(
            doc, lambda conn, value: sync._apply_narrative_result(dev, doc, value, conn),
            force_id="job:forced")
        self.assertEqual(restored, new)
        self.assertIsNone(reads.consume_pending(
            doc, lambda conn, value: sync._apply_narrative_result(dev, doc, value, conn)))
        # Simulate the older request finishing its provider call after the force commits.
        reads.save_pending(doc, old)
        self.assertIsNone(reads.consume_pending(
            doc, lambda conn, value: sync._apply_narrative_result(dev, doc, value, conn)))
        self.assertEqual(extract_info.get_extraction("dev", "a")["data"]["total_units"], 8)

    def test_truncated_price_result_is_not_saved_as_receipt(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "truncated.txt"
        text.write_text("Price list: USD. Unit size 40 m2.")
        doc = dict(self.doc(role="price_list"), text_path=str(text))
        db.upsert_document(doc)
        parsed = {"currency": "USD", "notes": price_sqm.UNITS_TRUNCATED_MARKER}
        with patch.object(sync.catalog, "effective_document_type", return_value="price_list"), \
                patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                             return_value=dict(parsed)) as call:
            attempted, result = sync.read_new_document(dev, doc)
        self.assertTrue(attempted)
        self.assertIsNone(result)
        self.assertEqual(call.call_count, 1)
        request = self.conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE content_key='md5:one'"
        ).fetchone()
        self.assertIsNone(request["pending_json"])

    def test_stale_classification_and_cv_cannot_overwrite_newer_version(self):
        old = self.doc(role="developer_profile")
        new = self.doc(digest="two", role="developer_profile")
        self.assertFalse(db.update_document_type("dev", "a", "price_list", source=old))
        for source in (new, old):
            args = dict(dev_slug="dev", drive_file_id="a", document_name="CV.pdf",
                        payload=dict(content_key=reads.key(source)), prompt_version="test")
            if source == new:
                db.save_developer_cv_read(**args)
            else:
                with self.assertRaisesRegex(RuntimeError, "Source changed"):
                    db.save_developer_cv_read(**args)
        self.assertEqual(db.list_developer_cv_reads()[0]["payload"]["content_key"], reads.key(new))
        self.assertTrue(db.update_document_type("dev", "a", "brochure", source=new))
        self.assertFalse(db.update_document_type("dev", "a", "price_list", source=new))

    def test_price_commit_failure_keeps_reservation_but_no_partial_rows(self):
        source = self.doc(role="price_list", digest=None)
        self.assertTrue(reads.claim(source))
        result = dict(currency="USD", price_per_sqm={"studio": 2200}, price_range="USD 110000")
        with patch.object(db, "record_extraction_version", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                sync.store_price_reading({}, source, result)
        for table in ("extracted", "price_sqm", "price_sqm_history", "extraction_versions"):
            self.assertEqual(self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertFalse(reads.claim(source))
        changed = dict(source, modified_time="2026-12-13")
        db.upsert_document(changed)
        with self.assertRaisesRegex(RuntimeError, "Source changed"):
            sync.store_price_reading({}, source, result)
        self.assertTrue(reads.claim(changed))
        sync.store_price_reading({}, changed, result)
        self.assertEqual(db.get_price_sqm("dev", "a")["source_md5"], "2026-12-13")
        self.assertEqual(reads.matching_extraction(changed)["document_hash"], "2026-12-13")
        self.assertEqual(self.conn.execute("SELECT source_md5 FROM price_sqm_history").fetchone()[0],
                         "2026-12-13")

    def test_scanner_sync_improvement_and_maintenance_share_one_purchase_per_version(self):
        db.insert_development({"slug": "dev", "name": "Fixture"}, lifecycle_state="active",
                              canonical_source="test")
        dev = db.get_development("dev")
        text = self.root / "source.txt"
        text.write_text("Fixture property. " * 12)
        runner = improve_drip._price_runner()
        spec = spec_from_file_location("legacy", Path(__file__).resolve().parents[1] /
                                       "scripts/extract_basetotal_text.py")
        legacy = module_from_spec(spec)
        spec.loader.exec_module(legacy)
        improve_drip.save_ledger({"facts|old|old": dict(md5="old", day="2026-01-01",
                                  outcome="stored", attempts=1, cost=0)})

        def source(fid, role, digest):
            doc = dict(self.doc(fid, digest, role), local_path=str(text), text_path=str(text))
            db.upsert_document(doc)
            return doc

        def repeat():
            sync.sync_development(dev, changed_only=True)
            sync.sync_development(dev)
            self.assertEqual(legacy.extract_dev(dev)["done"], 0)
            self.assertEqual(runner.run_backfill(dev_slug="dev")["read"], 0)
            self.assertEqual(improve_drip.run()["items"], [])

        units = [["1", "studio", 100000, 40, "available"],
                 ["2", "studio", 120000, 60, "available"]]
        with patch.object(sync, "DELAY", 0), \
                patch.object(sync.image_caption, "caption_development_images", return_value=0), \
                patch.object(improve_drip, "LOCK_PATH", self.root / "improve.lock"), \
                patch.object(improve_drip, "PRICE_REREAD_LOCK", self.root / "price.lock"), \
                patch.object(extract_info, "extract_document_info",
                             side_effect=lambda *_: {"total_units": None}) as facts, \
                patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                             side_effect=lambda *_a, **_k: dict(
                                 currency="USD", price_per_sqm={"studio": 2200}, units=units,
                                 type_ranges=price_sqm.type_ranges_from_units(units))) as prices:
            for fid, role in (("brochure", "brochure"), ("prices", "price_list")):
                doc = source(fid, role, fid)
                self.assertTrue(sync.read_new_document(dev, doc)[0])
                copy = source(fid + "-copy", role, fid)
                self.assertFalse(sync.read_new_document(dev, copy)[0])
            repeat()
            self.assertEqual((facts.call_count, prices.call_count), (1, 1))
            self.conn.execute("UPDATE price_sqm SET size_m2_min=NULL, size_m2_max=NULL")
            self.conn.commit()
            self.assertEqual(runner.backfill_sizes_dev(dev), 2)
            self.assertEqual(runner.backfill_sizes_dev(dev), 0)
            saved = db.get_price_sqm("dev", "prices")
            self.assertEqual((saved["size_m2_min"], saved["size_m2_max"]), (40, 60))
            changed = source("prices", "price_list", "changed")
            self.assertEqual(runner.backfill_sizes_dev(dev), 0)
            self.assertEqual(runner.run_backfill(dev_slug="dev")["read"], 1)
            self.assertFalse(sync.read_new_document(dev, changed)[0])
            repeat()
            self.assertEqual((facts.call_count, prices.call_count), (1, 2))
            self.assertEqual(self.conn.execute(
                "SELECT count(*) FROM document_read_requests").fetchone()[0], 3)

    def test_no_commit_of_callers_transaction(self):
        doc = self.doc()
        self.conn.execute("DELETE FROM documents")
        with self.assertRaises(RuntimeError):
            reads.claim(doc)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertTrue(reads.current(doc))
        self.assertFalse(reads.requested(self.conn, doc))

    def test_racing_duplicates_only_buy_one_read(self):
        docs = [self.doc(str(i)) for i in range(4)]
        barrier = threading.Barrier(len(docs))

        def claim(doc):
            self.local.conn = self.connect()
            try:
                barrier.wait(timeout=5)
                return reads.claim(doc)
            finally:
                self.local.conn.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(claim, docs)), 1)

    def test_recovery_attempts_protect_copies_without_sharing_drafts(self):
        cache = self.root / "reports" / "susi-readings"
        cache.mkdir(parents=True)
        for index, digest in enumerate(("ok", "timeout", "interrupted")):
            self.doc(str(index), digest)
            ref = reads.recovery_ref("dev", digest)
            if index == 2:
                (cache / (ref + ".requested")).touch()
            else:
                db.record_model_call(purpose="susi_detail_read", ref=ref, dev_slug="dev", ok=int(index == 0))
            self.assertFalse(reads.claim(self.doc(str(index + 10), digest, slug="other")))
        with patch.object(stage, "READ_CACHE", cache):
            for _ in range(2):
                self.assertEqual(stage.reconcile_requests(self.conn),
                                 dict(logged=2, interrupted=1, protected=3))
            self.conn.execute("DELETE FROM documents WHERE dev_slug='dev'")
            self.conn.commit()
            with patch.object(llm_chain, "luna_text") as call:
                for digest in ("ok", "timeout", "interrupted"):
                    with self.assertRaises(stage.MissingReading):
                        stage.completion(self.root, self.conn, "other", "susi_detail_read",
                                         [], digest)
                call.assert_not_called()
            (cache / "unknown.requested").touch()
            with self.assertRaises(stage.MissingReading):
                stage.reconcile_requests(self.conn)

    def test_recovery_and_scanner_cannot_both_buy_a_read(self):
        cache = self.root / "reports" / "susi-readings"
        doc = self.doc()
        barrier = threading.Barrier(2)

        def generate(*args, before_send, **kwargs):
            barrier.wait(timeout=5)
            before_send()
            return "{}", "test"

        def scanner():
            self.local.conn = self.connect()
            try:
                barrier.wait(timeout=5)
                return reads.reserve(doc)
            finally:
                self.local.conn.close()

        with patch.object(stage, "READ_CACHE", cache), patch.object(llm_chain, "luna_text", generate), \
                ThreadPoolExecutor(max_workers=1) as pool:
            claimed = pool.submit(scanner)
            try:
                stage.completion(self.root, self.conn, "dev", "susi_detail_read", [], "one")
                recovered = True
            except stage.MissingReading:
                recovered = False
            self.assertNotEqual(recovered, claimed.result())
            self.assertFalse(reads.reserve(doc))

    def test_recovery_holds_catalog_history_without_property_details(self):
        self.doc()
        extract_info.store_extraction("dev", "a", "brochure", {"total_units": 7}, "original")
        source = self.doc("copy", role="technical_specs")
        cache = self.root / "reports" / "susi-readings"
        with patch.object(stage, "READ_CACHE", cache), patch.object(llm_chain, "luna_text") as reader:
            with self.assertRaises(stage.MissingReading):
                stage.completion(self.root, self.conn, "dev", "susi_detail_read", [],
                                 source["md5"], source=source)
            reader.assert_not_called()
        self.assertFalse(list(cache.glob("*.requested")))

    def test_replay_keeps_version_and_role_and_never_copies_across_projects(self):
        self.doc()
        extract_info.store_extraction("dev", "a", "brochure", {"total_units": 7}, "original")
        self.conn.execute("DELETE FROM extracted")
        self.conn.commit()
        for doc in (self.doc("copy", role="technical_specs"), self.doc("b", slug="other")):
            self.assertFalse(reads.claim(doc))
            self.assertIsNone(reads.matching_extraction(doc))
        copy = self.doc("copy")
        self.assertFalse(reads.claim(copy))
        saved = reads.matching_extraction(copy)
        self.assertEqual((saved["data"]["total_units"], saved["model"]), (7, "original"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM extraction_versions").fetchone()[0], 1)

    def test_sync_replay_replaces_incompatible_current_role_from_compatible_archive(self):
        source = self.doc("source", role="technical_specs")
        target = self.doc("target", role="technical_specs")
        text = self.root / "readable.txt"
        text.write_text("fixture")
        target["text_path"] = str(text)
        db.upsert_document(target)
        self.conn.execute(
            """INSERT INTO extraction_versions
               (dev_slug,drive_file_id,doc_type,document_hash,data_json,model,extractor_version,created_at)
               VALUES('dev','source','technical_specs','one',?,'fixture','v1','now')""",
            (json.dumps({"property_details": [{"en": "Fact", "es": "Hecho"}]}),))
        self.conn.execute(
            """INSERT INTO extracted
               (dev_slug,drive_file_id,doc_type,data,model,created_at,document_hash,extractor_version)
               VALUES('dev','target','brochure','{}','fixture','now','one','v1')""")
        self.conn.commit()
        dev = {"slug": "dev"}
        with patch.object(sync.catalog, "effective_document_type", return_value="technical_specs"), \
                patch.object(sync, "_do_llm_extraction",
                             side_effect=AssertionError("replay must not call reader")):
            self.assertEqual(sync.read_new_document(dev, target), (False, None))
        saved = reads.matching_extraction(target)
        self.assertEqual(saved["data"]["property_details"][0]["en"], "Fact")
        self.assertEqual(saved["doc_type"], "technical_specs")

    def test_saved_narrative_replays_without_local_file_through_both_sync_paths(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        dev = db.get_development("dev")
        doc = self.doc()
        payload = {"property_details": [{"kind": "shared", "en": "Pool", "es": "Alberca",
                                         "source_quote": "Alberca", "source_pages": [2]}]}
        extract_info.store_extraction("dev", "a", "brochure", payload, "fixture", source=doc)
        with patch.object(sync, "_do_llm_extraction", side_effect=AssertionError("reader called")):
            for entry in (lambda: sync.read_new_document(dev, doc),
                          lambda: sync.sync_development(dev, changed_only=True,
                                                        image_caption_limit=0)):
                self.conn.execute("DELETE FROM extracted")
                self.conn.commit()
                entry()
                saved = reads.matching_extraction(doc)
                self.assertIsNotNone(saved)
                self.assertEqual(saved["data"], payload)
                self.assertEqual(saved["model"], "fixture")
            self.assertEqual(sync.read_new_document(dev, self.doc("unknown")), (False, None))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM extraction_versions").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0], 0)

    def test_alternate_id_archive_requires_current_public_compatible_donor(self):
        self.doc("donor", role="brochure")
        target = self.doc("target", role="brochure")
        self.conn.execute(
            """INSERT INTO extraction_versions
               (dev_slug,drive_file_id,doc_type,document_hash,data_json,model,extractor_version,created_at)
               VALUES('dev','donor','brochure','one',?,'fixture','v1','now')""",
            (json.dumps({"property_details": [{"en": "Public fact"}]}),))
        self.conn.commit()
        self.assertFalse(reads.claim(target))
        self.assertEqual(reads.matching_extraction(target)["data"]["property_details"][0]["en"],
                         "Public fact")
        self.conn.execute("DELETE FROM extracted WHERE drive_file_id='target'")
        self.conn.commit()
        db.set_document_public_visibility("dev", "donor", False)
        reads.replay(target)
        self.assertIsNone(reads.matching_extraction(target))
        db.set_document_public_visibility("dev", "donor", True)
        reads.replay(target)
        self.assertEqual(reads.matching_extraction(target)["data"]["property_details"][0]["en"],
                         "Public fact")
        self.conn.execute("DELETE FROM extracted WHERE drive_file_id='target'")
        self.conn.execute("UPDATE documents SET doc_type_override='technical_specs' "
                          "WHERE drive_file_id='donor'")
        self.conn.commit()
        reads.replay(target)
        self.assertIsNone(reads.matching_extraction(target))

    def test_developer_narrative_donor_cannot_restore_listing_alias(self):
        donor = self.doc("company-portfolio")
        target = self.doc("listing-copy")
        self.conn.execute(
            "UPDATE documents SET relevance='developer' WHERE drive_file_id=?",
            (donor["drive_file_id"],),
        )
        developer_data = {"company": "Developer profile", "projects": ["Other project"]}
        self.conn.execute(
            """INSERT INTO extraction_versions
               (dev_slug,drive_file_id,doc_type,document_hash,data_json,model,
                extractor_version,created_at)
               VALUES('dev','company-portfolio','brochure','one',?,'fixture','v1','now')""",
            (json.dumps(developer_data),),
        )
        self.conn.commit()

        # The existing archive protects these bytes even when its scope
        # makes it ineligible to restore this listing's brochure.
        self.assertFalse(reads.claim(target))
        self.assertIsNone(reads.matching_extraction(target))
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM extraction_versions").fetchone()[0],
            1,
        )

        # The live recipient verdict wins over the caller's stale snapshot.
        db.update_document_relevance("dev", "listing-copy", "developer")
        self.assertFalse(reads.claim(target))
        self.assertEqual(reads.matching_extraction(target)["data"], developer_data)
        self.conn.execute("DELETE FROM extracted WHERE drive_file_id='listing-copy'")
        self.conn.commit()
        db.update_document_relevance("dev", "listing-copy", "listing")

        # A public listing-role sibling with identical bytes remains a valid
        # donor, and replay still makes no reader reservation.
        self.doc("listing-sibling")
        db.update_document_relevance("dev", "listing-sibling", "listing")
        listing_data = {"property_details": [{"en": "Pool", "es": "Alberca"}]}
        self.conn.execute(
            """INSERT INTO extraction_versions
               (dev_slug,drive_file_id,doc_type,document_hash,data_json,model,
                extractor_version,created_at)
               VALUES('dev','listing-sibling','brochure','one',?,'fixture','v2','later')""",
            (json.dumps(listing_data),),
        )
        self.conn.commit()
        self.assertFalse(reads.claim(target))
        self.assertEqual(reads.matching_extraction(target)["data"], listing_data)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM extraction_versions").fetchone()[0],
            2,
        )

    def test_narrative_replay_prefers_own_archive_and_holds_disagreeing_donors(self):
        def archive(fid, facts, model="fixture", reader="v1"):
            self.conn.execute(
                """INSERT INTO extraction_versions
                   (dev_slug,drive_file_id,doc_type,document_hash,data_json,model,
                    extractor_version,created_at)
                   VALUES('dev',?,'brochure','one',?,?,?,'now')""",
                (fid, json.dumps({"facts": facts}), model, reader))
            self.conn.commit()

        own = self.doc("a")
        self.doc("b")
        target = self.doc("target")
        exact = {"units": 4, "amenities": ["pool"]}
        archive("a", exact, "own-model", "reader-3")
        archive("b", {"units": 9, "amenities": ["pool"]})
        archive("b", {"units": 4}, "source_rules", "source_rules")
        with patch.object(sync, "_do_llm_extraction",
                          side_effect=AssertionError("replay must not call reader")):
            self.assertEqual(sync.read_new_document({"slug": "dev"}, own), (False, None))
            self.assertEqual(sync.read_new_document({"slug": "dev"}, target), (False, None))
        saved = reads.matching_extraction(own)
        self.assertEqual(saved["data"], {"facts": exact})
        self.assertEqual((saved["model"], saved["extractor_version"]), ("own-model", "reader-3"))
        self.assertIsNone(reads.matching_extraction(target))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM document_read_requests").fetchone()[0], 0)

        # An older conflicting reading of the same donor is history. The
        # still-current payload can be reused independent of JSON key order.
        archive("b", {"amenities": ["pool"], "units": 4}, reader="v2")
        self.assertFalse(reads.claim(target))
        self.assertEqual(reads.matching_extraction(target)["data"], {"facts": exact})

    def test_scoped_timestamps_and_no_identity(self):
        doc = self.doc(digest=None)
        self.assertTrue(reads.claim(doc))
        self.assertTrue(reads.claim(self.doc("b", digest=None)))
        self.assertFalse(reads.claim(dict(doc, modified_time=None), force_id="job:2"))
        self.assertFalse(reads.claim(dict(doc, modified_time="yesterday"), force_id="job:2"))
        self.conn.execute("UPDATE documents SET publicly_shareable=0")
        self.conn.commit()
        self.assertFalse(reads.claim(doc, force_id="job:2"))

    def test_legacy_blocks_purchase_but_does_not_become_verified(self):
        doc = self.doc()
        extract_info.store_extraction("dev", "a", "brochure", {}, "source_rules")
        self.assertFalse(reads.known(self.conn, doc))
        self.conn.execute("UPDATE extracted SET model='old', document_hash=NULL")
        self.conn.commit()
        self.assertFalse(reads.claim(doc))
        self.assertIsNone(reads.matching_extraction(doc))

    def test_legacy_attempts_include_unknown_charges_and_copies_until_source_changes(self):
        doc = self.doc(role="price_list")
        db.record_model_call(called_at="2026-12-13", purpose="price_list", ref="a", ok=0)
        self.assertFalse(reads.claim(doc))
        self.assertFalse(reads.claim(self.doc("b", slug="other")))
        changed = dict(doc, md5="new", modified_time="2026-12-14")
        db.upsert_document(changed)
        self.assertTrue(reads.claim(changed))
        for purpose in ("developer_cv", "document", "document_facts"):
            unknown = dict(doc, drive_file_id=purpose, md5=purpose, modified_time=None)
            db.upsert_document(unknown)
            db.record_model_call(purpose=purpose, ref=purpose, ok=0)
            self.assertFalse(reads.claim(unknown))

    def test_category_change_does_not_relabel_or_repurchase_an_extraction(self):
        self.doc()
        extract_info.store_extraction("dev", "a", "brochure", {"developer_name": "Fixture Builder"}, "test")
        self.assertTrue(developer_entity.name_from_extractions("dev"))
        changed, = db.set_document_type_overrides("dev", [dict(drive_file_id="a", doc_type="technical_specs")])
        self.assertFalse(reads.claim(changed))
        self.assertIsNone(reads.matching_extraction(changed))
        self.assertIsNone(developer_entity.name_from_extractions("dev"))
        self.assertEqual(extract_info.get_extraction("dev", "a")["doc_type"], "brochure")

    def test_rebuild_keeps_each_developments_own_cv_and_withholds_changed_sources(self):
        for slug in ("first", "second"):
            db.insert_development({"slug": slug, "name": slug}, lifecycle_state="active",
                                  canonical_source="test")
            doc = self.doc(slug, slug, "developer_profile", slug)
            db.save_developer_cv_read(dev_slug=slug, drive_file_id=slug, document_name="CV.pdf",
                                      payload=dict(company_name="Fixture Builder", content_key=reads.key(doc)),
                                      prompt_version="old")
            self.assertFalse(reads.claim(doc))
        developer_entity.rebuild(apply=True, logger=lambda _: None)
        for slug in ("first", "second"):
            link = developer_entity.current_link(slug)
            self.assertEqual(json.loads(link["evidence_json"])["drive_file_id"], slug)
        self.doc("first", "changed", "developer_profile", "first")
        developer_entity.rebuild(apply=True, logger=lambda _: None)
        self.assertFalse(developer_entity.current_link("first"))
        self.assertTrue(db.get_development_developer("first"))
        self.assertTrue(developer_entity.current_link("second"))

    def test_external_history_blocks_renamed_content_without_importing_answers(self):
        doc = self.doc()
        improve_drip.save_ledger({"facts|old|b": dict(md5="one", day="2026-01-01",
                                  outcome="provider_failure", attempts=1, cost=0)})
        self.assertFalse(reads.claim(doc))
        new = self.doc(digest="two")
        marker = reads.recovery_marker(self.root / "reports" / "susi-readings", "two")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertFalse(reads.claim(new))
        self.assertIsNone(reads.matching_extraction(new))
        improve_drip._ledger_path().unlink()
        with self.assertRaises(improve_drip.LedgerError):
            reads.reserve(self.doc(digest="three"))

    def price(self, **extra):
        doc = self.doc(role="price_list")
        raw = price_sqm.encode_type_ranges(dict(
            reader="text@old", currency="USD", type_ranges={"studio": {"min_price": 100}},
            **extra))
        db.capture_price_sqm_history("dev", "Dev", "a", None, None, "USD", {"studio": 10},
                                     source_md5="one", type_ranges_json=raw, units_json="[]")
        return doc

    def test_remap_holds_replay_until_matching_reconciliation(self):
        db.upsert_development({"slug": "dev", "name": "Dev", "drive_folder_id": "old"})
        own = self.price()
        target = self.doc("target", role="price_list")
        db.add_drive_mapping("dev", "old", "url-old", is_current=True,
                             mapping_state="verified", folder_kind="development_root")
        new = db.add_drive_mapping("dev", "new", "url-new")
        db.promote_drive_mapping(new["id"], verified_by="test")
        dev = {"slug": "dev", "name": "Dev"}
        self.assertEqual(sync.read_new_document(dev, target), (False, None))
        self.assertIsNone(db.get_price_sqm("dev", "target"))
        self.assertFalse(reads.current(own))
        self.assertFalse(db.finish_remap("dev", new["revision"] - 1))
        self.assertFalse(reads.current(own))
        db.remove_document("dev", "a")
        self.assertTrue(db.finish_remap("dev", new["revision"]))
        self.assertTrue(reads.current(target))
        self.assertEqual(sync.read_new_document(dev, target), (False, None))
        self.assertIsNone(db.get_price_sqm("dev", "target"))
        self.assertTrue(reads.known(self.conn, target))

    def test_price_replay_prefers_exact_history_and_holds_conflicting_copies(self):
        own = self.price()
        self.doc("b", role="price_list")
        target = self.doc("target", role="price_list")
        raw = db.get_price_sqm_history("dev")[0]["type_ranges_json"]
        db.upsert_price_sqm("dev", "b", "USD", {"studio": 20}, source_md5="one",
                            type_ranges_json=raw, units_json="[]")
        self.assertEqual(reads.cached_price(self.conn, own)["studio"], 10)
        self.assertFalse(reads.claim(target))
        self.assertIsNone(db.get_price_sqm("dev", "target"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0], 0)
        db.upsert_price_sqm("dev", "b", "USD", {"studio": 10}, source_md5="one",
                            type_ranges_json=raw, units_json='[{"price":200}]')
        self.assertIsNone(reads.cached_price(self.conn, target))
        db.upsert_price_sqm("dev", "b", "USD", {"studio": 10}, source_md5="one",
                            type_ranges_json=json.dumps(json.loads(raw), indent=2), units_json="[]")
        self.assertFalse(reads.claim(target))
        self.assertEqual(db.get_price_sqm("dev", "target")["studio"], 10)

    def test_price_history_replays_once_suppression_and_expiry_block_copies(self):
        source = dict(self.price(), mime_type="image/png", is_real_estate=0,
                      caption_category="document")
        db.upsert_document(source)
        self.assertTrue(reads.current(source))
        self.assertFalse(reads.claim(self.doc(role="price_list")))
        copy = self.doc("copy", role="price_list")
        self.assertFalse(reads.claim(copy))
        self.assertEqual(db.get_price_sqm("dev", "copy")["studio"], 10)
        self.assertEqual(len(db.get_price_sqm_history("dev")), 1)
        price_sqm.suppress_price_reading("dev", "copy", "one", reason="reviewed")
        self.assertFalse(price_sqm.current_prices("dev").get("groups"))
        another = self.doc("another", role="price_list")
        self.assertFalse(reads.claim(another))
        self.assertIsNone(db.get_price_sqm("dev", "another"))

    def test_developer_relevance_never_replays_or_reads_price_data(self):
        path = self.root / "developer-price.txt"
        path.write_text("Price list USD, studio 40 m2, $100,000")
        source = dict(self.doc(role="price_list"), text_path=str(path), local_path=str(path))
        db.upsert_document(source)
        saved = dict(currency="USD", price_per_sqm={"studio": 2500},
                     price_range="USD 100000", input="text")
        self.assertTrue(reads.reserve(source))
        db.update_document_relevance("dev", "a", "developer")
        self.assertTrue(reads.save_pending(source, saved))
        source = db.get_document_by_drive_id("dev", "a")
        with patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                          side_effect=AssertionError("price provider must not run")) as call:
            self.assertEqual(sync.read_new_document(
                {"slug": "dev", "name": "Fixture"}, source), (False, None))
            sync.sync_development({"slug": "dev", "name": "Fixture"}, changed_only=True)
        call.assert_not_called()
        with patch.object(sync, "store_price_reading",
                          side_effect=AssertionError("ineligible receipt must not apply")) as apply:
            self.assertIsNone(reads.consume_pending(source, lambda *args: apply()))
        apply.assert_not_called()
        self.assertIsNone(db.get_price_sqm("dev", "a"))
        self.assertIsNone(extract_info.get_extraction("dev", "a"))
        pending = self.conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE content_key='md5:one'"
        ).fetchone()
        self.assertEqual(json.loads(pending["pending_json"]), saved)
        with self.assertRaisesRegex(RuntimeError, "Source changed"):
            sync.store_price_reading({"slug": "dev"}, source, saved)
        self.assertFalse(db.is_price_document(source))
        db.update_document_relevance("dev", "a", "listing")
        source = db.get_document_by_drive_id("dev", "a")
        attempted, result = sync.read_new_document({"slug": "dev", "name": "Fixture"}, source)
        self.assertFalse(attempted)
        self.assertEqual({k: result[k] for k in saved}, saved)

    def test_verdict_race_retains_reader_answers_until_listing_verdict_returns(self):
        dev = {"slug": "dev", "name": "Fixture"}
        db.insert_development(dev, lifecycle_state="active", canonical_source="test")
        other = self.connect()
        self.addCleanup(other.close)
        for role, verdict, expected in (
            ("brochure", "review", {"total_units": 7, "amenities": ["pool"]}),
            ("price_list", "mismatch", {"price_per_sqm": {"studio": 2200}, "input": "text"}),
        ):
            with self.subTest(role=role, verdict=verdict):
                fid = f"{role}-{verdict}"
                text = self.root / f"{fid}.txt"
                text.write_text("Fixture source facts.")
                db.upsert_document(dict(self.doc(fid=fid, digest=fid, role=role),
                                        text_path=str(text), local_path=str(text)))

                def source():
                    return db.get_document_by_drive_id("dev", fid)

                def receipt():
                    return self.conn.execute(
                        "SELECT applied,pending_json FROM document_read_requests WHERE content_key=?",
                        (f"md5:{fid}",)).fetchone()

                def change_relevance(value):
                    other.execute("UPDATE documents SET relevance=? WHERE dev_slug='dev' AND drive_file_id=?",
                                  (value, fid))
                    other.commit()

                def answer(*args, **kwargs):
                    change_relevance(verdict)
                    return dict(expected)

                with patch.object(sync.catalog, "effective_document_type", return_value=role), \
                     patch.object(extract_info, "extract_document_info", side_effect=answer) as narrative, \
                     patch.object(price_sqm, "_extract_price_sqm_with_fallback", side_effect=answer) as price:
                    self.assertEqual(sync.read_new_document(dev, source()), (True, None))
                    held = receipt()
                    self.assertEqual(held["applied"], 0)
                    payload = json.loads(held["pending_json"])
                    self.assertEqual({k: payload[k] for k in expected}, expected)
                    self.assertEqual(sync.read_new_document(dev, source()), (False, None))
                    self.assertEqual(tuple(receipt()), tuple(held))
                    self.assertIsNone(extract_info.get_extraction("dev", fid))
                    self.assertIsNone(db.get_price_sqm("dev", fid))

                    change_relevance("listing")
                    text.unlink()
                    attempted, replayed = sync.read_new_document(dev, source())
                    self.assertFalse(attempted)
                    self.assertEqual({k: replayed[k] for k in expected}, expected)
                    self.assertEqual(tuple(receipt()), (1, None))
                    self.assertEqual(sync.read_new_document(dev, source()), (False, None))
                    self.assertEqual((narrative.call_count, price.call_count),
                                     (1, 0) if role == "brochure" else (0, 1))

    def test_save_pending_rejects_private_changed_version_role_and_remap(self):
        self.assertTrue(reads.reserve(self.doc()))
        source = db.get_document_by_drive_id("dev", "a")
        other = self.connect()
        self.addCleanup(other.close)
        for assignment in ("publicly_shareable=0,relevance='review'", "md5='changed'",
                           "doc_type_override='technical_specs'"):
            with self.subTest(assignment=assignment):
                other.execute(f"UPDATE documents SET {assignment} WHERE dev_slug='dev' AND drive_file_id='a'")
                other.commit()
                self.assertFalse(reads.save_pending(source, {"total_units": 1}))
                other.execute("UPDATE documents SET publicly_shareable=1,relevance='review',"
                              "md5='one',doc_type_override=NULL WHERE dev_slug='dev' AND drive_file_id='a'")
                other.commit()
        with patch.object(db, "remap_pending", return_value=True):
            self.assertFalse(reads.save_pending(source, {"total_units": 1}))

    def test_developer_verdict_blocks_compatible_price_donor(self):
        donor = self.price()
        db.update_document_relevance("dev", "a", "developer")
        target = self.doc("target", "one", "price_list")
        self.assertIsNone(reads.cached_price(self.conn, target))
        reads.replay(target)
        self.assertIsNone(db.get_price_sqm("dev", "target"))

    def test_review_holds_prices_and_replay_without_erasing_history(self):
        source = self.price()
        db.update_document_relevance("dev", "a", "review")
        self.assertFalse(reads.current(source))
        self.assertFalse(db.price_sqm_candidates("dev"))
        self.assertFalse(db.price_sqm_candidates("dev", history=True))
        copy = self.doc("copy", role="price_list")
        self.assertFalse(reads.claim(copy))
        self.assertIsNone(db.get_price_sqm("dev", "copy"))
        db.update_document_relevance("dev", "a", "listing")
        self.assertFalse(reads.claim(copy))
        self.assertEqual(db.get_price_sqm("dev", "copy")["studio"], 10)

    def test_private_prices_cannot_supply_current_or_historical_values(self):
        source = self.price()
        self.assertFalse(reads.claim(source))
        self.assertTrue(db.price_sqm_candidates("dev"))
        db.set_document_public_visibility("dev", "a", False)
        self.assertEqual(db.price_documents("dev"), [])
        self.assertEqual(db.price_sqm_candidates("dev"), [])
        self.assertEqual(db.price_sqm_candidates("dev", history=True), [])
        self.assertEqual(len(db.get_price_sqm_history("dev")), 1)
        copy = self.doc("copy", role="price_list")
        self.assertFalse(reads.claim(copy))
        self.assertIsNone(db.get_price_sqm("dev", "copy"))

    def test_expired_price_history_cannot_supply_copies(self):
        self.price()
        another = self.doc("another", role="price_list")
        self.conn.execute("DELETE FROM source_suppressions")
        self.conn.execute("DELETE FROM price_sqm")
        self.conn.execute("UPDATE price_sqm_history SET expired_at='2026-12-25'")
        self.conn.commit()
        self.assertFalse(reads.claim(another))
        self.assertIsNone(db.get_price_sqm("dev", "another"))

    def test_unclear_colour_status_never_served_replayed_or_scored(self):
        doc = self.price(status_needs_image=True)
        row = db.get_price_sqm_history("dev")[0]
        db.upsert_price_sqm("dev", "a", "USD", {"studio": 10},
                            source_md5="one", type_ranges_json=row["type_ranges_json"])
        prices, inventory = price_sqm.listing_prices("dev", today=date(2026, 12, 23))
        self.assertFalse(inventory)
        self.assertFalse(prices.get("groups"))
        self.assertTrue(price_sqm.history_withheld("dev"))
        self.assertIsNone(reads.cached_price(self.conn, doc))
        spec = spec_from_file_location("score", Path(__file__).resolve().parents[1] /
                                       "scripts" / "score_price_reader.py")
        scorer = module_from_spec(spec)
        spec.loader.exec_module(scorer)
        entry = scorer.run_document(dict(doc, types=[{"type": "studio", "min_price": 100}]),
                                    doc, self.conn)
        self.assertTrue(entry["error"])
        self.assertEqual(entry["calls"], 0)
        self.assertEqual(scorer.summarize([entry])["missing_types"], 1)
