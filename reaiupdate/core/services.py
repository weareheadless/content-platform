# -*- coding: utf-8 -*-
# Filename: services.py
# Description: Handles configuration, constants, and low-level connections
# to external services like Google APIs, Qdrant, embedding models, and LLM.
from sentence_transformers import SentenceTransformer
import os
import json
import re
import logging
import time
import requests
import io
import base64
import fitz # PyMuPDF
from pathlib import Path
from io import BytesIO
from PIL import Image
import sys


local_embedding_model = SentenceTransformer('BAAI/bge-large-en-v1.5')
# --- Google & Third-Party Library Imports ---
try:
    from google.cloud import vision
    import googlemaps
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload
    from googleapiclient.errors import HttpError
except ImportError:
    logging.error("A required Google library is not installed. Please run: pip install google-generativeai google-cloud-vision googlemaps google-api-python-client google-auth-httplib2 google-auth-oauthlib")
    sys.exit(1)

from qdrant_client import QdrantClient, models

# --- Configuration & Constants ---

# Setup basic logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s')

# API Keys and Credentials
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_GEOCODING_API_KEY") or os.getenv("GOOGLE_MAPS_API_KEY") # For Geocoding — prefers dedicated geocoding key
TOGETHER_API_KEY = os.getenv("TOGETHER_API_KEY") # <-- for 1024-dim model
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", 'service-account.json')
VISION_API_DAILY_LIMIT = int(os.getenv("VISION_API_DAILY_LIMIT", "1000"))
# AI Models
GEMINI_LLM_MODEL = os.getenv("GEMINI_LLM_MODEL", "deepseek/deepseek-v4.1-flash-1017")
EMBEDDING_MODEL = "BAAI/bge-large-en-v1.5" # Model for 1024-dim embeddings

# File & Collection Names
MERGED_JSON = "data/merged_developments.json"
INDEX_FILE = "index.txt"
DEVELOPMENTS_COLLECTION = "rivieramaya-reai"
SEO_OPTIMIZED_LISTINGS_COLLECTION = "seo_optimized_listings"
### NEW: Centralized constants for standardization ###
# The single source of truth for standardized property types
VALID_PROPERTY_TYPES = ["Condo", "Loft", "House", "Penthouse", "Studio", "Commercial Property", "Beachfront", "Townhouse", "Land", "Hotel", "Residential"]


PROPERTY_TYPE_NORMALIZATION_MAP = {
    # Specific types first
    "Penthouse": ['ph', 'pent-house'],
    "Loft": ["loft"],
    "Townhouse": ['townhouse'],
    "House": ['casa', 'single family', 'villa', 'home'],
    "Studio": ['estudio'],
    # "Condo" keywords are now more specific.
    "Condo": ['condominio', 'departamento', 'apartment', 'flat', '2 rec', '3 rec'],
    "Commercial Property": ['local comercial', 'local'],
    "Land": ['lote', 'terreno' 'lot'],
    "Hotel": ['hotel'],
    # SAFE FALLBACK: If we only see these ambiguous terms, we use "Residential".
    "Residential": ['residence', 'recámara', 'bedroom', 'unit', 'unidad'],
}


# Reusable, detailed instructions to prevent translation errors
PROPERTY_TYPE_MAPPING_INSTRUCTIONS = f"""
**Your Task: Intelligent Property Type Classifier**

You are a precise data standardization engine. Your job is to analyze the provided text and convert any mentioned property types into a standardized JSON list. You MUST use contextual clues from the entire document to make the most accurate classification.

**Step 1: Analyze Source Text**
Read the document to identify all words or phrases describing property types. Pay close attention to contextual words like "tower" (torre), "building" (edificio), "level" (nivel), "lot" (lote), or "private garden" (jardín privado).

**Step 2: Apply Mandatory Mapping Rules**
You MUST convert the words you find into the standardized output using the following strict rules.

| If you find these terms...                                              | You MUST output this Standardized Value |
|-------------------------------------------------------------------------|-----------------------------------------|
| 'condominio', 'departamento', 'apartment', 'flat'                       | "Condo"                                 |
| 'casa', 'single family', 'villa', 'home'                                | "House"                                 |
| 'PH', 'pent-house'                                                      | "Penthouse"                             |
| 'estudio'                                                               | "Studio"                                |
| 'local comercial', 'local'                                              | "Commercial Property"                   |
| 'lote', 'terreno', 'lot'                                                | "Land"                                  |
| 'townhouse'                                                             | "Townhouse"                             |
| 'hotel'                                                                 | "Hotel"                                 |
| 'residence'                                                             | "Residential"                           |
| 'loft'                                                                  | "Loft"                           |
**Step 3: Handle Ambiguous Cases (like "1 Recámara")**
If a unit is only described by its features (e.g., "1 Recámara", "2 Bedroom unit") and there are NO other clues, you must perform this logical check:
- **IF** the document mentions words like "tower", "building", "level", or "floor", you should classify the unit as a **"Condo"**.
- **IF** the document mentions words like "lot", "private garden", or is clearly a development of individual homes, you should classify it as a **"House"**.
- **IF** there is absolutely no context to decide between a Condo or a House, you MUST classify it as **"Residential"**. This is the safe default for ambiguous living spaces.

**Step 4: Handle Special "Beachfront" Case**
If the property is explicitly described as 'on the beach' or 'frente al mar', you MUST add "Beachfront" to the list *in addition* to its primary type (e.g., ["Condo", "Beachfront"]).

**Step 5: Generate Final JSON Output**
Your final response MUST be a single JSON list of strings. Every string in that list MUST be one of the allowed values: {json.dumps(VALID_PROPERTY_TYPES)}. **DO NOT invent types.**
"""

# --- NEW SCHEMAS FOR STRUCTURAL ONBOARDING ---
JSON_SCHEMA_FOR_FLOOR_PLANS = """
{{
  "units": [
    {{
      "unit": "string - The final, unique identifier for the unit, e.g., 'TH-101' or 'A-203'. Be precise.",
      "model": "string | null - The specific model name of the unit if specified, e.g., 'Garden Villa'.",
      "property_type": "string - Use one of {VALID_PROPERTY_TYPES}. Infer from model or layout.",
      "bedrooms": "integer | null",
      "bathrooms": "float | null - Can be a float for half-baths, e.g., 2.5.",
      "interior_m2": "float | null",
      "terrace_m2": "float | null",
      "total_m2": "float | null"
    }}
  ]
}}
""".replace("{VALID_PROPERTY_TYPES}", json.dumps(VALID_PROPERTY_TYPES))

JSON_SCHEMA_FOR_FINANCING_PLANS = """
{{
  "financing_plans": [
    {{
      "plan_name": "string - The descriptive name of the plan (e.g., 'Contado', 'Friends & Family', 'Standard Financing').",
      "down_payment_percentage": "float | null - The percentage required at signing (e.g., 30 for 30%).",
      "during_construction_percentage": "float | null - The total percentage paid during the construction phase.",
      "on_delivery_percentage": "float | null - The final percentage due upon delivery of the unit.",
      "description": "string | null - A detailed description of the plan, including any discounts ('5% discount on list price'), special conditions, or notes."
    }}
  ]
}}
"""

# Processing Parameters
LLM_RETRY_COUNT = 3
LLM_TIMEOUT = 180
SAFE_PARSER_MAX_TOKENS = 16000
MIN_TEXT_LENGTH_FOR_PROCESSING = 200
MAX_PAGES_FOR_OCR_GENERAL_CONTENT = 30
MAX_PAGES_FOR_DEEP_DIVE = 30
MIN_TEXT_LENGTH_FOR_RELEVANCE_HEURISTIC = 500
DEV_NAME_IN_TEXT_CHECK_LENGTH = 1000
MAX_PAGES_FOR_ENRICHMENT_OCR = 30 # NEW: Unified page limit for enrichment

# Google Vision AI Specific Configuration
USE_GOOGLE_VISION_AI = os.getenv("USE_GOOGLE_VISION_AI", "true").lower() == "true"
VISION_AI_PAGE_DPI = 200
SCOPES = ['https://www.googleapis.com/auth/drive.readonly']
DRIVE_TOKEN_FILE = os.getenv("DRIVE_TOKEN_FILE", "token.json")

# --- Google Drive & API Authentication ---
def authenticate_gdrive():
    """
    Authenticate with Google Drive using OAuth 2.0 refresh token (preferred)
    or fall back to service account.
    
    OAuth 2.0 (token.json) can access public "Anyone with the link" folders.
    Service account cannot list public folders it doesn't own.
    
    To generate token.json:
      1. Create OAuth 2.0 Client ID in Google Cloud Console (Desktop app)
      2. Run: python scripts/generate_drive_token.py (on a machine with a browser)
      3. Copy the resulting token.json to the server
    """
    # --- Method 1: OAuth 2.0 with Refresh Token (preferred) ---
    if os.path.exists(DRIVE_TOKEN_FILE):
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            
            creds = Credentials.from_authorized_user_file(DRIVE_TOKEN_FILE, SCOPES)
            if not creds or not creds.valid:
                if creds and creds.expired and creds.refresh_token:
                    logging.info("OAuth token expired. Refreshing...")
                    creds.refresh(Request())
                    with open(DRIVE_TOKEN_FILE, 'w') as f:
                        f.write(creds.to_json())
                    logging.info("OAuth token refreshed and saved.")
                else:
                    logging.warning("OAuth token is invalid. Falling back to service account.")
                    raise Exception("Invalid OAuth token")
            
            logging.info("Authenticated with Google Drive via OAuth 2.0 (user delegation).")
            return build('drive', 'v3', credentials=creds)
        except Exception as e:
            logging.warning(f"OAuth 2.0 authentication failed: {e}")
            logging.info("Falling back to service account authentication...")
    
    # --- Method 2: Service Account (legacy fallback) ---
    logging.info("Authenticating with Google Drive via service account...")
    try:
        creds = service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
        logging.info("Authenticated with Google Drive via service account.")
        return build('drive', 'v3', credentials=creds)
    except Exception as e:
        logging.error(f"Google Drive authentication failed: {e}", exc_info=True)
        return None

# ── Unified Drive helpers (handle public file fallback globally) ──

def get_drive_file_metadata(drive_service, file_id: str, fields: str = 'name, mimeType') -> dict | None:
    """Fetch file metadata from Google Drive. Falls back to minimal metadata
    if the file isn't accessible (404 — e.g. "Anyone with the link" files not
    in the authenticated user's Drive index)."""
    try:
        return drive_service.files().get(fileId=file_id, fields=fields, supportsAllDrives=True).execute()
    except HttpError as e:
        if e.resp.status == 404:
            logging.warning(f"Drive API 404 for '{file_id}' — file not accessible via API. Using fallback.")
            return {'id': file_id, 'name': f'public_file_{file_id}', 'mimeType': 'application/octet-stream'}
        raise
    except Exception as e:
        logging.error(f"Failed to get metadata for '{file_id}': {e}")
        return None


def download_drive_file_public(file_id: str) -> io.BytesIO | None:
    """Download a publicly-shared Google Drive file via direct URL.
    Use this as fallback when the Drive API returns 404."""
    url = f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t"
    try:
        r = requests.get(url, stream=True, timeout=120)
        if r.status_code == 200:
            buf = io.BytesIO()
            for chunk in r.iter_content(chunk_size=8192):
                buf.write(chunk)
            buf.seek(0)
            logging.info(f"Public download succeeded for '{file_id}' ({buf.getbuffer().nbytes} bytes)")
            return buf
        else:
            logging.error(f"Public download failed for '{file_id}': HTTP {r.status_code}")
            return None
    except Exception as e:
        logging.error(f"Public download error for '{file_id}': {e}")
        return None


def authenticate_google_vision():
    if not vision: return None
    try:
        logging.info("Authenticating with Google Vision AI...")
        return vision.ImageAnnotatorClient()
    except Exception as e:
        logging.error(f"Google Vision AI authentication failed: {e}", exc_info=True)
        return None

def authenticate_gmaps():
    if not GOOGLE_MAPS_API_KEY:
        logging.warning("GOOGLE_MAPS_API_KEY not found. Location verification will be skipped.")
        return None
    try:
        logging.info("Authenticating with Google Maps...")
        return googlemaps.Client(key=GOOGLE_MAPS_API_KEY)
    except Exception as e:
        logging.error(f"Google Maps Client authentication failed: {e}", exc_info=True)
        return None

def configure_gemini():
    """Kept for backward compatibility — returns an OpenRouter model name string."""
    logging.info("LLM calls now route through OpenRouter (configure_gemini is a no-op).")
    return TEXT_MODEL  # Return model name; services.call_llm_with_retry will ignore it

# --- LLM calls — delegate to lib.llm_utils (single source of truth) ---

def call_llm_with_retry(gemini_model, prompt: str, is_json_output: bool = False, temperature: float = 0.2) -> str | None:
    """Call an LLM via OpenRouter with retry logic.

    The *gemini_model* parameter is kept for backward compatibility with
    ``core/extractor.py`` callers — it is ignored. Delegates to
    ``lib.llm_utils.call_llm_with_retry``.
    """
    from lib.llm_utils import call_llm_with_retry as _llm_call
    max_tokens = 4096
    return _llm_call(
        prompt=prompt,
        max_tokens=max_tokens,
        model=os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017"),
        json_mode=is_json_output,
    )

def get_embedding_vector(text: str) -> list[float] | None:
    if not text: return None
    # This runs locally on your CPU/GPU - No 503 errors ever.
    embedding = local_embedding_model.encode(text, normalize_embeddings=True)
    return embedding.tolist()
# --- File System, GDrive, & OCR Utilities ---

def build_metadata_map_gdrive(gdrive_service, folder_id: str, prefix: str = "Root") -> list[dict]:
    """
    Recursively builds a flat list of file metadata from a Google Drive folder,
    adding a 'path_description' to each file's metadata.
    """
    all_files_meta = []
    visited_folders = set()

    def recurse_folder(current_folder_id: str, path_prefix: str):
        if current_folder_id in visited_folders:
            logging.warning(f"Already visited folder ID '{current_folder_id}', skipping to prevent recursion loop.")
            return
        visited_folders.add(current_folder_id)

        logging.info(f"Scanning GDrive path: '{path_prefix}' (ID: {current_folder_id})")
        page_token = None
        try:
            while True:
                response = gdrive_service.files().list(
                    q=f"'{current_folder_id}' in parents and trashed=false",
                    fields="nextPageToken, files(id, name, mimeType, modifiedTime)",
                    pageSize=1000,
                    pageToken=page_token
                ).execute()

                files = response.get('files', [])
                for file in files:
                    # Construct a descriptive path for better context
                    file_path = f"{path_prefix} / {file.get('name')}"
                    file['path_description'] = file_path

                    if file.get('mimeType') == 'application/vnd.google-apps.folder':
                        recurse_folder(file.get('id'), file_path)
                    else:
                        all_files_meta.append(file)
                
                page_token = response.get('nextPageToken')
                if not page_token:
                    break
        except HttpError as error:
            logging.error(f"An error occurred while scanning folder '{current_folder_id}': {error}")
        except Exception as e:
            logging.error(f"An unexpected error occurred during GDrive scan: {e}", exc_info=True)

    # Start the recursive scan
    recurse_folder(folder_id, prefix)
    logging.info(f"Found a total of {len(all_files_meta)} files in the GDrive folder structure.")
    return all_files_meta


def _detect_extension_from_content(file_path: Path) -> str:
    """Detect file extension from magic bytes when metadata is unreliable.
    Returns the extension including the dot (e.g. '.pdf'), or '' if unknown."""
    try:
        with open(file_path, 'rb') as f:
            header = f.read(16)
        
        if header.startswith(b'%PDF'):
            return '.pdf'
        elif header.startswith(b'\xff\xd8\xff'):
            return '.jpg'
        elif header.startswith(b'\x89PNG\r\n\x1a\n'):
            return '.png'
        elif header.startswith(b'GIF87a') or header.startswith(b'GIF89a'):
            return '.gif'
        elif header.startswith(b'\xff\xfb') or header.startswith(b'\xff\xf3') or header.startswith(b'\xff\xf2'):
            return '.mp3'
        elif header.startswith(b'\x00\x00\x00\x18ftypmp4') or header.startswith(b'\x00\x00\x00\x20ftyp'):
            return '.mp4'
        elif header.startswith(b'RIFF') and header[8:12] == b'WEBP':
            return '.webp'
        elif header[0:4] == b'PK\x03\x04' and b'[' not in file_path.name:
            # Check for Office docs by looking for specific signature patterns
            with open(file_path, 'rb') as f2:
                full_header = f2.read(100)
            if b'word/_rels' in full_header or b'word/document.xml' in full_header:
                return '.docx'
            elif b'xl/_rels' in full_header or b'xl/workbook.xml' in full_header:
                return '.xlsx'
            elif b'ppt/_rels' in full_header or b'ppt/presentation.xml' in full_header:
                return '.pptx'
            return '.zip'  # Generic ZIP
        return ''
    except Exception:
        return ''


def _ensure_file_extension(local_path: Path) -> Path:
    """If the file has no extension, detect from content and rename.
    Returns the (possibly new) path."""
    if '.' in local_path.name:
        return local_path  # Already has an extension
    
    ext = _detect_extension_from_content(local_path)
    if not ext:
        return local_path  # Could not detect
    
    new_path = local_path.with_suffix(ext)
    if new_path.exists():
        # Avoid overwriting — remove the existing extensionless file
        local_path.unlink(missing_ok=True)
        return new_path
    
    os.rename(local_path, new_path)
    logging.info(f"  - Detected file type from content, renamed to: '{new_path.name}'")
    return new_path


def download_gdrive_file(gdrive_service, file_meta: dict, local_dir_path: Path):
    """Downloads a file from Google Drive. Tries API first, then falls back to
    direct download for public files (Google no longer allows service accounts
    to access "Anyone with the link" files via the Drive API)."""
    file_id = file_meta.get('id')
    
    # --- START OF FIX ---
    raw_name = file_meta.get('name', f'unknown_file_{file_id}')
    mime_type = file_meta.get('mimeType', '')

    # Check if the file has an extension. If not, try to append one based on MIME type.
    file_name = raw_name
    if '.' not in raw_name:
        if 'application/pdf' in mime_type:
            file_name = raw_name + ".pdf"
        elif 'image/jpeg' in mime_type:
            file_name = raw_name + ".jpg"
        elif 'image/png' in mime_type:
            file_name = raw_name + ".png"
        elif 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' in mime_type:
            file_name = raw_name + ".xlsx"
    # --- END OF FIX ---

    local_file_path = local_dir_path / re.sub(r'[\\/:"*?<>|]', '_', file_name)

    logging.info(f"Preparing to download '{raw_name}' (ID: {file_id}) -> Saving as '{file_name}'")

    if local_file_path.exists():
        logging.info(f"  - File already exists locally. Skipping download.")
        return local_file_path
    
    try:
        # Handle Google Workspace files (Docs, Sheets, etc.) which need to be exported
        if 'google-apps' in mime_type:
            logging.info(f"  - Google Workspace file detected. Exporting as PDF.")
            # Determine the export MIME type
            if 'document' in mime_type:
                request = gdrive_service.files().export_media(fileId=file_id, mimeType='application/pdf')
                # Ensure the path ends in .pdf for the export
                local_file_path = local_file_path.with_suffix('.pdf') 
            else:
                logging.warning(f"  - Unhandled Google Workspace file type: {mime_type}. Skipping.")
                return None
        # Handle regular files
        else:
            logging.info(f"  - Standard file detected. Starting direct download.")
            request = gdrive_service.files().get_media(fileId=file_id)

        with io.FileIO(local_file_path, 'wb') as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()
        
        logging.info(f"  - SUCCESS: Downloaded '{file_name}' via Drive API")
        # Fix: detect actual file type from content if metadata extension was missing
        local_file_path = _ensure_file_extension(local_file_path)
        return local_file_path

    except HttpError as error:
        logging.warning(f"  - Drive API failed for '{file_name}': {error}")
        if local_file_path.exists(): local_file_path.unlink(missing_ok=True)
        if error.resp.status == 404:
            logging.info(f"  - Falling back to public download for '{file_name}'")
            buf = download_drive_file_public(file_id)
            if buf:
                local_file_path.parent.mkdir(parents=True, exist_ok=True)
                with open(local_file_path, 'wb') as f:
                    f.write(buf.getvalue())
                # Fix: detect actual file type from content
                local_file_path = _ensure_file_extension(local_file_path)
                return local_file_path
        return None
    except Exception as e:
        logging.warning(f"  - Drive API error for '{file_name}': {e}")
        if local_file_path.exists(): local_file_path.unlink(missing_ok=True)
        logging.info(f"  - Trying public download as fallback for '{file_name}'")
        buf = download_drive_file_public(file_id)
        if buf:
            local_file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(local_file_path, 'wb') as f:
                f.write(buf.getvalue())
            # Fix: detect actual file type from content
            local_file_path = _ensure_file_extension(local_file_path)
            return local_file_path
        return None

def extract_text_from_file(local_path: Path, file_meta: dict, vision_client) -> str:
    """
    DIAGNOSTIC VERSION: Extracts text from a downloaded file with extensive logging.
    """
    file_name = file_meta.get('name', local_path.name)
    
    # First, ensure the file has the correct extension by checking content magic bytes.
    # This handles cases where metadata was unreliable (e.g. 404 from Drive API).
    original_path = local_path
    local_path = _ensure_file_extension(local_path)
    if local_path != original_path:
        logging.info(f"  - Extension corrected from content detection: '{local_path.name}'")

    # Check the path extension to determine processor.
    is_pdf = str(local_path).lower().endswith('.pdf')
    is_image = any(str(local_path).lower().endswith(ext) for ext in ['.jpg', '.jpeg', '.png'])
    
    # Ultimate fallback: if still no extension detected, try magic bytes directly
    if not is_pdf and not is_image:
        ext = _detect_extension_from_content(local_path)
        if ext == '.pdf':
            is_pdf = True
            logging.info(f"  - Content detection identified as PDF despite extension.")
        elif ext in ('.jpg', '.jpeg', '.png'):
            is_image = True
            logging.info(f"  - Content detection identified as image ({ext}) despite extension.")
    
    text_content = ""

    logging.info(f"--- Starting Text Extraction for: '{file_name}' ---")
    
    # --- Step 1: Pre-flight checks ---
    if not local_path.exists():
        logging.error(f"  - DIAGNOSTIC ERROR: File does not exist at path: {local_path}")
        return ""
    file_size = local_path.stat().st_size
    if file_size < 10: # Check for very small, likely empty files
        logging.warning(f"  - DIAGNOSTIC WARNING: File '{file_name}' is unusually small ({file_size} bytes). It may be empty.")
        return ""
    logging.info(f"  - File validated. Path: '{local_path}', Size: {file_size} bytes.")

    # --- Step 2: Route to the correct processor ---
    try:
        if is_pdf:
            logging.info("  - Routing to: PDF Processor")
            text_from_pages = []
            with fitz.open(local_path) as doc:
                logging.info(f"  - PDF has {len(doc)} pages.")
                for i, page in enumerate(doc):
                    page_text = page.get_text("text", sort=True) or ""
                    text_from_pages.append(page_text)
            
            text_content = "\n\n".join(text_from_pages).strip()
            logging.info(f"  - Initial PDF text extraction got {len(text_content)} characters.")

            # Escalate to Vision AI if the initial extraction is poor
            if len(text_content) < MIN_TEXT_LENGTH_FOR_PROCESSING and USE_GOOGLE_VISION_AI:
                logging.warning("  - Text is sparse. Escalating to Vision AI OCR for higher accuracy.")
                ocr_text_from_pages = []
                with fitz.open(local_path) as doc:
                    num_pages_to_process = min(len(doc), MAX_PAGES_FOR_OCR_GENERAL_CONTENT)
                    for i, page in enumerate(doc):
                        if i >= num_pages_to_process: break
                        logging.info(f"    - Vision OCR on page {i+1}/{num_pages_to_process}...")
                        img_bytes = render_pdf_page_to_image(page, dpi=VISION_AI_PAGE_DPI)
                        if img_bytes:
                            vision_text = get_text_from_image_google_vision(vision_client, img_bytes)
                            ocr_text_from_pages.append(vision_text or "")
                text_content = "\n\n".join(ocr_text_from_pages).strip()
                logging.info(f"  - Vision AI on PDF extracted {len(text_content)} characters.")

        elif is_image:
            logging.info("  - Routing to: Vision API (Image) Processor")
            with open(local_path, "rb") as image_file:
                content = image_file.read()
                text_content = get_text_from_image_google_vision(vision_client, content) or ""
            logging.info(f"  - Vision AI on image extracted {len(text_content)} characters.")

        else:
            logging.warning(f"  - DIAGNOSTIC WARNING: No processor for file type of '{file_name}'. Cannot extract text.")

    except Exception as e:
        logging.error(f"  - DIAGNOSTIC CRITICAL ERROR: An exception occurred during text extraction for '{file_name}'.", exc_info=True)
        return ""

    if not text_content:
        logging.warning(f"  - DIAGNOSTIC FINAL WARNING: Completed processing for '{file_name}', but NO TEXT was extracted.")
    
    logging.info(f"--- Finished Text Extraction for: '{file_name}' ---")
    return text_content


def get_ocr_text_from_docs(
    gdrive_service,
    vision_client,
    file_metas: list[dict],
    temp_dir: Path,
    ocr_text_cache: dict
) -> str:
    """
    Main function to orchestrate downloading and text extraction for a list of documents.
    """
    aggregated_text = ""
    for meta in file_metas:
        file_id = meta['id']
        file_name = meta.get('name', 'unknown_file')

        if file_id in ocr_text_cache:
            logging.info(f"  - Using cached text for '{file_name}'.")
            aggregated_text += ocr_text_cache[file_id] + "\n\n"
            continue

        # This function now has enhanced logging
        local_path = download_gdrive_file(gdrive_service, meta, temp_dir)
        
        if not local_path:
            logging.error(f"Skipping text extraction for '{file_name}' because download failed.")
            ocr_text_cache[file_id] = ""
            continue

        # This function also has enhanced logging
        file_text = extract_text_from_file(local_path, meta, vision_client)
        
        ocr_text_cache[file_id] = file_text
        aggregated_text += file_text + "\n\n"

    return aggregated_text.strip()


# Helper functions from original 'services.py' that are still needed.
def render_pdf_page_to_image(page: fitz.Page, dpi=VISION_AI_PAGE_DPI) -> bytes | None:
    try:
        pix = page.get_pixmap(dpi=dpi)
        return pix.tobytes("png")
    except Exception as e:
        logging.error(f"Failed to render PDF page to image: {e}")
        return None

def get_text_from_image_google_vision(vision_client, image_content: bytes) -> str | None:
    if not vision_client or not image_content: return None
    logging.debug("Sending image to Google Vision AI...")
    try:
        image = vision.Image(content=image_content)
        response = vision_client.document_text_detection(image=image)
        if response.error.message: raise Exception(f"Vision API error: {response.error.message}")
        return response.full_text_annotation.text if response.full_text_annotation else ""
    except Exception as e:
        logging.error(f"Vision API call failed: {e}")
        return None

def validate_normalization_map():
    for key in PROPERTY_TYPE_NORMALIZATION_MAP:
        if key not in VALID_PROPERTY_TYPES:
            raise ValueError(f"Normalization key '{key}' is not in the official VALID_PROPERTY_TYPES list.")
validate_normalization_map()
