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


if __name__ == "__main__":
    unittest.main()