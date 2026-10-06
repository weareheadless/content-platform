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

## Fix log

**2026-10-06 — document viewer showed the site instead of the PDF.** Generated
cards had an empty `pdf_url`; the frontend's URL resolver resolves `""` against
`document.baseURI`, so the iframe loaded the Pulse page itself. Fixes:

1. `wire.py` now copies the summarised source PDF to
   `/mnt/storage/reai_documents/wire/` and sets `pdf_url`
   (`WIRE_DOC_DIR` / `WIRE_DOC_BASE_URL`). Applies to every future card.
2. `scripts/generate_wire.py --repair-docs` attached PDFs **and listing URLs**
   to already-generated items (3 items; public URLs verified 200). The
   generator resolves `property_url` from the verified Webflow
   `property_listings` link: it reads the item slug once per run and prefixes
   `WIRE_PROPERTY_BASE_URL` (`https://www.casamigo.net/property`). Unlinked
   developments keep `property_url` empty and the frontend omits the link.
3. `pulse_dashboard.js` `safeUrl()` now returns `""` for empty values
   (defense for image-only cards). Repo source fixed; the live v20 bundle was
   patched in place too — note `/assets/` is served `immutable`, so browsers
   that already cached that file keep the old copy until a new release is
   deployed. The `pdf_url` fix does not depend on the JS change.

## Remaining consumers of `development_events` (Phase 3)

| Consumer | Read path |
|---|---|
| homepage market ticker | `lib/news_store.fetch_recent_news()` |
| daily dashboard | `lib/news_store.fetch_promo_pulses()` |
| weekly report | `lib/news_store.fetch_weekly_pulses()` |
| property pages | `/api/news/{dev_name}` → `fetch_news_by_development()` |

Migrate each to MCP wire data, verify, then stop `news_processor`.

