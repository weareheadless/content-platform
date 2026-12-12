# -*- coding: utf-8 -*-
"""Listing subject identity (S11): what a row sells, and which unit it is.

The live catalogue had no listing-subject identity at all, so `aak-g01` (one
resale unit) could inherit its project's "from" price. These cover the additive
migration, the derivation that is provable from existing data, the operator
override, and the down/verify path.
"""
from __future__ import annotations

import unittest
import uuid

from mcp_server import db


def _slug(prefix="subject-test"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _insert(slug, name, **fields):
    db.insert_development({"slug": slug, "name": name, "location": "Tulum",
                           "source": "manual", **fields})
    return slug


class UnitCodeTest(unittest.TestCase):
    def test_a_letter_digit_suffix_is_a_unit_code(self):
        self.assertEqual(db.unit_code_from_slug("aak-g01"), ("aak", "G01"))
        self.assertEqual(db.unit_code_from_slug("magia-102g"), ("magia", "102G"))

    def test_a_bare_number_is_a_name_not_a_unit(self):
        # These are live development names, not unit codes.
        for slug in ("alux-33", "torre-10", "mistiq-temple-2", "blu-38",
                     "humana-fase-2", "spirit-1978"):
            self.assertIsNone(db.unit_code_from_slug(slug), slug)

    def test_a_suffix_without_a_digit_is_not_a_unit(self):
        self.assertIsNone(db.unit_code_from_slug("selva-real-fase"))


class SubjectDerivationTest(unittest.TestCase):
    def test_a_unit_needs_a_parent_row_to_exist(self):
        parent = _insert(_slug("aak"), "AAK Subject Test")
        unit = _insert(f"{parent}-g01", "AAK Subject Test G01")
        derived = db.derive_subject_identity(unit)
        self.assertEqual(derived["subject_kind"], "unit")
        self.assertEqual(derived["parent_slug"], parent)
        self.assertEqual(derived["unit_code"], "G01")

    def test_a_code_suffix_without_a_parent_is_a_development(self):
        slug = _insert(_slug("orphan") + "-g01", "Orphan G01")
        derived = db.derive_subject_identity(slug)
        self.assertEqual(derived["subject_kind"], "development")
        self.assertIsNone(derived["parent_slug"])

    def test_a_plain_name_is_a_development(self):
        slug = _insert(_slug("plain"), "Plain Development")
        self.assertEqual(db.derive_subject_identity(slug)["subject_kind"],
                         "development")

    def test_an_unclassified_row_is_derived_on_read(self):
        parent = _insert(_slug("read"), "Read Parent")
        unit = f"{parent}-g02"
        _insert(unit, "Read Parent G02")
        db.get_conn().execute(
            "UPDATE developments SET subject_kind = NULL, parent_slug = NULL, "
            "unit_code = NULL WHERE slug = ?", (unit,))
        db.get_conn().commit()
        identity = db.subject_identity(db.get_development(unit))
        self.assertEqual(identity["subject_kind"], "unit")
        self.assertEqual(identity["parent_slug"], parent)


class SubjectMigrationTest(unittest.TestCase):
    def test_the_columns_exist_after_init(self):
        columns = {row[1] for row in db.get_conn().execute(
            "PRAGMA table_info(developments)").fetchall()}
        self.assertTrue({"subject_kind", "parent_slug", "unit_code"} <= columns)

    def test_backfill_is_idempotent_and_never_overwrites_an_operator_value(self):
        parent = _insert(_slug("fill"), "Fill Parent")
        unit = _insert(f"{parent}-g03", "Fill Parent G03")
        db.get_conn().execute(
            "UPDATE developments SET subject_kind = NULL WHERE slug = ?", (unit,))
        db.get_conn().commit()
        db.backfill_subject_identity()
        self.assertEqual(db.subject_identity(unit)["unit_code"], "G03")
        # An operator's answer stands; the backfill only fills NULL rows.
        db.set_development_subject(unit, subject_kind="development")
        db.backfill_subject_identity()
        self.assertEqual(db.subject_identity(unit)["subject_kind"], "development")

    def test_operator_override_requires_a_real_parent(self):
        unit = _insert(_slug("override") + "-g04", "Override G04")
        with self.assertRaises(ValueError):
            db.set_development_subject(unit, subject_kind="unit")
        with self.assertRaises(ValueError):
            db.set_development_subject(
                unit, subject_kind="unit", parent_slug="no-such-parent")
        parent = _insert(_slug("override-parent"), "Override Parent")
        self.assertTrue(db.set_development_subject(
            unit, subject_kind="unit", parent_slug=parent, unit_code="g04"))
        identity = db.subject_identity(db.get_development(unit))
        self.assertEqual(identity["subject_kind"], "unit")
        self.assertEqual(identity["parent_slug"], parent)
        self.assertEqual(identity["unit_code"], "G04")

    def test_unknown_kind_is_refused(self):
        slug = _insert(_slug("kind"), "Kind Test")
        with self.assertRaises(ValueError):
            db.set_development_subject(slug, subject_kind="building")

    def test_census_reports_units_and_inconsistencies(self):
        parent = _insert(_slug("census"), "Census Parent")
        _insert(f"{parent}-g05", "Census Parent G05")
        census = db.subject_identity_census()
        self.assertEqual(census["units_without_parent"], [])
        self.assertEqual(census["units_without_code"], [])

    def test_the_down_path_unclassifies_without_dropping_the_columns(self):
        parent = _insert(_slug("down"), "Down Parent")
        unit = _insert(f"{parent}-g06", "Down Parent G06")
        db.set_development_subject(
            unit, subject_kind="unit", parent_slug=parent, unit_code="G06")
        with self.assertRaises(ValueError):
            db.clear_subject_identity()
        db.clear_subject_identity(confirm=True)
        row = db.get_development(unit)
        self.assertIsNone(row["subject_kind"])
        # Readers still answer, by derivation, so nothing breaks while down.
        self.assertEqual(db.subject_identity(row)["subject_kind"], "unit")


if __name__ == "__main__":
    unittest.main()
