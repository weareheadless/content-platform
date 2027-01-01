# -*- coding: utf-8 -*-
"""A listing's asking price over time: recorded at approval, in both currencies.

The failure this guards against is a chart that moves when nothing changed — the
old table re-converted every scan, so the exchange rate drew a trend line.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db, price_history


def _payload(price_range="3,150,000 - 4,300,000 MXN", *, currency="MXN",
             per_sqm=None, size=(80, 120), sheet=None):
    return {
        **(_sheet("Sheet", sheet) if sheet else {}),
        "structured": {"price_range": price_range, "currency": currency,
                       "size_m2_min": size[0], "size_m2_max": size[1]},
        "price_per_sqm": per_sqm if per_sqm is not None else {"values": {"price_2_bed": 78_467.15},
                                                             "currency": currency},
    }


def _sheet(name, date, *, slug="d", fid=None):
    db.upsert_document({
        "dev_slug": slug, "drive_file_id": fid or f"{name}-{date}",
        "drive_name": name, "doc_type": "price_list", "md5": f"hash-{name}-{date}",
        "modified_time": date, "extracted_at": date, "mime_type": "application/pdf",
    })
    return {"documents": {"primary": [{"type": "price_list", "name": name, "modified": date}]}}


def _seed_computed(dev_slug, values, *, drive_file_id="f1", currency="MXN"):
    """Store the price_sqm row a payload's figures are attributed to.

    `values` is keyed by canonical unit type ("2_bed"), the way the extractor
    emits it; the note is the marker `extract_price_data` writes.
    """
    detail = ", ".join(f"{key}=3" for key in values)
    db.upsert_price_sqm(dev_slug, drive_file_id, currency, values,
                        notes=f"computed from units: {detail}")


class SheetTest(unittest.TestCase):
    def setUp(self):
        ChangeTest.setUp(self)

    def test_rereading_the_same_sheet_is_not_a_new_point(self):
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        per = lambda v: {"values": {"price_2_bed": v}, "currency": "MXN"}
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            _seed_computed("d", {"2_bed": 116_404})
            price_history.record("d", {**_payload(per_sqm=per(116_404)), **_sheet("WOHA", "2026-09-03")},
                                 approved_at="2026-10-09")
            # woha's same sheet read again a week later: 4% apart, nothing changed.
            _seed_computed("d", {"2_bed": 121_377})
            self.assertIsNone(price_history.record(
                "d", {**_payload(per_sqm=per(121_377)), **_sheet("WOHA", "2026-09-03")},
                approved_at="2026-10-16"))
            _seed_computed("d", {"2_bed": 114_793})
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
            _seed_computed("d", {"2_bed": 80_000})
            self.assertIsNotNone(price_history.record("d", _payload(per_sqm=per(80_000), sheet="2026-01-01"),
                                                      approved_at="2026-01-01"))
            # The range moved (units sold) but price per m² did not: no point.
            self.assertIsNone(price_history.record(
                "d", _payload("3,600,000 - 4,300,000 MXN", per_sqm=per(80_000), sheet="2026-02-01"),
                approved_at="2026-02-01"))
            _seed_computed("d", {"2_bed": 86_000})
            moved = price_history.record("d", _payload(per_sqm=per(86_000), sheet="2026-03-01"),
                                         approved_at="2026-03-01")
        self.assertIsNotNone(moved)
        self.assertEqual(moved["change_pct"], 7.5)
        rows = price_history.history("d")
        self.assertEqual([r["approved_at"] for r in rows], ["2026-01-01", "2026-03-01"])
        summary = price_history.summary("d")
        self.assertEqual(summary["change_pct"], 7.5)
        self.assertEqual(summary["per_sqm"]["price_2_bed"][1]["value"], 86_000)

    def test_a_misread_step_is_marked_and_kept_out_of_the_headline(self):
        """A >40% step is flagged and kept out of the headline (owner decision
        2026-12-06): one misread or reclassified typology must not read as a
        market move. The point still lists it in `suspect_typologies`."""
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            _seed_computed("d", {"2_bed": 80_000, "3_bed": 70_000})
            price_history.record("d", _payload(sheet="2026-01-01", per_sqm={"values": {"price_2_bed": 80_000,
                                                                   "price_3_bed": 70_000}}),
                                 approved_at="2026-01-01")
            _seed_computed("d", {"2_bed": 160_000, "3_bed": 73_500})
            moved = price_history.record("d", _payload(sheet="2026-02-01", per_sqm={"values": {"price_2_bed": 160_000,
                                                                           "price_3_bed": 73_500}}),
                                         approved_at="2026-02-01")
        self.assertEqual(moved["suspect_typologies"], ["price_2_bed"])
        # Only the trusted +5% step enters the headline.
        self.assertEqual(moved["change_pct"], 5.0)
        self.assertEqual(price_history.summary("d")["compared_typologies"], 1)

    def test_no_trustworthy_price_per_sqm_is_no_point(self):
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), \
             mock.patch.object(price_history.currency, "convert", side_effect=lambda a, f, t: a / 20.0):
            self.assertIsNone(price_history.record(
                "d", {"structured": {"price_range": "3,000,000 MXN"}, "price_per_sqm": {}},
                approved_at="2026-01-01"))
        self.assertEqual(price_history.history("d"), [])

    def test_the_backfill_comes_from_the_revisions(self):
        payload = _payload(sheet="2026-01-01")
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
            (json.dumps(_payload(sheet="2026-02-01", per_sqm={
                "values": {"price_2_bed": 84_000}, "currency": "MXN"})),))
        db.get_conn().commit()
        # Only the first revision's figure can be attributed to a computed
        # price_sqm row; the second stays an estimate and is not displayed.
        _seed_computed("d", {"2_bed": 78_467.15})
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), \
             mock.patch.object(price_history.currency, "convert", side_effect=lambda a, f, t: a / 20.0):
            result = price_history.backfill(apply=True, logger=lambda *_: None)
        self.assertEqual(result["written"], 2)
        self.assertEqual(price_history.summary("d")["points"], 1)
        self.assertEqual({row["method"] for row in price_history.history("d")},
                         {"computed", "estimate"})


class _TempDbCase(unittest.TestCase):
    """A private catalog DB with one development, for the method tests."""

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
        db.upsert_development({"slug": "d", "name": "D", "location": "Tulum",
                               "zone": "Region 8", "lifecycle_state": "active"})

    def _record(self, value, *, approved_at="2026-01-01", per_sqm=None):
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            return price_history.record(
                "d", _payload(sheet=approved_at, per_sqm=per_sqm if per_sqm is not None
                              else {"values": {"price_2_bed": value}, "currency": "MXN"}),
                approved_at=approved_at)


class MethodTest(_TempDbCase):
    def test_a_point_from_computed_rows_is_computed(self):
        _seed_computed("d", {"2_bed": 80_000})
        row = self._record(80_000)
        self.assertEqual(row["method"], "computed")
        self.assertEqual(row["unit_counts"], {"price_2_bed": 3})

    def test_a_point_from_an_unmarked_row_is_an_estimate(self):
        db.upsert_price_sqm("d", "f1", "MXN", {"2_bed": 80_000}, notes="model reading")
        row = self._record(80_000)
        self.assertEqual(row["method"], "estimate")
        self.assertIsNone(row["unit_counts"])

    def test_a_point_with_no_source_row_is_an_estimate(self):
        row = self._record(80_000)
        self.assertEqual(row["method"], "estimate")
        self.assertIsNone(row["unit_counts"])

    def test_payload_excludes_estimates_and_nulls_a_single_computed_point(self):
        from mcp_server import catalog

        _seed_computed("d", {"2_bed": 80_000})
        self._record(80_000)
        db.get_conn().execute(
            "INSERT INTO listing_price_history"
            " (dev_slug, approved_at, revision_id, price_per_sqm, method, source_documents)"
            " VALUES ('d','2026-02-01',99,?,'estimate','[]')",
            (json.dumps({"price_2_bed": {"value": 90_000, "currency": "MXN",
                                         "usd": 4_500}}),))
        db.get_conn().commit()

        payload = catalog._price_history("d")
        self.assertEqual(payload["computed_points"], 1)
        self.assertEqual(payload["points"], 1)
        self.assertEqual(len(payload["history"]), 1)
        self.assertEqual(payload["history"][0]["method"], "computed")
        self.assertEqual(payload["history"][0]["unit_counts"], {"price_2_bed": 3})
        self.assertIsNone(payload["change_pct"])
        self.assertIsNone(payload["clear_change"])


OLD_LISTING_PRICE_HISTORY = """
CREATE TABLE listing_price_history (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    dev_slug               TEXT NOT NULL REFERENCES developments(slug),
    approved_at            TEXT NOT NULL,
    revision_id            INTEGER,
    price_range            TEXT,
    currency               TEXT,
    price_min              REAL,
    price_max              REAL,
    price_min_usd          REAL,
    price_max_usd          REAL,
    exchange_rate          REAL,
    price_per_sqm          TEXT NOT NULL DEFAULT '{}',
    size_m2_min            REAL,
    size_m2_max            REAL,
    change_pct             REAL,
    change_pct_usd         REAL,
    compared_typologies    INTEGER NOT NULL DEFAULT 0,
    suspect_typologies     TEXT NOT NULL DEFAULT '[]',
    source_documents       TEXT NOT NULL DEFAULT '[]',
    created_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    UNIQUE(dev_slug, approved_at, revision_id)
)
"""


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        from mcp_server import config
        self.patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._local.conn = None if hasattr(db, "_local") else None
        self.addCleanup(setattr, db._local, "conn", None)
        # Start from a current database, then put the old table (and only that
        # table) back so the migration path is what runs below.
        db.init_db()
        db.upsert_development({"slug": "d", "name": "D", "location": "Tulum",
                               "zone": "Region 8", "lifecycle_state": "active"})
        conn = db.get_conn()
        conn.execute("DROP TABLE listing_price_history")
        conn.executescript(OLD_LISTING_PRICE_HISTORY)
        conn.execute(
            "INSERT INTO listing_price_history"
            " (dev_slug, approved_at, revision_id, price_per_sqm, source_documents)"
            " VALUES ('d','2026-01-01',7,?,'[]')",
            (json.dumps({"price_2_bed": {"value": 80_000, "currency": "MXN"}}),))
        conn.commit()

    def test_existing_rows_become_estimates_and_siblings_are_allowed(self):
        db.init_db()
        columns = {row[1] for row in db.get_conn().execute(
            "PRAGMA table_info(listing_price_history)").fetchall()}
        self.assertIn("method", columns)
        self.assertIn("unit_counts", columns)
        self.assertIn("sheet_date", columns)
        row = db.get_conn().execute(
            "SELECT * FROM listing_price_history").fetchone()
        self.assertEqual(row["method"], "estimate")
        self.assertIsNone(row["sheet_date"])

        # Re-running the migration is idempotent.
        db.init_db()
        rows = db.get_conn().execute(
            "SELECT * FROM listing_price_history").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["method"], "estimate")

        # An estimate and its computed sibling share identity.
        db.get_conn().execute(
            "INSERT INTO listing_price_history"
            " (dev_slug, approved_at, revision_id, price_per_sqm, source_documents,"
            "  method, unit_counts) VALUES ('d','2026-01-01',7,?,'[]','computed',?)",
            (json.dumps({"price_2_bed": {"value": 80_000, "currency": "MXN"}}),
             json.dumps({"price_2_bed": 3})))
        db.get_conn().commit()

        # A later migration run leaves the computed row computed.
        db.init_db()
        methods = sorted(r["method"] for r in db.get_conn().execute(
            "SELECT method FROM listing_price_history").fetchall())
        self.assertEqual(methods, ["computed", "estimate"])


class OverlayTest(_TempDbCase):
    """Consumers read the current history, not the one pinned at approval."""

    def _point(self, approved_at, value, *, revision_id):
        _sheet("Sheet", approved_at)
        db.get_conn().execute(
            "INSERT INTO listing_price_history"
            " (dev_slug, approved_at, revision_id, price_per_sqm, source_documents,"
            "  method, unit_counts, compared_typologies, suspect_typologies)"
            " VALUES ('d',?,?,?,?,'computed',?,1,'[]')",
            (approved_at, revision_id,
             json.dumps({"price_2_bed": {"value": value, "currency": "MXN",
                                         "usd": round(value / 20.0, 2)}}),
             json.dumps([f"Sheet | {approved_at}"]),
             json.dumps({"price_2_bed": 3})),
        )
        db.get_conn().commit()

    def _pin(self, payload: dict) -> None:
        conn = db.get_conn()
        conn.execute(
            "INSERT INTO publication_drafts (dev_slug, target, revision,"
            " generated_payload_json, overrides_json, effective_payload_json,"
            " validation_json, content_hash, status, created_at, updated_at)"
            " VALUES ('d','mcp',1,'{}','{}','{}','{}','h','published',"
            " '2026-01-01','2026-01-01')")
        conn.execute(
            "INSERT INTO publication_revisions (dev_slug, target, draft_id,"
            " draft_revision, content_hash, payload_json, status, created_at)"
            " VALUES ('d','mcp',1,1,'h',?,'succeeded','2026-01-01')",
            (json.dumps(payload),))
        conn.commit()

    def test_pinned_read_replaces_the_history_frozen_at_approval(self):
        from mcp_server import catalog

        self._point("2026-01-01", 80_000, revision_id=1)
        self._point("2026-03-01", 88_000, revision_id=2)
        self._pin({"development": {
            "name": "D",
            "price_history": {
                "computed_points": 1, "change_pct": None,
                "history": [{"approved_at": "2025-01-01", "method": "computed"}],
            },
        }})

        payload = catalog.build_payload({"slug": "d"}, require_published=True)

        history = payload["development"]["price_history"]
        self.assertEqual(history["computed_points"], 2)
        self.assertEqual(
            [point["approved_at"] for point in history["history"]],
            ["2026-01-01", "2026-03-01"],
        )
        self.assertEqual(history["change_pct"], 10.0)

    def test_the_overlay_does_not_mutate_the_pinned_payload(self):
        from mcp_server import catalog

        self._point("2026-01-01", 80_000, revision_id=1)
        stale = {"development": {"price_history": {"computed_points": 99}}}
        result = catalog._apply_price_history("d", stale)
        self.assertEqual(stale["development"]["price_history"],
                         {"computed_points": 99})
        self.assertEqual(result["development"]["price_history"],
                         catalog._price_history("d"))


class HeadlineTest(_TempDbCase):
    """The headline is the median across the typologies the two points share.

    bespoke's two points disagreed about the penthouse (3,303.01 → 5,459.06
    USD/m²) and held everywhere else; the headline said 0.0% because the one
    typology that moved was flagged and dropped.
    """

    def _point(self, approved_at, values, *, revision_id):
        _sheet("Sheet", approved_at)
        db.get_conn().execute(
            "INSERT INTO listing_price_history"
            " (dev_slug, approved_at, revision_id, price_per_sqm, source_documents,"
            "  method, unit_counts, compared_typologies, suspect_typologies)"
            " VALUES ('d',?,?,?,?,'computed',?,0,'[]')",
            (approved_at, revision_id,
             json.dumps({key: {"value": value, "currency": "USD", "usd": value}
                         for key, value in values.items()}),
             json.dumps([f"Sheet | {approved_at}"]),
             json.dumps({key: 3 for key in values})))
        db.get_conn().commit()

    def test_a_suspect_step_does_not_become_the_headline(self):
        self._point("2026-10-08", {"penthouse": 3_303.01, "price_2_bed": 7_139.04},
                    revision_id=1)
        self._point("2026-12-01", {"penthouse": 5_459.06, "price_2_bed": 7_139.04},
                    revision_id=2)

        summary = price_history.summary("d")

        self.assertEqual(summary["computed_points"], 2)
        # The penthouse's +65.28% is flagged and set aside; the trusted
        # typology held, so the headline reports 0.0%, not the suspect step.
        self.assertEqual(summary["compared_typologies"], 1)
        self.assertEqual(summary["change_pct"], 0.0)
        self.assertFalse(summary["clear_change"])
        self.assertEqual(price_history.per_sqm_change(
            {"penthouse": {"value": 3_303.01, "currency": "USD", "usd": 3_303.01},
             "price_2_bed": {"value": 7_139.04, "currency": "USD", "usd": 7_139.04}},
            {"penthouse": {"value": 5_459.06, "currency": "USD", "usd": 5_459.06},
             "price_2_bed": {"value": 7_139.04, "currency": "USD", "usd": 7_139.04}},
            before_counts={"penthouse": 3, "price_2_bed": 3},
            now_counts={"penthouse": 3, "price_2_bed": 3},
        )["suspect"], ["penthouse"])

    def test_identical_points_report_no_change(self):
        self._point("2026-10-08", {"penthouse": 3_303.01, "price_2_bed": 7_139.04},
                    revision_id=1)
        self._point("2026-12-01", {"penthouse": 3_303.01, "price_2_bed": 7_139.04},
                    revision_id=2)

        summary = price_history.summary("d")

        self.assertEqual(summary["change_pct"], 0.0)
        self.assertFalse(summary["clear_change"])
        self.assertEqual(summary["compared_typologies"], 2)

    def test_the_payload_publishes_the_same_computed_point_count(self):
        from mcp_server import catalog

        self._point("2026-10-08", {"penthouse": 3_303.01}, revision_id=1)
        self._point("2026-12-01", {"penthouse": 5_459.06}, revision_id=2)

        summary = price_history.summary("d")
        payload = catalog._price_history("d")

        self.assertEqual(summary["computed_points"], 2)
        self.assertEqual(payload["computed_points"], summary["computed_points"])
        self.assertEqual(len(payload["history"]), 2)


class SheetDateTest(_TempDbCase):
    """A point is dated by the price list it stands for, not by its approval."""

    def test_a_point_records_the_one_sheet_it_stands_for(self):
        _seed_computed("d", {"2_bed": 78_467.15})
        _sheet("Sheet Nov", "2025-11-13")
        payload = {**_payload(), "documents": {"primary": [
            {"type": "price_list", "name": "Sheet Aug", "modified": "2025-08-01"},
            {"type": "price_list", "name": "Sheet Nov", "modified": "2025-11-13"},
        ]}}
        conv = mock.patch.object(price_history.currency, "convert",
                                 side_effect=lambda a, f, t: a / 20.0)
        with mock.patch.object(price_history.currency, "get_rate", return_value=20.0), conv:
            row = price_history.record("d", payload, approved_at="2026-12-05")

        self.assertEqual(row["sheet_date"], "2025-11-13")
        self.assertEqual(row["source_documents"], ["Sheet Nov | 2025-11-13"])
        stored = price_history.history("d")[0]
        self.assertEqual(stored["sheet_date"], "2025-11-13")
        self.assertEqual(stored["source_documents"], ["Sheet Nov | 2025-11-13"])
        db.get_conn().execute("""UPDATE documents SET md5=NULL,
            mime_type='application/vnd.google-apps.spreadsheet' WHERE drive_name='Sheet Nov'""")
        self.assertEqual(price_history.history("d"), [])
        self.assertEqual(db.get_conn().execute(
            f"SELECT count(*) FROM {price_history.TABLE} WHERE dev_slug='d'").fetchone()[0], 1)

    def test_a_row_without_a_sheet_falls_back_to_its_approval_date(self):
        _seed_computed("d", {"2_bed": 78_467.15})
        row = price_history.record("d", _payload(), approved_at="2026-12-05")
        self.assertIsNone(row["sheet_date"])
        self.assertEqual(price_history.point_date(row), "2026-12-05")
        self.assertEqual(price_history.history("d"), [])


def _computed_row(dev_slug, *, sheet_date, approved_at, values, counts,
                  revision_id, source=None):
    """Store one computed point, with the sheet date it is dated by."""
    if sheet_date and not source:
        _sheet("Sheet", sheet_date, slug=dev_slug)
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO listing_price_history"
        " (dev_slug, approved_at, revision_id, price_per_sqm, source_documents,"
        "  method, unit_counts, sheet_date, compared_typologies, suspect_typologies)"
        " VALUES (?,?,?,?,?,'computed',?,?,0,'[]')",
        (dev_slug, approved_at, revision_id,
         json.dumps({key: {"value": value, "currency": "USD", "usd": value}
                     for key, value in values.items()}),
          json.dumps([source or f"Sheet | {sheet_date}"] if source or sheet_date else []),
         json.dumps(counts) if counts is not None else None,
         sheet_date),
    )
    conn.commit()


class MinimumUnitsTest(_TempDbCase):
    """A typology needs MIN_UNITS_PER_TYPOLOGY units in both points to count."""

    def _point(self, sheet_date, values, counts, revision_id,
               approved_at="2026-01-01"):
        _computed_row("d", sheet_date=sheet_date, approved_at=approved_at,
                      values=values, counts=counts, revision_id=revision_id)

    def test_one_unit_is_an_apartment_not_a_price_level(self):
        self._point("2025-01-02", {"price_2_bed": 80_000}, {"price_2_bed": 1}, 1)
        self._point("2025-01-30", {"price_2_bed": 96_000}, {"price_2_bed": 1}, 2)

        summary = price_history.summary("d")

        self.assertIsNone(summary["change_pct"])
        self.assertEqual(summary["displayable_points"], 0)
        self.assertEqual(summary["per_sqm"], {})

    def test_three_units_in_both_points_count(self):
        self._point("2025-01-02", {"price_2_bed": 80_000}, {"price_2_bed": 3}, 1)
        self._point("2025-01-30", {"price_2_bed": 96_000}, {"price_2_bed": 3}, 2)

        summary = price_history.summary("d")

        self.assertEqual(summary["change_pct"], 20.0)
        self.assertEqual(summary["compared_typologies"], 1)
        self.assertEqual(summary["displayable_points"], 2)
        self.assertEqual(len(summary["per_sqm"]["price_2_bed"]), 2)

    def test_unknown_counts_are_not_a_comparison(self):
        self._point("2025-01-02", {"price_2_bed": 80_000}, None, 1)
        self._point("2025-01-30", {"price_2_bed": 96_000}, {"price_2_bed": 3}, 2)

        summary = price_history.summary("d")

        self.assertIsNone(summary["change_pct"])
        self.assertEqual(summary["displayable_points"], 0)

    def test_a_one_unit_typology_is_left_out_of_a_mixed_comparison(self):
        self._point("2025-01-02", {"price_1_bed": 70_000, "price_2_bed": 80_000},
                    {"price_1_bed": 1, "price_2_bed": 3}, 1)
        self._point("2025-01-30", {"price_1_bed": 100_000, "price_2_bed": 96_000},
                    {"price_1_bed": 1, "price_2_bed": 3}, 2)

        summary = price_history.summary("d")

        # Only the 2-bed's +20% counts; the 1-bed's +42.9% rests on one unit.
        self.assertEqual(summary["change_pct"], 20.0)
        self.assertEqual(summary["compared_typologies"], 1)
        self.assertEqual(set(summary["per_sqm"]), {"price_2_bed"})
        self.assertEqual(summary["displayable_points"], 2)


class OwnerCaseTest(_TempDbCase):
    """The three owner-hand cases that motivated the sheet date and unit rules."""

    def test_bespoke_one_unit_each_is_not_charted(self):
        """Every bespoke figure rested on one apartment, so there is no trend."""
        _computed_row("d", sheet_date="2026-10-08", approved_at="2026-10-08",
                      values={"penthouse": 3_303.01}, counts={"penthouse": 1},
                      revision_id=1)
        _computed_row("d", sheet_date="2026-12-01", approved_at="2026-12-01",
                      values={"penthouse": 5_459.06}, counts={"penthouse": 1},
                      revision_id=2)

        from mcp_server import wix_service

        summary = price_history.summary("d")

        self.assertEqual(summary["displayable_points"], 0)
        self.assertIsNone(summary["change_pct"])
        self.assertEqual(wix_service._price_history_field(summary, "USD"), "")

    def test_payload_points_are_dated_by_their_sheets(self):
        """kachava-jungla: approvals in 2026, sheets from January 2025."""
        from mcp_server import catalog

        _computed_row("d", sheet_date="2025-01-02", approved_at="2026-09-15",
                      values={"price_2_bed": 80_000}, counts={"price_2_bed": 3},
                      revision_id=1)
        _computed_row("d", sheet_date="2025-01-30", approved_at="2026-12-01",
                      values={"price_2_bed": 86_000}, counts={"price_2_bed": 3},
                      revision_id=2)

        payload = catalog._price_history("d")

        self.assertEqual([point["date"] for point in payload["history"]],
                         ["2025-01-02", "2025-01-30"])
        self.assertEqual(
            [entry["date"] for entry in payload["per_sqm"]["price_2_bed"]],
            ["2025-01-02", "2025-01-30"])
        self.assertEqual(payload["first_at"], "2025-01-02")
        self.assertEqual(payload["last_at"], "2025-01-30")

    def test_a_row_without_a_sheet_is_withheld_from_consumers(self):
        from mcp_server import catalog

        _computed_row("d", sheet_date=None, approved_at="2026-09-15",
                      values={"price_2_bed": 80_000}, counts={"price_2_bed": 3},
                      revision_id=1)

        _sheet("Other", "2026-09-15")
        self.assertEqual(catalog._price_history("d"), {})
        self.assertEqual(db.get_conn().execute(
            "SELECT COUNT(*) FROM listing_price_history").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
