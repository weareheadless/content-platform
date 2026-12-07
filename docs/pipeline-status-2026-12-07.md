# Status — listing pipeline, 2026-12-07

Pinned context for the next session. Supersedes `pipeline-status-2026-12-06.md`
for everything after commit `4fbe177`. Every number was measured on the live
catalog or read back from the live sites.

Branch: `docs/listing-content-architecture` on `content-platform`.

## 1. Consumers, as they now stand

Two targets only. Webflow is deleted from the code (see
[`webflow-retirement-plan.md`](webflow-retirement-plan.md), phases W1a–W3c).

| Consumer | Receives | Automatically? |
| --- | --- | --- |
| Susi (Wix Headless `Listings`) | already-linked listings update after an MCP approval | yes, paced |
| Casamigo (Payload `products`) | `akua`, `jade` only, by hand | **on hold** |

- An approval refreshes the facts, Casamigo's investment brief
  (`investment_analysis_service.run_stage` → `scripts/refresh_investment_analysis.py`)
  and queues a Wix update for an already-linked listing.
- **Nothing creates a consumer item automatically.** Automatic Wix updates are
  pinned to the exact queued item ID and fail closed if the link moved, is a
  draft, or the item is not identified.
- Automatic Wix updates are paced: `MCP_WIX_AUTOMATIC_UPDATES_PER_DAY` (25).
  At the cap they wait; they are never dropped. `db.automatic_wix_pacing()` is in
  `/api/ops/summary`.

## 2. Price per m² and the history

- The model **transcribes** unit rows (`[unit, type, price, area_m2, status]`,
  priced units only, budgets 8000/16000/32000); our code computes the median
  price ÷ area per typology (`price_sqm.price_sqm_from_units`). Two reads of one
  sheet now give identical figures. A truncated answer is *unread* (retried),
  never "no price".
- History points carry `method` (`computed` | `estimate`) and `unit_counts`.
  Only computed points are shown. `sheet_date` dates a point by its price list.
- Rules: a point is the **one** sheet it was approved from; a re-issued sheet
  with unchanged figures is not a new point; a typology needs **≥3 units in
  both** points to be compared; a >40% step is flagged and kept **out** of the
  headline (owner decision 2026-12-06).
- Backfill (`scripts/recompute_price_history.py`, dry run by default) recomputed
  165 of 392 historical points from surviving sheets: 41 `replaced` (file changed
  since approval), 78 `no_document`, 53 `not_computed`, 49 `no_sources`,
  1 `same_sheet`, 1 `unchanged`, 4 `unread`.
- **Nothing displays yet.** No development has two displayable series
  (`kachava-jungla` would qualify on units but its 2025 sheets are expired;
  `bespoke` rests on single units). The Susi section is built and released-pending
  in `susimacdonald-headless` (`7831828`, `a2989c0`) and appears only when
  `priceHistory` is present. The field exists on the `Listings` collection.

## 3. The Monday run, 2026-12-07

`launch_basetotal_sync.sh` → 8 facts approved, 0 failures, no operator. The four
Susi updates it queued failed at copy generation: the Wix writer sent no
`max_tokens`, which providers read as the model maximum, and every provider
answered 402/429. Fixed (`45b3072`, `136e0d7`): the writer uses the shared
`llm_chain` with an explicit 8000-token budget and refuses truncated answers.
All three non-held jobs were retried and succeeded against their pinned items:

| Listing | Result |
| --- | --- |
| `marina-aqua` | $600,000 USD, stale notice (10 Jun 2026), EN+ES |
| `neea` | $837,000 USD, stale notice (25 Mar 2026), EN+ES |
| `nalu` | price withheld, expired CTA notice, EN+ES |
| `villas-iich` | not retried — documented operator hold |

## 4. Traps

- **Never run a long write job against the live catalog without per-item
  commits.** One transaction across minutes of model calls held the write lock
  for hours; the job worker crash-looped (50 restarts) and a stopped run rolled
  back everything.
- The mcp suite is isolated (`tests/conftest.py` redirects `MCP_DATA_DIR` and
  fails the run if anything opens the live catalog). Use `TMPDIR=/dev/shm`; a
  disk-backed temp dir makes `db.init_db()` take a minute per test.
- After worker-code changes: `pm2 restart mcp_jobs` when no job is active.
- Wix collection fields are added through
  `POST /data/v2/collections/create-field` — there is no `/fields` sub-resource.
- Wix merges a write over the live item: fields owned by the facts must be
  cleared explicitly (`_FACT_OWNER_CLEARABLE`).
- A provider 400 (e.g. malformed image) is not a credit failure; the chain
  raises instead of trying the next provider. Images are sent with their real
  MIME type via `mcp_server/image_data_url.py`.

## 5. Open, in order

1. **Casamigo is on hold.** Its `/property/` pages are the frozen Webflow
   mirror; only the two Payload products can update, by hand.
2. **First publication of new listings** to Susi is still an owner decision.
   The weekly drip with a hold-only reviewer is saved as a project todo.
3. **Price evolution** shows once new price lists arrive (2 displayable points).
4. Review UI for `location_proposed` cases; `galia`/`petrus` content cases;
   the `opencode` provider returning 401/402 in `llm.env`.
5. Spanish listing copy on Susi: needs
   `SCOPE.DC-MULTILINGUAL.WRITE_TRANSLATION_SCHEMA` / `…CONTENT` on the key.
