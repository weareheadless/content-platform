# -*- coding: utf-8 -*-
"""A listing's asking price over time: recorded at approval, in both currencies.

The failure this guards against is a chart that moves when nothing changed — the
old table re-converted every scan, so the exchange rate drew a trend line.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, price_history


def _payload(price_range="3,150,000 - 4,300,000 MXN", *, currency="MXN",
             per_sqm=None, size=(80, 120)):
    return {
        "structured": {"price_range": price_range, "currency": currency,
                       "size_m2_min": size[0], "size_m2_max": size[1]},
        "price_per_sqm": per_sqm if per_sqm is not None else {"values": {"price_2_bed": 78_467.15},
                                                             "currency": currency},
    }


def _sheet(name, date):
    return {"documents": {"primary": [{"type": "price_list", "name": name, "modified": date}]}}


class SheetTest(unittest.TestCase):
    def setUp(self):
        ChangeTest.setUp(self)

    def test_rereading_the_same_sheet_is_not_a_new_point(self):
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        per = lambda v: {"values": {"price_2_bed": v}, "currency": "MXN"}
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            price_history.record("d", {**_payload(per_sqm=per(116_404)), **_sheet("WOHA", "2026-09-03")},
                                 approved_at="2026-10-09")
            # woha's same sheet read again a week later: 4% apart, nothing changed.
            self.assertIsNone(price_history.record(
                "d", {**_payload(per_sqm=per(121_377)), **_sheet("WOHA", "2026-09-03")},
                approved_at="2026-10-16"))
            moved = price_history.record(
                "d", {**_payload(per_sqm=per(114_793)), **_sheet("WOHA", "2026-12-03")},
                approved_at="2026-12-05")
        self.assertIsNotNone(moved)
        summary = price_history.summary("d")
        self.assertEqual(summary["points"], 2)
        self.assertFalse(summary["clear_change"])   # -1.4% is within reading variation


class BandTest(unittest.TestCase):
    def test_magnitude_decides_currency_and_drops_misreads(self):
        f = price_history.per_sqm_currency
        self.assertEqual(f(4_996.7), "USD")
        self.assertEqual(f(94_437.54), "MXN")   # dk-42 published this labelled USD
        self.assertIsNone(f(4.0))               # dk-42's "general" misread
        self.assertIsNone(f(87.0))
        self.assertIsNone(f(1_500_000))         # a total in the per-m² slot


class SnapshotTest(unittest.TestCase):
    def test_both_currencies_and_the_rate(self):
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), \
             mock.patch.object(price_history.currency, "convert", side_effect=lambda a, f, t: a / 20.0):
            snap = price_history.snapshot({"price_range": ""}, _payload())
        self.assertEqual(snap["price_min"], 3_150_000)
        self.assertEqual(snap["price_min_usd"], 157_500)
        self.assertEqual(snap["exchange_rate"], 20.0)
        self.assertEqual(snap["price_per_sqm"]["price_2_bed"]["value"], 78_467.15)
        self.assertEqual(snap["price_per_sqm"]["price_2_bed"]["currency"], "MXN")

    def test_every_published_shape_of_price_per_sqm_is_read(self):
        for per_sqm in ({"values": {"general": 4_000}, "currency": "USD"},
                        {"usd": {"general": 4_000}},
                        {"general": 4_000}):
            with mock.patch.object(price_history.currency, "get_rate", return_value=1.0), \
                 mock.patch.object(price_history.currency, "convert", return_value=100_000.0):
                snap = price_history.snapshot({}, _payload("from 100,000 USD", currency="USD",
                                                           per_sqm=per_sqm))
            self.assertEqual(snap["price_per_sqm"]["general"]["value"], 4_000, per_sqm)

    def test_a_converted_per_sqm_does_not_relabel_the_price(self):
        # dk-42 published 276,366.83 USD with `price_per_sqm.currency: unknown`
        # and a USD per-sqm value; the range itself is USD.
        snap = price_history.snapshot(
            {}, {"structured": {"price_range": "276,366.83 - 325,315.97 USD",
                                "currency": "USD"},
                 "price_per_sqm": {"currency": "unknown",
                                   "values": {"price_2_bed": 4_996.7}}})
        self.assertEqual(snap["currency"], "USD")
        self.assertEqual(snap["price_min_usd"], 276_366.83)


class ChangeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        from mcp_server import config
        self.patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._local.conn = None if hasattr(db, "_local") else None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        # The catalog's own seeding gives a developable row the columns most
        # queries assume (state, currency); use its writer instead of raw SQL.
        db.upsert_development({"slug": "d", "name": "D", "location": "Tulum",
                               "zone": "Region 8", "lifecycle_state": "active"})

    def test_only_a_price_per_sqm_that_moved_is_recorded(self):
        def per(v):
            return {"values": {"price_2_bed": v}, "currency": "MXN"}
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            self.assertIsNotNone(price_history.record("d", _payload(per_sqm=per(80_000)),
                                                      approved_at="2026-01-01"))
            # The range moved (units sold) but price per m² did not: no point.
            self.assertIsNone(price_history.record(
                "d", _payload("3,600,000 - 4,300,000 MXN", per_sqm=per(80_000)),
                approved_at="2026-02-01"))
            moved = price_history.record("d", _payload(per_sqm=per(86_000)),
                                         approved_at="2026-03-01")
        self.assertIsNotNone(moved)
        self.assertEqual(moved["change_pct"], 7.5)
        rows = price_history.history("d")
        self.assertEqual([r["approved_at"] for r in rows], ["2026-01-01", "2026-03-01"])
        summary = price_history.summary("d")
        self.assertEqual(summary["change_pct"], 7.5)
        self.assertEqual(summary["per_sqm"]["price_2_bed"][1]["value"], 86_000)

    def test_a_misread_step_is_marked_and_kept_out_of_the_headline(self):
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            price_history.record("d", _payload(per_sqm={"values": {"price_2_bed": 80_000,
                                                                   "price_3_bed": 70_000}}),
                                 approved_at="2026-01-01")
            moved = price_history.record("d", _payload(per_sqm={"values": {"price_2_bed": 160_000,
                                                                           "price_3_bed": 73_500}}),
                                         approved_at="2026-02-01")
        self.assertEqual(moved["suspect_typologies"], ["price_2_bed"])
        self.assertEqual(moved["change_pct"], 5.0)

    def test_no_trustworthy_price_per_sqm_is_no_point(self):
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), \
             mock.patch.object(price_history.currency, "convert", side_effect=lambda a, f, t: a / 20.0):
            self.assertIsNone(price_history.record(
                "d", {"structured": {"price_range": "3,000,000 MXN"}, "price_per_sqm": {}},
                approved_at="2026-01-01"))
        self.assertEqual(price_history.history("d"), [])

    def test_the_backfill_comes_from_the_revisions(self):
        payload = _payload()
        db.get_conn().execute(
            "INSERT INTO publication_drafts (dev_slug, target, generated_payload_json,"
            " overrides_json, effective_payload_json, validation_json, content_hash, revision,"
            " status, created_at, updated_at) VALUES"
            " ('d','mcp','{}','{}','{}','{}','h',1,'published','2026-01-01','2026-01-01')")
        db.get_conn().execute(
            """INSERT INTO publication_revisions
                 (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
                  status, created_at)
               VALUES ('d','mcp',1,1,'h',?,'succeeded','2026-01-01')""",
            (json.dumps(payload),))
        db.get_conn().execute(
            "INSERT INTO publication_drafts (dev_slug, target, generated_payload_json,"
            " overrides_json, effective_payload_json, validation_json, content_hash, revision,"
            " status, created_at, updated_at) VALUES"
            " ('d','mcp','{}','{}','{}','{}','h2',2,'published','2026-02-01','2026-02-01')")
        db.get_conn().execute(
            """INSERT INTO publication_revisions
                 (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
                  status, created_at)
               VALUES ('d','mcp',2,2,'h2',?,'succeeded','2026-02-01')""",
            (json.dumps(_payload(per_sqm={"values": {"price_2_bed": 84_000}, "currency": "MXN"})),))
        db.get_conn().commit()
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), \
             mock.patch.object(price_history.currency, "convert", side_effect=lambda a, f, t: a / 20.0):
            result = price_history.backfill(apply=True, logger=lambda *_: None)
        self.assertEqual(result["written"], 2)
        self.assertEqual(price_history.summary("d")["points"], 2)


if __name__ == "__main__":
    unittest.main()
