# MCP Deepseek Handover

> Date: 2026-08-10
> Location: `/MCP`

## 1. What this project is

This repository is a standalone MCP catalog for BaseTotal Riviera Maya developments. It crawls Google Drive folders, classifies documents, extracts text, runs structured extraction, and exposes the result via an MCP server.

The core extraction path is:
- download key documents
- extract text from PDFs
- run `deepseek` for structured extraction
- store results in SQLite
- serve metadata + signed doc links through MCP tools

## 2. Deepseek usage

The project uses `deepseek` as the primary text extraction model for structured data.

### Providers
- `OpenRouter` default text model: `deepseek/deepseek-v4-flash`
- `Entrim` alternate text model: `deepseek-ai/DeepSeek-V4-Flash`

Config is in `mcp_server/config.py`:
- `MCP_TEXT_PROVIDER` chooses provider
- `MCP_VISION_PROVIDER` chooses vision provider
- `LLM_TEXT_MODEL` defaults to `deepseek/deepseek-v4-flash`

### Main extraction engine
- `mcp_server/extract_info.py` contains the `deepseek` prompt and extraction logic
- It extracts:
  - `price_range`
  - `currency`
  - `unit_types`
  - `amenities`
  - `region`
  - `description`
  - `confidence`

### Robustness and fallback
- If `deepseek` truncates JSON, the code retries with a larger token budget
- If the returned JSON is incomplete, it repairs the output if possible
- If `amenities` are missing, a deterministic keyword fallback fills them
- For `price_list` docs, missing `price_range` triggers:
  1. markdown table parsing
  2. vision model fallback via `_vision_price_range`

## 3. Operational scripts

### `scripts/smart_re_extract.py`
This is the main gap-filling script for deepseek-based extraction:
- `--dev <slug>`: process a single development
- `--all`: process all developments
- `--dry-run`: show missing data without calling APIs
- `--full`: re-run deepseek for amenities/description
- `--caption`: caption missing images

### `scripts/extract_basetotal_text.py`
Runs the cheap LLM extraction pipeline over primary documents.

## 4. Key files

- `mcp_server/config.py`: provider routing, model config, token limits
- `mcp_server/extract_info.py`: deepseek JSON prompt and extraction handling
- `mcp_server/extractor.py`: text extraction and OCR support
- `mcp_server/price_sqm.py`: price/sqm fallback chain
- `scripts/smart_re_extract.py`: smart re-extraction wrapper
- `README.md`: setup and runner documentation
- `HANDOVER.md`: main existing handover file
- `HANDOVER_FULL.md`: expanded handover and current coverage

## 5. How to run

```bash
cd /MCP
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests
python scripts/smart_re_extract.py --all --dry-run
python scripts/smart_re_extract.py --dev <slug> --full
python scripts/smart_re_extract.py --all --full --caption
```

## 6. Important note

The pipeline is built to use `deepseek` where available, and the code already includes fallbacks to make deepseek usage reliable for structured extraction.

## 7. Token config fix (2026-08-10) — "files rejected"

**Symptom:** Some extractions were being rejected with `finish_reason='length'`
(empty/truncated output) — the model burned its output budget and produced no
usable JSON.

**Root cause (two regressions in the uncommitted provider-switch work):**
1. `_amenity_aware_text()` was changed to return the **full document text**
   (the 4000-char prefix+amenity-window cap was deleted). Full multi-MB OCR
   text made deepseek spend its budget reasoning over garbled noise →
   `finish=length` → empty output. The committed code's comment warned about
   exactly this.
2. `config.LLM_MAX_TOKENS` was defined but **never wired** — `_call_llm_json`
   hardcoded `max_tokens=2000` and only retried once at 2x.
3. Provider routing now defaults to **Entrim** (`MCP_TEXT_PROVIDER=entrim`,
   `TEXT_MODEL_ACTUAL=deepseek-ai/DeepSeek-V4-Flash`). Entrim's `finish_reason`
   semantics can differ, so the escalation ladder matters more.

**Fix applied:**
- `mcp_server/config.py`
  - `LLM_MAX_TOKENS` default raised `1200 → 2000` (the proven value).
  - New `LLM_MAX_INPUT_CHARS` (default `4000`) — tunable input cap.
- `mcp_server/extract_info.py`
  - `_call_llm_json` now derives its budget floor from **`config.LLM_MAX_TOKENS`**
    and retries at **1x → 2x → 4x** on `finish=length` (was 1x → 2x).
  - `_amenity_aware_text()` restored: doc prefix (1500 chars) + windows around
    amenity keywords, capped at `config.LLM_MAX_INPUT_CHARS`. This captures
    late-section amenities without feeding whole garbled docs to the model.
- `tests/test_extract_info.py` (new, 7 tests) — guards:
  - input is bounded to `LLM_MAX_INPUT_CHARS`,
  - prefix always present,
  - late amenity section captured via keyword-window logic,
  - output budget escalates 1x/2x/4x on `finish=length`,
  - repeated truncation returns `None` (no garbage repair),
  - empty `TEXT_API_KEY` → skip.

**Test suite: 165 tests pass** (158 + 7 new).

**Tuning:** If a doc's real content lives beyond 4000 chars, raise
`MCP_LLM_MAX_INPUT_CHARS` (e.g. `8000`) — the retry ladder absorbs cost; the
cap exists to stop token-budget burn on garbled OCR.
