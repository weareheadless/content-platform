# -*- coding: utf-8 -*-
"""Tests for the price-reader repair (layout text, kept units, dates, recovery).

Isolated fixtures only: temporary SQLite databases and generated PDFs.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mcp_server import config, db, extractor, price_sqm


def _load_script(name: str):
    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_script_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_text_pdf(path: Path, lines: list[str] | int) -> Path:
    """Write a simple text-layer PDF with PyMuPDF."""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    if isinstance(lines, int):
        lines = [f"Row {i}: unit A{i} 80 m2 $2,000,000 MXN DISPONIBLE"
                 for i in range(1, lines + 1)]
    y = 60
    for line in lines:
        page.insert_text((40, y), line, fontsize=10)
        y += 14
        if y > 800:
            page = doc.new_page()
            y = 60
    doc.save(str(path))
    doc.close()
    return path


def _make_temp_db() -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    conn = sqlite3.connect(tmp.name)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    conn.close()
    return Path(tmp.name)


class _WithTempDb(unittest.TestCase):
    def setUp(self):
        self._path = _make_temp_db()
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        db.init_db()

    def tearDown(self):
        self._patcher.stop()
        self._conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self._path) + suffix).unlink(missing_ok=True)


class ExtractTextLayoutTest(unittest.TestCase):
    def test_price_list_uses_layout_text_layer_without_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _make_text_pdf(
                Path(tmp) / "lista.pdf",
                ["LISTA DE PRECIOS", "Unidad  Precio  M2  Estado",
                 "409  $10,649,509  117  DISPONIBLE",
                 "1908 $14,508,368  120  DISPONIBLE"] * 6,
            )
            with mock.patch.object(config, "OCR_ENGINE", "zerox"), \
                 mock.patch.object(config, "TEXT_MIN_CHARS", 100), \
                 mock.patch.object(extractor, "extract_text_zerox") as ocr:
                text, engine = extractor.extract_text(pdf, doc_type="price_list")
        self.assertEqual(engine, "layout")
        self.assertIn("409", text)
        self.assertIn("10,649,509", text)
        ocr.assert_not_called()

    def test_sparse_layer_falls_back_to_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _make_text_pdf(Path(tmp) / "scan.pdf", ["short"])
            with mock.patch.object(config, "OCR_ENGINE", "zerox"), \
                 mock.patch.object(config, "TEXT_MIN_CHARS", 1000), \
                 mock.patch.object(extractor, "extract_text_zerox",
                                   return_value="OCR TEXT " * 200) as ocr:
                text, engine = extractor.extract_text(pdf, doc_type="price_list")
        self.assertEqual(engine, "zerox")
        self.assertTrue(text.startswith("OCR TEXT"))
        ocr.assert_called_once()

    def test_pdftotext_layout_command_is_used_when_binary_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _make_text_pdf(Path(tmp) / "doc.pdf", ["one line"])
            completed = SimpleNamespace(stdout=b"layout text " * 120)
            with mock.patch.object(extractor.shutil, "which",
                                   return_value="/usr/bin/pdftotext"), \
                 mock.patch.object(extractor.subprocess, "run",
                                   return_value=completed) as run, \
                 mock.patch.object(config, "OCR_ENGINE", "none"):
                text, engine = extractor.extract_text(pdf, doc_type="price_list")
        self.assertEqual(engine, "layout")
        self.assertIn("layout text", text)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "/usr/bin/pdftotext")
        self.assertIn("-layout", cmd)
        self.assertEqual(cmd[-1], "-")

    def test_missing_pdftotext_binary_uses_fitz_sorted(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = _make_text_pdf(Path(tmp) / "doc.pdf",
                                 ["layout fallback " * 40])
            with mock.patch.object(extractor.shutil, "which", return_value=None), \
                 mock.patch.object(config, "OCR_ENGINE", "none"):
                text, engine = extractor.extract_text(pdf, doc_type="price_list")
        self.assertEqual(engine, "layout")
        self.assertIn("layout fallback", text)


class TypeRangesFromUnitsTest(unittest.TestCase):
    def test_per_type_min_max_size_and_count_exclude_sold_and_reserved(self):
        units = [
            ["A", "2_bed", 10_000_000, 100, "available"],
            ["B", "2_bed", 14_000_000, 120, "available"],
            ["C", "2_bed", 12_000_000, 110, "available"],
            ["D", "2_bed", 20_000_000, 150, "sold"],
            ["E", "2_bed", 20_000_000, 150, "reserved"],
            ["F", "2_bed", None, 120, "available"],
            {"unit": "G", "type": "2_bed", "price": 9_000_000,
             "area_m2": 90, "status": "available"},
            ["H", "general", 5_000_000, 80, "available"],
        ]
        ranges = price_sqm.type_ranges_from_units(units)
        r = ranges["2_bed"]
        self.assertEqual(r["min_price"], 9_000_000)
        self.assertEqual(r["min_price_unit"], "G")
        self.assertEqual(r["min_price_size_m2"], 90)
        self.assertEqual(r["max_price"], 14_000_000)
        self.assertEqual(r["max_price_unit"], "B")
        self.assertEqual(r["max_price_size_m2"], 120)
        self.assertEqual(r["size_min_m2"], 90)
        self.assertEqual(r["size_max_m2"], 120)
        self.assertEqual(r["units_priced"], 4)
        self.assertNotIn("general", ranges)


class StatusOnlyUnitRowsTest(unittest.TestCase):
    """A unit that prints only a sale status is transcribed, and kept."""

    TEXT = (
        "LISTA DE PRECIOS 2026\n"
        "A-1  2 rec  100 m2  $500,000  DISPONIBLE\n"
        "A-2  2 rec  120 m2  VENDIDO\n"
    )

    def test_both_prompts_ask_for_status_only_rows(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("sale status with no price", prompt)
            self.assertIn("price null", prompt)
            self.assertIn("legend", prompt)

    def _kept(self, units):
        return price_sqm._units_substantiated_by_text(
            price_sqm.normalize_unit_rows(units), self.TEXT)

    def test_a_status_only_row_is_kept_for_its_status(self):
        units = [
            ["A-1", "2_bed", 500_000, 100, "available"],
            ["A-2", "2_bed", None, 120, "Vendido"],
        ]
        kept = self._kept(units)
        self.assertEqual([row["unit"] for row in kept], ["A-1", "A-2"])
        self.assertIsNone(kept[1]["price"])

    def test_a_row_with_an_invented_price_or_area_is_dropped(self):
        units = [
            ["A-1", "2_bed", 500_000, 100, "available"],
            # A price the document does not print.
            ["A-2", "2_bed", 9_999_999, 120, "available"],
            # An area the document does not print for a status-only row.
            ["A-3", "2_bed", None, 95, "sold"],
            # Neither a price nor a status.
            ["A-4", "2_bed", None, 120, None],
        ]
        kept = self._kept(units)
        self.assertEqual([row["unit"] for row in kept], ["A-1"])

    def test_a_status_only_row_does_not_move_the_figures(self):
        result = price_sqm._apply_transcribed_units(
            {"units": [["A-1", "2_bed", 500_000, 100, "available"],
                       ["A-2", "2_bed", None, 120, "sold"]],
             "currency": "USD", "currency_quote": "USD"},
            source_text=self.TEXT, vision=False)
        self.assertEqual(len(result["units"]), 2)
        self.assertEqual(result["type_ranges"]["2_bed"]["units_priced"], 1)
        self.assertEqual(result["type_ranges"]["2_bed"]["min_price"], 500_000)
        self.assertEqual(result["price_per_sqm"], {"2_bed": 5_000.0})


class CurrencyBasisTest(unittest.TestCase):
    TEXT = "LISTA DE PRECIOS\nA1 1 rec 50 m2 $1,000,000 MXN DISPONIBLE\n"

    def _apply(self, quote, text, currency="MXN"):
        result = {
            "units": [["A1", "1_bed", 1_000_000, 50, "available"]],
            "currency": currency,
            "currency_quote": quote,
        }
        return price_sqm._apply_transcribed_units(
            result, source_text=text, vision=text is None)

    def test_quote_found_in_text_is_printed(self):
        result = self._apply("MXN", self.TEXT)
        self.assertEqual(result["currency_basis"], "printed")
        self.assertEqual(result["currency_quote"], "MXN")
        envelope = json.loads(price_sqm.encode_type_ranges(result))
        self.assertEqual(envelope["currency_basis"], "printed")
        self.assertEqual(envelope["currency"], "MXN")

    def test_quote_absent_from_text_is_inferred_and_currency_kept(self):
        result = self._apply("USD", "A1 1 rec 50 m2 $250,000\n", currency="USD")
        self.assertEqual(result["currency_basis"], "inferred")
        self.assertIsNone(result["currency_quote"])
        self.assertEqual(result["currency"], "USD")

    def test_bare_dollar_sign_is_no_quote(self):
        result = self._apply("$", self.TEXT)
        self.assertEqual(result["currency_basis"], "inferred")

    def test_vision_quote_without_text_is_printed(self):
        result = self._apply("US$", None, currency="USD")
        self.assertEqual(result["currency_basis"], "printed")


class EnforcementAndPersistenceTest(_WithTempDb):
    def test_apply_transcribed_units_keeps_units_and_type_ranges(self):
        text = (
            "LISTA DE PRECIOS Vigencia noviembre 2026\n"
            "Torre Luna\n"
            "A 2 rec 100 m2 $10,000,000 MXN DISPONIBLE\n"
            "B 2 rec 120 m2 $14,000,000 MXN DISPONIBLE\n"
        )
        payload = {
            "price_range": "10,000,000 - 14,000,000 MXN",
            "currency": "MXN",
            "units": [
                ["A", "2_bed", 10_000_000, 100, "available"],
                ["B", "2_bed", 14_000_000, 120, "available"],
            ],
            "as_of": "2026-11",
            "as_of_quote": "Vigencia noviembre 2026",
            "scope": "Torre Luna",
            "scope_quote": "Torre Luna",
            "notes": "ok",
        }
        result = price_sqm._apply_transcribed_units(
            payload, source_text=text, vision=False)
        self.assertEqual(len(result["units"]), 2)
        self.assertEqual(result["type_ranges"]["2_bed"]["min_price"], 10_000_000)
        self.assertEqual(result["type_ranges"]["2_bed"]["max_price"], 14_000_000)
        self.assertEqual(result["type_ranges"]["2_bed"]["units_priced"], 2)
        self.assertEqual(result["as_of"], "2026-11")
        self.assertEqual(result["scope"], "Torre Luna")
        self.assertEqual(result["input"], "text")

    def test_as_of_requires_quote_in_text_and_year_in_quote(self):
        text = "Lista de precios  Vigencia   noviembre 2026  Torre Luna"
        result = price_sqm._substantiate_as_of(
            {"as_of": "2026-11", "as_of_quote": "Vigencia noviembre 2026"},
            text)
        self.assertEqual(result["as_of"], "2026-11")
        bad_quote = price_sqm._substantiate_as_of(
            {"as_of": "2026-11", "as_of_quote": "Vigencia diciembre 2026"},
            text)
        self.assertIsNone(bad_quote["as_of"])
        no_year = price_sqm._substantiate_as_of(
            {"as_of": "2026-11", "as_of_quote": "Vigencia noviembre"},
            text)
        self.assertIsNone(no_year["as_of"])
        two_digit = price_sqm._substantiate_as_of(
            {"as_of": "2026-11", "as_of_quote": "14 DIC 26"}, "14 DIC 26")
        self.assertEqual(two_digit["as_of"], "2026-11")

    def test_scope_requires_quote_in_text(self):
        text = "PROYECTO  Torre Luna  lista de precios"
        ok = price_sqm._substantiate_scope({"scope": "Torre Luna",
                                            "scope_quote": "Torre Luna"}, text)
        self.assertEqual(ok["scope"], "Torre Luna")
        bad = price_sqm._substantiate_scope({"scope": "Torre Sol",
                                             "scope_quote": "Torre Sol"}, text)
        self.assertIsNone(bad["scope"])

    def test_store_and_history_persist_envelope_and_units(self):
        units = [["A", "1_bed", 2_000_000, 68, "available"]]
        data = {
            "currency": "MXN",
            "price_per_sqm": {"1_bed": 29411.76},
            "units": units,
            "type_ranges": price_sqm.type_ranges_from_units(units),
            "as_of": "2026-12-12",
            "as_of_quote": "Vigente al 12/12/2026",
            "scope": "Torre Luna",
            "scope_quote": "Torre Luna",
            "input": "text",
            "notes": "computed from units: 1_bed=1",
        }
        price_sqm.store_price_sqm("dev", "fid1", data)
        row = db.get_price_sqm("dev", "fid1")
        envelope = json.loads(row["type_ranges_json"])
        self.assertEqual(envelope["as_of"], "2026-12-12")
        self.assertEqual(envelope["as_of_quote"], "Vigente al 12/12/2026")
        self.assertEqual(envelope["scope"], "Torre Luna")
        self.assertEqual(envelope["scope_quote"], "Torre Luna")
        self.assertEqual(envelope["currency"], "MXN")
        self.assertEqual(envelope["input"], "text")
        self.assertEqual(envelope["types"]["1_bed"]["min_price"], 2_000_000)
        self.assertEqual(json.loads(row["units_json"]), units)

        price_sqm.capture_history(
            "dev", "Dev", "fid1", zone="Tulum", location="Tulum",
            currency="MXN", pps={"1_bed": 29411.76},
            type_ranges_json=price_sqm.encode_type_ranges(data),
            units_json=price_sqm.encode_units(data),
        )
        hist = db.get_price_sqm_history(dev_slug="dev")[0]
        self.assertEqual(json.loads(hist["type_ranges_json"])["scope"], "Torre Luna")
        self.assertEqual(json.loads(hist["units_json"]), units)

    def test_schema_migration_adds_text_columns(self):
        # Drop the new columns from a fresh old-shape database and re-init.
        tmp = _make_temp_db()
        try:
            conn = sqlite3.connect(str(tmp))
            conn.execute("""CREATE TABLE price_sqm (
                dev_slug TEXT NOT NULL, drive_file_id TEXT NOT NULL,
                currency TEXT, studio REAL, price_1_bed REAL,
                price_2_bed REAL, price_3_bed REAL, price_4_bed REAL,
                penthouse REAL, villa REAL, size_m2_min REAL,
                size_m2_max REAL, notes TEXT, source_md5 TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (dev_slug, drive_file_id))""")
            conn.execute("""CREATE TABLE price_sqm_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, dev_slug TEXT NOT NULL,
                dev_name TEXT, drive_file_id TEXT NOT NULL, zone TEXT,
                location TEXT, currency TEXT, studio REAL, price_1_bed REAL,
                price_2_bed REAL, price_3_bed REAL, price_4_bed REAL,
                penthouse REAL, villa REAL, size_m2_min REAL,
                size_m2_max REAL, notes TEXT, source_md5 TEXT,
                captured_at TEXT NOT NULL)""")
            conn.commit()
            with mock.patch.object(db, "get_conn", return_value=conn):
                db.init_db()
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(price_sqm)").fetchall()}
            hist_cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(price_sqm_history)").fetchall()}
            self.assertIn("type_ranges_json", cols)
            self.assertIn("units_json", cols)
            self.assertIn("type_ranges_json", hist_cols)
            self.assertIn("units_json", hist_cols)
            conn.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                Path(str(tmp) + suffix).unlink(missing_ok=True)


class PromptAndCallLogTest(unittest.TestCase):
    def test_prompts_ask_for_printed_date_and_scope(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            for field in ("as_of", "as_of_quote", "scope", "scope_quote"):
                self.assertIn(field, prompt)

    def test_text_reader_logs_purpose_dev_and_ref(self):
        captured = {}

        def fake_chat(*, messages, payload, timeout, **metadata):
            captured.update(metadata)
            provider = mock.Mock(); provider.name = "gateway"; provider.model = "m"
            return ({
                "choices": [{"message": {
                    "content": json.dumps({
                        "price_range": "2,000,000 MXN", "currency": "MXN",
                        "units": [["A", "1_bed", 2_000_000, 68, "available"]],
                        "as_of": None, "as_of_quote": None,
                        "scope": "Torre Luna", "scope_quote": "Torre Luna",
                        "notes": "ok",
                    })}, "finish_reason": "stop"}],
            }, provider)

        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(
                "LISTA DE PRECIOS Torre Luna\n"
                "A 1 rec 68 m2 2,000,000 MXN DISPONIBLE\n"
                "B 1 rec 70 m2 2,200,000 MXN DISPONIBLE\n",
                encoding="utf-8")
            with mock.patch("mcp_server.llm_chain.chat", side_effect=fake_chat), \
                 mock.patch.object(config, "TEXT_API_KEY", "llm.env"):
                result = price_sqm.extract_price_data(
                    "Dev", str(pl), [], dev_slug="woha",
                    drive_file_id="file-123")
        self.assertEqual(captured.get("purpose"), "price_list")
        self.assertEqual(captured.get("dev_slug"), "woha")
        self.assertEqual(captured.get("ref"), "file-123")
        self.assertEqual(result["scope"], "Torre Luna")

    def test_image_reader_logs_purpose_dev_and_ref(self):
        provider = mock.Mock(); provider.name = "gateway"; provider.model = "v"
        response = {
            "choices": [{"message": {
                "content": json.dumps({
                    "price_range": None, "currency": None,
                    "units": [], "notes": "none"})}, "finish_reason": "stop"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "list.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"fake")
            with mock.patch.object(config, "VISION_API_KEY", "k"), \
                 mock.patch("mcp_server.llm_chain.chat",
                            return_value=(response, provider)) as chat:
                result = price_sqm._extract_price_data_from_image(
                    "Dev", image, dev_slug="woha", drive_file_id="file-123")
        kwargs = chat.call_args.kwargs
        self.assertEqual(kwargs.get("purpose"), "price_list")
        self.assertEqual(kwargs.get("dev_slug"), "woha")
        self.assertEqual(kwargs.get("ref"), "file-123")
        self.assertEqual(result["input"], "image")


class ImageFallbackByAnswerTest(unittest.TestCase):
    def test_no_priced_rows_triggers_vision_and_marks_text_then_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("PRICE LIST TULUM " + "x" * 60, encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            text_result = {
                "price_range": "2,000,000 MXN", "currency": "MXN",
                "price_per_sqm": {}, "units": [], "type_ranges": {},
                "input": "text", "notes": "no priced rows",
            }
            with mock.patch.object(price_sqm, "extract_price_data",
                                   return_value=text_result), \
                 mock.patch.object(
                     price_sqm, "_extract_price_data_via_vision",
                     return_value={"price_range": None, "units": [],
                                   "price_per_sqm": {}, "notes": "vision"}) as m:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Dev", "dev", str(txt), [], pdf_path=str(pdf),
                    drive_file_id="fid")
        m.assert_called_once()
        self.assertEqual(result["input"], "text_then_image")

    def test_priced_rows_skip_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("PRICE LIST " + "x" * 60, encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            text_result = {
                "price_range": "2,000,000 MXN", "currency": "MXN",
                "price_per_sqm": {"1_bed": 29411.76},
                "units": [["A", "1_bed", 2_000_000, 68, "available"]],
                "type_ranges": {"1_bed": {"min_price": 2_000_000}},
                "input": "text", "notes": "computed",
            }
            with mock.patch.object(price_sqm, "extract_price_data",
                                   return_value=text_result), \
                 mock.patch.object(
                     price_sqm, "_extract_price_data_via_vision") as m:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Dev", "dev", str(txt), [], pdf_path=str(pdf))
        m.assert_not_called()
        self.assertEqual(result["input"], "text")


class RecoverPriceTextTest(_WithTempDb):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._root = Path(self._tmp.name)
        self._storage = self._root / "storage"
        self._conn.execute(
            """INSERT INTO developments (slug, name, location, created_at, updated_at)
               VALUES ('dev', 'Dev', 'Tulum', '2026-01-01', '2026-01-01')""")
        self._conn.commit()

    def _add_doc(self, fid: str, doc_type: str, local_path: str,
                 text_path=None, text_chars=0):
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, drive_name,
                                      doc_type, local_path, text_path, text_chars,
                                      created_at)
               VALUES ('dev', ?, ?, ?, ?, ?, ?, '2026-01-01')""",
            (fid, f"{fid}.pdf", doc_type, local_path, text_path, text_chars))
        self._conn.commit()

    def test_dry_run_finds_recoverable_and_apply_writes_text_file(self):
        recover = _load_script("recover_price_text")

        long_pdf = _make_text_pdf(self._root / "long.pdf", 30)
        short_pdf = _make_text_pdf(self._root / "short.pdf", ["short"])
        image = self._root / "img.webp"
        image.write_bytes(b"RIFF....WEBP")
        self._add_doc("long-price", "price_list", str(long_pdf))
        self._add_doc("long-avail", "availability_map", str(long_pdf))
        self._add_doc("short-layer", "price_list", str(short_pdf))
        self._add_doc("has-text", "price_list", str(long_pdf),
                      text_path="/x/already.txt", text_chars=900)
        self._add_doc("image", "price_list", str(image))
        self._add_doc("other-type", "brochure", str(long_pdf))

        dry = recover.recover_price_text(
            apply=False, conn=self._conn, storage_dir=self._storage)
        self.assertEqual(sorted(c["drive_file_id"]
                                for c in dry["candidates"]),
                         ["long-avail", "long-price"])
        self.assertFalse(self._storage.exists())
        still = self._conn.execute(
            "SELECT text_path FROM documents WHERE drive_file_id='long-price'"
        ).fetchone()
        self.assertIsNone(still["text_path"])

        applied = recover.recover_price_text(
            apply=True, conn=self._conn, storage_dir=self._storage)
        self.assertEqual(applied["recovered"], 2)
        row = self._conn.execute(
            """SELECT text_path, text_chars, ocr_engine FROM documents
                WHERE drive_file_id='long-price'""").fetchone()
        expected = self._storage / "dev" / config.TEXT_DIR_NAME / "long-price.txt"
        self.assertEqual(row["text_path"], str(expected))
        self.assertTrue(expected.exists())
        self.assertGreaterEqual(row["text_chars"], 300)
        self.assertEqual(row["ocr_engine"], "layout")

        again = recover.recover_price_text(
            apply=False, conn=self._conn, storage_dir=self._storage)
        self.assertEqual(again["candidates"], [])


    def test_an_ocr_copy_that_lost_pages_is_replaced_by_the_text_layer(self):
        recover = _load_script("recover_price_text")
        long_pdf = _make_text_pdf(self._root / "long.pdf", 30)
        layout = recover.extractor.extract_text_layout(long_pdf)
        ink = sum(1 for ch in layout if not ch.isspace())
        lost = self._root / "lost.txt"
        lost.write_text("x" * (ink // 2), encoding="utf-8")
        full = self._root / "full.txt"
        full.write_text("x" * ink, encoding="utf-8")
        self._add_doc("lost-pages", "price_list", str(long_pdf),
                      text_path=str(lost), text_chars=ink // 2)
        self._add_doc("full-copy", "price_list", str(long_pdf),
                      text_path=str(full), text_chars=ink)
        dry = recover.recover_price_text(
            apply=False, conn=self._conn, storage_dir=self._storage)
        self.assertEqual([c["drive_file_id"] for c in dry["candidates"]],
                         ["lost-pages"])


class ImageCheckedModeTest(unittest.TestCase):
    def _fake_chat(self, responses):
        calls = []

        def fake_chat(*, messages, payload, timeout, **metadata):
            calls.append({"messages": messages, "metadata": metadata,
                          "payload": payload})
            content = json.dumps(responses[len(calls) - 1])
            provider = mock.Mock()
            provider.name = "gateway"
            provider.model = "vision-model"
            return ({
                "choices": [{"message": {"content": content},
                             "finish_reason": "stop"}],
            }, provider)

        return fake_chat, calls

    def _patched_vision(self, pdf: Path, responses, pages: list[Path]):
        fake_chat, calls = self._fake_chat(responses)
        render_patch = mock.patch.object(
            price_sqm.extractor, "render_pdf_pages", return_value=pages)
        render = render_patch.start()
        self.addCleanup(render_patch.stop)
        for patcher in (
            mock.patch.object(config, "VISION_API_KEY", "k"),
            mock.patch.object(price_sqm.image_data_url, "data_url_for_path",
                              return_value="data:image/jpeg;base64,AAAA"),
            mock.patch("mcp_server.llm_chain.chat", side_effect=fake_chat),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return render, calls

    def _pdf(self, tmp: str) -> Path:
        pdf = Path(tmp) / "price_list.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        return pdf

    def _pages(self, count: int) -> list[Path]:
        return [Path(f"/tmp/mcp-test-page-{i}.jpg")
                for i in range(1, count + 1)]

    def test_all_pages_batches_nine_pages_into_three_calls_and_merges(self):
        responses = [
            {
                "units": [["A1", "1_bed", 1_000_000, 50, "available"],
                          ["A2", "1_bed", 1_100_000, 55, "available"]],
                "currency": "MXN",
                "as_of": "2026-11",
                "as_of_quote": "Vigencia noviembre 2026",
                "notes": "batch one",
            },
            {
                "units": [["B1", "2_bed", 2_000_000, 100, "available"]],
                "as_of": "2026-10",
                "as_of_quote": "Vigencia octubre 2026",
                "scope": "Torre Luna",
                "scope_quote": "Torre Luna",
                "discounts": [{"description": "5%", "condition": None,
                               "quote": "descuento 5%"}],
                "notes": "batch two",
            },
            {
                "units": [["C1", "3_bed", 3_000_000, 150, "available"]],
                "currency": "USD",
                "notes": "batch three",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._pdf(tmp)
            render, calls = self._patched_vision(
                pdf, responses, self._pages(9))
            result = price_sqm._extract_price_data_via_vision(
                "Dev", str(pdf), dev_slug="dev", drive_file_id="fid",
                all_pages=True)
        self.assertEqual(len(calls), 3)
        self.assertEqual(render.call_args.kwargs.get("max_pages"), 20)
        image_counts = [
            sum(1 for part in call["messages"][0]["content"]
                if part.get("type") == "image_url")
            for call in calls
        ]
        self.assertEqual(image_counts, [4, 4, 1])
        for call in calls:
            self.assertEqual(call["metadata"].get("purpose"), "price_list")
        labels = [unit["unit"] for unit in result["units"]]
        self.assertEqual(labels, ["A1", "A2", "B1", "C1"])
        self.assertEqual(result["as_of"], "2026-11")
        self.assertEqual(result["currency"], "MXN")
        self.assertEqual(result["scope"], "Torre Luna")
        self.assertEqual(len(result["discounts"]), 1)
        self.assertIn("batch one | batch two | batch three", result["notes"])

    def test_merge_dedupes_identical_units_across_batches(self):
        merged = price_sqm._merge_vision_price_batches([
            {"units": [["A1", "1_bed", 1_000_000, 50, "available"]],
             "notes": "one"},
            {"units": [["A1", "1_bed", 1_000_000, 50, "available"],
                       ["A1", "1_bed", 1_000_000, 50, "sold"],
                       ["A2", "1_bed", 1_200_000, 60, "available"]],
             "notes": "two"},
        ])
        self.assertEqual([unit["unit"] for unit in merged["units"]],
                         ["A1", "A2"])
        self.assertEqual(merged["notes"], "one | two")

    def test_image_checked_text_substantiation_drops_unverified_unit(self):
        responses = [{
            "units": [["A1", "1_bed", 1_000_000, 50, "available"],
                      ["A2", "1_bed", 9_999_999, 55, "available"]],
            "currency": "MXN",
            "as_of": "2026-11",
            "as_of_quote": "Vigencia noviembre 2026",
            "scope": "Torre Luna",
            "scope_quote": "Torre Luna",
            "notes": "ok",
        }]
        source_text = (
            "LISTA DE PRECIOS Vigencia noviembre 2026\n"
            "Torre Luna\n"
            "A1 1 rec 50 m2 $1,000,000 MXN DISPONIBLE\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._pdf(tmp)
            render, calls = self._patched_vision(
                pdf, responses, self._pages(2))
            result = price_sqm.extract_price_data_image_checked(
                "Dev", str(pdf), source_text=source_text,
                dev_slug="dev", drive_file_id="fid")
        self.assertEqual(len(calls), 1)
        self.assertEqual(render.call_args.kwargs.get("max_pages"), 20)
        self.assertEqual(result["input"], "image_checked")
        self.assertEqual([unit["unit"] for unit in result["units"]], ["A1"])
        self.assertEqual(result["as_of"], "2026-11")
        self.assertEqual(result["scope"], "Torre Luna")
        self.assertEqual(
            result["type_ranges"]["1_bed"]["min_price"], 1_000_000)

    def test_image_checked_without_text_reports_image_input(self):
        responses = [{
            "units": [["A1", "1_bed", 1_000_000, 50, "available"]],
            "notes": "ok",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._pdf(tmp)
            self._patched_vision(pdf, responses, self._pages(2))
            result = price_sqm.extract_price_data_image_checked(
                "Dev", str(pdf), source_text="",
                dev_slug="dev", drive_file_id="fid")
        self.assertEqual(result["input"], "image")

    def test_image_checked_table_as_picture_keeps_unchecked_image_read(self):
        # The PDF has text, but its price table is an embedded picture: none
        # of the image's figures are in the text, so nothing can be checked.
        responses = [{
            "units": [["Air 02", "2_bed", 4_250_000, 98.5, "available"]],
            "notes": "ok",
        }]
        source_text = "MANIK Amenidades Ubicación Esquema de pagos 30/70\n"
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._pdf(tmp)
            self._patched_vision(pdf, responses, self._pages(2))
            result = price_sqm.extract_price_data_image_checked(
                "Dev", str(pdf), source_text=source_text,
                dev_slug="dev", drive_file_id="fid")
        self.assertEqual(result["input"], "image")
        self.assertEqual([unit["unit"] for unit in result["units"]], ["Air 02"])
        self.assertIn("image read unchecked", result["notes"])

    def test_default_vision_path_renders_three_pages_in_one_call(self):
        responses = [{
            "units": [["A1", "1_bed", 1_000_000, 50, "available"]],
            "notes": "ok",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            pdf = self._pdf(tmp)
            render, calls = self._patched_vision(
                pdf, responses, self._pages(9))
            result = price_sqm._extract_price_data_via_vision(
                "Dev", str(pdf), dev_slug="dev", drive_file_id="fid")
        self.assertEqual(len(calls), 1)
        self.assertEqual(render.call_args.kwargs.get("max_pages"), 3)
        self.assertEqual(result["input"], "image")
        self.assertEqual(len(result["units"]), 1)


class ScoreReaderLogicTest(unittest.TestCase):
    def test_scores_types_scope_as_of_and_reports_input_used(self):
        scorer = _load_script("score_price_reader")

        ref = {
            "dev_slug": "woha", "drive_file_id": "f",
            "input": "text", "printed_date": {"value": "2026-11"},
            "currency": "MXN", "scope": "Torre Luna",
            "types": [{
                "type": "2_bed", "min_price": 10_000_000,
                "max_price": 14_000_000, "min_price_size_m2": 100,
                "max_price_size_m2": 120, "size_min_m2": 100,
                "size_max_m2": 120, "units_priced": 2,
            }],
        }
        result = {
            "input": "text_then_image", "as_of": "2026-11", "currency": "MXN",
            "scope": "Torre Luna",
            "type_ranges": {"2_bed": {
                "min_price": 10_050_000, "max_price": 14_000_000,
                "min_price_size_m2": 100, "max_price_size_m2": 120,
                "size_min_m2": 100, "size_max_m2": 120, "units_priced": 2,
            }},
        }
        score = scorer.score_result(ref, result)
        self.assertTrue(score["types"][0]["min_price_1pct"])
        self.assertTrue(score["types"][0]["max_price_1pct"])
        self.assertFalse(score["types"][0]["min_price_exact"])
        self.assertTrue(score["types"][0]["sizes_match"])
        self.assertTrue(score["types"][0]["units_priced_match"])
        self.assertTrue(score["as_of"]["match"])
        self.assertTrue(score["scope"]["match"])
        self.assertTrue(score["currency"]["match"])
        self.assertEqual(score["input_used"], "text_then_image")
        self.assertEqual(score["missing_types"], [])
        self.assertEqual(score["extra_types"], [])


if __name__ == "__main__":
    unittest.main()


class VisionChainModelTest(unittest.TestCase):
    def test_image_calls_use_vision_model_on_its_provider_only(self):
        from mcp_server import llm_chain
        provs = [SimpleNamespace(name="commandcode", model="a"),
                 SimpleNamespace(name="opencode", model="b")]
        img = [{"role": "user", "content": [
            {"type": "text", "text": "x"},
            {"type": "image_url", "image_url": {"url": "data:"}}]}]
        txt = [{"role": "user", "content": "x"}]
        with mock.patch.object(config, "VISION_CHAIN_MODEL",
                               "custom-opencode-go/qwen3.8-flash"), \
                mock.patch.object(llm_chain, "chain", return_value=provs), \
                mock.patch("dataclasses.replace",
                           side_effect=lambda p, **k: SimpleNamespace(name=p.name, **k)):
            chosen = extractor._vision_providers(img)
            self.assertEqual([(p.name, p.model) for p in chosen],
                             [("opencode", "custom-opencode-go/qwen3.8-flash")])
            self.assertIsNone(extractor._vision_providers(txt))
        with mock.patch.object(config, "VISION_CHAIN_MODEL", None):
            self.assertIsNone(extractor._vision_providers(img))


class AnswerObjectTest(unittest.TestCase):
    def test_list_wrapping_one_answer_is_unwrapped_else_rejected(self):
        a = {"units": []}
        self.assertIs(price_sqm._answer_object(a), a)
        self.assertIs(price_sqm._answer_object([a]), a)
        self.assertIsNone(price_sqm._answer_object([a, {"units": [1]}]))
        self.assertIsNone(price_sqm._answer_object([["A", "1_bed", 1, 2, None]]))


class UsageCostFallbackTest(unittest.TestCase):
    def test_tokens_without_price_are_priced_reported_cost_wins(self):
        from mcp_server import llm_chain
        _, _, cost = llm_chain._usage_fields(
            {"usage": {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}})
        self.assertAlmostEqual(cost, 0.74)
        _, _, cost = llm_chain._usage_fields(
            {"usage": {"prompt_tokens": 10, "completion_tokens": 10, "cost": 0.5}})
        self.assertEqual(cost, 0.5)
        self.assertEqual(llm_chain._usage_fields({"usage": {}})[2], None)
