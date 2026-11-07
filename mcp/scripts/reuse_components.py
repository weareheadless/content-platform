# -*- coding: utf-8 -*-
"""
Reuse the PROVEN heavy-pipeline components inside the lean MCP pipeline —
without re-implementing them.

These five components come straight from /REAIupdate (the original pipeline)
and are wired to MCP-derived data:

  1. Investment thesis + buyer summary     intelligence/generate_investment_brief.py
  2. Closing cost simulator                seo/seo_listings_sync.create_closing_costs_html
  3. 5-Year outlook investment calculator  (extracted from ListingGenerator)
  4. Neighborhood / POI                    pipeline/geospatial_agent.discover_and_write_neighborhood_section
  5. Related properties                    (Qdrant-free: same city+type via MCP catalog)

Most reused components use the MCP provider configuration: Entrim's DeepSeek
text route for writing and Entrim's Qwen route for vision. The investment brief
uses Gemini only for its bounded Google Search pass; its final writing also
uses the MCP text route.
"""
import json
import html
import logging
import os
import re
import sys
import time
from pathlib import Path

log = logging.getLogger("reuse_components")

REAI_ROOT = os.getenv("REAI_ROOT", "/REAIupdate")
if str(REAI_ROOT) not in sys.path:
    sys.path.insert(0, str(REAI_ROOT))

# ── Route reused text writers through the MCP provider configuration. ──────
from dotenv import load_dotenv  # noqa: E402
load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

import os as _os
from mcp_server import config as mcp_config  # noqa: E402
from mcp_server import brochure_html  # noqa: E402
from mcp_server import developer as developer_identity  # noqa: E402
from mcp_server import extractor as mcp_extractor  # noqa: E402


def _mcp_text_completion(prompt: str, max_tokens: int = 1024,
                         model: str = "", json_mode: bool = False,
                         **_kwargs) -> str | None:
    """Use Entrim's configured DeepSeek text route for reused writers."""
    if not mcp_config.TEXT_API_KEY:
        log.warning("MCP text API key is not configured")
        return None
    content, _finish = mcp_extractor.chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=mcp_config.TEXT_MODEL_ACTUAL,
        max_tokens=max_tokens,
        response_format={"type": "json_object"} if json_mode else None,
        timeout=180,
        api_key=mcp_config.TEXT_API_KEY,
        base_url=mcp_config.TEXT_BASE_URL,
        extra_body=(
            {"thinking": {"type": "disabled"}}
            if mcp_config.TEXT_DISABLE_THINKING else None
        ),
    )
    return content.strip() if content else None

import intelligence.generate_investment_brief as _gib  # noqa: E402
_gib.GEMINI_SEARCH_MODEL = mcp_config.GEMINI_SEARCH_MODEL

if not hasattr(_gib, "_mcp_original_call_deepseek_text"):
    _gib._mcp_original_call_deepseek_text = _gib.call_deepseek_text


def _mcp_brief_text_completion(prompt: str, max_tokens: int = 5000,
                               json_mode: bool = False) -> str:
    """Avoid empty JSON-mode replies for the long HTML-rich investment memo.

    The Entrim model route returns `{}` with `response_format=json_object` for
    the full investment memo prompt, despite completing successfully. The
    generator already validates and repairs its JSON envelope locally, so use
    unconstrained generation for those long brief/repair prompts only.
    """
    is_brief_prompt = any(marker in prompt for marker in (
        "TEMPLATE FOR ANALYSIS_HTML", "The previous valid JSON draft omitted",
        "Re-encode the following investment-brief response",
    ))
    return _gib._mcp_original_call_deepseek_text(
        prompt, max_tokens=max_tokens,
        json_mode=bool(json_mode and not is_brief_prompt),
    )


_gib.call_deepseek_text = _mcp_brief_text_completion


def _compact_city_research(city: str, data_dir=None) -> dict:
    """Keep the writer prompt grounded without injecting dozens of long URLs.

    The complete city research register is retained in `sources_full` for the
    analysis artifact. The brief writer receives a short evidence register with
    publisher/date/claim metadata; grounded listing-level Search sources remain
    in its separate, stricter evidence block.
    """
    original = _gib._mcp_original_load_city_research
    result = original(city, data_dir=data_dir)
    if not isinstance(result, dict):
        return {}
    sources = result.get("sources") or []
    if len(sources) <= 8:
        return result
    compact = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        compact.append({
            key: source.get(key)
            for key in ("title", "publisher", "published_at", "source_quality", "relevance_note")
            if source.get(key) not in (None, "")
        })
        if len(compact) >= 8:
            break
    return {**result, "sources_full": sources, "sources": compact}


if not hasattr(_gib, "_mcp_original_load_city_research"):
    _gib._mcp_original_load_city_research = _gib.load_city_research
_gib.load_city_research = _compact_city_research

import pipeline.geospatial_agent as _ga  # noqa: E402
_ga.call_llm_with_retry = _mcp_text_completion

# ── Import the proven components ────────────────────────────────────────
from seo import seo_listings_sync  # noqa: E402
from pipeline.geospatial_agent import discover_and_write_neighborhood_section  # noqa: E402


# ── 3. 5-Year Outlook calculator (extracted from ListingGenerator) ──────
def _calculate_closing_costs_for_price(price_usd: float) -> float:
    """Same as ListingGenerator._calculate_closing_costs_for_price."""
    if price_usd <= 0:
        return 0.0
    return price_usd * 0.03 + price_usd * 0.015 + 1200.00 + 800.00


def _calculate_annual_carrying_costs(price_usd: float, avg_monthly_hoa_usd: float) -> float:
    """Same as ListingGenerator._calculate_annual_carrying_costs."""
    if price_usd <= 0:
        return 0.0
    return price_usd * 0.0025 + avg_monthly_hoa_usd * 12 + 600.00


def create_investment_calculator_html(
    typologies: list[dict], hoa_data: dict | None, *,
    allow_market_estimate: bool = False,
) -> str:
    """5-Year Outlook Investment Calculator — extracted from ListingGenerator.

    Args:
        typologies: [{"name": str, "starting_price_usd": float}, ...]
        hoa_data: optional {"estimated_hoa_low_usd": int, "estimated_hoa_high_usd": int}

    Returns HTML (same visual/JS as the original heavy pipeline). The legacy
    version has generic nightly-rate, occupancy, management-fee, tax and
    carrying-cost defaults, so it is suppressed unless an explicit caller opts
    into a market-estimate scenario.
    """
    if not allow_market_estimate:
        return ""
    avg_monthly_hoa = 0
    if hoa_data and isinstance(hoa_data, dict):
        low = hoa_data.get("estimated_hoa_low_usd", 0)
        high = hoa_data.get("estimated_hoa_high_usd", 0)
        if low > 0 and high > 0:
            avg_monthly_hoa = (low + high) / 2

    calculated = []
    for typ in typologies:
        price = typ.get("starting_price_usd")
        if not price or price <= 0:
            continue
        closing = _calculate_closing_costs_for_price(price)
        carrying = _calculate_annual_carrying_costs(price, avg_monthly_hoa)
        calculated.append({"name": typ["name"],
                           "acquisition_cost": round(price + closing),
                           "carrying_cost": round(carrying)})
    if not calculated:
        return ""

    wrapper = "margin-top:2.5em; padding:25px; border-radius:8px; border:1px solid #e2e8f0; background-color:#ffffff;"
    h3 = "font-size:1.6em; font-weight:600; margin-top:0; margin-bottom:1em; color:#1a202c;"
    row = "display:flex; flex-wrap:wrap; gap:16px; align-items:flex-end;"
    label = "display:block; font-weight:600; color:#4a5568; margin-bottom:8px;"
    inp = "width:100%; padding:10px; border:1px solid #cbd5e0; border-radius:4px; font-size:1em; box-sizing:border-box;"
    wide = "flex:1; min-width:240px;"
    narrow = "flex:0 1 120px;"
    grid = "margin-top:1.5em; display:grid; grid-template-columns:repeat(auto-fit, minmax(180px,1fr)); gap:15px; text-align:center;"
    box = "padding:15px; background-color:#f8f9fa; border-radius:6px; border-left:5px solid #cbd5e0;"

    def _opt(i, t):
        return (f'<option value="{i}" data-acquisition-cost="{t["acquisition_cost"]}" '
                f'data-carrying-cost="{t["carrying_cost"]}">{t["name"]}</option>')

    options = "".join(_opt(i, t) for i, t in enumerate(calculated))
    first = calculated[0]

    return f"""
<div style="{wrapper}" id="investment-calculator-container">
<h3 style="{h3}">5-Year Outlook Investment Calculator</h3>
<div style="{row}">
  <div style="{wide}">
    <label style="{label}">Typology</label>
    <select id="calc-typology" style="{inp}">{options}</select>
  </div>
  <div style="{narrow}">
    <label style="{label}">Nightly Rate ($)</label>
    <input id="calc-rate" type="number" value="250" min="0" style="{inp}">
  </div>
  <div style="{narrow}">
    <label style="{label}">Occupancy %</label>
    <input id="calc-occ" type="number" value="65" min="0" max="100" style="{inp}">
  </div>
  <div style="{narrow}">
    <label style="{label}">Mgmt Fee %</label>
    <input id="calc-mgmt" type="number" value="25" min="0" max="100" style="{inp}">
  </div>
</div>
<div style="{grid}" id="calc-results">
  <div style="{box}"><div style="font-size:0.9em;color:#718096;">Acquisition Cost</div>
    <div style="font-size:1.3em;font-weight:700;" id="calc-acq">${first['acquisition_cost']:,}</div></div>
  <div style="{box}"><div style="font-size:0.9em;color:#718096;">Annual Carrying</div>
    <div style="font-size:1.3em;font-weight:700;" id="calc-carry">${first['carrying_cost']:,}</div></div>
  <div style="{box}"><div style="font-size:0.9em;color:#718096;">Gross Annual Income</div>
    <div style="font-size:1.3em;font-weight:700;" id="calc-gross">—</div></div>
  <div style="{box}"><div style="font-size:0.9em;color:#718096;">Net Operating Income</div>
    <div style="font-size:1.3em;font-weight:700;" id="calc-noi">—</div></div>
  <div style="{box}"><div style="font-size:0.9em;color:#718096;">Cap Rate</div>
    <div style="font-size:1.3em;font-weight:700;" id="calc-cap">—</div></div>
  <div style="{box}"><div style="font-size:0.9em;color:#718096;">5-Year Projection</div>
    <div style="font-size:1.3em;font-weight:700;" id="calc-proj">—</div></div>
</div>
<p style="font-size:0.9em;color:#718096;font-style:italic;margin-top:1em;">
Estimates for planning only; final figures depend on the developer and market.</p>
</div>
<script>
(function(){{
  const sel=document.getElementById('calc-typology');
  function fmt(n){{ return '$'+Math.round(n).toLocaleString(); }}
  function upd(){{
    const opt=sel.options[sel.selectedIndex];
    const acq=+opt.dataset.acquisitionCost, carry=+opt.dataset.carryingCost;
    const rate=+document.getElementById('calc-rate').value||0;
    const occ=(+document.getElementById('calc-occ').value||0)/100;
    const mgmt=(+document.getElementById('calc-mgmt').value||0)/100;
    document.getElementById('calc-acq').textContent=fmt(acq);
    document.getElementById('calc-carry').textContent=fmt(carry);
    const gross=rate*365*occ;
    const noi=gross*(1-mgmt);
    const cap=acq>0?(noi-carry)/acq*100:0;
    document.getElementById('calc-gross').textContent=fmt(gross);
    document.getElementById('calc-noi').textContent=fmt(noi);
    document.getElementById('calc-cap').textContent=cap.toFixed(1)+'%';
    document.getElementById('calc-proj').textContent=fmt(noi*5);
  }}
  ['calc-rate','calc-occ','calc-mgmt'].forEach(id=>document.getElementById(id).addEventListener('input',upd));
  sel.addEventListener('change',upd); upd();
}})();
</script>
"""


# ── 2. Closing costs (module-level function reuse) ──────────────────────
# ── Shared: MCP price/sqm → representative typology units ───────────────
# MCP stores price-per-m2 per bedroom type. The heavy-pipeline valuation
# components expect per-unit prices + sizes, so we synthesize one pricing
# reference per type. These are not availability records and must never be
# counted or described as available units.
_TYPICAL_M2 = {"studio": 40, "price_1_bed": 65, "price_2_bed": 90,
               "price_3_bed": 120, "price_4_bed": 150, "penthouse": 180,
               "villa": 200, "general": 80}
_BEDS = {"studio": 0, "price_1_bed": 1, "price_2_bed": 2, "price_3_bed": 3,
         "price_4_bed": 4, "penthouse": 3, "villa": 3, "general": 2}
_PSQM_ORDER = ("general", "villa", "penthouse", "price_4_bed",
               "price_3_bed", "price_2_bed", "price_1_bed", "studio")

_PSQM_LABELS = {"studio": "Studio", "price_1_bed": "1 Bed", "price_2_bed": "2 Beds",
                "price_3_bed": "3 Beds", "price_4_bed": "4 Beds",
                "penthouse": "Penthouse", "villa": "Villa", "general": "General"}


def _psqm_label(col: str) -> str:
    return _PSQM_LABELS.get(col, col)


def _pps_to_unit(r: dict, col: str) -> dict | None:
    """Convert one price/sqm column value into a representative unit (USD)."""
    from mcp_server import currency as _cur
    curcode = (r.get("currency") or "MXN").upper()
    pps_usd = _cur.convert(r[col], curcode, "USD")
    if not pps_usd:
        return None
    size = _TYPICAL_M2[col]
    return {"pricing_options": [{"price": pps_usd * size}],
            "currency": "USD", "total_m2": size,
            "bedrooms": _BEDS[col], "model": _psqm_label(col),
            "_representative_typology": True,
            "_pricing_source": "price_per_sqm"}


def build_typology_units(psqm_rows: list[dict]) -> list[dict]:
    """All representative units across every price/sqm column with a value."""
    from mcp_server import price_sqm

    units = []
    merged = price_sqm.merge_rows(psqm_rows)
    for r in ([merged] if merged else []):
        for col in _PSQM_ORDER:
            if r.get(col):
                u = _pps_to_unit(r, col)
                if u:
                    units.append(u)
    return units


def verified_amenities(docs: list[dict], amenities: list[str]) -> list[str]:
    """Pipeline-side hallucination guard: keep only amenities supported by the
    development's OWN document text (not portfolio/other-property mentions).

    Only development-specific docs count as evidence (brochure, price_list,
    availability_map, financing_plan). Developer-portfolio profiles describe
    OTHER projects (e.g. "views of the golf course" in a Zibatá blurb) and are
    excluded — otherwise their mentions leak in as the dev's amenities.

    Mirrors the MCP extractor's verify_amenities, applied here at render time so
    stale/un-verified extraction data never poisons the website narratives
    (brief, HOA, intro).
    """
    from mcp_server import extract_info as _ei
    from pathlib import Path as _P
    _DEV_DOC_TYPES = {"brochure", "price_list", "availability_map", "financing_plan"}
    text = ""
    for d in docs or []:
        if d.get("doc_type") not in _DEV_DOC_TYPES:
            continue
        tp = d.get("text_path")
        if tp:
            p = _P(tp)
            if p.exists():
                text += "\n" + _ei.public_document_text(
                    p.read_text(errors="ignore"),
                )
    if not text:
        return amenities or []
    return _ei.verify_amenities(amenities or [], text)


def build_typology_prices(psqm_rows: list[dict]) -> list[float]:
    """Full unit prices (USD) per typology, for closing costs / calculator."""
    return [u["pricing_options"][0]["price"] for u in build_typology_units(psqm_rows)]


# ── 2. Closing costs (module-level function reuse) ──────────────────────
def closing_costs_html(units: list[dict], exchange_rate: float, city: str) -> str:
    """Call the original create_closing_costs_html with MCP-derived units.

    Units are full representative typologies (bedrooms + sizes + USD prices).
    """
    if not units:
        return ""
    # Original expects MXN prices with an exchange rate; pass USD with rate 1.
    return seo_listings_sync.create_closing_costs_html(units, exchange_rate, city)


# ── HOA fee estimation (original prompt + formatter) ────────────────────
def documented_operating_costs_html(costs: list[dict] | None) -> str:
    """Render source-quoted costs; never turn missing values into estimates."""
    costs = [item for item in (costs or []) if isinstance(item, dict)]
    if not costs:
        return (
            '<div><h3>Operating Costs</h3><p>No HOA or operating-cost amount was found '
            'in the shareable source documents. No numeric estimate is published; '
            'confirm current costs with the property administration.</p></div>'
        )
    rows = []
    for item in costs:
        cost_type = str(item.get("type") or "Operating cost").replace("_", " ").title()
        amount = item.get("amount")
        currency = str(item.get("currency") or "")
        period = str(item.get("period") or "period not stated").replace("_", " ")
        approximate = " (approximate, per source)" if item.get("approximate") else ""
        source = item.get("source_document")
        quote = item.get("source_quote")
        note = f" — {html.escape(str(source))}" if source else ""
        evidence = f"<br><small>Source quote: {html.escape(str(quote))}</small>" if quote else ""
        rows.append(
            f"<li><strong>{html.escape(cost_type)}:</strong> {html.escape(currency)} "
            f"{html.escape(str(amount))} per {html.escape(period)}{approximate}{note}{evidence}</li>"
        )
    return (
        '<div><h3>Operating Costs (Source-Reported)</h3><ul>'
        + "".join(rows)
        + "</ul><p>Source-reported costs are not independently verified; confirm them with the association/administrator.</p></div>"
    )


def hoa_estimation_html(dev_name: str, city: str, property_type: str,
                        price_usd_range_display: str, amenities: list[str],
                        total_units: int | None,
                        operating_costs: list[dict] | None = None,
                        *, allow_estimate: bool = False) -> str:
    """Run the ORIGINAL HOA estimation: prompt_estimate_hoa_fees →
    create_hoa_estimation_html. Returns "" if the LLM output is unusable."""
    if operating_costs:
        return documented_operating_costs_html(operating_costs)
    if not allow_estimate:
        return documented_operating_costs_html([])
    if total_units is None:
        # Unit count is a material input to an HOA estimate; do not substitute
        # the former hard-coded 40-unit assumption.
        return documented_operating_costs_html([])
    from lib import prompts as _prompts
    try:
        prompt = _prompts.prompt_estimate_hoa_fees.format(
            development_name=dev_name,
            city_name=city,
            property_type=property_type,
            price_usd_range_display=price_usd_range_display or "N/A",
            total_units=total_units,
            property_amenities_json=json.dumps(amenities or []),
        )
    except Exception as e:
        log.warning(f"HOA prompt build failed: {e}")
        return ""
    raw = _mcp_text_completion(prompt, max_tokens=512, json_mode=True)
    if not raw:
        return ""
    try:
        hoa_data = json.loads(raw)
    except Exception:
        m = re.search(r"(\{[\s\S]*\})", raw)
        if not m:
            return ""
        try:
            hoa_data = json.loads(m.group(1))
        except Exception:
            return ""
    return seo_listings_sync.create_hoa_estimation_html(hoa_data)


# ── 1. Investment analysis — ORIGINAL investment-brief script ───────────
def investment_analysis(dev_name: str, city: str, property_type: str,
                        price_usd_range_display: str, price_usd_min: float | None,
                        unit_types: str, amenities: list[str], description: str,
                        developer_name: str | None, delivery: str | None,
                        location_features: list[str] | None = None,
                          price_usd_max: float | None = None,
                          psqm_rows: list[dict] | None = None,
                          surface_m2: float | None = None,
                          bedrooms: int | None = None,
                          bathrooms: float | None = None,
                          garage_spaces: int | None = None,
                          listing_type: str = "DEVELOPMENT",
                         zone: str | None = None,
                         developer_profile_path: str | None = None,
                         developer_profile_paths: list[str] | None = None,
                         total_units: int | None = None,
                         total_units_source: str | None = None,
                         completed_projects: list[str] | None = None,
                          developer_experience_years: int | None = None,
                          lot_area_m2: float | None = None,
                          operating_costs: list[dict] | None = None,
                          investment_metrics: list[dict] | None = None,
                          listing_type_source_quote: str | None = None,
                          listing_type_supporting_quote: str | None = None,
                          market_comparison: dict | None = None,
                           allow_market_estimate: bool = True) -> dict:
    """Run the investment-brief generator with MCP provider routing.

    This calls `intelligence/generate_investment_brief.generate_investment_brief`
    with MCP-derived data. Gemini is limited to the compact Search pass; text
    extraction and final writing use the configured Entrim DeepSeek route.
    """
    # Restore qualitative underwriting by default; numeric returns require evidence.
    if not allow_market_estimate:
        return source_only_investment_analysis(
            dev_name, city, property_type, price_usd_range_display,
            price_usd_min, unit_types, description, delivery,
            surface_m2=surface_m2, lot_area_m2=lot_area_m2,
            bedrooms=bedrooms, bathrooms=bathrooms,
            garage_spaces=garage_spaces,
            operating_costs=operating_costs or [],
            developer_name=developer_name, investment_metrics=investment_metrics or [],
            listing_type=listing_type,
            listing_type_source_quote=listing_type_source_quote,
            listing_type_supporting_quote=listing_type_supporting_quote,
        )

    gib = _gib
    gib.GEMINI_SEARCH_MODEL = mcp_config.GEMINI_SEARCH_MODEL

    # Price/sqm bedroom types for valuation. When only a single explicit unit
    # price/size is available (e.g. a resale villa), use those actual values for
    # the representative row. Never substitute a generic 80 m² / 2-bedroom
    # unit: that fabricated denominator previously produced false USD/m² and
    # investment copy for brochure-only listings.
    unit_prices = build_typology_units(psqm_rows)
    if price_usd_min and not unit_prices and surface_m2 is not None:
        unit_prices = [{"pricing_options": [{"price": price_usd_min}],
                        "currency": "USD", "total_m2": surface_m2,
                        "bedrooms": bedrooms,
                        "_representative_typology": True,
                        "_pricing_source": "price_range"}]

    profile_sources = []
    for source in (developer_profile_paths or []) + ([developer_profile_path]
                                                       if developer_profile_path else []):
        if source and source not in profile_sources:
            profile_sources.append(source)

    payload = {
        "development_name": dev_name,
        "city": city,
        "listing_type": listing_type,
        "delivery_status_text": delivery or "",
        "delivery_date": delivery or "",
        "sold_percentage": None,
        "price_usd_min": price_usd_min,
         "price_usd_range_display": price_usd_range_display or "Price on Request",
         "unit_prices": unit_prices,
         "total_units": total_units,
         "total_units_source": total_units_source,
         "completed_projects": completed_projects or [],
        "developer_experience_years": developer_experience_years,
        "operating_costs": operating_costs or [],
        "investment_metrics": investment_metrics or [],
        "asset_facts": {"surface_m2": surface_m2, "lot_area_m2": lot_area_m2,
                        "bedrooms": bedrooms, "bathrooms": bathrooms,
                        "garage_spaces": garage_spaces, "unit_types": unit_types,
                        "amenities": amenities, "description": description},
         "project_description": description or "",
         "location_features": location_features or ([zone] if zone else [city]),
        "developer_name": developer_name,
         "developer_profile_url": profile_sources[0] if profile_sources else None,
         "developer_profile_urls": profile_sources,
        "market_comparison": market_comparison or {},
        "visual_intelligence_summary": {},
        "inventory_analysis_summary": description or "",
    }

    def _write_brief(brief_payload: dict):
        try:
            return gib.generate_investment_brief(brief_payload)
        except Exception as e:
            log.warning(f"investment brief failed: {e}")
            return None

    def _generated_developer(candidate: dict | None) -> str | None:
        return developer_identity.explicit_developer_name(
            {"developer": (candidate or {}).get("developer_name"),
             "developer_details": (candidate or {}).get("developer_details")}
        )

    result = _write_brief(payload)
    supplied_developer = developer_identity.explicit_developer_name(
        {"developer": developer_name}
    )
    generated_developer = _generated_developer(result)
    if (supplied_developer and generated_developer
            and not developer_identity.developer_names_match(
                supplied_developer, generated_developer)):
        # A similarly named project must never donate its developer identity.
        # Publishing the wrong developer is worse than publishing no brief, but
        # an expansion ("Urban Homes" -> "Urban Homes Developers") is the same
        # company and is accepted above. Give a genuine mismatch one retry with
        # the name locked before discarding the brief.
        log.warning(
            "investment brief named %s but the source record names %s; "
            "retrying once with the name locked",
            generated_developer, supplied_developer,
        )
        retry_payload = dict(payload)
        retry_payload["developer_name_locked"] = True
        result = _write_brief(retry_payload)
        generated_developer = _generated_developer(result)
        if (supplied_developer and generated_developer
                and not developer_identity.developer_names_match(
                    supplied_developer, generated_developer)):
            log.warning(
                "investment brief still named %s instead of %s; "
                "discarding the brief", generated_developer, supplied_developer,
            )
            result = None

    verified_developer_name = developer_identity.explicit_developer_name(
        {"developer": result.get("developer_name") if result else None,
         "developer_details": result.get("developer_details") if result else None}
    ) or developer_identity.explicit_developer_name(
        {"developer": developer_name}
    )

    if not result:
        # A failed Search or writer call must never fall through to a generic
        # rating in the completion script. Keep the type-aware source facts
        # and clearly state that market returns were not established.
        return source_only_investment_analysis(
            dev_name, city, property_type, price_usd_range_display,
            price_usd_min, unit_types, description, delivery,
            surface_m2=surface_m2, lot_area_m2=lot_area_m2,
            bedrooms=bedrooms, bathrooms=bathrooms,
            garage_spaces=garage_spaces,
            operating_costs=operating_costs or [],
            developer_name=developer_name,
            investment_metrics=investment_metrics or [],
            listing_type=listing_type,
            listing_type_source_quote=listing_type_source_quote,
            listing_type_supporting_quote=listing_type_supporting_quote,
        )

    return {
        "investment_thesis_html": result.get("html") or "",
        "investment_summary_html": result.get("summary_html") or "",
        "rating": result.get("rating"),
        "rating_score": result.get("rating_score"),
        "developer_name": result.get("developer_name"),
        "verified_developer_name": verified_developer_name,
        "delivery_date": result.get("delivery_date"),
        "research_sources": result.get("research_sources") or [],
        "city_research": result.get("city_research") or {},
        "generation_mode": "researched_brief",
    }


def source_only_investment_analysis(
    dev_name: str, city: str, property_type: str, price_display: str,
    price_usd_min: float | None, unit_types: str, description: str,
    delivery: str | None, *, surface_m2: float | None,
    lot_area_m2: float | None, bedrooms: int | None,
    bathrooms: float | None = None, garage_spaces: int | None = None,
    operating_costs: list[dict], developer_name: str | None = None,
    investment_metrics: list[dict] | None = None,
    listing_type: str | None = None,
    listing_type_source_quote: str | None = None,
    listing_type_supporting_quote: str | None = None,
) -> dict:
    """Build a conservative investment section using only structured facts."""
    h = html.escape
    facts = []
    if price_display:
        facts.append(f"Asking price: {h(price_display)}")
    if surface_m2 is not None:
        facts.append(f"Built area: {surface_m2:g} m²")
    if lot_area_m2 is not None:
        facts.append(f"Lot area: {lot_area_m2:g} m²")
    if bedrooms is not None:
        facts.append(f"Bedrooms: {int(bedrooms)}")
    if bathrooms is not None:
        facts.append(f"Bathrooms: {bathrooms:g}")
    if garage_spaces is not None:
        facts.append(f"Garage spaces: {int(garage_spaces)}")
    if unit_types:
        facts.append(f"Unit configuration: {h(unit_types)}")
    if delivery:
        facts.append(f"Delivery/availability: {h(delivery)}")
    if developer_name:
        facts.append(f"Developer stated in source: {h(developer_name)}")
    normalized_type = str(listing_type or "").strip().casefold()
    if normalized_type in {"resale", "re-sale", "re sale"}:
        type_label = "Resale / existing-unit listing"
        type_context = (
            "This is treated as a resale of a specific existing unit, not a new-development "
            "sales-velocity case. Verify title, physical condition, condominium records, and "
            "operating costs as due-diligence items; none is presented here as a known defect."
        )
    elif normalized_type in {"presale", "pre-sale", "pre sale", "preventa", "pre venta"}:
        type_label = "Presale / development listing"
        type_context = (
            "This is treated as a presale/development listing. Verify contract protections, "
            "payment schedule, construction status, and delivery commitments before estimating returns."
        )
    elif normalized_type == "development":
        type_label = "Development listing; presale/resale subtype not established"
        type_context = (
            "The supplied evidence does not establish a more specific presale or resale subtype. "
            "No delivery-stage or secondary-market assumption is made."
        )
    else:
        type_label = "Presale/resale type not established"
        type_context = (
            "The supplied evidence does not establish whether this is a presale or resale. "
            "No development-stage or secondary-market assumption is made."
        )
    facts.append(f"Listing type: {h(type_label)}")
    type_quotes = [quote for quote in (
        listing_type_source_quote, listing_type_supporting_quote,
    ) if str(quote or "").strip()]
    type_evidence = (
        " Source classification evidence: "
        + "; ".join(f'“{h(str(quote).strip())}”' for quote in type_quotes)
        + "."
        if type_quotes else ""
    )
    source_costs = []
    for cost in operating_costs:
        if not isinstance(cost, dict) or not cost.get("source_quote"):
            continue
        label = str(cost.get("type") or "Operating cost").replace("_", " ")
        amount = cost.get("amount")
        currency_code = str(cost.get("currency") or "")
        period = str(cost.get("period") or "").replace("_", " ")
        source_costs.append(
            f"{h(label.title())}: {h(currency_code)} {amount} per {h(period)}"
            + (" (approximate, per source)" if cost.get("approximate") else "")
        )
    ppb = None
    if price_usd_min and surface_m2:
        ppb = price_usd_min / surface_m2
    source_paragraph = (
        "The following is a source-based asset summary, not an investment recommendation. "
        + type_context + type_evidence + " The listing source identifies this property as "
        f"{h(property_type or 'property')} in {h(city or 'the stated location')}. "
        + (h(description) if description else "No detailed property description was extracted.")
    )
    derived = (
        f"The asking price divided by the documented built area is approximately "
        f"USD {ppb:,.0f}/m²; this is arithmetic from the supplied price and area, not a market comparison."
        if ppb is not None else ""
    )
    source_metrics = []
    for item in investment_metrics or []:
        if not isinstance(item, dict) or not item.get("source_quote"):
            continue
        metric = str(item.get("metric") or "Investment metric").replace("_", " ").title()
        source_metrics.append(
            f"<li><strong>{h(metric)}:</strong> {h(str(item.get('value') or ''))} "
            f"<small>(source quote: {h(str(item['source_quote']))})</small></li>"
        )
    financial_gap = (
        "No quantified return estimate is produced from these figures; they are reported "
        "as stated in the source and are not an independent forecast."
        if source_metrics else
        "The supplied source documents contain no explicit rental history, occupancy, "
        "yield, or ROI figures. No numeric income, yield, appreciation, or ROI estimate "
        "is presented; obtain verified operating data before modeling returns."
    )
    if facts:
        fact_list = "<ul>" + "".join(f"<li>{item}</li>" for item in facts) + "</ul>"
    else:
        fact_list = ""
    cost_html = (
        "<h4>Source-listed operating costs</h4><ul>"
        + "".join(f"<li>{item}</li>" for item in source_costs)
        + "</ul>"
        if source_costs else ""
    )
    metric_html = (
        "<h4>Source-Reported Investment Metrics</h4><ul>"
        + "".join(source_metrics) + "</ul>"
        if source_metrics else ""
    )
    thesis = (
        "<div><h3>Source-Based Asset Summary</h3>"
        f"<p>{source_paragraph}</p>"
        + (f"<p>{h(derived)}</p>" if derived else "")
        + fact_list + cost_html + metric_html + f"<p>{h(financial_gap)}</p></div>"
    )
    summary = (
        "<div><p>Source facts only — " + h(type_label) + ": "
        + "; ".join(facts[:6])
        + ".</p><p>No source-verified ROI or rental-yield figure is available; none is estimated.</p></div>"
    )
    return {
        "investment_thesis_html": thesis,
        "investment_summary_html": summary,
        "rating": "Source facts only",
        "rating_score": None,
        "developer_name": developer_name,
        "verified_developer_name": developer_name,
        "delivery_date": delivery,
        "source_only": True,
        "listing_type": type_label,
    }


# ── 4. Neighborhood / POI (reused as-is) ────────────────────────────────
_GEOSPATIAL_CACHE_PATH = Path(REAI_ROOT) / "data" / "geospatial_api_cache.json"
_GEOSPATIAL_CACHE_MAX_AGE_SECONDS = 90 * 24 * 60 * 60


def _load_geospatial_cache() -> dict:
    """Load the 90-day Google Places/Distance cache shared by every listing."""
    try:
        path = _GEOSPATIAL_CACHE_PATH
        if not path.is_file():
            return {}
        if time.time() - path.stat().st_mtime > _GEOSPATIAL_CACHE_MAX_AGE_SECONDS:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        log.warning("Could not read the neighborhood API cache", exc_info=True)
        return {}


def _save_geospatial_cache(cache: dict) -> None:
    if not cache:
        return
    try:
        path = _GEOSPATIAL_CACHE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(cache, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        log.warning("Could not persist the neighborhood API cache", exc_info=True)


def neighborhood_html(development_name: str, coords: tuple[float, float],
                      city: str, property_type: str, headline: str = "The Location",
                      api_cache: dict | None = None) -> str:
    """Run the original neighborhood builder with the MCP text provider."""
    if not coords:
        return "<p>Neighborhood information is currently being updated.</p>"
    strategic = json.dumps({"development": development_name,
                            "city": city, "property_type": property_type})
    style = ("Write a concise, factual neighborhood narrative for the Riviera Maya: "
             "2-3 short paragraphs with a short POI list.")
    cache = _load_geospatial_cache()
    if api_cache:
        cache.update(api_cache)
    try:
        result = discover_and_write_neighborhood_section(
            strategic_positioning_statement=strategic,
            development_name=development_name,
            property_coords=coords,
            dynamic_writing_style=style,
            headline=headline,
            api_cache=cache,
        )
        return brochure_html.format_neighborhood_html(result)
    except Exception as e:
        log.warning(f"neighborhood gen failed: {e}")
        return "<p>Neighborhood information is currently being updated.</p>"
    finally:
        _save_geospatial_cache(cache)


# ── 5. Related properties (Qdrant-free via MCP catalog) ─────────────────
def related_property_ids(dev_slug: str, city: str | None, property_type: str | None,
                         mcp_devs: list[dict], existing_live: list[dict],
                         session=None) -> list[str]:
    """Find up to 5 related live listings: same city (token match on slug/name),
    ranked by shared property-type and name-overlap. Verifies each against
    Webflow. No Qdrant involved."""
    from webflow import webflow_sync as ws

    def _tokens(s: str | None) -> set[str]:
        return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t}

    city_tokens = _tokens(city) if city else set()
    ptype_tokens = _tokens(property_type) if property_type else set()

    def _norm(s: str | None) -> str:
        return re.sub(r"[^a-z0-9]+", "", (s or "").lower())

    scored = []
    for it in existing_live:
        if it.get("isArchived") or it.get("isDraft"):
            continue
        fd = it.get("fieldData", {})
        name = fd.get("name") or ""
        slug = fd.get("slug") or ""
        if not name or _norm(name) == _norm(dev_slug) or slug == f"{dev_slug}-" and False:
            continue
        # Same city: any city token in the listing's name or slug.
        hay = _tokens(name) | _tokens(slug)
        city_hits = len(city_tokens & hay)
        if city_hits == 0:
            continue
        score = city_hits * 2
        # Property-type overlap on name tokens (e.g. "Condo" appears in name).
        ptype_hits = len(ptype_tokens & hay)
        score += ptype_hits
        # Shared non-city name tokens (brand similarity).
        dev_toks = _tokens(dev_slug)
        shared = len(dev_toks & hay) if dev_toks else 0
        score += shared
        scored.append((score, it))
    scored.sort(key=lambda x: x[0], reverse=True)

    out = []
    for score, it in scored[:10]:
        if len(out) >= 5:
            break
        try:
            if session is None:
                import requests
                h = {"Authorization": f"Bearer {os.getenv('WEBFLOW_API_KEY')}",
                     "api-version": "2.0.0", "accept": "application/json"}
                r = requests.get(f"https://api.webflow.com/v2/collections/"
                                 f"{os.getenv('WEBFLOW_COLLECTION_ID')}/items/{it['id']}",
                                 headers=h, timeout=20)
                if r.status_code == 200 and not r.json().get("isArchived") \
                        and not r.json().get("isDraft"):
                    out.append(it["id"])
            else:
                if ws.verify_webflow_item_id(session, os.getenv("WEBFLOW_COLLECTION_ID"),
                                             it["id"]):
                    out.append(it["id"])
        except Exception:
            continue
    return out
