# Pipeline audit — 2026-12-08

Status: initial audit observations, ahead of the Costa Atlas launch. Counts were
sampled during a running scan on 2026-12-08, not from one consistent snapshot.
Some earlier interpretations are corrected in §5. These are baseline leads to
reproduce, not a production certification.

Read with [`pipeline-contract.md`](pipeline-contract.md) (what each stage owns)
and [`ARCHITECTURE.md`](ARCHITECTURE.md) (the layers). Implementation and release
acceptance are now governed by
[`listing-pipeline-production-plan.md`](listing-pipeline-production-plan.md).

## 1. Where the pipeline stops

| Stage | Count | Note |
| --- | --- | --- |
| Known developments | 776 | BrokerCenter + dev_data + units |
| Active | 729 | |
| Mapped + scanned | 626 | 195 sources unreachable |
| Documents | 479 | 15,938 files |
| Extracted | 467 | 2,700 readings |
| "Facts" (funnel) | 409 | counts a `price_sqm` row, not a usable price |
| MCP published | 294 | the real consumer ceiling |
| Susi linked | 147 | 79 updatable today |
| Susi live, no MCP revision | 67 | adopted legacy items |
| Casamigo products | 2 | on hold |

The funnel's `Facts` step overstates: 46 active developments have a `price_sqm`
row with no priced column, and 25 have neither a price nor a size. A row is not
a fact.

### Why 145 priced developments are not published

| Blocker | Developments |
| --- | --- |
| `mapping_required` | 62 |
| `images_required` | 61 |
| `source_snapshot_required` | 53 |
| `source_unavailable` | 52 |
| `local_data_stale` | 51 |
| `price_required` | 43 |
| `review_required` | 39 |
| `city_required` | 28 |
| `region_required` | 28 |
| `description_required` | 14 |
| `price_review` | 6 |

A development can carry several. 57 are exactly one blocker away: 23 images, 22
no source-stated price, 10 mapping, 2 description. The rest need the source or
the mapping fixed; no amount of content review clears them.

## 2. Consumer state

### Susi (Wix Headless `Listings`)

- 147 linked. **79 are updatable now**: active, `data_state=current`, verified
  development-root mapping, approved MCP revision.
- **67 live items have no approved MCP revision.** They were adopted from the
  old site; `sync_development` refuses an unapproved development, so the
  pipeline cannot update them. Xalet is the visible case: the live page renders
  "Aldea Zama" while the catalog holds zone `Av Coba Sur`.
- **207 published, eligible developments are not on Susi.** First publication is
  still an operator action; `scripts/sync_wix_catalog.py --all --never-synced`
  is the batch.
- The copy writer still truncates: 2 jobs failed today (studio34, dk-42), 3
  yesterday, 37 on 4 Dec, all `finish_reason=length`. 5 listings are behind
  their MCP revision.
- **12 published prices fail the pipeline's own `implausible_price` gate**
  (e.g. `club-aqua` from 150,000 MXN, `ekabtulum` 4.0M–40.5M). Wix and Payload
  do not apply that gate; the EmDash adapter does, so the two consumers would
  disagree.
- 5 published descriptions are image captions ("Lobby area featuring…",
  "A spa treatment room…").

### Costa Atlas (EmDash)

- The adapter is on `feat/emdash-adapter`, **85 commits ahead of `main` and
  unmerged**. It depends on six other unmerged branches: `feat/es-native-prose`,
  `feat/relevance-gate`, `feat/poi-layer`, `feat/pulse-signals`,
  `feat/place-facts`, `fix/fx-daily`.
- **It has never run**: 0 `emdash_receipts`, 0 `emdash_media`, no cron, manual
  `scripts/publish_emdash.py --apply` only.
- It would project 294 listings, but with **no descriptions**: `localized_prose`
  is not in `main`, and `generate_listing_prose.py --apply` writes a `/dev/shm`
  copy and never the live catalog.
- `live_consumer_items` knows Wix and Casamigo only. An MCP publication does not
  trigger an Atlas sync.

## 3. Normalization

| Field | Consumer | Measured | Verdict |
| --- | --- | --- | --- |
| Town (`location`) | both | 14 town slugs; Tulum Country, Tankah, Soliman, Chemuyil are separate towns; Cancun vs Cancún; Plata del Carmen typo; `duna`, `akasha`, `petrus` disagree with the source | not normalized |
| Neighbourhood (`structured.region`) | Atlas | 112/294 null, 60 use the city, 13 are streets, 109 usable across 61 spellings (Region 15 / Región 15 / Region 15, Tulum / Región 15 (Tulum)) | not normalized |
| Neighbourhood (`developments.zone`) | Susi | 17/147 null, 5 city, 8 streets, 50 values; live pages show "Calle 38, Playa del Carmen · Playa del Carmen" and "Tulum · Tulum Centro" | not normalized |
| Property type | both | Condo 270, Casas 12, Villa 7, Town 5 | not normalized |
| Amenities | both | 26 canonical values | normalized |
| Currency | both | 218 MXN / 75 USD, source-stated, converted at query time | normalized |

`NORMALIZATION.md` §4 says location is "captured as written, let the LLM
interpret". That is fine for a chat answer. It is not enough for a site that
filters on exact values and refuses to merge spellings: the interpretation is
never stored, so each consumer re-reads the raw string.

## 4. Developer research

| Item | Count |
| --- | --- |
| Developers | 156 |
| Developments linked to a developer | 175 / 776 (23%) |
| Published listings with a developer | 136 / 294 |
| Developer CV reads | 170 |
| Developers with completed projects | 68 / 156 |
| Developers with an experience figure | 5 / 156 |
| Name-only developers | 86 / 156 |
| Independent findings | 0 |

The CV is the developer's own document. It is attributed correctly, but it is
not research. `developer_reputation.py` and
[`developer-reputation-evidence.md`](developer-reputation-evidence.md) define
the right shape; nothing is published.

## 5. Corrections and implementation decision

The implementation plan supersedes the initial recommendation to add a reviewer
and then push the backlog:

- An AI adjudicator is appropriate for semantic decisions, not delivery,
  scheduling, source health or publication authorization.
- `68.0` and `68` are equal: typed comparison fixes that without a model.
  Recorded conflicts are not necessarily unresolved contradictions: different
  units, dates and area scopes can explain them. A reviewer must prove that.
  Measured 2026-12-08 after typed scoping: the 294 published listings have
  **318 range entries and 0 genuine single-valued conflicts**. `maia` is the
  example — 20 m² for a studio and 36–38 m² for one-bedroom units were recorded
  as four conflicts, and a reviewer that trusted the label collapsed the
  development to 1 bedroom. The catalogue already held the right range
  (20–148 m², 0–2 bedrooms); the label was wrong.
- `size_m2_*`, `bedrooms_*` and their written ranges vary by unit type and
  layout. Treat them as a range with a scope, never as competing values for one
  field. Only a single-valued fact (currency, sale class) can conflict.
- Street-like strings are audit candidates, not automatically invalid areas.
  A named avenue may also identify a locally recognized corridor.
- A missing price can yield a price-on-request listing. It must not fabricate
  an amount or block otherwise useful inventory solely for lacking a price.
- An inaccessible source cannot supply new facts; a previously approved listing
  can remain with honestly aged/withheld facts. Do not automatically retire it.
- City, sale class and currency need an audited correction path. Stable remote
  identity and routes must be protected, not used to freeze wrong facts forever.
- The plausibility findings are review flags, not proof of incorrect prices.
  Withhold the disputed amount pending evidence; do not unpublish the property.
- A reviewer cannot promise to clear the recorded difference cases or the 23
  image blockers. Many disagreements are range or scope variation rather than
  contradictions, and the reviewer may correctly refuse the rest. Five images
  existing on disk is not evidence of five suitable property images.
- The earlier 409-row funnel used a different population from the 294 published
  count. Recompute all populations from a consistent SQLite backup. A `linked`
  row is not proof that an item is currently publicly served.
- Zero EmDash receipts in this database proves no recorded delivery here, not
  that no prototype/site has ever been populated from a separate working copy.
- Branch commit counts are not a merge plan. Inspect dependencies and existing
  integrations before integrating any worktree.
- Never bulk retire/adopt/create customer items to make counters green.

The target is **evidence-backed AI adjudication plus revision-backed delivery**.
The detailed handoff defines work packages, refusal rules, recovery, production
tests and required evidence. No pipeline change or publication is authorized by
this audit document.
