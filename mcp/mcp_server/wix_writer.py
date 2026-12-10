# -*- coding: utf-8 -*-
"""The Wix listing writer, owned by MCP.

This is the prose half of the susimacdonald listing sync: it takes facts that the
catalog already holds and returns HTML for one listing. It was previously loaded
by file path out of the legacy tree (`REAI_ROOT/webflow/wix_update.py`), which
made a live consumer depend on a tree that is being deleted.

Moving it here is deliberately a copy, not a refactor: the prompts and the
editorial rules are the working ones, and changing them would change every future
listing. What changed is only the boundary - `wix_content` imports this module
instead of loading a file from REAI_ROOT.

`FIELD_MAPPING` is the canonical destination mapping (logical field -> Wix CMS
column) and must stay identical to what the collection already contains, or a
sync renames fields instead of updating them.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Dict, List

logger = logging.getLogger("WixSync")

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


class IncompleteCompletion(RuntimeError):
    """The provider returned partial content; it must not become listing copy."""


class GeminiRewriter:
    # A listing section is a few hundred words of HTML at most. The budget must be
    # explicit: an omitted `max_tokens` is read by providers as the model maximum
    # (measured ~131k tokens), which a metered account rejects with 402 before it
    # writes anything. The shared `llm_chain.chat` path already sends a budget.
    #
    # The host model is a reasoning model: it spends part of the budget thinking
    # before it writes, so 8,000 was enough to stop mid-sentence and produce
    # `finish_reason='length'` (measured 2026-12-08 on studio34, dk-42, paravian,
    # nativo-sunset). Give it room, and one more room if it still runs out.
    MAX_OUTPUT_TOKENS = 16000
    RETRY_OUTPUT_TOKENS = 32000
    REQUEST_TIMEOUT = 120

    def __init__(self, api_key: str, *, model_name: str | None = None,
                 base_url: str = "https://openrouter.ai/api/v1",
                 extra_body: Dict | None = None):
        # `api_key`/`base_url` stay in the signature because every caller passes
        # them, but the key and endpoint now come from the shared `llm_chain`
        # providers, so no second client is built here.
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
            clean_text = (self._complete(prompt) or "").strip()
            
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

    def _complete(self, prompt: str) -> str:
        """One completion from the host's shared chain, with an explicit budget.

        This used to keep its own OpenAI client loop over `llm_provider`, sending
        no `max_tokens`. Providers read that as their model maximum (~131k
        tokens) and two accounts answered 402 before generating anything, while
        `llm_chain.chat` kept working because it sends an explicit budget. This
        is that same canonical path; a failed call raises so `_generate` can
        return empty copy instead of inventing any.

        A capped call can still stop mid-sentence with nonempty content and
        `finish_reason='length'`. That is truncated copy, not a listing, so it is
        rejected here rather than passed on as if complete. `content_filter` is
        rejected for the same reason: the answer is known to be partial.
        """
        from . import llm_chain

        budgets = [self.MAX_OUTPUT_TOKENS]
        if self.RETRY_OUTPUT_TOKENS > self.MAX_OUTPUT_TOKENS:
            budgets.append(self.RETRY_OUTPUT_TOKENS)
        finish_reason = None
        for budget in budgets:
            payload = dict(self.extra_body or {})
            # Assign last: a caller's extra_body must not raise the enforced budget.
            payload["max_tokens"] = budget
            response, _provider = llm_chain.chat(
                messages=[{"role": "user", "content": prompt}],
                payload=payload,
                timeout=self.REQUEST_TIMEOUT,
            )
            choices = response.get("choices") or [{}]
            finish_reason = (choices[0] or {}).get("finish_reason")
            if finish_reason == "content_filter":
                break
            if finish_reason != "length":
                return llm_chain.content_of(response)
            logger.warning(
                "Wix writer stopped at finish_reason=length with a %s-token "
                "budget; retrying with more room", budget,
            )
        raise IncompleteCompletion(
            f"completion stopped early (finish_reason={finish_reason!r}); "
            "refusing partial listing copy"
        )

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
