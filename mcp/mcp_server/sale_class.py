# -*- coding: utf-8 -*-
"""Read the sale class from a development's own documents.

Sale class — presale, completed-but-unsold, or one owner's resale — is a
document-reading judgement, not a label lookup. Rules failed in both directions on
the same catalogue, measured 2026-12-03:

- *false resale*: `cardinal-tulum` is a new development delivering in June 2026,
  classified Resale because its salesbook says "On-resale prices based on market
  demand" — a market argument. `sunrise-residences` is Resale because an
  investment diagram lists "Future Resale" as an exit strategy.
- *false presale*: a completed development whose price list carries three
  `Reventa` rows is still sold as new stock; the reverse also happens.

The rules cannot win because the distinguishing evidence is the shape of the
evidence: a developer sells many units from one sheet and shows renders of
buildings that do not exist yet; an owner sells one unit, photographs the actual
apartment, and has no delivery schedule to promise. That is a reading task, and
this module reads it, then proves its answer against the source text.

Precedent in this codebase: `structure_classifier` and `image_caption` already use
the model to *decide* a classification, with the deterministic path as fallback.
This follows them, and adds what those do not have — the verdict must quote the
source, and a quote that is not in the text is rejected.

Called from extraction, result stored in the catalog like any other fact. Never
called at render or publish time (docs/ARCHITECTURE.md §4.1).
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from . import config, db, extractor, llm_provider

log = logging.getLogger(__name__)

PROMPT_VERSION = "sale-class-v2"

# How much of each document the reader sees. The opening pages carry the cover,
# the "entregamos en" stamp and the pricing table; the tail is legal boilerplate.
_HEAD_CHARS = 3500
_TAIL_CHARS = 1200
_MAX_DOCS = 10
_MAX_TOTAL = 24000

PROMPT = """You classify one real-estate development in the Riviera Maya by HOW IT IS BEING SOLD.

Read the documents below and answer with JSON only:

{{
  "saleClass": "presale" | "completed" | "resale",
  "confidence": "high" | "medium" | "low",
  "evidence": [
    {{"quote": "<exact text copied from the documents>", "document": "<document name>", "why": "<one sentence>"}}
  ],
  "reasoning": "<at most two sentences>"
}}

THE THREE CLASSES

- "presale": the building is not finished, or units are sold before completion.
  Evidence: a future delivery date, construction schedule, "preventa", "entrega
  2027", price lists for units that do not exist yet, renders of unbuilt buildings.
  A development can be partly sold and still a presale.

- "completed": the development IS finished and unsold units are still being sold by
  the developer as new. Evidence: delivery stated as immediate/delivered, a price
  list or availability map of many units with current stock, a completed project
  photographed, still offering developer financing or the developer's own sheet.
  This is NOT a resale: one owner is not selling and the developer still owns stock.

- "resale": ONE existing unit is being sold by its OWNER, not by the developer.
  Evidence: a single unit specification rather than a building's price list, the
  owner named as seller, "reventa" describing the unit itself, photographs of the
  actual furnished apartment, no delivery schedule because it already exists.
  A price list with many units rules this out. A word like "resale value",
  "future resale" or "on-resale prices" is an investment argument about the market
  and is NOT evidence that this listing is a resale.

DECISION ORDER — stop at the first that applies:
1. Is one owner selling one existing unit? Then "resale".
2. Is the development finished and selling its own unsold units as new? Then
   "completed".
3. Otherwise it is being sold before completion: "presale".

The strongest single signal is how many units are actually for sale. A document
that names ONE unit ("Unit For Sale: G1", "Departamento 102", "Villa C"), states
that unit's price, and mentions the project's total unit count separately, is
selling that one unit — that is a resale even when the whole building is finished
and furnished. A document that prices MANY units from one sheet is the developer
selling stock, which rules a resale out.

Judge only from the documents. Do not use general knowledge about the developer or
the area. If the documents genuinely do not say, answer "presale" with confidence
"low" and explain what is missing — never guess "resale", because a resale asserts
an owner and an ownership transfer that the evidence must support.

CLASSIFY THIS DEVELOPMENT: {name} ({city})

DOCUMENTS
{documents}
"""


def _documents_for_reading(slug: str) -> list[dict]:
    """The documents worth reading, with enough text to judge and not more."""
    usable = []
    for doc in db.get_documents(slug):
        if not db.public_source(doc) or str(doc.get("relevance") or "").strip().lower() == "developer":
            continue
        path = doc.get("text_path")
        if not path:
            continue
        doc_type = str(doc.get("doc_type_override") or doc.get("doc_type") or "other")
        # Billable reading: everything except two document kinds that cannot
        # answer the question — a developer profile describes the builder and a
        # video tour has no text. `other` is deliberately *included*: the decisive
        # document is often the unclassified one (`VILLA REVENTA.pdf` is typed
        # `other`, and it is the only file that says the unit is a resale).
        if doc_type in {"developer_profile", "video_tour"}:
            continue
        try:
            text = Path(path).read_text(errors="ignore")
        except OSError:
            continue
        text = "\f".join(" ".join(page.split()) for page in text.split("\f"))
        text = text.strip("\f ")
        if not text:
            continue
        usable.append({"name": str(doc.get("drive_name") or path),
                       "type": doc_type, "text": text, "doc": doc,
                       "drive_file_id": doc.get("drive_file_id"),
                       "document_hash": doc.get("md5")})

    # Prefer the documents that answer the question, then the longest. `other` sits
    # mid-list: it is often decisive, but a stray image caption should not crowd
    # out the price list.
    priority = {"price_list": 0, "availability_map": 0, "brochure": 1,
                "other": 2, "technical_specs": 3, "financing_plan": 4,
                "master_plan": 5, "promo": 6}
    usable.sort(key=lambda item: (priority.get(item["type"], 9), -len(item["text"])))
    return usable[:_MAX_DOCS]


def _render_with_sources(documents: list[dict]) -> tuple[str, list[dict]]:
    parts, shown, total = [], [], 0
    for index, doc in enumerate(documents, 1):
        text = doc["text"]
        if len(text) > _HEAD_CHARS + _TAIL_CHARS:
            text = text[:_HEAD_CHARS] + " [...] " + text[-_TAIL_CHARS:]
        block = f"--- DOCUMENT {index}: {doc['name']} (type: {doc['type']})\n{text}"
        if total + len(block) > _MAX_TOTAL:
            break
        parts.append(block)
        shown.append(doc)
        total += len(block)
    return "\n\n".join(parts), shown


def _render(documents: list[dict]) -> str:
    return _render_with_sources(documents)[0]


def _shown_excerpts(doc: dict) -> list[str]:
    """Return separate source spans actually included by _render."""
    text = doc["text"]
    if len(text) > _HEAD_CHARS + _TAIL_CHARS:
        text = text[:_HEAD_CHARS] + "\f" + text[-_TAIL_CHARS:]
    return [page for page in text.split("\f") if page]


def _complete(prompt: str) -> dict | None:
    """One model call, walking the provider chain (credits rotate between them)."""
    for provider in llm_provider.providers():
        try:
            content, finish = extractor.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=provider.model,
                max_tokens=1200,
                response_format={"type": "json_object"},
                timeout=180,
                api_key=provider.api_key,
                base_url=provider.base_url,
            )
        except Exception as exc:  # noqa: BLE001 - decide by status below
            if not llm_provider.is_provider_failure(exc):
                raise
            log.warning("sale-class reader: %s unavailable (%s)",
                        provider.name, str(exc)[:80])
            continue
        if not content:
            continue
        try:
            parsed = json.loads(content)
        except ValueError:
            log.warning("sale-class reader returned non-JSON from %s", provider.name)
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def read_sale_class(slug: str, *, dev: dict | None = None) -> dict | None:
    """Ask the documents what this development is. None when unreadable.

    The verdict is only accepted when it quotes the source. A quote that does not
    appear in the text means the answer was invented, and an invented sale class
    is worse than no sale class: it changes the copy, the analysis and the page.
    """
    dev = dev or db.get_development(slug)
    if not dev:
        return None
    mapping = db.get_current_drive_mapping(slug) or {}
    mapping_revision = mapping.get("revision")
    if mapping.get("mapping_state") != "verified" or mapping_revision is None:
        return None
    documents = [doc for doc in _documents_for_reading(slug)
                 if doc.get("drive_file_id") and doc.get("document_hash")]
    if not documents:
        # No readable source. Refuse before asking: a model given an empty
        # "DOCUMENTS" section will still answer, and measured 2026-12-03 it
        # invented a confident verdict with fabricated quotes for a development
        # with no documents at all. Verification caught it, but the call should
        # never be made.
        log.warning("%s has no readable document; no sale class", slug)
        return None

    body, shown_documents = _render_with_sources(documents)
    if not body:
        return None
    prompt = PROMPT.format(
        name=dev.get("name") or slug,
        city=dev.get("location") or "the Riviera Maya",
        documents=body,
    )
    answer = _complete(prompt)
    if not answer:
        return None

    sale_class = str(answer.get("saleClass") or "").strip().casefold()
    if sale_class not in {"presale", "completed", "resale"}:
        log.warning("sale-class reader returned an unknown class %r for %s",
                    answer.get("saleClass"), slug)
        return None

    verified, rejected = [], []
    for item in answer.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        quote = " ".join(str(item.get("quote") or "").split())
        if not quote:
            continue
        # Short quotes can occur by chance; a verdict needs a real one.
        if len(quote) < 12:
            rejected.append(quote)
            continue
        named = [doc for doc in shown_documents if item.get("document") == doc["name"]]
        # A name must identify exactly one shown source, and the full quote must
        # occur inside one contiguous excerpt actually included in the prompt.
        source = named[0] if len(named) == 1 else None
        if source and any(quote.casefold() in excerpt.casefold()
                          for excerpt in _shown_excerpts(source)):
            verified.append({
                "quote": quote,
                "document": source["name"],
                "why": str(item.get("why") or "")[:300],
                "drive_file_id": source["drive_file_id"],
                "document_hash": source["document_hash"],
                "doc_type": source["type"],
                "mapping_revision": mapping_revision,
            })
        else:
            rejected.append(quote)

    if not verified:
        log.warning("sale-class reader for %s gave no verifiable quote", slug)
        return None

    return {
        "sale_class": sale_class,
        "confidence": str(answer.get("confidence") or "low").casefold(),
        "reasoning": str(answer.get("reasoning") or "")[:600],
        "evidence": verified,
        "rejected_quotes": rejected,
        "prompt_version": PROMPT_VERSION,
        "source_documents": [doc["name"] for doc in shown_documents],
    }
