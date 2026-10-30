# webflow_sync.py - v46.0 (Localization Instantiation Fix)
import os
import logging
import argparse
import requests
# +++ START: ADDED FOR RETRY LOGIC +++
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
# +++ END: ADDED FOR RETRY LOGIC +++
import time
import io
import sys
from dotenv import load_dotenv
from typing import Any
try:
    from qdrant_client import QdrantClient, models
except ImportError:  # Qdrant is not needed by the MCP Webflow CMS stages.
    QdrantClient = Any
    models = None
from PIL import Image
from pathlib import Path
import re
import json
from collections import defaultdict
from urllib.parse import urlparse
try:
    from slugify import slugify
except ImportError:  # Keep the MCP worker independent of optional Qdrant-era extras.
    import unicodedata

    def slugify(value):
        text = unicodedata.normalize("NFKD", str(value or ""))
        text = text.encode("ascii", "ignore").decode("ascii").lower()
        return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text)).strip("-")
from datetime import datetime, timezone
# Amenity enrichment now uses OpenRouter via the shared LLM utils

load_dotenv()

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- Qdrant / Webflow / Filesystem Configurations ---
QDRANT_URL, QDRANT_API_KEY = os.getenv("QDRANT_URL"), os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY, WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_API_KEY"), os.getenv("WEBFLOW_COLLECTION_ID")

# +++ START: ADDED FOR LOCALIZATION FIX +++
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
# +++ END: ADDED FOR LOCALIZATION FIX +++

# --- REMOVED: WEBFLOW_IMAGES_COLLECTION_ID is no longer needed ---
# +++ START: ADDED FOR AMENITY SHOWCASE IMAGES +++
WEBFLOW_AMENITY_IMAGES_COLLECTION_ID = os.getenv("WEBFLOW_AMENITY_IMAGES_COLLECTION_ID")
# +++ END: ADDED FOR AMENITY SHOWCASE IMAGES +++


# --- Specific Collection IDs for Reference Fields ---
WEBFLOW_CITIES_COLLECTION_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")
WEBFLOW_PROPERTY_TYPES_COLLECTION_ID = os.getenv("WEBFLOW_PROPERTY_TYPES_COLLECTION_ID")
WEBFLOW_BEDROOMS_COLLECTION_ID = os.getenv("WEBFLOW_BEDROOMS_COLLECTION_ID")

WEB_SERVER_IMAGE_PATH, WEB_SERVER_BASE_URL = os.getenv("WEB_SERVER_IMAGE_PATH"), os.getenv("WEB_SERVER_BASE_URL")
SEO_OPTIMIZED_LISTINGS_COLLECTION, WEBFLOW_ID_PAYLOAD_KEY = "seo_optimized_listings", "webflow_item_id"
RIVIERA_MAYA_REAI_COLLECTION = "rivieramaya-reai"
WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

# --- Image Field Configuration ---
THUMBNAIL_FIELD_LABEL = "Thumbnail Image"
# +++ START: MODIFIED FOR NEW MULTI-IMAGE FIELD +++
SLIDER_IMAGES_FIELD_LABEL = "Slider Images"
# +++ END: MODIFIED FOR NEW MULTI-IMAGE FIELD +++
MAX_SLIDER_IMAGES = 20
SQUARE_IMAGE_FIELD_BASENAME = "Square Image"
NUM_SQUARE_IMAGES = 5

# ── OpenRouter configuration ────────────────────────────────────────
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
LLM_TEXT_MODEL = os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017")
if not OPENROUTER_API_KEY:
    logging.warning("OPENROUTER_API_KEY not set. Amenity enrichment will be skipped.")

# --- Helper Functions ---

# +++ START: ADDED FOR RETRY LOGIC +++

def get_locales_automatically(session: requests.Session, collection_id: str) -> list:
    """Foolproof function: Extracts Site ID from Collection, then fetches Locales."""
    try:
        c_res = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}")
        c_res.raise_for_status()
        site_id = c_res.json().get("siteId")
        if not site_id:
            logging.warning("Could not extract siteId from collection. Cannot fetch locales.")
            return []

        s_res = session.get(f"{WEBFLOW_API_BASE_URL}/sites/{site_id}")
        s_res.raise_for_status()
        locales = s_res.json().get("locales", {})
        
        primary_id = locales.get("primary", {}).get("cmsLocaleId")
        es_id = next((l["cmsLocaleId"] for l in locales.get("secondary", []) if l.get("tag", "").startswith("es")), None)
        
        if primary_id and es_id:
            logging.info(f"✅ Auto-Fetched Locales -> Primary: {primary_id}, Spanish: {es_id}")
            return [primary_id, es_id]
        else:
            logging.warning("⚠️ Could not find both Primary and Spanish locales.")
            return []
    except Exception as e:
        logging.error(f"❌ Failed to auto-fetch locales: {e}")
        return []


def create_session_with_retries(
    retries=3,
    backoff_factor=0.5,
    status_forcelist=(429, 500, 502, 503, 504),
    session=None,
):
    """
    Creates a requests session with a robust retry mechanism.

    This will automatically retry requests that fail due to transient
    network errors or specific server-side issues (like rate limiting
    or temporary outages).
    """
    session = session or requests.Session()
    retry = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    logging.info(f"Created a requests session with a retry policy (Total Retries: {retries}).")
    return session
# +++ END: ADDED FOR RETRY LOGIC +++

item_id_cache = {}

# +++ START: ADDED FOR LOCALIZATION FIX +++
def get_site_locales(session: requests.Session, site_id: str):
    if not site_id:
        logging.warning("WEBFLOW_SITE_ID missing. Cannot fetch locales.")
        return None, None
    try:
        url = f"{WEBFLOW_API_BASE_URL}/sites/{site_id}"
        r = session.get(url)
        r.raise_for_status()
        data = r.json()
        primary_id = data.get("locales", {}).get("primary", {}).get("cmsLocaleId")
        es_id = next((l["cmsLocaleId"] for l in data.get("locales", {}).get("secondary", []) if l.get("tag", "").startswith("es")), None)
        return primary_id, es_id
    except Exception as e:
        logging.error(f"Failed to fetch locales: {e}")
        return None, None
# +++ END: ADDED FOR LOCALIZATION FIX +++

def sync_listing_documentation(session: requests.Session, dev_name: str, parent_listing_payload: dict,
                               docs_collection_id: str, docs_field_details: dict,
                               existing_docs_item_id: str | None, cms_locale_ids: list = None) -> str | None:
    logging.info(f"Syncing documentation files for '{dev_name}'...")
    DOCUMENT_URL_KEYS =["brochure_url", "price_list_url", "financing_plan_url", "developer_profile_url", "technical_specs_url", "finishes_list_url", "master_plan_url", "availability_map_url"]
    field_data = {"name": f"{dev_name} - Documentation", "_archived": False, "_draft": False}
    found_urls = 0

    for payload_key in DOCUMENT_URL_KEYS:
        if w_info := docs_field_details.get(payload_key):
            slug = w_info['slug']
            if url_value := parent_listing_payload.get(payload_key):
                if isinstance(url_value, str) and url_value.startswith('http'):
                    field_data[slug] = {"url": url_value}
                    logging.info(f"  - Found and added '{payload_key}': {url_value}")
                    found_urls += 1
                else: field_data[slug] = None
            else: field_data[slug] = None

    if found_urls == 0: return existing_docs_item_id

    try:
        if existing_docs_item_id:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{docs_collection_id}/items/{existing_docs_item_id}"
            
            # --- CRITICAL FIX: Loop through ALL locales to keep data synced on updates ---
            locales_to_patch = cms_locale_ids if cms_locale_ids else [None]
            for loc_id in locales_to_patch:
                patch_payload = {"isArchived": False, "isDraft": False, "fieldData": field_data}
                if loc_id: patch_payload["cmsLocaleId"] = loc_id
                
                res = session.patch(url, json=patch_payload)
                if res.status_code == 404 and loc_id == locales_to_patch[0]:
                    existing_docs_item_id = None
                    break # Item doesn't exist, break loop and let it recreate
                elif res.status_code != 404:
                    res.raise_for_status()
                    
            if existing_docs_item_id:
                return existing_docs_item_id

        if not existing_docs_item_id:
            create_payload = {"isArchived": False, "isDraft": False, "fieldData": field_data}
            if cms_locale_ids: create_payload["cmsLocaleIds"] = cms_locale_ids
            url = f"{WEBFLOW_API_BASE_URL}/collections/{docs_collection_id}/items/bulk"
            res = session.post(url, json=create_payload)
            res.raise_for_status()
            resp_json = res.json()
            return resp_json["items"][0]["id"] if "items" in resp_json else resp_json.get("id")

    except requests.exceptions.HTTPError as e:
        logging.error(f"  - FAILED to sync documentation item. Reason: {e.response.text if e.response else e}")
        return None
    return existing_docs_item_id



def normalize_delivery_date(date_str: str | None) -> str | None:
    """
    Normalizes a date string from various formats (e.g., 'dic-2026', 'Dec 2025', '12/2026')
    into a 'Month Year' format in English. 
    Also handles 'Immediate' status explicitly.
    """
    if not date_str or not isinstance(date_str, str):
        return None

    # --- START: Handle "Immediate" / Non-Date Statuses ---
    # This prevents the regex logic from failing on valid status text.
    clean_str = date_str.lower().strip()
    if any(keyword in clean_str for keyword in ['immediate', 'inmediata', 'ready', 'entrega inmediata']):
        logging.info(f"Normalized delivery status '{date_str}' to 'Immediate Delivery'.")
        return "Immediate Delivery"
    # --- END: Handle "Immediate" ---

    # Logic for numeric format (e.g., "12/2026")
    numeric_match = re.match(r'^\s*(\d{1,2})\s*[-/]\s*(\d{4})\s*$', date_str)
    if numeric_match:
        month_num = int(numeric_match.group(1))
        year = numeric_match.group(2)
        if 1 <= month_num <= 12:
            try:
                month_name = datetime(int(year), month_num, 1).strftime('%B')
                normalized_date = f"{month_name} {year}"
                logging.info(f"Normalized numeric delivery date '{date_str}' to '{normalized_date}'.")
                return normalized_date
            except ValueError as e:
                logging.warning(f"Could not process numeric date '{date_str}': {e}")
        else:
            logging.warning(f"Invalid month number '{month_num}' in '{date_str}'.")

    # Maps for Spanish and English month abbreviations
    month_map = {
        'ene': 'January', 'feb': 'February', 'mar': 'March', 'abr': 'April',
        'may': 'May', 'jun': 'June', 'jul': 'July', 'ago': 'August',
        'sep': 'September', 'oct': 'October', 'nov': 'November', 'dic': 'December',
        'jan': 'January', 'aug': 'August', 'dec': 'December'
    }
    month_map.update({k[:3]: v for k, v in month_map.items()})

    # Accepts hyphens, slashes, or spaces as separators
    text_match = re.search(r'([a-zA-Z]{3,})\.?\s*[-/\s]?\s*(\d{4})', date_str, re.IGNORECASE)

    if text_match:
        month_abbr = text_match.group(1)[:3].lower()
        year = text_match.group(2)

        if month_name := month_map.get(month_abbr):
            normalized_date = f"{month_name} {year}"
            logging.info(f"Normalized text delivery date '{date_str}' to '{normalized_date}'.")
            return normalized_date
        else:
            logging.warning(f"Could not normalize delivery date: unknown month abbreviation '{month_abbr}' in '{date_str}'.")
    else:
        if not numeric_match:
             # Just verify it's not a generic 'N/A' before warning
             if "n/a" not in clean_str and "request" not in clean_str:
                 logging.warning(f"Could not parse delivery date format: '{date_str}'. Using raw string.")

    # Fallback: Return the raw string if no date pattern matched (e.g. "Q4 2025")
    return date_str


def get_enriched_amenities_from_list(amenity_list: list) -> str | None:
    """
    Takes a list of amenities and uses OpenRouter LLM to add synonyms and translations.
    """
    if not amenity_list:
        logging.info("Input amenity_list is empty. Skipping enrichment.")
        return ""

    from lib.llm_utils import call_llm_with_retry

    prompt = f"""
    You are an expert real estate data analyst. Your task is to take a list of amenities and generate a comprehensive, comma-separated string for a search feature.

    For each amenity in the provided list, please add common English synonyms and its Spanish translation.

    **Instructions:**
    1.  Process the following Python list of amenities.
    2.  For each amenity, provide relevant synonyms and Spanish translations.
    3.  Combine everything into a SINGLE string, with each term separated by a comma.
    4.  Do NOT include any introductory text, labels, or formatting like bullet points or JSON. Only the comma-separated values.

    **Example:**
    If the input list is `['Swimming Pool', 'Gym', '24/7 Security']`, a good output would be:
    "Swimming Pool, Pool, Alberca, Piscina, Gym, Fitness Center, Gimnasio, 24/7 Security, Constant Vigilance, Seguridad 24/7"

    **Amenity List to Process:**
    {amenity_list}
    """
    try:
        logging.info(f"Sending request to OpenRouter to enrich amenities: {amenity_list}")
        result = call_llm_with_retry(prompt=prompt, max_tokens=1024, json_mode=False)
        if result:
            enriched = result.strip().replace('\n', ', ')
            logging.info("Successfully generated enriched amenities list.")
            return enriched
        return None
    except Exception as e:
        logging.error(f"Error during amenity enrichment: {e}")
        return None


def verify_webflow_item_id(session: requests.Session, collection_id: str, item_id: str) -> bool:
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    try:
        response = session.get(url)
        if response.status_code == 200:
            # +++ START FIX +++
            data = response.json()
            # Check if the item is archived or draft
            is_archived = data.get('fieldData', {}).get('_archived', False) or data.get('isArchived', False)
            is_draft = data.get('fieldData', {}).get('_draft', False) or data.get('isDraft', False)
            
            if is_archived or is_draft:
                logging.warning(f"  - Skipping item {item_id}: Item is Archived or Draft.")
                return False
            # +++ END FIX +++
            
            return True
        elif response.status_code == 404:
            logging.warning(f"  - Stale ID detected: Item {item_id} exists in Qdrant but was not found in Webflow (404).")
            return False
        else:
            logging.warning(f"  - Could not verify item {item_id}: Webflow returned status {response.status_code}")
            return False
    except requests.RequestException:
        return False


def verify_collection_exists(session: requests.Session, collection_id: str, collection_name: str) -> bool:
    """
    Verifies that a Webflow collection exists by making a GET request.
    """
    if not collection_id:
        logging.error(f"Verification failed: Collection ID for '{collection_name}' is missing from environment variables.")
        return False
        
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}"
    logging.info(f"Verifying existence of '{collection_name}' collection (ID: {collection_id})...")
    try:
        response = session.get(url)
        response.raise_for_status()
        logging.info(f"  - SUCCESS: Collection '{collection_name}' found.")
        return True
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            logging.error(f"  - FATAL ERROR: Collection '{collection_name}' with ID '{collection_id}' was not found (404).")
            logging.error("  - Please verify this Collection ID in your .env file is correct.")
        else:
            logging.error(f"  - FATAL ERROR: An HTTP error occurred while verifying '{collection_name}': {e}")
        return False
    except Exception as e:
        logging.error(f"  - FATAL ERROR: An unexpected error occurred during verification: {e}")
        return False




def find_related_property_ids(qc: QdrantClient, source_dev_name: str, session: requests.Session, collection_id: str) -> list[str]:
    """
    Finds 5 similar properties. 
    UPDATED: It now verifies that the ID actually exists in Webflow before returning it
    to prevent 400 Validation Errors.
    """
    logging.info(f"Finding related properties for '{source_dev_name}'...")
    
    MAX_RELATED_PROPERTIES = 5
    CANDIDATE_SEARCH_LIMIT = 25 

    try:
        # 1. Get the vector for the source property
        source_points, _ = qc.scroll(
            collection_name=RIVIERA_MAYA_REAI_COLLECTION,
            scroll_filter=models.Filter(must=[
                models.FieldCondition(key="development_name", match=models.MatchValue(value=source_dev_name))
            ]),
            limit=1,
            with_vectors=True
        )
        if not source_points or not source_points[0].vector:
            logging.warning(f"  - Could not find a vector for '{source_dev_name}'. Skipping related properties search.")
            return []

        source_vector = source_points[0].vector

        # 2. Perform a similarity search
        # Use query_points() instead of search() for Qdrant 1.15.5 compatibility
        search_response = qc.query_points(
            collection_name=RIVIERA_MAYA_REAI_COLLECTION,
            query=source_vector,
            limit=CANDIDATE_SEARCH_LIMIT,
            with_payload=True
        )
        search_results = search_response.points

        candidate_dev_names = [
            hit.payload.get("development_name")
            for hit in search_results
            if hit.payload and hit.payload.get("development_name") != source_dev_name
        ]

        if not candidate_dev_names:
            return []

        # 3. Check local Qdrant 'seo_optimized_listings' to get potential IDs
        validated_points, _ = qc.scroll(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            scroll_filter=models.Filter(must=[
                models.FieldCondition(key="development_name", match=models.MatchAny(any=candidate_dev_names)),
                models.FieldCondition(key=WEBFLOW_ID_PAYLOAD_KEY, is_null=False)
            ]),
            limit=len(candidate_dev_names),
            with_payload=True
        )

        valid_properties_map = {
            point.payload.get("development_name"): point.payload.get(WEBFLOW_ID_PAYLOAD_KEY)
            for point in validated_points
            if point.payload.get("development_name") and point.payload.get(WEBFLOW_ID_PAYLOAD_KEY)
        }

        if not valid_properties_map:
            return []

        # 4. Filter and VERIFY against Webflow
        final_related_ids = []
        for hit in search_results:
            dev_name = hit.payload.get("development_name")
            
            # Check if we have a candidate ID from Qdrant
            if dev_name in valid_properties_map:
                candidate_id = valid_properties_map[dev_name]
                
                # *** LIVE VERIFICATION CHECK ***
                # We assume the ID is valid, but we double-check with Webflow to ensure it wasn't deleted.
                if verify_webflow_item_id(session, collection_id, candidate_id):
                    final_related_ids.append(candidate_id)
                else:
                    logging.info(f"  - Skipping '{dev_name}' (ID: {candidate_id}): ID invalid or deleted from Webflow.")

                if len(final_related_ids) >= MAX_RELATED_PROPERTIES:
                    break 

        logging.info(f"  - Successfully identified {len(final_related_ids)} verified related properties.")
        return final_related_ids

    except Exception as e:
        logging.error(f"  - An error occurred during the related properties search: {e}", exc_info=True)
        return []



def get_image_dimensions(url: str, session: requests.Session) -> tuple[int, int] | None:
    """
    Fetches the dimensions of an image from a URL by downloading the full image.
    This version is more robust for formats like WebP.
    """
    try:
        response = session.get(url, timeout=10)
        response.raise_for_status()
        with Image.open(io.BytesIO(response.content)) as img:
            return img.size
    except requests.RequestException as e:
        logging.warning(f"Could not fetch image for dimension check: {url} (Error: {e})")
        return None
    except Exception as e:
        logging.warning(f"Could not determine dimensions for {url}: {e}")
        return None

# +++ START: MODIFIED FUNCTION TO INCLUDE SLIDER FALLBACK LOGIC +++
def select_images_from_data(images_data: list[dict], num_square: int, num_slider: int, session: requests.Session) -> tuple[dict | None, list[dict], list[dict]]:
    """
    Selects images with an intelligent, tiered priority system for the thumbnail.
    This version uses robust, case-insensitive substring matching to correctly identify
    image categories based on descriptive tags.
    """
    logging.info("Selecting images with new intelligent priority: Thumbnail -> Square -> Slider...")

    # --- Step 1: Define the rules for thumbnail selection (as lowercase keywords) ---
    HIGH_PRIORITY_KEYWORDS = [
        'architecture', 'building', 'facade', 'exterior', 'pool', 
        'rooftop', 'lounge', 'lobby', 'living room', 'kitchen', 'open-concept'
    ]
    MEDIUM_PRIORITY_KEYWORDS = [
        'bedroom', 'balcony', 'terrace', 'dining room', 'patio', 'courtyard'
    ]
    NEGATIVE_KEYWORDS = [
        'toilet', 'bathroom', 'shower', 'faucet', 'close-up', 'hallway', 
        'utility room', 'laundry', 'skylight', 'closet'
    ]

    # --- Step 2: Filter out all low-quality or irrelevant images ---
    BASE_NEGATIVE_KEYWORDS = {'price list', 'construction', 'floor plan', 'document', 'text', 'screenshot'}
    filtered_images = [
        data for data in images_data
        if data.get('srcset', {}).get('default')
        and data.get('quality_score', 0) >= 40
        and not BASE_NEGATIVE_KEYWORDS.intersection(set(data.get('tags', [])))
    ]

    # --- Step 3: Categorize images by aspect ratio ---
    wide_images, other_images = [], []
    logging.info(f"Analyzing dimensions for {len(filtered_images)} candidate images...")
    for image_data in filtered_images:
        url = image_data['srcset']['default']
        dimensions = get_image_dimensions(url, session)
        if dimensions and dimensions[1] > 0:
            aspect_ratio = dimensions[0] / dimensions[1]
            if aspect_ratio > 1.2: wide_images.append(image_data)
            else: other_images.append(image_data)
        else:
            other_images.append(image_data)

    # Sort all images by quality once, to be used throughout
    wide_images.sort(key=lambda x: x.get('quality_score', 0), reverse=True)
    other_images.sort(key=lambda x: x.get('quality_score', 0), reverse=True)
    combined_pool = sorted(filtered_images, key=lambda x: x.get('quality_score', 0), reverse=True)
    
    if not combined_pool:
        logging.error("No suitable images found after filtering.")
        return None, [], []

    used_image_urls = set()

    # --- Step 4: Intelligent Thumbnail Selection (PRIORITY 1) ---
    thumbnail_image = None
    
    # 4.1: Helper function for robust substring matching
    def has_matching_tag(image_tags, keywords_to_check):
        # Checks if any keyword is a substring of any tag, case-insensitively.
        for tag in image_tags:
            for keyword in keywords_to_check:
                if keyword in tag.lower():
                    return True
        return False

    # 4.2: Create a "safe" pool of candidates by removing negative images
    thumbnail_candidates = [
        img for img in combined_pool 
        if not has_matching_tag(img.get('tags', []), NEGATIVE_KEYWORDS)
    ]

    # 4.3: Search for the best image in tiers from the safe pool
    if thumbnail_candidates:
        logging.info(f"Searching for best thumbnail from {len(thumbnail_candidates)} safe candidates...")
        # Tier 1: High Priority
        for img in thumbnail_candidates:
            if has_matching_tag(img.get('tags', []), HIGH_PRIORITY_KEYWORDS):
                thumbnail_image = img
                logging.info(f"  - Found high-priority thumbnail (tags: {img.get('tags', [])})")
                break
        
        # Tier 2: Medium Priority (if no high-priority found)
        if not thumbnail_image:
            for img in thumbnail_candidates:
                if has_matching_tag(img.get('tags', []), MEDIUM_PRIORITY_KEYWORDS):
                    thumbnail_image = img
                    logging.info(f"  - Found medium-priority thumbnail (tags: {img.get('tags', [])})")
                    break
        
        # Tier 3: Safe Fallback (if still no priority image found)
        if not thumbnail_image:
            thumbnail_image = thumbnail_candidates[0]
            logging.info("  - No priority tags found. Using highest-quality safe image as fallback.")
    
    if thumbnail_image:
        used_image_urls.add(thumbnail_image['srcset']['default'])
        logging.info(f"Selected thumbnail: {thumbnail_image['srcset']['default']}")
    else:
        # Final fallback if negative filter removed all images
        if combined_pool:
            thumbnail_image = combined_pool[0]
            used_image_urls.add(thumbnail_image['srcset']['default'])
            logging.warning("No safe thumbnail candidates found after filtering. Falling back to the absolute best quality image.")
        else:
            logging.error("No images available to select for a thumbnail.")

    # --- Step 5: Select Square Images (PRIORITY 2) ---
    square_candidates = [img for img in combined_pool if img['srcset']['default'] not in used_image_urls]
    square_images = square_candidates[:num_square]
    for img in square_images:
        used_image_urls.add(img['srcset']['default'])
    logging.info(f"Selected {len(square_images)} images to fill the main listing's square image slots.")

    # --- Step 6: Select Slider Images (PRIORITY 3 with Fallback) ---
    slider_images = [img for img in wide_images if img['srcset']['default'] not in used_image_urls]
    logging.info(f"Initially found {len(slider_images)} unused wide images for the slider.")
    
    for img in slider_images:
        used_image_urls.add(img['srcset']['default'])

    if len(slider_images) < num_slider:
        num_needed = num_slider - len(slider_images)
        logging.info(f"Slider is not full. Looking for {num_needed} fallback images.")
        
        fallback_candidates = [img for img in combined_pool if img['srcset']['default'] not in used_image_urls]
        slider_images.extend(fallback_candidates[:num_needed])
        logging.info(f"Added {len(fallback_candidates[:num_needed])} fallback images to the slider.")

    slider_images = slider_images[:num_slider]
    
    logging.info(f"Final selection: {len(slider_images)} images for the slider gallery.")
    
    return thumbnail_image, square_images, slider_images

# +++ END: MODIFIED FUNCTION +++


def get_webflow_field_details_map(collection_id: str, api_key: str) -> dict | None:
    url, headers = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}", {"accept": "application/json", "authorization": f"Bearer {api_key}"}
    try:
        response = requests.get(url, headers=headers); response.raise_for_status()
        # The crucial addition here is `'validations': f.get('validations', {})`
        return {f['displayName']: {'id': f['id'], 'slug': f['slug'], 'type': f['type'], 'validations': f.get('validations', {})} for f in response.json().get('fields',[])}
    except Exception as e: 
        logging.error(f"FATAL: Could not fetch Webflow schema: {e}")
        return None


def create_center_cropped_thumbnail_on_disk(source_url: str, dev_name: str, size: int = 400) -> str | None:
    try:
        logging.info(f"Downloading {source_url} to create thumbnail...")
        response = requests.get(source_url, timeout=15)
        response.raise_for_status()
        image_content = response.content
        dev_path_str = slugify(dev_name)
        target_dir = Path(WEB_SERVER_IMAGE_PATH) / dev_path_str
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = os.path.basename(urlparse(source_url).path)
        thumb_stem = re.sub(r'[^a-zA-Z0-9\-\.]+', '', Path(filename).stem)
        # --- MODIFIED: Changed file extension to .webp ---
        thumb_filename = f"{thumb_stem}_{size}px_thumb.webp"
        thumb_path = target_dir / thumb_filename
        with Image.open(io.BytesIO(image_content)) as img:
            img = img.convert('RGB')
            w, h = img.size
            if h == 0: return None # Avoid division by zero
            img = img.resize((int(w * size / h), size) if w > h else (size, int(h * size / w)), Image.Resampling.LANCZOS)
            l, t = (img.width - size) / 2, (img.height - size) / 2
            # --- MODIFIED: Changed format to 'WEBP' and adjusted quality ---
            img.crop((l, t, l + size, t + size)).save(thumb_path, format='WEBP', quality=85)
        return f"{WEB_SERVER_BASE_URL}/{dev_path_str}/{thumb_filename}"
    except requests.RequestException as e:
        logging.error(f"Failed to download image {source_url} for thumbnail creation: {e}")
        return None
    except Exception as e:
        logging.error(f"Failed to process and create thumbnail for {source_url}: {e}", exc_info=True)
        return None

def create_center_cropped_slider_image(source_url: str, dev_name: str, target_aspect_ratio: float = 16/9, width: int = 1920) -> str | None:
    """
    Downloads a wide image, performs a center crop to a specified aspect ratio,
    resizes it, and saves it to the web server in WebP format.
    """
    try:
        logging.info(f"Downloading {source_url} to create center-cropped slider image...")
        response = requests.get(source_url, timeout=15)
        response.raise_for_status()
        image_content = response.content

        dev_path_str = slugify(dev_name)
        target_dir = Path(WEB_SERVER_IMAGE_PATH) / dev_path_str
        target_dir.mkdir(parents=True, exist_ok=True)

        filename = os.path.basename(urlparse(source_url).path)
        slider_stem = re.sub(r'[^a-zA-Z0-9\-\.]+', '', Path(filename).stem)
        # --- MODIFIED: Changed file extension to .webp ---
        slider_filename = f"{slider_stem}_{width}px_slider.webp"
        slider_path = target_dir / slider_filename

        with Image.open(io.BytesIO(image_content)) as img:
            img = img.convert('RGB')
            original_w, original_h = img.size
            original_aspect = original_w / original_h

            if original_aspect > target_aspect_ratio:
                # Image is wider than target: crop width
                new_h = original_h
                new_w = int(target_aspect_ratio * new_h)
                left = (original_w - new_w) / 2
                top = 0
                right = left + new_w
                bottom = new_h
            else:
                # Image is taller than target: crop height
                new_w = original_w
                new_h = int(new_w / target_aspect_ratio)
                left = 0
                top = (original_h - new_h) / 2
                right = new_w
                bottom = top + new_h

            cropped_img = img.crop((left, top, right, bottom))

            # Resize to the desired width, maintaining aspect ratio
            final_h = int(width / target_aspect_ratio)
            resized_img = cropped_img.resize((width, final_h), Image.Resampling.LANCZOS)

            # --- MODIFIED: Changed format to 'WEBP' and adjusted quality ---
            resized_img.save(slider_path, format='WEBP', quality=90)

        return f"{WEB_SERVER_BASE_URL}/{dev_path_str}/{slider_filename}"
    except requests.RequestException as e:
        logging.error(f"Failed to download image {source_url} for slider creation: {e}")
        return None
    except Exception as e:
        logging.error(f"Failed to process and create slider image for {source_url}: {e}", exc_info=True)
        return None


def get_webflow_item_id_by_field(collection_id: str, field_slug: str, value: str, session: requests.Session) -> str | None:
    cache_key = f"{collection_id}:{value.lower()}"
    if item_id := item_id_cache.get(cache_key): return item_id
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"
    offset = 0
    while True:
        try:
            response = session.get(url, params={'offset': offset}); response.raise_for_status()
            data = response.json()
            for item in data.get('items', []):
                if item.get('fieldData', {}).get(field_slug, '').lower() == value.lower():
                    item_id = item['id']; item_id_cache[cache_key] = item_id; return item_id
            if not (pagination := data.get('pagination')) or pagination['total'] <= offset + len(data['items']): break
            offset += len(data['items'])
        except Exception as e: logging.error(f"Error fetching item ID for '{value}': {e}"); return None
    return None

def get_webflow_item_ids_by_field_list(coll_id: str, slug: str, values: list[str], session: requests.Session) -> list[str]:
    return [item_id for v in values if (item_id := get_webflow_item_id_by_field(coll_id, slug, str(v), session))]

def clean_and_convert_price(price_value) -> float | None:
    try: return float(re.sub(r'[^\d\.]', '', str(price_value)).strip())
    except (ValueError, TypeError): return None


def get_market_stat_value(field_label: str, market_stats) -> object:
    """Read the value used by a Webflow field from the nested market stats."""
    if field_label not in {"Investment Tag", "Delta Perc"}:
        return None

    if isinstance(market_stats, str):
        try:
            market_stats = json.loads(market_stats)
        except (TypeError, ValueError):
            return None

    if not isinstance(market_stats, dict):
        return None

    metric_key = "primary_category" if field_label == "Investment Tag" else "delta_pct"
    return market_stats.get(metric_key)


def convert_webflow_number(value, field_label: str) -> float | None:
    """Convert a Webflow Number value without stripping a signed Delta Perc."""
    if field_label == "Delta Perc":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return clean_and_convert_price(value)


def get_validated_images_data(images_data: list[dict]) -> list[dict]:
    logging.info(f"Starting strict pre-validation for {len(images_data)} images...")
    valid_images_data = []
    # Using a session that will be created with retries in main()
    with requests.Session() as s:
        for data in images_data:
            url = data.get('srcset', {}).get('default')
            if not url or not isinstance(url, str): continue
            try:
                r = s.head(url, timeout=5, allow_redirects=True)
                if r.status_code == 200 and r.headers.get('Content-Type', '').startswith('image/'):
                    valid_images_data.append(data)
                else:
                    logging.warning(f"Excluding URL (Status: {r.status_code}, Type: {r.headers.get('Content-Type', '')}): {url}")
            except requests.RequestException as e:
                logging.warning(f"Excluding inaccessible image: {url} (Error: {e})")
    logging.info(f"Pre-validation complete. {len(valid_images_data)}/{len(images_data)} images are valid.")
    return valid_images_data

# +++ START: MODIFIED FUNCTION TO FIX DELETION ERROR +++
def delete_webflow_items(session: requests.Session, item_ids: list[str], collection_id: str):
    """
    Deletes a list of items from a specified Webflow collection using a more robust data-sending method.
    """
    if not item_ids:
        logging.info("No surplus items to delete.")
        return

    logging.info(f"Preparing to delete {len(item_ids)} surplus items from collection {collection_id}...")
    delete_url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"

    batch_size = 100
    for i in range(0, len(item_ids), batch_size):
        batch_ids = item_ids[i:i + batch_size]
        try:
            # CORRECTED: Changed payload key from "itemIds" to "items" to match API error log.
            payload = {"items": batch_ids}
            # Manually dump to string and pass via 'data' param for robustness
            res = session.delete(delete_url, data=json.dumps(payload))
            res.raise_for_status()
            logging.info(f"Successfully deleted batch of {len(batch_ids)} surplus items.")
        except requests.exceptions.HTTPError as e:
            error_text = "No response text available."
            if e.response is not None:
                try:
                    error_text = e.response.json()
                except json.JSONDecodeError:
                    error_text = e.response.text
            logging.error(f"Failed to delete a batch of surplus items. Reason: {error_text}")
# +++ END: MODIFIED FUNCTION +++


def sync_price_item_for_listing(session: requests.Session, dev_name: str, parent_listing_payload: dict,
                                prices_collection_id: str, price_field_details: dict,
                                existing_price_item_id: str | None, cms_locale_ids: list = None) -> str | None:
    logging.info(f"Syncing price data for '{dev_name}'...")
    field_data = {"name": f"{dev_name} - Price Data", "_archived": False, "_draft": False}

    for w_label, w_info in price_field_details.items():
        payload_key = w_label.lower().replace(" ", "_")
        if (value := parent_listing_payload.get(payload_key)) is not None:
            slug = w_info['slug']
            field_type = w_info['type']
            if field_type == 'Number':
                if (cleaned_value := clean_and_convert_price(value)) is not None: field_data[slug] = cleaned_value
            elif field_type in ['PlainText', 'RichText']: field_data[slug] = str(value)

    if len(field_data) <= 3: return existing_price_item_id

    try:
        if existing_price_item_id:
            url = f"{WEBFLOW_API_BASE_URL}/collections/{prices_collection_id}/items/{existing_price_item_id}"
            
            # --- CRITICAL FIX: Loop through ALL locales to keep data synced on updates ---
            locales_to_patch = cms_locale_ids if cms_locale_ids else [None]
            for loc_id in locales_to_patch:
                patch_payload = {"isArchived": False, "isDraft": False, "fieldData": field_data}
                if loc_id: patch_payload["cmsLocaleId"] = loc_id
                
                res = session.patch(url, json=patch_payload)
                if res.status_code == 404 and loc_id == locales_to_patch[0]:
                    existing_price_item_id = None
                    break # Item doesn't exist, break loop and let it recreate
                elif res.status_code != 404:
                    res.raise_for_status()
                    
            if existing_price_item_id:
                return existing_price_item_id

        if not existing_price_item_id:
            create_payload = {"isArchived": False, "isDraft": False, "fieldData": field_data}
            if cms_locale_ids: create_payload["cmsLocaleIds"] = cms_locale_ids
            url = f"{WEBFLOW_API_BASE_URL}/collections/{prices_collection_id}/items/bulk"
            res = session.post(url, json=create_payload)
            res.raise_for_status()
            resp_json = res.json()
            return resp_json["items"][0]["id"] if "items" in resp_json else resp_json.get("id")

    except requests.exceptions.HTTPError as e:
        logging.error(f"  - FAILED to sync price item. Reason: {e.response.text if e.response else e}")
        return None
    return existing_price_item_id


def publish_webflow_items(session: requests.Session, item_ids: list[str], collection_id: str):
    """
    Publishes a list of items for a specified Webflow collection with enhanced logging and safety checks.
    """
    if not item_ids:
        logging.info(f"No items to publish for collection with ID ending in '...{collection_id[-6:]}'.")
        return

    if not collection_id or not isinstance(collection_id, str):
        logging.error(f"FATAL: Attempted to publish {len(item_ids)} items but the Collection ID was missing or invalid.")
        # We stop the process here to prevent a guaranteed error.
        raise ValueError("Invalid or missing collection_id passed to publish_webflow_items.")

    logging.info(f"Preparing to publish {len(item_ids)} items for collection ID: '{collection_id}'...")
    publish_url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/publish"

    batch_size = 100
    for i in range(0, len(item_ids), batch_size):
        batch_ids = item_ids[i:i + batch_size]
        try:
            # The payload key for the v2 publish endpoint is "itemIds"
            payload = {"itemIds": batch_ids}
            res = session.post(publish_url, json=payload)
            res.raise_for_status()
            logging.info(f"  - Successfully published batch of {len(batch_ids)} items.")
        except requests.exceptions.HTTPError as e:
            # Provide detailed error logging including the URL and Collection ID that failed
            logging.error(f"Failed to publish a batch of items for collection '{collection_id}'. URL: {publish_url}")
            if e.response is not None:
                try:
                    error_text = e.response.json()
                except json.JSONDecodeError:
                    error_text = e.response.text
                logging.error(f"  - API Response ({e.response.status_code}): {error_text}")
            # Re-raise the exception to stop the script, as this is a critical failure.
            raise e



def main(args):
    logging.info(f"--- Starting Webflow Synchronizer ---")
    
    WEBFLOW_PRICES_COLLECTION_ID = os.getenv("WEBFLOW_PRICES_COLLECTION_ID")
    WEBFLOW_DOCS_COLLECTION_ID = os.getenv("WEBFLOW_DOCS_COLLECTION_ID")
    WEBFLOW_LISTING_TYPES_COLLECTION_ID = os.getenv("WEBFLOW_LISTING_TYPES_COLLECTION_ID")

    if not all([QDRANT_URL, WEBFLOW_API_KEY, WEBFLOW_COLLECTION_ID, WEBFLOW_PRICES_COLLECTION_ID, WEBFLOW_DOCS_COLLECTION_ID, WEBFLOW_LISTING_TYPES_COLLECTION_ID]):
        logging.error("Missing one or more critical environment variables (check WEBFLOW_LISTING_TYPES_COLLECTION_ID). Please check your .env file.")
        return

    # Create a session that automatically retries on transient errors
    session = create_session_with_retries()
    session.headers.update({"accept": "application/json", "authorization": f"Bearer {WEBFLOW_API_KEY}", "content-type": "application/json"})

    cms_locale_ids = get_locales_automatically(session, WEBFLOW_COLLECTION_ID)

    if not verify_collection_exists(session, WEBFLOW_COLLECTION_ID, "Property Listings"): return
    if not verify_collection_exists(session, WEBFLOW_PRICES_COLLECTION_ID, "Prices"): return
    if not verify_collection_exists(session, WEBFLOW_DOCS_COLLECTION_ID, "Listing Documentation"): return
    if not verify_collection_exists(session, WEBFLOW_LISTING_TYPES_COLLECTION_ID, "Listing Types"): return

    listings_field_details = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    price_field_details = get_webflow_field_details_map(WEBFLOW_PRICES_COLLECTION_ID, WEBFLOW_API_KEY)
    docs_field_details = get_webflow_field_details_map(WEBFLOW_DOCS_COLLECTION_ID, WEBFLOW_API_KEY)

    if not all([listings_field_details, price_field_details, docs_field_details]):
        logging.error("Failed to fetch one or more collection schemas. Exiting.")
        return

    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    current_date_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00.000Z")
    q_filter = None
    if args.development:
        logging.info(f"Filtering for development: '{args.development}'.")
        q_filter = models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development))])
    
    points, _ = qc.scroll(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, scroll_filter=q_filter, limit=args.limit or 1000, with_payload=True)
    if not points: logging.info("No listings found to synchronize."); return

    success, failed = 0, 0
    for point in points:
        dev_name = point.payload.get("development_name", "Unknown")
        webflow_id = point.payload.get(WEBFLOW_ID_PAYLOAD_KEY)
        logging.info(f"\n--- Processing: {dev_name} (Webflow ID: {webflow_id or 'New'}) ---")
        
        try:
            payload = {}
            if secondary_data_result_list := qc.scroll(collection_name=RIVIERA_MAYA_REAI_COLLECTION, scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))]), limit=1, with_payload=True)[0]:
                if secondary_data_result_list:
                    payload = secondary_data_result_list[0].payload

            payload.update(point.payload)
            field_data = {"_archived": False, "_draft": False}
            
            # Process residence images for the main gallery and amenity images separately
            # so the amenity slider doesn't end up with 0 images.
            residence_images = payload.get("images", []) or []
            amenity_images = payload.get("amenity_showcase_images", []) or []

            residence_validated = get_validated_images_data(residence_images)
            amenity_validated = get_validated_images_data(amenity_images)

            # If not enough residence images, supplement from amenity pool for the main gallery
            if len(residence_validated) < 7:
                needed = 7 - len(residence_validated)
                logging.info(f"Only {len(residence_validated)} residence images, supplementing with {needed} amenity images for gallery.")
                residence_validated.extend(amenity_validated[:needed])
                amenity_validated = amenity_validated[needed:]

            if len(residence_validated) < 7:
                raise Exception(f"Skipping: Not enough valid images found ({len(residence_validated)} < 7)")
            
            thumb_data, square_data_list, slider_data_list = select_images_from_data(residence_validated, NUM_SQUARE_IMAGES, MAX_SLIDER_IMAGES, session)
            
            if thumb_data:
                if thumb_img_info := listings_field_details.get(THUMBNAIL_FIELD_LABEL):
                    source_thumb_url = thumb_data.get('srcset', {}).get('default')
                    alt_text = thumb_data.get('alt_text', f"{dev_name} thumbnail image")

                    if source_thumb_url:
                        logging.info("Processing source thumbnail to create a standardized 400x400 version...")
                        processed_thumb_url = create_center_cropped_thumbnail_on_disk(source_thumb_url, dev_name)
                        final_url = processed_thumb_url if processed_thumb_url else source_thumb_url
                        if not processed_thumb_url:
                            logging.warning(f"Could not create standardized thumbnail. Falling back to original URL: {source_thumb_url}")
                        field_data[thumb_img_info['slug']] = {"url": final_url, "alt": alt_text}
                        logging.info(f"Using thumbnail: {final_url} with alt text.")

            for i in range(NUM_SQUARE_IMAGES):
                image_label = f"{SQUARE_IMAGE_FIELD_BASENAME} {i + 1}"
                if img_info := listings_field_details.get(image_label):
                    if i < len(square_data_list):
                        image_data = square_data_list[i]
                        url = image_data.get('srcset', {}).get('default')
                        alt_text = image_data.get('alt_text', f"{dev_name} gallery image {i+1}")
                        if url:
                            field_data[img_info['slug']] = {"url": url, "alt": alt_text}
                    else:
                        field_data[img_info['slug']] = None 

            if slider_images_info := listings_field_details.get(SLIDER_IMAGES_FIELD_LABEL):
                slider_images_payload =[]
                logging.info(f"Processing {len(slider_data_list)} images for the '{SLIDER_IMAGES_FIELD_LABEL}' multi-image field...")
                for i, image_data in enumerate(slider_data_list):
                    source_url = image_data.get('srcset', {}).get('default')
                    if not source_url: continue
                    processed_url = create_center_cropped_slider_image(source_url, dev_name)
                    if not processed_url:
                        logging.warning(f"Skipping slider image {i+1} as processing failed for URL: {source_url}")
                        continue
                    alt_text = image_data.get('alt_text', f"{dev_name} slider image {i+1}")
                    slider_images_payload.append({"url": processed_url, "alt": alt_text})
                
                field_data[slider_images_info['slug']] = slider_images_payload
                logging.info(f"Added {len(slider_images_payload)} processed images to the main listing payload.")
            else:
                logging.warning(f"Could not find the '{SLIDER_IMAGES_FIELD_LABEL}' field. Skipping slider images.")
            
            AMENITY_SLIDER_FIELD_LABEL = "Amenity Slider"
            if amenity_slider_info := listings_field_details.get(AMENITY_SLIDER_FIELD_LABEL):
                # Use amenity images directly (they were kept separate from residence images)
                amenity_images_to_sync = amenity_validated
                amenity_slider_payload =[]
                logging.info(f"Processing {len(amenity_images_to_sync)} images for the '{AMENITY_SLIDER_FIELD_LABEL}' multi-image field...")
                for i, image_data in enumerate(amenity_images_to_sync):
                    url = image_data.get('url') or image_data.get('srcset', {}).get('default')
                    if not url: continue
                    alt_text = image_data.get('alt_text', f"{dev_name} amenity image {i+1}")
                    amenity_slider_payload.append({"url": url, "alt": alt_text})
                field_data[amenity_slider_info['slug']] = amenity_slider_payload
                logging.info(f"Added {len(amenity_slider_payload)} amenity images to the main listing payload.")
            else:
                logging.warning(f"Could not find the '{AMENITY_SLIDER_FIELD_LABEL}' field. Skipping amenity slider images.")

            handled_payload_keys = set()
            handled_payload_keys.add("amenity_showcase_images")

            if pub_date_info := listings_field_details.get("publication_date"): field_data[pub_date_info['slug']] = current_date_iso
            if fin_plans_info := listings_field_details.get("financing_plans"):
                field_data[fin_plans_info['slug']] = bool(payload.get("financing_plans")); handled_payload_keys.add("financing_plans")

            if video_info := listings_field_details.get("video_tour_url"):
                if video_url := payload.get("video_tour_url"):
                    field_data[video_info['slug']] = video_url
                    logging.info(f"Added video tour URL: {video_url}")
            handled_payload_keys.add("video_tour_url")

            # --- Explicitly sync the inventory table (residences_html) ---
            if residences_info := listings_field_details.get("residences_html"):
                if table_html := payload.get("residences_html"):
                    field_data[residences_info['slug']] = table_html
                    logging.info(f"Added residences_html ({len(table_html)} chars)")
                elif table_html := payload.get("inventory_table_html"):
                    field_data[residences_info['slug']] = table_html
                    logging.info(f"Added inventory_table_html as residences_html ({len(table_html)} chars)")
            handled_payload_keys.add("residences_html")
            
            for q_key, w_label, coll_id, is_multi in[
                ("city", "city", WEBFLOW_CITIES_COLLECTION_ID, False),
                ("property_type", "Property Type", WEBFLOW_PROPERTY_TYPES_COLLECTION_ID, False),
                ("listing_type", "Listing Type", WEBFLOW_LISTING_TYPES_COLLECTION_ID, False),
                ("available_property_types", "Available Property Types", WEBFLOW_PROPERTY_TYPES_COLLECTION_ID, True),
                ("bedrooms", "Bedrooms", WEBFLOW_BEDROOMS_COLLECTION_ID, True)
            ]:
                handled_payload_keys.add(q_key)
                if (value := payload.get(q_key)) and (info := listings_field_details.get(w_label)):
                    values = value if isinstance(value, list) else [value]
                    if q_key == "bedrooms":
                        string_values =[str(int(v)) for v in values]
                        logging.info(f"Converted numeric bedrooms {values} to string names for lookup: {string_values}")
                        values = string_values
                    if item_ids := get_webflow_item_ids_by_field_list(coll_id, "name", values, session):
                        field_data[info['slug']] = item_ids if is_multi else item_ids[0]

            if rel_props_info := listings_field_details.get("Related properties"):
                if related_ids := find_related_property_ids(qc, dev_name, session, WEBFLOW_COLLECTION_ID):
                    field_data[rel_props_info['slug']] = related_ids
                handled_payload_keys.add("related_properties")           

            if amen_info := listings_field_details.get("Amenities Search Text"):
                if amen_list := payload.get("amenities_list"):
                    if enriched_text := get_enriched_amenities_from_list(amen_list): field_data[amen_info['slug']] = enriched_text
                handled_payload_keys.add("amenities_list")
            
            field_data["name"] = dev_name

            city_name = payload.get("city")
            if city_name and isinstance(city_name, str):
                new_slug = f"{slugify(dev_name)}-{slugify(city_name)}"
                field_data["slug"] = new_slug
                logging.info(f"Generated SEO-optimized slug: '{new_slug}'")
            else:
                field_data["slug"] = slugify(dev_name)
                logging.warning(f"City name not found for '{dev_name}'. Falling back to default slug.")

            if price_min_info := listings_field_details.get("default_price_min"):
                if (price_val := payload.get("q_price_usd_min")) and (cleaned_price := clean_and_convert_price(price_val)) is not None:
                    field_data[price_min_info['slug']] = cleaned_price
            if price_max_info := listings_field_details.get("default_price_max"):
                if (price_val := payload.get("q_price_usd_max")) and (cleaned_price := clean_and_convert_price(price_val)) is not None:
                    field_data[price_max_info['slug']] = cleaned_price
            handled_payload_keys.update(["q_price_usd_min", "q_price_usd_max"])

            if delivery_info := listings_field_details.get("delivery_date"):
                if delivery_str := payload.get("delivery"):
                    field_data[delivery_info['slug']] = normalize_delivery_date(delivery_str)
            handled_payload_keys.add("delivery")

            
            for label, info in listings_field_details.items():
                payload_key = label.lower().replace(" ", "_")
                if "price" in payload_key or payload_key in handled_payload_keys or info['slug'] in field_data or info['type'] in [
                    'Set', 'Image', 'ItemRef', 'ItemRefSet', 'ImageRef', 'Video']:
                    continue
            
                # --- Explicitly map market metrics stored under Qdrant's market_stats ---
                if label in {"Investment Tag", "Delta Perc"}:
                    value = get_market_stat_value(label, payload.get("market_stats", {}))
                else:
                    value = payload.get(payload_key)
                # ----------------------------------------------------------------------------
            
                if value is None or value == "":
                    continue
            
                # Strip lists
                if isinstance(value, list):
                    if len(value) > 0:
                        value = value[0]
                    else:
                        continue
            
                field_type, slug = info['type'], info['slug']
            
                if field_type == 'Option':
                    options = info.get('validations', {}).get('options', [])
                    matched_id = None
                    clean_val = str(value).strip().lower()
            
                    for opt in options:
                        if opt.get('name', '').strip().lower() == clean_val:
                            matched_id = opt.get('id')
                            break
            
                    if matched_id:
                        field_data[slug] = matched_id
                        logging.info(f"✅ Mapped Option '{value}' to ID '{matched_id}' for field '{label}'")
                    else:
                        avail_opts = [o.get('name') for o in options]
                        logging.warning(
                            f"⚠️ Option mismatch: Qdrant sent '{value}', but Webflow '{label}' only accepts: {avail_opts}")
                        # Don't send the raw string to Webflow, it will break the ES locale update
            
                elif field_type == 'Number':
                    cleaned_value = convert_webflow_number(value, label)

                    if cleaned_value is not None:
                        field_data[slug] = cleaned_value
                    else:
                        logging.warning(f"Could not convert value '{value}' for Number field '{label}'. Skipping.")
                elif field_type not in ['Date']:
                    field_data[slug] = str(value)

            try:
                if not webflow_id:
                    create_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
                    create_payload = {
                        "isArchived": False,
                        "isDraft": False,
                        "fieldData": field_data
                    }
                    if cms_locale_ids:
                        create_payload["cmsLocaleIds"] = cms_locale_ids

                    res = session.post(create_url, json=create_payload)
                    res.raise_for_status()
                    response_data = res.json()
                    webflow_id = response_data["id"]
                else:
                    # --- UPDATE FIX: Loop over locales for main listing parity ---
                    locales_to_patch = cms_locale_ids if cms_locale_ids else [None]
                    for i, loc_id in enumerate(locales_to_patch):
                        update_payload = {
                            "isArchived": False,
                            "isDraft": False,
                            "fieldData": field_data
                        }
                        if loc_id: update_payload["cmsLocaleId"] = loc_id
                        
                        update_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{webflow_id}"
                        res = session.patch(update_url, json=update_payload)
                        res.raise_for_status()
                        
                        # Keep primary response data for reference checks below
                        if i == 0:
                            response_data = res.json()
            except requests.exceptions.HTTPError as e:
                if e.response.status_code == 404 and webflow_id:
                    logging.warning(f"Webflow item {webflow_id} not found (stale ID). "
                                    f"Falling back to create for '{dev_name}'.")
                    webflow_id = None
                    create_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items"
                    create_payload = {
                        "isArchived": False,
                        "isDraft": False,
                        "fieldData": field_data
                    }
                    if cms_locale_ids:
                        create_payload["cmsLocaleIds"] = cms_locale_ids
                    try:
                        res = session.post(create_url, json=create_payload)
                        res.raise_for_status()
                        response_data = res.json()
                        webflow_id = response_data["id"]
                        logging.info(f"Re-created '{dev_name}' as new Webflow item {webflow_id}.")
                    except requests.exceptions.HTTPError as e2:
                        logging.error(f"Fallback create also failed for '{dev_name}': {e2}")
                        raise e2
                else:
                    logging.error(f"HTTP Error syncing main listing. Status: {e.response.status_code}")
                    try:
                        error_details = e.response.json()
                        logging.error(f"Webflow API Error Details: {json.dumps(error_details, indent=2)}")
                    except json.JSONDecodeError:
                        logging.error(f"Webflow API Response Text: {e.response.text}")
                    raise e

            item_url = f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/{webflow_id}"
            logging.info(f"Main listing synced. Item ID: '{webflow_id}'")

            # --- FETCH RELIABLE EXISTING REFERENCES TO PREVENT DUPLICATES ---
            prices_ref_slug = listings_field_details.get("Prices", {}).get("slug")
            docs_ref_slug = listings_field_details.get("Listing Documentation", {}).get("slug")
            
            existing_price_id = None
            existing_doc_id = None
            
            try:
                check_res = session.get(item_url)
                if check_res.status_code == 200:
                    current_fields = check_res.json().get("fieldData", {})
                    existing_price_id = current_fields.get(prices_ref_slug)
                    existing_doc_id = current_fields.get(docs_ref_slug)
            except Exception as e:
                logging.warning(f"Could not fetch existing item to check references: {e}")

            # --- SYNC PRICE ITEM & MAP TO ALL LOCALES ---
            price_item_id = sync_price_item_for_listing(session, dev_name, payload, WEBFLOW_PRICES_COLLECTION_ID, price_field_details, existing_price_id, cms_locale_ids)
            if price_item_id:
                locales_to_patch = cms_locale_ids if cms_locale_ids else [None]
                for loc_id in locales_to_patch:
                    patch_payload = {
                        "isArchived": False,
                        "isDraft": False,
                        "fieldData": {prices_ref_slug: price_item_id}
                    }
                    if loc_id: patch_payload["cmsLocaleId"] = loc_id
                    try:
                        session.patch(item_url, json=patch_payload).raise_for_status()
                    except requests.exceptions.HTTPError as e:
                        logging.error(f"Failed to map Price ID for locale {loc_id}: {e.response.text}")

            # --- SYNC DOCS ITEM & MAP TO ALL LOCALES ---
            doc_item_id = sync_listing_documentation(session, dev_name, payload, WEBFLOW_DOCS_COLLECTION_ID, docs_field_details, existing_doc_id, cms_locale_ids)
            if doc_item_id:
                locales_to_patch = cms_locale_ids if cms_locale_ids else[None]
                for loc_id in locales_to_patch:
                    patch_payload = {
                        "isArchived": False,
                        "isDraft": False,
                        "fieldData": {docs_ref_slug: doc_item_id}
                    }
                    if loc_id: patch_payload["cmsLocaleId"] = loc_id
                    try:
                        session.patch(item_url, json=patch_payload).raise_for_status()
                    except requests.exceptions.HTTPError as e:
                        logging.error(f"Failed to map Docs ID for locale {loc_id}: {e.response.text}")

            logging.info("--- Starting publishing sequence ---")
            
            if price_item_id:
                logging.info("Publishing price item...")
                publish_webflow_items(session,[price_item_id], WEBFLOW_PRICES_COLLECTION_ID)

            if doc_item_id:
                logging.info("Publishing documentation item...")
                publish_webflow_items(session,[doc_item_id], WEBFLOW_DOCS_COLLECTION_ID)

            logging.info("Publishing main listing item...")
            publish_webflow_items(session, [webflow_id], WEBFLOW_COLLECTION_ID)

            logging.info(f"Successfully synced and published '{dev_name}'.")
            success += 1
            
            final_qdrant_payload = {"last_webflow_sync_status": "success", "last_webflow_error": "", WEBFLOW_ID_PAYLOAD_KEY: webflow_id}
            if item_slug := response_data.get("fieldData", {}).get("slug"):
                final_qdrant_payload["property_url"] = f"https://www.casamigo.net/property/{item_slug}"
            qc.set_payload(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, payload=final_qdrant_payload, points=[point.id])

        except Exception as e:
            failed += 1
            if not isinstance(e, requests.exceptions.HTTPError):
                logging.error(f"An unexpected non-HTTP error occurred while syncing '{dev_name}': {e}", exc_info=True)
            if 'point' in locals() and point.id:
                 qc.set_payload(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, payload={"last_webflow_sync_status": "failed", "last_webflow_error": str(e)}, points=[point.id])

    logging.info(f"\n--- Sync Complete --- Success: {success}, Failed: {failed}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Sync Qdrant listings to Webflow.")
    parser.add_argument('--limit', type=int, help="Limit number of listings.")
    parser.add_argument('--development', type=str, help="Sync only a single development by name.")
    main(parser.parse_args())
