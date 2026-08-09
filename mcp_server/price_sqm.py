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
import re

from . import config, db, extract_info

log = logging.getLogger(__name__)

# Canonical unit-type keys used across the price/sqm schema (matches the
# fixed columns in the `price_sqm` / `price_sqm_history` tables).
CANONICAL_TYPES = [
    "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "villa",
]

PRICE_SQM_PROMPT = """You are a real-estate market analyst. This is a PRICE LIST / AVAILABILITY document for the development "{dev_name}".

Browse the document and estimate a REPRESENTATIVE price per square meter (price/sqm) for each unit type you can identify. Do NOT extract every unit — just give a typical/representative value per unit type.

Return ONLY JSON with this exact schema:
{{
  "currency": "MXN or USD or unknown",
  "price_per_sqm": {{ include ONLY unit types that appear in this document with a computed price/sqm value; keys: studio, 1_bed, 2_bed, 3_bed, 4_bed, penthouse, villa }},
  "notes": "short note on data quality (e.g. 'prices in MXN, sizes in m2', 'only 1-bed units listed', 'OCR partial')"
}}

Rules:
- price_per_sqm: the typical price per square meter (in the document's currency) for each unit type present. Only include keys for unit types that ARE present and have a computed value — do NOT pre-fill nulls.
- COMPUTE price/sqm when the document gives BOTH a unit price AND a size: price_per_sqm = unit_price / unit_size_m2. Do NOT return null just because you must divide — compute it.
- Sizes may appear as columns like "M2 INT", "m²", "m2", "SUP", "SUPERFICIE", "AREA", or inside the unit description. Use the INTERIOR / CONSTRUCTED (built) m² when both interior and total are given.
- If a unit type has multiple units, use the MEDIAN / TYPICAL price and m², not the cheapest or most expensive extreme.
- For house/villa-style listings that give a TOTAL price and a CONSTRUCTION m² (e.g. "7,276,934" / "203.73 m²"), compute the overall price/m² and assign it to the appropriate type (villa, or the bedroom class implied by the listing).
- Only include a key when you can compute its value. Omit it entirely if no price and size pair is available.
- This is a REPRESENTATIVE estimate, not an exact per-unit extraction. Round to a sensible number.
- currency: the currency of the prices in this document.
- notes: 1 short sentence on data quality.
- Do NOT invent data. If you can't determine a value, omit the key entirely.
- Keep it concise."""


TYPOLOGY_SIZES_PROMPT = """You are a real-estate data analyst. Below are documents (brochure, technical specs, availability map, master plan) for the development "{dev_name}".

Extract the unit TYPOLOGY -> SIZE (m²) mapping from floor plans, technical sheets, and brochures. For example "1 REC = 59.8 m²", "studio 30 m² interior", "2-bed 88.95 m² constructed".

Return ONLY JSON with this exact schema:
{{
  "unit_sizes_m2": {{ include ONLY unit types found in these documents with their size in m²; keys: studio, 1_bed, 2_bed, 3_bed, 4_bed, penthouse, villa }},
  "notes": "short note on data quality"
}}

Rules:
- unit_sizes_m2: the typical/representative size in square meters for each unit type. Use INTERIOR / CONSTRUCTED (built) m² when both are given. If a type has multiple sizes, use the median/typical value.
- Map type names to the canonical keys: studio, 1_bed, 2_bed, 3_bed, 4_bed, penthouse, villa. Handle Spanish/English (ESTUDIO/STUDIO -> studio; 1 REC/1 RECAMARA/1 BED/1 BEDROOM/1 HAB -> 1_bed; etc.).
- Only include keys for unit types that ARE present. Do NOT pre-fill nulls for absent types.
- Do NOT invent sizes. Only report sizes actually stated in the documents.
- notes: 1 short sentence on data quality.
- Keep it concise."""


UNIT_PRICES_PROMPT = """You are a real-estate data analyst. This is a PRICE LIST / AVAILABILITY document for the development "{dev_name}".

Extract a representative UNIT PRICE (total price per unit, NOT price/sqm) for each unit type you can identify.

Return ONLY JSON with this exact schema:
{{
  "prices": {{ include ONLY unit types that appear in this document with their total price; keys: studio, 1_bed, 2_bed, 3_bed, 4_bed, penthouse, villa }},
  "currency": "MXN or USD or unknown"
}}

Rules:
- prices: the typical/representative TOTAL unit price for each unit type. If a type has multiple units, use the median/typical price, not the cheapest or most expensive extreme.
- Map type names to the canonical keys: studio, 1_bed, 2_bed, 3_bed, 4_bed, penthouse, villa. Handle Spanish/English.
- Only include keys for unit types that ARE present. Do NOT pre-fill nulls for absent types.
- Do NOT invent prices. Only report prices actually stated.
- currency: the currency of the unit prices.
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


# ── Tier 2: cross-document typology -> price/sqm mapping ──────────────────

# Doc types that may carry unit sizes (m²) even when the price list does not.
EXTRA_SIZE_DOC_TYPES = {
    "brochure", "technical_specs", "availability_map", "master_plan",
}


def _normalize_unit_type(name: str) -> str | None:
    """Map an arbitrary unit-type name to a canonical key.

    Handles Spanish/English (ESTUDIO/STUDIO -> studio; 1 REC/1 RECAMARA/
    1 BED/1 BEDROOM/1 HAB -> 1_bed; etc.). Returns None for names that don't
    map to a canonical type, or for implausible bedroom counts (>4 bed, unless
    it's clearly a house/villa).
    """
    if not name:
        return None
    s = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
    if not s:
        return None

    # Studio / estudio.
    if re.search(r"\b(estudio|studio)\b", s):
        return "studio"

    # Penthouse.
    if re.search(r"\b(penthouse|pent|ph|attico|attic)\b", s):
        return "penthouse"

    # Villa / house.
    if re.search(r"\b(villa|house|casa|residencia|residence)\b", s):
        return "villa"

    # Bedroom count: "1 rec", "2 recamaras", "3 bed", "1 hab", "tipo a 2 rec".
    m = re.search(r"\b([1-9])\s*(?:rec|recamara|recamaras|bed|bedroom|bedrooms|hab|habitacion|habitaciones|dormitorio|dormitorios|br)\b", s)
    if m:
        n = int(m.group(1))
        if n <= 4:
            return f"{n}_bed"
        # >4 bedrooms: treat as villa if it's a house, else skip.
        if re.search(r"\b(villa|house|casa|residencia|residence)\b", s):
            return "villa"
        return None

    # Generic "tipo a" / "type a" with no bedroom count — not mappable.
    return None


def _read_doc_text(text_path: str, max_chars: int = 6000) -> str | None:
    """Read and bound a document's text, or None if unusable."""
    from pathlib import Path

    if not text_path:
        return None
    tp = Path(text_path)
    if not tp.exists():
        return None
    text = tp.read_text(encoding="utf-8", errors="ignore").strip()
    if len(text) < 50:
        return None
    return _bounded_text(text, max_chars=max_chars)


def extract_typology_sizes(dev_name: str,
                          doc_paths: list[tuple[str, str]]) -> dict | None:
    """Extract typology -> size (m²) mappings from non-price-list documents.

    Args:
        dev_name: The development name.
        doc_paths: List of (doc_type, text_path) tuples from brochure /
            technical_specs / availability_map / master_plan.

    Returns:
        {"unit_sizes_m2": {...}, "notes": str} or None.
    """
    if not doc_paths:
        return None

    sections = []
    for doc_type, text_path in doc_paths:
        text = _read_doc_text(text_path)
        if text is None:
            continue
        sections.append(f"--- {doc_type} ---\n{text}")
    if not sections:
        return None

    prompt = TYPOLOGY_SIZES_PROMPT.format(dev_name=dev_name)
    prompt += "\n\nDocuments:\n" + "\n\n".join(sections)

    result = _call_llm_json(prompt)
    if result is None:
        return None
    result.setdefault("unit_sizes_m2", {})
    result.setdefault("notes", "")
    return result


def extract_unit_prices(dev_name: str, price_list_path: str) -> dict | None:
    """Extract a representative TOTAL unit price per unit type from a price list.

    Args:
        dev_name: The development name.
        price_list_path: Path to the price list text.

    Returns:
        {"prices": {...}, "currency": str} or None.
    """
    text = _read_doc_text(price_list_path)
    if text is None:
        return None

    prompt = UNIT_PRICES_PROMPT.format(dev_name=dev_name)
    prompt += "\n\nDocument text:\n" + text

    result = _call_llm_json(prompt)
    if result is None:
        return None
    result.setdefault("prices", {})
    result.setdefault("currency", "unknown")
    return result


def combine_price_sqm(prices: dict, sizes_m2: dict, currency: str) -> dict:
    """Compute price/sqm = price / size for overlapping unit types.

    Pure logic, no LLM. Returns a dict in the canonical price_per_sqm schema
    (studio, 1_bed, ..., villa) with float values (or None where a type is
    missing from either input or has a non-positive size).
    """
    out = {}
    for key in CANONICAL_TYPES:
        price = prices.get(key)
        size = sizes_m2.get(key)
        try:
            price = float(price)
            size = float(size)
        except (TypeError, ValueError):
            out[key] = None
            continue
        if price is None or size is None or price <= 0 or size <= 0:
            out[key] = None
            continue
        out[key] = round(price / size, 2)
    return out


def _has_any_value(pps: dict) -> bool:
    """True if any price_per_sqm value is a positive number."""
    for v in (pps or {}).values():
        if isinstance(v, (int, float)) and v > 0:
            return True
    return False


def extract_price_sqm_improved(dev_name: str, dev_slug: str,
                               price_list_path: str,
                               extra_doc_paths: list[tuple[str, str]]) -> dict | None:
    """Two-tier price/sqm extraction.

    Tier 1: run the improved prompt on the price list alone (it now computes
    price/sqm when the price list contains m² sizes).

    If Tier 1 yields NO values AND extra docs are available, run Tier 2:
    extract typology sizes from the extra docs, extract unit prices from the
    price list, and combine them into price/sqm.

    Returns the standard form {"currency", "price_per_sqm", "notes"} with
    float values, or None if nothing could be extracted.
    """
    # Tier 1: price list alone (improved prompt).
    tier1 = extract_price_sqm(dev_name, {
        "doc_type": "price_list",
        "text_path": price_list_path,
    })
    if tier1 and _has_any_value(tier1.get("price_per_sqm")):
        return tier1

    # Tier 2: cross-document mapping.
    if not extra_doc_paths:
        return tier1  # Nothing more we can do.

    sizes = extract_typology_sizes(dev_name, extra_doc_paths)
    prices = extract_unit_prices(dev_name, price_list_path)
    if not sizes or not prices:
        return tier1

    sizes_map = sizes.get("unit_sizes_m2") or {}
    prices_map = prices.get("prices") or {}
    combined = combine_price_sqm(prices_map, sizes_map, prices.get("currency"))

    if not _has_any_value(combined):
        return tier1

    currency = prices.get("currency") or (tier1 or {}).get("currency") or "unknown"
    notes = (sizes.get("notes") or "") + " | " + (tier1 or {}).get("notes", "") if tier1 else (sizes.get("notes") or "")
    return {
        "currency": currency,
        "price_per_sqm": combined,
        "notes": notes.strip(" |"),
    }


def _extract_price_sqm_with_fallback(
    dev_name: str, dev_slug: str,
    price_list_path: str,
    extra_doc_paths: list[tuple[str, str]],
) -> dict | None:
    """Three-tier price/sqm extraction with deterministic fallback.

    Tier 1: LLM on price list alone.
    Tier 2: LLM cross-document (typology from specs + prices from price list).
    Tier 3: Deterministic regex parse of structured tables.

    Returns the standard form or None.
    """
    # Tier 1: improved prompt on price list (now omits pre-filled null keys,
    # avoiding the deepseek finish=length bug on table-heavy docs).
    result = extract_price_sqm_improved(dev_name, dev_slug, price_list_path, extra_doc_paths)
    if result and _has_any_value(result.get("price_per_sqm")):
        return result

    # Tier 3: deterministic fallback for structured house-row tables.
    fallback = _fallback_via_structured_table(dev_name, dev_slug, price_list_path, extra_doc_paths)
    if fallback and _has_any_value(fallback.get("price_per_sqm")):
        return fallback

    return result  # Return whatever Tier 1/2 gave (possibly None)


def _bounded_text(text: str, max_chars: int = 6000) -> str:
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
            finish = resp.choices[0].finish_reason
            if not content:
                # deepseek-v4-flash sometimes hits its token budget mid-reasoning
                # and returns empty content with finish='length'. Retry with a
                # higher budget instead of giving up.
                log.warning(f"price/sqm LLM returned empty content (finish={finish}, budget={budget})")
                continue
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                # Truncated JSON — retry with a higher budget rather than
                # accepting a partial result.
                if finish == "length":
                    log.warning(f"price/sqm JSON truncated (finish=length), retrying with budget {budget * 2}")
                    continue
                log.warning(f"price/sqm JSON parse failed (finish={finish}), retrying with budget {budget * 2}")
                continue
        except Exception as e:
            log.warning(f"price/sqm extraction failed: {e}")
            continue
    return None


# ── Deterministic fallback: structured table parser ───────────────────────
#
# For price lists that have a clear row-per-house structure with construction
# m² and a price column (e.g. Palmara's "CASA A 203.73m² 7,276,934"), we can
# compute price/m² deterministically without the LLM. This handles the cases
# where deepseek-v4-flash fails (finish=length empty) on table-heavy docs.

_STRUCTURED_TABLE_RE = re.compile(
    # Multi-line pattern: house rows where size and price are on separate lines
    # after a model code. Typical OCR: "A\n203.73\n...\n7,276,934"
    # We match: a model label (A/B/C or TIPO 1/2) followed soon by a m² value
    # and later by a price value, with newlines between them.
    r"(?:^|\n)\s*"
    r"(?P<model>[A-Z])\s*\n"                              # model label: A, B, C...
    r"(?:\d+\s*\n)?"                                       # optional lot number
    r"(?P<m2>[\d]{2,3}(?:[.,]\d+)?)\s*"                   # construction m2
    r"(?:\n\d+(?:[.,]\d+)?\s*)?"                           # optional lot m2
    r"(?:\n.*?)?"                                          # optional description
    r"\n\s*\$?\s*(?P<price>[\d,]+(?:[.,]\d+)?)\b"         # price
)

# Also try to find prices after a "Precio de Venta" / "Price" header and
# construction m² after a "Construcción" / "Construccion" header on the
# same line, even when the regex above fails due to OCR line breaks.
_HEADER_PRICE_RE = re.compile(
    r"(?:precio\s*(?:de\s*)?venta|price|list\s*price|precio\s*lista)"
    r"\s*[:$]?\s*([\d,]+(?:[.,]\d+)?)",
    re.I,
)
_HEADER_M2_RE = re.compile(
    r"(?:construccion|construcción|construction|m2\s*const|built|built\s*area)"
    r"\s*(?:m[2²])?[\s:]*([\d]+(?:[.,]\d+)?)",
    re.I,
)


def _parse_structured_table(text: str) -> tuple[list[float], str | None]:
    """Try to extract price/m² pairs from a structured table of house rows.

    Looks for patterns like:
      Casa A  203.73 m²  ...  7,276,934
      Casa B  203.73 m²  ...  7,649,245

    Returns (list of computed price/m² values, detected currency) or
    ([], None) if no structured data found.
    """
    prices_per_m2 = []

    # Method 1: regex on each line, looking for nearby price + m².
    for m in _STRUCTURED_TABLE_RE.finditer(text):
        raw_m2 = m.group("m2").replace(",", ".")
        raw_price = m.group("price").replace(",", "")
        try:
            m2_val = float(raw_m2)
            price_val = float(raw_price)
            if 10 <= m2_val <= 2000 and 10000 <= price_val <= 1e10:
                prices_per_m2.append(price_val / m2_val)
        except ValueError:
            continue

    # Method 2: if no direct row match, look for header-aligned columns.
    if not prices_per_m2:
        price_match = _HEADER_PRICE_RE.search(text)
        m2_match = _HEADER_M2_RE.search(text)
        if price_match and m2_match:
            try:
                p = float(price_match.group(1).replace(",", ""))
                s = float(m2_match.group(1).replace(",", ""))
                if 10 <= s <= 2000 and 10000 <= p <= 1e10:
                    prices_per_m2.append(p / s)
            except ValueError:
                pass

    if not prices_per_m2:
        return [], None

    # Detect currency from price magnitude.
    # Most Riviera Maya listings are in MXN. A computed price/m² between
    # 15k and 60k is almost certainly MXN. Below 1k is USD. In between is
    # ambiguous — default to MXN since it's vastly more common.
    median_p = sorted(prices_per_m2)[len(prices_per_m2) // 2]
    if median_p > 15000:
        currency = "MXN"
    elif median_p > 500:
        currency = "USD"
    else:
        currency = "unknown"

    return prices_per_m2, currency


def _fallback_via_structured_table(dev_name: str, dev_slug: str,
                                   price_list_path: str,
                                   extra_doc_paths: list[tuple[str, str]]) -> dict | None:
    """Deterministic fallback: parse price/m² from structured house rows.

    Tries the regex parser on the price list. If that yields values, computes
    a flat price/m² (for house-style rows, all units tend to be similar) and
    maps to the appropriate type (villa or the bedroom class implied).

    Also extracts typology from extra docs if available (Tier 2 style) and
    tries to combine with the parsed prices.

    Returns in the standard form or None.
    """
    from pathlib import Path

    # Step 1: try regex on price list.
    text = None
    if price_list_path:
        tp = Path(price_list_path)
        if tp.exists():
            text = tp.read_text(encoding="utf-8", errors="ignore").strip()

    if text and len(text) >= 50:
        prices_per_m2, currency = _parse_structured_table(text)
        if prices_per_m2:
            avg = round(sum(prices_per_m2) / len(prices_per_m2), 2)
            pps = {k: avg for k in ("studio", "1_bed", "2_bed",
                                      "3_bed", "4_bed", "penthouse", "villa")}

            # If extra docs give typology, try to refine per-type.
            sizes_result = None
            if extra_doc_paths:
                sizes_result = extract_typology_sizes(dev_name, extra_doc_paths)

            if sizes_result and sizes_result.get("unit_sizes_m2"):
                # We have typology sizes, need prices per type — try LLM for
                # prices only (simpler schema works).
                price_result = None
                if text:
                    price_result = extract_unit_prices(dev_name, price_list_path)
                if price_result and price_result.get("prices"):
                    sizes = sizes_result["unit_sizes_m2"]
                    combined = combine_price_sqm(price_result["prices"], sizes,
                                                  price_result.get("currency") or currency)
                    if _has_any_value(combined):
                        return {
                            "currency": price_result.get("currency") or currency,
                            "price_per_sqm": combined,
                            "notes": f"Deterministic parse + LLM sizes/prices; {sizes_result.get('notes', '')}",
                        }

            # Fall back to flat average for everything.
            return {
                "currency": currency or "unknown",
                "price_per_sqm": pps,
                "notes": f"Deterministic parse of {len(prices_per_m2)} rows; flat estimate across types",
            }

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
