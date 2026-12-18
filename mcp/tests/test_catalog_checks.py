# -*- coding: utf-8 -*-
"""Isolated tests for the read-only catalog checks and model-call log."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import catalog_checks, db, llm_chain


class IsolatedDBCase(unittest.TestCase):
    def setUp(self):
        self._old_conn = getattr(db._local, "conn", None)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        db._local.conn = self.conn
        db.init_db()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        try:
            self.conn.close()
        finally:
            if self._old_conn is not None:
                db._local.conn = self._old_conn
            else:
                db._local.conn = None
            self._tmp.cleanup()

    # ── fixtures ──────────────────────────────────────────────────────────
    def add_dev(self, slug: str):
        self.conn.execute(
            "INSERT INTO developments (slug, name, created_at, updated_at) "
            "VALUES (?,?,?,?)",
            (slug, slug.title(), "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"),
        )

    def add_mapping(self, slug: str, state: str = "verified",
                    is_current: int = 1, folder_id: str | None = None):
        self.conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug, folder_id, folder_url, mapping_state, source,
                revision, is_current, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (slug, folder_id or f"folder-{slug}", f"https://drive/{slug}",
             state, "test", 1, is_current,
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )

    def add_membership(self, key: str, status: str, mapped_slug: str | None = None,
                       name: str | None = None):
        self.conn.execute(
            """INSERT INTO source_memberships
               (source_kind, source_key, observed_name, mapped_dev_slug,
                first_seen_at, last_seen_at, status)
               VALUES ('basetotal_drive',?,?,?,?,?,?)""",
            (key, name or key, mapped_slug, "2026-01-01T00:00:00+00:00",
             "2026-12-18T00:00:00+00:00", status),
        )

    def add_doc(self, slug: str, file_id: str, *, doc_type: str = "brochure",
                doc_type_override: str | None = None, md5: str | None = "md5-1",
                modified_time: str = "2026-12-10T00:00:00+00:00",
                created_at: str = "2026-01-01T00:00:00+00:00",
                text_path: str | None = None, text_chars: int | None = 1000,
                drive_name: str | None = None):
        self.conn.execute(
            """INSERT INTO documents
               (dev_slug, drive_file_id, drive_name, doc_type,
                doc_type_override, md5, modified_time, created_at,
                text_path, text_chars)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (slug, file_id, drive_name or f"{file_id}.pdf", doc_type,
             doc_type_override, md5, modified_time, created_at,
             text_path, text_chars),
        )

    def add_extracted(self, slug: str, file_id: str, *, data: dict | None = None,
                      doc_type: str = "brochure",
                      document_hash: str | None = "md5-1"):
        self.conn.execute(
            """INSERT INTO extracted
               (dev_slug, drive_file_id, doc_type, data, created_at,
                document_hash)
               VALUES (?,?,?,?,?,?)""",
            (slug, file_id, doc_type,
             json.dumps(data if data is not None else {}),
             "2026-01-01T00:00:00+00:00", document_hash),
        )

    def add_psqm(self, slug: str, file_id: str):
        self.conn.execute(
            """INSERT INTO price_sqm
               (dev_slug, drive_file_id, currency, created_at, updated_at)
               VALUES (?,?,?,?,?)""",
            (slug, file_id, "MXN", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"),
        )

    def add_reading(self, slug: str, source_id: str | None, *,
                    field_name: str = "delivery", status: str = "active",
                    superseded_at: str | None = None,
                    invalidated_at: str | None = None):
        self.conn.execute(
            """INSERT INTO fact_readings
               (dev_slug, field_name, value_json, status, source_label,
                source_id, method, reading_version, input_hash, created_at,
                superseded_at, invalidated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (slug, field_name, json.dumps("2027"), status, "source",
             source_id, "review", "v1", f"hash-{field_name}",
             "2026-01-01T00:00:00+00:00", superseded_at, invalidated_at),
        )


class CoverageCheckTest(IsolatedDBCase):
    def test_coverage_counts_and_failures(self):
        self.add_dev("dev-verified")
        self.add_mapping("dev-verified", "verified")
        self.add_dev("dev-proposed")
        self.add_mapping("dev-proposed", "proposed")
        self.add_mapping("dev-proposed", "proposed", is_current=0,
                         folder_id="old-folder")
        self.add_dev("dev-missing")

        self.add_membership("m-ok", "mapped", "dev-verified", "Verified Row")
        self.add_membership("m-gone-ok", "absent", "dev-verified", "Gone But Verified")
        self.add_membership("m-proposed", "mapped", "dev-proposed", "Proposed Row")
        self.add_membership("m-new", "new_upstream", None, "Brand New Place")

        result = catalog_checks.check_coverage(self.conn)
        self.assertEqual(result["status_counts"],
                         {"absent": 1, "mapped": 2, "new_upstream": 1})
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["passed"], 2)
        self.assertEqual(result["new_upstream_count"], 1)
        self.assertEqual(result["new_upstream"][0]["name"], "Brand New Place")
        self.assertEqual(result["developments_not_verified"], 2)
        self.assertEqual(result["proposed_mappings"], 2)
        self.assertEqual(result["proposed_current_mappings"], 1)
        self.assertEqual(
            {r["name"] for r in result["failures"]},
            {"Proposed Row", "Brand New Place"},
        )


class CurrentSourcesCheckTest(IsolatedDBCase):
    def test_orphan_price_and_stale_readings_fail_the_development(self):
        self.add_dev("good-dev")
        self.add_dev("bad-dev")
        # good dev has one current price row and one current reading
        self.add_doc("good-dev", "good-file", doc_type="price_list")
        self.add_psqm("good-dev", "good-file")
        self.add_reading("good-dev", "good-file")
        # bad dev: price_sqm from a removed file, extracted from removed doc
        self.add_doc("bad-dev", "current-file", doc_type="price_list")
        self.add_psqm("bad-dev", "removed-file")
        self.add_extracted("bad-dev", "removed-extraction", document_hash="x")
        self.add_reading("bad-dev", "1BadDriveFileIdLongEnough12345")
        # inactive reading and non-drive source do not count
        self.add_reading("bad-dev", "2OldDriveFileIdLongEnough12345",
                         field_name="superseded_field", status="superseded",
                         superseded_at="2026-01-02T00:00:00+00:00")
        self.add_reading("bad-dev", "operator:manual",
                         field_name="operator_field")

        result = catalog_checks.check_current_sources(self.conn)
        self.assertEqual(result["orphan_price_sqm_rows"], 1)
        self.assertEqual(result["orphan_extracted_rows"], 1)
        self.assertEqual(result["orphan_fact_readings"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["passed"], 1)
        self.assertEqual(result["total"], 2)
        violation = result["violations"][0]
        self.assertEqual(violation["dev_slug"], "bad-dev")
        self.assertEqual(violation["orphan_price_sqm_rows"], 1)
        self.assertEqual(violation["orphan_extracted_rows"], 1)
        self.assertEqual(violation["orphan_fact_readings"], 1)


class FollowsDocumentsCheckTest(IsolatedDBCase):
    def test_missing_and_stale_readings_fail_and_recent_is_restricted(self):
        self.add_dev("good-dev")
        self.add_dev("bad-dev")
        self.add_dev("stale-dev")

        self.add_doc("good-dev", "d-good", md5="same")
        self.add_extracted("good-dev", "d-good", document_hash="same")
        self.add_doc("good-dev", "d-other", doc_type="other", md5="o")

        self.add_doc("bad-dev", "d-missing", md5="new",
                     modified_time="2026-12-15T00:00:00+00:00")
        self.add_doc("stale-dev", "d-stale", md5="new-hash", doc_type="price_list")
        self.add_extracted("stale-dev", "d-stale", document_hash="old-hash")

        result = catalog_checks.check_follows_documents(
            self.conn, now="2026-12-18T12:00:00+00:00")
        self.assertEqual(result["relevant_documents"], 3)
        self.assertEqual(result["with_extracted_row"], 2)
        self.assertEqual(result["stale_hash_mismatch_documents"], 1)
        self.assertEqual(result["current_readings"], 1)
        self.assertEqual(result["missing_current_readings"], 2)
        self.assertEqual(result["recent_documents_7d"], 1)
        self.assertEqual(result["recent_with_extracted_row_7d"], 0)
        self.assertEqual(result["recent_missing_current_readings_7d"], 1)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["passed"], 1)
        self.assertEqual(
            {row["dev_slug"] for row in result["failing_developments"]},
            {"bad-dev", "stale-dev"},
        )


class PricesCheckTest(IsolatedDBCase):
    def test_newest_list_image_only_age_and_missing_min_max(self):
        self.add_dev("old-dev")
        self.add_doc("old-dev", "old-list", doc_type="price_list",
                     modified_time="2026-06-01T00:00:00+00:00")
        self.add_doc("old-dev", "newest-list", doc_type="price_list",
                     modified_time="2026-09-01T00:00:00+00:00",
                     text_path=str(self.tmp / "missing-but-named.txt"),
                     text_chars=1000)
        self.add_psqm("old-dev", "newest-list")
        self.add_psqm("old-dev", "another-old-file")

        self.add_dev("image-dev")
        self.add_doc("image-dev", "image-list", doc_type="availability_map",
                     modified_time="2026-12-17T00:00:00+00:00",
                     text_path=None, text_chars=0)
        self.add_extracted("image-dev", "image-list",
                           data={"price_range": "1,000,000 - 2,000,000 MXN"},
                           doc_type="availability_map")

        result = catalog_checks.check_prices(
            self.conn, now="2026-12-18T12:00:00+00:00")
        self.assertEqual(result["developments_with_price_documents"], 2)
        self.assertEqual(result["passed"], 0)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["newest_lists_no_text_path"], 1)
        self.assertEqual(result["newest_lists_image_only"], 1)
        self.assertEqual(result["newest_lists_older_than_90_days"], 1)
        self.assertEqual(result["newest_lists_with_price_sqm_reading"], 1)
        self.assertEqual(result["newest_lists_with_extracted_price_range"], 1)
        self.assertEqual(result["newest_lists_with_per_type_min_max"], 0)
        self.assertTrue(result["per_type_min_max_reason"])
        self.assertEqual(
            result["developments_with_multiple_price_sqm_documents"], 1)
        by_slug = {r["dev_slug"]: r for r in result["developments"]}
        self.assertEqual(by_slug["old-dev"]["newest_list_id"], "newest-list")
        self.assertFalse(by_slug["old-dev"]["image_only"])
        self.assertFalse(by_slug["old-dev"]["has_per_type_min_max"])
        self.assertTrue(by_slug["old-dev"]["older_than_90_days"])
        self.assertTrue(by_slug["image-dev"]["no_text_path"])
        self.assertTrue(by_slug["image-dev"]["image_only"])
        self.assertTrue(by_slug["image-dev"]["has_price_reading"])


class NothingInventedCheckTest(IsolatedDBCase):
    def test_found_not_found_and_woha_like_unverifiable(self):
        self.add_dev("found-dev")
        self.add_dev("missing-dev")
        self.add_dev("woha")

        found_text = self.tmp / "found.txt"
        found_text.write_text(
            "Precio: $10.649.509 MXN hasta 24 190 000 MXN", encoding="utf-8")
        self.add_doc("found-dev", "f-found", doc_type="price_list",
                     text_path=str(found_text), text_chars=2000)
        self.add_extracted(
            "found-dev", "f-found",
            data={"price_range": "10,649,509 - 24,190,000 MXN"},
            doc_type="price_list")

        missing_text = self.tmp / "missing.txt"
        missing_text.write_text("Precio 5,000,000 MXN", encoding="utf-8")
        self.add_doc("missing-dev", "f-missing", doc_type="price_list",
                     text_path=str(missing_text), text_chars=2000)
        self.add_extracted(
            "missing-dev", "f-missing",
            data={"price_range": "5,000,000 - 6,000,000 MXN"},
            doc_type="price_list")

        self.add_doc("woha", "f-woha", doc_type="price_list",
                     text_path=None, text_chars=0)
        self.add_extracted(
            "woha", "f-woha",
            data={"price_range": "5,910,000 - 10,500,000 MXN"},
            doc_type="price_list")

        result = catalog_checks.check_nothing_invented(self.conn)
        self.assertEqual(result["checked_rows"], 3)
        self.assertEqual(result["found"], 1)
        self.assertEqual(result["not_found"], 1)
        self.assertEqual(result["unverifiable"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["passed"], 2)
        by_dev = {r["dev_slug"]: r for r in result["readings"]}
        self.assertEqual(by_dev["found-dev"]["result"], "found")
        self.assertEqual(by_dev["missing-dev"]["result"], "not_found")
        self.assertIn("6000000", by_dev["missing-dev"]["missing"])
        self.assertEqual(by_dev["woha"]["result"], "unverifiable")
        self.assertEqual(result["notable_woha"][0]["result"], "unverifiable")
        self.assertEqual(result["worst"][0]["result"], "not_found")


class NothingInventedFormatTest(unittest.TestCase):
    def test_accepted_number_formats(self):
        range_text = "10,649,509 - 10,649,509 MXN"
        for document_text in (
            "precio 10649509",
            "precio 10,649,509",
            "precio 10.649.509",
            "precio 10 649 509",
            "precio $10,649,509",
        ):
            result, info = catalog_checks._verify_range_text(
                range_text, document_text)
            self.assertEqual(result, "found", (document_text, info))


class SpendCheckTest(IsolatedDBCase):
    def test_daily_cap_and_missing_table(self):
        db.record_model_call(
            called_at="2026-12-18T10:00:00+00:00", provider="opencode",
            model="deepseek-v4.1-flash", purpose="read", dev_slug="d1",
            ref="f1", prompt_tokens=100, completion_tokens=20,
            list_cost=1.5, ok=1)
        db.record_model_call(
            called_at="2026-12-18T11:00:00+00:00", provider="opencode",
            model="deepseek-v4.1-flash", purpose="read", dev_slug="d2",
            ref="f2", prompt_tokens=100, completion_tokens=20,
            list_cost=0.75, ok=1)
        db.record_model_call(
            called_at="2026-12-17T10:00:00+00:00", provider="openrouter",
            model="deepseek-v4.1-flash", purpose="write", dev_slug="d1",
            ref="p1", list_cost=0.5, ok=1)
        db.record_model_call(
            called_at="2026-12-01T10:00:00+00:00", provider="openrouter",
            model="deepseek-v4.1-flash", purpose="read", dev_slug="d0",
            list_cost=9.0, ok=0, error="boom")

        result = catalog_checks.check_spend(
            self.conn, now="2026-12-18T12:00:00+00:00")
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["today"]["list_cost"], 2.25)
        self.assertEqual(result["today"]["calls"], 2)
        self.assertAlmostEqual(result["last_7_days"]["list_cost"], 2.75)
        self.assertEqual(result["last_7_days"]["calls"], 3)
        self.assertAlmostEqual(result["cap_usd"], 2.0)
        self.assertTrue(result["over_cap"])
        self.assertEqual(len(result["over_cap_days"]), 1)
        self.assertEqual(result["over_cap_days"][0]["date"], "2026-12-18")
        self.assertEqual(result["today"]["by_purpose"]["read"]["calls"], 2)
        self.assertEqual(result["today"]["by_model"]["deepseek-v4.1-flash"]["calls"], 2)
        self.assertAlmostEqual(
            result["worst"][0]["list_cost"], 2.25)
        self.assertEqual(result["worst"][0]["purpose"], "read")
        today_spend = db.model_spend("2026-12-18T00:00:00+00:00")
        self.assertAlmostEqual(today_spend["list_cost"], 2.25)
        self.assertEqual(today_spend["calls"], 2)
        self.assertEqual(today_spend["by_purpose"]["read"]["calls"], 2)

        with mock.patch.dict("os.environ", {"MCP_DAILY_MODEL_CAP_USD": "5"}):
            raised = catalog_checks.check_spend(
                self.conn, now="2026-12-18T12:00:00+00:00")
        self.assertAlmostEqual(raised["cap_usd"], 5.0)
        self.assertFalse(raised["over_cap"])

        self.conn.execute("DROP TABLE model_calls")
        missing = catalog_checks.check_spend(
            self.conn, now="2026-12-18T12:00:00+00:00")
        self.assertFalse(missing["available"])
        self.assertEqual(missing["note"], "no call log yet")
        self.assertEqual(missing["today"]["list_cost"], 0.0)


class ModelCallLogTest(IsolatedDBCase):
    def providers(self):
        return [llm_chain.Provider(
            name="gateway", base_url="https://gateway.test/v1",
            api_key="k", model="deepseek-v4.1-flash")]

    def _success_response(self):
        response = mock.Mock()
        response.status_code = 200
        response.json.return_value = {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 4,
                "opencode": {"list_cost": 0.0123},
            },
        }
        return response

    def test_chat_writes_a_row_on_success(self):
        with mock.patch.object(llm_chain.requests, "post",
                               return_value=self._success_response()):
            response, provider = llm_chain.chat(
                messages=[{"role": "user", "content": "hi"}],
                providers=self.providers(), purpose="read",
                dev_slug="demo-dev", ref="file-1")
        self.assertEqual(llm_chain.content_of(response), "ok")
        rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM model_calls").fetchall()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["provider"], "gateway")
        self.assertEqual(row["model"], "deepseek-v4.1-flash")
        self.assertEqual(row["purpose"], "read")
        self.assertEqual(row["dev_slug"], "demo-dev")
        self.assertEqual(row["ref"], "file-1")
        self.assertEqual(row["prompt_tokens"], 12)
        self.assertEqual(row["completion_tokens"], 4)
        self.assertAlmostEqual(row["list_cost"], 0.0123)
        self.assertEqual(row["ok"], 1)
        self.assertIsNone(row["error"])

    def test_chat_writes_a_row_on_failure(self):
        failed = mock.Mock(status_code=503, text="overloaded")
        with mock.patch.object(llm_chain.requests, "post", return_value=failed):
            with self.assertRaises(llm_chain.LLMUnavailable):
                llm_chain.chat(
                    messages=[{"role": "user", "content": "hi"}],
                    providers=self.providers(), purpose="read",
                    dev_slug="demo-dev", ref="file-2")
        rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM model_calls").fetchall()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ok"], 0)
        self.assertIn("503", rows[0]["error"])
        self.assertEqual(rows[0]["ref"], "file-2")
        self.assertIsNone(rows[0]["list_cost"])

    def test_logging_failure_never_raises_into_the_caller(self):
        with mock.patch.object(db, "record_model_call",
                               side_effect=RuntimeError("db down")):
            with mock.patch.object(llm_chain.requests, "post",
                                   return_value=self._success_response()):
                response, provider = llm_chain.chat(
                    messages=[{"role": "user", "content": "hi"}],
                    providers=self.providers(), purpose="read",
                    dev_slug="demo-dev", ref="file-3")
        self.assertEqual(llm_chain.content_of(response), "ok")
        count = self.conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
