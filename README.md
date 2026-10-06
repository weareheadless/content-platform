# Casamigo monorepo

Source snapshot of the two production systems behind casamigo.net:

| Dir | System | Role |
|---|---|---|
| `mcp/` | `/MCP` on the host | **Current core.** SQLite catalog + scanners + MCP server + admin/landing. Feeds Webflow MCPs and Property Listings. |
| `reaiupdate/` | `/REAIupdate` on the host | **Legacy Qdrant pipeline + live glue.** `news_processor` (Pulse wire), `admin_app` (public APIs), cron jobs (BaseTotal scrape, reports, city brochures). |

**Start with [`docs/OPERATIONS.md`](docs/OPERATIONS.md)** — it maps every
process, cron job, schedule, data store, and output, and lists the overlaps
being retired.

## Repo layout

```
mcp/                  # /MCP source (no data/, storage/, logs/, *.db, secrets)
reaiupdate/           # /REAIupdate source (no venv, data/, secrets)
docs/OPERATIONS.md    # the operational map — read this
docs/PULSE-WIRE-MIGRATION.md   # Phase 3 design: MCP wire replaces news_processor
docs/CSS-CDN-PLAN.md           # Phase 4 design: assets → Cloudflare CDN
ops/status.sh         # print live PM2 + cron state (compare to OPERATIONS.md)
ops/pm2-live-2026-10-06.tsv    # PM2 snapshot at migration start
ops/archive/          # crontab backup + archive manifests (rollback paths)
MIGRATION-NOTES.md    # what was excluded and why; pending secret rotation
```

## Ground rules

1. **Never commit** `.env*`, `token.json`, `credentials.json`,
   `service-account.json`, `*.db`, `data/`, `logs/`, `storage/`, `qa/`.
2. Runtime directories on the host are authoritative; this repo mirrors source
   only. Files here are a snapshot — sync changes deliberately.
3. Any new job must be added to `docs/OPERATIONS.md` with its schedule, inputs,
   and outputs before merge.
4. The legacy pipeline under `reaiupdate/orchestrators|pipeline` is dead code
   kept for reference until Phase 3 of the migration (see OPERATIONS.md §7).

## Host paths (production)

- MCP catalog DB: `/MCP/data/mcp_catalog.db`
- MCP storage: `/mnt/storage/mcp_storage/`
- PM2 processes: `mcp_scanner`, `mcp_jobs`, `mcp_server`, `mcp_landing`, `mcp_admin`, `news_processor`, `admin_app`, `city_brochures_weekly_refresh`
- Crontab (`admin`): BaseTotal sync, price monitor, market ticker, deal widget, exchange rates, market data, weekly report
