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
# PROPERTY OVERVIEW RULES

# Bumped whenever the general description rules change. `wix_content._source_hash`
# includes it, so cached copy written under the old rules is never reused: the
# 2026-12-13 batch refused 7 of 17 publications, almost all on `description_html`.
#
# Why a guard and not only a prompt: the measured failures (blume, amira-district,
# aldea-kalan, adhonai, akasha) are the writer transcribing its input - unit codes,
# per-unit amounts, reservation arithmetic, document names. A prompt asks for the
# property; the guard enforces the mechanical part of the same rules on whatever
# the model actually returned, so the site never receives the price list as prose.
WRITER_VERSION = "legacy-wix-writer-v51"

# A paragraph from `_generate`, tolerant of the inline spacing styles it adds.
_PARAGRAPH_RE = re.compile(r"(?is)(<p\b[^>]*>)(.*?)(</p>)")
# Sentence boundary. A period followed by a lowercase word ("sq. m") stays inside
# its sentence; the lookahead also keeps a tag or a figure as the next sentence.
_SENTENCE_SPLIT_RE = re.compile(r'(?<=[.!?])\s+(?=[A-ZÁÉÍÓÚÜÑ0-9<"“$¿¡])')
# A sheet row pasted into prose ("| PH1 | PH2 |").
_TABLE_BLOCK_RE = re.compile(r"(?is)<(table|ul|ol)\b.*?</\1>")

# The document's own voice: the price list, "the document", "Table 2", "as shown
# in the brochure". A property overview never describes its paperwork.
_DOCUMENT_VOICE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:price|pricing|inventory|unit)\s+(?:list|sheet|schedule)\b"
    r"|\b(?:the|this|that|our|supplied|attached|source)\s+"
    r"(?:document|file|pdf|spreadsheet|brochure|sheet|table)\b"
    r"|\b(?:the|this)\s+listing\b"
    r"|\btable\s+\d+\b"
    r"|\bas\s+(?:shown|listed|stated|indicated)\s+(?:in|on)\b"
    r"|\baccording\s+to\b"
    r"|\bper\s+the\s+(?:source|document|brochure|list)\b"
    r"|\b(?:lista\s+de\s+precios|hoja\s+de\s+c[aá]lculo|folleto)\b"
    # Spanish vocabulary for the same rule. `wix_translation` reuses this guard on
    # the /es overview, and "el documento" / "según el folleto" is the same defect
    # as "the document" / "according to the brochure". None of these alternatives
    # can match English prose, so the English path is unchanged.
    r"|\b(?:el|este|ese|dicho|mismo|nuestro)\s+"
    r"(?:documento|archivo|pdf|folleto|listado)\b"
    r"|\bseg[uú]n\s+(?:el|la|los|las)\b"
    r"|\bcomo\s+se\s+(?:muestra|indica|se[nñ]ala|detalla)\s+en\b"
    r")"
)

# An inventory code: PH1, 19A, 101A, A-001, DLX-101, DLX101. Deliberately narrow:
# "24H" (hours) and "M2" (an area unit) are not codes.
_UNIT_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"[A-Z]{2,4}\d{1,4}"
    r"|[A-Z]{1,3}-\d{2,4}"
    r"|\d{1,3}[A-F](?![A-Za-z])"
    r")(?![A-Za-z0-9])"
)

# A specific unit named in words: "Unit D 301", "Apartment 1012". The unit prefix is
# case-sensitive on purpose: this pattern is otherwise `/i`, so `[A-Z]{1,3}` used to
# match an ordinary word and read "departamento de 68 m²" as a unit reference — which
# dropped the sentence from the /es overview, where that phrasing is the normal one.
_UNIT_REFERENCE_RE = re.compile(
    r"(?i:\b(?:unit|unidad|departamento|depto|apartamento|apartment|suite|m[oó]dulo))"
    r"[\s-]+(?:[A-Z]{1,3}[\s-]+)?\d{2,4}\b"
)

# Any price. The listing price is its own CMS field; per-unit amounts are inventory.
_CURRENCY_RE = re.compile(
    r"(?i)(?:US\$|MX\$|\$)\s*\d"
    r"|\b\d[\d,]*(?:\.\d+)?\s*(?:USD|MXN|EUR|pesos?|d[oó]lares)\b"
)

# Discount tables and payment arithmetic are never description material. The
# Spanish terms are the same rule for the /es overview (`wix_translation` reuses
# this guard); "apartado" is the local word for a reservation deposit.
_PERCENT_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*%")
_FINANCING_RE = re.compile(
    r"(?i)\b(?:down\s+payment|reservation\s+deposit|monthly\s+instal?ments?|"
    r"instal?ments?|payment\s+plan|payment\s+schedule|financing|discounts?|"
    r"enganche|esquema\s+de\s+pago|escrituraci[oó]n|closing\s+costs?|IVA|"
    r"apartado|mensualidades?|pago\s+inicial|plan\s+de\s+pagos|descuentos?)\b"
)

# A figure and the area unit that may follow it. The unit decides whether a small
# number is a measurement (always checked) or a count (checked by the copy gate).
_FIGURE_RE = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)*)(?![A-Za-z\d])")
_AREA_UNIT_RE = re.compile(
    r"(?i)[\s.]*(?:m2|m²|m\s*2|mt2|sq\.?\s*m(?:ts?|etres?|eters?)?\b|"
    r"sq\.?\s*ft\b|ft2|ft²|square\s+(?:met(?:er|re)s?|feet)\b|"
    r"metros?\s+cuadrados?\b|hect[áa]reas?\b|hectares?\b)"
)

# A sentence that only makes sense with the sentence before it. When a debris
# sentence is removed ("Unit D 301 measures ..."), the next one ("Its interior
# includes ...") would otherwise be left pointing at nothing. The Spanish forms
# are the same rule for the /es overview, which reuses this guard.
_REFERS_BACK_RE = re.compile(
    r"(?i)^(?:its|it|they|their)\b"
    r"|^(?:this|the)\s+(?:unit|home|residence|apartment|layout|penthouse)\b"
    r"|^(?:su|sus)\b"
    r"|^(?:este|esta|dicho|dicha)\s+"
    r"(?:unidad|departamento|residencia|propiedad|torre|edificio)\b"
)

# After the guard, a description shorter than this was mostly debris; it is
# written once more before it is accepted (the copy gate refuses a fragment).
MIN_OVERVIEW_BODY_WORDS = 40
_OVERVIEW_RETRY_NOTE = """
        RETAKE: the previous answer described the source documents and their tables
        instead of the property. Write the overview again from the property facts only:
        location, configuration, verified amenities, delivery. Never mention prices,
        unit codes, payment terms, inventory or documents.
"""


def _figure_values(text: str) -> set:
    """Every figure a passage states, normalised for comparison."""
    values = set()
    for match in _FIGURE_RE.finditer(str(text or "")):
        try:
            values.add(float(match.group(1).replace(",", "")))
        except ValueError:
            continue
    return values


def _figure_is_stated(sentence: str, match: "re.Match", figures: set) -> bool:
    """Whether the source states this figure for this subject.

    A number carrying an area unit is always a claim and must be in the source.
    A bare number is only checked from three digits, so a count ("3 bedrooms")
    stays with the copy gate's structured-fact check instead of being guessed at.
    A conversion (m² written as sq ft) is not stated by the source: it is dropped,
    because deriving it is the arithmetic the rules forbid.
    """
    raw = match.group(1)
    try:
        value = float(raw.replace(",", ""))
    except ValueError:
        return True
    is_area = bool(_AREA_UNIT_RE.match(sentence, match.end()))
    if not is_area and len(re.sub(r"\D", "", raw)) < 3:
        return True
    return any(abs(value - known) <= 0.011 for known in figures)


def _is_inventory_sentence(sentence: str, figures: set) -> bool:
    """Whether a sentence is the source's inventory rather than the property."""
    plain = re.sub(r"(?is)<[^>]+>", " ", sentence)
    if not plain.strip():
        return False
    if "|" in plain:
        return True
    if any(pattern.search(plain) for pattern in (
        _DOCUMENT_VOICE_RE, _UNIT_CODE_RE, _UNIT_REFERENCE_RE, _CURRENCY_RE,
        _PERCENT_RE, _FINANCING_RE,
    )):
        return True
    return any(
        not _figure_is_stated(plain, match, figures)
        for match in _FIGURE_RE.finditer(plain)
    )


def _varied_views_in_source(source: str) -> bool:
    """Whether the source lists views that differ by unit/layout."""
    return bool(re.search(
        r"(?i)(?:vista\s+parcial|partial\s+(?:ocean\s+|sea\s+)?views?|"
        r"vistas?\s+laterales?|city\s+skyline|skyline\s+view)", str(source or "")))


_OVERCLAIM_VIEW_RE = re.compile(
    r"(?i)\b(?:unobstructed|uninterrupted|panor[aá]mic[ao]s?|"
    r"totalmente\s+despejadas?|completamente\s+despejadas?|sin\s+obstrucciones)\b")
_VIEW_TERMS_RE = re.compile(
    r"(?i)\b(?:views?|vistas?|sea|mar|ocean|caribbean|caribe|skyline)\b")


def scrub_property_overview(value: str, source: str = "", *,
                            view_source: str | None = None) -> str:
    """Drop the source document's inventory from generated description HTML.

    Operates on paragraphs only, so headings and the HTML shape the site renders
    are untouched. Sentences the rules exclude are removed; a paragraph left empty
    is removed too. `source` is the evidence the writer was given (plus the
    approved figures), which is what a stated figure is checked against.
    """
    if not value:
        return value
    figures = _figure_values(source)
    varied_views = _varied_views_in_source(
        source if view_source is None else view_source)

    def clean(match: "re.Match") -> str:
        kept = []
        removed = False
        for sentence in _SENTENCE_SPLIT_RE.split(match.group(2).strip()):
            sentence = sentence.strip()
            if not sentence:
                continue
            if _is_inventory_sentence(sentence, figures):
                removed = True
                continue
            if (varied_views and _OVERCLAIM_VIEW_RE.search(sentence)
                    and _VIEW_TERMS_RE.search(sentence)):
                removed = True
                continue
            if removed and _REFERS_BACK_RE.match(re.sub(r"(?is)<[^>]+>", "", sentence).strip()):
                continue
            kept.append(sentence)
        body = " ".join(kept)
        if not re.search(r"[A-Za-zÀ-ÿ]", body):
            return ""
        return match.group(1) + body + match.group(3)

    return _PARAGRAPH_RE.sub(clean, _TABLE_BLOCK_RE.sub("", value))


def _overview_body_words(value: str) -> int:
    return sum(
        len(re.findall(r"[A-Za-zÀ-ÿ0-9]+", re.sub(r"(?is)<[^>]+>", " ", match.group(2))))
        for match in _PARAGRAPH_RE.finditer(value or "")
    )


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

    def generate_long_description(self, dev_name: str, city: str, details: str,
                                  listing_type: str, supported_facts: str = "") -> str:
        """The property overview: what this property is, not the source's inventory.

        The failure this prompt is written against was measured on 2026-12-13: the
        writer copied the price list (unit codes, per-unit amounts, reservation
        arithmetic, document names) into the description, and the copy gate refused
        7 of 17 publications. The rules below are the same for every listing; the
        guard after generation enforces the mechanical half of them.
        """
        context = self._get_type_context(listing_type)
        prompt = f"""
        {self.style_guide}
        {context}

        TASK: Write the property overview (maximum 180 words) for "{dev_name}" in {city}.
        Write it for a buyer deciding whether this property is worth visiting: what the
        property is, where it is, how it is configured, and the amenities and delivery
        status the source states for it.

        REQUIREMENTS:
        - Header: Include a DESCRIPTIVE HTML <h2> heading.
        - Body: Use <p> tags. No <ul>, no <table>, no bullet rows.
        - The source is a data set, not a draft. It may carry price lists, unit
          schedules, payment tables and brochure furniture; describe the property and
          never transcribe the inventory.
        - Never name or enumerate individual units or unit codes (for example PH1,
          19A, A-001, DLX-102), and never state one unit's price, area or payment terms
          as the property's.
        - Never state a price, a discount, a deposit or reservation amount, an
          instalment, a percentage or a payment schedule. The listing price is its own
          field and payment terms belong to no part of this description.
        - A figure may appear only when the source states it for this subject. Prefer a
          range the source states over a list of per-unit amounts. Never convert or
          recompute a currency or an area; keep the source's own figures and units.
        - State delivery only as the Delivery fact states it; never infer a date.
        - State a view, frontage or beach access only as the source states it, and as a
          feature of the development, never of every unit: a lagoonfront development
          is not a lagoonfront apartment.
        - No source-document phrasing: never write "the price list", "the document",
          "Table 2", "as shown in the brochure" or "according to the file", and never
          name a source document.
        - Mention verified amenities in passing; do not reproduce the amenity list.
        - Do not calculate price per square metre, compare against other inventory, or
          describe the neighborhood as high-demand/high-growth unless the source says
          exactly that. No invented design, infrastructure, or renovation details.
        - START DIRECTLY WITH HTML.
        APPROVED FIGURES (usable exactly as written): {supported_facts or "none supplied"}
        SOURCE DATA: {details}
        """
        evidence = f"{details}\n{supported_facts}" if supported_facts else details
        description = self._generate(prompt)
        if not description:
            return description
        cleaned = scrub_property_overview(description, evidence)
        if _overview_body_words(cleaned) >= MIN_OVERVIEW_BODY_WORDS:
            return cleaned
        # Mostly inventory: write the overview once more before accepting a thin one.
        retake = scrub_property_overview(self._generate(prompt + _OVERVIEW_RETRY_NOTE), evidence)
        return retake if _overview_body_words(retake) > _overview_body_words(cleaned) else cleaned

    def generate_specs_and_roi(self, dev_name: str, amenities: List[str], specs_summary: str, size_range: str, roi_info: str, listing_type: str, source_facts: str = "", lot_area_range: str = "") -> str:
        context = self._get_type_context(listing_type)
        
        prompt = f"""
        {self.style_guide}
        {context}
        
        TASK: Write a 3-part detailed section for "{dev_name}".
        
        **CURRENCY RULE:** The pricing provided is ALREADY in USD. Use it exactly as written. Do not convert.
        
        SECTION 1: Amenities
        - H2 Title: "Amenities at {dev_name}"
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
        - Do not add unsupported qualifiers such as "turnkey" unless the source facts use that exact word.
        
        SECTION 2: Property Specifications
        - H2 Title: "Property Specifications"
        - Format: HTML <ul> list with <li> items.
        - Bullet 1: Area: "{size_range}". (Condition: If this value is empty, do NOT create this bullet point).
        - Land Area: "{lot_area_range}". Include as a separate bullet only when explicitly supplied; never merge it with the surface area.
        - Bullet 2: Pricing: {specs_summary}
        - Do NOT print a raw listing class (such as ForSale) or a call-to-action row.
        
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
