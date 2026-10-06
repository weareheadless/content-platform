# Casamigo Pipeline Map

> **Status:** Current boundary map (2026-08-30)
>
> Two data pipelines coexist in this workspace. They use different operational
> stores and different Webflow adapters, but they can target the same Webflow
> site and Property Listings collections. Always identify the source pipeline
> before running a sync command.

## Side-by-side overview

| Concern | Legacy Qdrant pipeline | New `/MCP` pipeline |
|---|---|---|
| Codebase | `/REAIupdate` | `/MCP` |
| Canonical working source | Qdrant raw and enriched records, seeded from `dev_data/*.json` and Drive-derived data | Google Drive folders, with read-only seed metadata from BaseTotal snapshots and `dev_data/*.json` |
| Operational store | Qdrant collections `rivieramaya-reai` and `seo_optimized_listings` | SQLite `/MCP/data/mcp_catalog.db` plus `/MCP/storage/` |
| Ingestion and enrichment | `universal_extractor.py`, `orchestrators/*`, `pipeline/*`, `seo/*`, and intelligence generators | `crawl_basetotal_pdfs.py`, `scan_mcp_updates.py`, `mcp_server/sync.py`, extraction and captioning modules |
| Webflow entrypoint | `/REAIupdate/webflow/webflow_sync.py` | `/MCP/mcp_server/webflow_service.py`, `/MCP/mcp_server/webflow.py::sync_catalog`, and `/MCP/scripts/*_listing*` / `sync_webflow_price_docs.py` |
| Webflow outputs | Property Listings, Prices, Listing Documentation, and Spanish locale content | MCPs collection for linked catalog content; optionally Property Listings, Prices, and Listing Documentation |
| Publication behavior | The legacy sync calls the Webflow publish endpoint for price, documentation, and main listing items | Routine linked sync and the full Property Listings worker do not publish by default; explicit compatibility/publish paths can publish |
| Main operators | `/REAIupdate/orchestrators/orchestrator.py`, `orchestrator_updater.py`, `orchestrators/app.py`, and legacy Webflow scripts | `/MCP/web/admin.py`, `/MCP/scripts/run_catalog_jobs.py`, and `/MCP/scripts/mcpctl.py` |
| Current role | Retained compatibility path; do not use for new MCP catalog data | Canonical path for data sourced from `/MCP` and the SQLite catalog |

## Legacy Qdrant pipeline

```text
Developer Drive data / dev_data/*.json
        |
        v
/REAIupdate ingestion and orchestrators
        |
        v
Qdrant: rivieramaya-reai (raw)
        |
        v
REAI enrichment, SEO, pricing, images, investment analysis
        |
        v
Qdrant: seo_optimized_listings (generated HTML and Webflow IDs)
        |
        v
/REAIupdate/webflow/webflow_sync.py
        |
        v
Webflow Property Listings / Prices / Listing Documentation
```

The legacy Webflow synchronizer is a live-publishing path. Its current main
routine calls `publish_webflow_items(...)` after syncing the main listing,
price item, and documentation item. It does not provide the new pipeline's
`--no-publish` staging contract.

Relevant legacy commands and files:

- `cd /REAIupdate && python webflow/webflow_sync.py --development <name>`
- `/REAIupdate/orchestrators/orchestrator.py`
- `/REAIupdate/orchestrators/orchestrator_updater.py`
- `/REAIupdate/webflow/webflow_sync.py`
- `/REAIupdate/webflow/webflow_translation_sync.py`
- `/REAIupdate/docs/skills.md`

Do not run this synchronizer for a development whose authoritative data is in
`/MCP/data/mcp_catalog.db` unless the legacy Qdrant record and publication
effect are intentionally being used.

## New `/MCP` pipeline

```text
BaseTotal / read-only seed metadata + Google Drive folders
        |
        v
/MCP crawl, scan, classify, download, compress, extract
        |
        v
/MCP/data/mcp_catalog.db + /MCP/storage/
        |
        +--> MCP tools and /MCP/web/landing.py
        |
        +--> MCPs collection: verified linked-content sync
        |
        +--> Property Listings workflow:
             create_listing_from_mcp.py
             sync_webflow_price_docs.py
             complete_listing_from_mcp.py
             |
             v
             Webflow staged Property Listings / Prices / Documentation
```

The new full Property Listings workflow is the durable job named
`property_listing_pipeline`. `webflow_service.py` runs the three scripts with
`--no-publish`:

1. `create_listing_from_mcp.py` creates a new listing as a draft, or repairs
   images and skips creation when the listing already exists.
2. `sync_webflow_price_docs.py` creates or updates the Documentation item and
   keeps it staged unless explicitly confirmed for publication.
3. `complete_listing_from_mcp.py` fills the Property Listing and Prices fields;
   an existing live listing remains live while its staged version is updated.

The job worker records `published: false`. It does not invoke the Webflow
publish endpoint. New or changed content becomes live only through a separate,
reviewed publication action using explicit confirmation.

The routine MCP collection sync is separate from the full Property Listings
workflow:

- `mcp_server/webflow_service.py::sync_linked_catalog` patches only reviewed,
  existing MCP links and never creates or publishes items.
- `scripts/sync_webflow.py` is the CLI for that linked MCP catalog sync.
- `scripts/mcpctl.py webflow create|update|sync-docs` reaches the new staged
  Property Listings-related workflows.
- `/MCP/scripts/run_catalog_jobs.py` is the worker used by the Admin UI.
- `mcp_server/webflow.py::upsert_development_item` is an explicit compatibility
  helper that can create and publish MCPs collection items. It is not called by
  routine ingestion or the linked-content sync.

## Command decision rule

| If the data comes from... | Use... | Avoid... |
|---|---|---|
| Qdrant `seo_optimized_listings` under `/REAIupdate` | Legacy `/REAIupdate` commands | Treating it as SQLite MCP data |
| SQLite `/MCP/data/mcp_catalog.db` | `/MCP/scripts/mcpctl.py`, Admin UI, or `run_catalog_jobs.py` | `/REAIupdate/webflow/webflow_sync.py` |

The similarly named files are not interchangeable:

- `/REAIupdate/webflow/webflow_sync.py` = legacy Qdrant-to-Webflow synchronizer;
  it publishes.
- `/MCP/scripts/sync_webflow.py` = new MCP linked-content backfill; it does not
  create or publish Property Listings.
- `/MCP/scripts/sync_webflow_lean.py` = new MCP routine Property Listings sync;
  it publishes only with `--confirm-publish`.
- `/MCP/mcp_server/webflow.py::upsert_development_item` = explicit MCPs
  collection compatibility helper; it creates/updates and publishes, so do not
  treat it as the routine sync path.

## Webflow state checks

The Webflow API exposes staged and live item records separately. A staged item
read can show a newer update timestamp while the live item is unchanged. To
verify publication, compare the staged item with:

```text
GET /v2/collections/{collection_id}/items/{item_id}/live
```

`isDraft` on an existing live item is not a publication result from the new
pipeline. The no-publish contract means no publish request is made; it does not
unpublish an item that was already live.

## Source of truth for future changes

This file is the cross-repository boundary map. The detailed architecture and
operational notes live in:

- New pipeline: `/MCP/ARCHITECTURE.md`, `/MCP/scripts/README.md`
- Legacy pipeline: [`docs/architecture.md`](docs/architecture.md),
  [`docs/skills.md`](docs/skills.md)
