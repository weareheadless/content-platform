# -*- coding: utf-8 -*-
"""Regression tests for extract_info token handling.

Guards against the "files rejected" regression:
- `_amenity_aware_text` must bound the input sent to the LLM
  (config.LLM_MAX_INPUT_CHARS). Feeding whole 10MB OCR docs made
  deepseek burn its budget on reasoning -> finish_reason='length'
  -> empty output -> extractions rejected.
- `_call_llm_json` must derive its output budget from
  config.LLM_MAX_TOKENS and escalate on truncation.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, extract_info  # noqa: E402


class AmenityAwareTextTest(unittest.TestCase):
    def test_short_text_returns_as_is(self):
        text = "Short brochure with pool and gym."
        self.assertEqual(extract_info._amenity_aware_text(text), text)

    def test_long_text_is_bounded(self):
        long = "A" * 9000
        out = extract_info._amenity_aware_text(long)
        self.assertLessEqual(len(out), config.LLM_MAX_INPUT_CHARS)

    def test_late_amenity_keyword_is_captured(self):
        # Amenity section FAR beyond the prefix — must be pulled in via
        # keyword-window logic so amenities are not lost.
        long = "A" * 3000 + " [AMENITIES] alberca piscina gym jacuzzi rooftop" + "B" * 5000
        out = extract_info._amenity_aware_text(long)
        self.assertLessEqual(len(out), config.LLM_MAX_INPUT_CHARS)
        for kw in ("alberca", "gym", "jacuzzi"):
            self.assertIn(kw, out)

    def test_prefix_always_present(self):
        long = "PRICE LIST AAK from 2,000,000 MXN" + "x" * 9000
        out = extract_info._amenity_aware_text(long)
        self.assertIn("from 2,000,000 MXN", out)


class CallLlmJsonBudgetTest(unittest.TestCase):
    @staticmethod
    def _fake_stream(content: str, finish: str = "stop"):
        """Build a mock SSE stream (chunks) like the provider sends.

        _call_llm_json now uses the streaming helper, so the mocked response
        must be an iterable of chunks with `choices[0].delta.content` and a
        final chunk carrying `finish_reason`.
        """
        mid = max(1, len(content) // 2)
        return [
            mock.Mock(choices=[mock.Mock(delta=mock.Mock(content=content[:mid]),
                                         finish_reason=None)]),
            mock.Mock(choices=[mock.Mock(delta=mock.Mock(content=content[mid:]),
                                         finish_reason=None)]),
            mock.Mock(choices=[mock.Mock(delta=mock.Mock(content=""),
                                         finish_reason=finish)]),
        ]

    def test_uses_config_budget_and_escalates_on_length(self):
        """On finish_reason='length' the budget must double, up to 4x."""
        attempts = {"budgets": []}

        def fake_create(**kwargs):
            attempts["budgets"].append(kwargs["max_tokens"])
            # First two attempts truncate; third succeeds.
            if len(attempts["budgets"]) < 3:
                return self._fake_stream('{"price_range": "x', finish="length")
            return self._fake_stream('{"price_range": "from 2M MXN"}', finish="stop")

        with mock.patch.object(config, "LLM_MAX_TOKENS", 1500), \
             mock.patch("openai.OpenAI") as m_openai:
            m_openai.return_value.chat.completions.create.side_effect = fake_create
            result = extract_info._call_llm_json("prompt")

        self.assertEqual(attempts["budgets"], [1500, 3000, 6000])
        self.assertEqual(result, {"price_range": "from 2M MXN"})

    def test_returns_none_when_always_length(self):
        """Repeated truncation must not return a repaired-but-garbage dict."""
        with mock.patch.object(config, "LLM_MAX_TOKENS", 1000), \
             mock.patch("openai.OpenAI") as m_openai:
            m_openai.return_value.chat.completions.create.return_value = \
                self._fake_stream('{"price_range": "x', finish="length")
            result = extract_info._call_llm_json("prompt")
        self.assertIsNone(result)

    def test_skips_when_no_key(self):
        with mock.patch.object(config, "TEXT_API_KEY", ""):
            self.assertIsNone(extract_info._call_llm_json("prompt"))


class VisionFullDocFallbackTest(unittest.TestCase):
    """Image-only PDFs (no usable text) must go to the vision model — the
    "if OCR is not possible, the LLM must do it" path."""

    _VISION_RESULT = {
        "price_range": None, "currency": "unknown", "unit_types": None,
        "amenities": ["pool"], "region": None,
        "description": "vision fallback worked", "delivery": "may-2026",
        "confidence": 0.8,
    }

    def test_short_text_routes_to_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = {
                "doc_type": "brochure",
                "text_path": str(Path(tmp) / "short.txt"),
                "local_path": str(Path(tmp) / "brochure.pdf"),
            }
            Path(tmp, "short.txt").write_text("tiny", encoding="utf-8")
            with mock.patch.object(extract_info, "_vision_full_extraction",
                                   return_value=self._VISION_RESULT) as m:
                result = extract_info.extract_document_info("Test Dev", doc)
        self.assertEqual(result["description"], "vision fallback worked")
        m.assert_called_once_with("Test Dev", doc)

    def test_missing_text_file_routes_to_vision(self):
        doc = {
            "doc_type": "price_list",
            "text_path": str(Path("/nonexistent") / "missing.txt"),
            "local_path": "/tmp/some.pdf",
        }
        with mock.patch.object(extract_info, "_vision_full_extraction",
                               return_value=self._VISION_RESULT) as m:
            extract_info.extract_document_info("Test Dev", doc)
        m.assert_called_once()

    def test_no_text_no_local_pdf_returns_none(self):
        doc = {"doc_type": "brochure", "local_path": None}
        with mock.patch.object(extract_info, "_vision_full_extraction",
                               return_value=None) as m:
            result = extract_info.extract_document_info("Test Dev", doc)
        self.assertIsNone(result)
        m.assert_called_once()

    def test_usable_text_stays_on_text_path(self):
        """A doc WITH real text must NOT go through the vision fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            doc = {
                "doc_type": "brochure",
                "text_path": str(Path(tmp) / "good.txt"),
                "local_path": str(Path(tmp) / "b.pdf"),
            }
            Path(tmp, "good.txt").write_text(
                "A brochure with lots of text about amenities and prices.",
                encoding="utf-8")
            with mock.patch.object(extract_info, "_vision_full_extraction") as m:
                with mock.patch.object(extract_info, "_call_llm_json",
                                       return_value=None):
                    extract_info.extract_document_info("Test Dev", doc)
        m.assert_not_called()


if __name__ == "__main__":
    unittest.main()