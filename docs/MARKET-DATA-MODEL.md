# Market data: reader inventory + SQL model analysis (2026-10-06)

Follow-up to `QDRANT-PHASE-OUT.md`. Two goals: (1) the definitive list of
scripts that read market data, so migration cannot miss a consumer; (2) an
assessment of whether the SQL storage we built by mirroring Qdrant payloads is
the right long-term model for market data, history and charts.

---

## 1. Reader inventory (all generation scripts)

Legend: **live** = reached by PM2/cron today; **semi** = reachable through
`admin_app` UI/API; **dead** = no schedule and no callers (kept for reference).

### `development_events` (news/feed)

| Reader | Status | Notes |
|---|---|---|
| Pulse page `/api/news/feed` | live | migrated to `wire_items` (`WIRE_SOURCE=mcp`) |
| `/api/news/listing/{slug}`, `/api/news/{dev_name}` (property pages) | **live** | still Qdrant ← last public reader |
| Ticker v2 | live | migrated to `wire_items` (Qdrant path only as code fallback) |
| Weekly report + blog snapshot | live | migrated to `wire_items` |
| `news_processor` | **live** | writer; also reads `seo_optimized_listings` for enrichment |
| daily dashboard / ticker v1 / misc | dead | no schedule |

### `seo_optimized_listings`

| Reader | Status | Notes |
|---|---|---|
| `admin_app` `GET/PUT /api/listings/{id}*` (content, price-table, inventory, heal, changes, ES) | **semi** | legacy admin UI; reads **and writes** Qdrant |
| `admin_app` `POST /api/orchestrator/run` | **semi** | spawns the dead Qdrant pipeline on demand |
| Weekly report / blog snapshot | live | migrated (legacy branch retained) |
| Ticker v2, Alpha Pick, `sync_basetotal` | live | migrated |
| `process_market_data` | **live** | reads listings, writes `market_stats` back |
| legacy pipeline (`pipeline/*`, `seo/*`, `webflow/webflow_sync*`, `monitoring/*`, `orchestrators/orchestrator*`) | dead | unscheduled; launchers archived |
| `generate_investment_dashboard`, `generate_investment_brief`, `generate_sidebar_widget`, `daily_dashboard_generator` | dead | no schedule |

### `city_investment_briefs` + `market_trends_history`

| Reader | Status | Notes |
|---|---|---|
| Ticker v2 | **live** | `macro.city_median_pps`; SQL-first with Qdrant fallback until the benchmark writes SQL briefs |
| `generate_city_page.py`, `sync_city_pages.py` | **dead** | **no callers** (superseded by the MCP city-brochure pipeline) |
| `generate_investment_dashboard`, `generate_market_monitor`, `generate_sidebar_widget` | dead | no schedule |
| Alpha Pick | live | migrated to `price_sqm` |
| `process_market_data` | **live** | writer of both |

### `rivieramaya-reai`, `rivieramaya-guide`, `marketing_content`, `file_processing_state`

All readers/writers are dead or PM2-disabled (`price_monitor`); `news_processor`
owns `file_processing_state` only.

### Net live Qdrant surface after the current migration

1. `admin_app` `/api/news/*` legacy branch (property-page news) — **public**.
2. `admin_app` `/api/listings/*` + `/api/orchestrator/run` — legacy admin, read/write.
3. `news_processor` (writer + enrichment reader).
4. `process_market_data` (reader + writer).
5. Ticker's macro fallback (self-disabling once SQL briefs exist).

---

## 2. Does the SQL storage still make sense?

What we have today (built to mirror Qdrant quickly):

- `city_briefs(city_name PK, payload_json, updated_at)` — blob.
- `market_trends(id, city_name, snapshot_date, timestamp, payload_json, created_at)` — append-only blob.
- `development_market_stats(dev_slug PK, payload_json, updated_at)` — current-only blob.
- `price_sqm(dev_slug, drive_file_id, currency, studio..villa, size_m2_min/max, …)` — wide, one row per source document.
- `price_sqm_history(...same wide columns..., captured_at)` — wide, append on change.

Assessment: this is **Qdrant-with-SQL-syntax**. The payload blobs keep the
vector-DB habits (denormalized documents, no joins, no aggregations, client-side
sorting) and give up exactly what SQL is good at. Concretely:

1. **Blobs cannot be charted.** `payload_json.macro.regions[].asset_classes_breakdown`
   needs JSON path gymnastics for every query instead of `GROUP BY`.
2. **No history dimension in the current-state tables.** `city_briefs` and
   `development_market_stats` overwrite; only `market_trends` appends, and it
   stores opaque payloads.
3. **Wide typology columns** (`studio … villa`) make adding unit types (land,
   commercial, 4+ bed) a schema change and per-type series a `UNION` across
   columns.
4. **Mixed time semantics** — ISO strings here, epoch ints there, no
   `observed_at` (document date) vs `captured_at` (ingestion date) distinction.
5. **No provenance/quality** — an observation cannot be traced to its source
   file or flagged as an estimate.

## 3. Proposed SOTA model (star-lite, historised, chart-first)

Keep `developments` as the main dimension. Add three fact/lookup structures and
convert the wide price tables to long format. SQLite is fine for this scale
(hundreds of devs, tens of thousands of observations); the model also ports
cleanly to Postgres later.

### 3.1 Dimensions

```sql
unit_types(
  code TEXT PRIMARY KEY,            -- 'studio','1_bed','2_bed','3_bed','4_plus','penthouse','villa','land','commercial'
  label TEXT NOT NULL,
  bedrooms INTEGER,                 -- NULL = n/a
  kind TEXT NOT NULL                -- 'residential' | 'land' | 'commercial'
);
```

### 3.2 Core fact: price observations (history by construction)

```sql
price_observations(
  id INTEGER PRIMARY KEY,
  dev_slug TEXT NOT NULL REFERENCES developments(slug),
  unit_type TEXT NOT NULL REFERENCES unit_types(code),
  currency TEXT NOT NULL,           -- 'USD','MXN',...
  price_per_m2 REAL,                -- native currency, per m² (the thing price_sqm stores)
  price_total REAL,                 -- only when the source states a unit total
  size_m2_min REAL, size_m2_max REAL,
  observed_at TEXT,                 -- source document date (modified_time)
  captured_at TEXT NOT NULL,        -- when the pipeline extracted it
  source_drive_file_id TEXT,
  confidence TEXT,                  -- 'high'|'medium'|'low' | NULL
  UNIQUE(dev_slug, unit_type, source_drive_file_id, captured_at)
);
CREATE INDEX idx_price_obs_dev_type ON price_observations(dev_slug, unit_type, captured_at DESC);
CREATE INDEX idx_price_obs_captured ON price_observations(captured_at);
```

- `price_sqm` and `price_sqm_history` become **derived views** (or are migrated
  once) so existing consumers keep working during the transition.
- Charts: `SELECT captured_at, price_per_m2 FROM price_observations WHERE dev_slug=? AND unit_type=? ORDER BY captured_at`
- Current price: `VIEW current_prices = latest row per (dev_slug, unit_type)`.

### 3.3 City/zone aggregates as an explicit time series

```sql
market_snapshots(
  id INTEGER PRIMARY KEY,
  scope TEXT NOT NULL,              -- 'city' | 'zone'
  scope_key TEXT NOT NULL,          -- 'tulum' | 'tulum|aldea-zama'
  unit_type TEXT NOT NULL REFERENCES unit_types(code),
  currency TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  median_pps REAL, mean_pps REAL, min_pps REAL, max_pps REAL,
  observations INTEGER NOT NULL,
  source TEXT NOT NULL,             -- 'computed'(from price_observations) | 'imported'
  UNIQUE(scope, scope_key, unit_type, currency, captured_at)
);
CREATE INDEX idx_market_snapshots_lookup ON market_snapshots(scope, scope_key, unit_type, captured_at DESC);
```

The Monday benchmark (or a nightly job) computes rows here from
`price_observations`. Charts: one `WHERE scope='city' AND scope_key='tulum'`
query. The legacy brief payload can be **rendered from these rows** by a
builder, so consumers keep their shape without storing blobs.

### 3.4 Per-development market stats (long, historised)

```sql
development_market_stats(
  dev_slug TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  price_pps REAL, benchmark_pps REAL, benchmark_scope TEXT,  -- 'city'|'zone'
  delta_pct REAL, category TEXT,
  PRIMARY KEY (dev_slug, captured_at)
);
```

Powers the Webflow `Investment Tag` / `Delta Perc` patch and future sparklines.

### 3.5 Extensibility: signals table for future data

For metrics beyond price (absorption, availability counts, construction
milestones, promo depth), use one narrow table instead of new schemas:

```sql
market_signals(
  id INTEGER PRIMARY KEY,
  entity_type TEXT NOT NULL,        -- 'development'|'city'|'zone'
  entity_key TEXT NOT NULL,
  metric_key TEXT NOT NULL,         -- 'units_available','absorption_pct','promo_discount_pct',...
  value_num REAL, value_text TEXT,
  currency TEXT,
  observed_at TEXT, captured_at TEXT NOT NULL,
  source_drive_file_id TEXT, meta_json TEXT,
  UNIQUE(entity_type, entity_key, metric_key, captured_at)
);
```

Plus a tiny `metric_definitions(metric_key, label, unit, description)` so
charts/APIs can discover metrics without hardcoding.

### 3.6 What to do with the three blob tables we just added

- `city_briefs` / `market_trends` → keep as **rendered caches** only if a
  consumer still needs the exact payload shape (ticker does not — it needs one
  number). Otherwise generate briefs on demand from `market_snapshots` and drop
  the blob tables after the benchmark switch.
- `development_market_stats` → migrate to the long format above (add
  `captured_at`, drop `payload_json`).

## 4. Migration plan

**Status 2026-10-06:** steps 1–2 done.

1. ✅ New tables + `unit_types`/`metric_definitions` seeds + `current_prices` /
   `current_market_stats` / `current_market_snapshots` views (idempotent
   migration in MCP `db.py`).
2. ✅ `price_observations` backfilled from `price_sqm_history` (primary) plus
   current-only `price_sqm` rows: **2,476 observations**, 0 duplicates, 0
   invalid. `observed_at` comes from the source document's `modified_time`.
   Tooling: `mcp_server/market_data.py` + `scripts/backfill_price_observations.py`
   (`--dry-run`, idempotent; tests in `tests/test_market_data.py`).
3. ✅ `process_market_data` switched to SQL mode (`REAI_SOURCE=sql`, default):
   reads MCP catalog records only, writes `market_trends` + `city_briefs` +
   long `development_market_stats` + `market_snapshots`; Webflow tag patch
   unchanged; `--dry-run` added. Full run 2026-10-06: 308 snapshots across
   11 cities, 12 trends, 11 briefs, 230 development stats.
4. ✅ Ticker `city_metrics_map` reads `market_snapshots` (city / unit_type
   `all`), falling back to SQL briefs for cities without snapshots (verified:
   pps for Playa del Carmen 3995, Tulum 2827, Cancún 4684).
5. ⏳ Compatibility views for consumers that still expect the old shapes.
6. ⏳ Retire `admin_app` `/api/listings/*` + `/api/orchestrator/run` (migrate to
   MCP admin or disable), then stop `news_processor` once `/api/news/*` moves
   to `wire_items`.

Known data-quality notes from the backfill (cleanup candidates):

- Two rows carry `currency = 'USD, MXN'` (multi-currency source). Charts should
  treat unparsable currencies as 'unknown' until cleaned.
- Some developments populate `general` and a typology column with the same
  value (extractor fallback). The long format surfaces this, which is exactly
  what makes such issues visible and fixable.

## 5. Chart-readiness checklist

- Every fact carries `captured_at` (ISO UTC) — no epoch/ISO mixing.
- Every series query is `SELECT captured_at, value … WHERE dims … ORDER BY captured_at`.
- Aggregates are materialized at capture time (`market_snapshots`), so charts
  never recompute over raw history.
- Provenance (`source_drive_file_id`) on every observation for audit/backfill.
- `unit_types` / `metric_definitions` make new dimensions data, not migrations.
