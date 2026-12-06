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
seed -> crawl/scan -> extract -> audit/repair
                       +--> MCP publication (immutable revision)
                              +--> Payload adapter  (Casamigo)
                              +--> Wix adapter      (Susi / rentals)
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

## Existing Scripts

These remain the implementation modules behind `mcpctl.py` or direct operational
scripts for now:

- Ingest: `crawl_basetotal_pdfs.py`, `scan_mcp_updates.py`, `ingest_dev_data_docs.py`
- Extract: `smart_re_extract.py`, `extract_basetotal_text.py`, `extract_price_data.py`, `re_extract_text.py`, `re_ocr_price_lists.py`, `backfill_price_sqm.py`
- Repair: `fix_cluster_folders.py`, `audit_document_relevance.py`, `trim_excess_documents.py`
- Audit: `audit_drive_folders.py`, `probe_crawl_targets.py`, `inspect_catalog.py`, `ask_price_questions.py`
- Special operations: `backfill_gmaps.py`, `reset_catalog.py`

`reuse_components.py` is shared library code, not a user-facing command.

## Local Admin UI

The basic location-review UI runs separately from the public listing server and
binds to localhost only:

```text
http://127.0.0.1:8767/
```

It reads MCP development data, uses the existing server-side Google Maps key
for candidate search, and writes only after a human selects and confirms a
result. It does not edit Google Drive or publish a consumer listing; listing
publication runs through the Operations desk.

Start it manually when needed:

```bash
python web/admin.py
```

The PM2 processes are named `mcp_admin` and `mcp_jobs` and are configured in
`ecosystem.config.js`.

