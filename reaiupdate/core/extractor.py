# -*- coding: utf-8 -*-
# Filename: extractor.py
# Description: The core data extraction and processing logic for the agent.
# Contains all functions that parse text, reconcile data, and create structured payloads.

import logging
import json
from pathlib import Path
import re
# Import from our new services module
from . import services
import numpy as np
from sklearn.metrics.pairwise import cosine_similarity

# --- Helper Function to Create GDrive URL ---



def extract_comprehensive_data(gemini_model, aggregated_text: str, dev_name: str, listing_type: str = "Presale") -> dict:
    """
    Consolidated extraction function using Gemini Flash.
    Extracts structured facts, amenities, location features, and logistics in a single pass.
    Adapts logic based on listing_type (Presale vs Resale).
    """
    logging.info(f"Performing comprehensive 'Hard Data' extraction for '{dev_name}' ({listing_type}) using Flash.")

    # Dynamic System Instructions based on Listing Type
    if listing_type == "Resale":
        context_instruction = (
            f"You are analyzing a **SINGLE RESALE PROPERTY** named '{dev_name}'. "
            "Do NOT treat this as a multi-unit development. The data must reflect a single existing unit."
        )
        total_units_rule = "**Total Units Rule:** For a Resale, the 'total_units' is ALWAYS 1."
        typology_rule = "- 'typology_details': Describe the specific layout/model of this single unit (e.g., '3 Bedroom Penthouse with Lock-off')."
        architect_rule = "- 'architect_details': Often unknown for resale. If not found, use 'Not Specified'."
    else:
        context_instruction = (
            f"You are analyzing a **REAL ESTATE DEVELOPMENT** named '{dev_name}'. "
            "Extract data representing the entire project (multiple units, typologies)."
        )
        total_units_rule = "- 'total_units': Integer count of units in the whole development."
        typology_rule = "- 'typology_details': Descriptive string about the various unit types available in the project."
        architect_rule = "- 'architect_details': Info about the architect/firm."

    prompt = f"""
{context_instruction}

**Instructions:**
Return a SINGLE JSON object containing four specific sections: "structured_facts", "amenities", "location", and "hoa_and_delivery".

**1. Section: structured_facts**
{architect_rule}
{typology_rule}
- "investment_highlights": A list of key selling points (ROI, location, uniqueness).
{total_units_rule}
- "total_units_source": Quote the text used to find the count (or 'Resale Default' if Resale).

**2. Section: amenities**
- "amenities_list": A comprehensive list of specific amenities (e.g., 'Rooftop Pool', 'Gym', '24/7 Security').

**3. Section: location**
- "location_features": List of benefits (e.g., ["5-min walk to beach", "30 mins to Airport"]).
  * **Do NOT** generate a list of location clues or keywords.

**4. Section: hoa_and_delivery**
- "hoa_fee": Monthly maintenance fee/HOA.
- "delivery_date": Delivery/Completion date.
    * **Rule:** If specific values are not found, use "N/A". 
    * **Resale Note:** If the property is ready to move in, look for 'Immediate' or 'Built'.

**Text Source:**
---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---

**JSON Output:**
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)
    
    try:
        data = json.loads(response_str) if response_str else {}
        return data
    except json.JSONDecodeError:
        logging.error(f"Failed to decode comprehensive data JSON for '{dev_name}'.")
        return {}


def parse_summary_and_details(gemini_model, aggregated_text: str, dev_name: str, verified_facts: dict = None, listing_type: str = "Presale") -> dict:
    logging.info(f"Parsing summary and details for {dev_name} (Type: {listing_type}).")
    
    # 1. Build a constraint string if verified facts are provided
    fact_constraints = ""
    if verified_facts and verified_facts.get('total_units'):
        count = verified_facts['total_units']
        fact_constraints = (
            f"\n**CRITICAL DATA CONSTRAINTS:**\n"
            f"- The project/property has exactly {count} unit(s).\n"
        )

    # Dynamic Prompting based on Listing Type
    if listing_type == "Resale":
        focus_instruction = (
            "**FOCUS: SINGLE RESALE UNIT.**\n"
            "- 'summary': Focus on the specific condition, readiness, and unique features of THIS unit. Mention it is a resale/existing property.\n"
            "- 'details': Describe the layout, finishes, views, and specific condition of the property. Do not write about 'future investment potential' in the same way as a pre-construction."
        )
    else:
        focus_instruction = (
            "**FOCUS: NEW DEVELOPMENT (PRESALE/PROJECT).**\n"
            "- 'summary': Highlight the project vision, investment potential, and lifestyle.\n"
            "- 'details': Describe the master plan, common areas, and target audience."
        )

    prompt = f"""
From the text provided for "{dev_name}", generate a summary and a detailed description.
Return a single JSON object with the keys "summary" and "details".

{fact_constraints}
{focus_instruction}

If no information is found, return null for the corresponding key.

Text: ---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.2)
    try:
        return json.loads(response_str) if response_str else {}
    except json.JSONDecodeError:
        return {}


def reconcile_payload_with_llm(gemini_model, payload: dict, static_data_clues: dict, listing_type: str = "Presale") -> dict:
    logging.info(f"Reconciling payload data with master auditor LLM (Type: {listing_type})...")

    # Create dynamic instructions for the LLM
    gmaps_verified_address = payload.get('gmaps_formatted_address')
    
    if gmaps_verified_address:
        city_instruction = f"""
-   **`updated_city`**: A high-confidence location has already been verified by Google Maps as: "{gmaps_verified_address}". **YOU MUST NOT CHANGE THE CITY.** Return the original city value of "{payload.get('city')}" in your JSON response.
"""
    else:
        city_instruction = """
-   **`updated_city`**: Correct the city if the text provides different, more specific information. If no change is needed, return `null`.
"""

    # Resale specific instructions for the Auditor
    if listing_type == "Resale":
        delivery_instruction = "- `updated_delivery_date`: Since this is a RESALE, the date should be 'Immediate' or the original construction year. Do not hallucinate a future date."
        bedroom_instruction = "- For Bedrooms: Extract the exact bedroom count of this SINGLE unit."
        type_instruction = "- For Property Types: Since this is a SINGLE unit, the list should contain ONLY the specific type of this unit (e.g., just ['Apartment'] or ['House'])."
    else:
        delivery_instruction = "- `updated_delivery_date`: Find the most accurate future delivery date."
        bedroom_instruction = "- For Bedrooms: List ALL available bedroom configurations in the development."
        type_instruction = f"- For Property Types: {services.PROPERTY_TYPE_MAPPING_INSTRUCTIONS}"

    context_text = (
        f"Summary: {payload.get('summary', '')}\n"
        f"Details: {payload.get('details', '')}\n"
        f"Typology Details: {payload.get('typology_details', '')}\n"
        f"Location Features: {json.dumps(payload.get('location_features', []))}\n"
    ).strip()

    data_to_verify = {
        "city": payload.get("city"),
        "delivery_date": static_data_clues.get("delivery"),
        "potential_property_types": payload.get('available_property_types', []),
        "potential_bedrooms": payload.get('bedrooms', [])
    }
    
    prompt = f"""
You are a master data auditor. Validate the dataset for a **{listing_type.upper()}** listing.

**Source of Truth: Extracted Document Text**
---
{context_text[:12000]}
---

**Clues to Verify:**
---
{json.dumps(data_to_verify, indent=2)}
---

**Instructions:**
1.  **Validate Core Fields:**
    {city_instruction}
    {delivery_instruction}
2.  **Synthesize Final Lists:**
    {type_instruction}
    {bedroom_instruction}
3.  **Return a single JSON object** with keys: `updated_city`, `updated_delivery_date`, `updated_property_types`, `updated_bedrooms`.

**JSON Output:**
"""

    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)

    if not response_str:
        logging.error("Master Auditor LLM reconciliation failed. Returning original payload.")
        return payload

    try:
        reconciled_data = json.loads(response_str)
        updated_payload = payload.copy()

        if updated_city := reconciled_data.get('updated_city'):
             if not gmaps_verified_address: 
                original_value = updated_payload.get('city')
                if str(original_value).strip() != str(updated_city).strip():
                    updated_payload['city'] = updated_city

        if updated_delivery := reconciled_data.get('updated_delivery_date'):
            updated_payload['delivery'] = updated_delivery
        
        if isinstance(reconciled_data.get('updated_property_types'), list):
            final_types = sorted(list(set(reconciled_data['updated_property_types'])))
            if final_types != updated_payload.get('available_property_types'):
                 updated_payload['available_property_types'] = final_types

        if isinstance(reconciled_data.get('updated_bedrooms'), list):
            final_bedrooms = sorted(list(set([int(b) for b in reconciled_data['updated_bedrooms'] if str(b).isdigit()])))
            if final_bedrooms != updated_payload.get('bedrooms'):
                updated_payload['bedrooms'] = final_bedrooms

        return updated_payload

    except (json.JSONDecodeError, TypeError) as e:
        logging.error(f"Failed to parse audited data, returning original payload. Error: {e}")
        return payload


def get_gdrive_url(file_id: str) -> str:
    """Constructs a direct viewable Google Drive URL from a file ID."""
    if not file_id:
        return None
    return f"https://drive.google.com/file/d/{file_id}/view"

def _normalize_for_matching(text: str) -> str:
    """A helper to create a consistent, searchable string."""
    if not text:
        return ""
    # Lowercase, remove extension, and keep only letters and numbers
    text = str(text).lower().rsplit('.', 1)[0]
    return re.sub(r'[^a-z0-9]', '', text)



# --- Core Agent "Plan" Function ---
def create_processing_plan_llm(gemini_model, all_files_meta: list[dict], dev_name: str) -> dict:
    logging.info(f"Creating processing plan for '{dev_name}' using a deterministic, code-first strategy.")

    if not all_files_meta:
        logging.warning("No files found to create a plan.")
        return {}

    # --- Step 1: Deterministic Categorization using Keywords ---
    # This section uses Python logic, not an LLM, to sort files into buckets.
    
    plan_candidates = {
        "brochure": [], "price_list": [], "financing_plan": [],
        "floor_plan": [], "render_amenity": [], "technical_financial": []
    }
    
    # Define keywords for each category (lower-cased)
    keywords = {
        "brochure": ['brochure', 'presentacion', 'presentation', 'folder', 'carpeta de ventas'],
        "price_list": ['precio', 'price', 'disponibilidad', 'availability', 'lista de precios'],
        "financing_plan": ['financiamiento', 'financing', 'payment', 'pago', 'corrida'],
        "floor_plan": ['plano', 'floorplan', 'typology', 'tipologia', 'layout', 'planta'],
        "render_amenity": ['.jpg', '.jpeg', '.png', '.mp4', '.mov', 'render', 'amenidades']
    }
    
    technical_catch_all_keywords = ['ficha', 'tecnica', 'specificaciones', 'legal', 'cierre', 'construccion']

    for meta in all_files_meta:
        path_lower = meta.get('path_description', '').lower()
        assigned_to_primary = False
        
        # Assign to specific, non-technical categories first
        for category in ["brochure", "price_list", "financing_plan", "floor_plan", "render_amenity"]:
            if any(kw in path_lower for kw in keywords[category]):
                plan_candidates[category].append(meta)
                assigned_to_primary = True
        
        # Use a separate loop for the technical catch-all to avoid double-counting
        if not assigned_to_primary:
            if any(kw in path_lower for kw in technical_catch_all_keywords):
                plan_candidates["technical_financial"].append(meta)

    logging.info("Code-first categorization complete:")
    for category, files in plan_candidates.items():
        logging.info(f"  - Found {len(files)} candidates for '{category}'")

    # --- Step 2: Use LLM for Disambiguation (The *only* LLM call) ---
    # Ask the LLM to pick the SINGLE BEST file from the candidates.
    
    final_plan = {
        "best_brochure": None,
        "best_price_list": None,
        "best_financing_plan": None,
        "floor_plan_docs": plan_candidates["floor_plan"],
        "render_amenity_docs": plan_candidates["render_amenity"],
        "technical_and_financial_docs": plan_candidates["technical_financial"]
    }

    disambiguation_prompt = f"""
You are a real estate data expert. Your task is to select the single best file for three key categories from the provided lists. Return a single JSON object with your selections.

**Instructions:**
- For each category, review the candidate file paths.
- Identify the SINGLE file that is the most likely to be the primary, most current, and most relevant document.
- If a category has no clear best option or the list is empty, the value MUST be `null`.

**Candidate Files:**

**Brochure Candidates:**
{json.dumps([m['path_description'] for m in plan_candidates['brochure']], indent=2)}

**Price List Candidates:**
{json.dumps([m['path_description'] for m in plan_candidates['price_list']], indent=2)}

**Financing Plan Candidates:**
{json.dumps([m['path_description'] for m in plan_candidates['financing_plan']], indent=2)}

**JSON Output:**
Return only a JSON object with the keys "best_brochure_path", "best_price_list_path", and "best_financing_plan_path".
"""

    response_str = services.call_llm_with_retry(gemini_model, disambiguation_prompt, is_json_output=True, temperature=0.0)

    # --- Step 3: Assemble the Final Plan ---
    path_map = {m['path_description']: m for m in all_files_meta}
    
    if response_str:
        try:
            selections = json.loads(response_str)
            if path := selections.get('best_brochure_path'): final_plan['best_brochure'] = path_map.get(path)
            if path := selections.get('best_price_list_path'): final_plan['best_price_list'] = path_map.get(path)
            if path := selections.get('best_financing_plan_path'): final_plan['best_financing_plan'] = path_map.get(path)
        except (json.JSONDecodeError, TypeError) as e:
            logging.error(f"LLM failed to provide valid selections, falling back to simple rules. Error: {e}")
    
    # Fallback logic: If LLM fails or doesn't find a file, pick the first candidate.
    if not final_plan['best_brochure'] and plan_candidates['brochure']: final_plan['best_brochure'] = plan_candidates['brochure'][0]
    if not final_plan['best_price_list'] and plan_candidates['price_list']: final_plan['best_price_list'] = plan_candidates['price_list'][0]
    if not final_plan['best_financing_plan'] and plan_candidates['financing_plan']: final_plan['best_financing_plan'] = plan_candidates['financing_plan'][0]

    if not any(v for k, v in final_plan.items()):
        logging.error(f"The deterministic planning strategy yielded no usable files for '{dev_name}'. The file list might be empty or missing recognizable keywords.")
        return {}

    logging.info("Successfully created processing plan.")
    logging.info(f"  - Best Brochure: {final_plan['best_brochure']['name'] if final_plan['best_brochure'] else 'None'}")
    logging.info(f"  - Best Price List: {final_plan['best_price_list']['name'] if final_plan['best_price_list'] else 'None'}")
    logging.info(f"  - Best Financing Plan: {final_plan['best_financing_plan']['name'] if final_plan['best_financing_plan'] else 'None'}")
    logging.info(f"  - Floor Plans: {len(final_plan['floor_plan_docs'])} files")
    logging.info(f"  - Amenity Renders: {len(final_plan['render_amenity_docs'])} files")

    return final_plan


def extract_structured_details(gemini_model, aggregated_text: str) -> dict:
    logging.info("Extracting architect, typology, investment details, and total units.")
    prompt = f"""
From the text provided, extract details about the architect, unit typologies, total unit count, and investment highlights.
Return a single JSON object with keys "architect_details", "typology_details", "total_units", "total_units_source", and "investment_highlights".

- "architect_details": Information about the architect or architectural firm.
- "typology_details": A descriptive string about the types of units available.
- "total_units": The integer count of units.
- "total_units_source": A short quote of the EXACT text used to determine the count (e.g., "22 Lujosos departamentos").
    - **HIERARCHY OF TRUTH:**
        1. **Marketing Header/Intro:** (Highest Priority) Look for "Total Units", "X Residences", "X Departamentos" in the first few pages.
        2. **Typology Summaries:** Look for "Total: X" in typology charts.
        3. **DO NOT USE:** Counts derived from price lists or availability tables (these are often incomplete).
    - **CONFLICT RESOLUTION:** If the Marketing Header says 22, but you count 18 rows in a table, the answer is 22.

- "investment_highlights": A list of objects...

Text: ---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.1)
    try:
        data = json.loads(response_str) if response_str else {}
        # Sanity Check: If the source implies a list count, invalidating it is hard in code, 
        # but the act of finding the source usually fixes the number generation itself.
        return data
    except json.JSONDecodeError:
        return {}



def _create_semantic_descriptions_for_images_llm(gemini_model, image_docs: list[dict], dev_name: str) -> dict[str, str]:
    """
    Uses an LLM to convert noisy image file paths into clean, descriptive sentences
    for use in semantic search.
    """
    logging.info(f"Using LLM to generate clean semantic descriptions for {len(image_docs)} images...")

    file_paths = [doc.get('path_description', '') for doc in image_docs]

    prompt = f"""
You are an expert real estate data analyst. Your task is to analyze a list of image file paths for the development "{dev_name}" and create a short, clean, descriptive sentence for each. This sentence will be used by a semantic search engine to match the image to a unit model.

**CRITICAL Instructions:**
1.  Your primary goal is to identify the specific **Unit Model** or **Typology** mentioned in the file path (e.g., "PH-A", "Model B", "2 Bedroom Garden", "Tipo C"). This is the most important piece of information.
2.  Also, identify the **subject** of the image (e.g., "Living Room", "Kitchen", "Facade", "Rooftop Pool", "Lobby").
3.  Combine these into a concise sentence like: "A render of the [subject] for the '[Unit Model]' model."
4.  If the image is a general amenity with no model mentioned, simply describe the amenity (e.g., "A render of the 'Rooftop Pool' amenity.").
5.  Return a single JSON object that maps each original file path to its new, clean description.

**Example Input List:**
[
    "The Stella/3. Fotos y Videos/Renders/TS - PH-B Sala.png",
    "The Stella/3. Fotos y Videos/Renders/TS - Rooftop pool 2.png",
    "The Stella/3. Fotos y Videos/Renders/Fachada (1).jpg"
]

**Perfect JSON Output:**
{{
    "The Stella/3. Fotos y Videos/Renders/TS - PH-B Sala.png": "A render of the living room ('Sala') for the 'PH-B' model.",
    "The Stella/3. Fotos y Videos/Renders/TS - Rooftop pool 2.png": "A render of the 'Rooftop Pool' amenity.",
    "The Stella/3. Fotos y Videos/Renders/Fachada (1).jpg": "A render of the building's facade."
}}

**File Paths for "{dev_name}":**
{json.dumps(file_paths, indent=2)}

**JSON Output:**
"""

    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)

    if response_str:
        try:
            return json.loads(response_str)
        except json.JSONDecodeError:
            logging.error(f"Failed to decode semantic descriptions JSON for '{dev_name}'.")

    return {path: f"File: {path}" for path in file_paths}



def get_empty_general_content_payload():
    return {
        "summary": None,
        "details": None,
        "amenities_list": [],
        "location_features": [],
        "location_clues": [],
        "developer_details": None,
        "architect_details": None,
        "typology_details": None,
        "investment_highlights": [],
        "bedrooms": [],
        "available_property_types": [],
        "total_units": None,
        "hoa_fee": None,
        "brochure_url": None,
        "price_list_url": None,
        "financing_plan_url": None,
        "developer_profile_url": None,
        "technical_specs_url": None,
        "finishes_list_url": None,
        "master_plan_url": None,
        "video_tour_url": None,
        "drive_url": None,
    }

def populate_lead_magnet_urls(payload: dict, processing_plan: dict) -> dict:
    """
    Populates the payload with direct Google Drive URLs for all key lead magnet documents
    identified in the processing plan.
    """
    logging.info("Populating all lead magnet document URLs into the payload...")

    # Define the mapping from plan keys to payload keys
    url_mapping = {
        "best_brochure": "brochure_url",
        "best_price_list": "price_list_url",
        "best_financing_plan": "financing_plan_url",
        "best_developer_profile": "developer_profile_url",
        "best_technical_specs": "technical_specs_url",
        "best_finishes_list": "finishes_list_url",
        "best_master_plan": "master_plan_url",
        "best_video_tour": "video_tour_url",
        "best_availability_map": "availability_map_url",
    }

    for plan_key, payload_key in url_mapping.items():
        document = processing_plan.get(plan_key)
        if document and 'id' in document:
            payload[payload_key] = get_gdrive_url(document['id'])
            logging.info(f"  - Added URL for '{plan_key}': {document['name']}")
        else:
            logging.info(f"  - No document found for '{plan_key}'. URL will be null.")

    return payload


def populate_document_urls(payload: dict, processing_plan: dict) -> dict:
    logging.info("Populating direct document URLs into the payload...")
    
    brochure_doc = processing_plan.get("best_brochure")
    if brochure_doc and 'id' in brochure_doc:
        payload['brochure_url'] = get_gdrive_url(brochure_doc['id'])
        logging.info(f"  - Added Brochure URL for: {brochure_doc['name']}")

    price_list_doc = processing_plan.get("best_price_list")
    if price_list_doc and 'id' in price_list_doc:
        payload['price_list_url'] = get_gdrive_url(price_list_doc['id'])
        logging.info(f"  - Added Price List URL for: {price_list_doc['name']}")

    financing_plan_doc = processing_plan.get("best_financing_plan")
    if financing_plan_doc and 'id' in financing_plan_doc:
        payload['financing_plan_url'] = get_gdrive_url(financing_plan_doc['id'])
        logging.info(f"  - Added Financing Plan URL for: {financing_plan_doc['name']}")
        
    return payload
    


def parse_summary_and_details(gemini_model, aggregated_text: str, dev_name: str, verified_facts: dict = None, listing_type: str = "Presale") -> dict:
    logging.info(f"Parsing summary and details for {dev_name} (Type: {listing_type}).")
    
    # 1. Build a constraint string if verified facts are provided
    fact_constraints = ""
    if verified_facts and verified_facts.get('total_units'):
        count = verified_facts['total_units']
        fact_constraints = (
            f"\n**CRITICAL DATA CONSTRAINTS:**\n"
            f"- The project/property has exactly {count} unit(s).\n"
        )

    # Dynamic Prompting based on Listing Type
    if listing_type == "Resale":
        focus_instruction = (
            "**FOCUS: SINGLE RESALE UNIT.**\n"
            "- 'summary': Focus on the specific condition, readiness, and unique features of THIS unit. Mention it is a resale/existing property.\n"
            "- 'details': Describe the layout, finishes, views, and specific condition of the property. Do not write about 'future investment potential' in the same way as a pre-construction."
        )
    else:
        focus_instruction = (
            "**FOCUS: NEW DEVELOPMENT (PRESALE/PROJECT).**\n"
            "- 'summary': Highlight the project vision, investment potential, and lifestyle.\n"
            "- 'details': Describe the master plan, common areas, and target audience."
        )

    prompt = f"""
From the text provided for "{dev_name}", generate a summary and a detailed description.
Return a single JSON object with the keys "summary" and "details".

{fact_constraints}
{focus_instruction}

If no information is found, return null for the corresponding key.

Text: ---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.2)
    try:
        return json.loads(response_str) if response_str else {}
    except json.JSONDecodeError:
        return {}




def extract_developer_details_llm(gemini_model, aggregated_text: str, dev_name: str) -> dict:
    """
    Performs a targeted extraction for detailed developer information from the aggregated text.
    """
    logging.info(f"Performing targeted scan for developer CV and bio details for '{dev_name}'.")
    if not aggregated_text.strip():
        return {"developer_details": None}

    prompt = f"""
You are a data analyst specializing in real estate developers. Your task is to extract detailed information about the developer of the project "{dev_name}" from the provided text, which may include their company profile or CV.

**Instructions:**
1.  Read the text to find information about the developer, their history, philosophy, and past work.
2.  Structure your findings into a single JSON object with a single top-level key: "developer_details".
3.  The value of "developer_details" should be an object with the following keys:
    - "name": (string) The developer's name.
    - "reputation_summary": (string) A 2-3 sentence summary of their reputation, experience, or company philosophy, based ONLY on the text provided.
    - "past_projects": (list of strings) A clean list of specific past project names mentioned in their CV or bio.

**RULES:**
- If you cannot find any information, return `{{"developer_details": null}}`.
- If you find a name but no other details, populate the name and leave the other sub-fields as null or empty lists.

**Document Text:**
---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---

**JSON Output:**
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)
    if response_str:
        try:
            return json.loads(response_str)
        except json.JSONDecodeError:
            logging.error(f"Failed to decode developer details JSON for '{dev_name}'.")

    return {"developer_details": None}


def extract_hoa_and_delivery_date_llm(gemini_model, aggregated_text: str, dev_name: str) -> dict:
    """
    Scans aggregated text to find specific details about HOA fees and the project delivery date.
    """
    logging.info(f"Scanning for HOA fees and delivery date for '{dev_name}'.")
    if not aggregated_text.strip():
        return {}

    prompt = f"""
You are a bilingual (Spanish/English) real estate data specialist reviewing documents for the development "{dev_name}". Your task is to find two specific pieces of information: the Homeowners Association (HOA) fee and the delivery date.

**Instructions:**
1.  **HOA Fee:** Search the text for mentions of "HOA", "cuota de mantenimiento", "maintenance fee", or similar terms. Extract the corresponding monthly amount.
2.  **Delivery Date:** Search for "delivery date", "fecha de entrega", "completion date", or "posesión". 

**CRITICAL EXCLUSIONS (DO NOT HALLUCINATE):**
- **IGNORE Document Dates:** Do NOT return the date the document was created, printed, or updated (e.g., "Feb 2026", "Updated Jan 2025").
- **IGNORE Validity Dates:** Do NOT return dates like "Prices valid until..." or "Vigencia...".
- **CONTEXT CHECK:** Only extract a date if it is explicitly labeled as "Delivery", "Entrega", "Completion", or "Handover".
- If the text says "Immediate Delivery" or "Entrega Inmediata", return "Immediate".

3.  **Output Format:** Return a single JSON object with the keys "hoa_fee" and "delivery_date".
4.  **CRITICAL RULE:** If you cannot find a specific value for either field after thoroughly reviewing the text, you MUST return the string "N/A" for that field. Do not leave it as null or omit the key.

**Example of text from a FAQ:**
"FECHA DE ENTREGA: DICIEMBRE 2026"

**Perfect JSON output for the example above:**
{{
  "hoa_fee": "N/A",
  "delivery_date": "DICIEMBRE 2026"
}}

**Document Text:**
---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---

**JSON Output:**
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)
    if response_str:
        try:
            return json.loads(response_str)
        except json.JSONDecodeError:
            logging.error(f"Failed to decode HOA/delivery date JSON for '{dev_name}'.")
    return {}



def extract_amenities_llm(gemini_model, aggregated_text: str) -> dict:
    logging.info("Extracting amenities.")
    prompt = f"""
From the text provided, extract all specific amenities offered by the development.
Return a single JSON object with the key "amenities_list".

- "amenities_list": Create a comprehensive list of specific amenities (e.g., 'Rooftop Pool', 'Gym', '24/7 Security', 'Club House', 'SPA'). Be as detailed as possible.

If the list is empty, return an object with an empty list: {{"amenities_list": []}}.

Text: ---
{aggregated_text[:services.SAFE_PARSER_MAX_TOKENS]}
---

JSON Output:
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.1)
    try:
        data = json.loads(response_str) if response_str else {}
        if "amenities_list" in data and isinstance(data["amenities_list"], list):
            return data
        return {"amenities_list": []}
    except json.JSONDecodeError:
        logging.warning(f"Could not decode amenities JSON. Response: {response_str}")
        return {"amenities_list": []}


def extract_location_details_llm(gemini_model, aggregated_text: str, dev_name: str) -> dict:
    logging.info(f"Extracting detailed location features and clues for '{dev_name}'.")
    if not aggregated_text.strip():
        return {"location_features": [], "location_clues": []}

    prompt = f"""
You are a meticulous geographic data analyst for Mexico's Riviera Maya. For the development "{dev_name}", your task is to extract two types of location information from the provided document text. The goal for `location_clues` is to create a list that helps a search engine pinpoint the development's location relative to the **rest of the world**, not to list what is inside its own gates.

**RULE 1: What to INCLUDE in `location_clues` (External Geographic Markers):**
-   **Cities, Towns, Municipalities:** e.g., "Puerto Morelos", "Tulum", "Playa del Carmen".
-   **Named Master Plans or Large Communities:** e.g., "Aldea Zamá", "Playacar", "Mukta Residencial".
-   **Specific Roads, Highways, or Routes:** e.g., "Ruta de los Cenotes", "Carretera Federal 307", "Avenida Kukulcan".
-   **Major Nearby Public Landmarks:** e.g., "Xcaret Park", "Tulum Ruins", "Cancun International Airport".
-   **General but relevant geographic regions:** e.g., "Riviera Maya", "Quintana Roo".

**RULE 2: What to EXCLUDE from `location_clues` (Internal or Vague Information):**
-   **DO NOT** include internal amenities or buildings. **IGNORE:** "Club House", "Gym", "Lobby", "Pool", "Restaurant", "Access Portico", "Security Booth", "General Office".
-   **DO NOT** include named places that are *part of the development itself*. **IGNORE:** "Mukta Lake", "The Zen Garden", "Placita Mukta".
-   **DO NOT** include vague marketing phrases. **IGNORE:** "heart of the jungle", "gem of the Caribbean", "a paradise", "majestic natural landscapes".

**Your Task:**
1.  **Extract `location_features`**: A concise, human-readable list of location benefits (e.g., ["5-min walk to beach", "30 minutes from Airport"]). This can include some marketing language.
2.  **Extract `location_clues`**: A clean, potent list of searchable geographic terms, strictly following the inclusion and exclusion rules above.
3.  **CRITICAL SPELLING RULE:** If you identify the city of Cancun as a clue, you MUST write it as `Cancún` with the accent on the 'u'.

**Output Format:**
Return a single JSON object with two keys: "location_features" and "location_clues".

**Document Text:**
---
{aggregated_text[:12000]}
---

**JSON Output:**
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)
    if response_str:
        try:
            data = json.loads(response_str)
            data.setdefault("location_features", [])
            data.setdefault("location_clues", [])
            return data
        except json.JSONDecodeError:
            logging.error(f"Failed to decode location details JSON for '{dev_name}'.")
    return {"location_features": [], "location_clues": []}



def extract_financing_plans_llm(gemini_model, aggregated_text: str, dev_name: str) -> dict | None:
    logging.info(f"Scanning for financing plan information for '{dev_name}'.")
    if not aggregated_text.strip():
        return None

    prompt = f"""
You are a financial analyst reviewing documents for a real estate development named "{dev_name}". Your sole task is to identify and extract any and all financing or payment plans mentioned in the text.

**Instructions:**
1.  Carefully read the text and locate sections describing payment structures, discounts, or financing options.
2.  For each distinct plan, extract the required information.
3.  If a specific percentage is not mentioned, use `null`.
4.  It is critical to capture any associated discounts in the `description` field.
5.  Format your entire output as a single JSON object that strictly adheres to the schema below. If no plans are found, return an object with an empty list: {{"financing_plans": []}}`.

**Required JSON Schema:**
{services.JSON_SCHEMA_FOR_FINANCING_PLANS}

**Document Text:**
---
{aggregated_text[:12000]}
---

**JSON Output:**
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)
    if response_str:
        try:
            return json.loads(response_str)
        except json.JSONDecodeError:
            logging.error(f"Failed to decode financing plans JSON for '{dev_name}'.")
    return None


def verify_and_enrich_location_with_gmaps(gmaps_client, payload: dict, dev_name: str) -> dict:
    """
    Enriches a payload with Google Maps data using a multi-stage, high-confidence validation process.
    """
    if not gmaps_client:
        logging.warning("Google Maps client not available. Skipping location enrichment.")
        return payload

    initial_city_clue = payload.get('city')
    if not initial_city_clue:
        logging.warning(f"Cannot perform location enrichment for '{dev_name}': initial city is missing from the payload.")
        return payload

    logging.info(f"Attempting to enrich location for '{dev_name}' using Google Maps...")
    query = f"{dev_name}, {initial_city_clue}, Quintana Roo, Mexico"
    logging.info(f"Constructed Google Maps Query: '{query}'")

    try:
        geocode_results = gmaps_client.geocode(
            query,
            language="en",
            components={'country': 'MX'}
        )
    except Exception as e:
        logging.error(f"Google Maps Geocode API call failed for query '{query}': {e}", exc_info=True)
        return payload

    if not geocode_results:
        logging.warning(f"GMaps returned no result for '{query}'. Proceeding without enrichment.")
        return payload

    # <<< NEW, SMARTER VALIDATION LOGIC START >>>
    high_confidence_result = None
    simplified_dev_name = dev_name.lower().split(' ')[0]

    for result in geocode_results:
        gmaps_formatted_address = result.get('formatted_address', '')
        result_types = result.get('types', [])

        # --- Gold Standard: The name is in the official address. This is the best possible match.
        if simplified_dev_name in gmaps_formatted_address.lower():
            logging.info(f"Found high-confidence match for '{dev_name}' based on name in address: '{gmaps_formatted_address}'")
            high_confidence_result = result
            break # Exit the loop, we found the best case.

        # --- Silver Standard: The result is a specific 'place' (not just a street or city).
        # This will correctly identify places like 'Galia' that are on the map but whose name isn't in the postal address.
        confident_types = ['premise', 'establishment', 'point_of_interest', 'subpremise']
        if any(t in result_types for t in confident_types):
            logging.info(f"Found high-confidence match for '{dev_name}' based on result types: {result_types}. Address: '{gmaps_formatted_address}'")
            high_confidence_result = result
            break # Exit the loop, this is a good enough match.

    if not high_confidence_result:
        logging.warning(
            f"GMaps enrichment FAILED for '{dev_name}'. No high-confidence result found. Best guess was '{geocode_results[0].get('formatted_address')}' but it did not meet validation criteria."
        )
        return payload
    # <<< NEW, SMARTER VALIDATION LOGIC END >>>

    # --- Enrichment Successful ---
    final_address = high_confidence_result.get('formatted_address')
    logging.info(f"GMaps enrichment SUCCEEDED. Found high-confidence address: '{final_address}'.")

    updated_payload = payload.copy()
    geometry = high_confidence_result.get('geometry', {}).get('location', {})
    
    updated_payload['gmaps_lat'] = geometry.get('lat')
    updated_payload['gmaps_lng'] = geometry.get('lng')
    updated_payload['gmaps_formatted_address'] = final_address # Use the address from the confident result
    
    if geometry.get('lat') and geometry.get('lng'):
        updated_payload['location_url'] = f"https://www.google.com/maps?q={geometry['lat']},{geometry['lng']}"

    # Extract the authoritative city name from the GMaps components
    authoritative_city_from_gmaps = None
    for component in high_confidence_result.get('address_components', []):
        if 'locality' in component.get('types', []):
            authoritative_city_from_gmaps = component.get('long_name')
            break
            
    if authoritative_city_from_gmaps and authoritative_city_from_gmaps != initial_city_clue:
        logging.info(f"GMaps confirmed authoritative city: '{authoritative_city_from_gmaps}'. Updating payload from '{initial_city_clue}'.")
        updated_payload['city'] = authoritative_city_from_gmaps

    logging.info(f"Payload enriched with coordinates. The city is now set to '{updated_payload['city']}'.")
    return updated_payload




def reconcile_payload_with_llm(gemini_model, payload: dict, static_data_clues: dict, listing_type: str = "Presale") -> dict:
    logging.info(f"Reconciling payload data with master auditor LLM (Type: {listing_type})...")

    # Create dynamic instructions for the LLM
    gmaps_verified_address = payload.get('gmaps_formatted_address')
    
    if gmaps_verified_address:
        city_instruction = f"""
-   **`updated_city`**: A high-confidence location has already been verified by Google Maps as: "{gmaps_verified_address}". **YOU MUST NOT CHANGE THE CITY.** Return the original city value of "{payload.get('city')}" in your JSON response.
"""
    else:
        city_instruction = """
-   **`updated_city`**: Correct the city if the text provides different, more specific information. If no change is needed, return `null`.
"""

    # Resale specific instructions for the Auditor
    if listing_type == "Resale":
        delivery_instruction = "- `updated_delivery_date`: Since this is a RESALE, the date should be 'Immediate' or the original construction year. Do not hallucinate a future date."
        bedroom_instruction = "- For Bedrooms: Extract the exact bedroom count of this SINGLE unit."
        type_instruction = "- For Property Types: Since this is a SINGLE unit, the list should contain ONLY the specific type of this unit (e.g., just ['Apartment'] or ['House'])."
    else:
        delivery_instruction = "- `updated_delivery_date`: Find the most accurate future delivery date."
        bedroom_instruction = "- For Bedrooms: List ALL available bedroom configurations in the development."
        type_instruction = f"- For Property Types: {services.PROPERTY_TYPE_MAPPING_INSTRUCTIONS}"

    context_text = (
        f"Summary: {payload.get('summary', '')}\n"
        f"Details: {payload.get('details', '')}\n"
        f"Typology Details: {payload.get('typology_details', '')}\n"
        f"Location Features: {json.dumps(payload.get('location_features', []))}\n"
    ).strip()

    data_to_verify = {
        "city": payload.get("city"),
        "delivery_date": static_data_clues.get("delivery"),
        "potential_property_types": payload.get('available_property_types', []),
        "potential_bedrooms": payload.get('bedrooms', [])
    }
    
    prompt = f"""
You are a master data auditor. Validate the dataset for a **{listing_type.upper()}** listing.

**Source of Truth: Extracted Document Text**
---
{context_text[:12000]}
---

**Clues to Verify:**
---
{json.dumps(data_to_verify, indent=2)}
---

**Instructions:**
1.  **Validate Core Fields:**
    {city_instruction}
    {delivery_instruction}
2.  **Synthesize Final Lists:**
    {type_instruction}
    {bedroom_instruction}
3.  **Return a single JSON object** with keys: `updated_city`, `updated_delivery_date`, `updated_property_types`, `updated_bedrooms`.

**JSON Output:**
"""

    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)

    if not response_str:
        logging.error("Master Auditor LLM reconciliation failed. Returning original payload.")
        return payload

    try:
        reconciled_data = json.loads(response_str)
        updated_payload = payload.copy()

        if updated_city := reconciled_data.get('updated_city'):
             if not gmaps_verified_address: 
                original_value = updated_payload.get('city')
                if str(original_value).strip() != str(updated_city).strip():
                    updated_payload['city'] = updated_city

        if updated_delivery := reconciled_data.get('updated_delivery_date'):
            updated_payload['delivery'] = updated_delivery
        
        if isinstance(reconciled_data.get('updated_property_types'), list):
            final_types = sorted(list(set(reconciled_data['updated_property_types'])))
            if final_types != updated_payload.get('available_property_types'):
                 updated_payload['available_property_types'] = final_types

        if isinstance(reconciled_data.get('updated_bedrooms'), list):
            final_bedrooms = sorted(list(set([int(b) for b in reconciled_data['updated_bedrooms'] if str(b).isdigit()])))
            if final_bedrooms != updated_payload.get('bedrooms'):
                updated_payload['bedrooms'] = final_bedrooms

        return updated_payload

    except (json.JSONDecodeError, TypeError) as e:
        logging.error(f"Failed to parse audited data, returning original payload. Error: {e}")
        return payload


def _extract_unit_identifiers_from_pricelist_text(gemini_model, ocr_text: str, dev_name: str) -> list[dict]:
    """Helper to get just the unit and model names from a price list."""
    if not ocr_text.strip():
        return []
    prompt = f"""
From the OCR text of a price list for the development '{dev_name}', extract all unit identifiers.
Return a JSON list of objects, where each object has two keys: "unit" (the specific unit ID, e.g., "A-101") and "model" (the typology name, e.g., "2 Bedroom Garden").
Focus ONLY on identifying the units. Ignore all pricing, area, and availability columns.

Example output:
[
  {{ "unit": "TH-A-101", "model": "2 BR Garden" }},
  {{ "unit": "TH-A-201", "model": "2 BR Middle" }}
]

OCR Text:
---
{ocr_text[:10000]}
---
"""
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.0)
    if response_str:
        try:
            units = json.loads(response_str)
            return units if isinstance(units, list) else []
        except json.JSONDecodeError:
            logging.error(f"Could not decode unit identifiers for {dev_name}")
    return []


def build_unit_floor_plan_map(gemini_model, gdrive_service, vision_client, processing_plan: dict, dev_name: str, temp_dir: Path, ocr_text_cache: dict) -> list[dict]:
    """
    Creates a map of unit IDs to their floor plan URLs using OCR and on-the-fly semantic search.
    """
    logging.info(f"--- Building Unit -> Floor Plan Map for '{dev_name}' using Semantic Search ---")

    # Step 1: No changes here
    price_list_doc = processing_plan.get("best_price_list")
    if not price_list_doc:
        logging.warning("No price list found in plan. Cannot build unit map.")
        return []
    price_list_ocr_text = services.get_ocr_text_from_docs(
        gdrive_service, vision_client, [price_list_doc], temp_dir, ocr_text_cache
    )
    if not price_list_ocr_text.strip():
        logging.warning("OCR of price list yielded no text. Cannot build unit map.")
        return []
    unit_identifiers = _extract_unit_identifiers_from_pricelist_text(gemini_model, price_list_ocr_text, dev_name)
    if not unit_identifiers:
        logging.warning("Could not extract any unit identifiers from the price list.")
        return []
    logging.info(f"Extracted {len(unit_identifiers)} unique unit identifiers from price list.")

    # Step 2: No changes here
    floor_plan_docs = processing_plan.get("floor_plans", [])
    if not floor_plan_docs:
        logging.warning("No floor plan documents found. Cannot map units to files.")
        return [{**unit, "floor_plan_url": None} for unit in unit_identifiers]

    # --- 3. On-the-Fly Semantic Search with IMPROVED DESCRIPTIONS ---

    # A. Prepare improved text descriptions for "query" items (the models)
    unique_models = sorted(list(set(u.get('model') for u in unit_identifiers if u.get('model'))))
    model_descriptions = [
        f"Unit floor plan for model type '{model}' at the '{dev_name}' development."
        for model in unique_models
    ]

    # B. Prepare improved text descriptions for "target" items (the documents)
    floor_plan_descriptions = []
    logging.info(f"Performing OCR on {len(floor_plan_docs)} floor plan document(s) to improve matching...")
    for doc in floor_plan_docs:
        ocr_text = services.get_ocr_text_from_docs(
            gdrive_service, vision_client, [doc], temp_dir, ocr_text_cache
        )
        description = (
            f"Architectural floor plan document for the '{dev_name}' development. "
            f"File Path: '{doc.get('path_description', '')}'. "
            f"Text Content: '{ocr_text[:400]}'"
        )
        floor_plan_descriptions.append(description)

    # C. Generate embeddings (no change)
    logging.info("Generating embeddings for semantic search...")
    model_vectors = np.array([services.get_embedding_vector(desc) for desc in model_descriptions])
    floor_plan_vectors = np.array([services.get_embedding_vector(desc) for desc in floor_plan_descriptions])

    # D. Calculate cosine similarity (no change)
    similarity_matrix = cosine_similarity(model_vectors, floor_plan_vectors)

    # E. Find the best match with a TUNED THRESHOLD
    model_to_doc_map = {}
    CONFIDENCE_THRESHOLD = 0.76

    for i, model_name in enumerate(unique_models):
        best_match_index = np.argmax(similarity_matrix[i])
        best_score = similarity_matrix[i][best_match_index]

        if best_score >= CONFIDENCE_THRESHOLD:
            best_matching_doc = floor_plan_docs[best_match_index]
            model_to_doc_map[model_name] = best_matching_doc
            logging.info(f"SUCCESSFUL MATCH: Model '{model_name}' -> '{best_matching_doc['name']}' (Score: {best_score:.2f})")
        else:
            logging.warning(f"NO CONFIDENT MATCH for Model '{model_name}'. Best score was {best_score:.2f}, which is below the threshold of {CONFIDENCE_THRESHOLD}.")

    # 4. Assemble the Final Payload (no change)
    final_unit_map = []
    for unit in unit_identifiers:
        model = unit.get("model")
        matching_doc = model_to_doc_map.get(model)
        file_id = matching_doc.get("id") if matching_doc else None

        final_unit_map.append({
            "unit": unit.get("unit"),
            "model": model,
            "floor_plan_url": get_gdrive_url(file_id) if file_id else None
        })

    logging.info(f"--- Successfully mapped {len(model_to_doc_map)} models to floor plans. ---")
    return final_unit_map



def _pre_filter_renders_by_unit_coherence(unit_identifiers_list: list[dict], render_docs: list[dict]) -> list[dict]:
    """
    Analyzes the numbers found in render filenames to see if they are coherent
    with the known list of unit numbers. This acts as a safeguard against
    matching on irrelevant numbers (like image counters or dates).
    """
    logging.info("Running unit coherence pre-filter on render images...")
    if not unit_identifiers_list or not render_docs:
        return render_docs # Return all docs if there's nothing to compare

    # Extract all unique numbers from the official unit list (e.g., 'A-101' -> '101')
    known_unit_numbers = set()
    for item in unit_identifiers_list:
        unit_id = item.get("unit", "")
        numbers = re.findall(r'\d+', unit_id)
        if numbers:
            known_unit_numbers.update(numbers)

    if not known_unit_numbers:
        logging.warning("No numeric parts found in unit identifiers. Coherence check cannot run effectively. Returning all renders.")
        return render_docs

    # Extract all numbers from the render filenames
    numbers_in_filenames = set()
    for doc in render_docs:
        path = doc.get('path_description', doc.get('name', ''))
        numbers = re.findall(r'\d+', path)
        if numbers:
            numbers_in_filenames.update(numbers)

    # Calculate the coherence score
    if not numbers_in_filenames:
        logging.info("No numbers found in render filenames. Coherence check passed.")
        return render_docs

    # Find the numbers in filenames that are NOT in our known unit list
    incoherent_numbers = numbers_in_filenames - known_unit_numbers
    
    # If a large percentage of numbers found in filenames do not correspond
    # to any known unit, it's a major red flag.
    coherence_ratio = len(incoherent_numbers) / len(numbers_in_filenames)

    COHERENCE_FAILURE_THRESHOLD = 0.5 # Tune this: 50% of numbers are "alien"

    if coherence_ratio > COHERENCE_FAILURE_THRESHOLD:
        logging.warning(f"COHERENCE CHECK FAILED! {coherence_ratio:.0%} of numbers in filenames (e.g., {list(incoherent_numbers)[:5]}) do not exist in the master unit list. These are likely not unit renders. Filtering them out.")
        # In a failure case, we return an empty list to be safe.
        # This prevents matching IMG_201, IMG_202... against units 201, 202.
        return []
    else:
        logging.info(f"Coherence check passed. Only {coherence_ratio:.0%} of numbers in filenames were unrecognized. Proceeding with mapping.")
        return render_docs


def is_flexible_unit_match(unit_id: str, file_path: str, forbidden_contexts: list[str] = None) -> bool:
    """
    Context-Aware Matcher V4 (The "Tower Aware" Version):
    1. Rejects file if it is in a forbidden folder (e.g. "Torre B" when looking for "Torre A").
    2. Uses folder names (context) to boost confidence.
    3. Handles "210.pdf" inside "planos" effortlessly.
    """
    if not unit_id or not file_path:
        return False

    path_lower = file_path.lower()
    
    # --- 0. CRITICAL: The Kill Switch ---
    # If the file path implies it belongs to a sibling building, reject it immediately.
    if forbidden_contexts:
        for forbidden in forbidden_contexts:
            # We enforce a boundary check so "Torre 1" doesn't ban "Torre 10"
            # But "Torre 2" should ban "Torre 2/..."
            if forbidden in path_lower:
                return False

    # 1. Cleaning & Prep
    unit_id_clean = str(unit_id).strip()
    
    # Strip generic prefixes
    prefixes = ['unit', 'model', 'tipo', 'unidad', 'depto', 'type', 'no.', '#']
    clean_identifier = unit_id_clean.lower()
    for p in prefixes:
        clean_identifier = clean_identifier.replace(p, '').strip()
    
    alphanumeric_id = re.sub(r'[^a-z0-9]', '', clean_identifier)
    if not alphanumeric_id: return False

    # 2. CHECK CONTEXT: Are we in a "Safe" Folder?
    safe_folder_keywords = [
        'planos', 'floorplan', 'tipologias', 'typologies', 
        'individuales', 'units', 'unidades', 'deptos', 'layouts'
    ]
    is_safe_context = any(kw in path_lower for kw in safe_folder_keywords)

    # 3. ASSESS RISK
    is_short_number = alphanumeric_id.isdigit() and len(alphanumeric_id) < 3
    is_short_letter = alphanumeric_id.isalpha() and len(alphanumeric_id) < 2
    is_high_risk = is_short_number or is_short_letter

    # STRATEGY A: Safe Context + Specific Number (e.g. "planos/210.pdf")
    if is_safe_context and not is_high_risk:
        path_squashed = re.sub(r'[^a-z0-9]', '', path_lower)
        if alphanumeric_id in path_squashed:
            return True

    # STRATEGY B: High Risk (Unit 1) - Strict Boundaries Required
    if is_high_risk:
        token = re.escape(clean_identifier)
        pattern = r'(?<![a-z0-9])' + token + r'(?![a-z0-9])'
        return bool(re.search(pattern, path_lower))

    # STRATEGY C: Default
    if len(alphanumeric_id) >= 4 or (alphanumeric_id.isalpha() and len(alphanumeric_id) > 2):
        path_squashed = re.sub(r'[^a-z0-9]', '', path_lower)
        return alphanumeric_id in path_squashed
        
    token = re.escape(clean_identifier)
    pattern = r'(?<![a-z0-9])' + token + r'(?![a-z0-9])'
    return bool(re.search(pattern, path_lower))


def _map_renders_to_units_with_llm(gemini_model, full_unit_inventory: list[dict], file_paths: list[str], dev_name: str) -> dict:
    """
    Universal Context Matcher.
    Uses LLM to map files to units based on ID, Model, or Attributes (Area, Bedrooms, etc.).
    """
    if not file_paths or not full_unit_inventory:
        return {}

    logging.info(f"Asking AI to map {len(file_paths)} files to {len(full_unit_inventory)} units using FULL context...")

    # We simplify the inventory for the prompt to save tokens, but keep critical matching data.
    # We want the AI to see: Unit ID, Model, Bedrooms, Total Area, Building.
    optimized_inventory = []
    for u in full_unit_inventory:
        optimized_inventory.append({
            "id": u.get("unit"),
            "model": u.get("model"),
            "bd": u.get("bedrooms"),   # Bedrooms
            "area": u.get("total_area"), # Area matches folder names like "43.6m2"
            "bldg": u.get("building")
        })

    prompt = f"""
You are the world's most advanced Real Estate Digital Asset Manager.
Your goal is to map a list of **File Paths** to a list of **Units** for the development "{dev_name}".

**The Challenge:**
There is no standard naming convention. You must use **Contextual Intelligence**.
- Sometimes a file maps to a specific **Unit ID** (e.g., "Unit 101.jpg").
- Sometimes a file is in a folder describing a **Model** (e.g., "Folder: Type A/View.jpg"). -> Maps to ALL units of Type A.
- Sometimes a file is in a folder describing **Attributes** (e.g., "Folder: 1 Bedroom 43.6m2/Plan.png"). -> Maps to ALL units with 1 Bed and ~43.6m area.

**Input Data:**
1. **Unit Inventory:** (Contains IDs, Models, Bedrooms (bd), and Area).
{json.dumps(optimized_inventory)}

2. **File Paths:**
{json.dumps(file_paths)}

**Strict Rules:**
1. **Prioritize Specificity:** If a file explicitly names "Unit 101", map it ONLY to 101.
2. **Propagate General Files:** If a file belongs to a "Model" or "Attribute" folder (e.g., "Type A"), map it to **EVERY** unit that matches that Model/Attribute.
3. **Ignore Noise:** Do not map files based on dates (2025-07-18), timestamps, or copy numbers (2).
4. **Exclude Generics:** Do not map generic files (e.g., "Gym.jpg", "Lobby.jpg") to specific units unless the unit *is* the amenity (rare).

**Output:**
Return a JSON object where Key = **Unit ID** and Value = **List of mapped filenames**.
Example:
{{
  "101": ["renders/unit_101_balcony.jpg", "renders/Type_A/living_room.jpg"],
  "102": ["renders/Type_A/living_room.jpg"]
}}
"""
    # Higher token limit for large mappings, low temp for precision
    response_str = services.call_llm_with_retry(gemini_model, prompt, is_json_output=True, temperature=0.1)

    try:
        mapping = json.loads(response_str)
        return mapping
    except json.JSONDecodeError:
        logging.error("Failed to decode AI Universal Mapping response.")
        return {}


def build_unit_floor_plan_and_image_map(gemini_model, gdrive_service, vision_client, processing_plan: dict, dev_name: str, temp_dir: Path, ocr_text_cache: dict, unit_identifiers_list: list[dict]) -> list[dict]:
    """
    Universal AI Approach:
    1. Maps Floor Plans via AI.
    2. Maps Renders via AI (using full unit context).
    """
    logging.info(f"--- Building Unit Map for '{dev_name}' (Universal AI Context) ---")

    if not unit_identifiers_list:
        logging.warning("Received an empty list of unit identifiers. Cannot build unit map.")
        return []

    # --- Step 1: Floor Plans (AI) ---
    # We still use the specific floorplan prompt because it's optimized for one-to-one matching
    unit_to_floorplan_map = {}
    floor_plan_docs = processing_plan.get("floor_plans", [])

    if floor_plan_docs:
        doc_paths = [doc.get('path_description', doc.get('name')) for doc in floor_plan_docs]
        path_to_id_map = {doc.get('path_description', doc.get('name')): doc.get('id') for doc in floor_plan_docs}

        # We pass the full list here too, just in case
        fp_prompt = f"""
Assign the correct floor plan document to each unit.
**Rules:** Match by Unit ID first, then by Model/Attributes.
**Inventory:** {json.dumps(unit_identifiers_list)}
**Documents:** {json.dumps(doc_paths)}
**JSON Output:** {{ "UnitID": "FilePath" }}
"""
        logging.info(f"Requesting AI mapping for floorplans...")
        response_str = services.call_llm_with_retry(gemini_model, fp_prompt, is_json_output=True, temperature=0.0)
        try:
            ai_mapping_result = json.loads(response_str) if response_str else {}
            for unit_id, path in ai_mapping_result.items():
                # FIX: Handle cases where AI returns a list (e.g. ["plan.pdf"]) instead of a string
                if isinstance(path, list):
                    path = path[0] if path else None

                # Ensure path is a valid string before looking it up
                if path and isinstance(path, str) and path in path_to_id_map:
                    unit_to_floorplan_map[unit_id] = get_gdrive_url(path_to_id_map[path])
        except json.JSONDecodeError:
            logging.error("Failed to decode AI floorplan mapping.")
    # --- Step 2: Renders & Images (Universal AI) ---
    all_render_docs = processing_plan.get("renders_and_amenities_imgs", [])

    # Map filenames back to Drive IDs for final URL generation
    filename_to_drive_id = {doc.get('path_description', doc.get('name')): doc.get('id') for doc in all_render_docs}
    all_filenames = list(filename_to_drive_id.keys())

    # *** CALL THE UNIVERSAL AI ***
    # We pass 'unit_identifiers_list' which now contains EVERYTHING (Price, Area, Beds, etc.)
    ai_image_map = _map_renders_to_units_with_llm(gemini_model, unit_identifiers_list, all_filenames, dev_name)

    # --- Step 3: Assemble Final Result ---
    final_unit_inventory = []

    for unit_data in unit_identifiers_list:
        unit_id = unit_data.get("unit")
        model = unit_data.get("model")
        building = unit_data.get("building")

        # Get assigned filenames
        assigned_filenames = ai_image_map.get(unit_id, [])

        # Generate URLs
        unit_specific_images = []
        for fname in assigned_filenames:
            if fname in filename_to_drive_id:
                unit_specific_images.append(get_gdrive_url(filename_to_drive_id[fname]))

        # Debug Floorplan Name
        fp_url = unit_to_floorplan_map.get(unit_id)
        fp_debug = "N/A"
        if fp_url:
            for doc in floor_plan_docs:
                if get_gdrive_url(doc.get('id')) == fp_url:
                    fp_debug = doc.get('name')
                    break

        final_unit_inventory.append({
            "unit": unit_id,
            "model": model,
            "building": building,
            "floor_plan_url": fp_url,
            "image_urls": sorted(list(set(unit_specific_images))),
            # Debug Fields
            "debug_floor_plan_name": fp_debug,
            "debug_image_filenames": sorted(list(set(assigned_filenames)))
        })

    logging.info(f"--- Unified mapping complete. Processed {len(final_unit_inventory)} units. ---")
    return final_unit_inventory
