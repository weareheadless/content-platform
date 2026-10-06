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
