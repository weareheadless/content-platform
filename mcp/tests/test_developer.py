# -*- coding: utf-8 -*-
"""Tests for the developer/marketer identity boundary."""
import unittest

from mcp_server import developer


class DeveloperIdentityTest(unittest.TestCase):
    def test_marketer_is_never_used_as_developer(self):
        self.assertIsNone(developer.explicit_developer_name({
            "marketer": "THE AGENCY",
        }))

    def test_explicit_developer_wins_over_marketer(self):
        self.assertEqual(
            developer.explicit_developer_name({
                "developer": "IN-CAP",
                "marketer": "THE AGENCY",
            }),
            "IN-CAP",
        )

    def test_developer_name_variants_are_the_same_company(self):
        for supplied, generated in (
            ("Urban Homes", "Urban Homes Developers"),
            ("Endemico", "Grupo Endémico"),
            ("IN-CAP", "IN-CAP (Inversiones Capital)"),
            ("Maya Ocean Real Estate", "Maya Ocean"),
            ("Grupo GW", "GW Desarrollos"),
        ):
            self.assertTrue(
                developer.developer_names_match(supplied, generated),
                f"{supplied!r} should match {generated!r}",
            )

    def test_different_developer_names_are_rejected(self):
        for supplied, generated in (
            ("AMARANTO | ARQUITECTURA E INTERIORISMO", "Naj Realty"),
            ("NOAH", "Somos una empresa Mexicana de origen italiano"),
            ("Urban Homes", "Urban Living"),
        ):
            self.assertFalse(
                developer.developer_names_match(supplied, generated),
                f"{supplied!r} should not match {generated!r}",
            )

    def test_cleanup_only_clears_an_exact_marketer_alias(self):
        self.assertEqual(
            developer.clear_legacy_marketer_developer(
                {"marketer": "THE AGENCY"},
                {"developer": "the agency"},
            ),
            {"developer": None},
        )
        self.assertEqual(
            developer.clear_legacy_marketer_developer(
                {"marketer": "THE AGENCY"},
                {"developer": "IN-CAP"},
            ),
            {},
        )


if __name__ == "__main__":
    unittest.main()
