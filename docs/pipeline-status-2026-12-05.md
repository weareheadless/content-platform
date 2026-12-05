# Status — listing pipeline, 2026-12-05

Pinned context for the next session. Supersedes `pipeline-status-2026-12-03.md`
for everything after commit `38f6863`; read that one for the earlier history
(Wix Headless port, sale class, Casamigo media fix, CV reader, freshness gate).
Every number below was measured on the live catalog; nothing is aspirational.

Branch: `docs/listing-content-architecture` on `content-platform`, pushed.
Authoritative plan: `docs/listing-content-architecture.md`.
Contract written this session: **`docs/pipeline-contract.md`** — read it first.

## 1. The pipeline as it actually is

```
brokercenter.net/basetotal/   (public HTML page, 634 rows, one per development,
        │                      each with a Drive link — NOT a Drive folder)
        ▼  cron Mon 06:00  /REAIupdate/bin/launch_basetotal_sync.sh
   sync_basetotal.py ──► data/basetotal_snapshot.json
        ▼  (same wrapper, new)  mcp/scripts/reconcile_brokercenter.py --apply
   development_source_state  (present / stale — never archives)
        ▼  PM2 mcp_scanner, hourly, per stored folder id
   documents → extracted → price_sqm / sale_class / development_developer
        ▼  publish_mcp_facts.py  (MANUAL — nothing schedules it)
   publication_revisions (target=mcp)  ── the approved fact set
        ├─► Wix:      complete_mcp_publication queues sync_wix_listing
        │             (update-only, existing links only)  → mcp_jobs worker
        └─► Casamigo: create_listing_in_payload.py (MANUAL)
```

PM2 reality: `mcp_scanner` scans; `mcp_jobs` runs queued jobs; `mcp_admin` is a
UI with a "queue scan" button — it does not crawl. Pulse (`pulse.py`,
`generate_wire.py` cron every 15 min) is analytics over `change_events`; it is
**not** a Drive crawler and has nothing to reuse.

## 2. The funnel (`mcp_server/pipeline_funnel.py`, on `/api/ops/summary`)

```
Known              775
Active             730
Drive mapped       669
Folder scanned     626
Documents          515
Extracted          463
Facts              412   ← real ceiling: a price or size exists
  ├ MCP published  284 / 412   (286 total revisions; 2 have no price facts)
  ├ Wix listing     84 / 412   (140 Wix links overall)
  └ Casamigo         2 / 412
```

Trunk + three parallel consumer legs; monotonic by test; every drop is
attributed with transition-specific reasons that sum to the loss. Present-day
source health is reported beside it, not in it.

## 3. What was built and fixed this session (commits after `38f6863`)

| Commit | Change |
| --- | --- |
| `23c2acb` | **Every scanner run since 2026-11-28 was "failed"** because one `.webp` in `mistiq-villas` was copied onto itself (`SameFileError`). Fixed in `image_compressor.py`. Funnel module added. `refresh_from_root` coverage floor + `dry_run`. |
| `bd6670c` | **Wix was starved**: `sync_wix_listing` was only queued after a *Webflow* publish (dead since 2026-09-07). `complete_mcp_publication` now queues it (`_queue_wix_sync_after_mcp_publish`), update-only. Casamigo `location` now carries `latitude`/`longitude` (488 devs have them). `docs/pipeline-contract.md` written. |
| `0e5b415` | Published 51 developments whose facts already passed validation (233 → 284). Held back `marina-aqua`, `nalu`, `villas-iich` (already live on Wix — owner decides). |
| `e0a3e52` | **BrokerCenter reconciliation**: `mcp_server/brokercenter_root.py` + `scripts/reconcile_brokercenter.py`, wired into the Monday cron wrapper. Applied: 633 present, 2 stale (`calypso`, `cosmos-by-amari` — still published), 3 moved folders reported, 24 shared-drive conflicts reported, 1 new (`Maia Living`). |
| `c4e75e4` | **Developer reaches the listing**: new `development_developer` table (attribution was computed by `rebuild()` and discarded); `collect()` now reads `developer_cv_reads`; payload exposes `development.developer` + `developer_evidence{slug}`; Casamigo `developer` attribute reads it; **Wix `Listings` gained `developer` + `developerSlug` fields** (via `POST /data/v2/collections/create-field`); Spanish schema includes `developer`; folding duplicates now re-points links (9 had been orphaned). |
| `dd70742` | Name guard rejected any name containing `development` → `PRESTIGIA DEVELOPMENT`, `BLACK DEVELOPMENT GROUP` were discarded. Now only a bare label or a trailing cross-reference word ("AKUA reference") is rejected. |

Cron wrapper `reaiupdate/bin/launch_basetotal_sync.sh` now runs fetch then
reconcile, and skips reconcile if the fetch fails (committed with this doc).

Tests: **1,082 pass**, five consecutive green runs.

## 4. Developer coverage, measured

```
development_developer links   175
developers (entities)         156   (7 duplicates folded, 0 orphan links)
published listings            286
  with a developer            121   (was 55 at session start)
  with developer slug        ~113
Wix items with developer live  34   (developer + developerSlug verified by GET)
```

The 165 published listings without a developer, honestly classified:

- **155** — no CV read and no labelled builder in any document text (checked
  raw text with a label regex; only `ardeh` → "URAM Grupo inmobiliario" found).
  This is the **research pass**, not a wiring bug.
- **10** — linked, but their MCP draft fails on content
  (`images_required`, `price_required`, `source_snapshot_required`,
  `source_unavailable`, `review_required`). They pick the developer up once the
  content is fixed.

CV documents still to process:
- **9 unread** (typed `other`, so `read_developer_cvs.py` — which filters
  `doc_type='developer_profile'` — skips them): `centurmex-10`, `costera`,
  `eden`, `hoja-santa`, `johannes`, `joshua-condos`, `lik-xelba` (actually a
  DocuSign contract — not a CV), `uxmal`, `vista-kuxtal`.
- **6 read with empty `company_name`**: `hama`, `muwan`, `torre-10`,
  `naia-tulum`, `macondo-pdc-f3`, `gautama` (gautama's file is a fiscal-data
  sheet). Need a re-read under the fixed token budget.
- The earlier full CV pass also stopped at 170 of 218.

## 5. Final model at each consumer (detail in `pipeline-contract.md`)

**Wix Headless `Listings`** (site `56c47f5c…`), now 42 fields. Adapter emits:
title, slug (write-once, `name---city`), city, neighbourhood, published,
priceFrom/To (USD major), currency, pricePeriod, priceOnRequest, priceNote,
saleStatus (presale/for-sale/resale/for-rent), propertyTypes, bedsFrom/To,
baths, builtArea, summary, description, metaDescription, videoUrl,
latitude/longitude/address, heroImage, gallery, **developer, developerSlug**.
Schema has fields the adapter doesn't fill yet: `availability`, `warning`,
`warningEs`, `featured`, `publishedAt`, `payloadId`, `*Es` copy fields.
Retired: `Recipes` (Editor) — 15 stale links remain in `wix_links`.

**Casamigo Payload `products`** (shared `helloada-payload-core` schema):
title, slug, summary, body (Lexical), priceMinor+currency (withheld when
expired), availability, location{address, city, region, countryCode,
**latitude, longitude**}, canonicalUrl, seo. Facts as `productAttributes`:
bedrooms-min/max, size-m2-min/max, price-per-sqm, delivery-status,
listing-type, property-types, total-units, developer.
Named schema gaps (issues, not adapter improvisation): brochure relation
(no media relation on products), developer *entity* link, amenities as chips.

## 6. Damage caused and repaired this session — know this

- A verification call to `refresh_from_root({'akua'})` marked **634
  developments stale/frozen** in the live catalog. Repaired: cleared
  `development_source_state`, restored `data_state='current'` except where the
  drive scan itself says unreachable/empty. Freshness returned to the recorded
  123/187/465. Guard now refuses <50% coverage unless `dry_run`.
- First `brokercenter_root.apply` marked 27 moved/shared developments stale;
  fixed (moved + conflicts count as present) and re-applied correctly.
- **Never call a reconcile/apply against the live DB with a partial set to
  "test" it.** Use `dry_run` or mocks.

## 7. Open, in blocking order

1. **Publication is manual.** Nothing schedules `publish_mcp_facts.py`,
   `sync_wix_catalog.py` (first publish to Wix) or `create_listing_in_payload.py`.
   213 published developments pass every Wix blocker and have no Wix item —
   putting them live is an **owner decision** (offered, not taken; user chose
   the BrokerCenter work instead).
2. **106 live Wix items** carry facts published before the developer change;
   they get the developer on their next re-publish + sync.
3. **Casamigo**: 2 products vs 284 publishable fact sets; no batch run yet.
4. **3 held-back live Wix updates**: `marina-aqua`, `nalu`, `villas-iich`.
5. **BrokerCenter follow-ups**: `Maia Living` needs intake; 3 moved folders
   (`afra-jungle`, `duna`, `zamajal`) need a reviewed re-point; 24 shared-drive
   conflicts (e.g. RAISE GROUP drive `1FneCgyBh…` claimed by akua, akua-reserve,
   amaru, rio-tulum) must never be auto-re-pointed.
6. **CV re-reads** (§4) and then the **developer research pass** for the 155.
7. **Wix Spanish**: still blocked on key scopes
   `SCOPE.DC-MULTILINGUAL.WRITE_TRANSLATION_SCHEMA` / `…WRITE_TRANSLATION_CONTENT`.
8. **Pipeline UI**: the funnel is in the API; the Operations page still shows
   `mcp_state`/`webflow_state`. `development_pipeline_state` has no wix/casamigo
   columns — the projection still models Webflow, which is dead.
9. **Legacy removal**: Webflow path (`webflow_service`, `queue_automatic_listing_update`
   requires a Property Listing link), `Recipes` links, `price_observations`,
   Qdrant code; Wix adapter still reads `webflow_development_links` for listing
   type. Catalog inputs all live under `/REAIupdate` (snapshot, dev_data,
   exchange rates, Drive token) — must move before `reaiupdate` can die.
10. `petrus` Wix sync fails: "multiple root Media Manager folders are named 'Pet…'".
11. `opencode` provider in `/SOCIAL/configs/llm.env` returns 401; chain falls
    through to commandcode (works). Noisy, not blocking.
12. Other 4 tenants missing `media.owner_note` (site-agent#644).

## 8. Traps

- Sync reads the **published** payload. A new payload field reaches Wix only
  after re-publish → then sync. Syncing first silently writes the old shape.
- `sync_development` returns `status='succeeded'` (not created/updated).
- Wix collection fields: `create-field` adds, `update-field` only modifies.
- `fold_developer_entities` must re-point `development_developer` (now does).
- NFKD turns `´` into space+mark; strip accent characters before decomposing.
- `curl` to brokercenter.net gets 406 (ModSecurity); `requests` with browser
  headers works.
- Earlier traps still apply: `max_tokens` includes reasoning; CommandCode
  answers in `reasoning_content`; a Drive 404 is not "empty".

## 9. Commands

```bash
# tests (from /srv/content-platform/mcp; TMPDIR is required, root fs ~91%)
TMPDIR=/dev/shm PYTHONPATH="/srv/content-platform/mcp:/REAIupdate/reai-venv/lib/python3.10/site-packages" \
  /SOCIAL/site-agent/.venv/bin/python -m pytest tests/ -q

# BrokerCenter reconciliation (report / live fetch / write presence)
PYTHONPATH=/MCP:/REAIupdate/reai-venv/lib/python3.10/site-packages \
  /REAIupdate/reai-venv/bin/python scripts/reconcile_brokercenter.py [--fetch] [--apply]

# publishable fact sets (report; --apply publishes)
python scripts/publish_mcp_facts.py

# developer attribution rebuild (idempotent) then fold duplicates
python -c "from mcp_server import developer_entity as d; d.rebuild(apply=True); d.reconcile_keys(apply=True)"
```

GitHub: `GH_TOKEN` from `GITHUB_PROJECTS_TOKEN` in `/SOCIAL/configs/github.env`;
the `github_*` MCP tools 404 on these repos.
