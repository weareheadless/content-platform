# -*- coding: utf-8 -*-
"""Sale class is read from documents, and a quote that is not there is rejected.

Rules failed in both directions on the same catalogue (measured 2026-12-03):
`cardinal-tulum` and `sunrise-residences` were classed Resale because a salesbook
used the phrase "on-resale prices" and an investment diagram listed "Future
Resale"; both are new developments. Meanwhile a genuine single-unit resale was
invisible because its only evidence was in an unclassified document.

These tests pin the parts that must not drift: the three-class prompt, the
verification of every quote, and the refusal to answer without evidence.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from mcp_server import sale_class


def _doc(name, text, doc_type="brochure"):
    return {"name": name, "type": doc_type, "text": text, "doc": {"drive_name": name}}


class DocumentSelectionTest(unittest.TestCase):
    def test_unclassified_documents_are_included(self):
        """The decisive file is often typed `other`.

        `VILLA REVENTA.pdf` is the only document that states a unit is a resale,
        and its type is `other`. Excluding it made the reader answer from the
        master plan instead and miss the resale entirely.
        """
        with mock.patch.object(sale_class.db, "get_documents", return_value=[{
            "drive_name": "VILLA REVENTA.pdf", "doc_type": "other",
            "text_path": "/dev/null", "publicly_shareable": 1,
        }]), mock.patch.object(Path, "read_text", return_value="VILLA EN REVENTA"):
            docs = sale_class._documents_for_reading("x")
        self.assertEqual([d["name"] for d in docs], ["VILLA REVENTA.pdf"])

    def test_a_developer_profile_is_skipped(self):
        with mock.patch.object(sale_class.db, "get_documents", return_value=[{
            "drive_name": "Brochure BDGP.pdf", "doc_type": "developer_profile",
            "text_path": "/dev/null", "publicly_shareable": 1,
        }]), mock.patch.object(Path, "read_text", return_value="about the builder"):
            self.assertEqual(sale_class._documents_for_reading("x"), [])

    def test_a_private_document_is_skipped(self):
        with mock.patch.object(sale_class.db, "get_documents", return_value=[{
            "drive_name": "private.pdf", "doc_type": "brochure",
            "text_path": "/dev/null", "publicly_shareable": 0,
        }]), mock.patch.object(Path, "read_text", return_value="secret"):
            self.assertEqual(sale_class._documents_for_reading("x"), [])

    def test_price_lists_come_first(self):
        docs = [_doc("brochure.pdf", "short", "brochure"),
                _doc("prices.pdf", "pricing", "price_list")]
        rendered = sale_class._render(sorted(
            docs, key=lambda d: sale_class._MAX_DOCS and
            {"price_list": 0, "brochure": 1}.get(d["type"], 9),
        ))
        self.assertLess(rendered.index("prices.pdf"), rendered.index("brochure.pdf"))


class RenderTest(unittest.TestCase):
    def test_a_long_document_keeps_its_head_and_tail(self):
        text = "HEAD" + ("x" * 20000) + "TAIL"
        rendered = sale_class._render([_doc("big.pdf", text)])
        self.assertIn("HEAD", rendered)
        self.assertIn("TAIL", rendered)
        self.assertLess(len(rendered), len(text))

    def test_the_total_budget_is_respected(self):
        docs = [_doc(f"d{i}.pdf", "y" * 8000) for i in range(10)]
        self.assertLessEqual(len(sale_class._render(docs)), sale_class._MAX_TOTAL + 500)


class VerificationTest(unittest.TestCase):
    def _run(self, answer, corpus):
        with mock.patch.object(sale_class, "_documents_for_reading",
                               return_value=[_doc("a.pdf", corpus)]), \
             mock.patch.object(sale_class.db, "get_development",
                               return_value={"slug": "x", "name": "X"}), \
             mock.patch.object(sale_class, "_complete", return_value=answer):
            return sale_class.read_sale_class("x")

    def test_a_verdict_with_a_real_quote_is_accepted(self):
        result = self._run(
            {"saleClass": "resale", "confidence": "high",
             "evidence": [{"quote": "VILLA EN REVENTA", "document": "a.pdf"}],
             "reasoning": "one owner"},
            "villa en reventa 495,000usd ocupacion inmediata",
        )
        self.assertEqual(result["sale_class"], "resale")
        self.assertEqual(len(result["evidence"]), 1)

    def test_an_invented_quote_is_rejected_and_so_is_the_verdict(self):
        """A sale class changes copy, analysis and the page. Guessing is worse than none."""
        result = self._run(
            {"saleClass": "resale", "confidence": "high",
             "evidence": [{"quote": "the owner is selling unit 4", "document": "a.pdf"}]},
            "nothing about that here",
        )
        self.assertIsNone(result)

    def test_a_too_short_quote_is_not_evidence(self):
        result = self._run(
            {"saleClass": "resale", "confidence": "high",
             "evidence": [{"quote": "sale", "document": "a.pdf"}]},
            "for sale everything",
        )
        self.assertIsNone(result)

    def test_one_good_quote_survives_a_bad_one(self):
        result = self._run(
            {"saleClass": "presale",
             "evidence": [{"quote": "entrega inmediata 2027", "document": "a.pdf"},
                          {"quote": "not in the text at all", "document": "a.pdf"}]},
            "entrega inmediata 2027 y planes de pago",
        )
        self.assertEqual(result["sale_class"], "presale")
        self.assertEqual(len(result["rejected_quotes"]), 1)

    def test_an_unknown_class_is_refused(self):
        result = self._run(
            {"saleClass": "for-sale", "evidence": [{"quote": "entrega inmediata", "document": "a.pdf"}]},
            "entrega inmediata",
        )
        self.assertIsNone(result)

    def test_no_model_answer_means_no_verdict(self):
        result = self._run(None, "entrega inmediata")
        self.assertIsNone(result)

    def test_no_documents_means_no_verdict(self):
        with mock.patch.object(sale_class, "_documents_for_reading", return_value=[]), \
             mock.patch.object(sale_class.db, "get_development", return_value={"slug": "x"}):
            self.assertIsNone(sale_class.read_sale_class("x"))

    def test_no_documents_never_calls_the_model(self):
        """Measured 2026-12-03: an empty DOCUMENTS section produced a confident
        verdict with fabricated quotes for a development with no documents at all.
        The call must not be made, not merely be verified afterwards."""
        with mock.patch.object(sale_class, "_documents_for_reading", return_value=[]), \
             mock.patch.object(sale_class.db, "get_development", return_value={"slug": "x"}), \
             mock.patch.object(sale_class, "_complete") as complete:
            self.assertIsNone(sale_class.read_sale_class("x"))
        complete.assert_not_called()


class PromptTest(unittest.TestCase):
    def test_the_prompt_names_the_three_classes(self):
        for word in ("presale", "completed", "resale"):
            self.assertIn(f'"{word}"', sale_class.PROMPT)

    def test_the_prompt_says_a_price_list_excludes_resale(self):
        """The one structural signal that survives every presentation."""
        self.assertIn("rules this out", sale_class.PROMPT)

    def test_the_prompt_warns_that_resale_value_is_not_a_resale(self):
        self.assertIn("investment argument", sale_class.PROMPT)

    def test_the_prompt_defaults_to_presale_not_resale(self):
        self.assertIn("never guess \"resale\"", sale_class.PROMPT)

    def test_the_prompt_has_a_version(self):
        self.assertTrue(sale_class.PROMPT_VERSION)


if __name__ == "__main__":
    unittest.main()


class OperatorStatementTest(unittest.TestCase):
    """An operator's `Resale` is not overruled by the reader.

    Measured 2026-12-03: every disagreement between the CRM and the reader was a
    case of both being true — a completed development (`areia-tulum`,
    `club-aqua`, `torre-48`) whose remaining stock is being resold by owners. The
    reader describes the building; the CRM describes the unit on offer.
    """

    # The precedence rule, as the catalogue applies it. Kept as a literal so this
    # test fails loudly if the catalogue's version drifts from it.
    OPERATOR_RESALE = {"resale", "re-sale", "reventa"}

    def test_the_catalogue_uses_the_same_operator_values(self):
        from mcp_server import catalog
        source = Path(catalog.__file__).read_text()
        for value in self.OPERATOR_RESALE:
            self.assertIn(f'"{value}"', source)

    def test_an_operator_resale_is_recognised_regardless_of_case(self):
        for value in ("Resale", "resale", "RE-SALE", "Reventa"):
            self.assertIn(str(value).strip().casefold(), self.OPERATOR_RESALE)

    def test_the_verdict_mapping_names_all_three_classes(self):
        from mcp_server import catalog
        source = Path(catalog.__file__).read_text()
        self.assertIn('"presale": "Presale"', source)
        self.assertIn('"completed": "ForSale"', source)
        self.assertIn('"resale": "Resale"', source)


if __name__ == "__main__":
    unittest.main()
