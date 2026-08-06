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
import json
import logging
import re
from datetime import datetime, timezone

from . import config, db, normalize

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
- confidence: 0.9+ if the text is clean and complete; 0.5-0.8 if partial/OCR-garbled; below 0.5 if mostly unreadable.
- Do NOT invent data. Keep it SHORT — this is a summary, not a full extraction.

Document text:
{text}"""


# ── LLM call ───────────────────────────────────────────────────────────────

def _call_llm_json(prompt: str, max_tokens: int = 800) -> dict | None:
    """Call the cheap text model with JSON mode via OpenRouter.

    Handles truncation: deepseek-v4-flash sometimes hits max_tokens mid-JSON
    (finish_reason='length') with a partial but valid-prefix response. We
    retry once with a higher budget, then attempt a JSON repair.
    """
    from openai import OpenAI

    if not config.OPENROUTER_API_KEY:
        log.warning("OPENROUTER_API_KEY not set — skipping LLM extraction")
        return None

    client = OpenAI(
        api_key=config.OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
    )

    for attempt, budget in enumerate([max_tokens, max_tokens * 2]):
        try:
            resp = client.chat.completions.create(
                model=config.LLM_TEXT_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=budget,
                temperature=0.0,
                response_format={"type": "json_object"},
                timeout=120,
            )
            content = resp.choices[0].message.content
            finish = resp.choices[0].finish_reason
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

# Max chars of the document prefix to always include (price/description).
_TEXT_PREFIX_CHARS = 1500
# Max total chars to send to the LLM (token-budget protection).
_TEXT_MAX_CHARS = 4000
# Chars of context to include around each amenity keyword hit.
_AMENITY_WINDOW = 400
# Amenity keywords to scan for (EN/ES) so we can pull in the amenity section
# even when it appears late in the document.
_AMENITY_KEYWORDS = (
    "amenit", "alberca", "piscina", "gimnasio", "gym", "pool", "jacuzzi",
    "spa", "rooftop", "azotea", "beach club", "club de playa", "temazcal",
    "sauna", "cenote", "padel", "parking", "estacionamiento", "seguridad",
    "security", "elevador", "elevator", "yoga", "restaurante", "restaurant",
    "cowork", "co-working", "terraza", "terrace", "jardin", "garden",
)


def _amenity_aware_text(text: str) -> str:
    """Return a bounded slice of `text` that includes the prefix plus windows
    around amenity keywords, so amenities aren't lost to truncation."""
    if len(text) <= _TEXT_MAX_CHARS:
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
    return joined[:_TEXT_MAX_CHARS]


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
    if not text_path:
        return None
    tp = __import__("pathlib").Path(text_path)
    if not tp.exists():
        return None

    text = tp.read_text(encoding="utf-8", errors="ignore").strip()
    if len(text) < 50:
        return None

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
            "confidence": 0.1,
        }

    # Ensure schema fields exist.
    result.setdefault("price_range", None)
    result.setdefault("currency", "unknown")
    result.setdefault("unit_types", None)
    result.setdefault("amenities", [])
    result.setdefault("region", None)
    result.setdefault("description", "")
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