# OPERATIONS — what runs where (as of 2026-10-06)

One host runs several projects under a **single PM2 daemon** plus the `admin`
user's crontab. This file is the source of truth for *what process reads what,
writes what, and on what schedule*. When a job changes, update this file.

Host: the production box (`216.238.93.99`). PM2 processes span four projects:
**MCP**, **REAIupdate**, **SEO** (`/SEO`), **FYE** (`/FYE`). Only MCP and
REAIupdate are described here.

---

## 1. Target architecture (agreed direction)

```
brokercenter.net/basetotal  (source scanner)
        │  sync_basetotal (Mon 06:00 cron)
        ▼
basetotal_snapshot.json + dev_data/*.json
        │  MCP seed observation (mcp_scanner)
        ▼
Google Drive ── scanned once per change ──► extract → SQLite catalog
        │
        ├──► Webflow "MCPs" collection        (LLM-consumable records)
        ├──► mcp_admin human validation        (fill gaps, review)
        │         └──► Webflow Property Listings (public)
        └──► Pulse metrics (/api/pulse)
        
Continuous re-scan (mcp_scanner):
  new price list / photos    → auto-update linked Property Listing
  price list removed         → change listing status          [TODO]
```

Principles:

1. **One scanner.** MCP (`mcp_scanner`) is the only process that reads the
   developer Drive folders. Legacy Drive scanners are retired once their
   consumers are migrated.
2. **Extract once.** A file is extracted when it appears/changes; nothing
   re-extracts unchanged files.
3. **Price lists are published by URL**, not re-derived for the public page:
   a new price list swaps the `price-list-url` field on the Webflow listing.
   (The catalog still extracts structured prices for Pulse/LLM use.)
4. **Public output flows only through Webflow** (MCPs collection first,
   Property Listings after human validation).

---

## 2. MCP — the new core (`/MCP`)

SQLite catalog: `/MCP/data/mcp_catalog.db`
Document storage: `/mnt/storage/mcp_storage/{slug}/{docs,images,text,videos}/`
Logs: `/mnt/storage/mcp_logs/`

| PM2 process | Command | Cadence | Writes |
|---|---|---|---|
| `mcp_scanner` | `scripts/run_mcp_scanner.py --cycle-seconds 3600 --poll-seconds 2` | hourly + picks up queued manual runs every 2s | catalog, change events, Webflow MCPs, job queue |
| `mcp_jobs` | `scripts/run_catalog_jobs.py --poll-seconds 5` | 5-second poll | catalog, Webflow (initial_ingest, publish jobs) |
| `mcp_server` | `mcp_server/server.py` | daemon | MCP protocol endpoint for LLMs |
| `mcp_landing` | `web/landing.py` | daemon, `127.0.0.1:8766` | dynamic listing pages; proxied at `static.casamigo.net/MCP/` |
| `mcp_admin` | `web/admin.py` | daemon, `127.0.0.1:8767` | human validation, review cases, publishing workflow |

Scanner cycle (per `mcp_server/scanner_service.py`):

1. Drive preflight → seed observation (`seeds.seed_catalog()` reads
   `basetotal_snapshot.json` + `dev_data/*.json`).
2. For each mapped, active development: Drive snapshot → file diff
   (`_file_changes`) → ingest new/changed files (`scan_mcp_updates.py::process_new_files`,
   which still contains the reusable ingest implementation).
3. If files were ingested: `sync.sync_development()` (price/amenity extraction),
   `webflow_service.patch_linked_content()` (MCPs collection), then
   `operations_service.queue_automatic_listing_update()` for an
   **already-live** Property Listing.
4. Rebuild operations projection.

**Verified 2026-10-06 (production):** right after the scanner was restarted,
jobs 197–200 (`aldea-kalan`, `aldea-mayab`, `alux-33`, `amare`) queued and
completed automatically. Job 197 published the documentation item with the
newest `price-list-url` (Webflow CDN file, `isDraft: false`) — i.e. a new price
list reaches the live listing without manual intervention.

Key code:

- `mcp_server/scanner_service.py` — tracked scanner cycle
- `scripts/scan_mcp_updates.py` — ingest implementation (imported by the
  scanner; its own standalone daemon loop is **not** used in production)
- `scripts/crawl_basetotal_pdfs.py` — ingest-only crawl used by
  `initial_ingest` jobs
- `mcp_server/sync.py` + `price_sqm.py` — the one extraction core
- `mcp_server/webflow_service.py` — Webflow MCPs + Property Listings.
  `DOCUMENTATION_FIELD_BY_TYPE = {"price_list": "price-list-url", ...}`
- `mcp_server/pulse.py` — read-only Pulse metrics builder (SQLite)
- `mcp_server/wire.py` + `scripts/generate_wire.py` — Pulse wire generator
  (see §4)

**Pulse wire generator (added 2026-10-06).** `scripts/generate_wire.py` runs
from cron every 15 minutes (`*/15`). It is watermark-based (`wire_state:
event_cursor`): it groups new `change_events` per development and makes **one
LLM call per development that has a newsworthy change** — zero calls on runs
with nothing new. Image-only changes (construction/showroom photos) produce a
deterministic card with no LLM call. Storage: `wire_items` table; wire images
are copied to `/mnt/storage/reai_images_webp/wire/` and served under
`/property-images/wire/`. History was backfilled from Qdrant
(`--backfill-qdrant`, 953 items, no LLM). Gate: `MCP_WIRE_ENABLED` in
`/MCP/.env`.

---

## 3. REAIupdate — legacy Qdrant + live glue (`/REAIupdate`)

Qdrant collections (legacy): `rivieramaya-reai`, `seo_optimized_listings`,
`development_events`, `file_processing_state`.

| Job | Kind | Cadence | Writes | Status |
|---|---|---|---|---|
| ~~`news_processor`~~ | — | — | — | **retired 2026-10-06** — PM2 removed, archived (`/REAIupdate/archive/legacy-2026-10-06/pipeline/news_processor.py`); every live reader now uses MCP `wire_items` |
| `admin_app` | PM2 daemon, uvicorn `:8002` | daemon | `/api/news/feed` (Qdrant), `/api/pulse*` (MCP SQLite), `/admin` | live |
| `sync_basetotal` | cron | Mon 06:00 | `data/basetotal_snapshot.json` (scrapes `brokercenter.net/basetotal`) | live — **feeds MCP seeds** |
| `price_monitor` | cron | daily 04:00 | Qdrant price-list URL fields + triggers legacy update | **disabled 2026-10-06** (cron commented out; superseded by the MCP scanner. Backup: `ops/archive/crontab-admin-2026-10-06.bak`) |
| `city_brochures_weekly_refresh` | PM2 `cron_restart: 30 6 * * 1`, `autorestart:false` (stopped between runs is normal) | Mon 06:30 | `/CASAMIGO/personal/*.html`, staged Webflow EN/ES HTML | live |
| `market_data_weekly` | cron | Mon 07:00 | legacy Qdrant/Webflow market benchmark | live |
| `weekly_report` | cron | Mon 08:00 | Webflow blog report | live |
| `generate_market_ticker` | cron | daily 12:00 | homepage ticker (reads Qdrant via `lib/news_store`) | live |
| `dealwidget` | cron | daily 03:00 | daily pick widget | live |
| `exchange_rate` | cron | daily 02:00 | `data/exchange_rates.json` | live |
| Legacy orchestrator pipeline (`orchestrators/orchestrator.py` → `price_updater.py`, `dev_processor.py`, `seo/*`, `webflow/webflow_sync.py`, …) | — | **not scheduled / not running** | legacy Qdrant collections | **dead — launchers archived 2026-10-06** to `/REAIupdate/archive/legacy-2026-10-06/` (manifest copied to `ops/archive/`). Rollback = move files back. |

Note: the legacy launchers in `bin/launch_*.sh` embed credentials directly.
Those files are excluded from this repo and must be rotated and sanitized
(see `MIGRATION-NOTES.md`).

---

## 4. Pulse page (live at `casamigo.net/pulse`)

The published page is the new terminal UI. It reads **two** sources:

| Element | Endpoint | Backed by |
|---|---|---|
| metrics (median asking price, coverage, counts) | `/api/pulse.json` → `admin_app` | `/MCP/data/mcp_catalog.db` via `mcp_server/pulse.py` (cached 900s) |
| "development wire" headlines | `/api/news/feed` → `admin_app` | **MCP `wire_items` since 2026-10-06** (`WIRE_SOURCE=mcp` in `/REAIupdate/.env`; rollback: set `qdrant` + restart `admin_app`) |
| standby verification endpoint | `/api/wire` / `/api/wire.json` | same `wire_items`; same shape as the feed for side-by-side checks |
| assets (JS/CSS) | release bundle served from `static.casamigo.net` | see §5 — deployment path is manual/unverified |

`pulse_dashboard.js` polls the feed every 15s. The cutover was verified
1:1 (first 100 items over 90 days matched the Qdrant feed exactly apart from
the one newly generated card). `news_processor` keeps running for its other
consumers — homepage ticker, daily dashboard, weekly report, property-page news
— until those are migrated (Phase 3).

---

## 5. Static assets and CSS

Nginx (`/etc/nginx/sites-available/static.casamigo.net.conf`) serves:

| URL | From |
|---|---|
| `/city-css/` | `/mnt/storage/reai_assets/city/` (short TTL so updates show quickly) |
| `/assets/` | `/mnt/storage/reai_assets/` |
| `/property-images/`, `/floor-plans/`, `/unit-images/`, `/documents/`, `/videos/` | `/mnt/storage/reai_*` |
| `/mcp/` | `/MCP/storage/` (signed, expiring links) |
| `/MCP/` | `mcp_landing` on `127.0.0.1:8766` |
| `/api/news/`, `/api/pulse*` | `admin_app` on `127.0.0.1:8002` |

**Target: move `/city-css/` and `/assets/` to Cloudflare (R2/CDN)** and retire
the nginx aliases once each embed is switched. No scheduler currently publishes
CSS; updates are manual/staged. Confirm the exact deploy path for the Pulse
release bundle before changing anything.

---

## 6. Overlaps and legacy inventory

| Overlap | Current state | Decision |
|---|---|---|
| Drive scanning | `news_processor` (news → Qdrant) and `mcp_scanner` (catalog → SQLite) both read the same folders | consolidate on `mcp_scanner` (Phase 3) |
| Price-list change detection | `price_monitor` (daily, Qdrant) vs `mcp_scanner` (hourly, SQLite + Webflow auto-update) | **resolved 2026-10-06**: MCP auto-update verified in production; `price_monitor` cron disabled |
| Pulse producers | metrics from MCP, wire now MCP too | **Pulse cut over 2026-10-06**; remaining `development_events` consumers migrate per-consumer (Phase 3) |
| Legacy pipeline | `orchestrator.py` + `price_updater.py` etc. unscheduled dead code | launchers archived 2026-10-06; modules kept for reference |
| Market ticker | `generate_market_tickerv2.py` live; v1 archived 2026-10-06 | keep only v2 |

---

## 7. Migration plan (production-safe)

**Phase 0 — done (2026-10-06)**
- Replaced the stale stopped `mcp_scanner` PM2 entry (old
  `scan_mcp_updates.py` command) with `scripts/run_mcp_scanner.py` per
  `/MCP/ecosystem.config.js`; scanner verified online; `pm2 save` updated.

**Phase 1 — this repo (clarity, no runtime change)**
- Monorepo snapshot of `mcp/` + `reaiupdate/` sources with runtime data and
  secrets excluded; this OPERATIONS.md as the map.
- Rotate every credential that was embedded in excluded legacy files or
  exposed during investigation (do this on the host, not in this repo).

**Phase 2 — quick wins (completed 2026-10-06)**
1. ✅ Verified the MCP listing auto-update publishes `price-list-url`
   end-to-end (job 197, `aldea-kalan`; documentation item live on Webflow CDN).
2. ✅ `price_monitor` cron disabled (commented; backup in `ops/archive/`).
3. ✅ 10 legacy launchers + `generate_market_ticker.py` (v1) archived to
   `/REAIupdate/archive/legacy-2026-10-06/`; the old `scan_mcp_updates.py`
   standalone daemon loop now refuses to start without `--legacy-daemon`, and
   `mcpctl.py scan` routes daemon mode to `run_mcp_scanner.py`.
4. ✅ Live PM2 snapshot committed at `ops/pm2-live-2026-10-06.tsv`; both
   ecosystem configs match the running app set. Known cosmetic drift: the
   running `mcp_server` instance still writes to `~/.pm2/logs` until its next
   restart, after which the config's `/mnt/storage/mcp_logs` path applies.

**Phase 3 — single scanner (completed 2026-10-06)**
- ✅ Pulse wire migrated (backfill + generator + cutover; `/api/wire` standby).
- ✅ Property-page news, ticker, weekly report, blog snapshot, Alpha Pick,
  `sync_basetotal` and the Monday benchmark all serve/write SQL
  (`price_observations`, `market_snapshots`, `city_briefs`, `wire_items`).
- ✅ `news_processor` stopped, PM2 entry removed and file archived; legacy
  Qdrant admin endpoints (`/api/listings/*`, `/api/orchestrator/*`) retired
  behind `LEGACY_ADMIN_ENABLED` (default off).
- ✅ Qdrant exported to `/mnt/storage/mcp_storage/qdrant_export/2026-10-06/`
  (8 collections). Remaining operator step: remove Qdrant credentials and
  delete the cloud instance when ready — see `QDRANT-PHASE-OUT.md`.

**Phase 4 — CDN**
- Move `/city-css/` + `/assets/` to Cloudflare R2/CDN, update embeds, then
  remove nginx aliases.

**Phase 5 — features (backlog)**
- Price list removed → automatically change listing status (user TODO).

---

## 8. Open questions

1. Exact hosting/deploy path of the live Pulse JS/CSS release bundle.
2. Should the brokercenter scrape (`sync_basetotal`) move into MCP, or stay as
   the REAI cron that feeds it?
3. `/CASAMIGO` generated city pages: keep as generated artifacts (not in repo).
4. Does `price_monitor` trigger anything beyond Qdrant URL updates
   (`trigger_external_update`)? Confirm before disabling.
