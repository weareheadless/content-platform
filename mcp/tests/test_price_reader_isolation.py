# -*- coding: utf-8 -*-
"""Fixes from the 2026-12-20 hand check (batch 1, 20 documents).

1. One reading per document: sibling documents never enter the price prompt or
   the text a quote/number is verified against.
2. The prompts tell the reader a unit's type is only what the document prints.

No model call, no network, temp files only.
"""
from __future__ import annotations

import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import price_sqm


def _load_script(name: str):
    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_iso_script_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(directory: str, name: str, text: str) -> str:
    path = Path(directory) / name
    path.write_text(text, encoding="utf-8")
    return str(path)


FURNITURE_QUOTE = """# Cotización
Folio : 921   Emitida NOVIEMBRE 20, 2024.
| Cant. | Descripción | P.Unitario | Importe |
| 1.00 | CAMA KING BACALAR MADERA VIN | 17,430.17 | 17,430.17 |
| 2.00 | BURO TIMOR | 2,214.66 | 4,429.32 |
TOTAL 115,896.42 M.N.
"""

SIBLING_CAPTIONS = """Estudio / 48.31m2 / $140,099 USD
2 Rec Suite + Plunge Pool / 122m2 / $330,620 USD
"""


class SiblingIsolationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _read(self, own: str, sibling: str, answer: dict) -> tuple[dict, str]:
        own_path = _write(self._tmp.name, "own.txt", own)
        sib_path = _write(self._tmp.name, "sibling.txt", sibling)
        seen = {}

        def fake_llm(prompt, **_kwargs):
            seen["prompt"] = prompt
            return copy.deepcopy(answer)

        with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
            result = price_sqm.extract_price_data(
                "Dev", own_path, [("brochure", sib_path)])
        return result, seen["prompt"]

    def test_sibling_text_is_not_in_the_prompt(self):
        _result, prompt = self._read(
            FURNITURE_QUOTE, SIBLING_CAPTIONS, {"units": [], "notes": ""})
        self.assertIn("CAMA KING", prompt)
        self.assertNotIn("140,099", prompt)
        self.assertNotIn("Plunge Pool", prompt)

    def test_furniture_quote_stores_no_unit_prices(self):
        # The model, shown the sibling captions, used to answer with unit types
        # whose prices exist only in the sibling. Even if it answers that way,
        # nothing the quote itself does not print survives verification.
        answer = {
            "currency": "USD", "currency_quote": "$140,099 USD",
            "units": [["Estudio", "studio", 140099, 48.31, None],
                      ["2 Rec Suite", "2_bed", 330620, 122, None]],
            "unit_details": [["2 Rec Suite", "2_bed", None, None, None,
                              ["plunge_pool"], None, None, None,
                              "2 Rec Suite + Plunge Pool / 122m2 / $330,620 USD"]],
            "notes": "",
        }
        result, _prompt = self._read(FURNITURE_QUOTE, SIBLING_CAPTIONS, answer)
        self.assertEqual(result["type_ranges"], {})
        self.assertEqual(result["units"], [])
        self.assertEqual(result["price_per_sqm"], {})
        for entry in result.get("type_extras") or []:
            self.assertFalse({"interior_m2", "terrace_m2", "land_m2"} & set(entry))
        # the sibling's currency quote does not verify either
        self.assertEqual(result["currency_basis"], "inferred")

    def test_size_printed_only_in_sibling_is_not_stored(self):
        own = ("| Unidad | Precio |\n| A-1 | $8,387,000.00 |\n"
               "| A-2 | $7,720,000.00 |\nUpdate price list MXN\n")
        sibling = "A-1 130.82 m2\nA-2 119.88 m2\n"
        answer = {"currency": "MXN", "currency_quote": "MXN",
                  "units": [["A-1", "2_bed", 8387000, 130.82, None],
                            ["A-2", "2_bed", 7720000, 119.88, None]],
                  "notes": ""}
        result, _ = self._read(own, sibling, answer)
        rng = result["type_ranges"]["2_bed"]
        self.assertEqual(rng["min_price"], 7720000.0)
        self.assertIsNone(rng["min_price_size_m2"])
        self.assertIsNone(rng["max_price_size_m2"])
        self.assertTrue(all(u["area_m2"] is None for u in result["units"]))

    def test_scope_quote_printed_only_in_sibling_is_dropped(self):
        own = "| Unidad | Precio |\n| E101 | $1,885,275.00 |\nPRECIO PESOS\n"
        answer = {"currency": "MXN", "currency_quote": "PRECIO PESOS",
                  "units": [["E101", "studio", 1885275, 37.5, "available"]],
                  "scope": "FASE 2", "scope_quote": "FASE 2", "notes": ""}
        result, _ = self._read(own, "PROYECTO FASE 2 brochure", answer)
        self.assertIsNone(result["scope"])
        self.assertIsNone(result["scope_quote"])

    def test_unit_extras_numbers_printed_only_in_a_sibling_are_dropped(self):
        own = ("| Depto | Precio |\n| 44 | |\n| 12 | $2,968,892 MXN |\n")
        sibling = "DEPARTAMENTO 44 INTERIOR= 54 m2 EXTERIOR= 15 m2 TOTAL= 69 m2 ALBERCA BODEGA"
        answer = {
            "currency": "MXN", "currency_quote": "MXN",
            "units": [["12", "studio", 2968892, 36, "reserved"]],
            "unit_details": [["44", "2_bed", 54, 15, None,
                              ["private_pool", "storage"], None, None, None,
                              "ALBERCA … BODEGA … DEPARTAMENTO 44 INTERIOR= 54 m2 "
                              "EXTERIOR= 15 m2 TOTAL= 69 m2"]],
            "notes": "",
        }
        result, _ = self._read(own, sibling, answer)
        # 54 and 15 are printed only in the sibling: the numbers drop
        for entry in result.get("type_extras") or []:
            self.assertFalse({"interior_m2", "terrace_m2", "land_m2"} & set(entry))
        for unit in result["units"]:
            self.assertNotIn("interior_m2", unit)
        self.assertIn("dropped", result["notes"])

    def test_callers_pass_no_siblings(self):
        backfill = _load_script("backfill_price_sqm")
        self.assertFalse(hasattr(backfill, "_extra_docs_for_dev"))
        doc = {"dev_slug": "d", "dev_name": "D", "drive_file_id": "f",
               "local_path": None, "text_path": ""}
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback") as fallback:
            backfill.read_document(doc, "text", {"d": [("brochure", "/x")]})
        self.assertEqual(fallback.call_args.args[3], [])


class PromptTypeRuleTest(unittest.TestCase):
    def test_prompts_carry_the_printed_type_rule(self):
        for prompt in (price_sqm.PRICE_DATA_PROMPT,
                       price_sqm._VISION_PRICE_DATA_PROMPT):
            self.assertIn("SMART 60 MINI", prompt)
            self.assertIn("NEVER decide a type from the floor", prompt)
            self.assertIn("bedroom-count column", prompt)
            self.assertIn('is "unknown"', prompt)

    def test_version_bumped(self):
        self.assertGreaterEqual(price_sqm.PRICE_READER_VERSION, "2026-12-23")


if __name__ == "__main__":
    unittest.main()
