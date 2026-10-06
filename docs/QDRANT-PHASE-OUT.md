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
| Property-page news (`/api/news/listing/{slug}`, `/api/news/{dev_name}`) | `development_events` | still Qdrant | ⏳ next (simple: `sql_source.news_for_listing`) |
| Alpha Pick (`generate_daily_pickv2.py`) | `seo_optimized_listings`, `market_trends_history` | rebuilt on `price_sqm` (dev-level) | ✅ 2026-10-06 — unit-inventory stats dropped; "Availability / N units remaining" replaced by "Surface"; benchmarks = city/region medians from `price_sqm`; strategies now delta-based |
| Monday benchmark (`process_market_data.py`) | reads `seo_optimized_listings`; writes briefs/trends/market_stats | — | ⏳ next: dual-write SQL, then drop Qdrant writes/reads. No dry-run mode today |
| `news_processor` (PM2) | writes `development_events` | — | ⏳ stop after property-page endpoints migrate |

## Next steps

1. **Benchmark → SQL writes** (`city_briefs`, `market_trends`,
   `development_market_stats`) and MCP-only reads. This also fills the ticker's
   SQL macro path.
2. **Property-page endpoints** (`admin_app`) → `sql_source.news_for_listing` /
   `news_for_development`, gated like `WIRE_SOURCE`.
3. ✅ Alpha Pick rebuilt on `price_sqm` (2026-10-06): dev-level value pick,
   no unit inventory. Eligibility still re-checked live in Webflow.
4. Stop `news_processor`; archive `lib/news_store.py` + the Qdrant client
   paths; export `development_events`/`seo_optimized_listings`/`market_trends_history`
   to versioned files; remove Qdrant credentials.

## Rollback

- Per script: `REAI_SOURCE=qdrant` (env) restores the legacy reads.
- Ticker macro falls back automatically when SQL briefs are empty.
- Qdrant collections are untouched until the final export/decommission step.
