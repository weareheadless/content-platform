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

    def test_other_providers_are_not_retried_at_the_ceiling(self):
        # 2026-12-20: on open-design the ceiling retry was a second billed empty
        # answer; only opencode answers at a smaller budget.
        calls = []

        def post(url, json=None, **kwargs):
            calls.append(json["max_tokens"])
            return _response("")

        provider = llm_chain.Provider(
            name="open-design", base_url="https://gateway.test/v1",
            api_key="k", model="deepseek-v4.1-flash")
        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            with self.assertRaises(llm_chain.LLMUnavailable):
                llm_chain.chat(messages=[{"role": "user", "content": "hi"}],
                               payload={"max_tokens": 32000}, providers=[provider])
        self.assertEqual(calls, [32000])

    def test_an_empty_answer_at_a_large_budget_is_retried_at_the_ceiling(self):
        # Measured 2026-12-14: opencode answers at 4,000 and returns an empty
        # body at 32,000 although the model's own limit is larger.
        calls = []

        def post(url, json=None, **kwargs):
            calls.append(json["max_tokens"])
            return _response("ok" if json["max_tokens"] <= llm_chain.output_ceiling()
                             else "")

        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            response, provider = llm_chain.chat(
                messages=[{"role": "user", "content": "hi"}],
                payload={"max_tokens": 32000}, providers=[llm_chain.Provider(
                    name="opencode", base_url="https://gateway.test/v1",
                    api_key="k", model="deepseek-v4.1-flash")])

        self.assertEqual(provider.name, "opencode")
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


class GatewayChainTest(unittest.TestCase):
    """Owner decision 2026-12-17: calls go through the Cloudflare AI Gateway."""

    def _files(self, gateway_text: str):
        import tempfile, os
        folder = tempfile.mkdtemp()
        gateway = os.path.join(folder, "ai-gateway.env")
        with open(gateway, "w", encoding="utf-8") as handle:
            handle.write(gateway_text)
        return gateway

    def test_the_gateway_keeps_the_rotation_and_sends_its_own_header(self):
        gateway = self._files(
            "AI_GATEWAY_URL=https://gateway.ai.cloudflare.com/v1/acct/gw\n"
            "AI_GATEWAY_TOKEN=tok\n")
        with mock.patch.dict("os.environ", {"LLM_KEYS_FILE": "", "LLM_CHAIN": ""}):
            providers = llm_chain.chain(gateway_file=gateway)
        self.assertEqual([p.name for p in providers], list(llm_chain.DEFAULT_ORDER))
        for provider in providers:
            self.assertEqual(provider.base_url,
                             "https://gateway.ai.cloudflare.com/v1/acct/gw/compat")
            self.assertEqual(provider.api_key, "")
            self.assertEqual(provider.headers["cf-aig-authorization"], "Bearer tok")
            self.assertIn("deepseek-v4.1-flash", provider.model)
        opencode = [p for p in providers if p.name == "opencode"][0]
        self.assertIn("x-opencode-session", opencode.headers)

        seen = {}

        def post(url, json=None, headers=None, **kwargs):
            seen.update(url=url, headers=headers, model=json["model"])
            return _response("ok")

        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            llm_chain.chat(messages=[{"role": "user", "content": "hi"}],
                           providers=providers[:1])
        self.assertTrue(seen["url"].endswith("/compat/chat/completions"))
        self.assertNotIn("Authorization", seen["headers"])
        self.assertEqual(seen["headers"]["cf-aig-authorization"], "Bearer tok")
        self.assertEqual(seen["model"], "custom-commandcode/deepseek/deepseek-v4.1-flash")

    def test_without_a_gateway_the_direct_keys_are_used(self):
        gateway = self._files("")
        import tempfile, os
        keys = os.path.join(tempfile.mkdtemp(), "llm.env")
        with open(keys, "w", encoding="utf-8") as handle:
            handle.write("OPENROUTER=k\n")
        with mock.patch.dict("os.environ", {"LLM_KEYS_FILE": keys, "LLM_CHAIN": ""}):
            providers = llm_chain.chain(gateway_file=gateway)
        self.assertEqual([p.name for p in providers], ["openrouter"])
        self.assertEqual(providers[0].api_key, "k")
