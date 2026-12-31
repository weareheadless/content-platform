import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import importlib.util


spec = importlib.util.spec_from_file_location(
    "stage_susi_details", Path(__file__).resolve().parents[1] / "scripts/stage_susi_details.py")
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)


class RecoveryTest(unittest.TestCase):
    def test_sol_uses_cached_version_without_deepseek(self):
        with patch.object(stage.llm_chain, "sol_text", return_value=("{}", "openai/gpt-6.2-sol")) as call:
            for _ in range(2):
                self.assertEqual(stage.completion(self.root, self.conn, "example", "read",
                                                 [], "abc", sol=True), "{}")
            call.assert_called_once()

    def test_verify_original_instead_of_compressed_copy(self):
        import sys
        import fitz
        reader = importlib.util.spec_from_file_location(
            "verify_susi_sources", Path(stage.__file__).with_name("verify_susi_sources.py"))
        verify = importlib.util.module_from_spec(reader)
        with patch.dict(sys.modules, {"stage_susi_details": stage}):
            reader.loader.exec_module(verify)
        with fitz.open() as pdf:
            pdf.new_page().insert_text((40, 40), "Original facts")
            raw = pdf.tobytes()
        local = self.root / "compressed.pdf"
        local.write_bytes(b"compressed")
        doc = dict(md5=hashlib.md5(raw).hexdigest(), local_path=str(local), drive_file_id="a")
        self.assertEqual(verify.verify(doc, self.root, lambda _, p: p.write_bytes(b"changed")), "changed")
        self.assertEqual(verify.verify(doc, self.root, lambda _, p: p.write_bytes(raw)), "drive")
        self.assertIn("Original facts", (self.root / (doc["md5"] + ".json")).read_text())
        self.assertEqual(local.read_bytes(), b"compressed")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE model_calls(called_at,ok,list_cost,ref,error,completion_tokens)")
        guard = patch.object(stage.llm_chain, "chat", side_effect=AssertionError("live call"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_budget_includes_other_jobs_and_fails_closed_on_unknown_cost(self):
        for cost in (1.81, None):
            self.conn.execute("DELETE FROM model_calls")
            self.conn.execute("INSERT INTO model_calls VALUES(date('now'),1,?,NULL,NULL,NULL)", (cost,))
            with self.assertRaises(stage.BudgetStop):
                stage.completion(self.root, self.conn, "example", "read", [])

    def test_billed_empty_answer_is_held_without_replay(self):
        key = stage.digest(["example", "read", "version"])
        self.conn.execute("INSERT INTO model_calls VALUES(date('now'),0,.02,?,'empty answer',32768)", (key,))
        with self.assertRaises(stage.EmptyAnswer):
            stage.completion(self.root, self.conn, "example", "read", [], "version")

    def test_cached_reading_survives_prompt_changes(self):
        key = stage.digest(["example", "read", "version"])
        stage.save(self.root / (key + ".json"), {"answer": "saved"})
        self.assertEqual(stage.completion(self.root, self.conn, "example", "read",
                                          [{"content": "changed"}], "version"), "saved")

    def test_only_public_text_of_matching_document_goes_to_reader(self):
        pdf = self.root / "home.pdf"
        pdf.write_bytes(b"current")
        text = self.root / "home.txt"
        text.write_text("Public\nINFORMACION PARA BROKERS (No para Listado)\nSECRET")
        doc = dict(local_path=str(pdf), text_path=str(text), drive_file_id="a",
                   md5=hashlib.md5(pdf.read_bytes()).hexdigest(), data=None,
                   kind="brochure", modified_time="2026-12-20")
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc, doc, dict(doc, md5="changed")]), \
                patch.object(stage, "completion", return_value=json.dumps({})) as ask:
            result = stage.recover(self.root, self.conn, "example", "Example", {})
        self.assertEqual(ask.call_count, 1)
        self.assertNotIn("SECRET", ask.call_args.args[4][0]["content"])
        self.assertEqual(result["skipped"], ["a"])
        self.assertIn("hold", result)
