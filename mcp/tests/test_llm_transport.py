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
    def test_commandcode_stream(self):
        provider = llm_chain.Provider("commandcode", "https://test", "", "deepseek",
                                      {"cf-aig-authorization": "Bearer test"})
        response = mock.Mock(status_code=200, headers={"Content-Type": "text/event-stream"})
        response.iter_lines.return_value = [
            b'data: {"choices":[{"delta":{"reasoning_content":"ignore"}}]}',
            b'data: {"choices":[{"delta":{"content":"o"}}]}',
            b'data: {"choices":[{"delta":{"content":"k"},"finish_reason":"stop"}]}',
            b'data: {"choices":[],"usage":{"completion_tokens":45000}}', b'data: [DONE]']
        with mock.patch.object(llm_chain.requests, "post", return_value=response) as post:
            data, _ = llm_chain.chat(messages=[], providers=[provider],
                payload={"thinking": {"type": "disabled"}, "max_tokens": 2, "reasoning_effort": "low"})
        request = post.call_args.kwargs
        self.assertTrue(request["headers"]["CommandCode-Session-Id"])
        self.assertTrue(request["stream"])
        self.assertEqual(request["json"], {"model": "deepseek", "messages": [], "stream": True,
                                            "stream_options": {"include_usage": True}})
        self.assertEqual(llm_chain.content_of(data), "ok")
        self.assertEqual(data["usage"]["completion_tokens"], 45000)
        response.iter_lines.return_value = [b'data: {"choices":[{"delta":{"content":"part"}}]}']
        with self.assertRaises(ValueError):
            llm_chain._completion(response)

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

    @mock.patch.object(llm_chain, "_log_model_call")
    @mock.patch.object(llm_chain.requests, "post")
    def test_gateway_credit_reserve(self, post, ledger):
        gateway = self._files("AI_GATEWAY_URL=https://gateway.test/v1/shared\nAI_GATEWAY_TOKEN=test\n")
        for names, error in [(["commandcode"], (402, "Payment required")),
                             (["opencode"], (429, "insufficient_quota")),
                             (["opencode"], (429, "GoUsageLimitError: reached your weekly usage limit")),
                             (["opencode"], (429, "OpenCode Go usage limit reached (monthly, resets in 17d 4h).")),
                             (["commandcode", "opencode"], (400, "insufficient_balance"))]:
            with self.subTest(names=names):
                post.reset_mock()
                providers = llm_chain.gateway_chain(names, gateway_file=gateway)
                post.side_effect = [mock.Mock(status_code=error[0], text=error[1])
                                    for _ in names] + [_response("ok")]
                _, used = llm_chain.chat(messages=[], providers=providers, payload={"max_tokens": 1})
                self.assertEqual(used.name, "openkodo")
                self.assertEqual(len(providers), len(names))
                self.assertEqual([c.kwargs["json"]["model"] for c in post.call_args_list],
                                 [p.model for p in providers] + ["custom-openkodo/deepseek-v4.1-flash-1214"])
                call = post.call_args
                self.assertEqual(call.args[0], "https://gateway.test/v1/shared/compat/chat/completions")
                self.assertNotIn("max_tokens", call.kwargs["json"])
                self.assertEqual(call.kwargs["headers"]["cf-aig-authorization"], "Bearer test")
                for key in ("Authorization", "x-opencode-session", "CommandCode-Session-Id"):
                    self.assertNotIn(key, call.kwargs["headers"])

    @mock.patch.object(llm_chain, "_log_model_call")
    @mock.patch.object(llm_chain.requests, "post")
    def test_credit_reserve_preserves_priority_and_error_paths(self, post, ledger):
        gateway = self._files("AI_GATEWAY_URL=https://gateway.test/v1/shared\nAI_GATEWAY_TOKEN=test\n")
        providers = llm_chain.gateway_chain(["commandcode", "openrouter"], gateway_file=gateway)
        post.side_effect = [mock.Mock(status_code=402, text=""), _response("ok")]
        self.assertEqual(llm_chain.chat(messages=[], providers=providers)[1].name, "openkodo")
        direct = llm_chain.Provider("opencode", "https://direct.test", "test", "m")
        for provider, status, text, messages in [
            (providers[0], 429, "rate_limit", []), (providers[0], 401, "unauthorized", []),
            (providers[0], 500, "unavailable", []), (providers[0], 400, "bad request", []),
            (providers[1], 402, "out of credits", []), (direct, 402, "", []),
            (providers[0], 402, "", [{"content": [{"type": "image_url"}]}]),
        ]:
            post.reset_mock()
            post.side_effect = [mock.Mock(status_code=status, text=text)]
            with self.assertRaises(llm_chain.LLMUnavailable):
                llm_chain.chat(messages=messages, providers=[provider])
            self.assertEqual(post.call_count, 1)

    @mock.patch.object(llm_chain, "_log_model_call")
    @mock.patch.object(llm_chain.requests, "post")
    def test_reserve_once_before_router_without_reordering_other_providers(self, post, ledger):
        gateway = self._files("AI_GATEWAY_URL=https://gateway.test/v1/shared\nAI_GATEWAY_TOKEN=test\n")
        for order, statuses, expected in [
            (llm_chain.DEFAULT_ORDER, [402, 503, 503, 429, 402],
             ["commandcode", "open-design", "openkodo", "openrouter", "opencode"]),
            (["opencode", "commandcode", "openrouter"], [402, 402, 503, 200],
             ["opencode", "commandcode", "openkodo", "openrouter"]),
            (llm_chain.DEFAULT_ORDER, [402, 200], ["commandcode", "open-design"]),
            (llm_chain.DEFAULT_ORDER, [429, 503, 200], ["commandcode", "open-design", "openrouter"]),
            (llm_chain.DEFAULT_ORDER, [429, 503, 503, 402, 200],
             ["commandcode", "open-design", "openrouter", "opencode", "openkodo"]),
        ]:
            with self.subTest(statuses=statuses):
                ledger.reset_mock()
                providers = llm_chain.gateway_chain(order, gateway_file=gateway)
                post.side_effect = [_response("OK") if code == 200 else
                                    mock.Mock(status_code=code, text="") for code in statuses]
                if statuses[-1] == 200:
                    _, winner = llm_chain.chat(messages=[], providers=providers)
                    self.assertEqual(winner.name, expected[-1])
                else:
                    with self.assertRaises(llm_chain.LLMUnavailable):
                        llm_chain.chat(messages=[], providers=providers)
                self.assertEqual([c.kwargs["provider"].name for c in ledger.call_args_list], expected)
                self.assertEqual([p.name for p in providers], list(order))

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
