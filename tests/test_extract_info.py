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
    def test_uses_config_budget_and_escalates_on_length(self):
        """On finish_reason='length' the budget must double, up to 4x."""
        attempts = {"budgets": []}

        def fake_create(**kwargs):
            attempts["budgets"].append(kwargs["max_tokens"])
            # First two attempts truncate; third succeeds.
            if len(attempts["budgets"]) < 3:
                return mock.Mock(
                    choices=[mock.Mock(
                        message=mock.Mock(content='{"price_range": "x'),
                        finish_reason="length",
                    )]
                )
            return mock.Mock(
                choices=[mock.Mock(
                    message=mock.Mock(content='{"price_range": "from 2M MXN"}'),
                    finish_reason="stop",
                )]
            )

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
            m_openai.return_value.chat.completions.create.return_value = mock.Mock(
                choices=[mock.Mock(
                    message=mock.Mock(content='{"price_range": "x'),
                    finish_reason="length",
                )]
            )
            result = extract_info._call_llm_json("prompt")
        self.assertIsNone(result)

    def test_skips_when_no_key(self):
        with mock.patch.object(config, "TEXT_API_KEY", ""):
            self.assertIsNone(extract_info._call_llm_json("prompt"))


if __name__ == "__main__":
    unittest.main()