from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mcp_server import config, db, image_caption, improve_drip


class CaptionFallbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        state = mock.patch.object(improve_drip, "STATE_DIR", self.root / "improve")
        state.start()
        self.addCleanup(state.stop)
        self.conn = sqlite3.connect(self.root / "catalog.db")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.db_patch = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.data_patch = mock.patch.object(config, "DATA_DIR", self.root)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)
        self.storage_patch = mock.patch.object(config, "STORAGE_DIR", self.root / "storage")
        self.storage_patch.start()
        self.addCleanup(self.storage_patch.stop)
        self.vision_patch = mock.patch.object(config, "VISION_API_KEY", "fake")
        self.vision_patch.start()
        self.addCleanup(self.vision_patch.stop)
        db.init_db()
        db.insert_development(
            {"slug": "dev", "name": "Dev"}, lifecycle_state="active",
            canonical_source="test",
        )
        self.conn.execute("UPDATE developments SET drive_folder_id='root-1' WHERE slug='dev'")
        self.conn.commit()
        self.payload = b"fake image bytes"
        self.file = {
            "id": "photo-1",
            "name": "pool.jpg",
            "path": "Gallery/pool.jpg",
            "mimeType": "image/jpeg",
            "md5Checksum": hashlib.md5(self.payload).hexdigest(),
            "modifiedTime": "2027-01-01T00:00:00Z",
        }
        self.drive = mock.Mock()
        self.drive.list_folder_snapshot.return_value = SimpleNamespace(
            status="complete", files=[self.file],
        )

        def download(_file, path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.payload)
            return path

        self.drive.download_file.side_effect = download

    def run_fallback(self, classify, compressor=None, max_to_try=12):
        with (
            mock.patch("mcp_server.drive.list_folder_snapshot",
                       self.drive.list_folder_snapshot),
            mock.patch("mcp_server.drive.download_file", self.drive.download_file),
            mock.patch("mcp_server.classifier.classify_file", return_value="image"),
            mock.patch("mcp_server.image_compressor.compress_image",
                       compressor or mock.Mock(return_value=None)),
            mock.patch.object(image_caption, "classify_image", side_effect=classify),
        ):
            return image_caption.find_better_images("dev", max_to_try=max_to_try)

    def test_timeout_reservation_prevents_a_second_classification_attempt(self):
        timeout_classifier = mock.Mock(side_effect=TimeoutError("provider timeout"))
        self.assertEqual(self.run_fallback(timeout_classifier), 0)
        timeout_classifier.assert_called_once()

        second_classifier = mock.Mock(return_value={
            "category": "exterior",
            "caption": "building exterior",
            "is_real_estate": True,
        })
        result = self.run_fallback(second_classifier)
        self.assertEqual(result, 0)
        second_classifier.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_bad_original_checksum_skips_compression_and_classification(self):
        self.file["md5Checksum"] = "bad-checksum"
        compressor = mock.Mock(return_value=None)
        classify = mock.Mock(return_value={
            "category": "exterior", "caption": "building exterior", "is_real_estate": True,
        })

        self.assertEqual(self.run_fallback(classify, compressor), 0)
        compressor.assert_not_called()
        classify.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_distinct_originals_with_same_compressed_bytes_share_timeout_reservation(self):
        payloads = {"photo-1": b"original one", "photo-2": b"other original"}
        files = []
        for index, (file_id, payload) in enumerate(payloads.items(), start=1):
            files.append({
                "id": file_id, "name": f"pool-{index}.jpg", "path": f"Gallery/pool-{index}.jpg",
                "mimeType": "image/jpeg", "md5Checksum": hashlib.md5(payload).hexdigest(),
                "modifiedTime": f"2027-01-0{index}T00:00:00Z",
            })
        self.drive.list_folder_snapshot.return_value = SimpleNamespace(status="complete", files=files)

        def download(file, path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payloads[file["id"]])
            return path

        self.drive.download_file.side_effect = download

        def compress(_source, destination):
            destination.write_bytes(b"shared compressed bytes")
            return destination

        classify = mock.Mock(side_effect=TimeoutError("provider timeout"))
        self.assertEqual(self.run_fallback(classify, mock.Mock(side_effect=compress)), 0)
        classify.assert_called_once()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_invalid_checksum_does_not_consume_single_attempt_budget(self):
        payloads = {
            "invalid": b"corrupt original",
            "valid-1": b"first valid original",
            "valid-2": b"second valid original",
        }
        files = [
            {
                "id": file_id,
                "name": f"pool-{index}.jpg",
                "path": f"Gallery/pool-{index}.jpg",
                "mimeType": "image/jpeg",
                "md5Checksum": (
                    "wrong-checksum" if file_id == "invalid"
                    else hashlib.md5(payload).hexdigest()
                ),
                "modifiedTime": f"2027-01-0{index}T00:00:00Z",
            }
            for index, (file_id, payload) in enumerate(payloads.items(), start=1)
        ]
        self.drive.list_folder_snapshot.return_value = SimpleNamespace(
            status="complete", files=files,
        )
        downloaded = []

        def download(file, path):
            downloaded.append(file["id"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payloads[file["id"]])
            return path

        self.drive.download_file.side_effect = download
        compressed = []

        def compress(source, destination):
            data = source.read_bytes()
            output = b"derivative:" + data
            compressed.append(output)
            destination.write_bytes(output)
            return destination

        classify = mock.Mock(side_effect=TimeoutError("provider timeout"))
        self.assertEqual(
            self.run_fallback(classify, mock.Mock(side_effect=compress), max_to_try=1),
            0,
        )
        self.assertEqual(downloaded, ["invalid", "valid-1"])
        self.assertEqual(compressed, [b"derivative:" + payloads["valid-1"]])
        classify.assert_called_once()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_fallback_holds_writer_lock_between_final_check_and_insert(self):
        original = db.upsert_document
        def insert(doc):
            with sqlite3.connect(self.root / "catalog.db", timeout=0) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("UPDATE developments SET drive_folder_id='changed'")
            original(doc)

        result = {"category": "exterior", "caption": "Pool", "is_real_estate": True}
        with mock.patch.object(db, "upsert_document", side_effect=insert):
            self.assertEqual(self.run_fallback(lambda *a, **kw: result), 1)
        self.assertEqual(db.get_document_by_drive_id("dev", "photo-1")["caption"], "Pool")

    def test_changed_root_during_classification_prevents_attachment(self):
        def classify(*_args, **_kwargs):
            self.conn.execute(
                "UPDATE developments SET drive_folder_id='root-2' WHERE slug='dev'"
            )
            self.conn.commit()
            return {
                "category": "exterior", "caption": "building exterior", "is_real_estate": True,
            }

        self.assertEqual(self.run_fallback(classify), 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_stale_cached_event_caption_does_not_flag_replacement(self):
        image = self.root / "replacement.jpg"
        image.write_bytes(b"new property image bytes")
        replacement_md5 = hashlib.md5(image.read_bytes()).hexdigest()
        db.upsert_document({
            "dev_slug": "dev",
            "drive_file_id": "photo-1",
            "drive_name": "replacement.jpg",
            "doc_type": "photo",
            "mime_type": "image/jpeg",
            "md5": replacement_md5,
            "local_path": str(image),
            "caption": "Valid property caption",
            "caption_category": "interior",
            "is_real_estate": True,
        })
        replacement = db.get_document_by_drive_id("dev", "photo-1")
        stale = dict(
            replacement,
            md5=self.file["md5Checksum"],
            local_path=str(self.root / "old-event.jpg"),
            caption="Person speaking at an event",
            caption_category="other",
            is_real_estate=1,
        )
        classify = mock.Mock()
        with mock.patch.object(config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(db, "get_documents", return_value=[stale]), \
             mock.patch.object(image_caption, "classify_image", classify), \
             mock.patch.object(image_caption, "find_better_images") as fallback:
            count = image_caption.caption_development_images("dev")

        current = db.get_document_by_drive_id("dev", "photo-1")
        self.assertEqual(count, 0)
        self.assertEqual(current["md5"], replacement_md5)
        self.assertEqual(current["caption"], "Valid property caption")
        self.assertEqual(current["caption_category"], "interior")
        self.assertEqual(current["is_real_estate"], 1)
        classify.assert_not_called()
        fallback.assert_not_called()
