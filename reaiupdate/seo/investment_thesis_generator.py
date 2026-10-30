# --- START OF FILE investment_thesis_generator.py ---

"""
Investment Thesis Generator Module

Extracts the "Market Tribunal" logic and HTML generation from the main orchestrator.
This module is responsible for:
1. Analyzing market data to determine the regime (Growth, Value, or Yield).
2. Generating the "Investment Thesis" HTML block with dynamic archetypes.
3. Generating the "Investment Summary" for buyers.
4. Performing "Red Team" critiques on the output.
"""

import os
import json
import logging
import re
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# --- Project Imports ---
# Assuming these exist in your project structure based on the previous file
import lib.prompts as prompts
from lib.llm_utils import call_llm_with_retry

load_dotenv()

# --- Configuration ---
GEMINI_PRO_MODEL = os.getenv("GEMINI_PRO_MODEL", "deepseek/deepseek-v4.1-flash-1017")
TOGETHER_LLM_MODEL = os.getenv("TOGETHER_LLM_MODEL", "deepseek/deepseek-v4.1-flash-1017")

# --- Logging Setup ---
logger = logging.getLogger(__name__)
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s - [ThesisGenerator] - %(levelname)s - %(message)s')
    handler.setFormatter(formatter)
    logger.addHandler(handler)
logger.setLevel(logging.INFO)


class InvestmentThesisGenerator:
    """
    Encapsulates the logic for analyzing property/market data and generating
    high-level financial narratives and HTML components.
    """

    def __init__(self):
        # LLM calls route through lib.llm_utils.call_llm_with_retry()
        pass

    def _clean_and_validate_html(self, html_string: str | None, section_name: str) -> str:
        """Parses and cleans HTML output to fix common structure errors."""
        if not html_string or not html_string.strip():
            return ""
        try:
            soup = BeautifulSoup(html_string, 'html.parser')
            return str(soup.prettify())
        except Exception as e:
            logger.error(f"Failed to clean HTML for {section_name}: {e}")
            return html_string

    def _run_market_tribunal_analysis(self, dev_name: str, source_payload: dict, inventory: dict, aggregates: dict, market_context: str) -> dict:
        """
        Uses Raw REST request to Vertex AI to determine the Market Regime.
        """
        logger.info(f"--- Running Market Tribunal Analysis for {dev_name} ---")

        tribunal_prompt = f"""
        Act as a Private Equity Analyst.
        
        TARGET ASSET:
        - Name: {dev_name}
        - Type: {source_payload.get('property_type')}
        - Location: {source_payload.get('city')}
        - Sales Status: {inventory.get('sold_count')}/{inventory.get('total_units')} units sold.
        - Price Range: {aggregates.get('price_usd_range_display')}.
    
        PRELIMINARY CONTEXT:
        {market_context}
    
        INSTRUCTIONS:
        1. Use the 'google_search' tool to verify current market rates (USD/MXN, Mortgage Rates).
        2. ANALYZE: Determine if the market is in GROWTH, VALUE, or YIELD regime.
        3. OUTPUT: Return strictly the JSON object defined below.
        
        REQUIRED JSON STRUCTURE:
        {{
            "market_regime": "growth/value/yield",
            "investment_confidence_tier": "Opportunistic/Strategic/Premier",
            "executive_summary": "Summary text.",
            "macro_stat_1_label": "Metric Name", "macro_stat_1_value": "Value", "macro_stat_1_context": "Implication",
            "macro_stat_2_label": "Metric Name", "macro_stat_2_value": "Value", "macro_stat_2_context": "Implication",
            "bull_point_1_title": "Arg 1", "bull_point_1_detail": "Detail",
            "bull_point_2_title": "Arg 2", "bull_point_2_detail": "Detail",
            "bear_risk_headline": "Risk Name", "bear_risk_detail": "Detail",
            "honest_angle": "Nuanced truth."
        }}
        """

        try:
            # --- RAW REQUEST LOGIC (Vertex AI REST) ---
            import google.auth
            from google.auth.transport.requests import Request as AuthRequest

            SCOPES = ['https://www.googleapis.com/auth/cloud-platform']
            credentials, project = google.auth.default(scopes=SCOPES)
            if not credentials.valid:
                credentials.refresh(AuthRequest())
            
            auth_token = getattr(credentials, 'token', None) or getattr(credentials, 'id_token', None)
            if not auth_token:
                 raise ValueError("Could not generate valid Access/ID Token.")

            location = "us-central1"
            project_id = os.getenv("GOOGLE_CLOUD_PROJECT_ID") or project
            model_id = GEMINI_PRO_MODEL
            url = f"https://{location}-aiplatform.googleapis.com/v1beta1/projects/{project_id}/locations/{location}/publishers/google/models/{model_id}:generateContent"

            payload = {
                "contents": [{"role": "user", "parts": [{"text": tribunal_prompt}]}],
                "tools": [{"google_search": {}}],
                "generationConfig": {"temperature": 0.2}
            }

            headers = {"Authorization": f"Bearer {auth_token}", "Content-Type": "application/json"}
            
            logger.info(f"Sending RAW REST request to {model_id}...")
            response = requests.post(url, headers=headers, json=payload, timeout=90)

            if response.status_code == 200:
                res_json = response.json()
                candidates = res_json.get('candidates', [])
                if not candidates: raise ValueError("Empty candidates list")

                parts = candidates[0].get('content', {}).get('parts', [])
                raw_text = "".join([p.get('text', '') for p in parts])
                
                # --- CLEANING ---
                clean_text = raw_text.replace("```json", "").replace("```", "").strip()
                clean_text = re.sub(r'\[\d+(?:,\s*\d+)*\]', '', clean_text) # Remove citation indices

                try:
                    return json.loads(clean_text)
                except json.JSONDecodeError:
                    # Regex fallback
                    json_match = re.search(r'(\{[\s\S]*\})', clean_text)
                    if json_match:
                        return json.loads(json_match.group(1))
                    raise ValueError("No valid JSON structure found.")
            else:
                logger.error(f"Vertex API Error {response.status_code}: {response.text}")
                raise ValueError(f"API Error {response.status_code}")

        except Exception as e:
            logger.error(f"Tribunal Analysis Failed: {e}. Falling back to standard LLM.")
            # Fallback
            try:
                fallback_str = call_llm_with_retry(
                    tribunal_prompt, max_tokens=1024, model=TOGETHER_LLM_MODEL, json_mode=True
                )
                return json.loads(fallback_str or '{}')
            except:
                return {
                    "market_regime": "value",
                    "investment_confidence_tier": "Opportunistic",
                    "executive_summary": "Data verification failed.",
                    "honest_angle": "Conservative approach.",
                    "bear_risk_detail": "Standard market risks."
                }

    def _render_thesis_html(self, grounding_data: dict) -> str:
        """
        Populates the HTML archetype templates based on the market regime.
        """
        THESIS_ARCHETYPES = {
            "growth": """
                    <div style="background-color: #f0fdf4; border-left: 4px solid #16a34a; padding: 20px; margin-bottom: 30px; border-radius: 4px;">
                        <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:10px;">
                            <h4 style="margin:0; color: #14532d; font-size: 1.1em; flex:1;">🚀 Executive Summary: Momentum & Scale</h4>
                            <span style="background:#16a34a; color:#fff; padding:4px 12px; border-radius:12px; font-size:0.75em; font-weight:bold; white-space:nowrap; margin-left:10px;">{tier_badge}</span>
                        </div>
                        <p style="color: #374151; margin-bottom: 0; line-height: 1.6;">{executive_summary_text}</p>
                    </div>
    
                    <div style="margin-bottom: 30px;">
                        <h4 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 10px; margin-bottom: 15px;">📊 Key Market Fundamentals</h4>
                        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px;">
                            <div style="background: #f9fafb; padding: 15px; border-radius: 6px; border: 1px solid #e5e7eb;">
                                <strong style="color: #1f2937; font-size: 0.85em; text-transform:uppercase; letter-spacing:0.05em; display:block; margin-bottom:4px;">{macro_stat_1_label}</strong>
                                <span style="color: #111827; font-size: 1.4em; font-weight:bold; display:block; margin-bottom:5px;">{macro_stat_1_value}</span>
                                <span style="color: #4b5563; font-size: 0.85em; line-height:1.4; display:block; border-top:1px solid #e5e7eb; padding-top:5px;">{macro_stat_1_context}</span>
                            </div>
                            <div style="background: #f9fafb; padding: 15px; border-radius: 6px; border: 1px solid #e5e7eb;">
                                <strong style="color: #1f2937; font-size: 0.85em; text-transform:uppercase; letter-spacing:0.05em; display:block; margin-bottom:4px;">{macro_stat_2_label}</strong>
                                <span style="color: #111827; font-size: 1.4em; font-weight:bold; display:block; margin-bottom:5px;">{macro_stat_2_value}</span>
                                <span style="color: #4b5563; font-size: 0.85em; line-height:1.4; display:block; border-top:1px solid #e5e7eb; padding-top:5px;">{macro_stat_2_context}</span>
                            </div>
                        </div>
                    </div>
    
                    <div style="margin-bottom: 30px;">
                        <h4 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 10px; margin-bottom: 15px;">📈 The Bull Case (Growth Strategy)</h4>
                        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 15px;">
                             <div style="background: #fff; border: 1px solid #e5e7eb; padding: 15px; border-radius: 6px;">
                                <strong style="color: #111827; display: block; margin-bottom:5px;">{bull_point_1_title}</strong>
                                <span style="font-size: 0.9em; color: #6b7280;">{bull_point_1_detail}</span>
                            </div>
                            <div style="background: #fff; border: 1px solid #e5e7eb; padding: 15px; border-radius: 6px;">
                                <strong style="color: #111827; display: block; margin-bottom:5px;">{bull_point_2_title}</strong>
                                <span style="font-size: 0.9em; color: #6b7280;">{bull_point_2_detail}</span>
                            </div>
                        </div>
                    </div>
    
                    <div style="margin-bottom: 20px;">
                        <h4 style="color: #111827; margin-bottom: 10px;">⚠️ The Bear Case (Risk Assessment)</h4>
                        <p style="color: #4b5563; line-height: 1.6;"><strong>Primary Headwind:</strong> {bear_risk_headline}<br><strong>Analysis:</strong> {bear_risk_detail}</p>
                    </div>
                    """,
            "value": """
                    <div style="background-color: #fff1f2; border-left: 4px solid #e11d48; padding: 20px; margin-bottom: 30px; border-radius: 4px;">
                        <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:10px;">
                            <h4 style="margin:0; color: #9f1239; font-size: 1.1em; flex:1;">⚖️ Executive Summary: The Contrarian Entry</h4>
                            <span style="background:#e11d48; color:#fff; padding:4px 12px; border-radius:12px; font-size:0.75em; font-weight:bold; white-space:nowrap; margin-left:10px;">{tier_badge}</span>
                        </div>
                        <p style="color: #374151; margin-bottom: 0; line-height: 1.6;">{executive_summary_text}</p>
                    </div>
    
                    <div style="margin-bottom: 30px;">
                        <h4 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 10px; margin-bottom: 15px;">📊 Key Market Fundamentals</h4>
                        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px;">
                            <div style="background: #f9fafb; padding: 15px; border-radius: 6px; border: 1px solid #e5e7eb;">
                                <strong style="color: #1f2937; font-size: 0.85em; text-transform:uppercase; letter-spacing:0.05em; display:block; margin-bottom:4px;">{macro_stat_1_label}</strong>
                                <span style="color: #111827; font-size: 1.4em; font-weight:bold; display:block; margin-bottom:5px;">{macro_stat_1_value}</span>
                                <span style="color: #4b5563; font-size: 0.85em; line-height:1.4; display:block; border-top:1px solid #e5e7eb; padding-top:5px;">{macro_stat_1_context}</span>
                            </div>
                            <div style="background: #f9fafb; padding: 15px; border-radius: 6px; border: 1px solid #e5e7eb;">
                                <strong style="color: #1f2937; font-size: 0.85em; text-transform:uppercase; letter-spacing:0.05em; display:block; margin-bottom:4px;">{macro_stat_2_label}</strong>
                                <span style="color: #111827; font-size: 1.4em; font-weight:bold; display:block; margin-bottom:5px;">{macro_stat_2_value}</span>
                                <span style="color: #4b5563; font-size: 0.85em; line-height:1.4; display:block; border-top:1px solid #e5e7eb; padding-top:5px;">{macro_stat_2_context}</span>
                            </div>
                        </div>
                    </div>
    
                    <div style="margin-bottom: 30px;">
                        <h4 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 10px; margin-bottom: 15px;">📉 The Value Thesis (Why Buy?)</h4>
                        <p style="color: #4b5563; line-height: 1.6; margin-bottom: 15px;">
                            The market correction provides a strategic entry window for liquidity-rich investors.
                        </p>
                        <ul style="color: #4b5563; line-height: 1.6; list-style-type: disc; padding-left: 20px;">
                            <li style="margin-bottom: 10px;"><strong>{bull_point_1_title}:</strong> {bull_point_1_detail}</li>
                            <li style="margin-bottom: 10px;"><strong>{bull_point_2_title}:</strong> {bull_point_2_detail}</li>
                        </ul>
                    </div>
    
                    <div style="margin-bottom: 20px;">
                        <h4 style="color: #111827; margin-bottom: 10px;">⚠️ The Bear Case (Why Wait?)</h4>
                        <p style="color: #4b5563; line-height: 1.6;"><strong>Market Reality:</strong> {bear_risk_headline}<br><strong>Analysis:</strong> {bear_risk_detail}</p>
                    </div>
                    """,
            "yield": """
                    <div style="background-color: #eff6ff; border-left: 4px solid #3b82f6; padding: 20px; margin-bottom: 30px; border-radius: 4px;">
                         <div style="display:flex; justify-content:space-between; align-items:flex-start; margin-bottom:10px;">
                            <h4 style="margin:0; color: #1e40af; font-size: 1.1em; flex:1;">💰 Executive Summary: Cash Flow Fundamentals</h4>
                            <span style="background:#3b82f6; color:#fff; padding:4px 12px; border-radius:12px; font-size:0.75em; font-weight:bold; white-space:nowrap; margin-left:10px;">{tier_badge}</span>
                        </div>
                        <p style="color: #374151; margin-bottom: 0; line-height: 1.6;">{executive_summary_text}</p>
                    </div>
    
                    <div style="margin-bottom: 30px;">
                        <h4 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 10px; margin-bottom: 15px;">📊 Key Market Fundamentals</h4>
                        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 15px;">
                            <div style="background: #f9fafb; padding: 15px; border-radius: 6px; border: 1px solid #e5e7eb;">
                                <strong style="color: #1f2937; font-size: 0.85em; text-transform:uppercase; letter-spacing:0.05em; display:block; margin-bottom:4px;">{macro_stat_1_label}</strong>
                                <span style="color: #111827; font-size: 1.4em; font-weight:bold; display:block; margin-bottom:5px;">{macro_stat_1_value}</span>
                                <span style="color: #4b5563; font-size: 0.85em; line-height:1.4; display:block; border-top:1px solid #e5e7eb; padding-top:5px;">{macro_stat_1_context}</span>
                            </div>
                            <div style="background: #f9fafb; padding: 15px; border-radius: 6px; border: 1px solid #e5e7eb;">
                                <strong style="color: #1f2937; font-size: 0.85em; text-transform:uppercase; letter-spacing:0.05em; display:block; margin-bottom:4px;">{macro_stat_2_label}</strong>
                                <span style="color: #111827; font-size: 1.4em; font-weight:bold; display:block; margin-bottom:5px;">{macro_stat_2_value}</span>
                                <span style="color: #4b5563; font-size: 0.85em; line-height:1.4; display:block; border-top:1px solid #e5e7eb; padding-top:5px;">{macro_stat_2_context}</span>
                            </div>
                        </div>
                    </div>
    
                    <div style="margin-bottom: 30px;">
                        <h4 style="color: #111827; border-bottom: 1px solid #e5e7eb; padding-bottom: 10px; margin-bottom: 15px;">📊 The Income Engine (The Bull Case)</h4>
                        <div style="display: flex; gap: 20px; flex-wrap: wrap;">
                            <div style="flex: 1; min-width: 200px; background: #f9fafb; padding: 15px; border-radius: 6px;">
                                 <strong style="color: #1f2937;">{bull_point_1_title}</strong><br>
                                 <span style="color: #6b7280; font-size: 0.9em;">{bull_point_1_detail}</span>
                            </div>
                            <div style="flex: 1; min-width: 200px; background: #f9fafb; padding: 15px; border-radius: 6px;">
                                 <strong style="color: #1f2937;">{bull_point_2_title}</strong><br>
                                 <span style="color: #6b7280; font-size: 0.9em;">{bull_point_2_detail}</span>
                            </div>
                        </div>
                    </div>
                    <div style="margin-bottom: 20px;">
                        <h4 style="color: #111827; margin-bottom: 10px;">⚠️ The Bear Case (Risk Assessment)</h4>
                        <p style="color: #4b5563; line-height: 1.6;"><strong>Primary Risk:</strong> {bear_risk_headline}<br><strong>Analysis:</strong> {bear_risk_detail}</p>
                    </div>
                    """
        }

        selected_key = grounding_data.get("market_regime", "value").lower()
        if selected_key not in THESIS_ARCHETYPES:
            selected_key = "value"
        
        html_template = THESIS_ARCHETYPES[selected_key]

        return html_template.format(
            tier_badge=grounding_data.get("investment_confidence_tier", "Strategic"),
            executive_summary_text=grounding_data.get("executive_summary", "Analysis pending."),
            macro_stat_1_label=grounding_data.get("macro_stat_1_label", "Global Metric"),
            macro_stat_1_value=grounding_data.get("macro_stat_1_value", "Pending"),
            macro_stat_1_context=grounding_data.get("macro_stat_1_context", "Context unavailable."),
            macro_stat_2_label=grounding_data.get("macro_stat_2_label", "Local Metric"),
            macro_stat_2_value=grounding_data.get("macro_stat_2_value", "Pending"),
            macro_stat_2_context=grounding_data.get("macro_stat_2_context", "Context unavailable."),
            bull_point_1_title=grounding_data.get("bull_point_1_title", "Growth Potential"),
            bull_point_1_detail=grounding_data.get("bull_point_1_detail", "Strong fundamentals."),
            bull_point_2_title=grounding_data.get("bull_point_2_title", "Asset Quality"),
            bull_point_2_detail=grounding_data.get("bull_point_2_detail", "High demand features."),
            bear_risk_headline=grounding_data.get("bear_risk_headline", "Market Volatility"),
            bear_risk_detail=grounding_data.get("bear_risk_detail", "General economic shifts.")
        )

    def _run_red_team_critique(self, investment_thesis_html: str) -> str:
        """
        Acts as a 'Risk Manager' to audit the generated thesis for 'bullshit',
        hallucinations, and logical contradictions.
        """
        logger.info("--- Running Red Team / Bullshit Detector on Thesis ---")
    
        critique_prompt = f"""
        You are a skeptical Risk Manager at a Hedge Fund.
        Review the following Investment Thesis generated by a junior analyst.

        YOUR GOAL: Detect "Economic Hallucinations" and Logical Contradictions.

        THE LOGIC CHECKLIST (Mental Model):
        1. **Currency:** Does the thesis claim a Strong Peso is "good for foreign buyers"? (FALSE. It reduces purchasing power. Flag this.)
        2. **Velocity:** Does the thesis claim "High Demand" or "Selling Fast" when the inventory data shows <20% sold? (FALSE. Flag this.)
        3. **Rates:** Does the thesis imply US Mortgage rates directly apply to Mexican loans? (FALSE. Flag this.)

        THE THESIS TO REVIEW:
        {investment_thesis_html}

        INSTRUCTIONS:
        - If you find any of the logical errors above, REWRITE the section to be factually accurate and risk-aware.
        - If the thesis is solid and aligns with economic principles, return exactly the string "APPROVED".
        """
    
        critiqued_content = call_llm_with_retry(critique_prompt, max_tokens=4096, model=GEMINI_PRO_MODEL)
    
        if "APPROVED" in critiqued_content and len(critiqued_content) < 100:
            return investment_thesis_html
    
        logger.warning("Red Team rewrote the thesis to remove logic errors.")
        return critiqued_content

    def generate_buyer_summary(self, dev_name: str, thesis_html: str, grounding_data: dict, strategy_statement: dict) -> str:
        """
        Generates a simplified, buyer-friendly summary of the deep dive thesis.
        """
        logger.info("Generating buyer-friendly investment summary...")
        
        core_id = strategy_statement.get('core_identity', 'Luxury Real Estate')
        prime_theme = strategy_statement.get('primary_theme', 'Investment Potential')

        summary_vars = {
            "investment_thesis_html": thesis_html,
            "strategic_brief_json": json.dumps(grounding_data, indent=2),
            "development_name": dev_name,
            "mitigant_strength": "High",
            "core_identity": core_id,
            "primary_theme": prime_theme
        }

        raw_summary_html = call_llm_with_retry(
            prompts.prompt_summarize_investment_thesis_for_buyers.format(**summary_vars),
            max_tokens=1024, model=TOGETHER_LLM_MODEL
        )
        
        return self._clean_and_validate_html(raw_summary_html, "Investment Summary")

    def run(self, dev_name: str, source_payload: dict, inventory: dict, aggregates: dict, market_context: str, strategy_statement: dict) -> dict:
        """
        Main entry point for generating the investment thesis.
        
        Args:
            dev_name: Name of the development.
            source_payload: Original listing payload (for city, type).
            inventory: Calculated inventory stats.
            aggregates: Calculated price aggregates.
            market_context: Raw text block of market stats (fetched externally).
            strategy_statement: The brand strategy dictionary.

        Returns:
            Dictionary containing:
            - investment_thesis_html (str)
            - investment_summary_html (str)
            - grounding_data (dict) - The Tribunal's JSON analysis
        """
        # 1. Analyze Market & Data
        grounding_data = self._run_market_tribunal_analysis(
            dev_name, source_payload, inventory, aggregates, market_context
        )

        # 2. Render HTML Archetype
        raw_thesis_html = self._render_thesis_html(grounding_data)

        # 3. Red Team Critique
        final_thesis_html = self._run_red_team_critique(raw_thesis_html)

        # 4. Generate Buyer Summary
        summary_html = self.generate_buyer_summary(
            dev_name, final_thesis_html, grounding_data, strategy_statement
        )

        return {
            "investment_thesis_html": final_thesis_html,
            "investment_summary_html": summary_html,
            "grounding_data": grounding_data
        }

# --- END OF FILE investment_thesis_generator.py ---
