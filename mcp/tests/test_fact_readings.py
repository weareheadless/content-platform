# -*- coding: utf-8 -*-
"""Settled readings: one active value per field and scope, with history."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import (catalog, config, db, facts, listing_review,
                         operations_service)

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


class DecisionReadingTest(unittest.TestCase):
    def test_a_reading_beats_the_extracted_range(self):
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 31, "scope": "development"},
            {"field": "size_m2_max", "value": 59, "scope": "development"},
        ]}
        readings = {
            "size_m2_min:development": {
                "field_name": "size_m2_min", "scope": "development", "value": 70},
            "size_m2_max:development": {
                "field_name": "size_m2_max", "scope": "development", "value": 130},
        }
        resolved = facts.resolve_facts(structured, current_readings=readings)
        self.assertEqual(resolved["values"]["size_m2_min"], 70)
        self.assertEqual(resolved["values"]["size_m2_max"], 130)

    def test_without_a_reading_the_resolved_view_never_lets_price_sqm_win(self):
        """Structural replacement for `test_without_a_reading_price_sqm_still_wins`.

        A document range 70–130 and a sampled 31–59 are both development scope,
        so they disagree: the one resolved view withholds the field instead of
        publishing the sampled range.
        """
        structured = {"fact_evidence": [
            {"field": "size_m2_min", "value": 70, "scope": "development"},
            {"field": "size_m2_max", "value": 130, "scope": "development"},
            {"field": "size_m2_min", "value": 31, "scope": "development",
             "source_kind": "price_sqm"},
            {"field": "size_m2_max", "value": 59, "scope": "development",
             "source_kind": "price_sqm"},
        ]}
        resolved = facts.resolve_facts(structured)["values"]
        self.assertEqual(resolved["size_m2_min"], None)
        self.assertEqual(resolved["size_m2_max"], None)
        self.assertNotEqual(resolved["size_m2_min"], 31)
    def test_only_corrected_readable_fields_become_readings(self):
        decision = {"fields": [
            {"name": "size_m2_min", "action": "correct", "value": 20,
             "scope": "development",
             "evidence": {"document": "MAIA ESP.pdf", "document_id": "doc-1",
                          "quote": "20 m2"}},
            {"name": "currency", "action": "propose_correction", "value": "USD",
             "reason": "prices in dollars",
             "evidence": {"document": "price.pdf", "quote": "USD 1,000,000"}},
            {"name": "bedrooms_min", "action": "omit", "reason_code": "conflict"},
        ]}
        readings = listing_review.readings_from_decision(decision, {"dev_slug": "d"})
        self.assertEqual(len(readings), 1)
        self.assertEqual(readings[0]["field_name"], "size_m2_min")
        self.assertEqual(readings[0]["source_quote"], "20 m2")
        self.assertEqual(readings[0]["reading_version"], facts.READING_VERSION)


    def test_an_areas_correction_expands_to_scalar_readings(self):
        decision = {"fields": [{
            "name": "areas", "action": "correct", "scope": "development",
            "value": [{"kind": "unspecified", "min": 77, "max": 150,
                       "scope": "development"},
                      {"kind": "lot", "min": 200, "max": 200,
                       "scope": "development"}],
            "evidence": {"document": "Memoria.pdf", "document_id": "d1",
                         "quote": "150 m2"},
        }]}
        readings = listing_review.readings_from_decision(decision, {"dev_slug": "d"})
        pairs = {(item["field_name"], item["value"]) for item in readings}
        self.assertEqual(pairs, {
            ("size_m2_min", 77), ("size_m2_max", 150),
            ("lot_area_m2_min", 200), ("lot_area_m2_max", 200),
        })


    def test_a_filename_does_not_invent_a_typology_scope(self):
        decision = {"fields": [{
            "name": "size_m2_min", "action": "correct", "value": 36,
            "scope": "development",
            "evidence": {"document": "1-Bedroom-D.png", "document_id": "d1",
                         "quote": "36 m2"},
        }]}
        readings = listing_review.readings_from_decision(decision, {"dev_slug": "d"})
        # The declared scope is honoured; the filename is never identity (INV-1).
        self.assertEqual(readings[0]["scope"], "development")

    def test_an_explicit_typology_scope_is_honoured(self):
        decision = {"fields": [{
            "name": "size_m2_min", "action": "correct", "value": 36,
            "scope": "1_bed",
            "evidence": {"document": "1-Bedroom-D.png", "document_id": "d1",
                         "quote": "36 m2"},
        }]}
        readings = listing_review.readings_from_decision(decision, {"dev_slug": "d"})
        self.assertEqual(readings[0]["scope"], "1_bed")

    def test_a_range_conflict_does_not_become_a_reading(self):
        decision = {
            "fields": [{
                "name": "size_m2_max", "action": "correct", "value": 66.92,
                "scope": "development",
                "evidence": {"document": "price-list.pdf", "document_id": "d1",
                             "quote": "25.82 | 4.44 | 30.26"},
            }],
            "conflicts": [{"field": "size_m2_max", "resolution": "range"}],
        }
        self.assertEqual(
            listing_review.readings_from_decision(decision, {"dev_slug": "d"}), [],
        )


    def test_a_range_object_is_not_written_to_a_scalar_field(self):
        decision = {"fields": [{
            "name": "bathrooms", "action": "correct",
            "value": {"min": 1, "max": 2}, "scope": "development",
            "evidence": {"document": "brochure.pdf", "document_id": "d1",
                         "quote": "1 to 2 bathrooms"},
        }]}
        self.assertEqual(
            listing_review.readings_from_decision(decision, {"dev_slug": "d"}), [],
        )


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
            "review_version": listing_review.REVIEW_VERSION,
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
            "d", "review-input-1", listing_review.REVIEW_VERSION)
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
            "d", "review-input-1", listing_review.REVIEW_VERSION))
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
            "d", "r2", listing_review.REVIEW_VERSION))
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
            "d", "review-input-1", listing_review.REVIEW_VERSION))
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


class ReviewedFactRepairTest(_DbTest):
    """Applying an existing review's source-bound omissions/corrections offline."""

    def _insert_document(self, *, file_id="doc-1", md5="hash-1"):
        super()._insert_document(file_id=file_id, md5=md5)
        conn = db.get_conn()
        conn.execute(
            "UPDATE documents SET local_path=?, mime_type='application/pdf' "
            "WHERE dev_slug='d' AND drive_file_id=?",
            (f"docs/{file_id}.pdf", file_id),
        )
        conn.commit()

    def _store_review(self, fields, *, decision="approve_with_omissions"):
        payload = operations_service.build_mcp_generated_payload("d")
        packet = listing_review.build_packet("d", payload=payload)
        decision_payload = {
            "decision": decision,
            "fields": fields,
            "packet": packet,
            "input_hash": packet["input_hash"],
            "review_version": listing_review.REVIEW_VERSION,
            "prompt_version": listing_review.PROMPT_VERSION,
        }
        return db.save_listing_review_decision({
            "dev_slug": "d",
            "input_hash": packet["input_hash"],
            "review_version": listing_review.REVIEW_VERSION,
            "decision": decision,
            "payload": decision_payload,
        })

    def _withhold_size(self, *, apply=True, fields=None):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        db.save_fact_reading(_reading(
            value=20, source_id="doc-1", source_hash="hash-1",
            source_quote="20 m2",
        ))
        stored = self._store_review([{
            "name": "size_m2_min", "action": "omit",
            "scope": "development", "reason_code": "size_conflict",
            "reason": "interior and total sizes conflict",
        }])
        result = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], fields=fields, apply=apply,
        )
        return stored, result

    def test_a_reviewed_omission_withholds_a_resolved_fact_and_keeps_history(self):
        stored, result = self._withhold_size()
        self.assertTrue(result["applied"])
        self.assertEqual(result["withheld_fields"], ["size_m2_max", "size_m2_min"])
        self.assertEqual(result["source_manifest_hash"],
                         listing_review.source_manifest_hash("d"))
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["action"], "withhold")
        self.assertEqual(active["size_m2_max:development"]["action"], "withhold")
        self.assertEqual(
            active["size_m2_min:development"]["review_input_hash"],
            result["review_input_hash"],
        )
        self.assertEqual(active["size_m2_min:development"]["mapping_revision"], 1)
        history = db.list_fact_readings(active_only=False)
        self.assertEqual(len(history), 3)
        self.assertTrue(any(
            item["value"] == 20 and item["status"] == "superseded"
            for item in history
        ))

        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertIsNone(structured["size_m2_min"])
        self.assertIsNone(structured["size_m2_max"])
        self.assertEqual(structured["resolution"]["size_m2_min"]["kind"], "withheld")
        self.assertEqual(structured["resolution"]["size_m2_max"]["kind"], "withheld")
        self.assertNotIn("applied_readings", structured)
        self.assertTrue(any(
            item["field"] == "size_m2_min" and item["status"] == "withheld"
            for item in structured["unresolved"]
        ))

        repeat = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=True)
        self.assertEqual([row["id"] for row in repeat["readings"]],
                         [row["id"] for row in result["readings"]])
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 3)
        again = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertEqual(again["size_m2_min"], structured["size_m2_min"])
        self.assertEqual(again["size_m2_max"], structured["size_m2_max"])
        self.assertEqual(again["resolution"], structured["resolution"])

    def test_a_reviewed_correction_writes_a_source_bound_reading(self):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        stored = self._store_review([{
            "name": "bathrooms", "action": "correct", "value": 2,
            "scope": "development",
            "evidence": {
                "document": "doc-1.pdf", "document_id": "doc-1",
                "quote": "2 bathrooms",
            },
        }], decision="approve")
        result = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=True)
        self.assertEqual(result["corrected_fields"], ["bathrooms"])
        reading = db.get_active_fact_readings("d")["bathrooms:development"]
        self.assertEqual(reading["value"], 2)
        self.assertEqual(reading["action"], "value")
        self.assertEqual(reading["source_hash"], "hash-1")
        self.assertEqual(reading["review_input_hash"],
                         result["review_input_hash"])
        self.assertEqual(reading["mapping_revision"], 1)
        self.assertEqual(reading["source_quote"], "2 bathrooms")
        structured = catalog._apply_fact_readings("d", {"bathrooms": 1})
        self.assertEqual(structured["bathrooms"], 2)
        self.assertEqual(structured["applied_readings"][0]["field"], "bathrooms")

        repeat = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=True)
        self.assertEqual([row["id"] for row in repeat["readings"]],
                         [row["id"] for row in result["readings"]])
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

    def test_an_unsupported_correction_is_reported_not_written(self):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        stored = self._store_review([
            {
                "name": "size_m2_min", "action": "omit",
                "scope": "development", "reason_code": "size_conflict",
            },
            {
                "name": "delivery", "action": "correct", "value": "MARCH 2027",
                "scope": "development",
                "evidence": {
                    "document": "doc-1.pdf", "document_id": "doc-1",
                    "quote": "MARCH 2027",
                },
            },
        ])
        result = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=True)
        self.assertEqual(result["withheld_fields"], ["size_m2_max", "size_m2_min"])
        self.assertEqual([item["field"] for item in result["unsupported"]],
                         ["delivery"])
        self.assertFalse(any(
            row["field_name"] == "delivery"
            for row in db.list_fact_readings(active_only=False)
        ))

    def test_changed_evidence_makes_the_withholding_inapplicable_and_stale(self):
        self._withhold_size()
        self._set_document_md5("doc-1", "hash-2")
        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertEqual(structured["size_m2_min"], 30)
        self.assertEqual(structured["size_m2_max"], 50)
        reasons = {item["field"]: item["reason"]
                   for item in structured["suppressed_readings"]}
        self.assertEqual(reasons["size_m2_min"], "source manifest changed")
        self.assertEqual(reasons["size_m2_max"], "source manifest changed")

        invalidated = db.invalidate_stale_fact_readings("d")
        self.assertEqual({item["field_name"] for item in invalidated},
                         {"size_m2_min", "size_m2_max"})
        self.assertTrue(all(item["status"] == "stale" for item in invalidated))
        self.assertTrue(all(item["stale_reason"] == "source manifest changed"
                            for item in invalidated))
        self.assertEqual(db.get_active_fact_readings("d"), {})
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 3)

    def test_changed_mapping_revision_makes_the_withholding_inapplicable(self):
        self._withhold_size()
        self._insert_mapping(revision=2)
        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertEqual(structured["size_m2_min"], 30)
        self.assertEqual(structured["size_m2_max"], 50)
        reasons = {item["field"]: item["reason"]
                   for item in structured["suppressed_readings"]}
        self.assertEqual(reasons["size_m2_min"], "source mapping revision changed")
        self.assertEqual(reasons["size_m2_max"], "source mapping revision changed")

    def test_a_stale_review_cannot_be_applied(self):
        stored, _ = self._withhold_size(apply=False)
        self._set_document_md5("doc-1", "hash-2")
        with self.assertRaises(listing_review.ReviewError):
            listing_review.apply_reviewed_facts(
                "d", decision_id=stored["id"], apply=True)
        self.assertFalse(any(
            item["action"] == "withhold"
            for item in db.list_fact_readings(active_only=False)
        ))
        self._set_document_md5("doc-1", "hash-1")
        self._insert_mapping(revision=2)
        with self.assertRaises(listing_review.ReviewError):
            listing_review.apply_reviewed_facts(
                "d", decision_id=stored["id"], apply=True)
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

    def test_changed_payload_with_unchanged_documents_is_refused(self):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        stored = self._store_review([{
            "name": "size_m2_min", "action": "omit",
            "scope": "development", "reason_code": "size_conflict",
        }])
        # Same documents and mapping, but the candidate payload moved: a new
        # reading changes the candidate identity.
        db.save_fact_reading(_reading(
            field_name="bathrooms", value=3, source_quote="3 bathrooms"))
        before = db.list_fact_readings(active_only=False)
        with self.assertRaises(listing_review.ReviewError):
            listing_review.apply_reviewed_facts(
                "d", decision_id=stored["id"], apply=True)
        after = db.list_fact_readings(active_only=False)
        self.assertEqual([row["id"] for row in after], [row["id"] for row in before])
        self.assertFalse(any(row["action"] == "withhold" for row in after))

    def test_missing_review_identity_fails_closed_without_writes(self):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        stored = db.save_listing_review_decision({
            "dev_slug": "d",
            "input_hash": "bogus-input",
            "review_version": listing_review.REVIEW_VERSION,
            "decision": "approve_with_omissions",
            "payload": {
                "decision": "approve_with_omissions",
                "fields": [{
                    "name": "size_m2_min", "action": "omit",
                    "scope": "development", "reason_code": "size_conflict",
                }],
                "packet": {
                    "dev_slug": "d",
                    "input_hash": "bogus-input",
                },
            },
        })
        with self.assertRaises(listing_review.ReviewError):
            listing_review.apply_reviewed_facts(
                "d", decision_id=stored["id"], apply=True)
        self.assertEqual(db.list_fact_readings(active_only=False), [])

    def test_changed_payload_after_apply_refuses_replay_without_writes(self):
        stored, _ = self._withhold_size()
        # Same documents and mapping, but an unrelated payload change arrives
        # after the withholding was applied. Exact repair hiding must not make
        # that changed candidate look reviewed again.
        db.save_fact_reading(_reading(
            field_name="bathrooms", value=3, source_quote="3 bathrooms"))
        before = db.list_fact_readings(active_only=False)
        with self.assertRaises(listing_review.ReviewError):
            listing_review.apply_reviewed_facts(
                "d", decision_id=stored["id"], apply=True)
        after = db.list_fact_readings(active_only=False)
        self.assertEqual([row["id"] for row in after],
                         [row["id"] for row in before])
        self.assertEqual([row["status"] for row in after],
                         [row["status"] for row in before])

    def test_review_identity_tampering_fails_closed_without_writes(self):
        stored, _ = self._withhold_size(apply=False)
        conn = db.get_conn()
        row = conn.execute(
            "SELECT payload_json, input_hash FROM listing_review_decisions WHERE id=?",
            (stored["id"],),
        ).fetchone()
        original_payload = json.loads(row["payload_json"])
        original_hash = row["input_hash"]

        def restore():
            conn.execute(
                "UPDATE listing_review_decisions SET payload_json=?, input_hash=? WHERE id=?",
                (json.dumps(original_payload, sort_keys=True),
                 original_hash, stored["id"]),
            )
            conn.commit()

        def call_with(payload, row_hash=None):
            conn.execute(
                "UPDATE listing_review_decisions SET payload_json=?, input_hash=? WHERE id=?",
                (json.dumps(payload, sort_keys=True),
                 original_hash if row_hash is None else row_hash, stored["id"]),
            )
            conn.commit()
            return listing_review.apply_reviewed_facts(
                "d", decision_id=stored["id"], apply=True)

        try:
            cases = []
            missing_source = json.loads(json.dumps(original_payload))
            missing_source["packet"].pop("source_coverage")
            cases.append(("missing source coverage", missing_source, None))
            missing_as_of = json.loads(json.dumps(original_payload))
            missing_as_of["packet"].pop("as_of")
            cases.append(("missing evidence date", missing_as_of, None))
            no_prompt = json.loads(json.dumps(original_payload))
            no_prompt.pop("prompt_version")
            cases.append(("missing payload prompt version", no_prompt, None))
            no_payload_hash = json.loads(json.dumps(original_payload))
            no_payload_hash.pop("input_hash")
            cases.append(("missing payload input fingerprint", no_payload_hash, None))
            wrong_payload_hash = json.loads(json.dumps(original_payload))
            wrong_payload_hash["input_hash"] = "0" * 64
            cases.append(("payload input fingerprint mismatch",
                          wrong_payload_hash, None))
            tampered_source = json.loads(json.dumps(original_payload))
            tampered_source["packet"]["source_coverage"]["documents"][0][
                "content_hash"] = "tampered"
            cases.append(("packet content fingerprint mismatch",
                          tampered_source, None))
            for label, payload, row_hash in cases:
                with self.subTest(label=label):
                    with self.assertRaises(listing_review.ReviewError):
                        call_with(payload, row_hash=row_hash)
                    self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)
            restore()
            with self.assertRaises(listing_review.ReviewError):
                call_with(original_payload, row_hash="0" * 64)
            self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)
        finally:
            restore()

    def test_interpretation_versions_are_checked_even_when_rehashed(self):
        stored, _ = self._withhold_size(apply=False)
        conn = db.get_conn()
        row = conn.execute(
            "SELECT payload_json, input_hash FROM listing_review_decisions WHERE id=?",
            (stored["id"],),
        ).fetchone()
        original_payload = json.loads(row["payload_json"])
        original_hash = row["input_hash"]

        def restore():
            conn.execute(
                "UPDATE listing_review_decisions SET payload_json=?, input_hash=? WHERE id=?",
                (json.dumps(original_payload, sort_keys=True),
                 original_hash, stored["id"]),
            )
            conn.commit()

        try:
            for key, value in (
                ("review_version", "listing-review-0"),
                ("prompt_version", "listing-review-prompt-0"),
                ("render_version", "source-context-0"),
            ):
                with self.subTest(field=key):
                    payload = json.loads(json.dumps(original_payload))
                    payload["packet"][key] = value
                    packet_hash = listing_review.input_hash(payload["packet"])
                    payload["packet"]["input_hash"] = packet_hash
                    payload["input_hash"] = packet_hash
                    conn.execute(
                        "UPDATE listing_review_decisions SET payload_json=?, input_hash=? WHERE id=?",
                        (json.dumps(payload, sort_keys=True),
                         packet_hash, stored["id"]),
                    )
                    conn.commit()
                    with self.assertRaises(listing_review.ReviewError):
                        listing_review.apply_reviewed_facts(
                            "d", decision_id=stored["id"], apply=True)
                    self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)
                    restore()
        finally:
            restore()

    def test_unmigrated_reading_reads_have_no_action_column_dependency(self):
        self._insert_document(md5="hash-1")
        db.save_fact_reading(_reading())
        # Simulate a live DB before the additive migration: drop the column and
        # keep reading through the normal catalog path.
        conn = db.get_conn()
        conn.execute("ALTER TABLE fact_readings DROP COLUMN action")
        conn.commit()
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["action"], "value")
        self.assertEqual(active["size_m2_min:development"]["value"], 20)
        history = db.list_fact_readings(active_only=False)
        self.assertEqual(history[0]["action"], "value")
        structured = catalog._apply_fact_readings(
            "d", {"size_m2_min": 30, "size_m2_max": 50})
        self.assertEqual(structured["size_m2_min"], 20)
        self._set_document_md5("doc-1", "hash-2")
        stale = db.invalidate_stale_fact_readings("d")
        self.assertEqual([item["id"] for item in stale], [active[
            "size_m2_min:development"]["id"]])
        # The additive migration then restores the column with the legacy
        # default, leaving the existing rows readable and unchanged.
        db.init_db()
        columns = {row["name"] for row in conn.execute(
            "PRAGMA table_info(fact_readings)")}
        self.assertIn("action", columns)
        stored = db.list_fact_readings(active_only=False)[0]
        self.assertEqual(stored["action"], "value")
        self.assertEqual(stored["status"], "stale")

    def test_an_operator_override_beats_a_reviewed_withholding(self):
        self._withhold_size()
        structured = catalog._apply_fact_readings("d", {
            "size_m2_min": 30,
            "size_m2_max": 50,
            "manual_fact_overrides": {
                "size_m2_min": {"value": 70, "source_label": "Owner reference"},
                "size_m2_max": {"value": 130, "source_label": "Owner reference"},
            },
        })
        self.assertEqual(structured["size_m2_min"], 70)
        self.assertEqual(structured["size_m2_max"], 130)
        self.assertEqual(structured["resolution"]["size_m2_min"]["kind"], "operator")
        self.assertEqual(structured["resolution"]["size_m2_max"]["kind"], "operator")
        suppressed = {item["field"]: item["reason"]
                      for item in structured["suppressed_readings"]}
        self.assertEqual(suppressed["size_m2_min"], "operator_override")
        self.assertEqual(suppressed["size_m2_max"], "operator_override")
        active = db.get_active_fact_readings("d")
        self.assertEqual(active["size_m2_min:development"]["action"], "withhold")
        self.assertEqual(active["size_m2_max:development"]["action"], "withhold")

    def _projection_fixture(self, *, status="Presale"):
        self._insert_document(md5="hash-1")
        self._insert_mapping(revision=1)
        db.update_development_fields("d", {
            "delivery": "Inmediata", "delivery_status": "ready",
            "status": status,
        })
        db.save_development_sale_class(
            "d", sale_class="presale", confidence="high",
            reasoning="The documents describe a future delivery.",
            prompt_version="test",
            evidence=[{"document": "doc-1.pdf", "quote": "Entrega 2025"}],
        )

    def _withhold_projection(self, name, *, apply=True):
        stored = self._store_review([{
            "name": name, "action": "omit", "scope": "development",
            "reason_code": "unsupported_claim",
            "reason": "the source documents do not establish the claim",
        }])
        result = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=apply,
        )
        return stored, result

    def test_a_reviewed_delivery_omission_withholds_the_whole_projection(self):
        self._projection_fixture()
        stored, result = self._withhold_projection("delivery")
        self.assertEqual(result["withheld_fields"], ["delivery"])
        active = db.get_active_fact_readings("d")
        row = active["delivery:development"]
        self.assertEqual(row["action"], "withhold")
        self.assertEqual(row["review_input_hash"], result["review_input_hash"])
        self.assertEqual(row["mapping_revision"], 1)
        self.assertEqual(
            row["locator"]["source_manifest_hash"],
            result["source_manifest_hash"],
        )

        payload = catalog.build_payload(
            db.get_development("d"), include_published=False)
        self.assertIsNone(payload["development"]["delivery"])
        self.assertIsNone(payload["development"]["delivery_status"])
        self.assertIsNone(payload["typed_facts"]["delivery"])
        typed = facts.typed_facts(payload["structured"], db.get_development("d"))
        self.assertIsNone(typed["delivery"])
        self.assertEqual(payload["development"]["listing_type"], "Presale")

        # Replay is idempotent and uses the decision's own repairs as baseline.
        repeat = listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=True)
        self.assertEqual([row["id"] for row in repeat["readings"]],
                         [row["id"] for row in result["readings"]])
        self.assertEqual(len(db.list_fact_readings(active_only=False)), 1)

    def test_a_reviewed_listing_type_omission_clears_class_projections(self):
        self._projection_fixture()
        _stored, result = self._withhold_projection("listing_type")
        self.assertEqual(result["withheld_fields"], ["listing_type"])
        self.assertEqual(
            db.get_active_fact_readings("d")["listing_type:development"]["action"],
            "withhold",
        )
        payload = catalog.build_payload(
            db.get_development("d"), include_published=False)
        self.assertIsNone(payload["development"]["status"])
        self.assertIsNone(payload["development"]["listing_type"])
        self.assertIsNone(payload["structured"]["listing_type"])
        self.assertEqual(payload["structured"]["listing_type_evidence"], [])
        self.assertEqual(payload["structured"]["listing_type_conflicts"], [])
        self.assertEqual(payload["development"]["delivery"], "Inmediata")

    def test_a_sale_class_omission_withholds_the_same_class_projection(self):
        self._projection_fixture()
        _stored, result = self._withhold_projection("sale_class")
        self.assertEqual(result["withheld_fields"], ["sale_class"])
        self.assertIn("sale_class:development",
                      db.get_active_fact_readings("d"))
        payload = catalog.build_payload(
            db.get_development("d"), include_published=False)
        self.assertIsNone(payload["development"]["listing_type"])
        self.assertIsNone(payload["structured"]["listing_type"])

    def test_pinned_and_candidate_reads_do_not_resurrect_withheld_claims(self):
        self._projection_fixture()
        stale_payload = {
            "development": {
                "name": "D", "delivery": "Inmediata",
                "delivery_status": "ready", "status": "Presale",
                "listing_type": "Presale", "price_history": {},
            },
            "structured": {
                "listing_type": "Presale",
                "listing_type_evidence": [{"quote": "Entrega 2025"}],
                "listing_type_conflicts": [],
                "sale_class": "presale",
                "sale_class_evidence": [{"quote": "Entrega 2025"}],
            },
            "typed_facts": {
                "as_of": "2026-12-08",
                "delivery": {"raw": "Inmediata", "planned": None,
                             "state": "ready"},
            },
        }
        _insert_publication("d", stale_payload)
        stored = self._store_review([
            {"name": "delivery", "action": "omit",
             "scope": "development", "reason_code": "unsupported_claim"},
            {"name": "listing_type", "action": "omit",
             "scope": "development", "reason_code": "unsupported_claim"},
        ])
        listing_review.apply_reviewed_facts(
            "d", decision_id=stored["id"], apply=True)

        dev = db.get_development("d")
        published = catalog.build_payload(
            dev, include_published=True, require_published=True)
        candidate = catalog.build_candidate_payload("d")
        fresh = catalog.build_payload(dev, include_published=False)
        for payload in (published, candidate, fresh):
            self.assertIsNone(payload["development"]["delivery"])
            self.assertIsNone(payload["development"]["delivery_status"])
            self.assertIsNone(payload["development"]["status"])
            self.assertIsNone(payload["development"]["listing_type"])
            self.assertIsNone(payload["structured"]["listing_type"])
            self.assertEqual(
                payload["structured"]["listing_type_evidence"], [])
            self.assertEqual(payload["structured"]["listing_type_conflicts"], [])
            self.assertIsNone(payload["typed_facts"]["delivery"])
        self.assertIsNone(published["structured"].get("sale_class"))
        self.assertFalse(published["structured"].get("sale_class_evidence"))
        # The frozen revision itself is untouched.
        frozen = db.get_latest_publication_revision("d", "mcp")["payload"]
        self.assertEqual(frozen["development"]["delivery"], "Inmediata")
        self.assertEqual(frozen["structured"]["listing_type"], "Presale")
        self.assertEqual(frozen["structured"]["sale_class"], "presale")

    def test_operator_resale_still_beats_a_class_withholding(self):
        self._projection_fixture(status="Resale")
        _stored, result = self._withhold_projection("listing_type")
        self.assertEqual(result["withheld_fields"], ["listing_type"])
        payload = catalog.build_payload(
            db.get_development("d"), include_published=False)
        self.assertEqual(payload["development"]["status"], "Resale")
        self.assertEqual(payload["development"]["listing_type"], "Resale")

    def test_a_changed_source_manifest_makes_projection_withholding_inapplicable(self):
        self._projection_fixture()
        self._withhold_projection("delivery")
        self._set_document_md5("doc-1", "hash-2")
        dev = db.get_development("d")
        payload = catalog.build_payload(dev, include_published=False)
        self.assertEqual(payload["development"]["delivery"], "Inmediata")
        self.assertEqual(payload["development"]["delivery_status"], "ready")
        self.assertEqual(facts.active_withholding_groups("d"), {})
        stale = db.invalidate_stale_fact_readings("d")
        self.assertEqual({item["field_name"] for item in stale}, {"delivery"})
        self.assertEqual(
            db.get_active_fact_readings("d").get("delivery:development"), None)


if __name__ == "__main__":
    unittest.main()
