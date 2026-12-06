# -*- coding: utf-8 -*-
"""The history backfill: estimate points gain a computed sibling.

The estimate rows are the record of what was published and are never
rewritten; the backfill only appends a computed point when the source price
list's text still exists. Dry run is the default.
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, price_history, price_sqm

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "recompute_price_history.py"


def load_script():
    spec = importlib.util.spec_from_file_location("recompute_price_history", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = load_script()


def _point(value, *, currency="MXN"):
    return {"price_2_bed": {"value": value, "currency": currency,
                            "usd": round(value / 20.0, 2)}}


class BackfillTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._local.conn = None if hasattr(db, "_local") else None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        for slug in ("d", "e"):
            db.upsert_development({"slug": slug, "name": slug.upper(),
                                   "location": "Tulum", "zone": "Region 8",
                                   "lifecycle_state": "active"})
        self.text_dir = Path(self.dir.name) / "text"
        self.text_dir.mkdir()

    def _text(self, name):
        path = self.text_dir / name
        path.write_text("price list " * 10, encoding="utf-8")
        return path

    def _document(self, name, date, text_path, *, dev="d"):
        db.upsert_document({
            "dev_slug": dev, "drive_file_id": f"{dev}-{name}", "drive_name": name,
            "doc_type": "price_list", "modified_time": date,
            "text_path": str(text_path),
        })

    def _estimate(self, *, dev="d", approved_at="2026-01-01", revision_id=1,
                  value=80_000, sources=("Sheet | 2026-01-01",)):
        db.get_conn().execute(
            "INSERT INTO listing_price_history"
            " (dev_slug, approved_at, revision_id, price_range, currency,"
            "  price_min, price_max, price_per_sqm, source_documents, method,"
            "  compared_typologies, suspect_typologies)"
            " VALUES (?,?,?,?,?,?,?,?,?,'estimate',0,'[]')",
            (dev, approved_at, revision_id, "3,000,000 - 4,000,000 MXN", "MXN",
             3_000_000, 4_000_000, json.dumps(_point(value)), json.dumps(list(sources))))
        db.get_conn().commit()

    def _run(self, **kwargs):
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            return backfill.recompute(**kwargs)

    def _computed_rows(self, dev="d"):
        return [dict(row) for row in db.get_conn().execute(
            "SELECT * FROM listing_price_history WHERE dev_slug=? AND method='computed'"
            " ORDER BY approved_at, id", (dev,)).fetchall()]

    def _estimates(self, dev="d"):
        return [dict(row) for row in db.get_conn().execute(
            "SELECT * FROM listing_price_history WHERE dev_slug=? AND method='estimate'"
            " ORDER BY approved_at, id", (dev,)).fetchall()]

    def test_inserts_a_computed_sibling_and_leaves_the_estimate_untouched(self):
        self._document("Sheet A", "2026-01-01", self._text("a.txt"))
        self._document("Sheet B", "2026-02-01", self._text("b.txt"))
        self._estimate(approved_at="2026-01-01", revision_id=1, value=80_000,
                       sources=("Sheet A | 2026-01-01",))
        self._estimate(approved_at="2026-02-01", revision_id=2, value=80_000,
                       sources=("Sheet B | 2026-02-01",))
        before = self._estimates()

        def fake_extract(_dev_name, price_list_path):
            value = 80_000 if Path(price_list_path).name == "a.txt" else 86_000
            return {"price_per_sqm": {"2_bed": value}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "extract_price_data", side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(result["recomputed"], 2)
        self.assertEqual(result["skipped_total"], 0)
        # The estimate rows are byte-for-byte what they were.
        self.assertEqual(self._estimates(), before)
        computed = self._computed_rows()
        self.assertEqual(len(computed), 2)
        self.assertEqual(computed[0]["revision_id"], 1)
        self.assertEqual(computed[1]["revision_id"], 2)
        self.assertEqual(json.loads(computed[0]["unit_counts"]), {"price_2_bed": 3})
        # Change is recomputed across the computed series only.
        self.assertIsNone(computed[0]["change_pct"])
        self.assertEqual(computed[1]["change_pct"], 7.5)
        summary = price_history.summary("d")
        self.assertEqual(summary["points"], 2)
        self.assertEqual(summary["change_pct"], 7.5)

    def test_is_idempotent(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        extracted = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "computed from units: 2_bed=3"}
        with mock.patch.object(price_sqm, "extract_price_data", return_value=extracted):
            self._run(apply=True)
            again = self._run(apply=True)
        self.assertEqual(again["recomputed"], 0)
        self.assertEqual(again["skipped"], {"has_computed_sibling": 1})
        self.assertEqual(len(self._computed_rows()), 1)
        self.assertEqual(len(self._estimates()), 1)

    def test_dry_run_writes_nothing(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        extracted = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "computed from units: 2_bed=3"}
        with mock.patch.object(price_sqm, "extract_price_data", return_value=extracted):
            result = self._run()
        self.assertEqual(result["recomputed"], 1)
        self.assertFalse(result["applied"])
        self.assertEqual(self._computed_rows(), [])
        self.assertEqual(len(self._estimates()), 1)

    def test_missing_text_is_skipped(self):
        self._document("Sheet", "2026-01-01", self.text_dir / "gone.txt")
        self._estimate(revision_id=1)
        with mock.patch.object(price_sqm, "extract_price_data") as extract:
            result = self._run(apply=True)
        extract.assert_not_called()
        self.assertEqual(result["recomputed"], 0)
        self.assertEqual(result["skipped"], {"missing_text": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_a_non_computed_result_is_skipped(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        estimated = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "model reading"}
        with mock.patch.object(price_sqm, "extract_price_data", return_value=estimated):
            result = self._run(apply=True)
        self.assertEqual(result["skipped"], {"not_computed": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_a_source_with_no_matching_document_is_skipped(self):
        self._estimate(revision_id=1)
        result = self._run(apply=True)
        self.assertEqual(result["skipped"], {"no_document": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_dev_and_limit_filters(self):
        self._estimate(dev="d", revision_id=1)
        self._estimate(dev="e", revision_id=2)
        only_d = self._run(dev="d")
        self.assertEqual(only_d["examined"], 1)
        limited = self._run(limit=1)
        self.assertEqual(limited["examined"], 1)

    def test_deterministic_markdown_counts_the_table_rows(self):
        table = self._text("table.txt")
        table.write_text(
            "| Tipologia | M2 Total | Precio lista |\n| --- | --- | --- |\n"
            "| 2 bdr | 80 | 3,000,000 |\n| 2 bdr | 80 | 3,200,000 |\n",
            encoding="utf-8")
        self._document("Table", "2026-01-01", table)
        self._estimate(revision_id=1, sources=("Table | 2026-01-01",))
        deterministic = {
            "price_per_sqm": {"2_bed": 38_750.0}, "currency": "MXN",
            "notes": "deterministic markdown price/sqm",
        }
        with mock.patch.object(price_sqm, "extract_price_data", return_value=deterministic):
            self._run(apply=True)
        computed = self._computed_rows()
        self.assertEqual(len(computed), 1)
        self.assertEqual(json.loads(computed[0]["unit_counts"]), {"price_2_bed": 2})


if __name__ == "__main__":
    unittest.main()
