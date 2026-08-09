# Casamigo MCP — Handover: price/sqm extraction with vision models

> **Date:** 2026-08-09  
> **Audience:** Next AI agent continuing this project  
> **Location:** `/MCP`  
> **Read first:** `HANDOVER.md`, `ARCHITECTURE.md`, `NORMALIZATION.md`, `HANDOVER_WAL_BUG.md`

---

## 1. Quick status

**All 126 tests pass.** The main extraction pipeline (price ranges, descriptions, amenities, images, captions) works at ~95% coverage. The catalog has **6980 documents** across **371 developments**.

**The open problem:** price/sqm extraction from table-heavy price list PDFs. ~30% of devs have inline m² in the OCR text (those work). ~70% have complex table layouts (OCR flattens columns → values are on separate lines → text models can't reconstruct which number is a price vs a size).

---

## 2. The price/sqm system as it stands

### Architecture (three tiers)

| Tier | Method | Coverage | Notes |
|---|---|---|---|
| **1** | LLM on price list text (deepseek-v4-flash) | ~30% of devs | Works when m² are inline in text. Fails with `finish=length` on table-heavy docs (OCR flattens columns to separate lines). |
| **2** | Cross-doc mapping (sizes from brochure/specs + prices from price list, then combined) | ~0% | Same LLM failure — deepseek can't process either doc type's table content. |
| **3** | Deterministic regex fallback (house-row pattern) | Palmara only | Overfitted to one OCR layout (vertical column-per-line). Not generalized. |

### The core problem: deepseek-v4-flash + JSON mode + table text = always empty

The text model `deepseek/deepseek-v4-flash` (config `LLM_TEXT_MODEL`) consistently returns `finish=length, len=0` when given:
- OCR text where table columns are on separate lines (Palmara: "A\n203.73\n...\n7,276,934")
- A JSON schema with keys to fill

This happens regardless of prompt shape (tried 3 variants). `extract_info` has the same LLM failure but survives via deterministic fallbacks.

### What was tried for the vision approach

The **vision model (qwen3.7-plus, config `OCR_VISION_MODEL`)** already reads every PDF page during the Zerox OCR pipeline. We tested feeding the rendered JPEG directly to it:

| Test | Result |
|---|---|
| "Describe this image" `max_tokens=1000` | ✅ `finish=stop` — "The image displays a real estate availability and pricing table for Palmara Residencial, listing house number, model, square footage, description, and sale price for six available properties." |
| "Extract rows with price and m² as JSON" `max_tokens=500` | ❌ `finish=length` — empty output |
| The same extraction task `max_tokens=1000` | ❌ `finish=length` — empty output |
| "List every row as text like 'A: 203.73m2 = 7,276,934 MXN'" `max_tokens=500` | ❌ `finish=length` — empty output |

**The vision model can *see* the table but cannot *extract* structured data from it** in JSON mode. The theory is that qwen3.7-plus is running out of reasoning tokens trying to read the table → plan the extraction → format JSON, and silently producing nothing. The simple "describe" succeeds because it requires minimal reasoning.

### Where the opportunity is

1. **`_zerox_ocr_page` (extractor.py, line 67)** already sends rendered PDF pages to qwen3.7-plus with a prompt that says "transcribe tables as markdown tables preserving columns." The **OCR text is already better than fitz** for these docs. Check: is the OCR text actually being used? The fallback only fires when `fitz` text is sparse — but many PDFs HAVE a text layer (numbers are extractable), just the columns are on separate lines. The OCR output (which sees the visual layout) might preserve the table structure better.

2. **The OCR vision prompt** asks for markdown tables. If the OCR output for these docs is actually a valid markdown table, the current price/sqm tier-1 already reads that text (it reads `text_path` which could be OCR output). So the question is: **are the palmara/olaya OCR texts markdown tables?** If yes, the regex could parse those markdown tables generically.

3. **The Zerox prompt could be modified** to also compute/emit price/sqm data in its table transcription, so the price_sqm pipeline never needs a second vision call. But this merges concerns.

### Key files to understand

- `mcp_server/price_sqm.py` — all three tiers of price/sqm extraction
- `mcp_server/extractor.py` — `_render_pages_to_images`, `_zerox_ocr_page`, `extract_text_zerox`
- `mcp_server/config.py` — `LLM_TEXT_MODEL=deepseek/deepseek-v4-flash`, `OCR_VISION_MODEL=qwen/qwen3.7-plus`
- `mcp_server/extract_info.py` — main doc extraction (prices, amenities, descriptions). Its `_call_llm_json` is better than price_sqm's at handling deepseek failures (it logs, retries, and repairs JSON — price_sqm now matches this pattern). Its keyword fallback is the model for how price_sqm should handle failures.

### Recommended next steps

1. **Check the OCR text for these problematic docs** — run `extract_text_zerox` on Palmara's price list PDF and see if the output is a clean markdown table. If yes, the price/sqm pipeline can parse markdown tables deterministically (no LLM needed for that case).
2. **If the OCR text is also flat** (same issue as fitz), try increasing `max_tokens` on the vision call to 4000+ for the extraction task, or try `response_format={'type': 'text'}` instead of `json_object` and parse the natural-language output with a second cheap LLM call.
3. **The zerox prompt already asks for markdown tables** — you could extend it to also ask for price/sqm computation, storing the result directly in the price_sqm table as part of the OCR pipeline. This avoids a second vision call.
4. **Investigate whether OpenRouter is silently rate-limiting or truncating these specific calls** — the pattern `finish=length, len=0` across 3 different models (deepseek, qwen text, qwen vision) on the same content is suspicious and could be an infrastructure issue (provider returns empty before model produces tokens).

### Tests

- `tests/test_price_sqm.py` — 8 new tests covering: normalize_unit_type, combine_price_sqm, extract_price_sqm_improved (mocked), tier-1-succeeds-without-tier2, and all original tests.
- Run: `cd /MCP && /REAIupdate/reai-venv/bin/python -m unittest discover -s tests`