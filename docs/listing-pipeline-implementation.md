# Catalog pipeline — implementation plan

Updated 2026-12-22. **Start with "Execution plan (owner, 2026-12-22)" below.** The
scanner and photo review run under the owner's 2026-12-21 authorization, and the
execution plan authorizes its own named work (the price-list backfill, the live
drip); §4's zero-call allowance still applies to everything else. This
execution order supersedes the 2026-12-18 backfill plan and replaces the listing-pipeline
contract of 2026-12-13/14 (kept in git history at `8a07252`). Where the runbook
(`mcp/AGENTS.md`) or `ARCHITECTURE.md` disagree with this plan, this plan wins;
within this plan, a newer dated owner decision wins over an older one.
How the system runs now is in [`ARCHITECTURE.md`](ARCHITECTURE.md).

### Step 11 photo acceptance (owner, 2026-12-21)

**Production photo rights gate — accepted 2026-12-21.** The owner, relayed
by the Atlas lead: “we have the rights to use them no problem.” This covers
developer-supplied photos recorded as `developer_shared` or `developer_public`.
Retain evidence and shareability on every image. All other production gates
remain unchanged, including separate production cutover approval.

The owner lifted the scanner and photo backfill hold on 2026-12-21.
Classify every new
or changed image automatically within the drip budget. Defer overflow; never
substitute filename tags, folder samples or an old reading for vision. Get
both EN and ES alt and caption from the same vision review. Report distinct
new and changed image versions and successful classifications separately.

Only send confirmed real-estate images. Exclude document, other and unknown.
Rank showroom, render, interior, exterior and amenity by score; `cover_index`
points to the highest-ranked showroom, render or exterior, or null. Keep
floor_plan typed and outside the marketing gallery. Send construction only
in `construction_updates[]` with evidenced `captured_at`; a newer capture
counts as listing activity. Never substitute ingestion time.

Carry category, is_real_estate, score/rank, captured_at, order, bilingual
text, source_page, usage_provenance, static.casamigo.net URL, SHA-256,
dimensions and MIME. A changed hash advances the listing revision. The
receiver verifies and stores the bytes and category in its own Cloudflare
library. Ingest listings without marketing photos but hold them from public
display as awaiting photos. Keep dated progress even before public display.

### Step 11 state (2026-12-21, updated by the execution plan)

- Photos: every image reviewed by vision (17,711/17,721; the rest deferred:
  inconsistent flags, one oversized file, one stale). Vision spend $2.92 to date.
  Coverage audit (before the backlog finished): Tulum 142/145 with a cover,
  394/791 overall (`mcp/data/reports/atlas-phase4-origin.csv`).
- Scanner: `mcp_scanner` runs hourly with full-folder image review. Since
  `bac77b5` its development sync no longer re-reads every price list or runs the
  legacy captioner (`sync_development(changed_only=True)`).
- Costa Atlas: ingestion API proven (phase 4, first staging batch
  `ing_c5d69d6468cd429094c9803edb775b3f`, 5 Tulum listings, 80 media). Location
  and neighbourhood come from the projection (place/exact/none; no `region-*`
  ids). The Atlas pause of 2026-12-21 is lifted by D3: the live drip runs daily.
  The platform returns `location_downgrade` and `field_cleared_on_adopt`
  warnings; D2 says which of them hold a batch.
- Susi (Wix Headless): Spanish is written in row columns (`titleEs`,
  `summaryEs`, `descriptionEs`, `metaDescriptionEs`, `noticeEs`, `warningEs`);
  Wix Translation Manager is not used. The SEO lead
  (session `ses_d6c09bfa7ffePg9mYB6BjpTnYn`) is told when Susi updates first go
  live (execution plan step 8).
- Text: a listing is never displayed without text, so text is part of every
  drip batch, per site (§8 "Listing pages").

### Execution plan (owner, 2026-12-22)

The owner directed: start updating the database and both websites now, with the
data and market numbers already gathered. The implementing AI executes this list
in order without asking for approvals. It stops only for a failed check, and
then fixes the cause.

**Owner decisions (2026-12-22):**

- **D1 Currency is never a blocker.** The record keeps each price in the
  currency its list states. A site shows its own pinned currency, converted with
  the daily rate from the `fx-rates` Cloudflare Worker (`data/exchange_rates.json`
  through `mcp_server.currency.convert`), and records the rate date. Market
  comparisons convert to USD before they compare. The unit exception in
  `wix_service._price_currency_pin` is removed: a unit priced in MXN on a USD row
  is converted, and the row's currency never changes. Withholding stays only for
  `currency_contradicts_quote`, a reading that contradicts its own document,
  because that is an accuracy error, not a currency difference.
- **D2 Publish with a confidence score; never hold for a missing fact.** Every
  listing carries `confidence` (high/medium/low, reasons in EN and ES, newest
  source date). Code computes it, as `read_write_check` already does, and both
  sites display it. When our sources do not state a fact, it is sent as null
  with its reason and it lowers confidence. An Atlas adopt-clear of a field that
  has a recorded missing reason is accepted, because keeping an unsourced legacy
  value would be the inaccuracy. A batch is held only for:
  - a cleared field with no missing reason (an unexplained loss);
  - a validation error;
  - a location downgrade;
  - a price contradiction.
- **D3 Sites update now.** Atlas staging (noindex) runs the live drip from the
  next daily run, and the Atlas lead is informed, not asked. Susi's existing
  published rows get fact updates once the write preview shows zero defects. New
  Susi rows go in as `published:false` until go-live. Existing Susi text is
  kept, and new text fills only empty rows (§8).
  - **Go-live (owner, 2026-12-23).** The hold is lifted: the Susi drip shows a
    row once its readback passes `susi_validate.check_row`, and checks the live
    EN/ES pages (ARCHITECTURE §5.3). Existing prose that states a price, a
    currency, a year, availability, delivery or a yield is replaced by the
    checked per-site text. Catch-up cadence: 30 changes a day until every
    linked row passes, then back to 5/3/2. Susi's price is today's record price
    (`catalog.with_current_price`), not the publication's frozen figure.
- **D4 A Drive folder that 404s means the listing is expired** (owner,
  2026-12-22). When the developer takes a folder down, they have stopped
  sharing it. Once the scan's failure threshold is passed
  (`drive_scan_state.source_health='unreachable'`, 3 consecutive failures),
  `freshness.state_for` returns `expired` with `source_state: unreachable`. The
  same route already applies to a development that left the root crawl
  (`development_source_state='stale'`).
  - Susi: a price on request, plus the expired notice in both languages.
  - Atlas: price, unit inventory, availability, price history, price per m²,
    sales progress and price position are all null, with the reason
    `source_expired_not_shared`. Confidence is `low`, and the first reason is
    "source no longer shared".
  - Descriptive facts stay. The listing is not withdrawn or deleted.
  - A live Susi row whose source expired is updated even without a current
    mapping or an approved MCP publication. Without a publication, the write is
    limited to `wix_service.EXPIRY_FIELDS` (price, notice, confidence), merged
    over the live row. No gallery import and no text. A create stays blocked.
  - The Susi drip skips the text writer for a row whose text fields are all
    filled. New text only fills empty fields, so no model call is needed.
  - The drip sends expired live rows first as changes and expired new rows last.
  - The first complete scan reverses the expiry by itself.
  - **Documents unavailable in Drive mean expired too** (owner, 2026-12-23).
    A development imported file by file (`dev_data`, `sub_development`) has no
    folder scan, so `source_presence.refresh_from_documents` asks Drive for each
    stored document by id (`scripts/refresh_document_presence.py --apply`, daily
    05:50, before the drips). Every document refused (403/404/trashed) marks it
    `development_source_state='stale'` with "its documents are no longer shared
    in Drive"; one document served again lifts the mark. An unclear answer
    changes nothing.
  - Every expired listing gets the Susi expiry write, not only a 404'd folder:
    a listing with no dated price list or brochure is expired as well, and the
    site says so even without a mapping or a publication.

**Work, in order** (each step has a done-check):

1. **Database: read every current price list with the current reader.**
   `scripts/backfill_price_sqm.py --all` covers 585 documents in 160
   developments, at about $1.9 on opencode. It resumes after interruption. Each
   failed document is retried once.
   *Done when:* no active development has an unread current list without a
   recorded failure reason.
2. **Currency (D1).** Remove the unit currency pin, so the price is converted
   to the pinned currency. `market_position.price_position` compares in USD,
   with the rate date in the figure.
   *Done when:* the aak-g01 preview defect is gone and the tests pass.
3. **Confidence (D2).**
   - `ingestion_projection` emits `confidence` from the existing code.
   - Atlas gets a `facts.confidence` contract field, requested from the
     platform lead together with `salesProgress` and `pricePosition`.
   - Susi gets the `Listings` columns `confidence`, `confidenceReasons`,
     `confidenceReasonsEs` and `priceShape`, plus a badge in
     `ListingDetailView.astro`.
   *Done when:* both sites render the badge on a test listing.
4. **Gate (D2).** `ingestion_client.warnings_acceptable` accepts
   `field_cleared_on_adopt` when every cleared field carries a missing reason in
   the item.
   *Done when:* a fresh dry run holds only the D2 exceptions.
5. **Atlas live drip.** The cron `launch_drip_dry.sh` becomes the daily drip
   with `--live` on `costa-atlas-824e`. Live sends still need a byte-identical,
   clean dry-run receipt. Cadence is 5 recovery, 3 change and 20 new per day, so
   about 36 days for the catalogue. The 20 is passed by `launch_drip_live.sh`;
   the code default (`drip_job.DEFAULT_LIMITS` 5/3/2) is the Susi cadence
   (2026-12-22).
   *Done when:* the first live batch is accepted, `media_pending` is 0, and the
   daily report lists every item sent and held.
6. **Susi.**
   - The drip job gets a `susimacdonald` lane that calls
     `wix_service.sync_development` with the frozen per-site text as
     `generated_content_override`.
   - Updates use `resolve_update`, the single pin logic the preview also uses.
   - The preview (`scripts/susi_preview.py`) must show zero defects before each
     daily write.
   *Done when:* the 147 linked rows are updated and read back, and the new rows
   exist as drafts.
7. **Market numbers on the sites.** `salesProgress` and `pricePosition` go into
   the projection, omitted when stale or below threshold (§8). They are sent as
   soon as the Atlas contract field and the Susi column exist. The narrative on
   town and developer pages follows after that.
8. **Daily report.** `drip-<site>-<date>.md` shows sent, accepted, held with
   reason, confidence mix, coverage and spend. The SEO lead is told when Susi
   updates first go live.

### Market-intelligence track (owner, 2026-12-22)

The edge over competitors: per-development sales progress (share sold,
velocity) and price trends, built from a year of collected price lists.
Runs beside the drip; AI reads, code computes (§9).

**Two tiers, by cost:**

- **Latest list per development: granular.** Every priced unit with type, area,
  price and status, as §3 already reads it. A stronger model only where status
  is shown by colour alone. At most one such read per development per month.
- **History: trend only.** Per list: per-type min/max price and counts of
  sold / reserved / available units, read with the cheapest model. Reuse any
  existing reading of the same content hash at no cost. Never re-read history
  at unit level.

**Dates.** A historical list is dated by when it was detected: its file's write
time on disk (basis `detected`). No model call to find a printed date for
history. The latest list keeps §3's dating.

**Sources of history:** superseded lists still under `mcp_storage` (752 files,
219 developments, detected 2026-07..12), the older archive in
`/mnt/storage/reai_documents` (~300, 2025-11..2026-04), and
`price_sqm_history` readings since 2026-08. Deduplicate by content hash.

**Metrics (code):** share sold per date with its basis (units printed on the
list, or the project's total units when known); velocity = change in units sold
per month between dated points; price and price/m² change per unit type. Every
figure carries as-of date, basis and sample. Fewer than two comparable points:
no velocity, never a guess. History never sets a current price.

**Order:** (1) inventory, no model; (2) pilot on 10 developments with ≥3 points,
hand-checked, cost measured; (3) backfill on owner go; (4) serve through the
delivery spec (listing position block, town pages).

## 1. The goal

An accurate database of real-estate developments that stays current by itself.
BrokerCenter lists the developments and their Google Drive folders. The pipeline
reads the documents in those folders and updates the database whenever a
document is added, renewed or removed. Websites (Susi on Wix, Costa Atlas,
Casamigo) are fed from this database later. They are out of scope until the
database is right.

Long-term success means these five checks hold on live data every day.
Measure progress in usable listings (§6). `scripts/catalog_checks.py` measures
bookkeeping, not accuracy or readiness.

1. **Coverage.** Every development on BrokerCenter is in the database with its
   verified Drive folder, or is on a review list with the reason.
2. **Current sources only.** Every fact in a development's record comes from a
   document that is in its Drive folder now. Nothing is served from a removed or
   replaced document.
3. **Follows the documents.** Invalidate affected claims and queue gaps within
   one scan cycle. Replacement readings wait for budget. Identical content
   costs nothing.
4. **Prices.** Prices come from the newest price list, per unit type. A list
   older than 90 days carries a dated notice. No current list means no price.
5. **Nothing invented.** Whatever the current documents don't state stays empty
   (shown as N/A / N/D). It is never guessed or carried over from an older
   document.

**Repair, don't replace.** Reuse the existing catalog, jobs, scanner, readers
and reports. No new services, databases, dashboards or agent frameworks.

## 2. The pipeline

Target operation after the restart gates in §6. Recovery starts at Resolve.

| Step | What it does | Model | Built on |
| --- | --- | --- | --- |
| **Discover** | Crawl BrokerCenter's basetotal page. Queue raw candidates. Mark disappeared rows stale, never delete. | No | `sync_basetotal.py`, `reconcile_brokercenter.py`, `brokercenter_root` |
| **Map** | Within quota, resolve the Drive tree before mapping or ingest (§6 step 5). | Budgeted | `structure_classifier`, `development_service.create_candidate`, `verify_mapping` |
| **Watch** | List every verified folder (metadata only) and compare it with `documents`: added, changed, removed. Download added and changed files and extract their text. A removed file's readings leave the record. | No | `scanner_service.run_cycle`, `drive.list_folder_snapshot`, `scan_mcp_updates.process_new_files`, `remove_stale_documents` |
| **Read** | Only admitted gaps. Store each reading by content for reuse. | Budgeted | `price_sqm.extract_price_data`, `extract_info.extract_document_info`, `extracted`, `price_sqm` |
| **Resolve** | Rebuild from current evidence using §3. | No | `catalog._build_structured`, `price_sqm.current_prices`, `facts`, `freshness` |

These stayed out of the automatic path until the checks passed. D3 (2026-12-22)
puts the Atlas drip and Susi fact updates back in, with per-site text; Casamigo
delivery and the investment brief stay out:

- listing copy (`read_write_check` WRITE/CHECK), except per-site drip text;
- publication jobs;
- the investment brief;
- Wix, Atlas and Casamigo delivery, except as D3 directs.

## 3. Rules for the record

**Current documents only.** A document counts while it is in the development's
folder. When it is removed, its figures leave the record. History keeps them, but
nothing serves them.

**Price — the core product.** Prices come from the newest current price list, or
from an availability map that carries prices. They are recorded per residential
unit type: studio, 1–4 bed, penthouse, villa, townhouse, lot. The reader maps the
document's own names to these types.

- Per type, the reader records:
  - the min price with that unit's size;
  - the max price with that unit's size;
  - the size range;
  - the number of priced units;
  - the currency as printed.
- The per-type figures cover the units the list prices and does not mark as sold
  or reserved. When the list shows status only by colour, they cover every priced
  unit, and the record says so.
- Code computes the price per m² at both ends from those price/size pairs.
- The development's min/max is taken across its unit types.
- Some developments keep one list per tower, phase or building (aurora-towers'
  Torre Luna and Torre Sol, the-leaf's Towers A–D). The reader records what part
  of the development a list covers. "Newest list wins" applies within that part,
  so a newer Torre Luna list never erases Torre Sol's prices.
- The list price is the price (owner decision 2026-12-20, replacing "a
  struck-through price is not the price"). When a list prints a list price and an
  offer, promotion or discounted price, even with the list price struck through,
  the list price is served and the offer is recorded as a discount.
- A unit with a price but no area in its row is still read; its area is the one
  printed for its type elsewhere in the document, else null.
- The list's date is the date printed on it (quoted). If none is printed, it is
  the Drive file's modified time, when the developer last updated it (owner
   decision 2026-12-19), then first appearance if both are missing. A re-upload
   of the same content does not make it newer.
- A document's label does not decide. An availability map with priced units is a
  price source; a price list can carry availability. Statuses from a newer
  document override an older price source's unit statuses (owner decision
  2026-12-19).
- A list's own currency (USD or MXN) is kept as printed, with the other currency
  added at the daily rate (`fx-rates` Cloudflare Worker). A currency the list does
  not print is stored as inferred. When a list prints both, either is right.
- A list older than 90 days keeps its amounts, with the notice "Prices as of
  <date>; may have changed" / "Precios a <fecha>; pueden haber cambiado".
- With no current list there is no price: "Price on request" / "Precio a
  consultar". A price never comes from any of these:
  - an older list;
  - a removed list;
  - a brochure figure;
  - a preference for USD lists;
  - a figure stored by an earlier run.
- Commercial units, parking, storage and land for condo use are not residential;
  the reader excludes them.

**Availability.** Units are claimed as available only when the list states it per
unit. The reader records, with a quote, whether availability is stated, shown by
colour only, or not stated.

**Other facts.** For bedrooms, sizes, bathrooms, delivery, amenities, developer,
location and financing, the value comes from the newest current document that
states it, with its quote. When two current documents disagree, the newer one
wins and the disagreement is recorded, which lowers confidence.

**Empty when unstated.** A fact with no reading is null.

**Operator overrides** with provenance still win over readings.

**Confidence** (high / medium / low, with reasons) is computed by code from:

- the age of the sources;
- reads from images;
- recorded disagreements;
- missing core facts.

## 4. Cost rules

**Current allowance: zero pipeline model calls**, including folder classification,
vision, retries, benchmarks and research. Earlier backfill approvals are spent
or withdrawn. Do not resume a batch, even after a reader version change.

Before any paid work, implement and prove these controls in the existing paths:

1. Owner names one provider for DeepSeek V4.1 Flash via Cloudflare AI Gateway,
   a daily limit and a weekly limit in actual provider units, with reset times.
   Disable fallback at every layer. No other models or direct bypasses.
2. Check authoritative remaining allowance before dispatch. Reserve the maximum
   charge atomically against both limits across concurrent jobs; reconcile with
   actual usage afterward. Count failed attempts too. Stop and alert if either
   limit would be exceeded, usage is unavailable or stale, or the next charge
   cannot be bounded. Local token and list-price estimates are diagnostic only.
3. Log listing, source hash, purpose, provider, model, attempt, time, tokens,
   estimated cost and actual usage. At most one budgeted retry per transient
   failure across job restarts. Never retry a quota refusal. Leave work queued
   on hold until the relevant limit resets or the issue is resolved.
4. Reuse valid readings by content. A changed interpretation can make a reading
   stale, but never authorizes a re-read. Only admit the specific missing or
   changed evidence needed for a selected listing. Never re-read a development.

## 5. Recovery baseline (2026-12-21)

The bulk reader was terminated and `mcp_scanner` paused. Automatic publication
was previously disabled (`429278f`). The queue was empty at inspection.
These observations do not prove the controls in §4 are implemented.

Local snapshot: `mcp/data/reports/listing_recovery_presence_20261221.csv`.
Of 791 records, 729 were active, 59 candidates and 3 archived. Each active
record appears once below, by first blocker.

| Active listings | Count |
| --- | ---: |
| No stored sources | 216 |
| Sources present, mapping unverified | 92 |
| Verified mapping, missing basics | 206 |
| Basics present, no served price | 90 |
| Basics present, price older than 90 days | 98 |
| Basics present, recent price | 27 |

The last three groups are **215 recovery candidates**, not verified listings.
Basics mean location, description, amenities, unit types, size and at least
five image files flagged as real estate. Presence does not establish that the
values or images belong to the property. **Usable count: not yet measured.**
`current_prices` and C4 now track served prices; neither proves accuracy.
The last comparable price hand-check was 93.9% (200/213), below 95% and
before subsequent reader changes. Do not extrapolate it to listing quality.

## 6. Work, in order

### Step 0 — Confirm the spending hold

Check scanner, cron, worker queue, direct model paths and recent `model_calls`.
Keep automatic paid work and website delivery paused. Confirm no new calls
during recovery. Use existing local data only; never edit source documents.

### Step 1 — Review the first ten listings

Start with the recent-price group, most populated CSV flags first, slug as
tie-breaker: `adhonai`, `bojo-luxury`, `gobernador-28`, `kalani-25`, `ceiba`,
`central-condo-living`, `costa-celeste`, `costa-residences`, `lua-3030`,
`canopia-villa`. This is a work queue, not a representative quality sample.
Check identity, parent versus unit and rental status first. Route rentals
separately. Record every exclusion or blocker; never silently replace a failure.

For each listing, assemble a read-only before/after record using existing
catalog resolution, stored source snapshots, readings, media, developer links
and verified overrides. Check the mapping revision, source hash, scope and
latest known inventory. Record the snapshot date; do not imply a fresh Drive
check. Replay valid stored results where possible. Preserve history and flag
stale or untraceable legacy values rather than promoting them.

Review identity, location and zone, description, amenities, unit mix, bedrooms,
bathrooms, sizes and area breakdown, price ranges and currency, availability,
delivery, financing, recurring and acquisition costs, developer and photos.
For every field report **verified, uncertain, missing or conflicting**, with
source, date, locator or override provenance, reason and next action. Apply §3
and §9. Withhold unsupported claims; an image flag alone is not a photo review.

### Step 2 — Count usable listings and repair the record

Assign one outcome per listing, in this order:

1. **Unmapped** — no verified link to the correct property.
2. **Conflicting or uncertain** — material identity or core evidence unresolved.
3. **Missing essential evidence** — a required source is absent.
4. **Partial** — evidence exists but reconciliation or review is unfinished.
5. **Usable** — verified identity and location, source-backed property summary,
   unit types and sizes, reviewed property imagery and a checked price and
   availability outcome. Every other field has been reviewed; only supported
   claims are served.

Report usable listings separately as recent, dated with notice, or genuinely
price on request. An unread price source is partial, never price on request.
Unknown availability is not an available unit. Missing optional details do not
block a listing; list the gaps explicitly.

Compare each proposed usable record with its stored evidence by hand. Apply
supported repairs through existing catalog paths, then read back the resolved
record and check that replay is stable. Count it only after readback. Report
the ten outcomes, changed fields, blockers and actual calls. If fewer than ten
qualify, keep the denominator and continue in batches of ten through the
remaining recent, dated and unpriced candidates. Target **ten usable listings**,
not ten attempts. If stored evidence runs out, report the shortfall and stop.

### Step 3 — Prove the spending controls

Before enabling any automation, test §4 offline with simulated usage, including
concurrent workers, retries, restart, exhausted weekly allowance, missing usage
and provider failure. Prove no fallback or duplicate charge on unchanged input.
Keep paid work off until the owner approves the provider, limits and restart.

### Step 4 — Start the daily queue only after recovery and budget checks

Proposed daily ceilings, measured in distinct listings attempted, not successes:

| Queue | Maximum per day |
| --- | ---: |
| Recover incomplete existing listings, closest to usable first | 5 |
| Refresh changed listings, material changes first | 3 |
| Admit new BrokerCenter candidates, oldest first | 2 |

The execution plan (step 5) sets Atlas's live drip to 5 / 3 / 20.
Deduplicate across queues. Unused slots expire. Discovery may queue raw rows
without spending. A shared folder does not admit all its developments.
The ten-listing ceiling never overrides §4. Continue free reconciliation first;
only a specific unresolved gap justifies a paid read.

### Step 5 — Keep it current

Separate metadata scans and invalidation from paid work before restarting
`mcp_scanner`. Queue changed listings instead of reading inline.

- Make the scanner's own price step use the repaired reader and text.
- Skip identical content re-uploaded under a new file id (content hash).
- **BrokerCenter is raw.** A row's Drive link can be one development's folder, a
  developer's folder holding several developments, a city folder, or a mix. An AI
  step must understand the folder before anything is mapped or extracted (owner,
  2026-12-19). Measured 2026-12-19: the AI that understands folders
  (`structure_classifier`) runs only inside the scanner, after a folder is
  already verified; mapping itself (`mapping_service._classify`) is code rules
  (a folder of only sub-folders is "suspicious_shared_parent"). The 320 proposed
  mappings have no folder snapshot at all, and 142 of them share a folder with
  another development, which is the developer-folder case. So:
  - Before mapping, run the folder-understanding step on the row's link: given
    the compact tree (names and counts, never file contents) and the
    BrokerCenter row (development name, developer, city), the AI says what the
    folder is and which sub-folder belongs to which development. Extend
    `structure_classifier` for this (developer and city folders, incomplete
    sub-folders); don't build a second classifier.
  - Code only verifies: the folder ids exist, each development gets one folder,
    no folder is claimed by two developments unless the AI split it.
  - A new row creates a candidate and queues `verify_mapping`.
  - The mapping is promoted automatically when exactly one folder matches;
    otherwise it goes on the review list.
  - Check aliases before creating duplicates. Drain proposed mappings and new
    rows through the daily queues, never as a bulk run.

**Check:**

- Each renewal invalidates affected claims and queues gaps within one cycle.
- Identical re-uploads make no model call.
- The coverage check accounts for every BrokerCenter row.

### Step 6 — Report outcomes and check quality

Report daily: opening and closing usable totals, newly usable, updated,
downgraded, admitted, incomplete by blocker, and actual daily and weekly
allowance consumed and remaining. Show unknown usage as unknown. Include
`catalog_checks.py` as supporting diagnostics only.

Review every proposed usable listing in recovery. Once automated, hand-check
a random sample of completed listings each week across all fields, recording
errors and omissions. Retain the ≥95% hand-checked core price target for
scaling. Hold affected claims and stop expansion on quality failures. No
automatic benchmark, reader-tuning or re-read cycle. Use the existing
`extract_info.extract_document_info` for admitted non-price gaps only.

### Step 6b — Developers (owner, 2026-12-19)

- Link every development to its developer from what its documents, the
  BrokerCenter row and the folder structure state (mostly free).
- Research each developer with the existing DeepSeek research system
  (`evidence-provider`), forums included; every finding states its source, date
  and a quote, never a verdict. Draft: `docs/developer-research-collector.md`.
- Score on 5 developers first; the full run needs its cost approved.

### Step 7 — Remove what was added on top

- Remove the layers built on top of the working pipeline that this plan doesn't
  use:
  - the review/dispute/copy-repair loop;
  - the untracked editorial review;
  - the separate availability/price reading inside `read_write_check`;
  - the price fallbacks.
- Keep `read_write_check`'s writer for the website work.
- Merge the branch into `main` when the owner asks.

**Check:** the full suite passes and the `catalog_checks.py` report is unchanged.

## 7. Owner decisions (2026-12-18)

1. **List date.** A list's date is the date printed on it. If none is printed, it
   is the Drive file's modified time (changed 2026-12-19; was first appearance).
2. **Stale age.** 90 days.
3. **Folder promotion.** A Drive folder is promoted automatically when
   verification finds exactly one matching folder. Anything else goes on the
   review list.
4. **Spend hold (2026-12-21).** The old $2/day list-price cap cannot protect
   the weekly subscription. §4 supersedes it and all earlier batch approvals.
5. **Labels don't decide** (2026-12-19): availability maps are read like price
   lists; the newest document wins on conflicting data.
6. **Exchange rates** (2026-12-19): exchangerate-api, fetched daily by the
   `fx-rates` Cloudflare Worker; secrets in the Cloudflare Secrets Store.
7. **Live model use:** none during recovery, including tests.

## 8. After this, not now

**Susi regional collections requirements.** Review stored discounts, unit prices,
amenities, payment plans and the fields below during recovery. Record gaps;
defer reader expansion and website work. This list authorizes no new reads.

- **Recurring costs.** `extract_info` already extracts `operating_costs` (HOA,
  predial, insurance, maintenance with amount and currency), but §3 "Other facts"
  doesn't name them, so they are neither scored nor resolved. Add them, per unit
  type when the document states it.
- **Area split.** The price reader keeps one total area per unit and never sums
  parts. Keep interior, terrace and land/garden separately when the list prints
  them, as their own nullable fields.
- **Private vs shared features.** The amenity checklist mixes community amenities
  with unit/villa features (private pool, garden, private rooftop/roof rights).
  Record each feature as `shared` or `private` with its quote; rooftop rights are
  a private feature of specific units.
- **Waterfront kind.** Beachfront, marina-front (e.g. TAO Náutico), beach access
  and walking distance are different claims. Store a waterfront kind with a quote;
  null when unstated, never inferred from the name or the map.
- **Materials and finishes.** Already read as `finishes`/`materials` by the old
  extractor, unscored; include them in step 6's reference set.
- **Acquisition estimate.** Only document-stated costs (closing costs, notary,
  trust/fideicomiso, deposits) are catalog facts. Generic statutory rates (ISAI,
  notary %) are not read from developers' documents and belong to the consumer's
  estimate, labelled as an estimate with its own source.

**Listing pages, market intelligence and text (owner, 2026-12-21).** Replaces
the earlier one-frozen-copy-per-listing design where they disagree.

A page is assembled from independent parts, each refreshed on its own
schedule, so one update never regenerates everything:

| Part | Source | Refresh | Shown where |
| --- | --- | --- | --- |
| Listing facts | the record (§3) | when a source document changes | listing |
| Listing position | computed by MCP, no model: price/m² vs town median for the same unit type, quartile, cohort size, date | when its price or the cohort changes | listing |
| Market narrative | weekly city report | weekly | town page only |
| Developer profile | developer research (step 6b) | monthly | developer page only |
| Listing text | written per site from the listing facts and developer facts | when those facts change | listing |
| Town/developer page text | written per site from the report or profile | when the report or profile changes | town or developer page |

Rules:

1. **Market intelligence is never repeated on listing pages.** The narrative
   (market state, trends, tailwinds/headwinds, neighbourhoods, town price
   ranges, coverage) lives once per site on the town page; the developer profile
   on the developer page. A listing shows only its computed position, the date of
   its price list, and links to its town and developer pages.
2. **The position is numbers, not prose:** figures, band, cohort size and date,
   with at most one short framing sentence worded per site. A fixed sentence with
   changed digits is duplicate content.
3. **Shown only when the data supports it.** A cohort figure or town price figure
   appears only when its sample meets a minimum size and is current (thresholds
   set in the delivery spec). Otherwise the block is absent, never padded.
4. **Listing text never states prices, dates, availability or yields.** Those
   are rendered from fields, so a price change is a field update, not a rewrite.
   The weekly report is not an input to listing text.
5. **Text is per site.** Facts are shared; paragraphs are not. Each site has a
   brief (voice, audience, length, sections) as configuration, not code. Text is
   checked against the same verified facts and frozen per listing and per site.
6. **Websites only read.** MCP computes positions and town figures; no site
   computes its own.

Before the first live drip, the delivery spec fixes every field (level, served
now or later, empty state), the slots for later fields (operating costs, area
split, private/shared, waterfront kind, finishes), the position and link
fields, and the matching Susi collection columns, so filling them later is an
ordinary revision, not a resync.

Websites:

- Websites read the record and never compute their own facts or prices.
- Listing copy is written from the record, not by re-reading documents.
- Wix, Atlas and Casamigo deliveries resume once the checks have held for 7 days
  and the owner releases them. D3 (2026-12-22) released the Atlas staging drip
  and Susi fact updates; the owner released Susi go-live on 2026-12-23.
- **Change feed (Susi SEO lead, 2026-12-21).** Consumers (town pages,
  collections, CrawlSEO) need new-listing, price-change, status-change and
  withdrawal signals. Reuse the existing per-slug revision ledger
  (`ingestion_client.RevisionLedger`) and `change_events`; expose them read-only
  to consumers rather than having each site diff the record. No new service.

### Delivery spec (2026-12-22; in force under the execution plan, with D1–D3 overriding)

One projection (`ingestion_projection.project_listing(slug, rev, site_id=…)`)
feeds both sites. Atlas receives it as the ingestion item. Susi receives the
same values mapped onto the Headless `Listings` columns that
`susimacdonald-headless/scripts/lib/listing-rows.mjs` reads, which is the only
mapping the site uses. Empty state is always: field omitted, so the remote value
is kept, or null, so the site renders no block. Nothing is padded.

| Record (item) | Atlas | Susi `Listings` column | Susi rule |
| --- | --- | --- | --- |
| name, `copy.*.title` | title | `title`, `titleEs` | create only |
| — | — | `slug`, `city`, `saleStatus`, `currency` | create only, never on update (ARCHITECTURE.md §5.3) |
| `copy.*.summary` (per site) | Overview | `summary`, `summaryEs` | brief `site_briefs/susimacdonald.json`; written for new and empty rows, and over existing prose that fails `susi_validate.prose_findings` (owner, 2026-12-23) |
| `copy.*.brief` (per site) | In brief | `metaDescription`, `metaDescriptionEs` | same as summary |
| long description | — | `description`, `descriptionEs` | unchanged (existing frozen bundle) |
| `facts.price` | price | `priceFrom`, `priceTo`, `priceShape`, `priceOnRequest`, `priceNote` | converted to the row's pinned currency |
| `copy.*.notices` | notices | `notice`, `noticeEs` | always |
| per-m² history | `pricePerSqm`, `priceHistory` | `priceHistory` (per-m² JSON, `price-history.mjs`) | existing `_price_history_field`, unchanged |
| `propertyTypes`, `bedroomsMin/Max`, `bathrooms` | facts | `propertyTypes`, `bedsFrom`, `bedsTo`, `baths` | omitted when null |
| `lat`, `lng`, `locationPrecision` | location | `latitude`, `longitude`, `address` | written only when `exact` |
| `neighbourhoodSlug` | neighbourhood | `neighbourhood` (name) | only when resolved |
| `media`, `coverIndex` | media, cover | `heroImage`, `gallery` (media objects) | cover first |
| — | — | `warning`, `warningEs` | editorial; the drip never writes them |
| new item | — | `published: false` | shown only after `susi_validate.check_row` passes |

Later slots (null now, filled by an ordinary revision): operating costs, area
split, private/shared feature, waterfront kind, finishes.

**Market figures on a listing** (numbers only, `mcp_server/market_position.py`):

- `salesProgress`: sold share, units printed, sold, as-of date. Uses
  whole-project lists only (`covers_whole`) and lists that state status per unit.
  A change is shown only when it compares two lists at least 182 days apart with
  the same inventory (within 5%) and moves by at least 3 units and 5 points.
  Not sent when the newest list is over 180 days old; a list whose sold count
  exceeds its printed units is not used. First run (2026-12-22): 75 sendable,
  0 changes yet (history starts mid-2026, so changes appear from early 2027).
- `position`: per unit type, price/m² against the town median for the same type
  and currency. Shown only with a cohort of at least 5 other developments, and
  flagged indicative when the own list or most of the cohort is over 90 days old.
- Both need a contract field on Atlas (platform lead) and a column on Susi.
  Until then they are computed and reported, not sent.

## 9. Working rules for the implementing AI

### The trap to stay out of (owner, 2026-12-20)

For weeks, every reading error was answered with another code rule around the AI:
quotes in pieces, keyword lists, "which row is the unit's" checks, per-field
verification. Each rule fixed one document and broke another. The documents are
a mess; code cannot sort them out. The AI can. Rules:

1. **The AI reads.** One document at a time, its own text and images only. It
   transcribes what is printed and says when something is unclear.
2. **Code checks one thing:** that each number the AI gives appears in that
   document. Nothing else. No keyword lists, no layout or row logic, no
   per-field quote grammar.
3. **Unclear is not an error to engineer away.** Colour-only status, a type the
   document doesn't print, a table the AI can't tie to units: store it as
   uncertain (null or "unknown", low confidence), don't serve it as fact. A
   missing value beats a new rule.
4. **A reading error is fixed in the AI's instructions or the pipeline's
   plumbing** (wrong input, wrong document, lost page), never by a new
   verification rule. If the instruction fix doesn't hold, accept the measured
   error rate and mark the field low confidence.
5. **The bar is the hand check on prices** (§6, ≥95%). Extra fields (areas,
   features, payment plans, costs) are captured as read and never block a run.
6. **Stop after two rounds.** If two rounds of fixes on the same kind of error
   don't move the hand-check number, stop and ask the owner instead of starting
   a third.


- Every subagent runs on `open-design/deepseek-v4.1-flash` (2026-12-19; Sonnet when
  the owner asks), passed explicitly.
- Change the existing function named in the step; don't build a parallel one.
- No code interprets documents; the reader does. Code checks that numbers appear
  in the document and applies §3 to what was read. See "The trap" above.
- Report listing outcomes per §6, not document or test counts.
- No live writes beyond the step being executed.
- No live model runs beyond the step's stated budget.
- Never edit source documents.
- Push only when asked.
- Rentals keep their separate workflow.
