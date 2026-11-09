# -*- coding: utf-8 -*-
"""
Weekly Market Report Generator (Institutional Edition)
1. Fetches Monthly City Research & URLs.
2. Pulls 7-day Pulse updates & Qdrant Listing Data (now injecting News URLs).
3. Uses Gemini to underwrite the weekly data against the macro research.
4. Posts as a Webflow Draft with embedded cross-links.
5. Auto-Translates (with chunking visibility), localizes URLs, and pushes live natively.
6. Safely injects Portalled JS Tooltip Layer identically to the original script.
"""

import os
import re
import sys
import json
import time
import random
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse, urlsplit

from dotenv import load_dotenv
import requests
from qdrant_client import QdrantClient

from webflow.blog_article_surface import (
    decorate_article_html,
    normalize_market_brief_links,
    public_listing_url,
    public_source_url,
)

# The checkout root (the parent of this package) must be importable for the
# `reaiupdate.*` imports; cron sets PYTHONPATH to the package directory only.
_CHECKOUT_ROOT = Path('/srv/content-platform')
if str(_CHECKOUT_ROOT) not in sys.path:
    sys.path.insert(0, str(_CHECKOUT_ROOT))

from lib import site_publish

try:
    from lib import sql_source
except ImportError:  # legacy path remains usable without the SQL helpers
    sql_source = None

try:
    from bs4 import BeautifulSoup, Comment
except ImportError:
    logging.error("BeautifulSoup4 missing. Install with: pip install beautifulsoup4")
    sys.exit(1)

# --- Configuration & Setup ---
REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(REPO_ROOT / ".env")
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

REQUIRED_ENV_KEYS = [
    "GEMINI_API_KEY",
]
if site_publish.webflow_configured():
    REQUIRED_ENV_KEYS += [
        "WEBFLOW_API_KEY",
        "WEBFLOW_SITE_ID",
        "WEBFLOW_MARKETING_COLLECTION_ID",
        "WEBFLOW_BLOG_COLLECTION_ID",
        "WEBFLOW_CITIES_COLLECTION_ID",
    ]
if os.getenv("REAI_SOURCE", "sql").strip().lower() != "sql":
    REQUIRED_ENV_KEYS += ["QDRANT_URL", "QDRANT_API_KEY"]

missing_vars =[key for key in REQUIRED_ENV_KEYS if not os.getenv(key)]
if missing_vars:
    logging.critical(f"Aborting: Missing required environment variables: {missing_vars}")
    sys.exit(1)

WEBFLOW_API_KEY = os.getenv("WEBFLOW_API_KEY")
WEBFLOW_SITE_ID = os.getenv("WEBFLOW_SITE_ID")
WEBFLOW_PULSE_COLLECTION_ID = os.getenv("WEBFLOW_MARKETING_COLLECTION_ID")
WEBFLOW_BLOG_COLLECTION_ID = os.getenv("WEBFLOW_BLOG_COLLECTION_ID")
WEBFLOW_CITIES_COLLECTION_ID = os.getenv("WEBFLOW_CITIES_COLLECTION_ID")
_configured_custom_domains = [
    domain_id.strip()
    for domain_id in os.getenv("WEBFLOW_CUSTOM_DOMAIN_IDS", "").split(",")
    if domain_id.strip()
]
# The current CasaMigo site has two production domains. Keep them as a
# non-secret fallback so scheduled runs do not silently publish only the
# Webflow subdomain; other sites can override them through the environment.
WEBFLOW_CUSTOM_DOMAIN_IDS = _configured_custom_domains or (
    ["68714f7c203ac80db5f7b902", "68714f7c203ac80db5f7b896"]
    if WEBFLOW_SITE_ID == "686dd0040aa32faae15482d1"
    else []
)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# CRITICAL: Pro for main generation, Flash exclusively for rapid translation
# OpenRouter currently rejects the old Qwen/Alibaba route for this account.
# Gemini is available through an allowed provider and handles the long HTML
# report prompt reliably; callers can still override it explicitly.
GOOGLE_VISION_MODEL = os.getenv(
    "LLM_VISION_MODEL",
    "google/gemini-2.5-flash",
)
TRANSLATION_MODEL = os.getenv("LLM_TRANSLATION_MODEL", "google/gemini-2.5-flash")

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
QDRANT_DEV_COLLECTION = os.getenv("QDRANT_DEV_COLLECTION", "seo_optimized_listings")


# --- Expanded Pedagogic Glossary ---
PEDAGOGIC_GLOSSARY = {
    "IRR": "Internal Rate of Return: The expected compound annual rate of return on an investment.",
    "ROI": "Return on Investment: A straightforward calculation of profit relative to the initial cost.",
    "Cap Rate": "Capitalization Rate: The expected annual yield generated on a real estate asset, assuming cash purchase.",
    "NOI": "Net Operating Income: Total revenue from the property minus operating expenses.",
    "Cash-on-Cash": "Cash-on-Cash Return: The annual pre-tax cash flow divided by the actual out-of-pocket cash invested.",
    "LTV": "Loan-to-Value: The ratio of a loan to the asset value. A 70% LTV means you put 30% down.",
    "DSCR": "Debt Service Coverage Ratio: A measure of cash flow available to pay current debt obligations.",
    "Yield Compression": "When asset prices rise faster than rental income, causing the percentage yield to shrink.",
    "Cost of Capital": "The minimum return necessary to justify the risk of taking on the investment or loan.",
    "TIIE": "Tasa de Interés Interbancaria de Equilibrio: The benchmark Mexican interbank interest rate.",
    "Ejidal": "Communal agricultural land in Mexico requiring a specific legal process to privatize.",
    "Fideicomiso": "A Mexican bank trust required for foreigners to purchase property near the coast or borders.",
    "Escritura": "The official, legally binding title deed of a property in Mexico.",
    "Notario": "Notario Publico: A highly specialized lawyer acting as a neutral party in Mexican real estate transactions.",
    "Predial": "The annual local property tax in Mexico, which is typically very low.",
    "STR": "Short-Term Rental: Properties rented out for brief periods (e.g., Airbnb).",
    "LTR": "Long-Term Rental: Traditional 6-12+ month residential leases.",
    "Absorption velocity": "How quickly available properties are sold in a specific market."
}

_sorted_terms = sorted(PEDAGOGIC_GLOSSARY.keys(), key=len, reverse=True)
_escaped_terms =[re.escape(term) for term in _sorted_terms]
GLOSSARY_PATTERN = re.compile(r'\b(' + '|'.join(_escaped_terms) + r')\b', re.IGNORECASE)

# --- The Portalled JavaScript Tooltip Engine ---
TOOLTIP_CODE = """
<div class="w-embed w-script">
<style>
.fin-term {
    border-bottom: 1px dotted #ff6314;
    cursor: help;
    color: inherit;
    transition: color 0.2s;
}
.fin-term:hover {
    color: #ff6314;
}
.fin-portal-tooltip {
    position: absolute;
    background: #111111;
    color: #ffffff;
    padding: 10px 14px;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 500;
    max-width: 250px;
    text-align: center;
    z-index: 2147483647;
    pointer-events: none;
    box-shadow: 0 10px 30px rgba(0,0,0,0.3);
    opacity: 0;
    transform: translateY(8px);
    transition: opacity 0.2s ease, transform 0.2s ease;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    line-height: 1.5;
}
.fin-portal-tooltip.show {
    opacity: 1;
    transform: translateY(0);
}
</style>
<script>
(function(){
    var tt = document.createElement('div');
    tt.className = 'fin-portal-tooltip';
    document.body.appendChild(tt);

    function showTooltip(e) {
        if(!e.target.classList.contains('fin-term')) return;
        var text = e.target.getAttribute('data-definition');
        if(!text) return;
        
        tt.textContent = text;
        tt.classList.add('show');
        
        var rect = e.target.getBoundingClientRect();
        var scrollY = window.scrollY || window.pageYOffset;
        var scrollX = window.scrollX || window.pageXOffset;
        
        var top = rect.top + scrollY - tt.offsetHeight - 10;
        var left = rect.left + scrollX + (rect.width / 2) - (tt.offsetWidth / 2);
        
        if (left < 10) left = 10;
        if (top < scrollY + 10) top = rect.bottom + scrollY + 10; 
        
        tt.style.top = top + 'px';
        tt.style.left = left + 'px';
    }

    function hideTooltip(e) {
        if(e.target.classList.contains('fin-term')) {
            tt.classList.remove('show');
        }
    }

    document.addEventListener('mouseover', showTooltip);
    document.addEventListener('mouseout', hideTooltip);
    document.addEventListener('touchstart', function(e) {
        if(e.target.classList.contains('fin-term')) {
            showTooltip(e);
        } else {
            tt.classList.remove('show');
        }
    });
})();
</script>
</div>
"""

# CRITICAL PROMPT UPDATE: Persona enforced and exact match rules
TRANSLATION_PROMPT = """
You are a professional English to Spanish (Mexico) translator working for an elite Real Estate Private Equity firm.

Input: Segments separated by '|||'.
Task: Translate the segments naturally into high-level, institutional corporate finance Spanish.

**CRITICAL RULES:**
1. Return ONLY the translated segments separated by '|||'.
2. Do NOT wrap segments in brackets[] or JSON format.
3. Do NOT add opening/closing quotes (" or ') if they aren't in the input.
4. Keep URLs, Numbers, and HTML entities (like &rarr;) exactly as is.
5. NEVER translate the term "Data Room". Keep it exactly as "Data Room" (e.g., "Ver Data Room &rarr;").
6. Use standard Mexican finance/real estate terminology (e.g., use "plusvalía", "velocidad de absorción", "mitigación de riesgo") rather than literal word-for-word translations.

Input Segments:
{segments}
"""

CACHED_LOCALES = {}

# --- Resilient LLM API Caller (delegates to lib.llm_utils) ---

def call_llm_with_retry(prompt: str, temperature: float = 0.3, max_tokens: int = 8192, model_name: str = None):
    from lib.llm_utils import call_llm_with_retry as _llm_call
    text = _llm_call(
        prompt=prompt,
        max_tokens=max_tokens,
        model=model_name or os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017"),
        json_mode=False,
    )
    class DummyResponse:
        def __init__(self, t):
            self.text = t
    return DummyResponse(text) if text else None

# --- General Helper Functions ---
def sanitize_html(html_content: str) -> str:
    """
    Uses BeautifulSoup to auto-close any truncated tags or attributes
    caused by Gemini stopping early, preventing Webflow layout breaks.
    """
    if not html_content: return ""
    try:
        soup = BeautifulSoup(f'<div>{html_content}</div>', "html.parser")
        return "".join(str(c) for c in soup.div.contents)
    except Exception as e:
        logging.error(f"HTML Sanitization failed: {e}")
        return html_content



def clean_json_response(raw_text: str) -> str:
    cleaned = re.sub(r'^```json\s*', '', raw_text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r'^```\s*', '', cleaned)
    cleaned = re.sub(r'```$', '', cleaned.strip())
    return cleaned

def parse_hybrid_gemini_response(raw_text: str) -> dict:
    delimiter = "|||HTML_BODY|||"
    if delimiter not in raw_text:
        return None
    parts = raw_text.split(delimiter)
    try:
        parsed_data = json.loads(clean_json_response(parts[0]))
        parsed_data['html_body'] = parts[1].strip()
        return parsed_data
    except json.JSONDecodeError:
        return None

def extract_dev_name_from_pulse(pulse_name: str, qdrant_meta: dict) -> tuple:
    """
    Dynamically matches any known Qdrant development name inside the Pulse title.
    Returns a tuple: (Matched_Development_Name, Qdrant_Enrichment_Data)
    """
    if not pulse_name: return "", {}
    
    lower_title = pulse_name.lower()
    
    # Sort known Qdrant names from longest to shortest 
    # (This ensures "Costa Caribe" matches before "Costa" if both existed)
    known_names = sorted(qdrant_meta.keys(), key=len, reverse=True)
    
    for known_name in known_names:
        if known_name in lower_title:
            return known_name.title(), qdrant_meta[known_name]
            
    # Fallback just in case it's a completely new development not in Qdrant yet
    base_name = pulse_name.split(':')[0].strip()
    return base_name, {}

def inject_pedagogic_layer(html_body: str) -> str:
    parts = re.split(r'(<[^>]+>)', html_body)
    
    def replacer(match):
        word = match.group(0)
        definition = ""
        for k, v in PEDAGOGIC_GLOSSARY.items():
            if k.lower() == word.lower():
                definition = v
                break
        return f'<span class="fin-term" data-definition="{definition}">{word}</span>'

    for i in range(len(parts)):
        if i % 2 == 0:
            parts[i] = GLOSSARY_PATTERN.sub(replacer, parts[i])
            
    return "".join(parts)

# --- Webflow Translation Helpers ---

def capture_whitespace(text):
    if not text: return "", ""
    l_space = re.match(r'^(\s*)', text).group(1)
    r_space = re.search(r'(\s*)$', text).group(1)
    return l_space, r_space

def localize_url_for_es(url):
    if not url: return url
    try:
        if "casamigo.net" in url:
            if "/es/" in url or url.endswith("/es"): return url
            parsed = urlparse(url)
            new_path = f"/es{parsed.path}" if parsed.path.startswith('/') else f"/es/{parsed.path}"
            if parsed.path == "" or parsed.path == "/": new_path = "/es"
            return urlunparse((parsed.scheme, parsed.netloc, new_path, parsed.params, parsed.query, parsed.fragment))
        return url
    except: return url

def translate_batch_with_gemini(texts):
    if not texts: return[]
    prompt = TRANSLATION_PROMPT.format(segments=" ||| ".join(texts))
    try:
        response = call_llm_with_retry(prompt, temperature=0.2, max_tokens=4000, model_name=TRANSLATION_MODEL)
        response_text = response.text
    except Exception as e:
        logging.error(f"Translation batch API call failed: {e}")
        return texts
    
    response_text = re.sub(r'^(Translation|Traducción):\s*', '', response_text, flags=re.IGNORECASE)
    parts = response_text.split("|||")
    translated =[]
    for t in parts:
        clean_t = re.sub(r'^[\[\"\'\*\s\n]+|[\]\"\'\*\s\n]+$', '', t)
        translated.append(clean_t)

    if len(translated) != len(texts):
        # A single string is not a batch: the model sometimes splits a summary
        # at sentence breaks and returns several segments. Join them rather
        # than losing the translation (and failing the brief).
        if len(texts) == 1:
            joined = " ".join(part for part in translated if part).strip()
            if joined:
                logging.warning("Translation returned %d segments for one string; using the joined translation.", len(translated))
                return [joined]
        logging.warning(f"Translation mismatch: expected {len(texts)} segments, got {len(translated)}.")
        return None 

    return translated

def translate_html_safely(html_content):
    if not html_content: return ""
    
    wrapper_id = "reai-translate-wrapper"
    soup = BeautifulSoup(f'<div id="{wrapper_id}">{html_content}</div>', "html.parser")
    meta_list =[]
    has_content_regex = re.compile(r'[a-zA-Z0-9áéíóúÁÉÍÓÚñÑ]')

    # 1. Grab Visible Text Nodes
    for n in soup.find_all(string=True):
        if not isinstance(n, Comment) and n.parent.name not in['script', 'style', 'code', 'pre']:
            clean_text = n.string.strip()
            if clean_text and has_content_regex.search(clean_text):
                l, r = capture_whitespace(n.string)
                meta_list.append({'node': n, 'clean': clean_text, 'l': l, 'r': r, 'is_attr': False})

    # 2. Grab 'data-definition' attributes for Tooltips!
    for tag in soup.find_all(attrs={"data-definition": True}):
        clean_text = tag['data-definition'].strip()
        if clean_text and has_content_regex.search(clean_text):
            meta_list.append({'node': tag, 'clean': clean_text, 'is_attr': True})

    if meta_list:
        original_texts = [m['clean'] for m in meta_list]
        translated_texts =[]
        
        chunk_size = 15 
        total_chunks = (len(original_texts) + chunk_size - 1) // chunk_size
        logging.info(f"Translating {len(original_texts)} items (incl. Tooltips) across {total_chunks} chunks...")

        for i in range(0, len(original_texts), chunk_size):
            chunk = original_texts[i:i+chunk_size]
            logging.info(f"  -> Translating chunk {i//chunk_size + 1}/{total_chunks}...")
            t_chunk = translate_batch_with_gemini(chunk)
            
            if t_chunk: 
                translated_texts.extend(t_chunk)
            else:
                logging.warning(f"  -> Chunk {i//chunk_size + 1} size mismatch. Falling back to 1-by-1...")
                for idx, txt in enumerate(chunk):
                    single = translate_batch_with_gemini([txt])
                    if single:
                        translated_texts.extend(single)
                    else:
                        translated_texts.append(txt)
                        
        for m, t in zip(meta_list, translated_texts):
            if m['is_attr']:
                m['node']['data-definition'] = t
            else:
                m['node'].replace_with(f"{m['l']}{t}{m['r']}")
            
    # Localize Links
    for a in soup.find_all('a', href=True):
        a['href'] = localize_url_for_es(a['href'])
        
    root_div = soup.find('div', id=wrapper_id)
    return "".join([str(child) for child in root_div.contents])

def get_site_locales():
    global CACHED_LOCALES
    if CACHED_LOCALES: return CACHED_LOCALES
    if not WEBFLOW_SITE_ID: return {}
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    try:
        url = f"https://api.webflow.com/v2/sites/{WEBFLOW_SITE_ID}"
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        data = r.json()
        locales = data.get('locales', {})
        if locales.get('primary'): CACHED_LOCALES['primary'] = locales['primary'].get('cmsLocaleId')
        for loc in locales.get('secondary',[]):
            if loc.get('tag', '').lower().startswith('es'):
                CACHED_LOCALES['secondary'] = loc.get('cmsLocaleId')
                break
        logging.info(f"📍 Locales Found: Primary={CACHED_LOCALES.get('primary')}, Secondary={CACHED_LOCALES.get('secondary')}")
        return CACHED_LOCALES
    except Exception as e:
        logging.error(f"Failed to fetch Locales: {e}")
    return {}

def robust_patch(collection_id, item_id, patch_data, locale_id, session):
    url = f"https://api.webflow.com/v2/collections/{collection_id}/items/{item_id}"
    base_payload = {"cmsLocaleId": locale_id, "isDraft": False, "isArchived": False}
    max_retries = 3
    for attempt in range(max_retries):
        try:
            payload = base_payload.copy()
            payload["fieldData"] = patch_data
            r = session.patch(url, json=payload)
            if r.status_code in[404, 429, 500, 502]:
                if attempt < max_retries - 1:
                    time.sleep(5.0)
                    continue
                else: r.raise_for_status()
            if r.status_code == 400: raise requests.exceptions.HTTPError("400 Bad Request", response=r)
            r.raise_for_status()
            return True
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 400:
                logging.warning("⚠️ Bulk Patch Failed (400). Switching to Single-Field Mode...")
                success_count = 0
                for slug, value in patch_data.items():
                    single_payload = base_payload.copy()
                    single_payload["fieldData"] = {slug: value}
                    try:
                        time.sleep(0.5)
                        session.patch(url, json=single_payload).raise_for_status()
                        logging.info(f"   ✅ Saved '{slug}'")
                        success_count += 1
                    except Exception as ex: logging.error(f"   ❌ Failed to save '{slug}': {ex}")
                return success_count > 0
            logging.error(f"❌ Patch failed for {locale_id}: {e}")
            return False
    return False

def perform_two_tier_publish(item_id, collection_id, site_id):
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0", "content-type": "application/json"}
    item_published = False
    site_published = not site_id
    try:
        url_item_pub = f"https://api.webflow.com/v2/collections/{collection_id}/items/publish"
        r = requests.post(url_item_pub, headers=headers, json={"items":[{"id": item_id}]})
        r.raise_for_status()
        item_published = True
        logging.info(f"Tier 1 Publish (Item) Success for {item_id}")
    except Exception as e: logging.error(f"Tier 1 Publish Failed: {e}")
    try:
        if site_id:
            url_site_pub = f"https://api.webflow.com/v2/sites/{site_id}/publish"
            publish_payload = {"publishToWebflowSubdomain": True}
            if WEBFLOW_CUSTOM_DOMAIN_IDS:
                publish_payload["customDomains"] = WEBFLOW_CUSTOM_DOMAIN_IDS
            else:
                logging.warning(
                    "WEBFLOW_CUSTOM_DOMAIN_IDS is unset; automatic reports will only publish "
                    "to the Webflow subdomain."
                )
            r = requests.post(url_site_pub, headers=headers, json=publish_payload)
            r.raise_for_status()
            site_published = True
            logging.info("Tier 2 Publish (Site) Success: %s", publish_payload)
    except Exception as e: logging.warning(f"Tier 2 Publish Failed: {e}")
    return item_published and site_published

def resolve_schema_map(collection_id):
    url = f"https://api.webflow.com/v2/collections/{collection_id}"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        data = r.json()
        return {f['displayName']: f['slug'] for f in data.get('fields',[])}
    except Exception as e:
        logging.error(f"Failed to fetch Webflow schema: {e}")
        return {}

# --- STEP 1: Fetch Monthly City Reports & URLs ---

def site_city_reports() -> tuple:
    """City baselines from the site's own SQL research store, without Webflow.

    The Monday benchmark writes one payload per city; the city page URL comes
    from the published route inventory so the report links stay canonical.
    """
    city_html_map = {}
    city_url_map = {}
    if sql_source is None or sql_source.source() != "sql":
        logging.error("Site publication mode needs the SQL city briefs; none are available.")
        return city_html_map, city_url_map
    routes = {}
    try:
        from pathlib import Path
        sitemap = Path(os.getenv("CASAMIGO_SITEMAP_URLS", "/mnt/storage/casamigo-export/latest/sitemap-urls.json"))
        for url in json.loads(sitemap.read_text(encoding="utf-8")):
            path = urlsplit(url).path.strip("/")
            if path.startswith("cities/") and path.count("/") == 1:
                routes[path.split("/")[1]] = url.rstrip("/")
    except (OSError, ValueError) as error:
        logging.warning("City route inventory unavailable: %s", error)
    for brief in sql_source.city_brief_payloads():
        city_name = str(brief.get("city_name") or "").strip()
        if not city_name:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", city_name.lower()).strip("-")
        city_html_map[city_name] = json.dumps(
            {key: brief.get(key) for key in ("market_stats", "trends", "last_updated")},
            ensure_ascii=False, default=str)
        city_url_map[city_name] = routes.get(slug, f"https://www.casamigo.net/cities/{slug}/")
    logging.info("Loaded %d city baselines from the SQL research store.", len(city_html_map))
    return city_html_map, city_url_map


def fetch_city_reports() -> tuple:
    logging.info("Fetching Monthly City Reports to establish baseline Research...")
    if not site_publish.webflow_configured():
        return site_city_reports()
    url = f"https://api.webflow.com/v2/collections/{WEBFLOW_CITIES_COLLECTION_ID}/items"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0"}
    
    city_html_map = {}
    city_url_map = {}
    
    try:
        r = requests.get(url, headers=headers)
        r.raise_for_status()
        items = r.json().get('items',[])
        
        for item in items:
            if item.get('isArchived') or item.get('isDraft'): continue
            fields = item.get('fieldData', {})
            city_name = fields.get('name', 'Unknown City')
            slug = fields.get('slug', '')
            
            html_content = (
                fields.get('html_content') or 
                fields.get('html-content') or 
                fields.get('htmlcontent') or
                fields.get('post-body') or
                fields.get('content')
            )
            
            if not html_content:
                for key, val in fields.items():
                    if 'html' in key.lower() and isinstance(val, str) and len(val) > 100:
                        html_content = val
                        break

            if city_name != 'Unknown City' and html_content:
                city_html_map[city_name] = html_content
                city_url_map[city_name] = f"https://www.casamigo.net/cities/{slug}" if slug else "#"
                
    except Exception as e:
        logging.error(f"Failed to fetch city reports: {e}")
    
    return city_html_map, city_url_map

def generate_research_summaries(city_html_map: dict) -> dict:
    if not city_html_map: return {}
    logging.info("Synthesizing Research Summaries via Gemini...")
    
    prompt = f"""
    You are the Head of Research at an elite Real Estate Private Equity firm. 
    I am providing you with our latest Monthly Market Reports for various cities in HTML format.
    
    For each city, write a brutally honest, 3-4 sentence summary outlining:
    1. The core investment thesis.
    2. Major headwinds (e.g., Saturation, risks).
    3. Neighborhood-specific strategies (e.g., Avoid Centro, buy Ejidal).
    
    RAW HTML DATA:
    {json.dumps(city_html_map, indent=2)}
    
    OUTPUT FORMAT:
    Return ONLY a valid JSON object mapping the City Name to its research summary.
    """
    try:
        response = call_llm_with_retry(prompt, temperature=0.1, max_tokens=8192, model_name=GOOGLE_VISION_MODEL)
        if response is None:
            logging.error("Research summary model returned no response")
            return {}
        return json.loads(clean_json_response(response.text))
    except Exception as e:
        logging.error(f"Failed to generate Research Summaries: {e}")
        return {}

# --- STEP 2: Fetch and Enrich Weekly Data ---

def get_qdrant_developments(qc: QdrantClient = None) -> dict:
    if sql_source is not None and sql_source.source() == "sql":
        index = sql_source.development_index()
        return {
            key: {
                "property_url": value.get("property_url") or "#",
                "city": value.get("city") or "Riviera Maya",
                "image_url": value.get("image_url") or None,
                "image_alt": value.get("name"),
            }
            for key, value in index.items()
        }
    meta_map = {}
    try:
        results, _ = qc.scroll(collection_name=QDRANT_DEV_COLLECTION, limit=5000, with_payload=True)
        for point in results:
            p = point.payload
            name = p.get('development_name')
            if not name: continue
            
            best_image = None
            images = p.get('images',[])
            if images:
                images.sort(key=lambda x: x.get("quality_score", 0), reverse=True)
                best_image = images[0]

            meta_map[name.lower().strip()] = {
                "property_url": p.get('property_url', '#'),
                "city": p.get('city', 'Riviera Maya'),
                "image_url": best_image.get('url') if best_image else None,
                "image_alt": best_image.get('alt_text', f'{name} Real Estate') if best_image else None,
            }
    except Exception as e:
        logging.error(f"Qdrant fetch failed: {e}")
    return meta_map

def fetch_recent_pulse_items(qc: QdrantClient = None) -> list:
    if sql_source is not None and sql_source.source() == "sql":
        logging.info("Fetching recent Pulse items from MCP SQLite (wire_items)...")
        qdrant_meta = get_qdrant_developments()
        raw_items = sql_source.recent_news(days=7, limit=500)
    else:
        logging.info("Fetching recent Pulse items from Qdrant...")
        from lib.news_store import fetch_weekly_pulses

        qdrant_meta = get_qdrant_developments(qc)
        raw_items = fetch_weekly_pulses(qc, days=7)
    recent_items = []

    for item in raw_items:
        pulse_name = item.get('short_title', '')
        slug = item.get('slug', '')

        raw_dev_name = str(item.get("development_name") or "").strip()
        dev_name, enrichment = extract_dev_name_from_pulse(pulse_name, qdrant_meta)
        if raw_dev_name:
            direct_enrichment = qdrant_meta.get(raw_dev_name.casefold())
            if direct_enrichment:
                dev_name = raw_dev_name
                enrichment = direct_enrichment
        source_payload = {
            **item,
            "document_url": item.get("document_url") or item.get("pdf_url"),
            # The event record is the source of truth for its own listing. Use
            # catalog enrichment only for older events that lack the field.
            "property_url": item.get("property_url") or enrichment.get("property_url"),
        }
        source_url = public_source_url(source_payload)
        listing_url = public_listing_url(source_payload)

        recent_items.append({
            "pulse_name": pulse_name,
            "title": pulse_name,
            "short_title": pulse_name,
            "development_name": dev_name or item.get('development_name', ''),
            "city": item.get('city') or enrichment.get('city', 'Riviera Maya'),
            "category": item.get('category', 'Market update'),
            "timestamp": item.get('timestamp', ''),
            "slug": slug,
            "summary_text": item.get('twitter_summary', ''),
            "twitter_summary": item.get('twitter_summary', ''),
            "image_url": enrichment.get('image_url') or item.get('main_image'),
            "image_alt": enrichment.get('image_alt') or item.get('image_alt', ''),
            "property_url": listing_url,
            "listing_url": listing_url,
            "document_url": item.get("document_url", ""),
            "pdf_url": item.get("pdf_url", ""),
            # Keep news_url as a compatibility alias for older prompt/parser
            # callers, but make it the individual listing rather than a
            # retired editorial route or a generic properties index.
            "source_url": source_url,
            "news_url": listing_url,
        })

    logging.info(f"Found {len(recent_items)} new Pulse updates in the last 7 days.")
    return recent_items



# --- STEP 3: Generate the Unified Report via Gemini ---
def generate_gemini_report(aggregated_data: list, city_context: dict) -> dict:
    if not aggregated_data: return None

    logging.info(f"Drafting Unified Editorial Report with Google Gemini...")
    
    prompt = f"""
You are the Chief Investment Officer (CIO) of an elite Real Estate Private Equity firm. 
You must write our Weekly Market Intelligence Report using the raw weekly data.

CRITICAL HYPERLINKING RULES:
1. CITY RESEARCH: You are provided with our firm's long-term "Research Summaries" and exact "Report URLs" for each city. You MUST use the weekly raw data to PROVE or NAVIGATE this research. Embed an HTML hyperlink to the city's report URL natively in the text.
 2. DEVELOPMENT LINKS: Whenever you cite or mention a specific development by name in the Macro Theses or Market Briefs, embed an HTML hyperlink on its name pointing to that item's exact "listing_url". Every Weekly Market Brief link must open that development's individual /property/... page. Never use "/properties", "/property-news/", "/post/", or a different development. If an item has no individual listing_url, leave its name unlinked rather than guessing. Use "source_url" only when explicitly citing the underlying source document.
 3. DATA ROOM LINKS: For the 'View Data Room' buttons in the Asset Spotlights, copy the exact "property_url" string from the raw data. DO NOT guess, invent, or format the URL. If an item has no valid individual listing URL, omit the button rather than sending visitors to the public listings index. If you duplicate a card to reach 3 total cards, duplicate the exact "property_url" as well.

CITY RESEARCH CONTEXT & URLS:
{json.dumps(city_context, indent=2)}

RAW WEEKLY DATA:
{json.dumps(aggregated_data, indent=2)}

YOUR PERSONA & DYNAMIC ANALYTICAL FRAMEWORK:
- If data shows Financing: Discuss cost of capital, IRR, and hedge against TIIE.
- If data shows Selling Out: Discuss absorption velocity and scarcity.
- If data shows Construction: Discuss risk de-escalation.
- Include a "Plain English Translation" box after each thesis.

PEDAGOGIC LAYER (RETAIL INVESTOR HAND-HOLDING):
Maintain your elite institutional tone in the main paragraphs. However, if you natively introduce a complex financial concept NOT in the standard glossary, wrap the term using this exact HTML span format so our JS tooltip engine can catch it.
Example: <span class="fin-term" data-definition="The expected compound annual rate of return.">IRR</span>

CRITICAL ANTI-LAZINESS DIRECTIVE:
You are generating production HTML. You MUST write every single line of code requested. DO NOT stop early. DO NOT output comments like "<!-- repeat for card 3 -->". Write out the full HTML for Spotlight Card 1, Spotlight Card 2, AND Spotlight Card 3. 
If you have fewer than 3 properties in the raw data, YOU MUST DUPLICATE a property to ensure EXACTLY 3 cards are rendered. Failure to output the complete HTML for all 3 cards will permanently break our parsing engine.

INSTRUCTIONS & INSTITUTIONAL FORMATTING:
Output exactly TWO Macro Theses, exactly ONE Market Briefs block, and EXACTLY 3 Asset Spotlights in the right sidebar. 

1. EXECUTIVE SUMMARY & QUICK NAV:
   <div style="background-color: #111111; color: #ffffff; padding: 32px; border-radius: 12px; margin-bottom: 48px; box-shadow: 0 10px 30px rgba(0,0,0,0.1);">
     <h4 style="margin-top: 0; color: #ff6314; font-size: 13px; text-transform: uppercase; letter-spacing: 1.5px; margin-bottom: 16px;">Executive Summary</h4>
     <p style="font-size: 17px; line-height: 1.7; margin-bottom: 24px; color: #f0f0f0;">[Write a ruthless, 3-sentence CIO-level summary of the week's macro shifts.]</p>
     
     <div style="border-top: 1px solid #333333; padding-top: 16px; font-size: 14px; display: flex; flex-wrap: wrap; gap: 16px; align-items: center;">
       <span style="color: #888888; font-weight: 600; font-size: 12px; letter-spacing: 1px;">JUMP TO THESIS:</span>
       <a href="#thesis-1" style="color: #ffffff; text-decoration: none; border-bottom: 1px dotted #ff6314; transition: opacity 0.2s;">[Short Title 1]</a>
       <a href="#thesis-2" style="color: #ffffff; text-decoration: none; border-bottom: 1px dotted #ff6314; transition: opacity 0.2s;">[Short Title 2]</a>
       <a href="#market-briefs" style="color: #ffffff; text-decoration: none; border-bottom: 1px dotted #ff6314; transition: opacity 0.2s;">Market Briefs</a>
     </div>
   </div>

2. MAIN TWO-COLUMN WRAPPER:
   <div style="display: flex; flex-wrap: wrap; gap: 48px; align-items: flex-start;">
       
       <div style="flex: 1 1 60%; min-width: 300px;">
           <!-- MACRO THESIS 1 -->
           <h2 id="thesis-1" style="font-size: 28px; margin-top: 0; margin-bottom: 24px; border-bottom: 1px solid #eaeaea; padding-bottom: 12px; color: #111;">[Thesis 1 Title]</h2>
            <p style="font-size: 16px; line-height: 1.7; color: #444; margin-bottom: 20px;">[Deep institutional paragraph. EMBED HYPERLINK to the city's report and any development's "listing_url".]</p>
           
           <div style="background-color: #fff6f0; border-left: 4px solid #ff6314; padding: 20px; border-radius: 0 8px 8px 0; margin-bottom: 48px;">
               <h4 style="margin-top: 0; font-size: 12px; text-transform: uppercase; color: #ff6314; letter-spacing: 1px; margin-bottom: 8px;">The "Plain English" Translation</h4>
               <p style="margin: 0; font-size: 15px; color: #444; line-height: 1.6;">[Explain simply for a retail buyer.]</p>
           </div>

           <!-- MACRO THESIS 2 -->
           <h2 id="thesis-2" style="font-size: 28px; margin-top: 0; margin-bottom: 24px; border-bottom: 1px solid #eaeaea; padding-bottom: 12px; color: #111;">[Thesis 2 Title]</h2>
            <p style="font-size: 16px; line-height: 1.7; color: #444; margin-bottom: 20px;">[Deep institutional paragraph. EMBED HYPERLINK to the city's report and any development's "listing_url".]</p>
           
           <div style="background-color: #fff6f0; border-left: 4px solid #ff6314; padding: 20px; border-radius: 0 8px 8px 0; margin-bottom: 48px;">
               <h4 style="margin-top: 0; font-size: 12px; text-transform: uppercase; color: #ff6314; letter-spacing: 1px; margin-bottom: 8px;">The "Plain English" Translation</h4>
               <p style="margin: 0; font-size: 15px; color: #444; line-height: 1.6;">[Explain simply for a retail buyer.]</p>
           </div>

           <!-- MARKET BRIEFS -->
           <h2 id="market-briefs" style="font-size: 24px; margin-top: 0; margin-bottom: 24px; color: #111;">Weekly Market Briefs</h2>
           <div style="background-color: #fbfbfb; border: 1px solid #f0f0f0; border-radius: 8px; padding: 20px; margin-bottom: 48px;">
               <ul style="margin-bottom: 0; font-size: 15px; line-height: 1.6; color: #444; padding-left: 20px;">
                    <li style="margin-bottom: 12px;"><strong>[City Name] | <a href="[listing_url]" style="color: #ff6314; text-decoration: none;">[Development Name]</a>:</strong> [1-sentence hard data update]</li>
               </ul>
           </div>
       </div>
       
       <div style="flex: 1 1 30%; min-width: 300px; background-color: #f9f9fc; padding: 24px; border-radius: 12px; border: 1px solid #eef;">
           <h4 style="margin-top: 0; font-size: 13px; font-weight: 700; text-transform: uppercase; letter-spacing: 1px; color: #111; margin-bottom: 24px; border-bottom: 2px solid #ff6314; padding-bottom: 12px; display: inline-block;">Targeted Acquisitions</h4>
           
           <!-- SPOTLIGHT CARD 1 (MANDATORY) -->
           <div style="background: #ffffff; border: 1px solid #eaeaea; border-radius: 8px; margin-bottom: 24px; box-shadow: 0 4px 12px rgba(0,0,0,0.03);">
               <div style="background: #f5f5f5; position: relative; border-radius: 8px 8px 0 0; overflow: hidden;">
                   <div style="position: absolute; top: 12px; left: 12px; background: rgba(0,0,0,0.7); color: #fff; font-size: 10px; text-transform: uppercase; padding: 4px 8px; border-radius: 4px; letter-spacing: 1px; z-index: 10;">[City Name 1]</div>
                   <img src="[image_url_1]" alt="[image_alt_1]" style="width: 100%; height: 160px; object-fit: cover; display: block;" loading="lazy" />
               </div>
               <div style="padding: 16px;">
                   <h5 style="margin: 0 0 8px 0; font-size: 17px; color: #111;">[Development Name 1]</h5>
                   <p style="margin: 0 0 16px 0; font-size: 14px; color: #555; line-height: 1.5;">[Why does this asset beat the headwinds?]</p>
                   <a href="[property_url_1]" style="background-color: #111; color: #fff; padding: 10px 0; border-radius: 6px; text-decoration: none; font-weight: 600; font-size: 13px; display: block; text-align: center; transition: background 0.2s;">View Data Room &rarr;</a>
               </div>
           </div>

           <!-- SPOTLIGHT CARD 2 (MANDATORY - Duplicate data if necessary) -->
           <div style="background: #ffffff; border: 1px solid #eaeaea; border-radius: 8px; margin-bottom: 24px; box-shadow: 0 4px 12px rgba(0,0,0,0.03);">
               <div style="background: #f5f5f5; position: relative; border-radius: 8px 8px 0 0; overflow: hidden;">
                   <div style="position: absolute; top: 12px; left: 12px; background: rgba(0,0,0,0.7); color: #fff; font-size: 10px; text-transform: uppercase; padding: 4px 8px; border-radius: 4px; letter-spacing: 1px; z-index: 10;">[City Name 2]</div>
                   <img src="[image_url_2]" alt="[image_alt_2]" style="width: 100%; height: 160px; object-fit: cover; display: block;" loading="lazy" />
               </div>
               <div style="padding: 16px;">
                   <h5 style="margin: 0 0 8px 0; font-size: 17px; color: #111;">[Development Name 2]</h5>
                   <p style="margin: 0 0 16px 0; font-size: 14px; color: #555; line-height: 1.5;">[Why does this asset beat the headwinds?]</p>
                   <a href="[property_url_2]" style="background-color: #111; color: #fff; padding: 10px 0; border-radius: 6px; text-decoration: none; font-weight: 600; font-size: 13px; display: block; text-align: center; transition: background 0.2s;">View Data Room &rarr;</a>
               </div>
           </div>

           <!-- SPOTLIGHT CARD 3 (MANDATORY - Duplicate data if necessary) -->
           <div style="background: #ffffff; border: 1px solid #eaeaea; border-radius: 8px; margin-bottom: 24px; box-shadow: 0 4px 12px rgba(0,0,0,0.03);">
               <div style="background: #f5f5f5; position: relative; border-radius: 8px 8px 0 0; overflow: hidden;">
                   <div style="position: absolute; top: 12px; left: 12px; background: rgba(0,0,0,0.7); color: #fff; font-size: 10px; text-transform: uppercase; padding: 4px 8px; border-radius: 4px; letter-spacing: 1px; z-index: 10;">[City Name 3]</div>
                   <img src="[image_url_3]" alt="[image_alt_3]" style="width: 100%; height: 160px; object-fit: cover; display: block;" loading="lazy" />
               </div>
               <div style="padding: 16px;">
                   <h5 style="margin: 0 0 8px 0; font-size: 17px; color: #111;">[Development Name 3]</h5>
                   <p style="margin: 0 0 16px 0; font-size: 14px; color: #555; line-height: 1.5;">[Why does this asset beat the headwinds?]</p>
                   <a href="[property_url_3]" style="background-color: #111; color: #fff; padding: 10px 0; border-radius: 6px; text-decoration: none; font-weight: 600; font-size: 13px; display: block; text-align: center; transition: background 0.2s;">View Data Room &rarr;</a>
               </div>
           </div>
           
       </div>
   </div>
   <!-- YOU MUST OUTPUT THESE CLOSING DIVS TO PREVENT CORRUPTION -->

CRITICAL OUTPUT FORMAT:
{{
  "title": "Your Catchy, Data-Driven SEO Title Here",
  "summary": "Write a powerful 3-sentence executive summary."
}}
|||HTML_BODY|||[Insert exactly the formatted HTML here.]
"""

    try:
        # TEMPERATURE set to 0.3 for stricter structural adherence, preventing skips and cuts
        response = call_llm_with_retry(prompt, temperature=0.3, max_tokens=8192, model_name=GOOGLE_VISION_MODEL)
        if response is None:
            logging.error("Weekly report model returned no response")
            return None
        parsed_data = parse_hybrid_gemini_response(response.text)
        if not parsed_data:
            logging.error(
                "Weekly report response did not match the hybrid format; length=%d prefix=%r",
                len(response.text or ""),
                (response.text or "")[:600],
            )
            return None
    
        if parsed_data:
            raw_html = parsed_data.get('html_body', '')
            
            # --- Scrub the forced completion texts if Gemini included them ---
            raw_html = raw_html.replace('<!-- YOU MUST OUTPUT THESE CLOSING DIVS TO PREVENT CORRUPTION -->', '')
            
            # --- NEW: Strip trailing markdown backticks that crash Webflow ---
            raw_html = re.sub(r'^```html\s*', '', raw_html.strip(), flags=re.IGNORECASE)
            raw_html = re.sub(r'```\s*$', '', raw_html.strip())
            
            # 1. Sanitize the HTML to auto-repair any Gemini cut-offs
            sanitized_html = sanitize_html(raw_html)
    
            # 2. Inject pedagogic layer into the structurally safe HTML
            parsed_data['html_body'] = inject_pedagogic_layer(sanitized_html)
    
            logging.info(f"✅ Gemini successfully generated report: {parsed_data['title']}")
            return parsed_data

    except Exception as e:
        logging.error(f"Gemini API request failed: {e}")
    return None


# --- STEP 4: Push to Webflow (Multi-Locale + Staging Publish) ---

def publish_weekly_report(
    report_data: dict,
    main_image_url: str,
    live_items: list[dict] | None = None,
) -> bool:
    title = report_data.get('title')
    summary = report_data.get('summary')
    base_html = report_data.get('html_body')

    if not title or not base_html: return False

    if not site_publish.webflow_configured():
        date_str = datetime.now().strftime('%Y-%m-%d')
        slug = re.sub(r'[^a-z0-9\s-]', '', title.lower())
        slug = re.sub(r'[\s-]+', '-', slug).strip('-')
        final_slug = f"{slug}-{date_str}"
        article = decorate_article_html(base_html)
        article = normalize_market_brief_links(article, live_items or [])

        es_title_batch = translate_batch_with_gemini([title])
        es_title = es_title_batch[0] if es_title_batch else ""
        es_summary_batch = translate_batch_with_gemini([summary]) if summary else []
        es_summary = es_summary_batch[0] if es_summary_batch else ""
        es_html = translate_html_safely(article)
        # Fail closed: an English body under a Spanish heading is not a bilingual
        # edition, and the owner must never receive one as if it were.
        if not es_title or not es_html or not es_html.strip() or es_html.strip() == article.strip():
            logging.error("Spanish translation is incomplete; the weekly brief was not staged.")
            return False

        from reaiupdate.lib.payload_weekly_draft import WeeklyDraftError, stage_weekly_draft
        try:
            receipt = stage_weekly_draft(
                title=title, summary=summary, html_body=article,
                es_title=es_title, es_summary=es_summary or summary, es_html=es_html,
                image_url=main_image_url, slug=final_slug,
                published_at=datetime.now().strftime('%Y-%m-%dT00:00:00.000Z'),
            )
        except WeeklyDraftError as error:
            logging.error("Weekly brief could not be staged as a Payload draft: %s", error)
            return False

        # Publication is an owner action. The edition is staged beside the public
        # dataset, never in it: `ops/publish_weekly_edition.py` promotes it only
        # after the owner publishes the Payload post in both locales.
        for locale, values in (
            ("en", {"title": title, "summary": summary, "html": article}),
            ("es", {"title": es_title, "summary": es_summary or summary, "html": es_html}),
        ):
            site_publish.write_localized_dataset("weekly-report-staged", locale, {
                **values, "image": main_image_url, "slug": final_slug,
                "translated": True, "published": False,
                "payloadDocumentId": receipt["documentId"],
                "payloadDraftHash": receipt["draftHash"],
            })
        logging.info("Weekly brief staged as Payload draft %s (%s) for owner review; the public "
                     "current-edition surface is unchanged until that post is published.",
                     receipt["documentId"], final_slug)
        return True

    # Keep the generated article body as the source of truth while adding a
    # stable semantic layer. Pulse document links are authored inside the
    # Weekly Market Briefs block; do not add a second live-context panel.
    base_html = decorate_article_html(base_html)
    base_html = normalize_market_brief_links(base_html, live_items or [])
    
    logging.info(f"Preparing to push '{title}' to Webflow with Staging Publish & Translations...")
    
    schema_map = resolve_schema_map(WEBFLOW_BLOG_COLLECTION_ID)
    content_slug = schema_map.get("Post Body", "post-body")
    summary_slug = schema_map.get("Post Summary", "post-summary")
    image_slug = schema_map.get("Main Image", "main-image")
    
    url_create = f"https://api.webflow.com/v2/collections/{WEBFLOW_BLOG_COLLECTION_ID}/items/bulk"
    headers = {"Authorization": f"Bearer {WEBFLOW_API_KEY}", "accept-version": "1.0.0", "content-type": "application/json"}
    
    date_str = datetime.now().strftime('%Y-%m-%d')
    slug = re.sub(r'[^a-z0-9\s-]', '', title.lower())
    slug = re.sub(r'[\s-]+', '-', slug).strip('-')
    final_slug = f"{slug}-{date_str}"

    shell_fields = {"name": title, "slug": final_slug}
    
    # Tooltip code explicitly concatenated AFTER processing to avoid mangling
    patch_field_data = {
        content_slug: base_html + "\n\n" + TOOLTIP_CODE,
        summary_slug: summary
    }
    
    if main_image_url and image_slug:
        patch_field_data[image_slug] = main_image_url

    locales = get_site_locales()
    cms_locale_ids =[]
    if locales.get('primary'): cms_locale_ids.append(locales['primary'])
    if locales.get('secondary'): cms_locale_ids.append(locales['secondary'])
    
    session = requests.Session()
    session.headers.update(headers)
    
    try:
        shell_payload = {"cmsLocaleIds": cms_locale_ids, "fieldData": shell_fields, "isArchived": False, "isDraft": False}
        logging.info("🐚 Creating 'Rich Shell' Item (Bulk Mode)...")
        r = session.post(url_create, json=shell_payload)
        
        if r.status_code == 400 and "slug" in r.text.lower():
            logging.warning("Slug collision detected, regenerating slug...")
            final_slug = f"{final_slug}-{int(time.time())}"
            shell_payload["fieldData"]["slug"] = final_slug
            r = session.post(url_create, json=shell_payload)
            
        r.raise_for_status()
        resp_json = r.json()
        
        new_item_id = resp_json['items'][0]['id'] if 'items' in resp_json else resp_json.get('id')
        logging.info(f"✅ Shell Created. ID: {new_item_id}")

        logging.info("⏳ Waiting 10s for Propagation...")
        time.sleep(10.0)

        if locales.get('primary'):
            logging.info("📝 Patching Primary Locale...")
            if not robust_patch(WEBFLOW_BLOG_COLLECTION_ID, new_item_id, patch_field_data, locales['primary'], session):
                return False

        es_locale_id = locales.get('secondary')
        if es_locale_id:
            logging.info("⏳ Pausing 2s before Secondary Patch...")
            time.sleep(2.0)
            logging.info("🌍 Starting ES Translation & Localization...")
            
            es_patch_data = patch_field_data.copy()
            
            es_name = translate_batch_with_gemini([title])
            if es_name: es_patch_data["name"] = es_name[0]
            
            es_summary = translate_batch_with_gemini([summary])
            if es_summary: es_patch_data[summary_slug] = es_summary[0]
            
            # HTML translation now correctly processes Tooltip attributes
            es_html = translate_html_safely(base_html)
            es_patch_data[content_slug] = es_html + "\n\n" + TOOLTIP_CODE
            
            logging.info(f"📝 Patching Secondary Locale ({es_locale_id})...")
            robust_patch(WEBFLOW_BLOG_COLLECTION_ID, new_item_id, es_patch_data, es_locale_id, session)

        logging.info("🚀 Triggering Final Publish...")
        if not perform_two_tier_publish(
            new_item_id,
            WEBFLOW_BLOG_COLLECTION_ID,
            WEBFLOW_SITE_ID,
        ):
            logging.error("❌ Publish completed only partially; treating pipeline as failed")
            return False
        return True
        
    except Exception as e:
        logging.error(f"❌ Webflow Post Sequence Failed: {e}")
        return False

# --- Main Execution ---

def run_weekly_pipeline() -> int:
    logging.info("=== Starting Unified Institutional Market Report Pipeline ===")
    
    if sql_source is not None and sql_source.source() == "sql":
        qc = None
    else:
        try:
            qc = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
        except Exception as e:
            logging.critical(f"Failed to connect to Qdrant: {e}")
            return 1

    city_html_map, city_url_map = fetch_city_reports()
    research_summaries = generate_research_summaries(city_html_map)

    city_context = {}
    for city, summary in research_summaries.items():
        city_context[city] = {
            "research_summary": summary,
            "report_url": city_url_map.get(city, "#")
        }

    recent_pulse_items = fetch_recent_pulse_items(qc)
    if not recent_pulse_items:
        logging.info("No new updates in the past 7 days. Exiting cleanly.")
        return 0

    # Added Debug logging so you can easily verify the urls populated correctly!
    logging.info(f"DEBUG: Sample of Data heading to Gemini: {json.dumps(recent_pulse_items[:2], indent=2)}")

    report_data = generate_gemini_report(recent_pulse_items, city_context)
    
    valid_images = [item['image_url'] for item in recent_pulse_items if item.get('image_url')]
    main_image_url = random.choice(valid_images) if valid_images else None
    if main_image_url:
        logging.info("Selected a rotating Hero Image from the recent Pulse Items.")
    
    if report_data and publish_weekly_report(
        report_data,
        main_image_url,
        live_items=recent_pulse_items,
    ):
        logging.info("=== Pipeline Completed Successfully ===")
    else:
        logging.error("=== Pipeline Failed ===")
        return 1

    return 0

if __name__ == '__main__':
    sys.exit(run_weekly_pipeline())
