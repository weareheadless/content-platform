# -*- coding: utf-8 -*-
"""Tests for the price-reader fixes of 2026-12-19 (hand-check findings).

Model calls are mocked. The AI reads documents; code only verifies. Covers:
currency authority, colour-only status routed to the image path, untyped
priced units, number formats in verification, areas the document does not
print, redefined area columns and PH labels (prompt contract), and the
``input`` tag.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import price_sqm
from test_current_prices import _WithDb
from test_price_reader_repair import _WithTempDb, _load_script


def _text_result(text: str, payload: dict) -> dict:
    """Run extract_price_data on `text` with the model answering `payload`."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "list.txt"
        path.write_text(text, encoding="utf-8")
        with mock.patch.object(price_sqm, "_call_llm_json",
                               return_value=dict(payload)):
            return price_sqm.extract_price_data("Dev", str(path), [])


# ── 1. Currency ─────────────────────────────────────────────────────────────


class CurrencyAuthorityTest(_WithTempDb):
    def _extracted(self, slug, fid, currency):
        self._conn.execute(
            """INSERT INTO documents(dev_slug,drive_file_id,doc_type,md5,created_at)
               VALUES (?,?,'price_list','m','2026-08-08')""", (slug, fid))
        self._conn.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data,
                                      model, created_at, document_hash)
               VALUES (?,?,?,?,?,?,'m')""",
            (slug, fid, "price_list", json.dumps({"currency": currency}),
             "test", "2026-08-08T00:00:00+00:00"))
        self._conn.commit()

    def test_printed_reader_currency_beats_the_old_extraction(self):
        self._extracted("bahia", "f1", "MXN")
        result = {"currency": "USD", "currency_basis": "printed",
                  "currency_quote": "PRECIO/PRICE USD",
                  "price_per_sqm": {"1_bed": 5900}}
        price_sqm.apply_reader_currency(result, "bahia", "f1")
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["currency_basis"], "printed")

    def test_old_extraction_only_fills_in_when_reader_is_inferred(self):
        self._extracted("dev", "f2", "MXN")
        result = {"currency": "USD", "currency_basis": "inferred",
                  "currency_quote": None, "price_per_sqm": {"1_bed": 50000}}
        price_sqm.apply_reader_currency(result, "dev", "f2")
        self.assertEqual(result["currency"], "MXN")
        self.assertEqual(result["currency_basis"], "inferred")

    def test_rows_that_name_the_reader_currency_are_not_relabelled(self):
        # marina-aqua 2026-12-24: every row read as USD, the old extraction of
        # the file said MXN; the rows stay USD.
        self._extracted("dev", "f5", "MXN")
        result = {"currency": "USD", "currency_basis": "inferred",
                  "price_per_sqm": {},
                  "units": [{"unit": "A-101", "price": 618920, "currency": "USD"},
                            {"unit": "A-103", "price": None, "currency": "USD"}]}
        price_sqm.apply_reader_currency(result, "dev", "f5")
        self.assertEqual(result["currency"], "USD")

    def test_rows_in_mixed_currencies_still_take_the_old_extraction(self):
        self._extracted("dev", "f6", "MXN")
        result = {"currency": "USD", "currency_basis": "inferred",
                  "price_per_sqm": {},
                  "units": [{"unit": "A", "price": 618920, "currency": "USD"},
                            {"unit": "B", "price": 9000000, "currency": None}]}
        price_sqm.apply_reader_currency(result, "dev", "f6")
        self.assertEqual(result["currency"], "MXN")

    def test_old_extraction_fills_in_an_unknown_reader_currency(self):
        self._extracted("dev", "f3", "USD")
        result = {"currency": "unknown", "currency_basis": "inferred",
                  "price_per_sqm": {}}
        price_sqm.apply_reader_currency(result, "dev", "f3")
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["currency_basis"], "inferred")

    def test_an_unknown_old_extraction_is_never_stored_as_currency(self):
        self._extracted("dev", "f4", "UNKNOWN")
        result = {"currency": "USD", "currency_basis": "inferred",
                  "price_per_sqm": {"1_bed": 3000}}
        price_sqm.apply_reader_currency(result, "dev", "f4")
        self.assertEqual(result["currency"], "USD")

    def test_a_quote_without_a_named_currency_is_not_printed(self):
        result = price_sqm._apply_transcribed_units(
            {"units": [["A1", "1_bed", 1_000_000, 50, "available"]],
             "currency": "unknown", "currency_quote": "MXN"},
            source_text="A1 1 rec 50 m2 $1,000,000 MXN", vision=False)
        self.assertEqual(result["currency_basis"], "inferred")
        self.assertIsNone(result["currency_quote"])

    def test_store_path_column_and_envelope_agree(self):
        backfill = _load_script("backfill_price_sqm")
        self._extracted("bahia", "f5", "MXN")
        result = {
            "currency": "USD", "currency_basis": "printed",
            "currency_quote": "USD",
            "units": [["A1", "1_bed", 300_000, 50, "available"]],
            "type_ranges": price_sqm.type_ranges_from_units(
                [["A1", "1_bed", 300_000, 50, "available"]]),
            "price_per_sqm": {"1_bed": 6000.0}, "input": "text", "notes": "n",
        }
        backfill._store_result(
            {"name": "Bahia", "zone": None, "location": None},
            {"dev_slug": "bahia", "drive_file_id": "f5", "md5": "m", "doc_type": "price_list"},
            result, "text")
        from mcp_server import db
        row = db.get_price_sqm("bahia", "f5")
        envelope = json.loads(row["type_ranges_json"])
        self.assertEqual(row["currency"], "USD")
        self.assertEqual(envelope["currency"], "USD")
        self.assertEqual(envelope["currency_basis"], "printed")


# ── 2. Colour-only status ───────────────────────────────────────────────────


class ColourOnlyStatusTest(unittest.TestCase):
    TEXT = ("LISTA  " + "x" * 60 + "\n201 2 rec 111.14 m2 USD 289,000\n"
            "101 1 rec 65.42 m2 USD 179,000\n")

    def test_both_prompts_state_the_colour_rule_and_the_flag(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("never guessed", prompt)
            self.assertIn("status_needs_image", prompt)

    def test_flag_is_kept_on_the_result(self):
        result = _text_result(self.TEXT, {
            "currency": "USD", "currency_quote": "USD",
            "units": [["201", "2_bed", 289000, 111.14, None],
                      ["101", "1_bed", 179000, 65.42, None]],
            "status_needs_image": True, "notes": "colour only"})
        self.assertTrue(result["status_needs_image"])

    def _run(self, text_result, vision_result):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "l.txt"
            txt.write_text("PRICE LIST " + "x" * 60, encoding="utf-8")
            pdf = Path(tmp) / "l.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(price_sqm, "extract_price_data",
                                   return_value=text_result), \
                 mock.patch.object(price_sqm, "_extract_price_data_via_vision",
                                   return_value=vision_result) as vision:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Dev", "dev", str(txt), [], pdf_path=str(pdf),
                    drive_file_id="fid")
        return result, vision

    def _text(self, **extra):
        units = [{"unit": "201", "type": "2_bed", "price": 289000,
                  "area_m2": 111.14, "status": None},
                 {"unit": "101", "type": "1_bed", "price": 179000,
                  "area_m2": 65.42, "status": None}]
        data = {"currency": "USD", "currency_basis": "printed",
                "units": units, "type_ranges":
                price_sqm.type_ranges_from_units(units),
                "price_per_sqm": {}, "input": "text",
                "status_needs_image": True, "notes": "colour only"}
        data.update(extra)
        return data

    def test_colour_only_statuses_are_held_without_buying_a_second_read(self):
        vision_result = {"units": [
            {"unit": "201", "type": "2_bed", "price": 289000,
             "area_m2": 111.14, "status": "available"},
            {"unit": "101", "type": "1_bed", "price": 179000,
             "area_m2": 65.42, "status": "sold"}]}
        result, vision = self._run(self._text(), vision_result)
        vision.assert_not_called()
        self.assertEqual(result["input"], "text")
        self.assertTrue(result["status_needs_image"])
        self.assertIsNone(result["units"][1]["status"])
        # The figures stay the text read's verified ones.
        self.assertEqual(result["units"][0]["price"], 289000)

    def test_without_the_flag_no_image_is_read(self):
        result, vision = self._run(self._text(status_needs_image=False), None)
        vision.assert_not_called()
        self.assertEqual(result["input"], "text")

    def test_no_image_answer_keeps_the_text_result_and_the_flag(self):
        result, vision = self._run(self._text(), None)
        vision.assert_not_called()
        self.assertTrue(result["status_needs_image"])
        envelope = json.loads(price_sqm.encode_type_ranges(result))
        self.assertTrue(envelope["status_needs_image"])

    def test_envelope_has_no_flag_when_not_needed(self):
        envelope = json.loads(price_sqm.encode_type_ranges(
            {"units": [], "status_needs_image": False}))
        self.assertNotIn("status_needs_image", envelope)


# ── 3. Untyped priced units ─────────────────────────────────────────────────


class UntypedUnitsTest(unittest.TestCase):
    UNITS = [["1", "unknown", 2_000_000, 80, "available"],
             ["2", None, 2_400_000, None, "available"],
             ["3", "1_bed", 1_500_000, 50, "available"],
             ["4", None, 9_000_000, 90, "sold"]]

    def test_type_ranges_keep_an_unknown_group(self):
        ranges = price_sqm.type_ranges_from_units(self.UNITS)
        self.assertEqual(list(ranges), ["1_bed", "unknown"])
        self.assertEqual(ranges["unknown"]["min_price"], 2_000_000)
        self.assertEqual(ranges["unknown"]["max_price"], 2_400_000)
        self.assertEqual(ranges["unknown"]["units_priced"], 2)
        # The unit with no printed area has no size, but still counts.
        self.assertEqual(ranges["unknown"]["size_min_m2"], 80)
        self.assertIsNone(ranges["unknown"]["max_price_size_m2"])

    def test_unknown_never_produces_a_price_per_m2_column(self):
        values, counts = price_sqm.price_sqm_from_units(self.UNITS)
        self.assertEqual(list(values), ["1_bed"])

    def test_prompts_offer_unknown_and_the_ph_labels(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn('"unknown"', prompt)
            self.assertIn("PH-2", prompt)
            self.assertIn('"penthouse"', prompt)
            self.assertIn("Never supply a", prompt)


class UnknownGroupIsServedTest(_WithDb):
    def test_the_served_price_carries_the_unknown_group(self):
        units = [["1", "unknown", 2_000_000, None, "available"],
                 ["2", None, 2_400_000, None, "available"]]
        types = price_sqm.type_ranges_from_units(units)
        self._row("f1", self._envelope(currency_code="MXN", types=types),
                  units=units)
        served = self._served()
        self.assertEqual(served["price"]["min_price"], 2_000_000)
        self.assertEqual(served["price"]["max_price"], 2_400_000)
        self.assertEqual(served["price"]["types"], ["unknown"])
        group = served["groups"][0]["types"]["unknown"]
        self.assertEqual(group["units_priced"], 2)
        self.assertIsNone(group["price_sqm_min"])


# ── 4. Number formats (verification only) ───────────────────────────────────


class NumberFormatVerificationTest(unittest.TestCase):
    def _appears(self, value, text):
        return price_sqm._number_appears_in_text(
            value, price_sqm._numbers_in_text(text))

    def test_the_same_amount_in_every_thousands_spelling(self):
        for printed in ("$ 2 500 000", "$2.500.000", "$2,500,000",
                        "2 500 000", "2'500'000", "2 500 000.00"):
            self.assertTrue(self._appears(2_500_000, printed), printed)

    def test_comma_followed_by_a_space(self):
        self.assertTrue(self._appears(4_990_000, "Departamento 1 $ 4, 990, 000.00"))

    def test_mixed_separator_thousand_dot(self):
        self.assertTrue(self._appears(4_931_380, "Precio 4,931.380 MXN"))

    def test_decimals_are_still_read(self):
        self.assertTrue(self._appears(9_693_616.54, "$ 9,693,616.54"))
        self.assertTrue(self._appears(46.84, "46,84 m2"))

    def test_an_absent_number_is_not_matched(self):
        self.assertFalse(self._appears(2_600_000, "$ 2 500 000"))

    def test_spaced_price_row_survives_substantiation(self):
        text = "S2 PH 2 rec 35 m2 $ 2 500 000 DISPONIBLE\n"
        units = [{"unit": "S2", "type": "2_bed", "price": 2_500_000,
                  "area_m2": 35, "status": "available"}]
        kept = price_sqm._units_substantiated_by_text(units, text)
        self.assertEqual(len(kept), 1)

    def test_prompts_ask_for_plain_numbers(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("NUMBER FORMATS", prompt)
            self.assertIn("2 500 000", prompt)

    def test_prompts_exclude_commercial_premises(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("Commercial premises", prompt)


# ── 5/6. Areas the document does not print ──────────────────────────────────


class UnprintedAreaTest(unittest.TestCase):
    TEXT = ("LISTA KIKAI 2025 " + "x" * 40 + "\n"
            "S1  $ 1 950 000  DISPONIBLE\n"
            "S2  $ 2 500 000  DISPONIBLE\n"
            "S3  $ 2 500 000  DISPONIBLE\n")

    def test_invented_area_becomes_null_and_the_price_still_counts(self):
        result = _text_result(self.TEXT, {
            "currency": "MXN", "currency_quote": None,
            "units": [["S1", "unknown", 1_950_000, 35, "available"],
                      ["S2", "unknown", 2_500_000, 35, "available"],
                      ["S3", "unknown", 2_500_000, 35, "available"]],
            "notes": ""})
        self.assertTrue(all(u["area_m2"] is None for u in result["units"]))
        group = result["type_ranges"]["unknown"]
        self.assertEqual(group["min_price"], 1_950_000)
        self.assertEqual(group["max_price"], 2_500_000)
        self.assertEqual(group["units_priced"], 3)
        self.assertIsNone(group["size_min_m2"])
        self.assertEqual(result["price_per_sqm"], {})

    def test_a_printed_area_is_kept(self):
        text = "A1  50 m2  $ 1 000 000  " + "x" * 50
        result = _text_result(text, {
            "currency": "MXN", "units": [["A1", "1_bed", 1_000_000, 50, None]]})
        self.assertEqual(result["units"][0]["area_m2"], 50)
        self.assertEqual(result["price_per_sqm"], {"1_bed": 20000.0})

    def test_prompts_forbid_supplying_area_and_cover_redefined_columns(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("Never supply an area", prompt)
            self.assertIn("footnotes", prompt)
            self.assertIn("patios exteriores", prompt)

    def test_priced_rows_without_areas_do_not_trigger_vision(self):
        self.assertTrue(price_sqm._has_priced_unit_rows(
            {"units": [["S1", None, 1_950_000, None, "available"]]}))
        self.assertFalse(price_sqm._has_priced_unit_rows(
            {"units": [["S1", None, None, 40, "sold"]]}))


# ── 7. The input tag ────────────────────────────────────────────────────────


class InputTagTest(unittest.TestCase):
    def test_no_text_at_all_means_the_figures_came_from_the_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "l.txt"
            txt.write_text("short", encoding="utf-8")
            img = Path(tmp) / "l.png"
            img.write_bytes(b"\x89PNG fake")
            with mock.patch.object(
                    price_sqm, "_extract_price_data_via_vision",
                    return_value={"units": [], "notes": "v",
                                  "input": "image"}):
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Dev", "dev", str(txt), [], pdf_path=str(img))
        self.assertEqual(result["input"], "image")

    def test_no_priced_rows_still_records_text_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "l.txt"
            txt.write_text("PRICE LIST " + "x" * 60, encoding="utf-8")
            pdf = Path(tmp) / "l.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(
                    price_sqm, "extract_price_data",
                    return_value={"units": [], "notes": "none",
                                  "input": "text"}), \
                 mock.patch.object(
                     price_sqm, "_extract_price_data_via_vision",
                     return_value={"units": [], "notes": "v"}):
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Dev", "dev", str(txt), [], pdf_path=str(pdf))
        self.assertEqual(result["input"], "text")


# ── 8. Reference set and scoring ────────────────────────────────────────────


class ReferenceSetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.score = _load_script("score_price_reader")
        cls.refs = cls.score.load_references()

    def test_the_reference_set_holds_at_least_36_distinct_documents(self):
        self.assertGreaterEqual(len(self.refs), 36)
        ids = {(r["dev_slug"], r["drive_file_id"]) for r in self.refs}
        self.assertEqual(len(ids), len(self.refs))

    def test_every_reference_is_checked_and_consistent(self):
        hand_checked = 0
        for ref in self.refs:
            self.assertTrue(ref.get("checked_by"), ref["dev_slug"])
            if ref["checked_by"] == "sonnet hand check 2026-12-19":
                hand_checked += 1
                self.assertTrue(ref.get("notes"), ref["dev_slug"])
            for entry in ref["types"]:
                self.assertGreater(entry["units_priced"], 0)
                self.assertLessEqual(entry["min_price"], entry["max_price"])
        self.assertEqual(hand_checked, 20)

    def test_unknown_type_and_null_sizes_score_as_correct(self):
        ref = {"dev_slug": "kikai", "drive_file_id": "x", "currency": "MXN",
               "printed_date": None,
               "types": [{"type": "unknown", "min_price": 1_750_000,
                          "max_price": 2_500_000, "min_price_size_m2": None,
                          "max_price_size_m2": None, "size_min_m2": None,
                          "size_max_m2": None, "units_priced": 14}]}
        units = ([["S2", None, 2_500_000, None, "available"]]
                 + [["S10", None, 1_750_000, None, "available"]]
                 + [[f"U{i}", None, 1_900_000, None, "available"]
                    for i in range(12)])
        result = {"type_ranges": price_sqm.type_ranges_from_units(units),
                  "currency": "MXN", "as_of": None}
        score = self.score.score_result(ref, result)
        item = score["types"][0]
        self.assertTrue(item["present"])
        self.assertTrue(item["sizes_match"])
        self.assertTrue(item["min_price_exact"] and item["max_price_exact"])
        self.assertTrue(item["units_priced_match"])
        self.assertEqual(score["missing_types"], [])
        self.assertEqual(score["extra_types"], [])

    def test_a_supplied_size_where_the_reference_says_null_is_wrong(self):
        ref = {"dev_slug": "kikai", "drive_file_id": "x", "currency": "MXN",
               "types": [{"type": "unknown", "min_price": 1, "max_price": 2,
                          "min_price_size_m2": None, "max_price_size_m2": None,
                          "size_min_m2": None, "size_max_m2": None,
                          "units_priced": 1}]}
        result = {"type_ranges": {"unknown": {
            "min_price": 1, "max_price": 2, "min_price_size_m2": 35,
            "max_price_size_m2": 35, "size_min_m2": 35, "size_max_m2": 35,
            "units_priced": 1}}, "currency": "MXN"}
        self.assertFalse(
            self.score.score_result(ref, result)["types"][0]["sizes_match"])


class CurrencyReportScriptTest(unittest.TestCase):
    def test_the_quote_decides_the_currency_in_the_report(self):
        report = _load_script("report_currency_changes")
        self.assertEqual(report.quote_currency("PRECIO/PRICE USD"), "USD")
        self.assertEqual(report.quote_currency("UPDATE PRICE LIST MXN"), "MXN")
        self.assertEqual(report.quote_currency("Precios en MX - Prices in MX"),
                         None)
        self.assertIsNone(report.quote_currency("MXN / USD"))

    def test_would_change_counts_printed_rows_only(self):
        import sqlite3
        report = _load_script("report_currency_changes")
        conn = sqlite3.connect(":memory:")
        conn.execute("""CREATE TABLE price_sqm (dev_slug, drive_file_id,
                        currency, type_ranges_json)""")
        def env(basis, quote, currency):
            return json.dumps({"reader": "text@x", "currency_basis": basis,
                               "currency_quote": quote, "currency": currency})
        conn.executemany("INSERT INTO price_sqm VALUES (?,?,?,?)", [
            ("a", "1", "MXN", env("printed", "PRICE USD", "MXN")),
            ("b", "2", "USD", env("printed", "USD", "USD")),
            ("c", "3", "MXN", env("inferred", None, "MXN")),
            ("d", "4", "UNKNOWN", env("printed", "USD", "UNKNOWN")),
            ("e", "5", "MXN", env("printed", "MX", "MXN")),
        ])
        result = report.classify_rows(conn)
        self.assertEqual(result["counts"]["would_change"], 2)
        self.assertEqual(result["counts"]["unchanged"], 1)
        self.assertEqual(result["counts"]["unresolved"], 1)
        self.assertEqual(result["counts"]["inferred_unchanged_by_fix"], 1)


class AffectedListScriptTest(unittest.TestCase):
    def test_reasons_are_found_from_stored_rows_and_text(self):
        import sqlite3
        listing = _load_script("list_price_reread_affected")
        with tempfile.TemporaryDirectory() as tmp:
            kikai = Path(tmp) / "k.txt"
            kikai.write_text("S2  Disponible  $ 2 500 000\n", encoding="utf-8")
            angelique = Path(tmp) / "a.txt"
            angelique.write_text(
                "201  PH2F  87.96  111.14  289,000\nAVAILABLE SOLD\n",
                encoding="utf-8")
            clean = Path(tmp) / "c.txt"
            clean.write_text("A1 1 rec 50 m2 $1,000,000 DISPONIBLE\n",
                             encoding="utf-8")
            conn = sqlite3.connect(":memory:")
            conn.execute("""CREATE TABLE price_sqm (dev_slug, drive_file_id,
                            notes, type_ranges_json, units_json)""")
            conn.execute("""CREATE TABLE documents (dev_slug, drive_file_id,
                            text_path)""")
            env = json.dumps({"reader": "text@x", "types": {}})

            def add(slug, fid, path, units, notes=""):
                conn.execute("INSERT INTO price_sqm VALUES (?,?,?,?,?)",
                             (slug, fid, notes, env, json.dumps(units)))
                conn.execute("INSERT INTO documents VALUES (?,?,?)",
                             (slug, fid, str(path)))
            add("kikai", "k1", kikai,
                [["S2", "1_bed", 1_950_000, 35, "available"]])
            add("angelique", "a1", angelique,
                [["201", "2_bed", 289000, 111.14, "sold"]])
            add("clean", "c1", clean,
                [["A1", "1_bed", 1_000_000, 50, "available"]])
            found = listing.affected(conn)
        self.assertEqual(set(found), {"k1", "a1"})
        self.assertIn("number_format", found["k1"]["reasons"])
        self.assertIn("area_column", found["k1"]["reasons"])
        self.assertIn("colour_status", found["a1"]["reasons"])
        self.assertIn("ph_label", found["a1"]["reasons"])


if __name__ == "__main__":
    unittest.main()
