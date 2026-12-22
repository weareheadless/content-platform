# REAI Architecture Analysis — Legacy Qdrant Pipeline

> 2026-07-23 — Data flow, Qdrant collections, and content generation pipeline
>
> **Scope:** This document describes the legacy `/REAIupdate` Qdrant pipeline
> only. The new `/MCP` SQLite pipeline is separate. See
> [`../../docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md) for the side-by-side workspace map.

## Data Flow

```
[dev_data/*.json]  (~300 source files)
       │
       ▼
ingestion/universal_extractor.py
       │
       ▼
Qdrant: rivieramaya-reai  (raw extracted data, round-robin processed)
       │
       ▼
orchestrator.py  (PIPELINE_SCRIPTS, picks oldest unprocessed)
       │
       ├── pipeline/dev_processor.py        (enrich, validate)
       ├── pipeline/price_updater.py        (pricing updates)
       ├── pipeline/floorplan_mapper.py     (floorplan mapping)
       ├── pipeline/standalone_enricher.py  (AI enrichment)
       ├── pipeline/image_processor.py      (image processing)
       │
       ├── seo/seo_listings_sync_virtualtour.py  ⚠️ 6-8 LLM calls per property
       │     Generates: introduction_html, vision_and_concept_html,
       │     amenities_html, residences_html, neighborhood_html,
       │     investment_thesis_html, seo_title, meta_description,
       │     h1_title, full_page_html (concatenation of all sections)
       │
       ├── intelligence/generate_investment_brief.py  ⚠️ 2-3 Gemini calls
       │     Generates: analysis_html (has own <h1>), summary_html,
       │     rating, rating_score, delivery_date
       │
       ├── webflow/webflow_sync.py  (reads Qdrant → Webflow CMS and publishes)
       ├── webflow/webflow_translation_sync.py
       ├── webflow/webflow_seo_fix.py
       └── webflow/wix_update.py
       │
       ▼
Qdrant: seo_optimized_listings  (generated HTML, SEO metadata, webflow_item_id)
       │
       ▼
Webflow CMS  (legacy sync publishes to the live site)
```

## Qdrant Collections

| Collection | Purpose | Written by |
|---|---|---|
| `rivieramaya-reai` | Raw extracted dev data, source of truth | `universal_extractor.py` |
| `seo_optimized_listings` | Generated SEO content + HTML | `seo_listings_sync_virtualtour.py`, `generate_investment_brief.py` |
| `rivieramaya-guide` | Market guide embeddings for RAG | (market guide ingestion) |
| `city_investment_briefs` | City-level investment briefs | `process_market_data.py`, `generate_investment_brief.py` |

## The Duplicate H1 Problem

Two sources emit `<h1>` tags that end up on the same Webflow page:

1. **`seo_listings_sync_virtualtour.py`** — generates `h1_title` field (plain text, used as page H1 by Webflow template)
2. **`generate_investment_brief.py`** — generates `analysis_html` which contains its own `<h1>Investment Memo: {dev_name}</h1>`

When the Webflow page template renders `h1_title` as the page's H1 and also embeds `analysis_html` (which has another H1 inside it), the page ends up with two H1 tags.

## The Root Architectural Problem

Three separate layers of content generation all write to the same Qdrant records:

| Layer | What it produces | AI calls per property |
|---|---|---|
| `seo_listings_sync_virtualtour.py` | 6 HTML sections + SEO metadata | 6-8 |
| `generate_investment_brief.py` | `analysis_html`, `summary_html`, rating | 2-3 |
| `webflow_sync.py` | Reads Qdrant → Webflow | 0 |

A trivial HTML fix (like converting an H1 to H2) currently requires re-running the AI generation pipeline — which means 300 Gemini calls with Google Search grounding. Slow, expensive, and unnecessary.

## app.py (FastAPI Dashboard)

Located at `orchestrators/app.py`. Current capabilities:
- `GET /api/status` — Cross-references Qdrant vs Webflow, detects broken links
- `GET /api/listings/{id}` — Read a single listing from Qdrant
- `PUT /api/listings/{id}` — Update Qdrant payload + trigger Webflow sync
- `PUT /api/heal/{id}` — Repair broken Qdrant→Webflow link
- `DELETE /api/listings/{id}` — Delete from Qdrant
- `DELETE /api/webflow/{id}` — Delete from Webflow

Not yet built: bulk operations, content patching, preview/diff.

## Proposed Strategy

### Phase 1: Content patching layer (✅ built)
`scripts/patch_content.py` — bulk HTML transformations on Qdrant records without AI calls.
- `--field analysis_html --transform h1_to_h3` for the immediate H1 fix
- `--dry-run` to preview, `--sync` to push to Webflow
- Extensible: add new transforms to the `TRANSFORMS` dict
- Also fixed the source template in `generate_investment_brief.py` (H1→H3) so future memos are correct

### Phase 2: Extend app.py
- Bulk patch endpoint (field + find/replace regex)
- Preview before apply
- Selective sync buttons
- Content diff view (Qdrant vs Webflow)

### Phase 3: Structural cleanup
- LLMs should generate structured JSON, not raw HTML
- Deterministic template renderer converts JSON → HTML
- Single CSS template, not inline styles scattered across prompts
- Generation prompts should never emit `<h1>` — heading hierarchy owned by templates
