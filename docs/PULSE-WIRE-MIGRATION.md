# Pulse wire migration — MCP replaces Qdrant/news_processor

Status: **Pulse page cut over 2026-10-06.** The other `development_events`
consumers (ticker, dashboard, weekly report, property news) still use Qdrant;
`news_processor` is not retired yet.

## What was built

- `wire_items` table + watermark (`wire_state:event_cursor`) in the catalog.
- `mcp_server/wire.py`:
  - `backfill_from_qdrant()` — one-time copy of history (953 items, zero LLM).
  - `generate_pending()` — one batched LLM call per development with new
    newsworthy change events; image-only construction/showroom changes get a
    deterministic card with **no** LLM call; failures hold the cursor.
  - `fetch_feed()` — same JSON shape as `/api/news/feed`.
- `scripts/generate_wire.py` — CLI (`--dry-run`, `--limit`, `--dev`,
  `--backfill-qdrant`, `--init-cursor`, `--set-cursor`, `--print-feed`).
- `admin_app`: `/api/wire(.json)` standby endpoint; `WIRE_SOURCE` flag selects
  the source for `/api/news/feed` (`qdrant` default, `mcp` after cutover).
- Cron: `*/15 * * * *` generator run, `--limit 4`, gated by `MCP_WIRE_ENABLED`.

## Cutover record (2026-10-06)

1. Backfilled 953 Qdrant items into `wire_items` (no LLM calls).
2. Enabled generator; verified one live generation (`bakaba`) — Spanish
   summary with real prices pulled from the catalog text, image copied to
   `/property-images/wire/`.
3. Ran parity check on `/api/news/feed` vs `/api/wire` for 90 days/100 items:
   1:1 match (only delta: the new generated card).
4. Added the `/api/wire` nginx location (archived conf in `ops/archive/`).
5. Set `WIRE_SOURCE=mcp` in `/REAIupdate/.env`, restarted `admin_app`.
6. Verified the live page: MCP cards render, counts match.

## Rollback

- Set `WIRE_SOURCE=qdrant` in `/REAIupdate/.env` and restart `admin_app`.
- Remove/comment the generator cron line (pre/post backups in `ops/archive/`).
- Nginx: restore `ops/archive/nginx-static-casamigo-pre-wire-2026-10-06.conf`
  (secret value redacted in the copy; the live original is untouched) and
  reload.
- `wire_items` and code are additive; nothing else to undo.

## Remaining consumers of `development_events` (Phase 3)

| Consumer | Read path |
|---|---|
| homepage market ticker | `lib/news_store.fetch_recent_news()` |
| daily dashboard | `lib/news_store.fetch_promo_pulses()` |
| weekly report | `lib/news_store.fetch_weekly_pulses()` |
| property pages | `/api/news/{dev_name}` → `fetch_news_by_development()` |

Migrate each to MCP wire data, verify, then stop `news_processor`.

