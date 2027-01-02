import hashlib
import importlib.util
import json
from pathlib import Path
from unittest import mock

from mcp_server import db, document_reads
from test_sync import _WithTempDb


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stage_susi_details.py"
_SPEC = importlib.util.spec_from_file_location("test_stage_susi_details", _SCRIPT)
stage = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(stage)


class SavedDetailsReplayTest(_WithTempDb):
    slug = "replay-dev"
    file_id = "drive-source-1"
    md5 = "a" * 32

    def setUp(self):
        super().setUp()
        self._insert_dev(self.slug, folder_id="folder-1")
        self._insert_doc(self.slug, self.file_id, "brochure")
        self._conn.execute(
            """UPDATE documents SET md5=?, publicly_shareable=1, text_chars=45
               WHERE dev_slug=? AND drive_file_id=?""",
            (self.md5, self.slug, self.file_id),
        )
        self._conn.commit()

    def _fixtures(self, root, details, *, mapping_revision=7):
        (root / "originals").mkdir(parents=True)
        text = "Shared rooftop pool. Private terrace."
        original = {
            "drive_file_id": self.file_id,
            "md5": self.md5,
            "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
        (root / "originals" / f"{self.md5}.json").write_text(json.dumps(original))
        (root / "verification.json").write_text(json.dumps({self.md5: "cached"}))
        result = {
            "slug": self.slug,
            "keep": [0],
            "mapping_revision": mapping_revision,
            "sources": [{
                "drive_file_id": self.file_id,
                "md5": self.md5,
                "kind": "brochure",
                "details": details,
            }],
        }
        (root / "result-one.json").write_text(json.dumps(result))

    def _run(self, root, *, mapping_revision=7, scan_revision=7, pending=None):
        mapping = {
            "mapping_state": "verified",
            "verified_at": "2027-01-01T00:00:00+00:00",
            "folder_kind": "development_root",
            "folder_id": "folder-1",
            "revision": mapping_revision,
        }
        scan = {"mapping_revision": scan_revision, "pending_remap": pending}
        with mock.patch.object(db, "get_current_drive_mapping", return_value=mapping), \
                mock.patch.object(db, "get_drive_scan_state", return_value=scan), \
                mock.patch.object(db, "remap_pending", return_value=bool(pending)):
            return stage.replay_saved(root, {self.slug})

    def test_replays_exact_verified_source_and_duplicate_is_idempotent(self):
        details = [
            {"kind": "shared", "en": "Rooftop pool", "es": "Alberca en azotea",
             "source_quote": "Shared rooftop pool."},
        ]
        with self.subTest("verified source"):
            import tempfile
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self._fixtures(root, details + [{"kind": "private", "en": "Private terrace",
                                                "es": "Terraza privada", "source_quote": "Private terrace."}])
                self._run(root)
                doc = db.get_document_by_drive_id(self.slug, self.file_id)
                self.assertEqual(document_reads.matching_extraction(doc)["data"]["property_details"],
                                 details)
                self._run(root)
                self.assertEqual(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM extraction_versions WHERE dev_slug=? AND drive_file_id=?",
                        (self.slug, self.file_id),
                    ).fetchone()[0],
                    1,
                )

    def test_rejected_scope_is_not_recovered_even_with_matching_quote(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fixtures(root, [{"kind": "shared", "en": "Rooftop pool",
                                   "es": "Alberca en azotea", "source_quote": "Shared rooftop pool."}])
            path = root / "result-one.json"
            record = json.loads(path.read_text())
            del record["keep"]
            record["selection"] = {"keep": [], "concerns": ["Different property"]}
            path.write_text(json.dumps(record))
            self.assertEqual(self._run(root)["conflict"], 1)
            self.assertEqual(self._conn.execute("SELECT count(*) FROM extracted").fetchone()[0], 0)

    def test_stale_mapping_revision_holds_without_storing_details(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fixtures(root, [{"en": "Pool", "source_quote": "Shared rooftop pool."}])
            self._run(root, mapping_revision=8, scan_revision=7)
            doc = db.get_document_by_drive_id(self.slug, self.file_id)
            self.assertIsNone(document_reads.matching_extraction(doc))

    def test_pending_remap_holds_without_storing_details(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fixtures(root, [{"en": "Pool", "source_quote": "Shared rooftop pool."}])
            self._run(root, pending=8)
            doc = db.get_document_by_drive_id(self.slug, self.file_id)
            self.assertIsNone(document_reads.matching_extraction(doc))

    def test_conflicting_saved_answers_hold_without_storing_details(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._fixtures(root, [{"en": "Pool", "source_quote": "Shared rooftop pool."}])
            conflicting = json.loads((root / "result-one.json").read_text())
            conflicting["sources"][0]["details"] = [
                {"en": "Private terrace", "source_quote": "Private terrace."}
            ]
            (root / "result-two.json").write_text(json.dumps(conflicting))
            self._run(root)
            doc = db.get_document_by_drive_id(self.slug, self.file_id)
            self.assertIsNone(document_reads.matching_extraction(doc))
