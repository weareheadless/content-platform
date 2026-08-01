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

# Doc types worth extraction (brochure + price_list only — the key docs).
EXTRACT_TYPES = {"brochure", "price_list"}

# ── Prompt ─────────────────────────────────────────────────────────────────

EXTRACT_PROMPT = """You are a real-estate data extraction engine. Extract a SHORT structured summary from this document for the development "{dev_name}".

Return ONLY JSON with this exact schema:
{{
  "price_range": "e.g. '2,000,000 - 2,500,000 MXN' or 'from 429,000 USD' or null",
  "currency": "MXN or USD or unknown",
  "unit_types": "e.g. '1 Bedroom' or 'Studio, 1 & 2 Bed' or '4-Bed Villas' or null",
  "amenities": ["pool", "gym", "rooftop", ...],
  "description": "one concise 1-2 sentence factual summary of what this document contains",
  "confidence": <0.0 to 1.0 — how confident you are the extracted facts are complete and accurate>
}}

Rules:
- price_range: the overall range or starting price mentioned. If only one price, use "from X". If none, null.
- unit_types: the unit configurations mentioned (bedrooms, types). If none, null.
- amenities: list the actual amenities mentioned (pool, gym, spa, rooftop, beach club, parking, security, elevator, jacuzzi, etc.). If none, [].
- description: what THIS document is (e.g. "Official price list with unit availability and prices in MXN.").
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
            if not content:
                log.warning(f"LLM returned empty content (finish={resp.choices[0].finish_reason})")
                continue

            try:
                return json.loads(content)
            except json.JSONDecodeError:
                # Truncated JSON — try to repair by closing open structures.
                repaired = _repair_json(content)
                if repaired is not None:
                    return repaired
                log.warning(f"JSON parse failed (finish={resp.choices[0].finish_reason}), "
                            f"retrying with budget {budget * 2}")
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
    # The summary only needs the key facts, which appear early in the doc.
    prompt = EXTRACT_PROMPT.format(dev_name=dev_name, text=text[:3000])
    result = _call_llm_json(prompt)
    if result is None:
        return None

    # Ensure schema fields exist.
    result.setdefault("price_range", None)
    result.setdefault("currency", "unknown")
    result.setdefault("unit_types", None)
    result.setdefault("amenities", [])
    result.setdefault("description", "")
    result.setdefault("confidence", None)

    # Canonicalize amenities to the fixed vocabulary (see NORMALIZATION.md).
    result["amenities"] = normalize.normalize_amenities(result.get("amenities") or [])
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