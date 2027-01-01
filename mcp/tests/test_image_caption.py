# -*- coding: utf-8 -*-
"""Tests for image captioning + non-real-estate fallback.

Covers:
  - is_real_estate_image: decides whether a vision classification is a real
    property photo (uses is_real_estate flag, falls back to category).
  - find_better_images: when a dev's gallery has non-real-estate images, looks
    in OTHER folders (skipping the wrong folder) for real property photos.
"""
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, image_caption, improve_drip  # noqa: E402
from mcp_server import classifier, drive, image_compressor  # noqa: E402
from mcp_server.drive import DriveSnapshot  # noqa: E402


def _snapshot(files):
    return DriveSnapshot(
        status="complete", folder_id="folder-1", folder_name="Test Dev",
        files=files, subfolders=[],
    )


class IsRealEstateImageTest(unittest.TestCase):
    def test_none_is_real_estate(self):
        # Unknown (failed call) — don't reject.
        self.assertTrue(image_caption.is_real_estate_image(None))

    def test_explicit_flag_true(self):
        self.assertTrue(image_caption.is_real_estate_image(
            {"is_real_estate": True, "category": "interior"}))

    def test_explicit_flag_false(self):
        self.assertFalse(image_caption.is_real_estate_image(
            {"is_real_estate": False, "category": "other"}))

    def test_category_document_not_real_estate(self):
        self.assertFalse(image_caption.is_real_estate_image(
            {"category": "document"}))

    def test_category_other_not_real_estate(self):
        self.assertFalse(image_caption.is_real_estate_image(
            {"category": "other"}))

    def test_category_interior_is_real_estate(self):
        self.assertTrue(image_caption.is_real_estate_image(
            {"category": "interior"}))

    def test_category_amenity_is_real_estate(self):
        self.assertTrue(image_caption.is_real_estate_image(
            {"category": "amenity"}))

    def test_event_caption_overrides_flag(self):
        """A caption describing a person/event forces is_real_estate=false even
        when the vision model wrongly set the flag true (Alux 33 case)."""
        for caption in [
            "Man speaking into microphone at outdoor event",
            "Outdoor event space with stage and speakers",
            "Outdoor presentation with speaker and audience",
            "Man speaking at outdoor event near food truck",
        ]:
            self.assertFalse(image_caption.is_real_estate_image(
                {"caption": caption, "category": "exterior", "is_real_estate": True}),
                caption)

    def test_property_caption_stays_real_estate(self):
        """Captions describing the property itself remain real estate."""
        for caption in [
            "Rooftop pool with lounge chairs and ocean view",
            "Modern architectural view with spiral staircase",
            "Master bedroom with king bed and natural light",
        ]:
            self.assertTrue(image_caption.is_real_estate_image(
                {"caption": caption, "category": "interior", "is_real_estate": True}),
                caption)

    def test_clear_room_caption_overrides_false_vision_flag(self):
        for category, caption in (
            ("showroom", "Staged bathroom with black vessel sink and backlit mirror"),
            ("showroom", "Staged bedroom with woven lamp and open shower niche"),
            ("interior", "Finished bedroom with adjacent toilet alcove and kitchenette"),
        ):
            self.assertTrue(image_caption.is_real_estate_image({
                "caption": caption, "category": category, "is_real_estate": False,
            }), caption)

    def test_stage_and_dj_substrings_do_not_false_flag_property_captions(self):
        self.assertFalse(image_caption._caption_is_non_real_estate(
            "Staged bathroom with sink and mirror"
        ))
        self.assertFalse(image_caption._caption_is_non_real_estate(
            "Finished bedroom adjacent to kitchenette"
        ))
        self.assertTrue(image_caption._caption_is_non_real_estate(
            "Speaker on stage at a crowded event"
        ))


class CaptionDevelopmentImagesTest(unittest.TestCase):
    """caption_development_images must classify (not just caption) and FLAG
    non-real-estate images so they're excluded from the gallery (Alux 33 case:
    event photos were captioned but stayed in the gallery)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = sqlite3.connect(self.root / "catalog.db")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.get_conn_patch = mock.patch.object(db, "get_conn", return_value=self.conn)
        self.data_patch = mock.patch.object(config, "DATA_DIR", self.root / "data")
        self.state_patch = mock.patch.object(improve_drip, "STATE_DIR", self.root / "improve")
        self.get_conn_patch.start()
        self.data_patch.start()
        self.state_patch.start()
        self.addCleanup(self.get_conn_patch.stop)
        self.addCleanup(self.data_patch.stop)
        self.addCleanup(self.state_patch.stop)
        db.init_db()
        self.conn.execute(
            """INSERT INTO developments
               (slug, name, created_at, updated_at)
               VALUES ('test-dev', 'Test Dev', '2026-01-01', '2026-01-01')""")
        self.conn.commit()

    def _insert_local_image(self, file_id, *, publicly_shareable=True, relevance=None,
                            color=(12, 34, 56)):
        # Real local bytes and matching Drive MD5 keep this on the normal DB path.
        image = self.root / f"{file_id}.jpg"
        Image.new("RGB", (1, 1), color=color).save(image, format="JPEG")
        db.upsert_document({
            "dev_slug": "test-dev", "drive_file_id": file_id,
            "drive_name": f"{file_id}.jpg", "doc_type": "photo",
            "mime_type": "image/jpeg", "md5": hashlib.md5(image.read_bytes()).hexdigest(),
            "local_path": str(image),
        })
        if not publicly_shareable:
            db.set_document_public_visibility("test-dev", file_id, False)
        if relevance is not None:
            db.update_document_relevance("test-dev", file_id, relevance)
        return image

    def test_failed_classification_is_not_attempted_again(self):
        image = self._insert_local_image("timeout")
        self.assertTrue(image.is_file())
        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", return_value=None) as classify:
            self.assertEqual(image_caption.caption_development_images("test-dev"), 0)
            self.assertEqual(image_caption.caption_development_images("test-dev"), 0)
        classify.assert_called_once()

    def test_max_images_limits_attempts_after_held_image_and_failed_classification(self):
        self._insert_local_image("a-held", publicly_shareable=False)
        self._insert_local_image("b-fails")
        self._insert_local_image("c-untouched", color=(78, 90, 123))
        failed = db.get_document_by_drive_id("test-dev", "b-fails")
        untouched = db.get_document_by_drive_id("test-dev", "c-untouched")
        self.assertNotEqual(failed["md5"], untouched["md5"])

        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", return_value=None) as classify:
            self.assertEqual(
                image_caption.caption_development_images("test-dev", max_images=1), 0
            )

        classify.assert_called_once()
        self.assertEqual(Path(classify.call_args.args[0]).name, "b-fails.jpg")
        for file_id in ("a-held", "b-fails", "c-untouched"):
            self.assertIsNone(
                db.get_document_by_drive_id("test-dev", file_id)["caption"]
            )

    def test_non_real_estate_result_at_max_images_skips_fallback(self):
        self._insert_local_image("a-non-real-estate")
        self._insert_local_image("b-untouched", color=(78, 90, 123))
        result = {
            "category": "other",
            "caption": "Person speaking at an event",
            "is_real_estate": False,
        }
        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", return_value=result), \
             mock.patch.object(image_caption, "find_better_images") as fallback:
            self.assertEqual(
                image_caption.caption_development_images("test-dev", max_images=1), 1
            )

        fallback.assert_not_called()
        self.assertEqual(
            db.get_document_by_drive_id("test-dev", "a-non-real-estate")["caption"],
            "Person speaking at an event",
        )
        self.assertIsNone(
            db.get_document_by_drive_id("test-dev", "b-untouched")["caption"]
        )

    def test_concurrent_caption_update_survives_non_real_estate_callback(self):
        self._insert_local_image("concurrent-caption")

        def classify(_path, **_kwargs):
            db.update_document_caption(
                "test-dev", "concurrent-caption", "interior", "Concurrent room caption"
            )
            db.update_document_real_estate("test-dev", "concurrent-caption", True)
            return {
                "category": "other",
                "caption": "Unrelated event image",
                "is_real_estate": False,
            }

        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", side_effect=classify):
            count = image_caption.caption_development_images("test-dev")

        current = db.get_document_by_drive_id("test-dev", "concurrent-caption")
        self.assertEqual(count, 0)
        self.assertEqual(current["caption"], "Concurrent room caption")
        self.assertEqual(current["caption_category"], "interior")
        self.assertEqual(current["is_real_estate"], 1)

    def test_development_root_change_during_callback_prevents_caption_attachment(self):
        self._insert_local_image("root-changed")

        def classify(_path, **_kwargs):
            self.conn.execute(
                "UPDATE developments SET drive_folder_id='new-root' WHERE slug='test-dev'"
            )
            self.conn.commit()
            return {
                "category": "other",
                "caption": "Event photo",
                "is_real_estate": False,
            }

        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", side_effect=classify):
            count = image_caption.caption_development_images("test-dev")

        current = db.get_document_by_drive_id("test-dev", "root-changed")
        self.assertEqual(count, 0)
        self.assertIsNone(current["caption"])
        self.assertIsNone(current["caption_category"])
        self.assertNotEqual(current["is_real_estate"], 0)

    def test_successful_classification_attaches_caption(self):
        self._insert_local_image("success")
        result = {"category": "interior", "caption": "Bright living room",
                  "is_real_estate": True}
        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", return_value=result) as classify:
            self.assertEqual(image_caption.caption_development_images("test-dev"), 1)
        classify.assert_called_once()
        saved = db.get_document_by_drive_id("test-dev", "success")
        self.assertEqual(saved["caption"], "Bright living room")
        self.assertEqual(saved["caption_category"], "interior")

    def _assert_source_change_prevents_attachment(self, file_id, change):
        image = self._insert_local_image(file_id)

        def change_source(_path, *, raw=None):
            if change == "md5":
                self.conn.execute(
                    "UPDATE documents SET md5=? WHERE dev_slug=? AND drive_file_id=?",
                    ("changed-source-md5", "test-dev", file_id))
            else:
                db.update_document_relevance("test-dev", file_id, "review")
            self.conn.commit()
            return {"category": "interior", "caption": "Should not attach",
                    "is_real_estate": True}

        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image",
                               side_effect=change_source) as classify:
            self.assertEqual(image_caption.caption_development_images("test-dev"), 0)
        self.assertTrue(image.is_file())
        classify.assert_called_once()
        saved = db.get_document_by_drive_id("test-dev", file_id)
        self.assertIsNone(saved["caption"])

    def test_changed_md5_during_classification_prevents_attachment(self):
        self._assert_source_change_prevents_attachment("changed-md5", "md5")

    def test_dispute_during_classification_prevents_attachment(self):
        self._assert_source_change_prevents_attachment("changed-relevance", "relevance")

    def test_private_and_disputed_images_do_not_invoke_classifier(self):
        private = self._insert_local_image("private", publicly_shareable=False)
        disputed = self._insert_local_image("disputed", relevance="review")
        self.assertTrue(private.is_file())
        self.assertTrue(disputed.is_file())
        with mock.patch.object(image_caption.config, "VISION_API_KEY", "fake"), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_ENABLED", True), \
             mock.patch.object(image_caption.config, "IMAGE_CAPTION_MAX", 10), \
             mock.patch.object(image_caption, "classify_image", return_value=None) as classify:
            self.assertEqual(image_caption.caption_development_images("test-dev"), 0)
        classify.assert_not_called()

    def test_incomplete_response_never_retries_inside_a_reservation(self):
        for answer in ((None, "length"), ("{", "stop"), ("{}", "length")):
            with mock.patch.object(image_caption.extractor, "chat_completion",
                                   return_value=answer) as provider:
                self.assertIsNone(image_caption._vision_json([]))
                provider.assert_called_once()

    def test_flags_non_real_estate_image(self):
        slug = "test-dev"
        self._insert_local_image("e1")
        with mock.patch.object(image_caption, "config") as mcfg, \
             mock.patch.object(image_caption, "_classify_once",
                               return_value={"category": "other",
                                             "caption": "Man speaking into microphone at outdoor event",
                                             "is_real_estate": True}), \
             mock.patch.object(image_caption, "find_better_images",
                               return_value=0) as fbi:
            mcfg.IMAGE_CAPTION_ENABLED = True
            mcfg.IMAGE_CAPTION_MAX = 10
            n = image_caption.caption_development_images(slug)
        self.assertEqual(n, 1)
        saved = db.get_document_by_drive_id(slug, "e1")
        self.assertEqual(saved["caption_category"], "other")
        self.assertEqual(saved["is_real_estate"], 0)
        fbi.assert_called_once()

    def test_keeps_real_estate_image(self):
        slug = "test-dev"
        self._insert_local_image("p1")
        with mock.patch.object(image_caption, "config") as mcfg, \
             mock.patch.object(image_caption, "_classify_once",
                               return_value={"category": "amenity",
                                             "caption": "Rooftop pool with ocean view",
                                             "is_real_estate": True}), \
             mock.patch.object(image_caption, "find_better_images") as fbi:
            mcfg.IMAGE_CAPTION_ENABLED = True
            mcfg.IMAGE_CAPTION_MAX = 10
            n = image_caption.caption_development_images(slug)
        self.assertEqual(n, 1)
        saved = db.get_document_by_drive_id(slug, "p1")
        self.assertEqual(saved["caption"], "Rooftop pool with ocean view")
        self.assertEqual(saved["is_real_estate"], 1)
        fbi.assert_not_called()

    def test_restores_a_room_photo_misflagged_non_real_estate(self):
        slug = "test-dev"
        self._insert_local_image("bath-1")
        db.update_document_caption(slug, "bath-1", "showroom", "Staged bathroom with black vessel sink")
        db.update_document_real_estate(slug, "bath-1", False)
        with mock.patch.object(image_caption, "config") as mcfg, \
             mock.patch.object(image_caption, "classify_image") as classify, \
             mock.patch.object(image_caption, "find_better_images") as fallback:
            mcfg.IMAGE_CAPTION_ENABLED = True
            mcfg.IMAGE_CAPTION_MAX = 10
            count = image_caption.caption_development_images(slug)
        self.assertEqual(count, 0)
        self.assertEqual(db.get_document_by_drive_id(slug, "bath-1")["is_real_estate"], 1)
        classify.assert_not_called()
        fallback.assert_not_called()


class FindBetterImagesTest(unittest.TestCase):
    def _dev(self, slug="test-dev", folder="folder-1"):
        return {"slug": slug, "name": "Test Dev", "drive_folder_id": folder}

    def test_skips_wrong_folder_and_finds_other(self):
        """A folder that produced non-real-estate images is skipped; images
        from other folders are tried and real-estate ones kept."""
        slug = "test-dev"
        files = [
            # Wrong folder — a person speaking (already flagged non-real-estate).
            {"id": "bad1", "name": "guy_speaking.jpg", "path": "MARKETING/VIDEOS/guy_speaking.jpg",
             "mimeType": "image/jpeg", "md5Checksum": "a", "modifiedTime": "t"},
            # Good folder — real property photos.
            {"id": "good1", "name": "pool.jpg", "path": "FOTOS/pool.jpg",
             "mimeType": "image/jpeg", "md5Checksum": hashlib.md5(b"img").hexdigest(), "modifiedTime": "t"},
            {"id": "good2", "name": "bedroom.jpg", "path": "FOTOS/bedroom.jpg",
             "mimeType": "image/jpeg", "md5Checksum": hashlib.md5(b"img").hexdigest(), "modifiedTime": "t"},
        ]
        # Existing docs: one non-real-estate image from the wrong folder.
        existing_docs = [
            {"drive_file_id": "bad1", "drive_path": "MARKETING/VIDEOS/guy_speaking.jpg",
             "is_real_estate": 0},
        ]
        with mock.patch.object(image_caption.config, "VISION_API_KEY", "llm.env"), \
             mock.patch.object(image_caption.db, "get_development",
                               return_value=self._dev(slug)), \
             mock.patch.object(image_caption.db, "get_documents",
                               return_value=existing_docs), \
             mock.patch.object(drive, "list_folder_snapshot",
                                return_value=_snapshot(files)), \
             mock.patch.object(classifier, "classify_file",
                               return_value="other"), \
             mock.patch.object(classifier, "score_image",
                               return_value=1), \
             mock.patch.object(drive, "download_file",
                               side_effect=lambda f, p: (Path(p).parent.mkdir(parents=True, exist_ok=True), Path(p).write_bytes(b"img"), Path(p))[2]), \
             mock.patch.object(image_compressor, "compress_image",
                               side_effect=lambda src, dst: (dst.parent.mkdir(parents=True, exist_ok=True), dst.write_bytes(b"img"), dst)[2]), \
             mock.patch.object(image_caption.db, "remap_pending", return_value=False), \
             mock.patch.object(image_caption.db, "get_document_by_drive_id", return_value=None), \
             mock.patch.object(image_caption, "_classify_once",
                               side_effect=lambda p, **kw: {"category": "amenity",
                                                      "caption": "pool",
                                                      "is_real_estate": True}), \
             mock.patch.object(image_caption, "_attach_fallback", return_value=True) as upsert:
            added = image_caption.find_better_images(slug)

        self.assertEqual(added, 2)
        # Both good images were ingested; the wrong-folder one was skipped.
        ingested = [c[0][0]["drive_file_id"] for c in upsert.call_args_list]
        self.assertIn("good1", ingested)
        self.assertIn("good2", ingested)
        self.assertNotIn("bad1", ingested)

    def test_rejects_non_real_estate_from_other_folder(self):
        """Even in a 'good' folder, a non-real-estate image is rejected."""
        slug = "test-dev"
        files = [
            {"id": "g1", "name": "logo.png", "path": "FOTOS/logo.png",
             "mimeType": "image/png", "md5Checksum": hashlib.md5(b"img").hexdigest(), "modifiedTime": "t"},
            {"id": "g2", "name": "pool.jpg", "path": "FOTOS/pool.jpg",
             "mimeType": "image/jpeg", "md5Checksum": hashlib.md5(b"img").hexdigest(), "modifiedTime": "t"},
        ]
        with mock.patch.object(image_caption.db, "get_development",
                               return_value=self._dev(slug)), \
             mock.patch.object(image_caption.db, "get_documents", return_value=[]), \
             mock.patch.object(drive, "list_folder_snapshot",
                                return_value=_snapshot(files)), \
             mock.patch.object(classifier, "classify_file",
                               return_value="other"), \
             mock.patch.object(classifier, "score_image",
                               return_value=1), \
             mock.patch.object(drive, "download_file",
                               side_effect=lambda f, p: (Path(p).parent.mkdir(parents=True, exist_ok=True), Path(p).write_bytes(b"img"), Path(p))[2]), \
             mock.patch.object(image_compressor, "compress_image",
                               side_effect=lambda src, dst: (dst.parent.mkdir(parents=True, exist_ok=True), dst.write_bytes(b"img"), dst)[2]), \
             mock.patch.object(image_caption, "_classify_once",
                               side_effect=lambda p, **kw: {"category": "other",
                                                      "caption": "logo",
                                                      "is_real_estate": False}), \
             mock.patch.object(image_caption.db, "upsert_document") as upsert:
            added = image_caption.find_better_images(slug)

        self.assertEqual(added, 0)
        upsert.assert_not_called()

    def test_no_drive_folder_returns_zero(self):
        with mock.patch.object(image_caption.db, "get_development",
                               return_value={"slug": "x", "drive_folder_id": None}):
            self.assertEqual(image_caption.find_better_images("x"), 0)


if __name__ == "__main__":
    unittest.main()
