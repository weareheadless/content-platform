# -*- coding: utf-8 -*-
"""Printed extras of the price reader: split areas, private features, HOA,
payment plans, other costs. Verification, no effect on existing figures, storage.

Temp DBs only; no model calls.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mcp_server import price_sqm

TEXT = """Lista de precios Enero 2026 MXN
| Unidad | Tipo | m2 total | Precio | Estatus |
| A-1 | 1 Rec | 80.5 | 4,000,000 | Disponible |
| A-2 | 1 Rec | 70 | 3,500,000 | Disponible |
Unidad A-1: interior 60.5 m2, terraza 20 m2, alberca privada, 2 cajones de estacionamiento
Cuota de mantenimiento A-1: 2,500 MXN mensual
Esquema de pago: 30% enganche, 12 mensualidades, 40% contra entrega, 5% descuento
Gastos de escrituración: 6% del precio; Apartado: $50,000 MXN
"""

ROWS = [["A-1", "1_bed", 4000000, 80.5, "available"],
        ["A-2", "1_bed", 3500000, 70, "available"]]


def _answer(**extra) -> dict:
    base = {
        "price_range": "3,500,000 - 4,000,000 MXN", "currency": "MXN",
        "currency_quote": "MXN", "units": [list(r) for r in ROWS],
        "as_of": "2026-01", "as_of_quote": "Enero 2026", "notes": "",
    }
    base.update(extra)
    return base


GOOD_DETAIL = ["A-1", "1_bed", 60.5, 20, None, ["private_pool", "parking_spaces:2"],
               2500, "MXN", "month",
               "interior 60.5 m2, terraza 20 m2, alberca privada, 2 cajones de estacionamiento"]
HOA_QUOTE = "Cuota de mantenimiento A-1: 2,500 MXN mensual"
PLAN = {"name": "30/40", "stages": [
            {"pct": 30, "when": "signing", "label": "enganche"},
            {"when": "monthly", "count": 12, "label": "mensualidades"},
            {"pct": 40, "when": "deed", "label": "contra entrega"}],
        "discount_pct": 5,
        "quote": "30% enganche, 12 mensualidades, 40% contra entrega, 5% descuento"}
COST = {"kind": "closing", "amount": None, "currency": None, "pct": 6,
        "quote": "Gastos de escrituración: 6% del precio"}


def _run(answer: dict, text: str | None = TEXT) -> dict:
    import copy
    return price_sqm._apply_transcribed_units(
        copy.deepcopy(answer), source_text=text, vision=text is None)


class ExtrasVerification(unittest.TestCase):
    def test_verified_extras_land_on_rows_and_envelope(self):
        # A quote must hold every value, so the HOA lives in its own detail row.
        hoa = ["A-1", None, None, None, None, None, 2500, "MXN", "month", HOA_QUOTE]
        result = _run(_answer(unit_details=[GOOD_DETAIL[:6] + [None, None, None,
                                                                GOOD_DETAIL[9]], hoa],
                              payment_plans=[PLAN], other_costs=[COST]))
        row = result["units"][0]
        self.assertEqual(row["interior_m2"], 60.5)
        self.assertEqual(row["terrace_m2"], 20)
        self.assertEqual(row["private_features"], ["private_pool", "parking_spaces:2"])
        self.assertEqual(row["area_m2"], 80.5)  # printed total, never summed
        self.assertEqual(result["payment_plans"][0]["stages"][0]["pct"], 30)
        self.assertEqual(result["payment_plans"][0]["stages"][1]["count"], 12)
        self.assertEqual(result["payment_plans"][0]["discount_pct"], 5)
        self.assertEqual(result["other_costs"][0]["pct"], 6)
        self.assertNotIn("interior_m2", result["units"][1])
        # the second (HOA) detail targets the same unit: merged into its row
        self.assertEqual(row["hoa_amount"], 2500)
        self.assertEqual(row["hoa_period"], "month")
        self.assertNotIn("type_extras", result)
        env = json.loads(price_sqm.encode_type_ranges(result))
        self.assertEqual(env["payment_plans"][0]["quote"], PLAN["quote"])
        self.assertEqual(env["other_costs"][0]["kind"], "closing")

    def test_unverified_quote_or_number_drops_to_null_and_is_counted(self):
        bad_quote = ["A-1", None, 60.5, None, None, None, None, None, None,
                     "interior 99 m2 invented"]
        bad_number = ["A-2", None, 61, 19, None, None, None, None, None,
                      "interior 60.5 m2, terraza 20 m2"]
        result = _run(_answer(
            unit_details=[bad_quote, bad_number],
            payment_plans=[{**PLAN, "quote": "no such text 30%"}],
            other_costs=[{**COST, "pct": 7}]))
        for unit in result["units"]:
            for key in ("interior_m2", "terrace_m2", "land_m2",
                        "private_features", "hoa_amount"):
                self.assertNotIn(key, unit)
        self.assertNotIn("type_extras", result)
        self.assertNotIn("payment_plans", result)
        self.assertNotIn("other_costs", result)
        self.assertIn("printed extras:", result["notes"])
        self.assertIn("dropped", result["notes"])
        # The model's own answer is kept, unverified, for a free re-check later.
        kept = result["extras_unverified"]
        self.assertEqual(kept["unit_details"], [bad_quote, bad_number])
        self.assertEqual(kept["payment_plans"][0]["quote"], "no such text 30%")
        envelope = json.loads(price_sqm.encode_type_ranges(result))
        self.assertEqual(envelope["extras_unverified"], kept)

    def test_nothing_unverified_when_all_extras_verify(self):
        detail = GOOD_DETAIL[:6] + [None, None, None] + GOOD_DETAIL[9:]
        result = _run(_answer(unit_details=[detail], payment_plans=[PLAN],
                              other_costs=[COST]))
        self.assertNotIn("dropped", result["notes"])
        self.assertNotIn("extras_unverified", result)

    def test_feature_needs_keyword_and_vocabulary(self):
        quote = "interior 60.5 m2, terraza 20 m2"
        row = ["A-1", None, 60.5, None, None,
               ["private_pool", "helipad", "parking_spaces:2"], None, None, None, quote]
        result = _run(_answer(unit_details=[row]))
        self.assertEqual(result["units"][0]["interior_m2"], 60.5)
        self.assertNotIn("private_features", result["units"][0])

    def test_vision_only_keeps_quoted_values_marked_image(self):
        result = _run(_answer(unit_details=[GOOD_DETAIL[:6] + [None, None, None,
                                                               "any printed words"]]),
                      text=None)
        self.assertEqual(result["input"], "image")
        self.assertEqual(result["units"][0]["terrace_m2"], 20)
        no_quote = _run(_answer(unit_details=[["A-1", None, 60.5, None, None,
                                               None, None, None, None, None]]),
                        text=None)
        self.assertNotIn("interior_m2", no_quote["units"][0])

    def test_existing_figures_unchanged(self):
        plain = _run(_answer())
        rich = _run(_answer(unit_details=[GOOD_DETAIL[:6] + [None, None, None,
                                                             GOOD_DETAIL[9]]],
                            payment_plans=[PLAN], other_costs=[COST]))
        for key in ("type_ranges", "price_per_sqm", "as_of", "currency",
                    "currency_basis", "input"):
            self.assertEqual(plain[key], rich[key], key)
        for a, b in zip(plain["units"], rich["units"]):
            for field in price_sqm.UNIT_ROW_FIELDS:
                self.assertEqual(a[field], b[field])
        plain_env = json.loads(price_sqm.encode_type_ranges(plain))
        for key in ("payment_plans", "other_costs", "type_extras"):
            self.assertNotIn(key, plain_env)

    def test_type_level_detail_without_unit(self):
        row = [None, "1_bed", None, None, None, None, 2500, "MXN", "month", HOA_QUOTE]
        result = _run(_answer(unit_details=[row]))
        self.assertEqual(result["type_extras"][0]["type"], "1_bed")
        self.assertEqual(result["type_extras"][0]["hoa_amount"], 2500)

    def test_prompts_carry_the_extras_and_stay_formattable(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT, price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn('"unit_details"', prompt)
            self.assertIn('"payment_plans"', prompt)
            self.assertIn('"other_costs"', prompt)
            self.assertEqual(prompt.count("Return ONLY JSON:"), 1)
        price_sqm.PRICE_DATA_PROMPT.format(dev_name="X", text="t")
        price_sqm._VISION_PRICE_DATA_PROMPT.format(dev_name="X")

    def test_batch_merge_keeps_extras(self):
        merged = price_sqm._merge_vision_price_batches([
            _answer(unit_details=[GOOD_DETAIL], payment_plans=[PLAN]),
            _answer(unit_details=[GOOD_DETAIL], payment_plans=[PLAN, {**PLAN, "name": "b"}]),
        ])
        self.assertEqual(len(merged["unit_details"]), 1)
        self.assertEqual(len(merged["payment_plans"]), 2)

    def test_version_bumped(self):
        self.assertGreater(price_sqm.PRICE_READER_VERSION, "2026-12-18")


class ExtrasStorage(unittest.TestCase):
    def test_old_rows_and_new_rows_roundtrip_in_temp_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.db"
            result = _run(_answer(payment_plans=[PLAN], other_costs=[COST]))
            env_new = price_sqm.encode_type_ranges(result)
            env_old = price_sqm.encode_type_ranges(_run(_answer()))
            units_new = price_sqm.encode_units(result)
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE t (env TEXT, units TEXT)")
            conn.execute("INSERT INTO t VALUES (?, ?)", (env_new, units_new))
            conn.execute("INSERT INTO t VALUES (?, ?)", (env_old, None))
            rows = conn.execute("SELECT env, units FROM t").fetchall()
            conn.close()
            self.assertEqual(json.loads(rows[0][0])["payment_plans"][0]["name"], "30/40")
            self.assertNotIn("payment_plans", json.loads(rows[1][0]))
            self.assertEqual(price_sqm.decode_type_ranges(rows[1][0]),
                             price_sqm.decode_type_ranges(env_old))


def _load_scorer():
    path = Path(__file__).resolve().parent.parent / "scripts" / "score_price_reader.py"
    spec = importlib.util.spec_from_file_location("_scorer_extras", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ScorerExtras(unittest.TestCase):
    def test_extras_scored_only_when_reference_states_them(self):
        scorer = _load_scorer()
        result = _run(_answer(
            unit_details=[GOOD_DETAIL[:6] + [None, None, None, GOOD_DETAIL[9]]],
            payment_plans=[PLAN], other_costs=[COST]))
        ref = {"dev_slug": "x", "currency": "MXN", "types": []}
        self.assertNotIn("extras", scorer.score_result(ref, result))
        ref_extra = {**ref,
                     "units_extra": [{"unit": "a-1", "interior_m2": 60.5,
                                      "private_features": ["parking_spaces:2",
                                                           "private_pool"],
                                      "land_m2": None}],
                     "payment_plans": [{"stages": [{"pct": 30, "when": "signing"},
                                                   {"when": "monthly", "count": 12},
                                                   {"pct": 40, "when": "deed"}],
                                     "discount_pct": 5}],
                     "other_costs": [{"kind": "closing", "pct": 6},
                                     {"kind": "notary", "pct": 1}]}
        extras = scorer.score_result(ref_extra, result)["extras"]
        self.assertEqual((extras["checked"], extras["matched"]), (6, 5))
        self.assertEqual(scorer.score_result(ref, result)["types"],
                         scorer.score_result(ref_extra, result)["types"])


class ScorerTypeLevelAndReferences(unittest.TestCase):
    def test_type_level_reference_entry(self):
        scorer = _load_scorer()
        result = {"units": [], "type_extras": [
            {"type": "3_bed", "interior_m2": 126, "terrace_m2": 31,
             "private_features": ["private_garden"], "quote": "q"}]}
        ref = {"types": [], "units_extra": [
            {"type": "3_bed", "interior_m2": 126, "terrace_m2": 31},
            {"type": "2_bed", "interior_m2": 104}]}
        extras = scorer.score_extras(ref, result)
        self.assertEqual((extras["checked"], extras["matched"]), (3, 2))

    def test_hand_added_reference_extras_are_well_formed(self):
        scorer = _load_scorer()
        seen = 0
        for ref in scorer.load_references():
            if "extras_checked_by" not in ref:
                continue
            seen += 1
            for entry in ref.get("units_extra", []):
                self.assertTrue(entry.get("unit") or entry.get("type"))
                self.assertLessEqual(
                    set(entry) - {"unit", "type"}, set(scorer._EXTRA_UNIT_KEYS))
                for feature in entry.get("private_features") or []:
                    self.assertTrue(
                        feature in price_sqm.PRIVATE_FEATURE_KEYWORDS
                        or feature.startswith("parking_spaces:"), feature)
            for plan in ref.get("payment_plans", []):
                self.assertLessEqual(set(plan), {"name", "stages", "discount_pct"})
                self.assertTrue(plan["stages"])
                for stage in plan["stages"]:
                    self.assertLessEqual(
                        set(stage), {"pct", "when", "count", "label"})
                    self.assertIn(stage["when"], price_sqm.PLAN_WHENS)
            for cost in ref.get("other_costs", []):
                self.assertIn(cost["kind"], price_sqm.COST_KINDS)
        self.assertEqual(seen, 17)


class ExtrasRound2(unittest.TestCase):
    """Header|row quotes, "all" statements, type tables, plans, scorer fallback."""

    KAIROS = """| UNIDAD | REC | M2 INTERIOR | M2 TERRAZA | ALBERCA | JARDÍN | M2 TOTAL | PRECIO/USD |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | 1 | 46.23 | 11.82 | 11.75 | 18.31 | 88.11 | $213,309.54 |
| 3 | 1 | 46.23 | 8.58 | 4.7 | 0 | 59.51 | $178,530.00 |
PRIVATE POOL AND TERRACE
Todas las unidades cuentan con alberca privada
"""
    KROWS = [["1", "1_bed", 213309.54, 88.11, None],
             ["3", "1_bed", 178530.0, 59.51, None]]

    def _read(self, text, **extra):
        answer = {"units": [list(r) for r in self.KROWS], "currency": "USD",
                  "currency_quote": "USD", "notes": ""}
        answer.update(extra)
        import copy
        return price_sqm._apply_transcribed_units(
            copy.deepcopy(answer), source_text=text, vision=False)

    def test_column_header_plus_row_quote_gives_private_features(self):
        row = "1 | 1 | 46.23 | 11.82 | 11.75 | 18.31 | 88.11"
        result = self._read(self.KAIROS, unit_details=[
            ["1", None, None, None, None, ["private_pool", "private_garden"],
             None, None, None, f"ALBERCA … JARDÍN … {row}"]])
        self.assertEqual(result["units"][0]["private_features"],
                         ["private_pool", "private_garden"])
        self.assertNotIn("area_m2_extra", result["units"][0])
        self.assertEqual(result["units"][0]["area_m2"], 88.11)

    def test_header_after_row_or_missing_fragment_is_rejected(self):
        row = "1 | 1 | 46.23 | 11.82 | 11.75 | 18.31 | 88.11"
        table_only = self.KAIROS.split("PRIVATE POOL")[0]
        for quote in (f"{row} | ALBERCA", "ALBERCA | 9 | 9 | 9 | 9"):
            result = self._read(table_only, unit_details=[
                ["1", None, None, None, None, ["private_pool"], None, None,
                 None, quote]])
            self.assertNotIn("private_features", result["units"][0], quote)
            self.assertIn("dropped", result["notes"])

    def test_amenity_line_cannot_stand_for_a_unit(self):
        result = self._read(self.KAIROS, unit_details=[
            ["1", None, None, None, None, ["private_pool"], None, None, None,
             "PRIVATE POOL AND TERRACE"]])
        self.assertNotIn("private_features", result["units"][0])

    def test_all_units_statement_is_stored_once_not_copied(self):
        result = self._read(self.KAIROS, unit_details=[
            [None, "all", None, None, None, ["private_pool"], None, None, None,
             "Todas las unidades cuentan con alberca privada"]])
        self.assertEqual(result["type_extras"], [{
            "private_features": ["private_pool"], "applies_to": "all",
            "quote": "Todas las unidades cuentan con alberca privada"}])
        for unit in result["units"]:
            self.assertNotIn("private_features", unit)
        # not universal, or an area on an "all" row: dropped
        bad = self._read(self.KAIROS, unit_details=[
            [None, "all", 50, None, None, ["private_pool"], None, None, None,
             "PRIVATE POOL AND TERRACE"]])
        self.assertNotIn("type_extras", bad)

    def test_type_level_fragments_across_table_cells(self):
        text = ("# Townhome de 3 Habitaciones\n**PRECIO $ 5,967,000 MXN**\n"
                "| -TOTAL AREA HABITABLE 156 M2 | -REFRIGERADOR |\n"
                "| -INTERIOR 126 M2 | -ESTUFA/HORNO |\n"
                "| -TERRAZAS 31 M2 | -CAMPANA |\n"
                "| -JARDIN PRIVADO aprox 13 M2 | -ROOFTOP PRIVADO |\n")
        answer = {"units": [["Townhome de 3 Habitaciones", "3_bed", 5967000, 156,
                             None]], "currency": "MXN", "currency_quote": "MXN"}
        row = [None, "3_bed", 126, 31, 13, ["private_garden", "private_rooftop"],
               None, None, None,
               "-INTERIOR 126 M2 | -TERRAZAS 31 M2 | -JARDIN PRIVADO aprox 13 M2"
               " | -ROOFTOP PRIVADO"]
        answer["unit_details"] = [row]
        import copy
        result = price_sqm._apply_transcribed_units(
            copy.deepcopy(answer), source_text=text, vision=False)
        extra = result["type_extras"][0]
        self.assertEqual((extra["type"], extra["interior_m2"], extra["terrace_m2"],
                          extra["land_m2"]), ("3_bed", 126, 31, 13))
        self.assertEqual(extra["private_features"],
                         ["private_garden", "private_rooftop"])
        self.assertNotIn("interior_m2", result["units"][0])

    def test_plan_installments_from_header_fragment_and_reservation_cell(self):
        text = ("| | Eng/Down | 12 MSI | Entrega/ Deliver |\n|---|---|---|---|\n"
                "| A | 30% | 60% | 10% |\n"
                "| ESQUEMA | APARTADO | UN SOLO PAGO |\n| :--- | :--- | :--- |\n"
                "| Contado | $100,000 mnx | 100% |\n")
        result = self._read(
            text,
            payment_plans=[{"name": "A", "stages": [
                {"pct": 30, "when": "signing", "label": "Eng/Down"},
                {"pct": 60, "when": "monthly", "count": 12, "label": "12 MSI"},
                {"pct": 10, "when": "delivery", "label": "Entrega"}],
                "quote": "12 MSI | A | 30% | 60% | 10%"},
                           "garbage", {"name": "only a name", "quote": "x"}],
            other_costs=[{"kind": "reservation", "amount": 100000,
                          "currency": "MXN",
                          "quote": "APARTADO | $100,000 mnx"}])
        stages = result["payment_plans"][0]["stages"]
        self.assertEqual([(x["pct"], x["when"], x.get("count")) for x in stages],
                         [(30, "signing", None), (60, "monthly", 12),
                          (10, "delivery", None)])
        self.assertEqual(result["other_costs"][0]["amount"], 100000)
        # a malformed row and a plan with no number are counted, not silent
        self.assertIn("2 value(s) dropped", result["notes"])

    def test_scorer_star_labels_and_all_fallback(self):
        scorer = _load_scorer()
        result = {"units": [{"unit": "102 *", "land_m2": 29.59}, {"unit": "5"}],
                  "type_extras": [{"applies_to": "all",
                                   "private_features": ["private_pool"]}]}
        ref = {"types": [], "units_extra": [
            {"unit": "102", "land_m2": 29.59, "private_features": ["private_pool"]},
            {"unit": "5", "private_features": ["private_pool"]}]}
        extras = scorer.score_extras(ref, result)
        self.assertEqual((extras["checked"], extras["matched"]), (3, 3))

    def test_prompt_carries_new_rules(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn('type "all"', prompt)
            self.assertIn("column header", prompt)
            self.assertIn("12 MSI", prompt)
        self.assertGreaterEqual(price_sqm.PRICE_READER_VERSION, "2026-12-21")


class ExtrasRound3(unittest.TestCase):
    KIKAI = Path("/MCP/storage/kikai/text/1ojpAbZ7YELc5EaTBGkkRmZcuaiXzWSOt.txt")

    def test_stages_kept_as_printed_sum_noted_and_unverified_dropped(self):
        text = "Esquema: Enganche 30% Saldo 40% Finiquito 20% 12 MSI"
        answer = {"units": [], "currency": "MXN", "currency_quote": "MXN",
                  "payment_plans": [{"name": "X", "stages": [
                      {"pct": 30, "when": "signing", "label": "Enganche"},
                      {"pct": 40, "when": "bogus", "label": "Saldo"},
                      {"pct": 99, "when": "delivery", "label": "Finiquito"},
                      {"pct": 20, "when": "delivery", "label": "Invented"}],
                      "quote": "Enganche 30% Saldo 40% Finiquito 20%"}]}
        result = price_sqm._apply_transcribed_units(
            answer, source_text=text, vision=False)
        stages = result["payment_plans"][0]["stages"]
        self.assertEqual([(s["pct"], s["when"]) for s in stages],
                         [(30, "signing"), (40, "other"), (20, "delivery")])
        self.assertNotIn("label", stages[2])
        self.assertIn("stages not summing to 100", result["notes"])
        self.assertIn("X=90", result["notes"])
        self.assertIn("dropped", result["notes"])  # 99 not in quote, label Invented

    def test_legacy_shape_converted_and_old_envelope_decodable(self):
        text = "30% enganche 70% entrega"
        old = {"name": "o", "down_payment_pct": 30, "balance_on_delivery_pct": 70,
               "quote": "30% enganche 70% entrega"}
        result = price_sqm._apply_transcribed_units(
            {"units": [], "currency": "MXN", "currency_quote": "MXN",
             "payment_plans": [old]}, source_text=text, vision=False)
        self.assertEqual([(s["pct"], s["when"]) for s in
                          result["payment_plans"][0]["stages"]],
                         [(30, "signing"), (70, "delivery")])
        env = json.loads(price_sqm.encode_type_ranges({
            "units": [], "payment_plans": [old]}))
        self.assertEqual([s["when"] for s in price_sqm.plan_stages(
            env["payment_plans"][0])], ["signing", "delivery"])

    def test_scorer_compares_stages_pct_when_count_and_discount(self):
        scorer = _load_scorer()
        plan = {"stages": [{"pct": 30, "when": "signing", "label": "x"},
                           {"pct": 60, "when": "monthly", "count": 12},
                           {"pct": 10, "when": "delivery"}], "discount_pct": 3}
        result = {"payment_plans": [plan]}
        def score(expected):
            return scorer.score_extras(
                {"payment_plans": [expected]}, result)["matched"]
        self.assertEqual(score({"stages": [
            {"pct": 30, "when": "signing"}, {"pct": 60, "when": "monthly",
                                             "count": 12},
            {"pct": 10, "when": "delivery"}], "discount_pct": 3}), 1)
        self.assertEqual(score({"stages": [
            {"pct": 30, "when": "signing"}, {"pct": 60, "when": "monthly"},
            {"pct": 10, "when": "deed"}]}), 0)           # when differs
        self.assertEqual(score({"stages": [
            {"pct": 30, "when": "signing"}, {"pct": 60, "when": "monthly",
                                             "count": 6},
            {"pct": 10, "when": "delivery"}]}), 0)       # count differs
        self.assertEqual(score({"stages": [
            {"pct": 30, "when": "signing"}, {"pct": 60, "when": "monthly"},
            {"pct": 10, "when": "delivery"}], "discount_pct": 5}), 0)
        # a printed 0% stage is no payment; old-shape results still comparable
        old = {"payment_plans": [{"down_payment_pct": 90, "balance_on_delivery_pct": 10}]}
        self.assertEqual(scorer.score_extras({"payment_plans": [{"stages": [
            {"pct": 90, "when": "signing"}, {"pct": 0, "when": "monthly"},
            {"pct": 10, "when": "delivery"}]}]}, old)["matched"], 1)

    @unittest.skipUnless(KIKAI.exists(), "kikai text not on this machine")
    def test_kikai_extras_survive_a_list_with_no_area_rows(self):
        from unittest import mock
        answer = {"price_range": "1,750,000 - 2,500,000 MXN", "currency": "MXN",
                  "currency_quote": "mxn",
                  "units": [["S2", "unknown", 2500000, None, "available"]],
                  "payment_plans": [{"name": "Esquema de pagos", "stages": [
                      {"pct": 30, "when": "signing", "label": "Enganche"},
                      {"pct": 40, "when": "construction", "label": "Saldo"},
                      {"pct": 30, "when": "delivery", "label": "Finiquito"}],
                      "quote": "Enganche 30% Saldo 40% Durante construcción "
                               "Finiquito 30% Hasta entrega y firma"}],
                  "other_costs": [{"kind": "reservation", "amount": 100000,
                                   "currency": "MXN",
                                   "quote": "Apartado $100,000 mxn"}],
                  "notes": ""}
        with mock.patch.object(price_sqm, "_call_llm_json", return_value=answer):
            result = price_sqm.extract_price_data("Kikai", str(self.KIKAI), [])
        self.assertIn("no unit rows", result["notes"])
        self.assertEqual(len(result["payment_plans"][0]["stages"]), 3)
        self.assertEqual(result["other_costs"][0]["amount"], 100000)

    def test_prompt_maps_header_words_and_describes_stages(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("Piscina/Pool/Alberca = private_pool", prompt)
            self.assertIn("Plunge/Chapoteadero =", prompt)
            self.assertIn('"stages"', prompt)
            self.assertIn("Never compute a missing", prompt)
            prompt.format(dev_name="X", text="t")
        self.assertGreaterEqual(price_sqm.PRICE_READER_VERSION, "2026-12-22")


if __name__ == "__main__":
    unittest.main()
