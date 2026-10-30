# -*- coding: utf-8 -*-
"""Tests for brochure-style Webflow rich-text formatting."""
import unittest

from mcp_server import brochure_html


class BrochureHtmlTest(unittest.TestCase):
    def test_overview_becomes_fact_tiles_and_sections(self):
        source = (
            "<h2>G1 at Aak Condo Tulum</h2>"
            "<p>G1 is a ground-floor one-bedroom condo in Region 15, Tulum.</p>"
            "<h3>Unit and layout</h3><p>Direct access and an indoor-outdoor connection.</p>"
            "<h3>Property facts</h3><ul>"
            "<li><strong>Bedrooms:</strong> 1</li>"
            "<li><strong>Interior area:</strong> 68 m² (732 sq ft)</li>"
            "<li><strong>HOA:</strong> MXN 2,515 per month</li>"
            "</ul>"
            "<h3>Location</h3><p>Minutes from the beach and town.</p>"
        )
        rendered = brochure_html.format_overview_html(source)

        self.assertIn('data-mcp-brochure="overview"', rendered)
        self.assertIn("G1 at Aak Condo Tulum", rendered)
        self.assertIn("At a glance", rendered)
        self.assertIn("Bedrooms", rendered)
        self.assertIn("68 m² (732 sq ft)", rendered)
        self.assertIn("MXN 2,515 per month", rendered)
        self.assertIn("Unit and layout", rendered)
        self.assertIn("Minutes from the beach and town.", rendered)
        self.assertNotIn("<h2>G1 at Aak Condo Tulum</h2>", rendered)

    def test_amenities_become_cards_with_icons_and_copy(self):
        source = (
            "<ul>"
            "<li>🏊 <strong>Rooftop Pool:</strong> A quiet pool with jungle views.</li>"
            "<li>🏋️ <strong>Fitness Center:</strong> Cardio and strength equipment.</li>"
            "</ul>"
        )
        rendered = brochure_html.format_amenities_html(
            source, title="Wellness & Recreation",
        )

        self.assertIn('data-mcp-brochure="amenities"', rendered)
        self.assertIn("Wellness &amp; Recreation", rendered)
        self.assertIn("Rooftop Pool", rendered)
        self.assertIn("A quiet pool with jungle views.", rendered)
        self.assertIn("Fitness Center", rendered)
        self.assertIn("🏊", rendered)
        self.assertEqual(rendered.count("box-shadow:0 1px 2px"), 2)

    def test_neighborhood_lead_keeps_inline_text_and_builds_poi_cards(self):
        source = (
            "An address that places the soul of Tulum at your doorstep. "
            "<strong>AAK G01</strong> is positioned near the beach.<br><br>"
            "<h3>The Doorstep Experience</h3>"
            "A short walk reaches local cafes.<br><br>"
            '<ul><li>☕️ <a href="https://maps.example/cafe">Nimai café</a> - '
            "A calm spot for coffee.</li></ul>"
        )
        rendered = brochure_html.format_neighborhood_html(source)

        self.assertIn('data-mcp-brochure="neighborhood"', rendered)
        self.assertIn("AAK G01", rendered)
        self.assertLess(rendered.index("An address"), rendered.index("AAK G01"))
        self.assertIn("The Doorstep Experience", rendered)
        self.assertIn('href="https://maps.example/cafe"', rendered)
        self.assertIn("Nimai café", rendered)
        self.assertIn("A calm spot for coffee.", rendered)

    def test_formatted_html_is_not_wrapped_twice(self):
        source = "<h2>Property</h2><p>A residence.</p>"
        once = brochure_html.format_overview_html(source)
        twice = brochure_html.format_overview_html(once)
        self.assertEqual(once, twice)
