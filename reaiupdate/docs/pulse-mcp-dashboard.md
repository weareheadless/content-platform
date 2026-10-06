# Public Pulse: MCP-backed replacement

Implemented for **https://www.casamigo.net/pulse**, independent of Operations.
No live page, process, scheduler or nginx configuration has been changed.

## Existing integration inspected

The public page's inline script requests
`https://static.casamigo.net/api/news/feed?days=90&limit=50`, inserts each
`html_body` into `#pulse-feed`, and paginates ten cards using `window._plm`.
The handler is `/REAIupdate/orchestrators/app.py:get_news_feed`; it calls
`lib.news_store.fetch_recent_news` against Qdrant and caches the result.
A direct read-only endpoint probe returned HTTP 403 on September 22, 2026.

`webflow/city_intelligence_mcp.py` was inspected first. It establishes the MCP
boundary, but reads legacy news and aggregates raw weekly history rows. Pulse
instead uses `/MCP/mcp_server/pulse.py`: equal development weighting, separated
currency/home types, same-source matched comparisons, explicit missing data,
and a public aggregate-only projection. The existing city adapter is preserved.
`/MCP/mcp_server/price_trends.py` was also reviewed; it has useful deduplication
but uses the configured DB connection, includes inactive history, and permits
cross-source pairing. Its existing consumers are preserved.

## Build now (local staging only)

From any directory, using an existing staging parent and a **new** release name:

```sh
python3 /REAIupdate/scripts/build_pulse_dashboard.py \
  --db /MCP/data/mcp_catalog.db \
  --output /tmp/opencode/pulse-review-20260922 \
  --public-base https://static.casamigo.net/assets/pulse/pulse-review-20260922
```

This builds `index.html`, `pulse.json`, `pulse.csv`, `pulse_dashboard.js`,
`pulse_dashboard.css`, `webflow-embed.html`, and `manifest.json`. It never uploads,
publishes, schedules jobs or reads environment/credential files. An existing
release directory is refused. Missing databases are not created. A failed build
does not replace the previous release. The manifest flags embeds without a
public base as local-only.

For a JSON-only export:

```sh
python3 /MCP/scripts/export_pulse.py --output /tmp/opencode/pulse.json
```

The JSON writer atomically replaces only the explicitly selected output. Build
JSON and CSV together with the release builder when preparing the frontend.

## Frontend contract

The Webflow fragment mounts only on `[data-casamigo-pulse]`. It fetches the JSON
URL in `data-source`; JSON, CSV and JS/CSS live in the same immutable release
directory. No API service or authentication is needed. The browser offers city,
zone, native currency and home-type filters; scoped median/matched-change/coverage
summaries; city/zone comparison bars; weekly observations; accessible tables;
and full-catalog downloads. Empty/small samples, old exports and network failures
are visible. Data enters the DOM as text, not HTML.

The initial frontend copy is English. Currency filters select native source
observations; they do not convert currencies or respond to the site's FX switch.
Area values are explicitly per m², independent of the navbar unit preference.
CSV is the full snapshot, not the current browser filter.

## Analytics contract

“Global” means all active developments in this MCP catalog, not worldwide macro
data. The default database is **`/MCP/data/mcp_catalog.db`**; the similarly named
root file is not the catalog. Reads use SQLite `mode=ro`, query-only and one
transaction, without importing MCP config or running migrations.

- Defaults: 7-day comparisons, 90-day freshness, minimum 3 developments, 12 weeks.
- History-only snapshot as of the requested timestamp. Current lifecycle and
  geography classify observations; this is not a historical membership replay.
- Observation/freshness dates are catalog capture times, not the underlying
  document publication date or a property transaction date.
- One latest price source per development/currency/home type. A newer currency
  change or removed price on the same source invalidates its old current values.
- Current median: one vote per development, native currency and home type.
- Matched change: median of individual percentage changes for the same development,
  source file, currency and unit. Baseline at/before the boundary, current strictly
  after it; a baseline older than the freshness allowance is excluded.
- New source without a matching baseline contributes current coverage, no delta.
- Weekly series: latest observation per development/currency/type/week, without
  forward-filling. It reflects newly captured or revised observations and sample
  changes; it is **not** an appreciation/absorption index.
- Unknown currency, nonpositive/nonfinite prices, bad/future dates and inactive
  developments are excluded. Missing/suppressed values are null, never zero.
- No unit inventory, sold-out inference, transaction prices or fabricated trends.
- JSON/CSV contains aggregates only: no Drive IDs, source paths, notes or secrets.

## Tests

```sh
python3 -m pytest /MCP/tests/test_pulse.py -q
python3 -m pytest /REAIupdate/tests/test_pulse_dashboard.py -q
node --check /REAIupdate/webflow/pulse_dashboard.js
```

The second suite uses installed Playwright Chromium against an isolated temporary
HTTP server, with fixture data only. It tests filters, downloads, mobile overflow,
network retry and text-only injection handling in a real browser.

## Deployment blockers / exact cutover boundary

1. Select and provision an HTTPS static releases directory. Example nginx block:
   `/MCP/deploy/nginx-pulse.conf` (not installed). Verify MIME types and CORS for
   `https://www.casamigo.net`; use an explicit additional origin for Webflow staging
   if required. Test JSON, CSV and both assets via their public URLs.
2. Serve and review the generated preview on desktop/mobile and check the export
   date, coverage, native currencies and sample sizes. Agree a refresh cadence;
   no new schedule is installed here. The browser flags exports older than 48h.
3. In the Pulse page replace the legacy feed embed/inline loader (including
   `#pulse-feed`, `#pulse-loading`, and `_plm`) with the generated Webflow fragment.
   Do not leave both producers writing into the same page. Update the existing
   “LIVE”/“24/7” header and metadata to describe dated market observations. Keep
   the Webflow navbar/contact shell. Update the Spanish page copy separately.
4. Publish only after explicit authorization and successful public endpoint checks.
   Keep the previous Webflow fragment and release for rollback.
5. Pulse no longer depends on `news_processor`, but other consumers still do:
   daily dashboard, weekly report, homepage ticker, property news and legacy
   news endpoints. Retiring that process for the whole system requires verifying
   replacements for those consumers too. No process has been stopped here.
