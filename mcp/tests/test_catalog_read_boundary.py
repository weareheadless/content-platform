# -*- coding: utf-8 -*-
"""A consumer read must not be able to extract.

`catalog.build_payload` used to fall through to `_build_structured` when a
development had no approved publication, so every MCP request, Wix sync and
Casamigo publish could trigger extraction. That is the boundary
`docs/listing-content-architecture.md` §5.7 removes: extraction belongs to
ingestion, and a publisher must read approved facts or say it cannot.

These tests pin the boundary itself, not one caller, because the failure mode is
always the same — a later change adds a fallback and the coupling returns.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import catalog, db


def _dev(slug: str = "test-dev") -> dict:
    return {"slug": slug, "name": "Test Dev", "location": "Tulum"}


class PublishedReadPathTest(unittest.TestCase):
    def test_a_published_development_reads_its_revision(self):
        published = {"payload": {"development": {"name": "From Revision"},
                                 "structured": {"price_range": "1 MXN"}}}
        with mock.patch.object(db, "get_latest_publication_revision",
                               return_value=published):
            payload = catalog.build_payload(_dev(), require_published=True)
        self.assertEqual(payload["development"]["name"], "From Revision")

    def test_an_unpublished_development_raises_instead_of_extracting(self):
        with mock.patch.object(db, "get_latest_publication_revision", return_value=None), \
             mock.patch.object(catalog, "_build_structured") as extract:
            with self.assertRaises(catalog.DevelopmentNotPublished):
                catalog.build_payload(_dev("jade"), require_published=True)
        extract.assert_not_called()

    def test_the_exception_names_the_development(self):
        with mock.patch.object(db, "get_latest_publication_revision", return_value=None):
            with self.assertRaises(catalog.DevelopmentNotPublished) as raised:
                catalog.build_payload(_dev("unknown-dev"), require_published=True)
        self.assertEqual(raised.exception.dev_slug, "unknown-dev")

    def test_the_default_read_path_is_unchanged(self):
        """Draft and ingestion reads still compose from source.

        Only the consumer path is strict; the draft flow legitimately builds facts
        that are not published yet.
        """
        with mock.patch.object(db, "get_latest_publication_revision", return_value=None), \
             mock.patch.object(db, "get_documents", return_value=[]), \
             mock.patch.object(catalog, "_build_structured",
                               return_value={"price_range": "1 MXN"}) as extract:
            payload = catalog.build_payload(_dev())
        self.assertIn("structured", payload)
        extract.assert_called()


class ImportBoundaryTest(unittest.TestCase):
    def test_development_not_published_is_public(self):
        self.assertTrue(hasattr(catalog, "DevelopmentNotPublished"))

    def test_the_exception_is_a_runtime_error(self):
        """Callers already catch RuntimeError around catalog reads."""
        self.assertTrue(issubclass(catalog.DevelopmentNotPublished, RuntimeError))

    def test_the_sync_refuses_a_development_without_a_publication(self):
        """The publisher cannot reach extraction, whatever the module graph says."""
        from mcp_server import wix_service

        dev = {"slug": "unpublished-dev", "name": "Unpublished",
               "location": "Tulum", "lifecycle_state": "active",
               "data_state": "current"}
        with mock.patch.object(wix_service.db, "get_development", return_value=dev), \
             mock.patch.object(wix_service.db, "get_current_drive_mapping",
                               return_value={"mapping_state": "verified",
                                             "folder_kind": "development_root"}), \
             mock.patch.object(wix_service, "missing_configuration", return_value=[]), \
             mock.patch.object(wix_service.db, "get_latest_publication_revision",
                               return_value=None), \
             mock.patch.object(catalog, "_build_structured") as extract:
            with self.assertRaises(wix_service.WixSyncError) as raised:
                wix_service.sync_development(
                    "unpublished-dev",
                    confirmation=wix_service.confirmation_token("unpublished-dev"),
                    dry_run=True,
                )
        extract.assert_not_called()
        self.assertIn("no approved MCP publication", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
