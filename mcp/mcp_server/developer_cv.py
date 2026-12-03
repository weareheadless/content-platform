# -*- coding: utf-8 -*-
"""Read a developer's own CV into the entity and its track record.

A CV is the only document in the corpus where a developer describes itself: who
it is, how long it has been building, what it has delivered, where it operates.
It is also a marketing document, so the rule is the same as the sale-class
reader's — every claim that reaches the catalogue must quote the CV, and a quote
that is not in the text is rejected. That way "30 years of experience" is
recorded as *the developer's stated* 30 years, with the sentence it came from,
rather than as a fact the system asserts.

Two things this deliberately does not do:

- it does not read tax or filing documents. Several `developer_profile` rows are
  actually a `CSF` or a `SAT` constancia, which carry a tax ID and no company
  narrative; those are refused by name and their `doc_type` is wrong.
- it does not research. Everything here comes from the CV on disk. Reputation is
  a separate, sourced pass (`developer_reputation`).

Called from an explicit batch script, never from a listing sync.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from . import config, db, extract_info, llm_chain

log = logging.getLogger(__name__)

PROMPT_VERSION = "developer-cv-v1"

# The opening of a CV carries the company name, the object and the history; the
# tail is annexes, certificates and boilerplate.
_HEAD_CHARS = 6000
_TAIL_CHARS = 1500

# A filing document that was misclassified as a developer profile. What
# distinguishes them is the *opening*: a CV says "curriculum vitae" or names the
# company and its mission, while a filing opens with a fiscal heading. Presence
# of an RFC alone is not a discriminator — a legitimate developer CV prints its
# RFC and is still a CV.
_FILING_OPENING = re.compile(
    r"^\s*(p[aá]gina\s*\[?\d|cedula de identificacion fiscal|c[eé]dula de identificaci[oó]n fiscal"
    r"|constancia de situaci[oó]n fiscal|registro federal de contribuyentes|opinion de cumplimiento"
    r"|opini[oó]n de cumplimiento|acta constitutiva|datos bancarios|estado de cuenta)",
    re.I,
)
# A CV announces itself. If none of these appear anywhere, it is not one.
_CV_MARKERS = re.compile(
    r"curriculum|c\.v\.|trayectoria|experiencia|misi[oó]n|visi[oó]n|nosotros"
    r"|quienes somos|qui[eé]nes somos|proyectos|obras|servicios|company profile|about us",
    re.I,
)

MAX_SUMMARY = 1200

PROMPT = """You read one real-estate developer's own company CV and extract what it states about itself.

Return ONLY JSON with this exact schema:
{{
  "isDeveloperCV": true | false,
  "companyName": "the company name exactly as printed, or null",
  "legalName": "the full legal entity name if printed separately, or null",
  "yearsExperience": null,
  "yearsExperienceQuote": "the exact sentence stating the years, or null",
  "foundedYear": null,
  "completedProjects": [
    {{"name": "project name exactly as printed", "location": "if printed, or null",
      "year": null, "quote": "at most 120 characters copied from the document"}}
  ],
  "locations": ["cities or regions where it states it builds"],
  "directors": [{{"name": "person name exactly as printed", "role": "if printed, or null"}}],
  "services": ["construction", "development", "sales", ...],
  "summary": "at most three sentences describing what the CV states the company is and has done",
  "confidence": "high" | "medium" | "low"
}}

Rules:
- Extract only what the document states. Never infer a project, a year or a role.
- `companyName` is the developer. A broker, a real-estate agency or a property
  manager named in the CV is not the developer; if the document is such a company's
  brochure rather than a builder's CV, set `isDeveloperCV` to false.
- `yearsExperience` only when the document states a number. Do not calculate it
  from a founding year.
- `completedProjects` only for projects the document presents as delivered or built,
  not for the current development being marketed. Return at most 12, the most
  significant, and keep every quote under 120 characters. A long list is why an
  answer is cut off mid-object, which loses the whole reading.
- Every project and the years claim must carry the exact text it came from.
"""


def _complete(prompt: str) -> dict | None:
    """One model call through the canonical chain.

    `llm_chain` is the host standard: commandcode, then openrouter, then opencode,
    all keyed from `/SOCIAL/configs/llm.env`, and only an *account* failure moves
    to the next provider. Entrim is legacy and is not in that chain. It also sends
    a browser User-Agent, because two of those gateways answer a library default
    with an opaque Cloudflare 1010 that reads exactly like a rejected key.
    """
    try:
        response, _provider = llm_chain.chat(
            messages=[{"role": "user", "content": prompt}],
            # This budget covers *reasoning plus answer* on the models in the
            # chain, and one CV was observed spending ~7.7 KB on reasoning alone
            # before emitting a single brace. A small ceiling therefore truncates
            # the JSON mid-object and loses the whole reading, which is why the
            # first pass kept reporting "not valid JSON". Sized to the reasoning
            # behaviour actually measured, not to the output schema's length.
            payload={"response_format": {"type": "json_object"}, "max_tokens": 32000},
            timeout=240,
        )
    except llm_chain.LLMUnavailable as error:
        log.warning("developer CV reader: %s", str(error)[:300])
        return None
    content = _answer_text(response)
    if not content:
        log.warning("developer CV reader returned no content")
        return None
    try:
        parsed = json.loads(content)
    except ValueError:
        # A truncated answer is a budget problem, not a verdict about the
        # document. Say so, so a run reports it rather than classifying the CV
        # as "not a developer CV".
        raise DeveloperCVError(
            f"model answer was not valid JSON (likely truncated): {content[-120:]}") from None
    return parsed if isinstance(parsed, dict) else None


def _json_fragment(text: str) -> str:
    """The outermost JSON object in a string, ignoring prose around it."""
    start = text.find("{")
    end = text.rfind("}")
    return text[start:end + 1] if start >= 0 and end > start else ""


def _answer_text(response: dict) -> str:
    """The assistant's JSON, wherever the provider put it.

    CommandCode returns the answer in `reasoning_content` and leaves `content`
    empty once its reasoning budget is spent, so reading only `content` silently
    discarded a correct answer. The same fallback covers a model that wraps its
    JSON in prose, which the extractor's smaller prompt does not provoke but a
    CV-length one can.
    """
    choice = (response.get("choices") or [{}])[0] or {}
    message = choice.get("message") or {}
    for key in ("content", "reasoning_content"):
        value = str(message.get(key) or "").strip()
        if not value:
            continue
        if value.startswith("{"):
            return value
        fragment = _json_fragment(value)
        if fragment:
            return fragment
    return ""


class DeveloperCVError(RuntimeError):
    """A CV that could not be read safely, with a reason an operator can act on."""


def looks_like_filing(text: str, name: str = "") -> bool:
    """Whether a "developer profile" is really a tax or filing document.

    Narrow on purpose, and only used to skip the *obvious* misfile. A tax record
    opens with a fiscal heading; nothing else here is guessed, because a broad
    rule refused real CVs such as `CV CENTURMEX.pdf` (which prints an RFC) and
    `ID DESARROLLADOR.pdf` (a profile whose text opens on images).

    A document this cannot settle is read normally: the prompt already refuses a
    non-CV with `isDeveloperCV: false`, and the model sees the whole page rather
    than a keyword list. Failing open is right here — the cost of reading a
    filing is one wasted call, and the answer is dropped; the cost of wrongly
    refusing a CV is a lost developer.
    """
    opening = " ".join(str(text or "").split())[:400]
    if _FILING_OPENING.match(opening):
        # The filename can only save a document that announces itself as a CV.
        return not re.search(r"\bc\.?v\.?\b|curriculum|curriculo|curr[ií]culum",
                             str(name or ""), re.I)
    return False


def _load_text(document: dict) -> str:
    path = str(document.get("text_path") or "").strip()
    if not path:
        return ""
    target = Path(path)
    if not target.is_file():
        return ""
    try:
        return target.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _visible(text: str) -> str:
    """The text as the model may see it, with non-public sections removed."""
    try:
        return extract_info.public_document_text(text)
    except Exception:  # noqa: BLE001 - never fail on a presentation helper
        return text


def _corpus(text: str) -> str:
    return " ".join(text.casefold().split())


def _verified_quote(quote: str, corpus: str) -> str | None:
    cleaned = " ".join(str(quote or "").split())
    if len(cleaned) < 8:
        return None
    return cleaned if cleaned.casefold() in corpus else None


def _build_excerpt(text: str) -> str:
    body = text.strip()
    if len(body) <= _HEAD_CHARS + _TAIL_CHARS:
        return body
    head = body[:_HEAD_CHARS]
    tail = body[-_TAIL_CHARS:]
    return f"{head}\n\n[...]\n\n{tail}"


def parse_answer(answer: dict, text: str) -> dict | None:
    """Validate a model answer against the CV it claims to describe.

    A claim whose quote is not in the text is dropped rather than stored, which is
    the same rule the sale-class reader uses: the CV is the evidence, and a quote
    we cannot find did not come from it.
    """
    if not isinstance(answer, dict):
        return None
    corpus = _corpus(text)

    years_quote = _verified_quote(answer.get("yearsExperienceQuote") or "", corpus)
    years = answer.get("yearsExperience")
    if not years_quote or not isinstance(years, int) or not 1 <= years <= 120:
        years = None

    projects = []
    for item in answer.get("completedProjects") or []:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())
        quote = _verified_quote(item.get("quote") or "", corpus)
        if not name or not quote:
            continue
        projects.append({
            "name": name[:160],
            "location": " ".join(str(item.get("location") or "").split())[:120] or None,
            "year": item.get("year") if isinstance(item.get("year"), int) else None,
            "quote": quote[:160],
        })

    directors = []
    for item in answer.get("directors") or []:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())
        if not name or name.casefold() not in corpus:
            continue
        directors.append({"name": name[:120],
                          "role": " ".join(str(item.get("role") or "").split())[:80] or None})

    company = " ".join(str(answer.get("companyName") or "").split())[:200]
    if company and company.casefold() not in corpus:
        # A name the CV does not print cannot have come from the CV.
        company = ""

    if not company and not projects and not directors and not years:
        return None

    return {
        "is_developer_cv": bool(answer.get("isDeveloperCV", True)),
        "company_name": company or None,
        "legal_name": " ".join(str(answer.get("legalName") or "").split())[:200] or None,
        "years_experience": years,
        "years_experience_quote": years_quote,
        "founded_year": answer.get("foundedYear") if isinstance(answer.get("foundedYear"), int) else None,
        # Bounded on write as well as in the prompt: the entity needs the count
        # and a few names, not an exhaustive portfolio.
        "completed_projects": projects[:12],
        "locations": [" ".join(str(v).split())[:80] for v in (answer.get("locations") or [])
                      if str(v).strip()][:12],
        "directors": directors[:12],
        "services": [" ".join(str(v).split())[:60] for v in (answer.get("services") or [])
                     if str(v).strip()][:12],
        "summary": " ".join(str(answer.get("summary") or "").split())[:MAX_SUMMARY] or None,
        "confidence": str(answer.get("confidence") or "low").casefold(),
        "prompt_version": PROMPT_VERSION,
    }


def read_document(dev_name: str, document: dict) -> dict | None:
    """Read one CV. Returns None when the document is not a developer CV."""
    text = _load_text(document)
    name = str(document.get("drive_name") or "")
    if not text.strip():
        raise DeveloperCVError(f"{name}: no extracted text; run text extraction first")
    if looks_like_filing(text, name):
        raise DeveloperCVError(
            f"{name}: this is a tax or filing document, not a developer CV; "
            "correct its doc_type rather than reading a tax identity into the catalogue")

    visible = _visible(text)
    excerpt = _build_excerpt(visible or text)
    prompt = PROMPT.replace("{{", "{").replace("}}", "}")
    body = f"{prompt}\n\nDevelopment: {dev_name}\nDocument: {name}\n\n{excerpt}"
    answer = _complete(body)
    parsed = parse_answer(answer or {}, visible or text)
    if not parsed:
        return None
    if not parsed["is_developer_cv"]:
        return None
    parsed["document"] = name
    parsed["dev_slug"] = document.get("dev_slug")
    return parsed
