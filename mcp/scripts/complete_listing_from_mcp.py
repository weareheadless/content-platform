# -*- coding: utf-8 -*-
"""
Complete an existing Property Listings item with the full set of fields the
live site's main table + PDF viewer + Financial Analysis tab render.

Reads the MCP catalog (already crawled + LLM-extracted) and fills the gaps the
basic create path left empty:

  * PRICE            -> creates a correct "Prices" item (USD/MXN/CAD/EUR) and
                        links the listing's `prices` reference
   * Source documents -> links `listing-documentation` to the freshest docs
                         item containing the MCP's supported source files
  * BEDROOMS         -> bedrooms-min / bedrooms-max from price/sqm rows, with
                        brochure-derived typed bedroom bounds as a fallback
  * AI RATING        -> analyst-rating (PlainText) + investment-tag (Option)
  * FINANCING PLANS  -> financing-plans switch = True + financing-plans-html
  * FINANCIAL ANALYSIS tab -> investment-thesis + investment-summary-html
  * LISTING UPDATE   -> publication date

Google Maps coords, units available, and sales velocity are NOT filled here —
the MCP has no such data (velocity needs per-unit inventory). When the source
brochure explicitly identifies interior construction area, the typed surface
range is now populated; balcony/storage areas are not treated as interior area.

Usage:
  python scripts/complete_listing_from_mcp.py --dev zonna --dry-run
  python scripts/complete_listing_from_mcp.py --dev zonna --no-publish
  python scripts/complete_listing_from_mcp.py --dev zonna --confirm-publish
"""
import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests
from dotenv import load_dotenv

from mcp_server import catalog, config, currency as cur, db, developer, normalize, price_sqm, publication_snapshot  # noqa: E402
from mcp_server import extract_info  # noqa: E402
from mcp_server import investment_analysis_service  # noqa: E402
from mcp_server import webflow_service  # noqa: E402
from mcp_server.html_utils import normalize_markdown_bold  # noqa: E402

config.ensure_dirs()
db.init_db()

load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

# Reused SEO, Webflow, and neighborhood components are maintained in this
# sibling checkout; the durable MCP worker starts with /MCP as its cwd.
_REAI_ROOT = Path(os.getenv("REAI_ROOT") or "/REAIupdate")
if _REAI_ROOT.is_dir() and str(_REAI_ROOT) not in sys.path:
    sys.path.insert(0, str(_REAI_ROOT))

from webflow import webflow_sync as ws  # noqa: E402
from mcp_server import brochure_html  # noqa: E402
from mcp_server import extractor as mcp_extractor  # noqa: E402
import reuse_components as rc  # noqa: E402
import create_listing_from_mcp as listing_builder  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("complete_listing_from_mcp")

API_BASE = ws.WEBFLOW_API_BASE_URL

INVESTMENT_TAG_OPTIONS = {
    "Value Opportunity": "c1f97752919bf8a09dddb6bf9a4bde99",
    "Prime Collection": "f853334e82cfd7485ab435e96309ac31",
    "Emerging Market": "cee11d900cb5c80c472bf1aa8a015669",
    "High Liquidity": "508c538f99946bf9201354eb40bf2dc0",
    "Market Price": "61501fb37959cf921de7ed8b74196fda",
}


def _headers(json_body: bool = True) -> dict:
    h = {"Authorization": f"Bearer {os.getenv('WEBFLOW_API_KEY')}",
         "api-version": "2.0.0", "accept": "application/json"}
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _with_retry(method, url, **kw):
    resp = method(url, **kw)
    if resp.status_code == 429:
        time.sleep(1.5)
        resp = method(url, **kw)
    return resp


def _require_success(response, action: str, statuses=(200, 201, 202, 204)) -> None:
    """Make a failed Webflow write fail the pipeline instead of being partial success."""
    if response.status_code not in statuses:
        raise RuntimeError(f"{action} failed {response.status_code}: {response.text[:400]}")


def publish_collection_items(collection_id: str, item_ids: list[str]) -> None:
    """Publish supporting CMS items that a published listing references."""
    ids = [item_id for item_id in item_ids if item_id]
    if not ids:
        return
    response = _with_retry(
        requests.post,
        f"{API_BASE}/collections/{collection_id}/items/publish",
        headers=_headers(), json={"itemIds": ids}, timeout=30,
    )
    _require_success(response, "supporting collection publish")


def _documentation_name_matches(item_name: str | None,
                                development_name: str | None) -> bool:
    """Match documentation items the same way the document sync does."""
    expected = f"{development_name or ''} - Documentation"
    return (webflow_service._normalized_field_name(item_name)
            == webflow_service._normalized_field_name(expected))


def _llm(prompt: str, max_tokens: int = 1024, json_mode: bool = False) -> str | None:
    try:
        content, _finish = mcp_extractor.chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=config.TEXT_MODEL_ACTUAL,
            max_tokens=max_tokens,
            response_format={"type": "json_object"} if json_mode else None,
            timeout=180,
            api_key=config.TEXT_API_KEY,
            base_url=config.TEXT_BASE_URL,
            extra_body={"thinking": {"type": "disabled"}} if config.TEXT_DISABLE_THINKING else None,
        )
        return content
    except Exception as e:
        log.warning(f"LLM call failed: {e}")
        return None


def _wrap(content: str | None, label: str) -> str:
    content = (content or "").strip()
    if not content or content.lower() in ("n/a", "none", "null"):
        return f"<p>Information for {label} is currently being updated.</p>"
    return normalize_markdown_bold(content)


def _format_price(v: float, sym: str) -> str:
    return f"{sym}{v:,.0f}"


def build_prices_item_payload(dev: dict, structured: dict) -> dict | None:
    """Build the Prices-collection payload (all currencies) or None."""
    price_range = structured.get("price_range") or dev.get("price_range")
    if not price_range:
        return None
    parsed = normalize.parse_price_range(price_range)
    if not parsed["min"]:
        return None
    src_cur = (structured.get("currency") or parsed["currency"] or "MXN").upper()
    pmin = parsed["min"]
    pmax = parsed.get("max") or pmin

    payload = {"name": f"{dev['name']} - Price Data"}
    symbols = {"USD": "$", "MXN": "$", "CAD": "$", "EUR": "€"}
    for to_cur in ("USD", "MXN", "CAD", "EUR"):
        lo = cur.convert(pmin, src_cur, to_cur)
        hi = cur.convert(pmax, src_cur, to_cur)
        if lo is None or hi is None:
            continue
        key = to_cur.lower()
        payload[f"q-price-{key}-min"] = round(lo)
        payload[f"q-price-{key}-max"] = round(hi)
        payload[f"price-{key}-min"] = _format_price(lo, symbols.get(to_cur, ""))
        payload[f"price-{key}-max"] = _format_price(hi, symbols.get(to_cur, ""))
        if lo == hi:
            payload[f"price-{key}-range-display"] = f"From {_format_price(lo, symbols.get(to_cur, ''))} {to_cur}"
        else:
            payload[f"price-{key}-range-display"] = (
                f"{_format_price(lo, symbols.get(to_cur, ''))} - "
                f"{_format_price(hi, symbols.get(to_cur, ''))} {to_cur}")
    return payload


def _developer_profile_sources(slug: str, documents: list[dict]) -> list[str]:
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


def prices_item_write_body(payload: dict) -> dict:
    """Keep the referenced Prices item live even when the listing is staged."""
    return {"isArchived": False, "isDraft": False, "fieldData": payload}


def investment_thesis_html(dev: dict, structured: dict, price_display: str | None) -> str:
    prompt = f"""Write a concise investment-thesis HTML section for {dev['name']}, a
{dev.get('property_type') or 'development'} in {dev.get('location') or 'the Riviera Maya'}.

FACTS (only these, no invented numbers):
- Price range: {price_display or 'not disclosed'}
- Unit types: {structured.get('unit_types') or 'n/a'}
- Amenities: {', '.join(structured.get('amenities') or []) or 'n/a'}
    - Developer: {developer.explicit_developer_name(dev) or 'not verified'}
- Delivery: {dev.get('delivery') or 'n/a'}

Context: {structured.get('description') or ''}

Output 2-3 short <p> paragraphs (no <h3>, no bullet lists). Quantify only
with numbers from the FACTS. Do not repeat the introduction. Plain HTML."""
    return _wrap(_llm(prompt, 1024), "Investment Thesis")


def financing_plans_html(dev: dict, structured: dict) -> str:
    plan = structured.get("financing_plan")
    if not plan:
        return ""
    prompt = f"""Output ONLY a clean HTML block (a <p> summary + a small <ul> of
payment plans) for the developer financing of {dev['name']}. Keep every detail,
use no invented numbers, no prose outside the HTML, no markdown, no <h3>. Begin
directly with the <div>.

Financing text:
{plan}"""
    return _wrap(_llm(prompt, 512), "Financing Plans")


def pick_investment_tag(dev: dict, structured: dict, price_display: str | None) -> str:
    prompt = f"""Classify this Riviera Maya development into exactly ONE of these
investment tags: {', '.join(INVESTMENT_TAG_OPTIONS)}.

Dev: {dev['name']} | {dev.get('property_type')} in {dev.get('location')}
Price: {price_display or 'n/a'} | Delivery: {dev.get('delivery') or 'n/a'}
Description: {structured.get('description') or ''}

Reply with the tag name only."""
    raw = _llm(prompt, 64)
    if raw:
        for name in INVESTMENT_TAG_OPTIONS:
            if name.lower() in raw.lower():
                return name
    return "Market Price"


def pick_analyst_rating(dev: dict, structured: dict, price_display: str | None) -> str:
    prompt = f"""Rate the investment profile of this Riviera Maya development on a
short single-phrase scale, e.g. "Speculative Growth", "Steady Appreciation",
"Value Entry", "Premium Holding", "Core Hold".

Dev: {dev['name']} | {dev.get('property_type')} in {dev.get('location')}
Price: {price_display or 'n/a'} | Delivery: {dev.get('delivery') or 'n/a'}
Description: {structured.get('description') or ''}

Reply with the phrase only (3-4 words)."""
    raw = _llm(prompt, 64)
    return (raw or "Value Entry").strip()[:40]


def _analysis_age_days(updated_at: str | None) -> int:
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


def _analysis_change_is_urgent(previous: dict, current: dict) -> bool:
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Complete an existing Property Listings item")
    parser.add_argument("--dev", required=True, help="MCP dev slug (e.g. zonna)")
    parser.add_argument("--dry-run", action="store_true", help="Report only, no writes")
    parser.add_argument(
        "--analysis-only", action="store_true",
        help="Generate and cache the researched investment brief without Webflow writes",
    )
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
    parser.add_argument(
        "--refresh-neighborhood", action="store_true",
        help="Regenerate only the neighborhood/POI section on the existing listing",
    )
    parser.add_argument(
        "--refresh-brochure", action="store_true",
        help="Reformat existing Overview, amenities, and neighborhood rich text",
    )
    publish_group = parser.add_mutually_exclusive_group()
    publish_group.add_argument("--confirm-publish", action="store_true",
                               help="Confirm readiness and publish the updated listing")
    publish_group.add_argument("--no-publish", action="store_true",
                               help="Keep the listing staged; supporting reference data stays live")
    args = parser.parse_args()
    if args.analysis_only and (args.dry_run or args.confirm_publish or args.no_publish):
        parser.error("--analysis-only cannot be combined with Webflow write-mode flags")
    if args.analysis_only and args.refresh_neighborhood:
        parser.error("--analysis-only cannot be combined with --refresh-neighborhood")
    if args.analysis_only and args.refresh_brochure:
        parser.error("--analysis-only cannot be combined with --refresh-brochure")
    if args.refresh_neighborhood and args.refresh_brochure:
        parser.error("--refresh-neighborhood cannot be combined with --refresh-brochure")
    snapshot = publication_snapshot.load_payload()

    site_id = os.getenv("WEBFLOW_SITE_ID")
    lcid = os.getenv("WEBFLOW_PROPERTY_COLLECTION_ID") or config.WEBFLOW_PROPERTY_COLLECTION_ID
    pcid = os.getenv("WEBFLOW_PRICES_COLLECTION_ID")
    dcid = os.getenv("WEBFLOW_DOCS_COLLECTION_ID")
    if not args.analysis_only and not all([site_id, lcid, pcid, dcid, os.getenv("WEBFLOW_API_KEY")]):
        log.error("Missing WEBFLOW_* env vars")
        sys.exit(1)
    if not (args.dry_run or args.analysis_only) and not (args.confirm_publish or args.no_publish):
        log.error("Pass --no-publish for a staged write or --confirm-publish to publish")
        sys.exit(1)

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
    dev_slug = f"{slug}-{slugify(dev.get('location') or 'riviera-maya')}"

    if args.confirm_publish:
        try:
            webflow_service.publish_preflight(slug, confirmation=args.confirm_publish)
        except ValueError as exc:
            log.error(f"Publication blocked: {exc}")
            sys.exit(1)

    # ── Find the listing item ────────────────────────────────────────────
    if args.analysis_only:
        listing = None
        listing_id = None
        cur_fd = {}
    else:
        listing_items = fetch_all_items(lcid)
        listing, match_error = webflow_service._property_item_match(
            dev, listing_items, db.get_webflow_link(slug, webflow_service.PROPERTY_COLLECTION),
        )
        if match_error:
            log.error(f"Cannot complete listing: {match_error}")
            sys.exit(1)
        if not listing:
            log.error(f"No listing found for slug {dev_slug}. Run create_listing_from_mcp.py first.")
            sys.exit(1)
        if listing.get("isArchived") or (listing.get("isDraft") and not args.no_publish):
            log.error("Refusing to update an archived or draft listing without --no-publish")
            sys.exit(1)
        listing_id = listing["id"]

        if not args.dry_run:
            try:
                webflow_service.link_existing(
                    slug, webflow_service.PROPERTY_COLLECTION, lcid, listing_id,
                    match_method="explicit_update", actor="complete_listing_from_mcp",
                )
            except ValueError as exc:
                log.error(f"Could not persist the Webflow link; refusing update: {exc}")
                sys.exit(1)
        cur_fd = listing.get("fieldData") or {}

    if args.refresh_brochure:
        formatters = {
            "introduction": lambda value: brochure_html.format_overview_html(value),
            "vision-and-land": lambda value: brochure_html.format_amenities_html(
                value, title="Vision & Land", kicker="Vision",
            ),
            "wellness-and-recreation-html": lambda value: brochure_html.format_amenities_html(
                value, title="Wellness & Recreation",
            ),
            "services-and-comfort-html": lambda value: brochure_html.format_amenities_html(
                value, title="Services & Comfort",
            ),
            "amenities": lambda value: brochure_html.format_amenities_html(
                value, title="Social & Entertainment",
            ),
            "neighborhood-html": lambda value: brochure_html.format_neighborhood_html(value),
        }
        changes = {}
        for field, formatter in formatters.items():
            current = cur_fd.get(field)
            if not isinstance(current, str) or not current.strip():
                continue
            formatted = formatter(current)
            if formatted and formatted != current:
                changes[field] = formatted
        if args.dry_run:
            log.info("DRY RUN - would reformat: %s", ", ".join(sorted(changes)) or "nothing")
            return
        if changes:
            pr = _with_retry(
                requests.patch,
                f"{API_BASE}/collections/{lcid}/items/{listing_id}",
                headers=_headers(),
                json={"fieldData": changes},
                timeout=30,
            )
            _require_success(pr, "brochure format patch")
            log.info("Reformatted listing fields: %s", ", ".join(sorted(changes)))
        else:
            log.info("Brochure sections are already formatted")
        if args.confirm_publish:
            pub = _with_retry(
                requests.post, f"{API_BASE}/collections/{lcid}/items/publish",
                headers=_headers(), json={"itemIds": [listing_id]}, timeout=30,
            )
            _require_success(pub, "listing publish")
            log.info(f"Published {dev['name']} ({dev_slug})")
        return

    if args.refresh_neighborhood:
        if not dev.get("gmaps_lat") or not dev.get("gmaps_lng"):
            log.error("Neighborhood refresh requires verified Google Maps coordinates")
            sys.exit(1)
        neighborhood = rc.neighborhood_html(
            dev["name"], (dev["gmaps_lat"], dev["gmaps_lng"]),
            dev.get("location") or "Riviera Maya",
            dev.get("property_type") or "Condominium",
            api_cache={},
        )
        if not neighborhood or len(neighborhood) <= 100:
            log.error("Neighborhood generation returned no usable content")
            sys.exit(1)
        if args.dry_run:
            log.info("DRY RUN - would refresh neighborhood-html (%d chars)", len(neighborhood))
            return
        if cur_fd.get("neighborhood-html") == neighborhood:
            log.info("Neighborhood section is unchanged")
        else:
            pr = _with_retry(
                requests.patch,
                f"{API_BASE}/collections/{lcid}/items/{listing_id}",
                headers=_headers(),
                json={"fieldData": {"neighborhood-html": neighborhood}},
                timeout=30,
            )
            _require_success(pr, "neighborhood patch")
            log.info("Patched neighborhood-html")
        if args.confirm_publish:
            pub = _with_retry(
                requests.post, f"{API_BASE}/collections/{lcid}/items/publish",
                headers=_headers(), json={"itemIds": [listing_id]}, timeout=30,
            )
            _require_success(pub, "listing publish")
            log.info(f"Published {dev['name']} ({dev_slug})")
        return

    docs = publication_snapshot.filter_documents(
        db.get_documents(slug), snapshot, "documents",
    )
    structured = publication_snapshot.structured(
        snapshot, catalog._build_structured(slug, docs),
    )
    # Older pinned snapshots do not contain the explicit identity/unit facts.
    # Recover missing values from the same pinned source documents without
    # replacing any newer structured fields.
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
        "\n".join(fact_text), dev.get("name") or slug,
    )
    structured = dict(structured)
    for field in (
        "developer_name", "total_units", "total_units_source",
        "developer_experience_years",
    ):
        if structured.get(field) in (None, "", "unknown") and source_facts.get(field) is not None:
            structured[field] = source_facts[field]
    if not structured.get("completed_projects") and source_facts.get("completed_projects"):
        structured["completed_projects"] = source_facts["completed_projects"]
    psqm_rows = publication_snapshot.price_sqm_rows(
        snapshot, db.get_price_sqm_for_dev(slug),
    )

    # Hallucination guard: verify amenities against the dev's own docs before
    # they reach the brief / HOA / narratives (stale extraction can carry
    # portfolio-only amenities like 'golf' from a corporate brochure).
    raw_amenities = structured.get("amenities") or []
    amenities = (
        raw_amenities if snapshot is not None
        else rc.verified_amenities(docs, raw_amenities)
    )

    # Regenerate rich amenity sections from the verified list. Existing
    # Webflow HTML can retain stale portfolio-only claims even when the
    # search field has been corrected.
    amenity_structured = dict(structured)
    amenity_structured["amenities"] = amenities
    amenity_html = (
        {} if args.analysis_only
        else listing_builder.generate_html_sections(dev, amenity_structured)
    )

    parsed = normalize.parse_price_range(
        structured.get("price_range") or dev.get("price_range")
    )
    src_cur = (structured.get("currency") or parsed["currency"] or "MXN").upper()
    if parsed["min"]:
        pmin_usd = cur.convert(parsed["min"], src_cur, "USD")
        pmax_usd = cur.convert(parsed.get("max") or parsed["min"], src_cur, "USD")
        price_display = (f"${pmin_usd:,.0f} - ${pmax_usd:,.0f} USD"
                         if pmax_usd and pmax_usd != pmin_usd else f"${pmin_usd:,.0f} USD")
    else:
        price_display = None

    # ── Build all target fields ──────────────────────────────────────────
    target = {}

    # The creator intentionally skips a full create when a listing already
    # exists. Reapply its deterministic core fields and references here so a
    # full pipeline repairs older/partial listings instead of only enriching
    # their analysis content.
    if not args.analysis_only:
        psqm_slug = (listing_builder.ensure_price_sqm_field(
            lcid, allow_create=not args.dry_run,
        ) if psqm_rows else None)
        target.update(listing_builder.build_core_listing_fields(
            dev, structured, psqm_rows, psqm_slug=psqm_slug,
            clear_missing=True,
            source_documents=(
                publication_snapshot.document_entries(snapshot, "price_list")
                + publication_snapshot.document_entries(snapshot, "brochure")
                if snapshot is not None else None
            ),
        ))
        target.update(listing_builder.resolve_reference_fields(
            dev, psqm_rows, listing_builder.webflow_reference_session(),
            structured=structured,
        ))
        target.update(developer.clear_legacy_marketer_developer(dev, cur_fd))

    # Unit surface range prefers per-unit price/sqm rows and falls back to an
    # explicitly documented interior area from the brochure.
    size_range = listing_builder.listing_size_range(structured, psqm_rows)
    if size_range["min"] is not None:
        target["size-m2-min-2"] = size_range["min"]
        target["size-m2-max-2"] = size_range["max"]

    # A listing-level fact (especially a reviewed owner override) must not be
    # widened by unrelated per-typology price rows.
    bedroom_range = listing_builder.listing_bedroom_range(structured, psqm_rows)
    if bedroom_range["min"] is not None:
        target["bedrooms-min"] = bedroom_range["min"]
        target["bedrooms-max"] = bedroom_range["max"]

    # FINANCIAL ANALYSIS tab — ORIGINAL investment-brief script (verbatim)
    # Developer credibility: pass the dev's own developer-profile doc (relevance
    # 'developer' = kept for credibility). Corporate decks flagged 'mismatch'
    # (e.g. an unrelated developer's portfolio) are excluded.
    profile_sources = _developer_profile_sources(slug, docs)
    dev_profile_path = profile_sources[0] if profile_sources else None
    canonical_listing_type = (
        extract_info.normalize_listing_type(dev.get("status"))
        or extract_info.normalize_listing_type(args.listing_type)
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
    city_research = rc._gib.load_city_research(dev.get("location") or "Riviera Maya")
    market_comparison = db.get_development_market_stats(slug) or {}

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
    analysis_fingerprint = investment_analysis_service.source_hash(slug, analysis_input)

    def generate_investment_analysis():
        result = rc.investment_analysis(
            dev["name"], dev.get("location") or "Riviera Maya",
            dev.get("property_type") or "Condominium",
            price_display, pmin_usd if parsed["min"] else None,
            structured.get("unit_types") or "",
            amenities,
            structured.get("description") or "",
            structured.get("developer_name") or developer.explicit_developer_name(dev),
            delivery_class,
            location_features=[dev.get("zone") or dev.get("location") or ""],
            price_usd_max=pmax_usd if parsed["min"] else None,
            psqm_rows=psqm_rows,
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
            listing_type=listing_type,
            listing_type_source_quote=listing_type_evidence.get("source_quote"),
            listing_type_supporting_quote=listing_type_evidence.get("supporting_quote"),
            operating_costs=structured.get("operating_costs") or [],
            investment_metrics=structured.get("investment_metrics") or [],
            market_comparison=market_comparison,
            zone=dev.get("zone"),
            developer_profile_path=dev_profile_path,
            developer_profile_paths=profile_sources,
            total_units=structured.get("total_units"),
            total_units_source=structured.get("total_units_source"),
            completed_projects=structured.get("completed_projects") or [],
            developer_experience_years=structured.get("developer_experience_years"),
        )
        if isinstance(result, dict):
            result["analysis_input"] = analysis_input
        return result

    latest_analysis = db.get_latest_investment_analysis_cache(slug) or {}
    reuse_latest = False
    if latest_analysis.get("status") == "succeeded" and not args.force_analysis:
        previous_input = (latest_analysis.get("result") or {}).get("analysis_input") or {}
        if (_analysis_age_days(latest_analysis.get("updated_at")) < 30
                and not _analysis_change_is_urgent(previous_input, analysis_input)):
            reuse_latest = True
            log.info("analysis cadence: reusing the %s brief for %s",
                     latest_analysis.get("updated_at"), slug)
    if reuse_latest:
        ia = latest_analysis.get("result") or {}
    else:
        ia = investment_analysis_service.get_or_generate(
            dev_slug=slug, fingerprint=analysis_fingerprint,
            generate=generate_investment_analysis,
            force=args.force_analysis,
        )
    if args.analysis_only:
        result = ia
        research_sources = result.get("research_sources") or []
        city_sources = ((result.get("city_research") or {}).get("sources") or [])
        log.info(
            "Researched investment analysis ready: source_hash=%s, "
            "listing_sources=%d, city_sources=%d, rating=%s",
            analysis_fingerprint, len(research_sources), len(city_sources),
            result.get("rating"),
        )
        return
    verified_developer = ia.get("verified_developer_name")
    if verified_developer:
        target["developer"] = verified_developer
    if ia.get("investment_thesis_html"):
        target["investment-thesis"] = ia["investment_thesis_html"]
    if ia.get("investment_summary_html"):
        target["investment-summary-html"] = ia["investment_summary_html"]

    # Do not imply a financial rating when the source only provides asset facts.
    if ia.get("source_only"):
        target["analyst-rating"] = "Source facts only"
        target["investment-tag"] = None
    elif ia.get("rating"):
        target["analyst-rating"] = ia["rating"]
    else:
        rating = pick_analyst_rating(dev, structured, price_display)
        target["analyst-rating"] = rating

    # INVESTMENT TAG (Option field)
    if not ia.get("source_only"):
        tag_name = pick_investment_tag(dev, structured, price_display)
        tag_id = INVESTMENT_TAG_OPTIONS.get(tag_name)
        if tag_id:
            target["investment-tag"] = tag_id

    # FINANCING PLANS
    if structured.get("financing_plan"):
        target["financing-plans"] = True
        target["financing-plans-html"] = financing_plans_html(dev, structured)

    # Closing-cost display: use a real extracted typology or the listing's
    # explicitly documented built area/bedroom count. Never substitute the old
    # generic 80 m² / 2-bedroom placeholder.
    try:
        units = rc.build_typology_units(psqm_rows)
        if units:
            cc = rc.closing_costs_html(units, 1.0, dev.get("location") or "Playa del Carmen")
            if cc:
                target["closing-costs-html"] = cc
        elif parsed["min"] and structured.get("size_m2_min") is not None:
            surface = float(structured["size_m2_min"])
            beds = structured.get("bedrooms_min")
            model = f"{int(beds)}-Bedroom Villa ({surface:g} m²)" if beds is not None \
                and str(dev.get("property_type") or "").casefold() == "villa" \
                else f"{int(beds)}-Bedroom ({surface:g} m²)" if beds is not None \
                else f"{surface:g} m² unit"
            cc = rc.closing_costs_html(
                [{"pricing_options": [{"price": pmin_usd}],
                  "currency": "USD", "total_m2": surface, "bedrooms": beds,
                  "model": model,
                  "_representative_typology": True,
                  "_pricing_source": "price_range"}],
                1.0, dev.get("location") or "Playa del Carmen")
            if cc:
                target["closing-costs-html"] = cc
    except Exception as e:
        log.warning(f"closing costs failed: {e}")

    # Operating costs are source-first. Without a documented figure, state the
    # gap instead of publishing a guessed monthly HOA range.
    operating_costs = structured.get("operating_costs") or []
    target["hoa-estimation-html-2"] = rc.documented_operating_costs_html(operating_costs)

    # The legacy rental calculator embeds unsupported $250/night, 65% occupancy,
    # 25% management, carrying-cost and five-year growth assumptions. Until
    # those inputs are source-backed and independently represented, do not
    # publish a return calculator; explicitly clear any stale generated one.
    target["investment-calculator-html"] = None

    # Neighborhood / POI (original geospatial agent).
    if dev.get("gmaps_lat") and dev.get("gmaps_lng"):
        try:
            nh = rc.neighborhood_html(
                dev["name"], (dev["gmaps_lat"], dev["gmaps_lng"]),
                dev.get("location") or "Riviera Maya",
                dev.get("property_type") or "Condominium", api_cache={})
            if nh and len(nh) > 100:
                target["neighborhood-html"] = nh
        except Exception as e:
            log.warning(f"neighborhood failed: {e}")

    # Related properties (Qdrant-free: same city via MCP/live catalog).
    try:
        live = [it for it in fetch_all_items(lcid)
                if not it.get("isArchived") and not it.get("isDraft")]
        rel = rc.related_property_ids(slug, dev.get("location"),
                                      dev.get("property_type"), [], live)
        if rel:
            target["related-properties"] = rel
    except Exception as e:
        log.warning(f"related properties failed: {e}")

    # LISTING UPDATE
    if dev.get("zone"):
        target["region"] = dev["zone"]
    for source_key, webflow_key in (
        ("wellness_and_recreation_html", "wellness-and-recreation-html"),
        ("services_and_comfort_html", "services-and-comfort-html"),
        ("social_and_entertainment_html", "amenities"),
    ):
        if amenity_html.get(source_key):
            target[webflow_key] = amenity_html[source_key]
    target["pubilcation-date"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00.000Z")

    if args.dry_run:
        log.info("=== DRY RUN — would update listing fields ===")
        for k, v in target.items():
            if v not in (None, "", [], {}):
                log.info(f"  {k}: {str(v)[:90]}")
        # prices + docs handled separately
        return

    # ── Patch the listing ────────────────────────────────────────────────
    changed = {k: v for k, v in target.items() if cur_fd.get(k) != v}
    if changed:
        pr = _with_retry(requests.patch, f"{API_BASE}/collections/{lcid}/items/{listing_id}",
                         headers=_headers(), json={"fieldData": changed}, timeout=30)
        _require_success(pr, "listing patch")
        log.info(f"Patched listing fields: {list(changed)}")

    # ── Prices item + reference ──────────────────────────────────────────
    price_payload = build_prices_item_payload(dev, structured)
    price_item_id = None
    if price_payload:
        # Reuse the listing's existing reference first. Falling back to the
        # canonical name/slug prevents repeated runs from creating Prices
        # items when Webflow has suffixed a slug on an older duplicate.
        price_items = [it for it in fetch_all_items(pcid)
                       if not it.get("isArchived")]
        linked_price_id = cur_fd.get("prices")
        existing_price = next((it for it in price_items
                               if it.get("id") == linked_price_id), None)
        expected_name = f"{dev['name']} - Price Data"
        expected_slug = f"{slugify(dev['name'])}---price-data"
        if existing_price is None:
            exact_slug = next((it for it in price_items
                               if (it.get("fieldData", {}).get("slug")
                                   == expected_slug)), None)
            existing_price = exact_slug or next(
                (it for it in price_items
                 if it.get("fieldData", {}).get("name") == expected_name), None)
        duplicates = [it for it in price_items
                      if it.get("fieldData", {}).get("name") == expected_name]
        if len(duplicates) > 1:
            log.warning(f"{expected_name}: {len(duplicates)} active Prices items; "
                        f"reusing {existing_price.get('id') if existing_price else 'none'}")
        # Prices is a supporting collection. It must be live even when the
        # listing itself remains a staged draft, otherwise published listings
        # resolve an unpublished reference and show no price.
        body = prices_item_write_body(price_payload)
        if existing_price:
            pr = _with_retry(requests.patch,
                             f"{API_BASE}/collections/{pcid}/items/{existing_price['id']}",
                             headers=_headers(), json=body, timeout=30)
            _require_success(pr, "Prices update")
            price_item_id = existing_price["id"]
            log.info(f"Updated Prices item {price_item_id}")
        else:
            pr = _with_retry(requests.post, f"{API_BASE}/collections/{pcid}/items/bulk",
                             headers=_headers(), json=body, timeout=30)
            _require_success(pr, "Prices create")
            price_item_id = (pr.json().get("items") or [{}])[0].get("id")
            if not price_item_id:
                raise RuntimeError("Prices create succeeded without returning an item id")
            log.info(f"Created Prices item {price_item_id}")
        if price_item_id and cur_fd.get("prices") != price_item_id:
            pr = _with_retry(requests.patch, f"{API_BASE}/collections/{lcid}/items/{listing_id}",
                             headers=_headers(),
                             json={"fieldData": {"prices": price_item_id}}, timeout=30)
            _require_success(pr, "Prices reference link")
            log.info(f"Linked `prices` -> {price_item_id}")
        publish_collection_items(pcid, [price_item_id])
        log.info(f"Published Prices item {price_item_id} for live reference resolution")

    # ── Documentation reference (all supported source files) ─────────────
    documentation_fields = (
        "brochure-url", "price-list-url", "financing-plan-url",
        "developer-profile-url", "technical-specs-url", "finishes-list-url",
        "master-plan-url", "availability-map-url",
    )
    best_doc = None
    for it in fetch_all_items(dcid):
        fd = it.get("fieldData", {})
        if not _documentation_name_matches(fd.get("name"), dev.get("name")) \
                or it.get("isArchived"):
            continue
        if any(isinstance(fd.get(field), dict) and fd[field].get("fileId")
               for field in documentation_fields):
            if best_doc is None or (it.get("lastPublished") or "") > (best_doc.get("lastPublished") or ""):
                best_doc = it
    if best_doc:
        doc_id = best_doc["id"]
        if cur_fd.get("listing-documentation") != doc_id:
            pr = _with_retry(requests.patch, f"{API_BASE}/collections/{lcid}/items/{listing_id}",
                             headers=_headers(),
                             json={"fieldData": {"listing-documentation": doc_id}}, timeout=30)
            _require_success(pr, "documentation reference link")
            log.info(f"Linked `listing-documentation` -> {doc_id} (source documents attached)")
        if args.confirm_publish:
            publish_collection_items(dcid, [doc_id])
            log.info(f"Published Documentation item {doc_id} for live reference resolution")
    else:
        log.warning("No Documentation item with a source file found - run "
                     "scripts/sync_webflow_price_docs.py --dev " + slug)

    # ── Publish the listing ──────────────────────────────────────────────
    if args.confirm_publish:
        pub = _with_retry(requests.post, f"{API_BASE}/collections/{lcid}/items/publish",
                          headers=_headers(), json={"itemIds": [listing_id]}, timeout=30)
        _require_success(pub, "listing publish")
        log.info(f"Published {dev['name']} ({dev_slug})")


def _bed_cols(r: dict) -> list[int]:
    out = []
    for col in ("studio", "price_1_bed", "price_2_bed", "price_3_bed",
                "price_4_bed", "penthouse", "villa"):
        if r.get(col):
            m = re.match(r"price_(\d)_bed", col)
            out.append(int(m.group(1)) if m else 0)
    return out


def _psqm_label(col: str) -> str:
    return {"studio": "Studio", "price_1_bed": "1 Bed", "price_2_bed": "2 Beds",
            "price_3_bed": "3 Beds", "price_4_bed": "4 Beds",
            "penthouse": "Penthouse", "villa": "Villa",
            "general": "General"}.get(col, col)


def slugify(s: str | None) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "riviera-maya"


def fetch_all_items(cid: str) -> list[dict]:
    items, offset = [], 0
    while True:
        r = _with_retry(requests.get, f"{API_BASE}/collections/{cid}/items",
                        headers=_headers(False), params={"limit": 100, "offset": offset},
                        timeout=30)
        r.raise_for_status()
        data = r.json()
        batch = data.get("items") or []
        items += batch
        offset += len(batch)
        if not batch or offset >= ((data.get("pagination") or {}).get("total") or 0):
            break
    return items


if __name__ == "__main__":
    main()
