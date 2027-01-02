# -*- coding: utf-8 -*-
"""Tests for `price_sqm.current_prices` — the one served price of a development.

Plan §3: a development's price comes from its newest current price list, and
from nothing else. These tests pin the rules the projection must hold:

  * newest list wins by the printed date, else by first appearance;
  * a per-part list and a whole-development list stand side by side, and a
    strictly newer whole-development list supersedes the parts;
  * a removed document's row is never served, a legacy row without the reader
    envelope never is, and a brochure never states a price;
  * an availability map is a price candidate when it prints unit prices, and
    its unit statuses override a priced list's units when it is newer;
  * the 90-day stale flag and the dated notice;
  * no current list means no price at all (never an older list's figure);
  * a list is never preferred for its currency;
  * the converted counterpart figures, and a missing rate file that leaves them
    null without failing the read.
"""
import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from mcp_server import config, currency, db, price_sqm

TODAY = date(2026, 12, 18)


def _make_temp_db() -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    path = Path(tmp.name)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    return path


class _WithDb(unittest.TestCase):
    def setUp(self):
        self._path = _make_temp_db()
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._patcher = mock.patch.object(db, "get_conn", return_value=self._conn)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        db.init_db()

        # A deterministic rate cache: one file for every test, so a converted
        # figure never depends on the host's live rates.
        self.rates = self._path.with_suffix(".rates.json")
        self.rates.write_text(json.dumps({
            "base": "USD", "last_updated": "2026-12-01T00:00:00",
            "rates": {"MXN": 20.0, "USD": 1.0},
        }), encoding="utf-8")
        self._rates_patcher = mock.patch.object(
            config, "EXCHANGE_RATES_FILE", self.rates)
        self._rates_patcher.start()
        self.addCleanup(self._rates_patcher.stop)

    def tearDown(self):
        self._conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self._path) + suffix).unlink(missing_ok=True)
        self.rates.unlink(missing_ok=True)

    # -- fixtures -----------------------------------------------------------

    def _doc(self, fid: str, *, doc_type: str = "price_list",
             created_at: str = "2026-11-01 00:00:00",
             modified_time: str = "2026-11-01T00:00:00Z",
             relevance: str | None = None,
             override: str | None = None, slug: str = "dev") -> None:
        db.upsert_document({
            "dev_slug": slug, "drive_file_id": fid,
            "drive_name": f"{fid}.pdf", "doc_type": doc_type,
            "md5": f"md5-{fid}", "modified_time": modified_time,
            "local_path": f"docs/{fid}.pdf",
            "text_path": f"docs/{fid}.txt", "text_chars": 100,
        })
        # `upsert_document` stamps `created_at` with the wall clock; the
        # first-appearance fallback needs a date this test controls.
        self._conn.execute(
            "UPDATE documents SET created_at = ? WHERE dev_slug = ? AND drive_file_id = ?",
            (created_at, slug, fid),
        )
        if relevance is not None:
            db.update_document_relevance(slug, fid, relevance)
        if override is not None:
            self._conn.execute(
                """UPDATE documents SET doc_type_override = ?
                    WHERE dev_slug = ? AND drive_file_id = ?""",
                (override, slug, fid),
            )
        self._conn.commit()

    @staticmethod
    def _type(low, high, size_low, size_high, *, units=1,
              label="2 Bedroom") -> dict:
        return {
            "min_price": low, "min_price_unit": label,
            "min_price_size_m2": size_low,
            "max_price": high, "max_price_unit": label,
            "max_price_size_m2": size_high,
            "size_min_m2": size_low, "size_max_m2": size_high,
            "units_priced": units,
        }

    def _envelope(self, *, as_of="2026-11-01", scope=None, currency_code="USD",
                  types=None, reader=True, discounts=None) -> dict:
        return {
            "as_of": as_of, "as_of_quote": as_of,
            "scope": scope, "scope_quote": scope,
            "currency": currency_code, "currency_basis": "printed",
            "input": "text", "discounts": discounts or [],
            "reader": (f"text@{price_sqm.PRICE_READER_VERSION}" if reader else None),
            "types": types if types is not None else {
                "2_bed": self._type(500_000, 600_000, 100, 120),
            },
        }

    def _row(self, fid: str, envelope: dict, *, currency_code="USD",
             slug: str = "dev", units: list | None = None, **doc) -> None:
        self._doc(fid, slug=slug, **doc)
        db.upsert_price_sqm(
            slug, fid, envelope.get("currency") or currency_code,
            {}, source_md5=f"md5-{fid}",
            type_ranges_json=json.dumps(envelope),
            units_json=json.dumps(units) if units is not None else None,
        )

    def _served(self, slug="dev", today=TODAY) -> dict:
        return price_sqm.current_prices(slug, today=today)


class WorkspacePricesTest(_WithDb):
    def test_only_same_sheet_revision_can_supply_price_history_or_inventory(self):
        stamp = "2026-11-01T00:00:00Z"
        self._row("sheet", self._envelope(), units=[
            dict(unit="101", type="2_bed", status="available", price=500000, size_m2=100)])
        self._conn.execute("""UPDATE documents SET md5=NULL,
            mime_type='application/vnd.google-apps.spreadsheet', extracted_at='2026-11-05'""")
        self._conn.execute("UPDATE price_sqm SET source_md5=NULL, updated_at='2026-11-06'")
        db.capture_price_sqm_history("dev", "Dev", "sheet", None, None, "USD", {},
                                     captured_at="2026-11-06")

        def assert_served(expected):
            for history in (True, False):
                self.assertEqual(bool(db.price_sqm_candidates("dev", history=history)), expected)
            prices, inventory = price_sqm.listing_prices("dev", today=TODAY)
            self.assertEqual(bool(prices["price"]), expected)
            self.assertEqual(bool(inventory), expected)

        assert_served(False)
        for table in ("price_sqm", "price_sqm_history"):
            self._conn.execute(f"UPDATE {table} SET source_md5=?", (stamp,))
        assert_served(True)
        self._doc("copy", modified_time=stamp)
        self._conn.execute("""UPDATE documents SET md5=NULL,
            mime_type='application/vnd.google-apps.spreadsheet' WHERE drive_file_id='copy'""")
        self._conn.execute("UPDATE documents SET modified_time='2026-11-02' WHERE drive_file_id='sheet'")
        assert_served(False)
        self._conn.execute("UPDATE documents SET modified_time=?, publicly_shareable=0", (stamp,))
        assert_served(False)
        self.assertEqual(self._conn.execute("SELECT count(*) FROM price_sqm_history").fetchone()[0], 1)


class CurrencyContradictionTest(_WithDb):
    def test_quote_naming_only_the_other_currency_withholds_the_price(self):
        envelope = self._envelope(currency_code="MXN")
        envelope["currency_quote"] = "5,000 USD"
        self._row("list", envelope)
        served = self._served()
        self.assertEqual(served["groups"], [])
        self.assertEqual(served["blocked"][0]["reason"], "currency_contradicts_quote")

    def test_quote_without_a_currency_word_is_not_a_contradiction(self):
        envelope = self._envelope(currency_code="USD")
        envelope["currency_quote"] = "TIPO DE CAMBIO TOPADO EN $18.0"
        self._row("list", envelope)
        self.assertEqual(len(self._served()["groups"]), 1)


class NewestListWinsTest(_WithDb):
    def test_the_newest_printed_date_wins(self):
        self._row("old", self._envelope(as_of="2026-01-10"),
                  created_at="2026-11-01 00:00:00", modified_time="2026-11-01T00:00:00Z")
        self._row("new", self._envelope(
            as_of="2026-11-10",
            types={"2_bed": self._type(700_000, 800_000, 100, 120)}),
            created_at="2026-12-01 00:00:00", modified_time="2026-12-01T00:00:00Z")

        served = self._served()
        self.assertEqual(served["price"]["min_price"], 700_000)
        self.assertEqual(served["as_of"], "2026-11-10")
        self.assertEqual(len(served["groups"]), 1)
        self.assertEqual(served["groups"][0]["source"]["drive_file_id"], "new")

    def test_drive_modified_time_dates_a_list_that_prints_no_date(self):
        # Owner decision 2026-12-19: the Drive date (when the developer last
        # updated the file) dates an undated list, not our crawl date.
        self._row("undated", self._envelope(as_of=None),
                  created_at="2026-08-12 00:00:00",
                  modified_time="2026-11-01T10:00:00Z")
        self._row("printed", self._envelope(
            as_of="2026-10-01",
            types={"2_bed": self._type(700_000, 800_000, 100, 120)}),
            created_at="2026-10-05 00:00:00", modified_time="2026-10-05T00:00:00Z")

        served = self._served()
        self.assertEqual(served["groups"][0]["source"]["drive_file_id"], "undated")
        self.assertEqual(served["groups"][0]["date_basis"], "drive_modified")
        self.assertEqual(served["as_of"], "2026-11-01")

    def test_reupload_copy_does_not_make_old_bytes_newer_than_a_valid_list(self):
        self._row("original", self._envelope(as_of=None),
                  created_at="2026-10-01 00:00:00",
                  modified_time="2026-10-01T00:00:00Z")
        self._row("reupload", self._envelope(
            as_of=None,
            types={"2_bed": self._type(500_000, 600_000, 100, 120)}),
            created_at="2026-12-01 00:00:00",
            modified_time="2026-12-01T00:00:00Z")
        self._row("november", self._envelope(
            as_of="2026-11-15",
            types={"2_bed": self._type(700_000, 800_000, 100, 120)}),
            created_at="2026-11-15 00:00:00",
            modified_time="2026-11-15T00:00:00Z")
        self._conn.execute(
            "UPDATE documents SET md5='same-current-bytes' "
            "WHERE drive_file_id IN ('original','reupload')"
        )
        self._conn.execute(
            "UPDATE price_sqm SET source_md5='same-current-bytes' "
            "WHERE drive_file_id IN ('original','reupload')"
        )
        self._conn.commit()

        served = self._served()
        self.assertEqual(served["groups"][0]["source"]["drive_file_id"], "november")
        self.assertEqual(served["price"]["min_price"], 700_000)
        self.assertEqual(served["as_of"], "2026-11-15")

    def test_removed_original_manifest_dates_only_identical_current_bytes(self):
        db.insert_development({"slug": "dev", "name": "Fixture"},
                              lifecycle_state="active", canonical_source="test")
        self._row("copy", self._envelope(as_of=None),
                  modified_time="2026-12-01T00:00:00Z")
        manifest = [
            {"drive_file_id": "removed", "md5": "md5-copy", "doc_type": "price_list",
             "modified_time": "2026-04-22T19:25:32.000Z", "publicly_shareable": 1},
            {"drive_file_id": "different", "md5": "other", "doc_type": "price_list",
             "modified_time": "2025-01-01T00:00:00Z", "publicly_shareable": 1},
        ]
        db.save_publication_draft(
            "dev", "mcp", generated_payload={"_source_manifest": manifest},
            overrides={}, effective_payload={}, validation_result={}, content_hash="fixture")
        group = self._served()["groups"][0]
        self.assertEqual(group["as_of"], "2026-04-22")
        self.assertTrue(group["stale"])
        self.assertEqual(group["source"]["drive_file_id"], "copy")
        self._conn.execute("DELETE FROM documents WHERE drive_file_id='copy'")
        self.assertFalse(self._served()["groups"])

    def test_identical_undated_copies_keep_original_date_and_stale_notice(self):
        self._row("original", self._envelope(as_of=None),
                  created_at="2026-10-01 00:00:00",
                  modified_time="2026-10-01T00:00:00Z")
        self._row("reupload", self._envelope(as_of=None),
                  created_at="2026-12-01 00:00:00",
                  modified_time="2026-12-01T00:00:00Z")
        self._conn.execute(
            "UPDATE documents SET md5='same-current-bytes' "
            "WHERE drive_file_id IN ('original','reupload')"
        )
        self._conn.execute(
            "UPDATE price_sqm SET source_md5='same-current-bytes' "
            "WHERE drive_file_id IN ('original','reupload')"
        )
        self._conn.commit()

        today = date(2027, 1, 5)
        served = self._served(today=today)
        self.assertEqual(served["groups"][0]["date_basis"], "drive_modified")
        self.assertEqual(served["as_of"], "2026-10-01")
        self.assertTrue(served["stale"])
        self.assertEqual(served["groups"][0]["notice"], {
            "en": "Prices as of 2026-10-01; may have changed",
            "es": "Precios a 2026-10-01; pueden haber cambiado",
        })

    def test_identical_copies_do_not_replace_the_printed_date(self):
        self._row("original", self._envelope(as_of="2026-11-10"),
                  created_at="2026-10-01 00:00:00",
                  modified_time="2026-10-01T00:00:00Z")
        self._row("reupload", self._envelope(as_of="2026-11-10"),
                  created_at="2026-12-01 00:00:00",
                  modified_time="2026-12-01T00:00:00Z")
        self._conn.execute(
            "UPDATE documents SET md5='same-current-bytes' "
            "WHERE drive_file_id IN ('original','reupload')"
        )
        self._conn.execute(
            "UPDATE price_sqm SET source_md5='same-current-bytes' "
            "WHERE drive_file_id IN ('original','reupload')"
        )
        self._conn.commit()

        served = self._served()
        self.assertEqual(served["as_of"], "2026-11-10")
        self.assertEqual(served["groups"][0]["date_basis"], "printed")
        self.assertFalse(served["stale"])

    def test_first_appearance_when_drive_gives_no_date(self):
        self._row("undated", self._envelope(as_of=None),
                  created_at="2026-11-01 00:00:00", modified_time=None)
        served = self._served()
        self.assertEqual(served["groups"][0]["date_basis"], "first_seen")
        self.assertEqual(served["as_of"], "2026-11-01")

    def test_a_list_is_never_preferred_for_its_currency(self):
        self._row("usd", self._envelope(as_of="2026-10-01", currency_code="USD"),
                  created_at="2026-10-01 00:00:00")
        self._row("mxn", self._envelope(
            as_of="2026-11-15", currency_code="MXN",
            types={"2_bed": self._type(9_000_000, 10_000_000, 100, 120)}),
            created_at="2026-11-15 00:00:00")

        served = self._served()
        # The newer MXN sheet wins; the USD sheet is not preferred for being
        # USD (the old `_ordered_rows`/`merge_rows` behaviour).
        self.assertEqual(served["currency"], "MXN")
        self.assertEqual(served["price"]["min_price"], 9_000_000)


class ScopesTest(_WithDb):
    """aurora-towers publishes one sheet per tower, then a whole-project one."""

    def _towers(self):
        self._row("luna", self._envelope(
            as_of="2026-11-01", scope="Torre Luna",
            types={"2_bed": self._type(4_000_000, 5_000_000, 90, 110)}),
            created_at="2026-11-01 00:00:00", currency_code="MXN")
        self._row("sol", self._envelope(
            as_of="2026-11-05", scope="Torre Sol",
            types={"2_bed": self._type(5_000_000, 6_000_000, 95, 115)}),
            created_at="2026-11-05 00:00:00", currency_code="MXN")

    def test_two_scopes_stand_side_by_side(self):
        self._towers()
        served = self._served()
        self.assertEqual([g["scope"] for g in served["groups"]],
                         ["Torre Sol", "Torre Luna"])
        self.assertEqual(len(served["groups"]), 2)
        self.assertEqual(served["price"]["min_price"], 4_000_000)
        self.assertEqual(served["price"]["max_price"], 6_000_000)
        self.assertEqual(served["superseded"], [])

    def test_a_strictly_newer_whole_development_list_supersedes_the_parts(self):
        self._towers()
        self._row("all", self._envelope(
            as_of="2026-11-20",
            types={"2_bed": self._type(7_000_000, 8_000_000, 100, 130)}),
            created_at="2026-11-20 00:00:00", currency_code="MXN")

        served = self._served()
        self.assertEqual(len(served["groups"]), 1)
        self.assertIsNone(served["groups"][0]["scope"])
        self.assertEqual(served["price"]["min_price"], 7_000_000)
        self.assertEqual(
            sorted(s["scope"] for s in served["superseded"]),
            ["Torre Luna", "Torre Sol"],
        )

    def test_an_older_whole_development_list_does_not_override_a_newer_part(self):
        self._towers()
        self._row("all", self._envelope(
            as_of="2026-11-03",
            types={"2_bed": self._type(1, 2, 100, 130)}),
            created_at="2026-11-03 00:00:00", currency_code="MXN")

        served = self._served()
        scopes = sorted(str(g["scope"]) for g in served["groups"])
        self.assertEqual(scopes, ["None", "Torre Sol"])
        # The older whole-project sheet is not newer than every part, so it
        # stands beside the part it indeed supersedes (Torre Luna, 11-01).
        self.assertEqual([s["scope"] for s in served["superseded"]], ["Torre Luna"])


class NeverServedTest(_WithDb):
    def test_a_removed_documents_row_is_never_served(self):
        self._row("gone", self._envelope(as_of="2026-11-10"))
        self._doc("kept", created_at="2026-11-01 00:00:00")
        # The document is deleted from Drive; `remove_document` drops the row.
        db.remove_document("dev", "gone")

        self.assertEqual(db.get_price_sqm_for_dev("dev"), [])
        served = self._served()
        self.assertIsNone(served["price"])
        self.assertEqual(served["reason"], "no current price list")

    def test_an_orphan_row_from_an_older_database_is_never_served(self):
        # A row written before `remove_document` deleted current rows: its
        # document is gone, so it is not evidence and cannot be served.
        self._conn.execute(
            """INSERT INTO price_sqm (dev_slug, drive_file_id, currency,
                                      type_ranges_json, created_at, updated_at)
               VALUES (?,?,?,?,?,?)""",
            ("dev", "orphan", "USD",
             json.dumps(self._envelope(as_of="2026-12-01")),
             "2026-12-01 00:00:00", "2026-12-01 00:00:00"),
        )
        self._conn.commit()
        self.assertEqual(len(db.get_price_sqm_for_dev("dev")), 1)
        self.assertIsNone(self._served()["price"])

    def test_a_legacy_row_without_the_reader_envelope_is_never_served(self):
        db.upsert_document({
            "dev_slug": "dev", "drive_file_id": "legacy",
            "drive_name": "legacy.pdf", "doc_type": "price_list",
            "md5": "md5-legacy", "modified_time": "2026-11-01T00:00:00Z",
        })
        db.upsert_price_sqm("dev", "legacy", "USD",
                            {"2_bed": 50_000}, type_ranges_json=None)
        self.assertIsNone(self._served()["price"])

        # An envelope written by the old flat reader says nothing about what it
        # covered or when the sheet was printed, so it is not current evidence.
        self._conn.execute(
            "UPDATE price_sqm SET type_ranges_json = ? WHERE dev_slug='dev' AND drive_file_id='legacy'",
            (json.dumps({"types": {"2_bed": {"min_price": 1}}}),),
        )
        self._conn.commit()
        self.assertIsNone(self._served()["price"])

    def test_a_brochure_is_not_a_price_list(self):
        self._row("brochure", self._envelope(as_of="2026-11-10"),
                  doc_type="brochure", created_at="2026-11-10 00:00:00")
        self.assertIsNone(self._served()["price"])

    def test_a_manual_type_override_is_what_counts(self):
        self._row("map", self._envelope(as_of="2026-11-10"),
                  doc_type="price_list", created_at="2026-11-10 00:00:00")
        # The file is a brochure a person knows to skip: the override, not the
        # classifier's first guess, decides whether it can state a price.
        self._conn.execute(
            """UPDATE documents SET doc_type_override = 'brochure'
                WHERE dev_slug = 'dev' AND drive_file_id = 'map'""")
        self._conn.commit()
        self.assertIsNone(self._served()["price"])
        self._conn.execute(
            """UPDATE documents SET doc_type_override = 'price_list'
                WHERE dev_slug = 'dev' AND drive_file_id = 'map'""")
        self._conn.commit()
        self.assertEqual(self._served()["price"]["min_price"], 500_000)

    def test_a_mismatch_document_is_not_served(self):
        self._row("wrong", self._envelope(as_of="2026-11-10"),
                  created_at="2026-11-10 00:00:00", relevance="mismatch")
        self.assertIsNone(self._served()["price"])

    def test_with_no_current_list_there_is_no_price_at_all(self):
        served = self._served()
        self.assertIsNone(served["price"])
        self.assertEqual(served["reason"], "no current price list")
        self.assertEqual(served["groups"], [])
        self.assertIsNone(served["as_of"])


class ReviewedReadingSuppressionTest(_WithDb):
    """A reviewed corrupt reading is withheld by source hash, never replaced."""

    def _old_and_bad(self):
        self._row("old", self._envelope(
            as_of="2026-11-01", currency_code="MXN",
            types={"2_bed": self._type(4_000_000, 5_000_000, 90, 110)}),
            created_at="2026-11-01 00:00:00", currency_code="MXN")
        self._row("bad", self._envelope(
            as_of="2026-11-10", currency_code="USD",
            types={"2_bed": self._type(2_735_000, 6_054_000, 38.2, 82.0)}),
            created_at="2026-11-10 00:00:00", currency_code="USD")

    def test_suppressed_newest_reading_withholds_price_without_fallback(self):
        self._old_and_bad()
        db.capture_price_sqm_history(
            "dev", "Dev", "bad", zone="Tulum", location="Centro",
            currency="USD", values={"2_bed": 50_000},
            size_m2_min=38.2, size_m2_max=82.0,
            captured_at="2026-11-10T00:00:00+00:00",
        )
        history_before = [dict(r) for r in self._conn.execute(
            "SELECT * FROM price_sqm_history WHERE dev_slug='dev' ORDER BY id")]
        row_before = db.get_price_sqm("dev", "bad")

        result = price_sqm.suppress_price_reading(
            "dev", "bad", "md5-bad",
            reason="reviewed corrupt currency reading", actor="tester",
        )
        self.assertTrue(result["suppressed"])

        # The stored reading and its history stay intact; only serving blocks.
        self.assertEqual(db.get_price_sqm("dev", "bad"), row_before)
        history_after = [dict(r) for r in self._conn.execute(
            "SELECT * FROM price_sqm_history WHERE dev_slug='dev' ORDER BY id")]
        self.assertEqual(history_before, history_after)
        self.assertEqual(self._conn.execute(
            "SELECT quote(relevance) FROM documents WHERE dev_slug='dev' AND drive_file_id='bad'"
        ).fetchone()[0], "NULL")

        served = self._served()
        self.assertIsNone(served["price"])
        self.assertEqual(served["groups"], [])
        self.assertTrue(served["reason"].startswith("price reading suppressed:"))
        self.assertNotEqual(served["reason"], "no current price list")
        self.assertIn("reviewed corrupt currency reading", served["reason"])
        self.assertEqual([item["drive_file_id"] for item in served["blocked"]],
                         ["bad"])
        self.assertEqual(served["blocked"][0]["source_md5"], "md5-bad")
        self.assertEqual(price_sqm.current_rows("dev", today=TODAY), [])

        columns = price_sqm.current_columns("dev", today=TODAY)
        self.assertEqual(columns["values"], {})
        self.assertIsNone(columns["currency"])
        self.assertIn("price reading suppressed", columns["reason"])
        self.assertEqual([item["drive_file_id"] for item in columns["blocked"]],
                         ["bad"])

    def test_suppression_is_source_hash_bound_and_reversible(self):
        self._row("bad", self._envelope(
            as_of="2026-11-10", currency_code="USD",
            types={"2_bed": self._type(2_735_000, 6_054_000, 38.2, 82.0)}),
            created_at="2026-11-10 00:00:00")
        with self.assertRaises(ValueError):
            price_sqm.suppress_price_reading(
                "dev", "bad", "different-hash", reason="reviewed corrupt")
        price_sqm.suppress_price_reading(
            "dev", "bad", "md5-bad", reason="reviewed corrupt")
        self.assertIsNone(self._served()["price"])

        # The corrected reading is eligible only for the matching document.
        self._conn.execute(
            "UPDATE price_sqm SET source_md5 = ? WHERE dev_slug = 'dev' AND drive_file_id = 'bad'",
            ("md5-corrected",),
        )
        self.assertIsNone(self._served()["price"])
        self._conn.execute(
            "UPDATE documents SET md5 = ? WHERE dev_slug = 'dev' AND drive_file_id = 'bad'",
            ("md5-corrected",),
        )
        self._conn.commit()
        corrected = self._served()
        self.assertEqual(corrected["price"]["min_price"], 2_735_000)
        self.assertEqual(corrected["blocked"], [])
        self.assertTrue(price_sqm.history_withheld("dev"))

        self.assertTrue(price_sqm.release_price_reading_suppression(
            "dev", "bad", "md5-bad"))
        self.assertFalse(price_sqm.release_price_reading_suppression(
            "dev", "bad", "md5-bad"))
        restored = self._served()
        self.assertEqual(restored["price"]["min_price"], 2_735_000)
        self.assertEqual(restored["blocked"], [])
        self.assertFalse(price_sqm.history_withheld("dev"))

    def test_clean_tower_remains_servable_beside_a_suppressed_tower(self):
        for tower in ("east", "west"):
            self._row(tower, self._envelope(scope=tower),
                      units=[[tower, "2_bed", 500_000, 100, "available"]])
        price_sqm.suppress_price_reading("dev", "east", "md5-east", reason="bad")
        prices, sources = price_sqm.listing_prices("dev", today=TODAY)
        self.assertEqual(prices, self._served())
        self.assertEqual([g["scope"] for g in prices["groups"]], ["west"])
        self.assertEqual([g["scope"] for g in sources], ["west"])
        self.assertTrue(price_sqm.history_withheld("dev"))

    def test_suppression_blocks_older_status_maps_but_allows_new_evidence(self):
        self._row("bad", self._envelope(as_of="2026-11-10"),
                  units=[["101", "2_bed", 500_000, 100, "available"]])
        price_sqm.suppress_price_reading("dev", "bad", "md5-bad", reason="bad")
        self._row("old", self._envelope(as_of="2026-11-01", types={}),
                  doc_type="availability_map",
                  units=[["101", "2_bed", None, 100, "available"]])
        self.assertEqual(price_sqm.listing_prices("dev", today=TODAY)[1], [])
        self._row("new", self._envelope(as_of="2026-11-15", types={}),
                  doc_type="availability_map",
                  units=[["101", "2_bed", 500_000, 100, "reserved"]])
        prices, sources = price_sqm.listing_prices("dev", today=TODAY)
        self.assertIsNone(prices["price"])
        self.assertEqual(sources[0]["units"][0]["status"], "reserved")
        self.assertIsNone(sources[0]["units"][0]["price"])
        self.assertIsNone(sources[0]["currency"])

    def test_suppression_does_not_affect_unrelated_development(self):
        self._row("bad", self._envelope(
            as_of="2026-11-10", currency_code="USD",
            types={"2_bed": self._type(2_735_000, 6_054_000, 38.2, 82.0)}),
            created_at="2026-11-10 00:00:00")
        self._row("other", self._envelope(
            as_of="2026-11-10", currency_code="MXN",
            types={"2_bed": self._type(4_000_000, 5_000_000, 90, 110)}),
            created_at="2026-11-10 00:00:00", slug="other",
            currency_code="MXN")
        price_sqm.suppress_price_reading(
            "dev", "bad", "md5-bad", reason="reviewed corrupt")

        self.assertIsNone(self._served("dev")["price"])
        other = self._served("other")
        self.assertEqual(other["price"]["min_price"], 4_000_000)
        self.assertEqual(other["currency"], "MXN")
        self.assertEqual(other["blocked"], [])


class AvailabilityOverlayTest(_WithDb):
    """An availability map prices units or moves their status; never both."""

    @staticmethod
    def _unit_rows(*rows) -> list:
        return [list(row) for row in rows]

    def test_an_availability_map_with_priced_units_serves_a_price(self):
        # aurora-towers: one availability map per tower, each printing the
        # remaining units with their prices.
        self._row("luna", self._envelope(
            as_of="2026-11-01", scope="Torre Luna", currency_code="MXN",
            types={"2_bed": self._type(4_000_000, 5_000_000, 90, 110)}),
            doc_type="availability_map", created_at="2026-11-01 00:00:00",
            currency_code="MXN",
            units=self._unit_rows(
                ["A-101", "2_bed", 4_000_000, 90, "available"],
                ["A-102", "2_bed", 5_000_000, 110, "available"]),
        )
        self._row("sol", self._envelope(
            as_of="2026-11-05", scope="Torre Sol", currency_code="MXN",
            types={"2_bed": self._type(5_000_000, 6_000_000, 95, 115)}),
            doc_type="availability_map", created_at="2026-11-05 00:00:00",
            currency_code="MXN",
            units=self._unit_rows(
                ["B-201", "2_bed", 5_000_000, 95, "available"],
                ["B-202", "2_bed", 6_000_000, 115, "available"]),
        )

        served = self._served()
        self.assertEqual([g["scope"] for g in served["groups"]],
                         ["Torre Sol", "Torre Luna"])
        self.assertEqual(served["price"]["min_price"], 4_000_000)
        self.assertEqual(served["price"]["max_price"], 6_000_000)
        self.assertEqual(served["availability_from"], [])

    def test_a_newer_status_only_map_marks_a_unit_sold(self):
        self._row("list", self._envelope(
            as_of="2026-11-01", currency_code="MXN",
            types={"2_bed": self._type(500_000, 700_000, 100, 110)},
        ), created_at="2026-11-01 00:00:00", currency_code="MXN",
            units=self._unit_rows(
                ["A-1", "2_bed", 500_000, 100, "available"],
                ["A-2", "2_bed", 600_000, 105, "available"],
                ["A-3", "2_bed", 700_000, 110, "available"]))
        # A later availability map prints no price: it says only that A-3 sold.
        self._row("map", self._envelope(
            as_of="2026-11-10", currency_code="MXN", types={}),
            doc_type="availability_map", created_at="2026-11-10 00:00:00",
            currency_code="MXN",
            units=self._unit_rows(["A-3", "2_bed", None, None, "sold"]))

        served = self._served()
        self.assertEqual(served["groups"][0]["source"]["drive_file_id"], "list")
        self.assertEqual(served["groups"][0]["types"]["2_bed"]["max_price"],
                         600_000)
        self.assertEqual(served["groups"][0]["types"]["2_bed"]["units_priced"], 2)
        self.assertEqual(served["price"]["max_price"], 600_000)
        self.assertEqual(served["availability_from"], ["map"])

    def test_an_older_map_does_not_override_a_newer_price_list(self):
        self._row("map", self._envelope(
            as_of="2026-11-01", currency_code="MXN", types={}),
            doc_type="availability_map", created_at="2026-11-01 00:00:00",
            currency_code="MXN",
            units=self._unit_rows(["A-1", "2_bed", None, None, "sold"]))
        self._row("list", self._envelope(
            as_of="2026-11-10", currency_code="MXN",
            types={"2_bed": self._type(500_000, 600_000, 100, 120, units=2)},
        ), created_at="2026-11-10 00:00:00", currency_code="MXN",
            units=self._unit_rows(
                ["A-1", "2_bed", 500_000, 100, "available"],
                ["A-2", "2_bed", 600_000, 120, "available"]))

        served = self._served()
        self.assertEqual(served["groups"][0]["source"]["drive_file_id"], "list")
        self.assertEqual(served["groups"][0]["types"]["2_bed"]["units_priced"], 2)
        self.assertEqual(served["availability_from"], [])

    def test_a_map_of_another_part_does_not_move_this_parts_units(self):
        self._row("luna", self._envelope(
            as_of="2026-11-01", scope="Torre Luna", currency_code="MXN",
            types={"2_bed": self._type(4_000_000, 4_000_000, 90, 90)}),
            created_at="2026-11-01 00:00:00", currency_code="MXN",
            units=self._unit_rows(["A-1", "2_bed", 4_000_000, 90, "available"]))
        self._row("sol-map", self._envelope(
            as_of="2026-11-10", scope="Torre Sol", currency_code="MXN",
            types={}), doc_type="availability_map",
            created_at="2026-11-10 00:00:00", currency_code="MXN",
            units=self._unit_rows(["A-1", "2_bed", None, None, "sold"]))

        served = self._served()
        self.assertEqual(served["groups"][0]["scope"], "Torre Luna")
        self.assertEqual(served["groups"][0]["types"]["2_bed"]["units_priced"], 1)
        self.assertEqual(served["availability_from"], [])

    def test_a_status_only_map_alone_states_no_price(self):
        self._row("map", self._envelope(
            as_of="2026-11-10", currency_code="MXN", types={}),
            doc_type="availability_map", created_at="2026-11-10 00:00:00",
            currency_code="MXN",
            units=self._unit_rows(
                ["A-1", "2_bed", None, 100, "sold"],
                ["A-2", "2_bed", None, 120, "reserved"]))

        served = self._served()
        self.assertIsNone(served["price"])
        self.assertEqual(served["reason"], "no current price list")
        self.assertEqual(served["availability_from"], [])

    def test_a_newer_map_that_prices_units_becomes_the_price_source(self):
        self._row("list", self._envelope(
            as_of="2026-11-01", currency_code="MXN",
            types={"2_bed": self._type(500_000, 600_000, 100, 120)}),
            created_at="2026-11-01 00:00:00", currency_code="MXN",
            units=self._unit_rows(
                ["A-1", "2_bed", 500_000, 100, "available"],
                ["A-2", "2_bed", 600_000, 120, "available"]))
        self._row("map", self._envelope(
            as_of="2026-11-10", currency_code="MXN",
            types={"2_bed": self._type(650_000, 650_000, 120, 120)}),
            doc_type="availability_map", created_at="2026-11-10 00:00:00",
            currency_code="MXN",
            units=self._unit_rows(["A-2", "2_bed", 650_000, 120, "available"]))

        served = self._served()
        self.assertEqual(served["groups"][0]["source"]["drive_file_id"], "map")
        self.assertEqual(served["price"]["min_price"], 650_000)
        self.assertEqual(served["availability_from"], [])


class StaleTest(_WithDb):
    def test_a_list_91_days_old_is_stale_and_carries_the_dated_notice(self):
        as_of = (TODAY - timedelta(days=91)).isoformat()
        self._row("old", self._envelope(as_of=as_of),
                  created_at="2026-01-01 00:00:00")
        served = self._served()
        self.assertTrue(served["stale"])
        self.assertTrue(served["groups"][0]["stale"])
        self.assertEqual(served["groups"][0]["notice"], {
            "en": f"Prices as of {as_of}; may have changed",
            "es": f"Precios a {as_of}; pueden haber cambiado",
        })
        self.assertEqual(served["groups"][0]["fx_as_of"], "2026-12-01T00:00:00")

    def test_a_list_89_days_old_is_current(self):
        as_of = (TODAY - timedelta(days=89)).isoformat()
        self._row("new", self._envelope(as_of=as_of),
                  created_at="2026-10-01 00:00:00")
        served = self._served()
        self.assertFalse(served["stale"])
        self.assertIsNone(served["groups"][0]["notice"])


class ConversionTest(_WithDb):
    def test_each_figure_is_also_shown_in_the_other_currency(self):
        self._row("mxn", self._envelope(
            as_of="2026-11-10", currency_code="MXN",
            types={"2_bed": self._type(2_000_000, 4_000_000, 100, 200)}),
            created_at="2026-11-10 00:00:00")

        served = self._served()
        entry = served["groups"][0]["types"]["2_bed"]
        # The printed figures stay as printed, in the list's own currency.
        self.assertEqual(entry["min_price"], 2_000_000)
        self.assertEqual(entry["price_sqm_min"], 20_000.0)
        # The same figures are converted once, at the cached rate (20.0).
        self.assertEqual(served["groups"][0]["fx_rate"], 0.05)
        self.assertEqual(served["groups"][0]["fx_as_of"], "2026-12-01T00:00:00")
        self.assertEqual(entry["converted"]["currency"], "USD")
        self.assertAlmostEqual(entry["converted"]["min_price"], 100_000.0)
        self.assertAlmostEqual(entry["converted"]["max_price"], 200_000.0)
        self.assertAlmostEqual(served["price"]["converted"]["min_price"], 100_000.0)

    def test_a_missing_rate_file_leaves_the_converted_fields_null(self):
        self.rates.unlink()
        self._row("mxn", self._envelope(
            as_of="2026-11-10", currency_code="MXN",
            types={"2_bed": self._type(2_000_000, 4_000_000, 100, 200)}),
            created_at="2026-11-10 00:00:00")

        with self.assertLogs(currency.log, level="WARNING"):
            served = self._served()
        entry = served["groups"][0]["types"]["2_bed"]
        self.assertEqual(entry["min_price"], 2_000_000)
        self.assertIsNone(served["groups"][0]["fx_rate"])
        self.assertEqual(entry["converted"]["currency"], "USD")
        self.assertIsNone(entry["converted"]["min_price"])
        self.assertIsNone(served["price"]["converted"]["min_price"])
        self.assertFalse(served["stale"])


class NoMixingTest(_WithDb):
    def test_a_type_the_newest_list_no_longer_states_is_absent(self):
        self._row("old", self._envelope(
            as_of="2026-01-10", types={
                "2_bed": self._type(500_000, 600_000, 100, 120),
                "3_bed": self._type(900_000, 1_000_000, 150, 180),
            }), created_at="2026-01-10 00:00:00")
        self._row("new", self._envelope(
            as_of="2026-11-10",
            types={"2_bed": self._type(700_000, 800_000, 100, 120)}),
            created_at="2026-11-10 00:00:00")

        served = self._served()
        self.assertEqual(sorted(served["groups"][0]["types"]), ["2_bed"])
        # The older list's 3-bedroom price is not carried over.
        self.assertEqual(served["price"]["max_price"], 800_000)

    def test_columns_carry_the_price_per_sqm_not_the_unit_price(self):
        self._row("list", self._envelope(
            as_of="2026-11-10", currency_code="MXN",
            types={"2_bed": self._type(2_000_000, 5_000_000, 100, 200)}),
            created_at="2026-11-10 00:00:00")

        columns = price_sqm.current_columns("dev", today=TODAY)
        # The flat column has always held price/m²: 20,000 read against 100 m²
        # and 25,000 against 200 m², midpoint 22,500 — never the 2,000,000
        # unit price.
        self.assertEqual(columns["values"], {"price_2_bed": 22_500.0})
        self.assertEqual(columns["currency"], "MXN")
        self.assertEqual(columns["price"]["min_price"], 2_000_000)

    def test_a_converted_scope_figure_is_not_mixed_in_at_a_missing_rate(self):
        self._row("mxn", self._envelope(
            as_of="2026-11-10", scope="Torre Luna", currency_code="MXN",
            types={"2_bed": self._type(2_000_000, 4_000_000, 100, 200)}),
            created_at="2026-11-10 00:00:00")
        self._row("usd", self._envelope(
            as_of="2026-11-12", scope="Torre Sol", currency_code="USD",
            types={"2_bed": self._type(150_000, 200_000, 100, 200)}),
            created_at="2026-11-12 00:00:00")

        self.rates.unlink()
        with self.assertLogs(currency.log, level="WARNING"):
            served = self._served()
        # The newest group (USD) names the range; the MXN scope cannot be
        # converted, so it is named as omitted rather than guessed.
        self.assertEqual(served["currency"], "USD")
        self.assertEqual(served["price"]["omitted_scopes"], ["Torre Luna"])
        self.assertEqual(served["price"]["min_price"], 150_000)

    def test_the_served_rows_are_the_same_decision_as_the_price(self):
        self._row("old", self._envelope(as_of="2026-01-10"),
                  created_at="2026-01-10 00:00:00")
        self._row("new", self._envelope(
            as_of="2026-11-10",
            types={"2_bed": self._type(700_000, 800_000, 100, 120)}),
            created_at="2026-11-10 00:00:00")

        rows = price_sqm.current_rows("dev", today=TODAY)
        self.assertEqual([r["drive_file_id"] for r in rows], ["new"])
        self.assertEqual(rows[0]["group_list_date"], "2026-11-10")


class SizeSpanTest(_WithDb):
    def test_the_size_range_spans_the_served_lists(self):
        self._row("luna", self._envelope(
            as_of="2026-11-01", scope="Torre Luna", currency_code="MXN",
            types={"2_bed": self._type(4_000_000, 5_000_000, 90, 110)}),
            created_at="2026-11-01 00:00:00")
        self._row("sol", self._envelope(
            as_of="2026-11-05", scope="Torre Sol", currency_code="MXN",
            types={"3_bed": self._type(6_000_000, 7_000_000, 150, 180)}),
            created_at="2026-11-05 00:00:00")

        served = self._served()
        self.assertEqual((served["size_m2_min"], served["size_m2_max"]),
                         (90.0, 180.0))


if __name__ == "__main__":
    unittest.main()
