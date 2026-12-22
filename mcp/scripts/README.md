# MCP Pipelines

> Operator CLIs for the MCP catalog. How the system runs, including the job
> worker, scanner and drip, is in
> [`../../docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md).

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
                              +--> drip.py              (Costa Atlas, Susi)
                              +--> create_listing_in_payload.py (Casamigo)
                              +--> create_rental_listing_from_drive.py (rentals)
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

## Operations UI

`web/admin.py` (pm2 `mcp_admin`) is the Operations desk: sources, mapping,
location review, forced extraction and listing publication. It binds to
localhost (`http://127.0.0.1:8767/`). The pm2 processes are configured in
`../ecosystem.config.js`.
