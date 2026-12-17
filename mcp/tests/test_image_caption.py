# -*- coding: utf-8 -*-
"""Tests for image captioning + non-real-estate fallback.

Covers:
  - is_real_estate_image: decides whether a vision classification is a real
    property photo (uses is_real_estate flag, falls back to category).
  - find_better_images: when a dev's gallery has non-real-estate images, looks
    in OTHER folders (skipping the wrong folder) for real property photos.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import image_caption  # noqa: E402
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

    def _img_doc(self, fid, name, caption=None):
        return {"drive_file_id": fid, "drive_name": name,
                "local_path": f"/tmp/{fid}.webp", "caption": caption}

    def test_flags_non_real_estate_image(self):
        slug = "test-dev"
        docs = [self._img_doc("e1", "DSC07617.JPG")]
        with mock.patch.object(image_caption, "config") as mcfg, \
             mock.patch.object(image_caption.db, "get_documents",
                               return_value=docs), \
             mock.patch.object(image_caption, "classify_image",
                               return_value={"category": "other",
                                             "caption": "Man speaking into microphone at outdoor event",
                                             "is_real_estate": True}), \
             mock.patch.object(image_caption.db, "update_document_caption") as upcap, \
             mock.patch.object(image_caption.db, "update_document_real_estate") as upre, \
             mock.patch.object(image_caption, "find_better_images",
                               return_value=0) as fbi:
            mcfg.IMAGE_CAPTION_ENABLED = True
            mcfg.IMAGE_CAPTION_MAX = 10
            n = image_caption.caption_development_images(slug)
        self.assertEqual(n, 1)
        upcap.assert_called_once()
        # The event photo must be flagged non-real-estate.
        upre.assert_called_once_with(slug, "e1", False)
        fbi.assert_called_once()

    def test_keeps_real_estate_image(self):
        slug = "test-dev"
        docs = [self._img_doc("p1", "pool.jpg")]
        with mock.patch.object(image_caption, "config") as mcfg, \
             mock.patch.object(image_caption.db, "get_documents",
                               return_value=docs), \
             mock.patch.object(image_caption, "classify_image",
                               return_value={"category": "amenity",
                                             "caption": "Rooftop pool with ocean view",
                                             "is_real_estate": True}), \
             mock.patch.object(image_caption.db, "update_document_caption") as upcap, \
             mock.patch.object(image_caption.db, "update_document_real_estate") as upre, \
             mock.patch.object(image_caption, "find_better_images") as fbi:
            mcfg.IMAGE_CAPTION_ENABLED = True
            mcfg.IMAGE_CAPTION_MAX = 10
            n = image_caption.caption_development_images(slug)
        self.assertEqual(n, 1)
        upcap.assert_called_once()
        # Real-estate image is NOT flagged.
        upre.assert_not_called()
        fbi.assert_not_called()

    def test_restores_a_room_photo_misflagged_non_real_estate(self):
        slug = "test-dev"
        doc = {
            **self._img_doc("bath-1", "IMG_9150.jpg", "Staged bathroom with black vessel sink"),
            "caption_category": "showroom", "is_real_estate": 0,
        }
        updated = {**doc, "is_real_estate": 1}
        with mock.patch.object(image_caption, "config") as mcfg, \
             mock.patch.object(image_caption.db, "get_documents", side_effect=[[doc], [updated]]), \
             mock.patch.object(image_caption.db, "update_document_real_estate") as update_real_estate, \
             mock.patch.object(image_caption, "classify_image") as classify, \
             mock.patch.object(image_caption, "find_better_images") as fallback:
            mcfg.IMAGE_CAPTION_ENABLED = True
            mcfg.IMAGE_CAPTION_MAX = 10
            count = image_caption.caption_development_images(slug)
        self.assertEqual(count, 0)
        update_real_estate.assert_called_once_with(slug, "bath-1", True)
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
             "mimeType": "image/jpeg", "md5Checksum": "b", "modifiedTime": "t"},
            {"id": "good2", "name": "bedroom.jpg", "path": "FOTOS/bedroom.jpg",
             "mimeType": "image/jpeg", "md5Checksum": "c", "modifiedTime": "t"},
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
             mock.patch.object(image_caption, "classify_image",
                               side_effect=lambda p: {"category": "amenity",
                                                      "caption": "pool",
                                                      "is_real_estate": True}), \
             mock.patch.object(image_caption.db, "upsert_document") as upsert:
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
             "mimeType": "image/png", "md5Checksum": "a", "modifiedTime": "t"},
            {"id": "g2", "name": "pool.jpg", "path": "FOTOS/pool.jpg",
             "mimeType": "image/jpeg", "md5Checksum": "b", "modifiedTime": "t"},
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
             mock.patch.object(image_caption, "classify_image",
                               side_effect=lambda p: {"category": "other",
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
