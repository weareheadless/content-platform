# -*- coding: utf-8 -*-
"""A provider outage is never recorded as a document with no price.

Entrim ran out of credits on 2026-12-03. Every image-only price list read after
that came back empty, was marked `vision_tried`, and was never read again — 22 of
28 price lists that week, including the newest sheets for live listings.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import extractor, price_sqm


class OutageTest(unittest.TestCase):
    def test_an_image_call_is_answered_by_the_host_chain(self):
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "read"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA"}}]}]
        provider = mock.Mock(name="p"); provider.name = "commandcode"; provider.model = "deepseek"
        answer = {"choices": [{"message": {"content": '{"price_range": "1 - 2 USD"}'},
                               "finish_reason": "stop"}]}
        with mock.patch("mcp_server.llm_chain.chat", return_value=(answer, provider)):
            content, finish = extractor.chat_completion(messages, model="m", api_key="k",
                                                        base_url="https://entrim.example/v1")
        self.assertIn("price_range", content)
        self.assertEqual(finish, "stop")

    def test_reasoning_prose_is_not_an_answer(self):
        messages = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:,"}}]}]
        provider = mock.Mock(); provider.name = "commandcode"; provider.model = "deepseek"
        answer = {"choices": [{"message": {"content": "", "reasoning_content": "Let me think {"},
                               "finish_reason": "length"}]}
        with mock.patch("mcp_server.llm_chain.chat", return_value=(answer, provider)):
            content, _ = extractor.chat_completion(messages, model="m", api_key="k",
                                                   base_url="https://entrim.example/v1")
        self.assertEqual(content, "")

    def test_no_answer_raises_instead_of_returning_no_price(self):
        with mock.patch.object(price_sqm.config, "VISION_API_KEY", "k"), \
             mock.patch.object(price_sqm.extractor, "render_pdf_pages", return_value=["/dev/null"]), \
             mock.patch.object(price_sqm.extractor, "chat_completion",
                               return_value=(None, extractor.PROVIDER_ERROR)), \
             mock.patch("pathlib.Path.exists", return_value=True), \
             mock.patch("pathlib.Path.read_bytes", return_value=b"\x89PNG\r\n\x1a\n"):
            with self.assertRaises(extractor.ProviderUnavailable):
                price_sqm._extract_price_data_via_vision("Dev", "/tmp/sheet.pdf")

    def test_a_parsed_null_price_is_a_real_answer(self):
        with mock.patch.object(price_sqm.config, "VISION_API_KEY", "k"), \
             mock.patch.object(price_sqm.extractor, "render_pdf_pages", return_value=["/dev/null"]), \
             mock.patch.object(price_sqm.extractor, "chat_completion",
                               return_value=('{"price_range": null}', "stop")), \
             mock.patch("pathlib.Path.exists", return_value=True), \
             mock.patch("pathlib.Path.read_bytes", return_value=b"\x89PNG\r\n\x1a\n"):
            result = price_sqm._extract_price_data_via_vision("Dev", "/tmp/sheet.pdf")
        self.assertEqual(result, {"price_range": None})


if __name__ == "__main__":
    unittest.main()


class UnreadDocumentTest(unittest.TestCase):
    def test_an_unread_document_writes_no_delivery(self):
        from mcp_server import sync
        self.assertFalse(sync._apply_delivery({"slug": "x"}, None, {}, None))


class PlausiblePriceTest(unittest.TestCase):
    def test_review_cases(self):
        from mcp_server.operations_service import implausible_price as f
        self.assertIsNone(f({"min": 244621, "max": 325316}, "USD"))
        self.assertIsNone(f({"min": 2_449_894, "max": 5_074_650}, "MXN"))
        self.assertIn("below", f({"min": 36190, "max": 342000}, "USD"))
        self.assertIn("below", f({"min": 232096, "max": 275400}, "MXN"))
        self.assertIn("x the bottom", f({"min": 124083, "max": 2329744}, "USD"))
        self.assertIsNone(f({"min": 1500, "max": 3000}, "USD", "Rental"))


class DescriptionGapTest(unittest.TestCase):
    def test_a_document_saying_it_has_nothing_is_not_a_description(self):
        from mcp_server.operations_service import description_gap as f
        self.assertIsNotNone(f("No Matching Project in Source Data The supplied source does not "
                               "identify a development named Galia"))
        self.assertIsNotNone(f("The document is a portfolio of Amaranto. No specific development "
                               "named 'Galia' is mentioned."))
        self.assertIsNone(f("Hygge is a boutique residence in La Veleta, Tulum, offering "
                            "2-bedroom apartments of 74.74 m² with a rooftop."))


class DescriptionGapRegressionTest(unittest.TestCase):
    """The phrase list covers what the extractor actually wrote for `galia`."""

    def test_the_galia_summary_is_caught(self):
        from mcp_server.operations_service import description_gap as f
        summary = ("The document is a portfolio of architectural and interior design projects "
                   "by Amaranto, including commercial projects (beach club, restaurant, store) "
                   "and residential projects, all located in Cozumel, Q.Roo, with dates from "
                   "2017 to 2020. No specific development named 'Galia' is mentioned.")
        self.assertIsNotNone(f(summary))
