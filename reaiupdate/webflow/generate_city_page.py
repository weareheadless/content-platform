import unicodedata
import requests
import os
import argparse
import logging
import re
import hashlib
import json
import time
from datetime import datetime
from typing import List, Dict, Any, Mapping, Tuple
from qdrant_client.http import models

try:
    from dotenv import load_dotenv
    from bs4 import BeautifulSoup, NavigableString, Comment
    load_dotenv()
    from qdrant_client import QdrantClient
    from google import genai
    from google.genai import types
except ImportError as e:
    print(f"❌ Missing libraries: {e}")
    exit(1)

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_CITY_BRIEF_MODEL", "gemini-3.1-pro-preview")
_gemini_client = None

DATA_COLLECTION = "city_investment_briefs"
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

def get_qdrant_client():
    if not QDRANT_URL or not QDRANT_API_KEY:
        raise ValueError("QDRANT_URL and QDRANT_API_KEY must be set in .env file.")
    return QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def get_gemini_client():
    """Return the lazily initialized Google Gemini API client."""
    global _gemini_client
    if _gemini_client is None:
        if not GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY not found in .env file.")
        _gemini_client = genai.Client(api_key=GEMINI_API_KEY)
    return _gemini_client

# --- 1. DATA FETCHING (Strict Read-Only) ---
def fetch_city_data(client: QdrantClient, city_name: str) -> Dict[str, Any]:
    logger.info(f"📥 1. Fetching pre-calculated data for {city_name}...")
    
    def extract_payload(record):
        data = record.payload
        if "market_stats" in data:
            logger.info("   📦 Unwrapping nested 'market_stats' field...")
            return data["market_stats"]
        return data

    city_id = hashlib.md5(city_name.encode()).hexdigest()
    try:
        records = client.retrieve(collection_name=DATA_COLLECTION, ids=[city_id], with_payload=True)
        if records:
            logger.info(f"   ✅ Found by Strict ID: {city_id}")
            return extract_payload(records[0])
            
        norm_name = unicodedata.normalize('NFKD', city_name).encode('ascii', 'ignore').decode('utf-8')
        norm_id = hashlib.md5(norm_name.encode()).hexdigest()
        records = client.retrieve(collection_name=DATA_COLLECTION, ids=[norm_id], with_payload=True)
        if records:
            logger.info(f"   ✅ Found by Normalized ID: {norm_id} (searched '{norm_name}')")
            return extract_payload(records[0])

        logger.info(f"   ⚠️ ID lookup failed. Searching payload for 'city_name' = '{city_name}'...")
        scroll_filter = models.Filter(
            should=[
                models.FieldCondition(key="city_name", match=models.MatchValue(value=city_name)),
                models.FieldCondition(key="market_stats.city_name", match=models.MatchValue(value=city_name)),
                models.FieldCondition(key="city_name", match=models.MatchValue(value=norm_name))
            ]
        )
        records, _ = client.scroll(
            collection_name=DATA_COLLECTION,
            scroll_filter=scroll_filter,
            limit=1,
            with_payload=True
        )
        if records:
             logger.info(f"   ✅ Found by Payload Filter")
             return extract_payload(records[0])

        logger.warning(f"❌ No data found for {city_name} (Checked ID: {city_id} & {norm_id})")
        return {}

    except Exception as e:
        logger.error(f"❌ Database Error: {e}")
        return {}

# --- 2. QUALITATIVE RESEARCH ---
def perform_deep_research(city_name: str, top_neighborhoods: List[str]) -> Dict[str, Any]:
    logger.info(f"⚖️ 2. Conducting Deep Dive Research for {city_name}...")
    neighborhood_str = ", ".join(top_neighborhoods[:4]) if top_neighborhoods else city_name
    curr_year = datetime.now().year

    prompt = f"""
        You are a Senior Real Estate Analyst for institutional investors in Mexico.
    Perform a rigorous due diligence investigation on **{city_name}, Quintana Roo**.
    IMPORTANT: Do NOT include bracketed citation numbers (e.g.,[1],[5]) in your output. Return clean text only.

    **SEARCH QUERY STRATEGY (Execute these searches):**
    
    1.  **GOVERNMENT & OFFICIAL DATA:**
        -   Search for "{city_name} PDU zoning changes density {curr_year}".
        -   Search for "SEDETUS Quintana Roo housing indicators market report {curr_year}".
        -   Search for "PIMUS {city_name} mobility projects {curr_year}".
    
    2.  **MARKET REALITY:**
        -   Search for "{city_name} real estate absorption rate {curr_year}".
        -   Search for "hotel vs vacation rental occupancy {city_name} {curr_year}".
        
    3.  **NEIGHBORHOOD MICRO-ANALYSIS:**
        -   **Context:** Database shows high activity in: {neighborhood_str}.
        -   **Task:** Find specific "vibe," infrastructure status (paved roads/sewage), and tenant demographic for these areas.

    **OUTPUT REQUIREMENT:**
    Return a **RAW JSON OBJECT** (no markdown). Structure:
    {{
        "macro_analysis": "Synthesis of Government data vs Market Reality. Be blunt about risks and objective about opportunities.",
        "neighborhood_tags": {{ "{neighborhood_str}": "ULTRA-SHORT tag (max 6 words) for UI (e.g., 'Luxury Paved Zone, High Tourist Flow')" }},
        "neighborhood_analysis": {{ "{neighborhood_str}": "Specific, factual notes on vibe, tenant demographic (short-term vs. long-term), and infrastructure quality (roads, utilities)." }},
        "tailwinds":["Fact 1 (e.g., New PDU allows higher density)", "Fact 2 (e.g., PIMUS project approved)"],
        "headwinds":["Risk 1 (e.g., Low hotel occupancy affecting rental demand)", "Risk 2 (e.g., SEDETUS report indicates housing surplus)"]
    }}
    """
    
    try:
        response = get_gemini_client().models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1
            )
        )

        raw_text = response.text
        if not raw_text: raise ValueError("Empty response")

        clean_text = re.sub(r"^```json|^```", "", raw_text.strip(), flags=re.MULTILINE).strip()
        clean_text = re.sub(r"```$", "", clean_text, flags=re.MULTILINE).strip()
        
        return json.loads(clean_text)

    except Exception as e:
        logger.error(f"Research Error: {e}")
        return {
            "macro_analysis": "Market data analysis pending.",
            "neighborhood_analysis": {},
            "tailwinds":[],
            "headwinds":[]
        }

def generate_city_intelligence_fragments(
    research_data: Mapping[str, Any],
) -> Dict[str, str]:
    """Build the new content-only fragments without rendering a page shell."""
    from .city_intelligence_fragments import build_city_intelligence_fragments

    return build_city_intelligence_fragments(research_data)


# --- 3. LEGACY FULL-PAGE HTML COMPATIBILITY ---
def generate_high_end_html(city_name: str, payload: Dict[str, Any], research_data: Dict[str, Any]) -> str:
    """Deprecated legacy renderer retained for rollback consumers only.

    New City Intelligence generation must call
    :func:`generate_city_intelligence_fragments` and the package builder.  This
    function still exists for the legacy report path and is not part of the new
    template input contract.
    """
    logger.info(f"📝 3. Drafting Investment Memo for {city_name}...")
    client = get_gemini_client()

    macro = payload.get('macro', {})
    regions = payload.get('regions',[])
    asset_classes = payload.get('asset_classes', {})
    
    city_pps = macro.get('city_median_pps', 0)
    city_st = macro.get('city_sell_through', 0)

    top_volume = sorted([r for r in regions if r.get('sell_through', 0) > 0], key=lambda x: x['sell_through'], reverse=True)[:5]
    top_value = sorted([r for r in regions if r.get('median_pps', 0) > 0], key=lambda x: x['median_pps'])[:5]
    top_premium = sorted([r for r in regions if r.get('median_pps', 0) > 0], key=lambda x: x['median_pps'], reverse=True)[:5]

    def render_card_row(region, mode="standard"):
        if not region: return ""
        name = region.get('name', 'Unknown')
        pps = region.get('median_pps', 0)
        sell_through_raw = region.get('sell_through', 0)
        inventory = region.get('inventory', 0)
        
        if pps == 0 and mode != "velocity": return ""

        pps_fmt = f"${pps:,.0f}"
        st_fmt = f"{sell_through_raw * 100:.0f}%"

        if mode == "velocity":
            is_hot = sell_through_raw > 0.6
            val_color = "#16a34a" if is_hot else "#6b7280"
            sub_text = f"<span style='color:{val_color}; font-weight:700;'>{st_fmt} Sell-Through</span>"
        elif mode == "value":
            sub_text = f"<span style='color:#16a34a; font-weight:600;'>Value Entry</span>"
        else:
            sub_text = f"<span style='color:#6b7280;'>{inventory} Active Listings</span>"

        return f"""
        <div style="padding: 14px 18px; border-bottom: 1px solid #f3f4f6;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:2px;">
                <div style="font-weight:700; font-size:12px; color:#1f2937; text-transform:uppercase;">{name}</div>
                <div style="font-weight:700; font-size:12px; color:#111827;">{pps_fmt}</div>
            </div>
            <div style="display:flex; justify-content:space-between; font-size:11px; color:#6b7280;">
                <span>{sub_text}</span>
            </div>
        </div>"""

    html_velocity = "".join([render_card_row(r, "velocity") for r in top_volume])

    html_economics = ""
    for k, v in asset_classes.items():
        avg_price = v.get('avg_pps', 0)
        count = v.get('count', 0)
        if avg_price > 0:
            html_economics += f"""
            <tr style="border-bottom:1px solid #f3f4f6;">
                <td style='padding:10px 12px; font-size:11px; color:#374151; font-weight:600;'>{k}</td>
                <td style='padding:10px 12px; font-size:11px; color:#111827;'>${avg_price:,.0f}</td>
                <td style='padding:10px 12px; font-size:11px; color:#6b7280; text-align:right;'>{count}</td>
            </tr>"""

    tailwinds_html = "".join([f"<li style='margin-bottom:8px; padding-left:5px;'><strong>+</strong> {t}</li>" for t in research_data.get('tailwinds', [])])
    headwinds_html = "".join([f"<li style='margin-bottom:8px; padding-left:5px;'><strong>!</strong> {h}</li>" for h in research_data.get('headwinds', [])])

    neighborhood_context = ""
    for k, v in research_data.get('neighborhood_analysis', {}).items():
        neighborhood_context += f"- {k}: {v}\n"
    
    prompt = f"""
    ROLE: **Senior Investment Underwriter** (Buy-Side). 
    
    **VISUAL INSTRUCTION:**
    Your output must look like a professional financial report.
    1. **Use <strong> tags frequently** to highlight key metrics and insights.
    2. **Avoid walls of text.** Keep paragraphs concise.
    3. **Be objective.** Use professional financial language.
    
    **[INPUT DATA SHEET]**
    - City Median Price/m²: ${city_pps:,.0f}
    - City Sell-Through: {city_st*100:.1f}%
    - Active Listings: {macro.get('active_inventory', 0)}
    - Total Inventory: {macro.get('total_inventory', 0)}
    - Macro Analysis: "{research_data.get('macro_analysis')}"
    - Neighborhood Intelligence: {neighborhood_context}
    
    **[CRITICAL FORMATTING RULE]**
    Do **NOT** include the Section Title in your output text. Start DIRECTLY with the content.
    
    **[TASK]**
    Generate content for the following 3 sections + 1 Strategy Tag.
    
    1.  **[STRATEGY TAG]:**
        -   Determine a 1-3 word strategic market outlook.
        -   Allowed terms: "Strong Outperform", "Sector Outperform", "Market Neutral", "Selective Opportunities", "High Volatility", "Watchlist".
        -   Do NOT use "Buy" or "Sell".
    
    2.  **[EXECUTIVE SUMMARY]:**
        -   Para 1: Bull case (Growth/Opportunity). Bold the key strengths.
        -   Para 2: Bear case (Risks/Saturation). Bold the specific risks.
        -   Conclusion: One sentence market classification.
    
    3.  **[NEIGHBORHOOD ALPHA]:**
        -   Analyze the provided neighborhoods.
        -   **FORMATTING REQUIREMENT:** You MUST render EACH neighborhood in its own stylized box.
        -   Use this EXACT HTML pattern for every neighborhood:
            <div style="margin-bottom: 20px; padding: 20px; background: #ffffff; border: 1px solid #e5e7eb; border-left: 3px solid #ff6314; border-radius: 4px; box-shadow: 0 2px 4px rgba(0,0,0,0.02);">
                <h3 style="margin: 0 0 8px 0; color: #111827; font-size: 14px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.5px;">[NEIGHBORHOOD NAME]</h3>
                <p style="margin: 0; font-size: 14px; line-height: 1.6; color: #4b5563;">[Specific analysis of infrastructure, vibe, and tenant profile]</p>
            </div>
    
    4.  **[INVESTMENT CONCLUSION]:**
        -   Final strategic assessment.
        -   Provide a 3-point strategic recommendation list using `<ul>` and `<li>`.
    
    **OUTPUT:**
    Return a **JSON OBJECT** with keys: `market_outlook`, `exec_summary`, `neighborhood_alpha`, `conclusion`.
    """

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.3
            )
        )
        
        data_parts = json.loads(response.text)
        
        outlook_text = data_parts.get('market_outlook', 'MARKET REVIEW').upper()
        if any(x in outlook_text for x in["STRONG", "OUTPERFORM", "GROWTH"]): badge_color = "#16a34a" 
        elif any(x in outlook_text for x in["NEUTRAL", "SELECTIVE", "STABLE"]): badge_color = "#f59e0b" 
        elif any(x in outlook_text for x in["VOLATILITY", "WATCHLIST", "RISK"]): badge_color = "#dc2626" 
        else: badge_color = "#3b82f6" 
            
        badge_text = outlook_text
        exec_summary = data_parts.get('exec_summary', '').replace("<h2>Executive Summary</h2>", "").replace("<h3>Executive Summary</h3>", "").replace("**Executive Summary**", "")
        conclusion = data_parts.get('conclusion', '').replace("<h2>Investment Conclusion</h2>", "").replace("<h3>Investment Conclusion</h3>", "").replace("**Investment Conclusion**", "")
        
        html_template = f"""
        <div style="font-family: 'Segoe UI', system-ui, sans-serif; color: #1a1a1a; background: #ffffff; width: 100%; margin: 0; padding: 0; box-sizing: border-box;">
            <!-- HEADER SECTION -->
            <div style="background: #09090b; color: white; width: 100%; border-bottom: 4px solid #ff6314; position: relative; overflow: hidden;">
                <!-- LIVE INDICATOR -->
                <div style="position: absolute; top: 20px; right: 30px; display: flex; align-items: center; gap: 8px; z-index: 10;">
                    <div style="width: 8px; height: 8px; background-color: #ef4444; border-radius: 50%;"></div>
                    <span style="color: #ef4444; font-size: 10px; font-weight: 800; letter-spacing: 1px;">LIVE FEED</span>
                </div>

                <div style="max-width: 1400px; margin: 0 auto; padding: 50px 30px 0 30px;">
                    <div style="display: flex; justify-content: space-between; align-items: flex-end; margin-bottom: 30px; flex-wrap: wrap; gap: 20px;">
                        <div>
                            <div style="display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; background: {badge_color}; color: white; font-size: 11px; font-weight: 800; text-transform: uppercase; border-radius: 4px; margin-bottom: 14px; letter-spacing: 0.5px; box-shadow: 0 4px 6px rgba(0,0,0,0.2);">
                                <span style="width:6px; height:6px; background:white; border-radius:50%; display:block; opacity: 0.9;"></span>
                                {badge_text}
                            </div>
                            <h1 style="margin: 0; font-size: 48px; font-weight: 800; color: #ffffff; letter-spacing: -1.5px; line-height: 1;">{city_name}</h1>
                        </div>
                        <div style="text-align: right;">
                            <div style="font-size: 36px; font-weight: 700; color: #ffffff; letter-spacing: -1px;">${city_pps:,.0f}</div>
                            <div style="font-size: 11px; color: #a1a1aa; text-transform: uppercase; letter-spacing: 1px; font-weight: 600;">Median Price / m²</div>
                        </div>
                    </div>
                </div>
                
                <div style="background: #18181b; border-top: 1px solid #27272a; padding: 12px 30px;">
                    <div style="max-width: 1400px; margin: 0 auto; display: flex; gap: 40px; align-items: center; font-size: 12px; flex-wrap: wrap;">
                        <div style="color: #a1a1aa; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px;">Market Pulse:</div>
                        
                        <div style="display: flex; gap: 10px; align-items: center;">
                            <span style="color: #e4e4e7; font-weight: 700; font-size: 14px;">{city_st*100:.1f}%</span>
                            <span style="color: #71717a; font-weight: 500;">SELL THROUGH</span>
                        </div>
                        <div style="width: 1px; height: 16px; background: #3f3f46;"></div>
                        
                        <div style="display: flex; gap: 10px; align-items: center;">
                            <span style="color: #e4e4e7; font-weight: 700; font-size: 14px;">{macro.get('active_inventory', 0):,}</span>
                            <span style="color: #71717a; font-weight: 500;">Units Available</span>
                        </div>
                        <div style="width: 1px; height: 16px; background: #3f3f46;"></div>

                        <div style="display: flex; gap: 10px; align-items: center;">
                            <span style="color: #e4e4e7; font-weight: 700; font-size: 14px;">{macro.get('total_inventory', 0):,}</span>
                            <span style="color: #71717a; font-weight: 500;">Total Units</span>
                        </div>
                        <div style="width: 1px; height: 16px; background: #3f3f46;"></div>
                        
                        <div style="display: flex; gap: 10px; align-items: center;">
                            <span style="color:#10b981; font-weight:700; font-size:14px;">Q-RATED</span>
                        </div>
                    </div>
                </div>
            </div>

            <div style="display: flex; flex-wrap: wrap; gap: 60px; max-width: 1400px; margin: 0 auto; padding: 50px 30px;">
                
                <div style="flex: 2; min-width: 300px;">
                    <!-- EXECUTIVE SUMMARY -->
                    <div style="margin-bottom: 40px;">
                        <h2 style="color: #111827; font-size: 18px; font-weight: 800; text-transform: uppercase; letter-spacing: -0.5px; margin-bottom: 20px; border-bottom: 3px solid #ff6314; display: inline-block; padding-bottom: 5px;">Executive Summary</h2>
                        <div style="font-size: 15px; line-height: 1.75; color: #374151; margin-bottom: 15px; text-align: justify;">
                            {exec_summary}
                        </div>
                    </div>
                    
                    <!-- TAILWINDS / HEADWINDS GRID -->
                    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 25px; margin-bottom: 45px;">
                        <div style="background: #fcfcfc; border: 1px solid #e5e7eb; border-left: 4px solid #16a34a; padding: 25px; border-radius: 4px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.02);">
                            <h3 style="color: #166534; font-size: 12px; font-weight: 800; text-transform: uppercase; margin-top: 0; letter-spacing: 0.5px;">✅ Tailwinds</h3>
                            <ul style="font-size: 13px; line-height: 1.6; color: #1f2937; padding-left: 14px; margin: 10px 0 0 0; list-style-type: none;">{tailwinds_html}</ul>
                        </div>
                        <div style="background: #fffafa; border: 1px solid #e5e7eb; border-left: 4px solid #dc2626; padding: 25px; border-radius: 4px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.02);">
                            <h3 style="color: #991b1b; font-size: 12px; font-weight: 800; text-transform: uppercase; margin-top: 0; letter-spacing: 0.5px;">⚠️ Headwinds</h3>
                            <ul style="font-size: 13px; line-height: 1.6; color: #1f2937; padding-left: 14px; margin: 10px 0 0 0; list-style-type: none;">{headwinds_html}</ul>
                        </div>
                    </div>

                    <!-- NEIGHBORHOOD ALPHA -->
                    <div style="margin-bottom: 40px;">
                        <h2 style="color: #111827; font-size: 18px; font-weight: 800; text-transform: uppercase; letter-spacing: -0.5px; margin-bottom: 20px; border-bottom: 3px solid #ff6314; display: inline-block; padding-bottom: 5px;">Neighborhood Alpha</h2>
                        <div style="display: flex; flex-direction: column; gap: 0;">
                            {data_parts.get('neighborhood_alpha', '')}
                        </div>
                    </div>

                    <!-- INVESTMENT CONCLUSION -->
                    <div style="padding: 30px; background: #f9fafb; border: 1px solid #f3f4f6; border-radius: 8px;">
                        <h2 style="color: #111827; font-size: 18px; font-weight: 800; text-transform: uppercase; letter-spacing: -0.5px; margin-bottom: 15px; display: inline-block; padding-bottom: 5px;">Investment Conclusion</h2>
                        <div style="font-size: 15px; line-height: 1.75; color: #374151; margin-bottom: 0;">
                            {conclusion}
                        </div>
                    </div>
                </div>
                
                <!-- SIDEBAR -->
                <div style="flex: 1; min-width: 300px; position: -webkit-sticky; position: sticky; top: 50px; align-self: flex-start;">
                    
                    <div style="background: white; border: 1px solid #e5e7eb; border-radius: 6px; margin-bottom: 25px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); overflow: hidden;">

                        <div style="display: flex; align-items: center; gap: 8px; padding: 14px 18px; background: linear-gradient(to right, #18181b, #27272a); color: #ffffff; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px;">
                            <span style="font-size: 14px;">📊</span>
                            <span>Unit Economics</span>
                        </div>
                        <div style="overflow-x: auto;">
                            <table style="width: 100%; border-collapse: collapse;">
                                <thead>
                                    <tr style="background:#f9fafb; border-bottom: 1px solid #e5e7eb;">
                                        <th style='padding:12px; font-size:10px; color:#6b7280; font-weight:700; text-transform:uppercase; text-align:left;'>Type</th>
                                        <th style='padding:12px; font-size:10px; color:#6b7280; font-weight:700; text-transform:uppercase; text-align:left;'>Avg Price</th>
                                        <th style='padding:12px; font-size:10px; color:#6b7280; font-weight:700; text-transform:uppercase; text-align:right;'>Cnt</th>
                                    </tr>
                                </thead>
                                <tbody>{html_economics}</tbody>
                            </table>
                        </div>
                    </div>

                    <div style="background: white; border: 1px solid #e5e7eb; border-radius: 6px; margin-bottom: 25px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); overflow: hidden;">
                         <div style="display: flex; align-items: center; gap: 8px; padding: 14px 18px; background: linear-gradient(to right, #18181b, #27272a); color: #ffffff; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px;">
                            <span style="font-size: 14px;">🌍</span>
                            <span>Market Explorer (Top Velocity)</span>
                        </div>
                        <div style="padding: 0;">{html_velocity}</div>
                    </div>

                </div>
            </div>

            <div style="background: #fff; text-align: center; padding: 30px; font-size: 11px; color: #a1a1aa; border-top: 1px solid #f3f4f6; letter-spacing: 0.5px;">
                Generated {datetime.now().strftime('%B %d, %Y')} • Market Intelligence v2
            </div>
        </div>
        """

        return html_template
        
    except Exception as e:
        logger.error(f"Generation Error: {e}")
        return ""

# --- 4. WEBFLOW SYNC ---

def capture_whitespace(text: str) -> Tuple[str, str, str]:
    l_match = re.search(r"^(\s*)", text)
    r_match = re.search(r"(\s*)$", text)
    l_space = l_match.group(1) if l_match else ""
    r_space = r_match.group(1) if r_match else ""
    return l_space, text.strip(), r_space

def translate_html_safely(html_content: str, target_lang: str = "es-MX") -> str:
    logger.info(f"🔄 Translating HTML to {target_lang} (Dictionary Mapping)...")
    soup = BeautifulSoup(html_content, "html.parser")
    client = get_gemini_client()
    
    meta_list =[]
    for n in soup.find_all(string=True):
        if not isinstance(n, Comment) and n.parent.name not in['script', 'style']:
            clean = n.string.strip()
            if clean and any(c.isalpha() for c in clean):
                l, _, r = capture_whitespace(n.string)
                meta_list.append({'node': n, 'clean': clean, 'l': l, 'r': r})

    if not meta_list:
        return html_content

    dict_to_translate = {str(i): m['clean'] for i, m in enumerate(meta_list)}
    
    prompt = f"""
    Translate the values of this JSON dictionary to {target_lang}.
    Rules:
    1. Maintain tone: Professional, Financial, Real Estate.
    2. Do NOT translate City Names (e.g. Tulum, Cancún, Playa del Carmen).
    3. Keep formatting (currencies, %).
    4. Return ONLY a valid JSON dictionary keeping the exact same keys (0 to {len(dict_to_translate)-1}).
    
    Input:
    {json.dumps(dict_to_translate)}
    """
    
    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1)
        )
        translated_dict = json.loads(response.text)
        
        for i, m in enumerate(meta_list):
            t = translated_dict.get(str(i), m['clean'])
            clean_t = re.sub(r"^(Translation|Traducción):\s*", "", t)
            m['node'].replace_with(f"{m['l']}{clean_t}{m['r']}")

        return str(soup)
            
    except Exception as e:
        logger.error(f"❌ Batch translation failed ({e}). Proceeding with English to avoid stalling.")
        return html_content

def robust_patch(collection_id, item_id, patch_data, locale_id, session):
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    base_payload = {"cmsLocaleId": locale_id, "isDraft": False, "isArchived": False}
    max_retries = 3
    
    for attempt in range(max_retries):
        try:
            payload = base_payload.copy()
            payload["fieldData"] = patch_data
            r = session.patch(url, json=payload)
            
            if r.status_code in[404, 429, 500, 502]:
                if attempt < max_retries - 1:
                    time.sleep(5.0)
                    continue
                else: 
                    r.raise_for_status()
                    
            if r.status_code == 400: 
                raise requests.exceptions.HTTPError("400 Bad Request", response=r)
                
            r.raise_for_status()
            return True
            
        except requests.exceptions.HTTPError as e:
            if e.response and e.response.status_code == 400:
                logger.warning(f"⚠️ Bulk Patch Failed (400). Switching to Single-Field Mode for locale {locale_id}...")
                success_count = 0
                for slug, value in patch_data.items():
                    single_payload = base_payload.copy()
                    single_payload["fieldData"] = {slug: value}
                    try:
                        time.sleep(0.5)
                        session.patch(url, json=single_payload).raise_for_status()
                        success_count += 1
                    except Exception as ex: 
                        pass 
                return success_count > 0
                
            logger.error(f"❌ Patch failed for {locale_id}: {e}")
            return False
            
    return False

def publish_to_webflow(city_name: str, html_body_en: str):
    api_key = os.getenv("WEBFLOW_API_KEY")
    cities_collection_id = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")
    reports_collection_id = os.getenv("WEBFLOW_REPORTS_COLLECTION_ID")

    if not api_key or not cities_collection_id:
        logger.error("❌ Webflow credentials missing in .env")
        return

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {api_key}",
        "accept": "application/json",
        "content-type": "application/json"
    })

    try:
        logger.info("🌐 Fetching Collection & Locale Metadata...")
        site_id = os.getenv("WEBFLOW_SITE_ID")
        
        c_col_resp = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{cities_collection_id}")
        c_col_resp.raise_for_status()
        c_col_data = c_col_resp.json()
        
        if not site_id:
            site_id = c_col_data.get('siteId')
            if not site_id and 'collection' in c_col_data:
                site_id = c_col_data['collection'].get('siteId')

        c_field_map = {f['displayName']: f['slug'] for f in c_col_data.get('fields',[])}
        cities_content_slug = next((c_field_map[t] for t in["HTML Content", "Html Content", "Body", "Content", "Rich Text"] if t in c_field_map), "html-content")

        reports_content_slug = "html-content"
        city_ref_slug = None
        
        if reports_collection_id:
            r_col_resp = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{reports_collection_id}")
            if r_col_resp.status_code == 200:
                r_col_data = r_col_resp.json()
                r_field_map = {f['displayName']: f['slug'] for f in r_col_data.get('fields',[])}
                reports_content_slug = next((r_field_map[t] for t in["HTML Content", "Html Content", "Body", "Content", "Rich Text"] if t in r_field_map), "html-content")
                
                # Accurately map the specific ItemRef for City exactly like news_processor.py
                city_ref_slug = r_field_map.get("City", r_field_map.get("city", None))

        site_resp = session.get(f"{WEBFLOW_API_BASE_URL}/sites/{site_id}")
        site_resp.raise_for_status()
        site_data = site_resp.json()
        
        primary_locale_id = site_data['locales']['primary']['cmsLocaleId']
        secondary_locale_id = None
        for loc in site_data['locales'].get('secondary',[]):
            if loc.get('tag', '').startswith('es'):
                secondary_locale_id = loc['cmsLocaleId']
                break
        
        normalized_name = unicodedata.normalize('NFKD', city_name).encode('ascii', 'ignore').decode('utf-8')
        clean_slug = re.sub(r'[^a-z0-9]+', '-', normalized_name.lower()).strip('-')

        current_date = datetime.now()
        month_year_str = current_date.strftime('%B %Y')
        slug_date_str = current_date.strftime('%Y-%m')
        
        report_name = f"{city_name} Investment Brief - {month_year_str}"
        report_slug = f"{clean_slug}-{slug_date_str}"

        html_body_es = None
        if secondary_locale_id:
            html_body_es = translate_html_safely(html_body_en, "es-MX")

        def sync_collection(collection_id, name, target_slug, html_en, html_es, content_slug, extra_fields=None):
            logger.info(f"🔍 Upserting to Collection for '{name}'...")
            
            items_resp = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items")
            items_resp.raise_for_status()
            
            item_id = None
            for item in items_resp.json().get('items',[]):
                if item['fieldData'].get('slug') == target_slug:
                    item_id = item['id']
                    break
            
            working_slug = target_slug
            
            if not item_id:
                logger.info(f"🆕 Creating new shell item for {name} (Slug: {target_slug})...")
                
                # --- PROOF BASED CREATION ---
                # 1. Shell is completely stripped of heavy HTML
                # 2. Sent directly to /items/bulk as a single payload dict (matching news_processor.py)
                shell_fields = {"name": name, "slug": target_slug}
                if extra_fields: 
                    shell_fields.update(extra_fields)
                
                cms_locale_ids =[primary_locale_id]
                if secondary_locale_id:
                    cms_locale_ids.append(secondary_locale_id)

                url_create = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/bulk"
                shell_payload = {
                    "cmsLocaleIds": cms_locale_ids,
                    "fieldData": shell_fields,
                    "isArchived": False,
                    "isDraft": False
                }

                r = session.post(url_create, json=shell_payload)
                
                # Match collision handling exactly from news_processor.py
                if r.status_code == 400 and "slug" in r.text.lower():
                    fallback = f"{target_slug}-{int(time.time())}"
                    shell_payload["fieldData"]["slug"] = fallback
                    r2 = session.post(url_create, json=shell_payload)
                    r2.raise_for_status()
                    resp_json = r2.json()
                    item_id = resp_json['items'][0]['id'] if 'items' in resp_json else resp_json.get('id')
                    working_slug = fallback
                else:
                    r.raise_for_status()
                    resp_json = r.json()
                    item_id = resp_json['items'][0]['id'] if 'items' in resp_json else resp_json.get('id')
                
                logger.info("⏳ Waiting for Webflow to spin up localized shadow nodes...")
                time.sleep(10.0) 
            
            logger.info("💾 Patching Primary Locale (EN)...")
            patch_data_en = {"name": name, "slug": working_slug, content_slug: html_en}
            if extra_fields: 
                patch_data_en.update(extra_fields)
            robust_patch(collection_id, item_id, patch_data_en, primary_locale_id, session)

            if secondary_locale_id and html_es:
                time.sleep(2.0) 
                logger.info("💾 Patching Secondary Locale (ES)...")
                
                patch_data_es = {"name": name, "slug": working_slug, content_slug: html_es}
                if extra_fields:
                    patch_data_es.update(extra_fields)
                    
                robust_patch(collection_id, item_id, patch_data_es, secondary_locale_id, session)

            return item_id

        # --- 1. SYNC CITIES ---
        city_item_id = sync_collection(cities_collection_id, city_name, clean_slug, html_body_en, html_body_es, cities_content_slug)
        
        # --- 2. SYNC REPORTS ---
        report_item_id = None
        if reports_collection_id:
            report_item_id = sync_collection(
                reports_collection_id, 
                report_name, 
                report_slug, 
                html_body_en, 
                html_body_es, 
                reports_content_slug, 
                extra_fields={city_ref_slug: city_item_id} if city_ref_slug else None
            )

        # --- PUBLISH ---
        def perform_two_tier_publish(target_item_id, target_col_id):
            try:
                url_item_pub = f"{WEBFLOW_API_BASE_URL}/collections/{target_col_id}/items/publish"
                r = session.post(url_item_pub, json={"items":[{"id": target_item_id}]})
                r.raise_for_status()
                logger.info(f"✅ Tier 1 Publish Success for {target_item_id}")
            except Exception as e:
                text = e.response.text if hasattr(e, 'response') else str(e)
                logger.error(f"❌ Tier 1 Publish Failed: {text}")

        logger.info("🚀 Executing Publish for updated items...")
        
        perform_two_tier_publish(city_item_id, cities_collection_id)
        if report_item_id:
            perform_two_tier_publish(report_item_id, reports_collection_id)

        domains_resp = session.get(f"{WEBFLOW_API_BASE_URL}/sites/{site_id}/custom_domains")
        if domains_resp.status_code == 200:
            domain_ids =[d['id'] for d in domains_resp.json().get('customDomains',[])]
            if domain_ids:
                session.post(
                    f"{WEBFLOW_API_BASE_URL}/sites/{site_id}/publish", 
                    json={"publishToWebflowSubdomain": True, "customDomains": domain_ids}
                )
                logger.info("✅ Site-Wide Cache Cleared.")

    except Exception as e:
        logger.error(f"❌ Webflow Sync Error: {e}")
        if isinstance(e, requests.exceptions.HTTPError):
             logger.error(f"Response: {e.response.text}")

def process_city(city_name):
    client = get_qdrant_client()
    payload = fetch_city_data(client, city_name)
    
    if not payload or 'macro' not in payload: 
        logger.warning(f"⚠️ No valid payload found for {city_name}. Skipping.")
        return

    regions = payload.get('regions',[])

    active_regions =[
        r for r in regions if r.get('inventory', 0) > 5 and r.get('median_pps', 0) > 0
    ]

    if not active_regions:
        logger.warning(f"⚠️ Not enough active regions in {city_name} to perform analysis. Skipping.")
        return

    top_volume_regions = sorted(active_regions, key=lambda x: x.get('inventory', 0), reverse=True)[:4]
    top_neighborhoods = [r['name'] for r in top_volume_regions]
    
    logger.info(f" microscopes Strategically selected top volume neighborhoods: {top_neighborhoods}")

    research_data = perform_deep_research(city_name, top_neighborhoods)
    html_content = generate_high_end_html(city_name, payload, research_data)
    
    if not html_content: 
        logger.error(f"❌ HTML content generation failed for {city_name}.")
        return

    publish_to_webflow(city_name, html_content)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('--cities', type=str, default="Tulum,Playa del Carmen,Cancún")
    args = parser.parse_args()
    
    for city in[c.strip() for c in args.cities.split(',')]:
        process_city(city)
