# -*- coding: utf-8 -*-
# Filename: price_updater.py
# Description: The main Orchestrator for the REAI Fusion Core architecture.
# VERSION: 91.0 - HITL Rule Engine

import requests
import tempfile
import os
import json
import re
import logging
import gc
import base64
from pathlib import Path
import fitz  # PyMuPDF
from qdrant_client import QdrantClient, models
import sys
import time
from datetime import datetime
import io
import argparse
from dotenv import load_dotenv
from typing import Optional, Dict, Any, List, Type, TypeVar, Tuple, Annotated
from collections import Counter, defaultdict
import concurrent.futures
import math
from rapidfuzz import process, fuzz

# --- Pydantic Models for AI Responses ---
from pydantic import BaseModel, Field, ValidationError, AliasPath, AliasChoices, model_validator

# --- Google and CloudConvert API Client Libraries ---
# NOTE: genai/Google imports kept for potential fallback; primary LLM is now OpenRouter
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from googleapiclient.errors import HttpError
import cloudconvert
from PIL import Image
from google.api_core import exceptions
from openai import OpenAI

# --- Load environment variables at the start of the script ---
load_dotenv()

# --- Local Module Imports ---
from ingestion.universal_extractor import (
    ExtractedUnit,
    PricingOption,
    FinalExtractionResponse,
    HeaderSurveyorMap,
    UnitSurveyorMap,
    EnrichedMap,
    EnrichedUnit,
    HEADER_SURVEYOR_PROMPT,
    UNIT_SURVEYOR_PROMPT,
    LOGICAL_SYNTHESIZER_PROMPT_V2,
    FINAL_EXTRACTOR_PROMPT,
    DocumentType,
    VISUAL_CONTEXT_SURVEYOR_PROMPT,
    COLOR_AVAILABILITY_SURVEYOR_PROMPT,
    UnitGroupingResponse,
    UNIT_GROUPER_PROMPT,
    HOLISTIC_AVAILABILITY_SURVEYOR_PROMPT,
    FINAL_SYNTHESIZER_PROMPT,
    UNIT_BOX_SURVEYOR_PROMPT,
    # ZONE_SURVEYOR_PROMPT, <--REMOVED: This agent is deprecated in favor of HITL rules
    COLUMN_SURVEYOR_PROMPT,
    GRAPHICAL_FINAL_EXTRACTOR_PROMPT,
    DiscoveryResponse,  # <-- ADD THIS
    DISCOVERY_PROMPT,  # <-- ADD THIS
    SURGICAL_EXTRACTION_PROMPT,  # <-- ADD THIS
    UnitRowMatchResponse,
    UNIT_ROW_MATCHER_PROMPT,
    UnitRowMatch,
    LOGICAL_MATCHER_PROMPT,
    LogicalMatchResponse,
    HOLISTIC_MAP_EXTRACTOR_PROMPT,
    GraphicalDiscoveryResponse,
    GRAPHICAL_DISCOVERY_PROMPT,
    GRAPHICAL_SURGICAL_EXTRACTOR_PROMPT,
    HOLISTIC_GRAPHICAL_DISCOVERY_PROMPT,
    DocumentClassification,
    HOLISTIC_DISCOVERY_PROMPT,
    SURGICAL_CORRECTION_PROMPT,
    DUPLICATE_DISAMBIGUATION_PROMPT,
    VISUAL_AVAILABILITY_SURVEYOR_PROMPT,
    SURGICAL_BATCH_EXTRACTION_PROMPT,
    BROCHURE_DISCOVERY_PROMPT,
    BROCHURE_SURGICAL_EXTRACTION_PROMPT
)

from core import services
from core.services import PROPERTY_TYPE_NORMALIZATION_MAP, get_drive_file_metadata, download_drive_file_public
from typing import Optional, Dict, Any, List, Type, TypeVar, Tuple

# Generic Pydantic Model Type
T = TypeVar('T', bound=BaseModel)

# ==============================================================================
# === SELF-HEALING CONSTANTS
# ==============================================================================
FIELD_SYNONYM_MAP = {
    "candidate_paths": ["price_list_documents", "candidates", "file_paths"],
    "units": ["extracted_units", "unit_data"],
    "currency": ["currency_code", "currency_type", "currency_name"],
    "unit": ["unit_id", "unit_name", "unit_identifier"],
    "property_type": ["type", "unit_type"],
    "bedrooms": ["beds", "bds", "bedroom_count"],
    "total_sqft": ["sqft", "area_sqft", "total_area_sqft"],
    "total_m2": ["m2", "area_m2", "total_area_m2"],
    "pricing_options": ["prices", "price_options", "plans"],
    "plan_name": ["name", "plan"],
    "grid_cells": ["cells", "grid"],
    "cell_id": ["id", "cellId", "cell_identifier"],
    "bounding_box": ["box_2d", "bbox", "coordinates", "bounds"],
    "surveyed_headers": ["headers", "titles"],
    "header_text": ["text", "header"],
    "inferred_context": ["context", "data"],
    "surveyed_unit_rows": ["units", "unit_rows"],
    "unit_id_text": ["unit_id", "unit_text", "id_text"],
    "enriched_units": ["units", "enriched_data"],
    "structural_context": ["structure", "header_context"],
    "visual_context": ["visual", "color_context"]
}

CORRECTION_PROMPT_TEMPLATE = """
    You are a JSON correction AI. The following JSON failed Pydantic validation.
    ---
    VALIDATION ERROR:
    {validation_error}
    ---
    PROBLEMATIC JSON:
    {raw_json}
    ---
    Your ONLY task is to return a corrected and valid JSON object that strictly adheres to the schema implied by the validation error. Return ONLY the JSON object itself, with no additional text or explanations.
    """


# ==============================================================================
# === 1. PYDANTIC SCHEMAS FOR ORCHESTRATOR AGENTS
# ==============================================================================
# --- NEW BATCH MODEL ---

class BatchExtractionResponse(BaseModel):
    """
    Container for extracted units.
    Includes validators to enforce schema parity with the original Surgical Extractor.
    """
    units: List[ExtractedUnit] = Field(description="The list of extracted details.")

    @model_validator(mode='before')
    @classmethod
    def normalize_structure(cls, v: Any) -> Any:
        # 1. Sanity Check
        if not isinstance(v, dict) or 'units' not in v:
            return v

        units_list = v['units']
        if not isinstance(units_list, list):
            return v

        for unit in units_list:
            if not isinstance(unit, dict): continue

            # --- FIX 1: Unit ID Aliases ---
            if 'unit' not in unit:
                for alias in ['unit_number', 'id', 'unit_id']:
                    if alias in unit:
                        unit['unit'] = unit.pop(alias)
                        break

            # --- FIX 2: Property Type (String -> List) ---
            pt = unit.get('property_type')
            if isinstance(pt, str):
                if "," in pt:
                    unit['property_type'] = [x.strip() for x in pt.split(",")]
                else:
                    unit['property_type'] = [pt]
            elif pt is None:
                unit['property_type'] = ["Unknown"]

            # --- FIX 3: Pricing Options (Flat -> Nested) ---
            if 'pricing_options' not in unit or not unit['pricing_options']:
                flat_price = unit.pop('price', None)
                if flat_price is not None:
                    unit['pricing_options'] = [{
                        "plan_name": "List Price",
                        "price": flat_price
                    }]
                else:
                    unit['pricing_options'] = []

            # --- FIX 4: Area Mismatch (total_area_m2 -> total_m2) ---
            # This fixes the silent data loss.
            if 'total_m2' not in unit:
                for bad_key in ['total_area_m2', 'area_m2', 'm2']:
                    if bad_key in unit:
                        unit['total_m2'] = unit.pop(bad_key)
                        break

            # --- FIX 5: Area Mismatch (total_area_sqft -> total_sqft) ---
            if 'total_sqft' not in unit:
                for bad_key in ['total_area_sqft', 'area_sqft', 'sqft']:
                    if bad_key in unit:
                        unit['total_sqft'] = unit.pop(bad_key)
                        break

            # --- FIX 6: Clean Availability (Prevent Early Defaulting) ---
            # If availability is missing or explicitly "Unknown", set to None.
            # This ensures the Visual Surveyor knows it has a clean slate.
            if 'availability' not in unit or not unit['availability']:
                 unit['availability'] = None
            elif str(unit['availability']).lower() == 'unknown':
                 unit['availability'] = None

        return v

class AvailabilityOverride(BaseModel):
    """Contains the unit ID and its corrected availability based on visual cues."""
    # Maps 'unit_id' (preferred) or 'unit_id_text' (common AI output)
    unit_id: str = Field(
        description="The identifier of the unit (e.g., '1', 'A-101').",
        validation_alias=AliasPath("unit_id") or AliasPath("unit_id_text")
    )
    # Maps 'availability_status' (preferred) or 'status' (common AI output)
    availability_status: str = Field(
        description="The visually determined availability status (e.g., 'Available', 'Sold', 'Reserved').",
        validation_alias=AliasPath("availability_status") or AliasPath("status")
    )


class AvailabilityOverrideResponse(BaseModel):
    """The output of the Availability Surveyor Agent."""
    overrides: List[AvailabilityOverride] = Field(
        description="A list of units and their visually determined availability statuses.",
        # Although the prompt asks for 'overrides', this handles the model outputting
        # a list with a different root key if necessary.
        validation_alias=AliasPath("overrides")
    )


class DiscoveredUnit(BaseModel):
    """A granular representation of a single unit found on a page."""
    unit_id: str = Field(description="The primary identifier text for the unit, e.g., '11'.")
    context: Optional[str] = Field(
        description="The specific, differentiating context for THIS unit if its ID is duplicated, e.g., 'Nivel 2', 'Modelo B'.")


class PageDiscovery(BaseModel):
    """Describes the units and context found on a single page."""
    page_number: int = Field(description="The 1-based index of the page in the document.")
    location_context: str = Field(
        description="The primary, page-level context for this page, e.g., 'Tower A', 'Phase 1'.")
    # --- THIS IS THE KEY CHANGE ---
    # FROM: discovered_units: List[str]
    # TO:
    discovered_units: List[DiscoveredUnit] = Field(
        description="A list of all unique unit identifiers found specifically on this page, each with its own specific context if needed.")


class HolisticDiscoveryResponse(BaseModel):
    """The output of the Holistic Discovery Agent, mapping the entire document."""
    # This class requires NO changes, as it just uses PageDiscovery.
    pages: List[PageDiscovery] = Field(
        description="A list of all pages that contain discoverable units, each with its own context.")


class DisambiguationInfo(BaseModel):
    """Contains the unique context for a single instance of a duplicated unit ID."""
    original_index: int = Field(description="The 0-based index of the unit in the original list provided to the agent.")
    differentiating_context: str = Field(
        description="The unique context for this unit, e.g., 'Floor 5', 'Tower B', or 'Phase 2, Building C'.")


class DisambiguationResponse(BaseModel):
    """The output of the Disambiguation Agent."""
    disambiguated_units: List[DisambiguationInfo] = Field(
        description="A list containing the unique context for each of the duplicated units.")


class SurgicalCorrectionResponse(BaseModel):
    """A generic container for surgically extracted fields. Uses a dictionary for flexibility."""
    corrected_data: Dict[str, Any] = Field(
        description="A dictionary containing the corrected data, e.g., {'bedrooms': 2.0, 'total_m2': 150.5}")


class CandidateFile(BaseModel):
    file_id: str = Field(description="The unique Google Drive file ID.")
    full_path: str = Field(description="The full, human-readable path to the file.")


class TieredSourceOfTruthCandidates(BaseModel):
    tier_1_paths: List[CandidateFile] = Field(
        description="High-confidence documents like price lists or availability maps.", default_factory=list)
    tier_2_paths: List[CandidateFile] = Field(description="Lower-confidence fallback documents like general brochures.",
                                              default_factory=list)


def normalize_inventory(v):
    # If AI returns {'inventory': [...]}, extract the list
    if isinstance(v, dict) and 'inventory' in v: return v['inventory']
    if isinstance(v, dict) and 'units' in v: return v['units']
    return v


class ReferenceUnit(BaseModel):
    """
    Represents a single unit in the master inventory.
    Configured with extensive aliases to catch inconsistent AI capitalization.
    """
    unit_id: str = Field(
        validation_alias=AliasChoices(
            # Standard snake_case
            'unit_id', 'unitId',
            # Title Case / Spaces (The current failure point)
            'Unit ID', 'Unit Id', 'Unit id', 'UNIT ID',
            # Simple variations
            'id', 'Id', 'ID',
            'unit', 'Unit', 'UNIT',
            # Combined
            'UnitID', 'Unit_ID',
            # Symbol variations
            'Unit #', 'unit #'
        )
    )

    location_context: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            # Standard
            'location_context', 'locationContext',
            # Simple
            'location', 'Location', 'LOCATION',
            'context', 'Context', 'CONTEXT',
            # Context specific
            'building', 'Building', 'BUILDING',
            'tower', 'Tower', 'TOWER',
            'phase', 'Phase', 'PHASE'
        )
    )


class ReferenceInventory(BaseModel):
    """
    Wrapper for the list of units.
    Includes a self-healing validator to handle dynamic root keys (e.g. {"Distrito Playa": [...]})
    AND raw lists returned by the AI.
    """
    units: List[ReferenceUnit] = Field(
        validation_alias=AliasChoices(
            'units', 'Units', 'UNITS', 'inventory', 'Inventory', 'INVENTORY', 'list', 'List', 'LIST', 'data', 'Data'
        )
    )

    @model_validator(mode='before')
    @classmethod
    def normalize_root_key(cls, v: Any) -> Any:
        # FIX: Handle raw list input directly (AI returns [{}, {}] instead of {"units": [...]})
        if isinstance(v, list):
            return {'units': v}

        # If the AI returns a dict with a single key that is NOT 'units' (like 'Distrito Playa'),
        # and the value is a list, map it to 'units'.
        if isinstance(v, dict):
            if any(k in v for k in ['units', 'inventory', 'list', 'data']):
                return v
            if len(v) == 1:
                key = next(iter(v))
                if isinstance(v[key], list):
                    return {'units': v[key]}
        return v


class GraphicalSurgicalResponse(BaseModel):
    """
    Universal Adapter Model.
    Accepts Single Objects, Lists, or Wrapped Lists and normalizes them
    into a consistent list of ExtractedUnit objects.
    """
    units: List[ExtractedUnit]

    @model_validator(mode='before')
    @classmethod
    def normalize_ai_output(cls, v: Any) -> Any:
        # CASE 1: AI returned a plain List -> [ {u1}, {u2} ]
        # Action: Wrap it in a dictionary
        if isinstance(v, list):
            return {"units": v}

        # CASE 2: AI returned a single Dictionary (Unit Object) -> { "unit": "403" }
        # Action: Wrap it in a list, then in a dictionary
        if isinstance(v, dict):
            # Check if it's already wrapped (has 'units' key)
            if "units" in v:
                return v
            # Otherwise, it's a raw unit object
            return {"units": [v]}

        return v


# Define this GLOBALLY so the class method can see it
REFERENCE_PROMPT = """
    Analyze the provided real estate document image(s) to create a "Master Reference List" of every saleable unit. Your task is to correctly partition the full identifier for each unit into its unique `unit_id` and its shared `location_context`.

    **CRITICAL: CLEAN IDS ONLY**
    - The `unit_id` must be the SHORTEST possible identifier.
    - DO NOT include words like "House", "Villa", "Residence", "Depto", "Unit" in the `unit_id`.
    - BAD: "Lot 8 House A"
    - GOOD: "8A" (or split: unit_id="A", location_context="Lot 8")
    - BAD: "Villa 101"
    - GOOD: "101"

    **Core Principle: The Uniqueness Test**
    - The **`unit_id`** is the most specific, granular identifier required to make a unit unique within the document. It often includes numbers (101, PH-2), lot numbers (Lot 18), or specific names (Villa Emma).
    - The **`location_context`** is the broader, higher-level information that is SHARED by a group of units, such as a building name (Torre Agua), a phase (Phase 2), or a neighborhood (Aldea Zama).

    **CRITICAL RULE FOR DUPLICATE IDs:**
    If you see multiple units with the **EXACT SAME ID** (e.g., "Unit 201" on Level 2 AND "Unit 201" on Level 3), you **MUST** list them as separate entries in your output. 
    - Entry 1: unit_id="201", location_context="Level 2"
    - Entry 2: unit_id="201", location_context="Level 3"
    
    **DO NOT** merge them. **DO NOT** assume they are duplicates to be removed. If they have different prices, sizes, or floors, they are distinct units.


    Follow these examples of how to correctly partition different formats:

    ---
    **Example 1: High-Rise Building Format**
    - Full Identifier in Document: "Torre Sol, Depto 204"
    - **Correct Partition:**
      - `unit_id`: "204"
      - `location_context`: "Torre Sol"
    - **Reasoning:** "204" is not unique by itself if there are multiple towers. "Torre Sol" is the shared context for all units in that building.

    ---
    **Example 2: Horizontal Community / Land Lot Format**
    - Full Identifier in Document: "Phase 2, Manzana 5, Lot 12"
    - **Correct Partition:**
      - `unit_id`: "Lot 12"
      - `location_context`: "Phase 2, Manzana 5"
    - **Reasoning:** "Lot 12" is the specific property. "Phase 2, Manzana 5" is the block where multiple lots are located.

    ---
    **Example 3: Complex Villa or Lot Format**
    - Full Identifier in Document: "LOT 08 MZA 09 VILLA EMMA" in the "ALDEA ZAMA" neighborhood.
    - **Correct Partition:**
      - `unit_id`: "LOT 08 MZA 09 VILLA EMMA"
      - `location_context`: "ALDEA ZAMA"
    - **Reasoning:** "VILLA EMMA" might be a model name that repeats. The entire string "LOT 08 MZA 09 VILLA EMMA" is the fully unique identifier for that specific property. "ALDEA ZAMA" is the broader neighborhood shared by many such properties.

    ---

    Apply this logic consistently. Your final output must be a single JSON object containing the complete inventory, correctly partitioned according to these principles.
    """


# ==============================================================================
# === 2. HELPER FUNCTIONS
# ==============================================================================

def get_dominant_color_in_area(page: fitz.Page, bounding_box: fitz.Rect) -> Optional[Tuple[int, int, int]]:
    """
    Renders the exact area of the bounding_box into pixels
    and finds the most common (dominant) color that is NOT
    pure white (default background) or pure black (text).
    """
    # Sanity check the bounding box
    if not bounding_box or bounding_box.is_empty or bounding_box.width <= 0 or bounding_box.height <= 0:
        logging.warning(f"[get_dominant_color] Invalid bounding box: {bounding_box}")
        return None

    try:
        pix = page.get_pixmap(clip=bounding_box, dpi=72, alpha=False)
    except Exception as e:
        logging.error(f"[get_dominant_color] Error rendering pixmap for bbox {bounding_box}: {e}")
        return None

    samples = pix.samples
    if not samples:
        logging.warning(f"[get_dominant_color] No pixel samples found for bbox {bounding_box}. Area might be empty.")
        return None

    pixels = []
    for i in range(0, len(samples), 3):
        if i + 2 < len(samples):
            pixels.append((samples[i], samples[i + 1], samples[i + 2]))

    if not pixels:
        logging.warning(f"[get_dominant_color] Could not construct pixel list for bbox {bounding_box}.")
        return None

    try:
        color_counts = Counter(pixels)
        top_5_colors = color_counts.most_common(5)

        for color, count in top_5_colors:
            r, g, b = color

            # Check for pure white (background)
            if r > 250 and g > 250 and b > 250:
                continue

                # Check for pure black (text)
            if r < 5 and g < 5 and b < 5:
                continue

            # This is the first dominant color that isn't
            # pure white or pure black. This is our candidate.
            return color

        # If we get here, the only colors found were white/black.
        # The row is not colored. Return white as the default.
        return (255, 255, 255)

    except Exception as e:
        logging.error(f"Error counting colors: {e}")
        return None


def _find_best_unit_match_in_page(page: fitz.Page, target_unit_id: str, cutoff_score=80) -> Optional[fitz.Rect]:
    """
    Finds the best fuzzy match for a unit ID from all text "lines" on a page.

    Args:
        page: A fitz.Page object.
        target_unit_id: The "clean" unit ID from the AI extraction (e.g., "101-A").
        cutoff_score: The minimum match percentage (0-100).

    Returns:
        The fitz.Rect (bounding box) of the *entire line* of the best match, or None.
    """

    # === THE FIX IS HERE ===
    # 1. Get the full dictionary of the page content.
    try:
        page_dict = page.get_text("dict")
        text_blocks = page_dict.get("blocks", [])
    except Exception as e:
        logging.error(f"[FitzDetective] Error getting text dictionary from page: {e}")
        return None
    # === END FIX ===

    # Create a list of (text, rect) tuples
    candidates = []

    # 2. Iterate through blocks, THEN lines.
    for block in text_blocks:
        if block['type'] != 0:  # 0 is a text block
            continue
        for line in block.get("lines", []):
            # 3. Reconstruct the line text from its spans
            line_text = " ".join([span['text'] for span in line.get("spans", [])]).strip()
            line_rect = fitz.Rect(line['bbox'])  # The line already has a bounding box

            if not line_text:
                continue
            candidates.append((line_text, line_rect))

    if not candidates:
        return None

    # Extract just the text for the fuzzy matching process
    candidate_texts = [c[0] for c in candidates]

    # Use rapidfuzz to find the best match
    best_match = process.extractOne(
        target_unit_id,
        candidate_texts,
        scorer=fuzz.token_sort_ratio,
        score_cutoff=cutoff_score
    )

    if not best_match:
        # This is the warning you are seeing in your logs.
        # logging.warning(f"No fuzzy match found for unit '{target_unit_id}'")
        return None

    # We found a match. Get its index.
    best_match_text, score, index = best_match

    # Return the fitz.Rect of the matched line
    matched_rect = candidates[index][1]

    logging.info(
        f"[FitzDetective] Matched AI unit '{target_unit_id}' to Fitz line: '{best_match_text}' (Score: {score:.2f})")

    return matched_rect


def _save_audit_artifact(audit_dir: Optional[Path], filename: str, content: Any, is_image: bool = False):
    if not audit_dir: return
    try:
        audit_dir.mkdir(parents=True, exist_ok=True)
        file_path = audit_dir / filename
        if is_image:
            content.save(file_path)
        else:
            with open(file_path, "w", encoding="utf-8") as f:
                if isinstance(content, str):
                    f.write(content)
                else:
                    json.dump(content, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logging.error(f"Failed to save audit artifact '{filename}': {e}")


def _get_lowest_price(unit: Dict[str, Any]) -> Optional[float]:
    prices = [opt['price'] for opt in unit.get('pricing_options', []) if opt.get('price') is not None]
    return min(prices) if prices else None


def infer_dominant_currency(units: List[Dict[str, Any]]) -> str:
    """Infer a development currency while correcting inconsistent LLM labels.

    Mexican developments often have a price list without an explicit currency
    marker on every page. If most extracted prices are above $5M, treating them
    as USD makes the downstream price-per-square-metre governance reject the
    entire development. This is the magnitude rule described by the pipeline's
    extraction prompts, applied to all priced units rather than only units that
    were already labelled USD.
    """
    currency_counts = Counter(
        unit.get('currency')
        for unit in units
        if unit.get('currency') in {'MXN', 'USD'}
    )
    priced_values = [
        price
        for unit in units
        if (price := _get_lowest_price(unit)) is not None and price > 0
    ]

    high_magnitude_count = sum(price > 5_000_000 for price in priced_values)
    if len(priced_values) >= 2 and high_magnitude_count > len(priced_values) / 2:
        return 'MXN'

    return 'MXN' if currency_counts['MXN'] > currency_counts['USD'] else 'USD'


def _generate_markdown_summary(units: List[Dict[str, Any]]) -> str:
    if not units: return "No units to summarize."
    headers = ["Unit", "Type", "Beds", "SQFT", "Availability", "Lowest Price", "Currency"]
    header_line = "| " + " | ".join(headers) + " |"
    separator_line = "|-" + "-|-".join(["-" * len(h) for h in headers]) + "-|"
    rows = [header_line, separator_line]
    for unit in units:
        lowest_price = _get_lowest_price(unit)
        row_data = [
            str(unit.get("unit", "N/A")),
            str(unit.get("property_type", "N/A")),
            str(unit.get("bedrooms", "N/A")),
            str(unit.get("total_sqft", "N/A")),
            str(unit.get("availability", "N/A")),
            f"{lowest_price:,.2f}" if lowest_price is not None else "N/A",
            str(unit.get("currency", "N/A"))
        ]
        rows.append("| " + " | ".join(row_data) + " |")
    return "\n".join(rows)


def _clean_llm_json_output(raw_text: str) -> str:
    start_brace = raw_text.find('{')
    start_bracket = raw_text.find('[')

    if start_brace != -1 and (start_bracket == -1 or start_brace < start_bracket):
        end_brace = raw_text.rfind('}')
        if end_brace == -1 or start_brace > end_brace:
            logging.warning("Could not find a valid JSON object in the LLM response.")
            return ""
        return raw_text[start_brace:end_brace + 1].strip()
    elif start_bracket != -1:
        end_bracket = raw_text.rfind(']')
        if end_bracket == -1 or start_bracket > end_bracket:
            logging.warning("Could not find a valid JSON array in the LLM response.")
            return ""
        return raw_text[start_bracket:end_bracket + 1].strip()

    logging.warning(
        "Could not find a valid JSON object or array in the LLM response. The model may have returned plain text.")
    return ""


# ==============================================================================
# === 3. ORCHESTRATOR CLASS
# ==============================================================================
class Orchestrator:
    def __init__(self, args):
        self.args = args
        logging.basicConfig(level=logging.INFO,
                            format='%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')
        logging.info(f"Initializing Orchestrator (v{self.args.version})...")
        self.QDRANT_URL = os.getenv("QDRANT_URL")
        self.QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
        self.OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
        self.OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "qwen/qwen3.7-plus")
        self.GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
        self.CLOUD_CONVERT_API_KEY = os.getenv("CLOUD_CONVERT_API_KEY")
    
        self.INDEX_FILE = "index.txt"
    
        # --- MODIFIED: DEFINING SOURCE AND TARGET COLLECTIONS ---
        self.DEVELOPMENTS_COLLECTION = "seo_optimized_listings"  # Target (Write)
        self.SOURCE_COLLECTION = "rivieramaya-reai"  # Source (Read URLs)
        # ------------------------------------------------------
    
        self.MAX_API_RETRIES = 3
        self.DAEMON_SLEEP_INTERVAL_SECONDS = 3600
        self.AUDIT_DIR_BASE = Path(".audit_trail")
        self.gdrive_service = self._authenticate_gdrive()
        if not self.gdrive_service: sys.exit(1)

        # ── OpenRouter client (replaces Gemini for all OCR/extraction) ──
        if not self.OPENROUTER_API_KEY:
            logging.fatal("OPENROUTER_API_KEY is missing. Set it in .env");
            sys.exit(1)
        self.openrouter_client = OpenAI(
            api_key=self.OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
            default_headers={
                "HTTP-Referer": "https://casamigo.net",
                "X-Title": "REAI Update Pipeline",
            }
        )
        logging.info(f"OpenRouter client initialized (model=%s)", self.OPENROUTER_MODEL)

        self.qc = QdrantClient(url=self.QDRANT_URL, api_key=self.QDRANT_API_KEY, timeout=60)
        self.REVERSED_SYNONYM_MAP = {synonym: key for key, synonyms in FIELD_SYNONYM_MAP.items() for synonym in
                                     synonyms}


    def _process_brochure_document(
            self,
            all_pages_as_images: List[bytes],
            audit_dir: Path,
            document_path: str,
            file_label: str = ""
    ) -> List[ExtractedUnit]:
        """
        Runs the 'Brochure Discover -> Visual Extract' pipeline.
        Optimized for visual layouts (one unit per page) while maintaining strict schema parity.
        """
        if not all_pages_as_images:
            return []
    
        logging.info(f"[Brochure Pipeline] Processing '{file_label}'...")
    
        # --- STEP 1: BROCHURE DISCOVERY ---
        # We reuse the HolisticDiscoveryResponse model as the structure is compatible
        discovery_response = self._call_llm_agent_with_resilience(
            prompt_template=BROCHURE_DISCOVERY_PROMPT,
            model_class=HolisticDiscoveryResponse,
            agent_name="brochure_discovery_agent",
            audit_dir=audit_dir,
            images=all_pages_as_images
        )
    
        if not discovery_response or not discovery_response.pages:
            logging.warning(f"[Brochure Pipeline] No unit pages discovered in '{file_label}'.")
            return []
    
        logging.info(f"[Brochure Pipeline] Found valid unit data on {len(discovery_response.pages)} pages.")
    
        # --- STEP 2: VISUAL SURGICAL EXTRACTION ---
        units_from_brochure = []
    
        # We process pages in parallel
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            future_to_page = {}
    
            for page_info in discovery_response.pages:
                # --- START FIX: Handle Page Number Hallucinations ---
                # If the document is a single page, force index 0 regardless of what the LLM says.
                # The LLM often confuses Unit Numbers (e.g., "303") for Page Numbers.
                if len(all_pages_as_images) == 1:
                    page_index = 0
                else:
                    page_index = page_info.page_number - 1

                # Bounds Check
                if page_index < 0 or page_index >= len(all_pages_as_images):
                    logging.warning(f"[Brochure Pipeline] LLM returned Page {page_info.page_number} (Index {page_index}), which is out of bounds for {len(all_pages_as_images)} images. Skipping.")
                    continue
                # --- END FIX ---


                page_image_bytes = all_pages_as_images[page_index]
    
                # Prepare Context
                clean_label = file_label.replace(".pdf", "").replace("Brochure", "").strip()
                page_context = page_info.location_context or ""
                final_context = f"{clean_label} - {page_context}" if clean_label else page_context
    
                # Prepare Target Units String
                target_units_descriptions = []
                for u in page_info.discovered_units:
                    if u.context:
                        target_units_descriptions.append(f"{u.unit_id} (Context: {u.context})")
                    else:
                        target_units_descriptions.append(u.unit_id)
                target_units_str = ", ".join(target_units_descriptions)
    
                # Deploy Agent using the BROCHURE specific prompt but the COMMON Batch model
                future = executor.submit(
                    self._call_llm_agent_with_resilience,
                    prompt_template=BROCHURE_SURGICAL_EXTRACTION_PROMPT,
                    model_class=BatchExtractionResponse,  # <--- SAME MODEL AS PRICELIST
                    agent_name=f"brochure_extractor_p{page_info.page_number}",
                    audit_dir=audit_dir,
                    images=page_image_bytes,
                    page_num=page_info.page_number,
                    prompt_args={
                        "target_units_list": target_units_str,
                        "location_context": final_context
                    }
                )
                future_to_page[future] = page_info.page_number
    
            # Collect results
            for future in concurrent.futures.as_completed(future_to_page):
                page_num = future_to_page[future]
                try:
                    batch_response = future.result()
                    if batch_response and batch_response.units:
                        for extracted_unit in batch_response.units:
                            # Apply fallback location if missing
                            if not extracted_unit.location:
                                extracted_unit.location = final_context
    
                            # Normalization Logic (copied from Batch Extractor to ensure parity)
                            if getattr(extracted_unit, 'price', None) is not None:
                                flat_price = extracted_unit.price
                                has_options = extracted_unit.pricing_options and len(extracted_unit.pricing_options) > 0
                                if not has_options:
                                    extracted_unit.pricing_options = [{
                                        "plan_name": "List Price",
                                        "price": flat_price
                                    }]
    
                            units_from_brochure.append(extracted_unit)
                        logging.info(f"[Brochure Pipeline] Page {page_num}: Extracted {len(batch_response.units)} units.")
                    else:
                        logging.warning(f"[Brochure Pipeline] Page {page_num} returned no units.")
                except Exception as exc:
                    logging.error(f"[Brochure Pipeline] Error on Page {page_num}: {exc}")
    
        logging.info(f"[Brochure Pipeline] Extraction complete. Found {len(units_from_brochure)} units.")
    
        # --- STEP 3: RECONCILIATION ---
        # We reuse the same reconciliation logic to deduplicate and clean
        try:
            clean_units = self._reconcile_master_inventory(units_from_brochure, all_pages_as_images, audit_dir)
            return clean_units
        except Exception as e:
            logging.error(f"Reconciliation failed: {e}")
            return units_from_brochure



    def _reconcile_master_inventory(self, raw_units: List[ExtractedUnit], images: List[bytes], audit_dir: Path) -> List[
        ExtractedUnit]:
        """
        VISION-BASED RECONCILIATION (Hybrid V3).
        1. Golden Path: Checks Normalized(MasterContext + MasterID) == Normalized(RawID).
        2. Silver Path: Checks Normalized(MasterID) == Normalized(RawID).
        3. Bronze Path: Token/Fuzzy Fallback.
        """
        if not raw_units: return []
    
        logging.info(f"Asking AI to visually generate Master Inventory from {len(images)} images...")
    
        # --- STEP 1: GET THE VISUAL SOURCE OF TRUTH (SOT) ---
        master_inventory = []
        try:
            ref_response = self._call_llm_agent_with_resilience(
                prompt_template=REFERENCE_PROMPT,
                model_class=ReferenceInventory,
                agent_name="global_visual_reference_check",
                audit_dir=audit_dir,
                images=images
            )
            if ref_response and ref_response.units:
                master_inventory = ref_response.units
        except Exception as e:
            logging.error(f"Visual SOT generation failed: {e}")
    
        # Fallback
        if not master_inventory:
            logging.warning("SOT generation failed. Falling back to robust deduplication.")
            return self._simple_dedupe(raw_units)
    
        logging.info(
            f"Reconciling {len(raw_units)} raw extractions against {len(master_inventory)} Master SOT units...")
    
        final_inventory = []
        matched_raw_indices = set()
    
        # --- HELPER: LOCAL TOKENIZER ---
        # --- HELPER: LOCAL TOKENIZER (UPDATED) ---
        def get_clean_tokens(text: str) -> set:
            if not text: return set()
            # 1. Lowercase and replace symbols
            text = text.lower().replace("-", " ").replace("_", " ").replace("/", " ").replace(".", " ")
        
            # 2. Split into tokens
            tokens = re.findall(r'[a-z]+|[0-9]+', text)
        
            # 3. EXPANDED IGNORE LIST (The Fix)
            # These are noise words that should NEVER prevent a match
            IGNORE_WORDS = {
                "unit", "unidad", "lote", "lot", "no", "num", "number", "building", "torre",
                "house", "casa", "home", "villa", "residence", "residencia",
                "dept", "depto", "dpto", "departamento", "apartment", "condo",
                "ph", "penthouse", "garden", "roof", "rooftop",
                "model", "modelo", "type", "tipo", "style", "estilo",
                "level", "nivel", "floor", "piso"
            }
        
            cleaned_tokens = set()
            for t in tokens:
                if t in IGNORE_WORDS:
                    continue
                if t.isdigit():
                    cleaned_tokens.add(str(int(t)))  # Normalize 08 -> 8
                else:
                    cleaned_tokens.add(t)
            return cleaned_tokens    
        # --- STEP 2: MATCHING LOGIC ---
        for master_item in master_inventory:
            # Prepare Master Keys
            m_id = str(master_item.unit_id)
            m_ctx = str(master_item.location_context or "")
    
            # 1. Master Normalization (e.g. "120" -> "120")
            norm_master_simple = self._normalize_unit_id(m_id)
    
            # 2. Master Composite Normalization (e.g. "A" + "120" -> "a120")
            norm_master_composite = self._normalize_unit_id(f"{m_ctx} {m_id}")
    
            master_tokens = get_clean_tokens(m_id)
    
            best_candidate = None
            best_score = 0
            best_candidate_idx = -1
    
            for idx, cand in enumerate(raw_units):
                if idx in matched_raw_indices: continue
    
                c_unit = str(cand.unit)
                norm_cand = self._normalize_unit_id(c_unit)
    
                score = 0
                match_type = "None"
    
                # --- CHECK 1: GOLDEN PATH (Composite Match) ---
                # Matches Master "A" + "120" against Raw "A 120"
                if norm_master_composite and norm_cand == norm_master_composite:
                    score = 1000
                    match_type = "Composite Exact"
    
                # --- CHECK 2: SILVER PATH (Simple Exact Match) ---
                # Matches Master "120" against Raw "120"
                elif norm_master_simple and norm_cand == norm_master_simple:
                    score = 900
                    match_type = "Simple Exact"
    
                # --- CHECK 3: BRONZE PATH (Token/Fuzzy Fallback) ---
                else:
                    # Use existing token logic for messy cases
                    tokens_strict = get_clean_tokens(c_unit)
                    cand_composite_str = f"{c_unit} {cand.location or ''} {cand.model or ''}"
                    tokens_composite = get_clean_tokens(cand_composite_str)
    
                    if not master_tokens: continue
    
                    # Calc Intersection
                    common_s = master_tokens.intersection(tokens_strict)
                    common_c = master_tokens.intersection(tokens_composite)
    
                    # Recall is key here: Did we find the Master ID inside the Raw ID?
                    rec_s = len(common_s) / len(master_tokens) if master_tokens else 0
                    rec_c = len(common_c) / len(master_tokens) if master_tokens else 0
    
                    # If the Master ID is FULLY contained in the Raw ID, give it a high score
                    # This allows Master="120" to match Raw="A 120" via tokens even if normalization fails
                    if rec_s >= 1.0:
                        score = 800
                        match_type = "Token Containment"
                    elif rec_c >= 1.0:
                        score = 700
                        match_type = "Context Containment"
    
                # Apply Data Quality Boosts
                if score > 0:
                    if cand.pricing_options and len(cand.pricing_options) > 0: score += 50
                    if cand.total_sqft or cand.total_m2: score += 10
    
                    if score > best_score:
                        best_score = score
                        best_candidate = cand
                        best_candidate_idx = idx
    
            # Add Result
            if best_candidate and best_score > 0:
                final_unit = best_candidate.model_copy(deep=True)
                final_unit.unit = master_item.unit_id  # Force SOT ID
    
                # Merge Location Context (Smartly)
                if master_item.location_context:
                    current_loc = str(final_unit.location or "")
                    if master_item.location_context.lower() not in current_loc.lower():
                        if current_loc:
                            final_unit.location = f"{master_item.location_context}, {current_loc}"
                        else:
                            final_unit.location = master_item.location_context
    
                final_inventory.append(final_unit)
                matched_raw_indices.add(best_candidate_idx)
                logging.info(
                    f"MATCH: Master '{master_item.unit_id}' (Ctx: {master_item.location_context}) -> Raw '{best_candidate.unit}' (Score: {best_score} | Type: {match_type})")
            else:
                logging.warning(f"NO MATCH found for Master Unit: '{master_item.unit_id}'")
   
        # --- NEW FAILSAFE BLOCK ---
        # If we lost more than 50% of our units during reconciliation, something is wrong.
        # Fallback to the raw units (run through simple dedupe) to ensure we don't save 0 units.
        if len(final_inventory) < (len(raw_units) * 0.5):
            logging.critical(
                f"RECONCILIATION FAILSAFE: Input {len(raw_units)} units, but matched only {len(final_inventory)}. "
                f"Discarding Master SOT and using Raw Extraction."
            )
            return self._simple_dedupe(raw_units)
        # --------------------------

        logging.info(f"Reconciliation complete. Final Inventory: {len(final_inventory)} units.")
        return final_inventory

    def _simple_dedupe(self, units: List[ExtractedUnit]) -> List[ExtractedUnit]:
        """
        ROBUST FALLBACK: Context-Aware Deduplication.
        Used when SOT extraction fails (e.g. image-only PDFs).

        1. Groups by Unit ID.
        2. Separates candidates into 'Context Buckets' (e.g. 'Agua' vs 'Fuego').
        3. Merges 'Unknown/Generic' buckets into the best specific bucket.
        4. Preserves unique units for the same ID if they have different locations.
        """
        # Noise words to strip when comparing locations
        NOISE_WORDS = [
            "price", "precio", "list", "lista", "map", "mapa", "general", "master",
            "inventory", "inventario", "disponibilidad", "availability",
            "development", "desarrollo", "proyecto", "project",
            "torre", "tower", "building", "edificio", "phase", "fase",
            "unit", "unidad", "depto", "dpto", "level", "nivel", "floor", "piso",
            "de", "del", "el", "la", "los", "las", "y", "&", "-", "_", ".", ",", " "
        ]

        # 1. Group by Normalized ID
        grouped_by_id = defaultdict(list)
        for u in units:
            if not u.unit: continue
            # Filter out obvious junk
            u_str = str(u.unit).lower()
            if "fraction" in u_str or "week" in u_str or "interval" in u_str: continue

            norm_id = self._normalize_unit_id(u.unit)
            grouped_by_id[norm_id].append(u)

        final_list = []

        # 2. Process each ID Group
        for u_id, candidates in grouped_by_id.items():
            if len(candidates) == 1:
                final_list.append(candidates[0])
                continue

            # --- BUCKETING LOGIC ---
            # We cluster candidates into "buckets" based on their location.
            context_buckets = {}

            for cand in candidates:
                raw_loc = str(cand.location).lower().strip() if cand.location else ""

                # Aggressively strip noise to find the "True Key" (e.g. "Torre Agua" -> "agua")
                clean_key = raw_loc
                for word in NOISE_WORDS:
                    clean_key = clean_key.replace(word, "")

                clean_key = "".join(filter(str.isalnum, clean_key))  # Remove residual symbols
                key = clean_key if clean_key else "unknown"

                if key not in context_buckets: context_buckets[key] = []
                context_buckets[key].append(cand)

            # --- MERGE "UNKNOWN" INTO "SPECIFIC" ---
            # If we have specific keys (Agua, Fuego) AND an unknown key,
            # assume the unknowns belong to one of the specifics (likely duplicates from a general map).
            if "unknown" in context_buckets and len(context_buckets) > 1:
                unknowns = context_buckets.pop("unknown")
                # Merge into the largest bucket (heuristic)
                largest_key = max(context_buckets, key=lambda k: len(context_buckets[k]))
                context_buckets[largest_key].extend(unknowns)

            # --- SELECT WINNER FOR EACH BUCKET ---
            # Now "Agua" and "Fuego" are processed separately, so both survive.
            for ctx_key, bucket_candidates in context_buckets.items():
                if len(bucket_candidates) == 1:
                    final_list.append(bucket_candidates[0])
                else:
                    # Pick best data quality within this specific context
                    best_candidate = bucket_candidates[0]
                    best_score = -100

                    for cand in bucket_candidates:
                        score = 0
                        if cand.pricing_options: score += 50
                        if cand.total_sqft or cand.total_m2: score += 10
                        if cand.bedrooms: score += 5

                        # Penalize generic names slightly within the bucket
                        loc_str = str(cand.location).lower()
                        if "map" in loc_str or "general" in loc_str: score -= 10

                        if score > best_score:
                            best_score = score
                            best_candidate = cand

                    final_list.append(best_candidate)

        return final_list


    def _run_availability_survey(
            self,
            units: List[ExtractedUnit],
            document_images: List[bytes],
            audit_dir: Path
    ) -> List[ExtractedUnit]:
        """
        Deploys a specialized agent to visually determine availability.
        Updated to scan ALL pages, with strict safeguards to protect confirmed sold status.
        USES SPECIALIZED MODEL (Gemini 3/2.0) defined in __init__.
        """
        if not units or not document_images:
            return units
    
        logging.info(
            f"Starting dedicated Availability Survey for {len(units)} units across {len(document_images)} pages using {self.OPENROUTER_MODEL}...")
    
        # 1. Prepare input for the surveyor agent
        units_to_survey = [{"unit_id": u.unit, "location": u.location} for u in units if u.unit]
        units_to_survey_json = json.dumps(units_to_survey, indent=2)
    
        # 2. Call the agent with SPECIFIC MODEL
        response = self._call_llm_agent_with_resilience(
            prompt_template=VISUAL_AVAILABILITY_SURVEYOR_PROMPT,
            model_class=AvailabilityOverrideResponse,
            agent_name="visual_availability_surveyor",
            audit_dir=audit_dir,
            images=document_images,
            prompt_args={
                "units_to_survey_json": units_to_survey_json
            },
            specific_model=self.availability_model  # <--- INJECTING THE SPECIFIC MODEL
        )
    
        if not response or not response.overrides:
            logging.error("Availability Surveyor failed to return any overrides. Statuses remain unchanged.")
            return units
    
        # 3. Apply the overrides with STRICT SAFEGUARDS
        override_map = {o.unit_id: o.availability_status for o in response.overrides}
        updated_count = 0
    
        for unit in units:
            if unit.unit in override_map:
                new_status_raw = override_map[unit.unit]
    
                # Safety: Handle None types before .lower() to prevent regression crashes
                current_status = unit.availability.lower() if unit.availability else "unknown"
                new_status_lower = new_status_raw.lower()
    
                # --- START: THIS IS THE FIX ---
                # We normalize the AI's output to a standard set of terms.
                final_status = new_status_raw
                valid_statuses_to_apply = ["available", "reserved", "sold", "unavailable"]
    
                if new_status_lower == "unavailable":
                    final_status = "Sold"  # Normalize "Unavailable" to "Sold" for consistency
    
                # --- END: THIS IS THE FIX ---
    
                # --- GUARD 1: CONFIRMED SOLD PROTECTION ---
                # If the text extractor definitively read "Sold" or "Reserved", 
                # do NOT let the visual surveyor guess that it is "Available".
                # Visual agents often hallucinate "Available" on plain text lists.
                if current_status in ["sold", "reserved"] and new_status_lower == "available":
                    logging.info(
                        f"[Surveyor Blocked] Unit '{unit.unit}' is text-verified as '{current_status}'. Ignoring visual guess '{new_status_raw}'.")
                    continue
                # ----------------------------------------------------
    
                # --- LOGIC UPDATE: Use the corrected list of valid statuses ---
                if current_status != final_status.lower() and new_status_lower in valid_statuses_to_apply:
                    logging.info(
                        f"[Surveyor Override] Unit '{unit.unit}': Correcting status from '{unit.availability}' to '{final_status}'.")
                    unit.availability = final_status
                    updated_count += 1
    
        logging.info(f"Availability Survey complete. Corrected status for {updated_count} units.")
        return units

    def _run_duplicate_disambiguation_protocol(
            self,
            units: List[ExtractedUnit],
            document_images: List[bytes],
            audit_dir: Path
    ) -> List[ExtractedUnit]:
        """
        Detects units with duplicate IDs and deploys a targeted AI agent to find
        the differentiating context (e.g., floor, building) to resolve the ambiguity.
        """
        logging.info("Starting Duplicate Disambiguation Protocol...")

        # Step 1: Group units by their ID
        units_by_id = defaultdict(list)
        for i, unit in enumerate(units):
            if unit.unit:
                units_by_id[unit.unit].append((i, unit))

        # Step 2: Find which unit IDs are actually duplicated
        ambiguous_unit_ids = {unit_id for unit_id, instances in units_by_id.items() if len(instances) > 1}

        if not ambiguous_unit_ids:
            logging.info("Protocol finished. No duplicate unit IDs found.")
            return units

        logging.warning(
            f"Found {len(ambiguous_unit_ids)} ambiguous unit IDs: {list(ambiguous_unit_ids)}. Deploying detective agent.")

        # Step 3: Run disambiguation for each set of duplicates
        for unit_id in ambiguous_unit_ids:
            instances = units_by_id[unit_id]

            # Create the specific input for the detective agent
            ambiguous_units_to_investigate = [
                {"original_index": i, "unit_id": u.unit} for i, u in instances
            ]

            response = self._call_llm_agent_with_resilience(
                prompt_template=DUPLICATE_DISAMBIGUATION_PROMPT,
                model_class=DisambiguationResponse,
                agent_name=f"disambiguator_{unit_id}",
                audit_dir=audit_dir,
                images=document_images,
                prompt_args={
                    "ambiguous_units_json": json.dumps(ambiguous_units_to_investigate, indent=2)
                }
            )

            if not response or not response.disambiguated_units:
                logging.error(f"Detective agent failed to disambiguate units for ID '{unit_id}'.")
                continue

            # Step 4: Enrich the original units with the new context
            for result in response.disambiguated_units:
                # Find the original unit instance using its index
                original_unit_index, original_unit = next(
                    ((i, u) for i, u in instances if i == result.original_index), (None, None)
                )
                if original_unit:
                    logging.info(
                        f"Disambiguation SUCCESS for unit '{original_unit.unit}' (Index: {original_unit_index}): Setting location to '{result.differentiating_context}'.")
                    original_unit.location = result.differentiating_context
                else:
                    logging.warning(
                        f"Could not find original unit with index {result.original_index} to apply context.")

        logging.info("Duplicate Disambiguation Protocol complete.")
        return units

    def _create_composite_unit_key(self, unit_data: Dict[str, Any]) -> str:
        """
        Creates a robust, unique key for a unit by combining its normalized
        ID and its location. This is critical for differentiating units that
        share an ID but exist in different towers or locations.
        """
        if not isinstance(unit_data, dict):
            logging.warning(f"Invalid data type passed to _create_composite_unit_key: {type(unit_data)}")
            return ""
        unit_id = unit_data.get("unit", "")
        location = unit_data.get("location", "noloc")
        normalized_id = self._normalize_unit_id(unit_id)
        normalized_location = str(location).strip().lower() if location else "noloc"
        return f"{normalized_id}_{normalized_location}"

    def _fuse_and_prioritize_units(self, price_list_units: List[ExtractedUnit], map_units: List[ExtractedUnit]) -> List[
        ExtractedUnit]:
        """
        Intelligently fuses units from multiple sources using a composite key (unit_id + location)
        to ensure uniqueness. It prioritizes data from the price list for financial details
        and from the map for availability.
        """
        logging.info(
            f"Starting composite key fusion of {len(price_list_units)} price list units and {len(map_units)} map units.")
        fused_units_map: Dict[str, ExtractedUnit] = {}
        all_units = [(u, 1) for u in price_list_units] + [(u, 2) for u in map_units]
    
        for unit, priority in all_units:
            composite_key = self._create_composite_unit_key(unit.model_dump())
            if not composite_key:
                logging.warning(f"Could not generate a composite key for unit: {unit.unit}. Skipping.")
                continue
    
            if composite_key not in fused_units_map:
                fused_units_map[composite_key] = unit.model_copy(deep=True)
            else:
                existing_unit = fused_units_map[composite_key]
    
                # Priority 2 (Map) Overwrites Availability of Priority 1 (Price List)
                if priority == 2 and unit.availability:
                    if existing_unit.availability != unit.availability:
                        logging.info(
                            f"Unit '{existing_unit.unit}' @ '{existing_unit.location}': Updating availability to '{unit.availability}' (Source: Map).")
                        existing_unit.availability = unit.availability
    
                # Fill empty fields
                for field_name in existing_unit.model_fields.keys():
                    existing_value = getattr(existing_unit, field_name)
                    new_value = getattr(unit, field_name)
                    is_existing_empty = existing_value is None or (
                            isinstance(existing_value, (str, list)) and not existing_value)
                    if is_existing_empty and new_value is not None:
                        logging.info(
                            f"Unit '{existing_unit.unit}' @ '{existing_unit.location}': Filling empty field '{field_name}' with value '{new_value}'.")
                        setattr(existing_unit, field_name, new_value)
    
        final_list = list(fused_units_map.values())
    
        # --- FINAL SAFETY: LATE DEFAULTING ---
        # If a unit has gone through Text Extraction AND Visual Survey AND Map Fusion
        # and still has availability=None, we default it to "Available".
        for u in final_list:
            if u.availability is None:
                u.availability = "Available"
    
        logging.info(f"Fusion complete. Consolidated to {len(final_list)} unique units.")
        return final_list
    def _run_self_correction_protocol(
            self,
            units: List[ExtractedUnit],
            critical_fields: List[str],
            document_images: List[bytes],
            audit_dir: Path
    ) -> List[ExtractedUnit]:
        """
        Runs a generic, configurable AI self-correction protocol to heal missing data
        by providing the AI with rich context to disambiguate units.
        """
        if not units or not critical_fields or not document_images:
            return units

        logging.info(f"Starting CONTEXT-AWARE self-correction protocol for fields: {critical_fields}")

        # 1. Create a detailed deficiency report with context
        deficient_tasks = []
        for i, unit in enumerate(units):
            missing_fields = [field for field in critical_fields if getattr(unit, field, None) is None]
            if missing_fields:
                # --- START: CONTEXT GATHERING ---
                known_data = {
                    field: value for field, value in unit.model_dump().items()
                    if value is not None and field not in missing_fields
                }
                json_string = json.dumps(known_data, indent=2)

                # --- THIS IS THE CRITICAL FIX ---
                # Escape the curly braces so the parent .format() call doesn't get confused.
                known_data_context_str = json_string.replace("{", "{{").replace("}", "}}")
                # --- END CRITICAL FIX ---
                # --- END: CONTEXT GATHERING ---
                deficient_tasks.append({
                    "index": i,
                    "unit_id": unit.unit,
                    "fields_to_find": missing_fields,
                    "known_data_context": known_data_context_str  # Add context to the task
                })

        if not deficient_tasks:
            logging.info("No data deficiencies found. Self-correction protocol complete.")
            return units

        logging.info(
            f"Found {len(deficient_tasks)} units requiring correction. Deploying surgical agents with context...")

        # 2. Deploy surgical correction agents with the new context
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            future_to_task = {
                executor.submit(
                    self._call_llm_agent_with_resilience,
                    prompt_template=SURGICAL_CORRECTION_PROMPT,
                    model_class=SurgicalCorrectionResponse,
                    agent_name=f"surgical_corrector_{task['unit_id']}",
                    audit_dir=audit_dir,
                    images=document_images,
                    prompt_args={
                        "unit_id": task['unit_id'],
                        "fields_to_find": ", ".join(task['fields_to_find']),
                        "known_data_context": task['known_data_context']  # Pass context to prompt
                    }
                ): task for task in deficient_tasks
            }

            for future in concurrent.futures.as_completed(future_to_task):
                task = future_to_task[future]
                try:
                    correction_response = future.result()
                    if correction_response and correction_response.corrected_data:
                        original_unit = units[task['index']]
                        for field, value in correction_response.corrected_data.items():
                            if hasattr(original_unit, field):
                                logging.info(
                                    f"[Self-Correction] Unit '{original_unit.unit}': Healed missing field '{field}' with value '{value}'.")
                                setattr(original_unit, field, value)
                except Exception as exc:
                    logging.error(f"Surgical corrector for unit '{task['unit_id']}' generated an exception: {exc}",
                                  exc_info=True)

        # (The final location string consolidation remains the same)
        for unit in units:
            if not unit.location:
                location_parts = []
                if unit.phase: location_parts.append(unit.phase)
                if unit.building: location_parts.append(unit.building)
                if unit.floor: location_parts.append(f"Floor {unit.floor}")
                if location_parts:
                    unit.location = ", ".join(location_parts)

        logging.info("Generic self-correction protocol finished.")
        return units

    def _get_pdf_bytes_from_url(self, url: str) -> Optional[Tuple[bytes, str]]:  # <--- Return Tuple
        """
        Master function to get processable PDF bytes and FILENAME from any URL.
        """
        if not url:
            return None, None  # <--- Update return

        gdrive_id = self._get_file_id_from_url(url)

        # --- Pipeline 1: Google Drive URL ---
        if gdrive_id:
            logging.info("Google Drive URL detected. Using GDrive pipeline.")
            file_info = self._get_gdrive_file_info(gdrive_id)
            if not file_info:
                return None, None  # <--- Update return

            # Return bytes AND the name
            return self._get_or_create_processable_pdf_bytes(file_info), file_info.get('name', 'unknown_file')

        # --- Pipeline 2: Standard HTTP URL ---
        else:
            logging.info("Standard HTTP URL detected. Using direct download pipeline.")
            original_bytes, filename = self._download_http_url_bytes(url)
            if not original_bytes:
                return None, None  # <--- Update return

            if filename.lower().endswith('.pdf'):
                return original_bytes, filename  # <--- Update return
            else:
                return self._convert_to_pdf_via_cloudconvert(original_bytes, filename), filename  # <--- Update return

    def _download_http_url_bytes(self, url: str) -> Optional[Tuple[bytes, str]]:
        """
        Downloads a file from a standard HTTP/S URL.
        Returns a tuple of (file_bytes, filename) or (None, None) on failure.
        """
        logging.info(f"Attempting to download file from standard URL: {url}")
        try:
            # Add a User-Agent header to mimic a browser, which can help avoid blocking.
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
            }
            response = requests.get(url, timeout=60, headers=headers)
            response.raise_for_status()  # This will raise an exception for HTTP errors (4xx or 5xx)

            # Try to get a filename from the URL
            filename = url.split('/')[-1].split('?')[0]
            if not filename:
                filename = "downloaded_file"

            # Some first-party document endpoints intentionally omit the
            # ``.pdf`` suffix (for example, ``/doc/price-list``) while still
            # returning an application/pdf response.  Preserve the PDF bytes
            # instead of sending them through CloudConvert as if they were a
            # web page or another document type.
            content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            if content_type == 'application/pdf' and not filename.lower().endswith('.pdf'):
                filename = f"{filename}.pdf"

            logging.info(f"Successfully downloaded '{filename}' from direct URL.")
            return response.content, filename  # response.content contains the raw bytes
        except requests.exceptions.RequestException as e:
            logging.error(f"Failed to download from URL '{url}': {e}")
            return None, None

    def _normalize_property_type(self, property_type_text: Optional[str]) -> Optional[str]:
        """
        Normalizes a messy property type string to a standard value using the centralized map.
        """
        if not property_type_text:
            return None

        lower_text = property_type_text.lower().strip()

        for standard_type, keywords in PROPERTY_TYPE_NORMALIZATION_MAP.items():
            # CORRECTED LOGIC: Check if the input text either IS the standard type
            # or is one of the defined keywords.
            if lower_text == standard_type.lower() or lower_text in keywords:
                return standard_type

        logging.warning(f"Property type '{property_type_text}' could not be normalized to a standard value.")
        return None  # Return None if no match is found

    def _apply_property_type_normalization(self, units: List[ExtractedUnit],
                                           available_types_from_db: List[str] = None) -> \
            List[ExtractedUnit]:
        """
        Applies property type normalization.
        ADDED LOGIC: Applies a smart default based on DB configuration.
        - If DB has exactly 1 type (e.g. ['Condo']), use that.
        - Otherwise, default to 'Residence'.
        """
        if not units:
            return []

        # --- 1. Determine the Smart Default ---
        smart_default = "Residence"  # The fallback if list is empty or > 1

        if available_types_from_db and isinstance(available_types_from_db, list):
            # If there is exactly ONE type defined in the DB, use it.
            if len(available_types_from_db) == 1:
                smart_default = available_types_from_db[0]
                logging.info(f"Smart Default Logic: Single type found in DB ('{smart_default}'). Using as default.")
            else:
                logging.info(
                    f"Smart Default Logic: {len(available_types_from_db)} types found. Defaulting to 'Residence'.")

        logging.info(f"Applying property type normalization with default: '{smart_default}'...")

        for unit in units:
            original_type_list = unit.property_type

            # --- 2. Perform Standard Normalization (Existing Logic) ---
            final_normalized_list = []

            if original_type_list and isinstance(original_type_list, list):
                normalized_types_set = set()
                for type_string in original_type_list:
                    # Skip "Unknown" so it triggers the default logic below
                    if type_string.lower() == "unknown":
                        continue

                    normalized_type = self._normalize_property_type(type_string)
                    if normalized_type:
                        normalized_types_set.add(normalized_type)
                final_normalized_list = sorted(list(normalized_types_set))

            # --- 3. Apply Smart Default if Empty ---
            # If the list is empty (was None, [], or only contained "Unknown")
            if not final_normalized_list:
                final_normalized_list = [smart_default]
                # Only log if we actually changed something from the original
                if original_type_list != final_normalized_list:
                    logging.info(f"Unit '{unit.unit}': Type missing or unknown. Applied default '{smart_default}'.")

            # Assign result
            unit.property_type = final_normalized_list

        return units

    def _get_gdrive_file_info(self, file_id: str) -> Optional[Dict[str, str]]:
        """Gets metadata (id, name, mimeType) for a given Google Drive file ID."""
        if not file_id:
            return None
        try:
            file_metadata = get_drive_file_metadata(self.gdrive_service, file_id, fields='id, name, mimeType')
            if file_metadata:
                logging.info(f"Fetched GDrive metadata for: '{file_metadata.get('name')}' ({file_metadata.get('mimeType')})")
            return file_metadata
        except HttpError as error:
            logging.error(f"Failed to get metadata for file ID '{file_id}': {error}")
            return None
        except Exception as e:
            logging.error(f"An unexpected error occurred while fetching file info for ID '{file_id}': {e}")
            return None

    def _natural_sort_key(self, s: str) -> list:
        """
        Creates a key for "natural" sorting of strings.
        e.g., "A-10" will be sorted after "A-9".
        """
        if not s:
            return []
        # Splits the string into text and number parts
        # e.g., "A-101" -> ['A-', 101, '']
        parts = []
        for part in re.split(r'([0-9]+)', s):
            if part.isdigit():
                parts.append(int(part))
            else:
                parts.append(part.lower())
        return parts

    def _find_numeric_gaps(self, sorted_unit_ids: List[str]) -> List[str]:
        """
        Analyzes a naturally sorted list of unit IDs to find potential
        numeric gaps (e.S., "A-103" is missing between "A-102" and "A-104").
        """
        logging.info(f"Performing gap analysis on {len(sorted_unit_ids)} discovered units...")
        gap_units = []
        # A regex to find the prefix and the numeric suffix of a unit ID
        # e.g., "Tower A-101" -> prefix="Tower A-", number="101"
        id_pattern = re.compile(r'^(.*\D)(\d+)$')

        for i in range(len(sorted_unit_ids) - 1):
            unit_1_id = sorted_unit_ids[i]
            unit_2_id = sorted_unit_ids[i + 1]

            match1 = id_pattern.search(unit_1_id)
            match2 = id_pattern.search(unit_2_id)

            # Check if both units match the "prefix + number" pattern
            if match1 and match2:
                prefix1, num1_str = match1.groups()
                prefix2, num2_str = match2.groups()

                # Check if they share the exact same prefix
                if prefix1 == prefix2:
                    try:
                        num1 = int(num1_str)
                        num2 = int(num2_str)

                        # If there's a gap of 2 or more (e.g., 102 -> 104)
                        if num2 - num1 > 1:
                            # Generate the missing unit IDs
                            for j in range(num1 + 1, num2):
                                gap_unit_id = f"{prefix1}{j}"
                                logging.info(
                                    f"Gap found: '{gap_unit_id}' is missing between '{unit_1_id}' and '{unit_2_id}'.")
                                gap_units.append(gap_unit_id)
                    except ValueError:
                        continue  # Should not happen, but as a safeguard

        if not gap_units:
            logging.info("Gap analysis complete. No numeric gaps found.")
        return gap_units

    def _extract_fitz_text_map(self, page: fitz.Page) -> List[Dict[str, Any]]:
        """
        Extracts all text spans from a Fitz page using get_text('dict').

        --- IMPROVEMENT V3 ---
        This version returns a dictionary containing BOTH the tight 'span_bbox'
        and the full 'line_bbox' for each text span. This allows the
        consumer to construct a perfect 'column cell' sample box.
        """
        logging.info("[FitzHybrid-V3] Extracting text map (Span + Line Box Method)...")
        text_fragments = []
        try:
            page_dict = page.get_text("dict")
            for block in page_dict.get("blocks", []):
                if block['type'] != 0:  # 0 is a text block
                    continue
                for line in block.get("lines", []):
                    # Get the bounding box for the entire line *once*.
                    line_bbox = list(line.get("bbox", []))
                    if not line_bbox:
                        continue  # Skip if line has no boundary

                    for span in line.get("spans", []):
                        text = span.get("text", "").strip()
                        span_bbox = list(span.get("bbox", []))  # Get the tight span box

                        if text and span_bbox:
                            # Append the span's text with BOTH boxes
                            text_fragments.append({
                                "text": text,
                                "span_bbox": span_bbox,  # <-- The tight box
                                "line_bbox": line_bbox  # <-- The tall/wide box
                            })

            logging.info(f"[FitzHybrid-V3] Extracted {len(text_fragments)} text fragments (with dual boundaries).")
            return text_fragments
        except Exception as e:
            logging.error(f"[FitzHybrid-V3] Error extracting Fitz text map: {e}")
            return []

    def rgb_to_hsv(self, r, g, b):
        """Converts RGB (0-255) to HSV (0-360 for Hue, 0-1 for Sat/Val)."""
        r, g, b = r / 255.0, g / 255.0, b / 255.0
        v = max(r, g, b)
        min_val = min(r, g, b)
        delta = v - min_val
        if delta == 0:
            h = 0
            s = 0
        else:
            s = delta / v
            if r == v:
                h = (g - b) / delta
            elif g == v:
                h = 2 + (b - r) / delta
            else:
                h = 4 + (r - g) / delta
            h = (h * 60) % 360
            if h < 0:
                h += 360
        return h, s, v

    def _build_normalized_lookup_map(self, page: fitz.Page) -> Dict[str, tuple]:
        """
        Builds a lookup map of {normalized_text: (color, rect)} from all logical text
        spans on the page by parsing the XHTML output.

        V5.4: Uses a more robust, non-greedy regex with IGNORECASE
               and adds failsafe logging if 0 spans are found.

        Returns:
            Dict[str, tuple]: A map where the key is the normalized text
            (e.g., "101") and the value is a tuple: (color_str, rect_obj)
            e.g., {"101": ("#ff0000", fitz.Rect(10, 50, 60, 60))}
        """
        logging.info("[FitzDetective] Building content-aware XHTML lookup map (V5.4)...")
        lookup_map = {}

        # Define regexes
        # 1. Finds <span> tags, capturing attributes (Group 1) and text (Group 2)
        #    This version is safer: it specifically looks for attributes NOT containing '>'.
        SPAN_REGEX = re.compile(
            r'<span([^>]*)>(.*?)</span>',  # <--- NEW, SAFER REGEX
            re.DOTALL | re.IGNORECASE  # <--- ADDED IGNORECASE
        )
        # 2. Finds the bbox title attribute within the attributes string
        BBOX_REGEX = re.compile(r'title="bbox ([\d\.]+ [\d\.]+ [\d\.]+ [\d\.]+)"', re.IGNORECASE)
        # 3. Finds the background-color style within the attributes string
        COLOR_REGEX = re.compile(r'background-color:(.*?)(;|"|$)')

        try:
            xhtml_content = page.get_text("xhtml")
            if not xhtml_content:
                logging.error("[FitzDetective] Page returned empty XHTML content.")
                return {}

            span_matches = list(SPAN_REGEX.finditer(xhtml_content))
            logging.info(f"[FitzDetective] XHTML regex found {len(span_matches)} <span> tags to process.")

            # --- NEW FAILSAFE LOGGING ---
            if len(span_matches) == 0:
                logging.warning("[FitzDetective] Regex found 0 spans. Logging first 1000 chars of XHTML:")
                logging.warning(xhtml_content[:1000])
                return {}  # Abort if no spans found
            # --- END NEW LOGGING ---

            current_phrase = ""
            current_rect = None
            current_color = None  # Prioritize the color of the first span in a phrase
            last_rect = None

            logical_phrases = []  # List of (text, rect, color)

            for i, match in enumerate(span_matches):
                attr_str = match.group(1)
                text_content = match.group(2)

                # 1. Parse Bounding Box from attributes
                bbox_match = BBOX_REGEX.search(attr_str)
                if not bbox_match:
                    # This is common for wrapper <span> tags, not an error
                    continue

                try:
                    coords = [float(c) for c in bbox_match.group(1).split()]
                    rect = fitz.Rect(coords)
                except Exception as e:
                    logging.warning(f"[FitzDetective] Failed to parse bbox '{bbox_match.group(1)}': {e}")
                    continue

                # 2. Parse Color from attributes
                color = None
                if "background-color" in attr_str:
                    color_match = COLOR_REGEX.search(attr_str)
                    if color_match:
                        color = color_match.group(1).strip().lower()

                # 3. Parse and clean text
                clean_text = re.sub(r'<.*?>', '', text_content).replace("&nbsp;", " ").strip()
                if not clean_text:
                    continue  # Skip empty spans

                # 4. Rebuild logical phrases from spans
                if last_rect:
                    # Heuristic: Check if this span is part of the same phrase
                    is_same_line = abs(last_rect.y0 - rect.y0) < 2
                    is_close_horizontally = (rect.x0 - last_rect.x1) < 10  # 10px gap

                    if is_same_line and is_close_horizontally:
                        # This is part of the same phrase, append it
                        current_phrase += " " + clean_text
                        current_rect.include_rect(rect)
                        # We keep the color of the *first* span
                    else:
                        # This is a new phrase. Store the old one.
                        if current_phrase:
                            logical_phrases.append((current_phrase, current_rect, current_color))
                        # Start a new phrase
                        current_phrase = clean_text
                        current_rect = rect
                        current_color = color
                else:
                    # This is the very first phrase
                    current_phrase = clean_text
                    current_rect = rect
                    current_color = color

                last_rect = rect

            # Add the very last phrase
            if current_phrase:
                logical_phrases.append((current_phrase, current_rect, current_color))

            logging.info(f"[FitzDetective] Built {len(logical_phrases)} logical phrases from spans.")

            # 5. Now, normalize and populate the map from our logical phrases
            for phrase, rect, color in logical_phrases:
                # Use the *active* normalization function (should be line 417)
                normalized_key = self._normalize_unit_id(phrase)

                if normalized_key:
                    if normalized_key not in lookup_map:
                        lookup_map[normalized_key] = (color, rect)
                        logging.info(
                            f"[FitzDetective] ADDED to map -> Key: '{normalized_key}' (From: '{phrase}'), Color: {color}")

                    # Also map all substrings, e.g., for "Unidad 001",
                    # we also want to map "001" just in case.
                    parts = phrase.split()
                    if len(parts) > 1:
                        for part in parts:
                            part_key = self._normalize_unit_id(part)
                            if part_key and part_key not in lookup_map:
                                lookup_map[part_key] = (color, rect)
                                logging.info(
                                    f"[FitzDetective] ADDED (sub-key) -> Key: '{part_key}' (From: '{part}'), Color: {color}")

        except Exception as e:
            logging.error(f"[FitzDetective] A critical error occurred during XHTML parsing: {e}", exc_info=True)
            return {}

        logging.info(f"[FitzDetective] Built XHTML lookup map with {len(lookup_map)} unique normalized keys.")
        return lookup_map

    def _enrich_units_with_fitz_availability(self, units: List[ExtractedUnit], pdf_bytes: bytes, audit_dir: Path) -> \
    List[
        ExtractedUnit]:
        """
        Implements the robust "Column Cell" hybrid approach:
        1. Uses Fitz to get a map of {text: {span_bbox, line_bbox}}.
        2. Uses an AI to logically match the extracted units to the Fitz text.
        3. Constructs a new "sample_rect" using the span's width and the line's height.
        4. Samples the color from this perfect rectangle.
        """
        if not pdf_bytes or not units:
            logging.warning("[FitzHybrid-V3] Cannot run: PDF bytes or unit list are missing.")
            return units

        logging.info(f"[FitzHybrid-V3] Starting 'Column Cell' hybrid matching for {len(units)} units.")

        doc = None
        updated_count = 0
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            if not doc or len(doc) == 0:
                logging.error("[FitzHybrid-V3] Could not open PDF document or document is empty.")
                return units

            page = doc[0]  # Assume first page for price lists

            # Step 1: Get Fitz "Ground Truth" Text Map
            fitz_fragments = self._extract_fitz_text_map(page)
            if not fitz_fragments:
                logging.error("[FitzHybrid-V3] Fitz could not extract any text fragments. Aborting color check.")
                return units

            # Create a quick lookup map: {text: {span_bbox, line_bbox}}
            fitz_bbox_lookup = {f["text"]: {"span_bbox": f["span_bbox"], "line_bbox": f["line_bbox"]} for f in
                                fitz_fragments}
            ai_units_json = json.dumps([{"unit_id": u.unit} for u in units if u.unit])

            # Step 2: Call AI Logical Matcher (Unchanged)
            match_response = self._call_llm_agent_with_resilience(
                prompt_template=LOGICAL_MATCHER_PROMPT,
                model_class=LogicalMatchResponse,
                agent_name="logical_matcher_v1",
                audit_dir=audit_dir,
                prompt_args={
                    'ai_units_json': ai_units_json,
                    'fitz_fragments_json': json.dumps(fitz_fragments)
                }
            )

            if not match_response or not match_response.matches:
                logging.error("[FitzHybrid-V3] AI logical matcher failed to find any matches. Aborting color check.")
                return units

            logging.info(
                f"[FitzHybrid-V3] AI successfully matched {len(match_response.matches)} units to Fitz fragments.")

            # Create a final lookup map: {unit_id: {span_bbox, line_bbox}}
            final_bbox_lookup = {}
            for match in match_response.matches:
                bbox_data = fitz_bbox_lookup.get(match.fitz_text_match)
                if bbox_data:
                    final_bbox_lookup[match.unit_id] = bbox_data

            # Step 3: Sample colors using the new, constructed bboxes
            for unit in units:
                if not unit.unit: continue
                if unit.availability.lower() != "available":
                    logging.info(
                        f"[FitzHybrid-V6] RESPECT: Unit '{unit.unit}' status is '{unit.availability}' (from Agent 1). Skipping color check.")
                    continue
                final_status = unit.availability
                reason = f"Default: From AI ({final_status})"
                # Find the bounding box data from our logical match
                bbox_data = final_bbox_lookup.get(unit.unit)

                if bbox_data:
                    # --- THIS IS THE KEY ---
                    # Construct the "Column Cell" bounding box
                    span_rect = fitz.Rect(bbox_data["span_bbox"])
                    line_rect = fitz.Rect(bbox_data["line_bbox"])

                    # Use span's X-coordinates (width) and line's Y-coordinates (height)
                    sample_rect = fitz.Rect(span_rect.x0, line_rect.y0, span_rect.x1, line_rect.y1)
                    # --- END KEY ---

                    color_rgb = get_dominant_color_in_area(page, sample_rect)

                    if color_rgb:
                        r, g, b = color_rgb
                        hue, saturation, value = self.rgb_to_hsv(r, g, b)

                        # (Your existing HSV logic...)
                        if saturation < 0.2:
                            ground_truth_status = "Available"
                            reason = f"Fitz Cell Match: Grayscale (H:{hue:.0f} S:{saturation:.2f} V:{value:.2f})"
                        elif (hue >= 0 and hue < 20) or (hue >= 340 and hue <= 360):
                            ground_truth_status = "Sold"
                            reason = f"Fitz Cell Match: RED (H:{hue:.0f} S:{saturation:.2f} V:{value:.2f})"
                        else:
                            ground_truth_status = "Available"
                            reason = f"Fitz Cell Match: Non-Red Color (H:{hue:.0f} S:{saturation:.2f} V:{value:.2f})"

                        # Step 4: Override AI availability (Unchanged)
                        if unit.availability != ground_truth_status:
                            logging.info(
                                f"[FitzHybrid-V3] OVERRIDE: Unit '{unit.unit}' -> Status: {ground_truth_status} (Reason: {reason})")
                            unit.availability = ground_truth_status
                            updated_count += 1
                        else:
                            logging.info(
                                f"[FitzHybrid-V3] VERIFIED: Unit '{unit.unit}' -> Status: {ground_truth_status} (Reason: {reason})")
                else:
                    logging.warning(
                        f"[FitzHybrid-V3] FAILED TO MATCH: AI could not find logical match for unit '{unit.unit}'. Using AI's original availability ('{unit.availability}').")

        except Exception as e:
            logging.error(f"[FitzHybrid-V3] A critical error occurred: {e}", exc_info=True)
            logging.error(f"Error occurred while processing unit: {unit.unit if 'unit' in locals() else 'Unknown'}")
        finally:
            if doc: doc.close()

        logging.info(
            f"[FitzHybrid-V3] Analysis COMPLETE. Verified/Overridden {len(units)} units. Total changes: {updated_count}.")
        return units

    def _process_price_list_document(
            self,
            all_pages_as_images: List[bytes],
            audit_dir: Path,
            document_path: str,
            file_label: str = ""
    ) -> List[ExtractedUnit]:
        """
        Runs the 'Holistic Discover -> Batched Surgical Extract' pipeline.
        Optimized for cost efficiency.
        """
        if not all_pages_as_images:
            return []

        logging.info(f"Processing '{document_path}'...")

        # [STEP 1: TEXT EXTRACTION - KEEP AS IS]
        full_doc_text = ""
        try:
            bytes_data, _ = self._get_pdf_bytes_from_url(document_path)
            if bytes_data:
                with fitz.open(stream=bytes_data, filetype="pdf") as doc:
                    for page in doc:
                        text = page.get_text()
                        if text: full_doc_text += text + "\n"
        except Exception as e:
            logging.warning(f"Could not extract text for reconciliation: {e}")

        # [STEP 2: HOLISTIC DISCOVERY - KEEP AS IS]
        holistic_discovery_response = self._call_llm_agent_with_resilience(
            prompt_template=HOLISTIC_DISCOVERY_PROMPT,
            model_class=HolisticDiscoveryResponse,
            agent_name="holistic_discovery_agent_v2",
            audit_dir=audit_dir,
            images=all_pages_as_images
        )

        if not holistic_discovery_response or not holistic_discovery_response.pages:
            logging.error(f"Holistic Discovery failed for '{document_path}'.")
            return []

        logging.info(f"Discovery successful. Found unit data across {len(holistic_discovery_response.pages)} pages.")

        # ==============================================================================
        # ==============================================================================
        # STEP 3: BATCHED SURGICAL EXTRACTION (HARDENED)
        # ==============================================================================
        units_from_file = []
        BATCH_SIZE = 10

        def chunker(seq, size):
            return (seq[pos:pos + size] for pos in range(0, len(seq), size))

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            future_to_batch = {}

            for page_info in holistic_discovery_response.pages:
                page_index = page_info.page_number - 1
                if page_index >= len(all_pages_as_images): continue

                page_image_bytes = all_pages_as_images[page_index]

                # --- Base Page Context ---
                clean_label = file_label.replace(".pdf", "").replace("Lista de precios", "").strip()
                page_level_context = page_info.location_context or ""

                # Create batches
                unit_batches = list(chunker(page_info.discovered_units, BATCH_SIZE))

                for batch_idx, batch in enumerate(unit_batches):
                    # --- [FIX 1] PRESERVE UNIT-SPECIFIC CONTEXT ---
                    # We build a string that includes specific context if it exists
                    target_units_descriptions = []
                    for u in batch:
                        if u.context:
                            target_units_descriptions.append(f"{u.unit_id} (Context: {u.context})")
                        else:
                            target_units_descriptions.append(u.unit_id)

                    target_units_str = ", ".join(target_units_descriptions)

                    # Construct the Global Context string for the prompt
                    final_context = f"{clean_label} - {page_level_context}" if clean_label else page_level_context

                    future = executor.submit(
                        self._call_llm_agent_with_resilience,
                        prompt_template=SURGICAL_BATCH_EXTRACTION_PROMPT,
                        model_class=BatchExtractionResponse,
                        agent_name=f"batch_extractor_p{page_info.page_number}_b{batch_idx}",
                        audit_dir=audit_dir,
                        images=page_image_bytes,
                        page_num=page_info.page_number,
                        prompt_args={
                            "target_units_list": target_units_str,  # Passing the context-rich list
                            "location_context": final_context
                        }
                    )
                    future_to_batch[future] = (page_info.page_number, batch_idx, final_context)

            # Collect results
            # Collect results
            for future in concurrent.futures.as_completed(future_to_batch):
                page_num, batch_idx, batch_context = future_to_batch[future]
                try:
                    batch_response = future.result()
                    if batch_response and batch_response.units:
                        for extracted_unit in batch_response.units:
                            # --- [FIX 1] RESTORE LOCATION FALLBACK ---
                            if not extracted_unit.location:
                                extracted_unit.location = batch_context

                            # --- [FIX 2] BRIDGE FLAT PRICE TO NESTED PRICING_OPTIONS ---
                            # The Batch Extractor returns a flat 'price', but the system expects 'pricing_options'.
                            # We normalize it here so the rest of the pipeline works perfectly.

                            # Check if we have a flat price but no pricing options
                            if getattr(extracted_unit, 'price', None) is not None:
                                flat_price = extracted_unit.price
                                has_options = extracted_unit.pricing_options and len(extracted_unit.pricing_options) > 0

                                if not has_options:
                                    extracted_unit.pricing_options = [{
                                        "plan_name": "List Price",
                                        "price": flat_price
                                    }]
                                    logging.debug(
                                        f"Normalized flat price {flat_price} to pricing_options for {extracted_unit.unit}")

                            units_from_file.append(extracted_unit)
                        logging.info(
                            f"Batch {batch_idx} on Page {page_num}: Extracted {len(batch_response.units)} units.")
                    else:
                        logging.warning(f"Batch {batch_idx} on Page {page_num} returned no units.")
                except Exception as exc:
                    logging.error(f"Batch extraction error (Page {page_num}, Batch {batch_idx}): {exc}")
        logging.info(f"Batched extraction complete. Found {len(units_from_file)} units.")

        # [STEP 4: RECONCILIATION - KEEP AS IS]
        try:
            clean_units = self._reconcile_master_inventory(units_from_file, all_pages_as_images, audit_dir)
            return clean_units
        except Exception as e:
            logging.error(f"Reconciliation failed: {e}")
            return units_from_file

    def _natural_sort_key(self, s: str) -> list:
        """
        Creates a key for "natural" sorting of strings.
        e.g., "A-10" will be sorted after "A-9".
        """
        if not s:
            return []
        # Splits the string into text and number parts
        # e.g., "A-101" -> ['a-', 101, '']
        parts = []
        for part in re.split(r'([0-9]+)', s):
            if part.isdigit():
                parts.append(int(part))
            else:
                parts.append(part.lower())
        return parts

    def _find_numeric_gaps(self, sorted_unit_ids: List[str]) -> List[str]:
        """
        Analyzes a naturally sorted list of unit IDs to find potential
        numeric gaps (e.S., "A-103" is missing between "A-102" and "A-104").
        """
        logging.info(f"Performing gap analysis on {len(sorted_unit_ids)} discovered units...")
        gap_units = []
        # A regex to find the prefix and the numeric suffix of a unit ID
        # e.g., "Tower A-101" -> prefix="Tower A-", number="101"
        id_pattern = re.compile(r'^(.*\D)(\d+)$')

        for i in range(len(sorted_unit_ids) - 1):
            unit_1_id = sorted_unit_ids[i]
            unit_2_id = sorted_unit_ids[i + 1]

            match1 = id_pattern.search(unit_1_id)
            match2 = id_pattern.search(unit_2_id)

            # Check if both units match the "prefix + number" pattern
            if match1 and match2:
                prefix1, num1_str = match1.groups()
                prefix2, num2_str = match2.groups()

                # Check if they share the exact same prefix
                if prefix1 == prefix2:
                    try:
                        num1 = int(num1_str)
                        num2 = int(num2_str)

                        # If there's a gap of 2 or more (e.g., 102 -> 104)
                        if num2 - num1 > 1:
                            # Generate the missing unit IDs
                            for j in range(num1 + 1, num2):
                                gap_unit_id = f"{prefix1}{j}"
                                logging.info(
                                    f"Gap found: '{gap_unit_id}' is missing between '{unit_1_id}' and '{unit_2_id}'.")
                                gap_units.append(gap_unit_id)
                    except ValueError:
                        continue

        if not gap_units:
            logging.info("Gap analysis complete. No numeric gaps found.")
        return gap_units

    def _normalize_unit_id(self, unit_id: Optional[str]) -> str:
        """
        Creates a robust, canonical key for a unit ID by parsing it into alphabetic
        and numeric components, stripping leading zeros from numbers, and then
        re-combining them into a standardized lowercase string.
        e.g., "A - 001", "a-1", "A1", and "Unidad 01" all become "a1".
        """
        if not unit_id:
            return ""

        # Find all sequences of letters or numbers, ignoring other characters
        parts = re.findall(r'([a-zA-Z]+|\d+)', str(unit_id))

        normalized_parts = []
        for part in parts:
            if part.isdigit():
                # Convert to integer and back to string to remove leading zeros
                normalized_parts.append(str(int(part)))
            else:
                # Standardize common prefixes to a single letter or remove them
                # This is key to matching "Unidad 101" with "101"
                cleaned_part = part.lower()
                if cleaned_part in ["unidad", "unit", "depto", "dpto"]:
                    continue  # Ignore these common prefixes entirely
                normalized_parts.append(cleaned_part)

        # Join all parts and convert to lowercase for the final key
        return "".join(normalized_parts).lower()

    def _enrich_units_with_map_availability(self, sot_units: List[ExtractedUnit], map_units: List[ExtractedUnit]) -> \
    List[
        ExtractedUnit]:
        """
        Enriches a source-of-truth list of units with data from a graphical map
        using an intelligent "fill-only" strategy.

        - Business Rule 1: The Graphical Map is the Source of Truth for 'availability', so this field is always overwritten.
        - Business Rule 2: For all other fields, data from the map is used ONLY to fill empty values in the SOT list.
        - Business Rule 3: No new units are added from the map; it is purely for enrichment.
        - Business Rule 4 (NEW): If 'pricing_options' are filled from the map, the 'currency' from the map must also be adopted.
        """
        if not map_units or not sot_units:
            return sot_units

        logging.info(
            f"Starting advanced enrichment: Merging {len(map_units)} map units into {len(sot_units)} SOT units (Fill-Only Strategy).")

        # Step 1: Create a lookup map of the entire map unit object using its normalized ID.
        map_unit_lookup = {
            self._normalize_unit_id(u.unit): u
            for u in map_units if u.unit
        }

        if not map_unit_lookup:
            logging.warning("Enrichment map could not be built from graphical map data.")
            return sot_units

        total_fields_enriched = 0
        # Step 2: Iterate ONLY through the source-of-truth units.
        for sot_unit in sot_units:
            normalized_sot_id = self._normalize_unit_id(sot_unit.unit)
            map_unit = map_unit_lookup.get(normalized_sot_id)

            # If a corresponding unit was found on the map...
            if map_unit:
                # --- Rule 1: Always overwrite availability from the map ---
                if map_unit.availability and sot_unit.availability != map_unit.availability:
                    logging.info(
                        f"Unit '{sot_unit.unit}': OVERWRITING availability from '{sot_unit.availability}' to '{map_unit.availability}' (from map).")
                    sot_unit.availability = map_unit.availability
                    total_fields_enriched += 1

                # --- Rule 2 & 4: For all other fields, fill if the SOT field is empty ---
                for field_name in sot_unit.model_fields.keys():
                    # Skip the special case we already handled
                    if field_name == 'availability':
                        continue

                    sot_value = getattr(sot_unit, field_name)

                    # Define what "empty" means for the SOT unit
                    is_sot_empty = sot_value is None or (isinstance(sot_value, (str, list)) and not sot_value)

                    if is_sot_empty:
                        map_value = getattr(map_unit, field_name)

                        # Check if the map has a non-empty value to contribute
                        has_map_value = map_value is not None and (not isinstance(map_value, (str, list)) or map_value)

                        if has_map_value:
                            logging.info(
                                f"Unit '{sot_unit.unit}': FILLING empty field '{field_name}' with value from map: '{map_value}'.")
                            setattr(sot_unit, field_name, map_value)
                            total_fields_enriched += 1

                            # --- START: THE FIX ---
                            # Business Rule 4: If we just filled the pricing, we MUST also take the currency from the map.
                            if field_name == 'pricing_options' and map_unit.currency:
                                if sot_unit.currency != map_unit.currency:
                                    logging.info(
                                        f"Unit '{sot_unit.unit}': CORRECTING currency to '{map_unit.currency}' to match the new pricing source.")
                                    sot_unit.currency = map_unit.currency
                            # --- END: THE FIX ---

        logging.info(
            f"Enrichment complete. A total of {total_fields_enriched} fields were updated or filled across the SOT units.")
        return sot_units

    def _process_graphical_map_page(self, image_bytes: bytes, audit_dir: Path, page_num: int) -> List[ExtractedUnit]:
        """
        Runs the intelligent, two-pass pipeline for graphical maps.
        Pass 1: Holistic Agent maps valid units.
        Pass 2: Surgical Agent extracts details using the Universal Adapter Model.
        """
        logging.info(f"Running Intelligent Two-Pass Graphical Pipeline on page {page_num}...")
        all_extracted_units = []

        # === PASS 1: HOLISTIC DISCOVERY & MAPPING AGENT ===
        unit_map = self._call_llm_agent_with_resilience(
            prompt_template=HOLISTIC_GRAPHICAL_DISCOVERY_PROMPT,
            model_class=UnitSurveyorMap,
            agent_name="holistic_graphical_discovery",
            audit_dir=audit_dir,
            images=image_bytes,
            page_num=page_num
        )

        if not unit_map or not unit_map.surveyed_unit_rows:
            logging.warning(
                f"Graphical Pipeline Pass 1 found no valid units on page {page_num}. Aborting page processing.")
            return []

        discovered_units = unit_map.surveyed_unit_rows
        logging.info(f"Graphical Pipeline Pass 1 complete. Mapped {len(discovered_units)} units.")

        # === PASS 2: SURGICAL EXTRACTION ===
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            future_to_unit = {
                executor.submit(
                    self._call_llm_agent_with_resilience,
                    prompt_template=GRAPHICAL_SURGICAL_EXTRACTOR_PROMPT,
                    # THE FIX: Uses the Universal Adapter Model defined above
                    model_class=GraphicalSurgicalResponse,
                    agent_name=f"graphical_surgical_extractor_{unit.unit_id_text}",
                    audit_dir=audit_dir,
                    images=image_bytes,
                    page_num=page_num,
                    prompt_args={"unit_id": unit.unit_id_text}
                ): unit for unit in discovered_units
            }

            for future in concurrent.futures.as_completed(future_to_unit):
                unit_info = future_to_unit[future]
                try:
                    # The result is GUARANTEED to be a GraphicalSurgicalResponse with a .units list
                    response_wrapper = future.result()

                    if response_wrapper and response_wrapper.units:
                        for extracted_unit in response_wrapper.units:
                            # Fallback: If AI forgot to explicitly set the ID, use the one we searched for
                            if not extracted_unit.unit:
                                extracted_unit.unit = unit_info.unit_id_text
                            all_extracted_units.append(extracted_unit)

                except Exception as exc:
                    logging.error(
                        f"Surgical extraction for unit '{unit_info.unit_id_text}' generated an exception: {exc}")

        if all_extracted_units:
            logging.info(
                f"Graphical Pipeline Pass 2 complete. Successfully extracted details for {len(all_extracted_units)} units.")
        else:
            logging.warning(f"Graphical Pipeline Pass 2 failed to extract details for any units.")

        return all_extracted_units


    def _create_composite_unit_key(self, unit_data: Dict[str, Any]) -> str:
        """
        Creates a robust, unique key for a unit by combining its normalized
        ID and its location. This is critical for differentiating units that
        share an ID but exist in different towers or locations.

        e.g., ("60A", "Torre A") -> "60a_torre a"
              ("60A", "Torre B") -> "60a_torre b"
              ("PH-1", None)     -> "ph-1_noloc"

        Args:
            unit_data: A dictionary representing a single unit, which must
                       contain a 'unit' key and may contain a 'location' key.

        Returns:
            A standardized, lowercase composite key string.
        """
        if not isinstance(unit_data, dict):
            logging.warning(f"Invalid data type passed to _create_composite_unit_key: {type(unit_data)}")
            return ""

        unit_id = unit_data.get("unit", "")
        location = unit_data.get("location", "noloc")  # Default to 'noloc' if None or missing

        # Normalize the main unit ID using the existing function
        normalized_id = self._normalize_unit_id(unit_id)

        # Handle the location part, ensuring it's a clean string
        normalized_location = str(location).strip().lower() if location else "noloc"

        # Return the combined composite key
        return f"{normalized_id}_{normalized_location}"

    def _authenticate_gdrive(self):
        try:
            return services.authenticate_gdrive()
        except Exception as e:
            logging.error(f"Google Drive authentication failed: {e}", exc_info=True);
            return None

    def _get_file_id_from_url(self, url: str) -> Optional[str]:
        """
        Extracts the Google Drive file ID from a variety of URL formats.
        """
        if not url or not isinstance(url, str):
            return None
        # This regex covers /d/, /file/d/, and folders/ links
        match = re.search(r"/folders/([a-zA-Z0-9_-]+)|/file/d/([a-zA-Z0-9_-]+)|/d/([a-zA-Z0-9_-]+)", url)
        if match:
            # The regex has 3 capture groups; one of them will contain the ID
            return next((g for g in match.groups() if g is not None), None)
        logging.warning(f"Could not extract a valid Google Drive file ID from URL: {url}")
        return None

    def _download_gdrive_file_bytes(self, file_id: str, file_name: str, mime_type: str = "") -> Optional[bytes]:
        """
        Downloads binary files OR Exports native Google Docs/Sheets to PDF.
        """
        fh = io.BytesIO()
    
        # Check if it is a Native Google Doc/Sheet/Slide
        is_native_google_file = mime_type.startswith('application/vnd.google-apps.')
    
        try:
            if is_native_google_file:
                logging.info(f"'{file_name}' is a Native Google file ({mime_type}). Exporting directly to PDF...")
                # Request an export to PDF
                request = self.gdrive_service.files().export_media(
                    fileId=file_id,
                    mimeType='application/pdf'
                )
            else:
                # Standard download for binary files (Images, uploaded PDFs, uploaded Excel)
                request = self.gdrive_service.files().get_media(fileId=file_id, supportsAllDrives=True)

    
            # Download/Export Loop
            for attempt in range(self.MAX_API_RETRIES):
                try:
                    downloader = MediaIoBaseDownload(fh, request)
                    done = False
                    while not done:
                        _, done = downloader.next_chunk()
    
                    logging.info(f"Successfully obtained bytes for '{file_name}'")
                    return fh.getvalue()
                except HttpError as error:
                    if error.resp.status == 404:
                        logging.warning(f"Drive API 404 for '{file_name}' — trying public download...")
                        buf = download_drive_file_public(file_id)
                        if buf:
                            return buf.getvalue()
                        break
                    if error.resp.status in [500, 502, 503, 504] and attempt < self.MAX_API_RETRIES - 1:
                        sleep_time = 2 ** attempt
                        logging.warning(f"GDrive error for '{file_name}', attempt {attempt + 1}. Retrying...")
                        time.sleep(sleep_time)
                    else:
                        raise error  # Re-raise to catch below
    
        except Exception as e:
            logging.error(f"Failed to download/export bytes for '{file_name}' (ID: {file_id}): {e}")
            return None
        return None

    def _convert_to_pdf_via_cloudconvert(self, file_bytes: bytes, original_filename: str) -> Optional[bytes]:
        if not self.CLOUD_CONVERT_API_KEY:
            logging.error("CloudConvert is not configured. Cannot convert non-PDF file.")
            return None

        logging.info(f"Starting conversion for '{original_filename}' via CloudConvert...")

        temp_upload_path = None
        downloaded_file_path = None
        try:
            cloudconvert.configure(api_key=self.CLOUD_CONVERT_API_KEY)

            job = cloudconvert.Job.create(payload={"tasks": {'import-file': {'operation': 'import/upload'},
                                                             'convert-file': {'operation': 'convert',
                                                                              'input': 'import-file',
                                                                              'output_format': 'pdf'},
                                                             'export-file': {'operation': 'export/url',
                                                                             'input': 'convert-file'}}})

            upload_task = next((t for t in job.get('tasks', []) if t.get('name') == 'import-file'), None)
            if not upload_task:
                logging.error(f"Could not find the 'import-file' task for '{original_filename}'.");
                return None

            with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{original_filename}") as temp_f:
                temp_f.write(file_bytes)
                temp_upload_path = temp_f.name

            cloudconvert.Task.upload(file_name=temp_upload_path, task=upload_task)

            job = cloudconvert.Job.wait(id=job['id'])
            if job.get('status') == 'error':
                error_details = job.get('tasks', [{}])[0].get('message', 'No error details.')
                logging.error(f"CloudConvert job failed for '{original_filename}': {error_details}");
                return None

            export_task = next((t for t in job['tasks'] if t['name'] == 'export-file'), None)
            if not export_task:
                logging.error("Could not find export task in completed CloudConvert job.");
                return None

            res = cloudconvert.Task.wait(id=export_task['id'])
            first_file = res.get("result", {}).get("files", [])[0]

            # --- START: THE FIX IS HERE ---
            # 1. Download the file and get its path (this is a string)
            downloaded_file_path = cloudconvert.download(filename=first_file['filename'], url=first_file['url'])

            # 2. Open the downloaded file in binary read mode ('rb')
            with open(downloaded_file_path, 'rb') as f:
                # 3. Read the file's content into memory as bytes
                content_bytes = f.read()

            logging.info(f"Successfully converted and read bytes for '{original_filename}'.")

            # 4. Return the actual bytes, which is what fitz.open() expects
            return content_bytes
            # --- END: THE FIX IS HERE ---

        except Exception as e:
            logging.critical(f"A critical error occurred during CloudConvert processing for '{original_filename}': {e}",
                             exc_info=True)
            return None

        finally:
            # Clean up both the temporary upload file and the final downloaded file
            if temp_upload_path and os.path.exists(temp_upload_path):
                os.remove(temp_upload_path)
                logging.info(f"Cleaned up temporary upload file: {temp_upload_path}")
            if downloaded_file_path and os.path.exists(downloaded_file_path):
                os.remove(downloaded_file_path)
                logging.info(f"Cleaned up temporary downloaded file: {downloaded_file_path}")

    

    def _get_extension_from_mime(self, mime_type: str) -> str:
        """Helper to map Google Drive MIME types to file extensions."""
        MIME_MAP = {
            # Microsoft Excel
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '.xlsx',
            'application/vnd.ms-excel': '.xls',
            # Microsoft Word
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
            'application/msword': '.doc',
            # Images
            'image/jpeg': '.jpg',
            'image/png': '.png',
            'image/heic': '.heic',
            # PowerPoint (just in case)
            'application/vnd.openxmlformats-officedocument.presentationml.presentation': '.pptx',
        }
        return MIME_MAP.get(mime_type, '')

    

    def _get_or_create_processable_pdf_bytes(self, file_info: dict) -> Optional[bytes]:
        """
        Orchestrates fetching bytes. 
        1. Identifies if Native Google File -> Exports to PDF (Done in _download_gdrive_file_bytes).
        2. If Binary File -> Downloads.
        3. If not PDF -> Renames safely and Converts via CloudConvert.
        """
        if not file_info or 'id' not in file_info or 'name' not in file_info:
            logging.error("Cannot process file: file_info dictionary is incomplete.")
            return None
    
        file_mime_type = file_info.get('mimeType', '')
        original_name = file_info['name']
    
        # --- STEP 1: DOWNLOAD OR EXPORT ---
        # We pass the mime_type so the downloader knows whether to 'get' or 'export'
        file_bytes = self._download_gdrive_file_bytes(
            file_info['id'],
            original_name,
            mime_type=file_mime_type
        )
    
        if not file_bytes:
            return None
    
        # --- STEP 2: CHECK IF ALREADY PDF ---
        # If it was a Native Google file, _download_gdrive_file_bytes already exported it as PDF.
        if file_mime_type.startswith('application/vnd.google-apps.'):
            logging.info(f"Native file '{original_name}' was successfully exported as PDF.")
            return file_bytes

        # Check by MIME type or extension
        if 'pdf' in file_mime_type or original_name.lower().endswith('.pdf'):
            logging.info(f"File '{original_name}' is already a PDF. No conversion needed.")
            return file_bytes
    
        # Check by content magic bytes — handles cases where metadata is unreliable
        # (e.g. service account fallback returns application/octet-stream)
        if file_bytes[:4] == b'%PDF':
            logging.info(f"File '{original_name}' detected as PDF via content magic bytes.")
            return file_bytes

        # --- STEP 3: CONVERT NON-PDF BINARIES (e.g. Uploaded .docx, .xlsx) ---
        # (This includes the fix for the CloudConvert INVALID_FILENAME error)
    
        # Sanitize filename
        safe_name = re.sub(r'[^a-zA-Z0-9\.\-_]', '_', original_name)
    
        # Ensure extension exists (PDF already caught by magic bytes above)
        _, ext = os.path.splitext(safe_name)
        if not ext:
            if file_bytes[:2] == b'\xff\xd8':
                safe_name += ".jpg"
            elif file_bytes[:4] == b'\x89PNG':
                safe_name += ".png"
            elif 'sheet' in file_mime_type or 'excel' in file_mime_type:
                safe_name += ".xlsx"
            elif 'word' in file_mime_type or 'document' in file_mime_type:
                safe_name += ".docx"
            elif 'image' in file_mime_type:
                safe_name += ".png"
    
        logging.info(f"'{original_name}' is a non-PDF binary. converting via CloudConvert as '{safe_name}'.")
        return self._convert_to_pdf_via_cloudconvert(file_bytes, safe_name)


    def _remap_json_keys_recursively(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            return {self.REVERSED_SYNONYM_MAP.get(k, k): self._remap_json_keys_recursively(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._remap_json_keys_recursively(elem) for elem in obj]
        else:
            return obj


    def _call_llm_agent_with_resilience(
            self,
            prompt_template: str,
            model_class: Type[T],
            agent_name: str,
            audit_dir: Path,
            images: Optional[Any] = None,
            page_num: int = 0,
            prompt_args: Optional[Dict[str, Any]] = None,
            specific_model=None  # kept for backward compat, ignored — OpenRouter handles model selection
    ) -> Optional[T]:
        logging.info(f"Deploying Agent: {agent_name}" + (f" on page {page_num}" if page_num else ""))
    
        if prompt_args:
            prompt = prompt_template.format(**prompt_args)
        else:
            prompt = prompt_template
    
        audit_filename_suffix = f"page_{page_num}_{agent_name}" if page_num else agent_name
        clean_text = ""
        initial_validation_error = None
        response_text = None
    
        for attempt in range(self.MAX_API_RETRIES):
            try:
                # ── Build OpenAI-compatible messages ──────────────────────
                msg_content: list[dict] = [{"type": "text", "text": prompt}]
    
                if images:
                    image_list = images if isinstance(images, list) else [images]
                    for image_bytes in image_list:
                        try:
                            img = Image.open(io.BytesIO(image_bytes))
                            width, height = img.size
                            if width > 2048 or height > 2048:
                                scale = 2048 / max(width, height)
                                img = img.resize((int(width * scale), int(height * scale)),
                                                  Image.Resampling.LANCZOS)
                            # Convert PIL Image to base64 JPEG
                            buf = io.BytesIO()
                            img.save(buf, format="JPEG", quality=60)
                            b64 = base64.b64encode(buf.getvalue()).decode()
                            msg_content.append({
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64}"}
                            })
                        except Exception as img_e:
                            logging.error(f"Failed to process image for {agent_name}: {img_e}", exc_info=True)
                            return None
    
                # ── OpenRouter call ──────────────────────────────────────
                completion = self.openrouter_client.chat.completions.create(
                    model=self.OPENROUTER_MODEL,
                    messages=[{"role": "user", "content": msg_content}],
                    response_format={"type": "json_object"},
                    timeout=600,
                )
                response_text = completion.choices[0].message.content
                break
    
            except Exception as e:
                logging.warning(
                    f"API call for '{agent_name}' failed on attempt {attempt + 1}/{self.MAX_API_RETRIES}: {e}")
                if attempt < self.MAX_API_RETRIES - 1:
                    sleep_time = 2 ** (attempt + 1)
                    logging.info(f"Retrying in {sleep_time} seconds...")
                    time.sleep(sleep_time)
                else:
                    logging.error(f"API call for '{agent_name}' failed after {self.MAX_API_RETRIES} attempts.")
                    response_text = None
    
        if response_text is None:
            logging.error(f"Could not get a response from the LLM for '{agent_name}' after all attempts.")
            return None
    
        try:
            logging.info(f"[{agent_name}] RAW LLM RESPONSE ----\n{response_text}\n---- END RAW RESPONSE")
            clean_text = _clean_llm_json_output(response_text)
            _save_audit_artifact(audit_dir, f"{audit_filename_suffix}_raw.json", clean_text)
    
            if not clean_text:
                logging.error(f"{agent_name} returned empty or invalid JSON.")
                return None
        except Exception as e:
            logging.error(f"An unexpected error occurred while processing the LLM response for {agent_name}: {e}",
                          exc_info=True)
            return None
    
        try:
            return model_class.model_validate_json(clean_text)
        except (ValidationError, json.JSONDecodeError) as e:
            logging.error(
                f"[{agent_name}] VALIDATION FAILED FOR THIS EXACT TEXT ----\n{clean_text}\n---- END FAILED TEXT")
    
            if model_class == DocumentClassification:
                try:
                    logging.info(f"Attempting Level 0.1 Recovery (Classifier Normalization) for {agent_name}...")
                    data = json.loads(clean_text)
                    doc_type_raw = data.get("document_type", "")
                    doc_type_lower = doc_type_raw.lower().strip()
                    if "price list" in doc_type_lower or "hybrid" in doc_type_lower:
                        data["document_type"] = DocumentType.PRICE_LIST.value
                    elif "graphical map" in doc_type_lower:
                        data["document_type"] = DocumentType.GRAPHICAL_MAP.value
                    elif "brochure" in doc_type_lower:
                        data["document_type"] = DocumentType.UNIT_BROCHURE.value
                    elif "floor plan" in doc_type_lower:
                        data["document_type"] = DocumentType.FLOOR_PLAN.value
                    else:
                        data["document_type"] = DocumentType.OTHER.value
                    validated_obj = DocumentClassification.model_validate(data)
                    logging.info(f"Level 0.1 Recovery SUCCEEDED. Normalized type to '{data['document_type']}'.")
                    return validated_obj
                except Exception as norm_e:
                    logging.warning(f"Level 0.1 Recovery (Classifier Normalization) failed: {norm_e}.")
    
            logging.warning(f"{agent_name} direct validation failed: {e}. Starting Recovery Protocol.")
            initial_validation_error = e
    
            if clean_text.strip().startswith('[') and issubclass(model_class, BaseModel):
                try:
                    logging.info(f"Attempting Level 0.2 Recovery (Unwrapping raw list) for {agent_name}...")
                    raw_list = json.loads(clean_text)
                    if len(raw_list) == 1 and isinstance(raw_list[0], dict):
                        validated_obj = model_class.model_validate(raw_list[0])
                        logging.info(f"Level 0.2 Recovery SUCCEEDED for {agent_name}.")
                        return validated_obj
                except (ValidationError, json.JSONDecodeError, IndexError) as unwrap_e:
                    logging.warning(f"Level 0.2 Recovery failed for {agent_name}: {unwrap_e}.")
    
            if clean_text.strip().startswith('[') and len(model_class.model_fields) == 1:
                try:
                    logging.info(f"Attempting Level 0.5 Recovery (Wrapping raw list) for {agent_name}...")
                    raw_list = json.loads(clean_text)
                    expected_field_name = list(model_class.model_fields.keys())[0]
                    wrapped_data = {expected_field_name: raw_list}
                    validated_obj = model_class.model_validate(wrapped_data)
                    logging.info(f"Level 0.5 Recovery SUCCEEDED for {agent_name}.")
                    return validated_obj
                except (ValidationError, json.JSONDecodeError, IndexError) as wrap_e:
                    logging.warning(f"Level 0.5 Recovery failed for {agent_name}: {wrap_e}.")
    
        try:
            logging.info(f"Attempting Level 1 Recovery (Field Remapping) for {agent_name}...")
            raw_data = json.loads(clean_text)
            corrected_data = self._remap_json_keys_recursively(raw_data)
            _save_audit_artifact(audit_dir, f"{audit_filename_suffix}_lvl1_remapped.json", corrected_data)
            validated_obj = model_class.model_validate(corrected_data)
            logging.info(f"Level 1 Recovery SUCCEEDED for {agent_name}.")
            return validated_obj
        except Exception as l1_e:
            logging.warning(f"Level 1 Recovery failed for {agent_name}: {l1_e}. Escalating to Level 2.")
    
        try:
            logging.info(f"Attempting Level 2 Recovery (Re-Prompting) for {agent_name}...")
            if not initial_validation_error:
                logging.error(f"Cannot perform Level 2 Recovery for {agent_name} without an initial validation error.")
                return None
    
            correction_prompt = CORRECTION_PROMPT_TEMPLATE.format(validation_error=str(initial_validation_error),
                                                                  raw_json=clean_text)
            # --- USE OPENROUTER FOR CORRECTION TOO ---
            correction_completion = self.openrouter_client.chat.completions.create(
                model=self.OPENROUTER_MODEL,
                messages=[{"role": "user", "content": correction_prompt}],
                response_format={"type": "json_object"},
                timeout=600,
            )
            corrected_json_text = _clean_llm_json_output(correction_completion.choices[0].message.content)
            _save_audit_artifact(audit_dir, f"{audit_filename_suffix}_lvl2_reprompted.json", corrected_json_text)
    
            if not corrected_json_text:
                logging.error(f"Level 2 Recovery for {agent_name} returned empty JSON.")
                raise ValueError("Re-prompting yielded no JSON.")
    
            validated_obj = model_class.model_validate_json(corrected_json_text)
            logging.info(f"Level 2 Recovery SUCCEEDED for {agent_name}.")
            return validated_obj
        except Exception as l2_e:
            logging.error(f"Level 2 Recovery failed for {agent_name}: {l2_e}")
    
        logging.error(f"{agent_name} validation and all recovery attempts failed.")
        logging.error(f"Problematic Text for {agent_name}: ----\n{clean_text}\n----")
        return None


    def _heal_missing_unit_categories(self, units: List[ExtractedUnit]) -> List[ExtractedUnit]:
        """
        Performs a robust, constrained, top-down healing pass to fill in missing
        hierarchical data like bedroom counts or property types. This function operates
        on a pre-sorted list of units and is updated to handle list-based property types.

        Args:
            units: A list of ExtractedUnit objects, pre-sorted by vertical position.

        Returns:
            The same list of units, with missing categories logically and safely filled in.
        """
        logging.info(f"Starting constrained self-healing for {len(units)} pre-sorted units.")
        if not units:
            return []

        # --- STEP 1: Build Document-Level "Truth Sets" ---
        # This creates a definitive "palette" of valid categories that exist in the document.
        truth_set_bedrooms = {u.bedrooms for u in units if u.bedrooms is not None}

        # --- THE FIX IS HERE ---
        # We use a nested set comprehension to flatten the list of lists into a single set of strings.
        # e.g., [['Condo'], ['Condo', 'Beachfront']] becomes {'Condo', 'Beachfront'}
        truth_set_property_type = {
            p_type
            for u in units if u.property_type
            for p_type in u.property_type
        }
        # --- END FIX ---

        logging.info(f"Discovered Truth Set for 'bedrooms': {truth_set_bedrooms if truth_set_bedrooms else 'None'}")
        logging.info(
            f"Discovered Truth Set for 'property_type': {truth_set_property_type if truth_set_property_type else 'None'}")

        # --- STEP 2: Apply Constrained Forward-Fill ---
        # The rest of this logic works correctly as is, because it's just assigning the
        # last known value (which is now correctly a list).
        last_known_bedrooms = None
        last_known_property_type = None
        healed_count = 0

        for unit in units:
            # --- Healing Logic for Bedrooms ---
            if unit.bedrooms is not None:
                last_known_bedrooms = unit.bedrooms
            elif last_known_bedrooms is not None:
                unit.bedrooms = last_known_bedrooms
                logging.info(
                    f"Healed unit '{unit.unit}': Assigned missing 'bedrooms' with last known value: {last_known_bedrooms}.")
                healed_count += 1

            # --- Healing Logic for Property Type ---
            if unit.property_type is not None and unit.property_type:  # Check for non-empty list
                last_known_property_type = unit.property_type
            elif last_known_property_type is not None:
                unit.property_type = last_known_property_type
                logging.info(
                    f"Healed unit '{unit.unit}': Assigned missing 'property_type' with last known value: '{last_known_property_type}'.")
                healed_count += 1

        if healed_count > 0:
            logging.info(f"Constrained self-healing complete. Corrected {healed_count} missing data points.")
        else:
            logging.info("Constrained self-healing pass complete. No corrections were needed.")

        return units

    # ==============================================================================
    # === START: REPLACEMENT FOR THE _normalize_unit_id FUNCTION in Orchestrator
    # ==============================================================================
    def _normalize_unit_id(self, unit_id: Optional[str]) -> str:
        """
        Creates a robust, canonical key for a unit ID by parsing it into alphabetic
        and numeric components, stripping leading zeros from numbers, and then
        re-combining them into a standardized lowercase string.
        e.g., "A - 001", "a-1", and "A1" all become "a1".
        """
        if unit_id is None:
            return ""

        # Find all sequences of letters or numbers
        parts = re.findall(r'([a-zA-Z]+|\d+)', str(unit_id))

        normalized_parts = []
        for part in parts:
            if part.isdigit():
                # Convert to integer and back to string to remove leading zeros
                normalized_parts.append(str(int(part)))
            else:
                # Keep alphabetic parts as they are
                normalized_parts.append(part)

        # Join all parts and convert to lowercase for the final key
        return "".join(normalized_parts).lower()

    # ==============================================================================
    # === END: REPLACEMENT FOR THE _normalize_unit_id FUNCTION
    # ==============================================================================

    def _fuse_units_by_source_authority(self, all_units_by_id: Dict[str, List[tuple]]) -> List[ExtractedUnit]:
        """
        Performs a robust, field-level fusion of unit data using a "Base + Overwrite + Fill" strategy.
        It correctly merges data from different documents and applies business logic for sold units.
        """
        logging.info(f"Starting robust 'Base + Overwrite + Fill' Fusion on {len(all_units_by_id)} unique unit IDs.")
        fused_units: List[ExtractedUnit] = []

        for unit_id, versions in all_units_by_id.items():
            if not versions: continue

            base_unit = next((u.model_copy(deep=True) for u, dtype in versions if dtype == DocumentType.PRICE_LIST),
                             None)
            if not base_unit:
                base_unit = versions[0][0].model_copy(deep=True)

            map_version = next((u for u, dtype in versions if dtype == DocumentType.GRAPHICAL_MAP), None)
            if map_version and map_version.availability is not None:
                logging.info(
                    f"Unit ID '{unit_id}': Overwriting availability with data from Graphical Map ('{map_version.availability}').")
                base_unit.availability = map_version.availability

            all_versions_units = [u for u, dtype in versions]
            for field_name in base_unit.model_fields.keys():
                # Skip overwriting pricing_options if it's already populated
                if field_name == 'pricing_options' and getattr(base_unit, field_name):
                    continue
                if getattr(base_unit, field_name) is None or getattr(base_unit, field_name) in ([], ""):
                    fill_value = next((getattr(u, field_name) for u in all_versions_units if
                                       getattr(u, field_name) is not None and getattr(u, field_name) not in ([], "")),
                                      None)
                    if fill_value is not None:
                        logging.info(
                            f"Unit ID '{unit_id}': Filling missing field '{field_name}' with value '{fill_value}'.")
                        setattr(base_unit, field_name, fill_value)

            if base_unit.availability is None:
                base_unit.availability = "Available"

            # --- START: NEW BUSINESS LOGIC TO REMOVE PRICE FROM UNAVAILABLE UNITS ---
            if base_unit.availability.lower() in ["sold", "reserved"]:
                if base_unit.pricing_options:
                    logging.info(f"Unit ID '{unit_id}' is {base_unit.availability}. Removing pricing information.")
                    base_unit.pricing_options = []
            # --- END: NEW BUSINESS LOGIC ---

            fused_units.append(base_unit)

        logging.info(f"Robust Fusion complete. Consolidated to {len(fused_units)} unique units.")
        return fused_units

    # ==============================================================================
    # === START: NEW HITL RULE ENGINE
    # ==============================================================================

    def _apply_human_enrichment_rules(self, units: List[Any], rules: List[Dict[str, Any]], overwrite: bool = True) -> \
    List[Any]:
        """
        Applies human-in-the-loop rules to enrich unit data.
        Updated to handle Pydantic ExtractedUnit objects using getattr/setattr.
        """
        if not rules or not units:
            return units

        mode = "Overwrite" if overwrite else "Enrich-Only"
        logging.info(f"Applying {len(rules)} HITL rules to {len(units)} units in '{mode}' mode (Layering Strategy)...")

        for unit in units:
            for rule in rules:
                matched_rule = False
                rule_type = rule.get('rule_type')

                # --- TYPE 1: MULTI-MATCH (Advanced) ---
                if rule_type == 'multi_match':
                    conditions = rule.get('match_conditions', {})
                    if conditions:
                        all_conditions_met = True
                        for field, target_val in conditions.items():
                            # FIX: Use getattr for Pydantic objects
                            unit_val = getattr(unit, field, None)

                            # FIX: Handle case where DB has ["Condo"] (list) but rule expects "Condo" (str)
                            if isinstance(unit_val, list) and not isinstance(target_val, list):
                                unit_val_strs = [str(x) for x in unit_val]
                                if str(target_val) not in unit_val_strs:
                                    all_conditions_met = False
                                    break
                                continue

                            # Standard List vs List or Value vs Value logic
                            if isinstance(target_val, list):
                                if unit_val not in target_val:
                                    all_conditions_met = False
                                    break
                            elif str(unit_val) != str(target_val):
                                all_conditions_met = False
                                break

                        if all_conditions_met:
                            matched_rule = True

                # --- TYPE 2: STANDARD MATCHES (Legacy/Regex) ---
                else:
                    field_to_match = rule.get("match_field", "unit")
                    # FIX: Use getattr for Pydantic objects
                    raw_val = getattr(unit, field_to_match, "")

                    # FIX: Unwrap list if found (e.g., ["Condo"] -> "Condo")
                    if isinstance(raw_val, list):
                        value_to_check = str(raw_val[0]) if raw_val else ""
                    else:
                        value_to_check = str(raw_val)

                    if value_to_check:
                        try:
                            if rule_type == 'prefix' and value_to_check.startswith(rule.get('match_value', '')):
                                matched_rule = True
                            elif rule_type == 'regex' and re.search(rule.get('match_value', ''), value_to_check):
                                matched_rule = True
                            elif rule_type == 'exact' and value_to_check == rule.get('match_value', ''):
                                matched_rule = True
                            elif rule_type == 'range':
                                try:
                                    unit_val_num = float(value_to_check)
                                    conditions = rule.get('match_value', {})
                                    if isinstance(conditions, dict):
                                        if conditions.get('gte') is not None and unit_val_num < conditions[
                                            'gte']: continue
                                        if conditions.get('lte') is not None and unit_val_num > conditions[
                                            'lte']: continue
                                        matched_rule = True
                                except ValueError:
                                    pass
                        except Exception as e:
                            logging.error(f"Rule Error {rule.get('name')}: {e}")

                # --- APPLY & CONTROL FLOW ---
                if matched_rule:
                    set_values = rule.get('set_values', {})
                    for field, new_value in set_values.items():
                        # FIX: Use getattr/setattr for Pydantic objects
                        current_val = getattr(unit, field, None)

                        # Rules are stored as JSON dictionaries, while the
                        # Pydantic model expects PricingOption instances.
                        # Normalize before assignment to avoid silently
                        # bypassing validation and serializer warnings.
                        if field == 'pricing_options' and isinstance(new_value, list):
                            new_value = [
                                option if isinstance(option, PricingOption)
                                else PricingOption.model_validate(option)
                                for option in new_value
                                if isinstance(option, (dict, PricingOption))
                            ]

                        if overwrite or current_val is None:
                            update_needed = False

                            if current_val != new_value:
                                update_needed = True
                                # Optional: Extra check for float precision issues
                                if isinstance(current_val, float) and isinstance(new_value, float):
                                    if abs(current_val - new_value) < 0.001:
                                        update_needed = False

                            if update_needed:
                                setattr(unit, field, new_value)
                                logging.info(
                                    f"[HITL] Unit '{getattr(unit, 'unit', 'Unknown')}': Set '{field}' to '{new_value}' via rule '{rule.get('name')}'")

                    if not rule.get('continue_on_match', False):
                        break

        return units

    # ==============================================================================
    # === END: NEW HITL RULE ENGINE
    # ==============================================================================

    # ==============================================================================
    # === START: NEW ALERTING MECHANISM
    # ==============================================================================
    def _send_alert_email(self, dev_name: str, missing_fields: set):
        """
        Placeholder for a real email/ops integration (e.g., SendGrid, SNS).
        Triggers a critical log entry to notify operators that manual
        intervention (adding enrichment rules) is required.
        """
        # --- THIS IS A PLACEHOLDER ---
        # In a production system, this function would:
        # 1. Connect to an SMTP server or email API (e.g., SendGrid, AWS SES).
        # 2. Format a proper HTML email/alert.
        # 3. Send to a designated operations team email address.
        # 4. Implement rate-limiting (e.g., via a cache/database) to avoid
        #    spamming alerts (e.g., alert only once per 24h per development).

        logging.critical(f"--- OPERATOR ALERT ---")
        logging.critical(f"Development: '{dev_name}'")
        logging.critical(f"Action Required: Units were processed but are missing critical data: {missing_fields}.")
        logging.critical(f"Cause: No 'human_enrichment_rules' are defined in this development's Qdrant payload.")
        logging.critical(
            f"To Fix: Please add rules to the Qdrant payload to fill in this data (e.g., bedrooms, property_type).")
        logging.critical(f"----------------------")
        pass

    # ==============================================================================
    # === END: NEW ALERTING MECHANISM
    # ==============================================================================

    def _normalize_currency(self, currency_text: Optional[str]) -> str:
        """
        Cleans and standardizes a currency string to its official ISO 4217 code.
        This function corrects common typos (like MNX -> MXN) and handles variations.
        """
        # If the input is empty or None, default to a standard currency.
        # The LLM prompts have a Magnitude Rule to infer currency from prices.
        if not currency_text:
            return "USD"

        # The map for correcting common errors and variations.
        CURRENCY_MAP = {
            # --- Mexican Peso (MXN) ---
            "mnx": "MXN",  # The specific typo we are fixing
            "mxn": "MXN",
            "mn": "MXN",  # Common abbreviation for "Moneda Nacional"
            "pesos": "MXN",
            "peso": "MXN",
            "mex": "MXN",

            # --- US Dollar (USD) ---
            "usd": "USD",
            "dls": "USD",
            "dollar": "USD",
            "dollars": "USD",
            "us": "USD",
        }

        # Clean the input text by making it lowercase and removing whitespace
        clean_text = currency_text.lower().strip()

        # Return the corrected code from the map.
        # If not found, return the original text in uppercase as a fallback.
        return CURRENCY_MAP.get(clean_text, currency_text.upper())


    def _enrich_and_merge_payload(self, existing_payload: dict, source_of_truth_units: list, audit_dir: Path,
                                  human_rules: List[Dict[str, Any]]) -> dict:
        """
        Constructs the final Qdrant payload.
        This function takes the definitive, already-processed list of units for this run,
        applies final business rules, and formats the payload for storage.
        It DOES NOT merge with historical unit data, treating the current run's data as absolute.
        """
        logging.info(f"Finalizing payload with {len(source_of_truth_units)} source-of-truth units.")

        # The incoming list is the absolute source of truth for this run.
        final_unit_list = source_of_truth_units

        # --- Apply Final Business Logic ---
        for unit in final_unit_list:
            # Normalize currency string from LLM output
            unit['currency'] = self._normalize_currency(unit.get('currency'))

            lowest_price = _get_lowest_price(unit)
            if lowest_price is None and unit.get('availability', '').lower() in ['available', 'proximamente']:
                logging.warning(
                    f"Unit '{unit.get('unit')}' is Available but has no price. Preserving status as 'Available'.")

        # --- Development-level currency unification ---
        # Apply the magnitude rule across all priced units. Previously it only
        # counted high-priced units that were already labelled USD, so a mixed
        # LLM response could incorrectly force an MXN price list to USD.
        mxn_count = sum(1 for u in final_unit_list if u.get('currency') == 'MXN')
        usd_count = sum(1 for u in final_unit_list if u.get('currency') == 'USD')
        if mxn_count + usd_count > 0:
            dominant = infer_dominant_currency(final_unit_list)
            high_magnitude_count = sum(
                1
                for u in final_unit_list
                if (_get_lowest_price(u) or 0) > 5_000_000
            )
            changed = sum(1 for u in final_unit_list if u.get('currency') != dominant)
            if changed:
                logging.info(
                    f"Unifying {changed} unit(s) to {dominant} "
                    f"(MXN={mxn_count}, USD={usd_count}, "
                    f"high-magnitude={high_magnitude_count})"
                )
                for unit in final_unit_list:
                    unit['currency'] = dominant
        # --- END currency unification ---
        # --- HITL Alerting Mechanism (Check for missing data in available units) ---
        if not human_rules:
            critical_fields_to_check = ['bedrooms', 'property_type', 'model']
            missing_fields_found = set()

            for unit in final_unit_list:
                # We only care about missing data for units that are actually for sale.
                if unit.get('availability', '').lower() not in ['sold', 'reserved']:
                    for field in critical_fields_to_check:
                        if not unit.get(field):  # Checks for None, empty strings, or empty lists
                            missing_fields_found.add(field)

            if missing_fields_found:
                dev_name = existing_payload.get("development_name", "Unknown Development")
                self._send_alert_email(dev_name, missing_fields_found)

        if not final_unit_list:
            logging.warning("The final unit list is empty. The payload will be updated with no units.")
        else:
            logging.info(f"Finalization complete. Payload will contain {len(final_unit_list)} units.")

        # --- Construct the New Payload ---
        markdown_summary = _generate_markdown_summary(final_unit_list)
        _save_audit_artifact(audit_dir, "06_final_summary.md", markdown_summary)

        # Start with a copy of the old payload to preserve metadata
        payload = existing_payload.copy()
        payload['unit_prices'] = final_unit_list
        payload['last_processed_timestamp'] = datetime.now().isoformat()

        # Recalculate summary fields based on the new, clean data
        available_units = [u for u in final_unit_list if u.get('availability', '').lower() == 'available']
        usd_prices, mxn_prices = [], []

        for u in available_units:
            lowest_price = _get_lowest_price(u)
            if lowest_price is None: continue
            if u.get('currency') == 'USD':
                usd_prices.append(lowest_price)
            elif u.get('currency') == 'MXN':
                mxn_prices.append(lowest_price)

        payload['price_range_usd'] = [min(usd_prices), max(usd_prices)] if usd_prices else []
        payload['price_range_mxn'] = [min(mxn_prices), max(mxn_prices)] if mxn_prices else []

        # --- START: BEDROOMS FIELD UPDATE LOGIC ---
        bedrooms_set = set()
        for u in final_unit_list:
            beds_value = u.get('bedrooms')
            # Check if the value is a number (integer or float)
            if isinstance(beds_value, (int, float)):
                # Add the integer value to the set to ensure uniqueness
                bedrooms_set.add(int(beds_value))

        # Create a sorted list from the unique set of bedroom counts.
        # This will overwrite the existing 'bedrooms' field with the fresh data.
        payload['bedrooms'] = sorted(list(bedrooms_set))
        logging.info(f"Recalculated bedrooms summary list: {payload['bedrooms']}")
        # --- END: BEDROOMS FIELD UPDATE LOGIC ---

        _save_audit_artifact(audit_dir, "07_final_qdrant_payload.json", payload)
        logging.info("Successfully created final, cleaned payload. Artifact saved.")
        return payload

    def _update_qdrant_payload(self, payload, point_id, dev_name):
        try:
            # 1. Perform the Update
            logging.info(
                f"Updating Point ID: {point_id} for '{dev_name}' with {len(payload.get('unit_prices', []))} units.")

            self.qc.set_payload(
                collection_name=self.DEVELOPMENTS_COLLECTION,
                payload=payload,
                points=[point_id],
                wait=True
            )

            # 2. IMMEDIATE VERIFICATION (Add this block)
            # -------------------------------------------------------
            verify_points = self.qc.retrieve(
                collection_name=self.DEVELOPMENTS_COLLECTION,
                ids=[point_id],
                with_payload=True
            )

            if verify_points:
                saved_units = verify_points[0].payload.get('unit_prices', [])
                logging.info(f"--- VERIFICATION ---")
                logging.info(f"Read-Back Unit Count: {len(saved_units)}")
                if len(saved_units) > 0:
                    first = saved_units[0].get('unit', 'N/A')
                    last = saved_units[-1].get('unit', 'N/A')
                    logging.info(f"Range: {first} ... {last}")

                if len(saved_units) != len(payload.get('unit_prices', [])):
                    logging.critical(
                        f"MISMATCH! Sent {len(payload['unit_prices'])} units but DB has {len(saved_units)}!")
                else:
                    logging.info("SUCCESS: Database matches payload.")
            # -------------------------------------------------------

            logging.info(f"QDRANT UPDATE COMPLETE for '{dev_name}'.")

        except Exception as e:
            raise RuntimeError(f"Could not update Qdrant payload for '{dev_name}': {e}")

    def run(self):
        # Load development list from registry (replaces index.txt)
        from lib.registry import list_registry, get_registry

        if self.args.development:
            # The source and target Qdrant records are the authoritative inputs
            # for a targeted repair.  Older records can legitimately predate
            # the SQLite registry (for example, "Fabula" vs "Fabula Tulum"),
            # so do not reject a repair before the exact Qdrant lookup below.
            if not get_registry(self.args.development):
                logging.warning(
                    "Development '%s' is not present in the registry; "
                    "continuing with the exact Qdrant name lookup.",
                    self.args.development,
                )
            devs_to_process = [self.args.development]
        else:
            entries = list_registry()
            devs_to_process = [e["listing_name"] for e in entries if e.get("listing_name")]
            logging.info(f"Loaded {len(devs_to_process)} developments from registry.")
    
        is_single_run = self.args.run_once or self.args.development is not None
    
        while True:
            for dev_name in devs_to_process:
                run_timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                audit_dir = self.AUDIT_DIR_BASE / f"{re.sub(r'[^a-zA-Z0-9]', '_', dev_name)}_{run_timestamp}"
                audit_dir.mkdir(parents=True, exist_ok=True)
                logging.info(f"--- Processing Development: '{dev_name}' ---")
    
                try:
                    # ==============================================================================
                    # STEP 1: READ CONFIGURATION FROM SOURCE (rivieramaya-reai)
                    # ==============================================================================
                    # We fetch the record from the ingestion layer to get the fresh Google Drive URLs.
                    source_points, _ = self.qc.scroll(
                        collection_name=self.SOURCE_COLLECTION,
                        scroll_filter=models.Filter(
                            must=[models.FieldCondition(key="development_name",
                                                        match=models.MatchValue(value=dev_name))]
                        ),
                        limit=1, with_payload=True
                    )
    
                    if not source_points:
                        logging.error(
                            f"Could not find record for '{dev_name}' in SOURCE ({self.SOURCE_COLLECTION}). Skipping.")
                        continue
    
                    source_payload = source_points[0].payload
    
                    # ==============================================================================
                    # STEP 2: READ TARGET STATE (seo_optimized_listings)
                    # ==============================================================================
                    # We fetch the record from the serving layer to get the existing unit data 
                    # and the Point ID for the final update.
                    target_points, _ = self.qc.scroll(
                        collection_name=self.DEVELOPMENTS_COLLECTION,
                        scroll_filter=models.Filter(
                            must=[models.FieldCondition(key="development_name",
                                                        match=models.MatchValue(value=dev_name))]
                        ),
                        limit=1, with_payload=True
                    )
    
                    if not target_points:
                        logging.error(
                            f"Could not find record for '{dev_name}' in TARGET ({self.DEVELOPMENTS_COLLECTION}). Skipping.")
                        continue
    
                    existing_payload = target_points[0].payload
                    point_id = target_points[0].id
                    human_rules = existing_payload.get("human_enrichment_rules", [])
    
                    # 2. CONFIGURATION: Scan for Multiple Price List URLs (Suffix Pattern)
                    # -------------------------------------------------------------------
                    # NOTE: We now extract these URLs from 'source_payload' instead of 'existing_payload'
                    price_list_urls = []
    
                    # A. Check the primary 'price_list_url'
                    primary_url = source_payload.get("price_list_url")
                    if primary_url:
                        price_list_urls.append(primary_url)
    
                    # B. Scan for price_list_url_2, price_list_url_3, etc.
                    # We continue scanning until we hit a missing key.
                    url_counter = 2
                    while True:
                        key = f"price_list_url_{url_counter}"
                        next_url = source_payload.get(key)
                        if next_url:
                            price_list_urls.append(next_url)
                            url_counter += 1
                        else:
                            # Stop scanning as soon as we break the sequence
                            break
    
                    map_url = source_payload.get("availability_map_url")
                    brochure_url = source_payload.get("brochure_pricelist_url")
    
                    # --- FIX: UPDATE THE CHECK TO INCLUDE brochure_url ---
                    if not price_list_urls and not map_url and not brochure_url:
                        logging.warning(
                            f"No price list URLs, brochure URL, or map found for '{dev_name}' in source. Skipping.")
                        continue
    
                    # 3. Initialize collectors
                    price_list_units: List[ExtractedUnit] = []
                    brochure_units: List[ExtractedUnit] = []
                    map_units: List[ExtractedUnit] = []
                    all_document_images: List[bytes] = []
    
                    # 4. PROCESS PRICE LISTS (Iterative)
                    # ----------------------------------
                    for i, target_url in enumerate(price_list_urls):
                        logging.info(f"Processing Price List {i + 1}/{len(price_list_urls)}: {target_url}")
    
                        try:
                            pdf_bytes, filename = self._get_pdf_bytes_from_url(target_url)
                            if not pdf_bytes:
                                logging.error(f"Failed to get processable PDF from: {target_url}")
                                continue
    
                            # Convert PDF to images for this specific document
                            current_doc_images = []
                            with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
                                for page in doc:
                                    current_doc_images.append(page.get_pixmap(dpi=200).tobytes("png"))
    
                            if not current_doc_images:
                                logging.warning(f"No images could be rendered for source: {target_url}")
                                continue
    
                            all_document_images.extend(current_doc_images)
    
                            # A. Extract units from this specific document
                            units_from_doc = self._process_price_list_document(
                                all_pages_as_images=current_doc_images,
                                audit_dir=audit_dir,
                                document_path=target_url,
                                file_label=filename
                            )
    
                            if units_from_doc:
                                # B. Add to master list (availability survey skipped — LLMs are unreliable at color detection)
                                logging.info(f"Availability survey skipped for price list — relying on main extraction.")

                                # C. Add to master list
                                price_list_units.extend(units_from_doc)
                                logging.info(f"Accumulated {len(units_from_doc)} units from source: {target_url}")
    
                        except Exception as e:
                            logging.error(f"Error processing price list source '{target_url}': {e}", exc_info=True)
    
                    # ==========================================================
                    # 5. NEW: PROCESS BROCHURE (Visual Pipeline)
                    # ==========================================================
                    # Uses the brochure_url extracted from source_payload
    
                    if brochure_url:
                        logging.info(f"Processing Brochure URL: {brochure_url}")
                        try:
                            pdf_bytes, filename = self._get_pdf_bytes_from_url(brochure_url)
                            if pdf_bytes:
                                # Render images for the brochure pipeline
                                brochure_images = []
                                with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
                                    for page in doc:
                                        brochure_images.append(page.get_pixmap(dpi=200).tobytes("png"))
    
                                if brochure_images:
                                    all_document_images.extend(brochure_images)
    
                                    # EXECUTE BROCHURE PIPELINE
                                    units_from_brochure_doc = self._process_brochure_document(
                                        all_pages_as_images=brochure_images,
                                        audit_dir=audit_dir,
                                        document_path=brochure_url,
                                        file_label=filename
                                    )
    
                                    # Availability survey skipped — LLMs are unreliable at color detection
                                    brochure_units.extend(units_from_brochure_doc)
                            else:
                                logging.error(f"Failed to get PDF bytes from brochure URL: {brochure_url}")
                        except Exception as e:
                            logging.error(f"Error processing brochure pipeline: {e}", exc_info=True)
    
                    # 6. Process the Availability Map URL
                    # --------------------------------------------------
                    if map_url and not price_list_urls:
                        logging.info(f"Processing Availability Map URL: {map_url}")
                        try:
                            pdf_bytes, map_filename = self._get_pdf_bytes_from_url(map_url)
                            if pdf_bytes:
                                # --- A. Extract Text for Reconciliation (Safe Try/Except) ---
                                # We need the text from the map PDF to build the Source of Truth.
                                map_text_content = ""
                                try:
                                    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
                                        for page in doc:
                                            text = page.get_text()
                                            if text: map_text_content += text + "\n"
                                except Exception as text_e:
                                    logging.warning(f"Map text extraction failed (non-critical): {text_e}")
                                # ------------------------------------------------------------
    
                                map_page_images = []
                                with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
                                    for i, page in enumerate(doc):
                                        page_image_bytes = page.get_pixmap(dpi=200).tobytes("png")
                                        map_page_images.append(page_image_bytes)
    
                                        # Run the Graphical Pipeline (Holistic + Surgical)
                                        units_from_page = self._process_graphical_map_page(page_image_bytes, audit_dir,
                                                                                           i + 1)
                                        map_units.extend(units_from_page)
    
                                all_document_images.extend(map_page_images)
    
                                # --- B. RECONCILE GRAPHICAL UNITS WITH MASTER INVENTORY ---
                                # This ensures we don't pass 300+ raw detections. We map them
                                # to the valid units found in the text (SOT).
                                if map_units:
                                    logging.info(
                                        f"Reconciling {len(map_units)} graphical map units against Master Inventory...")
                                    try:
                                        # Uses the new method you just added
                                        map_units = self._reconcile_master_inventory(map_units, map_page_images,
                                                                                     audit_dir)
                                        logging.info(f"Graphical units reconciled. Final count: {len(map_units)}")
                                    except Exception as e:
                                        logging.error(f"Graphical reconciliation failed: {e}. Keeping raw units.")
                                # ----------------------------------------------------------
    
                            else:
                                logging.error(
                                    f"Failed to get a processable PDF from the Availability Map URL for '{dev_name}'.")
                        except Exception as e:
                            logging.error(f"Error processing map URL '{map_url}': {e}", exc_info=True)
    
                    # 7. COMBINE AND FUSE
                    # ------------------------------------------------------------------
                    all_extracted_units = price_list_units + brochure_units + map_units
                    # A transient OCR/LLM failure, or a partial extraction,
                    # must not erase a usable serving-layer inventory.  If a
                    # run covers fewer unique units than the existing target,
                    # preserve the complete existing inventory and apply the
                    # configured normalization/HITL rules.  A later run with
                    # complete source coverage can replace it.
                    existing_units = existing_payload.get("unit_prices", [])
                    fallback_units = []
                    if isinstance(existing_units, list):
                        for existing_unit in existing_units:
                            if not isinstance(existing_unit, dict):
                                continue
                            try:
                                fallback_units.append(
                                    ExtractedUnit.model_validate(existing_unit)
                                )
                            except ValidationError as validation_error:
                                logging.warning(
                                    "Could not validate preserved unit for '%s': %s",
                                    dev_name,
                                    validation_error,
                                )

                    existing_keys = {
                        self._create_composite_unit_key(unit.model_dump())
                        for unit in fallback_units
                    }
                    extracted_keys = {
                        self._create_composite_unit_key(unit.model_dump())
                        for unit in all_extracted_units
                    }

                    if fallback_units and (
                        not extracted_keys or len(extracted_keys) < len(existing_keys)
                    ):
                        logging.warning(
                            "Extraction for '%s' covered %d/%d existing units; "
                            "preserving the complete existing inventory and "
                            "applying configured normalization/HITL rules.",
                            dev_name,
                            len(extracted_keys),
                            len(existing_keys),
                        )
                        price_list_units = fallback_units
                        brochure_units = []
                        map_units = []
                        all_extracted_units = fallback_units

                    if not all_extracted_units:
                        logging.error(
                            f"No units were extracted from any source for '{dev_name}', "
                            "and no valid existing units are available. Aborting update."
                        )
                        continue
    
                    logging.info(
                        f"Starting fusion with {len(price_list_units)} price list units, {len(brochure_units)} brochure units, and {len(map_units)} map units.")
    
                    # Merge Price List + Brochure Units as the "Text Base" (Source of Truth)
                    text_based_units = price_list_units + brochure_units
    
                    final_units = self._fuse_and_prioritize_units(
                        price_list_units=text_based_units,  # <--- Updated to include brochure data
                        map_units=map_units
                    )
    
                    # 8. NORMALIZE AND APPLY RULES
                    # ------------------------------------------------------------------
                    # We use existing_payload (Target) for config like available types
                    normalized_units = self._apply_property_type_normalization(
                        units=final_units,
                        available_types_from_db=existing_payload.get("available_property_types", [])
                    )
                    units_to_finalize = normalized_units
    
                    if human_rules:
                        units_to_finalize = self._apply_human_enrichment_rules(
                            units=units_to_finalize,
                            rules=human_rules
                        )
    
                    # 9. FINALIZE AND UPDATE PAYLOAD
                    # ------------------------------------------------------------------
                    # We merge the fresh data into existing_payload (Target) to preserve 
                    # other fields (like images, descriptions) managed by other pipelines.
                    final_payload = self._enrich_and_merge_payload(
                        existing_payload=existing_payload,
                        source_of_truth_units=[u.model_dump() for u in units_to_finalize],
                        audit_dir=audit_dir,
                        human_rules=human_rules
                    )
    
                    # We update the TARGET collection using the TARGET point_id
                    self._update_qdrant_payload(final_payload, point_id, dev_name)
    
                except Exception as e:
                    logging.critical(f"A fatal error occurred while processing '{dev_name}': {e}", exc_info=True)
                finally:
                    gc.collect()
    
            if is_single_run:
                logging.info("--- Single run complete. Exiting. ---");
                break
            logging.info(f"--- Cycle Finished. Sleeping for {self.DAEMON_SLEEP_INTERVAL_SECONDS}s. ---")
            time.sleep(self.DAEMON_SLEEP_INTERVAL_SECONDS)
# ==============================================================================
# === 4. COMMAND-LINE EXECUTION
# ==============================================================================
if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Autonomous Real Estate Data Orchestrator.")
    parser.add_argument('--run-once', action='store_true', help="Run the update cycle once and exit.")
    parser.add_argument('--development', type=str, help="Run once for a specific development.")
    parser.add_argument('--version', type=str, default="91.0 - HITL Rule Engine", help=argparse.SUPPRESS)
    args = parser.parse_args()
    creds_file = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", 'service-account.json')
    missing_vars = [v for v in ["QDRANT_URL", "QDRANT_API_KEY", "OPENROUTER_API_KEY", "CLOUD_CONVERT_API_KEY"] if
                    not os.getenv(v)]
    if not os.path.exists(creds_file):
        missing_vars.append(f"GOOGLE_APPLICATION_CREDENTIALS file '{creds_file}' not found.")
    if missing_vars:
        logging.critical(f"Missing critical configuration: {', '.join(missing_vars)}");
        sys.exit(1)
    orchestrator = Orchestrator(args)
    orchestrator.run()
