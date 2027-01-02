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

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import requests

log = logging.getLogger(__name__)

# Running list cost of every call this process logged. A capped run reads the
# difference before and after its own work, so concurrent jobs in other
# processes never count against its budget.
_PROCESS_SPEND = {"cost": 0.0, "calls": 0, "unpriced": 0}
_PROCESS_SPEND_LOCK = threading.Lock()


def process_spend() -> float:
    """List cost of every model call this process has logged so far."""
    with _PROCESS_SPEND_LOCK:
        return float(_PROCESS_SPEND["cost"])


def unpriced_successes() -> int:
    with _PROCESS_SPEND_LOCK:
        return _PROCESS_SPEND.get("unpriced", 0)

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


# Never sent to a provider: see `chat`.
OUTPUT_CAP_KEYS = frozenset({"max_tokens", "max_completion_tokens", "max_output_tokens"})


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


def is_exhausted(status: int, body: str) -> bool:
    text = (body or "").casefold()
    if any(hint in text for hint in _EXHAUSTED_HINTS):
        return True
    return status in _EXHAUSTED_STATUS or 500 <= status <= 599


_CREDIT_ERROR = re.compile(
    r"\b(?:insufficient (?:funds|balance|credits?|quota)|out of credits?|"
    r"no (?:remaining )?credits?(?: left| remaining)?|"
    r"(?:credits?|balance|credit balance|spending limit|billing hard limit) "
    r"(?:(?:is|has been) )?(?:exhausted|depleted|exceeded|reached|too low)|"
    r"(?:weekly|monthly) (?:usage )?(?:limit|quota) (?:reached|exceeded|exhausted)|"
    r"usage limit reached \(monthly, resets in |"
    r"(?:reached|exceeded) (?:your |the )?weekly (?:usage )?(?:limit|quota)|"
    r"not enough credits?|credits? (?:limit exceeded|used up))\b"
)


def _credit_fallback(provider: Provider, status: int, text: str) -> Provider | None:
    """Only gateway BYOK requests can use the shared OpenKodo account."""
    auth = (provider.headers or {}).get("cf-aig-authorization")
    if provider.name not in {"commandcode", "opencode"} or provider.api_key or not auth:
        return None
    normalized = re.sub(r"[_\s-]+", " ", text.casefold())
    if status != 402 and not _CREDIT_ERROR.search(normalized):
        return None
    return Provider("openkodo", provider.base_url, "",
                    "custom-openkodo/deepseek-v4.1-flash-1214",
                    {"cf-aig-authorization": auth})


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
        with _PROCESS_SPEND_LOCK:
            _PROCESS_SPEND["cost"] += float(list_cost or 0.0)
            _PROCESS_SPEND["calls"] += 1
            if ok and list_cost is None:
                _PROCESS_SPEND["unpriced"] = _PROCESS_SPEND.get("unpriced", 0) + 1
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


def _luna_usage(reply):
    """OpenAI standard text rates, USD per million tokens, 2026-12-31.

    https://developers.openai.com/api/docs/pricing — cache reads, writes
    and ordinary input are disjoint. Reasoning is already in output_tokens.
    """
    unknown = (None, None, None)
    usage = reply.get("usage") if isinstance(reply, dict) else None
    if not isinstance(usage, dict):
        return unknown
    details = usage.get("input_tokens_details", {})
    if not isinstance(details, dict):
        return unknown
    split = details.get("cache_write_tokens_details", {})
    if not isinstance(split, dict):
        return unknown
    inp, out = usage.get("input_tokens"), usage.get("output_tokens")
    cached = details.get("cached_tokens", 0)
    written = details.get("cache_write_tokens", 0)
    short, long = split.get("ttl_30m_tokens", 0), split.get("ttl_12h_tokens", 0)
    if (reply.get("service_tier") not in (None, "default", "standard")
            or reply.get("model") != "gpt-6-luna"
            or any(type(n) is not int or n < 0 for n in (inp, out, cached, written, short, long))
            or not inp or cached + written > inp or short + long != written
            or usage.get("total_tokens", inp + out) != inp + out):
        return unknown
    normal, hit, output = (.10, .01, .50) if inp <= 272000 else (.20, .02, .75)
    ordinary = inp - cached - written
    return inp, out, ((ordinary + 1.25 * short + 2.5 * long) * normal
                      + cached * hit + out * output) / 1e6


_LUNA_OAUTH = Provider("chatgpt-oauth", "", "", "gpt-6-luna")
_STAGE1_OAUTH_PURPOSES = ("document_facts", "price_list", "document")


def luna_text(messages, *, purpose, dev_slug, ref, before_send):
    """Send one text prompt through the CLI's existing ChatGPT login."""
    from . import db

    if (not isinstance(messages, (list, tuple)) or len(messages) != 1
            or not isinstance(messages[0], dict)
            or set(messages[0]) != {"role", "content"}
            or messages[0]["role"] != "user"
            or not isinstance(messages[0]["content"], str)
            or not messages[0]["content"].strip()):
        raise LLMUnavailable("Luna OAuth requires one nonempty user text message")

    env = {key: os.environ[key] for key in ("HOME", "PATH", "LANG", "CODEX_HOME")
           if key in os.environ}
    with tempfile.TemporaryDirectory(prefix="luna-oauth-") as cwd:
        options = dict(cwd=cwd, env=env, capture_output=True, encoding="utf-8",
                       errors="replace", shell=False)
        try:
            status = subprocess.run(["codex", "login", "status"],
                                    stdin=subprocess.DEVNULL, **options)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise LLMUnavailable("Luna OAuth login check failed; no request sent") from None
        if (status.returncode != 0 or not any(
                line.strip() == "Logged in using ChatGPT"
                for line in (status.stdout + "\n" + status.stderr).splitlines())):
            raise LLMUnavailable("Luna requires ChatGPT OAuth login; no request sent")

        output = Path(cwd) / "answer"
        command = ["codex", "exec", "--ignore-user-config", "--ephemeral",
                   "--skip-git-repo-check", "-s", "read-only", "-m", _LUNA_OAUTH.model,
                   "-c", 'model_provider="openai"', "-o", str(output), "-"]
        prompt = "No tools. Return only raw JSON, without Markdown.\n\n" + messages[0]["content"]
        before_send()
        error = "interrupted OAuth command"
        try:
            result = subprocess.run(command, input=prompt, **options)
            if result.returncode != 0:
                error = "OAuth command failed"
            else:
                answer = output.read_text(encoding="utf-8").strip() if output.is_file() else ""
                error = None if answer else "empty answer"
        except (OSError, subprocess.SubprocessError, ValueError):
            error = "OAuth command or answer read failed"
        finally:
            with _PROCESS_SPEND_LOCK:
                _PROCESS_SPEND["calls"] += 1
                _PROCESS_SPEND["unpriced"] += 1
            # Keep accounting failures visible to callers holding durable
            # reservations. OAuth supplies no reliable usage or dollar cost.
            db.record_model_call(provider=_LUNA_OAUTH.name, model=_LUNA_OAUTH.model,
                                 purpose=purpose, dev_slug=dev_slug, ref=ref,
                                 list_cost=None, prompt_tokens=None, completion_tokens=None,
                                 ok=int(error is None), error=error)
        if error is not None:
            raise LLMUnavailable(f"Luna: {error}; no fallback")
    return answer, "openai/" + _LUNA_OAUTH.model


def _completion(response):
    """Keep answer deltas only; usage may arrive after the finish event."""
    if "text/event-stream" not in str(response.headers.get("Content-Type", "")).lower():
        return response.json()
    parts, usage, finish = [], {}, None
    for line in response.iter_lines():
        if not line.startswith(b"data:"):
            continue
        raw = line[5:].strip()
        if raw == b"[DONE]":
            break
        if not raw:
            continue
        event = json.loads(raw)
        if event.get("error"):
            raise ValueError("provider stream error")
        usage.update(event.get("usage") or {})
        for choice in event.get("choices") or []:
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or choice.get("message") or {}
            if delta.get("content"):
                parts.append(delta["content"])
            finish = choice.get("finish_reason") or finish
    if not finish:
        raise ValueError("stream ended before finish event")
    return {"choices": [{"message": {"role": "assistant", "content": "".join(parts)},
                         "finish_reason": finish}], "usage": usage}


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

    No output cap is ever sent (owner decision 2026-12-23). The model reasons
    before it answers and the reasoning counts against `max_tokens`: measured
    the same day, commandcode and opencode at 2,400 spent all of it on ~10k
    characters of reasoning and returned `finish: length` with no content,
    while the same prompt without a cap answered in full (~3,400 tokens). A
    caller's `max_tokens` / `max_completion_tokens` is therefore dropped here,
    and a potentially billed completion ends the request, even if unusable.
    """
    if os.getenv("MCP_STAGE1_OAUTH") == "1" and purpose in _STAGE1_OAUTH_PURPOSES:
        answer, model = luna_text(messages, purpose=purpose, dev_slug=dev_slug, ref=ref,
                                  before_send=lambda: None)
        return {"model": model, "choices": [{
            "message": {"role": "assistant", "content": answer}, "finish_reason": "stop",
        }]}, _LUNA_OAUTH

    candidates = list(providers) if providers is not None else chain()
    text_only = all(
        part.get("type") == "text"
        for message in messages if isinstance(message.get("content"), list)
        for part in message["content"] if isinstance(part, dict)
    )
    if not candidates:
        raise LLMUnavailable(
            "no LLM provider is configured; put OPENCODE / COMMANDCODE / OPENROUTER "
            f"keys in {os.getenv('LLM_KEYS_FILE', DEFAULT_KEYS_FILE)}"
        )
    reasons: list[str] = []
    # Command Code requires one session id per conversation (from 2026-12-23
    # 23:59 UTC a request without one fails 400 session_id_required). Each
    # chat() call is its own conversation.
    conversation_id = "conv_" + uuid.uuid4().hex
    for index, provider in enumerate(candidates):
        body = {key: value for key, value in (payload or {}).items()
                if key not in OUTPUT_CAP_KEYS}
        body["model"] = provider.model
        body["messages"] = messages
        streaming = provider.name == "commandcode" and text_only
        if streaming:
            for key in ("thinking", "reasoning", "reasoning_effort"):
                body.pop(key, None)
            body.update(stream=True, stream_options={"include_usage": True})
        attempted = [body]
        for attempt in attempted:
            try:
                response = requests.post(
                    f"{provider.base_url}/chat/completions",
                    json=attempt,
                    **({"stream": True} if streaming else {}),
                    timeout=timeout,
                    headers={
                        **({"Authorization": f"Bearer {provider.api_key}"}
                           if provider.api_key else {}),
                        "Content-Type": "application/json",
                        "User-Agent": USER_AGENT,
                        **({"Accept": "text/event-stream"} if streaming else {}),
                        **({"cf-aig-collect-log": "false", "cf-aig-request-timeout": "1800000"}
                           if streaming and (provider.headers or {}).get("cf-aig-authorization") else {}),
                        **({"CommandCode-Session-Id": conversation_id}
                           if provider.name == "commandcode" else {}),
                        **(provider.headers or {}),
                    },
                )
            except requests.RequestException as exc:
                reasons.append(f"{provider.name}: {type(exc).__name__}: {exc}")
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=False, error=f"{type(exc).__name__}: {exc}")
                raise LLMUnavailable(f"{provider.name}: uncertain request outcome") from exc
            if response.status_code != 200:
                text = response.text[:300]
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=False,
                    error=f"HTTP {response.status_code}: {text}")
                fallback = (_credit_fallback(provider, response.status_code, response.text)
                            if text_only and purpose != "drip_vision" else None)
                # Keep earlier providers in place. If OpenRouter already ran
                # (or is absent), use the reserve last without replaying it.
                if fallback and not any(p.name == "openkodo" for p in candidates):
                    slot = next((i for i in range(index + 1, len(candidates))
                                 if candidates[i].name == "openrouter"), len(candidates))
                    candidates.insert(slot, fallback)
                if not fallback and not is_exhausted(response.status_code, text):
                    raise LLMUnavailable(
                        f"{provider.name} rejected the request ({response.status_code}): {text}"
                    )
                reasons.append(f"{provider.name}: {response.status_code} {text}")
                break
            try:
                data = _completion(response) if streaming else response.json()
                choice = (data.get("choices") or [{}])[0]
                finish = choice.get("finish_reason")
                content = (choice.get("message") or {}).get("content")
                if content is not None and not isinstance(content, str):
                    raise ValueError("non-text completion")
            except (ValueError, TypeError, AttributeError, KeyError, requests.RequestException) as exc:
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=False, error=f"unreadable JSON: {exc}")
                raise LLMUnavailable(f"{provider.name}: unreadable completion") from exc
            finally:
                if streaming:
                    response.close()
            if finish in ("length", "content_filter"):
                _log_model_call(provider=provider, purpose=purpose, dev_slug=dev_slug,
                                ref=ref, ok=False, response=data, error="provider truncated completion")
                raise LLMUnavailable(f"{provider.name}: provider truncated completion")
            if content and content.strip():
                _log_model_call(
                    provider=provider, purpose=purpose, dev_slug=dev_slug,
                    ref=ref, ok=True, response=data)
                return data, provider
            _log_model_call(
                provider=provider, purpose=purpose, dev_slug=dev_slug,
                ref=ref, ok=False, response=data, error="empty answer")
            raise LLMUnavailable(f"{provider.name}: empty answer")
    raise LLMUnavailable("every provider in the chain refused:\n  " + "\n  ".join(reasons))


def content_of(response: dict) -> str:
    """The assistant text of an OpenAI-shaped completion."""
    choices = response.get("choices") or [{}]
    message = (choices[0] or {}).get("message") or {}
    return str(message.get("content") or "")
