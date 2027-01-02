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
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import config, db, price_sqm, price_trends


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
            modified_time TEXT,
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

    def test_surface_range_is_stored_and_preserved_when_omitted(self):
        db.upsert_price_sqm(
            "aak", "fid1", "MXN", {"studio": 73500},
            size_m2_min=68, size_m2_max=92,
        )
        db.upsert_price_sqm("aak", "fid1", "MXN", {"studio": 74000})
        row = db.get_price_sqm("aak", "fid1")
        self.assertEqual(row["size_m2_min"], 68)
        self.assertEqual(row["size_m2_max"], 92)

    # `merge_rows` merged columns from several lists, so an older sheet could
    # set one typology's figure and a newer one another. Plan §3 forbids that
    # mix: `price_sqm.current_prices` takes each figure from one served list.
    # The two behaviours it encoded (the newest source wins; a mismatched
    # document is ignored) are pinned in `tests/test_current_prices.py`.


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

    def test_history_retains_surface_range(self):
        db.capture_price_sqm_history(
            "aak", "AAK", "fid1", zone="Tulum", location="Aldea Zama",
            currency="MXN", values={"studio": 73500},
            size_m2_min=68, size_m2_max=92,
            captured_at="2026-08-01T00:00:00+00:00",
        )
        row = db.get_price_sqm_history(dev_slug="aak")[0]
        self.assertEqual(row["size_m2_min"], 68)
        self.assertEqual(row["size_m2_max"], 92)

    def test_weekly_deltas_pair_each_development_once(self):
        # A development can have multiple source files.  The trend should use
        # one baseline/current pair per development, not weight it by files.
        db.capture_price_sqm_history(
            "aak", "AAK", "old", zone="Aldea Zama", location="Tulum",
            currency="MXN", values={"1_bed": 100},
            captured_at="2026-08-01T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "aak", "AAK", "new", zone="Aldea Zama", location="Tulum",
            currency="MXN", values={"1_bed": 110},
            captured_at="2026-08-08T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "corasol", "Corasol", "fid2", zone="Corasol", location="Playa del Carmen",
            currency="MXN", values={"1_bed": 200},
            captured_at="2026-08-01T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "corasol", "Corasol", "fid2", zone="Corasol", location="Playa del Carmen",
            currency="MXN", values={"1_bed": 220},
            captured_at="2026-08-08T00:00:00+00:00",
        )
        # A current-only development cannot produce a delta and is excluded.
        db.capture_price_sqm_history(
            "new-dev", "New", "fid3", zone="Centro", location="Tulum",
            currency="MXN", values={"1_bed": 300},
            captured_at="2026-08-07T00:00:00+00:00",
        )

        result = price_trends.weekly_price_deltas(
            days=7, as_of="2026-08-08T12:00:00+00:00",
            group_by="location", unit_type="1_bed", currency="MXN",
        )
        self.assertEqual(result["coverage"]["paired_development_units"], 2)
        by_location = {item["location"]: item for item in result["groups"]}
        self.assertEqual(set(by_location), {"Tulum", "Playa del Carmen"})
        self.assertEqual(by_location["Tulum"]["observations"], 1)
        self.assertEqual(by_location["Tulum"]["delta"], 10.0)
        self.assertEqual(by_location["Tulum"]["delta_pct"], 10.0)
        self.assertEqual(by_location["Playa del Carmen"]["direction"], "up")

    def test_weekly_deltas_exclude_unknown_currency_and_stale_values(self):
        db.capture_price_sqm_history(
            "aak", "AAK", "fid1", zone="Aldea Zama", location="Tulum",
            currency="unknown", values={"studio": 100},
            captured_at="2026-08-01T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "aak", "AAK", "fid1", zone="Aldea Zama", location="Tulum",
            currency="unknown", values={"studio": 110},
            captured_at="2026-08-08T00:00:00+00:00",
        )
        db.capture_price_sqm_history(
            "old", "Old", "fid2", zone="Aldea Zama", location="Tulum",
            currency="MXN", values={"studio": 100},
            captured_at="2026-07-01T00:00:00+00:00",
        )
        result = price_trends.weekly_price_deltas(
            days=7, as_of="2026-08-08T12:00:00+00:00",
            group_by="zone", unit_type="studio",
        )
        self.assertEqual(result["groups"], [])
        self.assertGreater(result["coverage"]["excluded_unusable_currency_rows"], 0)

    def test_weekly_deltas_validates_filters(self):
        with self.assertRaises(ValueError):
            price_trends.weekly_price_deltas(unit_type="four_bed")
        with self.assertRaises(ValueError):
            price_trends.weekly_price_deltas(group_by="city")
        with self.assertRaises(ValueError):
            price_trends.weekly_price_deltas(currency="GBP")


class ResolveCurrencyTest(_WithTempDb):
    def test_vision_only_currency_cannot_relabel_a_typed_price(self):
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5, created_at)
               VALUES ('aak','vision','availability_map','version-a','2026-08-08')""")
        self._conn.commit()
        source = db.get_document_by_drive_id("aak", "vision")
        vision = dict(currency="MXN", listing_type_basis="unverified_vision_only")
        price_sqm.extract_info.store_extraction(
            "aak", "vision", "availability_map", vision, "test", source=source)

        def assert_reader_currency_only():
            self.assertEqual(price_sqm.resolve_currency("aak", "vision", None, {})[0], "unknown")
            printed = dict(currency="USD", currency_basis="printed")
            price_sqm.apply_reader_currency(printed, "aak", "vision")
            self.assertEqual(printed["currency"], "USD")

        assert_reader_currency_only()
        legacy = dict(vision, listing_type_basis="insufficient_source_evidence",
                      listing_type_source_fingerprint="version-a")
        self._conn.execute("UPDATE extracted SET data=? WHERE drive_file_id='vision'",
                           (json.dumps(legacy),))
        self._conn.commit()
        assert_reader_currency_only()

    def test_reuses_extract_info_currency(self):
        # Main extraction detected MXN for this file.
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5, created_at)
               VALUES ('aak','fid1','price_list','version-a','2026-08-08')""")
        self._conn.execute(
            """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at, document_hash)
               VALUES (?,?,?,?,?,?,'version-a')""",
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
        self._conn.execute("UPDATE documents SET md5='version-b'")
        self.assertEqual(price_sqm.resolve_currency("aak", "fid1", "USD", {})[0], "USD")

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

    def test_inferred_currency_stays_inferred_when_current_prices_are_served(self):
        # Woha-style "$" readings carry a currency inference in the stored
        # reader envelope. They may remain a served current-price candidate,
        # but must not be upgraded to printed evidence by that projection.
        self._conn.execute("ALTER TABLE documents ADD COLUMN mime_type TEXT")
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5,
                                      created_at, modified_time, drive_name)
               VALUES ('aak','woha','price_list','woha-v1','2026-11-14',
                       '2026-11-14T00:00:00Z','woha.pdf')"""
        )
        self._conn.commit()
        envelope = {
            "as_of": "2026-11-01",
            "currency": "MXN",
            "currency_basis": "inferred",
            "input": "text",
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {
                "2_bed": {
                    "min_price": 10649509, "min_price_size_m2": 117,
                    "max_price": 14508368, "max_price_size_m2": 120,
                    "size_min_m2": 112, "size_max_m2": 120,
                    "units_priced": 23,
                },
            },
        }
        db.upsert_price_sqm(
            "aak", "woha", "MXN", {},
            source_md5="woha-v1", type_ranges_json=json.dumps(envelope),
        )

        served = price_sqm.current_prices("aak")
        self.assertEqual(served["currency"], "MXN")
        self.assertEqual(served["groups"][0]["currency_basis"], "inferred")
        self.assertEqual(served["price"]["min_price"], 10649509)

    def test_same_revision_conflicting_drive_ids_are_not_served_as_inventory(self):
        self._conn.execute("ALTER TABLE documents ADD COLUMN mime_type TEXT")
        for file_id in ("copy-a", "copy-b"):
            self._conn.execute(
                """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5,
                                          created_at, modified_time, drive_name)
                   VALUES ('aak',?,'price_list','same-revision','2026-11-14',
                           '2026-11-14T00:00:00Z',?)""",
                (file_id, f"{file_id}.pdf"),
            )
        self._conn.commit()

        def store(file_id, low, high, unit):
            envelope = {
                "as_of": "2026-11-01",
                "currency": "MXN",
                "currency_basis": "printed",
                "input": "text",
                "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
                "types": {
                    "2_bed": {
                        "min_price": low, "min_price_unit": unit,
                        "min_price_size_m2": 100,
                        "max_price": high, "max_price_unit": unit,
                        "max_price_size_m2": 120,
                        "size_min_m2": 100, "size_max_m2": 120,
                        "units_priced": 2,
                    },
                },
            }
            db.upsert_price_sqm(
                "aak", file_id, "MXN", {}, source_md5="same-revision",
                type_ranges_json=json.dumps(envelope),
                units_json=json.dumps([
                    {"unit": unit, "type": "2_bed", "price": low,
                     "area_m2": 100, "status": "available"},
                    {"unit": f"{unit}-2", "type": "2_bed", "price": high,
                     "area_m2": 120, "status": "available"},
                ]),
            )

        store("copy-a", 5_000_000, 6_000_000, "101")
        store("copy-b", 9_000_000, 10_000_000, "201")
        conflict = price_sqm.current_prices("aak")
        self.assertIsNone(conflict["price"])
        self.assertEqual(conflict["groups"], [])
        self.assertIn("Conflicting readings", conflict["reason"])
        self.assertEqual(price_sqm.current_rows("aak"), [])

    def test_same_revision_identical_drive_id_duplicates_serve_once(self):
        self._conn.execute("ALTER TABLE documents ADD COLUMN mime_type TEXT")
        for file_id in ("copy-a", "copy-b"):
            self._conn.execute(
                """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5,
                                          created_at, modified_time, drive_name)
                   VALUES ('aak',?,'price_list','same-revision','2026-11-14',
                           '2026-11-14T00:00:00Z',?)""",
                (file_id, f"{file_id}.pdf"),
            )
        self._conn.commit()
        envelope = {
            "as_of": "2026-11-01",
            "currency": "MXN",
            "currency_basis": "printed",
            "input": "text",
            "reader": f"text@{price_sqm.PRICE_READER_VERSION}",
            "types": {
                "2_bed": {
                    "min_price": 5_000_000, "min_price_unit": "101",
                    "min_price_size_m2": 100,
                    "max_price": 6_000_000, "max_price_unit": "102",
                    "max_price_size_m2": 120,
                    "size_min_m2": 100, "size_max_m2": 120,
                    "units_priced": 2,
                },
            },
        }
        units = [
            {"unit": "101", "type": "2_bed", "price": 5_000_000,
             "area_m2": 100, "status": "available"},
            {"unit": "102", "type": "2_bed", "price": 6_000_000,
             "area_m2": 120, "status": "available"},
        ]
        for file_id in ("copy-a", "copy-b"):
            if file_id == "copy-b":
                units.reverse()
                units[0]["quote"] = "102 | 120 m²"
            db.upsert_price_sqm(
                "aak", file_id, "MXN", {}, source_md5="same-revision",
                type_ranges_json=json.dumps(envelope),
                units_json=json.dumps(units),
            )

        duplicate = price_sqm.current_prices("aak")
        self.assertEqual(len(duplicate["groups"]), 1)
        self.assertEqual(duplicate["price"]["min_price"], 5_000_000)

        # Re-uploading an unchanged printed list must not win a same-day
        # tie over an intervening suppression from another source.
        self._conn.execute("UPDATE documents SET modified_time='2026-12-01' "
                           "WHERE drive_file_id='copy-b'")
        self._conn.execute(
            """INSERT INTO documents (dev_slug, drive_file_id, doc_type, md5,
                                      created_at, modified_time, drive_name)
               VALUES ('aak','held','price_list','distinct','2026-11-20',
                       '2026-11-20','held.pdf')""")
        self._conn.commit()
        db.upsert_price_sqm(
            "aak", "held", "MXN", {}, source_md5="distinct",
            type_ranges_json=json.dumps(dict(envelope, status_needs_image=True)))
        held = price_sqm.current_prices("aak")
        self.assertTrue(held["blocked"])
        self.assertFalse(held["price"])


class ExtractPriceDataTest(_WithTempDb):
    """The simple pipeline: one LLM call answers all price questions."""

    POLO_STYLE_TABLE = (
        "| ONE BEDROOM | | | TWO BEDROOM | | | THREE BEDROOM | | |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| **# Depto** | **Nivel** | **Tipologia** | **M2 Interior** | "
        "**M2 Terraza** | **M2 Total** | **30% de descuento** | "
        "**20% de descuento** | **Precio lista** |\n"
        "| 101 | PB | 1 bdr | 59 | n-a | 59 | $122,500 | $140,000 | $175,000 |\n"
        "| 102 | PB | 2 bdr | 80 | n-a | 80 | $168,000 | $192,000 | $240,000 |\n"
        "| 201 | 1 | 2 bdr | 85 | 10 | 95 | $199,500 | $228,000 | $285,000 |\n"
        "| 202 | 1 | 1 bdr | 81 | 10 | 91 | $191,100 | $218,400 | $273,000 |\n"
        "| 302 | 2 | 1 bdr | 81 | 10 | 91 | $200,000 | $228,000 | $285,000 |\n"
        "| 402 | 3 | 1 bdr | 81 | 10 | 91 | $201,600 | $230,400 | $288,000 |\n"
        "| 502 | 4 | 1 bdr | 81 | 10 | 91 | $203,700 | $232,800 | $291,000 |\n"
        "| 601 | 5 | 3 bdr | 145 | 10 | 155 | $358,000 | $410,000 | $512,000 |\n"
    )

    def test_grouped_markdown_table_is_parsed_for_price_sqm(self):
        rows = price_sqm._parse_markdown_tables(self.POLO_STYLE_TABLE)
        self.assertEqual(len(rows), 8)
        self.assertEqual(
            price_sqm.extract_price_sqm_from_markdown(self.POLO_STYLE_TABLE),
            {"1_bed": 3131.87, "2_bed": 3000.0, "3_bed": 3303.23},
        )
        self.assertEqual(
            price_sqm.extract_size_range_from_markdown(self.POLO_STYLE_TABLE),
            {"size_m2_min": 59.0, "size_m2_max": 155.0},
        )

    def test_model_reading_is_not_overridden_by_markdown_columns(self):
        table = (
            "LUA 3030 - LISTA DE PRECIOS LANZAMIENTO - NOV 2026\n"
            "PRICE LIST - NOV 2026\n"
            "| NIVEL | UNIDAD | TIPO/TYPE | M2 Total | PRECIO USD* | PRECIO MXN | ESTATUS |\n"
            "|---|---|---|---|---|---|---|\n"
            "| N3 | 302 | Estudio | 38.20 | $147,838 | $2,735,000 | DISPONIBLE |\n"
            "| N5/N6 | 604 | PH | 82.00 | $327,243 | $6,054,000 | DISPONIBLE |\n"
            "Los precios están expresados en pesos mexicanos (MXN).\n"
        )

        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            return {
                "price_range": "2,735,000 - 6,054,000 MXN",
                "currency": "MXN",
                "currency_quote": "Los precios están expresados en pesos mexicanos (MXN).",
                "units": [
                    {"unit": "302", "type": "studio", "price": 2_735_000,
                     "area_m2": 38.2, "status": "available"},
                    {"unit": "604", "type": "penthouse", "price": 6_054_000,
                     "area_m2": 82.0, "status": "available"},
                ],
                "notes": "model transcription",
            }

        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(table, encoding="utf-8")
            with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
                result = price_sqm.extract_price_data("Lua 3030", str(pl), [])

        self.assertEqual(result["currency"], "MXN")
        self.assertEqual(result["price_range"], "2,735,000 - 6,054,000 MXN")
        self.assertEqual(result["price_per_sqm"], {
            "studio": 71596.86, "penthouse": 73829.27,
        })
        self.assertNotIn("deterministic markdown", result["notes"])

    def test_no_ai_answer_does_not_parse_markdown_as_a_price_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(self.POLO_STYLE_TABLE, encoding="utf-8")
            with mock.patch.object(price_sqm, "_call_llm_json", return_value=None):
                result = price_sqm.extract_price_data("Polo 5ta", str(pl), [])

        self.assertIsNone(result)

    def test_single_call_returns_both_price_range_and_sqm(self):
        """One call transcribes the unit rows; the median per type is computed."""
        calls = []

        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            calls.append(prompt)
            return {
                "price_range": "2,000,000 - 3,000,000 MXN",
                "currency": "MXN",
                "units": [
                    {"unit": "D1", "type": "1_bed", "price": 2_000_000,
                     "area_m2": 68, "status": "available"},
                    {"unit": "D2", "type": "1_bed", "price": 3_000_000,
                     "area_m2": 90, "status": "available"},
                ],
                "notes": "transcribed from the price list",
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
        # (2,000,000/68 + 3,000,000/90) / 2 = 31,372.55 MXN/m²
        self.assertEqual(result["price_per_sqm"], {"1_bed": 31372.55})
        self.assertIn("computed from units: 1_bed=2", result["notes"])
        self.assertEqual(len(calls), 1)

    def test_legacy_model_price_per_sqm_without_units_is_ignored(self):
        """A legacy answer has no unit rows: its arithmetic is never stored."""

        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            return {
                "price_range": None,
                "currency": "MXN",
                "price_per_sqm": {"general": 35000, "1_bed": 3368},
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
        self.assertIn("no unit rows", result["notes"])

    def test_drops_unsubstantiated_surface_range(self):
        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            return {
                "price_range": "2,000,000 MXN",
                "currency": "MXN",
                "price_per_sqm": {},
                "size_m2_min": 68,
                "size_m2_max": 92,
                "notes": "estimated",
            }

        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(
                "Prices available on request; contact sales for current inventory details.",
                encoding="utf-8",
            )
            with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
                result = price_sqm.extract_price_data("Test Dev", str(pl), [])

        self.assertNotIn("size_m2_min", result)
        self.assertNotIn("size_m2_max", result)

    def test_returns_none_for_unreadable_doc(self):
        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text("short", encoding="utf-8")
            result = price_sqm.extract_price_data("Test Dev", str(pl), [])
        self.assertIsNone(result)

    def test_markdown_table_does_not_replace_the_readers_missing_surface_range(self):
        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            return {
                "price_range": "2,000,000 - 3,000,000 MXN",
                "currency": "MXN",
                "units": [],
                "notes": "no unit rows read",
            }

        table = (
            "PRICE LIST\n"
            "| Unit | Total Construction m2 | Terrace m2 | Lot m2 | Price |\n"
            "|---|---:|---:|---:|---:|\n"
            "| A | 68 | 12 | 500 | $2,000,000 |\n"
            "| B | 92 | 18 | 600 | $3,000,000 |\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(table, encoding="utf-8")
            with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
                result = price_sqm.extract_price_data("Test Dev", str(pl), [])

        self.assertNotIn("size_m2_min", result)
        self.assertNotIn("size_m2_max", result)

    def test_markdown_table_does_not_use_amenity_area_as_unit_surface(self):
        text = (
            "| Unit | Pool m2 | Price |\n"
            "|---|---:|---:|\n"
            "| A | 500 | $2,000,000 |\n"
        )
        self.assertIsNone(price_sqm.extract_size_range_from_markdown(text))

    def test_markdown_square_feet_is_converted_to_square_meters(self):
        text = (
            "| Unit | Area (square feet) | Price |\n"
            "|---|---:|---:|\n"
            "| A | 1000 | $2,000,000 |\n"
            "| B | 2000 | $3,000,000 |\n"
        )
        result = price_sqm.extract_size_range_from_markdown(text)
        self.assertEqual(result["size_m2_min"], 92.9)
        self.assertEqual(result["size_m2_max"], 185.81)

    def test_price_sqm_table_parser_converts_square_feet_before_dividing(self):
        text = (
            "| Unit | Area (sq ft) | Price |\n"
            "|---|---:|---:|\n"
            "| A | 1000 | $200,000 |\n"
        )
        rows = price_sqm._parse_markdown_tables(text)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0][2], 92.903, places=2)

    def test_markdown_decimal_comma_and_mts2_are_parsed_as_area_values(self):
        text = (
            "| Unit | Total, Mts2 | Price-MXN |\n"
            "|---|---:|---:|\n"
            "| A | 50,50 | $2,000,000 |\n"
            "| B | 82,10 | $3,000,000 |\n"
        )
        result = price_sqm.extract_size_range_from_markdown(text)
        self.assertEqual(result["size_m2_min"], 50.5)
        self.assertEqual(result["size_m2_max"], 82.1)

    def test_unlabelled_price_header_uses_currency_values_in_rows(self):
        text = (
            "| Unit | M2 TOTAL | Type | 30 - 70 |\n"
            "|---|---:|---|---:|\n"
            "| A101 | 87 | Nido Jardin | $5,700,000.00 |\n"
            "| A103 | 139.15 | Templo | $7,500,000.00 |\n"
        )
        result = price_sqm.extract_size_range_from_markdown(text)
        self.assertEqual(result, {"size_m2_min": 87.0, "size_m2_max": 139.15})

    def test_explicit_land_area_is_not_treated_as_unit_surface(self):
        self.assertIsNone(
            price_sqm.extract_size_range_from_explicit_text(
                "Lot 21: 958 m2 land area.",
            )
        )

    def test_explicit_total_ignores_inline_interior_and_exterior_values(self):
        self.assertEqual(
            price_sqm.extract_size_range_from_explicit_text(
                "Interior: 37.81 m2 Terraza: 4.77 m2 Total: 42.58 m2",
                require_total=True,
            ),
            {"size_m2_min": 42.58, "size_m2_max": 42.58},
        )

    def test_explicit_total_handles_auxiliary_abbreviations_on_one_line(self):
        self.assertEqual(
            price_sqm.extract_size_range_from_explicit_text(
                "INT. 31.31 m2 TERR. 6.07 m2 TOTAL 37.38 m2",
                require_total=True,
            ),
            {"size_m2_min": 37.38, "size_m2_max": 37.38},
        )

    def test_global_construction_area_is_not_a_unit_total(self):
        self.assertIsNone(
            price_sqm.extract_size_range_from_explicit_text(
                "How many m2 of construction?\n5000 m2 of construction",
                require_total=True,
            )
        )

    def test_ocr_spaced_global_construction_area_is_not_a_unit_total(self):
        text = "SUPERFICIE D E CONSTRUCCIÓN:\n4,749 m²"
        self.assertFalse(price_sqm._has_non_land_size_context(text))
        self.assertIsNone(
            price_sqm.extract_size_range_from_explicit_text(
                text,
                require_total=True,
            )
        )

    def test_mismatched_table_columns_are_not_assumed_to_align(self):
        text = (
            "| Unit | Total Area M2 | Price |\n"
            "|---|---:|---:|\n"
            "| A | 90 m2 | extra | $2,000,000 |\n"
        )
        self.assertIsNone(price_sqm.extract_size_range_from_markdown(text))

    def test_generic_area_header_falls_back_instead_of_assuming_m2(self):
        text = (
            "| Unit | Area | Price |\n"
            "|---|---:|---:|\n"
            "| A | 68 | $2,000,000 |\n"
        )
        self.assertIsNone(price_sqm.extract_size_range_from_markdown(text))


class UnitRowShapeTest(unittest.TestCase):
    """The answer shape is compact arrays; the older object form still parses."""

    def test_compact_array_rows_are_computed_like_object_rows(self):
        rows = [
            ["D1", "1_bed", 2_000_000, 68, "available"],
            ["D2", "1_bed", 3_000_000, 90, "available"],
            ["D3", "1_bed", 9_000_000, 70, "sold"],
        ]
        self.assertEqual(
            price_sqm.price_sqm_from_units(rows),
            ({"1_bed": 31372.55}, {"1_bed": 2}),
        )

    def test_object_rows_still_parse(self):
        rows = [
            {"unit": "D1", "type": "1_bed", "price": 2_000_000,
             "area_m2": 68, "status": "available"},
            {"unit": "D2", "type": "1_bed", "price": 3_000_000,
             "area_m2": 90, "status": "available"},
        ]
        self.assertEqual(
            price_sqm.price_sqm_from_units(rows),
            ({"1_bed": 31372.55}, {"1_bed": 2}),
        )

    def test_normalize_unit_rows_keeps_both_forms_and_drops_noise(self):
        rows = price_sqm.normalize_unit_rows([
            ["A", "studio", 1_000_000, 50, None],
            {"unit": "B", "type": "2_bed", "price": 2_000_000,
             "area_m2": 80, "status": "available"},
            ["C", "villa"],
            None,
            "junk",
        ])
        self.assertEqual(rows, [
            {"unit": "A", "type": "studio", "price": 1_000_000,
             "area_m2": 50, "status": None},
            {"unit": "B", "type": "2_bed", "price": 2_000_000,
             "area_m2": 80, "status": "available"},
            {"unit": "C", "type": "villa", "price": None,
             "area_m2": None, "status": None},
        ])

    def test_extract_price_data_computes_from_array_rows(self):
        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            return {
                "price_range": "2,000,000 - 3,000,000 MXN",
                "currency": "MXN",
                "units": [
                    ["D1", "1_bed", 2_000_000, 68, "available"],
                    ["D2", "1_bed", 3_000_000, 90, "available"],
                ],
                "notes": "transcribed",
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

        self.assertEqual(result["price_per_sqm"], {"1_bed": 31372.55})
        self.assertIn("computed from units: 1_bed=2", result["notes"])

    def test_prompt_asks_for_priced_units_only_in_compact_arrays(self):
        prompts = []

        def fake_llm(prompt, max_tokens=4000, **_kwargs):
            prompts.append(prompt)
            return None

        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(
                "PRICE LIST TULUM\nD1 68 m2 2,000,000 MXN\nprices in MXN",
                encoding="utf-8")
            with mock.patch.object(price_sqm, "_call_llm_json", side_effect=fake_llm):
                price_sqm.extract_price_data("Test Dev", str(pl), [])

        prompt = prompts[0]
        self.assertIn("transcribe EVERY unit that prints a list price", prompt)
        self.assertIn("[unit, type, price, area_m2, status, currency, seller]", prompt)
        self.assertIn(
            '["<unit label>", "studio|1_bed|2_bed|3_bed|4_bed|penthouse|villa"',
            prompt)
        self.assertIn("sold or reserved is still wanted", prompt)
        # No per-row objects, and no request to transcribe unpriced units.
        self.assertNotIn('"unit":', prompt)
        self.assertNotIn("every unit row you can read", prompt)


class UnitCurrencyAndSellerTest(unittest.TestCase):
    """Reader 2026-12-25: each row names its own currency and seller."""

    TEXT = (
        "| No. | TIPO | TOTAL M2 | PRECIO USD | STATUS |\n"
        "| 102 | 1 Bedroom | 48.67 | $209,088 Desarrollador | DISPONIBLE |\n"
        "| 103 | 1 Bedroom | 50.00 | $215,000 Desarrollador | DISPONIBLE |\n"
        "| 204 | 1 Bedroom | 48.67 | Reventa Mxn | $3,650,000 | DISPONIBLE |\n"
        "| 301 | 2 Bedroom | 66.80 | $326,177 | DISPONIBLE |\n"
        "| 302 | 2 Bedroom | 70.00 | $7,000,000 | DISPONIBLE |\n"
    )

    def _read(self, units, currency="USD"):
        result = {"currency": currency, "currency_quote": "PRECIO USD",
                  "units": units, "notes": "Mixed USD and MXN prices"}
        with mock.patch.object(price_sqm.currency_mod, "_load_rates",
                               return_value={"MXN": 20.0}):
            return price_sqm._apply_transcribed_units(
                result, source_text=self.TEXT, vision=False)

    def test_a_row_in_another_currency_is_converted_and_keeps_its_printed_figure(self):
        result = self._read([
            ["301", "2_bed", 326177, 66.8, "available", "USD", None],
            ["302", "2_bed", 7000000, 70.0, "available", "MXN", None],
        ])
        row = [u for u in result["units"] if u["unit"] == "302"][0]
        self.assertEqual(row["price"], 350000.0)
        self.assertEqual(row["printed_price"], 7000000)
        self.assertEqual(row["printed_currency"], "MXN")
        self.assertEqual(result["type_ranges"]["2_bed"]["max_price"], 350000.0)
        self.assertEqual(result["units_converted"], 1)
        self.assertEqual(result["currency"], "USD")

    def test_a_row_whose_currency_is_unknown_never_feeds_the_range(self):
        result = self._read([
            ["301", "2_bed", 326177, 66.8, "available", "USD", None],
            ["302", "2_bed", 7000000, 70.0, "available", "unknown", None],
        ])
        row = [u for u in result["units"] if u["unit"] == "302"][0]
        self.assertIsNone(row["price"])
        self.assertEqual(row["price_held"], "currency_unknown")
        self.assertEqual(result["type_ranges"]["2_bed"]["max_price"], 326177)
        self.assertEqual(result["type_ranges"]["2_bed"]["units_priced"], 1)

    def test_resale_rows_stay_out_of_the_developer_price(self):
        result = self._read([
            ["102", "1_bed", 209088, 48.67, "available", "USD", "developer"],
            ["103", "1_bed", 215000, 50.0, "available", "USD", "developer"],
            ["204", "1_bed", 3650000, 48.67, "available", "MXN", "resale"],
        ])
        one_bed = result["type_ranges"]["1_bed"]
        self.assertEqual((one_bed["min_price"], one_bed["max_price"]), (209088, 215000))
        self.assertEqual(one_bed["units_priced"], 2)
        self.assertTrue(4000 < result["price_per_sqm"]["1_bed"] < 4400)

    def test_a_list_of_only_resales_keeps_its_prices(self):
        rows = [{"unit": "204", "type": "1_bed", "price": 182500.0,
                 "area_m2": 48.67, "status": "available", "seller": "resale"}]
        self.assertEqual(price_sqm.type_ranges_from_units(rows)["1_bed"]["units_priced"], 1)

    def test_a_five_item_row_still_reads_without_currency_or_seller(self):
        row = price_sqm.normalize_unit_rows([["A1", "studio", 100000, 40, None]])[0]
        self.assertEqual(set(row), {"unit", "type", "price", "area_m2", "status"})

    def test_converted_units_keep_the_readers_currency_at_store_time(self):
        result = {"currency": "USD", "currency_basis": "inferred",
                  "units_converted": 1, "price_per_sqm": {"1_bed": 4300}}
        with mock.patch.object(price_sqm.extract_info, "get_extraction",
                               return_value={"data": {"currency": "MXN"}}):
            price_sqm.apply_reader_currency(result, "dev", "file")
        self.assertEqual(result["currency"], "USD")


class ExtractSizeRangeOnlyTest(unittest.TestCase):
    def test_table_path_does_not_call_llm(self):
        text = (
            "| Unit | Construction m2 | Price |\n"
            "|---|---:|---:|\n"
            "| A | 68 | $2,000,000 |\n"
            "| B | 92 | $3,000,000 |\n"
        )
        with mock.patch.object(price_sqm, "_call_llm_json") as call:
            result = price_sqm.extract_size_range_only("Test Dev", text)
        self.assertEqual(result, {"size_m2_min": 68, "size_m2_max": 92})
        call.assert_not_called()

    def test_inline_path_uses_small_surface_only_prompt(self):
        with mock.patch.object(
            price_sqm, "_call_llm_json",
            return_value={"size_m2_min": 68, "size_m2_max": 92}) as call:
            result = price_sqm.extract_size_range_only(
                "Test Dev", "68 m2 / 92 m2.",
            )
        self.assertEqual(result, {"size_m2_min": 68, "size_m2_max": 92})
        call.assert_called_once()
        self.assertNotIn("max_tokens", call.call_args.kwargs)
        self.assertIn("surface area", call.call_args.args[0])
        self.assertIn("0.092903", call.call_args.args[0])
        self.assertNotIn("price_per_sqm", call.call_args.args[0])

    def test_malformed_sqft_table_uses_llm_fallback_from_header_context(self):
        text = (
            "| 3 BEDROOMS | Apartment | Terrace sqft | Total sqft | Price sqft/USD | Status |\n"
            "|---|---|---:|---:|---:|---|\n"
            "| | 101 | 1382 | 138.1 | 1522 | $420,000 USD | SOLD |\n"
        )
        with mock.patch.object(
                price_sqm, "_call_llm_json",
                return_value={"size_m2_min": 141.4, "size_m2_max": 150.9}) as call:
            result = price_sqm.extract_size_range_only("Itza Selva", text)
        self.assertEqual(result, {"size_m2_min": 141.4, "size_m2_max": 150.9})
        call.assert_called_once()

    def test_size_evidence_in_price_list_does_not_mix_extra_documents(self):
        primary = (
            "Model A: 4596.19 ft² interiors, 1506.95 ft² terraces, "
            "6426.05 ft² total.\n"
            "Model B: 3584.38 ft² interiors, 1539.24 ft² terraces, "
            "5457.30 ft² Totals."
        )
        unrelated = "Lot 21: 958 m2 land area."
        with mock.patch.object(
                price_sqm, "_call_llm_json",
                return_value={"size_m2_min": 333.0, "size_m2_max": 1002.9}) as call:
            result = price_sqm.extract_size_range_only(
                "Palm Villas", primary, [unrelated],
            )
        self.assertEqual(result, {"size_m2_min": 507.0, "size_m2_max": 597.0})
        call.assert_not_called()

    def test_primary_table_wins_over_extra_table(self):
        primary = (
            "| Unit | Construction m2 | Price |\n"
            "|---|---:|---:|\n"
            "| A | 68 | $2,000,000 |\n"
            "| B | 92 | $3,000,000 |\n"
        )
        extra = (
            "| Unit | Construction m2 | Price |\n"
            "|---|---:|---:|\n"
            "| Lot | 1500 | $10,000,000 |\n"
        )
        self.assertEqual(
            price_sqm.extract_size_range_only("Primary", primary, [extra]),
            {"size_m2_min": 68, "size_m2_max": 92},
        )

    def test_header_only_size_context_keeps_real_price_sqm(self):
        result = {"price_per_sqm": {"general": 30000}, "notes": ""}
        out = price_sqm._reject_invented_psqm(
            result,
            "| Unit | M2 TOTAL | Precio |\n"
            "|---|---:|---:|\n"
            "| A | 68 | $2,000,000 |",
        )
        self.assertEqual(out["price_per_sqm"], {"general": 30000})

    def test_land_only_extra_document_is_not_used_for_size_fallback(self):
        with mock.patch.object(price_sqm, "_call_llm_json") as call:
            result = price_sqm.extract_size_range_only(
                "Lot Development", "Prices available on request.",
                ["Lot 21: 958 m2 land area."],
            )
        self.assertIsNone(result)
        call.assert_not_called()

    def test_extra_unit_document_can_supply_size_when_primary_has_none(self):
        with mock.patch.object(
                price_sqm, "_call_llm_json",
                return_value={"size_m2_min": 120, "size_m2_max": 150}) as call:
            result = price_sqm.extract_size_range_only(
                "Extra Specs", "Prices available on request.",
                ["Model A total 120 m2\nModel B total 150 m2"],
            )
        self.assertEqual(result, {"size_m2_min": 120, "size_m2_max": 150})
        call.assert_not_called()

    def test_unstructured_extra_document_is_not_sent_to_llm(self):
        with mock.patch.object(price_sqm, "_call_llm_json") as call:
            result = price_sqm.extract_size_range_only(
                "Unstructured Extra", "Prices available on request.",
                ["TYPOLOGIA: 1 REC 120 m2, 2 REC 150 m2"],
            )
        self.assertIsNone(result)
        call.assert_not_called()


class CallLlmJsonTest(unittest.TestCase):
    def test_no_retry_or_output_cap_on_finish_length(self):
        calls = []

        provider = mock.Mock(); provider.name = "commandcode"; provider.model = "deepseek"

        def fake_chat(*, messages, payload, timeout):
            calls.append(payload.get("max_tokens"))
            return ({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}, provider)

        with mock.patch("mcp_server.llm_chain.chat", side_effect=fake_chat), \
             mock.patch.object(config, "TEXT_API_KEY", "llm.env"):
            result = price_sqm._call_llm_json("prompt")
        self.assertIsNone(result)
        self.assertEqual(calls, [None])

    def test_truncation_is_reported_to_the_caller_only_on_request(self):
        provider = mock.Mock(); provider.name = "commandcode"; provider.model = "deepseek"

        def fake_chat(*, messages, payload, timeout):
            return ({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}, provider)

        with mock.patch("mcp_server.llm_chain.chat", side_effect=fake_chat), \
             mock.patch.object(config, "TEXT_API_KEY", "llm.env"):
            flag: dict = {}
            self.assertIsNone(
                price_sqm._call_llm_json("prompt", truncated=flag))
        self.assertEqual(flag, {"truncated": True})


class PriceDataBudgetTest(unittest.TestCase):
    """Truncated readings remain unresolved."""

    TEXT = (
        "PRICE LIST TULUM availability\n"
        + "".join(
            f"D{i} {60 + i} m2 ${2_000_000 + i * 1000:,} MXN DISPONIBLE\n"
            for i in range(1, 30)
        )
        + "prices in MXN"
    )

    def _truncated_chat(self, budgets):
        provider = mock.Mock()
        provider.name = "commandcode"
        provider.model = "deepseek"

        def fake_chat(*, messages, payload, timeout, **_metadata):
            budgets.append(payload.get("max_tokens"))
            return ({"choices": [{"message": {"content": ""},
                                  "finish_reason": "length"}]}, provider)

        return fake_chat

    def test_price_data_truncation_is_unread_without_retry(self):
        budgets: list[int] = []
        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(self.TEXT, encoding="utf-8")
            with mock.patch("mcp_server.llm_chain.chat",
                            side_effect=self._truncated_chat(budgets)), \
                 mock.patch.object(config, "TEXT_API_KEY", "llm.env"):
                result = price_sqm.extract_price_data("Tulum Dev", str(pl), [])

        self.assertEqual(budgets, [None])
        self.assertIsNotNone(result)
        self.assertIn(price_sqm.UNITS_TRUNCATED_MARKER, result["notes"])
        # No per-m² figure from a partial answer, and no "no price" claim.
        self.assertEqual(result["price_per_sqm"], {})
        self.assertIsNone(result["price_range"])

    def test_truncated_read_does_not_route_to_the_vision_fallback(self):
        truncated = {
            "price_range": None, "currency": None, "price_per_sqm": {},
            "units": [],
            "notes": f"{price_sqm.UNITS_TRUNCATED_MARKER}: answer truncated",
        }
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("x" * 60, encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(price_sqm, "extract_price_data",
                                   return_value=dict(truncated)), \
                 mock.patch.object(price_sqm, "_extract_price_data_via_vision") as vision:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Tulum Dev", "tulum-dev", str(txt), [], pdf_path=str(pdf))
        vision.assert_not_called()
        self.assertIn(price_sqm.UNITS_TRUNCATED_MARKER, result["notes"])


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
            txt.write_text("PRICE LIST 68 m2 $2,000,000 MXN with lots of data and details",
                           encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(
                price_sqm, "extract_price_data",
                return_value={"price_range": "x", "currency": "MXN",
                              "units": [
                                  ["A", "1_bed", 2_000_000, 80, "available"]
                              ],
                              "price_per_sqm": {"1_bed": 25000},
                              "notes": ""}), \
                 mock.patch.object(price_sqm, "_extract_price_data_via_vision") as m:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Test Dev", "dev", str(txt), [], pdf_path=str(pdf))
        self.assertIsNotNone(result)
        m.assert_not_called()

    def test_failed_text_answer_does_not_fall_back_to_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "price_list.txt"
            txt.write_text("Disponibilidad\nMaster Plan\nFase 1 Entrega otoño 2027",
                           encoding="utf-8")
            pdf = Path(tmp) / "price_list.pdf"
            pdf.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.object(
                price_sqm, "extract_price_data",
                return_value=None) as text, \
                 mock.patch.object(
                     price_sqm, "_extract_price_data_via_vision",
                     return_value={"price_range": "2,000,000 - 3,000,000 MXN",
                                   "currency": "MXN",
                                   "price_per_sqm": {"general": 30000},
                                   "notes": "vision"}) as vision:
                result = price_sqm._extract_price_sqm_with_fallback(
                    "Test Dev", "dev", str(txt), [], pdf_path=str(pdf))
        self.assertIsNone(result)
        text.assert_called_once()
        vision.assert_not_called()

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


class PriceSqmFromUnitsTest(unittest.TestCase):
    """The pure arithmetic: median of list price / total area per type."""

    def test_median_per_type_excludes_sold_reserved_and_unusable_rows(self):
        units = [
            {"type": "2_bed", "price": 2_000_000, "area_m2": 100,
             "status": "available"},
            {"type": "2_bed", "price": 2_200_000, "area_m2": 100, "status": None},
            {"type": "2_bed", "price": 2_400_000, "area_m2": 100,
             "status": "reserved"},
            {"type": "1_bed", "price": 1_500_000, "area_m2": 75},
            {"type": "1_bed", "price": 1_600_000, "area_m2": 80, "status": "sold"},
            {"type": None, "price": 2_000_000, "area_m2": 100},
            {"type": "general", "price": 2_000_000, "area_m2": 100},
            {"type": "studio", "price": 0, "area_m2": 100},
            {"type": "studio", "price": 1_000_000, "area_m2": 0},
            {"type": "studio", "price": 1_000_000},
        ]

        values, counts = price_sqm.price_sqm_from_units(units)

        self.assertEqual(values, {"2_bed": 21000.0, "1_bed": 20000.0})
        self.assertEqual(counts, {"2_bed": 2, "1_bed": 1})

    def test_implausible_magnitude_is_dropped(self):
        values, counts = price_sqm.price_sqm_from_units([
            {"type": "villa", "price": 100_000_000, "area_m2": 100},  # 1,000,000/m²
            {"type": "studio", "price": 50_000_000, "area_m2": 100},  # 500,000/m²
            {"type": "studio", "price": 2_000_000, "area_m2": 100},   # 20,000/m²
        ])

        self.assertEqual(values, {"studio": 20000.0})
        self.assertEqual(counts, {"studio": 1})

    def test_formatted_strings_and_price_1_bed_alias(self):
        values, counts = price_sqm.price_sqm_from_units([
            {"type": "price_1_bed", "price": "2,400,000", "area_m2": "120,0"},
            {"type": "1 bedroom", "price": 2_200_000, "area_m2": 110},
        ])

        self.assertEqual(values, {"1_bed": 20000.0})
        self.assertEqual(counts, {"1_bed": 2})


class TranscribedUnitTextPathTest(unittest.TestCase):
    """The text path transcribes rows and computes the median here.

    The host model chain is mocked at `llm_chain.chat`; the `requests.post`
    guard makes a live call fail loudly instead of reaching a provider.
    """

    def setUp(self):
        self._http_calls = []
        patcher = mock.patch("mcp_server.llm_chain.requests.post",
                             side_effect=self._record_http_call)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _record_http_call(self, *args, **kwargs):
        self._http_calls.append((args, kwargs))
        raise AssertionError("test made a live HTTP call")

    def tearDown(self):
        self.assertEqual(
            self._http_calls, [],
            "test reached requests.post; mock mcp_server.llm_chain.chat instead",
        )

    @staticmethod
    def _answer(payload):
        provider = mock.Mock(); provider.name = "test"; provider.model = "test"
        return ({"choices": [{"message": {"content": json.dumps(payload)},
                              "finish_reason": "stop"}]}, provider)

    def _extract(self, text, payload):
        with tempfile.TemporaryDirectory() as tmp:
            pl = Path(tmp) / "price_list.txt"
            pl.write_text(text, encoding="utf-8")
            with mock.patch("mcp_server.llm_chain.chat",
                            side_effect=lambda **_: self._answer(payload)), \
                 mock.patch.object(config, "TEXT_API_KEY", "llm.env"):
                return price_sqm.extract_price_data("Test Dev", str(pl), [])

    def test_units_absent_from_the_text_are_dropped(self):
        text = (
            "PRICE LIST TULUM availability\n"
            "A101 1 rec 85 m2 $3,400,000 MXN DISPONIBLE\n"
            "B202 2 rec 120 m2 $4,800,000 MXN DISPONIBLE\n"
            "Prices in MXN, delivery 2027.\n"
        )
        payload = {
            "price_range": "3,400,000 - 4,800,000 MXN",
            "currency": "MXN",
            "units": [
                {"unit": "A101", "type": "1_bed", "price": 3_400_000,
                 "area_m2": 85, "status": "available"},
                {"unit": "B202", "type": "2_bed", "price": 4_800_000,
                 "area_m2": 120, "status": "available"},
                # Neither the price nor the area is in the document.
                {"unit": "C303", "type": "3_bed", "price": 5_200_000,
                 "area_m2": 130, "status": "available"},
                # The price is real; the area is not.
                {"unit": "D404", "type": "villa", "price": 3_400_000,
                 "area_m2": 400, "status": "available"},
            ],
            "notes": "transcribed",
        }

        result = self._extract(text, payload)

        self.assertEqual(
            result["price_per_sqm"], {"1_bed": 40000.0, "2_bed": 40000.0})
        # D404's price is printed, its area is not: the row stays for the price
        # range with a null area, and cannot produce a price per m².
        self.assertEqual(
            [u["unit"] for u in result["units"]], ["A101", "B202", "D404"])
        self.assertIsNone(result["units"][2]["area_m2"])
        self.assertEqual(result["type_ranges"]["villa"]["min_price"], 3_400_000)
        self.assertIsNone(result["type_ranges"]["villa"]["min_price_size_m2"])
        self.assertIn("computed from units: 1_bed=1, 2_bed=1", result["notes"])

    def test_model_medians_are_not_overridden_by_markdown_table(self):
        payload = {
            "price_range": "175,000 - 512,000 MXN",
            "currency": "MXN",
            "units": [
                {"unit": "101", "type": "1_bed", "price": 175000,
                 "area_m2": 59, "status": "available"},
                {"unit": "201", "type": "2_bed", "price": 285000,
                 "area_m2": 85, "status": "available"},
            ],
            "notes": "transcribed",
        }

        result = self._extract(ExtractPriceDataTest.POLO_STYLE_TABLE, payload)

        # The model's rows give 1_bed 2,966.10 and 2_bed 3,352.94; a markdown
        # table's columns must not replace the model's amounts or currency.
        self.assertEqual(result["price_per_sqm"], {
            "1_bed": 2966.1, "2_bed": 3352.94,
        })
        self.assertEqual(result["currency"], "MXN")
        self.assertEqual(result["price_range"], "175,000 - 512,000 MXN")
        self.assertIn("computed from units", result["notes"])
        self.assertNotIn("deterministic markdown", result["notes"])

    def test_single_currency_model_reading_keeps_currency_and_numeric_checks(self):
        text = (
            "PRICE LIST TULUM availability\n"
            "D1 1 rec 68 m2 $2,000,000 MXN DISPONIBLE\n"
            "D2 2 rec 90 m2 $3,000,000 MXN DISPONIBLE\n"
            "Prices in MXN.\n"
        )
        payload = {
            "price_range": "2,000,000 - 3,000,000 MXN",
            "currency": "MXN",
            "currency_quote": "Prices in MXN.",
            "units": [
                {"unit": "D1", "type": "1_bed", "price": 2_000_000,
                 "area_m2": 68, "status": "available"},
                {"unit": "D2", "type": "2_bed", "price": 3_000_000,
                 "area_m2": 90, "status": "available"},
                # Not in the source text: the numeric presence check drops it.
                {"unit": "D3", "type": "3_bed", "price": 8_888_888,
                 "area_m2": 120, "status": "available"},
            ],
            "notes": "transcribed",
        }

        result = self._extract(text, payload)

        self.assertEqual(result["currency"], "MXN")
        self.assertEqual(result["price_range"], "2,000,000 - 3,000,000 MXN")
        self.assertEqual(result["price_per_sqm"], {
            "1_bed": 29411.76, "2_bed": 33333.33,
        })
        self.assertNotIn("3_bed", result["price_per_sqm"])
        self.assertEqual([u["unit"] for u in result["units"]], ["D1", "D2"])

    def test_legacy_answer_without_units_stores_no_per_sqm(self):
        text = (
            "PRICE LIST TULUM availability\n"
            "D1 68 m2 2,000,000 MXN DISPONIBLE\n"
            "D2 90 m2 3,000,000 MXN DISPONIBLE\n"
            "Prices in MXN, delivery 2027.\n"
        )
        payload = {
            "price_range": "2,000,000 - 3,000,000 MXN",
            "currency": "MXN",
            "price_per_sqm": {"1_bed": 3368, "2_bed": 9999},
            "notes": "model estimate",
        }

        result = self._extract(text, payload)

        self.assertEqual(result["price_per_sqm"], {})
        self.assertIn("no unit rows", result["notes"])


class VisionTranscribedUnitsTest(unittest.TestCase):
    """The vision path computes the same median from transcribed rows."""

    def test_image_answer_computes_median_from_units(self):
        answer = {
            "price_range": "3,000,000 - 4,000,000 MXN",
            "currency": "MXN",
            "units": [
                {"unit": "A", "type": "2_bed", "price": 3_000_000,
                 "area_m2": 100, "status": "available"},
                {"unit": "B", "type": "2_bed", "price": 4_000_000,
                 "area_m2": 100, "status": "available"},
                {"unit": "C", "type": "2_bed", "price": 2_000_000,
                 "area_m2": 100, "status": "sold"},
            ],
            "notes": "read from the page",
        }
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "price_list.png"
            # A PNG signature is enough: the data URL is typed from the bytes.
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"fake page bytes")
            with mock.patch.object(price_sqm.config, "VISION_API_KEY", "k"), \
                 mock.patch.object(price_sqm.extractor, "chat_completion",
                                   return_value=(json.dumps(answer), "stop")):
                result = price_sqm._extract_price_data_from_image("Dev", image)

        self.assertEqual(result["price_per_sqm"], {"2_bed": 35000.0})
        self.assertIn("computed from units (vision): 2_bed=2", result["notes"])


class PricePromptContractTest(unittest.TestCase):
    """The prompts ask for unit rows; they no longer ask for arithmetic."""

    def _assert_contract(self, prompt):
        self.assertIn('"units"', prompt)
        self.assertIn("area_m2", prompt)
        self.assertIn("status", prompt)
        self.assertNotIn("price_per_sqm", prompt)
        self.assertNotIn("PRICE PER SQUARE METER", prompt)
        self.assertNotIn("Compute it yourself", prompt)

    def test_text_prompt_requests_unit_rows(self):
        self._assert_contract(price_sqm.PRICE_DATA_PROMPT)

    def test_vision_prompt_requests_unit_rows(self):
        self._assert_contract(price_sqm._VISION_PRICE_DATA_PROMPT)


if __name__ == "__main__":
    unittest.main()
