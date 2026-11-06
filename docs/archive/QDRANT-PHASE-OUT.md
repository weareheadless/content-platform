# Qdrant phase-out — migration tracker

Status as of **2026-10-06**: all live *readers* of the news feed are on SQL;
two jobs remain (Monday benchmark writer, Alpha Pick). `REAI_SOURCE=sql` is the
default for migrated scripts; `REAI_SOURCE=qdrant` restores the legacy path per
script.

## SQL data layer (MCP catalog `/MCP/data/mcp_catalog.db`)

- `wire_items` — news/feed (backfilled + generated).
- `city_briefs` — replaces Qdrant `city_investment_briefs` (payload verbatim).
- `market_trends` — replaces `market_trends_history` (append-only snapshots).
- `development_market_stats` — replaces the `market_stats` patch on
  `seo_optimized_listings` rows.
- `publication_drafts (target='webflow')` supplies listing slugs for
  `property_url` derivation without Webflow API calls.
- Reader helpers: `reaiupdate/lib/sql_source.py`
  (`recent_news`, `development_index`, `city_metrics[_map]`,
  `catalog_dev_names`, `property_url`).

## Migration state per consumer

| Consumer | Was reading | Now reads | Status |
|---|---|---|---|
| `sync_basetotal.py` | `seo_optimized_listings` (membership) | `developments` via `catalog_dev_names()` | ✅ 2026-10-06, dry-run verified (765 names) |
| Homepage ticker (`generate_market_tickerv2.py`) | news + dev meta + `city_investment_briefs` | `wire_items` + `developments`/drafts; macro from `city_briefs` (falls back to Qdrant until the benchmark writes SQL briefs) | ✅ code done, verified |
| Weekly report news (`weekly_report_generator.py`) | `development_events` + `seo_optimized_listings` | `wire_items` + `developments`/drafts | ✅ code done, verified (29 items/7d) |
| Blog live snapshot (`publish_blog_live_data.py`) | `development_events` + `seo_optimized_listings` | `wire_items` + `developments`/drafts | ✅ verified (`--dest /tmp` test) |
| Pulse wire (`/api/news/feed`) | `development_events` | `wire_items` | ✅ 2026-10-06 cutover |
| Property-page news (`/api/news/listing/{slug}`, `/api/news/{dev_name}`) | `development_events` | `wire_items` via `lib.sql_source` (same `WIRE_SOURCE=mcp` flag) | ✅ 2026-10-06, verified |
| Alpha Pick (`generate_daily_pickv2.py`) | `seo_optimized_listings`, `market_trends_history` | rebuilt on `price_sqm` (dev-level) | ✅ 2026-10-06 — unit-inventory stats dropped; "Availability / N units remaining" replaced by "Surface"; benchmarks = city/region medians from `price_sqm`; strategies now delta-based |
| Monday benchmark (`process_market_data.py`) | reads `seo_optimized_listings`; writes briefs/trends/market_stats | **SQL mode** (`REAI_SOURCE=sql`, default): reads MCP records only, writes `market_trends` / `city_briefs` / `development_market_stats` / `market_snapshots`; Webflow tag patch unchanged; `--dry-run` added | ✅ 2026-10-06, full run: 308 snapshots, 12 trends, 11 briefs, 230 dev stats |
| `news_processor` (PM2) | writes `development_events` | — | ✅ retired 2026-10-06: PM2 removed, file archived |
| `admin_app` legacy Qdrant admin (`/api/listings/*`, `/api/orchestrator/run`) | reads+writes `seo_optimized_listings`, spawns legacy pipeline | blocked with HTTP 410 | ✅ retired 2026-10-06 (`LEGACY_ADMIN_ENABLED=true` + restart = rollback) |
| Qdrant data | all collections | exported to `/mnt/storage/mcp_storage/qdrant_export/2026-10-06/*.jsonl` | ✅ 2026-10-06 (8 collections) |

## Next steps (remaining)

1. **Final decommission (operator):** with the export verified, remove
   `QDRANT_URL` / `QDRANT_API_KEY` from `/REAIupdate/.env` and delete the
   Qdrant Cloud instance. Live jobs no longer use Qdrant:
   - Pulse wire / property pages / ticker / weekly / blog / Alpha Pick /
     benchmark / `sync_basetotal` all read SQL or MCP.
   - Legacy rollback paths (`REAI_SOURCE=qdrant`, `WIRE_SOURCE=qdrant`,
     `LEGACY_ADMIN_ENABLED=true`) would need credentials again — keep the
     export as the long-term archive.
2. Optional cleanup: `lib/news_store.py`, `lib/qdrant_utils.py` and the legacy
   branches can be archived once the rollback window closes.
3. Optional: replicate the Qdrant export to Cloudflare R2 with the rest of the
   storage offload.

## Rollback

- Per script: `REAI_SOURCE=qdrant` (env) restores the legacy reads.
- Ticker macro falls back automatically when SQL briefs are empty.
- Qdrant collections are untouched until the final export/decommission step.

## Investor toolbar (properties) — 2026-10-06

`generate_market_monitor.py` ("Properties Market Intelligence", Webflow slug
`investor-toolbar`, embedded on the **/properties** page) was found stale: it
read Qdrant city briefs and **was never scheduled anywhere**. Migrated to
`REAI_SOURCE=sql` (reads SQL `city_briefs` via
`sql_source.city_brief_payloads()`), run live, and added to
`launch_market_data_weekly.sh` so it refreshes every Monday after the benchmark.

Fixes applied while restoring it:

- Sell-through died with the Qdrant inventory data (MCP has no sold/units
  source, so the benchmark writes 0). The toolbar now shows the real SQL
  metrics: **median $/m² + tracked developments per city**, leader box =
  highest median.
- It patched only the primary locale; now it patches primary + ES with
  `cmsLocaleId`, publishes the item with `localeIds`, and triggers a site
  publish (localized `/es` pages only pick up CMS changes after a site publish).

Known gap: `generate_sidebar_widget.py` ("Sidebar Market Depth") expects
`top_value` / `top_volume` / `top_premium` / `type_stats` fields that the brief
payload never contained (pre-existing). It needs a rebuild from
`development_market_stats` + `market_snapshots` rather than a data-source swap.
