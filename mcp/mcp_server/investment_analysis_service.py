# -*- coding: utf-8 -*-
"""Durable cache and quality gate for the researched listing investment brief."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from . import db

WRITER_VERSION = "generate-investment-brief-v2"


class InvestmentAnalysisError(RuntimeError):
    """The research-backed investment brief could not be generated safely."""


def source_hash(dev_slug: str, context: dict) -> str:
    """Fingerprint the exact inputs passed to the research-and-writing stage."""
    material = {"writer_version": WRITER_VERSION, **context}
    encoded = json.dumps(
        material, ensure_ascii=False, sort_keys=True, default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def validate_generated_analysis(result: dict | None) -> dict:
    """Reject the source-only fallback and empty/incompletely researched briefs."""
    if not isinstance(result, dict):
        raise InvestmentAnalysisError("the investment-brief generator returned no result")
    if result.get("source_only"):
        raise InvestmentAnalysisError(
            "the researched investment brief failed; refusing the source-only fallback"
        )
    thesis = str(result.get("investment_thesis_html") or "").strip()
    summary = str(result.get("investment_summary_html") or "").strip()
    if not thesis or not summary:
        raise InvestmentAnalysisError(
            "the investment-brief generator returned an empty thesis or summary"
        )
    research_sources = result.get("research_sources") or []
    city_research = result.get("city_research") or {}
    city_sources = city_research.get("sources") or []
    if not research_sources and not city_sources:
        raise InvestmentAnalysisError(
            "the investment brief has no grounded listing or city research sources"
        )
    rating = str(result.get("rating") or "").strip().casefold()
    allowed = ("attractive", "fair", "weak", "insufficient evidence")
    if not any(rating.startswith(value) for value in allowed):
        raise InvestmentAnalysisError(
            "the investment brief rating must be one of Attractive, Fair, Weak, "
            f"Insufficient evidence; got {result.get('rating')!r}"
        )
    analysis_input = result.get("analysis_input") or {}
    if analysis_input and not analysis_input.get("price_usd_min"):
        if not rating.startswith("insufficient"):
            raise InvestmentAnalysisError(
                "a brief without a source price must be rated Insufficient evidence; "
                f"got {result.get('rating')!r}"
            )
    return {
        "research_sources": len(research_sources),
        "city_research_sources": len(city_sources),
        "rating": result.get("rating"),
    }


def get_or_generate(*, dev_slug: str, fingerprint: str,
                    generate: Callable[[], dict], force: bool = False) -> dict:
    """Reuse an exact-source successful brief or generate and persist a new one.

    Failed results are recorded for diagnosis, but are retried on the next
    invocation. A failed or source-only result is never returned as publishable.
    """
    if not force:
        cached = db.get_investment_analysis_cache(dev_slug, fingerprint)
        if cached and cached.get("status") == "succeeded":
            result = cached.get("result")
            validate_generated_analysis(result)
            return result

    result = None
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            candidate = generate()
            validate_generated_analysis(candidate)
            result = candidate
            break
        except Exception as exc:
            last_exc = exc
            # One automatic retry for a rejected brief. The writer is
            # non-deterministic; a single retry recovers the common rating and
            # section failures without letting a bad brief through.
            if attempt == 0:
                continue
    if result is None:
        exc = last_exc or InvestmentAnalysisError("the brief generator returned no result")
        message = str(exc) or exc.__class__.__name__
        db.save_investment_analysis_cache(
            dev_slug, fingerprint, status="failed", error=message,
        )
        if isinstance(exc, InvestmentAnalysisError):
            raise exc
        raise InvestmentAnalysisError(
            f"investment brief generation failed ({exc.__class__.__name__}): {message}"
        ) from exc

    db.save_investment_analysis_cache(
        dev_slug, fingerprint, status="succeeded", result=result,
    )
    return result


def cached_result(dev_slug: str, fingerprint: str) -> dict | None:
    row = db.get_investment_analysis_cache(dev_slug, fingerprint)
    if not row or row.get("status") != "succeeded":
        return None
    result = row.get("result")
    validate_generated_analysis(result)
    return result


def latest_status(dev_slug: str) -> dict | None:
    """Return status-only metadata for Operations job progress."""
    row = db.get_latest_investment_analysis_cache(dev_slug)
    if not row:
        return None
    result = row.get("result") or {}
    return {
        "status": row.get("status"),
        "source_hash": row.get("source_hash"),
        "error": row.get("error"),
        "research_sources": len(result.get("research_sources") or []),
        "city_research_sources": len(
            ((result.get("city_research") or {}).get("sources") or [])
        ),
        "rating": result.get("rating"),
    }
