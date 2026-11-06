# Content platform

The canonical real-estate data layer for the Riviera Maya. This repository is
not a website.

The MCP catalog owns the facts: developments, documents, extracted prices,
sampled price/m², resolved facts and publication revisions. Tenant sites are
projections of those facts in their own format. The MCP server exposes the same
facts to LLMs.

```
Developer Drive folders
        │ scan + extract
        ▼
MCP catalog (SQLite) ──────────────► MCP server ──► LLMs
        │
        ▼
MCP publication (immutable revision)
        │
        ├──► Payload adapter ──► Casamigo
        ├──► Wix adapter     ──► Susi Macdonald / rentals
        └──► Webflow adapter ──► legacy Casamigo (transitional)
```

## Start here

| Document | What it explains |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | The canonical layers, fact contract, publication lifecycle, update policy |
| [`docs/ADAPTERS.md`](docs/ADAPTERS.md) | How to build a new adapter without re-deriving facts |
| [`mcp/AGENTS.md`](mcp/AGENTS.md) | Operator/agent runbook for ingestion, extraction and publication |
| [`docs/casamigo/`](docs/casamigo/) | Casamigo-specific strategy and migration notes |

## Repository layout

```
mcp/                  # Catalog, scanner, extraction, MCP server, adapters
reaiupdate/           # Legacy research pipeline; not the source of truth
ops/                  # Host operations snapshots and rollback notes
docs/                 # Architecture, adapters, tenant strategy
docs/archive/         # Historical documents; not authoritative
```

## What the MCP owns

- `developments` — identity, location, zone, delivery, status.
- `documents` — source files, hashes, doc types, modified times.
- `extracted` — one AI extraction per document.
- `price_sqm` — sampled price per m² and observed surface range.
- `publication_drafts` / `publication_revisions` — per-target copies.
- `investment_analysis_cache` — the research-backed brief.

## What an adapter owns

The mapping from MCP facts to one destination. It is deterministic: no LLM, no
extraction, no fact invention. If an adapter needs a value that is not in the
payload, the fix belongs in `catalog._build_structured`, not in the adapter.

Current destinations:

| Adapter | Destination | State |
|---|---|---|
| `payload_listing.py` | Casamigo (Payload/Cloudflare) | Current |
| `wix_content.py`, `wix_service.py` | Susi Macdonald, rentals | Current |
| `webflow_service.py` | Legacy Casamigo | Transitional |

## Quick start

```bash
# MCP tests
cd /srv/content-platform/mcp
PYTHONPATH=/MCP:/MCP/tests /REAIupdate/reai-venv/bin/python -m unittest discover -s tests

# MCP server (stdio)
/srv/content-platform/mcp/bin/launch_mcp.sh

# Catalog CLI
cd /srv/content-platform/mcp
/REAIupdate/reai-venv/bin/python scripts/mcpctl.py --help
```

Runtime state that is not in git (`data/`, `reai-venv/`, `.env`, credentials)
lives in the host directories and is ignored by `.gitignore`.

## Host checkouts

`/MCP` and `/REAIupdate` are symlinks into this checkout:

```
/srv/content-platform/            git checkout of main
/srv/content-platform/mcp/        was /MCP
/srv/content-platform/reaiupdate/ was /REAIupdate
/MCP          -> /srv/content-platform/mcp
/REAIupdate   -> /srv/content-platform/reaiupdate
```

Git operations happen in `/srv/content-platform`; `git status` inside `/MCP`
reports the whole repository.

## Branches

| Branch | Contents | Use |
|---|---|---|
| `main` | Monorepo layout (`mcp/`, `ops/`, `reaiupdate/`) | Canonical — what the host runs |
| `feat/wix-rental-drive-import` | Flat `/MCP` tree (legacy shape) | **Frozen — never merge** |

The frozen branch is the old `/MCP` working directory committed as if it were
the whole repository. Merging it into `main` would move every MCP file to the
repo root. It is no longer checked out anywhere; the host runs `main`.

## Legacy

`reaiupdate/` is the legacy research pipeline, kept for reference. It is not the
source of truth for listings.

`docs/archive/` holds superseded architecture, handovers, plans and migration
ledgers. They are useful for history, not for implementation. Do not follow an
archived document when it conflicts with `docs/ARCHITECTURE.md`.
