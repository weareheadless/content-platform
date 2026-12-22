import sqlite3
import unittest
from unittest.mock import patch

from mcp_server import drip_preview as drip, ingestion_client as client


class PreviewTests(unittest.TestCase):
    def test_changes_and_explicit_tombstone_do_not_advance_ledger(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        ledger = client.RevisionLedger(conn, site_id="throwaway")
        item = {"externalId": "example", "revision": 7, "withdrawn": False,
                "media": [{"url": "https://example.org/a", "sha256": "a"*64}]}
        ledger.record_item(item)
        item["media"][0]["url"] = "https://example.org/b"
        with patch.object(drip.db, "get_development", return_value={"lifecycle_state": "active"}), \
             patch.object(drip.db, "get_conn", return_value=conn), \
             patch.object(drip.drip_evidence, "manifest_rows", return_value=([], [])), \
             patch.object(drip.ingestion_projection, "project_listing", return_value={"item": item}):
            self.assertFalse(drip.preview("example", ledger=ledger)["changed"])
            item["media"][0]["sha256"] = "b"*64
            self.assertEqual(drip.preview("example", ledger=ledger)["item"]["revision"], 8)
        tombstone = drip.preview("example", ledger=ledger, withdraw=True)["item"]
        self.assertEqual(tombstone, {"externalId": "example", "revision": 8,
                                     "withdrawn": True, "replacementSourceId": None})
        self.assertEqual(ledger.current("example")["revision"], 7)

    def test_phase_gate_outside_test_detection(self):
        with patch.object(client, "_running_under_tests", return_value=False):
            with self.assertRaises(client.LiveWriteRefused):
                client.IngestionClient("throwaway", "dummy").prepare([{}], dry_run=False)


class OriginRetryTest(unittest.TestCase):
    def test_timeout_is_retried_then_held(self):
        from unittest import mock
        import requests
        from mcp_server import drip_preview
        with mock.patch.object(drip_preview.requests, "get",
                               side_effect=requests.exceptions.ReadTimeout("t")) as get:
            with self.assertRaises(ValueError) as ctx:
                drip_preview._get_origin("https://static.casamigo.net/x.jpg")
        self.assertEqual(str(ctx.exception), "origin_unreachable")
        self.assertEqual(get.call_count, 3)
