import unittest

from mcp_server import source_context


class RenderWindowsTest(unittest.TestCase):
    def test_keeps_table_header_and_claim_context_in_document_order(self):
        text = (
            "Overview\n\nUnrelated opening prose.\n\n"
            "SURFACE | VALUE\n"
            "INTERIOR | 178 M2\n"
            "SUPERFICIE TOTAL | 333.07 M2\n"
            "TERRACE | 35.35 M2\n\n"
            "Closing note."
        )
        rendered = source_context.render_windows(
            text, ["333.07", "35.35"], budget=4000, context_blocks=0,
        )
        self.assertLess(rendered["excerpt"].index("INTERIOR"),
                        rendered["excerpt"].index("SUPERFICIE TOTAL"))
        self.assertIn("SURFACE | VALUE", rendered["excerpt"])
        self.assertEqual([item["term"] for item in rendered["windows"]],
                         ["333.07", "35.35"])

    def test_separate_windows_mark_omitted_document_gaps(self):
        text = "\n\n".join(f"SECTION {i}\n\nvalue {i}" for i in range(8))
        rendered = source_context.render_windows(
            text, ["value 1", "value 7"], budget=500, context_blocks=0,
        )
        self.assertIn("[...]", rendered["excerpt"])
        self.assertLess(rendered["excerpt"].index("value 1"),
                        rendered["excerpt"].index("value 7"))
        self.assertTrue(rendered["truncated"])

    def test_absent_term_has_no_windows(self):
        rendered = source_context.render_windows("No matching facts.", ["bathrooms"],
                                                 budget=1000)
        self.assertEqual(rendered["windows"], [])
        self.assertEqual(rendered["excerpt"], "")


if __name__ == "__main__":
    unittest.main()
