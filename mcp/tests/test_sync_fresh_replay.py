"""Focused regression coverage for fresh document reads and unchanged replay."""
from pathlib import Path
import tempfile
from unittest import mock

from mcp_server import db, extract_info, sync
from test_sync import _WithTempDb


class FreshPdfReplayTest(_WithTempDb):
    def test_fresh_pdf_read_is_reused_after_role_change_and_field_gap(self):
        slug = "test-dev"
        self._insert_dev(slug)
        with tempfile.TemporaryDirectory() as tmp:
            text_path = Path(tmp) / "fresh-pdf-extracted-text.txt"
            text_path.write_text(
                "\fExample residence brochure with a two-bedroom apartment and parking. "
                "2 assigned parking spaces.\f2 assigned parking spaces. "
                "The completed property includes landscaped gardens and a pool.",
                encoding="utf-8",
            )
            self._insert_doc(slug, "fresh-pdf", "brochure", text_path=str(text_path),
                             mime_type="application/pdf")
            doc = db.get_document_by_drive_id(slug, "fresh-pdf")
            response = {
                "description": "Two-bedroom residence with parking and pool.",
                "amenities": [],
                "garage_spaces": 2,
                "dimension_evidence": {"garage_spaces": {
                    "quote": "2 assigned parking spaces", "scope": "unit"}},
            }

            with mock.patch.object(extract_info, "_call_llm_json", return_value=response) as llm:
                attempted, answer = sync.read_new_document(db.get_development(slug), doc)
                self.assertTrue(attempted)
                self.assertIsNotNone(answer)

                # A role update and an unfilled field must not buy another read
                # for the same PDF bytes. The stored source extraction remains
                # available, but it is not applied as a different-role result.
                self.assertTrue(db.update_document_type(
                    slug, "fresh-pdf", "technical_specs", source=doc))
                changed_doc = db.get_document_by_drive_id(slug, "fresh-pdf")
                attempted, replay = sync.read_new_document(
                    db.get_development(slug), changed_doc)

            self.assertFalse(attempted)
            self.assertEqual(llm.call_count, 1)
            self.assertEqual(
                self._conn.execute(
                    "SELECT count(*) FROM document_read_requests"
                ).fetchone()[0],
                1,
            )
            self.assertIsNone(replay)
            extraction = extract_info.get_extraction(slug, "fresh-pdf")
            self.assertEqual(extraction["doc_type"], "brochure")
            self.assertEqual(extraction["data"]["dimension_evidence"]["garage_spaces"]["source_pages"],
                             [2, 3])
            self.assertEqual(extraction["data"]["description"], response["description"])
