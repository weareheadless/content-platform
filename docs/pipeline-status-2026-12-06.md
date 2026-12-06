# Status — listing pipeline, 2026-12-06

Pinned context for the next session. Supersedes `pipeline-status-2026-12-05.md` for
everything after commit `4fbe177`. Every number was measured on the live catalog or
read back from the live sites; nothing is aspirational.

Branch: `docs/listing-content-architecture` on `content-platform`, pushed.
Authoritative plan: `docs/listing-content-architecture.md`.
End-to-end model: **`docs/pipeline-contract.md`** — read it first.

## 1. Where the pipeline stands

```
brokercenter.net/basetotal/  (public page, 634 rows)
   → Monday 06:00 /REAIupdate/bin/launch_basetotal_sync.sh
       sync_basetotal.py → snapshot
       reconcile_brokercenter.py --apply → source presence (present/stale, never archives)
       resolve_locations.py --apply → map point for NEVER-looked-up developments only
   → mcp_scanner (hourly) → documents → extracted → price/sqm, sale class, developer
   → publish_mcp_facts.py (MANUAL) → publication_revisions (approved facts)
       ├─ on approve: price_history.record() → listing_price_history (price/m² over time)
       ├─ Wix: auto-queued update for already-linked items only
       └─ Casamigo: create_listing_in_payload.py / ops/push_listing_preview.py (MANUAL)
```

Every model call — text, vision, OCR, captions, Wix copy, translation, newsletter —
goes through `llm_chain`: `/SOCIAL/configs/llm.env`, order commandcode → openrouter →
opencode, all `deepseek-v4.1-flash`, first provider with credit answers. Entrim is
removed (was dead since 12-03, 402, and was first for every text/image call).
`llm_provider.providers()` returns `llm_chain.chain()`; there is no second chain.

## 2. What changed since the last status (commits after `4fbe177`)

| Commit | Change |
| --- | --- |
| `d48087b` | **Map points**: resolver gated — saved only inside the development's own town, not on another project's point, not a place another row names more completely, name must be the exact place and an establishment/house (not a road, restaurant or hotel). `--audit` moved 12 bad saved pins to review (incl. `petrus` pinned 30 km away in Playa, `calakmul` in Zacatecas). Weekly from Monday, new developments only. |
| `61dd967`, `46df764`, `84aab3f` | **Vision outage was recorded as "no price"**: Entrim out of credits since 12-03, empty answer stored as `vision_tried` — 22 of 28 price lists read since 12-01 were wrong. No answer is now "unread" (raises `ProviderUnavailable`, document left for the next run); 34 false markers removed and re-read. Price prompts now use the full list-price column, not the upfront-discount column. `_apply_delivery` no longer crashes on an unread document. |
| `7ca4f46` | **`price_review` blocker**: a sale price under $40k / 700k MXN, or a range wider than 6x, waits for a person. 20 of 383 priced developments trip it (e.g. `paramar-black` 232k MXN, `torre-48` mixing MXN and USD). |
| `576336c` | **Casamigo adapter** (`ops/push_listing_preview.py`): reads approved facts, not live extraction; expired withdraws the price, the rating, the verdict and the memo; unpublished keeps the live price; `information-status`/`information-as-of` facts drive the page notice; text facts withdrawn by `unpublish` (no delete operation exists). |
| `e3aa20f` | **One model path** (above) and **map pins looked up once**. |
| `b0a8872` | **Price history by price per m²** (see §6). |
| (frontends) | Wix headless `0d298bc` — `notice`/`noticeEs` rendered as a neutral card with a contact CTA (not the "Buyer beware" band), deployed and pushed to `weareheadless/susimacdonald-headless`. Casamigo `9699c3ba` — localized notice on the property page, released through the VPS queue (`20261205-property-information-notice`, status `deployed`). |

## 3. Measured state

```
developments               775
map pins                   539   (never-looked-up queue: 0)
developers (entities)      156
development → developer    175
published listings         286   (with developer 122, with slug 115)
Wix linked items           140   (syncable 94; 46 have no approved facts)
  updated 2026-12-05        92   (fresh 50, stale 27, expired 15)
  failed                     1   petrus — two root Media Manager folders named "Petrus"
  held                       1   villas-iich (operator hold; marina-aqua and nalu were synced)
  live prices changed       17   (verified on Wix for 8; dk-42 and serenata on-site)
Casamigo products            2   akua, jade — the other ~359 live /property/ pages are the
                                 frozen Webflow mirror, NOT the Payload product
price history              388 points, 263 developments; 62 with 2+ price lists;
                           19 with a clear (>=5%) change — 14 up, 5 down
```

## 4. The notice, as it stands

`freshness.notice()` → one call to action per state, EN + ES:
- stale: "Prices as published on <date>. Please contact us to confirm current prices
  and availability."
- expired: "No recent information is available for this development. Please contact
  us for an update." (price/rating/verdict withdrawn)
The old expired text claimed the developer "is not showing current documentation" —
a cause guessed for every listing whose documents are merely old. Never a cause.
Wix: `notice`/`noticeEs` fields; facts-owned fields absent from a write are now
cleared, because the write merges over the live item. The exchange-rate freeze can
no longer restore a price that freshness withdrew.
Casamigo: as above (preview pages only until the public pages move off Webflow).

## 5. Open, in blocking order

1. **Publication is still manual.** Nothing schedules `publish_mcp_facts.py`. 8 more
   developments pass every non-price gate and would publish (`marina-aqua`, `neea`,
   `nalu`, `soleii-premium-residences`, `soul2`, `ulumi`, `villas-iich`, `zel-va`);
   most of the 436 blocked ones are content, not code.
2. **Price per m² is estimated, not computed.** The extractor returns a "typical
   unit" figure; two reads of one sheet differ by up to 5%. Fix: read unit
   price and size off the sheet and compute the per-typology median ourselves.
   Until then the history's 5% floor holds and the three doubtful series
   (`ceiba` general -39%, `polo-5ta` +16%, `gobernador-28` +38%) stay unverified.
3. **Price history is not displayed anywhere.** It is in the payload
   (`development.price_history`); Wix and Casamigo need a field and a small
   "price evolution" section. Do this after (2), not before.
4. **Casamigo public pages are the old site.** `/property/` serves Webflow; the
   Payload product lives at `/preview/listing/…` (EN only; `/es/preview` 404s).
   Publishing the ~359 properties is an owner decision.
5. **First publication to Wix** for the 213 developments that pass every gate is an
   owner decision (offered, not taken).
6. **The 6 price-list re-reads still answer "no price"** — a real answer this time
   (empty price column, sheets marked sold); `woha`'s newest sheet exceeds the
   vision token budget (finish=length at 64k).
7. **Spanish on Wix** is blocked on key scopes
   `SCOPE.DC-MULTILINGUAL.WRITE_TRANSLATION_SCHEMA` / `…WRITE_TRANSLATION_CONTENT`.
8. **Pipeline UI**: funnel is on `/api/ops/summary`; the Operations page still shows
   `mcp_state`/`webflow_state` and `development_pipeline_state` has no wix/casamigo
   columns. The 219 `location_proposed` review cases have no UI to confirm them.
9. **Legacy**: Webflow path, `Recipes` links, Wix adapter's read of
   `webflow_development_links`, `price_observations` (superseded by
   `listing_price_history`, left untouched), catalog inputs under `/REAIupdate`.
10. `opencode` provider in `llm.env` returns 402/401; chain falls through. Noisy.

## 6. Price history — what it is and how to extend it

`mcp_server/price_history.py`, table `listing_price_history`. Written from
`complete_mcp_publication` (never from a scan). One row per approval in which a
typology's price per m² moved AND the revision was built from a new price list
(source = "file name | modified date"). Currency of a per-m² figure is decided by
magnitude (USD 1k–15k, MXN 20k–300k; outside both = misread, dropped). A step over
40% in a typology is marked `suspect_typologies` and left out of the headline.
Headline = median change across typologies in both first and last point, with
`clear_change` at 5%. Backfill: `price_history.backfill(apply=True)` from
`publication_revisions`. Payload: `development.price_history{first_at,last_at,
change_pct,change_pct_usd,clear_change,points,per_sqm{type:[{approved_at,value,
currency,usd,suspect}]}}`.

## 7. Traps

- Sync reads the **published** payload: a new payload field reaches Wix only after
  re-publish → then sync. Syncing first silently writes the old shape.
- Wix merges a write over the live item: a field the facts no longer carry must be
  explicitly cleared (see `_FACT_OWNED_CLEARABLE`).
- Wix `create-field` adds; `update-field` only modifies.
- The Wix frontend caches CMS reads for 5 minutes per server instance; a `/es/`
  page can lag a sync by a few minutes.
- `susimacdonald.com` returns a bot-check page to repeated `curl`; verify through a
  browser (`openchamber_web`).
- Casamigo `productAttributes` cannot be emptied: `unpublish` withdraws a text fact;
  the gateway has no delete. Attributes are only readable by filter (no list).
- The release queue requires 15 GiB free; every release was held from 2026-12-05
  morning until `~/.npm` was cleared. Check `df -h /` before a release.
- `price_observations` is legacy and noisy (exchange-rate drift, misreads);
  do not build on it.
- API release: receipt at `/SOCIAL/payload-releases/runs/api/<id>/`, customer at
  `…/runs/<tenant>/<id>/`. A failed API release holds all customer releases.

## 8. Commands

```bash
# tests (from /srv/content-platform/mcp; TMPDIR required, root fs tight)
TMPDIR=/dev/shm PYTHONPATH="/srv/content-platform/mcp:/REAIupdate/reai-venv/lib/python3.10/site-packages" \
  /SOCIAL/site-agent/.venv/bin/python -m pytest tests/ -q

# price history: report, then write
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
  /REAIupdate/reai-venv/bin/python -c "from mcp_server import price_history as p; print(p.backfill())"
# add apply=True to write

# publishable facts (dry run; --apply publishes)
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
  /REAIupdate/reai-venv/bin/python scripts/publish_mcp_facts.py

# map points for new developments only
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
  /REAIupdate/reai-venv/bin/python scripts/resolve_locations.py --apply
```

GitHub: `GH_TOKEN` from `GITHUB_PROJECTS_TOKEN` in `/SOCIAL/configs/github.env`;
the `github_*` MCP tools 404 on these repos, use `curl`.
