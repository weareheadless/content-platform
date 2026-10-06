# Project Architecture

Real Estate AI (REAI) — automated pipeline for extracting, enriching, and publishing
real estate listings from developer PDFs to Webflow CMS.

## Directory Structure

| Directory | Purpose |
|---|---|
| `lib/` | Shared utilities: quota manager, LLM helpers, prompts, email, exchange rates |
| `core/` | Core package: services (Google APIs, Qdrant, embeddings) and extraction base |
| `ingestion/` | PDF extraction: universal_extractor, extraction_helper |
| `pipeline/` | Active pipeline scripts: dev_processor, price_updater, standalone_enricher, image_processor, geospatial_agent, floorplan_mapper |
| `seo/` | SEO listing generation: seo_listings_sync, seo_prices_sync |
| `webflow/` | Webflow CMS sync: webflow_sync, webflow_translation_sync, city pages, JSON-LD, related properties |
| `intelligence/` | Market intelligence: daily dashboard, investment briefs, market ticker, weekly reports |
| `orchestrators/` | Pipeline controllers: lite_orchestrator, orchestrator_updater, master_updater, app.py (FastAPI admin) |
| `monitoring/` | Maintenance and monitoring scripts |
| `scripts/` | One-off utilities (patch_content, debugging) |
| `bin/` | Shell launch scripts |
| `data/` | JSON state files, caches, audit logs |
| `dev_data/` | Per-development source JSON files |
| `templates/` | HTML templates for the FastAPI dashboard |

## Data Flow

```
Google Drive PDFs
      │
      ▼
dev_processor.py ──► Qdrant "rivieramaya-reai" (raw extracted data)
      │
      ▼
lite_orchestrator.py ──► price_updater.py, standalone_enricher.py,
                         image_processor.py, seo_prices_sync.py,
                         webflow_sync.py
      │
      ▼
Qdrant "seo_optimized_listings" (enriched, SEO-ready)
      │
      ▼
Webflow CMS (EN + ES locales)
```

## Key Collections

- `rivieramaya-reai`: Raw extraction with units, pricing, timestamps
- `seo_optimized_listings`: Enriched content with all *_html fields, webflow_item_id, q_price_usd_min/max, delivery

## Import Paths (Post-Migration)

| Pattern | Example |
|---|---|
| Shared libs | `from lib.shared_quota import ...` |
| LLM utils | `from lib.llm_utils import ...` |
| Prompts | `import lib.prompts as prompts` |
| Webflow | `from webflow.webflow_sync import ...` |
| Ingestion | `from ingestion.universal_extractor import ...` |
| Pipeline | `from pipeline.geospatial_agent import ...` |
| SEO | `from seo.seo_listings_sync import ...` |
| Core | `from core.services import ...` |
