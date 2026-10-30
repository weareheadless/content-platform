# --- START OF FILE seo_listings_sync.py (VERSION 14.2 - VISUAL CORTEX) ---

"""
SEO-Optimized Listing Synchronizer (Orchestrator)

Version: 14.2.0 - "Visual Cortex"

This script is the main orchestrator for the listing generation process. It
manages the primary workflow, gathers data, defines strategy, and calls
specialized modules to generate content. This version introduces visual
intelligence by analyzing property imagery to create more descriptive and
grounded copy.
"""
from dotenv import load_dotenv
load_dotenv() # Load environment variables first

import sys
from pathlib import Path
# Ensure project root is on sys.path for direct execution
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

import diskcache
import os
import argparse
import logging
import uuid
import json
import time
from datetime import datetime
import requests
import re
import math
import urllib.parse
import random

from typing import Any
try:
    from qdrant_client import QdrantClient, models
except ImportError:  # Source-only MCP listing completion does not query Qdrant.
    QdrantClient = Any
    models = None
from bs4 import BeautifulSoup
# --- Utility Imports from this project ---
from lib.llm_utils import get_embedding, call_llm_with_retry
from lib.exchange_rate_manager import get_exchange_rate
from lib.shared_quota import GeminiVisionQuotaManager, BaseQuotaManager
from lib.table_builder import build_inventory_table, build_json_ld
from dateutil.parser import parse, ParserError
# --- Modular Imports for Logic and Content ---
import lib.prompts as prompts
from pipeline.geospatial_agent import (
    get_coords_from_Maps_url,
    geocode_address,
    get_coords_from_places_api,
    get_address_from_coords,
    discover_and_write_neighborhood_section,
    get_complete_address
)


# --- Configuration & Constants ---
SCRIPT_VERSION = "14.2.0" # Version updated

# --- ROBUST LOGGING SETUP ---
# Get a specific logger for this application
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
# Prevent messages from being propagated to the root logger
logger.propagate = False
# If no handlers are configured, add a handler to output to the console
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')
    handler.setFormatter(formatter)
    logger.addHandler(handler)
# --- END LOGGING SETUP ---


# --- Qdrant & Provider Configuration ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
# LLM_TEXT_MODEL: primary model; falls back to legacy TOGETHER_LLM_MODEL for backward compat
LLM_TEXT_MODEL = os.getenv("LLM_TEXT_MODEL") or os.getenv("TOGETHER_LLM_MODEL", "deepseek/deepseek-v4.1-flash-1017")
LLM_SECONDARY_MODEL = os.getenv("GEMINI_PRO_MODEL", "deepseek/deepseek-v4.1-flash-1017")
OPENAI_EMBEDDING_MODEL_GUIDE = "text-embedding-ada-002"
GOOGLE_GEOCODING_API_KEY = os.getenv("GOOGLE_GEOCODING_API_KEY")


# --- Collection Names ---
DEV_KNOWLEDGE_COLLECTION = "rivieramaya-reai"
MARKET_GUIDE_COLLECTION = "rivieramaya-guide"
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"

# --- UUID Namespace ---
SEO_LISTING_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.seolisting')

STANDARD_CARD_STYLE = (
    "font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; "
    "font-size: 16px; "
    "line-height: 1.6; "
    "color: #2d3748; "        # A dark, professional grey
    "background-color: #ffffff; "
    "padding: 25px; "
    "border-radius: 8px; "
    "border: 1px solid #e2e8f0; "
    "margin-bottom: 2em;"
)

USER_FACING_TYPE_TO_SCHEMA_MAP = {
    # Schema Type: Apartment
    "condo": "Apartment", "condominium": "Apartment", "depto": "Apartment",
    "departamento": "Apartment", "apartment": "Apartment", "appt": "Apartment",
    "penthouse": "Apartment", "ph": "Apartment", "studio": "Apartment",
    "estudio": "Apartment", "loft": "Apartment",

    # Schema Type: House
    "house": "House", "casa": "House", "villa": "House", "townhouse": "House",

    # Schema Type: Landform (for land)
    "land": "Landform", "terreno": "Landform", "lote": "Landform",

    # --- NEW MAPPINGS FOR COMMERCIAL UNITS ---
    "local": "Store", "commercial": "Store", "oficina": "Store", "store": "Store",

    # Default/Generic
    "residence": "Residence", "residencia": "Residence", "development": "Residence",
    "default": "Residence"
}

def get_schema_type_from_user_type(user_type_string: str | None) -> str:
    """
    Takes a user-facing property type and returns the corresponding schema.org type.
    """
    if not user_type_string or not isinstance(user_type_string, str):
        return "Residence"
    normalized_key = user_type_string.lower().strip()
    return USER_FACING_TYPE_TO_SCHEMA_MAP.get(normalized_key, "Residence")


# --- Writing Style Configuration ---
WRITING_TONES = {
    "sharp_investor": "Your tone is sharp, direct, and data-driven, like an analyst's brief from The Wall Street Journal. Focus on ROI, strategic advantage, and market positioning. Use concise, powerful language.",
    "aspirational_lifestyle": "Your tone is evocative, aspirational, and exclusive, like a feature in a luxury travel magazine. Focus on the feeling, the experience, and the unique lifestyle the property enables. Appeal to desire and prestige.",
    "minimalist_architect": "Your tone is clean, precise, and sophisticated, inspired by architectural design journals. Focus on materials, light, space, and the 'less is more' philosophy. Let the design and location speak for themselves.",
    "warm_storyteller": "Your tone is warm, personal, and narrative-driven. Tell the human story of the property. Who is it for? A family, an adventurer, a creative? Make it feel like a personal recommendation from a trusted local expert."
}

TONE_STRATEGIES = {
    "Condo": ["sharp_investor", "aspirational_lifestyle", "minimalist_architect"],
    "House": ["aspirational_lifestyle", "warm_storyteller", "minimalist_architect"],
    "Land": ["sharp_investor"],
    "Development": ["sharp_investor", "minimalist_architect"],
    "Commercial": ["sharp_investor"],
    "default": ["sharp_investor", "aspirational_lifestyle"]
}


# --- Utility & Data Formatting Functions ---
def generate_descriptive_typology_name(original_name: str, units_in_group: list[dict]) -> str:
    """
    Generates a high-quality, descriptive display name for a typology group,
    while leaving the cryptic grouping key intact if needed for backend logic.

    Args:
        original_name: The canonical name used for grouping (e.g., "A", "PH-1").
        units_in_group: The list of unit dictionaries belonging to this group.

    Returns:
        A user-friendly and SEO-optimized display name.
    """
    if not units_in_group:
        return original_name.title()

    # --- Step 1: Check if the original name is already descriptive ---
    # Heuristic: If it has more than one word or is longer than 5 characters,
    # it's likely a meaningful name like "Garden Villa" or "Penthouse".
    if len(original_name.split()) > 1 or len(original_name) > 5:
        return original_name.title()

    # --- Step 2: If the name is cryptic, generate a better one from unit data ---
    # We can safely inspect the first unit, as they are all in the same group.
    representative_unit = units_in_group[0]

    beds = None
    prop_type = str(representative_unit.get('property_type', "") or "").strip()

    try:
        beds_val = representative_unit.get('bedrooms')
        if beds_val is not None and str(beds_val).strip() != "":
            beds = int(float(beds_val))
    except (ValueError, TypeError):
        pass # Beds remains None

    # --- Step 3: Construct the new, descriptive name ---
    if beds is not None and prop_type:
        if beds == 0:
            return "Studio"
        # This creates the ideal name, e.g., "2-Bedroom Condo"
        return f"{beds}-Bedroom {prop_type.title()}"
    elif prop_type:
        # Fallback if no bedroom data is found
        return prop_type.title()

    # --- Step 4: Final fallback ---
    # If all else fails, use the original name but cleaned up.
    return original_name.title()



def smart_merge_payloads(source: dict, destination: dict) -> dict:
    """
    Intelligently merges the source-of-truth payload with the existing SEO payload,
    explicitly protecting fields that are managed by other scripts to prevent erasure.
    Version 5.2 - Added listing_type protection
    """
    if not source:
        return destination or {}
    if not destination:
        return source

    # These fields are exclusively written to by image_processor.py OR standalone_enricher.py
    PROTECTED_FIELDS = [
        "developer_name",
        "inventory_analysis_summary",
        "images",
        "visual_intelligence_summary",
        "amenity_showcase_images",
        "image_count",
        "amenities_list",
        "last_image_sync_timestamp",
        "webflow_item_id",
        "human_enrichment_rules",
        "video_tour_url",
        "master_plan_url",
        "finishes_list_url",
        "technical_specs_url",
        "developer_profile_url",
        "financing_plan_url",
        "price_list_url",
        "price_list_url_2",
        "price_list_url_3",
        "price_list_url_4",
        "bedrooms",
        "size_m2_min",
        "size_m2_max",
        "brochure_url",
        "availability_map_url",
        "unit_prices", 
        "q_price_usd_min", "q_price_usd_max",
        "q_price_mxn_min", "q_price_mxn_max",
        "q_price_cad_min", "q_price_cad_max",
        "q_price_eur_min", "q_price_eur_max",
        "default_price_min", "default_price_max",
        "price_usd_range_display", 
        "price_mxn_range_display",
        "price_cad_range_display",
        "price_eur_range_display",
        # --- NEW PROTECTION ---
        "listing_type" 
        # ----------------------
    ]

    merged = destination.copy()

    for key, value in source.items():
        if key in PROTECTED_FIELDS:
            if key in destination:
                pass
            continue 
        merged[key] = value

    source_bedrooms = source.get('bedrooms')
    if source_bedrooms and isinstance(source_bedrooms, list) and len(source_bedrooms) > 0:
        if not merged.get('bedrooms'):
            logger.warning(f"Restoring 'bedrooms' data {source_bedrooms} from source of truth.")
            merged['bedrooms'] = source_bedrooms

    return merged


def _clean_and_validate_html(html_string: str | None, dev_name: str, section_name: str, apply_wrapper: bool = False) -> str:
    """
    Parses/cleans HTML from LLM.
    1. Fixes Markdown bold (**text** -> <strong>text</strong>).
    2. Closes broken tags.
    3. Prevents double-boxing by stripping existing outer divs.
    4. Optionally wraps in the STANDARD_CARD_STYLE.
    """
    if not html_string or not html_string.strip():
        # Only log warning if it's not the developer details (which can be empty)
        if section_name != "Developer Profile":
            logger.warning(f"Received empty HTML content for '{dev_name}' - Section: {section_name}.")
        return ""
    
    try:
        # 1. Regex Fix for Markdown Bold
        html_string = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html_string)
        
        # 2. Parse with BeautifulSoup
        soup = BeautifulSoup(html_string, 'html.parser')
        
        # --- FIX FOR DOUBLE FRAMING ---
        if apply_wrapper:
            # If the LLM returned content wrapped in top-level <div> tags, unwrap them.
            # This strips the inner container/border so the content flows purely into our STANDARD_CARD_STYLE.
            for div in soup.find_all("div", recursive=False):
                div.unwrap()
            
            # Additionally, strip any 'style' attributes from the remaining top-level tags 
            # (like <p> or <h3>) to ensure they don't carry conflicting borders/margins.
            for tag in soup.find_all(recursive=False):
                if tag.has_attr('style'):
                    del tag['style']

        clean_html = str(soup.prettify())
        
        # 3. Apply Standard Wrapper if requested
        if apply_wrapper:
            return f'<div style="{STANDARD_CARD_STYLE}">{clean_html}</div>'
            
        return clean_html

    except Exception as e:
        logger.error(f"CRITICAL: Failed to clean HTML for '{dev_name}' - Section: {section_name}. Error: {e}")
        # Even on error, try to return the raw string wrapped so it looks okay-ish
        if apply_wrapper:
             return f'<div style="{STANDARD_CARD_STYLE}">{html_string}</div>'
        return html_string


def summarize_visual_intelligence(detailed_images: list) -> dict | None:
    """
    Analyzes and summarizes visual data from image analysis to create a structured
    briefing on the property's aesthetics.
    """
    if not detailed_images:
        logger.warning("[Visual Summarizer] Input 'detailed_images' is empty. Skipping.")
        return None

    high_quality_images = [img for img in detailed_images if isinstance(img, dict) and img.get('quality_score', 0) > 70]
    logger.info(f"[Visual Summarizer] Found {len(high_quality_images)} images with quality score > 70.")
    if not high_quality_images:
        logger.warning("[Visual Summarizer] No high-quality images found. Visual analysis cannot proceed.")
        return None

    # --- Keyword Sets for Extraction ---
    FEATURE_KEYWORDS = {"pool", "gym", "terrace", "kitchen island", "plunge pool", "pergola", "waterfall", "coworking", "lounge", "rooftop", "lobby", "spa"}
    MATERIAL_KEYWORDS = {"wood", "concrete", "stone", "glass", "travertine", "plaster", "marble", "steel"}
    STYLE_KEYWORDS = {"modern", "luxury", "minimalist", "tropical", "industrial", "bohemian", "wabi-sabi"}

    # --- Data Aggregation ---
    identified_features = set()
    identified_materials = set()
    identified_styles = set()
    aesthetic_snippets = []

    for img in high_quality_images:
        vision_data = img.get('vision_analysis', {})
        reasoning = ""
        if vision_data:
            reasoning = vision_data.get('reasoning') or vision_data.get('aesthetic_reasoning') or ""
        if reasoning:
            aesthetic_snippets.append(reasoning)

        all_tags = set(tag.lower() for tag in img.get('tags', []))
        if reasoning:
            for word in reasoning.lower().replace(',', ' ').replace('.', ' ').split():
                all_tags.add(word)

        for tag in all_tags:
            if tag in FEATURE_KEYWORDS: identified_features.add(tag.capitalize())
            if tag in MATERIAL_KEYWORDS: identified_materials.add(tag.capitalize())
            if tag in STYLE_KEYWORDS: identified_styles.add(tag.capitalize())

    logger.info(f"[Visual Summarizer] Extracted {len(aesthetic_snippets)} aesthetic reasoning snippets.")
    if not aesthetic_snippets:
        logger.warning("[Visual Summarizer] Analysis ran, but no 'aesthetic_reasoning' snippets were found in high-quality images.")
        return None

    # --- LLM Synthesis Step ---
    try:
        synthesis_prompt = prompts.prompt_summarize_visual_aesthetics.format(
            aesthetic_reasoning_snippets="\n- ".join(aesthetic_snippets)
        )
        overall_aesthetic = call_llm_with_retry(synthesis_prompt, max_tokens=512, model=LLM_TEXT_MODEL)
        
        if not overall_aesthetic:
            logger.error("[Visual Summarizer] LLM failed to generate a visual aesthetic summary. Returned None.")
            return None
        logger.info("[Visual Summarizer] LLM synthesis successful.")

    except Exception as e:
        logger.error(f"[Visual Summarizer] Error during LLM call for visual aesthetic synthesis: {e}")
        return None

    return {
        "overall_aesthetic": overall_aesthetic.strip(),
        "identified_features": sorted(list(identified_features)),
        "identified_materials": sorted(list(identified_materials)),
        "identified_styles": sorted(list(identified_styles))
    }


def _unit_has_price(unit: dict) -> bool:
    """Checks if a unit dictionary contains any valid, positive price."""
    if not isinstance(unit, dict):
        return False

    # Check 'pricing' dictionary
    pricing_info = unit.get('pricing', {})
    if isinstance(pricing_info, dict):
        for key, value in pricing_info.items():
            if key != 'currency':
                try:
                    if float(value) > 0:
                        return True
                except (ValueError, TypeError):
                    continue

    # Check 'pricing_options' list
    pricing_options = unit.get('pricing_options', [])
    if isinstance(pricing_options, list):
        for option in pricing_options:
            if isinstance(option, dict) and 'price' in option:
                try:
                    if float(option['price']) > 0:
                        return True
                except (ValueError, TypeError):
                    continue
    return False


def _get_unit_size_m2(unit: dict) -> float | None:
    """
    Safely retrieves the unit size in square meters (m2).
    It prioritizes 'total_m2' but will convert 'total_sqft' if m2 is not available.
    Returns None if no valid size can be found.
    """
    if not isinstance(unit, dict):
        return None

    try:
        # Priority 1: Use total_m2 if it's a valid number
        size_m2 = unit.get('total_m2')
        if size_m2 is not None:
            val = float(size_m2)
            if val > 0:
                return val

        # Priority 2: Fallback to converting total_sqft
        size_sqft = unit.get('total_sqft')
        if size_sqft is not None:
            val = float(size_sqft)
            if val > 0:
                return val * 0.092903  # The conversion factor

    except (ValueError, TypeError):
        # This will catch errors if the value is like "100 sqm" or ""
        return None
    
    return None


def _create_developer_profile_html(developer_details: dict | None) -> tuple[str, str]:
    """
    Analyzes developer details and creates a name string and a factual HTML profile.

    This function is designed to be data-driven and avoid marketing "fluff".
    It conditionally renders sections based on the data available in the payload.

    Args:
        developer_details: A dictionary containing developer info, typically from Qdrant.

    Returns:
        A tuple containing:
        - The developer's name as a clean string (e.g., "DK del Karibe").
        - A formatted HTML string detailing the developer's profile. Returns an
          empty string if no valid data is found.
    """
    if not developer_details or not isinstance(developer_details, dict):
        return "", ""

    developer_name = (developer_details.get("name") or "").strip()
    if not developer_name:
        return "", ""

    # --- STYLING (Consistent with other components) ---
    wrapper_style = "margin-top:2em; padding:20px; border-radius:8px; border:1px solid #e2e8f0; background-color:#f8f9fa;"
    h3_style = "font-size:1.5em; font-weight:600; margin-top:0; margin-bottom:1em; color:#1a202c;"
    p_style = "font-size:1em; line-height:1.6; color:#4a5568; margin-bottom:1.5em;"
    ul_style = "list-style-position:inside; padding-left:0; margin:0;"
    li_style = "margin-bottom:0.5em;"
    strong_style = "font-weight:600; color:#2d3748;"

    html_parts = [f'<div style="{wrapper_style}">']
    html_parts.append(f'<h3 style="{h3_style}">About the Developer: {developer_name}</h3>')

    # Add Reputation Summary if it exists and is a non-empty string
    reputation = developer_details.get("reputation_summary")
    if reputation and isinstance(reputation, str):
        html_parts.append(f'<p style="{p_style}">{reputation}</p>')

    # Extract facts like experience and past projects
    years_exp = developer_details.get("years_of_experience")
    past_projects = developer_details.get("past_projects")

    # Conditionally build a list of key facts
    if (isinstance(years_exp, int) and years_exp > 0) or (past_projects and isinstance(past_projects, list)):
        html_parts.append(f'<ul style="{ul_style}">')
        if isinstance(years_exp, int) and years_exp > 0:
            html_parts.append(f'<li style="{li_style}"><strong style="{strong_style}">Experience:</strong> Over {years_exp} years in the regional market.</li>')

        if past_projects and isinstance(past_projects, list):
            projects_str = ", ".join(filter(None, past_projects))
            html_parts.append(f'<li style="{li_style}"><strong style="{strong_style}">Past Projects:</strong> {projects_str}</li>')

        html_parts.append('</ul>')

    html_parts.append('</div>')

    developer_details_html = "".join(html_parts)

    return developer_name, developer_details_html

def create_confirmed_hoa_html(hoa_fee_value: str | int | float, amenities_list: list, dev_name: str) -> str:
    """
    Takes a confirmed HOA fee and formats it into a clean, user-friendly HTML block,
    explaining the value and what it includes.
    """
    try:
        # Ensure hoa_fee_value is a number for formatting
        fee = int(float(hoa_fee_value))
        if fee <= 0: return ""
    except (ValueError, TypeError):
        logger.warning(f"Invalid hoa_fee_value '{hoa_fee_value}' passed to create_confirmed_hoa_html.")
        return ""

    explanation = "This fee covers the maintenance of all common areas and amenities, preserving the property's value and ensuring a high-quality living experience." # Default explanation
    try:
        # Call LLM to generate a more detailed explanation based on amenities
        hoa_prompt = prompts.prompt_explain_confirmed_hoa_fee.format(
            hoa_fee_value=f"${fee} USD",
            development_name=dev_name,
            property_amenities_json=json.dumps(amenities_list)
        )
        hoa_json_str = call_llm_with_retry(hoa_prompt, max_tokens=512, model=LLM_TEXT_MODEL, json_mode=True)
        if hoa_json_str:
            explanation_data = json.loads(hoa_json_str)
            explanation = explanation_data.get("explanation_text", explanation)
    except Exception as e:
        logger.error(f"An error occurred during confirmed HOA explanation generation: {e}", exc_info=True)
        # Proceed with the default explanation

    # --- STYLING (consistent with other sections) ---
    wrapper_style = "margin-top:2.5em; padding:25px; border-radius:8px; border:1px solid #e2e8f0; background-color:#ffffff;"
    h3_style = "font-size:1.6em; font-weight:600; margin-top:0; margin-bottom:0.5em; color:#1a202c;"
    p_style = "font-size:1em; line-height:1.6; color:#4a5568;"
    disclaimer_style = "font-size:0.9em; color:#718096; font-style:italic; margin-top: 1em;"
    strong_style = "font-weight:600; color:#2d3748;"

    html = [f'<div style="{wrapper_style}">']
    html.append(f'<h3 style="{h3_style}">HOA Fee & Inclusions</h3>')
    html.append(f'<p style="{p_style}">The confirmed monthly HOA (Maintenance) fee for this property is:</p>')
    html.append(f'<p style="font-size:1.5em; font-weight:bold; color:#1a202c; text-align:center; margin: 1em 0;">${fee} USD per month</p>')
    html.append(f'<p style="{p_style}"><strong style="{strong_style}">What This Covers:</strong> {explanation}</p>')
    html.append(f'<p style="{disclaimer_style}"><strong>Note:</strong> The HOA fee is determined by the property administration and is subject to annual review. This fee is essential for preserving the property\'s value and ensuring a high-quality living experience.</p>')
    html.append('</div>')

    return "".join(html)


def create_hoa_estimation_html(hoa_data: dict | None) -> str:
    """
    Takes the structured JSON output from the HOA estimation LLM and formats it
    into a clean, user-friendly HTML block.
    """
    if not hoa_data or not isinstance(hoa_data, dict):
        return ""

    low = hoa_data.get("estimated_hoa_low_usd")
    high = hoa_data.get("estimated_hoa_high_usd")
    reasoning = hoa_data.get("reasoning")

    if not all([isinstance(low, int), isinstance(high, int), reasoning]):
        return "" # Return empty if data is missing or invalid

    # --- STYLING (consistent with other sections) ---
    wrapper_style = "margin-top:2.5em; padding:25px; border-radius:8px; border:1px solid #e2e8f0; background-color:#ffffff;"
    h3_style = "font-size:1.6em; font-weight:600; margin-top:0; margin-bottom:0.5em; color:#1a202c;"
    p_style = "font-size:1em; line-height:1.6; color:#4a5568;"
    disclaimer_style = "font-size:0.9em; color:#718096; font-style:italic; margin-top: 1em;"
    strong_style = "font-weight:600; color:#2d3748;"

    html = [f'<div style="{wrapper_style}">']
    html.append(f'<h3 style="{h3_style}">HOA Fee Estimation</h3>')
    html.append(f'<p style="{p_style}">Based on the amenities and luxury level of this property, the estimated monthly HOA (Maintenance) fee is expected to be in the range of:')
    html.append(f'<p style="font-size:1.5em; font-weight:bold; color:#1a202c; text-align:center; margin: 1em 0;">${low} - ${high} USD per month</p>')
    html.append(f'<p style="{p_style}"><strong style="{strong_style}">Analyst\'s Reasoning:</strong> {reasoning}</p>')
    html.append(f'<p style="{disclaimer_style}"><strong>Disclaimer:</strong> This is a data-driven estimate provided for planning purposes only. The final, official HOA fee will be confirmed by the developer or property administration.</p>')
    html.append('</div>')

    return "".join(html)


def create_closing_costs_html(unit_prices: list, exchange_rate: float, city: str) -> str:
    """
    Generates a clear, interactive, and highly detailed HTML block estimating
    closing costs for a foreign buyer, mirroring the structure of a legal document.

    Version 3.1 - Enhanced Visuals for Clarity
    """
    if not unit_prices or not exchange_rate or exchange_rate <= 0 or not city:
        return ""

    # ... (The calculation logic at the beginning of the function remains identical) ...
    consistency_profile = analyze_data_consistency(unit_prices, threshold=0.9)
    typologies = {}
    for unit in unit_prices:
        if isinstance(unit, dict) and (
                unit.get('_representative_typology')
                or unit.get('availability', '').lower() in ['available', 'disponible']):
            canonical_name = get_canonical_typology(unit, consistency_profile)
            if canonical_name not in typologies:
                typologies[canonical_name] = []
            typologies[canonical_name].append(unit)

    calculated_typologies = []
    for name, units in typologies.items():
        prices_usd = []
        for unit in units:
            if _unit_has_price(unit):
                pricing_options = unit.get('pricing_options', [])
                if isinstance(pricing_options, list):
                    currency = (unit.get('currency') or 'MXN').upper()
                    for option in pricing_options:
                        try:
                            price_val = float(option['price'])
                            if price_val > 0:
                                prices_usd.append(price_val / exchange_rate if currency == 'MXN' else price_val)
                        except (ValueError, TypeError):
                            continue
        if not prices_usd:
            continue

        property_price_usd = min(prices_usd)
        property_price_mxp = property_price_usd * exchange_rate
        
        estimated_appraisal_value_mxp = property_price_mxp * 1.10
        taxable_base_mxp = max(property_price_mxp, estimated_appraisal_value_mxp)
        
        city_lower = city.lower()
        tax_rate = 0.033 if 'cancun' in city_lower or 'puerto morelos' in city_lower else 0.03
        acquisition_tax_mxp = taxable_base_mxp * tax_rate
        
        notary_fee_rate = 0.018 if property_price_mxp <= 2500000 else (0.014 if property_price_mxp <= 6000000 else 0.011)
        notary_fee_base_mxp = property_price_mxp * notary_fee_rate
        total_notary_fees_mxp = notary_fee_base_mxp * 1.16
        
        admin_fees_mxp = estimated_appraisal_value_mxp * 0.0065
        
        notary_and_admin_fees_usd = (total_notary_fees_mxp + admin_fees_mxp) / exchange_rate
        acquisition_tax_usd = acquisition_tax_mxp / exchange_rate

        sre_permit_fee_usd = 1200.00
        bank_establishment_fee_usd = 1000.00
        
        total_one_time_cost_usd = notary_and_admin_fees_usd + acquisition_tax_usd + sre_permit_fee_usd + bank_establishment_fee_usd
        total_percentage = (total_one_time_cost_usd / property_price_usd) * 100 if property_price_usd > 0 else 0

        calculated_typologies.append({
            "name": name, "property_price_usd": property_price_usd, "acquisition_tax_usd": acquisition_tax_usd,
            "notary_and_admin_fees_usd": notary_and_admin_fees_usd, "sre_permit_fee_usd": sre_permit_fee_usd,
            "bank_establishment_fee_usd": bank_establishment_fee_usd, "total_one_time_cost_usd": total_one_time_cost_usd,
            "total_percentage": f"{total_percentage:.1f}"
        })

    if not calculated_typologies:
        return ""

    sorted_typologies = sorted(calculated_typologies, key=lambda x: x['name'])
    default_typology = sorted_typologies[0]

    # --- STYLING (with additions) ---
    wrapper_style = "margin-top:2.5em; padding:25px; border-radius:8px; border:1px solid #e2e8f0; background-color:#f8f9fa;"
    h3_style = "font-size:1.6em; font-weight:600; margin-top:0; margin-bottom:0.5em; color:#1a202c;"
    disclaimer_style = "font-size:0.9em; color:#718096; font-style:italic; margin-bottom:1.5em; padding:15px; background-color:#e9ecef; border-radius:6px;"
    label_style = "display:block; font-weight:600; color:#4a5568; margin-bottom:8px;"
    select_style = "width:100%; padding:12px; border:1px solid #cbd5e0; border-radius:6px; font-size:1.1em; background-color:#fff; margin-bottom:1.5em;"
    ul_style = "list-style: none; padding-left: 0; margin-top: 1em;"
    li_style = "margin-bottom: 0.8em; display: flex; justify-content: space-between; align-items: center; padding-bottom: 0.8em; border-bottom: 1px solid #e2e8f0;"
    strong_style = "font-weight:600; color:#2d3748;"
    p_style = "font-size:1em; line-height:1.6; color:#4a5568; margin:0;"
    sub_header_style = f"font-size:1.1em; {strong_style} margin-top:1.5em;"

    # --- NEW STYLES ---
    total_cost_wrapper_style = "margin-top:2em; text-align:right;"
    total_cost_value_style = "font-size:1.8em; font-weight:bold; color:#c53030;" # A deep, professional red
    recurring_cost_style = "margin-top:2em; padding:15px; background-color:#e9ecef; border-radius:6px;"
    # --- END NEW STYLES ---

    # --- Build HTML ---
    html = [f'<div id="closing-costs-estimator" style="{wrapper_style}">']
    html.append(f'<h3 style="{h3_style}">Estimated Closing Costs & Fideicomiso</h3>')
    html.append(f'<p style="{disclaimer_style}"><strong>Disclaimer:</strong> These are data-driven estimates for planning purposes only. The final calculation (cálculo) and all legal fees are confirmed by your Notary Public (Notario Público) at the time of closing.</p>')
    html.append(f'<label for="typology-cost-selector" style="{label_style}">Select a Unit Type to See a Detailed Estimate:</label>')
    html.append(f'<select id="typology-cost-selector" onchange="updateClosingCostsDisplay()" style="{select_style}">')
    for typology in sorted_typologies:
        data_attributes = (
            f'data-price-usd="{round(typology["property_price_usd"])}"'
            f' data-acq-tax-usd="{round(typology["acquisition_tax_usd"])}"'
            f' data-notary-admin-usd="{round(typology["notary_and_admin_fees_usd"])}"'
            f' data-sre-permit-usd="{round(typology["sre_permit_fee_usd"])}"'
            f' data-bank-fee-usd="{round(typology["bank_establishment_fee_usd"])}"'
            f' data-total-usd="{round(typology["total_one_time_cost_usd"])}"'
            f' data-percentage="{typology["total_percentage"]}"'
        )
        html.append(f'<option value="{typology["name"]}" {data_attributes}>{typology["name"]}</option>')
    html.append('</select>')

    # --- Detailed Display Area ---
    html.append('<div id="closing-costs-display">')
    html.append(f'<p style="{p_style}">Estimate based on a starting price of <strong style="{strong_style}" id="cc-property-price">${round(default_typology["property_price_usd"]):,} USD</strong></p>')
    
    html.append(f'<p style="{sub_header_style}">1. Percentage-Based Costs (Tied to Price):</p>')
    html.append(f'<ul style="{ul_style}">')
    html.append(f'<li style="{li_style}"><span>Acquisition Tax (ISABI):</span> <span id="cc-acq-tax">~${round(default_typology["acquisition_tax_usd"]):,}</span></li>')
    html.append(f'<li style="{li_style}"><span>Notary, Registry & Admin Fees:</span> <span id="cc-notary-admin">~${round(default_typology["notary_and_admin_fees_usd"]):,}</span></li>')
    html.append('</ul>')

    html.append(f'<p style="{sub_header_style}">2. Fideicomiso (Bank Trust) Setup (Flat Fees):</p>')
    html.append(f'<ul style="{ul_style}">')
    html.append(f'<li style="{li_style}"><span>SRE Government Permit:</span> <span id="cc-sre-permit">${round(default_typology["sre_permit_fee_usd"]):,}</span></li>')
    html.append(f'<li style="{li_style}"><span>Bank Establishment Fee:</span> <span id="cc-bank-fee">${round(default_typology["bank_establishment_fee_usd"]):,}</span></li>')
    html.append('</ul>')
    
    # --- [MODIFIED] Total Cost Display ---
    html.append(f'<div style="{total_cost_wrapper_style}">')
    html.append(f'<strong style="{strong_style}">Estimated Total One-Time Cost:</strong><br>')
    html.append(f'<span id="cc-total-cost" style="{total_cost_value_style}">~${round(default_typology["total_one_time_cost_usd"]):,} USD</span><br>')
    html.append(f'<span style="font-size:0.9em; color:#718096; font-weight:normal;">This represents approximately <strong id="cc-percentage">{default_typology["total_percentage"]}%</strong> of the property\'s value.</span>')
    html.append('</div>')
    
    html.append('</div>') # Closes #closing-costs-display

    # --- [MODIFIED] Recurring Cost Display ---
    html.append(f'<div style="{recurring_cost_style}">')
    html.append(f'<p style="{p_style}"><strong style="{strong_style}">Recurring Annual Cost</strong><br>You should also budget for the Annual Fideicomiso Fee of approximately <strong style="color:#c53030;">~$600 USD</strong>, paid to the bank each year to maintain your trust.</p>')
    html.append('</div>')

    html.append('</div>') # Closes main wrapper

    js_script = """
    <script>
        function updateClosingCostsDisplay() {
            const selector = document.getElementById('typology-cost-selector');
            if (!selector) return;
            const selectedOption = selector.options[selector.selectedIndex];
            
            const formatCurrency = (val, prefix = '$') => {
                return prefix + Math.round(parseFloat(val)).toLocaleString('en-US');
            };

            document.getElementById('cc-property-price').innerText = formatCurrency(selectedOption.dataset.priceUsd);
            document.getElementById('cc-acq-tax').innerText = '~' + formatCurrency(selectedOption.dataset.acqTaxUsd);
            document.getElementById('cc-notary-admin').innerText = '~' + formatCurrency(selectedOption.dataset.notaryAdminUsd);
            document.getElementById('cc-sre-permit').innerText = formatCurrency(selectedOption.dataset.srePermitUsd);
            document.getElementById('cc-bank-fee').innerText = formatCurrency(selectedOption.dataset.bankFeeUsd);
            // This line now only targets the number, as the style is embedded
            document.getElementById('cc-total-cost').innerText = '~' + formatCurrency(selectedOption.dataset.totalUsd) + ' USD';
            document.getElementById('cc-percentage').innerText = selectedOption.dataset.percentage + '%';
        }
        // Check if the function is already defined to avoid errors on page reloads/edits
        if (typeof window.updateClosingCostsDisplay !== 'function') {
            window.updateClosingCostsDisplay = updateClosingCostsDisplay;
        }
    </script>
    """
    html.append(js_script)

    return "".join(html)

# NOTE: create_inventory_html_table has been removed.
# Use build_inventory_table from lib.table_builder instead.



def create_financing_plans_html_table(financing_plans: list) -> str:
    """
    Generates a responsive HTML table to display developer financing plans.
    If the input list is empty or invalid, it returns an empty string.
    """
    if not financing_plans or not isinstance(financing_plans, list):
        return ""

    # --- STYLING (MODIFIED FOR WHITE BACKGROUND) ---
    wrapper_style = "overflow-x:auto; -webkit-overflow-scrolling:touch; border-radius:8px; border:1px solid #dee2e6;"
    table_style = "width:100%; min-width:600px; border-collapse:collapse; background-color:#ffffff; color:#212529; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; font-size:16px;"
    th_style = "background-color:#f8f9fa; font-weight:600; padding:15px; text-align:left; border-bottom:2px solid #dee2e6;"
    td_style = "padding:15px; text-align:left; border-bottom:1px solid #dee2e6;"
    strong_style = "font-weight:600; color:#000;"
    # --- END STYLING MODIFICATION ---

    # --- HTML ASSEMBLY ---
    html = [f'<table style="{table_style}">', '<thead>', '<tr>']
    headers = ["Financing Plan", "Down Payment", "During Construction", "On Delivery", "Key Benefits & Terms"]
    for header in headers:
        html.append(f'<th style="{th_style}">{header}</th>')
    html.extend(['</tr>', '</thead>', '<tbody>'])

    for plan in financing_plans:
        if not isinstance(plan, dict):
            continue

        # Helper to format percentage values, showing '—' for null/zero values
        def format_percent(value):
            if value is not None and value > 0:
                return f"{value}%"
            return "—"

        plan_name = plan.get("plan_name", "N/A")
        down_payment = format_percent(plan.get("down_payment_percentage"))
        during_construction = format_percent(plan.get("during_construction_percentage"))
        on_delivery = format_percent(plan.get("on_delivery_percentage"))
        description = plan.get("description", "Details available upon request.")

        html.append('<tr>')
        html.append(f'<td style="{td_style}"><strong style="{strong_style}">{plan_name}</strong></td>')
        html.append(f'<td style="{td_style}">{down_payment}</td>')
        html.append(f'<td style="{td_style}">{during_construction}</td>')
        html.append(f'<td style="{td_style}">{on_delivery}</td>')
        html.append(f'<td style="{td_style}">{description}</td>')
        html.append('</tr>')

    html.extend(['</tbody>', '</table>'])

    table_html = "".join(html)
    return f'<div style="{wrapper_style}">{table_html}</div>'


def generate_seo_listing_id(dev_name: str) -> str:
    return str(uuid.uuid5(SEO_LISTING_NAMESPACE_UUID, dev_name.lower().strip()))


def get_themed_context(
    client: QdrantClient,
    theme: str,
    city: str,
    neighborhood: str,
    config: dict
) -> str:
    """
    Retrieves context using a highly robust, multi-variant search that handles
    ambiguous and inconsistent location metadata.
    Version 4.0 - Comprehensive Variant Generation
    """
    query_text = f"{theme} for {neighborhood} {city}".strip()
    logger.info(f"RAG Search (v4.0): Running themed query '{query_text}' with comprehensive variant matching.")

    vector = get_embedding(query_text, model_name=config["embedding_model"])
    if not vector:
        logger.error(f"RAG Search: Could not generate vector for query: {query_text}")
        return ""

    variations = set()
    if neighborhood:
        variations.add(neighborhood.lower())

    if city and neighborhood:
        variations.add(f"{city.lower()} {neighborhood.lower()}")
        variations.add(f"{neighborhood.lower()}, {city.lower()}")
        if city.lower() in neighborhood.lower():
            base_neighborhood = neighborhood.lower().replace(city.lower(), "").strip()
            if base_neighborhood:
                variations.add(base_neighborhood)

    unique_variations = list(variations) if variations else [neighborhood]
    logger.info(f"Searching for neighborhood variations: {unique_variations}")

    search_filter = models.Filter(
        must=[
            models.FieldCondition(key="city", match=models.MatchValue(value=city))
        ],
        should=[
            models.FieldCondition(key="neighborhood", match=models.MatchAny(any=unique_variations)),
            models.FieldCondition(key="source_type", match=models.MatchValue(value="market_report"))
        ]
    )

    try:
        search_result = client.query_points(
            collection_name=config["guide_collection"],
            query=vector,
            query_filter=search_filter,
            limit=7,
            with_payload=["guide_text"],
            score_threshold=0.35
        )
        
        results = search_result.points
        if not results:
            logger.warning(f"RAG: No results found with multi-variant search. Falling back to city-only.")
            city_only_filter = models.Filter(
                must=[models.FieldCondition(key="city", match=models.MatchValue(value=city))],
                should=[models.FieldCondition(key="source_type", match=models.MatchValue(value="market_report"))]
            )
            search_result = client.query_points(
                collection_name=config["guide_collection"], query=vector, query_filter=city_only_filter, limit=4, with_payload=["guide_text"], score_threshold=0.30
            )
            results = search_result.points

        if not results:
            logger.warning(f"RAG search returned no points for theme '{theme}' in '{city}'.")
            return ""

        unique_texts = []
        seen_texts = set()
        for point in results:
            text = point.payload.get('guide_text', '')
            if text and text not in seen_texts:
                unique_texts.append(text)
                seen_texts.add(text)

        raw_snippets = "\n\n---\n\n".join(unique_texts)
        logger.info(f"-> RAG for theme '{theme}' found {len(unique_texts)} unique snippets using comprehensive variant search.")
        return raw_snippets
        
    except Exception as e:
        logger.error(f"Error during themed RAG search for '{theme}': {e}", exc_info=True)
        return ""


def calculate_listing_aggregates(dev_data: dict) -> dict:
    """
    Calculates aggregate data for a listing, such as price ranges across
    four currencies (USD, MXN, CAD, EUR).
    Version 3.0 - Multi-Currency Support
    """
    # --- Default structure now includes CAD and EUR ---
    default_structure = {
        "price_usd_min": "N/A", "price_usd_max": "N/A", "price_mxn_min": "N/A", "price_mxn_max": "N/A",
        "price_cad_min": "N/A", "price_cad_max": "N/A", "price_eur_min": "N/A", "price_eur_max": "N/A",
        "price_usd_range_display": "N/A", "price_mxn_range_display": "N/A",
        "price_cad_range_display": "N/A", "price_eur_range_display": "N/A",
        "q_price_usd_min": 0, "q_price_usd_max": 0, "q_price_mxn_min": 0, "q_price_mxn_max": 0,
        "q_price_cad_min": 0, "q_price_cad_max": 0, "q_price_eur_min": 0, "q_price_eur_max": 0,
        "bedrooms_min": 0, "bedrooms_max": 0, "bathrooms_min": 0, "bathrooms_max": 0,
        "size_m2_min": 0.0, "size_m2_max": 0.0, "total_units_available": 0,
        "property_type_for_filter": dev_data.get('property_type', 'N/A')
    }
    
    units = dev_data.get('unit_prices', [])
    if not units and not dev_data.get('bedrooms'):
        return default_structure
    
    # --- [MODIFIED] Fetch all exchange rates at once ---
    exchange_rates = get_exchange_rate()
    if not exchange_rates:
        logger.error("Invalid or missing exchange rates. Cannot proceed with price calculations.")
        return {} 

    rate_mxn = exchange_rates.get('MXN', 0)
    rate_cad = exchange_rates.get('CAD', 0)
    rate_eur = exchange_rates.get('EUR', 0)

    all_prices_in_usd = []
    
    beds_min, baths_min, size_min = (float('inf'),) * 3
    beds_max, baths_max, size_max = (0.0,) * 3
    
    for unit in units:
        if not isinstance(unit, dict): continue

        unit_prices_in_usd = []
        
        pricing_info = unit.get('pricing', {})
        if isinstance(pricing_info, dict) and pricing_info:
            currency = (pricing_info.get('currency') or unit.get('currency') or 'MXN').upper()
            for key, value in pricing_info.items():
                if key != 'currency':
                    try:
                        price_val = float(value)
                        if price_val > 0:
                            if currency == 'USD':
                                unit_prices_in_usd.append(price_val)
                            elif currency == 'MXN' and rate_mxn > 0:
                                unit_prices_in_usd.append(price_val / rate_mxn)
                    except (ValueError, TypeError):
                        continue
        
        pricing_options = unit.get('pricing_options', [])
        if isinstance(pricing_options, list) and pricing_options:
            currency = (unit.get('currency') or 'MXN').upper()
            for option in pricing_options:
                if isinstance(option, dict) and 'price' in option:
                    try:
                        price_val = float(option['price'])
                        if price_val > 0:
                            if currency == 'USD':
                                unit_prices_in_usd.append(price_val)
                            elif currency == 'MXN' and rate_mxn > 0:
                                unit_prices_in_usd.append(price_val / rate_mxn)
                    except (ValueError, TypeError):
                        continue

        if unit_prices_in_usd:
            all_prices_in_usd.append(min(unit_prices_in_usd))

        # ... (bedroom, bathroom, size logic remains the same)
        try:
            beds = int(unit.get('bedrooms'))
            beds_min, beds_max = min(beds_min, beds), max(beds_max, beds)
        except (ValueError, TypeError): pass 

        try:
            baths = int(unit.get('bathrooms'))
            if baths > 0: baths_min, baths_max = min(baths_min, baths), max(baths_max, baths)
        except (ValueError, TypeError): pass

        try:
            size_m2, size_sqft = unit.get('total_m2'), unit.get('total_sqft')
            final_size_m2 = 0.0
            if size_m2 is not None and float(size_m2) > 0: final_size_m2 = float(size_m2)
            elif size_sqft is not None and float(size_sqft) > 0: final_size_m2 = float(size_sqft) * 0.092903
            if final_size_m2 > 0: size_min, size_max = min(size_min, final_size_m2), max(size_max, final_size_m2)
        except (ValueError, TypeError): pass


    if beds_max == 0.0:
        logger.warning(f"No bedroom data found in 'unit_prices' for {dev_data.get('development_name')}. Checking for fallback 'bedrooms' field.")
        source_bedrooms = dev_data.get('bedrooms')
        if source_bedrooms and isinstance(source_bedrooms, list):
            valid_bedroom_counts = [int(b) for b in source_bedrooms if str(b).isdigit()]
            if valid_bedroom_counts:
                beds_min, beds_max = min(valid_bedroom_counts), max(valid_bedroom_counts)
                logger.info(f"Successfully applied fallback bedroom data. Min: {beds_min}, Max: {beds_max}")

    # --- [MODIFIED] Calculate for all currencies ---
    raw_price_usd_min = min(all_prices_in_usd) if all_prices_in_usd else 0.0
    raw_price_usd_max = max(all_prices_in_usd) if all_prices_in_usd else 0.0
    
    # --- Helper function for formatting ---
    def format_price(value, currency_symbol, currency_code):
        return f"{currency_symbol}{round(value):,}" if value > 0 else "N/A"

    def format_range_display(min_val, max_val, formatted_min_str):
        if formatted_min_str != "N/A":
            return f"Starting from {formatted_min_str}" if round(min_val) != round(max_val) else formatted_min_str
        return "N/A"

    # USD Calculations
    formatted_price_usd_min_str = format_price(raw_price_usd_min, "$", "USD")
    
    # All other currencies are derived from USD
    currencies = {
        'mxn': {'rate': rate_mxn, 'symbol': '$', 'code': 'MXN'},
        'cad': {'rate': rate_cad, 'symbol': '$', 'code': 'CAD'},
        'eur': {'rate': rate_eur, 'symbol': '€', 'code': 'EUR'}
    }
    
    result = {}
    for code, details in currencies.items():
        min_val = raw_price_usd_min * details['rate']
        max_val = raw_price_usd_max * details['rate']
        formatted_min = format_price(min_val, details['symbol'], details['code'])
        
        result[f'price_{code}_min'] = formatted_min
        result[f'price_{code}_max'] = format_price(max_val, details['symbol'], details['code'])
        result[f'price_{code}_range_display'] = f"Starting from {formatted_min}" if min_val > 0 else "N/A"
        result[f'q_price_{code}_min'] = round(min_val) if min_val > 0 else 0
        result[f'q_price_{code}_max'] = round(max_val)

    
    available_units_count = sum(1 for unit in units if isinstance(unit, dict) and (unit.get('availability', '').lower() in ['available', 'disponible'] or (unit.get('availability', '').lower() == 'reserved' and _unit_has_price(unit))))


    return {
        "price_usd_min": formatted_price_usd_min_str,
        "price_usd_max": format_price(raw_price_usd_max, "$", "USD"),
        "price_usd_range_display": format_range_display(raw_price_usd_min, raw_price_usd_max, formatted_price_usd_min_str),
        "q_price_usd_min": round(raw_price_usd_min) if raw_price_usd_min > 0 else 0,
        "q_price_usd_max": round(raw_price_usd_max),
        **result, # Add MXN, CAD, EUR results
        "bedrooms_min": int(beds_min) if beds_min != float('inf') else 0, "bedrooms_max": int(beds_max),
        "bathrooms_min": int(baths_min) if baths_min != float('inf') else 0, "bathrooms_max": int(baths_max),
        "size_m2_min": round(size_min, 2) if size_min != float('inf') else 0.0, "size_m2_max": round(size_max, 2),
        "total_units_available": available_units_count,
        "property_type_for_filter": dev_data.get('property_type', 'N/A')
    }



def get_canonical_typology(unit: dict, consistency_profile: dict) -> str:
    """
    Creates a single, definitive, and clean typology name for a unit.
    Version 8.0 - Bedroom-First Naming Rule
    This version enforces the rule that if bedroom data is available, it MUST be
    used to generate the name, ensuring descriptive and consistent typology groups.
    """
    # --- Data Extraction ---
    model = str(unit.get('model', "") or "").strip()
    unit_prop_type = str(unit.get('property_type', "") or "").strip()
    beds = None
    try:
        beds_val = unit.get('bedrooms')
        if beds_val is not None and str(beds_val).strip() != "":
            beds = int(float(beds_val))
    except (ValueError, TypeError):
        pass

    # --- NEW PRIORITY 1: The "Bedroom Rule" ---
    # If we have valid bedroom and property type data, this is the most reliable name.
    if beds is not None and unit_prop_type:
        if beds == 0:
            return "Studio"  # Special case for studios
        # This is the desired format. Return immediately.
        return f"{beds}-Bedroom {unit_prop_type.title()}"

    # --- NEW PRIORITY 2: Fallback to a high-quality 'model' name ---
    # This code only runs if the bedroom check above failed.
    is_model_high_quality = False
    if consistency_profile.get('is_model_valid', False):
        if model:
            model_lower = model.lower()
            # We still check for generic terms or pure numbers.
            if model_lower not in ['n/a', 'unit', 'residence', ''] and not model.isdigit():
                 is_model_high_quality = True
    
    if is_model_high_quality:
        return model.title()

    # --- FINAL FALLBACKS (no change from before) ---
    if unit_prop_type:
        return unit_prop_type.title()

    size_m2 = _get_unit_size_m2(unit)
    if size_m2 and size_m2 > 0:
        return f"Typology-{round(size_m2)}-m2"

    return "Studio / Efficiency Unit"


def analyze_data_consistency(units: list[dict], threshold: float = 0.9) -> dict:
    """
    Analyzes the entire list of units to determine which fields are
    consistently populated and can be trusted for categorization.

    Args:
        units: The list of all unit dictionaries for a development.
        threshold: The percentage (0.0 to 1.0) of units that must have a valid
                   value for a field to be considered "globally valid".

    Returns:
        A dictionary indicating which fields are valid for grouping, e.g.,
        {'is_model_valid': True, 'is_bedrooms_valid': True}
    """
    if not units:
        return {'is_model_valid': False, 'is_bedrooms_valid': False}

    total_units = len(units)
    model_count = 0
    bedrooms_count = 0

    for unit in units:
        # Check for a meaningful 'model' value
        if model := str(unit.get('model', "") or "").strip():
            # We only count it if it's not a generic placeholder
            if model.lower() not in ['n/a', 'unit', 'residence', '']:
                model_count += 1
        
        # Check for a meaningful 'bedrooms' value
        beds_val = unit.get('bedrooms')
        if beds_val is not None and str(beds_val).strip() != "":
            try:
                # Ensure it's a valid number
                if float(beds_val) >= 0:
                    bedrooms_count += 1
            except (ValueError, TypeError):
                pass # Ignore non-numeric bedroom values

    # Calculate the fill rate for each field
    model_fill_rate = model_count / total_units
    bedrooms_fill_rate = bedrooms_count / total_units
    
    # The field is only considered valid if its fill rate meets the threshold
    consistency_profile = {
        'is_model_valid': model_fill_rate >= threshold,
        'is_bedrooms_valid': bedrooms_fill_rate >= threshold
    }
    
    print(f"Data Consistency Profile: {consistency_profile} (Model Fill Rate: {model_fill_rate:.2%}, Bedrooms Fill Rate: {bedrooms_fill_rate:.2%})")
    
    return consistency_profile




def calculate_inventory_summary(dev_data: dict) -> dict:
    """
    Calculates sales velocity and inventory status.
    Version 3.1 [AUTO-CORRECTION UPDATE] - Fixes bug where hardcoded total_units 
    is smaller than the actual list of units.
    """
    unit_prices = dev_data.get('unit_prices', [])
    if not unit_prices:
        return { 
            "summary_text": "Unit details are available upon request.", 
            "total_units": 0, "available_count": 0, 
            "sold_count": 0, "sold_percentage": 0, 
            "sales_velocity_status": "data_pending" 
        }

    total_units_is_inferred = False
    source_total_units = dev_data.get('total_units')
    actual_record_count = len(unit_prices) # Count the actual records in the list
    total_units = 0
    
    # --- LOGIC UPDATE START ---
    if isinstance(source_total_units, int) and source_total_units > 0:
        # If the DB says 20, but we hold 27 records, the DB is wrong/outdated.
        # We auto-correct to 27 to prevent negative sales velocity.
        if actual_record_count > source_total_units:
            logger.warning(f"Auto-correcting 'total_units': DB says {source_total_units}, but payload has {actual_record_count} records. Using {actual_record_count}.")
            total_units = actual_record_count
        else:
            total_units = source_total_units
    else:
        # Fallback if no DB number exists
        total_units = actual_record_count
        total_units_is_inferred = True
        if total_units > 1:
             logger.warning(f"No dedicated 'total_units' field found. Falling back to len(unit_prices): {total_units}.")
    # --- LOGIC UPDATE END ---

    available_units = [
        u for u in unit_prices if isinstance(u, dict) and
        (
            u.get('availability', '').lower() in ['available', 'disponible'] or
            (u.get('availability', '').lower() == 'reserved' and _unit_has_price(u))
        )
    ]
    available_count = len(available_units)
    
    # --- Logic for single-unit properties ---
    if total_units == 1:
        sold_count = 1 - available_count
        sold_percentage = 100 if available_count == 0 else 0
        return {
            "total_units": 1,
            "available_count": available_count,
            "sold_count": sold_count,
            "sold_percentage": sold_percentage,
            "sales_velocity_status": "single_property_listing",
            "summary_text": "Single property listing."
        }

    sold_count = 0
    if total_units >= available_count:
        sold_count = total_units - available_count
    else:
        # Safety valve: If for some reason available > total (should be impossible now), clamp to 0.
        sold_count = 0

    sold_percentage = round((sold_count / total_units) * 100) if total_units > 0 else 0
    
    # --- [OBJECTIVITY UPDATE] Neutral Status Labels ---
    if total_units_is_inferred and sold_percentage == 0:
        sales_velocity_status = "unconfirmed_velocity"
    else:
        sales_velocity_status = "early_stage" # Default
        if total_units > 0:
            if available_count == 1 and total_units > 1: 
                sales_velocity_status = "limited_inventory" # Was 'final_opportunity'
            elif sold_percentage >= 85: 
                sales_velocity_status = "stabilized_occupancy" # Was 'final_opportunities'
            elif sold_percentage >= 50: 
                sales_velocity_status = "majority_sold" # Was 'selling_fast'
            elif sold_percentage > 10: 
                sales_velocity_status = "active_sales" # Was 'steady_demand'
            elif sold_percentage <= 10:
                sales_velocity_status = "new_to_market"
                
    if available_count == 0 and total_units > 0: 
        sales_velocity_status = "sold_out"
        
    return { 
        "total_units": total_units, 
        "available_count": available_count, 
        "sold_count": sold_count, 
        "sold_percentage": sold_percentage, 
        "sales_velocity_status": sales_velocity_status, 
        "summary_text": f"The development features {total_units} total units, with {available_count} currently available." 
    }


def format_development_data_for_prompt(dev_data: dict) -> dict:
    prop_type = dev_data.get('property_type', 'Unit')
    delivery_str = dev_data.get('delivery', 'N/A')
    delivery_status = f"Delivery: {delivery_str}"
    if delivery_str and delivery_str.lower() not in ['n/a', 'immediate', '']:
        parsed_date = None
        for fmt in ['%B %Y', '%b %Y', '%Y-%m-%d', '%m/%d/%Y']:
            try:
                parsed_date = datetime.strptime(delivery_str, fmt)
                break
            except ValueError: continue
        if parsed_date: delivery_status = f"Completed In: {delivery_str}" if parsed_date < datetime.now() else f"Anticipated Delivery: {delivery_str}"
    elif delivery_str and delivery_str.lower() == 'immediate': delivery_status = "Ready for Immediate Delivery"
    summary_parts = [ f"Development Name: {dev_data.get('development_name', 'N/A')}", f"Location: {dev_data.get('city', 'N/A')}, {dev_data.get('region', 'N/A')}", f"Property Type: {prop_type}", delivery_status, f"\n**Project Summary:**\n{dev_data.get('summary', 'No summary available.')}", f"\n**Detailed Description:**\n{dev_data.get('details', 'No details available.')}" ]
    formatted_amenities = "\n".join([f"- {a}" for a in dev_data.get('amenities_list', [])]) or f"No amenities listed."
    return { "formatted_summary": "\n".join(summary_parts), "formatted_amenities": formatted_amenities }

def calculate_financial_projections(listing_aggregates: dict, investment_financials_context: str) -> str:
    """
    Uses an LLM to generate a dynamic, context-aware financial projection sentence.
    This is more resilient than a rigid regex-based approach.
    """
    price_min = listing_aggregates.get("q_price_usd_min", 0)

    if price_min <= 0:
        return "Financial projections are available upon qualified inquiry, providing a detailed view of the investment potential."
    if not investment_financials_context or "yield" not in investment_financials_context.lower():
         return "Based on the property's premium features and location, it is positioned for strong rental performance. Detailed financial projections are available upon inquiry."

    try:
        projection_prompt = prompts.prompt_generate_financial_projection.format(
            price_min=price_min,
            investment_context=investment_financials_context
        )
        projection_sentence = call_llm_with_retry(projection_prompt, max_tokens=256, model=LLM_TEXT_MODEL)

        if projection_sentence and len(projection_sentence) > 20:
            return projection_sentence
        else:
            return "Financial projections are available upon qualified inquiry."

    except Exception as e:
        logger.error(f"Error during LLM-based financial projection: {e}")
        return "An error occurred while generating financial projections. Please inquire for details."


def format_financing_plans_for_prompt(financing_plans: list) -> str:
    """
    Formats the financing_plans JSON into a clear, readable string for an LLM prompt.
    """
    if not financing_plans or not isinstance(financing_plans, list):
        return "No specific developer financing plans are listed."

    output_parts = ["Developer Financing Structures:"]
    for plan in financing_plans:
        if not isinstance(plan, dict):
            continue
        
        name = plan.get("plan_name", "Unnamed Plan")
        description = plan.get("description", "No discount")
        down_payment = plan.get("down_payment_percentage")
        
        # Construct a clear sentence for each plan
        plan_str = f"- **{name}**: Features a **{description}**. Requires a {down_payment}% down payment."
        output_parts.append(plan_str)

    if len(output_parts) == 1: # Only the header was added
        return "No specific developer financing plans are listed."
        
    return "\n".join(output_parts)


def parse_financing_details(unit_prices: list) -> str:
    if not unit_prices: return "No specific financing information available."
    plans, has_financing = {}, False
    for unit in unit_prices:
        if not isinstance(unit, dict): continue
        attributes = unit.get('attributes')
        if not isinstance(attributes, dict): continue
        list_price_str = attributes.get('price_list') or unit.get('pricing', {}).get('list_price')
        if not list_price_str: continue
        try:
            list_price = float(str(list_price_str).replace(',', ''))
            if list_price <= 0: continue
        except (ValueError, TypeError): continue
        for key, val_str in attributes.items():
            if 'price_' in key and '_off' in key and val_str:
                try:
                    discount_price = float(str(val_str).replace(',', ''))
                    discount_percent = round((1 - (discount_price / list_price)) * 100)
                    if discount_percent <= 1: continue
                    plan_name = f"{'/'.join(key.replace('price_', '').replace('_off', '').split('_')[:-1])} Plan"
                    plans[discount_percent] = plan_name
                    has_financing = True
                except (ValueError, TypeError, IndexError, ZeroDivisionError): continue
    if not has_financing: return "Standard payment terms apply."
    output_parts = ["The developer offers several strategic financing structures:"]
    for percent, name in sorted(plans.items(), reverse=True):
        output_parts.append(f"- **{name}**: Provides a **{percent}% discount** on the list price.")
    return "\n".join(output_parts)


def get_best_location_name(source_data: dict, geo_intel: dict) -> str:
    """
    Determines the most specific and SEO-friendly location name, prioritizing
    high-quality names and rejecting technical lot numbers.
    Version 5.0 - Technical Jargon Rejection
    """
    city_name = source_data.get("city", "")

    # --- PRIORITY 1: Check for a high-quality 'neighborhood' name first ---
    neighborhood = source_data.get("neighborhood")
    if neighborhood and isinstance(neighborhood, str):
        clean_neighborhood = neighborhood.strip()
        if clean_neighborhood.lower() not in ["n/a", "", city_name.lower() if city_name else ""]:
            logger.info(f"Using high-quality 'neighborhood' source data for location: '{clean_neighborhood}'")
            if city_name and city_name.lower() not in clean_neighborhood.lower():
                return f"{clean_neighborhood}, {city_name}"
            return clean_neighborhood

    # --- PRIORITY 2: Check the 'block' field, but ONLY if it's not a technical address ---
    block = source_data.get("block")
    if block and isinstance(block, str):
        clean_block = block.strip()
        # REJECTION LOGIC: If it contains common lot number jargon, we reject it.
        if "mza" not in clean_block.lower() and "lt" not in clean_block.lower() and "lote" not in clean_block.lower():
             if clean_block.lower() not in ["n/a", "", "sm 0", "0", city_name.lower() if city_name else ""]:
                logger.info(f"Using valid 'block' data as location: '{clean_block}'")
                if city_name and city_name.lower() not in clean_block.lower():
                    return f"{clean_block}, {city_name}"
                return clean_block

    # --- FINAL FALLBACK: If no good name is found, use the city name ---
    logger.warning(f"No specific & clean location found for {source_data.get('development_name')}. Falling back to city: '{city_name}'")
    return city_name if city_name else "the local area"


def setup_seo_collection(client: QdrantClient):
    """
    Safely creates the SEO listings collection if it doesn't exist.
    Version 2.1 - Adds CAD and EUR price indexes.
    """
    try:
        client.get_collection(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION)
        logger.info(f"Collection '{SEO_OPTIMIZED_LISTINGS_COLLECTION}' already exists. No action needed.")

    except Exception as e:
        is_not_found_error = False
        if hasattr(e, 'status_code') and e.status_code == 404:
            is_not_found_error = True

        if is_not_found_error:
            logger.warning(f"Collection '{SEO_OPTIMIZED_LISTINGS_COLLECTION}' not found. Creating it...")
            client.recreate_collection(
                collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                vectors_config={}
            )
            
            # --- [MODIFIED] Add new currency fields for filtering ---
            for field, schema in [
                ("development_name", "keyword"),
                ("city", "keyword"),
                ("last_generation_status", "keyword"),
                ("property_type_for_filter", "keyword"),
                ("q_price_usd_min", "float"),
                ("q_price_cad_min", "float"), # NEW
                ("q_price_eur_min", "float"), # NEW
                ("investment_confidence_tier", "keyword")
            ]:
                client.create_payload_index(
                    collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                    field_name=field,
                    field_schema=schema,
                    wait=True
                )
            logger.info("Collection and payload indexes created successfully.")
        else:
            logger.error(f"A critical error occurred while checking for the Qdrant collection: {e}", exc_info=True)
            raise e



def get_all_developments(client: QdrantClient, collection_name: str) -> list[dict]:
    """
    Fetches the full payload for all developments in the specified collection.
    """
    try:
        points, _ = client.scroll(
            collection_name=collection_name, 
            limit=10000, 
            with_payload=True
        )
        return [p.payload for p in points if p.payload and "development_name" in p.payload]
    except Exception as e:
        logger.error(f"Could not fetch full development payloads from {collection_name}: {e}")
        return []


def get_development_data(client: QdrantClient, dev_name: str, collection_name: str) -> dict | None:
    """
    Retrieves the full payload for a given development name from a SPECIFIED collection.
    This is now used to fetch from both the source and destination collections.
    """
    try:
        # We must use scroll/filter here as we can't guarantee the UUID is known or consistent
        # between collections for the same development name.
        points, _ = client.scroll(
            collection_name=collection_name,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))
                ]
            ),
            limit=1,
            with_payload=True
        )

        if not points:
            logger.warning(f"No record found with name '{dev_name}' in collection '{collection_name}'.")
            return None
        
        return points[0].payload

    except Exception as e:
        logger.error(f"An error occurred during scroll search for '{dev_name}' in '{collection_name}': {e}", exc_info=True)
        return None


def _normalize_unit_key(key_value) -> str:
    """
    Robustly normalizes a unit key to a consistent string format.
    Handles integers, floats, and strings. (e.g., 8, 8.0, '8' all become '8').
    """
    if key_value is None:
        return ""
    try:
        # First, try to convert to a float, then to an int to truncate .0, then to a string.
        return str(int(float(key_value)))
    except (ValueError, TypeError):
        # If it's not a number (e.g., "PH-1"), just return it as a trimmed string.
        return str(key_value).strip()

# --- Main Execution Class ---

class ListingGenerator:
    """
    Orchestrates the data-gathering, strategy, and content generation for a development,
    using a multi-agent workflow to ensure data-driven, non-repetitive content.
    Version: 14.3.1
    """


    def __init__(self, dev_payload, qdrant_client, quota_manager, shared_api_cache):
        self.dev_name = dev_payload.get("development_name")
        self.qc = qdrant_client
        self.quota_manager = quota_manager
        self.point_id = generate_seo_listing_id(self.dev_name)
        self.google_api_cache = shared_api_cache
        self.payload = dev_payload
    
        # --- NEW: DETECT LISTING TYPE ---
        # Default to 'presale' if missing to maintain backward compatibility
        self.listing_type = self.payload.get('listing_type', 'presale').lower().strip()
        self.is_resale = self.listing_type == 'resale'
        if self.is_resale:
            logger.info(f"[Generator Init] Detected RESALE listing for '{self.dev_name}'. Adjusting logic.")
        # --------------------------------
    
        self.master_briefing = {}
        self.raw_vector_intelligence = {}
        self.strategic_positioning_statement = {}
        self.creative_hooks = {}
        self.coords = None
        self.fact_checked_investment_arguments = []
        self.fact_checked_lifestyle_arguments = []
        self.investment_confidence_tier = None
        # LLM calls route through lib.llm_utils.call_llm_with_retry()
        logger.info(f"[Generator Init] Initialized for '{self.dev_name}'. Payload keys: {list(self.payload.keys())}")
        if 'images' in self.payload:
            logger.info(f"[Generator Init] 'images' key FOUND in payload with {len(self.payload.get('images', []))} items.")
        else:
            logger.error("[Generator Init] CRITICAL: 'images' key NOT FOUND in payload at initialization.")


    def _run_red_team_critique(self, investment_thesis_html: str, data_context: dict) -> str:
        """
        Acts as a 'Risk Manager' to audit the generated thesis for 'bullshit',
        hallucinations, and logical contradictions before publishing.
        """
        logger.info("--- Running Red Team / Bullshit Detector ---")
    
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
    
        # Call the LLM with a high-reasoning model (e.g., Llama 3.1 70B or Gemini Pro)
        critiqued_content = call_llm_with_retry(
            critique_prompt,
            max_tokens=4096,
            model=LLM_SECONDARY_MODEL
        )
    
        if "APPROVED" in critiqued_content and len(critiqued_content) < 100:
            return investment_thesis_html  # It was good
    
        logger.warning("Red Team rewrote the thesis to remove 'fluff'.")
        return critiqued_content


    def _enrich_units_with_inventory_map(self, unit_prices: list, unit_inventory_map: list) -> list:
        """
        Merges asset data (floor plans, images) from unit_inventory_map into the
        primary unit_prices list. This is a central pre-processing step.
        """
        if not unit_inventory_map:
            # If there's no map, there's nothing to merge. Return the original list.
            return unit_prices
    
        # Create a lookup dictionary with properly normalized keys
        inventory_lookup = {
            _normalize_unit_key(i.get('unit')): i
            for i in unit_inventory_map if i and i.get('unit')
        }
    
        all_enriched_units = []
        for price_unit in unit_prices:
            if not isinstance(price_unit, dict) or not price_unit.get('unit'):
                continue
    
            # IMPORTANT: Use the same normalization function for the lookup key
            unit_key = _normalize_unit_key(price_unit.get('unit'))
    
            if unit_key in inventory_lookup:
                # Merge: The inventory data overwrites any existing keys in the price data
                final_unit_data = {**price_unit, **inventory_lookup[unit_key]}
            else:
                final_unit_data = price_unit.copy()
    
            all_enriched_units.append(final_unit_data)
    
        return all_enriched_units

    def get_structured_date_from_llm(self, delivery_text: str) -> dict | None:
        """
        Uses an LLM to analyze a free-text delivery string and returns a structured
        JSON object with the extracted date information.

        This method relies on `prompts.prompt_parse_delivery_date` to instruct the
        model on the desired output format.

        Args:
            delivery_text: The raw, human-written delivery status.

        Returns:
            A dictionary containing the parsed date components if successful,
            otherwise None.
        """
        logger.info(f"Using AI to parse delivery date: '{delivery_text}'")
        try:
            # Format the prompt from prompts.py with the delivery text
            prompt = prompts.prompt_parse_delivery_date.format(delivery_text=delivery_text)

            # Call the LLM, ensuring JSON mode is enabled
            json_str = call_llm_with_retry(
                prompt,
                max_tokens=256,
                model=LLM_TEXT_MODEL,
                json_mode=True
            )

            # If the model returns a valid string, parse it into a Python dict
            if json_str and json_str.strip():
                return json.loads(json_str)

            # If the model returns an empty response, return None
            logger.warning(f"AI date parser returned an empty response for '{delivery_text}'.")
            return None

        except json.JSONDecodeError as e:
            logger.error(f"Failed to decode JSON from AI response for '{delivery_text}'. Error: {e}")
            return None
        except Exception as e:
            # Catch any other potential errors during the API call
            logger.error(f"An unexpected error occurred during AI date parsing for '{delivery_text}': {e}", exc_info=True)
            return None


    def process_delivery_date(self, delivery_text: str | None) -> dict:
        """
        [UPGRADED v5.0 - COST OPTIMIZED]
        Orchestrates date processing with a Regex-First strategy.
        """
        FAR_PAST_DATE = "1999-01-01T00:00:00.000Z"
        FAR_FUTURE_DATE = "2099-12-31T23:59:59.000Z"
    
        # --- NEW: RESALE OVERRIDE ---
        if self.is_resale:
            return {
                "delivery_status_text": "Ready to Move In (Existing Property)",
                "delivery_sort_date": FAR_PAST_DATE
            }
        # ----------------------------
    
        # --- Handle empty inputs ---
        if not delivery_text or not delivery_text.strip():
            return {
                "delivery_status_text": "Details Upon Request",
                "delivery_sort_date": FAR_FUTURE_DATE
            }
    
        normalized_text = delivery_text.lower().strip()
    
        # ... (Rest of the function remains exactly as is) ...
        # ... copy the rest of the original function here ...
        # Immediate/Delivered Keywords check...
        immediate_keywords = ['immediate', 'inmediata', 'ready', 'delivered', 'terminada', 'entregada']
        if any(kw in normalized_text for kw in immediate_keywords):
            return {"delivery_status_text": "Ready to move in", "delivery_sort_date": FAR_PAST_DATE}
    
        # Regex Parsing...
        month_map = {
            'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6,
            'july': 7, 'august': 8, 'september': 9, 'october': 10, 'november': 11, 'december': 12,
            'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'jun': 6, 'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
            'enero': 1, 'febrero': 2, 'marzo': 3, 'abril': 4, 'mayo': 5, 'junio': 6,
            'julio': 7, 'agosto': 8, 'septiembre': 9, 'octubre': 10, 'noviembre': 11, 'diciembre': 12
        }
        match = re.search(r'([a-z]+)[-/\s,]+(\d{4})', normalized_text)
        if match:
            month_str = match.group(1)
            year_str = match.group(2)
            if month_str in month_map:
                try:
                    year = int(year_str)
                    month = month_map[month_str]
                    final_delivery_date = datetime(year, month, 28, 23, 59, 59)
                    if final_delivery_date < datetime.now():
                        return {"delivery_status_text": "Ready to move in", "delivery_sort_date": FAR_PAST_DATE}
                    return {
                        "delivery_status_text": delivery_text,
                        "delivery_sort_date": final_delivery_date.strftime('%Y-%m-%dT%H:%M:%S.000Z')
                    }
                except Exception as e:
                    logger.warning(f"Regex date parse found match but failed to convert: {e}. Falling back to AI.")
    
        # AI-Powered Path...
        structured_date = self.get_structured_date_from_llm(delivery_text)
        if structured_date and structured_date.get("period_type"):
            period_type = structured_date["period_type"]
            if period_type == "immediate":
                return {"delivery_status_text": "Ready to move in", "delivery_sort_date": FAR_PAST_DATE}
            if period_type == "vague":
                return {"delivery_status_text": delivery_text, "delivery_sort_date": FAR_FUTURE_DATE}
            try:
                year = int(structured_date["year"])
                month = int(structured_date["month"])
                day = int(structured_date["day"])
                end_of_period_date = datetime(year, month, day)
                final_delivery_date = end_of_period_date.replace(hour=23, minute=59, second=59)
                if final_delivery_date < datetime.now():
                    return {"delivery_status_text": "Ready to move in", "delivery_sort_date": FAR_PAST_DATE}
                else:
                    return {
                        "delivery_status_text": delivery_text,
                        "delivery_sort_date": final_delivery_date.strftime('%Y-%m-%dT%H:%M:%S.000Z')
                    }
            except (TypeError, ValueError) as e:
                logger.warning(f"LLM returned invalid date components for '{delivery_text}'. Error: {e}. Using fallback.")
    
        return {"delivery_status_text": delivery_text, "delivery_sort_date": FAR_FUTURE_DATE}



    def _enrich_single_unit_entity_data(self):
        """
        Pre-processes the payload for single-unit entities. It injects the global,
        authoritative data (like property type and min bedrooms) into the single
        unit object within 'unit_prices' to ensure data consistency.
        """
        source = self.payload
        unit_prices = source.get('unit_prices')
        is_single_unit = source.get('total_units') == 1 and isinstance(unit_prices, list) and len(unit_prices) == 1
    
        if not is_single_unit:
            return
    
        logger.warning("Single-unit entity detected. Running pre-emptive data enrichment...")
        unit = unit_prices[0]
    
        # --- Enrich Property Type ---
        prop_types = source.get('available_property_types')
        if isinstance(prop_types, list) and prop_types:
            unit['property_type'] = prop_types[0]  # Use the first one as the definitive type
            logger.info(f"  -> Injected 'property_type': {prop_types[0]}")
    
        # --- Enrich Bedrooms (using the MIN value from the list) ---
        bedrooms = source.get('bedrooms')
        if isinstance(bedrooms, list) and bedrooms:
            try:
                # Take the smallest number in the list as the definitive bedroom count
                min_bedrooms = min([int(b) for b in bedrooms])
                unit['bedrooms'] = min_bedrooms
                logger.info(f"  -> Injected 'bedrooms': {min_bedrooms}")
            except (ValueError, TypeError):
                logger.warning("Could not parse bedroom data for injection.")




    def _process_and_group_inventory(self) -> list[dict]:
        """
        [REFACTORED V5.2 - SMART TYPE MATCHING]
        1. Analyzes Global Property Types (e.g. ["Condo", "Townhouse"]).
        2. Assigns types to units based on best fit (Existing Match -> Model Keyword -> Global Fallback).
        3. Defaults to "Unit" if ambiguous.
        """
        logger.info("Categorizing inventory with Smart Type Matching...")
        source_data = self.master_briefing['property_info']['source_payload']

        raw_unit_prices = source_data.get('unit_prices', [])
        unit_inventory_map = source_data.get('unit_inventory_map', [])

        # Central enrichment (Asset merging)
        unit_prices = self._enrich_units_with_inventory_map(raw_unit_prices, unit_inventory_map)

        if not unit_prices:
            return []

        # --- STEP 1: SMART TYPE MATCHING ---
        # Get the list of valid types for this development (e.g. ["Condo", "Townhouse"])
        global_types_raw = source_data.get('available_property_types', [])
        valid_global_types = []
        if global_types_raw and isinstance(global_types_raw, list):
            valid_global_types = [str(t).strip().title() for t in global_types_raw if t]

        # Identify generic words we want to overwrite if a better option exists
        generic_types = ['condo', 'apartment', 'residence', 'unit', 'listing', '', 'none', 'null']

        for u in unit_prices:
            current_type = str(u.get('property_type', '')).strip().title()
            model_name = str(u.get('model', '')).lower()

            # LOGIC A: If the unit's current type is explicitly in the valid global list, TRUST IT.
            if current_type in valid_global_types:
                u['property_type'] = current_type
                continue

            # LOGIC B: If the current type is generic/missing, look for clues in the Model Name.
            # e.g. Valid=["Townhouse"], Model="TH-01" or "Townhouse A"
            inferred_type = None
            if current_type.lower() in generic_types:
                for valid_type in valid_global_types:
                    # Check if the valid type (e.g. "Townhouse") appears in the model name
                    if valid_type.lower() in model_name:
                        inferred_type = valid_type
                        break

            if inferred_type:
                u['property_type'] = inferred_type
                continue

            # LOGIC C: Fallbacks
            if len(valid_global_types) == 1:
                # If there is ONLY one type (e.g. "Townhouse"), apply it to everything. Safe.
                u['property_type'] = valid_global_types[0]
            elif current_type.lower() in generic_types:
                # If there are multiple types and we couldn't match one, default to "Unit".
                # We do NOT guess. "Unit" is safer than mislabeling a Condo as a Townhouse.
                u['property_type'] = "Unit"

            # If we reach here, we leave the existing (non-generic) type alone.

        # --- END STEP 1 ---

        unit_to_group_map = {}
        unique_signatures = {}

        # --- PHASE 0: DEDUPLICATION (Signature Generation) ---
        for u in unit_prices:
            size_val = float(u.get('total_m2', 0) or 0)

            # Signature includes the now-standardized property_type
            signature = (
                u.get('bedrooms'),
                str(u.get('property_type', '')).lower().strip(),
                str(u.get('model', '')).lower().strip(),
                round(size_val)
            )

            if signature not in unique_signatures:
                unique_signatures[signature] = {
                    'sample_unit_id': u.get('unit'),
                    'data': {
                        'unit': u.get('unit'),
                        'bedrooms': u.get('bedrooms'),
                        'property_type': u.get('property_type'),
                        'model': u.get('model'),
                        'total_m2': u.get('total_m2')
                    }
                }

        lean_units = [v['data'] for v in unique_signatures.values()]

        # --- PHASE 1: AI Categorization (On Lean Data) ---
        ai_data = None
        try:
            units_json_str = json.dumps(lean_units, indent=2)
            ai_prompt = prompts.prompt_categorize_inventory_with_ai.format(units_json=units_json_str)
            response_str = call_llm_with_retry(ai_prompt, max_tokens=8192, model=LLM_SECONDARY_MODEL, json_mode=True)

            # [Standard cleaning logic]
            clean_json_str = response_str.strip()
            if "```" in clean_json_str:
                match = re.search(r'```(?:json)?\s*(\{[\s\S]*\})\s*```', clean_json_str, re.DOTALL)
                if match: clean_json_str = match.group(1)

            try:
                ai_data = json.loads(clean_json_str)
            except:
                ai_data = None

        except Exception:
            ai_data = None

        # --- PHASE 1.5: MAP AI RESULTS ---
        if ai_data and isinstance(ai_data, dict):
            sample_id_to_category = {}
            for group_name, unit_list in ai_data.items():
                clean_name = group_name.strip().strip("'").strip('"').title()
                if clean_name.lower() in ['none', 'n/a', 'null']: continue
                for unit_id in unit_list:
                    sample_id_to_category[str(unit_id)] = clean_name

            for u in unit_prices:
                size_val = float(u.get('total_m2', 0) or 0)
                signature = (u.get('bedrooms'), str(u.get('property_type', '')).lower().strip(),
                             str(u.get('model', '')).lower().strip(), round(size_val))

                if signature in unique_signatures:
                    sample_id = str(unique_signatures[signature]['sample_unit_id'])
                    if sample_id in sample_id_to_category:
                        unit_to_group_map[str(u.get('unit'))] = sample_id_to_category[sample_id]

        # --- PHASE 2: MAGNET FALLBACK (Final Naming) ---
        # This creates the final display name, defaulting to "Unit" if needed.

        category_profiles = {}
        # ... [Keep existing magnet profile logic] ...

        for unit in unit_prices:
            u_id = str(unit.get("unit", ""))

            if u_id not in unit_to_group_map:
                # ... [Keep existing orphan analysis] ...
                orphan_beds = None
                try:
                    orphan_beds = int(float(unit.get('bedrooms')))
                except:
                    pass

                # ... [Keep existing matching logic] ...
                best_match_name = None
                # ...

                if best_match_name:
                    unit_to_group_map[u_id] = best_match_name
                else:
                    # FAILURE: Create a new CLEAN category manually

                    # 1. Get the standardized type we assigned in Step 1
                    p_type = str(unit.get('property_type', 'Unit')).strip().title()

                    # 2. Safety Check: If it's still garbage, force "Unit"
                    if not p_type or p_type.lower() in ['none', 'null', '']:
                        p_type = "Unit"

                    # 3. Construct Name
                    if orphan_beds is not None:
                        if orphan_beds == 0:
                            final_name = "Studio"
                        else:
                            final_name = f"{orphan_beds}-Bedroom {p_type}"
                    else:
                        # No bedrooms? Use Model Name or "Standard [Type]"
                        raw_model = str(unit.get('model') or '').strip()
                        if raw_model and len(raw_model) < 25 and raw_model.lower() not in ['none', 'null']:
                            final_name = raw_model.title()
                        else:
                            final_name = f"Standard {p_type}"

                    unit_to_group_map[u_id] = final_name

        # --- PHASE 4: Assembly ---
        grouped_units = {}
        for unit in unit_prices:
            u_id = str(unit.get("unit", ""))
            # Fallback if map missing: "Standard [Type]"
            fallback_type = str(unit.get('property_type', 'Unit')).strip().title()
            group_name = unit_to_group_map.get(u_id, f"Standard {fallback_type}")

            if group_name not in grouped_units:
                grouped_units[group_name] = []
            grouped_units[group_name].append(unit)

        processed_inventory = []
        exchange_rate_mxn = get_exchange_rate().get('MXN', 1)

        for name, units in grouped_units.items():
            if not units: continue

            available_units = [u for u in units if (u.get('availability', '').lower() in ['available', 'disponible'])]

            prices_usd = []
            for unit in available_units:
                if _unit_has_price(unit):
                    pricing_options = unit.get('pricing_options', [])
                    if isinstance(pricing_options, list):
                        currency = (unit.get('currency') or 'MXN').upper()
                        for option in pricing_options:
                            try:
                                price_val = float(option['price'])
                                if price_val > 0:
                                    prices_usd.append(price_val / exchange_rate_mxn if currency == 'MXN' else price_val)
                            except (ValueError, TypeError):
                                continue

            anchor_slug = name.lower().replace(' ', '-').replace('/', '-').replace('+', '-and-')
            anchor_slug = re.sub(r'[^a-z0-9-]+', '', anchor_slug)
            representative_unit = units[0]
            schema_type = get_schema_type_from_user_type(representative_unit.get('property_type'))

            sold_count = len(units) - len(available_units)
            processed_inventory.append({
                "name": name, "anchor_slug": anchor_slug, "schema_type": schema_type,
                "property_type": representative_unit.get('property_type', ''),
                "bedrooms": None,
                "available_count": len(available_units), "total_count": len(units),
                "total_count_in_group": len(units), "sold_count": sold_count,
                "starting_price_usd": min(prices_usd) if prices_usd else 0,
                "max_price_usd": max(prices_usd) if prices_usd else 0,
                "size_m2_range": {"min": 0, "max": 0},
                "price_range": {"min": min(prices_usd) if prices_usd else 0, "max": max(prices_usd) if prices_usd else 0},
                "sale_velocity": {"sold_count": sold_count, "available_count": len(available_units),
                                  "sold_percentage": round((sold_count / len(units)) * 100) if len(units) > 0 else 0,
                                  "available_percentage": round((len(available_units) / len(units)) * 100) if len(units) > 0 else 100},
                "representative_unit": representative_unit, "all_units_in_group": units,
                "available_units_in_group": available_units
            })

        return sorted(processed_inventory, key=lambda x: x['name'])



    def _process_and_group_inventory_original_rules(self) -> list[dict]:
        """
        [DEFINITIVE VERSION 4.4 - CENTRALLY ENRICHED]
        This fallback function groups inventory using a rule-based system. It now
        relies on a central pre-processing step (_enrich_units_with_inventory_map)
        to merge asset data (floor plans, images) before applying its own logic
        for global data enrichment and categorization.
        """
        source_data = self.master_briefing['property_info']['source_payload']
    
        # --- START OF CORRECTION ---
        # Step 1: Get the raw data from the payload.
        raw_unit_prices = source_data.get('unit_prices', [])
        unit_inventory_map = source_data.get('unit_inventory_map', [])
    
        if not raw_unit_prices:
            return []
    
        # Step 2: Call the central enrichment function to merge asset URLs.
        # This is the critical step that ensures floor plans and images are included.
        # The 'units_with_assets' list now contains the merged data.
        units_with_assets = self._enrich_units_with_inventory_map(raw_unit_prices, unit_inventory_map)
    
        # The old logic for creating 'inventory_lookup' and merging inside this
        # function has been removed as it is now handled centrally.
        # --- END OF CORRECTION ---
    
        # Step 3: Proceed with the original global enrichment logic, using the asset-rich data.
        global_prop_types_list = source_data.get('available_property_types')
        global_bedrooms_list = source_data.get('bedrooms')
    
        # Determine a single, high-confidence property type for fallback.
        global_prop_type_fallback = None
        if isinstance(global_prop_types_list, list) and len(global_prop_types_list) == 1:
            global_prop_type_fallback = global_prop_types_list[0]
            logger.info(f"Found high-confidence property type fallback: '{global_prop_type_fallback}'")
    
        # Determine a single, high-confidence bedroom count for fallback.
        global_bedroom_fallback = None
        if isinstance(global_bedrooms_list, list) and len(global_bedrooms_list) == 1:
            try:
                global_bedroom_fallback = int(global_bedrooms_list[0])
                logger.info(f"Found high-confidence bedroom fallback: {global_bedroom_fallback}")
            except (ValueError, TypeError):
                pass
    
        # Apply the global fallbacks to the asset-enriched list.
        all_enriched_units = []
        for unit_data in units_with_assets:
            # It's good practice to work on a copy.
            final_unit_data = unit_data.copy()
            unit_key = _normalize_unit_key(final_unit_data.get('unit'))
    
            # If the unit is missing property_type, inject the high-confidence global one.
            if not final_unit_data.get('property_type') and global_prop_type_fallback:
                final_unit_data['property_type'] = global_prop_type_fallback
                logger.warning(f"  -> Injected global property_type '{global_prop_type_fallback}' into unit '{unit_key}'.")
    
            # If the unit is missing bedrooms, inject the high-confidence global one.
            if final_unit_data.get('bedrooms') is None and global_bedroom_fallback is not None:
                final_unit_data['bedrooms'] = global_bedroom_fallback
                logger.warning(f"  -> Injected global bedrooms '{global_bedroom_fallback}' into unit '{unit_key}'.")
    
            all_enriched_units.append(final_unit_data)
    
        # Step 4: Perform consistency analysis and grouping on the fully enriched data.
        consistency_profile = analyze_data_consistency(all_enriched_units, threshold=0.9)
    
        typologies = {}
        for unit in all_enriched_units:
            group_name = get_canonical_typology(unit, consistency_profile)
            if group_name not in typologies:
                typologies[group_name] = []
            typologies[group_name].append(unit)
    
        # Step 5: Build the final processed inventory list for the HTML table generator.
        processed_inventory = []
        for name, units in typologies.items():
            available_units = [u for u in units if (u.get('availability', '').lower() in ['available', 'disponible'])]
    
            exchange_rate_mxn = get_exchange_rate().get('MXN', 1)
            prices_usd = []
            for unit in available_units:
                if _unit_has_price(unit):
                    pricing_options = unit.get('pricing_options', [])
                    if isinstance(pricing_options, list):
                        currency = (unit.get('currency') or 'MXN').upper()
                        for option in pricing_options:
                            try:
                                price_val = float(option['price'])
                                if price_val > 0:
                                    prices_usd.append(price_val / exchange_rate_mxn if currency == 'MXN' else price_val)
                            except (ValueError, TypeError):
                                continue
    
            anchor_slug = name.lower().replace(' ', '-').replace('/', '-').replace('+', '-and-')
            anchor_slug = re.sub(r'[^a-z0-9-]+', '', anchor_slug)
    
            representative_unit = units[0]
            # The classification now uses the correctly enriched unit data.
            schema_type = get_schema_type_from_user_type(representative_unit.get('property_type'))
    
            processed_inventory.append({
                "name": name,
                "anchor_slug": anchor_slug,
                "schema_type": schema_type,
                "available_count": len(available_units),
                "total_count": len(units),
                "total_count_in_group": len(units),
                "starting_price_usd": min(prices_usd) if prices_usd else 0,
                "max_price_usd": max(prices_usd) if prices_usd else 0,
                "representative_unit": representative_unit,
                "all_units_in_group": units,
                "available_units_in_group": available_units
            })
    
        return sorted(processed_inventory, key=lambda x: x['name'])


    def _calculate_closing_costs_for_price(self, price_usd: float) -> float:
        """
        Calculates the estimated total one-time closing costs for a given property price.
        This logic is extracted and adapted from the closing costs HTML generator.
        """
        if price_usd <= 0:
            return 0.0
    
        acquisition_tax_cost = price_usd * 0.03  # 3% ISABI Tax
        notary_fee_cost = price_usd * 0.015  # ~1.5% Notary & Registry
        sre_permit_fee = 1200.00  # Flat fee for SRE permit
        bank_establishment_fee = 800.00  # Flat fee for Bank Trust setup
    
        total_one_time_cost = acquisition_tax_cost + notary_fee_cost + sre_permit_fee + bank_establishment_fee
        return total_one_time_cost
    
    
    def _calculate_annual_carrying_costs(self, price_usd: float, avg_monthly_hoa_usd: float) -> float:
        """
        Calculates the estimated total annual carrying costs for a property.
        """
        if price_usd <= 0:
            return 0.0
    
        # Property Tax (Predial): Estimated at ~0.25% of the property value for Quintana Roo.
        annual_property_tax = price_usd * 0.0025
    
        # Annual HOA Fees:
        annual_hoa_fees = avg_monthly_hoa_usd * 12
    
        # Fideicomiso (Bank Trust) Annual Fee: A standard recurring fee.
        annual_fideicomiso_fee = 600.00
    
        total_annual_costs = annual_property_tax + annual_hoa_fees + annual_fideicomiso_fee
        return total_annual_costs


    def create_investment_calculator_html(self, hoa_data: dict | None) -> str:
        """
        Generates the data-rich, logic-poor HTML for the 5-Year Outlook investment calculator.
        This version adds color-coded results and a qualitative performance tier.
        """
        processed_inventory = self._process_and_group_inventory()
    
        if not processed_inventory:
            return ""
    
        calculated_typologies = []
        avg_monthly_hoa = 0
        if hoa_data and isinstance(hoa_data, dict):
            low = hoa_data.get("estimated_hoa_low_usd", 0)
            high = hoa_data.get("estimated_hoa_high_usd", 0)
            if low > 0 and high > 0:
                avg_monthly_hoa = (low + high) / 2
    
        for typology in processed_inventory:
            property_price = typology["starting_price_usd"]
            if not property_price or property_price <= 0:
                continue
    
            closing_costs = self._calculate_closing_costs_for_price(property_price)
            acquisition_cost = property_price + closing_costs
            carrying_costs = self._calculate_annual_carrying_costs(property_price, avg_monthly_hoa)
    
            calculated_typologies.append({
                "name": typology["name"],
                "acquisition_cost": round(acquisition_cost),
                "carrying_cost": round(carrying_costs)
            })
    
        if not calculated_typologies: return ""
    
        # --- UPGRADED STYLING FOR FLEXBOX LAYOUT & COLORS ---
        wrapper_style = "margin-top:2.5em; padding:25px; border-radius:8px; border:1px solid #e2e8f0; background-color:#ffffff;"
        h3_style = "font-size:1.6em; font-weight:600; margin-top:0; margin-bottom:1em; color:#1a202c;"
        input_row_style = "display:flex; flex-wrap:wrap; gap:16px; align-items:flex-end;"
        label_style = "display:block; font-weight:600; color:#4a5568; margin-bottom:8px;"
        input_style = "width:100%; padding:10px; border:1px solid #cbd5e0; border-radius:4px; font-size:1em; box-sizing:border-box;"
        wide_container_style = "flex:1; min-width:240px;"
        narrow_container_style = "flex:0 1 120px;"
        results_grid_style = "margin-top:1.5em; display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:15px; text-align:center;"
        result_box_style = "padding:15px; background-color:#f8f9fa; border-radius:6px; border-left: 5px solid #cbd5e0;"  # Default border
        result_label_style = "font-size:0.9em; color:#718096; display:block;"
        result_value_style = "font-size:1.5em; font-weight:bold; color:#1a202c; display:block; margin-top:4px;"
        explanation_style = "margin-top:20px; padding-top:20px; border-top:1px solid #e2e8f0; font-size:0.9em; color:#4a5568; line-height:1.6;"
        projection_style = "margin-top:20px; padding:20px; background-color:#f8f9fa; border-radius:6px;"
    
        # --- NEW ---
        performance_tier_style = "text-align:center; margin-top:1.5em; padding:10px; border-radius:6px; font-size:1.2em; font-weight:600;"
    
        # --- HTML ASSEMBLY ---
        html = [f'<div id="investment-calculator-container" style="{wrapper_style}">',
                f'<h3 style="{h3_style}">5-Year Outlook Calculator</h3>']
    
        html.append(f'<div style="{input_row_style}">')
        html.append(f'<div style="{wide_container_style}">')
        html.append(f'<label for="typology-selector" style="{label_style}">1. Select Unit Type</label>')
        html.append(f'<select id="typology-selector" style="{input_style}">')
        for typology in sorted(calculated_typologies, key=lambda x: x['name']):
            html.append(
                f'<option value="{typology["name"]}" data-acquisition-cost="{typology["acquisition_cost"]}" data-carrying-cost="{typology["carrying_cost"]}">{typology["name"]}</option>')
        html.append('</select></div>')
        html.append(f'<div style="{narrow_container_style}">')
        html.append(
            f'<label for="nightly-rate-input" style="{label_style}">2. Nightly Rate</label><input type="number" id="nightly-rate-input" value="250" style="{input_style}"></div>')
        html.append(f'<div style="{narrow_container_style}">')
        html.append(
            f'<label for="occupancy-rate-input" style="{label_style}">3. Occupancy %</label><input type="number" id="occupancy-rate-input" value="65" style="{input_style}"></div>')
        html.append(f'<div style="{narrow_container_style}">')
        html.append(
            f'<label for="management-fee-input" style="{label_style}">4. Mgmt Fee %</label><input type="number" id="management-fee-input" value="25" style="{input_style}"></div>')
        html.append('</div>')
    
        html.append('<div style="width:100%;">')
    
        # Results Display with unique IDs for styling
        html.append(f'<div style="{results_grid_style}">')
        html.append(
            f'<div id="gross-income-box" style="{result_box_style}"><span style="{result_label_style}">Gross Annual Income</span><span id="gross-income-output" style="{result_value_style}">$0</span></div>')
        html.append(
            f'<div id="noi-box" style="{result_box_style}"><span style="{result_label_style}">Net Operating Income</span><span id="noi-output" style="{result_value_style}">$0</span></div>')
        html.append(
            f'<div id="cap-rate-box" style="{result_box_style}"><span style="{result_label_style}">Capitalization Rate</span><span id="cap-rate-output" style="{result_value_style}">0.0%</span></div>')
        html.append('</div>')
    
        # [NEW] Add placeholder for the Performance Tier
        html.append(f'<div id="performance-tier-output" style="{performance_tier_style}"></div>')
    
        html.append(f'<div id="calculator-explanation-output" style="{explanation_style}"></div>')
        html.append(f'<div id="five-year-projection-output" style="{projection_style}"></div>')
    
        html.append('</div></div>')
    
        return "".join(html)

    def _enrich_units_with_fallback_data(self):
        """
        Scans the development's high-level bedroom data and, if it's unambiguous,
        injects it into individual units that are missing this critical field.
        This is a pre-processing step to improve data quality before generation.
        """
        # Get the development-level list of bedroom counts
        fallback_bedrooms = self.payload.get("bedrooms")
        unit_prices = self.payload.get("unit_prices")

        # --- SAFETY CHECK ---
        # Only proceed if we have units and a high-confidence, non-ambiguous fallback.
        # This means the list exists and contains exactly one number.
        if unit_prices and isinstance(fallback_bedrooms, list) and len(fallback_bedrooms) == 1:

            fallback_count = None
            try:
                # Ensure the single value in the list is a valid, positive integer
                count = int(fallback_bedrooms[0])
                if count > 0:
                    fallback_count = count
            except (ValueError, TypeError):
                # The value in the list was not a valid number, so we can't use it.
                return

            if fallback_count is None:
                return

            logger.warning(
                f"Data Enrichment: Found high-confidence fallback bedroom count: {fallback_count}. Scanning units...")
            enriched_count = 0

            # Iterate through all units in the payload
            for unit in unit_prices:
                if not isinstance(unit, dict): continue

                # Check if the unit has a valid, existing bedroom count
                has_valid_bedrooms = False
                try:
                    # A unit is valid if its bedroom count is a number greater than 0.
                    if int(unit.get('bedrooms', 0)) > 0:
                        has_valid_bedrooms = True
                except (ValueError, TypeError):
                    pass  # The existing value is not a number.

                # If the unit lacks valid bedroom data, inject the fallback.
                if not has_valid_bedrooms:
                    unit['bedrooms'] = fallback_count
                    enriched_count += 1
                    logger.info(f"  -> Injected {fallback_count} bedrooms into unit '{unit.get('unit', 'N/A')}'.")

            if enriched_count > 0:
                logger.warning(
                    f"Data Enrichment Complete: Patched {enriched_count} units with the development-wide bedroom count.")
    


    def _fetch_source_data_and_preserve_payload(self):
        """
        No longer needed as the full payload is passed during initialization.
        """
        if not self.payload:
             logger.warning("Payload was not provided at initialization. Attempting a manual fetch.")
             try:
                existing_point = self.qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[self.point_id], with_payload=True)
                self.payload = existing_point.payload if (existing_point and existing_point.payload) else {}
             except Exception:
                logger.error("Manual payload fetch failed.")
                self.payload = {}



    def _create_master_briefing_summary(self) -> str:
        """Creates a high-level text summary of the property for agent context."""
        source_payload = self.master_briefing['property_info'].get('source_payload', {})
        structured = self.master_briefing['structured_data']
        geo = self.master_briefing['external_context']['geospatial_intelligence']
        
        # --- NEW: Check if management keywords exist in the source text ---
        # We scan the raw text. If we don't find these words, we forbid the AI from using them.
        raw_text_blob = (str(source_payload.get('summary', '')) + str(source_payload.get('details', ''))).lower()
        mgmt_keywords = ['management', 'administracion', 'turnkey', 'rental program', 'property manager']
        
        has_management_info = any(kw in raw_text_blob for kw in mgmt_keywords)
        
        management_guardrail = ""
        if not has_management_info:
            management_guardrail = """
            [CRITICAL CONSTRAINT - DO NOT IGNORE]:
            - The source text does NOT mention Property Management. 
            - You are STRICTLY FORBIDDEN from using phrases like "Expert Management", "Turnkey Service", or "Tailored Investment Strategies".
            - Assume this is a self-managed unit. Do not invent a management service to make the deal sound better.
            """
        else:
            management_guardrail = "[NOTE]: Property management details are present in the source text. You may include them."

        summary_parts = [
            f"Property Name: {self.dev_name}",
            f"Location: {get_best_location_name(source_payload, geo)}",
            f"Property Type: {source_payload.get('property_type')}",
            f"Key Inventory Facts: {structured['inventory_summary'].get('summary_text')}",
            f"Price Range: {structured['listing_aggregates'].get('price_usd_range_display')}",
            f"Core Property Summary: {source_payload.get('summary', 'Not available.')}",
            f"Detailed Description: {source_payload.get('details', 'Not available.')}", # Added details so AI can check for management
            "\n" + management_guardrail # <--- INJECT THE GUARDRAIL HERE
        ]
        return "\n".join(summary_parts)
    

    def _run_strategy_and_creative_pipeline(self):
        """
        Executes a robust, multi-step pipeline to define strategy and generate creative assets.
        Version: 1.8 (Payload Curation Update)
        - This version fixes a critical '422 Unprocessable Entity' error by creating a
          curated, summarized payload for the argument generation step. This prevents the
          prompt from exceeding the model's token limit.
        """
        logger.warning("--- Running Strategy & Creative Pipeline (v1.8 - Payload Curation) ---")
    
        logger.info("Step 1: Brainstorming potential brand identities...")
        briefing_summary = self._create_master_briefing_summary()
        brainstorm_prompt = prompts.prompt_brainstorm_brand_identities.format(
            development_name=self.dev_name,
            master_briefing_summary=briefing_summary
        )
        identities_str = call_llm_with_retry(brainstorm_prompt, max_tokens=2048, model=LLM_TEXT_MODEL, json_mode=True)
        potential_identities = json.loads(identities_str or '{}').get('potential_identities')
        if not potential_identities:
            raise ValueError("Brainstorming agent failed to produce potential identities.")
        logger.info(f"-> Brainstormed {len(potential_identities)} potential brand identities.")
    
        logger.info("Step 2: Selecting and formalizing the final brand strategy...")
        select_prompt = prompts.prompt_select_final_strategy.format(
            development_name=self.dev_name,
            master_briefing_summary=briefing_summary,
            potential_identities_json=json.dumps(potential_identities, indent=2)
        )
        strategy_str = call_llm_with_retry(select_prompt, max_tokens=2048, model=LLM_TEXT_MODEL, json_mode=True)
    
        parsed_strategy = json.loads(strategy_str or '{}')
    
        if isinstance(parsed_strategy, list) and len(parsed_strategy) > 0 and isinstance(parsed_strategy[0], dict):
            logger.warning("LLM returned a list for the strategy object; extracting the first element.")
            self.strategic_positioning_statement = parsed_strategy[0]
        elif isinstance(parsed_strategy, dict):
            self.strategic_positioning_statement = parsed_strategy
        else:
            self.strategic_positioning_statement = {}
    
        if not self.strategic_positioning_statement.get('core_identity'):
            logger.error(f"LLM failed to produce a valid strategy object. Received: {strategy_str}")
            raise ValueError("Strategy selection agent failed to produce a valid final strategy with a 'core_identity'.")
        logger.info(
            f"-> Final strategy selected. Core Identity: '{self.strategic_positioning_statement.get('core_identity')}'")
    
        logger.info("Step 3: Generating fact-checked arguments with a specialized agent...")
        investment_facts = []
        lifestyle_facts = []
    
        if not investment_facts and not lifestyle_facts:
            logger.warning("No verifiable facts found for argument generation. Sections may be generic.")
            self.fact_checked_investment_arguments = []
            self.fact_checked_lifestyle_arguments = []
        else:
            # --- [START OF FIX] ---
            # Create a smaller, curated payload with only the essential data
            # to prevent the prompt from becoming too large.
            source_payload = self.master_briefing['property_info']['source_payload']
            curated_payload_for_prompt = {
                "development_name": source_payload.get('development_name'),
                "property_type": source_payload.get('property_type'),
                "summary": source_payload.get('summary'),
                "city": source_payload.get('city'),
                "neighborhood": source_payload.get('neighborhood'),
                "amenities_list": source_payload.get('amenities_list', []),
                "delivery": source_payload.get('delivery'),
                "price_range_usd": self.master_briefing['structured_data']['listing_aggregates'].get(
                    'price_usd_range_display'),
                "size_range_m2": f"{self.master_briefing['structured_data']['listing_aggregates'].get('size_m2_min')} - {self.master_briefing['structured_data']['listing_aggregates'].get('size_m2_max')}"
            }
            # --- [END OF FIX] ---
    
            arguments_prompt = prompts.prompt_generate_fact_checked_arguments.format(
                development_name=self.dev_name,
                strategic_positioning_statement=json.dumps(self.strategic_positioning_statement, indent=2),
                # Use the new curated payload instead of the full one
                property_payload_json=json.dumps(curated_payload_for_prompt, indent=2),
                investment_facts_json=json.dumps(investment_facts, indent=2),
                lifestyle_facts_json=json.dumps(lifestyle_facts, indent=2)
            )
            arguments_str = call_llm_with_retry(arguments_prompt, max_tokens=4096, model=LLM_TEXT_MODEL, json_mode=True)
    
            arguments_data = None
            try:
                arguments_data = json.loads(arguments_str or '{}')
            except json.JSONDecodeError:
                logger.warning("Argument generation returned non-JSON text. Attempting recovery with regex extraction.")
                match = re.search(r'\{.*\}', arguments_str, re.DOTALL)
                if match:
                    try:
                        arguments_data = json.loads(match.group(0))
                    except json.JSONDecodeError as e:
                        logger.error(f"Failed to parse even the extracted JSON from argument generation: {e}")
                        arguments_data = {}
                else:
                    logger.error("Could not find any JSON object in the argument generation response.")
                    arguments_data = {}
    
            if isinstance(arguments_data, dict):
                self.fact_checked_investment_arguments = arguments_data.get('fact_checked_investment_arguments', [])
                self.fact_checked_lifestyle_arguments = arguments_data.get('fact_checked_lifestyle_arguments', [])
            else:
                logger.warning(
                    f"Argument generation agent returned an unexpected type ({type(arguments_data)}), not a dictionary. Defaulting to empty lists.")
                self.fact_checked_investment_arguments = []
                self.fact_checked_lifestyle_arguments = []
    
        logger.info(
            f"-> Generated {len(self.fact_checked_investment_arguments)} investment and {len(self.fact_checked_lifestyle_arguments)} lifestyle arguments.")
        if not self.fact_checked_investment_arguments:
            logger.warning("Argument generation agent failed to produce investment arguments.")
    
        # (The rest of the function continues as before)
        logger.info("Step 4: Generating SEO metadata and creative hooks...")
        all_arguments = self.fact_checked_investment_arguments + self.fact_checked_lifestyle_arguments
    
        geo_intel = self.master_briefing['external_context']['geospatial_intelligence']
        source_data = self.master_briefing['property_info']['source_payload']
        city_name = get_best_location_name(source_data, geo_intel)
    
        visual_summary = self.master_briefing.get('visual_intelligence_summary')
        visual_analysis_context = "No visual analysis available."
        if visual_summary and isinstance(visual_summary, dict):
            context_parts = [
                f"Overall Aesthetic: {visual_summary.get('overall_aesthetic', 'Not defined.')}",
                f"Identified Features: {', '.join(visual_summary.get('identified_features', []))}",
                f"Key Materials: {', '.join(visual_summary.get('identified_materials', []))}",
                f"Dominant Styles: {', '.join(visual_summary.get('identified_styles', []))}"
            ]
            visual_analysis_context = "\n".join(context_parts)
    
        available_property_types = source_data.get('available_property_types')
        available_property_types_json = json.dumps(available_property_types) if available_property_types else "[]"
    
        city_investment_thesis_summary = "No specific city-level investment analysis was available."
        city_analysis = self.master_briefing.get('city_investment_analysis')
        if city_analysis and isinstance(city_analysis, dict):
            executive_summary = city_analysis.get('executive_summary', 'Not specified.')
            market_dynamics = city_analysis.get('local_market_analysis', {}).get('market_dynamics', 'Not specified.')
            city_investment_thesis_summary = f"Executive Summary: {executive_summary}\nMarket Dynamics: {market_dynamics}"
    
        property_core_identity = self.strategic_positioning_statement.get('core_identity', self.dev_name)
        seo_prompt = prompts.prompt_seo_metadata.format(
            strategic_positioning_statement=json.dumps(self.strategic_positioning_statement, indent=2),
            property_type=self.master_briefing['property_info']['source_payload'].get('property_type', 'Real Estate'),
            development_name=self.dev_name,
            fact_checked_arguments_json=json.dumps(all_arguments, indent=2),
            city=city_name,
            visual_analysis_context=visual_analysis_context,
            available_property_types_json=available_property_types_json,
            city_investment_thesis_summary=city_investment_thesis_summary,
            property_core_identity=property_core_identity
        )
        seo_str = call_llm_with_retry(seo_prompt, max_tokens=1024, model=LLM_TEXT_MODEL, json_mode=True)
    
        seo_data_raw = json.loads(seo_str or '{}')
        seo_data = {}
    
        if isinstance(seo_data_raw, list) and len(seo_data_raw) > 0 and isinstance(seo_data_raw[0], dict):
            logger.warning("SEO generation returned a list; extracting the first element.")
            seo_data = seo_data_raw[0]
        elif isinstance(seo_data_raw, dict):
            seo_data = seo_data_raw
        else:
            logger.error(f"SEO generation returned an unexpected data type or empty list: {type(seo_data_raw)}")
    
        self.creative_hooks = {
            "seo_title": seo_data.get("seo_title", f"{self.dev_name} | Real Estate For Sale in {city_name}"),
            "meta_description": seo_data.get("meta_description",
                                             f"Explore {self.dev_name}, a premier real estate opportunity in {city_name}."),
            "page_h1_title": seo_data.get("h1_title", self.dev_name),
            "introduction_headline": f"{self.strategic_positioning_statement.get('primary_theme', 'A New Vision')}",
            "vision_headline": seo_data.get("vision_headline", f"The Vision for {self.dev_name}"),
            "amenities_headline": seo_data.get("amenities_headline", "A Curated Lifestyle"),
            "residences_headline": seo_data.get("residences_headline", "Available Residences"),
            "neighborhood_headline": seo_data.get("neighborhood_headline", "The Location"),
            "investment_headline": seo_data.get("investment_headline", "The Investment Thesis")
        }
    
        if not seo_data.get('seo_title'):
            logger.warning("SEO generation step did not return a title. Using fallback.")
        logger.info(
            f"-> Successfully generated all strategic and creative assets. Investment Headline: '{self.creative_hooks['investment_headline']}'")



    def _assemble_common_vars(self, style: str, processed_inventory: list) -> dict:
        """
        Assembles variables with GRANULAR INVENTORY ANALYSIS.
        Fixes the issue where AI conflates "High Availability" (Risk) with "High Velocity" (Success).
        """
        source = self.master_briefing['property_info']['source_payload']
        inventory = self.master_briefing['structured_data']['inventory_summary']
        aggregates = self.master_briefing['structured_data']['listing_aggregates']
        exchange_rates = get_exchange_rate()
        mxn_rate = exchange_rates.get('MXN') if exchange_rates else 0
    
        # --- 1. Granular Inventory Logic ---
        inventory_html_table = build_inventory_table(processed_inventory=processed_inventory, exchange_rate=mxn_rate)
    
        typology_breakdown_lines = []
        if processed_inventory:
            typology_breakdown_lines.append("GRANULAR UNIT ANALYSIS (Use this to differentiate unit performance):")
    
            for typology in processed_inventory:
                name = typology['name']
                t_avail = typology['available_count']
                t_total = typology['total_count_in_group']
    
                t_sold_pct = 0
                if t_total > 0:
                    t_sold_pct = round(((t_total - t_avail) / t_total) * 100)
    
                status_label = "Stable"
                if t_sold_pct < 15 and t_avail > 5:
                    status_label = "HIGH INVENTORY DEPTH (Slow Absorption / Widest Selection)"
                elif t_sold_pct < 40:
                    status_label = "Moderate Availability"
                elif t_sold_pct > 80:
                    status_label = "SCARCITY (High Demand / Limited Inventory)"
    
                line = f"- {name}: {t_avail} Available / {t_total} Total ({t_sold_pct}% Sold). -> STATUS: {status_label}"
                typology_breakdown_lines.append(line)
    
        available_typologies_summary = "\n".join(typology_breakdown_lines)
    
        # --- 2. Visual Context ---
        visual_summary = self.master_briefing.get('visual_intelligence_summary')
        visual_analysis_context = "No visual analysis available."
        if visual_summary and isinstance(visual_summary, dict):
            context_parts = [
                f"Aesthetic: {visual_summary.get('overall_aesthetic', 'Not defined.')}",
                f"Features: {', '.join(visual_summary.get('identified_features', []))}",
                f"Materials: {', '.join(visual_summary.get('identified_materials', []))}"
            ]
            visual_analysis_context = "\n".join(context_parts)
    
        # --- 3. Financial & Market Data ---
        # MODIFIED: Financing & Market Data for Resales
        if getattr(self, 'is_resale', False):
            formatted_financing_plans = "Standard bank financing or cash payments are accepted. No developer financing is available."
            financing_plans_table_html = ""
        else:
            formatted_financing_plans = format_financing_plans_for_prompt(source.get('financing_plans'))
            financing_plans_table_html = create_financing_plans_html_table(source.get('financing_plans'))
    
        live_market_data_text = self.raw_vector_intelligence.get('investment_context', "Market data unavailable.")
    
        # --- 4. The Data Block ---
        comprehensive_financial_data = f"""
        ===============================================================
        ⚠️ MANDATORY DATA INJECTION - MACRO DASHBOARD ⚠️
        You MUST integrate the following real-time data into the 'Key Market Fundamentals' section:
    
        {live_market_data_text}
    
        **INTERPRETATION GUIDELINES:**
        - **S&P 500:** If positive, cite the "Wealth Effect" driving luxury second-home demand.
        - **Rate Spread (Fed vs Banxico):** Explain how this impacts the Peso's strength.
        - **Consumer Confidence:** Use this to gauge the "psychological readiness" of US buyers.
        - **Inflation:** Use this to discuss operating costs vs. real asset appreciation.
        ===============================================================
    
        ### 🏗️ FINANCING STRUCTURE
        {formatted_financing_plans}
    
        ### 📊 PROPERTY VELOCITY & PRICING
        - Current Sales Velocity: {inventory.get('sold_percentage', 0)}% Sold
        - Total Inventory: {inventory.get('total_units', 0)} Units
        - Starting Price: {aggregates.get('price_usd_min', 'N/A')}
        """
    
        # --- 5. Context Variables ---
        city_investment_analysis_json = "Refer to Comprehensive Financial Data."
        developer_details_json = json.dumps(source.get('developer_details')) if source.get('developer_details') else "null"
        available_property_types_json = json.dumps(source.get('available_property_types')) if source.get(
            'available_property_types') else "[]"
        property_amenities_list = source.get('amenities_list', [])
    
        # --- 6. Analyst Persona ---
        if getattr(self, 'is_resale', False):
            analyst_instructions = """
            ROLE: Senior Real Estate Broker specializing in Resales.
            GOAL: Present the existing property as a tangible, verified opportunity.
    
            THE REALITY CHECK:
            - This is a **RESALE / EXISTING PROPERTY**. Do NOT refer to it as a "Project" or "New Development."
            - Focus on: **Current Condition**, **Immediate Possession**, **Establishment in the Neighborhood**.
            - IGNORE sales velocity percentages (e.g., "Selling Fast"). Instead, emphasize "Rare Opportunity to buy in an established building."
    
            THE REALITY CHECK (Findings from the Risk Team):
            - RISKS IDENTIFIED: {bear_case}
            - HONEST ANGLE: {honest_angle}
    
            INSTRUCTIONS:
            1. **Acknowledge the Risk:** Mention the 'Risks Identified' above.
            2. **The Pivot:** Explain why the opportunity exists *despite* that risk.
            """
        else:
            analyst_instructions = """
            ROLE: Senior Investment Advisor.
            GOAL: Build trust by being the only honest voice in the room.
    
            THE REALITY CHECK (Findings from the Risk Team):
            - RISKS IDENTIFIED: {bear_case}
            - HONEST ANGLE: {honest_angle}
    
            INSTRUCTIONS:
            1. **Acknowledge the Elephant:** You MUST mention the 'Risks Identified' above in your report. Do not hide them.
            2. **The Pivot:** After admitting the risk, explain why the opportunity exists *despite* (or because of) that risk.
            3. **Tone:** If the data shows only 5 units sold, do NOT say "Selling Fast." Say "Early Access Opportunity." Be precise.
            """
    
        return {
            "general_writing_guide": prompts.GENERAL_WRITING_GUIDE.format(
                dynamic_writing_style=style,
                development_name=self.dev_name
            ) + "\n\n" + analyst_instructions,
    
            "strategic_positioning_statement": json.dumps(self.strategic_positioning_statement, indent=2),
            "development_name": self.dev_name,
            "city_name": source.get('city', 'the local area'),
            "property_type": source.get('property_type', 'Condo'),
            "formatted_summary": format_development_data_for_prompt(source)['formatted_summary'],
            "formatted_amenities": format_development_data_for_prompt(source)['formatted_amenities'],
            "inventory_html_table": inventory_html_table,
            "inventory_table_placeholder": "[INVENTORY_TABLE_PLACEHOLDER]",
            "sales_velocity_status": inventory.get('sales_velocity_status', 'new_release'),
            "sold_percentage": inventory.get('sold_percentage', 0),
            "available_percentage": 100 - inventory.get('sold_percentage', 0),
            "available_count": inventory.get('available_count', 0),
            "total_units": inventory.get('total_units', 0),
            "comprehensive_financial_data": comprehensive_financial_data,
            "available_typologies_summary": available_typologies_summary,
            "unit_size_range_summary": "",
            "unit_specific_features_summary": "",  # <--- ADDED MISSING KEY
            "asset_tier": "Standard",
            "property_amenities_json": json.dumps(property_amenities_list),
            "lifestyle_context_json": "[]",
            "investment_headline": self.creative_hooks.get("investment_headline", "The Investment Thesis"),
            "vision_headline": self.creative_hooks.get("vision_headline", "The Vision"),
            "amenities_headline": self.creative_hooks.get("amenities_headline", "A Curated Lifestyle"),
            "residences_headline": self.creative_hooks.get("residences_headline", "Available Residences"),
            "neighborhood_headline": self.creative_hooks.get("neighborhood_headline", "The Location"),
            "financing_plans_table_html": financing_plans_table_html,
            "fact_checked_arguments_json": json.dumps(self.fact_checked_investment_arguments, indent=2),
            "fact_checked_lifestyle_arguments_json": json.dumps(self.fact_checked_lifestyle_arguments, indent=2),
            "visual_analysis_context": visual_analysis_context,
            "city_investment_analysis_json": city_investment_analysis_json,
            "available_property_types_json": available_property_types_json,
            "property_details_text": source.get('details', 'No detailed description available.'),
            "developer_details_json": developer_details_json,
            "has_developer_financing": True if source.get('financing_plans') else False,
            "key_selling_propositions": self.strategic_positioning_statement.get('key_selling_propositions', []),
            "inventory_summary_json": json.dumps(inventory, indent=2),
            "financing_plans_text": formatted_financing_plans,
        }


    def _assemble_json_ld_data(self, source_payload: dict) -> dict:
        """
        [REFACTORED FOR SCHEMA.ORG COMPLIANCE V5.2 - HYBRID MODEL]
        Assembles a fully compliant JSON-LD structure using a hybrid model that combines
        the semantic accuracy of 'ApartmentComplex' with the transactional power of 'Product'.
        This resolves all known Google validation issues.
    
        - Hybrid Top-Level Type: The main entity is multi-typed as ["ApartmentComplex", "Product"],
          allowing properties from both schemas (e.g., 'amenityFeature' and 'offers').
        - Correct Property Scoping: The 'floorSize' property is now ONLY added to the
          'itemOffered' if it's a valid 'Accommodation' type (Apartment, House),
          resolving the final validation warning for 'Store' types.
        - Robust Nesting: Continues to use the AggregateOffer model, ensuring each unit
          is a distinct 'itemOffered' with its own inherited address and image, which is
          what Google's validator expects.
        """
        dev_name = self.dev_name
        processed_inventory = self._process_and_group_inventory()
        inventory_summary = self.master_briefing['structured_data']['inventory_summary']
        aggregates = self.master_briefing['structured_data']['listing_aggregates']
    
        # --- SINGLE-UNIT (e.g., a House) LOGIC ---
        if not (len(processed_inventory) > 1 or inventory_summary.get('total_units', 0) > 1):
            schema_type = get_schema_type_from_user_type(source_payload.get('property_type_for_filter', 'Condo'))
            # Multi-type to support both descriptive and transactional properties
            single_unit_json_ld = {"@context": "https://schema.org", "@type": [schema_type, "Product"]}
    
            single_unit_json_ld.update({
                "name": dev_name, "description": source_payload.get("meta_description")
            })
    
            if (bedrooms := aggregates.get("bedrooms_min")) is not None: single_unit_json_ld["numberOfBedrooms"] = bedrooms
            if (size_m2 := aggregates.get("size_m2_min")) and size_m2 > 0:
                single_unit_json_ld["floorSize"] = {"@type": "QuantitativeValue", "value": str(round(size_m2)),
                                                    "unitText": "MTK"}
    
            if images := source_payload.get('images', []):
                if isinstance(images, list) and images:
                    single_unit_json_ld["image"] = [img.get('srcset', {}).get('default', img.get('url')) for img in
                                                    images[:5] if isinstance(img, dict)]
    
            if geo_intel := source_payload.get('geo_intelligence'):
                if postal_address := geo_intel.get('schema_org_postal_address'):
                    single_unit_json_ld["address"] = postal_address
    
            if (price := aggregates.get('q_price_usd_min', 0)) > 0:
                offer_details = {"@type": "Offer", "priceCurrency": "USD", "price": str(round(price))}
                if developer_details := source_payload.get("developer_details"):
                    if developer_name := developer_details.get("name"):
                        offer_details["seller"] = {"@type": "Organization", "name": developer_name}
                single_unit_json_ld["offers"] = offer_details
    
            return single_unit_json_ld
    
        # --- MULTI-UNIT (ApartmentComplex) LOGIC ---
        json_ld = {
            "@context": "https://schema.org",
            "@type": ["ApartmentComplex", "Product"],  # The hybrid model type
            "name": dev_name,
            "description": source_payload.get("meta_description"),
            "mainEntityOfPage": {"@type": "WebPage", "@id": source_payload.get("property_url")}
        }
    
        # Add ApartmentComplex-specific properties
        if amenities := source_payload.get('amenities_list', []):
            json_ld["amenityFeature"] = [{"@type": "LocationFeatureSpecification", "name": amenity} for amenity in
                                         amenities]
        if (available_count := inventory_summary.get('available_count', 0)) > 0:
            json_ld["numberOfAvailableAccommodationUnits"] = {"@type": "QuantitativeValue", "value": str(available_count)}
    
        # Add Product-specific properties
        if images := source_payload.get('images', []):
            if isinstance(images, list) and images:
                json_ld["image"] = [img.get('srcset', {}).get('default', img.get('url')) for img in images[:5] if
                                    isinstance(img, dict)]
    
        if developer_details := source_payload.get("developer_details"):
            if developer_name := developer_details.get("name"):
                json_ld["brand"] = {"@type": "Organization", "name": developer_name}
    
        aggregate_offer = {
            "@type": "AggregateOffer", "priceCurrency": "USD",
            "offerCount": inventory_summary.get('available_count', 0),
            "lowPrice": str(round(aggregates.get('q_price_usd_min', 0))),
            "highPrice": str(round(aggregates.get('q_price_usd_max', 0))),
            "offers": []
        }
    
        parent_images = json_ld.get("image")
        parent_address = None
        if geo_intel := source_payload.get('geo_intelligence'):
            if postal_address := geo_intel.get('schema_org_postal_address'):
                parent_address = postal_address
    
        for typology in processed_inventory:
            min_price = typology.get('starting_price_usd', 0)
            max_price = typology.get('max_price_usd', 0)
            if min_price <= 0: continue
    
            offer = {
                "@type": "Offer", "name": typology['name'],
                "url": f"{source_payload.get('property_url', '')}#{typology['anchor_slug']}"
            }
    
            if max_price > min_price:
                offer["priceSpecification"] = {"@type": "PriceSpecification", "priceCurrency": "USD",
                                               "minPrice": str(round(min_price)), "maxPrice": str(round(max_price))}
            else:
                offer["price"] = str(round(min_price));
                offer["priceCurrency"] = "USD"
    
            schema_type = typology.get('schema_type', 'Place')
            rep_unit = typology['representative_unit']
            item_offered = {"@type": schema_type, "name": typology['name']}
    
            if parent_address: item_offered["address"] = parent_address
    
            # --- FINAL FIX for floorSize ---
            # Only add 'floorSize' and 'numberOfBedrooms' if the item is a type of Accommodation.
            if schema_type in ["Apartment", "House", "Residence"]:
                if (bedrooms := rep_unit.get('bedrooms')) is not None:
                    try:
                        item_offered["numberOfBedrooms"] = int(float(bedrooms))
                    except (ValueError, TypeError):
                        pass
    
                if (size_m2 := _get_unit_size_m2(rep_unit)) and size_m2 > 0:
                    item_offered["floorSize"] = {"@type": "QuantitativeValue", "value": str(round(size_m2)),
                                                 "unitText": "MTK"}
    
            if layout_url := rep_unit.get('floor_plan_url'):
                item_offered["image"] = layout_url
            elif parent_images and isinstance(parent_images, list) and parent_images:
                item_offered["image"] = parent_images[0]
    
            offer['itemOffered'] = item_offered
            aggregate_offer['offers'].append(offer)
    
        json_ld['offers'] = aggregate_offer
        return json_ld



    def run(self):
        """
        Orchestrates the generation process (Writer Mode Only).
        """
        # --- 1. Preparation & Enrichment ---
        self._fetch_source_data_and_preserve_payload()
        self._enrich_single_unit_entity_data()
        self._enrich_units_with_fallback_data()
    
        # --- 2. Initialize Data Structures (The Fix) ---
        # We manually build the master_briefing here since we deleted the intelligence agent.
        source_data = self.payload
    
        # Calculate Aggregates (Price ranges, etc.)
        existing_price_min = self.payload.get('q_price_usd_min', 0)
        if existing_price_min and float(existing_price_min) > 0:
            # Use existing if valid
            aggregates = {
                "q_price_usd_min": self.payload.get("q_price_usd_min"),
                "q_price_usd_max": self.payload.get("q_price_usd_max"),
                "price_usd_range_display": self.payload.get("price_usd_range_display", "Price Upon Request"),
                "price_usd_min": self.payload.get("price_usd_min", "N/A"),
                "price_usd_max": self.payload.get("price_usd_max", "N/A"),
                "bedrooms_min": self.payload.get("bedrooms_min", 0),
                "bedrooms_max": self.payload.get("bedrooms_max", 0),
                "size_m2_min": self.payload.get("size_m2_min", 0),
                "size_m2_max": self.payload.get("size_m2_max", 0),
                "property_type_for_filter": self.payload.get("property_type_for_filter", "N/A"),
            }
        else:
            # Calculate fresh
            aggregates = calculate_listing_aggregates(source_data)
    
        # Calculate Inventory Status
        inventory_summary = calculate_inventory_summary(source_data)
    
        # Analyze Images (Visual Intelligence)
        visual_summary = summarize_visual_intelligence(source_data.get('images', []))
    
        # Setup Coordinates
        latitude = source_data.get('gmaps_lat')
        longitude = source_data.get('gmaps_lng')
        self.coords = (latitude, longitude) if latitude and longitude else None
    
        # --- CONSTRUCT THE MASTER BRIEFING (Fixes the KeyError) ---
        self.master_briefing = {
            "property_info": {
                "development_name": self.dev_name,
                "latitude": latitude,
                "longitude": longitude,
                "source_payload": source_data
            },
            "structured_data": {
                "listing_aggregates": aggregates,
                "inventory_summary": inventory_summary
            },
            "external_context": {
                "investment_market_facts": [],  # Empty (Skipped)
                "lifestyle_atmosphere_facts": [],  # Empty (Skipped)
                "geospatial_intelligence": {
                    "reverse_geocoded_address": {"formatted_address": source_data.get('gmaps_formatted_address')}
                }
            },
            "visual_intelligence_summary": visual_summary,
            "city_investment_analysis": None
        }
        self.raw_vector_intelligence = {'investment_context': ""}
    
        # --- 3. Run Creative Pipeline ---
        # This generates the Brand Identity and SEO titles
        self._run_strategy_and_creative_pipeline()
    
        logger.warning("--- Generating Final Page Content (Writer Mode Only) ---")
    
        # --- 4. Inventory Processing ---
        processed_inventory = self._process_and_group_inventory()
    
        # --- 5. Tone & Style Selection ---
        property_type = source_data.get('property_type', 'default')
        selected_tone_key = random.choice(TONE_STRATEGIES.get(property_type, TONE_STRATEGIES['default']))
        dynamic_writing_style = WRITING_TONES[selected_tone_key]
    
        # Set Defaults for missing Tribunal Data
        grounding_data = {
            'investment_confidence_tier': 'Standard',
            'honest_angle': 'Market standard analysis.',
            'bear_risk_detail': 'General market conditions.',
            'narrative_mandate': 'Focus on property features.'
        }
    
        self.investment_confidence_tier = "Standard"
        self.master_briefing['honest_angle'] = grounding_data['honest_angle']
        self.master_briefing['bear_case'] = grounding_data['bear_risk_detail']
    
        # --- 6. Assemble Common Variables ---
        common_vars = self._assemble_common_vars(dynamic_writing_style, processed_inventory)
        # Inject defaults into common_vars
        common_vars['narrative_mandate'] = grounding_data['narrative_mandate']
        common_vars['investment_confidence_tier'] = grounding_data['investment_confidence_tier']
        common_vars['honest_angle'] = grounding_data['honest_angle']
        common_vars['bear_case'] = grounding_data['bear_risk_detail']
    
        # --- 7. Generate Content (Visual Thesis & Investment Summary REMOVED) ---
        investment_thesis_html_content = ""  # Removed
        investment_summary_html_content = ""  # Removed
    
        # C. Neighborhood (Geospatial)
        neighborhood_html_content = self.payload.get("neighborhood_html")
        if neighborhood_html_content and len(neighborhood_html_content) > 200:
            logger.info("Found existing neighborhood_html. Skipping generation.")
        elif self.coords:
            logger.info("Calling geospatial agent...")
            neighborhood_html_content = discover_and_write_neighborhood_section(
                strategic_positioning_statement=json.dumps(self.strategic_positioning_statement),
                development_name=self.dev_name, property_coords=self.coords,
                dynamic_writing_style=dynamic_writing_style,
                headline=self.creative_hooks.get("neighborhood_headline", "The Location"),
                api_cache=self.google_api_cache
            )
        else:
            neighborhood_html_content = "<p>Neighborhood information is currently being updated.</p>"
    
        # D. Categorized Amenities
        wellness_html, social_html, services_html = "", "", ""
        amenities_data = {}
        try:
            logger.info("Generating categorized amenities...")
            amenities_json_str = call_llm_with_retry(
                prompts.prompt_section_amenities_categorized.format(**common_vars),
                max_tokens=2048, model=LLM_TEXT_MODEL, json_mode=True
            )
            if amenities_json_str:
                amenities_data = json.loads(amenities_json_str)
                wellness_html = _clean_and_validate_html(amenities_data.get("wellness_and_recreation_html", ""),
                                                         self.dev_name, "Amenities - Wellness")
                social_html = _clean_and_validate_html(amenities_data.get("social_and_entertainment_html", ""),
                                                       self.dev_name, "Amenities - Social")
                services_html = _clean_and_validate_html(amenities_data.get("services_and_comfort_html", ""), self.dev_name,
                                                         "Amenities - Services")
        except Exception as e:
            logger.error(f"Amenities generation failed: {e}")
    
        # E. Financial Components
        exchange_rates = get_exchange_rate()
        closing_costs_html_content = create_closing_costs_html(
            unit_prices=source_data.get('unit_prices', []),
            exchange_rate=exchange_rates.get('MXN') if exchange_rates else 0,
            city=source_data.get('city', '')
        )

        hoa_data = None
        hoa_estimation_html_content = ""
        hoa_fee_from_source = source_data.get('hoa_fee')
        is_fee_valid = False

        if hoa_fee_from_source and str(hoa_fee_from_source).strip().lower() not in ['n/a', '', 'tbd']:
            try:
                if float(hoa_fee_from_source) > 0: is_fee_valid = True
            except:
                pass

        if is_fee_valid:
            hoa_estimation_html_content = create_confirmed_hoa_html(
                hoa_fee_value=hoa_fee_from_source,
                amenities_list=source_data.get('amenities_list', []),
                dev_name=self.dev_name
            )
        else:
            try:
                hoa_prompt = prompts.prompt_estimate_hoa_fees.format(
                    price_usd_range_display=self.master_briefing['structured_data']['listing_aggregates'].get(
                        'price_usd_range_display', 'N/A'),
                    **common_vars
                )
                hoa_json_str = call_llm_with_retry(hoa_prompt, max_tokens=512, model=LLM_TEXT_MODEL, json_mode=True)
                if hoa_json_str:
                    hoa_data = json.loads(hoa_json_str)
                    hoa_estimation_html_content = create_hoa_estimation_html(hoa_data)
            except Exception as e:
                logger.error(f"HOA estimation failed: {e}")

        investment_calculator_html_content = self.create_investment_calculator_html(hoa_data)


        # F. Remaining Creative Sections
        logger.info("Generating creative sections (Intro, Vision)...")
        inventory_table = common_vars.get('inventory_html_table', '<p>Inventory details are currently being updated.</p>')
    
        # --- CLEAN AND UNIFORM FORMATTING APPLIED HERE ---
        
        # 1. Introduction
        if self.is_resale:
            intro_prompt = prompts.prompt_section_introduction_resale
        else:
            intro_prompt = prompts.prompt_section_introduction
            
        raw_intro = call_llm_with_retry(intro_prompt.format(**common_vars), max_tokens=1024, model=LLM_TEXT_MODEL)
        intro_html = _clean_and_validate_html(raw_intro, self.dev_name, "Introduction", apply_wrapper=True)


        # 2. Vision & Concept
        raw_vision = call_llm_with_retry(prompts.prompt_section_vision_from_arguments_html.format(**common_vars), max_tokens=2048, model=LLM_TEXT_MODEL)
        vision_html = _clean_and_validate_html(raw_vision, self.dev_name, "Vision and Concept", apply_wrapper=True)

        # 3. Neighborhood (Wrap the output from the agent)
        # We assume discover_and_write_neighborhood_section returns a raw HTML string.
        # We pass apply_wrapper=True to box it up.
        neighborhood_final_html = _clean_and_validate_html(neighborhood_html_content, self.dev_name, "Neighborhood", apply_wrapper=True)

        
        # 4. Amenities 
        wellness_html = _clean_and_validate_html(amenities_data.get("wellness_and_recreation_html", ""), self.dev_name, "Amenities - Wellness", apply_wrapper=True)
        social_html = _clean_and_validate_html(amenities_data.get("social_and_entertainment_html", ""), self.dev_name, "Amenities - Social", apply_wrapper=True)
        services_html = _clean_and_validate_html(amenities_data.get("services_and_comfort_html", ""), self.dev_name, "Amenities - Services", apply_wrapper=True)

        # 5. Residences / Inventory
        # FIX: Do not generate text. Just use the pre-calculated HTML table.
        inventory_section_html = inventory_table

        page_content = {
            "introduction_html": intro_html,
            "vision_and_concept_html": vision_html,
            "wellness_and_recreation_html": wellness_html,
            "social_and_entertainment_html": social_html,
            "services_and_comfort_html": services_html,
            "residences_html": inventory_section_html, # <--- Direct table assignment
            "inventory_table_html": inventory_table,
            "neighborhood_html": neighborhood_final_html,
            "investment_thesis_html": investment_thesis_html_content,  
            "investment_summary_html": investment_summary_html_content,  
            "financing_plans_html": common_vars.get('financing_plans_table_html', ''),
            "closing_costs_html": closing_costs_html_content,
            "hoa_estimation_html": hoa_estimation_html_content,
            "investment_calculator_html": investment_calculator_html_content
        } 

        # --- 8. Save to Qdrant ---
        seo_metadata = {
            "seo_title": self.creative_hooks.get("seo_title"),
            "meta_description": self.creative_hooks.get("meta_description"),
            "h1_title": self.creative_hooks.get("page_h1_title")
        }
        self._save_to_qdrant(seo_metadata, page_content, processed_inventory)


    def _save_to_qdrant(self, seo_metadata: dict, page_content: dict, processed_inventory: list):
        """
        [DEFINITIVE VERSION 3.3 - CORRECTED METHOD CALL]
        Assembles the final payload and saves the complete listing to Qdrant.
        This version fixes a NameError by correctly calling process_delivery_date
        as a class method using `self.`.
        """
        logger.info("Assembling final payload and saving to Qdrant...")
        source = self.master_briefing['property_info']['source_payload']
        inventory_summary = self.master_briefing['structured_data']['inventory_summary']
    
        # --- Generate Developer Profile from source data ---
        developer_name, developer_details_html = _create_developer_profile_html(
            source.get('developer_details')
        )
    
        # --- [CORRECTED CALL] Process the delivery date using the class method ---
        delivery_text = source.get('delivery')
        processed_delivery_data = self.process_delivery_date(delivery_text)
    
        # --- NEW: Generate Analytical Inventory Summary ---
        inventory_analysis_summary = []
        for group in processed_inventory:
            total = group.get('total_count_in_group', 0)
            available = group.get('available_count', 0)
    
            # Calculate Sold Metrics
            sold = total - available
            sold_pct = 0
            if total > 0:
                sold_pct = round((sold / total) * 100, 1)  # One decimal place
    
            # Determine Velocity Status (Consistent logic with your text generator)
            velocity_status = "Stable"
            if sold_pct >= 85:
                velocity_status = "Sold Out / Scarcity"
            elif sold_pct >= 60:
                velocity_status = "High Demand"
            elif sold_pct <= 15 and available > 5:
                velocity_status = "High Inventory / Early Stage"
    
            # --- [ADDED] Calculate Size Range for Price/m2 Analysis ---
            units_in_group = group.get('all_units_in_group', [])
            sizes_m2 = []
            for u in units_in_group:
                s = _get_unit_size_m2(u)
                if s and s > 0:
                    sizes_m2.append(s)
    
            size_min = min(sizes_m2) if sizes_m2 else 0
            size_max = max(sizes_m2) if sizes_m2 else 0
            # ---------------------------------------------------------
    
            inventory_analysis_summary.append({
                "typology_name": group.get('name'),
                "total_units": total,
                "available_units": available,
                "sold_units": sold,
                "sold_percentage": sold_pct,
                "velocity_status": velocity_status,
                "price_min_usd": group.get('starting_price_usd'),
                "price_max_usd": group.get('max_price_usd'),
                "size_m2_min": size_min,  # NEW
                "size_m2_max": size_max  # NEW
            })
    
        # --- Create the structured inventory list for the frontend ---
        frontend_inventory_groups = []
        for group in processed_inventory:
            rep_unit = group.get("representative_unit", {})
    
            # --- Robust fallback for image_url ---
            image_url = None
            if unit_images := rep_unit.get("image_urls"):
                if isinstance(unit_images, list) and unit_images:
                    image_url = unit_images[0]
            elif top_level_images := source.get('images'):
                if isinstance(top_level_images, list) and top_level_images:
                    first_image = top_level_images[0]
                    if isinstance(first_image, dict):
                        image_url = first_image.get('srcset', {}).get('default', first_image.get('url'))
            # --- End image fallback ---
    
            frontend_inventory_groups.append({
                "name": group.get("name"),
                "schema_type": group.get("schema_type"),
                "anchor_slug": group.get("anchor_slug"),
                "available_count": group.get("available_count"),
                "starting_price_usd": group.get("starting_price_usd"),
                "max_price_usd": group.get("max_price_usd"),
                "bedrooms": rep_unit.get("bedrooms"),
                "size_m2": _get_unit_size_m2(rep_unit),
                "image_url": image_url
            })
    
        final_visual_summary = self.master_briefing.get('visual_intelligence_summary')
        if not final_visual_summary and "visual_intelligence_summary" in self.payload:
            final_visual_summary = self.payload["visual_intelligence_summary"]
    
        new_data_payload = {
            "development_name": self.dev_name, "city": source.get('city', 'N/A'),
            "latitude": self.master_briefing['property_info'].get('latitude'),
            "longitude": self.master_briefing['property_info'].get('longitude'),
            "last_generation_status": "success", "script_version": "17.1.0",
            "seo_title": seo_metadata.get("seo_title"),
            "meta_description": seo_metadata.get("meta_description"),
            "h1_title": seo_metadata.get("h1_title"),
            "generation_timestamp": datetime.now().isoformat(),
            # --- [ADDED] The two new fields for Webflow ---
            "visual_intelligence_summary": self.master_briefing.get('visual_intelligence_summary'),
            "delivery_status_text": processed_delivery_data['delivery_status_text'],
            "delivery_sort_date": processed_delivery_data['delivery_sort_date'],
            # ---
            "model_used": LLM_TEXT_MODEL,
            "strategic_positioning_statement_generated": self.strategic_positioning_statement,
            "creative_hooks_generated": self.creative_hooks,
            "investment_confidence_tier": self.investment_confidence_tier,
            "sold_percentage": inventory_summary.get('sold_percentage'),
            "developer_name": developer_name,
            "developer_details_html": developer_details_html,
            "inventory_groups_json": json.dumps(frontend_inventory_groups),
            "inventory_analysis_summary": inventory_analysis_summary,
            **page_content,
            **self.master_briefing['structured_data']['listing_aggregates']
        }
    
        # Preserve specific, valuable fields from the original payload if they exist
        if "human_enrichment_rules" in self.payload:
            new_data_payload["human_enrichment_rules"] = self.payload["human_enrichment_rules"]
    
        if "images" in self.payload:
            new_data_payload["images"] = self.payload["images"]
    
        if "amenity_showcase_images" in self.payload:
            logger.info("Preserving existing 'amenity_showcase_images' field.")
            new_data_payload["amenity_showcase_images"] = self.payload["amenity_showcase_images"]
    
        final_payload = {**self.payload, **new_data_payload}
    
        json_ld_dictionary = build_json_ld(processed_inventory, final_payload, self.dev_name)
        final_payload['json_ld_data'] = json.dumps(json_ld_dictionary)
    
        self.qc.upsert(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            points=[models.PointStruct(id=self.point_id, payload=final_payload, vector={})],
            wait=True
        )
    
        logger.info(
            f"Successfully saved listing for {self.dev_name} with processed delivery date fields."
        )


    def save_failure_record(self, error_message: str):
        """Saves a failure record to Qdrant for debugging."""
        failure_payload = {
            "last_generation_status": "failed",
            "error_message": str(error_message),
            "generation_timestamp": datetime.now().isoformat(),
            "script_version": "14.3.1"
        }
        final_payload = {**self.payload, **failure_payload, "development_name": self.dev_name}
        self.qc.upsert(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, points=[models.PointStruct(id=self.point_id, payload=final_payload, vector={})], wait=True)



def main(args):
    """
    Main synchronization process.
    FINAL CORRECTED LOGIC (v4.0): Uses 'rivieramaya-reai' as the source of truth
    and employs a 'smart_merge_payloads' function to ensure foundational data
    like 'bedrooms' is never accidentally overwritten by an empty field from
    the destination collection. Adds enhanced diagnostic logging.
    """
    logger.info(f"--- Starting SEO Listing Synchronizer v{SCRIPT_VERSION} (Mode: {args.mode.upper()}) ---")
    
    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=120)
    google_api_quota_manager = GeminiVisionQuotaManager(daily_limit=900)
    setup_seo_collection(qc)

    logger.info("Initializing persistent API cache...")
    api_cache = diskcache.Cache('.api_cache', expire=2592000, size_limit=1024**3)

    # STEP 1: Get the list of developments from the SOURCE OF TRUTH collection
    source_developments = []
    source_collection_name = DEV_KNOWLEDGE_COLLECTION
    
    if args.development:
        logger.info(f"Fetching single development '{args.development}' from source: '{source_collection_name}'...")
        single_dev_payload = get_development_data(qc, args.development, collection_name=source_collection_name)
        if single_dev_payload:
            source_developments.append(single_dev_payload)
    else:
        logger.info(f"Fetching all developments from source: '{source_collection_name}'...")
        source_developments = get_all_developments(qc, source_collection_name)
        
        if args.limit:
            random.shuffle(source_developments)
            source_developments = source_developments[:args.limit]

    if not source_developments:
        logger.info(f"No developments found in source collection '{source_collection_name}'. Nothing to process.")
        api_cache.close()
        return

    logger.info(f"Found {len(source_developments)} developments in source collection to process.")
    success_count, failure_count = 0, 0
    
    for i, source_payload in enumerate(source_developments):
        dev_name = source_payload.get("development_name", "Unknown")
        if not dev_name or dev_name == "Unknown":
            logger.warning(f"Skipping record {i+1} from source due to missing development name.")
            continue
            
        logger.warning(f"--- Processing [{i+1}/{len(source_developments)}]: '{dev_name}' ---")
        logger.info(f"  - Source payload loaded. Contains 'bedrooms': {source_payload.get('bedrooms')}")

        # STEP 2: Fetch the corresponding record from the SEO destination collection
        existing_seo_payload = get_development_data(qc, dev_name, collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION)
        if existing_seo_payload:
            logger.info(f"  - Found existing SEO payload. Contains 'bedrooms': {existing_seo_payload.get('bedrooms')}")
        else:
            logger.info("  - No existing SEO payload found. Will create a new one.")
            existing_seo_payload = {}

        # STEP 3: MERGE THE PAYLOADS using the new, non-destructive function
        final_payload_for_generator = smart_merge_payloads(source_payload, existing_seo_payload)
        logger.info(f"  - Final merged payload for generator. Contains 'bedrooms': {final_payload_for_generator.get('bedrooms')}")

        generator = ListingGenerator(final_payload_for_generator, qc, google_api_quota_manager, api_cache)
        
        try:
            generator.run()
            success_count += 1
        except Exception as e:
            logger.error(f"FATAL ERROR for '{dev_name}': {e}", exc_info=True)
            generator.save_failure_record(str(e))
            failure_count += 1
            
    api_cache.close()
    
    logger.warning(f"--- Run Complete --- Success: {success_count}, Failed: {failure_count}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Generate SEO-optimized real estate listings.")
    parser.add_argument('--mode', type=str, choices=['create', 'update'], default='update', help="'create' for new only, 'update' for all.")
    parser.add_argument('--development', type=str, default=None, help="Process a single development.")
    parser.add_argument('--limit', type=int, default=None, help="Limit the number of developments.")
    main(parser.parse_args())
