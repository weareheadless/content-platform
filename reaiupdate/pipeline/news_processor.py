# -*- coding: utf-8 -*-
"""
News & Event Intelligence Pipeline for Real Estate
Version: 7.1 - STABILITY FIXES
- Fix: JSON Parsing uses robust fallback.
- Fix: "Ghost Post" bug (marking as done before success) resolved.
- Fix: Infinite loop on "No News" files resolved.
"""
from dotenv import load_dotenv
load_dotenv() 
import shutil 
import os
import json
import re
import tempfile
import logging
import gc
import requests
from pathlib import Path
import uuid
import fitz # PyMuPDF
from qdrant_client import QdrantClient, models
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
import base64
import io
import argparse 
from PIL import Image, ImageOps 
from lib.qdrant_utils import setup_all_collections
from lib.news_store import store_news, ensure_timestamp_index

# --- Google API & Authentication ---
try:
    # Drive auth delegated to core.services.authenticate_gdrive()
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload
    from googleapiclient.errors import HttpError
except ImportError:
    logging.error("Google API libs missing.")
    sys.exit(1)

# ── Task queue integration ──────────────────────────────────────────────
from lib.task_queue import create_task

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_DEV_COLLECTION = os.getenv("QDRANT_DEV_COLLECTION", "seo_optimized_listings")

WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_DEV_COLLECTION_ID = os.getenv("WEBFLOW_COLLECTION_ID") 
WEBFLOW_CITIES_COLLECTION_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")

NGINX_BASE_URL = os.getenv("NGINX_BASE_URL") 
IMAGE_STORAGE_PATH = Path("/var/www/reai_assets/news")

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
GOOGLE_VISION_MODEL = os.getenv("LLM_VISION_MODEL", "qwen/qwen3.7-plus") 
GOOGLE_VISION_DAILY_QUOTA = int(os.getenv("GOOGLE_VISION_DAILY_QUOTA", 45))
CYCLE_SLEEP_SECONDS = int(os.getenv("CYCLE_SLEEP_SECONDS", 1800))

FILE_STATE_COLLECTION = "file_processing_state"
FILE_STATE_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.filestate')
LLM_RETRY_COUNT = 3
LLM_TIMEOUT = 180
SCOPES = ['https://www.googleapis.com/auth/drive.readonly']
RELEVANT_MIME_TYPES = ['application/pdf', 'image/jpeg', 'image/png', 'image/webp']
MIN_FILE_SIZE_BYTES = 10 * 1024
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024
MAX_PDF_PAGES = 10      
MAX_AGE_DAYS = 31       
IMAGE_RESIZE_TARGET = 800
DEFAULT_VECTOR_NAME = "default" 

# Limits for Grouping
MAX_IMAGES_FOR_ANALYSIS = 8
MAX_IMAGES_IN_GALLERY = 15

# ── News Alerts ────────────────────────────────────────────────────────────
NEWS_ALERTS_LOG = "data/news_alerts.jsonl"

def append_news_alert(
    dev_name: str,
    category: str,
    summary: str,
    file_count: int = 1,
    city: str | None = None,
):
    """Log a pipeline-driven change that requires manual review in the admin app."""
    try:
        os.makedirs("data", exist_ok=True)
        alert = {
            "listing": dev_name,
            "category": category,
            "summary": summary,
            "files": file_count,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
        if city:
            alert["city"] = city
        with open(NEWS_ALERTS_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(alert) + "\n")

        # ── Dual-write to task queue ──
        create_task(
            source="news_processor",
            task_type="news_alert",
            listing=dev_name,
            summary=summary,
            details={"category": category, "files": file_count, "city": city},
        )
    except Exception:
        pass  # silently ignore alert write failures  

STRICT_KEYWORDS = [
    'price', 'precio', 'cost', 'costo', 'discount', 'descuento', 'offer', 'oferta', 
    'promo', 'inventory', 'inventario', 'availability', 'disponibilidad', 
    'sold', 'vendido', 'reserved', 'reservado', 'payment plan', 'plan de pago',
    'friends and family', 'lanzamiento', 'launch',
    'construction', 'construccion', 'avance', 'progress', 'update', 'actualizacion',
    'delivery', 'entrega', 'phase', 'fase', 'structure', 'estructura',
    'foundation', 'cimentacion', 'roofing', 'techado', 'finishes', 'acabados',
    'showroom', 'open house', 'brochure', 'presentacion', 'presentation', 
    'flyer', 'newsletter'
]

# --- PROMPTS ---

BATCH_ANALYSIS_PROMPT = """
You are a Real Estate Market Analyst (External Observer).
Context: I am providing {count} files from a folder named "{folder_name}" for the development "{dev_name}".
Source languages: English and Spanish.

**Development Context:** "{dev_summary}"

Your Mission:
1. Analyze visual evidence to identify NEWSWORTHY updates.
2. Categorize strictly according to the rules below.

CRITICAL CATEGORY RULES (Priority Order):
1. **Promo**: Any mention of discounts, "Friends & Family", special exchange rates, or limited-time offers. (HIGHEST PRIORITY).
2. **Price**: Official price list updates, appreciation announcements, or price increases.
3. **Showroom**: Photos of finished model units/interiors.
4. **Construction**: Visual progress of the building/site.
5. **Financing**: New payment plans or mortgage options.
6. **Inventory**: Lists of available/sold units (only if NO promo/price info present).

Response format (JSON):
{{
  "is_newsworthy": true, 
  "category": "Promo" | "Price" | "Showroom" | "Construction" | "Financing" | "Inventory",
  "short_title": "Natural headline (e.g. '{dev_name} Launches Summer Discount' or '{dev_name} Advances on Tower B').",
  "summary_text": "One sentence summary.",
  "twitter_copy": "Engaging, objective update. (e.g., '🛋️ {dev_name} Update: Model unit is now open. #RivieraMaya').",
  "main_alt_text": "Detailed description of the main image for SEO."
}}
"""



TEXT_ANALYSIS_PROMPT = """
You are a Real Estate Intelligence Specialist tracking "{dev_name}".

**Your Goal:** Analyze this document to determine if it contains **Market-Wide News** or just **Private/Administrative Data**.

**STEP 1: THE FILTER (CRITICAL)**
Before extracting any data, ask yourself: *"Is this document describing the WHOLE project, or just ONE specific unit?"*

❌ **IGNORE (Return `news_found: false`) if the text:**
- Describes a specific individual unit (e.g., "Unit C 407", "Depto 102", "Lot 5").
- Is a private modification request, a specific deed, or an individual floorplan.
- Is a generic blank form or receipt.
- Contains "Construction plans" ONLY for a single unit's interior.

✅ **KEEP (Return `news_found: true`) ONLY if the text:**
- Announces a NEW Phase or Building launch.
- Shows construction progress for the ENTIRE development (e.g., "Tower B foundation poured").
- Lists inventory/prices for MULTIPLE units.

**STEP 2: CATEGORIZE (If Step 1 passed)**
1. **Promo**: Discounts, "bono", special exchange rates. (Highest Priority).
2. **Price**: General price list updates.
3. **Financing**: General payment plans.
4. **Construction**: MACRO progress (structure, facades, amenities). NOT individual unit interiors.
5. **Inventory**: Availability lists, "Sold Out" notices.
6. **Showroom**: Model unit descriptions.

JSON Output:
{{
  "news_found": boolean,
  "category": "Promo" | "Price" | "Financing" | "Construction" | "Inventory" | "Showroom" | "General",
  "short_title": "Headline including '{dev_name}'",
  "twitter_copy": "Brief, factual update.",
  "cms_html_body": "<p><strong>Update:</strong> [Summary]</p>"
}}

Text:
{text_chunk}
"""


FOLDER_NAME_CACHE = {}

# --- HELPER FUNCTIONS ---

def normalize_text(text: str) -> str:
    if not text: return ""
    return text.strip()

def clean_and_parse_json(raw_text: str):
    if not raw_text: return None
    text = re.sub(r'```json\s*', '', raw_text, flags=re.IGNORECASE)
    text = re.sub(r'```', '', text).strip()
    
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    try:
        start = text.find('{')
        end = text.rfind('}') + 1
        if start != -1 and end != 0:
            json_str = text[start:end]
            return json.loads(json_str)
    except Exception:
        pass
    return None

def format_date_for_display(iso_date: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_date.replace('Z', '+00:00'))
        return dt.strftime('%b %d')
    except:
        return datetime.now().strftime('%b %d')

# --- API CALLER ---
def call_llm(prompt: str, max_tokens: int, image_parts: list = None) -> str | None:
    from lib.llm_utils import call_llm_with_retry, call_vision_agent
    if image_parts:
        # Convert Gemini-style inline_data parts ({data: base64}) to raw bytes
        # that call_vision_agent accepts. Previously the images were DROPPED
        # here, so the vision model was judging "newsworthy?" without seeing
        # any images -> far fewer posts than the original script.
        images = []
        for part in image_parts:
            inline = (part or {}).get("inline_data") or {}
            data = inline.get("data")
            if data:
                try:
                    images.append(base64.b64decode(data))
                except Exception:
                    continue
        return call_vision_agent(prompt, images=images, max_tokens=max_tokens)
    # call_llm_with_retry in lib.llm_utils does NOT accept a temperature kwarg
    # (it hardcodes its own temperature) — passing it crashed every cycle.
    return call_llm_with_retry(prompt, max_tokens=max_tokens)

    for attempt in range(LLM_RETRY_COUNT + 1):
        try:
            resp = requests.post(api_url, headers=headers, json=json_payload, timeout=LLM_TIMEOUT)
            resp.raise_for_status()
            jr = resp.json()
            return jr.get('candidates', [{}])[0].get('content', {}).get('parts', [{}])[0].get('text', '')
        except Exception as e:
            logging.error(f"Gemini call failed (attempt {attempt+1}): {e}")
            if attempt < LLM_RETRY_COUNT: time.sleep(2 ** (attempt + 1))
    return None

# --- WEBFLOW INTEGRATION ---

def build_webflow_lookup_map(collection_id):
    if not collection_id: return {}
    url = f"https://api.webflow.com/v2/collections/{collection_id}/items"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    lookup_map = {}
    offset = 0
    logging.info(f"Building lookup map for Collection ID: {collection_id}...")
    while True:
        try:
            r = requests.get(url, headers=headers, params={"offset": offset, "limit": 100})
            r.raise_for_status()
            data = r.json()
            items = data.get('items', [])
            if not items: break
            for item in items:
                if not item.get('isArchived') and not item.get('isDraft'):
                    name = item.get('fieldData', {}).get('name', item.get('name'))
                    if name:
                        norm = normalize_text(name)
                        lookup_map[norm] = item.get('id')
            if len(items) < 100: break
            offset += 100
        except Exception as e:
            logging.error(f"Error fetching Webflow items: {e}")
            break
    return lookup_map

def make_friendly_slug(dev_name: str, category: str, date_iso: str) -> str:
    slug_dev = re.sub(r'[^a-z0-9\s-]', '', dev_name.lower())
    slug_dev = re.sub(r'[\s-]+', '-', slug_dev).strip('-')
    slug_cat = category.lower().replace(" ", "-")
    try:
        dt = datetime.fromisoformat(date_iso.replace('Z', '+00:00'))
        date_str = dt.strftime('%Y-%m-%d')
    except:
        date_str = datetime.now().strftime('%Y-%m-%d')
    return f"{slug_dev}-{slug_cat}-update-{date_str}"

# --- QDRANT & GOOGLE HELPERS ---
def save_pdf_to_nginx(local_path: Path) -> str | None:
    try:
        if not NGINX_BASE_URL: return None
        unique_name = f"{uuid.uuid4().hex}.pdf"
        output_path = IMAGE_STORAGE_PATH / unique_name
        shutil.copy2(local_path, output_path)
        try: shutil.chown(output_path, user="www-data", group="www-data")
        except: pass
        try: os.chmod(output_path, 0o644)
        except: pass
        base = NGINX_BASE_URL if NGINX_BASE_URL.endswith('/') else f"{NGINX_BASE_URL}/"
        return f"{base}{unique_name}"
    except Exception as e:
        logging.error(f"Failed to save Nginx PDF: {e}")
        return None

def get_best_listing_image(qc: QdrantClient, dev_name: str) -> dict | None:
    try:
        results, _ = qc.scroll(
            collection_name=QDRANT_DEV_COLLECTION,
            scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=dev_name))]),
            limit=1, with_payload=["images"]  # avoid pulling ~230KB payloads
        )
        if results and results[0].payload.get("images"):
            images = results[0].payload.get("images", [])
            images.sort(key=lambda x: x.get("quality_score", 0), reverse=True)
            for img in images:
                if img.get("url"):
                    return {"url": img.get("url"), "alt_text": img.get("alt_text", f"{dev_name} Real Estate")}
    except Exception as e:
        logging.error(f"Failed to fetch fallback image: {e}")
    return None

def get_qdrant_metadata(qc: QdrantClient):
    logging.info(f"Fetching metadata from Qdrant Collection: {QDRANT_DEV_COLLECTION}...")
    meta_map = {}
    try:
        # Whitelist fields: full payloads are ~230KB each (full_page_html etc.) and
        # scrolling all of them timed out against Qdrant Cloud.
        results, _ = qc.scroll(
            collection_name=QDRANT_DEV_COLLECTION,
            limit=10000,
            with_payload=["development_name", "drive_url", "property_url", "summary", "city"],
        )
        for point in results:
            p = point.payload
            name = p.get('development_name')
            drive_url = p.get('drive_url')
            prop_url = p.get('property_url')
            summary = p.get('summary', 'Real Estate Development in Riviera Maya.')
            city = p.get('city') 
            if name and drive_url:
                m = re.search(r"/folders/([^/?]+)", drive_url)
                if m: 
                    meta_map[name.strip()] = {
                        "drive_id": m.group(1), 
                        "property_url": prop_url or "#",
                        "summary": summary,
                        "city": city.strip() if city else None
                    }
    except Exception as e:
        logging.error(f"Failed to fetch Qdrant metadata: {e}")
    return meta_map

def get_folder_name(drive_service, folder_id):
    if folder_id in FOLDER_NAME_CACHE: return FOLDER_NAME_CACHE[folder_id]
    from core.services import get_drive_file_metadata
    try:
        meta = get_drive_file_metadata(drive_service, folder_id, fields='name')
        name = meta.get('name', 'Unknown Folder') if meta else 'Unknown Folder'
        FOLDER_NAME_CACHE[folder_id] = name
        return name
    except: return "Unknown Folder"

def list_recent_files(drive_service, folder_id: str, ignore_date: bool = False) -> list[dict]:
    cutoff_date = "2000-01-01T00:00:00.000Z" if ignore_date else (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)).isoformat()
    found_files = []
    folders_to_scan = [folder_id]
    while folders_to_scan:
        current_id = folders_to_scan.pop()
        q = f"'{current_id}' in parents and trashed=false"
        page_token = None
        try:
            while True:
                response = drive_service.files().list(q=q, fields="nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, webViewLink, size, parents)", pageToken=page_token, supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
                for file in response.get('files', []):
                    if file.get('mimeType') == 'application/vnd.google-apps.folder':
                        folders_to_scan.append(file.get('id'))
                    elif file.get('mimeType') in RELEVANT_MIME_TYPES:
                        if file.get('modifiedTime') > cutoff_date:
                            found_files.append(file)
                page_token = response.get('nextPageToken', None)
                if page_token is None: break
        except HttpError: continue
    return found_files

def preprocess_image_for_analysis(image_path: Path) -> str | None:
    try:
        with Image.open(image_path) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"): img = img.convert("RGB")
            img.thumbnail((IMAGE_RESIZE_TARGET, IMAGE_RESIZE_TARGET))
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=70)
            return base64.b64encode(buffer.getvalue()).decode('utf-8')
    except Exception: return None

def save_image_to_nginx(local_path: Path) -> str | None:
    try:
        if not NGINX_BASE_URL: return None
        unique_name = f"{uuid.uuid4().hex}.webp"
        output_path = IMAGE_STORAGE_PATH / unique_name
        with Image.open(local_path) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"): img = img.convert("RGB")
            img.thumbnail((IMAGE_RESIZE_TARGET, IMAGE_RESIZE_TARGET))
            img.save(output_path, format="WEBP", quality=80)
        try: shutil.chown(output_path, user="www-data", group="www-data")
        except: pass
        try: os.chmod(output_path, 0o644)
        except: pass
        base = NGINX_BASE_URL if NGINX_BASE_URL.endswith('/') else f"{NGINX_BASE_URL}/"
        return f"{base}{unique_name}"
    except Exception as e:
        logging.error(f"Failed to save Nginx image: {e}")
        return None

def authenticate_gdrive():
    """Delegates to core.services — kept for import compatibility."""
    from core.services import authenticate_gdrive as _auth
    return _auth()

def download_gdrive_file(drive_service, file_id, file_name, local_dir_path: Path):
    """Downloads a file from Google Drive using unified helpers."""
    from core.services import download_drive_file_public
    local_file_path = local_dir_path / re.sub(r'[\\/:"*?<>|]', '_', file_name)
    request = drive_service.files().get_media(fileId=file_id)
    try:
        with open(local_file_path, 'wb') as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done: _, done = downloader.next_chunk()
        return local_file_path
    except HttpError as e:
        if e.resp.status == 404:
            logging.warning(f"Drive API 404 for '{file_id}' — trying public download...")
            buf = download_drive_file_public(file_id)
            if buf:
                with open(local_file_path, 'wb') as f:
                    f.write(buf.getvalue())
                return local_file_path
        return None
    except Exception: 
        if local_file_path.exists(): local_file_path.unlink()
        return None

def generate_qdrant_file_id(gdrive_file_id: str):
    return str(uuid.uuid5(FILE_STATE_NAMESPACE_UUID, gdrive_file_id))

def get_file_states(client: QdrantClient, file_ids: list[str]) -> dict:
    if not file_ids: return {}
    qdrant_id_map = {generate_qdrant_file_id(gid): gid for gid in file_ids}
    try:
        records = client.retrieve(collection_name=FILE_STATE_COLLECTION, ids=list(qdrant_id_map.keys()), with_payload=True)
        results = {}
        for r in records:
            if qdrant_id_map.get(str(r.id)): results[qdrant_id_map[str(r.id)]] = r.payload
        return results
    except Exception: return {}


# --- CORE LOGIC ---
def process_development_updates(qc: QdrantClient, gdrive_service, listing_lookup_map: dict, city_lookup_map: dict, qdrant_meta: dict, force_test_mode=False, force_rescan=False):
    DUMMY_VECTOR = [0.0] * 1024 
    
    # Priority Map: Lower number = Higher Importance.
    PRIORITY_MAP = {
        "Promo": 1, 
        "Price": 2, 
        "Financing": 3, 
        "Construction": 4, 
        "Inventory": 5, 
        "Showroom": 6, 
        "General": 7
    }

    CATEGORY_ICONS = {
        "Construction": "🏗️", "Promo": "🏷️", "Showroom": "🛋️", 
        "Financing": "🏦", "Inventory": "🔑", "Price": "💲", "General": "📰"
    }

    def normalize_category(raw_cat: str) -> str:
        if not raw_cat: return "General"
        clean = raw_cat.strip().title()
        ALLOWED = ["Price", "Inventory", "Promo", "Showroom", "Financing", "Construction", "General"]
        if clean in ALLOWED: return clean
        mapping = {
            "Commercial": "Promo", "Offer": "Promo", "Discount": "Promo", "Launch": "Promo",
            "Sales": "Inventory", "Sold": "Inventory", "Availability": "Inventory",
            "Updates": "Construction", "Progress": "Construction", "Interiors": "Showroom"
        }
        return mapping.get(clean, "General")

    keys_to_scan = list(qdrant_meta.keys())

    for dev_idx, dev_name in enumerate(keys_to_scan):
        meta = qdrant_meta.get(dev_name)
        if not meta: continue

        norm_dev_name = normalize_text(dev_name)
        listing_wf_id = listing_lookup_map.get(norm_dev_name)
        
        city_name = meta.get('city')
        city_wf_id = None
        
        display_city = city_name if city_name else "Riviera Maya"
        city_slug = re.sub(r'[^a-zA-Z0-9]', '', display_city.title())
        location_footer = f"\n\n📍 {display_city}, Mexico\n#{city_slug} #{city_slug}RealEstate #RivieraMaya"

        if city_name:
            norm_city_name = normalize_text(city_name)
            city_wf_id = city_lookup_map.get(norm_city_name)

        if not listing_wf_id and not force_test_mode:
            logging.debug(f"Skipping {dev_name}: Not found in Webflow")
            continue

        folder_id = meta.get('drive_id')
        property_url = meta.get('property_url', '#')
        dev_summary = meta.get('summary', '') 
        
        posted_categories_this_cycle = set()
        logging.info(f"--- [{dev_idx+1}/{len(keys_to_scan)}] Scanning: {dev_name} (City: {city_name}) ---")
        
        recent_files = list_recent_files(gdrive_service, folder_id, ignore_date=force_test_mode)
        if not recent_files: continue

        if force_test_mode or force_rescan:
            new_files = recent_files
        else:
            file_states = get_file_states(qc, [f['id'] for f in recent_files])
            new_files = [f for f in recent_files if not file_states.get(f['id']) or file_states[f['id']].get('md5_hash') != f.get('md5Checksum')]
        
        folder_groups = {}
        for f in new_files:
            if MIN_FILE_SIZE_BYTES <= int(f.get('size', 0)) <= MAX_FILE_SIZE_BYTES:
                parent_id = f.get('parents', [None])[0]
                if parent_id:
                    if parent_id not in folder_groups: folder_groups[parent_id] = []
                    folder_groups[parent_id].append(f)

        if not folder_groups: continue

        for pid, files in folder_groups.items():
            folder_name = get_folder_name(gdrive_service, pid)
            logging.info(f"Analyzing folder '{folder_name}' with {len(files)} new files.")

            with tempfile.TemporaryDirectory() as temp_dir_str:
                temp_dir = Path(temp_dir_str)
                processed_files = [] # All files touched (to save state)
                
                img_files = [f for f in files if 'image' in f['mimeType']]
                pdf_files = [f for f in files if 'pdf' in f['mimeType']]

                # --- A. Handle Images (Batch) ---
                if img_files:
                    images_for_analysis = []
                    analysis_subset = img_files[:MAX_IMAGES_FOR_ANALYSIS]
                    for f_meta in analysis_subset:
                        path = download_gdrive_file(gdrive_service, f_meta['id'], f_meta['name'], temp_dir)
                        if path:
                            b64 = preprocess_image_for_analysis(path)
                            if b64: images_for_analysis.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
                    
                    gallery_subset = img_files[:MAX_IMAGES_IN_GALLERY]
                    nginx_urls = []
                    gallery_objects = [] 

                    for f_meta in gallery_subset:
                        path = temp_dir / re.sub(r'[\\/:"*?<>|]', '_', f_meta['name'])
                        if not path.exists():
                            path = download_gdrive_file(gdrive_service, f_meta['id'], f_meta['name'], temp_dir)
                        if path:
                            url = save_image_to_nginx(path)
                            if url: nginx_urls.append(url)
                    
                    batch_dates = [f.get('modifiedTime') for f in img_files if f.get('modifiedTime')]
                    max_date_iso = max(batch_dates) if batch_dates else datetime.now().isoformat()
                    display_date = format_date_for_display(max_date_iso)

                    if images_for_analysis:
                        prompt = BATCH_ANALYSIS_PROMPT.format(
                            count=len(images_for_analysis), folder_name=folder_name, 
                            dev_name=dev_name, dev_summary=dev_summary
                        )
                        response = call_llm(prompt, max_tokens=2048, image_parts=images_for_analysis)
                        
                        if response:
                            try:
                                data = clean_and_parse_json(response)
                                if not data:
                                    logging.warning("JSON parse failed for Image Batch.")
                                    processed_files.extend(img_files)
                                else:
                                    raw_cat = data.get('category', 'General')
                                    cat = normalize_category(raw_cat)
                                    
                                    short_title = data.get('short_title', f"{dev_name} {cat} Update")
                                    main_alt = data.get('main_alt_text', f'{dev_name} update {cat}')
                                    if len(main_alt) > 250: main_alt = main_alt[:247] + "..."
                                    
                                    for url in nginx_urls: gallery_objects.append({"url": url, "alt": main_alt})
                                    
                                    base_copy = data.get('twitter_copy') or "" 
                                    final_copy = f"{str(base_copy).strip()}{location_footer}"

                                    logging.info(f"Gemini Analysis (Images): Newsworthy={data.get('is_newsworthy')} | Category={cat}")

                                    # ── NEWS ALERT: Log for admin review ──
                                    if data.get('is_newsworthy') and cat in ("Price", "Inventory", "Construction"):
                                         append_news_alert(dev_name, cat, short_title, len(img_files), city=display_city)

                                    if data.get('is_newsworthy'):
                                        if cat in posted_categories_this_cycle:
                                            logging.info(f"Skipping Image Post: '{cat}' already posted for {dev_name} this cycle.")
                                            processed_files.extend(img_files)
                                        else:
                                            icon = CATEGORY_ICONS.get(cat, "📰")
                                            slides_html = "".join([f'<div style="flex: 0 0 92%; margin-right: 12px; scroll-snap-align: center;"><img src="{u}" alt="{main_alt}" style="width: 100%; height: 320px; object-fit: cover; border-radius: 8px; background: #f0f0f0;" loading="lazy" /></div>' for u in nginx_urls])
                                            arrows_html = '<div class="reai-arrow-prev" onclick="this.parentNode.querySelector(\'.reai-slider\').scrollBy({left: -320, behavior: \'smooth\'})" style="position: absolute; left: 10px; top: 50%; transform: translateY(-50%); width: 32px; height: 32px; background: rgba(255,255,255,0.95); border-radius: 50%; display: flex; align-items: center; justify-content: center; box-shadow: 0 4px 10px rgba(0,0,0,0.15); z-index: 10; cursor: pointer;"><span>&#10094;</span></div><div class="reai-arrow-next" onclick="this.parentNode.querySelector(\'.reai-slider\').scrollBy({left: 320, behavior: \'smooth\'})" style="position: absolute; right: 10px; top: 50%; transform: translateY(-50%); width: 32px; height: 32px; background: rgba(255,255,255,0.95); border-radius: 50%; display: flex; align-items: center; justify-content: center; box-shadow: 0 4px 10px rgba(0,0,0,0.15); z-index: 10; cursor: pointer;"><span>&#10095;</span></div>' if len(nginx_urls) > 1 else ""
                                            
                                            card_html = f'''<div style="border: 1px solid #e1e8ed; border-radius: 16px; overflow: hidden; background: #ffffff; width: 100%; margin: 0 0 20px 0; font-family: system-ui, sans-serif; box-shadow: 0 4px 12px rgba(0,0,0,0.08);"><div style="padding: 24px;"><div style="display: flex; align-items: flex-start; margin-bottom: 18px;"><div style="width: 48px; height: 48px; background: #fff5f0; border: 1px solid #ffe0d1; border-radius: 12px; display: flex; align-items: center; justify-content: center; font-size: 24px; margin-right: 16px; flex-shrink: 0;">{icon}</div><div><div style="color: #ff6314; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 4px;">{cat} UPDATE &middot; {display_date}</div><h2 style="margin: 0; font-size: 20px; color: #1a1a1a; line-height: 1.3;">{short_title}</h2><div style="font-size: 13px; color: #6e7a89; margin-top: 4px;">📍 {display_city}, Mexico</div></div></div><div style="color: #4a4a4a; font-size: 16px; line-height: 1.6; margin-bottom: 20px; white-space: pre-wrap;">{final_copy}</div><div style="position: relative; margin-bottom: 20px;">{arrows_html}<div class="reai-slider" style="display: flex; flex-wrap: nowrap; overflow-x: auto; scroll-snap-type: x mandatory; padding-bottom: 10px; scrollbar-width: none; -ms-overflow-style: none; -webkit-overflow-scrolling: touch; scroll-behavior: smooth;">{slides_html}</div></div><div style="padding-top: 16px; border-top: 1px solid #f0f0f0; display: flex; justify-content: flex-end; align-items: center;"><a href="{property_url}" style="background: #ff6314; color: #ffffff; padding: 10px 20px; border-radius: 50px; text-decoration: none; font-weight: 600; font-size: 14px; transition: background 0.2s; display: inline-block;">See Full Listing <span style="margin-left: 4px;">&rarr;</span></a></div></div></div>'''
                                            
                                            # ── Qdrant write (primary store) ──
                                            store_news(
                                                qc, dev_name=dev_name, city=display_city,
                                                category=cat, short_title=short_title,
                                                twitter_summary=final_copy, html_body=card_html,
                                                main_image=nginx_urls[0] if nginx_urls else None,
                                                image_alt=main_alt, gallery=nginx_urls,
                                                pdf_url=None, property_url=property_url,
                                                slug=make_friendly_slug(dev_name, cat, max_date_iso)
                                            )
                                            posted_categories_this_cycle.add(cat)
                                            processed_files.extend(img_files)
                                    else:
                                        logging.info(f"Skipped '{folder_name}' - Not Newsworthy.")
                                        processed_files.extend(img_files)
                            except Exception as e:
                                logging.error(f"Error in Image Processing Block for {dev_name}: {e}")
                                processed_files.extend(img_files)

                # --- B. Handle PDFs (With Ranking & Deduplication) ---
                pdf_candidates = [] # Buffer for finding the "Single Best" PDF

                for f_meta in pdf_files:
                    path = download_gdrive_file(gdrive_service, f_meta['id'], f_meta['name'], temp_dir)
                    
                    # Always mark as processed in Qdrant so we don't rescan forever, even if we filter it out later
                    processed_files.append(f_meta) 
                    
                    if path:
                        with fitz.open(path) as doc:
                            text = ""
                            if doc.page_count <= MAX_PDF_PAGES:
                                text = "".join([p.get_text("text") for p in doc])
                            
                            # --- HARD FILTER: Specific Units ---
                            text_header = text[:1000].lower()
                            filename_clean = f_meta['name'].lower()
                            unit_regex = r"\b(unit|unidad|depto|departamento|lote|lot)[\s\.\-\_]*([a-z]?[0-9]{1,4}|[a-z]{1,2}[\-\s]?[0-9]{1,4})\b"
                            
                            is_specific_unit = re.search(unit_regex, filename_clean) or re.search(unit_regex, text_header)
                            is_list = "list" in text_header or "lista" in text_header or "inventar" in text_header
                            
                            if is_specific_unit and not is_list:
                                logging.info(f"Skipping {f_meta['name']} - Detected specific unit.")
                                continue # Already added to processed_files
                            
                            if any(k in text.lower() for k in STRICT_KEYWORDS):
                                prompt = TEXT_ANALYSIS_PROMPT.format(dev_name=dev_name, text_chunk=text[:12000])
                                resp = call_llm(prompt, max_tokens=4096)
                                if resp:
                                    try:
                                        data = clean_and_parse_json(resp)
                                        if data and data.get('news_found'):
                                            raw_cat = data.get('category', 'General')
                                            cat = normalize_category(raw_cat)
                                            priority = PRIORITY_MAP.get(cat, 99)
                                            
                                            # Buffer this candidate
                                            pdf_candidates.append({
                                                "priority": priority,
                                                "category": cat,
                                                "data": data,
                                                "meta": f_meta,
                                                "path": path, # Keep path reference
                                                "filename": f_meta['name']
                                            })
                                        else:
                                            logging.info(f"No news found in {f_meta['name']}")
                                    except Exception as e:
                                        logging.error(f"Error parsing PDF JSON: {e}")

                # --- C. Select & Publish WINNER PDF ---
                if pdf_candidates:
                    # Sort candidates: 1. Priority (Ascending), 2. Filename (for stability)
                    pdf_candidates.sort(key=lambda x: (x['priority'], x['filename']))
                    
                    winner = pdf_candidates[0]
                    logging.info(f"🏆 Best PDF Selected: {winner['filename']} (Category: {winner['category']})")

                    # ── NEWS ALERT: Log for admin review ──
                    cat = winner['category']
                    if cat in ("Price", "Inventory", "Construction"):
                        append_news_alert(dev_name, cat,
                            winner['data'].get('short_title', f"{dev_name} {cat} Update"),
                            len(pdf_files),
                            city=display_city)
                    
                    # Log if we are suppressing others
                    if len(pdf_candidates) > 1:
                        skipped_names = [c['filename'] for c in pdf_candidates[1:]]
                        logging.info(f"Suppressing lower priority duplicates/files: {skipped_names}")

                    # Publish logic for the Winner
                    cat = winner['category']
                    data = winner['data']
                    f_meta = winner['meta']
                    path = winner['path']
                    
                    # Only publish if this category wasn't already covered by the Image Gallery
                    if cat in posted_categories_this_cycle:
                         logging.info(f"Skipping PDF Post: Category '{cat}' already posted via Images.")
                    else:
                        pdf_url = save_pdf_to_nginx(path)
                        pdf_icon = CATEGORY_ICONS.get(cat, "📄")
                        fallback_image = get_best_listing_image(qc, dev_name)
                        file_iso_date = f_meta.get('modifiedTime')
                        display_date = format_date_for_display(file_iso_date) if file_iso_date else datetime.now().strftime('%b %d')
                        
                        short_title = data.get('short_title', f"{dev_name} {cat} Update")
                        base_copy = data.get('twitter_copy') or ""
                        final_copy = f"{str(base_copy).strip()}{location_footer}"
                        
                        hero_image_html = ""
                        wf_image_data = None
                        if fallback_image:
                            hero_image_html = f'<div style="width: 100%; height: 200px; overflow: hidden;"><img src="{fallback_image["url"]}" alt="{fallback_image["alt_text"]}" style="width: 100%; height: 100%; object-fit: cover;" /></div>'
                            wf_image_data = {"nginx_url": fallback_image['url'], "alt_text": fallback_image['alt_text']}

                        pdf_html = f'''<div style="border: 1px solid #e1e8ed; border-radius: 16px; background: #ffffff; width: 100%; margin: 0 auto; overflow: hidden; font-family: system-ui, sans-serif; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">{hero_image_html}<div style="padding: 24px;"><div style="display: flex; align-items: center; margin-bottom: 16px;"><span style="font-size: 24px; margin-right: 12px;">{pdf_icon}</span><div><div style="color: #ff6314; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 1px;">{cat.upper()} UPDATE &middot; {display_date}</div><h2 style="margin: 4px 0 0 0; font-size: 20px; color: #1a1a1a; line-height: 1.3;">{short_title}</h2><div style="font-size: 13px; color: #6e7a89; margin-top: 4px;">📍 {display_city}, Mexico</div></div></div><div style="font-size: 16px; line-height: 1.6; color: #4a4a4a; white-space: pre-wrap;">{data.get('cms_html_body')}</div><div style="margin-top: 24px; padding-top: 18px; border-top: 1px solid #f0f0f0; display: flex; justify-content: space-between; align-items: center;"><a href="{pdf_url if pdf_url else '#'}" target="_blank" style="background-color: #f7f9fa; color: #536471; padding: 10px 18px; border-radius: 8px; text-decoration: none; font-weight: 600; font-size: 14px; border: 1px solid #e1e8ed; transition: all 0.2s; display: inline-flex; align-items: center;"><span style="margin-right: 6px;">📄</span> View Document</a><a href="{property_url}" style="color: #ff6314; font-weight: 700; text-decoration: none; font-size: 14px; display: inline-flex; align-items: center;">View Listing <span style="margin-left: 4px;">&rarr;</span></a></div></div></div>'''
                        
                        # ── Qdrant write (primary store) ──
                        fallback_img = (wf_image_data or {}).get('nginx_url')
                        fallback_alt = (wf_image_data or {}).get('alt_text', '')
                        store_news(
                            qc, dev_name=dev_name, city=display_city,
                            category=cat, short_title=short_title,
                            twitter_summary=final_copy, html_body=pdf_html,
                            main_image=fallback_img, image_alt=fallback_alt,
                            gallery=[], pdf_url=pdf_url, property_url=property_url,
                            slug=make_friendly_slug(dev_name, cat, file_iso_date or datetime.now().isoformat())
                        )
                        posted_categories_this_cycle.add(cat)

            # --- SAVE STATE (FIXED: Uses Named Vector "default") ---
            if processed_files:
                points = []
                for f in processed_files:
                    q_id = generate_qdrant_file_id(f['id'])
                    points.append(models.PointStruct(
                        id=q_id,
                        # FIX IS HERE: Enforce dictionary for named vector
                        vector={"default": DUMMY_VECTOR}, 
                        payload={
                            "drive_id": f['id'],
                            "filename": f['name'],
                            "md5_hash": f.get('md5Checksum', ''),
                            "processed_at": datetime.now().isoformat(),
                            "development": dev_name
                        }
                    ))
                try:
                    qc.upsert(collection_name=FILE_STATE_COLLECTION, points=points)
                    logging.info(f"✅ State Saved: Marked {len(points)} files as processed for {dev_name}.")
                except Exception as e:
                    logging.error(f"CRITICAL: Failed to save state to Qdrant: {e}")



# --- ENTRY POINT ---
if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Real Estate Intelligence Pipeline")
    parser.add_argument("--test", help="Manual Google Drive Folder URL to test")
    parser.add_argument("--name", help="Name of the development for test mode", default="Test Development")
    parser.add_argument("--rescan", action="store_true", help="Force rescan of all files from the last 31 days.")
    args = parser.parse_args()

    required_vars = ["QDRANT_URL", "QDRANT_API_KEY", "WEBFLOW_API_KEY", "WEBFLOW_COLLECTION_ID", "GOOGLE_API_KEY", "NGINX_BASE_URL"]
    if any(not os.getenv(v) for v in required_vars): sys.exit(1)
    if not IMAGE_STORAGE_PATH.exists(): IMAGE_STORAGE_PATH.mkdir(parents=True, exist_ok=True)

    gdrive_service = authenticate_gdrive()
    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    setup_all_collections(qc)
    ensure_timestamp_index(qc)

    if args.test:
        test_url = args.test
        test_name = args.name
        logging.info(f"--- TEST MODE ACTIVATED FOR: {test_name} ---")
        m = re.search(r"/folders/([^/?]+)", test_url)
        if not m: sys.exit(1)
        test_list_map = {normalize_text(test_name): "test-listing-id"} 
        test_city_map = {normalize_text("Test City"): "test-city-id"}
        test_meta = { test_name: { "drive_id": m.group(1), "property_url": "#test-link", "city": "Test City" } }
        try:
            process_development_updates(qc, gdrive_service, test_list_map, test_city_map, test_meta, force_test_mode=True)
            logging.info("--- Test Run Complete ---")
        except Exception as e:
            logging.critical(f"Test Run Failed: {e}", exc_info=True)
        sys.exit(0)

    logging.info("--- Starting Webflow Intelligence Daemon ---")
    while True:
        try:
            listing_map = build_webflow_lookup_map(WEBFLOW_DEV_COLLECTION_ID)
            city_map = build_webflow_lookup_map(WEBFLOW_CITIES_COLLECTION_ID)
            qdrant_meta = get_qdrant_metadata(qc)
            
            process_development_updates(
                qc, gdrive_service, listing_map, city_map, qdrant_meta, 
                force_test_mode=False, force_rescan=args.rescan
            )
            if args.rescan: args.rescan = False
        except Exception as e:
            logging.critical(f"Cycle Error: {e}", exc_info=True)
        time.sleep(CYCLE_SLEEP_SECONDS)
