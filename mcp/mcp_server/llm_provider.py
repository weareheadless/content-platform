# -*- coding: utf-8 -*-
"""Which text provider to call, and what to do when its credits run out.

The writing steps (listing copy, translations, the memo) do not care which vendor
answers. They care that one does. This module resolves an ordered chain of
providers from `/SOCIAL/configs/llm.env` and falls through when a provider is out
of credit, rate-limited or rejecting the key — the three failures that mean "try
the next one" rather than "the prompt is wrong".

Why a chain rather than one setting: the host rotates between OpenCode, Command
Code and OpenRouter depending on where credits are left. A pipeline that pins one
vendor stops writing the moment that vendor's balance empties, which is exactly
what happened on 2026-12-01: 17 Wix syncs failed with `402 Payment Required` and
the failure read as a content defect.

A provider entry is only used when its key is present. Nothing here is a secret:
the keys are read from the environment at call time and never logged.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("llm_provider")

# Where the host keeps the rotating keys. Overridable for tests.
LLM_ENV_FILE = Path(os.getenv("LLM_ENV_FILE", "/SOCIAL/configs/llm.env"))

# Status codes that mean "this provider cannot answer right now, try the next".
# 401/403 are included because a rotated or revoked key is the same operational
# situation as an empty balance: the pipeline should keep working on another key.
RETRY_NEXT_PROVIDER_STATUS = frozenset({401, 402, 403, 404, 429})


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str

    def __repr__(self) -> str:  # never leak the key into a log line
        return f"Provider({self.name!r}, model={self.model!r})"


# Ordered candidates. `model` is the vendor's name for the same model family the
# pipeline was written against, so the prompt and the output shape stay valid.
CANDIDATES = (
    {
        "name": "opencode",
        "base_url": "https://opencode.ai/zen/v1",
        "key_env": "OPENCODE",
        "model_env": "OPENCODE_TEXT_MODEL",
        "default_model": "deepseek-v4.1-flash",
    },
    {
        "name": "commandcode",
        # The default base URL was missing, so a key with no COMMANDCODE_BASE_URL
        # was dropped from the chain and the next provider was promoted into it —
        # which is how a request reached the retired Entrim account.
        "base_url": "https://api.commandcode.ai/provider/v1",
        "base_url_env": "COMMANDCODE_BASE_URL",
        "key_env": "COMMANDCODE",
        "model_env": "COMMANDCODE_TEXT_MODEL",
        "default_model": "deepseek/deepseek-v4.1-flash",
    },
    {
        "name": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "key_env": "OPENROUTER",
        "model_env": "OPENROUTER_TEXT_MODEL",
        "default_model": "deepseek/deepseek-chat",
    },
    # Entrim is retired. It stays out of this chain so an exhausted key can never
    # route work back to a legacy account; `llm_chain` is the host standard.
)

_loaded = False


def _load_host_env() -> None:
    """Read the rotating keys once, without overriding anything already set."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    if not LLM_ENV_FILE.is_file():
        return
    for line in LLM_ENV_FILE.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip().strip("'\"")
        if name and value and not os.environ.get(name):
            os.environ[name] = value


def providers() -> list[Provider]:
    """Every usable provider, in preference order.

    `MCP_TEXT_PROVIDER` pins one by name (comma-separated for an explicit order),
    which is how a run can be forced onto a provider with known credit.
    """
    _load_host_env()
    pinned = [
        name.strip().lower()
        for name in str(os.getenv("MCP_TEXT_PROVIDER") or "").split(",")
        if name.strip()
    ]
    ordered = (
        [c for name in pinned for c in CANDIDATES if c["name"] == name]
        if pinned else list(CANDIDATES)
    )

    resolved: list[Provider] = []
    for candidate in ordered:
        key = os.environ.get(candidate["key_env"], "").strip()
        if not key:
            continue
        base_url = (
            os.environ.get(candidate.get("base_url_env") or "", "").strip()
            or candidate.get("base_url", "")
        ).rstrip("/")
        if not base_url:
            log.info("provider %s has a key but no base URL; skipped", candidate["name"])
            continue
        model = (
            os.environ.get(candidate["model_env"], "").strip()
            or candidate["default_model"]
        )
        resolved.append(Provider(candidate["name"], base_url, key, model))
    return resolved


def primary() -> Provider | None:
    chain = providers()
    return chain[0] if chain else None


def describe() -> str:
    """A secret-free summary, for a dry run or a diagnostic."""
    chain = providers()
    if not chain:
        return "no text provider configured"
    return " -> ".join(f"{p.name}({p.model})" for p in chain)


def is_provider_failure(exc: BaseException) -> bool:
    """Whether an exception means 'this provider cannot answer', not 'bad prompt'."""
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if status is not None:
        return int(status) in RETRY_NEXT_PROVIDER_STATUS
    text = str(exc)
    return any(f"Error code: {code}" in text for code in RETRY_NEXT_PROVIDER_STATUS)
