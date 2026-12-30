"""Isolated regression coverage for live-page prose checks."""
import os
import tempfile
import unittest
from unittest import mock

from mcp_server import susi_validate


class Response:
    status_code = 200

    def __init__(self, text):
        self.text = text


class LiveProseRegressionTest(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.data_dir.cleanup)
        self.env = mock.patch.dict(os.environ, {"MCP_DATA_DIR": self.data_dir.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.row = {
            "slug": "sample", "title": "Sample", "titleEs": "Muestra",
            "priceFrom": None, "heroImage": {},
        }

    def check_page(self, page):
        return susi_validate.check_live(self.row, get=lambda url, **kwargs: Response(page))

    def test_stale_spanish_body_does_not_pass_on_matching_price(self):
        self.row.update(description="<p>TV room.</p>", descriptionEs="<p>Sala de TV.</p>")
        findings = self.check_page('<div class="ld-chapter__body"><p>TV room.</p></div>')
        self.assertEqual(sum("missing from visible story" in f for f in findings), 1)
        self.assertTrue(any("descriptionEs" in f for f in findings))

    def test_repeated_plain_prose_within_a_block_is_found(self):
        page = """
        <div class="ld-story__lede">
          A bright home near the coast. A bright home near the coast.
        </div>
        """
        findings = self.check_page(page)
        self.assertEqual(sum("repeated visible prose" in finding for finding in findings), 2)
        self.assertTrue(any("/es/real-estate-listings/sample" in f for f in findings))

    def test_repeated_html_paragraph_across_lede_and_chapter_is_found(self):
        page = """
        <div class="ld-story__lede"><p>Thoughtfully designed homes near the coast.</p></div>
        <section class="ld-chapter__body"><p>Thoughtfully designed homes near the coast.</p></section>
        """
        findings = self.check_page(page)
        self.assertEqual(sum("repeated visible prose" in finding for finding in findings), 2)

    def test_scripts_metadata_and_amenity_lists_are_not_prose(self):
        page = """
        <meta name="description" content="Thoughtfully designed homes near the coast.">
        <script>const copy = "Thoughtfully designed homes near the coast.";</script>
        <div class="ld-story__lede"><p>Thoughtfully designed homes near the coast.</p>
          <ul><li>Thoughtfully designed homes near the coast.</li></ul>
        </div>
        <div class="ld-chapter__body"><p>A separate chapter description.</p></div>
        """
        self.assertFalse(any("repeated visible prose" in f for f in self.check_page(page)))

    def test_both_missing_descriptions_are_allowed_but_one_sided_is_not(self):
        row = {"title": "Sample", "titleEs": "Muestra", "summary": "A simple summary.",
               "summaryEs": "Un resumen sencillo.", "description": "", "descriptionEs": ""}
        self.assertFalse(any(f.startswith("description") for f in susi_validate._text_findings(row)))
        row["descriptionEs"] = "Una descripción."
        self.assertIn("description: empty", susi_validate._text_findings(row))

    def test_description_repeating_summary_prefix_is_found_in_both_locales(self):
        row = {
            "summary": "A calm place near the coast.",
            "description": "<p>A calm place near the coast. More details follow.</p>",
            "summaryEs": "Un lugar tranquilo junto al mar.",
            "descriptionEs": "<p>Un lugar tranquilo junto al mar. Hay más detalles.</p>",
        }
        findings = susi_validate.prose_findings(row)
        self.assertIn("description: starts with the same prose as summary", findings)
        self.assertIn("descriptionEs: starts with the same prose as summaryEs", findings)


if __name__ == "__main__":
    unittest.main()
