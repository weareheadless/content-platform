# HANDOVER — Webflow integration + data extraction audit

> **Pipeline boundary:** This handover covers the `/MCP` Webflow adapters. It is
> not the legacy Qdrant-to-Webflow synchronizer at
> `/REAIupdate/webflow/webflow_sync.py`. See [`../REAIupdate/PIPELINES.md`](../REAIupdate/PIPELINES.md)
> before running any Webflow command.
>
> This is a historical audit snapshot. The current command and publication
> contract is maintained in `/REAIupdate/PIPELINES.md` and `scripts/README.md`.

**Status:** Handover to a new coding AI (2026-08-11)
**Branch:** `main` (identity: Ben <ben@jamin.io>)
**Historical tests:** `cd /MCP && /REAIupdate/reai-venv/bin/python -m unittest discover -s tests` → **215 passing**. The current verified suite is **393 passing**; pytest is not installed in the venv.

You are now in charge of two sequential steps:
1. **Finalize + audit + implement the Webflow integration** (listing pages + CMS sync).
2. **Audit + validate the data extraction**, using the live Webflow page as the test baseline.

Read this whole file first, then `HANDOVER_UNIFY_SYNC.md` (the unified sync core spec), then the code.

---

## 0. TL;DR — where things stand

| Piece | Status |
|---|---|
| Unified sync core (`mcp_server/sync.py`) | ✅ Implemented, all triggers wired (scanner / smart_re_extract / extract_price_data) |
| Delivery extraction | ✅ In the full-doc prompt + written back to `developments` |
| Vision-direct paths ("if OCR not possible, LLM must do it") | ✅ RESOLVED — one-time vision override + full vision fallbacks (see Known Issue #1) |
| Dynamic listing pages (`web/landing.py`) | ✅ Built + PM2 `mcp_landing` running (127.0.0.1:8766) |
| nginx `/MCP/` proxy | ⛔ Snippet ready (`deploy/nginx-listing.conf`) but **NOT applied** (needs sudo) |
| MCPs collection sync (`mcp_server/webflow.py` / `webflow_service.py`) | ✅ **ENABLED** (`MCP_WEBFLOW_ENABLED=true`); routine linked sync patches reviewed items only |
| Explicit MCPs compatibility helper (`upsert_development_item`) | ⚠️ Creates/updates and publishes MCPs items; not called by routine ingestion |
| Property Listings pipeline (`webflow_service.py` + `scripts/*listing*`) | ✅ Staged create/update path; publication is a separate explicit operation |
| Webflow collection "MCPs" | ✅ Exists (`WEBFLOW_COLLECTION_ID=6a7b4fdbd3d64f02ccc09963`), all 15 text fields + `listing-reference` added via API |
| Backfill | ✅ **192 created/updated** — ⚠️ **Webflow plan caps CMS at 192 items**; 253 devs `skipped` until CMS hosting is upgraded |
| Listing link | ✅ `listing-reference` → Property Listings (`686dd005...`) item id; resolved by slug/name; omitted when no listing exists. `listing-url` fabricated field removed |

**⚠️ Known constraint (2026-08-11):** Webflow's current plan allows only **192 CMS items** in the "MCPs" collection. 448 devs have documents — 192 are synced, 253 are plan-capped (POST → 409 "CMS Database allowed", handled as graceful `skipped`). To sync all 448, add Webflow **CMS hosting**. No code change can fix this.

---

## 1. Your Step 1 — Finalize the Webflow integration

### 1.1 Enable + verify config
`/MCP/.env` already has (confirmed): `WEBFLOW_API_KEY`, `WEBFLOW_COLLECTION_ID`, `WEBFLOW_SITE_ID`.
The original audit found `MCP_WEBFLOW_ENABLED=true` missing. The current status
above records it as enabled. Verify from `/MCP` before running a sync:
```bash
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python -c "from mcp_server import webflow; print(webflow.configured())"
```
Expected `True`.

### 1.2 Create the Webflow CMS collection "Developments"
Fields (name → used as API key; `webflow.py` maps by lowercased name, falls back to the slugified name):
```
Name, MCP Slug, Location, Zone, Property Type, Delivery, Delivery Status,
Marketer, Price Range, Price Sqm, Unit Types, Amenities, Description,
Listing URL, Last Verified
```
`Name` + `slug` are native; the rest plain text. `MCP Slug` is the identity field (`webflow.py` matches items by `fieldData["mcp-slug"]`, fallback `slug`).

### 1.3 Backfill + live hooks
```bash
# New /MCP MCPs-collection linked-content sync
python scripts/sync_webflow.py --dry-run   # report only — check counts
python scripts/sync_webflow.py --all       # update already-reviewed MCP links
pm2 restart mcp_scanner                    # restart the incremental MCP scanner
```
Notes:
- Only **text** fields sync. Gallery images are **signed, expiring URLs** → keep them in the iframe, never as CMS images.
- Routine linked sync patches an existing reviewed item when its data changes;
  `upsert_development_item` is an explicit compatibility helper, not a scanner
  or periodic-ingestion path.
- `webflow.py` caches the item index + collection fields for 300 s.

### 1.4 nginx (needs sudo — you cannot run it as admin)
Paste the `location /MCP/ { … }` block from `deploy/nginx-listing.conf` inside the `server { server_name static.casamigo.net; … }` block in `/etc/nginx/sites-available/chat.casamigo.net`, then:
```bash
sudo nginx -t && sudo systemctl reload nginx
```
It maps `https://static.casamigo.net/MCP/{slug}` → `127.0.0.1:8766/dev/{slug}`, clears `X-Frame-Options: SAMEORIGIN`, and sets `frame-ancestors` for Webflow. (Uppercase `/MCP/` namespaces the MCP pages so they can't be confused with the site's real listing pages — and it's a separate location from the lowercase `/mcp/` signed-link block, since nginx matches case-sensitively.) **Verify with:**
```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8766/dev/purple-savage   # 200
curl -sI https://static.casamigo.net/MCP/purple-savage                          # after nginx
```

### 1.5 Webflow page template (embed)
Collection page template: hidden native text element bound to `MCP Slug` (`id="mcp-slug"`, `display:none`) + an Embed with:
```html
<div id="listing"></div>
<script>
document.addEventListener('DOMContentLoaded', function () {
  var s = (document.getElementById('mcp-slug') || {}).textContent || '';
  var h = document.getElementById('listing');
  if (s && h) h.innerHTML = '<iframe src="https://static.casamigo.net/MCP/' +
    encodeURIComponent(s.trim()) + '" width="100%" style="min-height:900px;border:0" loading="lazy"></iframe>';
});
</script>
```

---

## 2. Your Step 2 — Audit + validate data extraction (baseline = Webflow page)

The accepted test: a dev's **live Webflow listing page** (which renders MCP data via the iframe) is the baseline. Spot-check against the official Drive PDFs.

### 2.1 Where the served data comes from
- `catalog.build_payload(dev)` → `web/landing.py` renders it. It reads:
  - `extracted` table → `structured` (price_range, currency, unit_types, amenities, region, description, confidence) via `catalog._build_structured` (prefers the **most recently modified priced price_list**).
  - `price_sqm` table → the per-unit price/m² table (`price_per_sqm`).
  - `developments.delivery` (+ derived `delivery_status`).
  - `documents.caption` / `caption_category` → gallery captions.

### 2.2 Reference results from real runs (this session)
- 20-dev real run: +36 price_range, +32 price_sqm, +40 amenities, +71 descriptions, +108 captions resolved.
- `purple-savage`: price_range `2,350,000 – 5,320,000 MXN`, price/sqm studio ~65k / 1B ~70k / 2B ~74k / PH ~87k MXN/m²; 4 captions; description ✅.
- `bakaba`: price_range `3,690,020 – 13,968,000 MXN`, price/sqm 1B 58k / 2B 75k / 3B 54k; all 8 captions; Payment-Plans doc resolved via one-time vision override (`vision_tried=True`).
- Image-only docs verified via vision-direct: `calakmul` brochure, `grand-aston-alquimia` price list (price_range + `delivery nov-2026`).
- Audits: **60 image-only docs** (brochure/price_list/availability with a PDF, no text) — none marked, now reachable by vision; **35 docs** marked `no_price_range`/`NO_PRICE_SIZE` with a PDF — get one-time vision override then skip.

### 2.3 Known issues to resolve (in priority order)

1. ~~CRITICAL — vision price fallback removed~~ **RESOLVED (2026-08-11).** The text-only rewrite of `price_sqm.py` was restored with the full vision price-data fallback:
   - `_extract_price_sqm_with_fallback` again falls back to `_extract_price_data_via_vision(dev_name, pdf_path)` when the price list has no usable text but a PDF exists.
   - `_extract_price_data_via_vision` is back in `price_sqm.py` (3 rendered pages, `IMAGE_CAPTION_MAX_TOKENS` floor with 2x/4x escalation, JSON repair via `extract_info._repair_json`).
   - `sync.py`'s one-time vision override now resolves correctly (no more runtime `AttributeError`).
   - Verified in the historical audit: 215 tests passing, including `tests/test_price_sqm.py::VisionPriceDataFallbackTest`.
2. **Vision caption budget.** `IMAGE_CAPTION_MAX_TOKENS` default = 8000 (raised from 2000 — at 2000/4000 the Entrim vision model returns `finish=length` with EMPTY content). `image_caption._vision_json` escalates 2x; some images still need 16000. Keep the escalation.
3. **Captions still fail for some images** (malformed/truncated JSON). Retryable; `caption_development_images` runs each sync. Audit: how many images remain uncaptioned catalog-wide, and whether the 8000 floor should be raised or repair logic added.
4. **Honest gaps are fine** — flattened table price lists the LLM can't parse (e.g. `akasha-pdc`, `alux-33`, `babel-esp`) retry each run (~1 s, cheap) by design; payment-plan/maintenance docs legitimately have no price/sqm.

---

## 3. How to run everything

```bash
# Tests
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests          # historical: 215 OK; current suite: 393 OK

# Dry-run / real gap-fill on one dev (real LLM+vision API calls — costs money)
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/smart_re_extract.py --dev purple-savage --dry-run
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/smart_re_extract.py --dev purple-savage

# Landing app (already under PM2 as mcp_landing)
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python web/landing.py          # 127.0.0.1:8766

# Webflow backfill
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/sync_webflow.py --dry-run
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/sync_webflow.py --all
```

---

## 4. Architecture (files map)

- **`mcp_server/sync.py`** — unified core: `needs_*` gap checks, `_do_price_data`, `_do_llm_extraction`, `_apply_delivery`, `_mark_vision_tried`, `sync_development(dev)`, `sync_catalog()`. One-time vision override for marker-blocked docs with a PDF.
- **`mcp_server/price_sqm.py`** — text and vision-backed price extraction (2 questions), including the restored vision fallback.
- **`mcp_server/extract_info.py`** — full-doc text LLM + `_vision_full_extraction` (vision reads rendered pages when text < 50 chars) + price_range fallbacks.
- **`mcp_server/image_caption.py`** — caption/classify via `_vision_json` (8000 + 2x escalation).
- **`mcp_server/webflow.py`** — MCPs collection field mapping and linked-content adapter.
- **`mcp_server/webflow_service.py`** — reviewed-link sync plus the staged Property Listings workflow boundary.
- **`web/landing.py` + `web/templates/*`** — FastAPI listing pages (GET-only), iframe-embeddable.
- **`scripts/`** — thin triggers: `scan_mcp_updates.py` (event), `smart_re_extract.py` (gap), `extract_price_data.py` (bulk), `sync_webflow.py` (MCPs linked backfill), and the staged Property Listings scripts.
- **`deploy/nginx-listing.conf`** — NOT applied (sudo).
- **`ecosystem.config.js`** — PM2: `mcp_server`, `mcp_scanner`, `mcp_landing` (all online).

The legacy Qdrant sync remains outside this repository's worker path:
`/REAIupdate/webflow/webflow_sync.py` reads `seo_optimized_listings` and has
its own publication sequence. Do not substitute it for the `/MCP` scripts.

## 5. Gotchas (hard-won, do not regress)

- `_do_llm_extraction`'s `store_extraction` overwrites the whole `extracted` row → it MUST preserve `no_price_range` and `vision_tried` flags (tests: `test_preserves_no_price_range_marker`, `test_preserves_vision_tried_flag`).
- `NO_PRICE_SIZE_DATA` marker only when the source genuinely lacks price/size markers — a transient LLM failure on a data-bearing doc is a retryable failure, never a permanent skip.
- Weak vision rows (notes contain "vision", no "reextracted") are re-extracted.
- Currency always via `price_sqm.resolve_currency`; history captured only when values change.
- `.env` is git-ignored — never commit secrets. Webflow keys live there.
- Python `Path` must be imported at module level in each module (a previous bug hid it via `__import__`).
- Venv: `/REAIupdate/reai-venv` (Python 3.10). FastAPI/uvicorn/Jinja2 available; pytest NOT installed.
