# -*- coding: utf-8 -*-
"""Tests for the Drive listing / download logic.

Covers the size-filter fix: Google Workspace files (Docs/Sheets/Slides)
report a nominal size of 1024 bytes regardless of actual content, so they
must NOT be dropped by the MIN_FILE_SIZE_BYTES filter.
"""
import unittest
from unittest import mock

from mcp_server import drive


def _fake_service(files):
    """Build a fake Drive service whose files().list returns `files`."""
    service = mock.MagicMock()
    service.files().list().execute.return_value = {"files": files}
    return service


class ListFolderFilesTest(unittest.TestCase):
    def test_exportable_spreadsheet_included_despite_small_size(self):
        """A Google Sheets file (nominal size 1024) must be listed even though
        it is below MIN_FILE_SIZE_BYTES — its real content is in the cloud."""
        files = [
            {"id": "sheet1", "name": "Precios Akasha",
             "mimeType": "application/vnd.google-apps.spreadsheet",
             "modifiedTime": "2026-01-01T00:00:00Z", "md5Checksum": None,
             "size": "1024", "parents": ["root"]},
        ]
        with mock.patch.object(drive, "get_drive_service",
                               return_value=_fake_service(files)):
            out = drive.list_folder_files("root")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "sheet1")
        self.assertEqual(out[0]["path"], "Precios Akasha")

    def test_small_regular_pdf_still_filtered(self):
        """A regular (non-Workspace) file below MIN_FILE_SIZE_BYTES is still
        dropped — the size filter still applies to real files."""
        files = [
            {"id": "tiny", "name": "tiny.pdf",
             "mimeType": "application/pdf",
             "modifiedTime": "2026-01-01T00:00:00Z", "md5Checksum": "abc",
             "size": "100", "parents": ["root"]},
        ]
        with mock.patch.object(drive, "get_drive_service",
                               return_value=_fake_service(files)):
            out = drive.list_folder_files("root")
        self.assertEqual(out, [])

    def test_exportable_doc_included(self):
        """Google Docs files are also exportable and must be included."""
        files = [
            {"id": "doc1", "name": "Brochure",
             "mimeType": "application/vnd.google-apps.document",
             "modifiedTime": "2026-01-01T00:00:00Z", "md5Checksum": None,
             "size": "1024", "parents": ["root"]},
        ]
        with mock.patch.object(drive, "get_drive_service",
                               return_value=_fake_service(files)):
            out = drive.list_folder_files("root")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "doc1")

    def test_descendant_failure_returns_partial_snapshot(self):
        folder = {
            "id": "child", "name": "Child", "mimeType": drive.FOLDER_MIME,
            "parents": ["root"],
        }
        root_file = {
            "id": "root-pdf", "name": "Brochure.pdf",
            "mimeType": "application/pdf", "size": "1000000",
            "parents": ["root"],
        }
        service = mock.MagicMock()
        service.files().list().execute.side_effect = [
            {"files": [folder, root_file]},
            RuntimeError("child listing failed"),
        ]

        with mock.patch.object(drive, "get_drive_service", return_value=service):
            snapshot = drive.list_folder_snapshot("root")

        self.assertEqual(snapshot.status, "partial")
        self.assertEqual([f["id"] for f in snapshot.files], ["root-pdf"])
        self.assertEqual(snapshot.files[0]["parent_folder_id"], "root")
        self.assertEqual(snapshot.files[0]["folder_lineage"], ["root"])
        self.assertEqual(snapshot.subfolders[0]["id"], "child")

    def test_root_failure_is_not_reported_as_empty(self):
        service = mock.MagicMock()
        service.files().list().execute.side_effect = RuntimeError("API unavailable")

        with mock.patch.object(drive, "get_drive_service", return_value=service):
            snapshot = drive.list_folder_snapshot("root")

        self.assertEqual(snapshot.status, "failed")
        self.assertEqual(snapshot.files, [])
        self.assertIn("API unavailable", snapshot.error)


class DriveAccessTest(unittest.TestCase):
    def test_preflight_reports_global_failure(self):
        service = mock.MagicMock()
        service.about().get().execute.side_effect = RuntimeError("token expired")

        with mock.patch.object(drive, "get_drive_service", return_value=service):
            ok, error = drive.check_access()

        self.assertFalse(ok)
        self.assertIn("token expired", error)


class DownloadPublicHtmlTest(unittest.TestCase):
    """A Drive HTML page served with 200 is not the document."""

    def _response(self, body, content_type):
        response = mock.Mock(status_code=200, headers={"Content-Type": content_type})
        response.iter_content.return_value = iter([body])
        return response

    def test_an_html_page_is_refused_and_nothing_is_written(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "list.pdf"
            page = self._response(b"<!doctype html><html><title>Sign in</title>", "text/html")
            with mock.patch.object(drive.requests, "get", return_value=page):
                result = drive.download_public("f1", target, expected_mime="application/pdf")
            self.assertIsNone(result)
            self.assertFalse(target.exists())

    def test_a_real_file_is_written(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "list.pdf"
            pdf = self._response(b"%PDF-1.7 body", "application/pdf")
            with mock.patch.object(drive.requests, "get", return_value=pdf):
                result = drive.download_public("f1", target, expected_mime="application/pdf")
            self.assertEqual(result, target)
            self.assertEqual(target.read_bytes(), b"%PDF-1.7 body")


if __name__ == "__main__":
    unittest.main()
