# -*- coding: utf-8 -*-
"""Settled readings: one active value per field and scope, with history."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import catalog, config, db, facts

_DIFF_PATH = Path(__file__).resolve().parent.parent / "scripts" / "fact_readings_diff.py"
_SPEC = importlib.util.spec_from_file_location("fact_readings_diff", _DIFF_PATH)
fact_readings_diff = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fact_readings_diff)


def _reading(**overrides):
    record = {
        "dev_slug": "d",
        "field_name": "size_m2_min",
        "scope": "development",
        "value": 20,
        "source_label": "MAIA ESP.pdf",
        "source_id": "doc-1",
        "source_quote": "20 m2",
        # The generic fixture is a manual reading: the review path additionally
        # requires the reviewed snapshot's hash/input/date, which the S2 tests
        # supply explicitly through `_review_reading`.
        "method": "operator",
        "reading_version": facts.READING_VERSION,
    }
    record.update(overrides)
    return record


def _review_reading(**overrides):
    """A review reading bound to the snapshot `doc-1` md5 `hash-1`."""
    binding = {
        "method": "review",
        "source_hash": "hash-1",
        "review_input_hash": "review-input-1",
        "evidence_as_of": "2026-12-08",
    }
    binding.update(overrides)
    return _reading(**binding)


def _insert_publication(slug: str, payload: dict) -> None:
    now = "2026-12-08T00:00:00+00:00"
    conn = db.get_conn()
    conn.execute(
        """INSERT INTO publication_drafts
           (dev_slug, target, revision, generated_payload_json, overrides_json,
            effective_payload_json, validation_json, content_hash, status,
            created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (slug, "mcp", 1, "{}", "{}", json.dumps(payload), "{}", "hash",
         "approved", now, now),
    )
    draft_id = conn.execute("SELECT MAX(id) FROM publication_drafts").fetchone()[0]
    conn.execute(
        """INSERT INTO publication_revisions
           (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
            status, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (slug, "mcp", draft_id, 1, "hash", json.dumps(payload), "succeeded", now),
    )
    conn.commit()


class _DbTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(config, "CATALOG_DB", Path(self.dir.name) / "t.db")
        patch.start()
        self.addCleanup(patch.stop)
        db._local.conn = None
        self.addCleanup(setattr, db._local, "conn", None)
        db.init_db()
        db.insert_development(
            {"slug": "d", "name": "D", "location": "Tulum", "zone": "Region 15"},
            lifecycle_state="active", canonical_source="test",
        )

    def _insert_document(self, *, file_id="doc-1", md5="hash-1"):
        conn = db.get_conn()
        conn.execute(
            """INSERT INTO documents
               (dev_slug, drive_file_id, drive_name, doc_type, md5, created_at)
               VALUES ('d', ?, ?, 'brochure', ?, '2026-12-08T00:00:00+00:00')""",
            (file_id, f"{file_id}.pdf", md5),
        )
        conn.commit()

    def _set_document_md5(self, file_id, md5):
        conn = db.get_conn()
        conn.execute(
            "UPDATE documents SET md5=? WHERE dev_slug='d' AND drive_file_id=?",
            (md5, file_id),
        )
        conn.commit()

    def _insert_mapping(self, *, revision=1):
        conn = db.get_conn()
        conn.execute(
            "UPDATE development_drive_mappings SET is_current=0 WHERE dev_slug='d'")
        conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug, folder_id, folder_url, mapping_state, source, revision,
                is_current, created_at, updated_at)
               VALUES ('d', 'folder', 'url', 'verified', 'test', ?, 1, 'now', 'now')""",
            (revision,),
        )
        conn.commit()


class ReadingStorageTest(_DbTest):
    def test_a_reading_round_trips(self):
        stored = db.save_fact_reading(_reading())
        self.assertEqual(stored["value"], 20)
        self.assertEqual(stored["status"], "active")
        self.assertEqual(db.get_active_fact_readings("d")["size_m2_min:development"]["value"], 20)

    def test_the_same_reading_is_idempotent(self):
        first = db.save_fact_reading(_reading())
        second = db.save_fact_reading(_reading())
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

    def test_a_new_value_supersedes_the_previous_reading(self):
        first = db.save_fact_reading(_reading())
        second = db.save_fact_reading(_reading(value=21, source_quote="21 m2"))
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["value"], 21)
        history = db.list_fact_readings(active_only=False)
        self.assertEqual(len(history), 2)
        by_id = {item["id"]: item for item in history}
        self.assertEqual(by_id[first["id"]]["status"], "superseded")
        self.assertEqual(by_id[second["id"]]["status"], "active")

    def test_an_unreadable_field_is_refused(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(field_name="price_range"))

    def test_a_reading_needs_evidence(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(source_quote=None))

    def test_a_null_value_is_refused(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(value=None))

    def test_original_schema_ordinary_readings_save_and_replay_without_column(self):
        conn = db.get_conn()
        conn.execute("ALTER TABLE fact_readings DROP COLUMN action")
        conn.commit()
        first = db.save_fact_reading(_reading())
        self.assertEqual(first["action"], "value")
        self.assertEqual(first["status"], "active")
        replay = db.save_fact_reading(_reading())
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

        max_record = _reading(
            field_name="size_m2_max", value=50, source_quote="50 m2")
        batch = db.save_fact_readings([_reading(), max_record])
        self.assertEqual([row["id"] for row in batch][0], first["id"])
        self.assertTrue(all(row["action"] == "value" for row in batch))
        again = db.save_fact_readings([_reading(), max_record])
        self.assertEqual([row["id"] for row in again],
                         [row["id"] for row in batch])
        history = db.list_fact_readings(active_only=False)
        self.assertEqual(len(history), 2)
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["value"], 20)
        self.assertEqual(active["size_m2_max:development"]["value"], 50)
        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertEqual(structured["size_m2_min"], 20)
        self.assertEqual(structured["size_m2_max"], 50)

    def test_original_schema_refuses_withholding_without_partial_writes(self):
        conn = db.get_conn()
        conn.execute("ALTER TABLE fact_readings DROP COLUMN action")
        conn.commit()
        existing = db.save_fact_reading(_reading())
        before = db.list_fact_readings(active_only=False)
        max_record = _reading(
            field_name="size_m2_max", value=50, source_quote="50 m2")
        withhold = {
            "dev_slug": "d",
            "field_name": "size_m2_min",
            "scope": "development",
            "value": None,
            "action": "withhold",
            "source_label": "listing_review:1",
            "source_id": None,
            "source_quote": None,
            "locator": {
                "decision_id": 1,
                "reason_code": "size_conflict",
                "source_manifest_hash": "manifest",
            },
            "method": "review",
            "reading_version": facts.READING_VERSION,
            "review_input_hash": "review-input-1",
            "mapping_revision": 1,
            "evidence_as_of": "2026-12-08",
        }
        # The ordinary record comes first: the guard must refuse the batch
        # before beginning a transaction or writing any part of it.
        with self.assertRaisesRegex(ValueError, "fact_readings.action column"):
            db.save_fact_readings([max_record, withhold])
        self.assertFalse(conn.in_transaction)
        self.assertEqual(db.list_fact_readings(active_only=False), before)
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["id"], existing["id"])
        self.assertNotIn("size_m2_max:development", active)

        with self.assertRaisesRegex(ValueError, "fact_readings.action column"):
            db.save_fact_reading(withhold)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(db.list_fact_readings(active_only=False), before)


class ApplyTest(_DbTest):
    def test_single_page_requires_exact_original_bytes(self):
        import hashlib
        import tempfile
        from pathlib import Path
        import fitz

        with tempfile.TemporaryDirectory() as folder, fitz.open() as pdf:
            path = Path(folder) / "original.pdf"
            pdf.new_page()
            path.write_bytes(pdf.tobytes())
            source = {"local_path": str(path), "md5": hashlib.md5(path.read_bytes()).hexdigest()}
            self.assertTrue(catalog._verified_single_page(source))
            pdf.new_page()
            path.write_bytes(pdf.tobytes())
            self.assertFalse(catalog._verified_single_page(source))
            source["md5"] = hashlib.md5(path.read_bytes()).hexdigest()
            self.assertFalse(catalog._verified_single_page(source))

    def test_flattened_text_does_not_verify_standalone_page_one(self):
        self._insert_document()
        self._insert_mapping()
        db.save_fact_reading(_review_reading(
            field_name="bathrooms", value=2, source_quote="2 bathrooms",
            scope="unit", locator={"page": 1, "doc_type": "brochure"}))

        def applied(text):
            return catalog._apply_fact_readings(
                "d", {"subject_kind": "unit"}, standalone_id="doc-1",
                standalone_text=text).get("applied_readings")

        self.assertFalse(applied("Cover\n2 bathrooms"))
        self.assertFalse(applied("Cover\f2 bathrooms"))
        self.assertTrue(applied("2 bathrooms\fOther details"))

    def test_unit_requires_its_own_current_reading(self):
        self._insert_document()
        self._insert_mapping()
        db.save_fact_reading(_reading(field_name="bathrooms", value=3))
        db.save_fact_reading(_review_reading(
            field_name="bathrooms", value=2, source_quote="Two full bathrooms",
            scope="unit", mapping_revision=1,
            locator={"unit_code": "G01", "parent_slug": "parent", "doc_type": "brochure"}))
        doc = {"drive_file_id": "doc-1", "md5": "hash-1", "doc_type": "brochure"}
        def value(**changes):
            subject = {"subject_kind": "unit", "unit_code": "G01",
                       "parent_slug": "parent", **changes}
            return catalog._apply_fact_readings(
                "d", subject, documents=[doc])["bathrooms"]
        self.assertEqual(value(), 2)
        self.assertIsNone(value(unit_code="G02"))
        self.assertIsNone(value(parent_slug="other"))
        self.assertEqual(value(subject_kind="development"), 3)
        doc["relevance"] = "developer"
        self.assertIsNone(value())
        doc["relevance"] = "review"
        self.assertIsNone(value())
        doc["relevance"] = "match"
        doc["doc_type_override"] = "developer_profile"
        self.assertIsNone(value())
        del doc["doc_type_override"]
        self._insert_mapping(revision=2)
        self.assertIsNone(value())

    def test_a_development_reading_overrides_the_composed_field(self):
        db.save_fact_reading(_reading())
        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertEqual(structured["size_m2_min"], 20)
        self.assertEqual(structured["size_m2_max"], 50)
        self.assertEqual(structured["applied_readings"][0]["field"], "size_m2_min")

    def test_a_typology_reading_does_not_replace_the_development_field(self):
        db.save_fact_reading(_reading(field_name="size_m2_max", scope="1_bed", value=38))
        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 100, "size_m2_max": 148})
        self.assertEqual(structured["size_m2_max"], 148)
        self.assertNotIn("applied_readings", structured)


class DiffTest(_DbTest):
    def test_a_reading_that_changes_a_published_value_is_reported(self):
        _insert_publication("d", {
            "development": {"name": "D"},
            "structured": {"size_m2_min": 30},
        })
        db.save_fact_reading(_reading())
        with mock.patch.object(catalog, "build_payload",
                               return_value={"structured": {"size_m2_min": 20}}):
            diff = fact_readings_diff.build_diff(["d"])
        self.assertEqual(diff["changed"], 1)
        self.assertEqual(diff["rows"][0]["approved"], 30)
        self.assertEqual(diff["rows"][0]["resolved"], 20)
        self.assertIn("changed", fact_readings_diff.render_markdown(diff))

    def test_an_unchanged_reading_is_not_reported_as_a_change(self):
        _insert_publication("d", {
            "development": {"name": "D"},
            "structured": {"size_m2_min": 20},
        })
        db.save_fact_reading(_reading())
        with mock.patch.object(catalog, "build_payload",
                               return_value={"structured": {"size_m2_min": 20.0}}):
            diff = fact_readings_diff.build_diff(["d"])
        self.assertEqual(diff["changed"], 0)


class ReadingCurrencyTest(_DbTest):
    def test_review_pages_come_from_quote_not_flattened_locator(self):
        self._insert_document()
        self._insert_mapping()
        db.save_fact_reading(_review_reading(locator={"page": 1}, source_quote="| 20 | m2 |"))
        result = catalog._apply_fact_readings(
            "d", {"size_m2_max": 50},
            document_text_by_id={"doc-1": "Cover\f20 m2\fOther\f20\nm2"})
        self.assertEqual(result["applied_readings"][0]["source_pages"], [2, 4])
        self.assertEqual(db.get_active_fact_readings("d")["size_m2_min:development"]["locator"],
                         {"page": 1})

    def test_applied_review_identifies_source_without_asserting_legacy_page(self):
        self._insert_document()
        self._insert_mapping()
        saved = db.save_fact_reading(_review_reading(locator={"page": 1}))
        result = catalog._apply_fact_readings("d", {"size_m2_min": 30, "size_m2_max": 50})
        applied = result["applied_readings"][0]
        for key in ("source_id", "source_hash", "scope", "mapping_revision",
                    "review_input_hash", "input_hash", "evidence_as_of"):
            self.assertEqual(applied[key], saved[key])
        self.assertNotIn("page", applied)
        self.assertNotIn("locator", applied)

    def test_changed_review_identity_cannot_override_current_evidence(self):
        self._insert_document()
        self._insert_mapping()
        saved = db.save_fact_reading(_review_reading(locator={"page": 1}))
        with self.assertRaisesRegex(ValueError, "locator hash"):
            db.save_fact_reading(_review_reading(
                locator={"page": 2}, locator_hash=saved["locator_hash"]))
        for column, changed in (("locator_json", '{"page":2}'), ("input_hash", "other")):
            with self.subTest(column=column):
                with db.transaction() as conn:
                    conn.execute("UPDATE fact_readings SET locator_json=?, input_hash=? WHERE id=?",
                                 ('{"page":1}', saved["input_hash"], saved["id"]))
                    conn.execute(f"UPDATE fact_readings SET {column}=? WHERE id=?", (changed, saved["id"]))
                result = catalog._apply_fact_readings("d", {"size_m2_min": 30, "size_m2_max": 50})
                self.assertEqual(result["size_m2_min"], 30)
                self.assertNotIn("applied_readings", result)

    def test_review_area_correction_uses_bound_readings_and_evidence_metadata(self):
        self._insert_document()
        self._insert_mapping()
        db.save_fact_readings([
            _review_reading(field_name="size_m2_min", value=20),
            _review_reading(field_name="size_m2_max", value=50),
        ])
        db.save_listing_review_decision({
            "dev_slug": "d", "input_hash": "review-record-hash",
            "review_version": "listing-review-1:areas",
            "decision": "correction",
            "payload": {
                "packet": {"input_hash": "review-input-1"},
                "fields": [{
                    "name": "areas", "action": "correct", "scope": "development",
                    "evidence": {"document_id": "doc-1", "quote": "20 m2"},
                    "value": [{
                        "kind": "interior", "min": 20, "max": 50,
                        "unit": "m2", "scope": "development",
                    }],
                }],
            },
        })

        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 60, "as_of": "2099-01-01"})
        typed = facts.typed_facts(structured)
        self.assertEqual(typed["areas"][0]["kind"], "interior")
        self.assertEqual(typed["areas"][0]["source"], "MAIA ESP.pdf")
        self.assertEqual(typed["areas"][0]["observed_at"], "2026-12-08")

    def test_review_area_correction_does_not_label_mismatched_bounds(self):
        self._insert_document()
        self._insert_mapping()
        db.save_fact_readings([
            _review_reading(field_name="size_m2_min", value=20),
            _review_reading(field_name="size_m2_max", value=50),
        ])
        db.save_listing_review_decision({
            "dev_slug": "d", "input_hash": "review-record-hash",
            "review_version": "listing-review-1:areas",
            "decision": "correction",
            "payload": {
                "packet": {"input_hash": "review-input-1"},
                "fields": [{
                    "name": "areas", "action": "correct", "scope": "development",
                    "evidence": {"document_id": "doc-1", "quote": "20 m2"},
                    "value": [{
                        "kind": "interior", "min": 20, "max": 51,
                        "unit": "m2", "scope": "development",
                    }],
                }],
            },
        })

        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 60})
        typed = facts.typed_facts(structured)
        self.assertNotEqual(typed["areas"][0]["kind"], "interior")

    def test_dispute_reading_expires_when_other_evidence_changes(self):
        from mcp_server import dispute_corrections

        self._insert_document()
        self._insert_mapping()
        db.save_fact_reading(_review_reading())
        db.save_listing_review_decision({
            "dev_slug": "d", "input_hash": "after-correction",
            "review_version": "listing-review-1:dispute", "decision": "correction",
            "payload": {
                "packet": {"input_hash": "review-input-1"},
                "source_manifest_hash": dispute_corrections.source_manifest_hash("d"),
                "resolutions": [{"field": "size_m2", "outcome": "corrected",
                                 "supported_value": [20, 50],
                                 "quote": "20 m2", "evidence": {"document_id": "doc-1"}}],
            },
        })

        def projected():
            return catalog._apply_fact_readings("d", {"size_m2_min": 30, "size_m2_max": 50})

        self.assertEqual(projected()["size_m2_min"], 20)
        decision = db.get_conn().execute("SELECT payload_json FROM listing_review_decisions WHERE dev_slug='d'").fetchone()
        payload = json.loads(decision[0])
        payload["resolutions"][0]["supported_value"] = [21, 50]
        with db.transaction() as conn:
            conn.execute("UPDATE listing_review_decisions SET payload_json=? WHERE dev_slug='d'",
                         (json.dumps(payload),))
        self.assertEqual(projected()["size_m2_min"], 30)
        with db.transaction() as conn:
            conn.execute("UPDATE listing_review_decisions SET payload_json=? WHERE dev_slug='d'",
                         (decision[0],))
        self._insert_document(file_id="doc-2", md5="additional")
        self.assertEqual(projected()["size_m2_min"], 30)
        self.assertIn("size_m2_min:development", db.get_active_fact_readings("d"))

    def test_legacy_review_cannot_borrow_current_document_identity(self):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        db.save_fact_reading(_review_reading())
        conn = db.get_conn()
        composed = {"size_m2_min": 30, "size_m2_max": 50}
        self.assertEqual(catalog._apply_fact_readings("d", dict(composed))["size_m2_min"], 20)
        doc = db.get_document_by_drive_id("d", "doc-1")
        for relevance in ("review", "mismatch", "developer"):
            with self.subTest(relevance=relevance):
                result = catalog._apply_fact_readings(
                    "d", dict(composed), documents=[dict(doc, relevance=relevance)])
                self.assertEqual(result["size_m2_min"], 30)
        conn.execute("UPDATE fact_readings SET source_hash=NULL WHERE dev_slug='d'")
        conn.commit()
        result = catalog._apply_fact_readings("d", dict(composed))
        self.assertEqual(result["size_m2_min"], 30)
        self.assertNotIn("applied_readings", result)
        self.assertIn("size_m2_min:development", db.get_active_fact_readings("d"))

    def test_a_reading_applies_while_its_source_hash_matches(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_reading(source_id="doc-1", source_hash="hash-1"))
        composed = {"size_m2_min": 30, "size_m2_max": 50}
        structured = catalog._apply_fact_readings("d", dict(composed))
        self.assertEqual(structured["size_m2_min"], 20)
        self.assertEqual(structured["applied_readings"][0]["field"], "size_m2_min")

        self._set_document_md5("doc-1", "hash-2")
        stale = catalog._apply_fact_readings("d", dict(composed))
        self.assertEqual(stale["size_m2_min"], 30)
        self.assertNotIn("applied_readings", stale)
        self.assertEqual(stale["suppressed_readings"][0]["reason"],
                         "source document content changed")

    def test_a_changed_mapping_revision_makes_a_reading_inapplicable(self):
        self._insert_document(md5="h")
        self._insert_mapping(revision=1)
        db.save_fact_reading(_reading(source_id="doc-1", source_hash="h"))
        composed = {"size_m2_min": 30, "size_m2_max": 50}
        self.assertEqual(
            catalog._apply_fact_readings("d", dict(composed))["size_m2_min"], 20)
        self._insert_mapping(revision=2)
        suppressed = catalog._apply_fact_readings("d", dict(composed))
        self.assertEqual(suppressed["size_m2_min"], 30)
        self.assertEqual(suppressed["suppressed_readings"][0]["reason"],
                         "source mapping revision changed")

    def test_stale_invalidation_keeps_the_history(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_reading(source_id="doc-1", source_hash="hash-1"))
        self._set_document_md5("doc-1", "hash-2")
        invalidated = db.invalidate_stale_fact_readings("d")
        self.assertEqual([item["status"] for item in invalidated], ["stale"])
        self.assertEqual(db.get_active_fact_readings("d"), {})
        history = db.list_fact_readings(active_only=False)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["stale_reason"], "source document content changed")

    def test_an_operator_override_beats_an_ai_reading(self):
        db.save_fact_reading(_reading())
        structured = catalog._apply_fact_readings("d", {
            "size_m2_min": 350,
            "size_m2_max": 350,
            "manual_fact_overrides": {
                "size_m2_min": {"value": 350, "source_label": "Owner reference"},
                "size_m2_max": {"value": 350, "source_label": "Owner reference"},
            },
        })
        self.assertEqual(structured["size_m2_min"], 350)
        self.assertNotIn("applied_readings", structured)
        self.assertEqual(structured["suppressed_readings"][0]["reason"],
                         "operator_override")

    def test_concurrent_applies_leave_one_active_reading(self):
        import threading

        barrier = threading.Barrier(2)
        errors = []

        def worker(value):
            try:
                barrier.wait()
                db.save_fact_reading(
                    _reading(value=value, source_quote=f"{value} m2"))
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
            finally:
                db.close_conn()

        threads = [threading.Thread(target=worker, args=(value,))
                   for value in (20, 21)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        active = db.get_active_fact_readings("d")
        self.assertEqual(len(active), 1)
        self.assertIn(active["size_m2_min:development"]["value"], (20, 21))
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 2)


class ReadingValidationTest(_DbTest):
    def test_a_mismatched_supplied_hash_is_refused(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(input_hash="deadbeef"))

    def test_nan_and_boolean_values_are_refused(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(value=float("nan")))
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(value=True))

    def test_an_unknown_scope_is_refused(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(scope="unknown"))

    def test_an_inverted_bound_is_refused(self):
        db.save_fact_reading(_reading(field_name="size_m2_min", value=100,
                                      source_quote="100 m2"))
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(field_name="size_m2_max", value=50,
                                          source_quote="50 m2"))
        db.save_fact_reading(_reading(field_name="size_m2_max", value=120,
                                      source_quote="120 m2"))
        with self.assertRaises(ValueError):
            db.save_fact_reading(_reading(field_name="size_m2_min", value=130,
                                          source_quote="130 m2"))


class ReviewCommitTest(_DbTest):
    """S2: one commit contract — decision + readings, validated before write."""

    def _record(self, *, input_hash="review-input-1", decision="approve",
                payload=None, resolved_values=None):
        record = {
            "dev_slug": "d",
            "input_hash": input_hash,
            "review_version": "listing-review-1",
            "decision": decision,
            "payload": payload if payload is not None
            else {"decision": decision, "fields": []},
        }
        if resolved_values is not None:
            record["resolved_values"] = resolved_values
        return record

    def test_a_review_reading_needs_its_snapshot_identity(self):
        with self.assertRaises(ValueError):
            db.save_fact_reading(_review_reading(source_hash=None))
        with self.assertRaises(ValueError):
            db.save_fact_reading(_review_reading(review_input_hash=None))
        with self.assertRaises(ValueError):
            db.save_fact_reading(_review_reading(evidence_as_of=None))
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_a_review_reading_needs_a_quote_not_just_a_locator(self):
        self._insert_document(md5="hash-1")
        with self.assertRaises(ValueError) as context:
            db.save_fact_reading(_review_reading(
                source_quote=None,
                locator={"page": 2, "crop_hash": "deadbeef"},
            ))
        self.assertIn("source quote", str(context.exception))
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_a_review_hash_must_match_the_current_document(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_reading(value=20, source_quote="20 m2"))
        with self.assertRaises(ValueError) as context:
            db.save_fact_reading(_review_reading(source_hash="old-hash"))
        self.assertIn("source document content changed", str(context.exception))
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["value"], 20)

    def test_a_replay_of_a_superseded_reading_does_not_reactivate_it(self):
        self._insert_document(md5="hash-1")
        first = db.save_fact_reading(_review_reading(value=20, source_quote="20 m2"))
        db.save_fact_reading(_review_reading(
            value=21, source_quote="21 m2", review_input_hash="review-input-2",
        ))
        self.assertEqual(
            db.get_active_fact_readings("d")["size_m2_min:development"]["value"], 21)

        replay = db.save_fact_reading(_review_reading(value=20, source_quote="20 m2"))
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["status"], "superseded")
        self.assertEqual(
            db.get_active_fact_readings("d")["size_m2_min:development"]["value"], 21)

    def test_an_older_evidence_date_does_not_supersede_a_newer_reading(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_review_reading(value=20, evidence_as_of="2026-12-08"))
        older = db.save_fact_reading(_review_reading(
            value=21, source_quote="21 m2", evidence_as_of="2026-12-01",
        ))
        self.assertTrue(older.get("superseded_by_newer"))
        self.assertEqual(older["value"], 20)
        self.assertEqual(
            db.get_active_fact_readings("d")["size_m2_min:development"]["value"], 20)
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

    def test_same_input_hash_with_a_divergent_payload_is_a_review_conflict(self):
        stored = db.commit_review(self._record(), [])
        self.assertTrue(stored)
        with self.assertRaises(db.ReviewConflict):
            db.commit_review(
                self._record(payload={"decision": "approve",
                                      "fields": [{"name": "size_m2_min"}]}),
                [],
            )
        self.assertEqual(db.list_fact_readings(active_only=False), [])
        kept = db.get_listing_review_decision(
            "d", "review-input-1", "listing-review-1")
        self.assertEqual(kept["payload"], {"decision": "approve", "fields": []})

    def test_a_review_reading_must_match_the_committed_snapshot(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_review_reading(value=20, source_quote="20 m2"))
        with self.assertRaises(ValueError):
            db.commit_review(
                self._record(),
                [_review_reading(value=99, source_quote="99 m2")],
                source_documents={"doc-1": {"md5": "a-different-hash"}},
            )
        self.assertIsNone(db.get_listing_review_decision(
            "d", "review-input-1", "listing-review-1"))
        self.assertEqual(
            db.get_active_fact_readings("d")["size_m2_min:development"]["value"], 20)

    def test_a_valid_pair_commits_and_an_inverting_bound_is_rejected(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_review_reading(
            field_name="size_m2_min", value=70, source_quote="70 m2",
            review_input_hash="r1"))
        db.save_fact_reading(_review_reading(
            field_name="size_m2_max", value=130, source_quote="130 m2",
            review_input_hash="r1"))

        with self.assertRaises(ValueError):
            db.commit_review(
                self._record(input_hash="r2"),
                [_review_reading(field_name="size_m2_min", value=150,
                                 source_quote="150 m2", review_input_hash="r2")],
                source_documents={"doc-1": {"md5": "hash-1"}},
            )
        self.assertIsNone(db.get_listing_review_decision(
            "d", "r2", "listing-review-1"))
        self.assertEqual(
            db.get_active_fact_readings("d")["size_m2_min:development"]["value"], 70)

        stored = db.commit_review(
            self._record(input_hash="r3"),
            [
                _review_reading(field_name="size_m2_min", value=150,
                                source_quote="150 m2", review_input_hash="r3"),
                _review_reading(field_name="size_m2_max", value=200,
                                source_quote="200 m2", review_input_hash="r3"),
            ],
            source_documents={"doc-1": {"md5": "hash-1"}},
        )
        self.assertTrue(stored)
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["value"], 150)
        self.assertEqual(active["size_m2_max:development"]["value"], 200)

    def test_a_mid_commit_failure_leaves_neither_decision_nor_reading(self):
        self._insert_document(md5="hash-1")
        record = self._record(resolved_values={"size_m2_min": 20, "size_m2_max": 50})
        with mock.patch.object(db, "_save_fact_reading",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                db.commit_review(
                    record, [_review_reading(value=20)],
                    source_documents={"doc-1": {"md5": "hash-1"}},
                )
        self.assertIsNone(db.get_listing_review_decision(
            "d", "review-input-1", "listing-review-1"))
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_concurrent_commits_leave_one_active_validated_pair(self):
        import threading

        self._insert_document(md5="hash-1")
        barrier = threading.Barrier(2)
        errors = []

        def worker(minimum, maximum, tag):
            try:
                barrier.wait()
                db.commit_review(
                    self._record(
                        input_hash=tag,
                        payload={"decision": "approve", "fields": [], "tag": tag},
                        resolved_values={"size_m2_min": minimum,
                                         "size_m2_max": maximum},
                    ),
                    [
                        _review_reading(field_name="size_m2_min", value=minimum,
                                        source_quote=f"{minimum} m2",
                                        review_input_hash=tag),
                        _review_reading(field_name="size_m2_max", value=maximum,
                                        source_quote=f"{maximum} m2",
                                        review_input_hash=tag),
                    ],
                    source_documents={"doc-1": {"md5": "hash-1"}},
                )
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
            finally:
                db.close_conn()

        threads = [
            threading.Thread(target=worker, args=(70, 130, "r-a")),
            threading.Thread(target=worker, args=(150, 200, "r-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        active = db.get_active_fact_readings("d")
        self.assertEqual(len(active), 2)
        self.assertLessEqual(
            active["size_m2_min:development"]["value"],
            active["size_m2_max:development"]["value"],
        )


if __name__ == "__main__":
    unittest.main()
