# -*- coding: utf-8 -*-
"""A developer entity is derived, documented and never invented.

These pin the three rules the catalogue already depends on: a marketer is not a
developer, two spellings of one company merge, and a phrase that is not a company
is refused rather than becoming an entity with a page.
"""
from __future__ import annotations

import unittest

from mcp_server import developer_entity as developer


class IdentityTest(unittest.TestCase):
    def test_spelling_variants_merge_into_one_developer(self):
        for left, right in (
            ("SIMCA", "SIMCA Desarrollos"),
            ("Grupo Emerita", "GRUPO EMÉRITA"),
            ("Grupo Emerita", "Emerita Grupo"),
            ("Cocay Real Estate S.A. de C.V.", "Cocay Real Estate"),
        ):
            self.assertEqual(developer.developer_key(left), developer.developer_key(right),
                             f"{left!r} and {right!r} must be one developer")

    def test_different_companies_stay_apart(self):
        self.assertNotEqual(developer.developer_key("SIMCA"), developer.developer_key("DINTSA"))

    def test_a_name_with_no_identifying_words_is_not_an_entity(self):
        # Only legal suffixes: nothing left that could identify a company.
        self.assertIsNone(developer._clean_name("Grupo S.A. de C.V."))
        self.assertIsNone(developer._clean_name(""))

    def test_a_cross_reference_is_not_a_company(self):
        """A price list names another development as a reference.

        The extraction returned that phrase in `developer_name` for rio-tulum;
        publishing it would create a developer page for a building.
        """
        self.assertIsNone(developer._clean_name("AKUA reference"))
        self.assertIsNone(developer._clean_name("Reference"))

    def test_a_sentence_is_not_a_name(self):
        self.assertIsNone(developer._clean_name(
            "This development is offered by a company that did not wish to be named here"))

    def test_slug_is_stable_and_url_safe(self):
        self.assertEqual(developer.developer_slug("GRUPO EMÉRITA"), "grupo-emerita")
        self.assertEqual(developer.developer_slug("Grupo Emerita"), "grupo-emerita")
        self.assertEqual(developer.developer_slug("Cocay Real Estate S.A. de C.V."),
                         "cocay-real-estate-s-a-de-c-v")

    def test_a_real_company_survives_the_guard(self):
        for name in ("MAP Real Estate", "DINTSA GRUPO INMOBILIARIO", "Menesse"):
            self.assertEqual(developer._clean_name(name), name)


class MergeTest(unittest.TestCase):
    """Two spellings of one company merge; two companies sharing a place do not."""

    def test_an_expanded_name_is_one_company(self):
        for left, right in (
            ("ACU Desarrollos", "ACU Developments"),
            ("GIRA®", "GIRA® Capital Inmobiliario"),
            ("EKAB TULUM", "Grupo Ekab Tulum"),
            ("Mangrove", "Mangrove Partners"),
        ):
            self.assertTrue(developer.same_developer(left, right),
                            f"{left!r} and {right!r} are one company")

    def test_a_name_made_only_of_business_words_is_not_an_entity(self):
        """`Inversiones Capital` reduces to `capital` and named nobody.

        An earlier merge folded 3L.CAPITAL, Blanca Capital, Eleva Capital and GIRA
        onto it, which is how four real companies became one.
        """
        self.assertIsNone(developer._clean_name("Inversiones Capital"))
        self.assertFalse(developer.same_developer("Inversiones Capital",
                                                  "GIRA® Capital Inmobiliario"))

    def test_a_business_word_alone_does_not_identify(self):
        self.assertFalse(developer.same_developer("GRUPO URBANA",
                                                  "GRUPO CONTRATA URBANA"))

    def test_a_shared_place_name_does_not_merge_two_companies(self):
        """`Tulum Real Estate` and `Tulum Developments` are not the same business.

        The write-path matcher (`developer.developer_names_match`) is permissive on
        purpose and would merge these; creating entities needs the stricter rule.
        """
        for left, right in (
            ("Tulum Real Estate", "Tulum Developments"),
            ("Tulum", "Tulum Developments"),
            ("Grupo Ekab Tulum", "Grupo MDC"),
        ):
            self.assertFalse(developer.same_developer(left, right),
                             f"{left!r} and {right!r} must stay apart")


class EvidenceTest(unittest.TestCase):
    def test_a_developer_never_comes_from_a_marketer(self):
        """The marketer column is never read as a developer name.

        `developer.clear_legacy_marketer_developer` already deletes a developer
        field that merely repeats a marketer, so building the entity from the
        marketer column would contradict the rest of the pipeline. A development
        with a marketer but no document-stated developer must stay unnamed.
        """
        from unittest import mock

        development = {"slug": "x", "marketer": "TULUM REAL ESTATE", "name": "X"}
        with mock.patch.object(developer.db, "get_conn") as get_conn:
            get_conn.return_value.execute.return_value.fetchall.return_value = []
            self.assertIsNone(developer.collect(development["slug"]),
                              "a marketer alone must not produce a developer")


if __name__ == "__main__":
    unittest.main()
