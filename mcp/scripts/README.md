# MCP Pipelines

> This guide covers the MCP SQLite pipeline. The canonical architecture is
> [`../../docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md); destination
> adapters are documented in [`../../docs/ADAPTERS.md`](../../docs/ADAPTERS.md).
> The legacy research pipeline lives in `reaiupdate/`.

Use `mcpctl.py` as the entry point for routine work. Run commands from
`/MCP`, preferably with the project virtualenv:

```bash
cd /MCP
/REAIupdate/reai-venv/bin/python scripts/mcpctl.py --help
```

## Pipeline Map

```text
seed -> crawl/scan -> extract -> audit/repair -> locations
                                             +--> MCP publication (immutable revision)
                                                    +--> Payload adapter  (Casamigo)
                                                    +--> Wix adapter      (Susi / rentals)
                                                    +--> Webflow adapter  (legacy, transitional)
```

### Seed and Ingest

Seeds development metadata without downloading files:

```bash
python scripts/mcpctl.py seed
```

Initial or targeted Drive crawl:

```bash
python scripts/mcpctl.py crawl --dev zonna
python scripts/mcpctl.py crawl --limit 20
```

Incremental catalog refresh:

```bash
python scripts/mcpctl.py scan --once
python scripts/mcpctl.py scan --cycle-seconds 900
```

### Extract

Fill missing structured data, or force a full re-extraction:

```bash
python scripts/mcpctl.py extract --dev zonna
python scripts/mcpctl.py extract --all --dry-run
python scripts/mcpctl.py extract --all --force
```

### Audit and Repair

Audits are read-only unless explicitly documented otherwise:

```bash
python scripts/mcpctl.py audit folders
python scripts/mcpctl.py audit folders --content --force
python scripts/mcpctl.py audit documents --dev zonna
python scripts/mcpctl.py inspect overview
python scripts/mcpctl.py inspect dev zonna
```

Cluster repair changes MCP folder mappings and re-crawls documents. Always
preview first:

```bash
python scripts/mcpctl.py repair clusters --dry-run
python scripts/mcpctl.py repair clusters --dev zonna --skip-crawl
python scripts/mcpctl.py repair clusters
```

Document cleanup and storage trimming:

```bash
python scripts/mcpctl.py repair documents --dev zonna
python scripts/mcpctl.py repair trim --dry-run
```

`reset` is destructive to derived catalog data. It preserves developments and
leads unless `--keep-developments` is supplied:

```bash
python scripts/mcpctl.py reset
python scripts/mcpctl.py reset --yes
```

### Webflow (transitional)

Webflow is the legacy Casamigo destination. Do not add new features here; new
work belongs in the Payload adapter.

The MCP has two separate Webflow surfaces. The MCPs collection sync updates
reviewed linked catalog items. The Property Listings commands write staged
listing-related content by default; publication is opt-in and explicit. The
compatibility-only `mcp_server/webflow.py::upsert_development_item` helper can
create and publish MCPs items, but is not used by routine ingestion.

Reconcile existing Drive crawl evidence and existing Webflow items into durable
MCP state. The default is report-only; `--apply` writes only local MCP mapping,
scan, review, and link rows. It never creates, edits, archives, or publishes
Webflow items:

```bash
python scripts/mcpctl.py reconcile
python scripts/mcpctl.py reconcile --apply
python scripts/mcpctl.py reconcile --dev zonna --apply
```

Import coordinates already present in Webflow. Conservative matching supports
exact slugs/names, approved name variants, and document-name corroboration;
the default is a dry run and existing MCP coordinates are preserved:

```bash
python scripts/mcpctl.py locations import-webflow
python scripts/mcpctl.py locations import-webflow --apply
python scripts/mcpctl.py locations import-webflow --dev zonna --apply
```

#### MCPs collection linked-content sync

This is the direct backfill for the MCPs collection. It updates only reviewed,
existing links and never creates or publishes Property Listings:

```bash
python scripts/sync_webflow.py --dry-run
python scripts/sync_webflow.py --all
```

#### Property Listings routine field sync

This patches existing reviewed Property Listings links. It writes staged changes
by default and does not call the Webflow publish endpoint:

```bash
python scripts/mcpctl.py webflow sync --dev zonna --skip-gmaps
```

After reviewing the staged diff, publish the changed, already-linked listing:

```bash
python scripts/mcpctl.py webflow sync --dev zonna --skip-gmaps --confirm-publish
```

#### Full Property Listing regeneration

Full create/update commands require an explicit publication choice. Use
`--no-publish` for a staged write:

```bash
python scripts/mcpctl.py webflow update --dev zonna --no-publish
```

Create a new listing as staged content:

```bash
python scripts/mcpctl.py webflow create --dev zonna --no-publish
```

Publish only after reviewing the staged result:

```bash
python scripts/mcpctl.py webflow create --dev zonna --confirm-publish
python scripts/mcpctl.py webflow update --dev zonna --confirm-publish
```

Synchronize related price-list data. Both commands stage changes by default;
pass `--confirm-publish` only after review:

```bash
python scripts/mcpctl.py webflow sync-docs --dev zonna
python scripts/mcpctl.py webflow sync-prices --dev zonna
```

## Existing Scripts

These remain the implementation modules behind `mcpctl.py` or direct operational
scripts for now:

- Ingest: `crawl_basetotal_pdfs.py`, `scan_mcp_updates.py`, `ingest_dev_data_docs.py`
- Extract: `smart_re_extract.py`, `extract_basetotal_text.py`, `extract_price_data.py`, `re_extract_text.py`, `re_ocr_price_lists.py`, `backfill_price_sqm.py`
- Repair: `fix_cluster_folders.py`, `audit_document_relevance.py`, `trim_excess_documents.py`
- Audit: `audit_drive_folders.py`, `probe_crawl_targets.py`, `inspect_catalog.py`, `ask_price_questions.py`
- Webflow: `sync_webflow.py` (MCPs collection), `sync_webflow_lean.py` (reviewed Property Listings links), `complete_listing_from_mcp.py`, `create_listing_from_mcp.py`, `sync_webflow_price_docs.py`, `sync_webflow_listing_prices.py`
- Special operations: `backfill_gmaps.py`, `import_webflow_locations.py`, `reset_catalog.py`

`reuse_components.py` is shared library code, not a user-facing command.

## Local Admin UI

The basic location-review UI runs separately from the public listing server and
binds to localhost only:

```text
http://127.0.0.1:8767/
```

It reads MCP development data, uses the existing server-side Google Maps key
for candidate search, and writes only after a human selects and confirms a
result. It does not edit Google Drive or publish the Webflow site. From the
dashboard, explicit actions can create or update Property Listings after the
development is ready. The CLI remains available for the new MCP linked-content sync:

```bash
python scripts/mcpctl.py webflow sync --dev <slug>
```

Start it manually when needed:

```bash
python web/admin.py
```

The PM2 processes are named `mcp_admin` and `mcp_jobs` and are configured in
`ecosystem.config.js`.

## Compatibility Modules

`sync_webflow.py` and `sync_webflow_listing_prices.py` are retained as the
implementation modules behind the new MCP commands. Use `webflow sync`,
`webflow update`, and `webflow sync-docs` for new work. Routine sync does not
publish by default; pass `--confirm-publish` only after reviewing the generated
changes. These scripts are not the legacy Qdrant synchronizer.
