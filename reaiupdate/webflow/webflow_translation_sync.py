# webflow_translation_sync_v11.py - v11.0 (Mini-Batch Fallback Strategy)
import os
import logging
import argparse
import requests
import json
import time
import re
from dotenv import load_dotenv
from lib.llm_utils import call_llm_with_retry
from qdrant_client import QdrantClient, models
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from openai import OpenAI
from bs4 import BeautifulSoup, NavigableString, Comment

load_dotenv()

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID")
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
LLM_TEXT_MODEL = os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017")

WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"

RICH_TEXT_FIELDS = [
    "introduction_html", "vision_and_concept_html", "social_and_entertainment_html",
    "investment_thesis_html", "neighborhood_html", "financing_plans_html",
    "investment_summary_html", "services_and_comfort_html", "wellness_and_recreation_html",
    "residences_html", "developer_details_html", "closing_costs_html",
    "hoa_estimation_html", "investment_calculator_html", "description", "location_description"
]

if not OPENROUTER_API_KEY: raise ValueError("OPENROUTER_API_KEY is missing.")
_openrouter_client = OpenAI(api_key=OPENROUTER_API_KEY, base_url="https://openrouter.ai/api/v1")

def create_session():
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    session.headers.update({
        "Authorization": f"Bearer {WEBFLOW_API_KEY}",
        "accept": "application/json",
        "content-type": "application/json"
    })
    return session

session = create_session()

def call_gemini_with_retry(prompt, max_retries=7):
    """Translate via OpenRouter with retry. Name kept for backward compatibility."""
    return call_llm_with_retry(
        prompt=prompt,
        max_tokens=2048,
        model=os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017"),
        max_retries=max_retries,
        delay=2
    )

def capture_whitespace(text):
    if not text: return "", ""
    start_match = re.match(r'^(\s*)', text)
    end_match = re.search(r'(\s*)$', text)
    return start_match.group(1) if start_match else "", end_match.group(1) if end_match else ""

def perform_batch_translation(batch_meta, context):
    """
    Helper function to translate a list of metadata nodes in one go.
    Returns TRUE if successful and applied, FALSE if mismatch.
    """
    separator = " ||| "
    combined_text = separator.join([m["clean_text"] for m in batch_meta])
    
    prompt = f"""
    Task: Translate the following {len(batch_meta)} text segments from English to Spanish (Mexico).
    Context: Real Estate Listing - {context}
    
    STRICT OUTPUT RULES:
    1. Return ONLY the translated segments separated by " ||| ".
    2. Do NOT add labels like "Translation:", "Header:", or numbering.
    3. Do NOT translate technical instructions.
    4. Maintain the exact number of segments.
    5. Do NOT merge segments.
    
    Input:
    {combined_text}
    """
    
    translated_string = call_gemini_with_retry(prompt)
    
    if translated_string:
        translations = translated_string.split(separator)
        
        # Cleanup labels
        cleaned_translations = []
        for t in translations:
            clean_t = re.sub(r'^(Encabezado|Header|Translation|Traducción|Note|Nota):\s*', '', t.strip(), flags=re.IGNORECASE)
            cleaned_translations.append(clean_t)

        if len(cleaned_translations) == len(batch_meta):
            for meta, trans in zip(batch_meta, cleaned_translations):
                final_text = f"{meta['l_space']}{trans}{meta['r_space']}"
                meta["node"].replace_with(final_text)
            return True
    return False

def translate_html_safely(html_content, context=""):
    if not html_content or len(html_content) < 5: return html_content
    
    soup = BeautifulSoup(html_content, "html.parser")
    
    text_nodes = []
    node_metadata = []

    for node in soup.find_all(string=True):
        if isinstance(node, Comment): continue
        if isinstance(node, NavigableString):
            parent = node.parent.name
            if parent in ['script', 'style', 'code', 'pre']: continue
            
            original_text = node.string
            if original_text and original_text.strip() and len(original_text.strip()) > 1 and not original_text.strip().isdigit():
                l_space, r_space = capture_whitespace(original_text)
                text_nodes.append(node)
                node_metadata.append({
                    "node": node,
                    "l_space": l_space,
                    "r_space": r_space,
                    "clean_text": original_text.strip()
                })

    if not text_nodes: return html_content

    logging.info(f"     > Smart Chunking: Found {len(text_nodes)} segments.")

    BATCH_CHAR_LIMIT = 1000 
    current_batch_metadata = []
    current_char_count = 0
    
    def process_large_batch(batch_meta):
        if not batch_meta: return
        
        # 1. Try Large Batch (Efficiency)
        success = perform_batch_translation(batch_meta, context)
        
        # 2. Fallback: Mini-Batches (Safety + Speed)
        if not success:
            logging.warning(f"    ⚠️ Batch mismatch ({len(batch_meta)} items). Switching to Mini-Batch Fallback (Chunks of 10)...")
            
            chunk_size = 10
            for i in range(0, len(batch_meta), chunk_size):
                mini_batch = batch_meta[i : i + chunk_size]
                
                # Try to translate the mini-batch
                mini_success = perform_batch_translation(mini_batch, context)
                
                if not mini_success:
                     logging.warning(f"      ⚠️ Mini-batch failed. Translating {len(mini_batch)} items individually...")
                     # 3. Last Resort: Sequential (Absolute Safety)
                     for meta in mini_batch:
                         single_prompt = f"Translate to Spanish (Mexico). Context: {context}. Input: {meta['clean_text']}"
                         single_trans = call_gemini_with_retry(single_prompt)
                         if single_trans:
                             single_trans = re.sub(r'^(Encabezado|Header|Translation|Traducción):\s*', '', single_trans.strip(), flags=re.IGNORECASE)
                             final_text = f"{meta['l_space']}{single_trans}{meta['r_space']}"
                             meta["node"].replace_with(final_text)
                         time.sleep(0.5) # Throttle sequential
                
                # Throttle between mini-batches to prevent Rate Limits
                time.sleep(1.5)

    for meta in node_metadata:
        text_len = len(meta["clean_text"])
        if current_char_count + text_len > BATCH_CHAR_LIMIT:
            process_large_batch(current_batch_metadata)
            current_batch_metadata = []
            current_char_count = 0
            time.sleep(1.0) # Rest between large batches
        
        current_batch_metadata.append(meta)
        current_char_count += text_len
    
    process_large_batch(current_batch_metadata)
    return str(soup)

def translate_simple_text(text, context="", strip_dot=False):
    prompt = f"Translate this real estate text to Spanish (Mexico). Return a SINGLE LINE string. No bullets. Input: {text}"
    res = call_gemini_with_retry(prompt)
    if res:
        clean_res = res.replace('\n', ', ').replace('\r', '')
        clean_res = re.sub(r'\s+', ' ', clean_res).strip()
        if strip_dot and clean_res.endswith('.'):
            clean_res = clean_res[:-1]
        return clean_res
    return text

def initialize_locale_if_missing(collection_id, item_id, es_locale_id, primary_locale_id):
    """Automatically forces Webflow to generate a missing secondary locale via API"""
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    logging.info("   > Auto-initializing missing Spanish locale via API...")
    
    # 1. Fetch primary data to get required fields (name, slug)
    r = session.get(url, params={"cmsLocaleId": primary_locale_id})
    if r.status_code == 200:
        fields = r.json().get("fieldData", {})
        
        # 2. PUT to the Spanish locale to instantiate it
        put_payload = {
            "cmsLocaleId": es_locale_id,
            "isDraft": False,
            "isArchived": False,
            "fieldData": {
                "name": fields.get("name"),
                "slug": fields.get("slug")
            }
        }
        put_req = session.put(url, json=put_payload)
        if put_req.status_code in [200, 202]:
            logging.info("   ✅ Spanish Locale automatically initialized.")
            time.sleep(1) # Give Webflow a second to sync
            return True
        else:
            logging.error(f"   ❌ Failed to auto-initialize locale: {put_req.text}")
    return False

def robust_patch(collection_id, item_id, patch_data, es_locale_id, primary_locale_id):
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    
    # --- 1. FETCH ENGLISH DATA FOR 100% PARITY ---
    logging.info("   > Fetching Primary (English) data to mirror URLs, Images, and missing fields...")
    try:
        primary_req = session.get(url, params={"cmsLocaleId": primary_locale_id})
        primary_req.raise_for_status()
        full_field_data = primary_req.json().get("fieldData", {})
        
        # Merge the translated Spanish fields INTO the complete English data
        for slug, translated_content in patch_data.items():
            full_field_data[slug] = translated_content
            
    except Exception as e:
        logging.warning(f"   ⚠️ Failed to fetch primary data. Falling back to translating only HTML fields. Error: {e}")
        full_field_data = patch_data

    # --- 2. PUSH COMPLETE PAYLOAD TO SPANISH ---
    base_payload = {"cmsLocaleId": es_locale_id, "isDraft": False, "isArchived": False}

    try:
        logging.info("   > Attempting bulk update with full data parity...")
        payload = base_payload.copy()
        payload["fieldData"] = full_field_data
        r = session.patch(url, json=payload)
        r.raise_for_status()
        logging.info("   ✅ Bulk Patch Successful. All URLs and Media synced.")
        return True
        
    except requests.exceptions.HTTPError as e:
        logging.warning(f"   ⚠️ Bulk Patch Failed. Reason: {e.response.text}")
        logging.info("   ⚠️ Switching to Single-Field Patching Mode...")
        
        success_count = 0
        for slug, value in full_field_data.items():
            single_payload = base_payload.copy()
            single_payload["fieldData"] = {slug: value}
            try:
                time.sleep(0.3)
                r_single = session.patch(url, json=single_payload)
                r_single.raise_for_status()
                logging.info(f"      ✅ Saved '{slug}'")
                success_count += 1
            except Exception as ex:
                # Silently skip read-only system fields if any exist
                pass
        
        return success_count > 0


def get_webflow_field_map(collection_id):
    r = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}")
    mapping = {}
    for f in r.json().get('fields', []):
        mapping[f['displayName']] = f['slug']
        mapping[f['slug']] = f['slug']
    return mapping

def main(args):
    if not all([WEBFLOW_SITE_ID, WEBFLOW_COLLECTION_ID, QDRANT_URL]): return

    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    field_map = get_webflow_field_map(WEBFLOW_COLLECTION_ID)
    
    logging.info("--- Step 1: Fetching Locales ---")
    r = session.get(f"{WEBFLOW_API_BASE_URL}/sites/{WEBFLOW_SITE_ID}")
    es_id = next((l['cmsLocaleId'] for l in r.json().get('locales', {}).get('secondary', []) if l['tag'] == 'es'), None)
    primary_id = r.json().get("locales", {}).get("primary", {}).get("cmsLocaleId")
    if not es_id: logging.error("❌ ES Locale not found."); return

    logging.info(f"--- Step 2: Fetching Data for '{args.development}' ---")
    q_filter = models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development))])
    points, _ = qc.scroll(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, scroll_filter=q_filter, limit=1, with_payload=True)
    if not points: logging.error("❌ Not found."); return
    payload = points[0].payload
    webflow_id = payload.get("webflow_item_id")
    logging.info(f"   > Webflow ID: {webflow_id}")

    patch_data = {}

    # --- REMOVED: Name/Region/City Translation ---
    # We do NOT add 'name', 'region', or 'city' to patch_data.
    # Webflow will automatically inherit these values from the Primary Locale (English),
    # keeping them identical, which is exactly what we want.
    
    if amen_list := payload.get("amenities_list"):
        slug = field_map.get("Amenities Search Text")
        if slug:
             amen_str = ", ".join(amen_list) if isinstance(amen_list, list) else str(amen_list)
             patch_data[slug] = translate_simple_text(amen_str, context="Comma separated list of amenities")

    logging.info("--- Step 3: Translating Rich Text ---")
    for key in RICH_TEXT_FIELDS:
        if content := payload.get(key):
            target_slug = field_map.get(key)
            if target_slug:
                logging.info(f"   Processing '{key}'...")
                patch_data[target_slug] = translate_html_safely(content, context=key)

    logging.info("--- Step 4: Initializing Spanish locale if missing ---")
    initialize_locale_if_missing(WEBFLOW_COLLECTION_ID, webflow_id, es_id, primary_id)

    logging.info(f"--- Step 5: Patching {len(patch_data)} fields ---")
    if robust_patch(WEBFLOW_COLLECTION_ID, webflow_id, patch_data, es_id, primary_id):
        logging.info("--- Step 6: Publishing ---")
        session.post(f"{WEBFLOW_API_BASE_URL}/collections/{WEBFLOW_COLLECTION_ID}/items/publish", 
                     json={"items": [{"id": webflow_id, "localeIds": [primary_id, es_id]}]})
        
        dom_url = f"{WEBFLOW_API_BASE_URL}/sites/{WEBFLOW_SITE_ID}/custom_domains"
        domains = [d['id'] for d in session.get(dom_url).json().get('customDomains', [])]
        session.post(f"{WEBFLOW_API_BASE_URL}/sites/{WEBFLOW_SITE_ID}/publish", 
                     json={"publishToWebflowSubdomain": True, "customDomains": domains})
        logging.info("✅ Global Publish Triggered.")
    else:
        logging.error("❌ All patches failed.")



if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--development', type=str, required=True)
    main(parser.parse_args())
