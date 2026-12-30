# -*- coding: utf-8 -*-
"""The history backfill: estimate points gain a computed sibling.

The estimate rows are the record of what was published and are never
rewritten; the backfill only appends a computed point when the source price
list can still be read — its text, or its PDF through the vision fallback.
Dry run is the default.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, extractor, llm_chain, price_history, price_sqm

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

    def _document(self, name, date, text_path, *, dev="d", local_path=None):
        db.upsert_document({
            "dev_slug": dev, "drive_file_id": f"{dev}-{name}", "drive_name": name,
            "doc_type": "price_list", "modified_time": date,
            "md5": f"hash-{dev}-{name}", "extracted_at": date,
            "text_path": str(text_path),
            "local_path": str(local_path) if local_path else None,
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

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            value = 80_000 if Path(price_list_path).name == "a.txt" else 86_000
            return {"price_per_sqm": {"2_bed": value}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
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
        # A point is dated by the sheet it was read from.
        self.assertEqual(computed[0]["sheet_date"], "2026-01-01")
        self.assertEqual(computed[1]["sheet_date"], "2026-02-01")
        # Change is recomputed across the computed series only.
        self.assertIsNone(computed[0]["change_pct"])
        self.assertEqual(computed[1]["change_pct"], 7.5)
        summary = price_history.summary("d")
        self.assertEqual(summary["points"], 2)
        self.assertEqual(summary["change_pct"], 7.5)

    def test_a_point_is_dated_by_its_sheet_not_its_approval(self):
        """kachava-jungla: approvals in 2026, sheets dated January 2025."""
        self._document("Sheet Jan 2", "2025-01-02", self._text("jan2.txt"))
        self._document("Sheet Jan 30", "2025-01-30", self._text("jan30.txt"))
        self._estimate(approved_at="2026-09-15", revision_id=1,
                       sources=("Sheet Jan 2 | 2025-01-02",))
        self._estimate(approved_at="2026-12-01", revision_id=2,
                       sources=("Sheet Jan 30 | 2025-01-30",))

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            value = 80_000 if Path(price_list_path).name == "jan2.txt" else 86_000
            return {"price_per_sqm": {"2_bed": value}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(result["recomputed"], 2)
        computed = self._computed_rows()
        self.assertEqual([row["sheet_date"] for row in computed],
                         ["2025-01-02", "2025-01-30"])
        summary = price_history.summary("d")
        self.assertEqual(summary["first_at"], "2025-01-02")
        self.assertEqual(summary["last_at"], "2025-01-30")
        self.assertEqual(
            [entry["date"] for entry in summary["per_sqm"]["price_2_bed"]],
            ["2025-01-02", "2025-01-30"])

    def test_a_reissued_sheet_with_the_same_figures_is_not_a_new_point(self):
        """polo-5ta: the November sheet equalled September's to the cent."""
        self._document("Sheet Sep", "2025-09-01", self._text("sep.txt"))
        self._document("Sheet Nov", "2025-11-01", self._text("nov.txt"))
        self._estimate(approved_at="2025-09-15", revision_id=1,
                       sources=("Sheet Sep | 2025-09-01",))
        self._estimate(approved_at="2025-11-15", revision_id=2,
                       sources=("Sheet Sep | 2025-09-01",
                                "Sheet Nov | 2025-11-01"))

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            return {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(result["recomputed"], 1)
        self.assertEqual(result["skipped"], {"unchanged": 1})
        # Only the September sheet stands for a point.
        self.assertEqual([row["revision_id"] for row in self._computed_rows()], [1])

    def test_the_same_figures_from_a_different_unit_mix_are_a_new_point(self):
        """Same prices, different counts: the price list says something changed."""
        self._document("Sheet Sep", "2025-09-01", self._text("sep.txt"))
        self._document("Sheet Nov", "2025-11-01", self._text("nov.txt"))
        self._estimate(approved_at="2025-09-15", revision_id=1,
                       sources=("Sheet Sep | 2025-09-01",))
        self._estimate(approved_at="2025-11-15", revision_id=2,
                       sources=("Sheet Nov | 2025-11-01",))

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            count = 3 if Path(price_list_path).name == "sep.txt" else 5
            return {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                    "notes": f"computed from units: 2_bed={count}"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(result["recomputed"], 2)
        computed = self._computed_rows()
        self.assertEqual([json.loads(row["unit_counts"])["price_2_bed"]
                          for row in computed], [3, 5])
        self.assertEqual(computed[1]["change_pct"], 0.0)

    def test_each_point_is_committed_before_the_next_model_call(self):
        """A second connection sees point 1 while point 2 is still being read.

        An uncommitted INSERT would hold the write lock for the whole run and
        stay invisible to everyone else, which is what crash-looped the live
        job worker on 'database is locked'.
        """
        self._document("Sheet A", "2026-01-01", self._text("a.txt"))
        self._document("Sheet B", "2026-02-01", self._text("b.txt"))
        self._estimate(approved_at="2026-01-01", revision_id=1,
                       sources=("Sheet A | 2026-01-01",))
        self._estimate(approved_at="2026-02-01", revision_id=2,
                       sources=("Sheet B | 2026-02-01",))
        db_path = str(config.CATALOG_DB)
        seen: dict[str, list[int]] = {}

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            if Path(price_list_path).name == "b.txt":
                other = sqlite3.connect(db_path)
                try:
                    seen["revision_ids"] = [
                        row[0] for row in other.execute(
                            "SELECT revision_id FROM listing_price_history"
                            " WHERE method='computed' ORDER BY id").fetchall()]
                finally:
                    other.close()
            value = 80_000 if Path(price_list_path).name == "a.txt" else 86_000
            return {"price_per_sqm": {"2_bed": value}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(result["recomputed"], 2)
        # Point 1 was committed on its own before point 2 was read.
        self.assertEqual(seen["revision_ids"], [1])
        self.assertEqual([row["revision_id"] for row in self._computed_rows()],
                         [1, 2])

    def test_an_exception_mid_run_keeps_the_points_already_committed(self):
        self._document("Sheet A", "2026-01-01", self._text("a.txt"))
        self._document("Sheet B", "2026-02-01", self._text("b.txt"))
        self._document("Sheet C", "2026-01-01", self._text("c.txt"), dev="e")
        self._estimate(approved_at="2026-01-01", revision_id=1,
                       sources=("Sheet A | 2026-01-01",))
        self._estimate(approved_at="2026-02-01", revision_id=2,
                       sources=("Sheet B | 2026-02-01",))
        self._estimate(dev="e", approved_at="2026-01-01", revision_id=3,
                       sources=("Sheet C | 2026-01-01",))

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            name = Path(price_list_path).name
            if name == "c.txt":
                raise RuntimeError("model call died")
            value = 80_000 if name == "a.txt" else 86_000
            return {"price_per_sqm": {"2_bed": value}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            with self.assertRaises(RuntimeError):
                self._run(apply=True)

        # The two points of the finished development survived the crash, with
        # their change fields already computed and committed.
        computed = self._computed_rows("d")
        self.assertEqual([row["revision_id"] for row in computed], [1, 2])
        self.assertIsNone(computed[0]["change_pct"])
        self.assertEqual(computed[1]["change_pct"], 7.5)
        self.assertEqual(self._computed_rows("e"), [])

        # A rerun resumes: the committed points are skipped, the rest is done.
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               return_value={
                                   "price_per_sqm": {"2_bed": 86_000},
                                   "currency": "MXN",
                                   "notes": "computed from units: 2_bed=3"}):
            again = self._run(apply=True)
        self.assertEqual(again["skipped"], {"has_computed_sibling": 2})
        self.assertEqual(again["recomputed"], 1)
        self.assertEqual([row["revision_id"] for row in self._computed_rows("d")],
                         [1, 2])
        self.assertEqual([row["revision_id"] for row in self._computed_rows("e")],
                         [3])

    def test_is_idempotent(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        extracted = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "computed from units: 2_bed=3"}
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                return_value=extracted):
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
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                return_value=extracted):
            result = self._run()
        self.assertEqual(result["recomputed"], 1)
        self.assertFalse(result["applied"])
        self.assertEqual(self._computed_rows(), [])
        self.assertEqual(len(self._estimates()), 1)

    def test_missing_text_is_skipped(self):
        self._document("Sheet", "2026-01-01", self.text_dir / "gone.txt")
        self._estimate(revision_id=1)
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback") as extract:
            result = self._run(apply=True)
        extract.assert_not_called()
        self.assertEqual(result["recomputed"], 0)
        self.assertEqual(result["skipped"], {"missing_text": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_pdf_only_source_is_attempted_through_the_fallback(self):
        pdf = Path(self.dir.name) / "sheet.pdf"
        pdf.write_bytes(b"%PDF-1.4 image-only price list")
        self._document("Sheet", "2026-01-01", self.text_dir / "gone.txt",
                       local_path=pdf)
        self._estimate(revision_id=1)
        extracted = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "computed from units (vision): 2_bed=3"}
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               return_value=extracted) as extract:
            result = self._run(apply=True)
        extract.assert_called_once()
        args, kwargs = extract.call_args
        # No text file: an empty path, with the PDF handed to the fallback.
        self.assertEqual(args[2], "")
        self.assertEqual(args[3], [])
        self.assertEqual(kwargs["pdf_path"], str(pdf))
        self.assertEqual(result["recomputed"], 1)
        self.assertEqual(len(self._computed_rows()), 1)

    def test_a_truncated_answer_is_skipped_and_never_computed(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        truncated = {
            "price_per_sqm": {}, "currency": None,
            "notes": "units_truncated: answer truncated at the top output budget",
        }
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               return_value=truncated):
            result = self._run(apply=True)
        self.assertEqual(result["skipped"], {"truncated": 1})
        self.assertEqual(result["recomputed"], 0)
        self.assertEqual(self._computed_rows(), [])

    def test_an_unread_sheet_skips_its_point_and_the_run_continues(self):
        self._document("Sheet A", "2026-01-01", self._text("a.txt"))
        self._document("Sheet B", "2026-02-01", self._text("b.txt"))
        self._estimate(approved_at="2026-01-01", revision_id=1,
                       sources=("Sheet A | 2026-01-01",))
        self._estimate(approved_at="2026-02-01", revision_id=2,
                       sources=("Sheet B | 2026-02-01",))
        seen = []

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            seen.append(Path(price_list_path).name)
            if Path(price_list_path).name == "a.txt":
                raise extractor.ProviderUnavailable("no provider answered")
            return {"price_per_sqm": {"2_bed": 86_000}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract), \
                self.assertLogs(backfill.log, level="WARNING") as logs:
            result = self._run(apply=True)

        # The unread sheet did not end the run: the next point was read.
        self.assertEqual(seen, ["a.txt", "b.txt"])
        self.assertEqual(result["skipped"], {"unread": 1})
        self.assertEqual(result["recomputed"], 1)
        self.assertEqual([row["revision_id"] for row in self._computed_rows()], [2])
        # One line names the development, the file and the reason.
        self.assertEqual(len(logs.output), 1)
        self.assertIn("[d] Sheet A unread", logs.output[0])

    def test_a_chain_failure_is_unread_too(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback",
                side_effect=llm_chain.LLMUnavailable("every provider refused")):
            result = self._run(apply=True)
        self.assertEqual(result["skipped"], {"unread": 1})
        self.assertEqual(result["recomputed"], 0)
        self.assertEqual(self._computed_rows(), [])

    def test_progress_prints_one_line_per_point(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(approved_at="2026-01-01", revision_id=1,
                       sources=("Sheet | 2026-01-01",))
        self._estimate(approved_at="2026-02-01", revision_id=2,
                       sources=("Missing | 2026-02-01",))
        extracted = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "computed from units: 2_bed=3"}
        out = io.StringIO()
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               return_value=extracted), \
                contextlib.redirect_stdout(out):
            result = self._run(progress=True)
        self.assertEqual(result["recomputed"], 1)
        self.assertEqual(out.getvalue().splitlines(), [
            "[1/2] d 2026-01-01 → recomputed",
            "[2/2] d 2026-02-01 → skipped:no_document",
        ])

    def test_main_prints_progress_and_the_summary(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        result = {"examined": 1, "sources_with_text": 1, "recomputed": 1,
                  "skipped": {}, "skipped_total": 0,
                  "developments_with_two_computed": 0, "applied": False}
        out = io.StringIO()
        with mock.patch.object(backfill.config, "ensure_dirs"), \
                mock.patch.object(backfill, "_history_has_method",
                                  return_value=True), \
                mock.patch.object(backfill, "recompute",
                                  return_value=result) as run, \
                contextlib.redirect_stdout(out):
            self.assertEqual(backfill.main([]), 0)
        self.assertTrue(run.call_args.kwargs["progress"])
        self.assertIn("points examined: 1", out.getvalue())

    def test_a_non_computed_result_is_skipped(self):
        self._document("Sheet", "2026-01-01", self._text("a.txt"))
        self._estimate(revision_id=1)
        estimated = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "model reading"}
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                return_value=estimated):
            result = self._run(apply=True)
        self.assertEqual(result["skipped"], {"not_computed": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_a_source_with_no_matching_document_is_skipped(self):
        self._estimate(revision_id=1)
        result = self._run(apply=True)
        self.assertEqual(result["skipped"], {"no_document": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_a_replaced_source_is_not_read(self):
        """The Drive file changed after that approval: its old sheet is gone.

        `documents` keeps only the current version of a file, so the name still
        exists but on a later modified date. Reading it would report today's
        prices as the prices of the approval, so the point is skipped.
        """
        self._document("Sheet", "2026-11-26", self._text("a.txt"))
        self._estimate(revision_id=1, sources=("Sheet | 2026-05-26",))
        with mock.patch.object(
                price_sqm, "_extract_price_sqm_with_fallback") as extract:
            result = self._run(apply=True)
        extract.assert_not_called()
        self.assertEqual(result["skipped"], {"replaced": 1})
        self.assertEqual(self._computed_rows(), [])

    def test_only_the_newest_sheet_of_a_point_is_read(self):
        """A point's sources list every sheet the development had, not one.

        Reading them all merged August, September and November into a figure
        that was none of them; the point was approved from November.
        """
        self._document("Sheet Aug", "2026-08-01", self._text("aug.txt"))
        self._document("Sheet Sep", "2026-09-01", self._text("sep.txt"))
        self._document("Sheet Nov", "2026-11-13", self._text("nov.txt"))
        self._estimate(revision_id=1, sources=("Sheet Aug | 2026-08-01",
                                               "Sheet Nov | 2026-11-13",
                                               "Sheet Sep | 2026-09-01"))
        values = {"aug.txt": 80_000, "sep.txt": 85_000, "nov.txt": 90_000}
        read = []

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            name = Path(price_list_path).name
            read.append(name)
            return {"price_per_sqm": {"2_bed": values[name]}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(read, ["nov.txt"])
        self.assertEqual(result["recomputed"], 1)
        computed = self._computed_rows()
        self.assertEqual(
            json.loads(computed[0]["price_per_sqm"])["price_2_bed"]["value"], 90_000)
        # The point records the one sheet it stands for, not the whole list.
        self.assertEqual(json.loads(computed[0]["source_documents"]),
                         ["Sheet Nov | 2026-11-13"])

    def test_a_tie_on_the_newest_date_does_not_prefer_a_currency(self):
        """Two sheets dated the same day: the choice is stable, not currency-led.

        The old rule read the dollar sheet whenever a tie happened. Swapping
        which file is labelled USD must not change which sheet is read.
        """
        self._document("Sheet MX", "2026-11-13", self._text("mx.txt"))
        self._document("Sheet USD", "2026-11-13", self._text("usd.txt"))
        # Deliberately invert the labels: the sheet named USD is priced in
        # pesos and the one named MX in dollars.
        db.upsert_price_sqm("d", "d-Sheet MX", "USD", {"2_bed": 4_000})
        db.upsert_price_sqm("d", "d-Sheet USD", "MXN", {"2_bed": 80_000})
        self._estimate(revision_id=1, sources=("Sheet MX | 2026-11-13",
                                               "Sheet USD | 2026-11-13"))
        read = []

        def fake_extract(_dev_name, _dev_slug, price_list_path, _extra,
                         pdf_path=None):
            name = Path(price_list_path).name
            read.append(name)
            value = 80_000 if name == "mx.txt" else 4_000
            return {"price_per_sqm": {"2_bed": value}, "currency": "MXN",
                    "notes": "computed from units: 2_bed=3"}

        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               side_effect=fake_extract):
            result = self._run(apply=True)

        self.assertEqual(read, ["usd.txt"])
        self.assertEqual(result["recomputed"], 1)
        self.assertEqual(json.loads(self._computed_rows()[0]["source_documents"]),
                         ["Sheet USD | 2026-11-13"])

    def test_a_re_approval_on_the_same_sheet_is_not_a_new_point(self):
        """One sheet, one point: only the earliest approval of it gets a sibling."""
        self._document("Sheet", "2026-11-13", self._text("a.txt"))
        self._estimate(approved_at="2026-11-18", revision_id=1,
                       sources=("Sheet | 2026-11-13",))
        self._estimate(approved_at="2026-12-01", revision_id=2,
                       sources=("Sheet | 2026-11-13",))
        extracted = {"price_per_sqm": {"2_bed": 80_000}, "currency": "MXN",
                     "notes": "computed from units: 2_bed=3"}
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                               return_value=extracted):
            result = self._run(apply=True)
            again = self._run(apply=True)

        self.assertEqual(result["recomputed"], 1)
        self.assertEqual(result["skipped"], {"same_sheet": 1})
        self.assertEqual([row["revision_id"] for row in self._computed_rows()], [1])
        # The claim survives a rerun, so the later approval stays out too.
        self.assertEqual(again["skipped"], {"has_computed_sibling": 1,
                                            "same_sheet": 1})
        self.assertEqual(len(self._computed_rows()), 1)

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
        with mock.patch.object(price_sqm, "_extract_price_sqm_with_fallback",
                                return_value=deterministic):
            self._run(apply=True)
        computed = self._computed_rows()
        self.assertEqual(len(computed), 1)
        self.assertEqual(json.loads(computed[0]["unit_counts"]), {"price_2_bed": 2})


if __name__ == "__main__":
    unittest.main()
