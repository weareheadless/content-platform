# -*- coding: utf-8 -*-
"""The provider chain sends no output cap and moves on when a provider fails."""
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


class ProviderChainTest(unittest.TestCase):
    def providers(self):
        return [llm_chain.Provider(
            name="gateway", base_url="https://gateway.test/v1",
            api_key="k", model="deepseek-v4.1-flash")]

    def test_no_output_cap_is_ever_sent(self):
        # Owner decision 2026-12-23: reasoning counts against the cap, so a cap
        # produced `finish: length` with no content. A caller's cap is dropped.
        sent = []

        def post(url, json=None, **kwargs):
            sent.append(json)
            return _response("ok")

        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            llm_chain.chat(messages=[{"role": "user", "content": "hi"}],
                           payload={"max_tokens": 2400, "max_completion_tokens": 9,
                                    "temperature": 0.1},
                           providers=self.providers())
        self.assertEqual(len(sent), 1)
        self.assertNotIn("max_tokens", sent[0])
        self.assertNotIn("max_completion_tokens", sent[0])
        self.assertEqual(sent[0]["temperature"], 0.1)

    def test_an_empty_answer_moves_to_the_next_provider_without_a_retry(self):
        calls = []

        def post(url, json=None, **kwargs):
            calls.append(url)
            return _response("" if "first" in url else "ok")

        providers = [
            llm_chain.Provider(name="opencode", base_url="https://first.test/v1",
                               api_key="k", model="m"),
            llm_chain.Provider(name="commandcode", base_url="https://second.test/v1",
                               api_key="k", model="m"),
        ]
        with mock.patch.object(llm_chain.requests, "post", side_effect=post):
            response, provider = llm_chain.chat(
                messages=[{"role": "user", "content": "hi"}],
                payload={"max_tokens": 32000}, providers=providers)
        self.assertEqual(provider.name, "commandcode")
        self.assertEqual(llm_chain.content_of(response), "ok")
        self.assertEqual(len(calls), 2)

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
