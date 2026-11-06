# MCP package

The catalog, scanner, extraction pipeline, MCP server and destination adapters.
This package is the canonical data layer; it is not a website.

Read [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) for the model and
[`../docs/ADAPTERS.md`](../docs/ADAPTERS.md) before adding a destination.

## Layout

```
mcp_server/
  config.py                  # env-driven configuration
  db.py                      # SQLite catalog and publication revisions
  drive.py                   # Drive auth, listing, download
  classifier.py              # document classification
  extractor.py               # text extraction (PyMuPDF, OCR fallback)
  extract_info.py            # per-document AI extraction
  price_sqm.py               # sampled price/m² and surface range
  sync.py                    # the single extraction/update path
  catalog.py                 # build_payload + _build_structured
  operations_service.py      # drafts, validation, publication
  publication_snapshot.py    # pinned payload helpers for workers
  payload_listing.py         # Payload adapter (Casamigo)
  webflow_service.py         # Webflow adapter (transitional)
  wix_content.py             # Wix mapping
  wix_service.py             # Wix publication
  investment_analysis_service.py  # analysis cache and quality gate
  validation.py              # completeness gate
  server.py                  # MCP server (stdio + HTTP)
scripts/                     # thin CLIs over sync.py and publication
tests/                       # unit and integration tests
bin/                         # launchers
```

## Setup

```bash
# Dependencies live in the host venv
/REAIupdate/reai-venv/bin/pip install -r /MCP/requirements.txt

# Seed the catalog without downloading files
cd /MCP
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --seed-only

# Validate the crawl on a few developments
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --limit 5
```

## Tests

```bash
cd /MCP
PYTHONPATH=/MCP:/MCP/tests /REAIupdate/reai-venv/bin/python -m unittest discover -s tests
```

## Run

```bash
/MCP/bin/launch_mcp.sh
```

The operator runbook is [`AGENTS.md`](AGENTS.md). Field normalization is
[`NORMALIZATION.md`](NORMALIZATION.md).

## Rules

- One extraction path: `sync.sync_development`.
- One fact store: the MCP catalog.
- Adapters map facts; they do not extract or analyze.
- A conflicted fact is omitted, not guessed.
- The analysis is a content generator, not a fact source.
