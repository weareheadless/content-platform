#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent factual-accuracy audit of READ -> WRITE -> CHECK result JSONs.

Reads result files produced by the READ -> WRITE -> CHECK dry run (``<slug>.json``)
and, for each listing, makes ONE independent model call that compares every
factual claim in the published bundle (EN and ES, prose, title, meta and spec
rows) against the original source documents loaded read-only through
``mcp_server.read_write_check.load_inputs``.  It writes per-listing audit files,
a JSON summary and a Markdown summary.

Offline / read-only against the catalog.  No database writes, no publication.

Usage:
    python scripts/audit_read_write_check.py --in /tmp/rwc --out /tmp/rwc-audit --parallel 3
    python scripts/audit_read_write_check.py --help
    python scripts/audit_read_write_check.py --self-test
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import llm_chain  # noqa: E402
from mcp_server import read_write_check as rwc  # noqa: E402

MODEL_TIMEOUT_S = 600.0
AUDIT_MAX_TOKENS = 32000
VERDICTS = ("supported", "unsupported", "contradicted")
SEVERITIES = ("material", "minor")
NA_JUDGMENTS = ("correct_na", "missed_fact")

SYSTEM_RULES = """You are auditing a published real-estate listing for factual accuracy against its source documents.

List EVERY factual claim in the listing (English AND Spanish, including spec rows, title and meta description) — numbers, dates, unit types, amenities, location, developer, price — and for each give:
- verdict: "supported" | "unsupported" | "contradicted"
- severity: "material" | "minor"
- the source quote (verbatim) when supported or contradicted, plus the document_id it came from.

Material = a buyer could be misled about what they get or pay (sizes, bedrooms, bathrooms, parking, delivery, price, unit types, amenities that belong to this development, location).
Minor = wording, emphasis, rounding, tone.

Also judge each N/A / N/D spec row:
- "correct_na" (the sources really do not state it)
- "missed_fact" (the sources do state it — quote it verbatim)

Documents may be outdated or contradict each other: when sources conflict, a claim matching any current-looking source is "supported", but note the conflict in the claim's "note" and in the top-level "conflicts" list.

Be exhaustive and independent: do not assume the listing is correct, and do not assume the fact sheet is complete.

Return STRICT JSON ONLY (no markdown, no prose outside JSON) with exactly this shape:
{
  "claims": [
    {
      "claim": "the factual claim from the listing, quoted or closely paraphrased",
      "field": "seo_title | meta_description | intro_html | description_html | amenities_html | spec_row | price_display | other",
      "language": "en | es",
      "verdict": "supported | unsupported | contradicted",
      "severity": "material | minor",
      "quote": "verbatim source quote (required for supported/contradicted when available)",
      "document_id": "source document_id for the quote, or empty",
      "note": "optional explanation, or note of a source conflict"
    }
  ],
  "na_rows": [
    {
      "label": "spec row label",
      "language": "en | es",
      "value": "N/A | N/D",
      "judgment": "correct_na | missed_fact",
      "quote": "verbatim source quote if missed_fact, else empty",
      "document_id": "source document_id for the quote, or empty",
      "note": "optional"
    }
  ],
  "conflicts": [
    {"claim": "...", "note": "how the sources conflict", "document_ids": ["..."]}
  ],
  "notes": "optional overall notes"
}
"""


class AuditError(RuntimeError):
    """The audit could not produce a valid result for a listing."""


def load_inputs(slug: str) -> dict:
    """Read-only source document load (patched in the self-test)."""
    return rwc.load_inputs(slug)


# ── model transport ─────────────────────────────────────────────────────────

def _chat(messages: list[dict], *, purpose: str, max_tokens: int = AUDIT_MAX_TOKENS,
          timeout: float = MODEL_TIMEOUT_S) -> tuple[str, dict]:
    payload = {
        "max_tokens": int(max_tokens),
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    started = time.perf_counter()
    try:
        response, provider = llm_chain.chat(
            messages=messages,
            payload=payload,
            timeout=timeout,
        )
    except llm_chain.LLMUnavailable as exc:
        raise AuditError(f"{purpose} model unavailable: {exc}") from exc
    duration = round(time.perf_counter() - started, 6)
    call = {
        "purpose": purpose,
        "provider": getattr(provider, "name", None) or "unknown",
        "model": getattr(provider, "model", None),
        "duration_s": duration,
        "max_tokens": int(max_tokens),
    }
    return (llm_chain.content_of(response) or ""), call


def _parse_json_object(text: str | None) -> tuple[dict | None, str | None]:
    if not text or not str(text).strip():
        return None, "empty answer"
    candidate = str(text).strip()
    if candidate.startswith("```"):
        candidate = candidate.removeprefix("```")
        first_newline = candidate.find("\n")
        if first_newline != -1:
            candidate = candidate[first_newline + 1:]
        if candidate.rstrip().endswith("```"):
            candidate = candidate.rstrip()[:-3]
        candidate = candidate.strip()
    try:
        parsed = json.loads(candidate)
    except ValueError as exc:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(candidate[start:end + 1])
            except ValueError:
                return None, str(exc)
        else:
            return None, str(exc)
    if not isinstance(parsed, dict):
        return None, "answer is not a JSON object"
    if not isinstance(parsed.get("claims"), list):
        return None, "answer has no 'claims' list"
    if "na_rows" in parsed and not isinstance(parsed.get("na_rows"), list):
        return None, "answer 'na_rows' is not a list"
    return parsed, None


# ── prompt construction ─────────────────────────────────────────────────────

def _source_text(source: dict) -> str:
    text = source.get("prompt_text")
    if text is None:
        used = source.get("chars_used")
        raw = source.get("text") or ""
        text = raw[:int(used)] if isinstance(used, int) and used >= 0 else raw
    return str(text or "")


def _source_header(source: dict) -> dict:
    return {
        "document_id": source.get("document_id") or source.get("drive_file_id") or "",
        "doc_type": source.get("doc_type") or source.get("type") or "",
        "drive_name": source.get("drive_name") or source.get("name") or "",
        "truncated": bool(source.get("truncated")),
        "omitted": bool(source.get("omitted")),
        "chars_used": source.get("chars_used"),
    }


def _na_expected_rows(result: dict) -> list[dict]:
    rows = []
    spec = result.get("spec_rows")
    if not isinstance(spec, dict):
        return rows
    for language in ("en", "es"):
        for row in spec.get(language) or []:
            if not isinstance(row, dict):
                continue
            value = str(row.get("value") or "").strip()
            if value in ("N/A", "N/D", "N.A.", "NA", "n/a", "n/d") or value.upper() in ("N/A", "N/D"):
                rows.append({
                    "label": str(row.get("label") or "").strip(),
                    "language": language,
                    "value": value,
                })
    return rows


def build_prompt(slug: str, result: dict, inputs: dict) -> str:
    sources = inputs.get("sources") or []
    source_meta = [_source_header(source) for source in sources]
    parts = [SYSTEM_RULES.strip(), ""]
    parts.append(f"LISTING SLUG: {slug}")
    parts.append("")
    parts.append("LISTING AS PUBLISHED (JSON; compare every claim in it to the source documents):")
    listing_view = {
        "identity": result.get("identity"),
        "price_display": result.get("price_display"),
        "bundle": result.get("bundle"),
        "spec_rows": result.get("spec_rows"),
    }
    parts.append(json.dumps(listing_view, ensure_ascii=False, indent=2, default=str))
    parts.append("")
    parts.append("SPEC ROWS MARKED N/A / N/D TO JUDGE:")
    parts.append(json.dumps(_na_expected_rows(result), ensure_ascii=False, indent=2))
    parts.append("")
    parts.append("SOURCE DOCUMENTS (read-only originals the writer saw):")
    parts.append(json.dumps(source_meta, ensure_ascii=False, indent=2))
    for source in sources:
        meta = _source_header(source)
        parts.append("")
        parts.append(
            f"--- DOCUMENT document_id={meta['document_id']} "
            f"doc_type={meta['doc_type']} name={meta['drive_name']} "
            f"truncated={meta['truncated']} ---"
        )
        text = _source_text(source)
        if meta["omitted"]:
            parts.append("(omitted: character budget exhausted)")
        else:
            parts.append(text)
    parts.append("")
    parts.append(
        "Audit the listing above against these source documents. Return the strict JSON "
        "object described above and nothing else."
    )
    return "\n".join(parts)


# ── normalisation and quote checks ──────────────────────────────────────────

def _source_norms(inputs: dict) -> list[str]:
    norms = []
    for source in inputs.get("sources") or []:
        norm = source.get("normalized_text")
        if not norm:
            norm = rwc._norm_fold(source.get("text") or "")
        if norm:
            norms.append(norm)
    return norms


def _quote_checked(quote: str, norms: list[str]) -> bool | None:
    if not quote:
        return None
    needle = rwc._norm_fold(quote)
    if not needle:
        return None
    return any(needle in norm for norm in norms)


def _clean_claim(raw: dict, norms: list[str]) -> dict:
    verdict = str(raw.get("verdict") or "").strip().lower()
    invalid_verdict = verdict not in VERDICTS
    if invalid_verdict:
        verdict = "unsupported"
    severity = str(raw.get("severity") or "").strip().lower()
    if verdict == "supported":
        severity = severity if severity in SEVERITIES else None
    elif severity not in SEVERITIES:
        severity = "material"
    quote = str(raw.get("quote") or "").strip()
    entry = {
        "claim": str(raw.get("claim") or raw.get("text") or "").strip(),
        "field": str(raw.get("field") or "").strip(),
        "language": str(raw.get("language") or "").strip().lower(),
        "verdict": verdict,
        "severity": severity,
        "quote": quote,
        "document_id": str(raw.get("document_id") or raw.get("document") or "").strip(),
        "note": str(raw.get("note") or "").strip(),
        "quote_verified": _quote_checked(quote, norms),
    }
    if invalid_verdict:
        entry["note"] = (entry["note"] + " [auditor returned invalid verdict; treated as unsupported material]").strip()
    return entry


def _clean_na_row(raw: dict, norms: list[str]) -> dict:
    judgment = str(raw.get("judgment") or "").strip().lower()
    if judgment not in NA_JUDGMENTS:
        judgment = "unjudged"
    quote = str(raw.get("quote") or "").strip()
    return {
        "label": str(raw.get("label") or "").strip(),
        "language": str(raw.get("language") or "").strip().lower(),
        "value": str(raw.get("value") or "").strip(),
        "judgment": judgment,
        "quote": quote,
        "document_id": str(raw.get("document_id") or raw.get("document") or "").strip(),
        "note": str(raw.get("note") or "").strip(),
        "quote_verified": _quote_checked(quote, norms) if judgment == "missed_fact" else None,
    }


def _complete_na_rows(na_rows: list[dict], expected: list[dict]) -> list[dict]:
    seen = {
        (str(row.get("language") or "").lower(), str(row.get("label") or "").strip().casefold())
        for row in na_rows
    }
    completed = list(na_rows)
    for item in expected:
        key = (item["language"].lower(), item["label"].strip().casefold())
        if key in seen:
            continue
        seen.add(key)
        completed.append({
            "label": item["label"],
            "language": item["language"],
            "value": item["value"],
            "judgment": "unjudged",
            "quote": "",
            "document_id": "",
            "note": "auditor did not return a judgment for this N/A row",
            "quote_verified": None,
        })
    return completed


def _summarize(slug: str, status: str, errors: list[str], claims: list[dict],
               na_rows: list[dict], conflicts: list[dict]) -> dict:
    supported = sum(1 for c in claims if c["verdict"] == "supported")
    unsupported = {"material": 0, "minor": 0}
    contradicted = {"material": 0, "minor": 0}
    material_issues = []
    for claim in claims:
        if claim["verdict"] == "supported":
            continue
        bucket = unsupported if claim["verdict"] == "unsupported" else contradicted
        severity = claim["severity"] if claim["severity"] in SEVERITIES else "material"
        bucket[severity] += 1
        if severity == "material":
            material_issues.append({
                "type": "claim",
                "language": claim["language"],
                "field": claim["field"],
                "claim": claim["claim"],
                "verdict": claim["verdict"],
                "severity": severity,
                "quote": claim["quote"],
                "document_id": claim["document_id"],
                "note": claim["note"],
                "quote_verified": claim["quote_verified"],
            })
    na_counts = {"total": len(na_rows), "correct_na": 0, "missed_fact": 0, "unjudged": 0}
    for row in na_rows:
        judgment = row["judgment"]
        if judgment in ("correct_na", "missed_fact"):
            na_counts[judgment] += 1
        else:
            na_counts["unjudged"] += 1
        if judgment == "missed_fact":
            material_issues.append({
                "type": "missed_fact",
                "language": row["language"],
                "field": "spec_row",
                "label": row["label"],
                "value": row["value"],
                "claim": f"{row['label']} = {row['value']}",
                "judgment": judgment,
                "severity": "material",
                "quote": row["quote"],
                "document_id": row["document_id"],
                "note": row["note"],
                "quote_verified": row["quote_verified"],
            })
    return {
        "slug": slug,
        "status": status,
        "errors": errors,
        "claims_total": len(claims),
        "supported": supported,
        "unsupported": unsupported,
        "contradicted": contradicted,
        "na_rows": na_counts,
        "conflict_count": len(conflicts),
        "material_issues": material_issues,
    }


# ── one listing ─────────────────────────────────────────────────────────────

def audit_listing(slug: str, result: dict) -> dict:
    errors: list[str] = []
    calls: list[dict] = []
    base = {
        "slug": slug,
        "status": "error",
        "errors": errors,
        "claims": [],
        "na_rows": [],
        "conflicts": [],
        "notes": "",
        "model_calls": {"count": 0, "provider": None, "providers": [],
                        "durations": [], "calls": []},
        "sources": [],
    }
    try:
        inputs = load_inputs(slug)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"load_inputs failed: {type(exc).__name__}: {exc}")
        base["summary"] = _summarize(slug, "error", errors, [], [], [])
        return base

    sources = inputs.get("sources") or []
    base["sources"] = [_source_header(source) for source in sources]
    if not sources:
        errors.append("no readable source documents were loaded for this slug")

    prompt = build_prompt(slug, result, inputs)
    messages = [{"role": "user", "content": prompt}]
    parsed = None
    parse_error = None
    for attempt in (1, 2):
        try:
            answer, call = _chat(messages, purpose="audit" if attempt == 1 else "audit_reask")
        except AuditError as exc:
            errors.append(str(exc))
            break
        calls.append(call)
        parsed, parse_error = _parse_json_object(answer)
        if parsed is not None:
            break
        if attempt == 1:
            messages = [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": answer},
                {
                    "role": "user",
                    "content": (
                        f"Your previous answer was not valid JSON ({parse_error}). "
                        "Return ONLY the strict JSON object described above, with no "
                        "markdown and no text before or after it."
                    ),
                },
            ]
    providers = []
    for call in calls:
        if call["provider"] not in providers:
            providers.append(call["provider"])
    base["model_calls"] = {
        "count": len(calls),
        "provider": providers[0] if len(providers) == 1 else (", ".join(providers) if providers else None),
        "providers": providers,
        "durations": [call["duration_s"] for call in calls],
        "calls": calls,
    }
    if parsed is None:
        if parse_error:
            errors.append(f"invalid JSON after re-ask: {parse_error}")
        base["summary"] = _summarize(slug, "error", errors, [], [], [])
        return base

    norms = _source_norms(inputs)
    raw_claims = parsed.get("claims") or []
    claims = [_clean_claim(item, norms) for item in raw_claims if isinstance(item, dict)]
    if len(claims) != len(raw_claims):
        errors.append(f"{len(raw_claims) - len(claims)} non-object claim entries were dropped")
    raw_na = parsed.get("na_rows") or []
    na_rows = [_clean_na_row(item, norms) for item in raw_na if isinstance(item, dict)]
    na_rows = _complete_na_rows(na_rows, _na_expected_rows(result))
    raw_conflicts = parsed.get("conflicts")
    conflicts = [item for item in raw_conflicts if isinstance(item, dict)] if isinstance(raw_conflicts, list) else []
    notes = str(parsed.get("notes") or "").strip()

    base.update({
        "status": "ok" if claims or na_rows else "empty",
        "claims": claims,
        "na_rows": na_rows,
        "conflicts": conflicts,
        "notes": notes,
    })
    base["summary"] = _summarize(slug, base["status"], errors, claims, na_rows, conflicts)
    return base


def _safe_audit(slug: str, result: dict) -> dict:
    try:
        return audit_listing(slug, result)
    except Exception as exc:  # noqa: BLE001
        errors = [f"{type(exc).__name__}: {exc}"]
        return {
            "slug": slug,
            "status": "error",
            "errors": errors,
            "claims": [],
            "na_rows": [],
            "conflicts": [],
            "notes": "",
            "model_calls": {"count": 0, "provider": None, "providers": [],
                            "durations": [], "calls": []},
            "sources": [],
            "summary": _summarize(slug, "error", errors, [], [], []),
        }


# ── summaries ───────────────────────────────────────────────────────────────

def build_summary(audits: list[dict]) -> dict:
    listings = []
    totals = {
        "listings": len(audits),
        "ok": 0,
        "error": 0,
        "claims_total": 0,
        "supported": 0,
        "unsupported": {"material": 0, "minor": 0},
        "contradicted": {"material": 0, "minor": 0},
        "na_rows": {"total": 0, "correct_na": 0, "missed_fact": 0, "unjudged": 0},
        "material_issue_count": 0,
    }
    for audit in audits:
        summary = audit.get("summary") or _summarize(
            audit.get("slug"), audit.get("status", "error"),
            audit.get("errors") or [], audit.get("claims") or [],
            audit.get("na_rows") or [], audit.get("conflicts") or [])
        listings.append({
            "slug": summary.get("slug") or audit.get("slug"),
            "status": audit.get("status"),
            "errors": audit.get("errors") or [],
            "claims_total": summary.get("claims_total", 0),
            "supported": summary.get("supported", 0),
            "unsupported": summary.get("unsupported") or {"material": 0, "minor": 0},
            "contradicted": summary.get("contradicted") or {"material": 0, "minor": 0},
            "na_rows": summary.get("na_rows") or {},
            "conflict_count": summary.get("conflict_count", 0),
            "material_issues": summary.get("material_issues") or [],
            "model_calls": (audit.get("model_calls") or {}).get("count", 0),
        })
        if audit.get("status") == "ok":
            totals["ok"] += 1
        elif audit.get("status") == "error":
            totals["error"] += 1
        totals["claims_total"] += summary.get("claims_total", 0)
        totals["supported"] += summary.get("supported", 0)
        for verdict in ("unsupported", "contradicted"):
            for severity in ("material", "minor"):
                totals[verdict][severity] += (summary.get(verdict) or {}).get(severity, 0)
        for key in ("total", "correct_na", "missed_fact", "unjudged"):
            totals["na_rows"][key] += (summary.get("na_rows") or {}).get(key, 0)
        totals["material_issue_count"] += len(summary.get("material_issues") or [])
    return {"listings": listings, "totals": totals}


def _cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(summary: dict) -> str:
    lines = [
        "# Audit summary: READ → WRITE → CHECK outputs",
        "",
        "| Listing | Status | Claims | Supported | Unsupported M/m | Contradicted M/m | N/A correct/missed | Material issues |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in summary["listings"]:
        na = row.get("na_rows") or {}
        lines.append(
            f"| {_cell(row['slug'])} | {_cell(row['status'])} | {row['claims_total']} | "
            f"{row['supported']} | {row['unsupported']['material']}/{row['unsupported']['minor']} | "
            f"{row['contradicted']['material']}/{row['contradicted']['minor']} | "
            f"{na.get('correct_na', 0)}/{na.get('missed_fact', 0)} | "
            f"{len(row.get('material_issues') or [])} |"
        )
    totals = summary["totals"]
    lines.append("")
    lines.append(
        f"Totals: {totals['listings']} listings ({totals['ok']} ok, {totals['error']} error); "
        f"{totals['claims_total']} claims, {totals['supported']} supported, "
        f"unsupported {totals['unsupported']['material']} material / {totals['unsupported']['minor']} minor, "
        f"contradicted {totals['contradicted']['material']} material / {totals['contradicted']['minor']} minor; "
        f"N/A rows {totals['na_rows']['correct_na']} correct / {totals['na_rows']['missed_fact']} missed; "
        f"{totals['material_issue_count']} material issues."
    )
    for row in summary["listings"]:
        lines.append("")
        lines.append(f"## {row['slug']} ({row['status']})")
        errors = row.get("errors") or []
        if errors:
            lines.append("")
            lines.append("Errors:")
            for error in errors:
                lines.append(f"- {error}")
        issues = row.get("material_issues") or []
        if not issues:
            lines.append("")
            lines.append("No material unsupported/contradicted claims or missed N/A facts.")
            continue
        lines.append("")
        lines.append("Material issues:")
        for issue in issues:
            if issue["type"] == "missed_fact":
                kind = "MISSED_FACT"
                detail = f"`{issue.get('label')}` = {issue.get('value')} ({issue.get('language')})"
                verdict = "missed_fact"
            else:
                kind = issue["verdict"].upper()
                detail = f"[{issue.get('language')}/{issue.get('field')}] {issue.get('claim')}"
                verdict = issue["verdict"]
            quote = issue.get("quote") or "(no quote returned)"
            doc_id = issue.get("document_id") or "?"
            verified = issue.get("quote_verified")
            verify_note = "" if verified is None else (
                " — quote verified in sources" if verified else " — QUOTE NOT FOUND IN SOURCES"
            )
            note = issue.get("note")
            lines.append(
                f"- **{kind}** {detail} "
                f"({verdict}, material, doc {doc_id}{verify_note})"
                + (f" — {note}" if note else "")
            )
            lines.append(f"  - source quote: \"{quote}\"")
    lines.append("")
    return "\n".join(lines)


def print_table(summary: dict) -> None:
    header = (
        f"{'slug':<32} {'status':<7} {'claims':>6} {'supp':>5} "
        f"{'unsup M/m':>10} {'contra M/m':>10} {'NA ok/miss':>11} {'mat':>4}"
    )
    print(header)
    print("-" * len(header))
    for row in summary["listings"]:
        na = row.get("na_rows") or {}
        print(
            f"{row['slug'][:32]:<32} {str(row['status'])[:7]:<7} "
            f"{row['claims_total']:>6} {row['supported']:>5} "
            f"{str(row['unsupported']['material']) + '/' + str(row['unsupported']['minor']):>10} "
            f"{str(row['contradicted']['material']) + '/' + str(row['contradicted']['minor']):>10} "
            f"{str(na.get('correct_na', 0)) + '/' + str(na.get('missed_fact', 0)):>11} "
            f"{len(row.get('material_issues') or []):>4}"
        )
    t = summary["totals"]
    print(
        f"TOTAL {t['listings']} listings ({t['ok']} ok, {t['error']} error): "
        f"{t['claims_total']} claims, {t['supported']} supported, "
        f"unsupported {t['unsupported']['material']}/{t['unsupported']['minor']}, "
        f"contradicted {t['contradicted']['material']}/{t['contradicted']['minor']}, "
        f"N/A {t['na_rows']['correct_na']}/{t['na_rows']['missed_fact']}, "
        f"{t['material_issue_count']} material issues"
    )


# ── input loading and CLI ───────────────────────────────────────────────────

def _load_results(in_dir: Path) -> list[tuple[str, dict | None, str | None]]:
    items = []
    for path in sorted(in_dir.glob("*.json")):
        if path.name == "audit_summary.json" or path.name.startswith("audit_"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            items.append((path.stem, None, f"{type(exc).__name__}: {exc}"))
            continue
        if not isinstance(data, dict):
            items.append((path.stem, None, "result file is not a JSON object"))
            continue
        slug = str(data.get("slug") or path.stem).strip()
        items.append((slug, data, None))
    return items


def _error_audit(slug: str, error: str) -> dict:
    errors = [error]
    return {
        "slug": slug,
        "status": "error",
        "errors": errors,
        "claims": [],
        "na_rows": [],
        "conflicts": [],
        "notes": "",
        "model_calls": {"count": 0, "provider": None, "providers": [],
                        "durations": [], "calls": []},
        "sources": [],
        "summary": _summarize(slug, "error", errors, [], [], []),
    }


def run_batch(in_dir: Path, out_dir: Path, parallel: int) -> int:
    items = _load_results(in_dir)
    if not items:
        print(f"no result JSON files found in {in_dir}", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    audits: list[dict] = []
    results_by_slug: dict[str, dict | None] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        futures = {}
        for slug, data, error in items:
            results_by_slug[slug] = data
            if data is None:
                audits.append(_error_audit(slug, f"unreadable result file: {error}"))
                continue
            futures[pool.submit(_safe_audit, slug, data)] = slug
        for future in concurrent.futures.as_completed(futures):
            slug = futures[future]
            try:
                audit = future.result()
            except Exception as exc:  # noqa: BLE001
                audit = _error_audit(slug, f"{type(exc).__name__}: {exc}")
            audits.append(audit)
    order = [slug for slug, _, _ in items]
    audits.sort(key=lambda item: order.index(item.get("slug")) if item.get("slug") in order else len(order))
    for audit in audits:
        slug = audit.get("slug") or "unknown"
        (out_dir / f"audit_{slug}.json").write_text(
            json.dumps(audit, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    summary = build_summary(audits)
    (out_dir / "audit_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (out_dir / "audit_summary.md").write_text(
        render_markdown(summary), encoding="utf-8",
    )
    print_table(summary)
    print(f"wrote {out_dir / 'audit_summary.json'} and {out_dir / 'audit_summary.md'}")
    return 0


# ── self-test ───────────────────────────────────────────────────────────────

def run_self_test() -> int:
    """Tiny offline self-test with mocked load_inputs and llm_chain.chat."""
    global load_inputs
    import io
    import contextlib

    fake_inputs = {
        "slug": "demo",
        "sources": [
            {
                "document_id": "doc1",
                "drive_name": "brochure.pdf",
                "doc_type": "brochure",
                "text": "DEMO Residences offers 3 bedrooms, 120 m2, delivery 2027. Parking is not listed.",
                "prompt_text": "DEMO Residences offers 3 bedrooms, 120 m2, delivery 2027. Parking is not listed.",
                "chars_used": 87,
                "truncated": False,
                "omitted": False,
                "normalized_text": None,
            }
        ],
    }
    result_json = {
        "slug": "demo",
        "identity": {"slug": "demo", "name": "DEMO Residences"},
        "price_display": "From $200,000",
        "verified_facts": {},
        "bundle": {
            "seo_title": "DEMO Residences — 3 bedrooms",
            "meta_description": "3 bedrooms in DEMO Residences.",
            "intro_html": "<p>3 bedrooms, 120 m2, delivery 2027.</p>",
            "description_html": "<p>Starting at $250,000. Delivery 2028.</p>",
            "amenities_html": "<ul><li><strong>Parking:</strong> N/A</li></ul>",
            "es": {
                "seo_title": "DEMO Residences — 3 recamaras",
                "meta_description": "3 recamaras.",
                "intro_html": "<p>3 recamaras, 120 m2.</p>",
                "description_html": "<p>Entrega 2028.</p>",
                "amenities_html": "<ul><li><strong>Estacionamiento:</strong> N/D</li></ul>",
            },
        },
        "spec_rows": {
            "en": [{"label": "Parking", "value": "N/A"}],
            "es": [{"label": "Estacionamiento", "value": "N/D"}],
        },
        "audit": {},
    }
    model_claims = {
        "claims": [
            {
                "claim": "3 bedrooms, 120 m2, delivery 2027",
                "field": "intro_html",
                "language": "en",
                "verdict": "supported",
                "severity": "minor",
                "quote": "offers 3 bedrooms, 120 m2, delivery 2027",
                "document_id": "doc1",
                "note": "",
            },
            {
                "claim": "Starting at $250,000",
                "field": "description_html",
                "language": "en",
                "verdict": "contradicted",
                "severity": "material",
                "quote": "",
                "document_id": "",
                "note": "price conflicts with price_display and no source supports it",
            },
            {
                "claim": "Delivery 2028",
                "field": "description_html",
                "language": "en",
                "verdict": "contradicted",
                "severity": "material",
                "quote": "delivery 2027",
                "document_id": "doc1",
                "note": "",
            },
        ],
        "na_rows": [
            {
                "label": "Parking",
                "language": "en",
                "value": "N/A",
                "judgment": "missed_fact",
                "quote": "Parking is not listed.",
                "document_id": "doc1",
                "note": "self-test synthetic",
            },
            {
                "label": "Estacionamiento",
                "language": "es",
                "value": "N/D",
                "judgment": "correct_na",
                "quote": "",
                "document_id": "",
                "note": "",
            },
        ],
        "conflicts": [],
        "notes": "self-test",
    }

    calls = {"count": 0}

    def fake_chat(*, messages, payload=None, timeout=240.0, providers=None):
        calls["count"] += 1
        assert timeout == MODEL_TIMEOUT_S, timeout
        assert (payload or {}).get("max_tokens") == AUDIT_MAX_TOKENS
        if calls["count"] == 1:
            content = "not valid json at all"
        else:
            content = json.dumps(model_claims)
        response = {"choices": [{"message": {"content": content}}]}
        return response, SimpleNamespace(name="mock", model="mock-model")

    original_chat = llm_chain.chat
    original_load = load_inputs
    try:
        llm_chain.chat = fake_chat
        load_inputs = lambda slug: fake_inputs  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = Path(tmp) / "in"
            out_dir = Path(tmp) / "out"
            in_dir.mkdir()
            (in_dir / "demo.json").write_text(
                json.dumps(result_json, ensure_ascii=False), encoding="utf-8")
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = run_batch(in_dir, out_dir, parallel=1)
            assert code == 0, code
            assert calls["count"] == 2, calls["count"]
            audit_file = out_dir / "audit_demo.json"
            summary_json = out_dir / "audit_summary.json"
            summary_md = out_dir / "audit_summary.md"
            for path in (audit_file, summary_json, summary_md):
                assert path.exists(), path
            audit = json.loads(audit_file.read_text(encoding="utf-8"))
            assert audit["status"] == "ok", audit
            assert audit["model_calls"]["count"] == 2, audit["model_calls"]
            summary = audit["summary"]
            assert summary["claims_total"] == 3, summary
            assert summary["supported"] == 1, summary
            assert summary["contradicted"] == {"material": 2, "minor": 0}, summary
            assert summary["na_rows"] == {
                "total": 2, "correct_na": 1, "missed_fact": 1, "unjudged": 0,
            }, summary
            issue_types = sorted((i["type"], i.get("verdict") or i.get("judgment"))
                                 for i in summary["material_issues"])
            assert issue_types == [
                ("claim", "contradicted"),
                ("claim", "contradicted"),
                ("missed_fact", "missed_fact"),
            ], issue_types
            claims = {c["claim"]: c for c in audit["claims"]}
            assert claims["3 bedrooms, 120 m2, delivery 2027"]["quote_verified"] is True
            assert claims["Delivery 2028"]["quote_verified"] is True
            assert claims["Starting at $250,000"]["quote_verified"] is None
            agg = json.loads(summary_json.read_text(encoding="utf-8"))
            assert agg["totals"]["material_issue_count"] == 3, agg["totals"]
            md = summary_md.read_text(encoding="utf-8")
            assert "MISSED_FACT" in md and "CONTRADICTED" in md, md
    finally:
        llm_chain.chat = original_chat
        load_inputs = original_load
    print("self-test passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Independent factual-accuracy audit of READ -> WRITE -> CHECK result "
            "JSONs against their read-only source documents."
        ),
        epilog=(
            "Example: python scripts/audit_read_write_check.py "
            "--in /tmp/rwc --out /tmp/rwc-audit --parallel 3"
        ),
    )
    parser.add_argument("--in", dest="in_dir",
                        help="Input directory of result JSONs named <slug>.json")
    parser.add_argument("--out", dest="out_dir",
                        help="Output directory for audit_<slug>.json, audit_summary.json/.md")
    parser.add_argument("--parallel", type=int, default=3,
                        help="Parallel listings to audit (default: 3)")
    parser.add_argument("--self-test", action="store_true",
                        help="Run an offline self-test with mocked chat and exit")
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not args.in_dir:
        parser.error("--in DIR is required (or use --self-test)")
    if not args.out_dir:
        parser.error("--out DIR is required (or use --self-test)")
    in_dir = Path(args.in_dir)
    if not in_dir.is_dir():
        parser.error(f"--in is not a directory: {in_dir}")
    if int(args.parallel or 0) < 1:
        parser.error("--parallel must be at least 1")
    return run_batch(in_dir, Path(args.out_dir), max(1, int(args.parallel or 3)))


if __name__ == "__main__":
    raise SystemExit(main())
