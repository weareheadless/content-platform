# Archive — legacy-2026-10-06

Files moved here on **2026-10-06** because they belong to the retired legacy
Qdrant pipeline (`orchestrators/orchestrator.py` + `pipeline/price_updater.py`
and friends), which is no longer scheduled or running. Nothing was deleted.

Rollback: move any file back to its original path (listed below) and restart
whatever referenced it. All entries were verified to have no references from
live PM2 processes or cron before archiving.

## bin/ (legacy pipeline launchers)

| File | Original path |
|---|---|
| launch_orchestrator.sh | /REAIupdate/bin/launch_orchestrator.sh |
| launch_orch.sh | /REAIupdate/bin/launch_orch.sh |
| launch_orchestrator_updater.sh | /REAIupdate/bin/launch_orchestrator_updater.sh |
| launch_priceupdater.sh | /REAIupdate/bin/launch_priceupdater.sh |
| launch_priceupdater.py | /REAIupdate/bin/launch_priceupdater.py |
| launch_devprocessor.sh | /REAIupdate/bin/launch_devprocessor.sh |
| launch_imageprocessor.sh | /REAIupdate/bin/launch_imageprocessor.sh |
| launch_webflowsync.sh | /REAIupdate/bin/launch_webflowsync.sh |
| launch_seo_listings.sh | /REAIupdate/bin/launch_seo_listings.sh |
| launch_1dev.sh | /REAIupdate/bin/launch_1dev.sh |

`launch_priceupdater.sh` and some of its siblings contain embedded
credentials; they were deliberately kept out of the GitHub snapshot
(see `MIGRATION-NOTES.md` in the repo).

## intelligence/

| File | Original path | Why |
|---|---|---|
| generate_market_ticker.py | /REAIupdate/intelligence/generate_market_ticker.py | Superseded by `generate_market_tickerv2.py` (the one the daily cron runs) |

## Still live (not archived)

- `pipeline/price_updater.py`, `pipeline/dev_processor.py`, `seo/*`,
  `webflow/webflow_sync.py` — kept in place for reference; they are only
  reachable via the archived launchers/orchestrator, which are not scheduled.
- `monitoring/price_monitor.py` — file kept; its cron entry was disabled
  2026-10-06 (superseded by the MCP scanner). See crontab backup.

## scripts/ (2026-10-06, second pass — one-off Qdrant/Webflow migration relics)

| File | Original path | Why |
|---|---|---|
| migrate_webflow_news_to_qdrant.py | /REAIupdate/scripts/migrate_webflow_news_to_qdrant.py | one-time 2026-07 migration, completed |
| purge_webflow_news_collection.py | /REAIupdate/scripts/purge_webflow_news_collection.py | one-time Webflow Marketing purge, completed |
| backfill_news_media.py | /REAIupdate/scripts/backfill_news_media.py | one-off media backfill; no references |
