# -*- coding: utf-8 -*-
"""Tests for the price/sqm current-state + history system.

Covers:
  - price_sqm table stores current state (no collision with `extracted`).
  - capture_price_sqm_history appends timestamped, zone/location-stamped rows.
  - get_price_sqm_history filters by zone/location/unit_type for charts.
  - resolve_currency reuses extract_info's currency and flags magnitude
    inconsistencies (post-check).
  - The scanner's _update_price_sqm historises only on value change.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, price_sqm


def _make_temp_db():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    path = Path(tmp.name)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE developments (
            slug TEXT PRIMARY KEY, name TEXT NOT NULL, location TEXT,
            zone TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug TEXT NOT NULL, drive_file_id TEXT NOT NULL,
            doc_type TEXT NOT NULL, md5 TEXT, text_path TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(dev_slug, drive_file_id)
        );
        CREATE TABLE extracted (
            dev_slug TEXT NOT NULL, drive_file_id TEXT NOT NULL,
            doc_type TEXT NOT NULL, data TEXT NOT NULL, model TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (dev_slug, drive_file_id)
        );
    """)
    conn.commit()
    conn.close()
    return path


class _WithTempDb(unittest.TestCase):
    def setUp(self):
        self._path = _make_temp_db()
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        db.init_db()

    def tearDown(self):
        self._patcher.stop()
        self._conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self._path) + suffix).unlink(missing_ok=True)


class PriceSqmStoreTest(_WithTempDb):
    def test_store_and_get_current_state(self):
        db.upsert_price_sqm(
            "aak", "fid1", "MXN",
            {"studio": 73500, "1_bed": 80000, "2_bed": None},
            notes="prices in MXN", source_md5="abc",
        )
        row = db.get_price_sqm("aak", "fid1")
        self.assertIsNotNone(row)
        self.assertEqual(row["currency"], "MXN")
        self.assertEqual(row["studio"], 73500)
        self.assertEqual(row["price_1_bed"], 80000)
        self.assertIsNone(row["price_2_bed"])
        self.assertEqual(row["source_md5"], "abc")

    def test_upsert_overwrites_current_state(self):
        db.upsert_price_sqm("aak", "fid1", "MXN", {"studio": 100})
        db.upsert_price_sqm("aak", "fid1", "MXN", {"studio": 200})
        row = db.get_price_sqm("aak", "fid1")
        self.assertEqual(row["studio"], 200)
        # Only one current-state row.
        rows = db.get_price_sqm_for_dev("aak")
        self.assertEqual(len(rows), 1)

    def test_no_collision_with_extracted_table(self):
        # The price_sqm table is separate from `extracted`, so a price_list
        # extraction and a price/sqm extraction coexist for the same file.
        db.upsert_price_sqm("aak", "fid1", "MXN", {"studio": 73500})
        # Simulate the main extraction writing to `extracted`.
        self._conn.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at)
               VALUES (?,?,?,?,?,?)""",
            ("aak", "fid1", "price_list",
             '{"price_range": "2,000,000 MXN", "currency": "MXN"}', "test",
             "2026-08-08T00:00:00+00:00"),
        )
        self._conn.commit()
        # Both survive.
        self.assertIsNotNone(db.get_price_sqm("aak", "fid1"))
        ext = self._conn.execute(
            "SELECT * FROM extracted WHERE dev_slug='aak' AND drive_file_id='fid1'"
        ).fetchone()
        self.assertIsNotNone(ext)
        self.assertEqual(ext["doc_type"], "price_list")


class PriceSqmHistoryTest(_WithTempDb):
    def test_capture_appends_timestamped_rows(self):
        db.capture_price_sqm_history(
            "aak", "AAK", "fid1", zone="Tulum", location="Aldea Zama",
            currency="MXN", values={"studio": 73500, "1_bed": 80000},
            captured_at="2026-08-01T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "aak", "AAK", "fid1", zone="Tulum", location="Aldea Zama",
            currency="MXN", values={"studio": 75000, "1_bed": 81000},
            captured_at="2026-08-08T00:00:00+00:00",
        )
        hist = db.get_price_sqm_history(dev_slug="aak", unit_type="studio")
        self.assertEqual(len(hist), 2)
        # Ordered newest first.
        self.assertEqual(hist[0]["value"], 75000)
        self.assertEqual(hist[1]["value"], 73500)
        self.assertEqual(hist[0]["captured_at"], "2026-08-08T00:00:00+00:00")

    def test_history_filter_by_location_and_unit_type(self):
        db.capture_price_sqm_history(
            "aak", "AAK", "fid1", zone="Tulum", location="Aldea Zama",
            currency="MXN", values={"1_bed": 80000},
            captured_at="2026-08-01T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "corasol", "Corasol", "fid2", zone="Playa del Carmen",
            location="Playa del Carmen", currency="MXN", values={"1_bed": 90000},
            captured_at="2026-08-01T00:00:00+00:00",
        )
        # Filter by location substring.
        pdc = db.get_price_sqm_history(location="playa del carmen", unit_type="1_bed")
        self.assertEqual(len(pdc), 1)
        self.assertEqual(pdc[0]["dev_slug"], "corasol")
        self.assertEqual(pdc[0]["value"], 90000)
        # Filter by zone.
        tulum = db.get_price_sqm_history(zone="Tulum", unit_type="1_bed")
        self.assertEqual(len(tulum), 1)
        self.assertEqual(tulum[0]["dev_slug"], "aak")


class ResolveCurrencyTest(_WithTempDb):
    def test_reuses_extract_info_currency(self):
        # Main extraction detected MXN for this file.
        self._conn.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at)
               VALUES (?,?,?,?,?,?)""",
            ("aak", "fid1", "price_list",
             '{"price_range": "2,000,000 MXN", "currency": "MXN"}', "test",
             "2026-08-08T00:00:00+00:00"),
        )
        self._conn.commit()
        # LLM guesses USD, but we reuse MXN.
        cur, warn = price_sqm.resolve_currency(
            "aak", "fid1", "USD", {"studio": 73500},
        )
        self.assertEqual(cur, "MXN")

    def test_flags_implausible_usd(self):
        # No extract_info row -> falls back to LLM guess, but flags magnitude.
        cur, warn = price_sqm.resolve_currency(
            "aak", "fid1", "USD", {"1_bed": 258},
        )
        self.assertEqual(cur, "USD")
        self.assertIsNotNone(warn)
        self.assertIn("implausibly low", warn)

    def test_fallback_to_llm_when_no_extract_info(self):
        cur, warn = price_sqm.resolve_currency(
            "aak", "fid1", "MXN", {"studio": 73500},
        )
        self.assertEqual(cur, "MXN")
        self.assertIsNone(warn)


class ExtractPriceDataTest(_WithTempDb):
    """The simple pipeline: one LLM call answers both questions."""

    def test_single_call_returns_both_price_range_and_sqm(self):
        """One call returns price_range + price/sqm; guard keeps real values."""
        calls = []

        def fake_llm(prompt, max_tokens=4000):
            calls.append(prompt)
            return {
                "price_range": "2,000,000 - 3,000,000 MXN",
                "currency": "MXN",
                "price_per_sqm": {"general": 29411.76},
                "notes": "computed from price/size",
            }

        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(
                "PRICE LIST TULUM availability\n"
                "D1 68 m2 2,000,000 MXN DISPONIBLE\n"
                "D2 90 m2 3,000,000 MXN DISPONIBLE\n"
                "prices in MXN", encoding="utf-8")
            with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
                result = price_sqm.extract_price_data("Test Dev", str(pl), [])

        self.assertEqual(result["price_range"], "2,000,000 - 3,000,000 MXN")
        self.assertEqual(result["price_per_sqm"], {"general": 29411.76})
        self.assertEqual(len(calls), 1)

    def test_rejects_fabricated_sqm_when_doc_has_no_data(self):
        """The guard drops price/sqm the model invented (no price+size in doc)."""

        def fake_llm(prompt, max_tokens=4000):
            return {
                "price_range": None,
                "currency": "MXN",
                "price_per_sqm": {"general": 35000},
                "notes": "estimated from market rates",
            }

        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(
                "payment plan 60% during construction, 30% on delivery, "
                "reservation with deposit, no unit prices listed", encoding="utf-8")
            with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
                result = price_sqm.extract_price_data("Test Dev", str(pl), [])

        self.assertEqual(result["price_per_sqm"], {})
        self.assertIn(price_sqm.NO_PRICE_SIZE_MARKER, result["notes"])

    def test_returns_none_for_unreadable_doc(self):
        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text("short", encoding="utf-8")
            result = price_sqm.extract_price_data("Test Dev", str(pl), [])
        self.assertIsNone(result)


class ExtractPriceRangeFromPricesTest(unittest.TestCase):
    def test_extracts_min_max_from_dollar_prices(self):
        text = "$11,014,764\nfoo\n$44,472,901\n$15,000,000"
        r = price_sqm.extract_price_range_from_prices(text)
        self.assertIsNotNone(r)
        self.assertEqual(r["price_min"], 11014764.0)
        self.assertEqual(r["price_max"], 44472901.0)
        # Currency defaulted to MXN because most Riviera Maya prices are MXN.
        self.assertEqual(r["currency"], "MXN")

    def test_returns_none_when_no_prices(self):
        r = price_sqm.extract_price_range_from_prices("no prices here")
        self.assertIsNone(r)

    def test_ignores_small_numbers(self):
        # Prices below 10k (fees, taxes) are ignored — only unit prices count.
        text = "maintenance $350\nunit $12,345,678"
        r = price_sqm.extract_price_range_from_prices(text)
        self.assertEqual(r["price_min"], 12345678.0)
        self.assertEqual(r["price_max"], 12345678.0)


class CallLlmJsonEscalationTest(unittest.TestCase):
    def test_escalates_budget_on_finish_length(self):
        """_call_llm_json retries 1x->2x->4x on empty content (finish=length)."""
        calls = []

        def fake_stream():
            # Streaming chunks: empty content, finish='length' on the last chunk.
            return [
                mock.Mock(choices=[mock.Mock(delta=mock.Mock(content=""), finish_reason=None)]),
                mock.Mock(choices=[mock.Mock(delta=mock.Mock(content=""), finish_reason="length")]),
            ]

        def fake_create(**kwargs):
            calls.append(kwargs["max_tokens"])
            return fake_stream()

        client = mock.MagicMock()
        client.chat.completions.create.side_effect = fake_create
        with mock.patch("openai.OpenAI", return_value=client), \
             mock.patch.object(config, "TEXT_API_KEY", "test-key"):
            result = price_sqm._call_llm_json("prompt", max_tokens=4000)
        self.assertIsNone(result)
        self.assertEqual(calls, [4000, 8000, 16000])


class VisionPriceDataFallbackTest(unittest.TestCase):
    """Image-only price lists (no usable text) must go to the vision model —
    the LLM reads the PDF pages directly (the main architecture, not an
    afterthought)."""

    def test_no_text_with_pdf_falls_back_to_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("short", encoding="utf-8")  # < 50 chars -> no text result
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(
                price_sqm, "_extract_price_data_via_vision",
                return_value={"price_range": "2,000,000 MXN", "currency": "MXN",
                              "price_per_sqm": {"general": 30000}, "notes": "vision"},
            ) as m:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Test Dev", "dev", str(txt), [], pdf_path=str(pdf))
        self.assertEqual(result["price_range"], "2,000,000 MXN")
        m.assert_called_once()

    def test_no_text_no_pdf_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("short", encoding="utf-8")
            result = price_sqm._extract_price_sqm_with_fallback(
                "Test Dev", "dev", str(txt), [], pdf_path=None)
        self.assertIsNone(result)

    def test_missing_pdf_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("short", encoding="utf-8")
            result = price_sqm._extract_price_sqm_with_fallback(
                "Test Dev", "dev", str(txt), [],
                pdf_path=str(Path(tmp) / "nope.pdf"))
        self.assertIsNone(result)

    def test_usable_text_skips_vision(self):
        """A price list WITH usable text goes through the text path only."""
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("PRICE LIST 68 m2 $2,000,000 MXN with lots of data",
                           encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(
                price_sqm, "extract_price_data",
                return_value={"price_range": "x", "currency": "MXN",
                              "price_per_sqm": {}, "notes": ""}), \
                 mock.patch.object(price_sqm, "_extract_price_data_via_vision") as m:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Test Dev", "dev", str(txt), [], pdf_path=str(pdf))
        self.assertIsNotNone(result)
        m.assert_not_called()

    def test_empty_text_result_with_pdf_falls_back_to_vision(self):
        """A text path that returns NO price data (image-only floormap) must
        still fall through to vision when a PDF exists — the prices are drawn
        as graphics, not text, so the vision model reads the pages directly."""
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("Disponibilidad\nMaster Plan\nFase 1 Entrega otoño 2027",
                           encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(
                price_sqm, "extract_price_data",
                return_value={"price_range": None, "currency": "unknown",
                              "price_per_sqm": {}, "notes": "no prices"}), \
                 mock.patch.object(
                     price_sqm, "_extract_price_data_via_vision",
                     return_value={"price_range": "2,000,000 - 3,000,000 MXN",
                                   "currency": "MXN",
                                   "price_per_sqm": {"general": 30000},
                                   "notes": "vision"}):
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Test Dev", "dev", str(txt), [], pdf_path=str(pdf))
        self.assertEqual(result["price_range"], "2,000,000 - 3,000,000 MXN")
        self.assertEqual(result["price_per_sqm"], {"general": 30000})
        # Vision result is tagged so callers can bound it to one shot.
        self.assertIn(price_sqm.VISION_USED_MARKER, result["notes"])

    def test_empty_text_result_no_pdf_returns_text_result(self):
        """No PDF -> no vision fallback; the (empty) text result is returned."""
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("Disponibilidad\nMaster Plan", encoding="utf-8")
            with mock.patch.object(
                price_sqm, "extract_price_data",
                return_value={"price_range": None, "currency": "unknown",
                              "price_per_sqm": {}, "notes": "no prices"}), \
                 mock.patch.object(price_sqm, "_extract_price_data_via_vision") as m:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Test Dev", "dev", str(txt), [], pdf_path=None)
        self.assertIsNotNone(result)
        self.assertIsNone(result["price_range"])
        m.assert_not_called()


class RejectInventedPriceSqmTest(unittest.TestCase):
    """The anti-hallucination guard: price/sqm requires price AND size in the doc."""

    def test_marker_detection(self):
        self.assertTrue(price_sqm._text_has_price_markers("unit $1,200,000 USD"))
        self.assertTrue(price_sqm._text_has_price_markers("precio en MXN"))
        self.assertFalse(price_sqm._text_has_price_markers("just words here"))
        self.assertTrue(price_sqm._text_has_size_markers("120 m2"))
        self.assertTrue(price_sqm._text_has_size_markers("1,568.73 sq. ft."))
        self.assertFalse(price_sqm._text_has_size_markers("no sizes here"))

    def test_keeps_values_when_text_has_prices_and_sizes(self):
        result = {"price_per_sqm": {"1_bed": 50000}, "currency": "MXN", "notes": ""}
        out = price_sqm._reject_invented_psqm(
            result, "unit 120 m2 price $5,000,000 MXN")
        self.assertEqual(out["price_per_sqm"], {"1_bed": 50000})
        self.assertNotIn(price_sqm.NO_PRICE_SIZE_MARKER, out["notes"])

    def test_rejects_when_no_prices(self):
        # Doc has only payment terms — the model's estimate must be dropped.
        result = {"price_per_sqm": {"general": 35000}, "currency": "MXN", "notes": ""}
        out = price_sqm._reject_invented_psqm(
            result, "payment plan 60% during construction, 30% on delivery")
        self.assertEqual(out["price_per_sqm"], {})
        self.assertIn(price_sqm.NO_PRICE_SIZE_MARKER, out["notes"])

    def test_rejects_when_no_sizes(self):
        # Prices present but NO sizes -> price/sqm is not computable.
        result = {"price_per_sqm": {"villa": 10000}, "currency": "USD", "notes": ""}
        out = price_sqm._reject_invented_psqm(
            result, "villa $1,850,000 USD — prices only, no sizes listed")
        self.assertEqual(out["price_per_sqm"], {})
        self.assertIn(price_sqm.NO_PRICE_SIZE_MARKER, out["notes"])

    def test_rejects_when_text_unreadable(self):
        result = {"price_per_sqm": {"1_bed": 50000}, "currency": "MXN", "notes": ""}
        out = price_sqm._reject_invented_psqm(result, "")
        self.assertEqual(out["price_per_sqm"], {})
        self.assertIn(price_sqm.NO_PRICE_SIZE_MARKER, out["notes"])

    def test_keeps_values_when_sizes_come_from_extra_doc(self):
        # Tier 2 legitimately combines prices (price list) with sizes from a
        # brochure/spec — the guard must not reject a valid cross-doc result.
        result = {"price_per_sqm": {"1_bed": 50000}, "currency": "MXN", "notes": ""}
        out = price_sqm._reject_invented_psqm(
            result,
            "unit A price $5,000,000 MXN — no sizes in price list",
            extra_doc_texts=["TYPOLOGIA: 1 REC 120 m2, 2 REC 150 m2"],
        )
        self.assertEqual(out["price_per_sqm"], {"1_bed": 50000})
        self.assertNotIn(price_sqm.NO_PRICE_SIZE_MARKER, out["notes"])

    def test_rejects_when_no_size_anywhere(self):
        # No sizes in price list NOR extra docs -> must be rejected.
        result = {"price_per_sqm": {"general": 35000}, "currency": "MXN", "notes": ""}
        out = price_sqm._reject_invented_psqm(
            result,
            "RESERVA CON $100,000 MXN, payment plan 60%",
            extra_doc_texts=["payment terms only, no sizes anywhere"],
        )
        self.assertEqual(out["price_per_sqm"], {})
        self.assertIn(price_sqm.NO_PRICE_SIZE_MARKER, out["notes"])


class WeakPriceSqmTest(unittest.TestCase):
    """Weak (vision-estimate) rows must be re-extracted automatically — but only once."""

    def test_vision_estimate_is_weak(self):
        row = {"notes": "Vision model estimate", "studio": 75000}
        self.assertTrue(price_sqm.is_weak_price_sqm(row))

    def test_llm_result_is_not_weak(self):
        row = {"notes": "Prices in MXN, sizes in m2", "studio": 75000}
        self.assertFalse(price_sqm.is_weak_price_sqm(row))

    def test_reextracted_vision_is_not_weak_again(self):
        # Bounded: after one re-extraction that still ends in a vision guess,
        # the REEXTRACTED marker stops any further re-attempts.
        row = {"notes": "Vision model estimate | REEXTRACTED", "studio": 75000}
        self.assertFalse(price_sqm.is_weak_price_sqm(row))

    def test_empty_row_not_weak(self):
        self.assertFalse(price_sqm.is_weak_price_sqm(None))
        self.assertFalse(price_sqm.is_weak_price_sqm({"notes": "", "studio": None}))


if __name__ == "__main__":
    unittest.main()
