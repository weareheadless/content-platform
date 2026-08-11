# -*- coding: utf-8 -*-
"""
MCP Catalog — lightweight info extraction.

Deliberately SIMPLE. We are NOT re-engineering price_updater (per-unit price
extraction is a maintenance nightmare — that's why the website pipeline
struggles with it). Instead we extract only:

  - price range (min/max, currency)
  - unit types (e.g. "1-3 Bedrooms", "Studio, 1 & 2 Bed")
  - a short description of the document/development

Small output = never truncates, always succeeds, cheap to re-run, stays
fresh. The PDF links are the source of truth for exact per-unit prices.

Results are stored in the `extracted` table (dev_slug, drive_file_id,
doc_type, data JSON, model).
"""
import base64
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from . import config, db, extractor, normalize

log = logging.getLogger(__name__)

# Doc types worth extraction (the key docs). Availability maps are included
# because they often contain per-unit prices (unit + price), even though they
# are classified as availability_map rather than price_list.
EXTRACT_TYPES = {"brochure", "price_list", "availability_map"}

# ── Prompt ─────────────────────────────────────────────────────────────────

# The fixed amenity checklist the LLM maps features to (single source of truth
# in normalize.CANONICAL_AMENITIES). Kept in sync so the prompt and the
# canonicalizer agree — variants like "plunge pool" collapse into "pool".
_AMENITY_CHECKLIST = ", ".join(normalize.CANONICAL_AMENITIES)

EXTRACT_PROMPT = """You are a real-estate data extraction engine. Extract a SHORT structured summary from this document for the development "{dev_name}".

Return ONLY JSON with this exact schema:
{{
  "price_range": "e.g. '2,000,000 - 2,500,000 MXN' or 'from 429,000 USD' or null",
  "currency": "MXN or USD or unknown",
  "unit_types": "e.g. '1 Bedroom' or 'Studio, 1 & 2 Bed' or '4-Bed Villas' or null",
  "amenities": ["pool", "gym", "rooftop", ...],
  "region": "e.g. 'Aldea Zama', 'Region 10', 'La Veleta', 'Puerto Cancun' or null",
  "description": "a FACT-DENSE 1-2 sentence summary of the development's concrete, verifiable attributes",
  "delivery": "e.g. 'Inmediata', 'Q3 2027', 'dic-2026', 'may-2026', '2027' or null",
  "confidence": <0.0 to 1.0 — how confident you are the extracted facts are complete and accurate>
}}

Rules:
- price_range: the overall range or starting price mentioned. If only one price, use "from X". If none, null.
- currency: CRITICAL — the currency of the UNIT PRICES in price_range. Use your full document context to determine it. A document may mention MXN for OTHER reasons (HOA/maintenance fees, payment plans, taxes, deposits) while the actual unit prices are in USD (or vice versa). The currency field must reflect the currency of the unit prices themselves, NOT any currency mentioned elsewhere. Consider the unit types and price scale to disambiguate (e.g. a studio/1-bedroom priced at ~$2M is almost certainly MXN, not USD; a villa priced at ~$400k is almost certainly USD). If you cannot determine the unit-price currency, use "unknown".
- unit_types: the unit configurations mentioned (bedrooms, types). If none, null.
- amenities: CRITICAL — this is a FIXED CHECKLIST of allowed categories. Scan the ENTIRE text for EVERY feature mentioned (community amenities AND unit/villa features like plunge pool, outdoor kitchen, private garden, terrace, rooftop bar, fire pit, sunbathing area). Map each to the closest category below and include it. Do NOT skip amenities even if they appear as a list or in a section labeled "Amenities". Do NOT invent categories outside this list. Only use [] if NO features are mentioned at all.
  Allowed categories: {checklist}
- region: the specific neighborhood/zone/area within the city where the development is located (e.g. "Aldea Zama", "Region 10", "La Veleta", "Puerto Cancun", "Centro"). If only the city is mentioned, null.
- description: FACT-DENSE, not marketing fluff. State the development's concrete, verifiable attributes: size (hectares, number of units), location specifics, notable design/construction details, sustainability features, and any distinctive facts. Use numbers and specifics from the text. AVOID empty adjectives like "luxury", "exclusive", "premium", "unique", "beautiful", "tropical paradise", "lifestyle" — if you can't state a concrete fact, say less. Do NOT invent facts not in the text.
- delivery: the delivery/completion date of the development if stated, as a SHORT raw string ("Inmediata", "Q3 2027", "dic-2026", "may-2026", "2027"). If not stated, return null. Do NOT invent it.
- confidence: 0.9+ if the text is clean and complete; 0.5-0.8 if partial/OCR-garbled; below 0.5 if mostly unreadable.
- Do NOT invent data. Keep it SHORT — this is a summary, not a full extraction.

Document text:
{text}"""


# ── Vision full-document extraction (image-only PDFs) ───────────────────────
#
# When a PDF has NO usable text layer (image-only scan, OCR failed), the text
# path would give up. Instead the vision model reads the rendered pages
# directly and returns the same structured summary. This is the "if OCR is
# not possible, the LLM must do it" fallback.

_VISION_FULL_EXTRACT_PROMPT = """You are a real-estate data extraction engine. Below are rendered pages of a document for the development "{dev_name}".

Read the pages and return ONLY JSON with this exact schema:
{{
  "price_range": "e.g. '2,000,000 - 2,500,000 MXN' or null",
  "currency": "MXN or USD or unknown",
  "unit_types": "e.g. '1 Bedroom' or 'Studio, 1 & 2 Bed' or null",
  "amenities": ["pool", "gym", "rooftop", ...],
  "region": "e.g. 'Aldea Zama', 'Region 10' or null",
  "description": "a FACT-DENSE 1-2 sentence summary of the development's concrete, verifiable attributes",
  "delivery": "e.g. 'Inmediata', 'Q3 2027', 'may-2026' or null",
  "confidence": <0.0 to 1.0>
}}

Rules:
- Extract ONLY facts visible in the pages. Do NOT invent data.
- price_range: the overall range or starting unit price, with its currency. null if none.
- currency: the currency of the UNIT PRICES. If you cannot tell, "unknown".
- amenities: scan EVERY page for every feature mentioned and map it to the closest category in this FIXED checklist: {checklist}. Use [] only if none are visible.
- description: FACT-DENSE, concrete attributes (size, number of units, location, design/construction details, sustainability). No marketing fluff, no invented facts.
- delivery: the delivery/completion date if stated, as a SHORT raw string ("may-2026", "Q3 2027", "Inmediata"). null if not stated.
- confidence: 0.9+ if pages are clean; 0.5-0.8 if partial; below 0.5 if mostly unreadable.
"""


def _vision_full_extraction(dev_name: str, doc: dict) -> dict | None:
    """Full-doc extraction via the vision model directly on rendered pages.

    Fallback for image-only PDFs whose text layer is empty/unreadable: the
    vision LLM reads the pages itself and returns the same structured JSON as
    the text path (price_range, unit_types, amenities, region, description,
    delivery, confidence). Returns None if no renderable PDF is available.
    """
    local_path = doc.get("local_path")
    if not local_path or not Path(local_path).exists():
        return None

    pages = extractor.render_pdf_pages(Path(local_path), max_pages=3, dpi=150)
    if not pages:
        return None

    prompt = _VISION_FULL_EXTRACT_PROMPT.format(
        dev_name=dev_name, checklist=_AMENITY_CHECKLIST)
    parts: list[dict] = [{"type": "text", "text": prompt}]
    for p in pages:
        try:
            b64 = base64.b64encode(Path(p).read_bytes()).decode()
        except Exception:
            continue
        parts.append({"type": "image_url",
                      "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    if len(parts) <= 1:
        return None

    # Reasoning model: give it room, escalate 2x on empty+length.
    for budget in (config.IMAGE_CAPTION_MAX_TOKENS,
                   config.IMAGE_CAPTION_MAX_TOKENS * 2):
        content, finish = extractor.chat_completion(
            messages=[{"role": "user", "content": parts}],
            model=config.IMAGE_CAPTION_MODEL,
            max_tokens=budget,
            response_format={"type": "json_object"},
            timeout=240,
            api_key=config.VISION_API_KEY,
            base_url=config.VISION_BASE_URL,
        )
        if not content:
            if finish == "length":
                log.warning(f"vision full-doc empty (finish=length), retrying with budget {budget * 2}")
                continue
            return None
        try:
            result = json.loads(content)
            break
        except json.JSONDecodeError:
            repaired = _repair_json(content)
            if repaired is not None:
                result = repaired
                break
            log.warning("vision full-doc returned malformed JSON — retrying")
            continue
    else:
        return None

    result.setdefault("price_range", None)
    result.setdefault("currency", "unknown")
    result.setdefault("unit_types", None)
    result.setdefault("amenities", [])
    result.setdefault("region", None)
    result.setdefault("description", "")
    result.setdefault("delivery", None)
    result.setdefault("confidence", None)
    result["amenities"] = normalize.normalize_amenities(result.get("amenities") or [])
    return result


# ── LLM call ───────────────────────────────────────────────────────────────

def _call_llm_json(prompt: str, max_tokens: int | None = None) -> dict | None:
    """Call the cheap text model with JSON mode via the configured provider.

    Handles truncation: deepseek-v4-flash sometimes hits max_tokens mid-JSON
    (finish_reason='length') with a partial but valid-prefix response. We
    retry with 2x/4x budgets, then attempt a JSON repair as a last resort.
    """
    if not config.TEXT_API_KEY:
        log.warning("TEXT_API_KEY not set — skipping LLM extraction")
        return None

    # Escalating output budget. Floor is config.LLM_MAX_TOKENS; on
    # finish_reason='length' we retry with 2x/4x so dense price lists or
    # garbled OCR text don't get rejected with a truncated JSON.
    base = max_tokens or config.LLM_MAX_TOKENS
    for attempt, budget in enumerate([base, base * 2, base * 4]):
        try:
            content, finish = extractor.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=config.TEXT_MODEL_ACTUAL,
                max_tokens=budget,
                response_format={"type": "json_object"},
                timeout=180,
                api_key=config.TEXT_API_KEY,
                base_url=config.TEXT_BASE_URL,
                extra_body={"thinking": {"type": "disabled"}} if config.TEXT_DISABLE_THINKING else None,
            )
            if not content:
                log.warning(f"LLM returned empty content (finish={finish})")
                continue

            try:
                return json.loads(content)
            except json.JSONDecodeError:
                # Truncated JSON. If the model hit its token limit, the JSON is
                # incomplete — retry with a higher budget rather than accepting
                # a repaired-but-truncated result (which yields garbage like a
                # description of just "AL").
                if finish == "length":
                    log.warning(f"JSON truncated (finish=length), retrying with budget {budget * 2}")
                    continue
                # Otherwise try to repair (e.g. a stray unclosed brace).
                repaired = _repair_json(content)
                if repaired is not None:
                    return repaired
                log.warning(f"JSON parse failed (finish={finish}), retrying with budget {budget * 2}")
                continue
        except Exception as e:
            log.warning(f"LLM extraction failed: {e}")
            return None

    return None


def _repair_json(content: str) -> dict | None:
    """Best-effort repair of truncated JSON: close open strings/objects/arrays.

    deepseek sometimes cuts mid-value (e.g. '"confidence": 0.'). We try to
    complete the trailing value with a sensible default.
    """
    if not content:
        return None
    text = content.rstrip()
    # If the last value is an incomplete number, replace with null.
    text = re.sub(r':\s*-?\d*\.?\d*$', ': null', text)
    # Close unclosed strings.
    if text.count('"') % 2 == 1:
        text += '"'
    # Close open arrays/objects.
    opens = text.count('{') - text.count('}')
    if opens > 0:
        text += '}' * opens
    try:
        return json.loads(text)
    except Exception:
        return None


# ── Extraction ─────────────────────────────────────────────────────────────

# Amenity keywords to scan for (EN/ES) for deterministic fallback extraction.
_AMENITY_KEYWORDS = (
    "amenit", "alberca", "piscina", "gimnasio", "gym", "pool", "jacuzzi",
    "spa", "rooftop", "azotea", "beach club", "club de playa", "temazcal",
    "sauna", "cenote", "padel", "parking", "estacionamiento", "seguridad",
    "security", "elevador", "elevator", "yoga", "restaurante", "restaurant",
    "cowork", "co-working", "terraza", "terrace", "jardin", "garden",
)


# Chars of the document prefix to always include (price/description usually
# appear early in the doc).
_TEXT_PREFIX_CHARS = 1500
# Chars of context to include around each amenity keyword hit.
_AMENITY_WINDOW = 400


def _amenity_aware_text(text: str) -> str:
    """Return a bounded slice of `text` that includes the prefix plus windows
    around amenity keywords, so amenities aren't lost to truncation.

    Long/garbled OCR text burns the model's token budget on reasoning over
    noise (finish_reason='length', empty output), which made extractions get
    rejected. We keep the doc prefix (price/description usually appear early)
    PLUS windows around amenity keywords, which often appear later in the doc
    (after floor plans / layouts). This captures amenities without feeding the
    whole (possibly garbled) document to the model.
    """
    max_chars = config.LLM_MAX_INPUT_CHARS
    if len(text) <= max_chars:
        return text

    # Always include the prefix (price/description usually appear early).
    parts = [text[:_TEXT_PREFIX_CHARS]]
    low = text.lower()
    seen: set[int] = set()

    for kw in _AMENITY_KEYWORDS:
        start = 0
        while True:
            idx = low.find(kw, start)
            if idx == -1:
                break
            # Only add a window if it's beyond the prefix we already include.
            if idx >= _TEXT_PREFIX_CHARS:
                lo = max(0, idx - _AMENITY_WINDOW // 2)
                hi = min(len(text), idx + _AMENITY_WINDOW)
                # Avoid duplicate overlapping windows.
                if not any(lo < s < hi for s in seen):
                    parts.append(text[lo:hi])
                    seen.add(lo)
            start = idx + len(kw)

    joined = "\n\n".join(parts)
    return joined[:max_chars]


def _keyword_amenities(text: str) -> list[str]:
    """Deterministic amenity extraction via keyword scan (EN/ES).

    Scans the full text for amenity keywords and maps them to canonical
    categories. Used as a fallback when the LLM returns [] for amenities
    despite them being present (deepseek-v4-flash is sometimes inconsistent).
    """
    low = text.lower()
    found: list[str] = []
    for canonical, synonyms in normalize.AMENITY_SYNONYMS.items():
        for syn in synonyms:
            if syn in low:
                found.append(canonical)
                break
    return normalize.normalize_amenities(found)


def extract_document_info(dev_name: str, doc: dict) -> dict | None:
    """Extract a short structured summary from one document's text."""
    doc_type = doc.get("doc_type")
    if doc_type not in EXTRACT_TYPES:
        return None

    text_path = doc.get("text_path")
    text = ""
    if text_path:
        tp = Path(text_path)
        if tp.exists():
            text = tp.read_text(encoding="utf-8", errors="ignore").strip()

    if len(text) < 50:
        # Image-only PDF / OCR produced nothing. Don't give up — the vision
        # model reads the rendered pages directly and returns the same
        # structured summary (description, amenities, delivery, price_range...).
        return _vision_full_extraction(dev_name, doc)

    # Cap input text: deepseek-v4-flash burns its token budget on reasoning
    # over long garbled OCR text (finish_reason='length', empty output).
    # We keep the doc prefix (price/description usually appear early) PLUS
    # windows around amenity keywords, which often appear later in the doc
    # (after floor plans / layouts). This captures amenities without feeding
    # the whole (possibly garbled) document to the model.
    prompt = EXTRACT_PROMPT.format(
        dev_name=dev_name,
        text=_amenity_aware_text(text),
        checklist=_AMENITY_CHECKLIST,
    )
    result = _call_llm_json(prompt)
    if result is None:
        # LLM extraction failed entirely (e.g. repeated truncation). Still
        # return a minimal record with keyword-derived amenities so the dev
        # isn't completely empty — better to have partial data than none.
        kw_amenities = _keyword_amenities(text)
        return {
            "price_range": None,
            "currency": "unknown",
            "unit_types": None,
            "amenities": kw_amenities,
            "region": None,
            "description": "",
            "delivery": None,
            "confidence": 0.1,
        }

    # Ensure schema fields exist.
    result.setdefault("price_range", None)
    result.setdefault("currency", "unknown")
    result.setdefault("unit_types", None)
    result.setdefault("amenities", [])
    result.setdefault("region", None)
    result.setdefault("description", "")
    result.setdefault("delivery", None)
    result.setdefault("confidence", None)

    # Canonicalize amenities to the fixed vocabulary (see NORMALIZATION.md).
    result["amenities"] = normalize.normalize_amenities(result.get("amenities") or [])

    # Deterministic fallback: deepseek-v4-flash is sometimes inconsistent and
    # returns [] for amenities even when they're clearly in the text. If the
    # LLM found none but the text contains amenity keywords, fill them in from
    # a keyword scan so amenities are never lost to model flakiness.
    if not result["amenities"]:
        kw_amenities = _keyword_amenities(text)
        if kw_amenities:
            result["amenities"] = kw_amenities
            # Downgrade confidence slightly since amenities came from a
            # heuristic rather than the LLM.
            if result.get("confidence") is not None:
                result["confidence"] = round(result["confidence"] * 0.9, 2)

    # Price_range fallback chain (when deepseek returns null on table-heavy
    # price lists):
    #   1. Markdown table parser: extract min/max from OCR markdown tables.
    #      Instant, no API cost. Works on Zerox-OCR'd docs.
    #   2. Vision model: render PDF page, ask "what's cheapest and most
    #      expensive?" Works on ANY PDF regardless of text layer quality.
    if not result.get("price_range") and doc_type == "price_list":
        from .price_sqm import _text_has_size_markers
        # Only treat the doc as a real price list when it also lists sizes
        # (m² / sq.ft). Payment-term/cover docs (e.g. "RESERVA CON $100,000
        # MXN") have prices but no sizes — scanning them yields a misleading
        # single-value price_range.
        looks_like_price_list = bool(text) and _text_has_size_markers(text)

        # Try markdown table parser first (instant, no API cost).
        if text:
            try:
                from .price_sqm import extract_price_range_from_markdown
                pr_result = extract_price_range_from_markdown(text)
                if pr_result:
                    pmin = pr_result.get("price_min")
                    pmax = pr_result.get("price_max")
                    currency = pr_result.get("currency") or result.get("currency", "unknown")
                    if pmin is not None and pmax is not None:
                        if pmin == pmax:
                            result["price_range"] = f"from {pmin:,.0f} {currency}"
                        else:
                            result["price_range"] = f"{pmin:,.0f} - {pmax:,.0f} {currency}"
                        result["currency"] = currency
                        if result.get("confidence") is not None and result["confidence"] < 0.7:
                            result["confidence"] = 0.7
            except Exception:
                pass
        # Generic `$`-range fallback: scan the whole text for `$`-prefixed
        # prices (works on ANY price list layout). Cheap, no API cost.
        if not result.get("price_range") and looks_like_price_list:
            try:
                from .price_sqm import extract_price_range_from_prices
                pr_result = extract_price_range_from_prices(text)
                if pr_result:
                    pmin = pr_result.get("price_min")
                    pmax = pr_result.get("price_max")
                    currency = pr_result.get("currency") or result.get("currency", "unknown")
                    if pmin is not None and pmax is not None:
                        if pmin == pmax:
                            result["price_range"] = f"from {pmin:,.0f} {currency}"
                        else:
                            result["price_range"] = f"{pmin:,.0f} - {pmax:,.0f} {currency}"
                        result["currency"] = currency
                        if result.get("confidence") is not None and result["confidence"] < 0.7:
                            result["confidence"] = 0.7
            except Exception:
                pass
        # Vision model fallback (works on any PDF, but slower). Runs for
        # text-bearing price lists AND image-only ones (no text layer) — the
        # vision model reads the pages directly, so OCR failure is not a dead
        # end for the price range.
        if not result.get("price_range") and (looks_like_price_list or not text):
            local_path = doc.get("local_path")
            vision_result = _vision_price_range(text, local_path)
            if vision_result:
                pmin = vision_result.get("price_min")
                pmax = vision_result.get("price_max")
                currency = vision_result.get("currency") or result.get("currency", "unknown")
                if pmin is not None and pmax is not None:
                    if pmin == pmax:
                        result["price_range"] = f"from {pmin:,.0f} {currency}"
                    else:
                        result["price_range"] = f"{pmin:,.0f} - {pmax:,.0f} {currency}"
                    result["currency"] = currency
                    if result.get("confidence") is not None and result["confidence"] < 0.7:
                        result["confidence"] = 0.7

    return result


def store_extraction(dev_slug: str, drive_file_id: str, doc_type: str,
                     data: dict, model: str) -> None:
    """Store extraction result in the `extracted` table."""
    conn = db.get_conn()
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(dev_slug, drive_file_id) DO UPDATE SET
             data=excluded.data, model=excluded.model, created_at=excluded.created_at""",
        (dev_slug, drive_file_id, doc_type, json.dumps(data, ensure_ascii=False), model, now),
    )
    conn.commit()


def get_extraction(dev_slug: str, drive_file_id: str) -> dict | None:
    row = db.get_conn().execute(
        "SELECT * FROM extracted WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["data"] = json.loads(d["data"])
    return d


def get_extractions_for_dev(dev_slug: str) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM extracted WHERE dev_slug = ? ORDER BY doc_type",
        (dev_slug,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["data"] = json.loads(d["data"])
        out.append(d)
    return out


def _vision_price_range(text: str, local_path: str | None) -> dict | None:
    """Fallback: ask the vision model directly for min/max prices.

    When deepseek returns null for price_range (common on table-heavy PDFs),
    render the first pages and ask qwen directly: "what's the cheapest and
    most expensive unit price?" Simple question, no JSON extraction needed.

    Asks EACH page individually (up to 5) and computes the GLOBAL min/max
    across all pages, so multi-page price lists get the full range.
    """
    from pathlib import Path

    if not local_path or not Path(local_path).exists():
        return None

    question = (
        "Look at this price list page. "
        "What is the cheapest unit price and the most expensive unit price "
        "on THIS page? Just tell me the two numbers and currency. "
        "If there are no prices on this page, say 'no prices'."
    )
    all_prices = []
    detected_currency = None

    for page in range(1, 6):
        resp = extractor.ask_vision(Path(local_path), question, max_tokens=2000,
                                     max_pages=1, retries=1, start_page=page)
        if not resp:
            continue

        # Skip "no prices" responses.
        low = resp.lower()
        if any(p in low for p in ["no prices", "no unit", "cannot", "cover", "title"]):
            continue

        # Extract numbers from the response.
        for match in re.finditer(r'\$?\s*([\d,]+(?:\.\d+)?)\s*(?:MXN|USD|dólares|pesos)?', resp):
            try:
                val = float(match.group(1).replace(",", ""))
                if 10000 <= val <= 1e10:
                    all_prices.append(val)
            except ValueError:
                continue

        # Detect currency.
        if not detected_currency:
            if "MXN" in resp or "pesos" in resp:
                detected_currency = "MXN"
            elif "USD" in resp or "dólares" in resp:
                detected_currency = "USD"

    if len(all_prices) >= 2:
        return {
            "price_min": min(all_prices),
            "price_max": max(all_prices),
            "currency": detected_currency or "unknown",
        }
    elif len(all_prices) == 1:
        return {
            "price_min": all_prices[0],
            "price_max": all_prices[0],
            "currency": detected_currency or "unknown",
        }

    return None

    return None