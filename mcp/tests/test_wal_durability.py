# -*- coding: utf-8 -*-
"""Regression tests for cross-process WAL write durability (HANDOVER_WAL_BUG).

Background (2026-08-08): the handover claimed committed writes from separate
processes (e.g. the price_sqm backfill) were lost while long-running daemons
held the catalog in WAL mode. Live reproduction proved this was a FALSE
ALARM caused by a wrong query: the backfill stores price/sqm data with
doc_type='price_list' (the document's type) inside the `data` JSON column,
but the handover counted `doc_type='price_sqm'` — which only ever contained
a few test rows. The 119 backfill rows were present all along.

These tests guard the REAL invariants that matter:
  1. A committed write from one connection is immediately visible through a
     fresh connection to the same DB file (cross-process durability).
  2. A committed write survives a TRUNCATE checkpoint.
  3. The price_sqm backfill's storage convention is queryable by the metric
     that actually counts it (data LIKE '%price_per_sqm%'), so nobody
     re-diagnoses "data loss" from a wrong doc_type filter.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import db


def _make_temp_db():
    """Create a fresh temp DB file with just the schema (no data)."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    path = Path(tmp.name)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE developments (
            slug TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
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
    """Base: point db.get_conn at a temp WAL DB for the duration of a test."""

    def setUp(self):
        self._path = _make_temp_db()
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Use the production get_conn's pragma set (busy_timeout etc.) so the
        # test exercises the real connection configuration.
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        db.init_db()

    def tearDown(self):
        self._patcher.stop()
        self._conn.close()
        # Drop WAL sidecars so subsequent temp DBs are clean.
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self._path) + suffix)
            p.unlink(missing_ok=True)

    def _write_as_other_process(self):
        """Simulate a separate process: a brand-new connection to the same DB."""
        other = sqlite3.connect(str(self._path))
        other.execute("PRAGMA busy_timeout=30000")
        other.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at)
               VALUES (?,?,?,?,?,?)""",
            ("zzz_other_proc", "fid_1", "price_sqm", "{}", "test",
             "2026-08-08T00:00:00+00:00"),
        )
        other.commit()
        other.close()

    def _fresh_read(self):
        """A reader connection separate from the mocked one (new process)."""
        r = sqlite3.connect(str(self._path))
        row = r.execute(
            "SELECT COUNT(*) AS n FROM extracted WHERE dev_slug='zzz_other_proc'"
        ).fetchone()
        r.close()
        return row[0]


class CrossProcessDurabilityTest(_WithTempDb):

    def test_committed_write_visible_to_fresh_reader(self):
        # A separate process writes while "daemons" hold the mocked connection.
        self._write_as_other_process()
        self.assertEqual(self._fresh_read(), 1,
                         "committed cross-process write must be immediately visible")

    def test_committed_write_survives_truncate_checkpoint(self):
        self._write_as_other_process()
        # The daemon connection forces a checkpooint; the write must persist.
        db.wal_checkpoint("TRUNCATE")
        self.assertEqual(self._fresh_read(), 1,
                         "committed write must survive a TRUNCATE checkpoint")

    def test_wal_checkpoint_returns_tuple_and_is_callable(self):
        # Just sanity-checks the helper API returns the (busy, log, ckpt) triple.
        res = db.wal_checkpoint("PASSIVE")
        self.assertIsInstance(res, tuple)
        self.assertEqual(len(res), 3)

    def test_close_conn_frees_thread_local_and_reopens_cleanly(self):
        # Simulates the scanner closing its connection between cycles; the
        # thread-local must be dropped and a subsequent get_conn recreate it.
        self._write_as_other_process()
        db.close_conn()
        self.assertIsNone(getattr(db._local, "conn", None))
        # Next get_conn returns a fresh connection that still sees the data.
        conn = db.get_conn()
        self.assertIsNotNone(conn)
        row = conn.execute(
            "SELECT COUNT(*) FROM extracted WHERE dev_slug='zzz_other_proc'"
        ).fetchone()
        self.assertEqual(row[0], 1)


class PriceSqmMetricConventionTest(_WithTempDb):
    """Guards the metric that caused the false 'data loss' alarm.

    The backfill stores price/sqm with doc_type='price_list' (the document's
    type) and the price/sqm payload inside the `data` JSON column. Counting
    doc_type='price_sqm' therefore undercounts (only test rows) and looks
    like data loss. The correct metric is data LIKE '%price_per_sqm%'.
    """

    def test_price_sqm_data_is_counted_by_data_metric_not_doc_type(self):
        # Simulate the backfill: store price/sqm under the doc's real type.
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at)
               VALUES (?,?,?,?,?,?)""",
            ("zzz_metric", "fid_pl", "price_list",
             '{"currency": "MXN", "price_per_sqm": {"studio": 73500}, "notes": "x"}',
             "test", "2026-08-08T00:00:00+00:00"),
        )
        conn.commit()

        # The misleading metric (what the handover used) sees 0.
        wrong = conn.execute(
            "SELECT COUNT(*) FROM extracted WHERE doc_type='price_sqm'"
        ).fetchone()[0]
        self.assertEqual(wrong, 0)

        # The correct metric sees the row.
        right = conn.execute(
            "SELECT COUNT(*) FROM extracted WHERE data LIKE '%price_per_sqm%'"
        ).fetchone()[0]
        self.assertEqual(right, 1)


if __name__ == "__main__":
    unittest.main()
