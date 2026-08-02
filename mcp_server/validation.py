# -*- coding: utf-8 -*-
"""
MCP Catalog — development validation (post-crawl quality gate).

A "valid" development must be complete enough to be useful to an LLM:
  - location (where it is)
  - price range OR a description (so the LLM can talk about it)
  - amenities (what it offers)

This is a post-crawl check: after crawling + extraction, we validate each
development and flag incomplete ones so they can be enriched or reviewed.

The validation reads the merged structured view (catalog._build_structured)
plus the developments row. It does NOT re-extract — it just checks what's
already there.
"""
import logging

from . import db

log = logging.getLogger(__name__)


def validate_development(dev: dict, structured: dict | None = None) -> dict:
    """Validate a development against the completeness criteria.

    Args:
        dev: The developments row (dict).
        structured: The merged structured extraction (from
            catalog._build_structured), or None to compute it.

    Returns:
        {
          "slug": str,
          "valid": bool,
          "checks": {
            "location": bool,
            "price_or_description": bool,
            "amenities": bool,
          },
          "missing": [str],   # which checks failed
          "has_docs": bool,   # whether any documents exist
        }
    """
    slug = dev.get("slug")

    # Location: from the developments row.
    location = bool((dev.get("location") or "").strip())

    # Price range OR description: from structured extraction.
    price_range = (structured or {}).get("price_range")
    description = (structured or {}).get("description")
    price_or_description = bool(price_range or description)

    # Amenities: from structured extraction.
    amenities = (structured or {}).get("amenities") or []
    has_amenities = bool(amenities)

    checks = {
        "location": location,
        "price_or_description": price_or_description,
        "amenities": has_amenities,
    }
    missing = [k for k, v in checks.items() if not v]

    # Has docs: any documents in the catalog.
    docs = db.get_documents(slug)
    has_docs = bool(docs)

    return {
        "slug": slug,
        "valid": not missing,
        "checks": checks,
        "missing": missing,
        "has_docs": has_docs,
    }


def validate_all() -> list[dict]:
    """Validate all developments in the catalog.

    Returns a list of validation results (see validate_development).
    """
    from . import catalog

    results = []
    for dev in db.list_developments(limit=100000):
        docs = db.get_documents(dev["slug"])
        structured = catalog._build_structured(dev["slug"], docs)
        results.append(validate_development(dev, structured))
    return results


def summarize(results: list[dict]) -> dict:
    """Summarize validation results for reporting."""
    total = len(results)
    valid = sum(1 for r in results if r["valid"])
    with_docs = sum(1 for r in results if r["has_docs"])
    missing_location = sum(1 for r in results if "location" in r["missing"])
    missing_price = sum(1 for r in results if "price_or_description" in r["missing"])
    missing_amenities = sum(1 for r in results if "amenities" in r["missing"])
    return {
        "total": total,
        "valid": valid,
        "invalid": total - valid,
        "with_docs": with_docs,
        "missing_location": missing_location,
        "missing_price_or_description": missing_price,
        "missing_amenities": missing_amenities,
    }
