# webflow_seo_fix.py - Temporary fix for seo_title and meta_description
import os
import logging
import argparse
import requests
import time
import re
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from openai import OpenAI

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

# Target fields for this specific script
SEO_FIELDS = ["seo_title"]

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
    attempt = 0
    while attempt < max_retries:
        try:
            completion = _openrouter_client.chat.completions.create(
                model=LLM_TEXT_MODEL,
                messages=[{"role": "user", "content": prompt}],
                timeout=120,
            )
            text = (completion.choices[0].message.content or "").strip().replace("```html", "").replace("```", "")
            return text
        except Exception as e:
            error_str = str(e)
            if "429" in error_str or "Rate limit" in error_str:
                wait_time = 2 ** attempt
                logging.warning(f"    ⚠️ Rate limit hit. Waiting {wait_time}s...")
                time.sleep(wait_time)
                attempt += 1
            else:
                logging.error(f"    ❌ OpenRouter Error: {e}")
                return None
    return None

def translate_simple_text(text, context="", strip_dot=False):
    prompt = f"Translate this real estate {context} to Spanish (Mexico). Return a SINGLE LINE string. No bullets. Input: {text}"
    res = call_gemini_with_retry(prompt)
    if res:
        clean_res = res.replace('\n', ', ').replace('\r', '')
        clean_res = re.sub(r'\s+', ' ', clean_res).strip()
        if strip_dot and clean_res.endswith('.'):
            clean_res = clean_res[:-1]
        return clean_res
    return text

def robust_patch(collection_id, item_id, patch_data, locale_id):
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    base_payload = {"cmsLocaleId": locale_id, "isDraft": False, "isArchived": False}

    try:
        logging.info("   > Attempting bulk update...")
        payload = base_payload.copy()
        payload["fieldData"] = patch_data
        r = session.patch(url, json=payload)
        r.raise_for_status()
        logging.info("   ✅ Bulk Patch Successful.")
        return True
    except requests.exceptions.HTTPError as e:
        logging.warning(f"   ⚠️ Bulk Patch Failed. Reason: {e.response.text}")
        logging.info("   ⚠️ Switching to Single-Field Patching Mode...")
        success_count = 0
        for slug, value in patch_data.items():
            single_payload = base_payload.copy()
            single_payload["fieldData"] = {slug: value}
            try:
                time.sleep(0.3)
                session.patch(url, json=single_payload).raise_for_status()
                logging.info(f"      ✅ Saved '{slug}'")
                success_count += 1
            except Exception as ex:
                logging.error(f"      ❌ Failed to save '{slug}': {ex}")
        
        return success_count > 0

def get_webflow_field_map(collection_id):
    r = session.get(f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}")
    mapping = {}
    for f in r.json().get('fields', []):
        mapping[f['displayName']] = f['slug']
        mapping[f['slug']] = f['slug']
    return mapping

def main(args):
    if not all([WEBFLOW_SITE_ID, WEBFLOW_COLLECTION_ID, QDRANT_URL]): 
        logging.error("❌ Missing required environment variables.")
        return

    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    field_map = get_webflow_field_map(WEBFLOW_COLLECTION_ID)
    
    logging.info("--- Step 1: Fetching Locales ---")
    r = session.get(f"{WEBFLOW_API_BASE_URL}/sites/{WEBFLOW_SITE_ID}")
    es_id = next((l['cmsLocaleId'] for l in r.json().get('locales', {}).get('secondary', []) if l['tag'] == 'es'), None)
    primary_id = r.json().get("locales", {}).get("primary", {}).get("cmsLocaleId")
    if not es_id: 
        logging.error("❌ ES Locale not found.")
        return

    logging.info(f"--- Step 2: Fetching Data for '{args.development}' ---")
    q_filter = models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development))])
    points, _ = qc.scroll(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, scroll_filter=q_filter, limit=1, with_payload=True)
    if not points: 
        logging.error("❌ Not found in Qdrant.")
        return
        
    payload = points[0].payload
    webflow_id = payload.get("webflow_item_id")
    logging.info(f"   > Webflow ID: {webflow_id}")

    patch_data = {}

    logging.info("--- Step 3: Translating SEO Fields ---")
    for key in SEO_FIELDS:
        if content := payload.get(key):
            # Try to match the exact slug or a hyphenated version
            target_slug = field_map.get(key) or field_map.get(key.replace("_", "-"))
            
            if target_slug:
                logging.info(f"   Processing '{key}'...")
                # Strip trailing dots from the title as it's an SEO standard
                strip_dot = (key == "seo_title") 
                context = "metadata description" if key == "meta_description" else "SEO Title"
                
                translated_text = translate_simple_text(content, context=context, strip_dot=strip_dot)
                patch_data[target_slug] = translated_text
            else:
                logging.warning(f"   ⚠️ Could not find mapped Webflow field for '{key}'. Skipping.")

    if not patch_data:
        logging.info("✅ No SEO fields found to update. Exiting.")
        return

    logging.info(f"--- Step 4: Patching {len(patch_data)} fields ---")
    if robust_patch(WEBFLOW_COLLECTION_ID, webflow_id, patch_data, es_id):
        logging.info("--- Step 5: Publishing ---")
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
