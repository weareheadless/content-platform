# HANDOVER — Unify the update paths into one sync core

**Status:** Implemented (2026-08-10) — `mcp_server/sync.py` created; delivery added to the full-doc prompt; `smart_re_extract.py`, `scan_mcp_updates.py`, `extract_price_data.py` are thin triggers. `tests/test_sync.py` (18 tests) added. The historical suite had 193 passing tests; current verification uses `python -m unittest discover -s tests` (393 passing).
**Date:** 2026-08-10
**Goal:** Collapse the fragmented update paths (scanner / smart re-extract / extract_price_data / backfill) into **one shared extraction core** so they can't drift, and add **delivery** to that core. A fresh AI should be able to implement this spec top-to-bottom.

> **Pipeline boundary:** This document describes the new `/MCP` extraction
> pipeline. Its Webflow adapters and the separate legacy Qdrant pipeline are
> mapped in `/REAIupdate/PIPELINES.md`.

---

## 1. Why we're doing this

The catalog is kept fresh by several scripts that each carry their **own copy** of "what data is missing" and "how to store it". They have drifted and caused real bugs:

1. **Delivery is orphaned.** The MCP serves `developments.delivery` + `delivery_date`/`delivery_status`, but that value only ever comes from the **seed JSON** (`data/seed_index.json` → `seeds.py:38`). Neither the scanner nor the smart scan **extracts delivery from documents** (brochures/price lists usually state "entrega Q3 2027"). ~65 devs have no delivery and nothing fills it.
2. **Marker logic is inconsistent.** `smart_re_extract`/`extract_price_data` were fixed to only add `NO_PRICE_SIZE_DATA` when the source genuinely lacks price/size data (a transient LLM failure must NOT permanently skip a data-bearing doc). The scanner's `_update_price_sqm` was **not** given that fix.
3. **Duplicated gap-checks + store logic.** `smart_re_extract.py` and `extract_price_data.py` each define `_needs_price_range`, store-merge helpers, currency resolution, markers. They can (and did) diverge.
4. **Trigger ≠ logic.** There are 3+ ways to run extraction (event-driven scanner, gap-driven smart scan, bulk price script) that should all funnel through the same code.

The fix: **one core (`mcp_server/sync.py`) that owns "what's missing" + "how to fill it"**, and every existing script becomes a thin trigger over that core.

---

## 2. Current architecture (today, before the change)

### Shared extraction primitives (already unified — DO NOT duplicate these)

| Module | Function | Purpose |
|---|---|---|
| `mcp_server/price_sqm.py` | `extract_price_data(dev_name, price_list_path, extra_doc_paths)` | **THE** price extraction: ONE LLM call, `PRICE_DATA_PROMPT`, asks 3 questions (price_range + price_per_sqm + unit surface range). Returns `{price_range, currency, price_per_sqm, size_m2_min, size_m2_max, notes}` or None. |
| `mcp_server/price_sqm.py` | `_extract_price_sqm_with_fallback(...)` | Thin wrapper over `extract_price_data` (kept as the shared entry point for back-compat). |
| `mcp_server/price_sqm.py` | `_call_llm_json(prompt, max_tokens=4000)` | Text LLM call — streaming + `thinking` disabled (see §6). |
| `mcp_server/price_sqm.py` | `_reject_invented_psqm(result, text, extra_texts)` | Anti-hallucination guard: price/sqm values only kept if price+size markers exist in price list OR extra docs. Sets `NO_PRICE_SIZE_MARKER` in notes. |
| `mcp_server/price_sqm.py` | `_text_has_price_markers(text)`, `_text_has_size_markers(text)` | Deterministic detectors (used by guard + marker logic). |
| `mcp_server/price_sqm.py` | `resolve_currency(slug, file_id, llm_currency, pps)` | Reuses `extracted` currency; flags implausible magnitude. |
| `mcp_server/price_sqm.py` | `store_price_sqm(...)`, `is_weak_price_sqm(row)`, `capture_history(...)` | price_sqm write path + weak-estimate detection + history. |
| `mcp_server/extract_info.py` | `extract_document_info(dev_name, doc)` | Full-doc LLM: `price_range, currency, unit_types, amenities, region, description, confidence` + price_range fallbacks (markdown → `$`-scan → vision, gated on size markers). Stores via `store_extraction`. |
| `mcp_server/image_caption.py` | `caption_development_images(slug)` | Caption/classify images missing captions, **capped 8/dev** (`IMAGE_CAPTION_MAX`). |
| `mcp_server/db.py` | `update_development_delivery(slug, delivery_date, delivery_status)` | Writes delivery_date/status to the developments row. |
| `mcp_server/normalize.py` | `parse_delivery(raw) -> (delivery_date, delivery_status)` | Derives ISO date + status (`ready`/`under_construction`/`pre_sale`) from a raw delivery string like "may-2026" / "Inmediata". |

### The orchestration scripts (fragmented — each does its own gap-check/store)

| Script | Trigger | What it does today |
|---|---|---|
| `scripts/scan_mcp_updates.py` | **Event** — Drive changes (md5 diff) | `run_cycle()` → `seeds.seed_catalog()` + `process_new_files(dev)` (download/compress/OCR/classify images) + **Phase 2** `extract_document_info` on changed price_list/brochure + **Phase 3** `_update_price_sqm` + `recompute_delivery_statuses()` + `remove_stale_documents()`. |
| `scripts/smart_re_extract.py` | **Gap** — missing data | `smart_re_extract(dev_slug, dry_run)`: checks `_needs_price_range/_needs_price_sqm/_needs_amenities/_needs_description/_needs_image_caption` and fills via `_do_price_data` / `_do_llm_extraction` / `caption_development_images`. Has its own `_merge_price_range`, `_mark_no_price_range`, and NO_PRICE_SIZE marker logic. |
| `scripts/extract_price_data.py` | **Bulk** — price data | `process_dev(dev, force)`: its own `_needs_price_range`, calls `_extract_price_sqm_with_fallback` once, stores range + price/sqm, marker logic, history capture. |
| `scripts/backfill_price_sqm.py` | **Historical** | Uses `_extract_price_sqm_with_fallback` + store + history. |
| `scripts/crawl_basetotal_pdfs.py` | **Historical** | Uses `_extract_price_sqm_with_fallback`. |

### Data stores

- `extracted` (dev_slug, drive_file_id, doc_type, data, model) — serves price_range/currency/unit_types/amenities/description via `catalog._build_structured`.
- `price_sqm` (current state) + `price_sqm_history` (append-only, charts).
- `documents.caption` / `caption_category` — gallery captions.
- `developments` row — `delivery` (raw, from seed), `delivery_date`, `delivery_status`, `property_type`, `zone`, `marketer`, etc.

---

## 3. Target design

### New module: `mcp_server/sync.py`

Owns **everything** about "is this development complete, and if not, fill it". Single implementation, no duplication.

```python
def needs_price_range(slug, doc) -> bool      # moved from smart_re_extract (respects no_price_range marker)
def needs_price_sqm(slug, doc) -> bool        # moved (respects weak estimates + NO_PRICE_SIZE marker)
def needs_amenities(slug, doc) -> bool
def needs_description(slug, doc) -> bool
def needs_image_caption(doc) -> bool
def needs_delivery(dev) -> bool               # NEW: raw delivery missing OR parse_delivery yields nothing

def sync_development(dev, dry_run=False) -> dict:
    """Check EVERY field for one development and fill what's missing.
    Returns stats {price_range, price_sqm, amenities, description, delivery, captions}."""
    # 1. prices: one 3-question call → extracted + price_sqm (+ history on change)
    # 2. full doc: amenities/description/unit_types (+ delivery) → extracted
    # 3. delivery: from the full-doc result → developments.delivery + parse_delivery date/status
    # 4. captions: caption_development_images (capped 8/dev)

def sync_catalog(dev_slug=None, dry_run=False) -> dict:
    """Run sync_development over all devs (or one)."""

# Shared private helpers (MOVED here, single copy):
def _do_price_data(slug, dev, doc, text_path) -> None        # from smart_re_extract
def _merge_price_range(slug, doc, pr, currency) -> None
def _mark_no_price_range(slug, doc) -> None
def _do_llm_extraction(slug, dev, doc, text_path) -> None     # preserves price_range
def _apply_delivery(slug, dev, result) -> None                # NEW: write delivery back
```

### Every script becomes a thin trigger

| Script | After |
|---|---|
| `scripts/smart_re_extract.py` | CLI only: `--dev`/`--all`/`--dry-run` → calls `sync.sync_catalog(...)`. Delete its `_needs_*`, `_do_price_data`, `_do_llm_extraction`, `_merge_price_range`, `_mark_no_price_range`. |
| `scripts/scan_mcp_updates.py` | After `process_new_files(dev)` for a dev, call `sync.sync_development(dev)` (a Drive change now triggers a FULL sync, not just prices). `recompute_delivery_statuses` stays (it re-derives status from the raw column) but `sync` ALSO extracts delivery from docs. Align `_update_price_sqm` to `sync`'s marker logic (or delete it and let `sync` handle price/sqm). |
| `scripts/extract_price_data.py` | Keep `--force` semantics; body becomes `sync.sync_development(dev, force=...)` or a thin price-only pass over the same helpers. Delete its local `_needs_price_range`/store code. |
| `scripts/backfill_price_sqm.py`, `scripts/crawl_basetotal_pdfs.py` | Point at the shared core's price path (they already call `_extract_price_sqm_with_fallback`; keep them but they inherit fixes automatically). |

---

## 4. Delivery extraction (the new field)

### 4.1 Where it comes from

Add **delivery** to the full-doc extraction prompt in `mcp_server/extract_info.py` (`EXTRACT_PROMPT`):

```
- delivery: the delivery/completion date of the development if stated, as a
  SHORT raw string ("Inmediata", "Q3 2027", "dic-2026", "may-2026", "2027").
  If not stated, return null. Do NOT invent it.
```

Result schema gains `"delivery"`.

### 4.2 Write-back (`sync._apply_delivery`)

```python
def _apply_delivery(slug, dev, result):
    raw = (result.get("delivery") or "").strip()
    if not raw:
        return False
    current = dev.get("delivery") or ""
    if current.strip() and raw.lower() == current.strip().lower():
        return False                      # unchanged — no write
    db.update_development_delivery(slug, *normalize.parse_delivery(raw))  # date/status
    # also persist the RAW string on the developments row (upsert keeps `delivery`)
    # see §4.3
    return True
```

> Note: `db.update_development_delivery(slug, delivery_date, delivery_status)` only writes date/status. To persist the **raw** delivery string you'll need a small db helper (e.g. `db.set_development_delivery_raw(slug, raw)`) or extend the existing UPDATE.

### 4.3 Which document feeds it

- Prefer the **brochure** result (`extract_document_info` on a brochure doc) — brochures state delivery most often.
- Fall back to a **price_list** result.
- If the existing `developments.delivery` is already populated, **do not overwrite** a good value unless the new extraction is clearly non-empty and different (avoid churn). Keep it conservative: only set if currently empty, or if the raw seed value looks like junk.

### 4.4 `needs_delivery`

```python
def needs_delivery(dev) -> bool:
    raw = (dev.get("delivery") or "").strip()
    if raw:
        _, status = normalize.parse_delivery(raw)
        return False
    return True   # no raw delivery at all → try to extract it
```

---

## 5. Shared helpers to move (and the exact fix that must NOT be lost)

When moving `_do_price_data` into `sync.py`, preserve these behaviors **exactly** (they were hard-won this session):

1. **NO_PRICE_SIZE marker is conditional** — only add it when the source text genuinely lacks price OR size markers:
   ```python
   src_text = Path(text_path).read_text(encoding="utf-8", errors="ignore")
   has_p = price_sqm._text_has_price_markers(src_text)
   has_s = price_sqm._text_has_size_markers(src_text)
   if not (has_p and has_s):
       result["notes"] = (result.get("notes") or "") + f" | {price_sqm.NO_PRICE_SIZE_MARKER}"
   ```
   A doc that HAS data but got an empty LLM result is a **retryable failure**, not no-data. Never mark it.
2. **Weak vision estimates are re-extracted** — `needs_price_sqm` returns True when `price_sqm.is_weak_price_sqm(row)` (notes contain "vision", no "reextracted").
3. **Existing good values are never clobbered** — only store price_range/price_sqm if `needs_*` was True for that field. `_do_llm_extraction` must preserve an existing `price_range`/`currency` from the price path.
4. **`no_price_range` marker** — docs with no extractable range get `data["no_price_range"]=True` in `extracted` so they aren't re-attempted.
5. **Currency** — always `resolve_currency` before storing price_sqm.
6. **History** — capture `price_sqm_history` only when values changed (this lives in `extract_price_data.process_dev` and the scanner's `_update_price_sqm`; unify into the core so all paths historise identically).

---

## 6. Provider/config gotchas (a fresh AI WILL hit these)

- **Text model** (`deepseek-ai/DeepSeek-V4-Flash`, provider Entrim): must use **streaming** (`extractor.chat_completion`) + `extra_body={"thinking": {"type": "disabled"}}` (config `MCP_TEXT_DISABLE_THINKING`, default true). Without thinking-disable, responses take minutes, burn tokens on chain-of-thought, and hit `finish=length` with empty content. All text-LLM callers must pass this.
- **Vision model** (`Qwen/Qwen3.6-27B`): `thinking: disabled` does **NOT** work on it. Caption/classify calls need **`IMAGE_CAPTION_MAX_TOKENS=2000`** (config) — with 200 they hit `finish=length` with empty content (this is why captions were silently broken before). `caption_image` and `classify_image` in `image_caption.py` already use it — don't regress to 200.
- **Vision provider is expensive** — captions capped at `IMAGE_CAPTION_MAX=8` per dev.
- Shared chat helper: `mcp_server/extractor.py::chat_completion(messages, model, max_tokens, response_format, timeout, api_key, base_url, extra_body)` — returns `(content, finish_reason)` or `(None, None)`. Streaming fixes gateway 504s.
- The old validation command skipped `test_compare.py` and `test_search.py` because
  the MCP SDK was unavailable in that environment. Current validation uses the
  configured venv and `python -m unittest discover -s tests`; do not use the old
  pytest command as the source of current test status.

---

## 7. Test plan

1. **Unit tests** for the new `sync.py` helpers (mirror existing `tests/test_price_sqm.py` patterns — mock `_call_llm_json` / `extractor.chat_completion`):
   - `needs_delivery`: populated vs empty raw delivery.
   - `_apply_delivery`: sets date/status via `parse_delivery`; doesn't clobber unchanged values.
   - Marker logic: empty LLM result on a doc WITH price+size → NOT marked; doc WITHOUT → marked.
   - `_do_price_data`: fills only missing fields, preserves existing values, weak rows re-extracted.
2. **Integration (dry-run + real) on the 20 devs from the session** (`acacia, adhonai, aflora, agama, aldea-kalan, aldea-mayab, almenara, alux-33, amanatura, amaru, amare, angelique, antal, aruna, athara, atia, attha-holistika, atula, alto-mare, amour-by-giada`):
   - Before/after table for all fields incl. **delivery** (new column).
   - Confirm no behavior regression on prices/captions/descriptions.
   - Confirm devs with no seed delivery now get delivery extracted from docs (spot-check a brochure that states "entrega").
3. **Scanner path**: simulate a changed price list → `run_cycle` → confirm full sync runs and price/sqm history still captures on change; confirm a data-bearing doc is NOT marked NO_PRICE_SIZE on a transient failure.

---

## 8. Acceptance criteria

- [ ] `mcp_server/sync.py` exists; `smart_re_extract.py`, `scan_mcp_updates.py`, `extract_price_data.py` are thin triggers with **no** duplicated `_needs_*`/store logic.
- [ ] Delivery appears in the full-doc extraction prompt, and `sync_development` writes `developments.delivery` + `delivery_date`/`delivery_status` for devs that were missing it.
- [ ] A dev with a transient LLM failure on a data-bearing price list is **re-attempted** next run (not permanently marked).
- [ ] The scanner's price/sqm path uses the same marker/currency/history logic as the smart scan (no divergence).
- [ ] `smart_re_extract --all --dry-run` and the 20-dev real run produce the same price/caption/description fill results as before the refactor (plus new delivery fills).
- [x] Full suite passes: `/REAIupdate/reai-venv/bin/python -m unittest discover -s tests` (393 passing in the current verification).
- [ ] `get_development_data` / `compare_developments` MCP output shows delivery for a dev whose docs state it (e.g. one previously missing it).

---

## 9. Rollout

1. Create `mcp_server/sync.py` + move helpers (no behavior change yet — pure refactor). Run suite.
2. Add delivery to `extract_info.EXTRACT_PROMPT` + `_apply_delivery` + `needs_delivery`. Run suite + dry-run on 20 devs.
3. Rewire `smart_re_extract.py` to `sync.sync_catalog`. Run suite + dry-run.
4. Rewire `scan_mcp_updates.py` (call `sync_development` after ingest; align `_update_price_sqm` or fold it in). Run suite.
5. Rewire `extract_price_data.py`. Run suite.
6. Real run on 20 devs; verify before/after incl. delivery; spot-check MCP output.
7. Update `ARCHITECTURE.md` with the unified picture.

---

## 10. Reference facts (from this session, 2026-08-10)

- MCP serves price_range/unit_types/amenities/description from the **`extracted`** table (`catalog._build_structured`, prefers most-recently-modified priced price_list); delivery from **`developments.delivery`** (+ derived date/status).
- `developments.delivery` raw is set ONLY by `seeds.seed_catalog` from `seed_index.json` (634/699 populated). Neither the scanner nor smart scan extracts it today.
- 20-dev comprehensive run results (baseline to compare against after refactor): +6 price_range, +5 price_sqm, +3 amenities, +10 descriptions, +120 captions, 5 weak estimates healed. Captions were 0 before the `IMAGE_CAPTION_MAX_TOKENS` fix.
- Known honest gaps: flattened-table price lists the LLM can't parse (price↔size not linked — e.g. akasha-pdc, alux-33, babel-esp) retry each run (~1s, cheap) — acceptable, do NOT mark them no-data.
