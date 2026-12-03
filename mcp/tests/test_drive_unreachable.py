# -*- coding: utf-8 -*-
"""A deleted Drive folder must not read as an empty one.

`'<id>' in parents` returns zero results and no error for a folder that was
deleted or had its sharing revoked, so the scanner recorded `complete` with no
files and the development looked empty. On 2026-12-03 that hid 195 developments
whose folders answer HTTP 404, some for more than 480 consecutive scans.

These pin the distinction, because it is the difference between "nothing to see"
and "we cannot see anything any more".
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import drive


class _NotFound(Exception):
    """Stands in for googleapiclient's HttpError with a 404."""

    def __init__(self):
        super().__init__("File not found: 1abc")
        self.resp = {"status": "404"}
        self.content = b'{"error": {"code": 404}}'

    def __str__(self):
        return "<HttpError 404 when requesting ...>"


def _service(raises_on_get=False):
    service = mock.MagicMock(name="drive-service")
    if raises_on_get:
        service.files.return_value.get.return_value.execute.side_effect = _NotFound()
    else:
        service.files.return_value.get.return_value.execute.return_value = {
            "id": "1abc", "name": "Project", "mimeType": drive.FOLDER_MIME}
        service.files.return_value.list.return_value.execute.return_value = {
            "files": [{"id": "f1", "name": "Brochure.pdf", "mimeType": "application/pdf",
                       "size": "1024", "parents": ["1abc"], "md5Checksum": "x",
                       "modifiedTime": "2026-01-01T00:00:00Z"}]}
    return service


class UnreachableSourceTest(unittest.TestCase):
    def test_a_404_folder_is_unreachable_not_empty(self):
        with mock.patch.object(drive, "get_drive_service", return_value=_service(True)), \
             mock.patch.object(drive.config, "DRIVE_API_DELAY", 0):
            snapshot = drive.list_folder_snapshot("1abc")
        self.assertEqual(snapshot.status, "unreachable")
        self.assertEqual(snapshot.error_code, "404")
        self.assertEqual(len(snapshot.files), 0)

    def test_a_reachable_folder_still_reads_normally(self):
        with mock.patch.object(drive, "get_drive_service", return_value=_service(False)), \
             mock.patch.object(drive.config, "DRIVE_API_DELAY", 0), \
             mock.patch.object(drive.config, "MIN_FILE_SIZE_BYTES", 1), \
             mock.patch.object(drive.config, "MAX_FILE_SIZE_BYTES", 10 ** 9):
            snapshot = drive.list_folder_snapshot("1abc")
        self.assertEqual(snapshot.status, "complete")
        self.assertEqual(len(snapshot.files), 1)
        self.assertIsNone(snapshot.error_code)

    def test_the_root_is_checked_before_listing(self):
        """The listing query cannot detect a missing folder, so the root must be fetched."""
        service = _service(True)
        with mock.patch.object(drive, "get_drive_service", return_value=service), \
             mock.patch.object(drive.config, "DRIVE_API_DELAY", 0):
            drive.list_folder_snapshot("1abc")
        self.assertTrue(service.files.return_value.get.called,
                        "the folder itself must be fetched, not only its children")


if __name__ == "__main__":
    unittest.main()
