# Pulse wire migration — MCP replaces Qdrant/news_processor

Status: **not started** (design only). Phase 3 of `OPERATIONS.md` §7.

## Current flow (live)

```
Google Drive ── news_processor (30-min LLM pass) ──► Qdrant development_events
                                                          │
admin_app /api/news/feed ─────────────────────────────────┘
        │
        ├──► Pulse page "development wire" (pulse_dashboard.js, 15s poll)
        ├──► homepage market ticker
        ├──► daily dashboard
        ├──► weekly report
        └──► property-page news
```

The MCP catalog already produces structured **change events**
(`change_events` table: `price_list_added`, `price_list_changed`,
`images_added`, `file_added`, `scanner_target_failed`, …) with `dev_slug`,
details, and timestamps. What it does not produce is the short marketing
headline/summary the wire currently shows.

## Options

| # | Approach | Effort | Notes |
|---|---|---|---|
| A | MCP scanner already emits change events; add a small **wire generator** (LLM summary per meaningful event) writing into a new SQLite `wire_items` table; expose `/api/wire` from `mcp_landing` or `admin_app`; flip `data-news-source` on the Pulse page | medium | single scanner, single store; keeps headline quality |
| B | Keep `news_processor` but change its sink from Qdrant to the MCP SQLite catalog | small | still two Drive scanners; doesn't fix duplication |
| C | Drop the wire | small | loses live-page content; not recommended |

Recommendation: **A**, staged behind a feature flag so the page can fall back
to `/api/news/feed` until the MCP wire proves parity.

## Cutover steps

1. Add `wire_items` storage + generator that consumes MCP `change_events`
   (batch summary, same voice as today's cards).
2. Expose read-only endpoint; test against the same filters the Pulse page
   uses (category counts, days window).
3. Point `pulse_dashboard.js` `data-news-source` at the new endpoint on a
   Webflow **staging** page; compare cards side by side.
4. Flip production embed; keep `/api/news/feed` running (it is harmless).
5. Only then stop `news_processor` and migrate the remaining consumers
   (ticker, dashboards, reports, property news) one at a time.
6. Decommission Qdrant once the last consumer is off it.

## Rollback

Steps 1–3 add code but change nothing live. The page change (step 4) is a
one-line attribute revert. `news_processor` is stopped only at step 5, and its
PM2 definition + Qdrant data remain intact.
