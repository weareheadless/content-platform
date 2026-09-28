# Casamigo MCP Catalog

> **Pipeline boundary:** The workspace contains two separate data pipelines.
> Read [`../REAIupdate/PIPELINES.md`](../REAIupdate/PIPELINES.md) before running
> any Webflow sync. This repository documents the new `/MCP` pipeline; the
> legacy Qdrant pipeline lives under `/REAIupdate`.

A self-contained backend that crawls all BaseTotal Google Drive folders,
classifies and downloads the documents (brochures, price lists, availability
maps, ...), extracts text cheaply (PyMuPDF + Zerox OCR fallback), compresses
PDFs, and exposes everything through an MCP server.

**Key design decisions:**
- **Separate from the legacy `/REAIupdate` pipeline** — the MCP core uses
  SQLite and never writes to Qdrant. It reads `basetotal_snapshot.json` and
  `dev_data/*.json` as seed inputs. Its routine Webflow adapters write only
  reviewed/staged content; the explicit compatibility helper for MCPs items can
  create and publish, but it never calls the legacy Qdrant synchronizer.
- **SQLite catalog** (`data/mcp_catalog.db`) — fast, local, no network.
- **Email gatekeeper** — `get_development_data` requires a user email. Every
  call captures a lead; email notification is config-gated.
- **Signed expiring links** — documents are served via nginx with HMAC-signed
  URLs that expire after 24h.
- **Compressed-only storage** — PDFs are Ghostscript-compressed; images are
  converted to WebP; originals are kept only when compression isn't worth it.
- **Incremental scanner** — a news_processor-style daemon keeps the catalog
  fresh (new/changed Drive files flow in continuously).

## Pipeline Boundary

The legacy `/REAIupdate` pipeline and the new `/MCP` pipeline coexist but do not
share an operational database. The legacy path reads and enriches Qdrant
records. The new path reads the SQLite catalog at `/MCP/data/mcp_catalog.db`.
Their Webflow adapters can target overlapping collections, so commands must be
chosen by data source, not by the word `Webflow` in the command name.

- Legacy Qdrant sync: `/REAIupdate/webflow/webflow_sync.py`; it includes an
  explicit publishing sequence and is not invoked by the MCP worker.
- New MCP sync: `/MCP/mcp_server/webflow_service.py` and `/MCP/scripts/`; the
  routine linked-content sync does not create or publish, and the full Property
  Listings workflow stages changes unless publication is explicitly confirmed.
- Compatibility-only MCPs helper: `/MCP/mcp_server/webflow.py::upsert_development_item`;
  it can create and publish MCPs collection items and is not used by routine
  ingestion.
- Full map: [`../REAIupdate/PIPELINES.md`](../REAIupdate/PIPELINES.md).

## Storage

PDFs are Ghostscript-compressed and images are converted to **WebP**
(resized to 1600px, quality 80). This is critical — raw Drive photos are
10-40MB each, but WebP cuts them ~88%. Measured: **1.2GB → 57MB** for the
3 validation developments (95% reduction). Full catalog projection:
~10-15GB (vs ~230GB raw).

| Type | Per-dev | Notes |
|---|---|---|
| PDFs | ~11MB | Ghostscript /ebook compression |
| Images | ~15MB | WebP, 1600px max, quality 80 |
| Text | ~100KB | extracted text files |

Config: `MCP_IMAGE_MAX_DIM`, `MCP_IMAGE_WEBP_QUALITY`, `MCP_IMAGE_COMPRESS_RATIO`.

## Layout

```
/MCP
├── mcp_server/
│   ├── config.py       # central config (env-driven)
│   ├── db.py           # SQLite catalog (developments, documents, leads, crawl_state)
│   ├── drive.py        # Drive auth (OAuth token.json > service account) + listing + download
│   ├── classifier.py   # regex classification into 10 doc types + other
│   ├── extractor.py    # text extraction: PyMuPDF, then Zerox OCR (OpenRouter qwen)
│   ├── compressor.py   # Ghostscript PDF compression
│   ├── seeds.py        # BaseTotal + dev_data seed ingestion
│   ├── links.py        # signed expiring URLs
│   ├── leads.py        # lead capture + Brevo email notification
│   ├── catalog.py      # resolver: metadata + documents + markdown rendering
│   └── server.py       # MCP server (stdio + streamable HTTP)
├── scripts/
│   ├── crawl_basetotal_pdfs.py   # initial crawl (validation mode: 5 devs)
│   └── scan_mcp_updates.py       # incremental scanner daemon
├── bin/                # launchers
├── data/               # SQLite DBs + seed index
├── storage/            # downloaded docs/images/text (per development)
├── logs/
├── ecosystem.config.js # PM2 (MCP server, scanner, landing, admin)
└── requirements.txt
```

## Setup

```bash
# 1. Install deps into the existing REAIupdate venv
/REAIupdate/reai-venv/bin/pip install -r /MCP/requirements.txt

# 2. Seed the catalog from BaseTotal + dev_data (no crawling)
cd /MCP && PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --seed-only

# 3. Validate the crawl on a few developments (default limit = 5)
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --limit 5

# 4. Run the MCP server (stdio)
/MCP/bin/launch_mcp.sh
```

## Local location review

The localhost-only admin UI lists developments missing coordinates and lets a
human search Google, confirm a result on a Google Maps preview, and save the
latitude, longitude, and address in the MCP catalog. The existing Google key
stays server-side. Explicit Property Listings actions in the Admin UI queue the
complete create or update pipeline for selected Webflow items, but never publish
the site or modify the MCP collection.

```bash
cd /MCP
/REAIupdate/reai-venv/bin/python scripts/mcpctl.py locations import-webflow
/REAIupdate/reai-venv/bin/python scripts/mcpctl.py locations import-webflow --apply
pm2 start ecosystem.config.js --only mcp_admin,mcp_jobs
```

Open `http://127.0.0.1:8767/dashboard` to review the queue. Ready rows expose
single-item full-pipeline actions, and the bulk toolbar can queue selected
Property Listings. The worker creates or completes each item as a staged draft;
publication remains a separate confirmed operation. The CLI remains available
for a single explicit routine sync:

```bash
# New /MCP linked-content sync; no publication by default
/REAIupdate/reai-venv/bin/python scripts/mcpctl.py webflow sync --dev <slug>
```

## Validation mode

`MCP_CRAWL_LIMIT` (default `5`) limits the initial crawl to N developments.
Set `MCP_CRAWL_LIMIT=0` to crawl all 616 developments with Drive folders —
**only do this once storage is confirmed** (expect ~12–60GB compressed).

## MCP client config

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "casamigo": {
      "command": "/MCP/bin/launch_mcp.sh",
      "args": []
    }
  }
}
```

### Claude Code

```bash
claude mcp add casamigo -- /MCP/bin/launch_mcp.sh
```

### Cursor

Add a new MCP server with command `/MCP/bin/launch_mcp.sh`.

## Tools

| Tool | Purpose |
|---|---|
| `search_developments(query)` | Public name/location lookup. No email required. |
| `search_by_criteria(...)` | Public filtered and faceted catalog browsing. No email required. |
| `get_development_summary(development_name)` | Public summary of one development. No email required and no document links. |
| `recommend_developments(...)` | Public, explainable recommendations from buyer preferences. No email required. |
| `compare_developments(names, currency)` | Public side-by-side comparison. No email required; official documents remain gated. |
| `get_development_data(development_name, user_email)` | Metadata + signed PDF links. **Requires email** (gatekeeper). Instructs the LLM to act as a helpful assistant and offer a callback. |
| `request_callback(user_email, development_name?, phone?, notes?)` | Arranges for a Casamigo agent to contact the user (extra info, missing docs, quotes, site visits, financing). |

## Callback flow

The `get_development_data` tool description tells the LLM to act as a real
assistant: after returning data, it should offer further help. If the user
wants extra information, a document that isn't digitized, a personalized
quote, a site visit, or financing help, the LLM calls `request_callback`,
which:

1. Finds the user's most recent lead (by email + development).
2. Marks it `callback_requested` and stores the phone + notes.
3. Notifies the team (if email notifications are enabled).

Inspect callbacks: `python scripts/inspect_catalog.py leads` (📞 marks
callback requests).

## Environment variables (`.env` in `/MCP` or inherited from `/REAIupdate/.env`)

| Var | Default | Purpose |
|---|---|---|
| `MCP_CRAWL_LIMIT` | `5` | Max devs per crawl (0 = all) |
| `MCP_OCR_ENGINE` | `zerox` | OCR engine (`zerox` or `none`) |
| `MCP_OCR_VISION_MODEL` | `qwen/qwen3.7-plus` | OpenRouter vision model for OCR |
| `MCP_LEAD_EMAIL_ENABLED` | `false` | Send lead notification emails |
| `MCP_LEAD_EMAIL_RECIPIENTS` | — | Comma-separated recipients |
| `MCP_PUBLIC_BASE_URL` | `https://static.casamigo.net/mcp` | Public base for signed links |
| `MCP_LINK_SECRET` | `dev-secret-change-me` | HMAC secret — **set in production** |
| `MCP_LINK_TTL` | `86400` | Link expiry (seconds) |

## Serving documents (nginx)

Documents live in `/MCP/storage/{dev_slug}/...`. Serve them at
`https://static.casamigo.net/mcp/` with a location that validates the
`exp` + `sig` query params (see `links.verify_link`). Until nginx is
configured, `MCP_PUBLIC_BASE_URL` can be left empty — the server returns
local file paths instead.

## Lead flow

1. User asks for development data.
2. LLM asks for email (tool description instructs it).
3. `get_development_data` validates email → captures lead in SQLite (always).
4. If `MCP_LEAD_EMAIL_ENABLED=true`, sends Brevo email to recipients
   (deduped per email+dev within `MCP_LEAD_EMAIL_DEDUP_DAYS`).
5. Returns markdown with metadata + signed PDF links (`?lead_id=N` appended).

## Roadmap

- [x] Crawler (scan → classify → download → compress → extract)
- [x] SQLite catalog + seeds
- [x] MCP server (stdio + HTTP) with email gatekeeper
- [x] Incremental scanner
- [x] Structured extraction (cheap LLM: units, prices, amenities, financing)
- [ ] nginx signed-link serving
- [ ] Full crawl (after storage confirmed)
- [ ] Registry packaging (Smithery/Glama) + Dockerfile

## Structured extraction

Raw OCR/text is not MCP-ready. `scripts/extract_basetotal_text.py` runs a
cheap LLM (deepseek-v4-flash, JSON mode) over the extracted text of the two
**key documents** (brochure + price list) and stores a SHORT summary in the
`extracted` table:

```json
{
  "price_range": "from 2,000,000 MXN",
  "currency": "MXN",
  "unit_types": "1 Bedroom",
  "description": "Price list for AAK showing unit availability with prices in MXN.",
  "confidence": 0.9
}
```

**Deliberately simple.** We are NOT re-engineering per-unit price extraction
(that's `price_updater.py` in the website pipeline — a maintenance
nightmare). The PDF links are the source of truth for exact prices; the
summary gives the LLM enough to answer "how much / what types" without
burning tokens on PDFs.

**Honest quality signal:** `confidence` (0-1) is extracted per document. If
it's below 0.7, the MCP response shows a warning banner and points to the
PDFs as the source of truth.

```bash
# Extract all crawled developments
python scripts/extract_basetotal_text.py

# Extract one development
python scripts/extract_basetotal_text.py --dev aak

# Re-extract everything
python scripts/extract_basetotal_text.py --all --force
```

Inspect results: `python scripts/inspect_catalog.py extract aak`
