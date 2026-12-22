import unittest

from mcp_server import drip_evidence, drip_vision


class DripEvidenceTests(unittest.TestCase):
    def test_observation_never_uses_sync_clock(self):
        row = {"captured_at": "2026-02-01T05:00:00-05:00",
               "modified_time": "2026-04-05T06:00:00Z",
               "created_at": "2026-07-01T00:00:00+00:00",
               "updated_at": "2026-12-21T10:00:00Z"}
        self.assertEqual(drip_evidence.observation(row), ("2026-02-01T10:00:00Z", "camera"))
        row["captured_at"] = "2026-02-01T05:00:00"
        self.assertEqual(drip_evidence.observation(row)[1], "source_modified")
        row.pop("modified_time")
        self.assertEqual(drip_evidence.observation(row)[1], "first_seen")
        row.pop("created_at")
        self.assertEqual(drip_evidence.observation(row), (None, None))

    def test_reviewed_folder_required_and_id_not_exposed(self):
        row = dict(dev_slug="example", captured_at="2026-02-01T10:00:00Z",
                   sha256="a"*64, publicly_shareable=1, folder_id="secret-folder",
                   drive_folder_id="secret-folder", folder_kind="development_root",
                   verified_at="2026-01-01T00:00:00+00:00", mapping_state="verified")
        self.assertEqual(drip_evidence.evidence(row)["usage_provenance"]["reviewed_at"],
                         "2026-01-01T00:00:00Z")
        self.assertNotIn("secret-folder", str(drip_evidence.evidence(row)))
        for changes in (dict(drive_folder_id="other"), dict(publicly_shareable=0),
                        dict(mapping_state="proposed"), dict(relevance="mismatch")):
            with self.assertRaises(ValueError):
                drip_evidence.evidence({**row, **changes})

    def test_test_process_cannot_publish_or_spend(self):
        with self.assertRaises(RuntimeError):
            drip_evidence.publish_reference({})
        with self.assertRaises(RuntimeError):
            drip_vision.read_image("missing", "example")
