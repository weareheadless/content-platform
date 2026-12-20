# -*- coding: utf-8 -*-
"""One model call, over a chain of providers that each hold their own key.

The keys live in one host file, ``/SOCIAL/configs/llm.env``, because they are
shell configuration: every tenant and every purpose on this box draws on the
same three accounts. Nothing here is per-tenant.

The week of 2026-11-30 lost three separate jobs to one exhausted balance: the
weekly article (`402 Payment Required` from Entrim), every city guide
(`APIStatusError` from the same account) and the newsletter copy. Each code path
had a single provider and no fallback, so a key reaching zero silently skipped
the week. A key that has run out is not an editorial outcome — it is a reason to
ask the next account.

This is the same policy as ``editorial/providers/llm.py``. The two repos cannot
share a module, so the rule is duplicated deliberately and kept identical:
ordered providers, each with its own model id, and only an *account* failure
moves to the next one.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import requests

log = logging.getLogger(__name__)

DEFAULT_KEYS_FILE = "/SOCIAL/configs/llm.env"

# Two of the three gateways sit behind Cloudflare and answer a library default
# User-Agent with an opaque `403 error code: 1010` before the request reaches
# the provider, which reads exactly like a rejected key.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROVIDERS: dict[str, tuple[str, str]] = {
    "commandcode": ("https://api.commandcode.ai/provider/v1", "deepseek/deepseek-v4.1-flash"),
    "openrouter": ("https://openrouter.ai/api/v1", "deepseek/deepseek-v4.1-flash"),
    # OpenCode has two gateways. `/inference/openai/v1` bills a wallet balance;
    # `/inference/go/v1` is the Go subscription and requires an
    # `x-opencode-session` header, without which it answers
    # `400 MissingSessionID` for every request (measured 2026-12-14). The app
    # runs on the Go plan, so this is the endpoint it must speak to.
    "opencode": ("https://opencode.ai/inference/go/v1", "deepseek-v4.1-flash"),
}
DEFAULT_ORDER = ("commandcode", "open-design", "openrouter", "opencode")

# Owner decision 2026-12-17: model calls go through the Cloudflare AI Gateway.
# The gateway holds the provider keys and keeps the same three accounts as
# routes, so the rotation above is unchanged; only the transport moved. The
# gateway file carries `AI_GATEWAY_URL` (…/v1/<account>/<gateway>) and
# `AI_GATEWAY_TOKEN`, sent as `cf-aig-authorization`. When it is present it is
# used instead of the per-provider keys in `llm.env`.
DEFAULT_GATEWAY_FILE = "/SOCIAL/configs/ai-gateway.env"
GATEWAY_MODELS: dict[str, str] = {
    "commandcode": "custom-commandcode/deepseek/deepseek-v4.1-flash",
    # open-design (OpenAI-compatible, amr-link.open-design.ai/v1) is a gateway
    # custom provider with its key in the Secrets Store (added 2026-12-19),
    # tried before openrouter.
    "open-design": "custom-open-design/deepseek-v4.1-flash",
    "openrouter": "openrouter/deepseek/deepseek-v4.1-flash",
    # The Go-plan key is stored as BYOK under the gateway provider
    # `custom-opencode-go`; it still needs `x-opencode-session` (measured
    # 2026-12-17: `custom-opencode` returns 502, `custom-opencode-go` without
    # the header returns 400 MissingSessionID).
    "opencode": "custom-opencode-go/deepseek-v4.1-flash",
}

_EXHAUSTED_HINTS = (
    "insufficient balance",
    "insufficient_quota",
    "out of credits",
    "quota",
    "free usage limit",
    "rate limit",
    "rate_limit",
    "too many requests",
    "credit",
    "billing",
    "model_not_in_plan",
    "model is unavailable",
    "does not exist",
    "unauthorized",
    "invalid api key",
)
_EXHAUSTED_STATUS = {401, 402, 403, 404, 429}


class LLMUnavailable(RuntimeError):
    """Every provider in the chain refused; the reasons are all in the message."""


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str
    headers: dict[str, str] | None = None


# The Go gateway routes a request by session, so the value is stable for this
# process and overridable when a caller wants its own. It is not a secret: it
# identifies the request stream, not the account.
OPencode_SESSION = os.getenv("LLM_OPENCODE_SESSION", "") or (
    "ses_" + uuid.uuid4().hex[:24])


def _read_env(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return values
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip().strip('"').strip("'")
    return values


def gateway_chain(wanted: list[str], *, gateway_file: str | None = None) -> list[Provider]:
    """The same providers, routed through the AI Gateway, when it is configured."""
    path = gateway_file or os.getenv("LLM_GATEWAY_FILE", DEFAULT_GATEWAY_FILE)
    values = _read_env(path)
    url = values.get("AI_GATEWAY_URL", "").strip().rstrip("/")
    token = values.get("AI_GATEWAY_TOKEN", "").strip()
    if not url or not token:
        return []
    providers: list[Provider] = []
    for name in wanted:
        model = (os.getenv(f"LLM_GATEWAY_{name.upper()}_MODEL", "").strip()
                 or GATEWAY_MODELS.get(name, ""))
        if not model:
            continue
        headers = {"cf-aig-authorization": f"Bearer {token}"}
        if name == "opencode":
            headers["x-opencode-session"] = OPencode_SESSION
        # No provider key: the gateway supplies it. An empty api_key tells the
        # transport not to send an Authorization header that would override it.
        providers.append(Provider(name=name, base_url=f"{url}/compat", api_key="",
                                  model=model, headers=headers))
    return providers


def chain(*, keys_file: str | None = None, order: Iterable[str] | None = None,
          gateway_file: str | None = None) -> list[Provider]:
    """The providers this host can actually try, in the order it should try them."""
    wanted = [item.strip().lower() for item in (order or os.getenv("LLM_CHAIN", "").split(",")) if item.strip()]
    if not wanted:
        wanted = list(DEFAULT_ORDER)
    # An explicit keys file (argument or LLM_KEYS_FILE) selects direct keys.
    if not keys_file and not os.getenv("LLM_KEYS_FILE"):
        routed = gateway_chain(wanted, gateway_file=gateway_file)
        if routed:
            return routed
    path = keys_file or os.getenv("LLM_KEYS_FILE", DEFAULT_KEYS_FILE)
    keys = _read_env(path)
    providers: list[Provider] = []
    for name in wanted:
        key = keys.get(name.upper(), "").strip()
        if not key:
            continue
        base, model = PROVIDERS.get(name, ("", ""))
        base = os.getenv(f"LLM_{name.upper()}_BASE_URL", "").strip().rstrip("/") or base
        model = os.getenv(f"LLM_{name.upper()}_MODEL", "").strip() or model
        if not base or not model:
            continue
        headers = ({"x-opencode-session": OPencode_SESSION}
                   if name == "opencode" else None)
        providers.append(Provider(name=name, base_url=base, api_key=key,
                                  model=model, headers=headers))
    return providers


def available() -> bool:
    """Whether the AI Gateway or at least one provider key in ``llm.env`` is configured."""
    return bool(chain())


def output_ceiling() -> int:
    """The largest output budget a gateway here accepts before refusing.

    Measured on 2026-12-14: opencode answers `deepseek-v4.1-flash` at 4,000
    tokens and returns an empty body at 6,000, although the model's advertised
    limit is far larger. A caller may ask for more; the transport falls back to
    this ceiling rather than reporting the provider as exhausted.
    """
    try:
        value = int(os.getenv("LLM_OUTPUT_CEILING", "4000"))
    except ValueError:
        value = 4000
    return max(512, value)


def is_exhausted(status: int, body: str) -> bool:
    text = (body or "").casefold()
    if any(hint in text for hint in _EXHAUSTED_HINTS):
        return True
    return status in _EXHAUSTED_STATUS or 500 <= status <= 599


def _usage_fields(response: dict | None) -> tuple[int | None, int | None, float | None]:
    """Pull token counts and list cost from an OpenAI-shaped response."""
    if not isinstance(response, dict):
        return None, None, None
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None, None, None
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    cost = None
    opencode = usage.get("opencode")
    if isinstance(opencode, dict) and opencode.get("list_cost") is not None:
        cost = opencode.get("list_cost")
    elif usage.get("cost") is not None:
        cost = usage.get("cost")
    elif prompt is not None or completion is not None:
        # A provider that reports tokens but no price (open-design) is priced
        # from its tokens, so spend caps count it. Rates are conservative
        # DeepSeek V4.1 Flash list prices per million tokens (opencode's priced
        # calls fit $0.08 in / $0.59 out, before cache discounts).
        rate_in = float(os.getenv("LLM_FALLBACK_PRICE_IN_PER_M", "0.14"))
        rate_out = float(os.getenv("LLM_FALLBACK_PRICE_OUT_PER_M", "0.60"))
        cost = ((prompt or 0) * rate_in + (completion or 0) * rate_out) / 1e6
    return prompt, completion, cost


def _log_model_call(*, provider: Provider, purpose: str | None,
                    dev_slug: str | None, ref: str | None, ok: bool,
                    response: dict | None = None, error: str | None = None) -> None:
    """Record one provider attempt; logging must never break the caller."""
    try:
        from . import db
        prompt_tokens, completion_tokens, list_cost = _usage_fields(response)
        db.record_model_call(
            provider=provider.name,
            model=provider.model,
            purpose=purpose,
            dev_slug=dev_slug,
            ref=ref,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            list_cost=list_cost,
            ok=1 if ok else 0,
            error=error,
        )
    except Exception as exc:  # pragma: no cover - defensive logging boundary
        log.warning("model call log write failed: %s", exc)


def chat(
    *,
    messages: list[dict],
    payload: dict | None = None,
    timeout: float = 240.0,
    providers: list[Provider] | None = None,
    purpose: str | None = None,
    dev_slug: str | None = None,
    ref: str | None = None,
) -> tuple[dict, Provider]:
    """One chat completion, from the first provider that can answer.

    A gateway can refuse a large `max_tokens` while answering the same prompt at
    a smaller one (measured 2026-12-14: opencode answers at 4,000 and returns an
    empty body at 6,000+ regardless of the model's own limit). An empty answer is
    therefore retried once on the same provider at `LLM_OUTPUT_CEILING` before
    the chain moves on — otherwise a working provider looks exhausted and a
    caller that legitimately asks for 32k gets "no provider answered".
    """
    candidates = providers if providers is not None else chain()
    if not candidates:
        raise LLMUnavailable(
            "no LLM provider is configured; put OPENCODE / COMMANDCODE / OPENROUTER "
            f"keys in {os.getenv('LLM_KEYS_FILE', DEFAULT_KEYS_FILE)}"
        )
    ceiling = output_ceiling()
    reasons: list[str] = []
    for provider in candidates:
        body = dict(payload or {})
        body["model"] = provider.model
        body["messages"] = messages
        attempted = [body]
        requested = body.get("max_tokens")
        # Only opencode answers at a smaller budget after an empty one; on other
        # providers the retry was a second billed empty answer (2026-12-20).
        if (provider.name == "opencode" and isinstance(requested, int)
                and requested > ceiling):
            attempted.append({**body, "max_tokens": ceiling})
        for attempt in attempted:
            try:
                response = requests.post(
                    f"{provider.base_url}/chat/completions",
                    json=attempt,
                    timeout=timeout,
                    headers={
                        **({"Authorization": f"Bearer {provider.api_key}"}
                           if provider.api_key else {}),
                        "Content-Type": "application/json",
                        "User-Agent": USER_AGENT,
                        **(provider.headers or {}),
                    },
                )
            except requests.RequestException as exc:
                reasons.append(f"{provider.name}: {type(exc).__name__}: {exc}")
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=False, error=f"{type(exc).__name__}: {exc}")
                break
            if response.status_code != 200:
                text = response.text[:300]
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=False,
                    error=f"HTTP {response.status_code}: {text}")
                if not is_exhausted(response.status_code, text):
                    raise LLMUnavailable(
                        f"{provider.name} rejected the request ({response.status_code}): {text}"
                    )
                reasons.append(f"{provider.name}: {response.status_code} {text}")
                break
            try:
                data = response.json()
            except ValueError as exc:
                reasons.append(f"{provider.name}: unreadable JSON: {exc}")
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=False, error=f"unreadable JSON: {exc}")
                break
            if content_of(data).strip():
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=True, response=data)
                return data, provider
            # A 200 with nothing in it: the budget may be the reason, so try the
            # ceiling once before treating the provider as unusable.
            reasons.append(
                f"{provider.name}: empty answer at {attempt.get('max_tokens')} tokens")
            _log_model_call(
                provider=provider, purpose=purpose, dev_slug=dev_slug,
                ref=ref, ok=False, response=data,
                error=f"empty answer at {attempt.get('max_tokens')} tokens")
    raise LLMUnavailable("every provider in the chain refused:\n  " + "\n  ".join(reasons))


def content_of(response: dict) -> str:
    """The assistant text of an OpenAI-shaped completion."""
    choices = response.get("choices") or [{}]
    message = (choices[0] or {}).get("message") or {}
    return str(message.get("content") or "")
