import json
import sqlite3
import unittest
from unittest.mock import patch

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
                        dict(publicly_shareable=None), dict(mapping_state="proposed"),
                        dict(relevance="mismatch"), dict(relevance="ReViEw")):
            with self.assertRaises(ValueError):
                drip_evidence.evidence({**row, **changes})

    def test_manifest_excludes_disputed_and_private_sources_before_publish(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE developments (slug TEXT, drive_folder_id TEXT);
            CREATE TABLE documents (
                id INTEGER, dev_slug TEXT, drive_file_id TEXT, md5 TEXT,
                mime_type TEXT, publicly_shareable INTEGER, relevance TEXT,
                created_at TEXT
            );
            CREATE TABLE development_drive_mappings (
                dev_slug TEXT, is_current INTEGER, mapping_state TEXT,
                folder_kind TEXT, verified_at TEXT, folder_id TEXT
            );
            CREATE TABLE drip_image_sources (
                document_id INTEGER, source_md5 TEXT, captured_at TEXT,
                sha256 TEXT, width INTEGER, height INTEGER, mime TEXT,
                public_url TEXT
            );
            CREATE TABLE drip_image_reviews (sha256 TEXT, review TEXT);
        """)
        conn.execute("INSERT INTO developments VALUES ('example','folder')")
        conn.execute("""INSERT INTO development_drive_mappings
            VALUES ('example',1,'verified','development_root',
                    '2026-01-01T00:00:00Z','folder')""")
        review = json.dumps({"is_real_estate": True, "category": "interior"})
        rows = [
            # A valid public image survives.
            (1, "public", 1, None, "a" * 64, "https://img.example/a.jpg"),
            # Reviewed and disputed/private records must not be exposed or published.
            (2, "disputed", 1, "review", "b" * 64, "https://img.example/b.jpg"),
            (3, "private", 0, None, "c" * 64, "https://img.example/c.jpg"),
        ]
        for doc_id, file_id, shareable, relevance, digest, url in rows:
            conn.execute("""INSERT INTO documents
                VALUES (?,?,?,?,'image/jpeg',?,?, '2026-01-02T00:00:00Z')""",
                         (doc_id, "example", file_id, file_id, shareable, relevance))
            conn.execute("""INSERT INTO drip_image_sources
                VALUES (?, ?, '2026-01-02T00:00:00Z', ?, 100, 100, 'image/jpeg', ?)""",
                         (doc_id, file_id, digest, url))
            conn.execute("INSERT INTO drip_image_reviews VALUES (?,?)", (digest, review))
        conn.commit()

        listed = drip_evidence.reviewed_rows(conn, "example")
        self.assertEqual([row["drive_file_id"] for row in listed], ["public"])
        with patch.object(drip_evidence, "publish_reference",
                          side_effect=lambda ref: "https://evidence.example/" + ref["sha256"]) as pub:
            manifest, _missing = drip_evidence.manifest_rows(conn, "example", publish=True)
        self.assertEqual([row["sha256"] for row in manifest], ["a" * 64])
        self.assertEqual(pub.call_count, 1)
        self.assertEqual(pub.call_args.args[0]["sha256"], "a" * 64)

    def test_test_process_cannot_publish_or_spend(self):
        with self.assertRaises(RuntimeError):
            drip_evidence.publish_reference({})
        with self.assertRaises(RuntimeError):
            drip_vision.read_image("missing", "example")
