import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import importlib.util
from contextlib import ExitStack


spec = importlib.util.spec_from_file_location(
    "stage_susi_details", Path(__file__).resolve().parents[1] / "scripts/stage_susi_details.py")
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)

USER_TEXT = [{"role": "user", "content": "Extract facts"}]


class OAuthChatTest(unittest.TestCase):
    def test_opt_in_chat_bypasses_provider_resolution_only_for_stage1_purposes(self):
        llm = stage.llm_chain
        with patch.dict(os.environ, MCP_STAGE1_OAUTH="1"), \
                patch.object(llm, "chain", return_value=[]) as chain, \
                patch.object(llm, "luna_text", return_value=("{}", "openai/gpt-6-luna")) as transport:
            for purpose in ("document_facts", "price_list", "document"):
                reply, provider = llm.chat(messages=USER_TEXT, purpose=purpose, dev_slug="test", ref="ref")
                self.assertEqual(reply["choices"][0], {
                    "message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"})
                self.assertEqual((provider.name, provider.model, provider.api_key),
                                 ("chatgpt-oauth", "gpt-6-luna", ""))
                self.assertEqual(transport.call_args.kwargs["purpose"], purpose)
                self.assertEqual(transport.call_args.kwargs["ref"], "ref")
            chain.assert_not_called()
            with self.assertRaisesRegex(llm.LLMUnavailable, "no LLM provider"):
                llm.chat(messages=USER_TEXT, purpose="unrelated")
            with patch.dict(os.environ, MCP_STAGE1_OAUTH="0"):
                with self.assertRaisesRegex(llm.LLMUnavailable, "no LLM provider"):
                    llm.chat(messages=USER_TEXT, purpose="document_facts")
            self.assertEqual(chain.call_count, 2)
            self.assertEqual(transport.call_count, 3)

    def test_opt_in_rejects_unsupported_content_without_resolving_providers(self):
        llm = stage.llm_chain
        with patch.dict(os.environ, MCP_STAGE1_OAUTH="1"), \
                patch.object(llm, "chain") as chain, patch.object(llm.subprocess, "run") as cli:
            for messages in ([], USER_TEXT * 2, [{"role": "system", "content": "facts"}],
                             [{"role": "user", "content": " "}],
                             [{"role": "user", "content": [{"type": "image_url"}]}]):
                with self.subTest(messages=messages), self.assertRaisesRegex(
                        llm.LLMUnavailable, "one nonempty user text message"):
                    llm.chat(messages=messages, purpose="document")
            chain.assert_not_called()
            cli.assert_not_called()


class RecoveryTest(unittest.TestCase):
    def test_legacy_ocr_terminators_preserve_physical_page_numbers(self):
        legacy = dict(ocr=True, text="\f\fGym\f\f\f\fPool\f")
        corrected = "\fGym\f\fPool"
        self.assertEqual(stage.original_text(legacy), corrected)
        self.assertEqual(stage.original_text(dict(legacy, ocr=False)), legacy["text"])
        self.assertEqual(stage.original_text(dict(legacy, page_count=8)), legacy["text"])
        self.assertEqual(stage.original_text(dict(legacy, text="Gym\f\nPool\f")), "Gym\f\nPool")
        data = {"property_details": [dict(kind="shared", en="Pool", es="Alberca",
                                          source_quote="Pool")]}
        stage.extract_info._verified_details(data, stage.original_text(legacy))
        self.assertEqual(data["property_details"][0]["source_pages"], [4])

    def test_editorial_cache_and_attempts_survive_provider_and_folder_changes(self):
        prior = self.root / "susi-recovery-old"
        prior.mkdir()
        purpose = "susi_detail_write"
        args = (self.root, self.conn, "example", purpose)
        key = stage.digest(["example", purpose, []])
        path = prior / (key + ".json")
        stage.save(path, dict(model="commandcode", answer="original"))
        self.assertEqual(stage.completion(*args, []), "original")
        for bad in (dict(slug="other"), dict(purpose="read"), dict(md5="abc"), dict(answer="")):
            stage.save(path, {"answer": "original", **bad})
            with self.assertRaises(stage.MissingReading):
                stage.completion(*args, [])
        path.unlink()
        for name in ("sol-" + key + ".requested", key + ".editorial"):
            marker = prior / name
            marker.touch()
            with self.assertRaises(stage.MissingReading):
                stage.completion(*args, [])
            marker.unlink()
        self.conn.execute("ALTER TABLE model_calls RENAME TO previous")
        self.conn.execute("CREATE TABLE model_calls AS SELECT * FROM previous")
        self.conn.execute("INSERT INTO model_calls(ref,provider,ok,list_cost) VALUES(?,'commandcode',0,0)", (key,))
        with self.assertRaises(stage.MissingReading):
            stage.completion(*args, [])
        self.cli.assert_not_called()

    def test_pending_is_durable_before_transmission_and_survives_interruption(self):
        pending = stage.READ_CACHE / "luna.pending"
        key = stage.digest(["example", "susi_detail_write", USER_TEXT])
        def interrupt(command, **kwargs):
            if command[1] == "login":
                return self.login
            self.assertEqual(pending.read_text(), key)
            self.assertEqual(sync.call_count, 2)
            raise KeyboardInterrupt
        self.cli.side_effect = interrupt
        with patch.object(os, "fsync", wraps=os.fsync) as sync, self.assertRaises(KeyboardInterrupt):
            stage.completion(self.root, self.conn, "example", "susi_detail_write", USER_TEXT)
        with self.assertRaises(stage.BudgetStop):
            stage.completion(self.root, self.conn, "other", "susi_detail_read", [], "abc")
        self.assertEqual(self.cli.call_count, 2)

    def test_luna_uses_cached_version_without_deepseek(self):
        with patch.object(stage.llm_chain, "luna_text", return_value=("{}", "openai/gpt-6-luna")) as call:
            for root in (self.root, self.root / "new"):
                self.assertEqual(stage.completion(root, self.conn, "example", "read",
                                                 [], "abc"), "{}")
            call.assert_called_once()

    def test_api_key_login_stops_before_reservation(self):
        self.login.stderr = "Logged in using an API key"
        with self.assertRaisesRegex(stage.llm_chain.LLMUnavailable, "requires ChatGPT OAuth"):
            stage.completion(self.root, self.conn, "example", "read", USER_TEXT, "abc")
        self.cli.assert_called_once()
        self.log.assert_not_called()
        self.assertFalse(list(stage.READ_CACHE.glob("*.requested")))

    def test_oauth_isolated_exec_after_reservation_with_unknown_cost(self):
        def send(command, **kwargs):
            self.assertEqual(kwargs["env"], {"HOME": "/home/fake", "PATH": "/bin",
                                             "LANG": "C", "CODEX_HOME": "/fake/codex"})
            self.assertFalse(kwargs["shell"])
            self.assertEqual(list(Path(kwargs["cwd"]).iterdir()), [])
            if command[1] == "login":
                self.assertFalse(list(stage.READ_CACHE.glob("*.requested")))
                return self.login
            self.assertTrue(list(stage.READ_CACHE.glob("content-*.requested")))
            self.assertEqual(command, ["codex", "exec", "--ignore-user-config", "--ephemeral",
                                       "--skip-git-repo-check", "-s", "read-only", "-m", "gpt-6-luna",
                                       "-c", 'model_provider="openai"', "-o",
                                       str(Path(kwargs["cwd"]) / "answer"), "-"])
            self.assertTrue(kwargs["input"].endswith("\n\nExtract facts"))
            return self.fake_cli(command, **kwargs)
        self.cli.side_effect = send
        with patch.dict(os.environ, {"HOME": "/home/fake", "PATH": "/bin", "LANG": "C",
                                     "CODEX_HOME": "/fake/codex", "OPENAI_API_KEY": "not passed",
                                     "AI_GATEWAY_TOKEN": "not passed"}, clear=True):
            self.assertEqual(stage.completion(self.root, self.conn, "example", "read", USER_TEXT, "abc"), "{}")
        self.assertEqual(self.cli.call_count, 2)
        self.assertFalse(Path(self.cli.call_args.kwargs["cwd"]).exists())
        self.log.assert_called_once()
        self.assertIsNone(self.log.call_args.kwargs["list_cost"])
        self.assertEqual(self.log.call_args.kwargs["provider"], "chatgpt-oauth")

    def test_unpriced_answer_is_saved_then_stops_spending(self):
        self.log.side_effect = lambda **kw: self.conn.execute(
            "INSERT INTO model_calls VALUES(date('now'),1,?,?,NULL,NULL)", (kw["list_cost"], kw["ref"]))
        with self.assertRaises(stage.BudgetStop):
            stage.completion(self.root, self.conn, "example", "read", USER_TEXT, "abc")
        self.assertEqual(stage.completion(self.root, self.conn, "example", "read", [], "abc"), "{}")
        with self.assertRaises(stage.BudgetStop):
            stage.completion(self.root, self.conn, "example", "read", [], "different")
        self.assertEqual(self.cli.call_count, 2)

    def test_cache_writes_long_context_and_inconsistent_usage(self):
        usage = self.reply["usage"]
        details = usage["input_tokens_details"]
        details.update(cache_write_tokens=700,
                       cache_write_tokens_details=dict(ttl_30m_tokens=300, ttl_12h_tokens=400))
        for n, price in ((272000, (271200*.10 + 1 + 300*.125 + 400*.25 + 50) / 1e6),
                         (272001, (271201*.20 + 2 + 300*.25 + 400*.50 + 75) / 1e6)):
            usage["input_tokens"] = n
            self.assertAlmostEqual(stage.llm_chain._luna_usage(self.reply)[2], price)
        for bad in ([], None, dict(usage, input_tokens=700), dict(usage, input_tokens=True),
                    dict(usage, output_tokens=-1), dict(usage, total_tokens=3),
                    dict(usage, input_tokens_details="malformed"),
                    dict(usage, input_tokens_details=dict(cache_write_tokens=500)),
                    dict(usage, input_tokens_details=dict(details, cache_write_tokens=699))):
            self.assertIsNone(stage.llm_chain._luna_usage(dict(self.reply, usage=bad))[2])
        for bad in (dict(model="gpt-6-luna-other"), dict(service_tier="priority")):
            self.assertIsNone(stage.llm_chain._luna_usage(dict(self.reply, **bad))[2])

    def test_accounting_failure_blocks_other_work_and_editorial_repurchase(self):
        self.log.side_effect = sqlite3.OperationalError("disk full")
        with self.assertRaises(sqlite3.OperationalError):
            stage.completion(self.root, self.conn, "example", "susi_detail_revise", USER_TEXT)
        with self.assertRaises(stage.MissingReading):
            stage.completion(self.root / "other", self.conn, "example", "susi_detail_revise", USER_TEXT)
        with self.assertRaises(stage.BudgetStop):
            stage.completion(self.root, self.conn, "example", "susi_detail_recheck", [])
        self.assertEqual(self.cli.call_count, 2)

    def test_separate_reader_sees_committed_empty_answers_and_stops_mid_listing(self):
        path = self.root / "snapshot.db"
        writer = sqlite3.connect(path)
        self.addCleanup(writer.close)
        self.conn.backup(writer)
        reader = stage.susi_preview.open_readonly_db(path)
        self.addCleanup(reader.close)
        with writer:
            for version in ("1", "2"):
                ref = stage.digest(["example", "susi_detail_read", version])
                writer.execute("INSERT INTO model_calls VALUES(date('now'),0,.01,?,'empty answer',10)", (ref,))
        self.assertTrue(stage.empty_answer(reader, ref))
        with self.assertRaises(stage.BudgetStop):
            stage.check_budget(reader)
        self.cli.assert_not_called()

    def test_revision_budget_stop_does_not_mark_revision_complete(self):
        self.addCleanup(os.umask, os.umask(0o077))
        item = self.linked_item()
        stage.save(self.root / "verification.json", {})
        stage.save(self.root / "inventory.json", [item])
        stage.save(self.root / ("sol-reviewed-" + stage.digest("i") + ".json"),
                   dict(slug="example", item_id="i", hold="review", draft={"en": {}},
                        review={"issues": ["omission"]}))
        with patch.object(stage.susi_preview, "open_readonly_db", side_effect=self._snapshot), \
                patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[]), \
                patch.object(stage, "revise", side_effect=stage.BudgetStop("cap")):
            self.assertFalse(stage.run(self.root, revise_held=True))
        self.assertFalse(list(self.root.glob("*-revised-*")))

    def test_failed_command_is_scrubbed_and_never_retried(self):
        self.cli.side_effect = [self.login, subprocess.CompletedProcess([], 1, "private", "secret")]
        with self.assertRaisesRegex(stage.llm_chain.LLMUnavailable, r"^Luna: OAuth command failed; no fallback$"):
            stage.completion(self.root, self.conn, "example", "read", USER_TEXT, "abc")
        self.assertEqual(self.log.call_args.kwargs["ok"], 0)
        self.assertIsNone(self.log.call_args.kwargs["list_cost"])
        self.assertEqual(self.log.call_args.kwargs["error"], "OAuth command failed")
        with self.assertRaises(stage.MissingReading):
            stage.completion(self.root, self.conn, "example", "read", [], "abc")
        self.assertEqual(self.cli.call_count, 2)

    def test_lost_or_interrupted_read_never_buys_a_replacement(self):
        key = stage.digest(["example", "read", "v1"])
        self.conn.execute("INSERT INTO model_calls VALUES(date('now'),1,.02,?,NULL,70)", (key,))
        self.conn.commit()
        def timeout(*args, before_send, **kwargs):
            before_send()
            raise TimeoutError
        with patch.object(stage.llm_chain, "luna_text", side_effect=timeout) as call:
            with self.assertRaises(stage.MissingReading):
                stage.completion(self.root, self.conn, "example", "read", [], "v1")
            call.assert_not_called()
            with self.assertRaises(TimeoutError):
                stage.completion(self.root, self.conn, "example", "read", [], "v2")
            with self.assertRaises(stage.MissingReading):
                stage.completion(self.root, self.conn, "example", "read", [], "v2")
            call.assert_called_once()

    def test_unknown_charge_without_saved_reading_is_held(self):
        key = stage.digest(["example", "read", "v1"])
        self.conn.execute("INSERT INTO model_calls VALUES(date('now'),0,NULL,?,'timeout',NULL)", (key,))
        with patch.object(stage.llm_chain, "luna_text") as call:
            with self.assertRaises(stage.MissingReading):
                stage.completion(self.root, self.conn, "example", "read", [], "v1")
            call.assert_not_called()

    def test_accounted_429_survives_restart_and_holds_replay(self):
        def rate_limited(messages, *, before_send, **kwargs):
            before_send()
            self.log(purpose=kwargs["purpose"], ref=kwargs["ref"], ok=0,
                     provider="openai-api", error="HTTP 429", completion_tokens=None,
                     list_cost=0)
            raise stage.llm_chain.LLMUnavailable("HTTP 429")

        with patch.object(stage.llm_chain, "luna_text", side_effect=rate_limited) as call:
            with self.assertRaises(stage.llm_chain.LLMUnavailable):
                stage.completion(self.root, self.conn, "example", "susi_detail_read", [], "v429")
            self.assertEqual(self.log.call_count, 1)
            self.assertTrue(list(stage.READ_CACHE.glob("*.requested")))
            with self.assertRaises(stage.MissingReading):
                stage.completion(self.root, self.conn, "example", "susi_detail_read", [], "v429")
            call.assert_called_once()
            self.assertEqual(self.log.call_count, 1)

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
        with fitz.open() as pdf:
            pdf.new_page()
            pdf.new_page()
            raw = pdf.tobytes()
        doc["md5"] = hashlib.md5(raw).hexdigest()
        # The old cache was checksum-valid but discarded the empty first page.
        (self.root / (doc["md5"] + ".json")).write_text(json.dumps({
            "md5": doc["md5"], "text": "Pool",
            "sha256": hashlib.sha256(b"Pool").hexdigest(),
        }))
        from types import SimpleNamespace
        with patch.object(verify.subprocess, "run", side_effect=[
                SimpleNamespace(stdout=b"\f"), SimpleNamespace(stdout=b"Pool\n\f")]):
            self.assertEqual(verify.verify(doc, self.root, lambda _, p: p.write_bytes(raw)), "drive")
        saved = json.loads((self.root / (doc["md5"] + ".json")).read_text())
        self.assertEqual(saved["page_count"], 2)
        self.assertEqual(stage.original_text(saved), "\fPool\n")

    def test_verify_tiles_tall_page_and_reuses_ocr_cache(self):
        import fitz
        import sys
        from types import SimpleNamespace

        reader = importlib.util.spec_from_file_location(
            "verify_susi_sources", Path(stage.__file__).with_name("verify_susi_sources.py"))
        verify = importlib.util.module_from_spec(reader)
        with patch.dict(sys.modules, {"stage_susi_details": stage}):
            reader.loader.exec_module(verify)
        with fitz.open() as pdf:
            pdf.new_page(width=1600, height=29215)
            pdf.new_page(width=900, height=1200)
            raw = pdf.tobytes()
        doc = {
            "md5": hashlib.md5(raw).hexdigest(),
            "local_path": str(self.root / "blank.pdf"),
            "drive_file_id": "tall-and-normal",
        }
        Path(doc["local_path"]).write_bytes(raw)
        dimensions = []

        def ocr(*_args, **kwargs):
            pixmap = fitz.Pixmap(kwargs["input"])
            dimensions.append((pixmap.width, pixmap.height))
            return SimpleNamespace(stdout=b"Recognized words\f")

        with patch.object(verify.subprocess, "run", side_effect=ocr) as calls:
            self.assertEqual(verify.verify(doc, self.root, lambda *_: None), "local")
            self.assertEqual(calls.call_count, 16)
            self.assertGreater(len(dimensions[:15]), 1)
            self.assertTrue(all(width >= 1000 and height <= 2100
                                for width, height in dimensions))
            # The ordinary 900x1200 page is rendered once, after tall-page tiles.
            self.assertEqual(len(dimensions[15:]), 1)
            saved = json.loads((self.root / (doc["md5"] + ".json")).read_text())
            self.assertEqual(saved["page_count"], 2)
            self.assertEqual(saved["text"].count("\f"), 1)
            self.assertEqual(verify.verify(doc, self.root, lambda *_: None), "cached")
            self.assertEqual(calls.call_count, 16)

    def fake_cli(self, command, **kwargs):
        if command[1] == "login":
            return self.login
        Path(command[command.index("-o") + 1]).write_text("{}", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "not the answer", "")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cache = patch.object(stage, "READ_CACHE", self.root / "cache")
        cache.start()
        self.addCleanup(cache.stop)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE model_calls(called_at,ok,list_cost,ref,error,completion_tokens,"
                          "dev_slug AS ('example'),purpose AS ('susi_detail_read'),provider AS ('openai-api'))")
        self.conn.execute("CREATE TABLE documents(dev_slug,md5)")
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch.dict(stage.llm_chain._PROCESS_SPEND))
        self.log = mocks.enter_context(patch("mcp_server.db.record_model_call"))
        self.login = subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT\n")
        self.cli = mocks.enter_context(patch.object(stage.llm_chain.subprocess, "run",
                                                  side_effect=self.fake_cli))
        self.reply = dict(model="gpt-6-luna", status="completed",
                          usage=dict(input_tokens=1000, input_tokens_details=dict(cached_tokens=100),
                                     output_tokens=100, output_tokens_details=dict(reasoning_tokens=90)),
                          output=[dict(type="reasoning"), dict(type="message", role="assistant",
                                  content=[dict(type="output_text", text="{}")])])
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
        self.cli.assert_not_called()

    def test_cached_reading_survives_prompt_changes(self):
        key = stage.digest(["example", "read", "version"])
        stage.save(self.root / (key + ".json"), {"answer": "saved"})
        self.assertEqual(stage.completion(self.root, self.conn, "example", "read",
                                          [{"content": "changed"}], "version"), "saved")

    def test_legacy_answer_needs_version_and_role_stamped_evidence(self):
        purpose = "susi_detail_read"
        key = stage.digest(["example", purpose, "version"])
        source = dict(drive_file_id="sheet", md5="version", kind="brochure")
        stage.save(self.root / (key + ".json"), {"answer": "{}"})
        with self.assertRaises(stage.MissingReading):
            stage.completion(self.root, self.conn, "example", purpose, [], "version", source=source)
        detail = dict(en="lift", es="elevador", kind="shared", source_quote="Elevador")
        stage.save(self.root / "result-old.json", dict(slug="example", sources=[
            dict(source, details=[detail], ask=None)]))
        result = stage.completion(self.root, self.conn, "example", purpose, [], "version", source=source)
        self.assertEqual(json.loads(result)["property_details"], [detail])
        with self.assertRaises(stage.MissingReading):
            stage.completion(self.root, self.conn, "example", purpose, [], "version",
                             source=dict(source, kind="technical_specs"))
        self.cli.assert_not_called()

    def linked_item(self):
        self.conn.execute("CREATE TABLE wix_links(item_id,dev_slug,collection_id,link_state,site_id)")
        self.conn.execute("INSERT INTO wix_links VALUES('i','example','Listings','linked',?)",
                          (stage.config.WIX_LISTINGS_SITE_ID,))
        return dict(slug="example", id="i", data=dict(published=True, title="Example", saleStatus="resale"))

    def test_owner_approval_is_one_pass_and_does_not_rebuy_or_ignore_pending(self):
        self.conn.execute("INSERT INTO model_calls VALUES(date('now'),1,NULL,'old',NULL,1)")
        self.conn.execute("INSERT INTO model_calls VALUES(date('now'),1,2.1,'other',NULL,1)")
        self.conn.commit()
        for _ in range(2):
            stage.completion(self.root, self.conn, "example", "susi_detail_read", USER_TEXT, "abc",
                             owner_approved=True)
        self.assertEqual(self.cli.call_count, 2)
        with self.assertRaises(stage.BudgetStop):
            stage.check_budget(self.conn)
        (stage.READ_CACHE / "luna.pending").touch()
        with self.assertRaises(stage.BudgetStop):
            stage.check_budget(self.conn, owner_approved=True)

    def test_revision_uses_only_cached_quotes_and_cannot_clear_a_hold(self):
        item = self.linked_item()
        detail = dict(en="lift", es="elevador", source_quote="elevador", kind="shared")
        doc = dict(drive_file_id="d", md5="hash", kind="brochure", modified_time="today")
        result = dict(slug="example", item_id="i", sources=[dict(doc, details=[detail])],
                      keep=[0], skipped=["missing"], draft={}, review={"issues": ["missing qualifier"]},
                      hold="review or incomplete sources")
        raw = {"keep": [0], **{k: dict(summary=(detail[k] + " ") * 30, brief=(detail[k] + " ") * 12,
                                         coverage=[detail[k]]) for k in ("en", "es")}}
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc, dict(doc, drive_file_id="missing", md5=None)]), \
                patch.object(stage, "completion", side_effect=[json.dumps(raw), json.dumps(
                    dict(approved=True, issues=[], human_review=["legacy claim"]))]) as call:
            revised = stage.revise(self.root, self.conn, item, result)
            self.assertTrue(revised["copy_passed"])
            self.assertEqual(revised["hold"], result["hold"])
            self.assertEqual(revised["skipped"], ["missing"])
            doc["md5"] = "changed"
            self.assertEqual(stage.revise(self.root, self.conn, item, result)["hold"], "source changed")
            self.assertEqual([c.args[3] for c in call.call_args_list],
                             ["susi_detail_revise", "susi_detail_recheck"])

    def test_first_pass_and_resume_use_same_revision_identity(self):
        self.addCleanup(os.umask, os.umask(0o077))
        item = self.linked_item()
        stage.save(self.root / "inventory.json", [item])
        stage.save(self.root / "verification.json", {})
        held = dict(hold="review", draft={"en": {}}, review={"issues": ["omission"]})
        with patch.object(stage.susi_preview, "open_readonly_db", side_effect=self._snapshot), \
                patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[]), \
                patch.object(stage, "recover", return_value=held) as recover, \
                patch.object(stage, "revise", return_value={"hold": "review"}) as revise:
            stage.run(self.root, revise_held=True)
            stage.run(self.root, revise_held=True)
        recover.assert_called_once()
        revise.assert_called_once()
        saved = json.loads(next(self.root.glob("luna-reviewed-*.json")).read_text())
        self.assertEqual(revise.call_args.args[-1], saved)
        self.assertEqual((saved["slug"], saved["item_id"]), ("example", "i"))

    def test_cached_review_held_when_same_bytes_get_corrected_details(self):
        item = self.linked_item()
        stage.save(self.root / "inventory.json", [item])
        doc = dict(drive_file_id="d", kind="brochure", md5="a", modified_time="now",
                   data=json.dumps({"property_details": [], "summary": "old"}))
        result = dict(draft={"en": {}}, sources=[dict(doc, details=[])])
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc]), \
                patch.object(stage, "recover", return_value=result) as recover, \
                patch.object(stage, "completion", side_effect=AssertionError):
            stage._run_locked(self.root, self.conn, False)
            saved = json.loads(next(self.root.glob("luna-reviewed-*.json")).read_text())
            doc["data"] = json.dumps({"property_details": [], "summary": "new"})
            self.assertIsNone(stage.review_change(self.conn, item, saved))
            doc["data"] = json.dumps({"property_details": [{"en": "Corrected"}]})
            self.assertEqual(stage.review_change(self.conn, item, saved), "saved reading changed")
            stage._run_locked(self.root, self.conn, True)
            recover.assert_called_once()

    def test_legacy_review_holds_changed_saved_details_but_allows_original_only(self):
        item = self.linked_item()
        detail = dict(en="pool", es="alberca", source_quote="pool")
        doc = dict(drive_file_id="d", kind="brochure", md5="a", modified_time="now",
                   data=json.dumps({"property_details": [detail], "resale_ask": None}))
        legacy = dict(slug="example", item_id="i",
                      sources=[dict(doc, details=[detail], ask=None)], skipped=[])
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc]):
            self.assertIsNone(stage.review_change(self.conn, item, legacy))
            doc["data"] = json.dumps({"property_details": [{"en": "garden"}]})
            self.assertEqual(stage.review_change(self.conn, item, legacy), "saved reading changed")
            doc["data"] = None
            self.assertIsNone(stage.review_change(self.conn, item, legacy))

    def test_review_change_fails_closed_on_malformed_source_shapes(self):
        item = self.linked_item()
        doc = dict(drive_file_id="d", kind="brochure", md5="a", modified_time="now", data=None)
        source = dict(drive_file_id="d", md5="a", kind="brochure", modified_time="now",
                      details=[], ask=None)
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc]):
            for sources in ([{}], "not-a-list", {"drive_file_id": "d"}):
                for result in (dict(sources=sources), dict(sources=sources, readings="stamp")):
                    result.update(slug="example", item_id="i")
                    self.assertEqual(stage.review_change(self.conn, item, result), "source changed")
            self.assertIsNone(stage.review_change(
                self.conn, item, dict(slug="example", item_id="i", sources=[source], skipped=[])))
            for field, value in (("drive_file_id", ["d"]), ("md5", {"hash": "a"}),
                                 ("kind", ""), ("modified_time", {"time": "now"})):
                bad = dict(source, **{field: value})
                self.assertEqual(stage.review_change(self.conn, item, dict(
                    slug="example", item_id="i", sources=[bad], skipped=[])), "source changed")
            for skipped in (None, [{"drive_file_id": "d"}]):
                self.assertEqual(stage.review_change(self.conn, item, dict(
                    slug="example", item_id="i", sources=[source], skipped=skipped)),
                    "source changed")

    def test_malformed_saved_reading_holds_batch_item_without_crashing(self):
        item = self.linked_item()
        doc = dict(drive_file_id="d", kind="brochure", md5="a", modified_time="now",
                   data="{malformed")
        result = dict(draft={"en": {}}, sources=[dict(
            drive_file_id="d", kind="brochure", md5="a", modified_time="now",
            details=[{"en": "pool"}], ask=None)])
        stage.save(self.root / "inventory.json", [item])
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc]), \
                patch.object(stage, "recover", return_value=result):
            stage._run_locked(self.root, self.conn, False)
        saved = json.loads(next(self.root.glob("luna-reviewed-*.json")).read_text())
        self.assertEqual(saved["hold"], "saved reading changed")

    def test_sources_marks_malformed_catalog_readings_as_conflicts(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE documents(dev_slug,drive_file_id,md5,modified_time,drive_name,
                text_path,local_path,drive_path,mime_type,doc_type_override,doc_type,
                publicly_shareable,is_real_estate,relevance,text_chars);
            CREATE TABLE extracted(dev_slug,drive_file_id,document_hash,doc_type,data,created_at);
            CREATE TABLE extraction_versions(id,dev_slug,drive_file_id,document_hash,doc_type,data_json);
            INSERT INTO documents VALUES('example','d','hash','now','facts.pdf','','','',
                'application/pdf',NULL,'brochure',1,1,'listing',100);
            INSERT INTO extracted VALUES('example','d','hash','brochure','{malformed','now');
        """)
        source, = stage.sources(conn, "example")
        self.assertTrue(source["reading_conflict"])
        self.assertIsNone(source["data"])

    def test_legacy_writer_hold_has_one_correction_from_quotes_and_no_reread(self):
        item = self.linked_item()
        doc = dict(drive_file_id="d", kind="brochure", md5="a", modified_time="now")
        detail = dict(en="garden", es="jardín", kind="private", source_quote="garden")
        inputs = stage.input_digest(item, [doc])
        held = dict(slug="example", item_id="i", hold="writer validation", inputs=inputs,
                    findings=["missing coverage"], keep=[1], skipped=[],
                    sources=[dict(doc, details=[detail, detail])])
        path = self.root / ("luna-reviewed-" + inputs + ".json")
        stage.save(path, held)
        stage.save(self.root / "inventory.json", [item])
        raw = dict(keep=[1], paragraphs=[dict(covers=[1], en="garden " * 30, es="jardín " * 30)],
                   en=dict(brief="garden " * 12), es=dict(brief="jardín " * 12))
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=[doc]), \
                patch.object(stage, "completion", side_effect=[json.dumps(raw), json.dumps(
                    dict(approved=True, issues=[], human_review=[]))]) as call:
            for _ in range(2):
                stage._run_locked(self.root, self.conn, True)
        self.assertEqual([c.args[3] for c in call.call_args_list], ["susi_detail_revise", "susi_detail_recheck"])
        for request in call.call_args_list:
            self.assertNotIn("missing coverage", request.args[4][0]["content"])
        self.assertEqual(json.loads(path.read_text()), held)
        correction = json.loads(next(self.root.glob("luna-revised-*")).read_text())
        self.assertTrue(correction["copy_passed"])
        self.assertEqual(correction["hold"], held["hold"])

    def _snapshot(self):
        self.conn.commit()
        conn = sqlite3.connect(":memory:")
        self.conn.backup(conn)
        return conn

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
                patch.object(stage, "completion", return_value=json.dumps({"property_details": []})) as ask:
            result = stage.recover(self.root, self.conn, "example", "Example", {})
        self.assertEqual(ask.call_count, 1)
        self.assertNotIn("SECRET", ask.call_args.args[4][0]["content"])
        self.assertEqual(result["skipped"], ["a"])
        self.assertIn("hold", result)

    def test_recovery_scope_and_saved_reading_identity(self):
        c = self.conn
        c.row_factory = sqlite3.Row
        c.executescript("""
            DROP TABLE documents;
            CREATE TABLE documents(dev_slug,drive_file_id,md5,modified_time,drive_name,
                text_path,local_path,drive_path,mime_type,doc_type_override,doc_type,
                publicly_shareable,is_real_estate,relevance,text_chars);
            CREATE TABLE extracted(dev_slug,drive_file_id,document_hash,doc_type,data,created_at);
            CREATE TABLE extraction_versions(id,dev_slug,drive_file_id,document_hash,doc_type,data_json);
        """)
        for fid, share, real, relevance, override in (
                ("pdf",1,None,None,None), ("override",1,1,"listing","brochure"),
                ("manual",1,1,"listing","other"), ("private",0,1,"listing",None),
                ("unrelated",1,0,"listing",None), ("wrong",1,1,"mismatch",None)):
            c.execute("""INSERT INTO documents VALUES ('example',?,?,1,'A.pdf','','',
                       'Proyecto/Fichas Técnicas/','application/pdf',?,'other',?,?,?,0)""",
                      (fid, fid, override, share, real, relevance))
        c.execute("""INSERT INTO documents VALUES ('example','work',NULL,1,'Plan','','','',
                   'application/vnd.google-apps.document',NULL,'master_plan',1,1,'listing',0)""")
        data = json.dumps({"property_details": []})
        c.execute("""INSERT INTO documents VALUES ('example','old','pdf',1,'Copy.pdf','','',
                   '', 'application/pdf',NULL,'technical_specs',1,1,'listing',0)""")
        c.execute("INSERT INTO extracted VALUES('example','old','pdf','technical_specs',?,1)", (data,))
        c.execute("INSERT INTO extraction_versions VALUES(1,'example','override','override','brochure',?)",
                  (data,))
        for slug, role in (("other","technical_specs"), ("example","price_list")):
            c.execute("INSERT INTO extracted VALUES(?,'pdf','pdf',?,'{\"property_details\":[1]}',2)",
                      (slug, role))
        docs = {d["drive_file_id"]: d for d in stage.sources(c, "example")}
        self.assertEqual(set(docs), {"pdf", "old", "override", "work"})
        self.assertEqual(docs["pdf"]["kind"], "technical_specs")
        self.assertEqual(docs["override"]["kind"], "brochure")
        self.assertEqual(docs["pdf"]["data"], data)
        self.assertEqual(docs["override"]["data"], data)
        self.assertIsNone(docs["work"]["data"])
        c.execute("INSERT INTO extraction_versions VALUES(4,'example','override','override','brochure',?)",
                  (json.dumps({"listing_type_basis": "unverified_vision_only",
                               "property_details": [{"en": "Unconfirmed"}]}),))
        self.assertEqual(next(d["data"] for d in stage.sources(c, "example")
                              if d["drive_file_id"] == "override"), data)
        self.assertEqual(c.execute("SELECT doc_type FROM documents WHERE drive_file_id='pdf'").fetchone()[0],
                         "other")
        c.execute("INSERT INTO extraction_versions VALUES(3,'example','pdf','pdf','technical_specs',?)",
                  (json.dumps({"property_details": [{"en": "Different scope"}]}),))
        copies = [d for d in stage.sources(c, "example") if d["md5"] == "pdf"]
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(d.get("reading_conflict") and d["data"] is None for d in copies))
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=copies), \
                patch.object(stage, "completion", side_effect=AssertionError):
            result = stage.recover(self.root, c, "example", "Example", {})
        self.assertEqual(result["pending"], [{"reason": "conflicting saved readings", "request": "pdf"}])
        c.execute("UPDATE extraction_versions SET data_json=? WHERE id=3",
                  (json.dumps({"property_details": [], "description": "Other summary"}),))
        copies = [d for d in stage.sources(c, "example") if d["md5"] == "pdf"]
        self.assertTrue(all(d["data"] and not d.get("reading_conflict") for d in copies))
        c.execute("DELETE FROM extraction_versions WHERE id=3")
        c.execute("UPDATE documents SET publicly_shareable=0 WHERE drive_file_id='old'")
        c.execute("INSERT INTO extraction_versions VALUES(2,'example','old','pdf','technical_specs',?)",
                  (data,))
        docs = {d["drive_file_id"]: d for d in stage.sources(c, "example")}
        self.assertIsNone(docs["pdf"]["data"])

    def test_same_bytes_in_other_role_hold_without_second_read(self):
        raw = b"same source bytes"
        pdf = self.root / "same.pdf"
        pdf.write_bytes(raw)
        text = self.root / "same.txt"
        text.write_text("Same source bytes with public physical details.")
        digest = hashlib.md5(raw).hexdigest()
        docs = [
            dict(drive_file_id="a", md5=digest, modified_time="today", kind="brochure",
                 local_path=str(pdf), text_path=str(text), data=None),
            dict(drive_file_id="b", md5=digest, modified_time="today", kind="technical_specs",
                 local_path=str(pdf), text_path=str(text), data=None),
        ]
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=docs), \
                patch.object(stage, "completion",
                             return_value=json.dumps({"property_details": [], "resale_ask": None})) as ask:
            result = stage.recover(self.root, self.conn, "example", "Example", {})
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(result["skipped"], ["b"])
        self.assertEqual(result["pending"], [
            {"reason": "incompatible role reading", "request": digest}])

    def test_held_duplicate_and_distinct_workspace_sources(self):
        item = self.linked_item()
        doc = dict(drive_file_id="a", md5="hash", kind="brochure", modified_time="today")
        docs = [doc, dict(doc, drive_file_id="b"), dict(doc, drive_file_id="c", md5=None)]
        result = dict(slug="example", item_id="i", sources=[], skipped=["a", "c"])
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=docs):
            self.assertIsNone(stage.review_change(self.conn, item, result))
            docs.append(dict(doc, drive_file_id="d", md5=None))
            self.assertEqual(stage.review_change(self.conn, item, result), "source set changed")
            docs.pop()
            docs[1]["kind"] = "master_plan"
            self.assertEqual(stage.review_change(self.conn, item, result), "source set changed")
            self.conn.execute("UPDATE wix_links SET link_state='inactive'")
            self.assertIn("mapping", stage.review_change(self.conn, item, result))

    def test_original_integrity_and_bad_answers_are_held_per_document(self):
        stage.save(self.root / "verification.json", {})
        originals = self.root / "originals"
        originals.mkdir()
        docs = []
        for fid in ("a","b","c","d","e","f"):
            docs.append(dict(drive_file_id=fid, md5=fid, modified_time="today", kind="brochure", data=None))
            stage.save(originals / (fid + ".json"), dict(md5="other" if fid=="a" else fid,
                       text="changed" if fid=="b" else "original", sha256=hashlib.sha256(b"original").hexdigest()))
        docs.append(dict(docs[0], drive_file_id="work", md5=None))
        with patch.object(stage.freshness, "state_for", return_value={"state": "fresh"}), \
                patch.object(stage, "sources", return_value=docs), \
                patch.object(stage, "completion", side_effect=["{", "[]", '{"property_details":false}',
                    '{"property_details":[]}']) as ask:
            result = stage.recover(self.root, self.conn, "example", "Example", {})
        self.assertEqual([call.args[5] for call in ask.call_args_list], list("cdef"))
        self.assertEqual(result["skipped"], [*list("abcde"), "work"])
        self.assertEqual(result["without_details"], ["f"])
        self.assertEqual(result["hold"], "no verified public details")
