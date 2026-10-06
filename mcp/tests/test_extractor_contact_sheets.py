# -*- coding: utf-8 -*-
"""Tests for the full-document contact-sheet renderer.

The whole point (2026-08-11): long project brochures (20-40 pages) previously
only ever reached the vision model as the FIRST 3 pages (hardcoded max_pages=3
in extract_info), so late-page details (reception, landscaping, design) were
silently dropped and descriptions came out sparse. `render_pdf_contact_sheets`
tiles EVERY page onto a few grid images so the model can scan the whole deck.
"""
import tempfile
import unittest
from pathlib import Path


def _make_pdf(pages: int) -> Path:
    """Generate a simple multi-page PDF with PyMuPDF (if available)."""
    import fitz  # PyMuPDF
    tmp = Path(tempfile.mkdtemp(prefix="mcp_sheet_test_"))
    pdf = tmp / "sample.pdf"
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"Peregrina page {i + 1} — landscaping details")
    doc.save(str(pdf))
    doc.close()
    return pdf


class ContactSheetRenderTest(unittest.TestCase):
    def test_sheets_tile_all_pages(self):
        try:
            pdf = _make_pdf(9)
        except ImportError:
            self.skipTest("PyMuPDF not available")
        from mcp_server import extractor
        sheets = extractor.render_pdf_contact_sheets(pdf, max_pages=40, dpi=72,
                                                     pages_per_sheet=2)
        self.assertEqual(len(sheets), 5)  # 9 pages / 2 per sheet = ceil = 5
        for s in sheets:
            self.assertTrue(s.exists() and s.stat().st_size > 0)

    def test_max_pages_caps_sheets(self):
        try:
            pdf = _make_pdf(9)
        except ImportError:
            self.skipTest("PyMuPDF not available")
        from mcp_server import extractor
        sheets = extractor.render_pdf_contact_sheets(pdf, max_pages=4, dpi=72,
                                                     pages_per_sheet=2)
        self.assertEqual(len(sheets), 2)  # only 4 pages rendered

    def test_missing_pdf_returns_empty(self):
        from mcp_server import extractor
        sheets = extractor.render_pdf_contact_sheets(
            Path("/nonexistent/missing.pdf"), max_pages=10, dpi=72)
        self.assertEqual(sheets, [])


if __name__ == "__main__":
    unittest.main()