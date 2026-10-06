# Casamigo MCP — Handover

> **Date:** 2026-08-04
> **Audience:** Next AI agent continuing this project
> **Location:** `/MCP`
> **Read first:** `PROJECT_STATUS.md`, `ARCHITECTURE.md`, `NORMALIZATION.md`, `PHASES.md`
> **Pipeline boundary:** Read [`../REAIupdate/PIPELINES.md`](../REAIupdate/PIPELINES.md)
> before touching Webflow; the legacy Qdrant sync is a separate pipeline.

---

## 1. What this project is

A self-contained backend that crawls BaseTotal Google Drive folders, classifies
and downloads documents (brochures, price lists, availability maps, ...),
extracts text cheaply (PyMuPDF + Zerox OCR fallback), compresses everything
(PDF → Ghostscript, images → WebP), and exposes the data through an **MCP
server** so an LLM can answer real-estate queries.

**Core value:** The LLM gets structured metadata + signed PDF links, never the
PDF content itself. Every data request captures a lead (email), and users can
request a callback.

---

## 2. Current state (measured 2026-08-04)

| Metric | Value |
|---|---|
| Developments seeded | **698** |
| Developments with Drive folder | **613** |
| Developments attempted (crawl_state) | **196** |
| Developments with documents (crawled) | **103** |
| Documents cataloged | **1905** |
| Structured extractions | **~320** |
| Valid developments (location+price+amenities) | **93** |
| Leads captured | ~20 |

**MCP server is LIVE and tested** in VS Code Copilot Chat. All tools work:
`search_developments`, `compare_developments`, `get_development_data`,
`request_callback`.

### Batch crawl results (this session, 10 new devs)

| Dev | Docs | Valid | Notes |
|---|---|---|---|
| amistad | 12 | ❌ | only `other` images, no key docs |
| amour-by-giada | 20 | ✅ | price 117k USD, 7 amenities, Aldea Zama |
| anah-baha-prncipe | 0 | ❌ | empty Drive folder |
| anah-village | 0 | ❌ | empty Drive folder |
| andalucia-condo | 18 | ✅ | price 2.15-3.3M MXN, 3 amenities |
| angelique | 20 | ✅ | price 3.2-5.8M MXN, 9 amenities |
| antal | 20 | ✅ | no price, 4 amenities, Region 12 |
| ardeh | 18 | ❌ | brochures are marketing-only text (amenities in images) |
| areia-tulum | 15 | ❌ | only availability maps + images, no key docs |
| arhat | 19 | ✅ | no price, 6 amenities, Region 15 |

### Batch 6 (this session, 20 new devs → 6 with content)

| Dev | Docs | Valid | Notes |
|---|---|---|---|
| aurea | 20 | ✅ | studios, no price, 1 amenity, low conf |
| atula | 1 | ❌ | only 1 doc, no extractable content |
| atia-essence | 20 | ✅ | 4-bed villas, 9.5M MXN, La Veleta |
| atia | 20 | ✅ | 3-bed villas, 6.9M MXN, Región 15 |
| athara | 20 | ✅ | 1-3 bed + penthouse, 255-295k USD, 7 amenities |
| aruna | 20 | ✅ | studios-3 bed, 3.15M MXN, 5 amenities |

**Batch 6: 5/6 content devs valid (83%).** 14/20 devs had empty Drive folders.
Currency detection consistent (athara=USD apartments, atia/aruna=MXN villas/condos).
Valid count went 32 → 37.

### Batch 7 (this session, 20 new devs → 8 with content)

| Dev | Docs | Valid | Notes |
|---|---|---|---|
| belehu | 20 | ✅ | 3-4.7M MXN, 7 amenities, Centro |
| bardo-residences | 15 | ❌ | only master plan + floor plans + images, no key docs |
| baluum | 20 | ✅ | no price, 12 amenities |
| baktun | 2 | ❌ | only 2 images (maps), no content |
| bakaba | 20 | ✅ | 3.69M MXN, 9 amenities, Playacar |
| baikal | 2 | ❌ | only videos (MP4), no text |
| babel | 20 | ✅ | 3.6-10M MXN, 4 amenities, Aldea Zama |
| baay | 20 | ✅ | 115-460k USD, 11 amenities |

**Batch 7: 5/8 content devs valid (63%).** 12/20 devs had empty Drive folders.
The 3 invalid content devs are genuine rejections (no brochure/price_list — only
maps, images, or videos). Valid count went 37 → 42.

### Batch 8 (this session, 20 new devs → 9 with content)

| Dev | Docs | Valid | Notes |
|---|---|---|---|
| cardinal-tulum | 20 | ✅ | 14.4-15.2M MXN, 3&4-bed villas |
| canopia-villa | 1 | ✅ | 4-bed villas, 3 amenities |
| calakmul | 1 | ❌ | only 1 doc, no extractable content |
| buongiorno | 20 | ❌ | price_list is a furniture quote; availability has no prices |
| brahma | 20 | ✅ | 1-3 bed + penthouse, 2 amenities |
| boni-gardens | 2 | ❌ | only videos (MP4) |
| bodhi | 20 | ✅ | 5.1M MXN, 3 amenities |
| bliss | 6 | ❌ | only floor plans + renders, no key docs |
| blas | 9 | ✅ | 10 amenities, Puerto Cancún |

**Batch 8: 5/9 content devs valid (56%).** 11/20 devs had empty Drive folders.
The 4 invalid content devs are genuine rejections (no brochure/price_list — only
floor plans, renders, videos, or a furniture-quote misclassified as price_list).
Valid count went 42 → 47.

### Batch 9 (this session, 20 new devs → 7 with content)

| Dev | Docs | Valid | Notes |
|---|---|---|---|
| ceiba-at-25 | 4 | ❌ | only availability map + registration forms |
| casalba-alba | 2 | ✅ | 3.5M MXN, 1&2 bed |
| casalba-alana | 1 | ❌ | only 1 interactive PDF |
| casa-xila | 4 | ❌ | only payment form + location + renders |
| casa-libre-airena | 17 | ✅ | 280k USD, 4 amenities, Aldea Zama |
| casa-kaa | 2 | ✅ | 5 amenities, 3-4 bed |
| carey | 1 | ❌ | only a promo/offer letter |

**Batch 9: 3/7 content devs valid (43%).** 13/20 devs had empty Drive folders.
The 4 invalid content devs are genuine rejections (no brochure/price_list — only
availability maps, registration forms, renders, or promo letters). Valid count
went 47 → 50.

### Batch 10 (this session, 20 new devs → 13 with content)

| Dev | Docs | Valid | Notes |
|---|---|---|---|
| costa-caribe | 20 | ✅ | 219k USD, 7 amenities |
| cosmos-by-amari | 20 | ✅ | 725k USD, 5 amenities, Tulum |
| corazon-de-playa | 20 | ✅ | 1.2M MXN, 9 amenities, Gonzalo Guerrero |
| constituyentes-80 | 20 | ✅ | 1.85M MXN, 5 amenities |
| condos-8 | 20 | ✅ | 2.5-4.6M MXN, 5 amenities |
| cocay-pi | 1 | ❌ | only 1 doc, no amenities |
| cocay-oox | 19 | ✅ | 2.4-5.8M MXN, 1 amenity |
| club-aqua | 20 | ✅ | 9.15M MXN, 7 amenities, Puerto Aventuras |
| cheen-luum | 14 | ✅ | 4.05M MXN, 5 amenities, Aldea Zama |
| chaanha-2 | 20 | ✅ | 4.43M MXN, 6 amenities, Aldea Zama |
| centurmex-25 | 20 | ✅ | 1.75-2.5M MXN, 9 amenities |
| centuria-zazil-ha | 20 | ✅ | 2.1-2.3M MXN, 8 amenities |
| central-condo-living | 20 | ✅ | 2.7-5.4M MXN, 8 amenities, Puerto Morelos |

**Batch 10: 12/13 content devs valid (92%)** — the highest success rate yet.
7/20 devs had empty Drive folders. All 12 content devs got 8 captioned gallery
images each (96 total) via the new image-captioning feature. Valid count went
81 → 93.

**Success rate: 5/10 valid (50%).** Of the 5 invalid: 2 are empty Drive
folders (data problem), 3 are extraction-limited (no key docs or marketing-only
text). All rejections now carry an accurate, human-readable reason (see §6.2).

---

## 3. Architecture

```
[Google Drive folders] (613 devs)
        │
        ▼
scripts/crawl_basetotal_pdfs.py   ← crawl (budgeted, sub-development aware)
        │  scan → classify → select → download → compress → extract text
        ▼
/MCP/storage/{dev_slug}/docs|images|text/
        │
        ▼
SQLite catalog  /MCP/data/mcp_catalog.db
  ├─ developments (698)
  ├─ documents   (356)
  ├─ extracted   (64)
  ├─ leads       (20)
  └─ crawl_state
        │
        ▼
mcp_server/server.py  (MCP server, stdio + streamable HTTP)
        │
        ▼
[LLM client: VS Code Copilot Chat / Claude / Cursor]
```

### Key modules
- `mcp_server/config.py` — central config (env-driven)
- `mcp_server/db.py` — SQLite catalog + migrations
- `mcp_server/drive.py` — Drive auth + listing + download
- `mcp_server/classifier.py` — regex classification + `select_files_for_download` (budget)
- `mcp_server/tree.py` — compact folder tree builder (for LLM structure analysis)
- `mcp_server/structure_classifier.py` — LLM sub-development detection
- `mcp_server/extractor.py` — text extraction (fitz + Zerox OCR)
- `mcp_server/extract_info.py` — cheap LLM structured extraction
- `mcp_server/validation.py` — post-crawl completeness gate
- `mcp_server/catalog.py` — resolver + search + compare + payload
- `mcp_server/server.py` — MCP server (tools)
- `mcp_server/leads.py` — lead capture + callbacks
- `mcp_server/normalize.py` — field normalization (amenities, delivery, price, location)

---

## 4. MCP tools (all tested working)

| Tool | Purpose |
|---|---|
| `get_development_data(name, email)` | Metadata + signed PDF links. **Requires email** (gatekeeper). |
| `search_developments(query)` | Find devs by name/location. |
| `search_by_criteria(...)` | Filter by location, price, bedrooms, amenities, delivery_status, property_type. |
| `compare_developments(names, currency, email)` | Side-by-side comparison table. |
| `request_callback(email, dev?, wants?, ...)` | Arrange agent callback with structured intent. |

---

## 5. What was done recently (this session)

### 5.1 Extraction quality overhaul (COMMITTED — `acb2d65`)
The extraction pipeline was substantially improved. All of this is committed:

1. **Checklist-based amenity prompt** — the LLM maps any mentioned feature to a
   fixed checklist of canonical categories (from `normalize.CANONICAL_AMENITIES`),
   so "plunge pool" and "pool" both land in `pool`, enabling reliable comparative
   search.
2. **Riviera Maya wellness categories** — added `sauna` (collapses
   temazcal/temascal/steam room/baño de vapor), `cenote`, plus yoga, hammock,
   etc. in `normalize.py`.
3. **Amenity-aware truncation** — `_amenity_aware_text()` keeps the doc prefix
   PLUS windows around amenity keywords found anywhere in the text, so amenities
   past the old 3000-char cutoff are no longer lost.
4. **Deterministic amenity fallback** — `_keyword_amenities()` fills in amenities
   via keyword scan when `deepseek-v4-flash` is inconsistent and returns `[]`
   despite amenities being present.
5. **Fact-dense descriptions** — the description is now a FACT-DENSE summary of
   concrete verifiable attributes (sizes, unit counts, distances, dates) instead
   of generic marketing fluff. This was a deliberate change after the user
   rejected the fluffy "marketing pitch" version.
6. **Region/neighborhood extraction** — new `region` field captured from the
   brochure and surfaced in `_build_structured`.
7. **"Amenidades" classification** — added `amenidades`/`amenities` to brochure
   keywords (was classified as `other`, so amenity lists were never extracted).
8. **Brochure selection** — `_build_structured` now prefers the brochure that
   actually has amenities over the first one (which was often an Issuu link page
   with `[]`).
9. **`--re-extract-llm` flag** on `scripts/re_extract_text.py` — re-runs LLM
   extraction on all primary docs WITHOUT re-OCR'ing text. This is the key tool
   for re-running extraction after prompt changes.

### 5.2 Crawler robustness (UNCOMMITTED — see §7)
Two fixes are in the working tree but NOT yet committed:

1. **Retry on low file count** (`scripts/crawl_basetotal_pdfs.py` +
   `config.MIN_FILES_RETRY_THRESHOLD`): if a Drive listing returns 1-4 files,
   re-list once to rule out a transient failure. This fixed the Alux 33 case
   where the first pass found only 2 registration forms but a re-list found 19
   real docs.
2. **Truncation retry** (`mcp_server/extract_info.py`): if the LLM hits its
   token limit mid-JSON (`finish_reason='length'`), retry with a higher budget
   instead of accepting a repaired-but-truncated result (which yielded garbage
   like a description of just `"AL"`).
3. **Minimal-record fallback** (`mcp_server/extract_info.py`): if LLM extraction
   fails entirely, still return a minimal record with keyword-derived amenities
   so the dev isn't completely empty.

### 5.3 Batch crawl results
We crawled devs in batches of 20 (alphabetical). Results:

| Batch | Devs | Empty folders | Content devs | New valid |
|---|---|---|---|---|
| Batch 1 (a-nah-hunab → amara) | 20 | 13 (65%) | 7 | +4 |
| Batch 2 (alizee → amanatura) | 20 | 13 (65%) | 7 | +4 |
| Batch 3 (alux-33 re-crawl) | 1 | 0 | 1 | +1 |
| Batch 4 (amanecer → amira-district) | 20 | 13 (65%) | 7 | +5 |
| Batch 5 (amistad → arhat, new batch-selection) | 10 | 2 (20%) | 8 | +5 |

**Valid count went from 9 → 32.**

### 5.4 Accuracy overhaul (this session, COMMITTED — `64ecd75`)
1. **Deterministic price/currency parsing** (`normalize.parse_price_range`) —
   the single source of truth for price ranges. Extracts min/max numbers AND
   detects currency from the price string itself (MXN/USD/CAD/EUR, with a
   `$`-scale heuristic for bare `$`). Wired into `_build_structured`,
   `search_by_criteria`, and `compare_developments` so currency is always
   consistent with the numbers (previously it came from a separate, flaky LLM
   field). Handles `from 429,000 USD`, `2,000,000 - 2,500,000 MXN`, `1.5M`,
   `desde 3,500,000 pesos`, and ignores years like `2026`.
2. **Clear rejection reasons** (`validation.py`) — each invalid dev now reports
   WHY: empty Drive folder / crawl failed / not crawled / no price or
   description extracted / no amenities extracted. This lets us distinguish a
   data problem (empty/stale folder) from an extraction problem (docs exist but
   extraction produced nothing). Surfaced in `inspect_catalog.py validate`.
3. **Batch-selection fix** (`db.list_crawl_targets`) — excludes devs already in
   `crawl_state` (attempted) so empty folders no longer reappear in every batch.

### 5.5 Accuracy measurement (this session)
Ran a 10-dev batch (amistad → arhat) with the new batch-selection. **5/10 valid
(50%)**, 2 empty folders, 3 extraction-limited. The 3 extraction-limited devs
were all genuine: amistad/areia-tulum have no brochure/price_list docs (only
images/availability maps), and ardeh's brochures are marketing-only text (the
amenity list is in images that weren't OCR'd). The rejection reasons were
accurate in every case — no false rejections.

### 5.6 Accuracy improvements (this session, COMMITTED — `8b7d78d`)
1. **Availability maps are now extracted for prices** — `availability_map` was
   added to `EXTRACT_TYPES` and `_build_structured` now uses it as a price
   source. Availability maps often contain per-unit prices (e.g. ceiba-at-25's
   inventory had "from 365,444 USD"). This recovered prices for ~16 devs that
   previously had none (404-tulum, afrodita, agama, akua, alba, amari-tulum,
   amira-district, arhat, aurea, baay, bodhi, ...). Valid count went 50 → 52.
2. **LLM identifies main documents by content** — the structure-classifier LLM
   call (which already browses the folder tree) now also returns `main_documents`
   identifying the key docs (brochure/presentation, price list) even when their
   filenames don't match regex keywords (e.g. a presentation named 'Preventa
   Escritorio'). The crawl overrides the regex classification for those files so
   they're downloaded and extracted as key docs. This addresses the gap where
   presentation docs with arbitrary names were classified as `other` and never
   extracted.
3. **LLM main-doc identification extended to content folders** — the LLM now
   looks for main documents in obvious content folders (Presentaciones,
   Presentations, Brochure, Precios, Prices, Inventory, Ficha Tecnica, Fact
   Sheet), not just root files. Verified on ceiba-at-25: the LLM correctly
   identified `PRESSVENTAS_CEIBA ESCRITORIO ESP.pdf` (in `1_Presentaciones`) as
   a brochure, recovering price + amenities + description (valid).
4. **Targeted rescan of devs missing description/amenities** — re-ran LLM
   extraction on 6 devs with key docs but missing desc/amenities. Recovered 3
   new valid devs (abund, akasha, amazonas-518). Valid count went 52 → 56.
5. **CRITICAL BUG FIX — sub-development hallucination** — the LLM structure
   classifier was hallucinating sub-developments from the parent's own
   doc-type folders (e.g. '1.-BROCHURE BAIKAL', '3.-PRECIOS BAIKAL' were
   misidentified as sub-developments named 'Baikal'). Since they matched the
   known parent, they were skipped — stripping the parent of its key documents
   (brochure, price list, presentation). Fixed with (a) a prompt rule that
   doc-type folders with the parent's name are NOT sub-developments, and (b) a
   defensive `_names_match` guard in `_process_sub_development`. Re-crawled 12
   affected devs (aruna, atula, baktun, boni-gardens, calakmul, canopia-villa,
   carey, casa-kaa, casa-xila, casalba-alana, casalba-alba, amelia) — 11/12
   became valid. Valid count went 56 → 64.
6. **Broader sweep for hallucination victims** — compared actual folder file
   counts vs crawled counts for ALL crawled devs. Found **27 more affected
   devs** with large folders that were nearly empty in the catalog (casa-makram
   635 files→0, bojo-luxury 354→0, bespoke 342→0, beh-keech 288→0, etc.).
   Re-crawled all 27 with the fix — **18/27 became valid** (bojo-luxury 245k
   USD + 14 amenities, bespoke 590k + 9 amenities, beh-keech 3.1M MXN + 8
   amenities, ceiba 3.2-9M MXN, etc.). Valid count went 64 → 81.
7. **Image/gallery coverage check** — audited image coverage across all 81
   valid devs. 79/81 have gallery images (most 8-12). Found `adhonai` had 0
   images despite 1259 in its folder (download budget missed them) — re-crawled
   and recovered 10 gallery images. Remaining gaps are genuine: `amelia` has 0
   images (folder has only 6 PDF factsheets), `afra-jungle`/`afrodita` have 2
   (folders have few images).

---

## 6. NEXT STEPS (priority order)

### 6.1 ✅ DONE — Commit the uncommitted crawler fixes
Committed as `64d02da` (retry low file count + truncation retry + minimal-record
fallback).

### 6.2 ✅ DONE — Fix the batch-selection query
Added `db.list_crawl_targets(limit)` which excludes devs already in
`crawl_state` (attempted) AND devs with documents. The crawl script now uses it
for the default (no `--slug`) path, so empty folders no longer reappear in
every batch. Also added **clear rejection reasons** to validation: each invalid
dev now reports WHY (empty Drive folder / crawl failed / not crawled / no price
or description extracted / no amenities extracted), so we can tell a data
problem from an extraction problem.

### 6.3 ✅ DONE — Deterministic price + currency parsing
Added `normalize.parse_price_range()` — the single source of truth for price
ranges. It extracts min/max numbers AND detects currency deterministically from
the price string itself (MXN/USD/CAD/EUR, with a `$`-scale heuristic), so
currency is consistent with the numbers (not a separate flaky LLM field).
Wired into `catalog._build_structured`, `search_by_criteria`, and
`compare_developments`. Handles `from 429,000 USD`, `2,000,000 - 2,500,000 MXN`,
`1.5M - 2.2M`, `desde 3,500,000 pesos`, etc.

### 6.4 Full crawl
Only 42/613 devs with folders are crawled. Run the full crawl in batches:
```bash
cd /MCP && /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --limit 20
```
Then extraction: `scripts/re_extract_text.py --all --re-extract-llm`
Then validate: `scripts/inspect_catalog.py validate`

**IMPORTANT:** The ~65% empty-folder rate is from a small non-random sample
(first ~57 alphabetically). It is NOT a reliable estimate for the whole catalog.
The real empty rate is unknown until more devs are crawled. Do not assume 65%.
The latest batch (10 devs) had 2/10 empty folders (20%).

### 6.5 Start PM2 daemons
- `pm2 start /MCP/ecosystem.config.js` (mcp_server + mcp_scanner)

### 6.5 Registry packaging (later)
- Smithery/Glama listing (needs HTTP transport via `--http` flag) + Dockerfile
  + `pyproject.toml` console entry.

---

## 7. Uncommitted changes

```
?? token.json                        # OAuth token (gitignored — do NOT commit)
```

**IMPORTANT:** `token.json` is a secret — it's gitignored. Do NOT commit it.

All code changes from this session are committed:
- `64d02da` — fix(crawl): retry low file count + truncation retry + minimal-record fallback
- `64ecd75` — feat(accuracy): deterministic price/currency parsing + clear rejection reasons + batch-selection fix

---

## 8. Key design decisions (do not regress)

1. **Separate from the legacy `/REAIupdate` pipeline** — the MCP core reads
   seeds (BaseTotal snapshot, `dev_data/*.json`, `exchange_rates.json`) into
   SQLite and never writes to Qdrant. Routine Webflow adapters write only
   reviewed or staged content. The explicit compatibility helper for MCPs
   items can create and publish, but it does not invoke the legacy Qdrant
   synchronizer.
2. **SQLite catalog** — fast, local, no network.
3. **Email gatekeeper** — `get_development_data` requires a valid email.
4. **Signed expiring links** — nginx `secure_link`, 24h TTL.
5. **Compressed-only storage** — PDFs via Ghostscript, images via WebP.
6. **Per-dev download budget** — max 20 files/dev, key docs prioritized.
7. **We list properties, not developers** — sub-developments are separate.
8. **Honest quality signal** — `confidence` (0-1), below 0.7 → partial banner.
9. **Ethical lead capture** — never withhold info to pressure a callback.
10. **Currency: MXN default, USD fallback** — store original, convert at query time.
11. **Amenities use a FIXED canonical checklist** — variants collapse into one
    category so comparative search works (pool/plunge pool → pool).
12. **Descriptions are FACT-DENSE** — concrete verifiable attributes, NOT
    marketing fluff. The user explicitly rejected fluffy descriptions.

---

## 9. Known issues / gotchas

1. **OAuth token** — published to production + regenerated. Should last. If it
   expires, re-run `/REAIupdate/scripts/generate_drive_token.py`.
2. **~65% empty/stale Drive folders** — many seeded devs have stale/truncated
   folder IDs → 0 files. This is a seed-data quality issue, NOT a crawler bug.
   The crawler handles it gracefully (marks done, 0 files). The real rate across
   all 613 is unknown.
3. **Batch-selection bug** — the query re-selects already-attempted empty devs.
   Fix per §6.2.
4. **`deepseek-v4-flash` inconsistency** — sometimes returns `[]` for amenities
   or truncates JSON. Mitigated by: keyword fallback, truncation retry, and
   minimal-record fallback. Don't remove these.
5. **`currency` param shadows module** in `server.py` — module aliased as `cur`.
6. **`MCP_LEAD_EMAIL_ENABLED` is off** — leads stored but not emailed. Enable
   when ready.
7. **Image-only devs** (e.g. Amaka Calma) — docs are mostly images with no text
   layer; extraction returns little. Consider OCR'ing amenity images (Alberca,
   Yoga, Roof, restaurant) to extract amenities from image content.

---

## 10. Useful commands

```bash
# Crawl a single dev
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --slug <slug>

# Re-run LLM extraction on all devs (no re-OCR) — use after prompt changes
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/re_extract_text.py --all --re-extract-llm

# Re-extract text for sparse docs (OCR)
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/re_extract_text.py --all

# Validate
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py validate

# Inspect
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py overview
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py dev <slug>

# Run MCP server (stdio)
/MCP/bin/launch_mcp.sh

# Tests
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests -v
```

---

## 11. Dependencies

- Python 3.10 (`/REAIupdate/reai-venv`)
- `mcp` SDK 2.0.0 (`MCPServer`, no `FastMCP`)
- `google-api-python-client`, `PyMuPDF`, `Pillow`, `openai`, `requests`, `python-dotenv`
- System: `ghostscript` (gs), `poppler-utils` (pdftoppm)
- nginx `secure_link`
- **OAuth token:** `/REAIupdate/token.json` (published to production)
- **OpenRouter key:** `/MCP/.env` has its own `OPENROUTER_API_KEY` (config loads
  `/MCP/.env` with `override=True` so MCP's own key wins over `/REAIupdate/.env`)
- **OAuth token:** `/REAIupdate/token.json` (published to production)
