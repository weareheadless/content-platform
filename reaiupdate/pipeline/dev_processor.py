# -*- coding: utf-8 -*-
# Filename: dev_processor.py
# Description: An intelligent agent that processes real estate development data.
# It uses a dynamic plan ("Plan -> Execute -> Validate -> Re-Plan -> Enrich -> Reconcile -> Finalize")
# for each development, mimicking a human analyst's workflow for superior data extraction.

from dotenv import load_dotenv
load_dotenv() # Load environment variables first
import os
import json
import re
import tempfile
import logging
import gc
import sys
import time
from datetime import datetime
import uuid
from pathlib import Path
import argparse
from qdrant_client import models
import requests

# Import from our new core package
from core import services
from core import extractor
from lib.llm_utils import call_llm_with_retry as call_llm_text
from pipeline.geospatial_agent import get_complete_address, get_coords_from_Maps_url

# --- Main Processing Function (Agent Workflow) ---
def get_real_url(url):
    try:
        # 'allow_redirects=True' tells python to follow the link like a browser
        response = requests.head(url, allow_redirects=True, timeout=5)
        return response.url
    except Exception:
        return url

def get_gdrive_id_from_url(url: str) -> str | None:
    """Extracts the Google Drive file ID from various URL formats."""
    if not isinstance(url, str):
        return None
    # This regex captures the ID from /d/ID/ or /folders/ID
    match = re.search(r"/folders/([a-zA-Z0-9_-]+)|/(?:file|presentation)/d/([a-zA-Z0-9_-]+)", url)
    if match:
        # Return the first non-None group found
        return next((g for g in match.groups() if g is not None), None)
    return None



def create_plan_from_json(gdrive_service, dev_data: dict) -> dict:
    """
    Builds a processing_plan from the dev JSON file.
    UPDATED: Intelligently tags multiple brochures to prevent data jumbling 
    between different unit types (e.g. Villas vs Condos).
    """
    dev_name = dev_data.get('development_name', 'Unknown Dev')
    logging.info(f"[{dev_name}] Building structurally-correct processing plan from JSON...")
    
    # Initialize the plan with all the list-based keys the main loop expects
    plan = {
        'developer_docs': [],
        'floor_plans': [],
        'technical_and_financial_docs': [],
        'renders_and_amenities_imgs': [],
    }

    def get_full_file_meta(file_id: str):
        """Fetches the FULL metadata for a single file ID using unified helper."""
        meta = services.get_drive_file_metadata(gdrive_service, file_id, fields='*')
        if meta:
            return meta
        logging.warning(f"[{dev_name}] Using fallback metadata for '{file_id}'")
        return {'id': file_id, 'name': f'drive_file_{file_id}', 'mimeType': 'application/octet-stream'}

    # --- Step 1: Map URLs to their primary 'best_*' roles ---
    url_to_plan_key_map = {
        'brochure_url': 'best_brochure',
        'price_list_url': 'best_price_list',
        'financing_plan_url': 'best_financing_plan',
        'developer_profile_url': 'best_developer_profile',
        'technical_specs_url': 'best_technical_specs',
        'finishes_list_url': 'best_finishes_list',
        'master_plan_url': 'best_master_plan',
        'video_tour_url': 'best_video_tour',
        'availability_map_url': 'best_availability_map',
    }
    
    # Track IDs we have already assigned to avoid duplicates
    assigned_ids = set()

    for url_key, plan_key in url_to_plan_key_map.items():
        url = dev_data.get(url_key)
        if file_id := get_gdrive_id_from_url(url):
            if meta := get_full_file_meta(file_id):
                # OPTIONAL: Tag the main brochure to distinguish it from the sub-brochures
                if plan_key == 'best_brochure':
                    meta['name'] = f"[MAIN_BROCHURE] {meta['name']}"

                plan[plan_key] = meta
                assigned_ids.add(meta['id'])
                logging.info(f"Mapped '{plan_key}' to file: {meta.get('name')}")

    # --- Step 1.5: Handle Multiple Unit-Specific Brochures (The Anti-Jumble Fix) ---
    extra_unit_docs = []
    for key, url in dev_data.items():
        # Detect keys like 'brochure_url_villa_a', 'brochure_url_2', etc.
        # We skip the standard 'brochure_url' as it was handled in Step 1.
        if key.startswith('brochure_url_') and key != 'brochure_url' and url:
            if file_id := get_gdrive_id_from_url(url):
                # Don't process if we already used this file
                if file_id in assigned_ids:
                    continue

                if meta := get_full_file_meta(file_id):
                    # --- CRITICAL: RENAME THE FILE IN MEMORY ---
                    # We inject the JSON key into the filename. 
                    # Logic: 'brochure_url_villa_a' -> '[TYPE_VILLA_A]'
                    original_name = meta.get('name', 'Unknown')
                    clean_key_tag = key.upper().replace('BROCHURE_URL_', 'TYPE_')
                    
                    # Update the name in the metadata object so the AI sees the tag
                    meta['name'] = f"[{clean_key_tag}] {original_name}"
                    
                    extra_unit_docs.append(meta)
                    assigned_ids.add(meta['id'])
                    logging.info(f"[{dev_name}] Added specific unit doc: {meta['name']}")

    # --- Step 2: REPLICATE ORIGINAL LOGIC - Populate the category lists ---
    
    # The developer text comes from the 'developer_docs' list.
    if 'best_developer_profile' in plan:
        plan['developer_docs'].append(plan['best_developer_profile'])
        
    # The general text comes from these specific documents being in a list.
    docs_for_general_analysis = [
        plan.get("best_brochure"),
        plan.get("best_financing_plan"),
        plan.get("best_price_list"),
        plan.get("best_technical_specs"),
        plan.get("best_availability_map")
    ]
    
    # --- ADD THE NEW TAGGED DOCS TO THE ANALYSIS LIST ---
    # This ensures the AI reads the specific villa/unit brochures
    docs_for_general_analysis.extend(extra_unit_docs)

    # Filter out None values and populate the list the main loop will use
    plan['technical_and_financial_docs'] = [doc for doc in docs_for_general_analysis if doc]

    # --- Step 3: Add any explicitly defined additional documents ---
    # (Retained from original file to ensure list maps are processed)
    list_url_map = {
        'developer_docs_urls': 'developer_docs',
        'floor_plans_urls': 'floor_plans',
    }
    for url_key, plan_key in list_url_map.items():
        for url in dev_data.get(url_key, []):
             if file_id := get_gdrive_id_from_url(url):
                if meta := get_full_file_meta(file_id):
                    # Avoid adding duplicates
                    if meta['id'] not in assigned_ids:
                        plan[plan_key].append(meta)
                        assigned_ids.add(meta['id'])

    logging.info(f"Plan created. Developer Docs: {len(plan['developer_docs'])}, General/Tech Docs (including extra brochures): {len(plan['technical_and_financial_docs'])}.")
    return plan


def generate_seo_listing_id(dev_name: str) -> str:
    """Generates a deterministic UUIDv5 for a development."""
    SEO_LISTING_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.seolisting')
    return str(uuid.uuid5(SEO_LISTING_NAMESPACE_UUID, dev_name.lower().strip()))



def reconcile_and_deduplicate_by_name(qc, collection_name: str, dev_name: str, correct_point_id: str):
    """
    Finds all points for a given development name, identifies the canonical one,
    and deletes any old/orphaned duplicates. Includes extensive logging for diagnostics.
    """
    logging.info(f"[{dev_name}] Starting de-duplication check in collection '{collection_name}'.")
    # --- DIAGNOSTIC LOG: Clearly state the ID that should be preserved ---
    logging.info(f"[{dev_name}] The correct ID to PRESERVE is: '{correct_point_id}'")
    
    ids_to_delete = []
    try:
        found_points, _ = qc.scroll(
            collection_name=collection_name,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="development_name",
                        match=models.MatchValue(value=dev_name)
                    )
                ]
            ),
            limit=100
        )

        # --- DIAGNOSTIC LOG: Report exactly how many points were found ---
        logging.info(f"[{dev_name}] De-dupe query found {len(found_points)} point(s) with the name '{dev_name}'.")

        if not found_points or len(found_points) <= 1:
            logging.info(f"[{dev_name}] Found one or zero points. No de-duplication is necessary. Check complete.")
            return

        logging.warning(f"[{dev_name}] Found {len(found_points)} points sharing the same name. Starting detailed comparison.")

        for point in found_points:
            # --- DIAGNOSTIC LOG: Announce which point is being analyzed ---
            logging.info(f"[{dev_name}] Analyzing found point with ID: '{point.id}'")
            
            if point.id != correct_point_id:
                # --- DIAGNOSTIC LOG: Explicitly state the reason for deletion ---
                logging.warning(f"[{dev_name}] ID MATCH! Found point ID '{point.id}' does not match correct ID '{correct_point_id}'. Marking for DELETION.")
                ids_to_delete.append(point.id)
            else:
                # --- DIAGNOSTIC LOG: Explicitly state why the point is being kept ---
                logging.info(f"[{dev_name}] ID MATCH. This is the correct point. It will be KEPT.")

        if ids_to_delete:
            # --- DIAGNOSTIC LOG: Announce the final list of points to be deleted before the action ---
            logging.info(f"[{dev_name}] Preparing to delete {len(ids_to_delete)} orphaned point(s): {ids_to_delete}")
            
            qc.delete(
                collection_name=collection_name,
                points_selector=models.PointIdsList(points=ids_to_delete),
                wait=True
            )
            logging.info(f"[{dev_name}] Successfully deleted orphaned points from '{collection_name}'.")
        else:
            logging.info(f"[{dev_name}] No points were marked for deletion after detailed comparison.")

    except Exception as e:
        logging.error(f"[{dev_name}] An error occurred during the de-duplication process for collection '{collection_name}': {e}", exc_info=False)




def process_development_data(args):
    script_start_time = time.time()

    # --- Initialization and Authentication ---
    gdrive_service = services.authenticate_gdrive()
    vision_client = services.authenticate_google_vision() if services.USE_GOOGLE_VISION_AI else None
    gmaps_client = services.authenticate_gmaps()

    if not gdrive_service:
        logging.critical("Failed to authenticate Google Drive. Exiting.")
        sys.exit(1)

    # LLM calls now route through OpenRouter via core/services.call_llm_with_retry
    logging.info("Using OpenRouter for all LLM calls (model=%s).", os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017"))

    # --- Qdrant Connection ---
    try:
        qc = services.QdrantClient(url=services.QDRANT_URL, api_key=services.QDRANT_API_KEY, timeout=60)
        try:
            qc.get_collection(collection_name=services.DEVELOPMENTS_COLLECTION)
        except Exception:
            logging.info(f"Creating Qdrant collection '{services.DEVELOPMENTS_COLLECTION}'.")
            qc.create_collection(
                collection_name=services.DEVELOPMENTS_COLLECTION,
                vectors_config=models.VectorParams(size=1024, distance=models.Distance.COSINE),
            )
        logging.info("Successfully connected to Qdrant.")
    except Exception as e:
        logging.error(f"Failed to connect or setup Qdrant collection: {e}", exc_info=True)
        sys.exit(1)

    # --- Load Development from Registry (replaces index.txt) ---
    from lib.registry import get_registry

    if not args.development:
        logging.error("No development specified. Use --development.")
        sys.exit(1)

    entry = get_registry(args.development)
    if not entry:
        logging.error(f"Development '{args.development}' not found in registry. Run basetotal sync first.")
        sys.exit(1)

    developments_list = [{'name': entry['listing_name'], 'drive_url': entry['drive_url']}]
    logging.info(f"Processing development: '{args.development}' (drive_url: {entry['drive_url']})")

    # --- Fetch Existing Qdrant Data ---
    existing_qdrant_points = {}
    try:
        scroll_res = qc.scroll(collection_name=services.DEVELOPMENTS_COLLECTION, with_payload=True, limit=10000)
        for record in scroll_res[0]:
            if record.payload and 'development_name' in record.payload:
                existing_qdrant_points[record.payload['development_name']] = {"id": record.id, "payload": record.payload}
    except Exception as e:
        logging.error(f"Could not fetch existing Qdrant points: {e}")

    # --- Main Processing Loop ---
    stats = {"processed": 0, "updated": 0, "new": 0, "errors": 0}

    for dev_idx, dev_entry in enumerate(developments_list):
        dev_name = dev_entry.get('name', '').strip()
        drive_url = dev_entry.get('drive_url', '').strip() 
        if not dev_name:
            continue

        logging.info(f"--- [{dev_idx+1}/{len(developments_list)}] Processing: {dev_name} ---")
        
        current_payload = existing_qdrant_points.get(dev_name, {}).get("payload", {}).copy()
        new_dev_payload = extractor.get_empty_general_content_payload()
        new_dev_payload['development_name'] = dev_name
        new_dev_payload['drive_url'] = drive_url 
        new_dev_payload['unit_floorplan_map'] = []
        new_dev_payload['financing_plans'] = []

        temp_name_part = re.sub(r'[^a-zA-Z0-9-]', '_', dev_name[:25])
        with tempfile.TemporaryDirectory(prefix=f"dev_{temp_name_part}_") as temp_dev_dir_str:
            temp_dev_dir = Path(temp_dev_dir_str)
            ocr_text_cache = {}

            # 1. PLAN
            dev_name_for_file = dev_name.replace(' ', '_')
            json_path = Path('dev_data') / f"{dev_name_for_file}.json"
            
            if not json_path.exists():
                logging.error(f"Configuration file not found for '{dev_name}'. Skipping.")
                stats['errors'] += 1
                continue
            
            try:
                with open(json_path, "r", encoding="utf-8") as f:
                    dev_config_data = json.load(f)
            except json.JSONDecodeError as e:
                logging.error(f"Invalid JSON in '{json_path}'. Skipping '{dev_name}'.")
                stats['errors'] += 1
                continue
            
            # --- NEW: Extract Listing Type ---
            listing_type = dev_config_data.get('listing_type', 'Presale') # Default to Presale
            new_dev_payload['listing_type'] = listing_type
            logging.info(f"Processing '{dev_name}' as Type: {listing_type.upper()}")
            # ---------------------------------

            new_dev_payload['city'] = dev_config_data.get('city')
            new_dev_payload['region'] = dev_config_data.get('region')

            for key, value in dev_config_data.items():
                if (key.startswith("price_list_url") or key.startswith("brochure_url") or key.startswith("brochure_pricelist_url")) and value:
                    new_dev_payload[key] = value

            processing_plan = create_plan_from_json(gdrive_service, dev_config_data)
            
            if not processing_plan or not any(key in processing_plan for key in ['best_brochure', 'developer_docs', 'technical_and_financial_docs']):
                 logging.error(f"Could not generate a viable processing plan. Skipping."); stats['errors'] += 1; continue
            
            new_dev_payload = extractor.populate_lead_magnet_urls(new_dev_payload, processing_plan) 
            
            # 2. EXECUTE: AGGREGATE TEXT
            docs_for_general_analysis = []
            seen_doc_ids = set()
            general_doc_sources = [
                processing_plan.get("best_brochure"),
                processing_plan.get("best_financing_plan"),
                processing_plan.get("best_price_list")
            ]
            general_doc_sources.extend(processing_plan.get("technical_and_financial_docs", []))
            for doc in general_doc_sources:
                if isinstance(doc, dict) and doc.get('id') and doc['id'] not in seen_doc_ids:
                    docs_for_general_analysis.append(doc)
                    seen_doc_ids.add(doc['id'])
            
            general_aggregated_text = ""
            if docs_for_general_analysis:
                logging.info(f"Aggregating text from {len(docs_for_general_analysis)} general documents...")
                general_aggregated_text = services.get_ocr_text_from_docs(
                    gdrive_service, vision_client, docs_for_general_analysis, temp_dev_dir, ocr_text_cache
                )

            # 3. PARSE
            if general_aggregated_text:
                logging.info("Running general extractors using Gemini Flash...")

                # --- UPDATE: Pass listing_type to extractors ---
                comprehensive_data = extractor.extract_comprehensive_data(
                    None,
                    general_aggregated_text,
                    dev_name,
                    listing_type=listing_type
                )
                # -----------------------------------------------

                if facts := comprehensive_data.get('structured_facts'):
                    new_dev_payload.update(facts)
                
                if amenities := comprehensive_data.get('amenities'):
                    new_dev_payload['amenities_list'] = amenities.get('amenities_list', [])

                if loc := comprehensive_data.get('location'):
                    new_dev_payload['location_features'] = loc.get('location_features', [])

                if logistics := comprehensive_data.get('hoa_and_delivery'):
                    new_dev_payload['hoa_fee'] = logistics.get('hoa_fee')
                    new_dev_payload['delivery_date'] = logistics.get('delivery_date')

                # --- UPDATE: Pass listing_type to summary generator ---
                summary_data = extractor.parse_summary_and_details(
                    None,
                    general_aggregated_text,
                    dev_name,
                    verified_facts={"total_units": new_dev_payload.get("total_units")},
                    listing_type=listing_type
                )
                new_dev_payload.update(summary_data)
                # ------------------------------------------------------
                
                if dev_config_data.get('city'):
                    new_dev_payload['city'] = dev_config_data.get('city')

                financing_data = extractor.extract_financing_plans_llm(None, general_aggregated_text, dev_name)
                if financing_data:
                    new_dev_payload.update(financing_data)
            else:
                 logging.warning(f"General text aggregation for '{dev_name}' yielded no text.")

            # Developer Details (Usually less relevant for Resale, but kept for context)
            text_for_developer_analysis = general_aggregated_text
            if text_for_developer_analysis:
                 new_dev_payload.update(extractor.extract_developer_details_llm(None, text_for_developer_analysis, dev_name))

            # 5. RECONCILE & FINALIZE 
            location_is_set = False 
            sot_url = dev_config_data.get('gmaps_url')
            if sot_url:
                sot_url = get_real_url(sot_url)
                if coords := get_coords_from_Maps_url(sot_url):
                    try:
                        reverse_geocode_result = gmaps_client.reverse_geocode(coords)
                        if reverse_geocode_result:
                            first_result = reverse_geocode_result[0]
                            new_dev_payload['gmaps_lat'] = coords[0]
                            new_dev_payload['gmaps_lng'] = coords[1]
                            new_dev_payload['gmaps_formatted_address'] = first_result['formatted_address']
                            new_dev_payload['location_url'] = f"https://www.google.com/maps?q={coords[0]},{coords[1]}"
                            
                            if not dev_config_data.get('city'):
                                for component in first_result.get('address_components', []):
                                    if 'locality' in component.get('types', []):
                                        new_dev_payload['city'] = component.get('long_name')
                                        break
                            location_is_set = True 
                    except Exception as e:
                        logging.error(f"Error during reverse geocoding: {e}")

            if not location_is_set:
                has_golden_location = current_payload.get('gmaps_lat') and current_payload.get('city')
                if has_golden_location:
                    protected_fields = ["city", "region", "gmaps_lat", "gmaps_lng", "gmaps_formatted_address", "location_url"]
                    for field in protected_fields:
                        new_dev_payload[field] = current_payload.get(field)
                else:
                    trusted_city = new_dev_payload.get('city')
                    if trusted_city:
                        address_to_geocode = f"{dev_name}, {trusted_city}, Quintana Roo"
                        geocoding_results = gmaps_client.geocode(address_to_geocode, language="en", components={'country': 'MX'})
                        if geocoding_results:
                             # Simple taking of first result for brevity in this update, full logic in original
                            location = geocoding_results[0]["geometry"]["location"]
                            new_dev_payload['gmaps_lat'] = location["lat"]
                            new_dev_payload['gmaps_lng'] = location["lng"]
                            new_dev_payload['gmaps_formatted_address'] = geocoding_results[0]['formatted_address']
                            new_dev_payload['location_url'] = f"https://www.google.com/maps?q={location['lat']},{location['lng']}"

            # --- UPDATE: Pass listing_type to Auditor ---
            enriched_payload = new_dev_payload
            final_payload = extractor.reconcile_payload_with_llm(
                None, 
                enriched_payload, 
                dev_entry,
                listing_type=listing_type
            )
            # --------------------------------------------

            if dev_config_data.get('city'):
                final_payload['city'] = dev_config_data.get('city')

            for key, value in dev_config_data.items():
                if (key.startswith("price_list_url") or key.startswith("brochure_url") or key.startswith("brochure_pricelist_url")) and value:
                    final_payload[key] = value

            existing_region = current_payload.get('region')
            new_region = final_payload.get('region')
            if not new_region and existing_region:
                final_payload['region'] = existing_region

            final_payload['last_processed_timestamp'] = datetime.now().isoformat()
            
            if 'location_clues' in final_payload and isinstance(final_payload['location_clues'], list):
                 final_payload['location_clues'] = sorted(list(set(clue.strip() for clue in final_payload['location_clues'] if clue.strip())))

            # 6. ORIGINATE AND UPSERT RECORDS
            point_id = generate_seo_listing_id(dev_name)

            logging.info(f"Assembling 'Brain' record for {dev_name}...")
            text_for_embedding = (
                f"Development: {final_payload.get('development_name', '')}. "
                f"Type: {listing_type}. " # Added to embedding
                f"Summary: {final_payload.get('summary','')}. "
                f"Details: {final_payload.get('details','')}. "
                f"Typologies: {final_payload.get('typology_details','')}. "
                f"Location: {final_payload.get('city','')}, {final_payload.get('region','')}. "
                f"Amenities: {', '.join(final_payload.get('amenities_list',[]))}. "
            )
            vector = services.get_embedding_vector(text_for_embedding)

            brain_payload = final_payload.copy()
            if 'financing_plans' in brain_payload:
                del brain_payload['financing_plans'] 

            brain_upsert_success = False
            if vector:
                try:
                    qc.upsert(
                        collection_name=services.DEVELOPMENTS_COLLECTION,
                        points=[models.PointStruct(id=point_id, payload=brain_payload, vector=vector)],
                        wait=True
                    )
                    brain_upsert_success = True
                except Exception as e:
                    logging.error(f"Qdrant upsert FAILED for 'Brain': {e}"); stats['errors'] += 1
            
            if brain_upsert_success:
                logging.info(f"Assembling 'Face' payload for {dev_name}...")
                face_payload = final_payload.copy()
            
                try:
                    existing_face_point_list = qc.retrieve(
                        collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
                        ids=[point_id],
                        with_payload=True
                    )
                    if existing_face_point_list:
                        existing_payload = existing_face_point_list[0].payload
                        fields_to_preserve = ["webflow_item_id", "property_url", "last_webflow_sync_status", "images",
                                              "image_count", "last_image_sync_timestamp", "introduction_html",
                                              "vision_and_concept_html", "amenities_html", "residences_html", "neighborhood_html",
                                              "investment_thesis_html", "seo_title", "meta_description", "h1_title", "unit_prices",
                                              "amenity_showcase_images", "human_enrichment_rules"] 
                        for field in fields_to_preserve:
                            if field in existing_payload and existing_payload[field] is not None:
                                face_payload[field] = existing_payload[field]
                except Exception:
                    pass
            
                placeholders = {
                    "images": [], "image_count": 0, "last_image_sync_timestamp": None,
                    "introduction_html": "", "vision_and_concept_html": "", "amenities_html": "",
                    "residences_html": "", "neighborhood_html": "", "investment_thesis_html": "",
                    "seo_title": "", "meta_description": "", "h1_title": "",
                    "webflow_item_id": None, "last_webflow_sync_status": "pending"
                }
            
                for key, value in placeholders.items():
                    if key not in face_payload:
                        face_payload[key] = value
            
                try:
                    qc.upsert(
                        collection_name=services.SEO_OPTIMIZED_LISTINGS_COLLECTION,
                        points=[models.PointStruct(id=point_id, payload=face_payload, vector={})],
                        wait=True
                    )
                    if dev_name in existing_qdrant_points: stats['updated'] += 1
                    else: stats['new'] += 1
                   
                    time.sleep(2) 

                    reconcile_and_deduplicate_by_name(qc, services.DEVELOPMENTS_COLLECTION, dev_name, point_id)
                    reconcile_and_deduplicate_by_name(qc, services.SEO_OPTIMIZED_LISTINGS_COLLECTION, dev_name, point_id)

                except Exception as e:
                    logging.error(f"Qdrant upsert FAILED for 'Face': {e}"); stats['errors'] += 1

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Intelligent agent for processing real estate development data.")
    parser.add_argument('--development', type=str, help="Specify a single development name to process.")
    parser.add_argument('--log-level', type=str, default='INFO', choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'])
    args = parser.parse_args()
    
    log_level = getattr(logging, args.log_level.upper())
    logging.basicConfig(level=log_level,
                        format='%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')

    missing_vars = [v for v in ["QDRANT_URL", "QDRANT_API_KEY", "OPENROUTER_API_KEY", "TOGETHER_API_KEY", "GOOGLE_MAPS_API_KEY"] if not os.getenv(v)]
    if not os.path.exists(services.SERVICE_ACCOUNT_FILE):
         missing_vars.append(f'service account file ({services.SERVICE_ACCOUNT_FILE})')

    if missing_vars:
        logging.critical(f"Missing critical configuration: {', '.join(missing_vars)}")
        sys.exit(1)

    process_development_data(args)
