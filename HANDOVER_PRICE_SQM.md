# Casamigo MCP — Handover: price/sqm extraction

> **Date:** 2026-08-09  
> **Audience:** Next AI agent continuing this project  
> **Location:** `/MCP`  
> **Read first:** `HANDOVER.md`, `ARCHITECTURE.md`, `NORMALIZATION.md`, `HANDOVER_WAL_BUG.md`

---

## 1. Quick status

**All 126 tests pass.** The main extraction pipeline (price ranges, descriptions, amenities, images, captions) works at ~95% coverage. The catalog has **6980 documents** across **371 developments**.

**Price/sqm extraction is now working** for both test cases (Palmara + Olaya) via the new Tier 3a markdown table parser. The key insight was that the Zerox OCR pipeline already produces markdown tables from price list PDFs — we just needed to force OCR on all price_list docs (instead of stopping at fitz) and parse the tables deterministically.

---

## 2. The price/sqm system

### Architecture (four tiers)

| Tier | Method | Coverage | Notes |
|---|---|---|---|
| **1** | LLM on price list text (deepseek-v4-flash) | ~30% of devs | Works when m² are inline in text. Fails with `finish=length` on table-heavy docs. |
| **2** | Cross-doc mapping (sizes from brochure/specs + prices from price list, then combined) | ~0% | Same LLM failure. |
| **3a** | **Deterministic markdown table parser** (NEW) | **Palmara ✅ Olaya ✅** | Parses Zerox OCR markdown tables — no LLM needed. Scans all cells for unit type info (bedroom count, typology). Falls back to size-based heuristic (m² < 35 → studio, 35-55 → 1_bed, 55-90 → 2_bed, etc.). |
| **3b** | Deterministic regex fallback (house-row pattern) | Palmara only | Overfitted to one OCR layout. Kept as last resort. |

### How it works

1. **Force OCR on price_list PDFs** — `extract_text()` now accepts `doc_type`. When `doc_type="price_list"`, fitz extraction is skipped entirely and the Zerox vision model (qwen3.7-plus) is always called. This ensures table column structure is preserved as markdown tables.

2. **Higher token budget for price lists** — `OCR_PRICELIST_MAX_TOKENS = 4096` (vs `OCR_MAX_TOKENS = 2048` for normal docs). Price list pages have dense tables that need more tokens to transcribe fully.

3. **Dedicated price list OCR prompt** — The Zerox prompt for price lists is more focused: "This page contains unit prices, sizes (m²), and availability" with explicit instructions to preserve columns.

4. **Markdown table parser** — `_parse_markdown_tables()` walks through OCR text looking for markdown table blocks. For each table, it identifies the m² column (by header keywords like "Construcción m2", "M2 interior") and the price column (by "Precio de Venta", "LISTA DE PRECIOS", etc.). It then extracts every data row, computing price/m².

5. **Unit type detection** — Scans ALL cells in each row for bedroom info ("1 Recámara" → `1_bed`, "2 Recámaras" → `2_bed`). Falls back to size-based heuristic when no bedroom text is found.

### Test results

| Development | Price List | Rows Parsed | Unit Types | Price/m² Range |
|---|---|---|---|---|
| **Palmara** | `2. DISPONIBILIDAD PALMARA.pdf` | 6 | villa | ~35,500-39,100 MXN/m² |
| **Olaya** | `PRECIOS & DISPONIBILIDAD.pdf` | 20 | 1_bed, 2_bed | ~105,000-128,000 MXN/m² |

### Key files

- `mcp_server/price_sqm.py` — all four tiers of price/sqm extraction. Key functions:
  - `_parse_markdown_tables()` — markdown table parser
  - `_fallback_via_markdown_table()` — Tier 3a entry point
  - `_extract_price_sqm_with_fallback()` — orchestrates all tiers
  - `_normalize_unit_type()` — maps "1 Recámara" → `1_bed`, etc.
  - `_parse_price_cell()` — parses currency-formatted numbers
- `mcp_server/extractor.py` — `extract_text()` now accepts `doc_type`; `_zerox_ocr_page()` accepts `max_tokens` and `is_price_list`
- `mcp_server/config.py` — `OCR_PRICELIST_MAX_TOKENS = 4096`
- `scripts/crawl_basetotal_pdfs.py` — passes `doc_type` to `extract_text()`
- `scripts/scan_mcp_updates.py` — passes `doc_type` to `extract_text()`
- `scripts/re_extract_text.py` — passes `doc_type` to `extract_text()`

### Re-extracting existing price lists

To re-extract a development's price lists with the new forced-OCR pipeline:

```bash
cd /MCP && /REAIupdate/reai-venv/bin/python scripts/re_extract_text.py --dev olaya --force
```

This re-runs text extraction (with OCR for price_list docs) and re-runs LLM structured extraction. The `--force` flag re-extracts even docs that already have text.

### Tests

- `tests/test_price_sqm.py` — 8 tests covering: normalize_unit_type, combine_price_sqm, extract_price_sqm_improved (mocked), tier-1-succeeds-without-tier2, and all original tests.
- Run: `cd /MCP && /REAIupdate/reai-venv/bin/python -m unittest discover -s tests`