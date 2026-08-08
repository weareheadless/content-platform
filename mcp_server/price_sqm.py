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

Results are stored in the dedicated `price_sqm` table (current state) plus
`price_sqm_history` (append-only snapshots for charts / quant analysis).
"""
import json
import logging

from . import config, db, extract_info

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


def store_price_sqm(dev_slug: str, drive_file_id: str, data: dict,
                    source_md5: str | None = None) -> None:
    """Store the CURRENT price/sqm state in the dedicated `price_sqm` table.

    This is the "latest" row the MCP serves. History (for charts) is captured
    separately via capture_price_sqm_history when the value changes.
    """
    pps = data.get("price_per_sqm") or {}
    db.upsert_price_sqm(
        dev_slug, drive_file_id,
        currency=data.get("currency"),
        values=pps,
        notes=data.get("notes"),
        source_md5=source_md5,
    )


def resolve_currency(dev_slug: str, drive_file_id: str,
                     llm_currency: str | None, pps: dict) -> str | None:
    """Resolve the currency for a price/sqm extraction.

    Priority:
      1. Reuse the currency already detected by extract_info for the SAME
         document (the main extraction reads full context and is authoritative).
      2. Post-check: if the LLM's price/sqm magnitude is implausible for the
         currency it guessed, flag it (e.g. ~$258/m2 in USD is almost certainly
         a sq-ft / wrong-currency artifact). We don't silently rewrite — we
         return the reused currency and let the caller decide.
      3. Fall back to the LLM's own guess.

    Returns (currency, warning) where warning is a human note if the LLM's
    guess looks inconsistent with the reused currency.
    """
    # 1. Reuse extract_info's currency for the same file, if present.
    reused = None
    try:
        ext = extract_info.get_extraction(dev_slug, drive_file_id)
        if ext and ext.get("data", {}).get("currency"):
            reused = (ext["data"]["currency"] or "").upper()
    except Exception:
        reused = None

    llm = (llm_currency or "").upper() if llm_currency else None
    if llm not in ("USD", "MXN", "CAD", "EUR"):
        llm = None

    # 2. Post-check: magnitude sanity. A price/sqm that is absurdly low for
    #    USD (e.g. < 500) or absurdly high for MXN (e.g. > 500k) suggests the
    #    currency was mis-detected (often a sq-ft vs m2 or unit-price vs
    #    price/sqm confusion).
    warning = None
    if llm:
        vals = [v for v in pps.values() if isinstance(v, (int, float)) and v > 0]
        if vals:
            med = sorted(vals)[len(vals) // 2]
            if llm == "USD" and med < 500:
                warning = (f"price/sqm ~{med:,.0f} USD/m2 is implausibly low — "
                           "currency may be mis-detected (sq-ft or wrong unit)")
            elif llm == "MXN" and med > 500_000:
                warning = (f"price/sqm ~{med:,.0f} MXN/m2 is implausibly high — "
                           "currency may be mis-detected")

    # 3. Decide: reuse wins if we have it; else LLM guess.
    if reused:
        return reused, warning
    return llm or "unknown", warning


def capture_history(dev_slug: str, dev_name: str | None, drive_file_id: str,
                    zone: str | None, location: str | None, currency: str | None,
                    pps: dict, notes: str | None = None,
                    source_md5: str | None = None,
                    captured_at: str | None = None) -> None:
    """Append a price/sqm snapshot to history (for charts / quant analysis).

    Callers decide whether a snapshot is warranted (e.g. only when the value
    changed vs the last snapshot for this file). Each row is timestamped and
    stamped with the dev's zone/location so we can aggregate "avg 1-bed
    price/m2 in Playa del Carmen" over time.
    """
    db.capture_price_sqm_history(
        dev_slug, dev_name, drive_file_id, zone, location, currency,
        pps, notes=notes, source_md5=source_md5, captured_at=captured_at,
    )
