# -*- coding: utf-8 -*-
"""Tests for the dynamic listing pages (web/landing.py).

The listing is a read-only, server-rendered card built from
catalog.build_payload — Webflow owns the navbar/contact form around the
iframe. These tests verify the template renders the key sections and that
unknown slugs 404.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import landing  # noqa: E402


def _sample_payload() -> dict:
    return {
        "development": {
            "name": "Purple Savage", "location": "Playa del Carmen",
            "property_type": "Condo", "delivery": "nov-2027",
            "delivery_status": "under_construction", "zone": "Centro",
            "developer": "IN-CAP", "marketer": "THE AGENCY", "last_verified": None,
        },
        "structured": {
            "price_range": "2,350,000 - 5,320,000 MXN", "currency": "MXN",
            "unit_types": "Studio, 1 & 2 Bed", "amenities": ["pool", "gym"],
            "financing_plan": "20% down + 36 monthly payments",
            "description": "56-unit development", "confidence": 0.6,
        },
        "price_per_sqm": {"values": {"studio": 65000.0, "price_1_bed": 70000.0},
                          "currency": "MXN"},
        "documents": {
            "primary": [{"label": "Price List", "name": "Junio.pdf",
                         "url": "https://x/p.pdf"}],
            "secondary": [], "other": [],
        },
        "gallery": [{"url": "https://x/a.webp", "caption": "modern building",
                     "name": "a.webp"}],
        "construction_updates": [],
        "videos": [],
        "stats": {"total_documents": 1, "total_images": 1},
    }


class LandingPageTest(unittest.TestCase):
    def test_renders_full_listing(self):
        dev = {"slug": "purple-savage"}
        with mock.patch.object(landing.catalog, "build_payload",
                               return_value=_sample_payload()):
            ctx = landing._listing_context(dev)
        html = landing._env.get_template("landing.html").render(**ctx)
        self.assertIn("Purple Savage", html)
        self.assertIn("IN-CAP", html)
        self.assertNotIn("THE AGENCY", html)
        self.assertIn("under construction", html)
        self.assertIn("2,350,000 - 5,320,000 MXN", html)
        self.assertIn("Price / m²", html)
        self.assertIn("65,000", html)
        self.assertIn("pool", html)
        self.assertIn("modern building", html)
        self.assertIn("Junio.pdf", html)
        # financing plan surfaces in the Overview box
        self.assertIn("Financing", html)
        self.assertIn("20% down + 36 monthly payments", html)
        # quality note text is split by markup tags — assert on the pieces
        self.assertIn("Data quality:", html)
        self.assertIn("partial (60%)", html)

    def test_no_quality_note_when_confident(self):
        p = _sample_payload()
        p["structured"]["confidence"] = 0.9
        with mock.patch.object(landing.catalog, "build_payload", return_value=p):
            ctx = landing._listing_context({"slug": "x"})
        html = landing._env.get_template("landing.html").render(**ctx)
        self.assertNotIn("Data quality:", html)

    def test_unknown_dev_returns_404(self):
        from fastapi import HTTPException
        with mock.patch.object(landing.config, "ensure_dirs"), \
             mock.patch.object(landing.db, "init_db"), \
             mock.patch.object(landing.db, "get_development", return_value=None):
            with self.assertRaises(HTTPException):
                landing.listing("does-not-exist")


if __name__ == "__main__":
    unittest.main()
