"""Regression tests for Operations gallery selections bound to Drive sources."""
import unittest

from mcp_server import db, operations_service
import test_operations_service as fixture


class GallerySourceBindingTest(unittest.TestCase):
    """Reuse the isolated Operations database and listing fixture."""

    def setUp(self):
        fixture.OperationsDbTest.setUp(self)

    def tearDown(self):
        fixture.OperationsDbTest.tearDown(self)

    def ready_gallery(self):
        fixture.OperationsDbTest.add_ready_dev(self)
        return db.get_documents("alpha")

    def select_gallery(self):
        review = operations_service.get_mcp_image_review("alpha")
        selected_ids = [item["id"] for item in review["images"] if item["usable"]][:5]
        result = operations_service.save_mcp_gallery(
            "alpha", revision=0, images=[{"id": item_id} for item_id in selected_ids],
        )
        return result["draft"], selected_ids

    def blockers(self):
        return {
            item["code"]
            for item in operations_service.listing_publication_preflight("alpha")["blockers"]
        }

    def test_saved_selection_binds_source_identity_and_hash(self):
        docs = self.ready_gallery()
        draft, selected_ids = self.select_gallery()
        gallery = draft["overrides"]["gallery"]
        by_id = {doc["drive_file_id"]: doc for doc in docs}
        self.assertEqual(len(gallery), 5)
        for item, source_id in zip(gallery, selected_ids):
            self.assertEqual(item["drive_file_id"], source_id)
            self.assertEqual(item["document_hash"], by_id[source_id]["md5"])

    def test_mismatched_selection_identity_is_unusable_and_blocks_preflight(self):
        self.ready_gallery()
        _, selected_ids = self.select_gallery()
        db.update_document_relevance("alpha", selected_ids[0], "mismatch")

        review = operations_service.get_mcp_image_review("alpha")
        image = next(item for item in review["images"] if item["id"] == selected_ids[0])
        self.assertFalse(image["usable"])
        self.assertIn("gallery_source_invalid", self.blockers())

    def test_changed_source_md5_blocks_preflight(self):
        docs = self.ready_gallery()
        _, selected_ids = self.select_gallery()
        changed = next(doc for doc in docs if doc["drive_file_id"] == selected_ids[0])
        db.upsert_document({**changed, "md5": "changed-md5"})

        self.assertIn("gallery_source_invalid", self.blockers())

    def test_legacy_path_and_name_selection_remains_eligible_when_unique(self):
        self.ready_gallery()
        payload = operations_service.build_mcp_generated_payload("alpha")
        gallery = payload["gallery"][:5]
        for item in gallery:
            item.pop("drive_file_id", None)
            item.pop("document_hash", None)

        self.assertTrue(operations_service._gallery_sources_valid("alpha", gallery))
        self.assertFalse(operations_service._gallery_sources_valid("alpha", gallery + gallery[:1]))


if __name__ == "__main__":
    unittest.main()
