# -*- coding: utf-8 -*-
"""A CV claim is only stored when the CV actually says it.

The CV is a marketing document, so every figure it supplies is recorded as the
developer's own statement and carries the sentence it came from. These pin that
rule and the two refusals that protect the catalogue: a quote the CV does not
contain, and a tax document mistaken for a profile.
"""
from __future__ import annotations

import unittest

from mcp_server import developer_cv

CV_TEXT = """
GRUPO R4 SA de CV
Real estate developer with more than 30 years of experience in the Mexican
Caribbean and the Yucatan peninsula.

Completed projects
Puerta Azul, Playa del Carmen, delivered 2019.
Hacienda Caucel, Merida, delivered 2021.

Directors
Alejandro Ruiz, Chief Executive Officer
"""


class QuoteVerificationTest(unittest.TestCase):
    def test_a_years_claim_is_kept_with_its_sentence(self):
        answer = {
            "isDeveloperCV": True,
            "companyName": "GRUPO R4",
            "yearsExperience": 30,
            "yearsExperienceQuote": "more than 30 years of experience in the Mexican Caribbean",
            "completedProjects": [],
        }
        parsed = developer_cv.parse_answer(answer, CV_TEXT)
        self.assertEqual(parsed["years_experience"], 30)
        self.assertIn("30 years", parsed["years_experience_quote"])

    def test_a_quote_the_cv_does_not_contain_is_dropped(self):
        """An invented quote is worse than no fact: it has no source."""
        answer = {
            "isDeveloperCV": True,
            "companyName": "GRUPO R4",
            "yearsExperience": 30,
            "yearsExperienceQuote": "we have been building for four decades",
            "completedProjects": [],
        }
        parsed = developer_cv.parse_answer(answer, CV_TEXT)
        self.assertIsNone(parsed["years_experience"])
        self.assertIsNone(parsed["years_experience_quote"])

    def test_a_project_without_a_verifiable_quote_is_dropped(self):
        answer = {
            "isDeveloperCV": True,
            "companyName": "GRUPO R4",
            "completedProjects": [
                {"name": "Puerta Azul", "quote": "Puerta Azul, Playa del Carmen, delivered 2019"},
                {"name": "Invented Tower", "quote": "Invented Tower, Cancun, delivered 2015"},
            ],
        }
        parsed = developer_cv.parse_answer(answer, CV_TEXT)
        names = [p["name"] for p in parsed["completed_projects"]]
        self.assertIn("Puerta Azul", names)
        self.assertNotIn("Invented Tower", names)

    def test_a_director_not_named_in_the_cv_is_dropped(self):
        answer = {"isDeveloperCV": True, "companyName": "GRUPO R4",
                  "directors": [{"name": "Alejandro Ruiz", "role": "CEO"},
                                {"name": "Someone Else", "role": "CFO"}]}
        parsed = developer_cv.parse_answer(answer, CV_TEXT)
        self.assertEqual([d["name"] for d in parsed["directors"]], ["Alejandro Ruiz"])

    def test_a_company_name_the_cv_does_not_print_is_dropped(self):
        answer = {"isDeveloperCV": True, "companyName": "Some Other Developer"}
        self.assertIsNone(developer_cv.parse_answer(answer, CV_TEXT))

    def test_an_answer_with_nothing_verifiable_is_refused(self):
        self.assertIsNone(developer_cv.parse_answer(
            {"isDeveloperCV": True, "companyName": "Unknown Co"}, CV_TEXT))


class ResponseShapeTest(unittest.TestCase):
    def test_an_answer_in_reasoning_content_is_not_discarded(self):
        """CommandCode leaves `content` empty once the reasoning budget is spent.

        Reading only `content` silently dropped a correct answer, which would have
        zeroed every CV read on that provider while reporting success.
        """
        response = {"choices": [{"message": {"role": "assistant", "content": "",
                                             "reasoning_content": '{"companyName": "GRUPO R4"}'}}]}
        self.assertEqual(developer_cv._answer_text(response), '{"companyName": "GRUPO R4"}')

    def test_json_wrapped_in_prose_is_recovered(self):
        response = {"choices": [{"message": {"content": 'Here is the result:\n{"companyName": "X"}\nDone.'}}]}
        self.assertEqual(developer_cv._answer_text(response), '{"companyName": "X"}')

    def test_an_empty_response_yields_nothing(self):
        self.assertEqual(developer_cv._answer_text({"choices": [{"message": {"content": ""}}]}), "")


class FilingDocumentTest(unittest.TestCase):
    """The detector only skips the obvious misfile; everything else is read.

    Two earlier versions of this rule were wrong in opposite directions, so both
    are pinned: it refused a real CV for printing an RFC, then refused a profile
    whose text opens on images. Failing open is correct here — a wasted call
    costs one request, a wrongly refused CV loses a developer.
    """

    def test_a_tax_certificate_is_refused(self):
        filing = ("CÉDULA DE IDENTIFICACIÓN FISCAL LLI180404MG9 "
                  "Registro Federal de Contribuyentes")
        self.assertTrue(developer_cv.looks_like_filing(filing, "CSF JUNIO 2026.pdf"))

    def test_a_real_cv_that_prints_its_rfc_is_not_refused(self):
        """`CV CENTURMEX.pdf` opens with a curriculum heading and an RFC."""
        self.assertFalse(developer_cv.looks_like_filing(
            "CURRICULUM VITAE DATOS GENERALES NOMBRE: CENTURMEX S.A. DE C.V. RFC: CEN1709111A "
            "MISIÓN Empresa constituida desde 2017", "CV CENTURMEX.pdf"))

    def test_a_profile_whose_text_opens_on_images_is_not_refused(self):
        self.assertFalse(developer_cv.looks_like_filing("", "ID DESARROLLADOR.pdf"))

    def test_a_filename_saying_cv_overrides_a_fiscal_heading(self):
        """A document labelled CV is read; the prompt will refuse it if it is not one."""
        self.assertFalse(developer_cv.looks_like_filing(
            "CONSTANCIA DE SITUACIÓN FISCAL", "CV prueba.pdf"))


if __name__ == "__main__":
    unittest.main()
