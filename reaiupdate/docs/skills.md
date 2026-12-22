# REAI Codebase — Key Findings for Future Sessions (Legacy Qdrant Pipeline)

> Last updated: 2026-07-25
>
> **Scope:** These notes describe the legacy `/REAIupdate` Qdrant pipeline. They
> do not describe the new `/MCP` SQLite pipeline. See
> [`../../docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md) for the workspace boundary map.

## Data Flow (simplified)

```
dev_data/*.json → universal_extractor.py → Qdrant: rivieramaya-reai (raw)
                                            ↓
orchestrator.py (round-robin, picks oldest) → pipeline/*.py → seo_listings_sync_virtualtour.py
                                            ↓
Qdrant: seo_optimized_listings (generated HTML + SEO) ← generate_investment_brief.py
                                            ↓
webflow_sync.py → Webflow CMS (primary locale; legacy sync publishes)
webflow_translation_sync.py → Webflow CMS (Spanish locale, uses Gemini for translation)
```

## Qdrant Collections

| Collection | Purpose |
|---|---|
| `rivieramaya-reai` | Raw extracted data, source of truth |
| `seo_optimized_listings` | Generated SEO content + HTML + webflow_item_id |
| `rivieramaya-guide` | Market guide embeddings (RAG context for LLM generation) |
| `city_investment_briefs` | City-level investment briefs |
| `development_events` | News/events feed (migrated from Webflow Marketing CMS 2026-07-24) |
| `file_processing_state` | Google Drive file processing state (MD5 dedup) |
| `marketing_content` | Generated marketing content (unused, legacy) |

## News Pipeline (Refactored 2026-07-24)

### Architecture

```
Google Drive (developer PDFs/images)
        │
        ▼
pipeline/news_processor.py (Gemini 2.5 Flash, 30-min cycle)
        │  store_news()
        ▼
Qdrant: development_events (timestamp-sorted, 1024-dim dummy vectors)
        │
        ├── GET /api/news/feed?days=N&limit=N  → Pulse page (Webflow JS embed)
        ├── GET /api/news/{dev_name}?limit=N    → Property pages (Webflow JS embed)
        ├── lib/news_store.fetch_recent_news()  → Homepage market ticker
        ├── lib/news_store.fetch_promo_pulses() → Daily dashboard
        └── lib/news_store.fetch_weekly_pulses() → Weekly CIO brief
```

### Key files

| File | Role |
|---|---|
| `lib/news_store.py` | Shared read/write module for Qdrant development_events |
| `pipeline/news_processor.py` | Writes news to Qdrant only (Webflow Marketing collection removed) |
| `intelligence/generate_market_tickerv2.py` | Homepage ticker, reads from Qdrant |
| `intelligence/daily_dashboard_generator.py` | Promo dashboard, reads from Qdrant |
| `intelligence/weekly_report_generator.py` | Weekly CIO brief, reads from Qdrant |
| `orchestrators/app.py` | Serves `/api/news/feed` and `/api/news/{dev_name}` |
| `scripts/migrate_webflow_news_to_qdrant.py` | One-time migration: Webflow → Qdrant |
| `scripts/purge_webflow_news_collection.py` | Deletes all items from Webflow Marketing collection |

### Changes made

- **Removed** `publish_to_webflow_news()` from news_processor (~85 lines, including FIELD_LABELS, resolve_schema_map())
- **Removed** `WEBFLOW_MARKETING_COLLECTION_ID` dependency from news_processor
- **Removed** `/property-news/` individual URLs (762 items) — migrated to Qdrant, Webflow CMS items purged
- **Added** `GET /api/news/feed` (public, for Pulse page JS embed)
- **Added** `GET /api/news/{dev_name}` (public, for per-property page JS embed)
- **Nginx**: Added `/api/news/` → port 8002 proxy on `static.casamigo.net`
- **Fixed** launch scripts: added `export PYTHONPATH=/REAIupdate`, changed paths from `/root/REAIupdate` to `/REAIupdate`
- **Crontab**: moved from root to admin user, paths updated to `/REAIupdate/`

### Webflow embed URLs

- Pulse page: `https://static.casamigo.net/api/news/feed?days=90&limit=50`
- Property page: `https://static.casamigo.net/api/news/{dev_name}?limit=5`

### Sorting

Client-side by parsed ISO timestamp DESC (Qdrant server 1.15.5 doesn't support datetime range filters). The `_parse_ts()` helper in `lib/news_store.py` handles ISO→epoch conversion.

## Migration Issues Found (2026-07-23)

1. **Venv symlinks broken** — `reai-venv/bin/python3` pointed to deleted `/REAIupdate/bin/reai-venv/`. Fixed by recreating symlinks to `/usr/bin/python3.10`.
2. **Image directory permissions** — `/var/www/reai_images_webp` is a symlink to `/mnt/storage/reai_images_webp/` owned by `www-data:www-data` (775). `admin` user is in `www-data` group but needs fresh login session. Use `sg www-data -c "..."` to run scripts that write images.
3. **Qdrant client version mismatch** — Server is 1.15.5, client is 1.18.0. `search()` method renamed to `query_points()` in newer versions. `webflow_sync.py` line ~406 calls `qc.search()` which fails.
4. **WEBFLOW_SITE_ID** — present in `.env` but `get_locales_automatically()` fetches siteId from collection endpoint, which returned None, causing Spanish locale sync to fail silently.

## Key Files

| File | What it does |
|---|---|
| `orchestrators/orchestrator.py` | Main pipeline runner, round-robin on `rivieramaya-reai` |
| `orchestrators/lite_orchestrator.py` | Lighter version, skips AI-heavy steps |
| `orchestrators/app.py` | FastAPI dashboard (unfinished, partially tested) |
| `seo/seo_listings_sync_virtualtour.py` | Generates SEO HTML sections via LLM (6-8 calls/property) |
| `intelligence/generate_investment_brief.py` | Generates Investment Memo via Gemini + Google Search |
| `webflow/webflow_sync.py` | Qdrant → Webflow sync, image processing, publishing |
| `webflow/webflow_translation_sync.py` | Translates HTML fields to Spanish via Gemini Flash |
| `scripts/patch_content.py` | Bulk HTML patcher (reusable, see below) |
| `lib/prompts.py` | All LLM prompt templates |

## The H1 Bug (Fixed 2026-07-23)

- `generate_investment_brief.py` template (`html_template_strict`) had `<h1>` in the Investment Memo card
- This H1 appeared inside `investment_thesis_html` field alongside the page's main H1 from `h1_title`
- Fixed the template (H1→H3) AND built bulk patcher to fix existing records

## scripts/patch_content.py — Bulk Content Patcher

Usage:
```bash
# Dry run
python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --published-only --dry-run

# Apply + sync (primary + Spanish)
sg www-data -c "python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --published-only --sync"

# Translation-only catch-up
python scripts/patch_content.py --field investment_thesis_html --transform h1_to_h3 --published-only --translate-only
```

Flags: `--dry-run`, `--sync`, `--published-only`, `--translate-only`, `--skip-translation`, `--limit N`, `--filter-name "..."`

To add a new transform: add a function `(html: str) -> (new_html: str, changed: bool)` to the `TRANSFORMS` dict.

## app.py — Current State

Working: GET /api/status (cross-references Qdrant ↔ Webflow), GET/PUT /api/listings/{id}, DELETE endpoints, heal link repair.
Not yet built: bulk operations, content diff, preview-before-apply.

## Things to Watch

- The `sg www-data` prefix is needed for any script that writes processed images to disk
- `generate_investment_brief.py` overwrites `investment_thesis_html` in `seo_optimized_listings` — same field name as the SEO-generated section
- The codebase has ~300 dev_data JSON files, ~258 published Webflow items
- All scripts expect to run from `/REAIupdate/` as working directory
