# -*- coding: utf-8 -*-
"""Settled readings: one active value per field and scope, with history."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp_server import catalog, config, db, facts, listing_review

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


if __name__ == "__main__":
    unittest.main()
