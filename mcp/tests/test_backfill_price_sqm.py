# -*- coding: utf-8 -*-
"""Tests for the full price-list re-read runner (scripts/backfill_price_sqm.py).

Isolated fixtures only: temporary SQLite databases and files; readers are
mocked, so no model calls or network happen here.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, document_reads, extractor, improve_drip, price_sqm, sync


def _load_script(name: str):
    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_script_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_temp_db() -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    conn = sqlite3.connect(tmp.name)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    conn.close()
    return Path(tmp.name)


class BackfillRunnerTest(unittest.TestCase):
    def setUp(self):
        self._path = _make_temp_db()
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        db.init_db()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._root = Path(self._tmp.name)
        self.runner = _load_script("backfill_price_sqm")
        self.runner.CALL_DELAY = 0
        self._conn.execute(
            """INSERT INTO developments (slug, name, location, zone,
                                         created_at, updated_at)
               VALUES ('dev', 'Dev', 'Tulum', 'Tulum',
                       '2026-01-01', '2026-01-01')""")
        self._conn.commit()

    def tearDown(self):
        self._patcher.stop()
        self._conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self._path) + suffix).unlink(missing_ok=True)

    def _add_doc(self, fid: str, local_path: str, *, doc_type="price_list",
                 doc_type_override=None, text_path=None):
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, drive_name,
                                      doc_type, doc_type_override, local_path,
                                      text_path, md5, created_at)
               VALUES ('dev', ?, ?, ?, ?, ?, ?, ?, '2026-01-01')""",
            (fid, f"{fid}{Path(local_path).suffix}", doc_type,
             doc_type_override, local_path, text_path, "hash-" + fid))
        self._conn.commit()

    def _result(self, **extra):
        data = {
            "currency": "MXN",
            "price_range": "2,000,000 MXN",
            "price_per_sqm": {"1_bed": 29411.76},
            "units": [["A", "1_bed", 2_000_000, 68, "available"]],
            "type_ranges": price_sqm.type_ranges_from_units(
                [["A", "1_bed", 2_000_000, 68, "available"]]),
            "input": "text",
            "notes": "computed from units: 1_bed=1",
        }
        data.update(extra)
        return data

    def test_image_file_without_text_path_is_included_and_read_by_vision(self):
        image = self._root / "lista.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self._add_doc("img1", str(image))
        with mock.patch.object(
                price_sqm, "_extract_price_data_via_vision",
                return_value=self._result(input="image")) as vision:
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        vision.assert_called_once()
        self.assertEqual(vision.call_args.args[1], str(image))
        self.assertEqual(stats["stored"], 1)
        row = db.get_price_sqm("dev", "img1")
        self.assertIsNotNone(row)
        self.assertEqual(row["price_1_bed"], 29411.76)

    def test_doc_type_override_counts_as_price_list(self):
        pdf = self._root / "override.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("ovr", str(pdf), doc_type="brochure",
                      doc_type_override="price_list")
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                return_value=self._result()) as reader:
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        reader.assert_called_once()
        self.assertEqual(stats["stored"], 1)

    def test_an_availability_map_is_read_after_the_price_lists(self):
        pdf = self._root / "lista.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("a-map", str(pdf), doc_type="availability_map")
        self._add_doc("z-list", str(pdf))
        # Price lists first: a run stopped by --limit has the ordinary lists.
        self.assertEqual(
            [doc["drive_file_id"]
             for doc in self.runner.list_price_documents("dev")],
            ["z-list", "a-map"])
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                return_value=self._result()):
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(stats["stored"], 2)

    def test_doc_types_narrows_the_selection(self):
        pdf = self._root / "lista.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("a-map", str(pdf), doc_type="availability_map")
        self._add_doc("z-list", str(pdf))
        docs = self.runner.list_price_documents(
            "dev", self.runner.parse_doc_types("price_list"))
        self.assertEqual([doc["drive_file_id"] for doc in docs], ["z-list"])
        self.assertEqual(
            self.runner.parse_doc_types(None),
            self.runner.DEFAULT_DOC_TYPES)

    def test_resume_skips_document_with_same_reader_and_version(self):
        pdf = self._root / "lista.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("p1", str(pdf))
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                return_value=self._result()) as reader:
            first = self.runner.run_backfill(dev_slug="dev", reader="text")
            self.assertEqual(first["stored"], 1)
            self.assertEqual(reader.call_count, 1)
            second = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(second["stored"], 0)
        self.assertEqual(second["skipped_resume"], 1)
        self.assertEqual(second["read"], 0)

    def test_zero_limit_does_not_reserve_read_or_estimate_a_document(self):
        pdf = self._root / "zero.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("eligible", str(pdf))
        with mock.patch.object(self.runner, "read_document",
                               side_effect=AssertionError("zero budget read")):
            estimate = self.runner.estimate_run(dev_slug="dev", limit=0)
            stats = self.runner.run_backfill(dev_slug="dev", limit=0)
        self.assertEqual((estimate["documents"], estimate["estimated_calls"]), (0, 0))
        self.assertEqual((stats["selected"], stats["read"]), (0, 0))
        self.assertEqual(self._conn.execute(
            "SELECT count(*) FROM document_read_requests").fetchone()[0], 0)

    def test_negative_limit_is_rejected_before_selection(self):
        with mock.patch.object(self.runner, "list_price_documents",
                               side_effect=AssertionError("invalid budget selected sources")):
            for command in (self.runner.run_backfill, self.runner.estimate_run):
                with self.assertRaisesRegex(ValueError, "non-negative"):
                    command(dev_slug="dev", limit=-1)

    def test_resume_applies_saved_receipt_after_price_apply_failure(self):
        pdf = self._root / "lista.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("pending", str(pdf))
        result = self._result()
        apply = sync._apply_price_result
        calls = 0

        def fail_once_then_apply(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("simulated apply failure")
            return apply(*args, **kwargs)

        with mock.patch.object(self.runner, "read_document", return_value=result) as reader, \
                mock.patch.object(sync, "_apply_price_result",
                                  side_effect=fail_once_then_apply):
            with self.assertRaisesRegex(RuntimeError, "simulated apply failure"):
                self.runner.run_backfill(dev_slug="dev", reader="text")
            pending = self._conn.execute(
                "SELECT pending_json FROM document_read_requests WHERE dev_slug='dev'"
            ).fetchone()[0]
            self.assertTrue(pending)
            pdf.unlink()
            resumed = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(resumed["read"], 0)
        self.assertIsNotNone(db.get_price_sqm("dev", "pending"))
        self.assertIsNone(self._conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE dev_slug='dev'"
        ).fetchone()[0])

    def test_held_receipt_does_not_stop_backfill_or_trigger_another_read(self):
        pdf = self._root / "list.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("first", str(pdf))
        self._add_doc("second", str(pdf))
        read_ids = []

        def answer(doc, *_):
            fid = doc["drive_file_id"]
            read_ids.append(fid)
            if len(read_ids) == 1:
                with contextlib.closing(sqlite3.connect(str(self._path))) as other:
                    other.execute(
                        "UPDATE documents SET relevance='review' WHERE dev_slug='dev' AND drive_file_id=?",
                        (fid,))
                    other.commit()
            return self._result()

        with mock.patch.object(self.runner, "read_document", side_effect=answer):
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertCountEqual(read_ids, ["first", "second"])
        held, eligible = read_ids
        self.assertEqual((stats["read"], stats["stored"], stats["pending"]), (2, 1, 1))
        self.assertIsNone(db.get_price_sqm("dev", held))
        self.assertIsNotNone(db.get_price_sqm("dev", eligible))
        receipt = self._conn.execute(
            "SELECT applied,pending_json FROM document_read_requests WHERE drive_file_id=?",
            (held,)).fetchone()
        self.assertEqual(receipt["applied"], 0)
        self.assertIsNotNone(receipt["pending_json"])
        pdf.unlink()
        with mock.patch.object(self.runner, "read_document", side_effect=AssertionError("new read")):
            self.assertEqual(self.runner.run_backfill(dev_slug="dev")["read"], 0)
            self.assertIsNone(db.get_price_sqm("dev", held))
            db.update_document_relevance("dev", held, "listing")
            self.assertEqual(self.runner.run_backfill(dev_slug="dev")["read"], 0)
        self.assertIsNotNone(db.get_price_sqm("dev", held))
        self.assertEqual(tuple(self._conn.execute(
            "SELECT applied,pending_json FROM document_read_requests WHERE drive_file_id=?",
            (held,)).fetchone()), (1, None))

    def test_improve_price_path_applies_pending_receipt(self):
        pdf = self._root / "improve.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("improve", str(pdf))
        doc = db.get_document_by_drive_id("dev", "improve")
        self.assertTrue(document_reads.reserve(doc))
        result = self._result()
        with mock.patch.object(self.runner, "read_document", return_value=result):
            outcome = improve_drip._read_price(self.runner, doc)
        self.assertEqual(outcome, "stored")
        self.assertIsNotNone(db.get_price_sqm("dev", "improve"))
        self.assertIsNone(self._conn.execute(
            "SELECT pending_json FROM document_read_requests WHERE dev_slug='dev'"
        ).fetchone()[0])

    def test_a_reader_version_bump_selects_nothing(self):
        pdf = self._root / "lista.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("p1", str(pdf))
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                return_value=self._result()) as reader:
            self.runner.run_backfill(dev_slug="dev", reader="text")
            with mock.patch.object(price_sqm, "PRICE_READER_VERSION", "2099-01-01"):
                second = self.runner.run_backfill(dev_slug="dev", reader="text")
                third = self.runner.run_backfill(
                    dev_slug="dev", reader="image_checked")
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(second["selected"], 0)
        self.assertEqual(third["selected"], 0)

    def test_a_changed_file_is_read_again(self):
        pdf = self._root / "lista.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("p1", str(pdf))
        self._conn.execute("UPDATE documents SET md5='old' WHERE drive_file_id='p1'")
        self._conn.commit()
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                return_value=self._result()) as reader:
            self.runner.run_backfill(dev_slug="dev", reader="text")
            self._conn.execute("UPDATE documents SET md5='new' WHERE drive_file_id='p1'")
            self._conn.commit()
            second = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(second["stored"], 1)

    def test_provider_unavailable_stores_nothing_and_continues(self):
        for fid in ("bad", "good"):
            pdf = self._root / f"{fid}.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            self._add_doc(fid, str(pdf))
        side_effect = [
            extractor.ProviderUnavailable("no provider"),
            self._result(),
        ]
        with mock.patch.object(self.runner, "read_document",
                               side_effect=side_effect) as reader:
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(stats["provider_failures"], 1)
        self.assertEqual(stats["stored"], 1)
        self.assertIsNone(db.get_price_sqm("dev", "bad"))
        self.assertIsNotNone(db.get_price_sqm("dev", "good"))

    def test_stops_after_consecutive_provider_failures(self):
        for i in range(8):
            pdf = self._root / f"d{i}.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            self._add_doc(f"d{i}", str(pdf))
        with mock.patch.object(self.runner, "read_document",
                               side_effect=extractor.ProviderUnavailable("out")) as reader, \
                mock.patch.object(self.runner, "MAX_CONSECUTIVE_PROVIDER_FAILURES", 3):
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(reader.call_count, 3)
        self.assertTrue(stats["provider_stopped"])

    def test_truncated_answer_stores_nothing(self):
        pdf = self._root / "trunc.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        self._add_doc("trunc", str(pdf))
        truncated = self._result(
            price_per_sqm={}, units=[], type_ranges={},
            notes=f"{price_sqm.UNITS_TRUNCATED_MARKER}: answer truncated")
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               return_value=truncated):
            stats = self.runner.run_backfill(dev_slug="dev", reader="text")
        self.assertEqual(stats["provider_failures"], 1)
        self.assertEqual(stats["truncated"], 1)
        self.assertEqual(stats["stored"], 0)
        self.assertIsNone(db.get_price_sqm("dev", "trunc"))

    def test_max_cost_stops_before_next_document(self):
        for fid in ("one", "two"):
            pdf = self._root / f"{fid}.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            self._add_doc(fid, str(pdf))
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                return_value=self._result()) as reader, \
             mock.patch.object(self.runner, "_spend_since",
                               side_effect=[0.0, 1.0, 1.0]):
            stats = self.runner.run_backfill(
                dev_slug="dev", reader="text", max_cost=0.5)
        self.assertEqual(reader.call_count, 1)
        self.assertTrue(stats["cost_stopped"])
        self.assertEqual(stats["stored"], 1)
        self.assertEqual(stats["read"], 1)

    def test_envelope_and_units_carry_reader_version_in_row_and_history(self):
        image = self._root / "img_checked.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self._add_doc("enc", str(image))
        expected_reader = f"image_checked@{price_sqm.PRICE_READER_VERSION}"
        with mock.patch.object(
                price_sqm, "_extract_price_data_via_vision",
                return_value=self._result(input="image")):
            self.runner.run_backfill(dev_slug="dev", reader="image_checked")
        row = db.get_price_sqm("dev", "enc")
        envelope = json.loads(row["type_ranges_json"])
        self.assertEqual(envelope["reader"], expected_reader)
        self.assertEqual(json.loads(row["units_json"])[0][0], "A")
        history = db.get_price_sqm_history(dev_slug="dev")
        self.assertEqual(len(history), 1)
        hist_envelope = json.loads(history[0]["type_ranges_json"])
        self.assertEqual(hist_envelope["reader"], expected_reader)
        self.assertEqual(json.loads(history[0]["units_json"])[0][0], "A")

    def test_estimate_makes_no_reader_calls_and_counts_calls(self):
        pdf = self._root / "many.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        image = self._root / "one.webp"
        image.write_bytes(b"RIFF....WEBP")
        self._add_doc("pdf1", str(pdf))
        self._add_doc("img1", str(image))
        out = io.StringIO()
        with mock.patch.object(self.runner, "_pdf_page_count",
                               return_value=9), \
             mock.patch.object(self.runner, "read_document",
                               side_effect=AssertionError("reader called")), \
             mock.patch.object(
                 price_sqm, "extract_price_data_image_checked",
                 side_effect=AssertionError("reader called")), \
             mock.patch.object(sys, "argv", [
                 "backfill_price_sqm.py", "--all", "--reader",
                 "image_checked", "--estimate"]), \
             contextlib.redirect_stdout(out):
            self.runner.main()
        output = out.getvalue()
        self.assertIn("Documents to read: 2", output)
        # 9 pages -> ceil(9/4) = 3 calls for the PDF, 1 for the image.
        self.assertIn("Estimated model calls: 4", output)
        self.assertIn("$0.0128", output)


if __name__ == "__main__":
    unittest.main()
