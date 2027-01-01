"""Strict document-audit response validation with a mocked provider."""
from __future__ import annotations

import importlib.util
import sqlite3
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit_document_relevance.py"
SPEC = importlib.util.spec_from_file_location("_test_audit_document_relevance", SCRIPT)
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


class AuditDocumentRelevanceTest(unittest.TestCase):
    def test_cli_limits_apply_before_audit_or_removal(self):
        for mode in ("--remove", "--paid-audit"):
            with mock.patch.object(audit.db, "init_db") as init, \
                    mock.patch.object(audit.db, "list_developments") as listing:
                with mock.patch("sys.argv", ["audit", mode, "--limit", "0"]):
                    audit.main()
                with mock.patch("sys.argv", ["audit", mode, "--limit", "-1"]), \
                        self.assertRaises(SystemExit):
                    audit.main()
                init.assert_not_called()
                listing.assert_not_called()

    def test_removal_limit_after_slug_filter(self):
        devs = [{"slug": slug} for slug in ("a", "b", "c")]
        with mock.patch.object(audit.db, "list_developments", return_value=devs), \
                mock.patch.object(audit, "remove_mismatch", return_value=[]) as remove, \
                mock.patch("sys.argv", ["audit", "--remove", "--dry-run", "--limit", "1",
                                        "--dev", "b", "--dev", "c"]):
            audit.main()
            remove.assert_called_once_with("b", True)

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.patcher = mock.patch.object(audit.db, "get_conn", return_value=self.conn)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        audit.db.init_db()
        self.conn.execute(
            """INSERT INTO developments (slug,name,created_at,updated_at)
               VALUES ('dev','Dev','2026-01-01','2026-01-01')""")
        self.add_doc("a", "A brochure", relevance="mismatch")
        self.add_doc("b", "B price list", doc_type="price_list", relevance="listing")
        self.add_doc("private", "SECRET private file", publicly_shareable=0,
                     relevance="listing")
        self.conn.commit()

    def add_doc(self, fid, name, *, doc_type="brochure", publicly_shareable=1,
                relevance=None):
        self.conn.execute(
            """INSERT INTO documents
               (dev_slug,drive_file_id,drive_name,doc_type,mime_type,md5,size_bytes,
                modified_time,publicly_shareable,relevance,created_at)
               VALUES ('dev',?,?,?,'application/pdf',?,100,'2026-01-01',?,?, '2026-01-01')""",
            (fid, name, doc_type, f"hash-{fid}", publicly_shareable, relevance))

    def relevance(self, fid):
        return self.conn.execute(
            "SELECT relevance FROM documents WHERE dev_slug='dev' AND drive_file_id=?",
            (fid,)).fetchone()[0]

    def updates(self):
        return [(fid, self.relevance(fid)) for fid in ("a", "b")]

    def run_response(self, response):
        with mock.patch.object(audit, "_llm_json", return_value=response) as provider:
            stats = audit.audit_dev({"slug": "dev", "name": "Dev"})
        return stats, provider

    def test_missing_verdicts_review_without_clearing_existing_mismatch(self):
        stats, _ = self.run_response({"docs": []})
        self.assertEqual(self.updates(), [("a", "mismatch"), ("b", "review")])
        self.assertEqual((stats["mismatch"], stats["review"]), (1, 1))

    def test_duplicate_ids_are_ambiguous_and_invalid_labels_do_not_upgrade(self):
        stats, _ = self.run_response({"docs": [
            {"id": 0, "verdict": "listing"},
            {"id": 0, "verdict": "developer"},
            {"id": 1, "verdict": "dev"},
        ]})
        self.assertEqual(self.updates(), [("a", "mismatch"), ("b", "review")])
        self.assertEqual((stats["mismatch"], stats["review"]), (1, 1))

    def test_invalid_ids_and_out_of_range_ids_are_ignored(self):
        stats, _ = self.run_response({"docs": [
            {"id": "0", "verdict": "listing"},
            {"id": True, "verdict": "listing"},
            {"id": 99, "verdict": "listing"},
            {"id": 1, "verdict": "listing"},
        ]})
        self.assertEqual(self.updates(), [("a", "mismatch"), ("b", "listing")])
        self.assertEqual((stats["mismatch"], stats["listing"]), (1, 1))

    def test_private_documents_never_enter_the_manifest_or_receive_updates(self):
        with mock.patch.object(audit, "_llm_json", return_value={"docs": []}) as provider:
            stats = audit.audit_dev({"slug": "dev", "name": "Dev"})
        self.assertNotIn("SECRET private file", provider.call_args.args[0])
        self.assertEqual(stats["docs"], 2)
        self.assertEqual([fid for fid, _ in self.updates()], ["a", "b"])

    def test_explicit_valid_verdict_can_clear_mismatch(self):
        self.run_response({"docs": [{"id": 0, "verdict": "listing"},
                                    {"id": 1, "verdict": "review"}]})
        self.assertEqual(self.updates(), [("a", "listing"), ("b", "review")])

    def test_changed_source_during_provider_call_is_not_written(self):
        def change_source(_prompt, **kwargs):
            self.conn.execute(
                "UPDATE documents SET md5='new-bytes' WHERE dev_slug='dev' AND drive_file_id='b'")
            self.conn.commit()
            return {"docs": [{"id": 0, "verdict": "listing"},
                             {"id": 1, "verdict": "mismatch"}]}

        with mock.patch.object(audit, "_llm_json", side_effect=change_source):
            stats = audit.audit_dev({"slug": "dev", "name": "Dev"})
        self.assertEqual(self.relevance("b"), "listing")
        self.assertTrue(any("[source changed or remap pending]" in item
                            for item in stats["skipped"]))

    def test_private_transition_during_provider_call_is_not_written(self):
        def make_private(_prompt, **kwargs):
            self.conn.execute(
                """UPDATE documents SET publicly_shareable=0
                    WHERE dev_slug='dev' AND drive_file_id='b'""")
            self.conn.commit()
            return {"docs": [{"id": 0, "verdict": "listing"},
                             {"id": 1, "verdict": "mismatch"}]}

        with mock.patch.object(audit, "_llm_json", side_effect=make_private):
            stats = audit.audit_dev({"slug": "dev", "name": "Dev"})
        self.assertEqual(self.relevance("b"), "listing")
        self.assertTrue(any("[source changed or remap pending]" in item
                            for item in stats["skipped"]))

    def test_role_or_relevance_change_during_provider_call_is_not_written(self):
        def change_role_and_verdict(_prompt, **kwargs):
            self.conn.execute(
                "UPDATE documents SET relevance='review' WHERE drive_file_id='a'")
            self.conn.execute(
                "UPDATE documents SET doc_type='technical_specs' WHERE drive_file_id='b'")
            self.conn.commit()
            return {"docs": [{"id": 0, "verdict": "listing"},
                             {"id": 1, "verdict": "mismatch"}]}

        with mock.patch.object(audit, "_llm_json", side_effect=change_role_and_verdict):
            audit.audit_dev({"slug": "dev", "name": "Dev"})
        self.assertEqual(self.relevance("a"), "review")
        self.assertEqual(self.relevance("b"), "listing")

    def test_pending_remap_during_provider_call_blocks_all_writes(self):
        self.conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug,folder_id,folder_url,mapping_state,source,revision,is_current,
                created_at,updated_at)
               VALUES ('dev','folder-1','https://drive/folder-1','verified','test',1,1,
                       '2026-01-01','2026-01-01')""")
        self.conn.execute(
            """INSERT INTO drive_scan_state
               (dev_slug,mapping_revision,source_health,updated_at)
               VALUES ('dev',1,'healthy','2026-01-01')""")
        self.conn.commit()

        def start_remap(_prompt, **kwargs):
            self.conn.execute(
                "UPDATE drive_scan_state SET mapping_revision=2,pending_remap=2 WHERE dev_slug='dev'")
            self.conn.execute(
                """UPDATE development_drive_mappings SET is_current=0 WHERE dev_slug='dev'""")
            self.conn.execute(
                """INSERT INTO development_drive_mappings
                   (dev_slug,folder_id,folder_url,mapping_state,source,revision,is_current,
                    created_at,updated_at)
                   VALUES ('dev','folder-2','https://drive/folder-2','proposed','test',2,1,
                           '2026-01-02','2026-01-02')""")
            self.conn.commit()
            return {"docs": [{"id": 0, "verdict": "listing"},
                             {"id": 1, "verdict": "mismatch"}]}

        with mock.patch.object(audit, "_llm_json", side_effect=start_remap):
            audit.audit_dev({"slug": "dev", "name": "Dev"})
        self.assertEqual(self.relevance("a"), "mismatch")
        self.assertEqual(self.relevance("b"), "listing")

    def test_upsert_replacement_resets_explicit_relevance_to_review(self):
        audit.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "a", "drive_name": "A brochure",
            "doc_type": "brochure", "mime_type": "application/pdf",
            "md5": "replacement-bytes", "modified_time": "2026-02-01",
        })
        self.assertEqual(self.relevance("a"), "review")

    def test_upsert_same_bytes_preserves_relevance_and_unclassified_stays_null(self):
        audit.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "a", "drive_name": "A brochure",
            "doc_type": "brochure", "mime_type": "application/pdf",
            "md5": "hash-a", "modified_time": "2026-01-01",
        })
        self.assertEqual(self.relevance("a"), "mismatch")
        audit.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "b", "drive_name": "B price list",
            "doc_type": "price_list", "mime_type": "application/pdf",
            "md5": "hash-b", "modified_time": "2026-01-01",
        })
        self.assertEqual(self.relevance("b"), "listing")

        self.conn.execute(
            "UPDATE documents SET relevance=NULL WHERE drive_file_id='b'")
        self.conn.commit()
        audit.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "b", "drive_name": "B price list",
            "doc_type": "price_list", "mime_type": "application/pdf",
            "md5": "new-b-bytes", "modified_time": "2026-02-01",
        })
        self.assertIsNone(self.relevance("b"))

    def test_upsert_uses_exact_modified_time_when_md5_is_missing(self):
        self.conn.execute(
            "UPDATE documents SET md5=NULL WHERE drive_file_id='a'")
        self.conn.commit()
        audit.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "a", "drive_name": "A brochure",
            "doc_type": "brochure", "modified_time": "2026-01-01",
        })
        self.assertEqual(self.relevance("a"), "mismatch")
        audit.db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "a", "drive_name": "A brochure",
            "doc_type": "brochure", "modified_time": "2026-02-01",
        })
        self.assertEqual(self.relevance("a"), "review")

    def test_lost_hash_cannot_fall_back_to_matching_timestamp(self):
        doc = audit.db.get_document_by_drive_id("dev", "a")
        audit.db.upsert_document(dict(doc, md5=None))
        self.assertEqual(self.relevance("a"), "review")
        self.assertEqual(audit.remove_mismatch("dev"), [])

    def test_remove_mismatch_skips_private_and_unversioned_rows(self):
        self.conn.execute(
            "UPDATE documents SET relevance='mismatch' WHERE drive_file_id='private'")
        self.conn.execute(
            """INSERT INTO documents
               (dev_slug,drive_file_id,drive_name,doc_type,publicly_shareable,relevance,created_at)
               VALUES ('dev','unversioned','Unversioned','brochure',1,'mismatch','2026-01-01')""")
        self.conn.commit()
        removed = audit.remove_mismatch("dev")
        self.assertEqual(removed, ["A brochure [brochure]"])
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM documents WHERE drive_file_id='private'").fetchone())
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM documents WHERE drive_file_id='unversioned'").fetchone())

    def test_remove_mismatch_skips_pending_remap(self):
        self.conn.execute(
            """INSERT INTO drive_scan_state
               (dev_slug,mapping_revision,source_health,pending_remap,updated_at)
               VALUES ('dev',2,'healthy',2,'2026-01-02')""")
        self.conn.commit()
        self.assertEqual(audit.remove_mismatch("dev"), [])
        self.assertEqual(self.relevance("a"), "mismatch")

    def test_remove_mismatch_rechecks_race_before_delete(self):
        original = audit.db.remove_document_if_snapshot_matches

        def replace_then_check(slug, snapshot):
            self.conn.execute(
                "UPDATE documents SET md5='replacement-bytes' "
                "WHERE dev_slug=? AND drive_file_id=?",
                (slug, snapshot["drive_file_id"]),
            )
            self.conn.commit()
            return original(slug, snapshot)

        with mock.patch.object(audit.db, "remove_document_if_snapshot_matches",
                               side_effect=replace_then_check):
            self.assertEqual(audit.remove_mismatch("dev"), [])
        self.assertEqual(self.relevance("a"), "mismatch")

    def test_successful_remove_uses_existing_remove_document(self):
        with mock.patch.object(audit.db, "remove_document",
                               wraps=audit.db.remove_document) as remove:
            removed = audit.remove_mismatch("dev")
        self.assertEqual(removed, ["A brochure [brochure]"])
        remove.assert_called_once_with("dev", "a")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM documents WHERE drive_file_id='a'").fetchone())

    def test_dry_run_and_interrupted_batch_never_repeat_a_purchase(self):
        import tempfile
        sent = []

        def fake(messages, *, before_send, **kwargs):
            before_send()
            self.assertFalse(self.conn.in_transaction)
            sent.append(messages)
            raise audit.llm_chain.LLMUnavailable("unknown outcome")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(audit.config, "DATA_DIR", Path(tmp)), \
                mock.patch.object(audit.llm_chain, "luna_text", side_effect=fake) as provider:
            audit.audit_dev({"slug": "dev"}, dry_run=True)
            provider.assert_not_called()
            for _ in range(2):
                audit.audit_dev({"slug": "dev"})
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM document_read_requests").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
