# -*- coding: utf-8 -*-
"""Refresh the researched investment brief that Casamigo's product pages read.

This is the analysis-only stage of the former full listing pipeline: it derives
the brief's exact-source fingerprint from the pinned publication payload (or the
current catalog when none is pinned), generates the researched brief only when
no successful cache row exists for that fingerprint, and persists it in
``investment_analysis_cache``. It reads no CMS, writes no CMS, and needs no
publication configuration.

Usage:
  python scripts/refresh_investment_analysis.py --dev zonna
  python scripts/refresh_investment_analysis.py --dev zonna --force-analysis
"""
import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv

from mcp_server import catalog, config, db, price_sqm, publication_snapshot  # noqa: E402
from mcp_server import investment_analysis_service  # noqa: E402
from mcp_server.investment_analysis_inputs import (  # noqa: E402
    analysis_age_days,
    analysis_change_is_urgent,
    build_analysis_generator,
    build_analysis_inputs,
    structured_with_source_facts,
)

config.ensure_dirs()
db.init_db()

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

# The reused brief writer lives in the sibling checkout; the durable MCP worker
# starts with /MCP as its cwd.
_REAI_ROOT = Path(os.getenv("REAI_ROOT") or "/REAIupdate")
if _REAI_ROOT.is_dir() and str(_REAI_ROOT) not in sys.path:
    sys.path.insert(0, str(_REAI_ROOT))

import reuse_components as rc  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("refresh_investment_analysis")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Refresh the researched investment brief (no CMS writes)")
    parser.add_argument("--dev", required=True, help="MCP dev slug (e.g. zonna)")
    parser.add_argument(
        "--force-analysis", action="store_true",
        help="Regenerate the research-backed brief even when an exact-source cache exists",
    )
    parser.add_argument(
        "--developer-name", default=None,
        help="Reviewed developer name from the site CMS, used only when the "
             "source documents do not name one",
    )
    parser.add_argument(
        "--listing-type", default=None, choices=("Presale", "Resale", "Rental"),
        help="Reviewed listing type from the site CMS, used only when the "
             "catalog has no canonical type",
    )
    args = parser.parse_args()

    snapshot = publication_snapshot.load_payload()

    dev = db.get_development(args.dev) or db.get_development_by_name(args.dev)
    if not dev:
        log.error(f"Development not found in MCP: {args.dev}")
        sys.exit(1)
    slug = dev["slug"]
    if snapshot:
        dev = {
            **dev,
            **{
                key: value for key, value in (snapshot.get("development") or {}).items()
                if value is not None
            },
        }
    if args.developer_name:
        # The site's own record can carry an identity the brochure OCR never
        # captured. It is still a reviewed claim, not a verified one, so it is
        # only supplied when the documents are silent.
        dev = {**dev, "developer": args.developer_name}

    docs = publication_snapshot.filter_documents(
        db.get_documents(slug), snapshot, "documents",
    )
    structured = publication_snapshot.structured(
        snapshot, catalog._build_structured(slug, docs),
    )
    structured = structured_with_source_facts(
        slug, dev.get("name"), docs, structured,
    )
    # Only the served lists' rows: a removed or superseded sheet must not feed
    # the brief's per-m² figures (plan §3).
    psqm_rows = publication_snapshot.price_sqm_rows(
        snapshot, price_sqm.current_rows(slug),
    )

    # Hallucination guard: verify amenities against the dev's own docs before
    # they reach the brief (stale extraction can carry portfolio-only amenities
    # like 'golf' from a corporate brochure).
    raw_amenities = structured.get("amenities") or []
    amenities = (
        raw_amenities if snapshot is not None
        else rc.verified_amenities(docs, raw_amenities)
    )

    city_research = rc._gib.load_city_research(dev.get("location") or "Riviera Maya")
    market_comparison = db.get_development_market_stats(slug) or {}
    inputs = build_analysis_inputs(
        slug=slug, dev=dev, docs=docs, structured=structured,
        psqm_rows=psqm_rows, amenities=amenities,
        city_research=city_research, market_comparison=market_comparison,
        listing_type_override=args.listing_type,
    )

    latest_analysis = db.get_latest_investment_analysis_cache(slug) or {}
    reuse_latest = False
    if latest_analysis.get("status") == "succeeded" and not args.force_analysis:
        previous_input = (latest_analysis.get("result") or {}).get("analysis_input") or {}
        if (analysis_age_days(latest_analysis.get("updated_at")) < 30
                and not analysis_change_is_urgent(previous_input, inputs.analysis_input)):
            reuse_latest = True
            log.info("analysis cadence: reusing the %s brief for %s",
                     latest_analysis.get("updated_at"), slug)
    if reuse_latest:
        result = latest_analysis.get("result") or {}
    else:
        result = investment_analysis_service.get_or_generate(
            dev_slug=slug, fingerprint=inputs.fingerprint,
            generate=build_analysis_generator(
                inputs, dev, market_comparison, rc.investment_analysis,
            ),
            force=args.force_analysis,
        )

    research_sources = result.get("research_sources") or []
    city_sources = ((result.get("city_research") or {}).get("sources") or [])
    log.info(
        "Researched investment analysis ready: source_hash=%s, "
        "listing_sources=%d, city_sources=%d, rating=%s",
        inputs.fingerprint, len(research_sources), len(city_sources),
        result.get("rating"),
    )


if __name__ == "__main__":
    main()
