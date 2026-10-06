# -*- coding: utf-8 -*-
# Filename: floorplan_mapper.py
# Description: A standalone agent that maps floor plans and images to specific units
# for a given development, reading from and updating the Qdrant database.

from dotenv import load_dotenv
load_dotenv()

import os
import sys
import argparse
import logging
import re
import tempfile
from pathlib import Path
from qdrant_client import models

# Import from our core package
from core import services
from core import extractor

def generate_seo_listing_id(dev_name: str) -> str:
    """Generates a deterministic UUIDv5 for a development."""
    import uuid
    SEO_LISTING_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.seolisting')
    return str(uuid.uuid5(SEO_LISTING_NAMESPACE_UUID, dev_name.lower().strip()))



def map_floorplans_for_development(dev_name: str):
    """
    Main logic to fetch, process, and update a single development.
    """
    logging.info(f"--- Starting Floor Plan Mapping for: {dev_name} ---")

    # --- 1. Initialization and Authentication ---
    gdrive_service = services.authenticate_gdrive()
    vision_client = services.authenticate_google_vision() if services.USE_GOOGLE_VISION_AI else None
    
    # LLM calls route through OpenRouter via core/services.call_llm_with_retry
    gemini_model = None  # parameter kept for backward compat, ignored
    qc = services.QdrantClient(url=services.QDRANT_URL, api_key=services.QDRANT_API_KEY, timeout=60)

    # --- 2. Fetch Existing Development Data from Qdrant ---
    point_id = generate_seo_listing_id(dev_name)
    try:
        existing_records = qc.retrieve(
            collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
            ids=[point_id],
            with_payload=True
        )
        if not existing_records:
            logging.error(f"No record found for development '{dev_name}' with ID '{point_id}'. Cannot proceed.")
            return
        
        payload = existing_records[0].payload
        logging.info(f"Successfully retrieved existing record for '{dev_name}'.")

    except Exception as e:
        logging.error(f"Failed to retrieve record for '{dev_name}' from Qdrant: {e}", exc_info=True)
        return

    # --- 3. Prepare Inputs for the Mapping Function ---

    # A. Extract Unit Data (Universal Context)
    unit_prices_list = payload.get("unit_prices")
    
    if not unit_prices_list or not isinstance(unit_prices_list, list):
        logging.warning(f"The 'unit_prices' field for '{dev_name}' is missing, empty, or not in the expected LIST format. Skipping.")
        return

    # We pass the COMPLETE unit object (ID, Model, Beds, Area, etc.) to the AI
    unit_identifiers_list = [
        unit_data for unit_data in unit_prices_list 
        if unit_data.get("unit")
    ]

    if not unit_identifiers_list:
        logging.warning(f"Could not extract any valid unit identifiers from the 'unit_prices' list for '{dev_name}'.")
        return
    logging.info(f"Found {len(unit_identifiers_list)} units to map (using full attribute context).")


    # B. Get all files from Google Drive...
    drive_url = payload.get("drive_url")
    if not drive_url:
        logging.error(f"Record for '{dev_name}' is missing the 'drive_url'. Cannot scan for floor plans.")
        return
    
    folder_id_match = re.search(r"/folders/([^/?]+)", drive_url)
    if not folder_id_match:
        logging.error(f"Could not extract a valid Google Drive Folder ID from url: {drive_url}")
        return
    folder_id = folder_id_match.group(1)

    logging.info(f"Scanning Google Drive folder '{folder_id}' for all files...")
    all_files_meta = services.build_metadata_map_gdrive(gdrive_service, folder_id, prefix=dev_name)

    # C. Heuristically create a mini-plan for the mapping function...
    floorplan_keywords = [
        'floorplan', 'planta', 'plano', 'planos',  # English & Spanish for plan
        'tipologia', 'typology',
        'unit', 'unidad', 'depto', 'departamento', # English & Spanish for unit
        'tipo'
    ]
    
    # <<< STRICT ALLOWLIST FIX >>>
    # Only allow actual files with these extensions. This filters out Folders.
    valid_extensions = ['.pdf', '.jpg', '.jpeg', '.png', '.webp']
    image_extensions = ['.jpg', '.jpeg', '.png', '.webp']
    
    temp_processing_plan = {
        "floor_plans": [],
        "renders_and_amenities_imgs": []
    }
    
    for meta in all_files_meta:
        path_lower = meta.get('path_description', meta['name']).lower()
        
        # 1. THE KILL SWITCH: If it doesn't end in a valid extension, SKIP IT.
        if not any(path_lower.endswith(ext) for ext in valid_extensions):
            continue

        is_image = any(path_lower.endswith(ext) for ext in image_extensions)
        has_keyword = any(kw in path_lower for kw in floorplan_keywords)

        if has_keyword and not is_image:
            # PDFs with keywords are floor plan candidates
            temp_processing_plan['floor_plans'].append(meta)
        elif is_image:
            # All images are candidates for the universal matcher
            temp_processing_plan['renders_and_amenities_imgs'].append(meta)

    logging.info(f"Found {len(temp_processing_plan['floor_plans'])} potential floor plan files.")
    logging.info(f"Found {len(temp_processing_plan['renders_and_amenities_imgs'])} potential render images.")
    
    # --- 4. Execute the Mapping ---
    with tempfile.TemporaryDirectory(prefix=f"map_{dev_name[:15]}_") as temp_dir_str:
        temp_dir = Path(temp_dir_str)
        ocr_text_cache = {}

        unit_inventory_map = extractor.build_unit_floor_plan_and_image_map(
            gemini_model,
            gdrive_service,
            vision_client,
            temp_processing_plan,
            dev_name,
            temp_dir,
            ocr_text_cache,
            unit_identifiers_list=unit_identifiers_list
        )

    # --- UPDATED DEBUG LOGGING BLOCK ---
    if unit_inventory_map:
        logging.info("--- Detailed Unit to File Mapping Results ---")
        
        for unit_map in unit_inventory_map:
            unit_key = unit_map.get('unit', 'UNKNOWN_UNIT')
            
            # 1. Get Floor Plan Info
            fp_debug = unit_map.get('debug_floor_plan_name')
            fp_url = unit_map.get('floor_plan_url')
            fp_display = fp_debug if fp_debug else (fp_url if fp_url else "None")

            # 2. Get Render Image Info (Files vs URLs)
            img_filenames = unit_map.get('debug_image_filenames', [])
            img_urls = unit_map.get('image_urls', [])

            logging.info(f"Unit: {unit_key}")
            logging.info(f"  -> Floor Plan: {fp_display}")
            
            if img_filenames:
                logging.info(f"  -> Mapped {len(img_filenames)} Images (Showing Filenames):")
                for fname in img_filenames:
                    logging.info(f"      - {fname}")
            elif img_urls:
                 logging.info(f"  -> Mapped {len(img_urls)} Images (Only URLs available):")
                 for url in img_urls:
                    logging.info(f"      - {url}")
            else:
                logging.info(f"  -> Mapped Images: None")
            
        logging.info("---------------------------------------------")
    # --- END DEBUG LOGGING BLOCK ---


    if not unit_inventory_map:
        logging.warning(f"Mapping process did not produce a result for '{dev_name}'. No update will be made.")
        return

    logging.info(f"Successfully generated map for {len(unit_inventory_map)} units.")

    # --- 5. Update the Record in Qdrant ---
    try:
        logging.info(f"Updating record '{point_id}' with the new 'unit_inventory_map'...")
        qc.set_payload(
            collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
            payload={"unit_inventory_map": unit_inventory_map},
            points=[point_id],
            wait=True
        )
        logging.info(f"--- Successfully updated '{dev_name}' with floor plan map. ---")
    except Exception as e:
        logging.error(f"Failed to update Qdrant record '{point_id}' for '{dev_name}': {e}", exc_info=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Standalone agent to map floor plans to units for real estate developments.")
    parser.add_argument('--development', type=str, required=True, help="The exact name of the development to process.")
    parser.add_argument('--log-level', type=str, default='INFO', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
    args = parser.parse_args()
    
    log_level = getattr(logging, args.log_level.upper())
    logging.basicConfig(level=log_level, format='%(asctime)s - %(levelname)s - %(message)s')

    # Basic environment variable check
    missing_vars = [v for v in ["QDRANT_URL", "QDRANT_API_KEY", "OPENROUTER_API_KEY"] if not os.getenv(v)]
    if not os.path.exists(services.SERVICE_ACCOUNT_FILE):
         missing_vars.append(f'service account file ({services.SERVICE_ACCOUNT_FILE})')
    if missing_vars:
        logging.critical(f"Missing critical configuration: {', '.join(missing_vars)}")
        sys.exit(1)

    map_floorplans_for_development(args.development)
