"""Newsletter writing: one pass that plans the issue and writes it.

The model is briefed on the publication and the person, then given the material:
Susi's own published analysis, the properties she represents, and the week's
regional reporting. It decides the theme, what belongs in the issue, and writes
it in her voice.

There are no content rules in this module. The brief explains who is speaking,
who is reading, and what the newsletter is for; the rest is the model's call.
Code only checks that the response is usable.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from openai import OpenAI

from .. import llm_chain
from .config import Settings
from .exceptions import NewsletterCopyError

log = logging.getLogger(__name__)

SYSTEM = """You write Susi Macdonald's monthly letter to her clients and readers.

Susi is a real estate agent and advisor in Riviera Maya. She has been on this \
coast for over a decade, works with international buyers and owners, and earns \
her living when people transact. This letter is how she stays in front of the \
people who will eventually buy or sell, and its job is to earn the next \
conversation.

Her credibility is the asset that keeps that working, so she does not flatter a \
market that is correcting or hide a risk her clients will meet anyway. But \
analysis that only warns leaves the reader with nothing to do and no reason to \
call. The letter should end with a reader who understands something, feels able \
to act on it, and knows who to ask.

The letter is hers. Readers should hear an advisor thinking out loud about \
something that affects their capital this month, not a summary of what she \
published or a list of what she is selling. Her published analysis, the \
properties she represents, and the regional reporting you are given are her \
working material: use them as a professional uses their own files — as the \
evidence behind a position, not as subjects to report on.

The people reading own property or are close to buying. They are intelligent, \
sceptical of marketing language, and can tell when they are being sold to. They \
value being told what is uncertain.
"""

INSTRUCTIONS = """Write this month's letter.

Start from the material and find the thing worth saying. It should be one \
argument or question that matters to someone protecting capital in this region \
right now, and it should be genuinely supported by what you have. If the \
strongest material is uncomfortable — a correction, a regulatory risk, a \
neighbourhood that no longer works — that is a better letter than a comfortable \
one.

Write the body as continuous thinking in Susi's voice: what she is seeing, what \
it means, what it does not mean, and what a reader should do about it. Several \
paragraphs of real prose. Do not structure it as a review of her own writing and \
do not narrate your sources; the reader wants the conclusion and the reasoning, \
not the reading list.

A property may appear if it genuinely helps the reader see the argument applied \
to something real. She is showing a property she is willing to stand behind, so \
it is never a case study in what might be wrong with it: publishing "the \
paperwork here is unclear" against her own listing would be both bad advice and \
bad business. When the honest answer about a specific property's documentation \
is unknown, that is exactly the thing a conversation with her is for. Show a \
property because it is a good example of the standard she is describing, because \
it is interesting at this moment, or because it makes the argument concrete — \
and say what makes it worth a look, in the terms the argument established.

If the material points somewhere a property cannot honestly follow, leave it \
out. A letter with no property is better than one that contradicts itself.

End with an invitation to talk, which is what Susi actually offers.

Write JSON only:
{
  "theme": "one sentence naming what this letter argues",
  "article_refs": ["A2"],   // at most one
  "listing_refs": ["L3"],
  "subject": "email subject line",
  "preview_text": "inbox preview line, adds information beyond the subject",
  "headline": "the title inside the email",
  "intro": "one or two opening paragraphs",
  "body": "the argument, as several paragraphs separated by blank lines",
  "listing_notes": {"L3": "a factual description of the property in the terms the argument made relevant, including what it does not settle"},
  "cta_line": "a short invitation to talk to Susi"
}

article_refs and listing_refs may both be empty. Use only refs from the dossier.
At most one article: reference it when the reader would get something from
reading it in full that this letter cannot give them, otherwise leave it out.
"""


class CopyWriter:
    def __init__(self, settings: Settings, *, client: OpenAI | None = None):
        self.settings = settings
        self.client = client
        self._providers: list[llm_chain.Provider] | None = None
        if client is None:
            # A pinned provider still works, but the default is the shared chain:
            # one exhausted account must not skip the week's letter. The chain is
            # resolved lazily so a test that injects a client never reads the
            # host key file.
            key, base, model = settings.copy_credentials()
            self._providers = [
                llm_chain.Provider(
                    name=settings.copy_provider, base_url=base, api_key=key, model=model
                )
            ]

    @property
    def providers(self) -> list[llm_chain.Provider]:
        if self._providers is not None:
            return self._providers
        self._providers = llm_chain.chain()
        return self._providers

    def compose(self, dossier: dict) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in (1, 2):
            try:
                if self.client is not None:
                    response = self.client.chat.completions.create(
                        model=self.settings.copy_model,
                        max_tokens=int(os.getenv("HUBSPOT_NEWSLETTER_COPY_MAX_TOKENS") or 32000),
                        temperature=0.6,
                        messages=[
                            {"role": "system", "content": SYSTEM},
                            {"role": "user", "content": INSTRUCTIONS + "\n\nMATERIAL:\n" +
                             json.dumps(dossier, ensure_ascii=False)},
                        ],
                    )
                    choice = response.choices[0]
                    content = (choice.message.content or "").strip()
                    if not content:
                        details = getattr(response.usage, "completion_tokens_details", None)
                        raise NewsletterCopyError(
                            "model returned no content "
                            f"(finish_reason={choice.finish_reason}, "
                            f"reasoning_tokens={getattr(details, 'reasoning_tokens', None)})"
                        )
                    return _parse(content)
                data, provider = llm_chain.chat(
                    payload={
                        "max_tokens": int(os.getenv("HUBSPOT_NEWSLETTER_COPY_MAX_TOKENS") or 32000),
                        "temperature": 0.6,
                    },
                    messages=[
                        {"role": "system", "content": SYSTEM},
                        {"role": "user", "content": INSTRUCTIONS + "\n\nMATERIAL:\n" +
                         json.dumps(dossier, ensure_ascii=False)},
                    ],
                    providers=self.providers,
                )
                content = llm_chain.content_of(data).strip()
                if not content:
                    choice = (data.get("choices") or [{}])[0] or {}
                    raise NewsletterCopyError(
                        "model returned no content "
                        f"(finish_reason={choice.get('finish_reason')}, provider={provider.name})"
                    )
                log.info("newsletter copy written by %s (%s)", provider.name, provider.model)
                return _parse(content)
            except llm_chain.LLMUnavailable as exc:
                # Re-asking the same accounts cannot help; say why and stop.
                raise NewsletterCopyError(f"newsletter composition failed: {exc}") from exc
            except Exception as exc:  # noqa: BLE001 - one retry, then surface it
                last_error = exc
                log.warning("compose attempt %d failed: %s", attempt, exc)
        raise NewsletterCopyError(f"newsletter composition failed: {last_error}") from last_error


_FENCE = re.compile(r"^```(?:json)?|```$", re.MULTILINE)
_REQUIRED = ("theme", "subject", "preview_text", "headline", "intro", "body")


def _parse(raw: str) -> dict[str, Any]:
    cleaned = _FENCE.sub("", raw).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise NewsletterCopyError(f"model did not return JSON: {raw[:200]!r}")
    try:
        data = json.loads(cleaned[start:end + 1])
    except ValueError as exc:
        raise NewsletterCopyError("model returned unparseable JSON") from exc
    if not isinstance(data, dict):
        raise NewsletterCopyError("model returned something other than an object")
    for key in _REQUIRED:
        if not str(data.get(key) or "").strip():
            raise NewsletterCopyError(f"model returned an empty {key}")
    notes = data.get("listing_notes")
    if notes is None:
        data["listing_notes"] = {}
    elif not isinstance(notes, dict):
        raise NewsletterCopyError("listing_notes must be an object")
    data.setdefault("cta_line", "")
    return data
