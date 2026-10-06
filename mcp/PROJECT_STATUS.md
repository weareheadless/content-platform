# Casamigo MCP Catalog — Project Status

> **Date:** 2026-08-01
> **Audience:** Next AI agent / developer continuing this project
> **Location:** `/MCP` (self-contained, separate from `/REAIupdate`)
>
> **Design docs:** [`ARCHITECTURE.md`](ARCHITECTURE.md) (overall design, locked) ·
> [`NORMALIZATION.md`](NORMALIZATION.md) (field normalization spec) ·
> [`../REAIupdate/PIPELINES.md`](../REAIupdate/PIPELINES.md) (cross-repository
> pipeline boundary)

---

## 1. What this project is

A self-contained backend that crawls all BaseTotal Google Drive folders,
classifies and downloads the documents (brochures, price lists, availability
maps, ...), extracts text cheaply (PyMuPDF + Zerox OCR fallback), compresses
everything (PDF → Ghostscript, images → WebP), and exposes the data through an
**MCP server** so an LLM can answer real-estate queries without burning tokens
on PDFs.

**Core value proposition:** The LLM gets structured metadata + signed PDF links,
never the PDF content itself. Every data request captures a lead (email), and
users can request a callback.

---

## 2. Current state (measured 2026-08-01)

| Metric | Value |
|---|---|
| Developments seeded | **698** (634 BaseTotal + 272 dev_data, merged) |
| Developments with Drive folder | **616** |
| Developments crawled | **3** (404-tulum, aak, abund) |
| Documents cataloged | **140** |
| Structured extractions | **10** |
| Leads captured | **19** |
| Callback requests | **1** |
| Storage used | **57 MB** (was 1.2 GB before WebP) |

**Validation status:** The full pipeline is validated end-to-end on 3
developments. The MCP server works via the official client (stdio) and from
VS Code Copilot Chat.

---

## 3. Architecture

```
[Google Drive folders]  (616 devs, from BaseTotal snapshot)
        │
        ▼
scripts/crawl_basetotal_pdfs.py   ← initial crawl (validation: 5 devs)
        │  scan → classify → download → compress → extract text
        ▼
/MCP/storage/{dev_slug}/docs|images|videos|text/
        │
        ▼
SQLite catalog  /MCP/data/mcp_catalog.db
  ├─ developments (698)
  ├─ documents   (140)
  ├─ extracted   (10)   ← structured LLM summaries
  ├─ leads       (19)   ← captured emails + callbacks
  └─ crawl_state
        │
        ▼
mcp_server/server.py  (MCP server, stdio + streamable HTTP)
        │
        ▼
[LLM client: Claude Desktop / Claude Code / Cursor / VS Code Copilot]
```

### Directory layout

```
/MCP
├── mcp_server/
│   ├── config.py            # central config (env-driven)
│   ├── db.py                # SQLite catalog + migrations
│   ├── drive.py             # Drive auth + listing + download
│   ├── classifier.py        # regex classification (10 types + other)
│   ├── extractor.py         # text extraction (fitz + Zerox OCR)
│   ├── compressor.py        # Ghostscript PDF compression
│   ├── image_compressor.py  # WebP image compression
│   ├── extract_info.py      # cheap LLM structured extraction
│   ├── currency.py          # currency conversion (exchange_rates.json)
│   ├── seeds.py             # BaseTotal + dev_data seed ingestion
│   ├── links.py             # nginx secure_link signed URLs
│   ├── leads.py             # lead capture + Brevo email + callbacks
│   ├── catalog.py           # resolver + search_by_criteria
│   └── server.py            # MCP server (tools)
├── scripts/
│   ├── crawl_basetotal_pdfs.py   # initial crawl
│   ├── scan_mcp_updates.py       # incremental scanner daemon
│   ├── extract_basetotal_text.py # structured extraction
│   └── inspect_catalog.py        # CLI inspection tool
├── bin/                     # launchers
├── data/                    # SQLite DBs + seed index
├── storage/                 # downloaded docs/images/videos/text
├── logs/
├── ecosystem.config.js      # PM2 (mcp_server, mcp_scanner)
├── requirements.txt
└── README.md
```

---

## 4. MCP tools exposed

| Tool | Purpose |
|---|---|
| `search_developments(query)` | Public name/location lookup. No email required. |
| `search_by_criteria(location, max_price, min_price, bedrooms, amenities, currency, delivery_status, property_type, page, page_size, sort_by, sort_order, facets, facet_filters)` | **Cross-development filtered/faceted search** with currency conversion. No email required. Filters on basic fields too (location, property_type, delivery_status, zone) so it works across the whole catalog, not just extracted devs. |
| `get_development_summary(development_name)` | Public summary without document URLs. No email required. |
| `recommend_developments(...)` | Public explainable recommendations with match score and data confidence. No email required. |
| `get_development_data(development_name, user_email)` | Metadata + signed PDF links for ONE dev. **Requires email** (gatekeeper). Instructs LLM to act as assistant + offer callback. |
| `request_callback(user_email, development_name?, phone?, notes?, preferred_contact?, wants?)` | Arrange agent callback. Phone is OPTIONAL (privacy). Captures **structured intent** (`wants = [unit_prices, hoa_estimate, site_visit, financing, floor_plans, rental_projection]`). |
| `compare_developments(names, currency)` | Public side-by-side comparison table (price, delivery, unit types, amenities, docs). Official documents remain gated. |

---

## 5. Key design decisions (do not regress)

> **Full design:** see [`ARCHITECTURE.md`](ARCHITECTURE.md) and
> [`NORMALIZATION.md`](NORMALIZATION.md). The decisions below are the locked core.

1. **Separate from the legacy `/REAIupdate` pipeline** — the MCP core reads
   `basetotal_snapshot.json`, `dev_data/*.json`, and `exchange_rates.json` as
   seeds, uses SQLite as its operational store, and never writes to Qdrant.
   Routine MCP Webflow adapters write only reviewed or staged content. The
   explicit compatibility helper for MCPs items can create and publish, but is
   not called by routine ingestion. **Qdrant is optional, never a dependency** —
   the MCP remains self-contained and self-refreshing.
2. **SQLite catalog** — fast, local, no network. Not Qdrant (avoids the
   payload-bloat pain of the website pipeline).
3. **Email gatekeeper** — `get_development_data` requires a valid email.
   Dummy patterns rejected (`test@`, `example.com`, etc.).
4. **Signed expiring links** — nginx `secure_link` MD5 scheme, 24h TTL.
   Signed=200, unsigned=403, expired=410.
5. **Compressed-only storage** — PDFs via Ghostscript, images via WebP
   (1600px, quality 80). Originals deleted. **This is critical** — raw images
   were ~230GB projected; WebP brings full catalog to ~10-15GB.
6. **Deliberately simple extraction** — NOT re-engineering `price_updater`.
   Only extract: price_range, currency, unit_types, amenities, description,
   confidence. PDF links are the source of truth for exact prices.
7. **Honest quality signal** — `confidence` (0-1) per extraction. Below 0.7 →
   markdown shows "⚠️ data quality: partial" banner.
8. **Ethical lead capture** — never withhold/misrepresent info to pressure a
   callback. Phone is optional; respect `preferred_contact`.
9. **Currency: MXN default, USD fallback** — store prices in their **original
   currency + amount**; **convert at query time** with the current
   `exchange_rates.json`. **MXN is the default**; **USD only when no MXN price
   list exists**. Never store a static converted price.
10. **Incremental refresh** — the scanner tracks `md5` + `modifiedTime` and only
    reprocesses new/changed files (adapted from `news_processor`). Price ranges
    and delivery status update automatically as docs change.
11. **Coverage over depth** — info on all developments, even if less accurate.
    Granularity (unit prices, geocoding, HOA) is the heavy pipeline's job; the
    MCP uses every gap as a **callback opportunity**.

---

## 6. Infrastructure (already configured)

### nginx secure_link serving
- `/MCP/.env`: `MCP_LINK_SECRET=<random hex>`, `MCP_PUBLIC_BASE_URL=https://static.casamigo.net/mcp`
- nginx `location /mcp/` in `chat.casamigo.net` (static.casamigo.net):
  `alias /MCP/storage/`, `secure_link $arg_md5,$arg_exp`
- **The signed URI includes the `/mcp/` prefix** (nginx `$uri` includes it).
- Backup of original config: `chat.casamigo.net.bak-mcp`

### VS Code MCP integration
- `/REAIupdate/.vscode/mcp.json` registers `casamigo` server (stdio,
  `/MCP/bin/launch_mcp.sh`).
- Tested from Copilot Chat: `get_development_data('AAK', 'ben@jamin.io')` works.

### PM2
- `ecosystem.config.js`: `mcp_server` + `mcp_scanner` apps.
- **Not yet started** — see "Next steps".

---

## 7. Environment / secrets

- `.env` loaded from `/REAIupdate/.env` (shared secrets: OpenRouter, Drive,
  Brevo) + `/MCP/.env` (MCP-specific: `MCP_LINK_SECRET`, `MCP_PUBLIC_BASE_URL`).
- **Drive auth:** OAuth `token.json` (user delegation) CAN access public
  folders; service account CANNOT. `token.json` exists at `/REAIupdate/token.json`.
- **OpenRouter key** shared with REAI pipeline (used for Zerox OCR + extraction).
- **Brevo** for lead emails (gated by `MCP_LEAD_EMAIL_ENABLED`).

---

## 8. Known issues / gotchas

1. **Only 3 devs crawled.** `search_by_criteria` returns few results. Need full
   crawl for real value.
2. **`MCP_LINK_SECRET`** is set in `/MCP/.env` — keep it secret. If rotated,
   must update nginx config too.
3. **urllib default UA gets 403** from Cloudflare on signed links — test
   artifact only; browsers/curl get 200.
4. **Image folder paths** for the 3 already-crawled devs are under
   `images/video_tour/` (from an earlier classifier bug). Cosmetic; new crawls
   use `images/other/`.
5. **`dev_data/Spirit_Condos_1904.json`** is malformed (pre-existing) — skipped
   with warning.
6. **deepseek-v4-flash truncation:** caps input text at 3000 chars + JSON
   repair (`_repair_json`) + retry with 2× budget. Don't remove these.
7. **`currency` param shadows module** in `server.py` — module aliased as `cur`.

---

## 9. Next steps (priority order)

1. **Full crawl** — `MCP_CRAWL_LIMIT=0` (or batch). Storage now feasible
   (~10-15GB). Run `scripts/crawl_basetotal_pdfs.py --limit N` in batches.
2. **Full extraction** — `scripts/extract_basetotal_text.py --all` after crawl
   (cheap LLM, pennies).
3. **Start PM2 daemons** — `pm2 start /MCP/ecosystem.config.js` (mcp_server +
   mcp_scanner).
4. **Registry packaging** — Smithery/Glama listing (needs HTTP transport, built
   via `--http` flag) + Dockerfile + `pyproject.toml` console entry.
5. **Lead email enablement** — set `MCP_LEAD_EMAIL_ENABLED=true` +
   `MCP_LEAD_EMAIL_RECIPIENTS` when ready.
6. **LlamaParse comparison** — only if image-only price-list OCR quality matters
   (currently Zerox loses table structure on image-only PDFs).
7. **Separate callback notification** — higher-priority email/SMS for callbacks
   (currently reuses lead email path).

---

## 10. Useful commands

```bash
# Seed catalog (no crawl)
cd /MCP && PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --seed-only

# Crawl N developments (validation default = 5)
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --limit 5

# Crawl everything
MCP_CRAWL_LIMIT=0 PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py

# Structured extraction
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/extract_basetotal_text.py --all

# Inspect catalog
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py overview
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py dev aak
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py extract aak
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py leads

# Run MCP server (stdio)
/MCP/bin/launch_mcp.sh

# Incremental scanner (one cycle)
/MCP/bin/launch_scanner.sh --once

# Run the test suite
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests -v
```

---

## 12. Implementation status (2026-08-01)

The architecture from `ARCHITECTURE.md` is implemented in phases (see
`PHASES.md` for the full audit log). All phases committed to git.

| Phase | Deliverable | Status |
|---|---|---|
| 0 | Git init, `.gitignore`, baseline | ✅ |
| 1 | `normalize.py` — amenities, delivery, price, location | ✅ |
| 2 | Incremental refresh scanner (md5, re-extract, delivery recompute, fresh_tag) | ✅ |
| 3 | Structured callback intent (`wants[]`) | ✅ |
| 4 | `compare_developments` tool | ✅ |
| 5 | Search on basic fields + no-data handling | ✅ |
| 6 | Final audit + docs | ✅ |

**Test suite:** 58 tests, all passing (`tests/test_normalize.py`,
`tests/test_scanner.py`, `tests/test_leads.py`, `tests/test_compare.py`,
`tests/test_search.py`).

**New/changed modules:** `mcp_server/normalize.py` (new), `mcp_server/db.py`
(migrations: `delivery_date`, `delivery_status`, `fresh_tag`, `callback_wants`),
`mcp_server/leads.py`, `mcp_server/catalog.py`, `mcp_server/server.py`,
`scripts/scan_mcp_updates.py`.

---

## 13. Dependencies

- Python 3.10 (uses `/REAIupdate/reai-venv`)
- `mcp` SDK 2.0.0 (installed) — **NOTE: no `FastMCP` in v2; use `MCPServer`**
- `google-api-python-client`, `PyMuPDF`, `Pillow`, `openai`, `requests`,
  `python-dotenv`
- System: `ghostscript` (gs), `poppler-utils` (pdftoppm)
- nginx with `--with-http_secure_link_module`
