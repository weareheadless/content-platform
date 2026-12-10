# -*- coding: utf-8 -*-
"""A Wix 200 is not proof the field changed: compare stable facts, not prose."""
from __future__ import annotations

import unittest

from mcp_server import wix_service


def _item(**data):
    return {"dataItem": {"data": data}}


class FieldVerificationTest(unittest.TestCase):
    def test_a_stale_title_is_reported(self):
        self.assertEqual(
            wix_service._field_mismatches(
                _item(title="Old"), {"title": "New"},
            ),
            ["title"],
        )

    def test_a_stale_built_area_is_reported(self):
        self.assertEqual(
            wix_service._field_mismatches(
                _item(builtArea=782.3), {"builtArea": 164.97},
            ),
            ["builtArea"],
        )

    def test_a_stale_meta_description_is_not_a_delivery_gate(self):
        # Wix does not always store this SEO field on update; the sync logs it
        # rather than failing a page whose buyer-facing facts are current.
        self.assertEqual(
            wix_service._field_mismatches(
                _item(metaDescription="One Laguna: 782.3 m² built"),
                {"metaDescription": "One Laguna: 164.97 m² built"},
            ),
            [],
        )

    def test_a_frozen_price_is_not_a_delivery_gate(self):
        # `priceFrom` stays frozen until the source price moves; a re-converted
        # USD figure tracks FX, not the listing.
        self.assertEqual(
            wix_service._field_mismatches(
                _item(priceFrom=183498.0), {"priceFrom": 182960.0},
            ),
            [],
        )

    def test_a_rewritten_description_is_not_a_failed_sync(self):
        self.assertEqual(
            wix_service._field_mismatches(
                _item(description="<p>A different writer run</p>"),
                {"description": "<p>Built Area: 164.97 m²</p>"},
            ),
            [],
        )

    def test_matching_fields_are_clean(self):
        fields = {"title": "X", "builtArea": 130.0}
        self.assertEqual(
            wix_service._field_mismatches(_item(title="X", builtArea=130), fields),
            [],
        )


if __name__ == "__main__":
    unittest.main()
