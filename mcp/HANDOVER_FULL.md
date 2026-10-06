# Casamigo MCP — Full Handover

> **Date:** 2026-08-09  
> **Audience:** Next AI agent continuing this project  
> **Location:** `/MCP`  
> **Read first:** `HANDOVER.md`, `ARCHITECTURE.md`, `NORMALIZATION.md`
>
> **Historical snapshot:** For the current `/MCP` versus legacy Qdrant boundary,
> read `/REAIupdate/PIPELINES.md` first. This file is extraction history, not a
> Webflow publication guide.

---

## 1. Quick Overview

The MCP (Model Context Protocol) server is a catalog of ~371 real estate developments in the Riviera Maya, with **8,456 documents** across **2 providers** (OpenRouter + Entrim). It crawls Google Drive folders, classifies documents, extracts text (OCR via vision model), extracts structured data (price ranges, amenities, descriptions), computes price/sqm, captions images, and serves everything via an MCP API.

**Historical test snapshot:** 126 tests passed. Current verification uses
`cd /MCP && /REAIupdate/reai-venv/bin/python -m unittest discover -s tests`;
the current suite has 393 passing tests.

---

## 2. Architecture

### Data flow

```
Drive folder → classify → download → compress → extract text (fitz/OCR) → extract_info (LLM) → price_sqm → store in DB
                                                                                → image_caption → store caption
```

### Key files

| File | Purpose |
|---|---|
| `mcp_server/config.py` | Central config — providers, models, paths, limits |
| `mcp_server/db.py` | SQLite schema + CRUD |
| `mcp_server/drive.py` | Google Drive API wrapper |
| `mcp_server/classifier.py` | Keyword-based document classification + budget selection |
| `mcp_server/extractor.py` | PDF text extraction (fitz + Zerox OCR) + `ask_vision` helper |
| `mcp_server/extract_info.py` | Structured extraction: price_range, amenities, description |
| `mcp_server/price_sqm.py` | Price/sqm extraction (4-tier fallback chain) |
| `mcp_server/image_caption.py` | Image captioning + category tagging |
| `mcp_server/server.py` | MCP server (FastMCP) |
| `mcp_server/catalog.py` | Dev catalog query builder |
| `scripts/crawl_basetotal_pdfs.py` | Initial crawl |
| `scripts/scan_mcp_updates.py` | Incremental update daemon (PM2) |
| `scripts/smart_re_extract.py` | **Smart re-extraction — only fills missing data** |

---

## 3. Provider Setup (NEW)

Two API providers are supported, configured in `mcp_server/config.py`:

| Provider | Base URL | Vision Model | Text Model |
|---|---|---|---|
| **OpenRouter** (default) | `https://openrouter.ai/api/v1` | `qwen/qwen3.7-plus` | `deepseek/deepseek-v4-flash` |
| **Entrim** | `https://api.entrim.ai/v1` | `Qwen/Qwen3.6-27B` | `deepseek-ai/DeepSeek-V4-Flash` |

Switch via env vars:
```
MCP_VISION_PROVIDER=entrim   # Use Entrim for vision (OCR, price_range, captions)
MCP_TEXT_PROVIDER=entrim     # Use Entrim for text (deepseek extractions)
```

Keys (in `/MCP/.env`):
- `OPENROUTER_API_KEY` (existing)
- `ENTRIM_API_KEY` (new — set in `/MCP/.env`)

---

## 4. Extraction Pipeline

### 4.1 Text Extraction (`extractor.py`)

For PDFs:
1. **fitz** (PyMuPDF) — free text layer. Used for brochures/specs with text.
2. **Zerox OCR** (vision model) — used when fitz is sparse (< 1000 chars) **or** for `price_list` docs (forced OCR).

The `extract_text(pdf_path, doc_type)` function accepts `doc_type`. When `doc_type="price_list"`, fitz is skipped entirely and OCR is always used (table column structure is preserved as markdown tables).

### 4.2 Price Range Extraction (`extract_info.py`)

The `extract_document_info()` function now has a **3-tier fallback chain**:

1. **deepseek** on text (original — works for ~15% of docs)
2. **Markdown table parser** (instant, no API cost) — extracts min/max prices from OCR markdown tables via `extract_price_range_from_markdown()` in `price_sqm.py`
3. **Vision model** (`ask_vision`) — renders PDF pages 1-5, asks "what's the cheapest and most expensive unit price?" on each page, aggregates global min/max. **~80% success rate on real price lists.**

### 4.3 Price/Sqm Extraction (`price_sqm.py`)

5-tier fallback chain via `_extract_price_sqm_with_fallback()`:

1. **Tier 1**: deepseek on price list text (computes price/m² when both price and size are present)
2. **Tier 2**: Cross-doc mapping — sizes from brochures + prices from price list → combine
3. **Tier 3a**: Deterministic markdown table parser (parses OCR markdown tables, scans all cells for unit type info)
4. **Tier 3b**: Regex fallback for structured house-row tables
5. **Tier 4**: Vision model — renders PDF, asks "sample a few units, give price/m² per type"

### 4.4 Image Captioning (`image_caption.py`)

Uses vision model to caption each image with a short description + category (interior/exterior/amenity/floor_plan/render/other). Capped at `IMAGE_CAPTION_MAX=8` images per dev. Current coverage: **246/4,861** images captioned (across 31 devs).

### 4.5 Smart Re-Extraction (`scripts/smart_re_extract.py`)

The `smart_re_extract.py` script only fills missing data — no wasted API calls:

```bash
# Dry-run: see what's missing
python scripts/smart_re_extract.py --all --dry-run

# Fill missing price_range + price/sqm on one dev
python scripts/smart_re_extract.py --dev olaya

# Fill missing price_range + price/sqm + image captions
python scripts/smart_re_extract.py --dev olaya --caption

# Full re-extraction (adds deepseek for amenities/description)
python scripts/smart_re_extract.py --dev olaya --full --caption

# Run on all devs (Entrim provider)
MCP_VISION_PROVIDER=entrim MCP_TEXT_PROVIDER=entrim python scripts/smart_re_extract.py --all --caption
```

---

## 5. Current Coverage (as of 2026-08-09)

### Documents

| Type | Count |
|---|---|
| Total documents | 8,456 |
| Price lists | 383 |
| Brochures | 527 |
| Images | 4,861 (246 captioned) |
| Extractions stored | 1,355 |

### Price Range (among 320 crawled devs)

| Status | Count | % |
|---|---|---|
| With price_range | 85 | 26% |
| Missing | 235 | 74% |

### Price/Sqm

| Status | Count | % |
|---|---|---|
| With price/sqm | 32 | 8% |
| Missing | 351 | 92% |

### Image Captions

| Status | Count |
|---|---|
| Total images | 4,861 |
| With captions | 246 (31 devs) |
| Missing | 4,615 |

### Key Finding

The vision model (`ask_vision`) can answer simple questions about price lists with **~80% success rate** when given enough tokens (2000+) and multiple pages (up to 5). The old `finish=length` empty response problem was caused by insufficient `max_tokens` — the model needed more tokens to read the table and answer. **Always use max_tokens=2000+ for vision questions.**

---

## 6. Known Issues & Next Steps

### 6.1 Image Selection (IMPORTANT)

There is **NO LLM-based image selection**. The current system just takes the first 12 images from the Drive folder. There should be an LLM step that:
- Reviews filenames/folders
- Selects the best images: renders, showroom photos, actual unit photos
- Tags construction progress images with timestamps
- Rejects irrelevant images (documents, logos, blurry photos)

**Reference:** Check `/REAIupdate/pipeline/image_processor.py` for an existing system that does this — it has:
- `GOLD_MINE_KEYWORDS` ("showroom", "model", "prototipo", "furnished")
- `LOW_PRIORITY_FOLDER_KEYWORDS` ("lifestyle", "gallery", "details")
- `categorize_drive_files()` — builds a balanced gallery by category
- Priority scoring (3=High, 2=Medium, 1=Low)
- `is_gallery_material` LLM check

The MCP should integrate similar logic into `classifier.py`'s `select_files_for_download()`.

### 6.2 Document Classification Gap

The classifier is **keyword-only** (no LLM). Some files are misclassified:
- "FINANCING PROGRAM" tagged as `price_list` instead of `financing_plan`
- Availability maps sometimes tagged as `other`

The `financing` keyword was recently added to `PRICE_LIST_KEYWORDS` — hasn't been re-crawled yet. A full re-crawl would fix the DB.

### 6.3 Price Range on Fitz-Only PDFs

The vision model works on ANY PDF (including fitz-only), but each page costs ~$0.001. For the 237 fitz-only price lists, the vision fallback fills price_range but takes ~1-2 min per dev due to multi-page iteration.

### 6.4 Image Captioning Scale

4,615 images need captions. At ~$0.001 per image (vision model), that's ~$4.60 total. The bottleneck is rate — it takes ~5-10 seconds per image. The `smart_re_extract.py --caption` flag handles this but needs to be run in the background.

---

## 7. How to Run Common Tasks

```bash
# 1. Check what's missing
python scripts/smart_re_extract.py --all --dry-run

# 2. Fill a single dev's price_range + price/sqm
python scripts/smart_re_extract.py --dev olaya

# 3. Fill a single dev + captions
python scripts/smart_re_extract.py --dev olaya --caption

# 4. Batch of 10 devs (shell loop)
for dev in dev1 dev2 dev3; do
  python scripts/smart_re_extract.py --dev "$dev"
done

# 5. Full backfill (all devs, background)
nohup python scripts/smart_re_extract.py --all --caption &

# 6. Use Entrim instead of OpenRouter
MCP_VISION_PROVIDER=entrim MCP_TEXT_PROVIDER=entrim python scripts/smart_re_extract.py --dev olaya

# 7. Re-OCR price lists (to get markdown tables for fitz-only PDFs)
python scripts/re_ocr_price_lists.py --limit 50

# 8. Run tests
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests
```

---

## 8. Key Config Values

| Config | Default | Env Var |
|---|---|---|
| Vision provider | openrouter | `MCP_VISION_PROVIDER` |
| Text provider | openrouter | `MCP_TEXT_PROVIDER` |
| Vision model (OpenRouter) | qwen/qwen3.7-plus | `MCP_OCR_VISION_MODEL` |
| Vision model (Entrim) | Qwen/Qwen3.6-27B | `MCP_OCR_VISION_MODEL` |
| Text model | deepseek/deepseek-v4-flash | `MCP_LLM_TEXT_MODEL` |
| OCR max tokens | 2048 | `MCP_OCR_MAX_TOKENS` |
| Price list OCR tokens | 4096 | `MCP_PRICELIST_OCR_TOKENS` |
| Vision max tokens | 2000 | (hardcoded in `ask_vision`) |
| Max pages per vision call | 5 | (hardcoded in `ask_vision`) |
| Images per dev | 12 | `MCP_MAX_IMAGES_PER_DEV` |
| Captions per dev | 8 | `MCP_IMAGE_CAPTION_MAX` |
| Docs per dev | 20 | `MCP_MAX_FILES_PER_DEV` |
