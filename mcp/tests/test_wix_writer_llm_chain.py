# -*- coding: utf-8 -*-
"""The Wix writer asks the host's shared LLM chain, with an explicit budget.

On 2026-12-01 four Wix jobs failed at copy generation: commandcode was out of
credits, openrouter answered 402, and opencode was out of credits too. The
writer's own provider loop sent no `max_tokens`, so providers read the request
as the model maximum (~131k tokens) and refused it. The shared `llm_chain.chat`
path kept working because it sends an explicit budget.

These tests freeze the shared path, the explicit budget, and fail-closed empty
copy. They patch `llm_chain.chat`, so no network is used.
"""
from __future__ import annotations

from unittest import mock

from mcp_server import llm_chain, wix_writer


def _response(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def _rewriter(**kwargs) -> wix_writer.GeminiRewriter:
    return wix_writer.GeminiRewriter(api_key="unused", **kwargs)


def test_complete_uses_the_shared_chain_with_an_explicit_budget():
    rewriter = _rewriter()
    with mock.patch.object(
        llm_chain, "chat", return_value=(_response("<p>ok</p>"), object())
    ) as chat:
        text = rewriter._complete("PROMPT")

    assert text == "<p>ok</p>"
    kwargs = chat.call_args.kwargs
    assert kwargs["messages"] == [{"role": "user", "content": "PROMPT"}]
    assert kwargs["timeout"] == 120
    budget = kwargs["payload"]["max_tokens"]
    assert budget == wix_writer.GeminiRewriter.MAX_OUTPUT_TOKENS
    assert 0 < budget <= 16000


def test_extra_body_is_forwarded_without_replacing_the_budget():
    rewriter = _rewriter(extra_body={"thinking": {"type": "disabled"}})
    with mock.patch.object(
        llm_chain, "chat", return_value=(_response("x"), object())
    ) as chat:
        rewriter._complete("PROMPT")

    payload = chat.call_args.kwargs["payload"]
    assert payload["max_tokens"] == wix_writer.GeminiRewriter.MAX_OUTPUT_TOKENS
    assert payload["thinking"] == {"type": "disabled"}


def test_generate_cleans_html_from_the_shared_chain():
    rewriter = _rewriter()
    with mock.patch.object(
        llm_chain, "chat",
        return_value=(_response("## Title\n**bold**"), object()),
    ):
        out = rewriter._generate("PROMPT")

    assert '<h2 style="margin-bottom: 16px;">Title</h2>' in out
    assert "<strong>bold</strong>" in out


def test_a_chain_failure_returns_empty_copy():
    rewriter = _rewriter()
    with mock.patch.object(
        llm_chain, "chat", side_effect=llm_chain.LLMUnavailable("no provider")
    ):
        assert rewriter._generate("PROMPT") == ""


def test_writer_does_not_build_its_own_provider_client():
    """A second provider path is what bypassed the shared budget."""
    assert not hasattr(_rewriter(), "client")
