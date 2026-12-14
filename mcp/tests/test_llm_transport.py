# -*- coding: utf-8 -*-
"""The provider chain falls back on budget, not on the provider."""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import llm_chain


def _response(content: str):
    response = mock.Mock()
    response.status_code = 200
    response.json.return_value = {
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
    }
    return response


class OutputCeilingTest(unittest.TestCase):
    def providers(self):
        return [llm_chain.Provider(
            name="gateway", base_url="https://gateway.test/v1",
            api_key="k", model="deepseek-v4.1-flash")]

    def test_an_empty_answer_at_a_large_budget_is_retried_at_the_ceiling(self):
        # Measured 2026-12-14: a gateway answers at 4,000 and returns an empty
        # body at 32,000 although the model's own limit is larger.
        calls = []

        def post(url, json=None, **kwargs):
            calls.append(json["max_tokens"])
            return _response("ok" if json["max_tokens"] <= llm_chain.output_ceiling()
                             else "")

        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            response, provider = llm_chain.chat(
                messages=[{"role": "user", "content": "hi"}],
                payload={"max_tokens": 32000}, providers=self.providers())

        self.assertEqual(provider.name, "gateway")
        self.assertEqual(llm_chain.content_of(response), "ok")
        self.assertEqual(calls, [32000, llm_chain.output_ceiling()])

    def test_a_budget_under_the_ceiling_is_not_retried(self):
        calls = []

        def post(url, json=None, **kwargs):
            calls.append(json["max_tokens"])
            return _response("")

        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            with self.assertRaises(llm_chain.LLMUnavailable):
                llm_chain.chat(messages=[{"role": "user", "content": "hi"}],
                               payload={"max_tokens": 1000},
                               providers=self.providers())
        self.assertEqual(calls, [1000])

    def test_an_exhausted_provider_still_moves_to_the_next(self):
        second = llm_chain.Provider(
            name="second", base_url="https://second.test/v1",
            api_key="k2", model="deepseek-v4.1-flash")
        exhausted = mock.Mock(status_code=429, text="insufficient_quota")

        def post(url, json=None, **kwargs):
            if "gateway" in url:
                return exhausted
            return _response("ok")

        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            response, provider = llm_chain.chat(
                messages=[{"role": "user", "content": "hi"}],
                payload={"max_tokens": 1000},
                providers=self.providers() + [second])
        self.assertEqual(provider.name, "second")
        self.assertEqual(llm_chain.content_of(response), "ok")


if __name__ == "__main__":
    unittest.main()
