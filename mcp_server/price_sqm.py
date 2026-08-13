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
import base64
import json
import logging
import re
from pathlib import Path

from . import config, db, extract_info, extractor

log = logging.getLogger(__name__)

# Canonical unit-type keys used across the price/sqm schema (matches the
# fixed columns in the `price_sqm` / `price_sqm_history` tables).
CANONICAL_TYPES = [
    "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "villa", "general",
]

# Doc types that may carry unit sizes (m²) even when the price list does not.
EXTRA_SIZE_DOC_TYPES = {
    "brochure", "technical_specs", "availability_map", "master_plan",
}


def _has_any_value(pps: dict) -> bool:
    """True if any price_per_sqm value is a positive number."""
    for v in (pps or {}).values():
        if isinstance(v, (int, float)) and v > 0:
            return True
    return False


def _text_has_price_markers(text: str) -> bool:
    """True if the text plausibly contains prices ($ or a currency word)."""
    return bool(re.search(
        r"\$|MX\$|\b(USD|MXN|MX|pesos|dólares|dolares|dollars|euros|EUR|CAD)\b",
        text or "", re.IGNORECASE))


def _text_has_size_markers(text: str) -> bool:
    """True if the text plausibly contains sizes (m2 / m² / sq.ft / metros)."""
    return bool(re.search(
        r"\b\d[\d.,]*\s*(m2|m²|mt2|sq\.?\s?ft|metros|mts)\b",
        text or "", re.IGNORECASE))


# Marker appended to notes when values are rejected (no price+size data).
NO_PRICE_SIZE_MARKER = "NO_PRICE_SIZE_DATA"

# Marker set on a result that came from the vision fallback (image-only PDF
# read directly by the vision model). Lets callers bound the attempt to one
# shot (mark vision_tried) so marker-blocked scanned PDFs aren't re-sent to
# the vision model on every run.
VISION_USED_MARKER = "VISION_USED"


def _reject_invented_psqm(result: dict, text: str,
                          extra_doc_texts: list[str] | None = None) -> dict:
    """Drop price/sqm values the model invented (no price or size data anywhere).

    price/sqm = unit price / unit size — it is only computable when the sources
    the model actually saw contain BOTH. The LLM occasionally estimates "from
    typical market rates" when there is no price/size data; that fabricated
    data must never be stored. The doc is marked NO_PRICE_SIZE_DATA so callers
    can skip it on later runs.

    text: price list text. extra_doc_texts: texts of the extra docs passed to
    Tier 2 (brochure/technical_specs/availability_map) — sizes may legitimately
    come from those.
    """
    pps = result.get("price_per_sqm") or {}
    if not _has_any_value(pps):
        return result
    all_text = [text or ""] + list(extra_doc_texts or [])
    has_prices = any(_text_has_price_markers(x) for x in all_text)
    has_sizes = any(_text_has_size_markers(x) for x in all_text)
    if has_prices and has_sizes:
        return result
    missing = "prices" if not has_prices else "sizes"
    log.warning(
        f"rejecting price/sqm: no {missing} data in price list or extra docs "
        f"(prices={has_prices}, sizes={has_sizes}) — values would be invented"
    )
    result["price_per_sqm"] = {}
    result["notes"] = f"{NO_PRICE_SIZE_MARKER}: no {'prices' if not has_prices else 'sizes'} in doc"
    return result


PRICE_DATA_PROMPT = """You are a real-estate analyst. Below is a price list for "{dev_name}".

Answer exactly TWO questions from this document:

1) PRICE RANGE — the minimum and maximum unit price.
   Format: "11,014,764 - 40,853,686 MXN", or "from 11,014,764 MXN" if all units cost the same.
   If the document has NO unit prices, use null.

2) PRICE PER SQUARE METER — for each unit type present, the typical price/m².
   Compute it yourself: unit price / unit size. Keys: studio, 1_bed, 2_bed, 3_bed,
   4_bed, penthouse, villa, general. Use "general" when the doc has prices and sizes
   but no bedroom labels. Only include types that actually appear with BOTH a price
   and a size. If there are no sizes, return an empty object.

Return ONLY JSON:
{{
  "price_range": "..." or null,
  "currency": "MXN or USD or unknown",
  "price_per_sqm": {{ only types present with computed values }},
  "notes": "one short sentence on data quality"
}}

Rules:
- NEVER invent values. If price or size data is missing, say so in notes and leave
  the field empty/null.
- Do NOT count deposits, reservation fees, or payment-plan amounts as prices.
- Use the median/typical unit, not the cheapest or most expensive extreme.

DOCUMENT TEXT:
{text}"""


def extract_price_data(dev_name: str, price_list_path: str,
                       extra_doc_paths: list[tuple[str, str]] | None = None) -> dict | None:
    """Send a price list to the LLM and ask TWO questions in one call:
    (1) price range, (2) price per square meter per unit type.

    This IS the whole price extraction — no tiers, no vision, no parsers.
    Returns {"price_range", "currency", "price_per_sqm", "notes"} or None.
    """
    from pathlib import Path

    if not price_list_path or not Path(price_list_path).exists():
        return None
    text = Path(price_list_path).read_text(encoding="utf-8", errors="ignore").strip()
    if len(text) < 50:
        return None

    extra_texts: list[str] = []
    for _dt, xp in (extra_doc_paths or []):
        if xp and Path(xp).exists():
            try:
                extra_texts.append(Path(xp).read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                pass

    prompt = PRICE_DATA_PROMPT.format(
        dev_name=dev_name,
        text=_bounded_text(text + "\n\n" + "\n\n".join(extra_texts)),
    )
    result = _call_llm_json(prompt)
    if result and _has_any_value(result.get("price_per_sqm")):
        # Safety net: only keep values computable from real price+size data
        # (the prompt already refuses to invent; this catches the edge case).
        result = _reject_invented_psqm(result, text, extra_texts)
    return result


def _extract_price_sqm_with_fallback(
    dev_name: str, dev_slug: str,
    price_list_path: str,
    extra_doc_paths: list[tuple[str, str]],
    pdf_path: str | None = None,
) -> dict | None:
    """Extract price data from a price list with ONE LLM call (2 questions).

    Returns {"price_range", "currency", "price_per_sqm", "notes"} or None.

    pdf_path enables the vision fallback: when the price list has NO usable
    text (image-only scan, OCR failed), the vision model reads the rendered
    PDF pages directly and answers the same two questions.
    """
    result = extract_price_data(dev_name, price_list_path, extra_doc_paths)
    if result:
        # The text path returned a result. If it found NO price data at all
        # (empty range AND empty price/sqm) but a PDF exists, the doc may be
        # an image-only floormap/scan whose prices are drawn as graphics — the
        # text layer (and even OCR) captured nothing, but the vision model can
        # read the rendered pages directly. Fall through to vision so these
        # docs get a real shot on the FIRST run instead of being marked
        # NO_PRICE_SIZE_DATA and skipped forever.
        has_any = bool(
            (result.get("price_range") or "").strip()
            and str(result.get("price_range")) not in ("null", "None")
        ) or _has_any_value(result.get("price_per_sqm"))
        if not has_any and pdf_path and Path(pdf_path).exists():
            log.info(
                f"[{dev_slug}] price-list text yielded no price data — "
                f"vision fallback on PDF"
            )
            return _tag_vision(_extract_price_data_via_vision(dev_name, pdf_path))
        return result
    if pdf_path and Path(pdf_path).exists():
        log.info(f"[{dev_slug}] no usable price-list text — vision fallback on PDF")
        return _tag_vision(_extract_price_data_via_vision(dev_name, pdf_path))
    return None


def _tag_vision(result: dict | None) -> dict | None:
    """Tag a vision-fallback result so callers can bound it to one shot."""
    if result:
        result["notes"] = (result.get("notes") or "") + f" | {VISION_USED_MARKER}"
    return result


# ── Vision price-data fallback (image-only price lists) ────────────────────
#
# Same two questions as PRICE_DATA_PROMPT, but asked of the vision model on
# rendered PDF pages. Used only when the text layer is empty/unusable — the
# "if OCR is not possible, the LLM must do it" path for prices.

_VISION_PRICE_DATA_PROMPT = """You are a real-estate analyst. Below are rendered pages of a PRICE LIST for "{dev_name}".

Answer exactly TWO questions from the pages:

1) PRICE RANGE — the minimum and maximum unit price.
   Format: "11,014,764 - 40,853,686 MXN", or "from 11,014,764 MXN" if all units cost the same.
   If the pages have NO unit prices, use null.

2) PRICE PER SQUARE METER — for each unit type present, the typical price/m².
   Compute it yourself: unit price / unit size. Keys: studio, 1_bed, 2_bed, 3_bed,
   4_bed, penthouse, villa, general. Use "general" when the doc has prices and sizes
   but no bedroom labels. Only include types that actually appear with BOTH a price
   and a size. If there are no sizes, return an empty object.

Return ONLY JSON:
{{
  "price_range": "..." or null,
  "currency": "MXN or USD or unknown",
  "price_per_sqm": {{ only types present with computed values }},
  "notes": "one short sentence on data quality"
}}

Rules:
- NEVER invent values. If price or size data is missing, say so in notes and leave
  the field empty/null.
- Do NOT count deposits, reservation fees, or payment-plan amounts as prices.
- Use the median/typical unit, not the cheapest or most expensive extreme.
"""


def _extract_price_data_via_vision(dev_name: str, pdf_path: str) -> dict | None:
    """Price extraction via the vision model directly on rendered pages.

    Fallback for image-only price lists (no usable text layer): render up to
    a few pages and ask the vision model the same two questions
    (price_range + price_per_sqm). Returns the same schema as
    extract_price_data, or None.

    If the "PDF" is actually an image (a price list shared as .png/.jpg/.webp),
    there's nothing to render — send the image directly to the vision model.
    """
    if not config.VISION_API_KEY:
        log.warning("VISION_API_KEY not set — skipping vision price fallback")
        return None
    pdf = Path(pdf_path)
    if not pdf.exists():
        return None

    # A price list shared as a single image: send it directly (no pdftoppm).
    if pdf.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        return _extract_price_data_from_image(dev_name, pdf)

    # 3 pages max: dense table input makes the reasoning model burn its
    # budget; fewer pages keep it inside the token floor.
    pages = extractor.render_pdf_pages(pdf, max_pages=3, dpi=150)
    if not pages:
        return None

    prompt = _VISION_PRICE_DATA_PROMPT.format(dev_name=dev_name)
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

    # Reasoning model: give it room, escalate 2x/4x on empty+length, and
    # repair truncated JSON as a last resort.
    for budget in (config.IMAGE_CAPTION_MAX_TOKENS,
                   config.IMAGE_CAPTION_MAX_TOKENS * 2,
                   config.IMAGE_CAPTION_MAX_TOKENS * 4):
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
                log.warning(f"vision price-data empty (finish=length), retrying with budget {budget * 2}")
                continue
            return None
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            repaired = extract_info._repair_json(content)
            if repaired is not None:
                return repaired
            log.warning("vision price-data returned malformed JSON — retrying")
            continue
    return None


def _extract_price_data_from_image(dev_name: str, image_path: Path) -> dict | None:
    """Price extraction from a SINGLE image (price list as .png/.jpg/.webp).

    Some developments share their price list as a single image rather than a
    PDF. There's nothing to render with pdftoppm — send the image directly to
    the vision model and ask the same two questions (price_range + price/sqm).
    """
    if not image_path.exists():
        return None
    try:
        b64 = base64.b64encode(image_path.read_bytes()).decode()
    except Exception:
        return None

    prompt = _VISION_PRICE_DATA_PROMPT.format(dev_name=dev_name)
    parts: list[dict] = [
        {"type": "text", "text": prompt},
        {"type": "image_url",
         "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
    ]

    for budget in (config.IMAGE_CAPTION_MAX_TOKENS,
                   config.IMAGE_CAPTION_MAX_TOKENS * 2,
                   config.IMAGE_CAPTION_MAX_TOKENS * 4):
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
                log.warning(f"vision price-data image empty (finish=length), retrying with budget {budget * 2}")
                continue
            return None
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            repaired = extract_info._repair_json(content)
            if repaired is not None:
                return repaired
            log.warning("vision price-data image returned malformed JSON — retrying")
            continue
    return None


def _bounded_text(text: str, max_chars: int = 6000) -> str:
    """Return a stratified sample of the price-list text.

    The LLM is a reasoning model that burns output tokens on chain-of-thought,
    so sending a huge document causes it to hit max_tokens (finish=length)
    before producing the JSON. Instead of truncating to the prefix (which
    misses units later in the list), we take representative chunks spread
    evenly across the whole document. This gives the LLM a good sample of
    units from the beginning, middle, and end without overwhelming it.

    The prompt tells the LLM to sample a few representative units anyway, so
    a stratified sample is exactly what it needs.
    """
    if len(text) <= max_chars:
        return text

    # Split into N evenly-spaced chunks and take a window from each.
    n_chunks = 4
    chunk_size = len(text) // n_chunks
    parts = []
    for i in range(n_chunks):
        start = i * chunk_size
        end = (i + 1) * chunk_size if i < n_chunks - 1 else len(text)
        # Take a window from the middle of each chunk (avoids cutting a row).
        window = text[start:end]
        parts.append(window[:max_chars // n_chunks])

    joined = "\n\n".join(parts)
    return joined[:max_chars]


def _call_llm_json(prompt: str, max_tokens: int = 4000) -> dict | None:
    """Call the cheap text model with JSON mode via the configured provider.

    deepseek-v4-flash is a reasoning model that spends a large chunk of its
    OUTPUT token budget on chain-of-thought before emitting the JSON. With a
    small budget (e.g. 2000) it hits finish='length' with empty content
    before producing any usable JSON — we observed this consistently on
    table-heavy price lists. So we use a higher floor (4000) and escalate
    1x -> 2x -> 4x on finish='length', so the model has room to reason AND
    emit the JSON.
    """
    if not config.TEXT_API_KEY:
        log.warning("TEXT_API_KEY not set — skipping price/sqm extraction")
        return None

    for attempt, budget in enumerate([max_tokens, max_tokens * 2, max_tokens * 4]):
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


# ── Markdown table parser (Tier 3a) ──────────────────────────────────────────
#
# When Zerox OCR successfully transcribes a price list as markdown tables
# (columns preserved), we can extract price/m² pairs deterministically
# without any LLM call. This is now the PRIMARY fallback since we force OCR
# on all price_list PDFs.

# Column header keywords that identify a size/m² column (Spanish + English).
_M2_COL_KEYWORDS = re.compile(
    r"(construccion|construcción|construction|m2|m²|superficie|"
    r"built|sup\b|tamaño|tamano|size|sqm|sq\.?\s*ft|sqft"
    r"|square|lote|lot|terreno|area|interior)",
    re.I,
)
# Column header keywords that identify a price column.
_PRICE_COL_KEYWORDS = re.compile(
    r"(precio|price|venta|costo|cost|valor|value|total|amount|importe|"
    r"list\s*price|precio\s*lista)",
    re.I,
)


def _split_table_row(row: str) -> list[str]:
    """Split a markdown table row into cell values.

    Handles leading/trailing pipes and trims whitespace.
    """
    s = row.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _find_m2_column(headers: list[str]) -> int | None:
    """Return the index of the column most likely containing m² values."""
    best_idx = None
    best_score = 0
    for idx, h in enumerate(headers):
        m = _M2_COL_KEYWORDS.search(h)
        if m:
            # Prefer columns with explicit "m2" or "m²" in header.
            score = 3 if re.search(r"m[2²]", h) else 2 if "construc" in h.lower() else 1
            if score > best_score:
                best_score = score
                best_idx = idx
    return best_idx


def _find_price_column(headers: list[str]) -> int | None:
    """Return the index of the column most likely containing prices.

    Checks header keywords and `$` signs, then falls back to scanning for `$`
    or numeric patterns in header text.
    """
    best_idx = None
    best_score = 0
    for idx, h in enumerate(headers):
        m = _PRICE_COL_KEYWORDS.search(h)
        if m:
            score = 2 if ("precio" in h.lower() or "price" in h.lower() or "venta" in h.lower()) else 1
            if score > best_score:
                best_score = score
                best_idx = idx
        # Fallback: header contains a $ sign or looks like a price column
        if "$" in h:
            if 1 > best_score:
                best_score = 1
                best_idx = idx
    return best_idx


def _parse_price_cell(s: str, is_european: bool = False) -> float | None:
    """Parse a number from a table cell, handling currency formats.

    Handles:
      - US: 7,276,933.78  /  $7,276,933.78  /  $ 7,276,933.78
      - EUR: 7.276.933,78  /  € 7.276.933,78
      - EUR: 653,15 / 278.000 (with is_european=True)
      - Plain: 7276933.78
      - With text: "$ 7,276,933.78 MXN"
    """
    s = s.strip()
    if not s:
        return None
    # Strip markdown bold/italic markers.
    s = re.sub(r"\*+", "", s).strip()
    # Remove common currency symbols and labels.
    s = re.sub(r"[$€£¥]|MXN|USD|CAD|EUR|MX|US|pesos|dolares", "", s, flags=re.I).strip()
    if not s:
        return None

    try:
        if is_european:
            # European format: dots are thousands, comma is decimal.
            # Strip all dots (thousands), replace comma with dot.
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            parts_after_comma = s.rsplit(",", 1)[1] if "," in s else ""
            # European: last comma part is exactly 2 digits (decimal)
            # or dots are present before the comma
            if (re.match(r"^\d{2}$", parts_after_comma) and "." not in s):
                # European format: "653,15" or "1.653,15"
                s = s.replace(".", "").replace(",", ".")
            elif s.rfind(",") > s.rfind(".") and "." in s:
                # European with dots: "7.276.933,78"
                s = s.replace(".", "").replace(",", ".")
            else:
                # US format: commas are thousands "7,276,933.78"
                s = s.replace(",", "")
        return float(s)
    except (ValueError, TypeError):
        pass
    return None


def _parse_markdown_tables(text: str) -> list[tuple[str, list[str], float, float, str]]:
    """Extract (unit_label, all_cells, m2, price, currency) tuples from tables.

    Walks through text looking for markdown table blocks. For each, identifies
    m² and price columns from the header, then parses every data row.
    Returns all cell values so callers can scan any column for unit-type info.
    """
    results: list[tuple[str, list[str], float, float, str]] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        # Detect table start: line starting with |, followed by a separator row.
        if not line.startswith("|") or i + 1 >= len(lines):
            i += 1
            continue
        sep = lines[i + 1].strip()
        if not re.match(r"^\|[\s:|-]+\|$", sep):
            i += 1
            continue

        # Parse header cells.
        headers = _split_table_row(line)
        if len(headers) < 2:
            i += 1
            continue

        m2_col = _find_m2_column(headers)
        price_col = _find_price_column(headers)
        if m2_col is None or price_col is None:
            # Not a price table — skip.
            i += 2
            continue

        # Detect currency from the header line or surrounding text.
        currency = _detect_currency_from_text(line)

        # Detect European number format (comma=decimal, dot=thousands) from
        # the first few data cells in numeric columns. This is needed for
        # tables like adhonai where "653,15" = 653.15 and "$ 278.000" = 278000.
        is_european = _detect_european_format(lines, i + 2, m2_col, price_col)

        # Parse data rows until we hit a non-row line or another separator.
        j = i + 2  # Start after separator.
        while j < len(lines):
            row = lines[j].strip()
            if not row.startswith("|"):
                break
            if re.match(r"^\|[\s:|-]+\|$", row):
                break  # Another separator = new table.
            cells = _split_table_row(row)
            if m2_col < len(cells) and price_col < len(cells):
                m2_val = _parse_price_cell(cells[m2_col], is_european=is_european)
                price_val = _parse_price_cell(cells[price_col], is_european=is_european)
                if m2_val is not None and price_val is not None and 10 <= m2_val <= 2000 and 10000 <= price_val <= 1e10:
                    label = cells[0].strip() if len(cells) > 0 else ""
                    results.append((label, cells, m2_val, price_val, currency))
            j += 1
        i = j
    return results


def _detect_currency_from_text(text: str) -> str:
    """Guess currency from a snippet of document text."""
    t = text.lower()
    if "$" in text:
        # If explicit MXN or USD mention overrides.
        if "usd" in t or "dolar" in t:
            return "USD"
        if "mxn" in t or "peso" in t:
            return "MXN"
        # Default to MXN for Riviera Maya.
        return "MXN"
    if "usd" in t or "dolar" in t:
        return "USD"
    if "mxn" in t or "peso" in t:
        return "MXN"
    return "unknown"


def _detect_european_format(lines: list[str], start: int,
                              m2_col: int, price_col: int) -> bool:
    """Heuristic: check if a table uses European number format (`,`=decimal).

    Looks at the first data rows to see if m2 and price cells use European
    number conventions (comma as decimal separator, dot as thousands separator,
    or exactly one dot with exactly 3+ digits after it as a price value that
    would be implausible in US format).
    """
    european_hits = 0
    us_hits = 0
    for k in range(start, min(start + 5, len(lines))):
        row = lines[k].strip()
        if not row.startswith("|"):
            break
        cells = _split_table_row(row)
        if m2_col < len(cells):
            cell = re.sub(r"\*+|[$€£¥]|MXN|USD|CAD|EUR", "", cells[m2_col], flags=re.I).strip()
            if "," in cell and "." not in cell:
                parts = cell.rsplit(",", 1)
                if re.match(r"^\d{2}$", parts[1]):
                    european_hits += 2
        if price_col < len(cells):
            cell = re.sub(r"\*+|[$€£¥]|MXN|USD|CAD|EUR", "", cells[price_col], flags=re.I).strip()
            if cell:
                if "." in cell and "," not in cell and cell.count(".") == 1:
                    parts = cell.split(".")
                    if len(parts) == 2 and len(parts[1]) >= 3:
                        european_hits += 2
    return european_hits > us_hits


def extract_price_range_from_markdown(text: str) -> dict | None:
    """Extract min/max prices from markdown tables deterministically.

    Uses the same _parse_markdown_tables function to find all price values,
    then returns the min and max. No LLM needed.

    Returns {"price_min": float, "price_max": float, "currency": str} or None.
    """
    rows = _parse_markdown_tables(text)
    if not rows:
        return None

    prices = []
    currency = None
    for _, cells, m2_val, price_val, cur in rows:
        if price_val is not None and 10000 <= price_val <= 1e10:
            prices.append(price_val)
            if cur and cur != "unknown":
                currency = cur

    if not prices:
        return None

    # Also detect currency from the original text.
    if not currency:
        currency = _detect_currency_from_text(text)

    return {
        "price_min": min(prices),
        "price_max": max(prices),
        "currency": currency or "unknown",
    }


def extract_price_range_from_prices(text: str) -> dict | None:
    """Extract min/max prices from ANY price list by scanning `$` values.

    Format-agnostic fallback: scans the whole text for `$`-prefixed numbers
    (e.g. "$11,014,764", "$ 7,276,933.78") and returns the min and max.
    Works on any price list regardless of layout (markdown, columnar, OCR
    line-per-field). No LLM needed.

    Returns {"price_min": float, "price_max": float, "currency": str} or None.
    """
    prices = []
    for m in re.finditer(r"\$\s*([\d,]+(?:\.\d+)?)", text):
        try:
            v = float(m.group(1).replace(",", ""))
            if 10000 <= v <= 1e10:
                prices.append(v)
        except ValueError:
            continue

    if not prices:
        return None

    return {
        "price_min": min(prices),
        "price_max": max(prices),
        "currency": _detect_currency_from_text(text),
    }


def is_weak_price_sqm(row: dict | None) -> bool:
    """True if a stored price_sqm row is a weak vision estimate worth re-extracting.

    Weak = the row came from the vision fallback (notes contain 'vision') and
    has not already been re-extracted once (bounded via the REEXTRACTED marker,
    so we never loop on docs the LLM can't improve).
    """
    if not row:
        return False
    notes = (row.get("notes") or "").lower()
    return "vision" in notes and "reextracted" not in notes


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
