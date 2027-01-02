# -*- coding: utf-8 -*-
"""Improvement drip: priority, ask-once and the daily budget.

Isolated temporary SQLite only; readers are mocked, no model calls.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, document_reads, improve_drip, price_sqm, sync


class ImproveDripTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        self._conn = sqlite3.connect(tmp.name)
        self._conn.row_factory = sqlite3.Row
        patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        root = Path(self._dir.name)
        for name, value in (("STATE_DIR", root / "state"),
                            ("LOCK_PATH", root / "lock"),
                            ("PRICE_REREAD_LOCK", root / "price-lock"),
                            ("CALL_DELAY", 0)):
            p = mock.patch.object(improve_drip, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.file = root / "doc.pdf"
        self.file.write_bytes(b"%PDF fake")
        for slug in ("linked", "other"):
            self._conn.execute(
                "INSERT INTO developments (slug, name, created_at, updated_at)"
                " VALUES (?, ?, '2026-01-01', '2026-01-01')", (slug, slug))
        self._conn.execute(
            "INSERT INTO wix_links (dev_slug, site_id, collection_id, item_id,"
            " link_state, created_at, updated_at) VALUES ('linked', 's', 'Listings',"
            " 'i', 'linked', '2026-01-01', '2026-01-01')")
        self._add("other", "o-price", "price_list", "2026-06-01")
        self._add("linked", "l-old", "price_list", "2026-01-01")
        self._add("linked", "l-new", "price_list", "2026-05-01")
        self._add("linked", "l-bro", "brochure", "2026-02-01")
        self._conn.commit()
        improve_drip.save_ledger({"facts|prior|file": {
            "md5": "prior", "outcome": "stored", "day": "2026-01-01",
            "attempts": 1, "cost": 0.01}})

    def _add(self, slug, fid, doc_type, modified):
        self._conn.execute(
            "INSERT INTO documents (dev_slug, drive_file_id, drive_name, doc_type,"
            " md5, modified_time, local_path, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (slug, fid, fid, doc_type, f"md5-{fid}", modified, str(self.file),
             "2026-01-01"))

    def test_linked_newest_price_list_first_then_facts_then_older(self):
        queue = improve_drip.build_queue(ledger={})
        self.assertEqual([i["doc"]["drive_file_id"] for i in queue],
                         ["l-new", "l-bro", "l-old", "o-price"])

    def test_missing_damaged_or_interrupted_ledger_stops_before_read(self):
        path = improve_drip._ledger_path()
        ledger = improve_drip.load_ledger()
        with mock.patch.object(improve_drip, "_read_price") as read:
            path.unlink()
            for body in (None, "{", "{}", '{"bad":{}}'):
                if body is not None:
                    path.write_text(body)
                with self.assertRaises(RuntimeError):
                    improve_drip.run()
            improve_drip.save_ledger(ledger)
            read.assert_not_called()
            read.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                improve_drip.run()
            with self.assertRaisesRegex(RuntimeError, "Interrupted"):
                improve_drip.run()
            read.assert_called_once()

    def test_paid_failure_and_restored_version_are_not_retried(self):
        ledger = improve_drip.load_ledger()
        doc = dict(dev_slug="linked", drive_file_id="l-new", md5="A")
        for version in ("A", "B"):
            doc["md5"] = version
            improve_drip._reserve(ledger, "price", doc, "2026-12-23")
            improve_drip._record(ledger, "price", doc, "provider_failure", .03, "2026-12-23")
        for version in ("A", "B"):
            self.assertTrue(improve_drip._ledger_blocks(ledger, "price", dict(doc, md5=version)))
        self.assertEqual(improve_drip.spent_today(ledger, "2026-12-23"), .06)

    def test_a_failed_ask_with_no_recorded_cost_stays_held(self):
        ledger = {"price|linked|l-new": {"md5": "md5-l-new", "outcome": "provider_failure",
                                         "attempts": 1, "cost": 0.0, "day": "2026-12-23"}}
        queue = improve_drip.build_queue(ledger=ledger)
        self.assertEqual([i["doc"]["drive_file_id"] for i in queue],
                         ["l-bro", "l-old", "o-price"])

    def test_macos_metadata_files_are_not_documents(self):
        self._add("linked", "._junk", "brochure", "2026-07-01")
        self._conn.commit()
        queue = improve_drip.build_queue(ledger={})
        self.assertNotIn("._junk", [i["doc"]["drive_file_id"] for i in queue])

    def test_a_document_that_answered_nothing_is_not_asked_again(self):
        with mock.patch.object(improve_drip, "_read_price", return_value="no_result"), \
             mock.patch.object(improve_drip, "_read_facts", return_value="no_result"), \
             mock.patch.object(improve_drip, "_process_spend", return_value=0.0):
            first = improve_drip.run(budget=2, today="2026-12-23")
            second = improve_drip.run(budget=2, today="2026-12-24")
        self.assertEqual(len(first["items"]), 4)
        self.assertEqual(second["items"], [])
        self.assertEqual(second["detail_coverage_after"]["by_reason"], {"no_reading": ["linked"]})
        # A changed file is asked again.
        self._conn.execute("UPDATE documents SET md5='changed' WHERE drive_file_id='l-bro'")
        self._conn.commit()
        queue = improve_drip.build_queue()
        self.assertEqual([i["doc"]["drive_file_id"] for i in queue], ["l-bro"])

    def test_legacy_prompt_marker_is_not_proof_of_detail_coverage(self):
        self._conn.execute("""
            INSERT INTO extracted(dev_slug,drive_file_id,doc_type,data,created_at)
            VALUES('linked','l-bro','brochure','{"total_units":null}','2026-01-01')
        """)
        self.assertFalse(any(i["kind"] == "facts" for i in improve_drip.build_queue()))
        self.assertEqual(improve_drip.detail_coverage(self._conn)["by_reason"],
                         {"unversioned": ["linked"]})
        self._conn.execute("UPDATE extracted SET document_hash='md5-l-bro'")
        self.assertEqual(improve_drip.detail_coverage(self._conn)["by_reason"],
                         {"no_recorded_details": ["linked"]})

    def test_provider_failure_is_not_retried_on_a_later_run(self):
        with mock.patch.object(improve_drip, "_read_price", return_value="provider_failure"), \
             mock.patch.object(improve_drip, "_read_facts", return_value="provider_failure"), \
             mock.patch.object(improve_drip, "_process_spend", return_value=0.0):
            first = improve_drip.run(budget=2, today="2026-12-20")
            second = improve_drip.run(budget=2, today="2026-12-21")
        self.assertEqual(len(first["items"]), 4)
        self.assertEqual(second["items"], [])
        self.assertEqual(improve_drip.build_queue(), [])

    def test_budget_stops_the_day_and_counts_earlier_runs(self):
        with mock.patch.object(improve_drip, "_read_price", return_value="stored_no_prices"), \
             mock.patch.object(improve_drip, "_read_facts", return_value="stored"), \
             mock.patch.object(improve_drip, "_process_spend", side_effect=[0.0, 0.019, 0.019, 0.038]):
            first = improve_drip.run(budget=0.02, today="2026-12-23")
            second = improve_drip.run(budget=0.02, today="2026-12-23")
        self.assertEqual(len(first["items"]), 1)
        self.assertEqual(first["stopped"], "budget")
        self.assertEqual(second["items"], [])
        ledger = json.loads((improve_drip.STATE_DIR / "ledger.json").read_text())
        self.assertEqual(len(ledger), 2)  # prior history plus today's read

    def test_run_recovers_pending_receipt_before_paid_selection_and_on_retry(self):
        doc = db.get_document_by_drive_id("linked", "l-new")
        self.assertTrue(document_reads.reserve(doc))
        result = {
            "currency": "MXN",
            "price_range": "2,000,000 MXN",
            "price_per_sqm": {"1_bed": 29411.76},
            "units": [["A", "1_bed", 2_000_000, 68, "available"]],
            "type_ranges": price_sqm.type_ranges_from_units(
                [["A", "1_bed", 2_000_000, 68, "available"]]),
            "input": "text",
            "notes": "computed from units: 1_bed=1",
        }
        self.assertTrue(document_reads.save_pending(doc, result))
        other_doc = db.get_document_by_drive_id("other", "o-price")
        self.assertTrue(document_reads.reserve(other_doc))
        self.assertTrue(document_reads.save_pending(other_doc, result))
        # The cache is gone, but the durable receipt and ledger marker remain.
        self._conn.execute(
            "UPDATE documents SET local_path=NULL WHERE dev_slug='linked' AND drive_file_id='l-new'")
        self._conn.commit()
        ledger = improve_drip.load_ledger()
        improve_drip._reserve(ledger, "price", doc, "2026-12-23")
        improve_drip._record(ledger, "price", doc, "error: RuntimeError", 0, "2026-12-23")
        improve_drip.save_ledger(ledger)

        with mock.patch.object(improve_drip, "_read_price") as paid_price, \
             mock.patch.object(improve_drip, "_read_facts") as paid_facts, \
             mock.patch.object(improve_drip, "_process_spend", return_value=0.0):
            preview = improve_drip.run(budget=0, dev_slug="linked", dry_run=True, today="2026-12-23")
            self.assertEqual(preview["receipts_recovered"], 0)
            self.assertIsNone(db.get_price_sqm("linked", "l-new"))
            first = improve_drip.run(budget=0, dev_slug="linked", today="2026-12-23")
            second = improve_drip.run(budget=0, dev_slug="linked", today="2026-12-23")

        self.assertEqual(first["receipts_recovered"], 1)
        self.assertEqual(second["receipts_recovered"], 0)
        self.assertEqual(improve_drip.load_ledger(), ledger)
        self.assertEqual(first["items"], [])
        self.assertEqual(second["items"], [])
        self.assertIsNotNone(db.get_price_sqm("linked", "l-new"))
        pending = self._conn.execute(
            """SELECT pending_json FROM document_read_requests
                WHERE dev_slug='linked' AND drive_file_id='l-new'"""
        ).fetchone()[0]
        self.assertIsNone(pending)
        other_pending = self._conn.execute(
            """SELECT pending_json FROM document_read_requests
                WHERE dev_slug='other' AND drive_file_id='o-price'"""
        ).fetchone()[0]
        self.assertIsNotNone(other_pending)
        paid_price.assert_not_called()
        paid_facts.assert_not_called()

    def test_held_narrative_receipt_is_reported_and_recovered_without_a_read(self):
        def held_answer(_dev, doc):
            db.update_document_relevance(doc["dev_slug"], doc["drive_file_id"], "review")
            self.assertTrue(document_reads.save_pending(doc, {"no_amenities": True}))
            return None

        with mock.patch.object(improve_drip, "_read_price", return_value="no_result"), \
             mock.patch.object(sync, "_do_llm_extraction", side_effect=held_answer) as read:
            first = improve_drip.run(budget=2, dev_slug="linked")
            facts = [item for item in first["items"] if item["kind"] == "facts"]
            self.assertEqual([item["outcome"] for item in facts], ["projection_held"])
            self.assertIsNone(document_reads.matching_extraction(
                db.get_document_by_drive_id("linked", "l-bro")))
            self.assertEqual(improve_drip.run(budget=0, dev_slug="linked")["receipts_recovered"], 0)
            db.update_document_relevance("linked", "l-bro", "listing")
            self.file.unlink()
            self.assertEqual(improve_drip.run(budget=0, dev_slug="linked")["receipts_recovered"], 1)
            self.assertEqual(improve_drip.run(budget=0, dev_slug="linked")["receipts_recovered"], 0)
            read.assert_called_once()
        self.assertTrue(document_reads.matching_extraction(
            db.get_document_by_drive_id("linked", "l-bro"))["data"]["no_amenities"])


class CommandCodeSessionTest(unittest.TestCase):
    def test_every_commandcode_request_carries_one_session_id_per_call(self):
        from mcp_server import llm_chain
        seen = []

        def fake_post(url, json=None, timeout=None, headers=None, stream=False):
            self.assertTrue(stream)
            seen.append(headers.get("CommandCode-Session-Id"))
            response = mock.Mock(status_code=200)
            response.json.return_value = {"choices": [{"message": {"content": "ok"},
                                                       "finish_reason": "stop"}]}
            return response

        provider = llm_chain.Provider(name="commandcode", base_url="https://x",
                                      api_key="k", model="m")
        with mock.patch.object(llm_chain.requests, "post", side_effect=fake_post), \
             mock.patch.object(llm_chain, "_log_model_call"):
            for _ in range(2):
                llm_chain.chat(messages=[{"role": "user", "content": "hi"}],
                               providers=[provider])
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(seen))
        self.assertNotEqual(seen[0], seen[1])


class ProcessSpendTest(unittest.TestCase):
    def test_each_logged_call_adds_its_cost_to_this_process(self):
        from mcp_server import llm_chain
        before = llm_chain.process_spend()
        with mock.patch.object(llm_chain, "_usage_fields", return_value=(10, 5, 0.25)), \
             mock.patch.object(db, "record_model_call", return_value=1):
            fake = mock.Mock(name="provider")
            fake.name, fake.model = "p", "m"
            llm_chain._log_model_call(provider=fake, purpose=None, dev_slug=None,
                                      ref=None, ok=True, response={})
        self.assertAlmostEqual(llm_chain.process_spend() - before, 0.25)


if __name__ == "__main__":
    unittest.main()
