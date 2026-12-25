# Architecture: how it runs

`content-platform` is the real-estate data layer for the Riviera Maya. It is
not a website. The MCP catalog owns the facts about developments; websites
receive projections of those facts and never compute their own.

Read the plan before you change behaviour:
[`listing-pipeline-implementation.md`](listing-pipeline-implementation.md)
holds the rules for the record, the owner decisions, the execution order and
the working rules for an AI. This document is the map of what runs now. The
operator runbook is [`../mcp/AGENTS.md`](../mcp/AGENTS.md).

```
BrokerCenter list ──► candidates ──► verified Drive folder per development
                                            │ scanner (hourly): list, download, extract text
                                            ▼
                         MCP catalog (SQLite, mcp/data/mcp_catalog.db)
                         readings → resolved record (catalog/facts/price_sqm/freshness)
                │                     │                               │
                ▼                     ▼                               ▼
          MCP server (LLMs)   publication revision (frozen)    weekly city research,
                              + read_write_check text          market datasets
                                      │
                ┌─────────────────────┼──────────────────────┐
                ▼                     ▼                      ▼
     Costa Atlas (ingestion    Susi (Wix Headless       Casamigo (Payload,
     API, daily drip)          `Listings`)              operator CLI)
```

## 1. Repository layout

| Path | What it is |
| --- | --- |
| `mcp/` | The catalog: `mcp_server/` (library + MCP server), `scripts/` (workers and operator CLIs), `web/` (admin and landing apps), `tests/` |
| `reaiupdate/` | Market intelligence and generated site content (city research, market ticker, daily pick, weekly report, newsletter inputs) and the legacy admin app. Imported as the package `reaiupdate` |
| `ops/` | Migration-era tools and their tests |
| `docs/` | This document, the plan, and developer-research notes |

On the host, `/MCP` and `/REAIupdate` are symlinks into the checkout at
`/srv/content-platform`, which runs `main`.

## 2. What runs

### 2.1 Long-running processes (pm2)

| Name | Entry | Role |
| --- | --- | --- |
| `mcp_scanner` | `mcp/scripts/run_mcp_scanner.py --cycle-seconds 3600` | Hourly scan of every verified Drive folder (`scanner_service.run_cycle`): detects added, changed and removed files, downloads and extracts text, reviews images with vision within budget, syncs changed developments (`sync.sync_development(changed_only=True)`) |
| `mcp_jobs` | `mcp/scripts/run_catalog_jobs.py` | The durable job worker. Runs `pipeline_jobs` rows (`db.JOB_TYPES`): `verify_mapping`, `initial_ingest`, `remap_and_reingest`, `extract`, `validate_ready`, `publish_mcp`, `publish_listing`, `auto_update_listing`, `sync_wix_listing`, `archive_development`, `full_drive_audit`. Run exactly one; restart it after worker-code changes when no job is active |
| `mcp_server` | `mcp/mcp_server/server.py` | The MCP server that LLMs query. It reads the catalog, not a website copy |
| `mcp_admin` | `mcp/web/admin.py` | Operations UI: sources, mapping, extraction, publication, review cases |
| `mcp_landing` | `mcp/web/landing.py` | Public landing page for the MCP server |
| `admin_app` | `reaiupdate/orchestrators/app.py` (uvicorn :8002) | Legacy reaiupdate admin app |

### 2.2 Scheduled jobs (crontab, launchers in `reaiupdate/bin/`)

| When | Launcher | Does |
| --- | --- | --- |
| 06:15, 07:20, 08:25, 09:30 daily | `launch_drip_live.sh costa-atlas-824e` | `mcp/scripts/drip.py --site … --live`, 5 recovery / 3 change / 20 new per day (§5.2) |
| 02:30 daily | `launch_exchange_rate.sh` | Writes `data/exchange_rates.json` from the `fx-rates` Cloudflare Worker |
| 03:00 daily | `launch_dealwidget.sh` | Daily pick dataset (`intelligence/generate_daily_pickv2.py`) |
| 12:00 daily | `launch_generate_market_ticker.sh` | Market ticker dataset |
| Mon 07:00 | `launch_market_data_weekly.sh` | Market data processing and market monitor |
| Mon 07:30 | `launch_city_brochures_weekly.sh` | Weekly city research and packages, Spanish market desk, Wix city-guide sync |
| daily 08:00 | `monitor_city_brochures_weekly.sh` | Health check of the weekly city run |
| Mon 08:00 | `launch_weekly_report.sh` | Weekly report and blog live data |
| Mon 09:00 | `mcp/scripts/weekly_newsletter.sh` | HubSpot newsletter draft (`mcp_server.hubspot_newsletter`) |

The Susi lane of the drip (§5.3) runs at 10:40 (`launch_drip_live.sh
susimacdonald`); it is paused until the plan's Phase 3. BrokerCenter discovery
(`launch_basetotal_sync.sh`) runs daily at 06:00: a new row with its own Drive
folder becomes a candidate (`brokercenter_root.admit_new`), and the worker
verifies, promotes, ingests and extracts it with no person in the loop. The
Pulse wire (`generate_wire.py`) is on hold since 2026-12-21. `refresh_document_presence.py --apply` runs daily
at 05:50, before the drips.

### 2.3 Data

- `mcp/data/mcp_catalog.db`: the catalog (developments, documents, readings,
  `price_sqm`, facts, publication drafts and revisions, delivery obligations,
  jobs, `change_events`, review cases, model-call log).
- `mcp_storage` on disk: downloaded source files and their extracted text.
- `/var/www/reai_assets/casamigo/<name>.json`: generated site datasets, served
  as `https://static.casamigo.net/assets/casamigo/<name>.json` (§6).

## 3. The record

The rules for what a fact is are in the plan (§5 "Rules for the record" and the
owner decisions). In short: the AI reads one document at a time; code checks
that every number it gives appears in that document; the newest current document
wins; a removed document's figures leave the record; anything unstated is null
with a reason. Prices come from the newest price list per unit type, kept in the
list's own currency.

| Stage | Code |
| --- | --- |
| Discover and map | `reaiupdate/scripts/sync_basetotal.py`, `reconcile_brokercenter.py`, `development_service.create_candidate`, `mapping_service`, `structure_classifier` |
| Watch | `scanner_service.run_cycle`, `drive.list_folder_snapshot`, `scan_mcp_updates.process_new_files` |
| Read | `price_sqm.extract_price_data` (price lists, availability maps), `extract_info.extract_document_info` (other facts), `drip_vision` (images) |
| Resolve | `catalog._build_structured`, `price_sqm.current_prices`, `facts`, `freshness` |
| Confidence | computed by code (`read_write_check`, `ingestion_projection`): high/medium/low with reasons and newest source date |

`sync.sync_development` is the one extraction path; trigger scripts are thin
CLIs over it. Do not add a second one.

Operator overrides with provenance win over readings. Evidence-backed
corrections recorded in `listing_disputes` (historical) are still applied by
`catalog`/`facts` while their source manifest is unchanged.

## 4. Publication

### 4.1 Reads never extract

A consumer reads an approved, frozen revision. `catalog.build_payload` with
`require_published=True` returns the latest approved `mcp` publication; an
unpublished development is `not_published`, and the caller says so. Extraction
is reachable only from the scanner and the job worker, never from a website
sync or an MCP tool read.

### 4.2 Freshness

`freshness.state_for` gives every listing one of three states, and the price,
notice and confidence follow it together:

- `fresh`: newest dated price evidence under 90 days.
- `stale`: older than 90 days. The amount is kept with a dated notice ("Prices
  as of <date>; may have changed" / "Precios a <fecha>; pueden haber
  cambiado") and confidence is at most medium.
- `expired`: no dated evidence, or the source is gone. A Drive folder that
  fails three consecutive scans (`drive_scan_state.source_health='unreachable'`)
  or that left the root crawl is expired (D4), and so is a file-imported
  development whose every stored document Drive now refuses
  (`scripts/refresh_document_presence.py`, daily). No price is asserted;
  descriptive facts stay. The first complete scan reverses it.

With no current price list a listing publishes as "Price on request" /
"Precio a consultar". A missing price never blocks publication.

### 4.3 Locations

A map pin is never guessed. `scripts/resolve_locations.py` resolves a location
only when two sources corroborate it (a source coordinate, or a quoted street
the lookup echoes back); everything else becomes a proposal in
`catalog_review_cases` for the owner. A pin is optional for publication.

### 4.4 The publication job

`operations_service.publish_listing` queues `publish_listing`. The worker
verifies the snapshot and records the revision (`complete_mcp_publication`),
which runs `read_write_check.run(slug)`: READ extracts and verifies facts with
quotes, WRITE drafts EN and ES from verified facts only, CHECK reviews and
removes any sentence still flagged. The bundle, `verified_facts`, `confidence`
and the audit are frozen on the revision and reused for the same source
fingerprint and flow version without a model call. Recording the revision
creates delivery obligations (Wix for a linked or first-time sale listing).

Listing text never states prices, dates, availability or yields; those come
from fields (plan §6 "Websites").

## 5. Delivery

### 5.1 The adapter contract

An adapter maps a frozen revision to one destination.

1. **Deterministic.** No model call, no extraction, no free text.
2. **No fact re-derivation.** Read the projected fields as given.
3. **No synthetic prices.** A price range is source-stated; price/m² is a
   sampled market signal. Never multiply one by a surface to make a unit price.
4. **Stable identity.** Upsert by a stable id or slug, never by title.
5. **Fail closed.** A missing required field is an error or an omitted field
   with a designed empty state, never a guessed value.
6. **A row is the record, written whole** (§5.3). Only what the site owns
   (its URL, visibility and editorial flags) survives a write.
7. **A receipt for every write**: target, base revision, content hash, remote
   id, status, answerable from the store without asking the destination.

Field maps are pure (no network, no database). Tests use a fixture payload and
cover full facts, a missing price, a missing size, a conflicted field (omitted),
a price/m² value (never a unit price) and an idempotent re-publish.

### 5.2 Costa Atlas: the daily drip

`ingestion_projection.project_listing(slug, rev, site_id=…)` is the one
projection both sites receive (field table: plan §6 "Websites").
`drip_job.run` selects candidates (expired changes first, then recovery,
changes, new; expired new rows last), dry-runs them in one batch through
`ingestion_client`, and sends live only a byte-identical, clean dry-run
receipt. A batch is held only for an unexplained cleared field, a validation
error, a location downgrade or a price contradiction (D2). A 429 defers the rest
to the next run. Each run writes `drip-<site>-<date>.md`: sent, accepted, held
with reason, confidence mix, coverage and spend.

### 5.3 Susi: Wix Headless `Listings`

www.susimacdonald.com renders the Headless project (`WIX_CMS_SITE_ID`) and its
typed `Listings` collection. The legacy Editor project's `Recipes` collection
renders nothing and is not a target.

- **A row is written whole from the record** (owner, 2026-12-23). A Data v2
  `PUT` replaces the item, and the body is `wix_service.row_body`: the
  record's fields plus `SITE_OWNED_FIELDS` read from the live row (`slug`, the
  URL; `published`; `featured`; `publishedAt`; `payloadId`; `warning`,
  `warningEs`). A field the record does not state is absent from the body, so
  the write removes it: no old price, prose, city or classification survives
  on a row. The 2026-12 write-once identity, price freeze and prose pins are
  gone; a wrong value is fixed in the record.
- **Price:** today's record price (`catalog.with_current_price`: the newest
  current price list, as `price_sqm.current_prices` serves it to Atlas), not
  the figure the publication froze; no current list is "Price on request".
  Sale prices are shown in USD at the day's rate (D1, `currency.convert`);
  a rate move beyond 1% rewrites the row. Freshness can withdraw the price.
- **Spanish** is written to row columns (`titleEs`, `summaryEs`,
  `descriptionEs`, `metaDescriptionEs`, `noticeEs`, `warningEs`) by
  `wix_service.build_listings_fields`. Wix Translation Manager is not used.
- **Media:** one `heroImage` and one `gallery` of media objects
  (`_media_descriptor`); bare URLs render nothing. They are imported from the
  record's photos on every write; a record without photos clears them, and a
  record whose photos all fail to import fails the write instead.
- **Text:** only the frozen per-site text (`site_text`, brief
  `mcp/site_briefs/susimacdonald.json`), all of it, on every write. A row with
  a publication and no frozen text is held (`site_text_missing`); the
  developer's raw description is never listing prose.
- **No publication:** a current source is not written; it needs
  `publish_listing`. An expired one (D4) is *withdrawn*
  (`wix_service.withdrawn_row`): name, location, classification, the expired
  notice, price on request and confidence; where the record is silent it keeps
  the live row's photos, specs and the prose that passes the prose rules
  (`WITHDRAWN_KEEPS`), never a price, availability or delivery.
- **Rows the catalogue does not feed** (owner, 2026-12-24): a sale/presale row
  with no catalogue link, or linked to a development with no Drive source, is
  not kept. It is hidden (`published: false`, so the site answers 301 to its
  city page, or to the catalogue's own row for a known duplicate in Susi's
  `src/lib/redirects.ts`); a sourceless development is archived (source
  suppressed) and its link retired, so nothing writes or recreates it. Resale
  and rental rows are the owner's own and stay. Done once for 54 rows; the
  pre-change rows are in the opencode-tmp `susi-val/dropped-rows-snapshot-*`.
- **Go-live** (owner, 2026-12-23): a new row is created `published: false`.
  After the write the drip reads it back and checks it against the record
  (`susi_validate.check_row`: every record-owned field equals the record's
  value or is empty when the record states none, plus both languages, prose
  rules, media objects, confidence). Only a row with no findings is shown
  (`wix_service.set_listing_published`); then both live pages must show its
  title, price and hero within `SUSI_LIVE_WAIT_SECONDS`, or it is hidden again.
  A hidden linked row is the drip's recovery class; a live row with findings
  is a change candidate. A live row is never hidden by the drip; one whose
  readback still has findings is reported `accepted_with_findings`.
  `warning`/`warningEs` are editorial; the drip never writes them.
- `scripts/susi_preview.py` must show zero defects before a write.

Verify a write by reading the item back; a sync response is not proof.

### 5.4 Casamigo: Payload

`payload_listing.py` builds the product and `productAttributes` from approved
facts only (`build_payload(require_published=True)`) and records a `casamigo`
publication revision. It is run by the operator CLI
`scripts/create_listing_in_payload.py`, not automatically. `productAttributes`
cannot be queried on the gateway, so attribute writes are create-or-exists: a
409 on a duplicate is expected.

### 5.5 Rentals

Rentals use their own Drive-to-Wix workflow,
`scripts/create_rental_listing_from_drive.py` (runbook: `mcp/AGENTS.md`). They
never go through `publish_listing`, the drip, the investment brief or Casamigo.

### 5.6 Adding a destination

Name the target (`wix:susi`, `payload:casamigo`), write the field map from the
projection down before coding, keep it pure, validate (required fields, price
has a currency, `min <= max`, safe HTML, media minimum), write the receipt, and
add fixture tests per §5.1. If a field is missing, add it to the record with
evidence; never derive it in the adapter.

## 6. Generated site content (`reaiupdate/`)

- **Weekly city research.** `reaiupdate/scripts/refresh_city_brochures_weekly.py`
  reads only the MCP catalog (`reaiupdate/mcp_city_source.py`,
  `webflow/city_intelligence_mcp.py`) and writes `<city>_city_research.json`
  (read by Wix city guides and the Susi blog) and
  `<city>_city_brochure_package.json` (Casamigo market desk). It never reads a
  website. An empty shortlist is a valid "no current inventory" result.
- **Datasets.** `reaiupdate/lib/site_publish.py` writes the market ticker, daily
  pick, weekly report, market monitor and listing signals to the static host.
  Pages keep their snapshot and swap in the current dataset at runtime. The
  Webflow mirror is retired.
- **Market intelligence** (sales progress, price position) is computed by MCP
  (`market_position.py`, `history_trend.py`) and shown on listings as numbers
  only; the narrative lives on town pages (plan §6, "Market figures").

## 7. Design rules

1. One fact store. MCP owns the facts; website copies are projections.
2. The AI reads documents; code only checks that its numbers appear in them.
3. Never invent a fact: unstated is null with a reason, and lowers confidence.
4. No synthetic unit prices.
5. No model call in an adapter.
6. A destination row is written whole from the record; only the URL and the
   site's own editorial fields are kept from it.
7. LLMs read MCP, never a website copy.
8. A document is read once per content version; a reader change never re-reads
   stored documents. No output cap is sent to a model.

## 8. Glossary

- **Development**: one property project (not a developer).
- **Document**: one source file in a development's Drive folder.
- **Reading**: the AI's transcription of one document.
- **Record / structured**: the resolved facts for a development.
- **Revision**: an immutable, approved snapshot of the record plus its frozen text.
- **Projection**: the destination-shaped view of a revision.
- **Adapter**: the deterministic mapping from a projection to a destination.
