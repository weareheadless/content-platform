# -*- coding: utf-8 -*-
"""The Wix writer asks the host's shared LLM chain, with an explicit budget.

On 2026-12-01 four Wix jobs failed at copy generation: commandcode was out of
credits, openrouter answered 402, and opencode was out of credits too. The
writer's own provider loop sent no `max_tokens`, so providers read the request
as the model maximum (~131k tokens) and refused it. The shared `llm_chain.chat`
path kept working because it sends an explicit budget.

On 2026-12-08 the host model's reasoning pass exhausted an 8,000-token budget
and returned `finish_reason='length'` (studio34, dk-42, paravian,
nativo-sunset). The writer now starts at 16,000 and retries once at 32,000
before it refuses partial copy.

These tests patch `llm_chain.chat`, so no network is used.
"""
from __future__ import annotations

import unittest
from unittest import mock

from mcp_server import llm_chain, wix_writer


def _response(content: str, finish_reason: str | None = None) -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}


def _rewriter(**kwargs) -> wix_writer.GeminiRewriter:
    return wix_writer.GeminiRewriter(api_key="unused", **kwargs)


class WriterBudgetTest(unittest.TestCase):
    def test_complete_uses_the_shared_chain_with_an_explicit_budget(self):
        rewriter = _rewriter()
        with mock.patch.object(
            llm_chain, "chat", return_value=(_response("<p>ok</p>"), object())
        ) as chat:
            text = rewriter._complete("PROMPT")

        self.assertEqual(text, "<p>ok</p>")
        kwargs = chat.call_args.kwargs
        self.assertEqual(kwargs["messages"], [{"role": "user", "content": "PROMPT"}])
        self.assertEqual(kwargs["timeout"], 120)
        budget = kwargs["payload"]["max_tokens"]
        self.assertEqual(budget, wix_writer.GeminiRewriter.MAX_OUTPUT_TOKENS)
        self.assertLessEqual(budget, 16000)

    def test_extra_body_is_forwarded_without_replacing_the_budget(self):
        rewriter = _rewriter(extra_body={"thinking": {"type": "disabled"}})
        with mock.patch.object(
            llm_chain, "chat", return_value=(_response("x"), object())
        ) as chat:
            rewriter._complete("PROMPT")

        payload = chat.call_args.kwargs["payload"]
        self.assertEqual(payload["max_tokens"], wix_writer.GeminiRewriter.MAX_OUTPUT_TOKENS)
        self.assertEqual(payload["thinking"], {"type": "disabled"})

    def test_extra_body_cannot_raise_the_enforced_budget(self):
        rewriter = _rewriter(extra_body={"max_tokens": 131000})
        with mock.patch.object(
            llm_chain, "chat", return_value=(_response("x"), object())
        ) as chat:
            rewriter._complete("PROMPT")

        self.assertEqual(
            chat.call_args.kwargs["payload"]["max_tokens"],
            wix_writer.GeminiRewriter.MAX_OUTPUT_TOKENS,
        )

    def test_truncated_content_is_retried_with_more_room(self):
        rewriter = _rewriter()
        responses = [
            (_response("<p>half a sentence", "length"), object()),
            (_response("<p>complete</p>", "stop"), object()),
        ]
        with mock.patch.object(llm_chain, "chat", side_effect=responses) as chat:
            text = rewriter._complete("PROMPT")

        self.assertEqual(text, "<p>complete</p>")
        budgets = [call.kwargs["payload"]["max_tokens"] for call in chat.call_args_list]
        self.assertEqual(budgets, [
            wix_writer.GeminiRewriter.MAX_OUTPUT_TOKENS,
            wix_writer.GeminiRewriter.RETRY_OUTPUT_TOKENS,
        ])

    def test_truncated_copy_is_never_passed_on(self):
        rewriter = _rewriter()
        with mock.patch.object(
            llm_chain, "chat",
            return_value=(_response("<p>half a sentence", "length"), object()),
        ) as chat:
            with self.assertRaises(wix_writer.IncompleteCompletion):
                rewriter._complete("PROMPT")
            self.assertEqual(chat.call_count, 2)
            self.assertEqual(rewriter._generate("PROMPT"), "")

    def test_content_filter_is_not_retried(self):
        rewriter = _rewriter()
        with mock.patch.object(
            llm_chain, "chat",
            return_value=(_response("filtered", "content_filter"), object()),
        ) as chat:
            with self.assertRaises(wix_writer.IncompleteCompletion):
                rewriter._complete("PROMPT")
        self.assertEqual(chat.call_count, 1)


if __name__ == "__main__":
    unittest.main()
