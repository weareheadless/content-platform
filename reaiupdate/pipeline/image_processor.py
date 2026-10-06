# image_processor_v10.py - Intelligent, State-Aware Image Pipeline with Qdrant-Driven Logic
import os
import re
import io
import logging
import uuid
import argparse
import json
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image, ImageOps, UnidentifiedImageError
from dotenv import load_dotenv
from qdrant_client import QdrantClient, models
from qdrant_client.http.models import UpdateStatus
from pdf2image import convert_from_bytes
import tempfile
import imagehash
from slugify import slugify
import time
import ssl
import subprocess # Add this
import shutil     # Add this

# --- Deferred & Optional Imports ---
try:
    from google.cloud import vision
except ImportError:
    vision = None

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pillow_heif = None

try:
    import pypdf
except ImportError:
    pypdf = None

import google.auth
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from googleapiclient.errors import HttpError
from lib.shared_quota import GeminiVisionQuotaManager

load_dotenv()

# --- Configuration ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(threadName)s - %(filename)s:%(lineno)d - %(message)s')

# --- File & URL Paths ---
WEB_IMAGE_DIR = "/var/www/reai_images_webp"
WEB_FLOOR_PLAN_DIR = "/var/www/reai_floor_plans" # New
WEB_UNIT_IMAGE_DIR = "/var/www/reai_unit_images"   # New
BASE_IMAGE_URL = os.getenv("WEB_SERVER_BASE_URL", "https://static.casamigo.net/property-images")
BASE_FLOOR_PLAN_URL = os.getenv("BASE_FLOOR_PLAN_URL", "https://static.casamigo.net/floor-plans") # New
BASE_UNIT_IMAGE_URL = os.getenv("BASE_UNIT_IMAGE_URL", "https://static.casamigo.net/unit-images") # New
WEB_DOCUMENTS_DIR = "/var/www/reai_documents"
WEB_VIDEOS_DIR = "/var/www/reai_videos"
BASE_DOCUMENTS_URL = os.getenv("BASE_DOCUMENTS_URL", "https://static.casamigo.net/documents")
BASE_VIDEOS_URL = os.getenv("BASE_VIDEOS_URL", "https://static.casamigo.net/videos")
WEB_ASSETS_DIR = "/var/www/reai_assets"
BASE_ASSETS_URL = os.getenv("BASE_ASSETS_URL", "https://static.casamigo.net/assets")

DEV_INDEX_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "index.txt")
CACHE_FILE = "data/image_cache.json"

# --- Qdrant Configuration ---
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"

# --- Google Cloud & AI Configuration ---
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
LLM_VISION_MODEL = os.getenv("LLM_VISION_MODEL", "qwen/qwen3.7-plus")
USE_GOOGLE_VISION_AI = os.getenv("USE_GOOGLE_VISION_AI", "true").lower() == "true"
VISION_API_DAILY_LIMIT = int(os.getenv("VISION_API_DAILY_LIMIT", "90"))
VISION_API_BUDGET = int(os.getenv("VISION_API_BUDGET", 15))
GHOSTSCRIPT_PDF_COMPRESSION_LEVEL = os.getenv("GHOSTSCRIPT_PDF_COMPRESSION_LEVEL", "screen")



# --- Image Filtering & Processing Configuration ---
SIMILARITY_THRESHOLD = 2
COPY_FILE_PREFIX = "copy-of-"
SEO_LISTING_NAMESPACE_UUID = uuid.uuid5(uuid.NAMESPACE_DNS, 'rivieramaya.reai.seolisting')
UNDESIRABLE_CROP_OBJECTS = ["Lamp", "Ceiling fan", "Light fixture", "Smoke detector"]
MIN_CROP_AREA_RATIO = 0.3
POSITIVE_SCORING_OBJECTS = {
    "Swimming pool": 25, "Bed": 20, "Sofa": 20, "Window": 15, "Bathtub": 15,
    "Kitchen": 20, "Dining table": 15, "View": 25, "Beach": 30
}
NEGATIVE_SCORING_OBJECTS = {"Ceiling fan": -30, "Light fixture": -25, "Text": -25}



# --- Vision-First Categorization Constants ---
RESIDENCE_INDICATORS = {
    "bedroom", "master bedroom", "living room", "kitchen", "dining room", 
    "bathroom", "ensuite", "closet", "interior", "apartment", "condo", 
    "penthouse", "terrace", "balcony"
}

AMENITY_INDICATORS = {
    "swimming pool", "pool", "gym", "fitness center", "spa", "lobby", 
    "reception", "concierge", "rooftop", "garden", "courtyard", "facade", 
    "exterior", "building", "aerial", "drone", "cinema", "bar", "lounge"
}

FOLDER_PRIORITY_PROMPT = """
You are an AI efficient at sorting data for real estate processing.
I will provide a list of folder names/paths.
Assign a priority score (0-3) to each folder based on the likelihood of it containing high-value marketing images.

3 = High Priority: Files likely to be finished units, interiors, model units, or professional photos. (e.g., "Interiors", "Residences", "Showroom", "Deptos").
2 = Medium Priority: Amenities, exteriors, common areas. (e.g., "Amenities", "Pool", "Facade").
1 = Low Priority: Lifestyle shots, details, artistic close-ups.
0 = Ignore: Construction updates, events, parties, legal docs, blueprints.

Return ONLY a valid JSON object mapping the folder path to the integer score.
Example: {{"/images/interiors": 3, "/images/party_2023": 0}}
"""

SENIOR_EDITOR_PROMPT = """
You are a strict Senior Real Estate Photo Editor. Analyze this image for a property listing.

Your Goal: Select ONLY high-quality, wide-angle, marketable images.
Your Anti-Goal: REJECT close-ups (faucets, handles, corners), blurry photos, documents, construction sites, or messy rooms.

Return a JSON object with exactly these keys:
1. "is_gallery_material": Boolean (true/false).
   - TRUE: Wide shots of bedrooms, living rooms, kitchens, facades, pools, or gyms.
   - FALSE: Close-ups, details, textures, documents, or low-quality images.
2. "category": String. Choose ONE: "Residence", "Amenity", "Floorplan", "Other".
3. "tags": List of 5-10 descriptive SEO tags (e.g., "Modern Kitchen", "Ocean View", "Marble Flooring").
4. "amenities": List of amenities visible ONLY from this specific list: {amenity_list}.
5. "reasoning": A short sentence explaining your decision.
"""




# --- NEW: Folder Prioritization & Exclusion Keywords ---
HIGH_PRIORITY_FOLDER_KEYWORDS = [
    "residence", "residences", "apartment", "apartments", "condo", "condos",
    "unit", "units", "model", "prototype", "prototipo", "departamento",
    "residencia", "unidad", "unidades", "showroom", "interior"
]
MEDIUM_PRIORITY_FOLDER_KEYWORDS = [
    "amenities", "amenidades", "building", "exterior", "facade", "fachada",
    "views", "vistas", "common areas", "areas comunes", "pool", "gym", "lobby"
]
LOW_PRIORITY_FOLDER_KEYWORDS = ["lifestyle", "gallery", "galeria", "details", "detalles"]
EXCLUDED_FOLDER_KEYWORDS = [
    "event", "party", "ceremony", "inauguration", "fiesta", "evento",
    "groundbreaking", "ribbon cutting", "opening", "social", "reunion", "artist"
]

MAX_FILE_SIZE_BYTES = 4 * 1024 * 1024
MAX_PDF_SIZE_BYTES = 10 * 1024 * 1024
HASH_SIZE = 16
MAX_WORKERS = 1 # Increased for potentially faster I/O bound tasks
TARGET_WIDTHS = [1600, 1200, 800, 400]

# --- AI Prompts ---
AESTHETIC_SCORING_PROMPT = """
As a professional real estate photographer, analyze this image. Provide a JSON response with an "aesthetic_score" from 1 to 100 based on professional criteria (composition, lighting, clarity, focus, and overall marketing appeal). Also, provide a brief "reasoning" string explaining your score.
"""

MARKETABLE_FEATURE_PROMPT = """
You are a real estate marketing AI assistant. Analyze the provided image to identify marketable features and amenities.
Return a single JSON object with two keys:
1. "tags": A list of 5-10 descriptive, marketable tags. Focus on room types, key features, materials, and styles (e.g., "Master Bedroom", "Ocean View Balcony", "Marble Countertops", "Modern Kitchen", "Infinity Pool", "Lush Garden"). AVOID generic terms like "chair", "window", "lighting", "property", or "sky".
2. "amenities": A list of any specific, high-value amenities visible or clearly implied in the image. Use a predefined list of amenities: {amenity_list}. Only include amenities you are highly confident about. If none are present, return an empty list.
"""

COMPREHENSIVE_IMAGE_ANALYSIS_PROMPT = """
As a professional real estate marketing AI, analyze the provided image. Return a single, well-formed JSON object with the following keys:

1. "aesthetic_score": Integer 1-100. Rate high for wide, bright, clear room shots. Rate LOW (under 60) for close-ups, blurry images, or artistic "detail" shots that don't show the room layout.
2. "shot_type": Choose exactly ONE: "Wide Angle", "Standard", "Close-up", "Detail".
   - "Wide Angle": Shows the majority of a room, clear layout.
   - "Standard": Shows a specific area (e.g., just the bed, just the dining table).
   - "Close-up": Zoomed in on a specific object (e.g., a faucet, a lamp, a pillow).
   - "Detail": Texture shots, artistic blurs, or macro photography.
3. "reasoning": Brief explanation of the score.
4. "tags": List of 5-10 descriptive tags (e.g. "Master Bedroom", "Marble Floor").
5. "amenities": List of specific, high-value amenities visible from this list: {amenity_list}.

If the image is a "Close-up" or "Detail", assign an aesthetic_score of 40 or lower.
"""

MARKETABLE_AMENITIES_LIST = [
    "Swimming Pool", "Jacuzzi", "Gym", "Spa", "Rooftop Terrace", "Lounge", "Lobby",
    "Garden", "Beach Access", "Ocean View", "Parking", "Concierge", "Security",
    "Coworking Space", "Cinema Room", "Yoga Deck", "Fire Pit", "Grill Area"
]

# --- Caching and System User Helpers ---

def analyze_folder_structure_with_llm(_unused, file_list: list) -> dict:
    """
    Extracts unique folder paths from the file list and asks the LLM to rank them 
    by priority (3=High, 0=Ignore). Returns a dict: {folder_path: score}.
    """
    logging.info("Analyzing folder structure with LLM for prioritization...")
    
    unique_folders = list(set(
        os.path.dirname(f.get('full_path', '')) for f in file_list
    ))
    unique_folders = [f for f in unique_folders if f]
    if not unique_folders:
        return {}

    try:
        folder_str = json.dumps(unique_folders)
        text = _call_vision(FOLDER_PRIORITY_PROMPT + "\n\nFolders:\n" + folder_str)
        if text:
            priority_map = json.loads(text)
            logging.info(f"LLM prioritized {len(priority_map)} folders.")
            return priority_map
    except Exception as e:
        logging.warning(f"LLM Folder analysis failed: {e}. Falling back to keyword matching.")
    return {}

def analyze_folder_structure_optimized(file_list: list) -> dict:
    """
    Hybrid approach: Uses Regex/Keywords first (Free), then falls back to LLM 
    only for unknown folders. Returns {folder_path: score}.
    """
    logging.info("Analyzing folder structure with Optimized Hybrid approach...")
    priority_map = {}
    
    unique_folders = list(set(
        os.path.dirname(f.get('full_path', '')) for f in file_list
    ))
    unique_folders = [f for f in unique_folders if f]
    unknown_folders = []

    for folder in unique_folders:
        lower_folder = folder.lower()
        if any(k in lower_folder for k in HIGH_PRIORITY_FOLDER_KEYWORDS):
            priority_map[folder] = 3
        elif any(k in lower_folder for k in MEDIUM_PRIORITY_FOLDER_KEYWORDS):
            priority_map[folder] = 2
        elif any(k in lower_folder for k in LOW_PRIORITY_FOLDER_KEYWORDS):
            priority_map[folder] = 1
        elif any(k in lower_folder for k in EXCLUDED_FOLDER_KEYWORDS):
            priority_map[folder] = 0
        else:
            unknown_folders.append(folder)

    if unknown_folders:
        logging.info(f"Keywords failed for {len(unknown_folders)} folders. Asking LLM to classify them...")
        try:
            folder_str = json.dumps(unknown_folders)
            text = _call_vision(FOLDER_PRIORITY_PROMPT + "\n\nFolders:\n" + folder_str)
            if text:
                llm_map = json.loads(text)
                priority_map.update(llm_map)
        except Exception as e:
            logging.warning(f"LLM fallback analysis failed: {e}. Defaulting unknowns to Low Priority.")
            for f in unknown_folders:
                priority_map[f] = 1
    
    logging.info(f"Folder analysis complete. Mapped {len(priority_map)} folders.")
    return priority_map




def _get_prioritized_file_list(all_files: list, folder_priority_map: dict) -> list:
    """
    Assigns scores to files based on the LLM's folder analysis and sorts them.
    Files in 'High Priority' folders appear first in the list.
    """
    logging.info("Sorting file processing queue based on AI priorities...")
    prioritized_files = []

    for file in all_files:
        full_path = file.get('full_path', '')
        folder_path = os.path.dirname(full_path)
        
        # Get score from map, default to 1 (Low/Medium) if unknown
        priority = folder_priority_map.get(folder_path, 1)
        
        # Hard override for obviously bad keywords not caught by LLM
        if any(k in full_path.lower() for k in EXCLUDED_FOLDER_KEYWORDS):
            priority = -1
            
        file['processing_priority'] = priority
        if priority >= 0: # Filter out excluded
            prioritized_files.append(file)

    # Sort by priority (Desc), then by modification time (Desc - newest first)
    prioritized_files.sort(key=lambda x: (x['processing_priority'], x.get('modifiedTime', '')), reverse=True)
    
    logging.info(f"Queue established: {len(prioritized_files)} files queued for processing.")
    return prioritized_files

def _prioritize_and_filter_files(all_files: list, folder_priority_map: dict) -> list:
    """
    Assigns scores to files. Forces 'Showroom', 'Model', and 'Furnished' to the top.
    """
    logging.info("Sorting file processing queue...")
    prioritized_files = []

    # Explicit keywords that indicate the BEST images (Override the LLM)
    GOLD_MINE_KEYWORDS = ["showroom", "model", "prototipo", "amuebleado", "furnished", "piloto"]

    for file in all_files:
        full_path = file.get('full_path', '')
        folder_path = os.path.dirname(full_path)
        normalized_path = full_path.lower()
        
        # 1. Default score from LLM map
        priority = folder_priority_map.get(folder_path, 1)
        
        # 2. GOLD MINE OVERRIDE: If it's a showroom, force it to Priority 10 (Top)
        if any(k in normalized_path for k in GOLD_MINE_KEYWORDS):
            priority = 10
            
        # 3. Filter out exclusions
        if any(k in normalized_path for k in EXCLUDED_FOLDER_KEYWORDS):
            priority = -1
            
        file['processing_priority'] = priority
        if priority >= 0:
            prioritized_files.append(file)

    # Sort by priority (Desc), then by filename (to keep folder contents together)
    prioritized_files.sort(key=lambda x: (x['processing_priority'], x['name']), reverse=True)
    
    logging.info(f"Queue established: {len(prioritized_files)} files. Top priority example: {prioritized_files[0]['full_path']}")
    return prioritized_files

def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, 'r') as f: return json.load(f)
    return {}

def save_cache(cache_data):
    with open(CACHE_FILE, 'w') as f: json.dump(cache_data, f, indent=2)


def _download_drive_file_with_retries(drive_service, file_id: str, max_retries: int = 3):
    """
    Downloads a file from Google Drive, retrying on specific SSL errors.
    """
    last_exception = None
    for attempt in range(max_retries):
        try:
            logging.info(f"Attempting to download file ID {file_id} (Attempt {attempt + 1}/{max_retries})...")
            req = drive_service.files().get_media(fileId=file_id)
            file_bytes = io.BytesIO()
            downloader = MediaIoBaseDownload(file_bytes, req)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            
            file_bytes.seek(0)
            logging.info(f"Successfully downloaded file ID {file_id}.")
            return file_bytes # Success
        except ssl.SSLError as e:
            logging.warning(f"Caught a transient SSL Error on attempt {attempt + 1} for file {file_id}: {e}")
            last_exception = e
            time.sleep(2 ** attempt) # Exponential backoff: 1, 2, 4 seconds
        except Exception as e:
            # Catch other potential download errors but don't retry unless specified
            logging.error(f"A non-SSL error occurred during download for file {file_id}: {e}", exc_info=True)
            return None

    logging.error(f"Failed to download file {file_id} after {max_retries} attempts. Last error: {last_exception}")
    return None


def _resolve_real_file_id(drive_service, file_id: str) -> str:
    """
    Resolves a Google Drive file ID. If it's a shortcut, recursively resolves to the target ID.
    """
    try:
        # Request basic fields + shortcutDetails to find the target
        metadata = drive_service.files().get(fileId=file_id, fields='id, mimeType, shortcutDetails', supportsAllDrives=True).execute()
        
        if metadata.get('mimeType') == 'application/vnd.google-apps.shortcut':
            target_id = metadata.get('shortcutDetails', {}).get('targetId')
            if target_id:
                logging.info(f"Resolved Drive Shortcut {file_id} -> Target {target_id}")
                # Recursively resolve in case it's a shortcut to a shortcut
                return _resolve_real_file_id(drive_service, target_id)
        
        return file_id
    except Exception as e:
        logging.warning(f"Failed to resolve potential shortcut for ID {file_id}: {e}")
        return file_id


def _format_payload_for_qdrant(image_data: dict) -> dict:
    """
    Takes the raw processed image data from the pipeline and prepares it
    for Qdrant by removing internal-use keys and ensuring backward
    compatibility with downstream consumers.
    """
    # Create a copy to avoid modifying the original dict in the cache
    payload_item = image_data.copy()

    # FIX: Add the 'url' key for backward compatibility with webflow_sync.py
    # The sync script expects a top-level 'url' key for validation.
    if 'srcset' in payload_item and 'default' in payload_item['srcset']:
        payload_item['url'] = payload_item['srcset']['default']

    # Remove keys that should not be stored in the final public payload
    payload_item.pop('file_id', None)
    payload_item.pop('modified_time', None)
    return payload_item



# --- Core Helper Functions ---
def get_object_details(obj, img_width: int, img_height: int) -> dict | None:
    vertices = obj.bounding_poly.normalized_vertices
    if not vertices or len(vertices) < 4: return None
    x_coords = [v.x * img_width for v in vertices]
    y_coords = [v.y * img_height for v in vertices]
    min_x, max_x, min_y, max_y = min(x_coords), max(x_coords), min(y_coords), max(y_coords)
    area = (max_x - min_x) * (max_y - min_y)
    return {"name": obj.name, "score": obj.score, "relative_area": area / (img_width * img_height)}

def create_scene_fingerprint(vision_response, img_width: int, img_height: int) -> dict | None:
    if not vision_response or not hasattr(vision_response, 'localized_object_annotations'): return None
    objects = [get_object_details(obj, img_width, img_height) for obj in vision_response.localized_object_annotations]
    objects = sorted([o for o in objects if o], key=lambda x: x['relative_area'], reverse=True)
    if not objects: return None
    main_subject = objects[0]
    return {"primary_object_name": main_subject['name'], "primary_object_relative_area": round(main_subject['relative_area'], 3)}

def calculate_quality_score(vision_response, was_cropped: bool) -> int:
    score = 50
    if not vision_response: return score
    if vision_response.localized_object_annotations:
        all_objects = {obj.name for obj in vision_response.localized_object_annotations}
        for obj_name, points in POSITIVE_SCORING_OBJECTS.items():
            if obj_name in all_objects: score += points
        dominant_object = sorted(vision_response.localized_object_annotations, key=lambda o: (o.bounding_poly.normalized_vertices[2].x - o.bounding_poly.normalized_vertices[0].x) * (o.bounding_poly.normalized_vertices[2].y - o.bounding_poly.normalized_vertices[0].y), reverse=True)[0]
        if dominant_object.name in NEGATIVE_SCORING_OBJECTS: score += NEGATIVE_SCORING_OBJECTS[dominant_object.name]
    if vision_response.text_annotations and len(vision_response.text_annotations[0].description) > 25:
        score += NEGATIVE_SCORING_OBJECTS.get("Text", -25)
    if was_cropped: score -= 10
    return max(0, score)

def is_visually_similar(new_hash, existing_hashes: list, threshold: int, lock: threading.Lock) -> bool:
    with lock:
        for h in existing_hashes:
            if (new_hash - h) <= threshold: return True
        return False

def sanitize_name_part(name_part: str) -> str:
    s = slugify(name_part)
    return s if s else "untitled"

def generate_seo_listing_id(dev_name: str) -> str:
    return str(uuid.uuid5(SEO_LISTING_NAMESPACE_UUID, dev_name.lower().strip()))

def _parse_google_drive_folder_id(drive_url: str) -> str | None:
    match = re.search(r'([a-zA-Z0-9_-]{25,})', drive_url)
    return match.group(1) if match else None

def _parse_google_drive_file_id(drive_url: str) -> str | None:
    """Extracts the file ID from various Google Drive URL formats."""
    if not isinstance(drive_url, str): return None
    # This regex is designed to find the typical base64-like file ID.
    match = re.search(r'/file/d/([a-zA-Z0-9_-]{25,})', drive_url)
    return match.group(1) if match else None

def _read_development_index(file_path: str) -> dict:
    dev_map = {}
    if not os.path.exists(file_path):
        logging.error(f"Development index file not found: {file_path}")
        return dev_map
    with open(file_path, 'r', encoding='utf-8') as f:
        for line in f:
            if '|' in line:
                dev_name, drive_url = [part.strip() for part in line.split('|', 1)]
                if dev_name and (folder_id := _parse_google_drive_folder_id(drive_url)):
                    dev_map[dev_name] = folder_id
    logging.info(f"Loaded {len(dev_map)} developments from index file.")
    return dev_map

def _get_google_drive_service():
    try:
        creds, _ = google.auth.default(scopes=['https://www.googleapis.com/auth/drive.readonly'])
        return build('drive', 'v3', credentials=creds)
    except Exception as e:
        logging.error(f"Failed to authenticate with Google Drive API: {e}", exc_info=True)
        return None

def _get_vision_client():
    if not vision: return None
    try: return vision.ImageAnnotatorClient()
    except Exception as e:
        logging.error(f"Failed to initialize Google Vision Client: {e}", exc_info=True)
        return None

def _get_all_image_files_recursive(drive_service, folder_id: str) -> list:
    all_image_files, folders_to_explore = [], [(folder_id, "")]
    relevant_mimes = ['image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif']
    image_extensions = ['.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif']
    while folders_to_explore:
        current_id, prefix = folders_to_explore.pop(0)
        try:
            res = drive_service.files().list(q=f"'{current_id}' in parents and trashed=false", fields="files(id, name, mimeType, modifiedTime)", supportsAllDrives=True, includeItemsFromAllDrives=True, pageSize=1000).execute()
            for item in res.get('files', []):
                if item.get('mimeType') == 'application/vnd.google-apps.folder':
                    folders_to_explore.append((item['id'], f"{prefix}/{item['name']}".strip("/")))
                elif item.get('mimeType') in relevant_mimes or any(item['name'].lower().endswith(ext) for ext in image_extensions):
                    item['full_path'] = f"{prefix}/{item['name']}".strip("/")
                    all_image_files.append(item)
        except HttpError as e: logging.error(f"GDrive API error for folder '{current_id}': {e}")
    logging.info(f"Discovered {len(all_image_files)} potential image files.")
    return all_image_files

def get_comprehensive_image_analysis(vision_client, image_content: bytes, vision_quota_manager):
    if not all([vision_client, vision, vision_quota_manager]): return None
    image = vision.Image(content=image_content)
    features = [vision.Feature(type_=vision.Feature.Type.OBJECT_LOCALIZATION, max_results=10), vision.Feature(type_=vision.Feature.Type.TEXT_DETECTION, max_results=1)]
    request = vision.AnnotateImageRequest(image=image, features=features)
    try:
        response = vision_client.annotate_image(request=request)
        vision_quota_manager.record_call()
        if response.error.message: raise Exception(f"Vision API error: {response.error.message}")
        return response
    except Exception as e:
        logging.error(f"Vision API call failed: {e}", exc_info=True)
        return None

# ── OpenRouter helper (replaces Gemini for all image LLM calls) ──────────
_openrouter_client = None
def _or():
    global _openrouter_client
    if _openrouter_client is None:
        from openai import OpenAI
        _openrouter_client = OpenAI(
            api_key=OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
            default_headers={"HTTP-Referer": "https://casamigo.net", "X-Title": "REAI Image Processor"},
        )
    return _openrouter_client


def _call_vision(prompt: str, image_bytes: bytes | None = None) -> str | None:
    """Call the vision model via OpenRouter with an optional image."""
    client = _or()
    content: list[dict] = [{"type": "text", "text": prompt}]
    if image_bytes:
        import base64
        from io import BytesIO
        img = Image.open(BytesIO(image_bytes))
        # Resize to max 2048px on the longest side to save tokens
        w, h = img.size
        if w > 2048 or h > 2048:
            scale = 2048 / max(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    try:
        completion = client.chat.completions.create(
            model=LLM_VISION_MODEL,
            messages=[{"role": "user", "content": content}],
            response_format={"type": "json_object"},
            timeout=120,
        )
        return completion.choices[0].message.content
    except Exception as e:
        logging.error("OpenRouter vision call failed: %s", e, exc_info=True)
        return None


# ── Image analysis functions (now use _call_vision instead of Gemini) ────

def get_aesthetic_score(_unused, image_content: bytes) -> dict:
    default_response = {"aesthetic_score": 50, "reasoning": "Aesthetic analysis unavailable."}
    try:
        text = _call_vision(AESTHETIC_SCORING_PROMPT, image_content)
        if text: return json.loads(text)
    except Exception as e:
        logging.error(f"Aesthetic scoring error: {e}", exc_info=True)
    return default_response

def get_enhanced_tags_and_amenities(_unused, image_content: bytes) -> dict:
    default_response = {"tags": [], "amenities": []}
    try:
        prompt = MARKETABLE_FEATURE_PROMPT.format(amenity_list=", ".join(MARKETABLE_AMENITIES_LIST))
        text = _call_vision(prompt, image_content)
        if text:
            result = json.loads(text)
            if isinstance(result.get('tags'), list) and isinstance(result.get('amenities'), list):
                return result
    except Exception as e:
        logging.error(f"Enhanced tagging error: {e}", exc_info=True)
    return default_response

def get_comprehensive_gemini_analysis(_unused, image_content: bytes) -> dict:
    """
    Performs a single LLM call (via OpenRouter) to get aesthetic score, reasoning, tags, and amenities.
    """
    default_response = {
        "aesthetic_score": 50,
        "reasoning": "AI analysis unavailable.",
        "tags": [],
        "amenities": []
    }
    try:
        prompt = COMPREHENSIVE_IMAGE_ANALYSIS_PROMPT.format(amenity_list=", ".join(MARKETABLE_AMENITIES_LIST))
        text = _call_vision(prompt, image_content)
        if text:
            result = json.loads(text)
            if all(k in result for k in default_response.keys()):
                return result
            logging.warning("LLM response missing expected keys. Using default.")
        return default_response
    except Exception as e:
        logging.error(f"Comprehensive LLM analysis error: {e}", exc_info=True)
        return default_response


def generate_alt_text(fingerprint: dict | None, tags: list) -> str:
    if not tags and (not fingerprint or not fingerprint.get("primary_object_name")):
        return "A high-quality image of the property."
    if tags:
        primary_feature = tags[0]
        secondary_features = [tag for tag in tags[1:3]]
        return f"Image of a {primary_feature}, featuring {' and '.join(secondary_features)}." if secondary_features else f"Image of a {primary_feature}."
    return f"A view of a {fingerprint['primary_object_name']}."


def process_single_image(file_info: dict, dev_name: str, sane_dev_name: str, drive_service, vision_client, vision_quota_manager, shared_state: dict):
    """
    Simplified Worker: Uses Gemini as a "Senior Editor" to Filter, Categorize, and Tag.
    """
    original_filename = file_info.get('name', 'unknown.jpg')
    file_id = file_info['id']

    try:
        # 1. Download Image
        original_image_bytes = _download_drive_file_with_retries(drive_service, file_id)
        if original_image_bytes is None: return None

        with Image.open(original_image_bytes) as img:
            # 2. Fast Deduplication (Hash)
            img_hash = imagehash.dhash(img.resize((HASH_SIZE, HASH_SIZE), Image.Resampling.LANCZOS))
            if is_visually_similar(img_hash, shared_state['hashes'], SIMILARITY_THRESHOLD, shared_state['lock']):
                return None # Skip visual duplicates
            with shared_state['lock']: shared_state['hashes'].append(img_hash)

            # 3. Prepare for API
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB": img = img.convert("RGB")
            ai_view_img = img.copy()
            ai_view_img.thumbnail((768, 768)) # Resize to max 768px
            api_compatible_bytes = io.BytesIO()
            ai_view_img.save(api_compatible_bytes, format='JPEG', quality=80)
            image_content = api_compatible_bytes.getvalue()

            # 4. ASK THE EDITOR (Gemini)
            # We insert the list of amenities so it knows what to look for.
            formatted_prompt = SENIOR_EDITOR_PROMPT.format(
                amenity_list=", ".join(MARKETABLE_AMENITIES_LIST)
            )

            try:
                text = _call_vision(formatted_prompt, image_content)
                editor_decision = json.loads(text) if text else {}
            except Exception as e:
                logging.error(f"AI Error on '{original_filename}': {e}")
                return None

            # 5. THE FILTER: If AI says "False", we drop it immediately.
            if not editor_decision.get("is_gallery_material", False):
                logging.info(f"REJECTED '{original_filename}': {editor_decision.get('reasoning', 'AI rejected.')}")
                return None

            # 6. Map Category
            raw_cat = editor_decision.get("category", "Other")
            if raw_cat == "Residence":
                final_category = "residence_primary"
            elif raw_cat == "Amenity":
                final_category = "amenities"
            else:
                final_category = "uncategorized"

            # 7. Generate Alt Text
            tags = editor_decision.get("tags", [])
            amenities = editor_decision.get("amenities", [])
            
            if amenities:
                alt_text = f"Image of {amenities[0]} at {dev_name}, featuring {', '.join(tags[:2])}."
            elif tags:
                alt_text = f"View of {tags[0]} at {dev_name}, showcasing {', '.join(tags[1:3])}."
            else:
                alt_text = f"Property image of {dev_name}"

            logging.info(f"ACCEPTED '{original_filename}' as {final_category.upper()}. Tags: {len(tags)}")

            # 8. SRCSET Generation & Saving
            # (This ensures the file actually gets written to disk)
            target_dev_folder = os.path.join(WEB_IMAGE_DIR, sane_dev_name)
            base_name_part = sanitize_name_part(os.path.splitext(original_filename)[0])
            counter = 1
            final_name = base_name_part
            
            with shared_state['lock']:
                while f"{final_name}-1200w.webp" in shared_state['filenames']:
                    final_name = f"{base_name_part}-{counter}"
                    counter += 1
                for w in TARGET_WIDTHS:
                    shared_state['filenames'].add(f"{final_name}-{w}w.webp")

            srcset = {}
            generated_files = False
            for width in TARGET_WIDTHS:
                if img.width < width: continue
                resized_img = img.resize((width, int(width * img.height / img.width)), Image.Resampling.LANCZOS)
                buffer = io.BytesIO()
                resized_img.save(buffer, 'webp', quality=85)
                if buffer.getbuffer().nbytes <= MAX_FILE_SIZE_BYTES:
                    webp_filename = f"{final_name}-{width}w.webp"
                    target_path = os.path.join(target_dev_folder, webp_filename)
                    with open(target_path, 'wb') as f_out: f_out.write(buffer.getbuffer())
                    srcset[f"{width}w"] = f"{BASE_IMAGE_URL}/{sane_dev_name}/{webp_filename}"
                    generated_files = True

            if not generated_files: return None

            # 9. Final Payload
            processed_data = {
                "file_id": file_id,
                "modified_time": file_info.get('modifiedTime'),
                "quality_score": 85, # AI Approved = High Score
                "ai_category": final_category,
                "alt_text": alt_text,
                "tags": tags,
                "amenities": amenities,
                "vision_analysis": {
                    "reasoning": editor_decision.get("reasoning", "")
                },
                "srcset": {"default": srcset.get("1200w", next(iter(srcset.values()))), **srcset}
            }
            return processed_data

    except Exception as e:
        logging.error(f"Error processing '{original_filename}': {e}")
        return None



def categorize_drive_files(prioritized_files: list) -> dict:
    """
    Takes a pre-prioritized list of files and sorts them into functional buckets
    (amenities, bedrooms, etc.) based on keywords in their paths. This helps in
    building a varied and balanced image gallery.
    """
    logging.info("Categorizing prioritized files into functional buckets for variety...")
    keyword_map = {
        "amenities": ["pool", "gym", "spa", "rooftop", "amenity", "alberca", "gimnasio", "jacuzzi", "lounge", "lobby", "garden", "beach", "terraza", "amenidades", "alverca"],
        "bedrooms": ["bedroom", "master", "recamara", "habitacion", "suite"],
        "building_views": ["exterior", "facade", "fachada", "drone", "aerial", "view", "vista", "frente", "atras", "paisaje", "entrada"],
        "common_spaces": ["living", "kitchen", "dining", "sala", "cocina", "comedor", "lobby", "lounge", "showroom", "interior", "recepcion"]
    }
    buckets = {key: [] for key in keyword_map}; buckets["uncategorized"] = []

    # The incoming list is already sorted by importance. This step just buckets them.
    for file in prioritized_files:
        normalized_path = re.sub(r'[^a-z0-9]+', ' ', file.get('full_path', '').lower())
        assigned = False
        for category, keywords in keyword_map.items():
            if any(f" {keyword} " in f" {normalized_path} " for keyword in keywords):
                buckets[category].append(file); assigned = True; break
        if not assigned: buckets["uncategorized"].append(file)

    for category, files in buckets.items(): logging.info(f"  - {category.capitalize()} bucket: {len(files)} files")
    return buckets


def _process_file_list(files_to_process: list, target_count: int, quality_threshold: int, shared_state: dict, cache: dict, exclusion_list: set, **kwargs) -> list:
    """
    Processes a list of files to find a target number of high-quality images.
    Leverages a cache and a thread pool, and correctly cancels pending jobs.
    """
    processed_results, uncached_files = [], []
    for file in files_to_process:
        if file['id'] in exclusion_list:
            continue
        if file['id'] in cache and cache[file['id']].get('quality_score', 0) >= quality_threshold:
            processed_results.append(cache[file['id']])
            exclusion_list.add(file['id'])
        else:
            uncached_files.append(file)

    if len(processed_results) >= target_count:
        return processed_results[:target_count]

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_file = {
            executor.submit(process_single_image, file, shared_state=shared_state, **kwargs): file
            for file in uncached_files
        }
        for future in as_completed(future_to_file):
            # Check if we have met our target *before* processing the next result
            if len(processed_results) >= target_count:
                # --- CORRECTED CANCELLATION LOGIC ---
                # Iterate over the keys of the dictionary (the Future objects)
                # and cancel any that are not yet finished.
                for f in future_to_file:
                    if not f.done():
                        f.cancel()
                # --- END OF FIX ---
                break # Exit the loop immediately

            try:
                result = future.result()
                if result:
                    cache[result['file_id']] = result
                    if result.get('quality_score', 0) >= quality_threshold:
                        processed_results.append(result)
                        exclusion_list.add(result['file_id'])
            except Exception as e:
                # future.result() can raise an exception if the task itself failed
                logging.error(f"'{future_to_file[future]['name']}' generated an exception in its thread: {e}")

    return processed_results[:target_count]



def _run_full_mode(prioritized_files, qc, point_id, cache, shared_state, payload, **kwargs):
    logging.info("--- Executing Vision-First 'Hunter' Workflow ---")
    
    # Targets
    TARGET_RESIDENCE = 12
    TARGET_AMENITY = 8
    QUALITY_THRESHOLD = 60
    BATCH_SIZE = 5 # Submit jobs in small batches to save API calls once targets are met
    
    # Result Buckets
    collected_residence = []
    collected_amenities = []
    
    # 1. Check Cache First
    # We check the cache to see if we already have categorized images that meet criteria
    exclusion_list = set()
    uncached_files = []
    
    for file in prioritized_files:
        f_id = file['id']
        if f_id in cache:
            cached_item = cache[f_id]
            # Only use if quality is good
            if cached_item.get('quality_score', 0) >= QUALITY_THRESHOLD:
                cat = cached_item.get('ai_category', 'uncategorized')
                
                if cat == 'residence_primary' and len(collected_residence) < TARGET_RESIDENCE:
                    collected_residence.append(cached_item)
                    exclusion_list.add(f_id)
                elif cat == 'amenities' and len(collected_amenities) < TARGET_AMENITY:
                    collected_amenities.append(cached_item)
                    exclusion_list.add(f_id)
        
        if f_id not in exclusion_list:
            uncached_files.append(file)

    logging.info(f"Cache hit: Found {len(collected_residence)} residences and {len(collected_amenities)} amenities.")

    # 2. Process Uncached Files (The Hunter Loop)
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        file_index = 0
        total_files = len(uncached_files)
        
        while file_index < total_files:
            # Check if we have met ALL targets
            if len(collected_residence) >= TARGET_RESIDENCE and len(collected_amenities) >= TARGET_AMENITY:
                logging.info("Targets met! Stopping processing early.")
                break

            # Prepare a batch
            batch_files = uncached_files[file_index : file_index + BATCH_SIZE]
            file_index += BATCH_SIZE
            
            futures = {executor.submit(process_single_image, f, shared_state=shared_state, **kwargs): f for f in batch_files}
            
            for future in as_completed(futures):
                try:
                    result = future.result()
                    if result:
                        cache[result['file_id']] = result # Update cache
                        
                        if result.get('quality_score', 0) >= QUALITY_THRESHOLD:
                            cat = result.get('ai_category', 'uncategorized')
                            
                            if cat == 'residence_primary' and len(collected_residence) < TARGET_RESIDENCE:
                                collected_residence.append(result)
                                logging.info(f"Found Valid Residence ({len(collected_residence)}/{TARGET_RESIDENCE})")
                            
                            elif cat == 'amenities' and len(collected_amenities) < TARGET_AMENITY:
                                collected_amenities.append(result)
                                logging.info(f"Found Valid Amenity ({len(collected_amenities)}/{TARGET_AMENITY})")
                except Exception as e:
                    logging.error(f"Batch processing error: {e}")

    # 3. Update Qdrant
    # Format for Qdrant (strip internal keys)
    formatted_residence = [_format_payload_for_qdrant(img) for img in collected_residence]
    formatted_amenities = [_format_payload_for_qdrant(img) for img in collected_amenities]
    
    # Combine all amenities found
    all_images = collected_residence + collected_amenities
    discovered_amenities_list = {amenity for img in all_images for amenity in img.get('amenities', [])}

    # Sort by score
    formatted_residence.sort(key=lambda x: x.get('quality_score', 0), reverse=True)
    formatted_amenities.sort(key=lambda x: x.get('quality_score', 0), reverse=True)

    payload_update = {
        "images": formatted_residence, # This maps to 'residence_primary' logic
        "amenity_showcase_images": formatted_amenities,
        "amenities_list": list(discovered_amenities_list),
        "image_count": len(formatted_residence),
        "last_image_sync_timestamp": datetime.now().isoformat()
    }
    
    payload.update(payload_update)
    qc.set_payload(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, payload=payload, points=[point_id], wait=True)
    logging.info(f"Qdrant Updated: {len(formatted_residence)} Residences, {len(formatted_amenities)} Amenities.")


def _run_amenity_only_mode(categorized_files, qc, point_id, payload, cache, shared_state, **kwargs):
    logging.info("--- Executing Amenity-Only Mode Workflow ---")
    AMENITY_SHOWCASE_TARGET, QUALITY_THRESHOLD = 5, 65
    exclusion_list = set()

    new_amenity_images = _process_file_list(categorized_files["amenities"], AMENITY_SHOWCASE_TARGET, QUALITY_THRESHOLD, shared_state, cache, exclusion_list, **kwargs)
    if len(new_amenity_images) < AMENITY_SHOWCASE_TARGET:
        needed = AMENITY_SHOWCASE_TARGET - len(new_amenity_images)
        found = _process_file_list(categorized_files["uncategorized"], needed, QUALITY_THRESHOLD, shared_state, cache, exclusion_list, **kwargs)
        new_amenity_images.extend(found)

    if not new_amenity_images:
        logging.warning(f"Could not find any new amenity images for '{kwargs['dev_name']}'. No update performed.")
        return

    discovered_amenities = {amenity for img in new_amenity_images for amenity in img.get('amenities', [])}
    # <<< CHANGE: Combine with existing amenities from the payload
    discovered_amenities.update(payload.get('amenities_list', []))
    
    formatted_amenity_showcase = [_format_payload_for_qdrant(img) for img in new_amenity_images]
    formatted_amenity_showcase.sort(key=lambda x: x.get('quality_score', 0), reverse=True)

    # <<< CHANGE: Instead of creating a new payload, UPDATE the existing one.
    update_payload = {
        "amenity_showcase_images": formatted_amenity_showcase,
        "amenities_list": list(discovered_amenities),
        "last_image_sync_timestamp": datetime.now().isoformat()
    }
    payload.update(update_payload)
    
    qc.set_payload(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, payload=payload, points=[point_id], wait=True)
    logging.info(f"Qdrant updated for '{kwargs['dev_name']}' with {len(formatted_amenity_showcase)} new amenity showcase images. All other fields preserved.")


def _convert_image_to_webp_and_save(
    drive_service,
    file_id: str,
    sane_dev_name: str,
    file_base_name: str
) -> str | None:
    """
    Handles only image files. Downloads, converts to WebP, saves, and returns the new URL.
    This is a renamed and focused version of the original _process_and_save_drive_file.
    """
    image_bytes = _download_drive_file_with_retries(drive_service, file_id)
    if not image_bytes: return None

    try:
        with Image.open(image_bytes) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB": img = img.convert("RGB")

            target_dev_folder = os.path.join(WEB_ASSETS_DIR, sane_dev_name)
            os.makedirs(target_dev_folder, exist_ok=True)

            webp_filename = f"{file_base_name}.webp"
            target_path = os.path.join(target_dev_folder, webp_filename)
            img.save(target_path, 'webp', quality=85)

            return f"{BASE_ASSETS_URL}/{sane_dev_name}/{webp_filename}"
    except (UnidentifiedImageError, Exception) as e:
        logging.error(f"Failed to process file ID {file_id} as an image: {e}", exc_info=True)
        return None




def _process_drive_url_intelligently(
    drive_url: str,
    drive_service,
    sane_dev_name: str,
    field_name: str
) -> str:
    """
    The new intelligent dispatcher. It inspects the file's MIME type to decide
    whether to convert it to WebP, compress it as a PDF, or save it as-is.
    Updated to handle Google Drive Shortcuts.
    """
    if not drive_url or "drive.google.com" not in drive_url:
        return drive_url

    # 1. Parse the ID from the URL
    raw_file_id = _parse_google_drive_file_id(drive_url)
    if not raw_file_id:
        logging.warning(f"Could not parse file ID from URL: {drive_url}")
        return drive_url

    # 2. Resolve the ID (Handles Shortcuts)
    file_id = _resolve_real_file_id(drive_service, raw_file_id)

    try:
        # --- The core of the new logic: Get the file's metadata using the RESOLVED ID ---
        metadata = drive_service.files().get(fileId=file_id, fields='name, mimeType', supportsAllDrives=True).execute()
        mime_type = metadata.get('mimeType', '')
        original_filename = metadata.get('name', f"{field_name}-{uuid.uuid4().hex[:6]}")
        logging.info(f"Processing '{original_filename}' (MIME: {mime_type}) for field '{field_name}'.")

        # --- Decision Routing based on MIME Type ---
        IMAGE_MIMES = ['image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif']
        VIDEO_MIMES = ['video/mp4', 'video/quicktime', 'video/x-msvideo']
        PDF_MIME = 'application/pdf'

        if mime_type in IMAGE_MIMES:
            # It's a true image; convert it to WebP for optimization.
            logging.info(f"'{original_filename}' is an image. Converting to WebP.")
            file_base_name = f"{sane_dev_name}-{slugify(os.path.splitext(original_filename)[0])}"
            # We pass the resolved file_id directly
            new_url = _convert_image_to_webp_and_save(drive_service, file_id, sane_dev_name, file_base_name)
            return new_url or drive_url

        elif mime_type == PDF_MIME:
            # It's a PDF; handle with potential compression.
            logging.info(f"'{original_filename}' is a PDF. Routing to PDF handler.")
            return _compress_and_save_pdf(
                drive_url, drive_service, WEB_DOCUMENTS_DIR, BASE_DOCUMENTS_URL, sane_dev_name, file_id=file_id
            )

        elif mime_type in VIDEO_MIMES:
            # It's a video; save it to the video directory.
            logging.info(f"'{original_filename}' is a video. Saving as-is.")
            return _process_generic_drive_file(
                drive_url, drive_service, WEB_VIDEOS_DIR, BASE_VIDEOS_URL, sane_dev_name, file_id=file_id
            )

        else: # application/vnd.ms-excel, etc.
            # It's a document (or anything else); save it as-is to the documents directory.
            logging.info(f"'{original_filename}' is a document/asset. Saving as-is.")
            return _process_generic_drive_file(
                drive_url, drive_service, WEB_DOCUMENTS_DIR, BASE_DOCUMENTS_URL, sane_dev_name, file_id=file_id
            )

    except Exception as e:
        logging.error(f"Failed to intelligently process Drive URL {drive_url}: {e}", exc_info=True)
        return drive_url


def _process_and_update_all_drive_urls(qc: QdrantClient, point_id: str, payload: dict, dev_name: str, drive_service) -> dict:
    """
    (Version 2.0) Scans the payload for Google Drive URLs, uses an intelligent dispatcher
    to process each file based on its actual type, and updates Qdrant.
    This version makes NO assumptions about file types based on field names.
    """
    logging.info(f"Scanning all payload fields for unprocessed Drive URLs for '{dev_name}'...")
    sane_dev_name = sanitize_name_part(dev_name)
    final_update_payload = {}
    was_updated = False

    # Define all fields that might contain a Drive URL.
    # The dispatcher will handle the type, so we just need one list.
    URL_FIELDS_TO_CHECK = [
        "master_plan_url", "availability_map_url", "brochure_url", "price_list_url",
        "finishes_list_url", "technical_specs_url", "developer_profile_url",
        "financing_plan_url", "video_tour_url"
    ]

    # --- 1. Process Top-Level URL Fields ---
    for field_name in URL_FIELDS_TO_CHECK:
        original_url = payload.get(field_name)
        if isinstance(original_url, str) and "drive.google.com" in original_url:
            new_url = _process_drive_url_intelligently(
                drive_url=original_url,
                drive_service=drive_service,
                sane_dev_name=sane_dev_name,
                field_name=field_name
            )
            if new_url != original_url:
                final_update_payload[field_name] = new_url
                was_updated = True

    # --- 2. Process Nested URLs in 'unit_inventory_map' (using the same intelligent logic) ---
    original_unit_map = payload.get('unit_inventory_map')
    if isinstance(original_unit_map, list):
        new_unit_map, unit_map_changed = [], False

        for unit_data in original_unit_map:
            if not isinstance(unit_data, dict):
                new_unit_map.append(unit_data); continue

            unit_copy = unit_data.copy()

            # Process floor_plan_url
            fp_url = unit_copy.get('floor_plan_url')
            if fp_url and "drive.google.com" in fp_url:
                new_fp_url = _process_drive_url_intelligently(fp_url, drive_service, sane_dev_name, "floor-plan")
                if new_fp_url != fp_url:
                    unit_copy['floor_plan_url'] = new_fp_url
                    unit_map_changed = True

            # Process image_urls list
            img_urls = unit_copy.get('image_urls')
            if isinstance(img_urls, list):
                new_img_urls, list_changed = [], False
                for img_url in img_urls:
                    if img_url and "drive.google.com" in img_url:
                        new_url = _process_drive_url_intelligently(img_url, drive_service, sane_dev_name, "unit-image")
                        if new_url != img_url: list_changed = True
                        new_img_urls.append(new_url)
                    else:
                        new_img_urls.append(img_url)
                if list_changed:
                    unit_copy['image_urls'] = new_img_urls
                    unit_map_changed = True

            new_unit_map.append(unit_copy)

        if unit_map_changed:
            final_update_payload['unit_inventory_map'] = new_unit_map
            was_updated = True

    # --- 3. Perform Qdrant Update only if changes were made ---
    if was_updated:
        logging.info(f"Found {len(final_update_payload)} field(s) to update for '{dev_name}'. Sending update to Qdrant.")
        try:
            update_result = qc.set_payload(
                collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                payload=final_update_payload,
                points=[point_id], wait=True
            )
            if update_result.status == UpdateStatus.COMPLETED:
                logging.info(f"SUCCESS: Qdrant payload successfully updated for {dev_name}.")
                payload.update(final_update_payload)
            else:
                logging.error(f"FAILURE: Qdrant update for {dev_name} did not complete. Status: {update_result.status}")
        except Exception as e:
            logging.error(f"CRITICAL FAILURE: An exception occurred while updating Qdrant for {dev_name}: {e}", exc_info=True)
    else:
        logging.info(f"No unprocessed Drive URLs found for '{dev_name}'. No update needed.")

    return payload



def process_development_images(dev_name: str, drive_folder_id: str, qc: QdrantClient, drive_service, vision_client, vision_quota_manager, cache: dict, args):
    logging.info(f"--- Starting processing for: {dev_name} ---")
    point_id = generate_seo_listing_id(dev_name)
    
    try:
        existing_points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[point_id], with_payload=True)
        payload = existing_points[0].payload.copy() if existing_points else {}
    except Exception as e:
        payload = {}

    if args.force_resync:
        logging.info("Force Resync: Clearing existing image data.")
        payload.pop('images', None)
        payload.pop('amenity_showcase_images', None)

    # [EXISTING DRIVE URL PROCESSING LOGIC]
    payload = _process_and_update_all_drive_urls(qc, point_id, payload, dev_name, drive_service)

    if payload.get("images") and payload.get("amenity_showcase_images"):
        logging.info(f"'{dev_name}' gallery is already full. Skipping.")
        return

    # --- STEP 1: Fetch All Files ---
    all_drive_files = _get_all_image_files_recursive(drive_service, drive_folder_id)
    if not all_drive_files:
        logging.warning(f"No images found for '{dev_name}'."); return

    # --- STEP 2: Analyze Folders with LLM (Cost Optimization) ---
    # We ask Gemini to rank folders so we scan the most likely ones first.
    folder_priority_map = analyze_folder_structure_optimized(all_drive_files)

    # --- STEP 3: Create Prioritized Processing Queue ---
    prioritized_files = _get_prioritized_file_list(all_drive_files, folder_priority_map)

    # --- STEP 4: Execute Vision-First Hunter Loop ---
    sane_dev_name = sanitize_name_part(dev_name)
    os.makedirs(os.path.join(WEB_IMAGE_DIR, sane_dev_name), exist_ok=True)
    
    shared_state = {'hashes': [], 'fingerprints': [], 'filenames': set(), 'lock': threading.Lock()}
    common_args = {
        "dev_name": dev_name, "sane_dev_name": sane_dev_name, "drive_service": drive_service,
        "vision_client": vision_client, "vision_quota_manager": vision_quota_manager
    }

    try:
        # We rely on the single 'full mode' to hunt for both categories intelligently
        _run_full_mode(prioritized_files, qc, point_id, cache, shared_state, payload, **common_args)
    except Exception as e:
        logging.error(f"Critical error processing '{dev_name}': {e}", exc_info=True)



def _process_and_save_drive_file(
    drive_url: str,
    drive_service,
    target_base_dir: str,
    target_base_url: str,
    sane_dev_name: str,
    file_base_name: str,
    file_id: str = None # Added optional argument
) -> str:
    """
    Downloads a file from Google Drive. If it's an image, it's processed directly.
    If it's a PDF, its first page is converted to an image.
    Returns the new public URL, or the original URL on any failure.
    """
    if not drive_url or "drive.google.com" not in drive_url:
        return drive_url

    # If file_id wasn't passed by the caller, parse and resolve it now
    if not file_id:
        raw_id = _parse_google_drive_file_id(drive_url)
        if not raw_id:
            logging.warning(f"Could not parse file ID from URL: {drive_url}")
            return drive_url
        file_id = _resolve_real_file_id(drive_service, raw_id)

    image_bytes = _download_drive_file_with_retries(drive_service, file_id)
    if not image_bytes:
        logging.error(f"Failed to download file for URL: {drive_url}")
        return drive_url

    img = None
    try:
        # First, try to open as a standard image (PNG, JPEG, etc.)
        img = Image.open(image_bytes)

    except UnidentifiedImageError:
        logging.warning(f"File from {drive_url} is not a standard image. Attempting PDF conversion.")
        image_bytes.seek(0)  # Reset buffer after the failed read attempt
        try:
            # If it's not an image, try to convert it from a PDF
            # We only care about the first page for floor plans/previews
            pdf_images = convert_from_bytes(image_bytes.read(), first_page=1, last_page=1)
            if pdf_images:
                img = pdf_images[0]
        except Exception as pdf_error:
            logging.error(f"Failed PDF conversion for {drive_url}. It's likely not an image or a valid PDF. Error: {pdf_error}")
            return drive_url

    except Exception as e:
        logging.error(f"An unexpected error occurred while opening the file from {drive_url}: {e}", exc_info=True)
        return drive_url

    if img is None:
        logging.error(f"Could not identify, open, or convert the file from {drive_url}.")
        return drive_url

    # --- If we have a valid image object (from an image or PDF), save it ---
    try:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")

        target_dev_folder = os.path.join(target_base_dir, sane_dev_name)
        os.makedirs(target_dev_folder, exist_ok=True)

        webp_filename = f"{file_base_name}.webp"
        target_path = os.path.join(target_dev_folder, webp_filename)
        img.save(target_path, 'webp', quality=85)

        new_url = f"{target_base_url}/{sane_dev_name}/{webp_filename}"
        logging.info(f"Successfully processed {drive_url} -> {new_url}")
        return new_url

    except Exception as save_e:
        logging.error(f"Failed to save the processed image for {drive_url}: {save_e}", exc_info=True)
        return drive_url
    finally:
        if img:
            img.close()



def _compress_and_save_pdf(
    drive_url: str,
    drive_service,
    target_base_dir: str,
    target_base_url: str,
    sane_dev_name: str,
    file_id: str = None # Added optional argument
) -> str:
    """
    Downloads a PDF from Google Drive. If it exceeds a size threshold,
    it uses Ghostscript to perform powerful, lossy compression before saving.
    Returns the new public URL. Returns the original URL on failure.
    """
    # Check if Ghostscript command 'gs' is available in the system's PATH
    if not shutil.which('gs'):
        logging.error("Ghostscript ('gs') not found. Cannot perform PDF compression. Please install it.")
        # Fallback to the generic handler which saves the file as-is without compression.
        return _process_generic_drive_file(drive_url, drive_service, target_base_dir, target_base_url, sane_dev_name, file_id=file_id)

    # Resolve ID if not passed
    if not file_id:
        raw_id = _parse_google_drive_file_id(drive_url)
        if not raw_id:
            logging.warning(f"Could not parse file ID from PDF URL: {drive_url}")
            return drive_url
        file_id = _resolve_real_file_id(drive_service, raw_id)

    try:
        metadata = drive_service.files().get(fileId=file_id, fields='name', supportsAllDrives=True).execute()
        original_filename = metadata.get('name', f"file-{uuid.uuid4().hex[:8]}.pdf")
    except Exception as e:
        logging.error(f"Failed to retrieve metadata for file ID {file_id}: {e}", exc_info=True)
        return drive_url

    file_bytes_io = _download_drive_file_with_retries(drive_service, file_id)
    if not file_bytes_io:
        return drive_url

    file_bytes_to_save = file_bytes_io.getvalue()
    original_size_bytes = len(file_bytes_to_save)

    logging.info(f"PDF '{original_filename}' is {round(original_size_bytes / 1024**2, 2)}MB. Attempting Ghostscript compression on all PDFs.")
    
    # Use a temporary directory to handle input/output files for Ghostscript
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = os.path.join(temp_dir, "input.pdf")
        output_path = os.path.join(temp_dir, "output.pdf")

        with open(input_path, 'wb') as f_in:
            f_in.write(file_bytes_to_save)

        # Construct and execute the Ghostscript command
        gs_command = [
            'gs',
            '-sDEVICE=pdfwrite',
            '-dCompatibilityLevel=1.4',
            f'-dPDFSETTINGS=/{GHOSTSCRIPT_PDF_COMPRESSION_LEVEL}',
            '-dNOPAUSE',
            '-dQUIET',
            '-dBATCH',
            f'-sOutputFile={output_path}',
            input_path
        ]
        
        try:
            subprocess.run(gs_command, check=True, capture_output=True)
            
            # Check if the output file was created and is smaller
            if os.path.exists(output_path):
                compressed_size_bytes = os.path.getsize(output_path)
                if 0 < compressed_size_bytes < original_size_bytes:
                    logging.info(f"Ghostscript compression successful. Size reduced from {round(original_size_bytes / 1024**2, 2)}MB to {round(compressed_size_bytes / 1024**2, 2)}MB.")
                    with open(output_path, 'rb') as f_out:
                        file_bytes_to_save = f_out.read()
                else:
                    logging.warning("Ghostscript processing did not reduce file size. Using original file.")
            else:
                logging.error("Ghostscript ran but did not create an output file. Using original file.")

        except subprocess.CalledProcessError as e:
            logging.error(f"Ghostscript failed for '{original_filename}'. Error: {e.stderr.decode('utf-8', errors='ignore')}. Using original file.")
        except Exception as e:
            logging.error(f"An unexpected error occurred during Ghostscript processing: {e}. Using original file.", exc_info=True)
    
    # --- Save the final (potentially compressed) file ---
    try:
        sane_base, ext = os.path.splitext(original_filename)
        sane_filename = f"{slugify(sane_base)}{'.pdf' if not ext.lower() == '.pdf' else ext.lower()}"

        target_dev_folder = os.path.join(target_base_dir, sane_dev_name)
        os.makedirs(target_dev_folder, exist_ok=True)

        target_path = os.path.join(target_dev_folder, sane_filename)
        with open(target_path, 'wb') as f_out:
            f_out.write(file_bytes_to_save)

        new_url = f"{target_base_url}/{sane_dev_name}/{sane_filename}"
        logging.info(f"Successfully saved PDF '{original_filename}' -> {new_url}")
        return new_url
    except Exception as save_e:
        logging.error(f"Failed to save the processed PDF for {drive_url}: {save_e}", exc_info=True)
        return drive_url



def _process_generic_drive_file(
    drive_url: str,
    drive_service,
    target_base_dir: str,
    target_base_url: str,
    sane_dev_name: str,
    file_id: str = None, # Added optional argument
    **kwargs 
) -> str:
    """
    Downloads any file (video, xls, doc, etc.) from Google Drive,
    saves it to a target directory without modification, and returns the new public URL.
    Returns the original URL on any failure.
    """
    if not drive_url or "drive.google.com" not in drive_url:
        return drive_url

    if not file_id:
        raw_id = _parse_google_drive_file_id(drive_url)
        if not raw_id:
            logging.warning(f"Could not parse file ID from URL: {drive_url}")
            return drive_url
        file_id = _resolve_real_file_id(drive_service, raw_id)

    try:
        # Get file metadata to retrieve the original filename
        metadata = drive_service.files().get(fileId=file_id, fields='name', supportsAllDrives=True).execute()
        original_filename = metadata.get('name', f"file-{uuid.uuid4().hex[:8]}")
        # Sanitize the filename for web use, but keep the extension
        sane_base, ext = os.path.splitext(original_filename)
        sane_filename = f"{slugify(sane_base)}{ext.lower()}"
    except Exception as e:
        logging.error(f"Failed to retrieve metadata for file ID {file_id}: {e}", exc_info=True)
        return drive_url

    file_bytes = _download_drive_file_with_retries(drive_service, file_id)
    if not file_bytes:
        logging.error(f"Failed to download file for URL: {drive_url}")
        return drive_url

    try:
        target_dev_folder = os.path.join(target_base_dir, sane_dev_name)
        os.makedirs(target_dev_folder, exist_ok=True)

        target_path = os.path.join(target_dev_folder, sane_filename)
        with open(target_path, 'wb') as f_out:
            f_out.write(file_bytes.getbuffer())

        new_url = f"{target_base_url}/{sane_dev_name}/{sane_filename}"
        logging.info(f"Successfully processed generic file '{original_filename}' -> {new_url}")
        return new_url
    except Exception as save_e:
        logging.error(f"Failed to save the processed file for {drive_url}: {save_e}", exc_info=True)
        return drive_url

def process_unit_inventory(qc: QdrantClient, drive_service, dev_name_filter: str | None):
    """
    Scans Qdrant, finds Google Drive links in `unit_inventory_map`,
    downloads them, saves them locally, and updates the Qdrant payload.
    This version uses a targeted payload update method for reliability.
    """
    all_points, next_offset = [], None
    while True:
        # Fetch points from Qdrant in batches
        points, next_offset = qc.scroll(
            collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
            limit=100,
            offset=next_offset,
            with_payload=["name", "unit_inventory_map"]
        )
        all_points.extend(points)
        if not next_offset: break

    logging.info(f"Retrieved {len(all_points)} total points from Qdrant for unit processing.")

    for point in all_points:
        dev_name = point.payload.get("name")
        if not dev_name:
            logging.warning(f"Skipping point {point.id} as it has no 'name' in payload.")
            continue

        # If a specific development is requested, skip all others
        if dev_name_filter and dev_name_filter.lower() != dev_name.lower():
            continue

        logging.info(f"--- Processing unit inventory for: {dev_name} ---")

        unit_map = point.payload.get("unit_inventory_map")
        if not isinstance(unit_map, dict):
            logging.info(f"No valid 'unit_inventory_map' found for {dev_name}. Skipping.")
            continue

        sane_dev_name = sanitize_name_part(dev_name)
        # This dictionary will store only the specific fields that need to be changed
        update_payload = {}

        for unit_key, unit_data in unit_map.items():
            if not isinstance(unit_data, dict): continue

            unit_id = sanitize_name_part(unit_data.get("unit", f"unit-{unit_key}"))

            # Process the single 'floor_plan_url'
            if 'floor_plan_url' in unit_data:
                original_fp_url = unit_data['floor_plan_url']
                new_fp_url = _process_and_save_drive_file(
                    drive_url=original_fp_url,
                    drive_service=drive_service,
                    target_base_dir=WEB_FLOOR_PLAN_DIR,
                    target_base_url=BASE_FLOOR_PLAN_URL,
                    sane_dev_name=sane_dev_name,
                    file_base_name=f"{sane_dev_name}-{unit_id}-floorplan"
                )
                if new_fp_url != original_fp_url:
                    # Use dot notation to specify the exact field to update
                    payload_key = f"unit_inventory_map.{unit_key}.floor_plan_url"
                    update_payload[payload_key] = new_fp_url

            # Process the list of 'image_urls'
            if 'image_urls' in unit_data and isinstance(unit_data['image_urls'], list):
                original_img_urls = unit_data['image_urls']
                new_img_urls = []
                list_changed = False
                for i, img_url in enumerate(original_img_urls):
                    new_url = _process_and_save_drive_file(
                        drive_url=img_url,
                        drive_service=drive_service,
                        target_base_dir=WEB_UNIT_IMAGE_DIR,
                        target_base_url=BASE_UNIT_IMAGE_URL,
                        sane_dev_name=sane_dev_name,
                        file_base_name=f"{sane_dev_name}-{unit_id}-image-{i}"
                    )
                    if new_url != img_url:
                        list_changed = True
                    new_img_urls.append(new_url)

                if list_changed:
                    # Use dot notation to update the entire list field
                    payload_key = f"unit_inventory_map.{unit_key}.image_urls"
                    update_payload[payload_key] = new_img_urls

        # If the update_payload dictionary is not empty, then an update is required
        if update_payload:
            logging.info(f"Found {len(update_payload)} URL field(s) to update for {dev_name}. Sending update to Qdrant.")
            try:
                update_result = qc.set_payload(
                    collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
                    payload=update_payload,
                    points=[point.id],
                    wait=True
                )
                if update_result.status == models.UpdateStatus.COMPLETED:
                    logging.info(f"Successfully updated Qdrant for {dev_name}.")
                else:
                    logging.error(f"Qdrant update failed for {dev_name} with status: {update_result.status}")
            except Exception as e:
                logging.error(f"An exception occurred while updating Qdrant for {dev_name}: {e}", exc_info=True)
        else:
            logging.info(f"No URL changes needed for {dev_name}. Skipping Qdrant update.")


def main():
    logging.info("--- Image Processor v10.0 (State-Aware & Qdrant-Driven) ---")
    parser = argparse.ArgumentParser(description="Process development images intelligently.")
    parser.add_argument('--development', type=str, help='Process a specific development by name.')
    parser.add_argument('--force-resync', action='store_true', help='Force a full reprocessing of the main image gallery, ignoring existing data.')
    args = parser.parse_args()

    master_cache = load_cache()
    drive_service = _get_google_drive_service()
    if not drive_service: return

    vision_client, vision_quota_manager = None, None
    if USE_GOOGLE_VISION_AI and (vision_client := _get_vision_client()):
        vision_quota_manager = GeminiVisionQuotaManager(daily_limit=VISION_API_DAILY_LIMIT)

    # LLM calls now route through OpenRouter via _call_vision helper
    logging.info("Vision LLM configured via OpenRouter (model=%s).", LLM_VISION_MODEL)
    
    qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

    # Load from registry (replaces index.txt)
    from lib.registry import get_registry, list_registry

    if args.development:
        entry = get_registry(args.development)
        if not entry:
            logging.error(f"Development '{args.development}' not found in registry.")
            return
        folder_id = _parse_google_drive_folder_id(entry["drive_url"])
        developments_to_process = {args.development: folder_id} if folder_id else {}
    else:
        entries = list_registry()
        developments_to_process = {}
        for e in entries:
            fid = _parse_google_drive_folder_id(e["drive_url"])
            if fid:
                developments_to_process[e["listing_name"]] = fid
        logging.info(f"Loaded {len(developments_to_process)} developments from registry.")
    
    logging.info(f"Starting processing for {len(developments_to_process)} development(s).")
    
    try:
        for dev_name, folder_id in developments_to_process.items():
            # The 'args' object is now correctly passed to the function
            process_development_images(dev_name, folder_id, qc, drive_service, vision_client, vision_quota_manager, master_cache, args)
    finally:
        logging.info("Saving updated image cache to disk...")
        save_cache(master_cache)
        logging.info("--- Run Complete ---")

if __name__ == '__main__':
    main()
