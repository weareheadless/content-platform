# -*- coding: utf-8 -*-
"""Neutral inputs for the researched investment brief.

Everything here is a pure function of catalog, snapshot and research-register
data: it classifies the brief's source documents, builds the exact dict whose
hash is its cache key, and wraps the brief writer in the closure the cache
calls. It reads no CMS, writes nothing, and never generates by itself.

Both the analysis stage (`scripts/refresh_investment_analysis.py`) and the
legacy listing-completion script use these, so one set of documents can only
produce one fingerprint and one brief.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import catalog, developer, extract_info, investment_analysis_service, normalize


def developer_profile_sources(slug: str, documents: list[dict]) -> list[str]:
    """Return current local/remote developer-profile sources, newest first."""
    candidates = []
    for document in documents:
        if (catalog.effective_document_type(slug, document) != "developer_profile"
                or document.get("relevance") == "mismatch"):
            continue
        local_path = document.get("local_path")
        source = local_path or document.get("public_url")
        if not source or (local_path and not Path(local_path).exists()):
            continue
        timestamp = (document.get("modified_time") or document.get("extracted_at")
                     or document.get("created_at") or "")
        candidates.append((timestamp, str(source), source))
    return [source for _timestamp, _name, source in sorted(
        candidates, reverse=True,
    )]


def analysis_age_days(updated_at: str | None) -> int:
    """Whole days since the last successful brief, or a large number."""
    if not updated_at:
        return 9999
    try:
        stamp = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0, (datetime.now(timezone.utc) - stamp).days)
    except (TypeError, ValueError):
        return 9999


def analysis_change_is_urgent(previous: dict, current: dict) -> bool:
    """A gross change that should bypass the 30-day analysis cadence."""
    if not previous:
        return True
    if previous.get("delivery_class") != current.get("delivery_class"):
        return True
    if previous.get("listing_type") != current.get("listing_type"):
        return True
    old_price = previous.get("price_usd_min")
    new_price = current.get("price_usd_min")
    try:
        if old_price and new_price:
            return abs(float(new_price) - float(old_price)) / float(old_price) > 0.25
    except (TypeError, ValueError):
        pass
    return False


def structured_with_source_facts(slug: str, development_name: str | None,
                                 docs: list[dict], structured: dict) -> dict:
    """Recover identity/unit facts a pinned snapshot predates.

    Missing values are recovered from the same pinned source documents without
    replacing any newer structured field.
    """
    fact_text = [str(structured.get("description") or "")]
    for document in docs:
        if (catalog.effective_document_type(slug, document) not in catalog.DOC_TYPES
                or document.get("relevance") == "mismatch"):
            continue
        text_path = document.get("text_path")
        if text_path and Path(text_path).exists():
            try:
                fact_text.append(extract_info.public_document_text(
                    Path(text_path).read_text(encoding="utf-8", errors="ignore"),
                ))
            except OSError:
                pass
    source_facts = extract_info.extract_document_facts(
        "\n".join(fact_text), development_name or slug,
    )
    result = dict(structured)
    for field in (
        "developer_name", "total_units", "total_units_source",
        "developer_experience_years",
    ):
        if result.get(field) in (None, "", "unknown") and source_facts.get(field) is not None:
            result[field] = source_facts[field]
    if not result.get("completed_projects") and source_facts.get("completed_projects"):
        result["completed_projects"] = source_facts["completed_projects"]
    return result


@dataclass(frozen=True)
class AnalysisInputs:
    """Every reviewed fact the brief is written from, plus its cache key."""

    structured: dict
    psqm_rows: list[dict]
    amenities: list[str]
    parsed: dict
    pmin_usd: float | None
    pmax_usd: float | None
    price_display: str | None
    profile_sources: list[str]
    dev_profile_path: str | None
    listing_type: str
    listing_type_evidence: dict
    delivery_class: object
    analysis_input: dict
    fingerprint: str


def build_analysis_inputs(*, slug: str, dev: dict, docs: list[dict],
                          structured: dict, psqm_rows: list[dict],
                          amenities: list[str], city_research: dict,
                          market_comparison: dict,
                          listing_type_override: str | None = None) -> AnalysisInputs:
    """Build the brief's exact inputs and the fingerprint that caches them.

    ``city_research`` and ``market_comparison`` are supplied by the caller: they
    come from the shared research register and the catalog, not the payload.
    """
    parsed = normalize.parse_price_range(
        structured.get("price_range") or dev.get("price_range")
    )
    src_cur = (structured.get("currency") or parsed["currency"] or "MXN").upper()
    pmin_usd = pmax_usd = price_display = None
    if parsed["min"]:
        # Imported here because currency conversion reads the shared
        # exchange-rate cache file, which an analysis without a price never needs.
        from . import currency as cur
        pmin_usd = cur.convert(parsed["min"], src_cur, "USD")
        pmax_usd = cur.convert(parsed.get("max") or parsed["min"], src_cur, "USD")
        price_display = (f"${pmin_usd:,.0f} - ${pmax_usd:,.0f} USD"
                         if pmax_usd and pmax_usd != pmin_usd else f"${pmin_usd:,.0f} USD")

    # Developer credibility: pass the dev's own developer-profile doc (relevance
    # 'developer' = kept for credibility). Corporate decks flagged 'mismatch'
    # (e.g. an unrelated developer's portfolio) are excluded.
    profile_sources = developer_profile_sources(slug, docs)
    dev_profile_path = profile_sources[0] if profile_sources else None
    canonical_listing_type = (
        extract_info.normalize_listing_type(dev.get("status"))
        or extract_info.normalize_listing_type(listing_type_override)
    )
    listing_type = (
        canonical_listing_type
        if canonical_listing_type in {"Resale", "Presale", "Rental"}
        else structured.get("listing_type") or canonical_listing_type
        or dev.get("status") or "UNKNOWN"
    )
    listing_type_evidence = structured.get("listing_type_evidence") or []
    listing_type_evidence = listing_type_evidence[0] if listing_type_evidence else {}
    # The brief needs the delivery class (ready / presale / under construction),
    # not a raw date. A date that has passed does not mean the asset is late.
    delivery_class = dev.get("delivery_status") or dev.get("delivery")

    # Hash only the facts that can change the thesis. Delivery date, document
    # metadata, gallery and POIs are facts, not analysis inputs.
    analysis_input = {
        "name": dev.get("name"),
        "city": dev.get("location"),
        "zone": dev.get("zone"),
        "property_type": dev.get("property_type"),
        "listing_type": listing_type,
        "price_range": structured.get("price_range"),
        "currency": structured.get("currency"),
        "price_usd_min": pmin_usd if parsed["min"] else None,
        "price_usd_max": pmax_usd if parsed["min"] else None,
        "size_m2_min": structured.get("size_m2_min"),
        "size_m2_max": structured.get("size_m2_max"),
        "bedrooms_min": structured.get("bedrooms_min"),
        "bedrooms_max": structured.get("bedrooms_max"),
        "unit_types": structured.get("unit_types"),
        "amenities": amenities,
        "developer_name": structured.get("developer_name") or developer.explicit_developer_name(dev),
        "delivery_class": delivery_class,
        "operating_costs": structured.get("operating_costs") or [],
        "investment_metrics": structured.get("investment_metrics") or [],
        "market_comparison": {
            "price_pps": market_comparison.get("price_pps"),
            "benchmark_pps": market_comparison.get("benchmark_pps"),
            "benchmark_scope": market_comparison.get("benchmark_scope"),
            "delta_pct": market_comparison.get("delta_pct"),
            "category": market_comparison.get("category"),
            "captured_at": market_comparison.get("captured_at"),
        },
        "city_research_hash": investment_analysis_service.source_hash("city", city_research),
    }
    return AnalysisInputs(
        structured=structured,
        psqm_rows=psqm_rows,
        amenities=amenities,
        parsed=parsed,
        pmin_usd=pmin_usd,
        pmax_usd=pmax_usd,
        price_display=price_display,
        profile_sources=profile_sources,
        dev_profile_path=dev_profile_path,
        listing_type=listing_type,
        listing_type_evidence=listing_type_evidence,
        delivery_class=delivery_class,
        analysis_input=analysis_input,
        fingerprint=investment_analysis_service.source_hash(slug, analysis_input),
    )


def build_analysis_generator(inputs: AnalysisInputs, dev: dict,
                             market_comparison: dict,
                             write_brief: Callable[..., dict]) -> Callable[[], dict]:
    """Wrap the researched-brief writer in the cache's no-argument generator.

    ``write_brief`` is passed in (the stock writer is
    `reuse_components.investment_analysis`) so this module imports no script.
    """
    structured = inputs.structured
    has_price = bool(inputs.parsed["min"])

    def generate_investment_analysis() -> dict:
        result = write_brief(
            dev["name"], dev.get("location") or "Riviera Maya",
            dev.get("property_type") or "Condominium",
            inputs.price_display, inputs.pmin_usd if has_price else None,
            structured.get("unit_types") or "",
            inputs.amenities,
            structured.get("description") or "",
            structured.get("developer_name") or developer.explicit_developer_name(dev),
            inputs.delivery_class,
            location_features=[dev.get("zone") or dev.get("location") or ""],
            price_usd_max=inputs.pmax_usd if has_price else None,
            psqm_rows=inputs.psqm_rows,
            surface_m2=(structured.get("size_m2_min")
                        if structured.get("size_m2_min") == structured.get("size_m2_max")
                        else None),
            lot_area_m2=(structured.get("lot_area_m2_min")
                         if structured.get("lot_area_m2_min") == structured.get("lot_area_m2_max")
                         else None),
            bedrooms=(structured.get("bedrooms_min")
                      if structured.get("bedrooms_min") == structured.get("bedrooms_max")
                      else None),
            bathrooms=structured.get("bathrooms"),
            garage_spaces=structured.get("garage_spaces"),
            listing_type=inputs.listing_type,
            listing_type_source_quote=inputs.listing_type_evidence.get("source_quote"),
            listing_type_supporting_quote=inputs.listing_type_evidence.get("supporting_quote"),
            operating_costs=structured.get("operating_costs") or [],
            investment_metrics=structured.get("investment_metrics") or [],
            market_comparison=market_comparison,
            zone=dev.get("zone"),
            developer_profile_path=inputs.dev_profile_path,
            developer_profile_paths=inputs.profile_sources,
            total_units=structured.get("total_units"),
            total_units_source=structured.get("total_units_source"),
            completed_projects=structured.get("completed_projects") or [],
            developer_experience_years=structured.get("developer_experience_years"),
        )
        if isinstance(result, dict):
            result["analysis_input"] = inputs.analysis_input
        return result

    return generate_investment_analysis
