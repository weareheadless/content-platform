import os
import argparse
import logging
import json
import requests
import re
import ast
from datetime import datetime
from typing import Dict, List, Any, Optional
from urllib.parse import quote 

from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Configure Logging
logging.basicConfig(
    level=logging.INFO, 
    format='%(asctime)s - %(levelname)s - [%(name)s] - %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger("WixSync")

# ==========================================
# CONFIGURATION
# ==========================================
class Config:
    GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
    QDRANT_URL = os.getenv("QDRANT_URL")
    QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
    QDRANT_COLLECTION = "seo_optimized_listings"
    
    WIX_ACCOUNT_ID = os.getenv("WIX_ACCOUNT_ID") 
    WIX_SITE_ID = os.getenv("WIX_SITE_ID")
    # The project the public site reads. `WIX_SITE_ID` is the legacy Editor
    # project; anything written there is published into a page nothing renders.
    WIX_CMS_SITE_ID = os.getenv("WIX_CMS_SITE_ID")
    WIX_API_KEY = os.getenv("WIX_API_KEY")
    WIX_COLLECTION_ID = os.getenv("WIX_COLLECTION_ID", "Recipes")
    WIX_API_BASE = "https://www.wixapis.com"
    SITE_BASE_URL = "https://www.susimacdonald.com"
    
    # Currency & Conversion
    EXCHANGE_RATE_MXN = 20.50 

# ==========================================
# VERIFIED FIELD MAPPING
# ==========================================
FIELD_MAPPING = {
    "title_primary": "title",           
    "title_long": "title12",            
    "url_slug": "link-recipes-title",   
    "url_absolute": "url",              
    "short_intro_html": "shortDescription", 
    "meta_text_1": "shortDescription1",
    "meta_text_2": "metaDescription",
    "price_text": "price",              
    "price_range": "priceRange",        
    "location": "location",             
    "zone": "location1",                
    "type": "type",                     
    "housing_type": "housingType",      
    "bed": "bed",                       
    "bath": "bath",                     
    "title_html": "title1",             
    "description_html": "introduction2",    
    "amenities_html": "introduction22",     
    "title_seo": "title2",              
    "main_image": "image",              
    "media_gallery": "mediagallery",          
    "media_gallery_bottom": "mediaGalleryBottom",
    "address": "address"
}

# ==========================================
# CLASS: GEMINI REWRITER
# ==========================================
class GeminiRewriter:
    def __init__(self, api_key: str, *, model_name: str | None = None,
                 base_url: str = "https://openrouter.ai/api/v1",
                 extra_body: Dict | None = None):
        from openai import OpenAI
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.model_name = model_name or os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017")
        self.extra_body = extra_body
        
        self.style_guide = """
        ROLE: Senior Real Estate Investment Analyst & Luxury Lifestyle Editor.
        TONE: Professional, authoritative, insightful, and inviting.
        AVOID: "Steinbeck" poetry, flowery adjectives ("tapestry", "nestled"), and AI fluff.
        FOCUS: Actionable insights, specific architectural details, and accurate data.
        FACTUALITY: Treat the supplied source as the complete evidence. Do not add
        facilities, market comparisons, rental demand, appreciation, yield, risk,
        or construction details unless explicitly supported by the source. Never
        embellish a category ("pool" must not become "rooftop infinity pool").
        Do not imply a renovation or conversion is approved or straightforward.
        Do not upgrade "controlled access" to "gated community", "security" to
        "surveillance/security personnel", or maintenance to a guaranteed outcome.
        Do not add qualifiers such as efficient, premium, spacious, or high-demand
        unless those exact claims appear in the source.
        When MCP provides a section explicitly labelled "Owner-provided reference
        (highest-priority reviewed source)", use those corrected facts over conflicting
        measurements in older brochure text; never repeat both values as if consistent.
        
        CRITICAL FORMATTING RULES:
        1. **OUTPUT HTML TAGS ONLY**: Use <p>, <ul>, <li>, <h2>, <strong>.
        2. **NO MARKDOWN**: Do not use **, ##, or ``` blocks.
        3. **NO INLINE STYLES**: Just use plain tags. I will style them programmatically.
        """

    def _generate(self, prompt: str) -> str:
        try:
            completion = self.client.chat.completions.create(
                model=self.model_name,
                messages=[{"role": "user", "content": prompt}],
                timeout=120,
                **({"extra_body": self.extra_body} if self.extra_body else {}),
            )
            clean_text = (completion.choices[0].message.content or "").strip()
            
            # 1. Remove Code Fences
            clean_text = clean_text.replace('```html', '').replace('```', '')
            
            # 2. Fix Markdown Bolding (**text** -> <strong>text</strong>)
            clean_text = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', clean_text)
            
            # 3. Fix Markdown Headings (## Title -> <h2>Title</h2>)
            clean_text = re.sub(r'^##\s+(.*?)$', r'<h2>\1</h2>', clean_text, flags=re.MULTILINE)
            
            # 4. INJECT SPACING (CSS) - This guarantees space between paragraphs
            # Replaces plain tags with styled tags containing margin-bottom
            clean_text = clean_text.replace('<p>', '<p style="margin-bottom: 16px;">')
            clean_text = clean_text.replace('<ul>', '<ul style="margin-bottom: 16px;">')
            clean_text = clean_text.replace('<h2>', '<h2 style="margin-bottom: 16px;">')
            
            # 5. Remove Meta-Commentary
            lower_text = clean_text.lower()
            if lower_text.startswith("here is") or lower_text.startswith("sure,") or lower_text.startswith("certainly"):
                if "\n" in clean_text:
                    clean_text = clean_text.split("\n", 1)[-1].strip()
            
            return clean_text
        except Exception as e:
            logger.error(f"Gemini Error: {e}")
            return ""

    def _get_type_context(self, listing_type: str) -> str:
        if listing_type == "Resale":
            return "CONTEXT: This is a RESALE property (Ready to move in). Focus on immediate livability and established value."
        else:
            return "CONTEXT: This is a PRE-SALE / NEW DEVELOPMENT. Focus on investment opportunity and future appreciation."

    def generate_intro_html(self, dev_name: str, city: str, summary: str, listing_type: str) -> str:
        context = self._get_type_context(listing_type)
        prompt = f"""
        {self.style_guide}
        {context}
        
        TASK: Write a concise introduction (Maximum 80 words) for "{dev_name}" in {city}.
        REQUIREMENTS:
        - **CENTER ALIGNMENT**: Wrap output in <div style="text-align: center;">.
        - **H2 HEADER**: Use a specific, factual heading; avoid generic lifestyle claims.
        - Body: Use <p> tags. 
        - **CONSTRAINT**: Maximum 3 sentences. Keep it punchy.
        - Use only claims stated in SOURCE DATA. Do not embellish amenities or imply
          rental returns, neighborhood demand, appreciation, or renovation approval.
        - Do not turn "controlled access" into "gated" or "security" into
          "surveillance". Do not add unsupported adjectives or facility details.
        SOURCE DATA: {summary}
        """
        result = self._generate(prompt)
        if result and "<div" not in result:
             return f'<div style="text-align: center;">{result}</div>'
        return result

    def generate_seo_meta(self, dev_name: str, city: str, summary: str) -> str:
        prompt = f"""
        TASK: Write a professional SEO Meta Description for "{dev_name}" in {city}.
        REQUIREMENTS: Plain text, max 155 chars, professional tone.
        SOURCE DATA: {summary}
        """
        return self._generate(prompt)

    def generate_seo_title(self, dev_name: str, city: str, summary: str,
                           property_type: str = "") -> str:
        prompt = f"""
        TASK: Write a search-optimized page title for "{dev_name}" in {city}.
        REQUIREMENTS: Plain text, maximum 60 characters. Include the place and
        property type or a distinctive verified attribute when it fits. Avoid
        generic luxury claims and do not invent facts.
        PROPERTY TYPE: {property_type or "not stated"}
        SOURCE DATA: {summary}
        """
        return self._generate(prompt)

    def generate_long_description(self, dev_name: str, city: str, details: str, listing_type: str) -> str:
        context = self._get_type_context(listing_type)
        prompt = f"""
        {self.style_guide}
        {context}
        
        TASK: Write a detailed property description (Maximum 180 words) for "{dev_name}" in {city}.
        REQUIREMENTS:
        - Header: Include a DESCRIPTIVE HTML <h2> heading.
        - Body: Use <p> tags.
        - Content: Include only specific facts stated in SOURCE DATA. Use detailed unit,
          area, layout, parking, storage, balcony, amenities and location facts when present.
        - Do not calculate price per square meter, compare against other inventory, or
          describe a neighborhood as high-demand/high-growth unless exact source evidence
          supports that claim. No invented design, infrastructure, or renovation details.
        - **CONSTRAINT**: Focus on architecture and location. Do NOT list amenities here.
        - START DIRECTLY WITH HTML.
        SOURCE DATA: {details}
        """
        return self._generate(prompt)

    def generate_specs_and_roi(self, dev_name: str, amenities: List[str], specs_summary: str, size_range: str, roi_info: str, listing_type: str, source_facts: str = "", lot_area_range: str = "") -> str:
        context = self._get_type_context(listing_type)
        
        prompt = f"""
        {self.style_guide}
        {context}
        
        TASK: Write a 3-part detailed section for "{dev_name}".
        
        **CURRENCY RULE:** The pricing provided is ALREADY in USD. Use it exactly as written. Do not convert.
        
        SECTION 1: Amenities
        - H2 Title: "Turnkey Amenities for [Creative Title]"
        - Format: HTML <ul> list with <li> items.
        - **CRITICAL FORMATTING**: 
          1. **Group related items** into categories (Wellness, Social, Services).
          2. **Constraint:** Use a MAXIMUM of 6-8 bullet points total.
          3. **Use HTML Tags**: Do NOT use asterisks (**). Use <strong> for bolding.
          4. **EMOJI RULE**: Use standard, relevant emojis for categories (e.g., 🏊 for Wellness, 👮 for Security).
          
           **REQUIRED FORMAT EXAMPLE:**
           <li>🏊 <strong>Wellness:</strong> Pool (use only source-supported detail).</li>
           <li>👮 <strong>Security:</strong> Security (include hours/access only if sourced).</li>
        
        - Source: {', '.join(amenities)}
        - Exact source evidence: {source_facts}
        - Do not expand a generic amenity into a more specific facility. Omit amenities
          whose details are not present in the source text.
        
        SECTION 2: Asset Specifications
        - H2 Title: "Asset Specifications: {listing_type} in {dev_name}"
        - Format: HTML <ul> list with <li> items.
        - Bullet 1: Surface Area: "{size_range}". (Condition: If this value is empty, do NOT create this bullet point).
        - Lot Area: "{lot_area_range}". Include as a separate bullet only when explicitly supplied; never merge it with built surface.
        - Bullet 2: Typologies & Pricing: {specs_summary}
        - Bullet 3: Call to Action: "Contact us for detailed inventory and pricing lists."
        
        SECTION 3: Investment Analysis & Market Potential
        - H2 Title: "Investment Analysis & Market Potential"
        - Format: Use exactly two separate <p> paragraphs.
        - Do not print "SECTION 1", "SECTION 2", or "SECTION 3" as visible labels;
          use the requested section headings only.
        - Source Data: "{roi_info}"
        - Instruction: Summarize only documented investment-relevant facts. For resale,
          mention ready-to-use/rental use only if the source explicitly says so. For presale,
          do not predict appreciation. If no market, rental, yield, or ROI facts are given,
          state that the source does not provide quantified return or demand data. Do not infer.
        """
        return self._generate(prompt)


# ==========================================
# CLASS: WIX MEDIA HANDLER
# ==========================================
class WixMediaHandler:
    def __init__(self, api_key: str, site_id: str):
        self.headers = {
            "Authorization": api_key,
            "wix-site-id": site_id,
            "Content-Type": "application/json"
        }

    def import_image(self, external_url: str, title: str) -> Optional[Dict]:
        try:
            r = requests.post(
                f"{Config.WIX_API_BASE}/site-media/v1/files/import", 
                headers=self.headers, 
                json={
                    "url": external_url, 
                    "displayName": title, 
                    "parentFolderId": "media-root", 
                    "private": False
                }
            )
            r.raise_for_status()
            data = r.json()
            return data.get("file")
        except Exception as e:
            logger.error(f"Image Upload Failed: {e}")
            return None

    def get_wix_protocol_string(self, file_data: Dict, title_for_url: str) -> str:
        media = file_data.get("media") or {}
        w = media.get("width") or file_data.get("width") or 1000
        h = media.get("height") or file_data.get("height") or 1000

        public_url = file_data.get("url", "")
        system_filename = None
        
        if "media/" in public_url:
            try:
                system_filename = public_url.split("media/")[1].split("/")[0]
            except: pass
        
        if not system_filename:
            system_filename = file_data.get("id") if "." in file_data.get("id", "") else file_data.get("fileName")

        if not system_filename:
            return ""

        safe_title = quote(title_for_url.replace(" ", "_"))
        if not re.search(r'\.[a-zA-Z]{3,4}$', safe_title):
            ext = system_filename.split('.')[-1]
            safe_title += f".{ext}"

        return f"wix:image://v1/{system_filename}/{safe_title}#originWidth={w}&originHeight={h}"

    def get_gallery_object(self, file_data: Dict, title: str) -> Dict:
        src = self.get_wix_protocol_string(file_data, title)
        if not src: return {}
        
        return {
            "type": "image",
            "src": src,
            "title": title,
            "alt": title,
            "slug": re.sub(r'[^a-zA-Z0-9]', '-', title).lower(), 
            "settings": {}
        }

# ==========================================
# CLASS: WIX DATA SYNC
# ==========================================
class WixDataSync:
    def __init__(self, api_key: str, site_id: str):
        self.headers = {"Authorization": api_key, "wix-site-id": site_id, "Content-Type": "application/json"}
        self.collection = Config.WIX_COLLECTION_ID

    def get_existing_item(self, title_short: str) -> Optional[str]:
        query_key = FIELD_MAPPING["title_primary"]
        try:
            r = requests.post(
                f"{Config.WIX_API_BASE}/wix-data/v2/items/query",
                headers=self.headers,
                json={"dataCollectionId": self.collection, "query": {"filter": {query_key: title_short}, "limit": 1}}
            )
            data = r.json()
            if data.get("dataItems"): return data["dataItems"][0]["id"]
        except: pass
        return None

    def upsert_item(self, item_data: Dict, item_id: Optional[str] = None):
        payload = {"dataCollectionId": self.collection, "dataItem": {"data": item_data}}
        try:
            if item_id:
                logger.info(f"Updating Item {item_id}...")
                r = requests.put(f"{Config.WIX_API_BASE}/wix-data/v2/items/{item_id}", headers=self.headers, json=payload)
            else:
                logger.info("Inserting New Item...")
                r = requests.post(f"{Config.WIX_API_BASE}/wix-data/v2/items", headers=self.headers, json=payload)
            
            if r.status_code >= 400:
                logger.error(f"❌ Wix API Error {r.status_code}: {r.text}")
            else:
                logger.info("✅ Data pushed successfully.")
        except Exception as e:
            logger.error(f"Sync Connection Error: {e}")

# ==========================================
# HELPERS
# ==========================================
def generate_slugs(dev_name: str, city: str):
    raw = f"{dev_name} - {city}"
    slug = raw.lower().replace(" - ", "---").replace(" ", "-")
    slug = re.sub(r'[^a-z0-9\-]', '', slug)
    return f"/real-estate-listings/{slug}", f"{Config.SITE_BASE_URL}/real-estate-listings/{slug}"

def format_specs_for_prompt(unit_prices: List[Dict], price_string: str) -> str:
    """
    Extracts typology list from unit_prices, but uses the pre-calculated 
    price_string to avoid currency confusion.
    """
    unit_types = set()
    
    for unit in unit_prices:
        beds = unit.get('bedrooms')
        if beds is not None:
            unit_types.add(f"{beds} Bedroom")
            
    types_str = ", ".join(sorted(list(unit_types))) if unit_types else "Various Layouts"
        
    return f"Available Typologies: {types_str}. Price Range: {price_string}"

# ==========================================
# MAIN
# ==========================================
def main():
    # Keep source-specific dependencies in the Qdrant CLI path. MCP imports the
    # writer to reuse its content generation with a different source adapter.
    from qdrant_client import QdrantClient
    from qdrant_client.http import models

    parser = argparse.ArgumentParser()
    parser.add_argument("--development", required=True)
    args = parser.parse_args()

    qdrant = QdrantClient(url=Config.QDRANT_URL, api_key=Config.QDRANT_API_KEY)
    gemini = GeminiRewriter(api_key=os.getenv("OPENROUTER_API_KEY"))
    wix_media = WixMediaHandler(Config.WIX_API_KEY, Config.WIX_SITE_ID)
    wix_data = WixDataSync(Config.WIX_API_KEY, Config.WIX_SITE_ID)

    # 1. Fetch
    logger.info(f"Fetching '{args.development}'...")
    results, _ = qdrant.scroll(
        collection_name=Config.QDRANT_COLLECTION,
        scroll_filter=models.Filter(must=[models.FieldCondition(key="development_name", match=models.MatchValue(value=args.development))]),
        limit=1
    )
    if not results: return logger.error("Not found in Qdrant")
    payload = results[0].payload

    dev_name = payload.get("development_name", "")
    city = payload.get("city", "")

    # 2. Process Images
    logger.info("Processing images (Uploading to Wix)...")
    gallery_objects = [] 
    main_image_src = None 
    
    for i, img in enumerate(payload.get("images", [])):
        if not img.get("url"): continue
        
        img_title = f"{dev_name} - {img.get('alt_text', 'View')}"
        wix_file = wix_media.import_image(img["url"], img_title)
        
        if wix_file:
            safe_url_title = f"{dev_name}-{i}"
            gal_obj = wix_media.get_gallery_object(wix_file, safe_url_title)
            if gal_obj:
                gal_obj["title"] = ""           
                gal_obj["description"] = img_title 
                gal_obj["alt"] = img_title      
                gallery_objects.append(gal_obj)
            
            if i == 0 or main_image_src is None:
                main_image_src = wix_media.get_wix_protocol_string(wix_file, safe_url_title)

    gallery_top = gallery_objects[:-3] if len(gallery_objects) > 3 else gallery_objects
    gallery_bottom = gallery_objects[-3:] if len(gallery_objects) > 3 else []
    
    # 3. Data Extraction & Logic
    logger.info("Extracting data & Calculating Logic...")
    
    # -- Logic A: Listing Type (Resale vs Presale) --
    qdrant_listing_type = payload.get("listing_type")
    
    if qdrant_listing_type:
        type_value = str(qdrant_listing_type).strip()
    else:
        type_value = "Presale"
        
    # -- Logic B: Surface Area --
    # If keys exist and are not None/Empty, format them.
    # If keys missing, set to empty string so Prompt ignores it.
    min_m2 = payload.get("size_m2_min")
    max_m2 = payload.get("size_m2_max")
    surface_range = ""
    
    if min_m2:
        if max_m2 and float(max_m2) > float(min_m2):
            surface_range = f"{min_m2} m² - {max_m2} m²"
        else:
            surface_range = f"{min_m2} m²"

    # -- Logic C: Housing Type (Preserved) --
    raw_types = payload.get("available_property_types", [])
    housing_types_list = []

    if isinstance(raw_types, list):
        housing_types_list = [str(x).strip().title() for x in raw_types]
    elif isinstance(raw_types, str):
        clean_raw = raw_types.strip()
        if clean_raw.startswith("[") and clean_raw.endswith("]"):
            try:
                housing_types_list = ast.literal_eval(clean_raw)
            except:
                housing_types_list = [clean_raw.strip("[]").replace("'", "").replace('"', "")]
        elif "," in clean_raw:
            housing_types_list = [x.strip().title() for x in clean_raw.split(",")]
        else:
            housing_types_list = [clean_raw.title()]
    
    housing_types_list = [x for x in housing_types_list if x]

    # -- Logic D: Bedrooms (List parsing preserved) --
    beds_raw = payload.get("bedrooms")
    bed_display = "1" 
    
    if isinstance(beds_raw, list) and len(beds_raw) > 0:
        valid_beds = []
        for b in beds_raw:
            try:
                valid_beds.append(float(b))
            except: continue
        
        if valid_beds:
            min_b = int(min(valid_beds))
            max_b = int(max(valid_beds))
            bed_display = f"{min_b}-{max_b}" if min_b != max_b else str(min_b)
    else:
        b_min = payload.get("bedrooms_min")
        b_max = payload.get("bedrooms_max")
        if b_min and b_max:
            bed_display = f"{b_min}-{b_max}"
        elif b_min:
            bed_display = str(b_min)
        elif b_max:
            bed_display = str(b_max)

    # 4. Generate Content
    logger.info("Generating content (Professional Real Estate Analyst Persona)...")
    
    raw_summary = payload.get("summary", "")
    raw_details = payload.get("details", "")
    raw_amenities = payload.get("amenities_list", [])
    
    # --- ROI LOGIC: Safe Defaults ---
    raw_roi = payload.get("investment_highlights")
    if not raw_roi:
        if type_value == "Resale":
            raw_roi = "Immediate turnkey potential in an established high-demand zone."
        else:
            raw_roi = "Strong capital appreciation potential driven by prime location and modern infrastructure."
    
    # --- PRICE STRING LOGIC ---
    price_string = payload.get("price_usd_range_display") or "Contact for Price"
    specs_summary = format_specs_for_prompt(payload.get("unit_prices", []), price_string)
    
    # Pass type_value to the generators to set context (Resale vs Presale)
    intro_html = gemini.generate_intro_html(dev_name, city, raw_summary, type_value)
    meta_text = gemini.generate_seo_meta(dev_name, city, raw_summary)
    desc1_html = gemini.generate_long_description(dev_name, city, raw_details, type_value)
    desc2_html = gemini.generate_specs_and_roi(dev_name, raw_amenities, specs_summary, surface_range, raw_roi, type_value)
    
    # --- BACKLINK INSERTION LOGIC (SEO) ---
    property_url = payload.get("property_url")
    if property_url:
        backlink_html = (
            f'<p style="margin-top: 24px; font-size: 14px; border-top: 1px solid #eee; padding-top: 16px;">'
            f'<strong>Source Analysis:</strong> For detailed inventory lists and updated pricing, visit the '
            f'<a href="{property_url}" target="_blank" rel="noopener" style="text-decoration: underline; color: #000;">'
            f'complete valuation report for {dev_name}</a>.</p>'
        )
        desc2_html += backlink_html

    rel_url, abs_url = generate_slugs(dev_name, city)

    # 5. Map to Wix
    wix_item = {
        FIELD_MAPPING["title_primary"]: dev_name,
        FIELD_MAPPING["title_long"]: f"{dev_name} - {city}",
        FIELD_MAPPING["title_seo"]: payload.get("seo_title", dev_name),
        FIELD_MAPPING["title_html"]: f'<p class="font_8"><strong>{dev_name} - {city}</strong></p>',
        FIELD_MAPPING["url_slug"]: rel_url,
        FIELD_MAPPING["url_absolute"]: abs_url,
        
        FIELD_MAPPING["short_intro_html"]: intro_html,      
        FIELD_MAPPING["meta_text_1"]: meta_text,            
        FIELD_MAPPING["meta_text_2"]: meta_text,            
        FIELD_MAPPING["description_html"]: desc1_html,      
        FIELD_MAPPING["amenities_html"]: desc2_html,        
        
        # Mapped directly to pre-calculated field
        FIELD_MAPPING["price_text"]: price_string,
        FIELD_MAPPING["price_range"]: price_string,
        
        FIELD_MAPPING["location"]: city,
        FIELD_MAPPING["zone"]: payload.get("region", ""),
        
        # Mapped according to instructions:
        # 1. Type = Listing Type (Presale/Resale)
        # 2. Housing Type = List of tags
        FIELD_MAPPING["type"]: type_value,
        FIELD_MAPPING["housing_type"]: housing_types_list,  
        
        # Updated Bed Logic
        FIELD_MAPPING["bed"]: bed_display,
        FIELD_MAPPING["bath"]: str(payload.get("bathrooms", "2")),
        
        FIELD_MAPPING["main_image"]: main_image_src, 
        FIELD_MAPPING["media_gallery"]: gallery_top,
        FIELD_MAPPING["media_gallery_bottom"]: gallery_bottom, 
        
        FIELD_MAPPING["address"]: {
            "formatted": payload.get("gmaps_formatted_address", f"{city}, Mexico"),
            "location": {"latitude": payload.get("gmaps_lat"), "longitude": payload.get("gmaps_lng")}
        }
    }

    # 6. Push
    logger.info(f"Pushing data to Wix (Type: {type_value})...")
    existing_id = wix_data.get_existing_item(dev_name)
    wix_data.upsert_item(wix_item, existing_id)

if __name__ == "__main__":
    main()
