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
(see the 2026-10-06 migration notes in git history).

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

## pipeline/ (2026-10-06 — news_processor retired)

| File | Original path | Why |
|---|---|---|
| news_processor.py | /REAIupdate/pipeline/news_processor.py | Drive→Qdrant news writer. All live readers migrated to MCP `wire_items` (Pulse feed, ticker, weekly report, blog snapshot, property-page endpoints); PM2 process stopped and deleted. Rollback: move back + `pm2 start pipeline/news_processor.py --name news_processor` + set WIRE_SOURCE=qdrant. |
