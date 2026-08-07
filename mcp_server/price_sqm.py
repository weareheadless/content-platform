# -*- coding: utf-8 -*-
"""
MCP Catalog — sampled price/sqm extraction.

Derives a REPRESENTATIVE price-per-sqm for each unit type (studio, 1-bed,
2-bed, penthouse, villa) from a price list — WITHOUT doing a full per-unit
extraction (which is a maintenance nightmare).

The LLM browses the price list once and estimates a typical price/sqm for
each unit type it can identify. This gives a market-level signal (price/sqm
by unit type per development) that is approximate but useful for global
market stats, without the cost/fragility of parsing every unit.

Results are stored in the `extracted` table with doc_type='price_sqm'.
"""
import json
import logging

from . import config, db

log = logging.getLogger(__name__)

PRICE_SQM_PROMPT = """You are a real-estate market analyst. This is a PRICE LIST / AVAILABILITY document for the development "{dev_name}".

Browse the document and estimate a REPRESENTATIVE price per square meter (price/sqm) for each unit type you can identify. Do NOT extract every unit — just give a typical/representative value per unit type.

Return ONLY JSON with this exact schema:
{{
  "currency": "MXN or USD or unknown",
  "price_per_sqm": {{
    "studio": <number or null>,
    "1_bed": <number or null>,
    "2_bed": <number or null>,
    "3_bed": <number or null>,
    "4_bed": <number or null>,
    "penthouse": <number or null>,
    "villa": <number or null>
  }},
  "notes": "short note on data quality (e.g. 'prices in MXN, sizes in m2', 'only 1-bed units listed', 'OCR partial')"
}}

Rules:
- price_per_sqm: the typical price per square meter (in the document's currency) for each unit type present. Use the document's prices and sizes (m2/m²). If a unit type is not present, use null. If the document doesn't give sizes, estimate from typical unit sizes if clearly implied, otherwise null.
- This is a REPRESENTATIVE estimate, not an exact per-unit extraction. Round to a sensible number.
- currency: the currency of the prices in this document.
- notes: 1 short sentence on data quality.
- Do NOT invent data. If you can't determine a value, use null.
- Keep it concise."""


def extract_price_sqm(dev_name: str, doc: dict) -> dict | None:
    """Extract representative price/sqm per unit type from a price list.

    Args:
        dev_name: The development name.
        doc: A document dict with doc_type + text_path.

    Returns:
        {"currency": str, "price_per_sqm": {...}, "notes": str} or None.
    """
    from pathlib import Path

    text_path = doc.get("text_path")
    if not text_path:
        return None
    tp = Path(text_path)
    if not tp.exists():
        return None

    text = tp.read_text(encoding="utf-8", errors="ignore").strip()
    if len(text) < 50:
        return None

    prompt = PRICE_SQM_PROMPT.format(dev_name=dev_name)
    # Append a bounded slice of the text (prefix + price/size windows).
    prompt += "\n\nDocument text:\n" + _bounded_text(text)

    result = _call_llm_json(prompt)
    if result is None:
        return None

    result.setdefault("currency", "unknown")
    result.setdefault("price_per_sqm", {})
    result.setdefault("notes", "")
    return result


def _bounded_text(text: str, max_chars: int = 4000) -> str:
    """Return a bounded slice of the price-list text.

    Includes the prefix (unit codes, sizes, prices usually appear throughout)
    plus windows around price/size keywords so we capture representative data
    without sending the whole (possibly garbled) document.
    """
    if len(text) <= max_chars:
        return text
    # Prefix + windows around price/size keywords.
    parts = [text[:1500]]
    low = text.lower()
    for kw in ("m2", "m²", "precio", "price", "usd", "mxn", "$"):
        idx = low.find(kw, 1500)
        if idx != -1:
            parts.append(text[max(0, idx - 300):idx + 300])
    joined = "\n\n".join(parts)
    return joined[:max_chars]


def _call_llm_json(prompt: str, max_tokens: int = 500) -> dict | None:
    """Call the cheap text model with JSON mode via OpenRouter."""
    from openai import OpenAI

    if not config.OPENROUTER_API_KEY:
        log.warning("OPENROUTER_API_KEY not set — skipping price/sqm extraction")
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
                continue
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                continue
        except Exception as e:
            log.warning(f"price/sqm extraction failed: {e}")
            return None
    return None


def store_price_sqm(dev_slug: str, drive_file_id: str, data: dict) -> None:
    """Store the price/sqm extraction in the `extracted` table."""
    from datetime import datetime, timezone

    conn = db.get_conn()
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO extracted (dev_slug, drive_file_id, doc_type, data, model, created_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(dev_slug, drive_file_id) DO UPDATE SET
             data=excluded.data, model=excluded.model, created_at=excluded.created_at""",
        (dev_slug, drive_file_id, "price_sqm", json.dumps(data, ensure_ascii=False),
         config.LLM_TEXT_MODEL, now),
    )
    conn.commit()
