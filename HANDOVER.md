# Casamigo MCP — Handover

> **Date:** 2026-08-02
> **Audience:** Next AI agent continuing this project
> **Location:** `/MCP`
> **Read first:** `PROJECT_STATUS.md`, `ARCHITECTURE.md`, `NORMALIZATION.md`, `PHASES.md`

---

## 1. What this project is

A self-contained backend that crawls BaseTotal Google Drive folders, classifies
and downloads documents (brochures, price lists, availability maps, ...),
extracts text cheaply (PyMuPDF + Zerox OCR fallback), compresses everything
(PDF → Ghostscript, images → WebP), and exposes the data through an **MCP
server** so an LLM can answer real-estate queries.

**Core value:** The LLM gets structured metadata + signed PDF links, never the
PDF content itself. Every data request captures a lead (email), and users can
request a callback.

---

## 2. Current state (measured 2026-08-02)

| Metric | Value |
|---|---|
| Developments seeded | **698** |
| Developments with Drive folder | ~613 |
| Developments crawled | **21** |
| Documents cataloged | **356** |
| Structured extractions | **64** |
| Leads captured | **20** |
| Valid developments (location+price+amenities) | **9** |
| Storage used | ~1.5 GB |

**MCP server is LIVE and tested** in VS Code Copilot Chat. All tools work:
`search_developments`, `compare_developments`, `get_development_data`,
`request_callback`.

---

## 3. Architecture

```
[Google Drive folders] (613 devs)
        │
        ▼
scripts/crawl_basetotal_pdfs.py   ← crawl (budgeted, sub-development aware)
        │  scan → classify → select → download → compress → extract text
        ▼
/MCP/storage/{dev_slug}/docs|images|text/
        │
        ▼
SQLite catalog  /MCP/data/mcp_catalog.db
  ├─ developments (698)
  ├─ documents   (356)
  ├─ extracted   (64)
  ├─ leads       (20)
  └─ crawl_state
        │
        ▼
mcp_server/server.py  (MCP server, stdio + streamable HTTP)
        │
        ▼
[LLM client: VS Code Copilot Chat / Claude / Cursor]
```

### Key modules
- `mcp_server/config.py` — central config (env-driven)
- `mcp_server/db.py` — SQLite catalog + migrations
- `mcp_server/drive.py` — Drive auth + listing + download
- `mcp_server/classifier.py` — regex classification + `select_files_for_download` (budget)
- `mcp_server/tree.py` — compact folder tree builder (for LLM structure analysis)
- `mcp_server/structure_classifier.py` — LLM sub-development detection
- `mcp_server/extractor.py` — text extraction (fitz + Zerox OCR)
- `mcp_server/extract_info.py` — cheap LLM structured extraction
- `mcp_server/validation.py` — post-crawl completeness gate
- `mcp_server/catalog.py` — resolver + search + compare + payload
- `mcp_server/server.py` — MCP server (tools)
- `mcp_server/leads.py` — lead capture + callbacks
- `mcp_server/normalize.py` — field normalization (amenities, delivery, price, location)

---

## 4. MCP tools (all tested working)

| Tool | Purpose |
|---|---|
| `get_development_data(name, email)` | Metadata + signed PDF links. **Requires email** (gatekeeper). |
| `search_developments(query)` | Find devs by name/location. |
| `search_by_criteria(...)` | Filter by location, price, bedrooms, amenities, delivery_status, property_type. |
| `compare_developments(names, currency, email)` | Side-by-side comparison table. |
| `request_callback(email, dev?, wants?, ...)` | Arrange agent callback with structured intent. |

---

## 5. What was just done (this session)

### 5.1 OAuth token fixed
- **Problem:** Google revoked the refresh token (`invalid_grant`), so the crawl
  fell back to the service account (which can't access public folders).
- **Fix:** User **published the OAuth app to production** in Google Cloud
  Console (stops 7-day refresh-token expiry), then regenerated the token.
- **Token location:** `/REAIupdate/token.json` (config reads this path).
  A copy also exists at `/MCP/token.json` (untracked, gitignored).
- **Verified working:** Drive auth succeeds, lists 2420 files from agama folder.

### 5.2 Crawl budget (structural fix)
- **Problem:** crawler downloaded thousands of files (4000+ docs, 2.1 GB).
- **Fix:** `select_files_for_download` enforces a per-dev budget:
  - `MAX_FILES_PER_DEV=20` (hard cap)
  - `MAX_IMAGES_PER_DEV=12`
  - `MAX_OTHER_DOCS_PER_DEV=3`
  - `MAX_DOCS_PER_TYPE=2` (e.g. 2 brochures max)
- **Result:** 21 devs crawled, 356 docs, ~20 docs/dev.

### 5.3 Sub-development detection (LLM folder-tree analysis)
- **Problem:** some folders contain multiple developments (e.g. `agama` has
  KUNE, SONNI, DUNA sub-folders).
- **Fix:** `tree.py` builds a compact folder tree (folder names + file counts +
  sample files). `structure_classifier.py` sends it to the LLM to identify
  complete sub-developments. Wired into the crawler.
- **Rule:** we list properties, not developers. Sub-developments that already
  exist are skipped; new ones are created; duplicate hierarchies are flagged
  for review (not crawled until reviewed).

### 5.4 Validation gate
- `validation.py` checks each dev has: location, price/description, amenities.
- `inspect_catalog.py validate` CLI to run it.
- **Current:** 9/21 crawled devs are valid. The gap is "missing amenities."

### 5.5 Amenity extraction issue (IN PROGRESS — see §6)
- **Problem:** 12/21 crawled devs have price/description but **no amenities**.
- **Root cause:** image-heavy brochures (Issuu links, thin text layer of
  200-600 chars) skip OCR because `TEXT_MIN_CHARS` was 200. The amenities are
  in the images, not the text layer.
- **Fix started:** raised `TEXT_MIN_CHARS` to 1000 (in `config.py`, uncommitted)
  and created `scripts/re_extract_text.py` (untracked) to re-OCR sparse docs.

---

## 6. NEXT STEPS (priority order)

### 6.1 Finish the amenity extraction fix (IN PROGRESS)
The `TEXT_MIN_CHARS` was raised to 1000 and `scripts/re_extract_text.py` was
created but **NOT yet run or committed**. The new AI should:

1. **Run the re-extraction** to OCR the image-heavy brochures and capture
   amenities:
   ```bash
   cd /MCP && PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/re_extract_text.py --all
   ```
   This re-OCRs docs with sparse text (< 1000 chars) via qwen, then re-runs
   the LLM extraction to fill amenities.
2. **Verify** the valid count improves:
   ```bash
   PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py validate
   ```
3. **Commit** the changes:
   ```bash
   cd /MCP && git add mcp_server/config.py scripts/re_extract_text.py && git commit -m "fix(extract): OCR image-heavy brochures to capture amenities"
   ```

### 6.2 Full crawl
- Only 21/613 devs crawled. Run the full crawl in batches:
  ```bash
  # Crawl next N devs (budgeted, sub-development aware)
  cd /MCP && for slug in <slugs>; do PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --slug "$slug"; done
  ```
- Then run extraction: `scripts/extract_basetotal_text.py --all`
- Then validate: `scripts/inspect_catalog.py validate`

### 6.3 Start PM2 daemons
- `pm2 start /MCP/ecosystem.config.js` (mcp_server + mcp_scanner)

### 6.4 Registry packaging (later)
- Smithery/Glama listing (needs HTTP transport via `--http` flag) + Dockerfile
  + `pyproject.toml` console entry.

---

## 7. Uncommitted changes (commit these)

```
 M mcp_server/config.py          # TEXT_MIN_CHARS 200 -> 1000
?? scripts/re_extract_text.py    # new re-extraction script
?? token.json                    # OAuth token (gitignored — do NOT commit)
```

**IMPORTANT:** `token.json` is a secret — it's gitignored. Do NOT commit it.

---

## 8. Key design decisions (do not regress)

1. **Separate from `/REAIupdate`** — MCP only *reads* seeds (BaseTotal snapshot,
   `dev_data/*.json`, `exchange_rates.json`). Never writes to Qdrant/Webflow.
2. **SQLite catalog** — fast, local, no network.
3. **Email gatekeeper** — `get_development_data` requires a valid email.
4. **Signed expiring links** — nginx `secure_link`, 24h TTL.
5. **Compressed-only storage** — PDFs via Ghostscript, images via WebP.
6. **Per-dev download budget** — max 20 files/dev, key docs prioritized.
7. **We list properties, not developers** — sub-developments are separate.
8. **Honest quality signal** — `confidence` (0-1), below 0.7 → partial banner.
9. **Ethical lead capture** — never withhold info to pressure a callback.
10. **Currency: MXN default, USD fallback** — store original, convert at query time.

---

## 9. Known issues / gotchas

1. **OAuth token** — now published to production + regenerated. Should last.
   If it expires again, re-run `/REAIupdate/scripts/generate_drive_token.py`.
2. **Image-heavy brochures** — many have thin text layers; need OCR (qwen) to
   capture amenities. This is the current fix in progress.
3. **Bad folder IDs in seed data** — some devs (e.g. adora) have stale/truncated
   Drive folder IDs → 404. Expected with outdated seed data.
4. **`deepseek-v4-flash` truncation** — caps input at 3000 chars + JSON repair.
   Don't remove these.
5. **`currency` param shadows module** in `server.py` — module aliased as `cur`.
6. **`MCP_LEAD_EMAIL_ENABLED` is off** — leads stored but not emailed. Enable
   when ready.

---

## 10. Useful commands

```bash
# Crawl a single dev
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py --slug <slug>

# Re-extract text for sparse docs (amenity fix)
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/re_extract_text.py --all

# Structured extraction
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/extract_basetotal_text.py --all

# Validate
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py validate

# Inspect
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py overview
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python scripts/inspect_catalog.py dev <slug>

# Run MCP server (stdio)
/MCP/bin/launch_mcp.sh

# Tests
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests -v
```

---

## 11. Dependencies

- Python 3.10 (`/REAIupdate/reai-venv`)
- `mcp` SDK 2.0.0 (`MCPServer`, no `FastMCP`)
- `google-api-python-client`, `PyMuPDF`, `Pillow`, `openai`, `requests`, `python-dotenv`
- System: `ghostscript` (gs), `poppler-utils` (pdftoppm)
- nginx `secure_link`
- **OAuth token:** `/REAIupdate/token.json` (published to production)
