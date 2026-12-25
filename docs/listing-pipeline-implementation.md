# Catalog pipeline — the plan

Updated 2026-12-23. This is the one plan. It says where things stand, what is
to be removed, and the way forward: **the websites and the MCP update
themselves from extracted documents**. Where `mcp/AGENTS.md` (runbook) or
`ARCHITECTURE.md` (what runs) disagree with this document, this document wins;
within it, a newer dated owner decision wins over an older one. The previous
version (execution plan of 2026-12-22, recovery steps, zero-call allowance) is
in git at `5cd5f53`; everything in it that still holds is carried over below.

## 1. The goal

```
Drive document, new or changed ──► read once ──► record (MCP catalog) ──► Susi, Costa Atlas, MCP server
```

An accurate database of real-estate developments that stays current by itself.
BrokerCenter lists the developments and their Google Drive folders. A document
is read **once per content version**, when it is added or changed; the record
is rebuilt from current readings; the websites receive the record and nothing
else. Nobody patches a website, pins a value or re-reads a document by hand.

These checks hold on live data every day:

1. **Coverage.** Every BrokerCenter development is in the database with its
   verified Drive folder, or on a review list with the reason.
2. **Current sources only.** Every fact comes from a document that is in its
   Drive folder now. Nothing is served from a removed or replaced document.
3. **Follows the documents.** A new or changed document is read within one scan
   cycle; identical content costs nothing.
4. **Prices** come from the newest price list, per unit type. Older than 90
   days carries a dated notice. No current list means no price.
5. **Nothing invented.** What the current documents don't state is null with a
   reason, and lowers confidence.

**Repair, don't replace.** Reuse the existing catalog, jobs, scanner, readers
and reports. No new services, databases, dashboards or agent frameworks.

## 2. Where things stand (measured 2026-12-23)

**Catalog.** 791 records: 729 active, 59 candidates, 3 archived. Active by
freshness: 120 fresh, 314 stale, 295 expired. 442 active developments have a
price list or availability map; **225 serve a price, 217 do not**, 215 of them
because no current list has a reading the server accepts.

**Why prices are missing.** Serving takes only readings stamped by the repaired
reader (`price_sqm` envelope `reader`). Of 1,396 stored price readings only 496
carry a stamp; about 900 were written by the reader before the repair. About
514 price documents have never been read by the repaired reader.

**Why money was wasted.** Model spend this month is $20.67, $9.42 of it on
price lists. 355 of 896 price documents were read on 2 to 5 different days.
Since 2026-12-18 the price reader changed about 15 times, and each change of
`PRICE_READER_VERSION` made the backfill re-read every document it had already
read. Output caps (`max_tokens`) made reasoning models spend the whole budget
thinking and answer nothing, which was paid for and retried. Both causes are
closed by rule 4.1 and 4.2 below; the cap is already gone (commit `513ffbf`).

**Providers.** All model calls go through `mcp_server/llm_chain.chat`, which
never sends an output cap. opencode and commandcode answer in full.
open-design and openrouter refuse with 402 (no credit): the chain skips them
until they are funded. One path still bypasses the chain:
`reaiupdate/webflow/city_research_deepseek.py` (weekly city research) calls
api.deepseek.com directly with `max_tokens` 16000.

**Costa Atlas.** Live drip 4×/day (5 recovery / 3 change / 20 new). 20 of 725
listings current on the site; batches are held on `field_cleared_on_adopt`
(D2).

**Susi (Wix Headless `Listings`).** 229 rows, 155 linked to the catalog. Rows
are written whole from the record (commit `5cd5f53`). The daily Susi drip is
**paused**. It wrote 25 rows before it was stopped; 17 of them now show "Price
on request" because their price lists were never read by the repaired reader.
38 rows of expired listings are withdrawn rows; they keep their live photos
and clean prose (owner 2026-12-24). Blocked from publication: buluc (no images), singular-joy (1
photo), ikebana-boulevard-luxury-villa and nativo (no description), duna
(source unavailable), constelada and xeiba (mapping required),
costalina-residences, casa-dragonfly and kaahal (verify, promote, ingest).

**Jobs.** 1,069 succeeded, 194 failed, 17 waiting for review. The investment
brief failed for the-leaf, tankah-52 and tringulo (output caps and unfunded
providers); rerun after Phase 1.

**Paused schedules.** Susi drip (10:40) and the Pulse wire (`generate_wire.py`,
catalog hold since 2026-12-21). BrokerCenter discovery runs daily at 06:00
again (2026-12-24): new rows become candidates and are verified, ingested and
extracted automatically. Of 634 BrokerCenter rows, 408 were watched; a check of
the 207 never-verified mappings found 34 clean folders (now ingested), 163 Drive
404s (never shared or deleted) and 10 duplicates or shared parents. The scanner (`mcp_scanner`, hourly), the Atlas
drip and the document-presence check (05:50) run.

**Code.** Branch `p4-city-guides-editorial` is 250 commits ahead of `main`,
committed locally, not pushed. Twelve other local branches exist.

## 3. The pipeline

| Step | What it does | Model | Built on |
| --- | --- | --- | --- |
| **Discover** | Crawl BrokerCenter's basetotal page, queue raw candidates, mark disappeared rows stale, never delete. | No | `sync_basetotal.py`, `reconcile_brokercenter.py` |
| **Map** | Understand the folder, then verify one folder per development (§5 "Mapping"). | Yes, per new row | `structure_classifier`, `development_service.create_candidate`, `verify_mapping` |
| **Watch** | List every verified folder (metadata only), compare with `documents`: added, changed, removed. Download added and changed files, extract text. A removed file's readings leave the record. | No | `scanner_service.run_cycle`, `remove_stale_documents` |
| **Read** | Read each added or changed document **once** (§4.1). | Yes, per new content | `sync.sync_development(changed_only=True)`, `price_sqm`, `extract_info`, `drip_vision` |
| **Resolve** | Rebuild the record from current readings using §5. | No | `catalog._build_structured`, `price_sqm.current_prices`, `facts`, `freshness` |
| **Deliver** | Send changed listings to each site at its daily cadence; read each write back. | Text only, once per changed fact set | `drip_job`, `ingestion_projection`, `wix_service`, `read_write_check` |

## 4. Operating rules (owner, 2026-12-23)

1. **A document is read once per content version.** The key is the file's
   content hash. A changed reader, prompt or version never re-reads a document
   already read; it applies to documents added or changed from then on. Any
   re-read of stored documents is a named owner decision with a cost cap
   (`--max-cost`), run once, resumable, and never repeated after a later
   reader change. A changed interpretation can make a reading stale; it never
   authorizes a re-read.
   *Standing exception (owner, 2026-12-23): the improvement drip* (§7 Phase 1)
   may ask a stored document once for the fields the record now needs, when
   its reading predates them or it was never read, within
   `IMPROVE_DAILY_BUDGET_USD` ($2 a day). The ask is recorded per content
   hash and never repeated for the same content.
2. **No output cap is ever sent to a provider** (`max_tokens`,
   `max_completion_tokens`, `max_output_tokens`). `llm_chain.chat` strips them.
   An empty answer moves the chain to the next provider; it is never retried
   with a bigger or smaller budget.
3. **One provider chain.** Every model call, the investment brief included,
   goes through `llm_chain.chat` (opencode, commandcode, open-design,
   openrouter, whichever are funded). No direct provider calls.
4. **Spend.** Steady state pays only for new or changed documents, new
   images, and text for listings whose facts changed. Every call is logged in
   `model_calls`; the daily drip report shows the day's spend by purpose.
   Never retry a quota refusal. Reuse readings by content hash.
5. **The site shows the record and nothing else.** A row is written whole from
   the record; a value the record lacks is removed from the site. A wrong value
   is fixed at its source (document, reading, mapping or generator), never on
   the site and never by a pin.
6. **No live fixes during a rollout.** While Phases 0–3 run, no reader or
   prompt changes. A failed check stops the step; the cause is fixed in the
   pipeline and the step rerun.
7. **The AI reads documents; code only checks that its numbers appear in
   them** (§9). A reading error is never answered with a new code rule.

## 5. Rules for the record

**Current documents only.** A document counts while it is in the
development's folder. When it is removed, its figures leave the record. History
keeps them, but nothing serves them.

**Price — the core product.** Prices come from the newest current price list,
or from an availability map that carries prices. They are recorded per
residential unit type: studio, 1–4 bed, penthouse, villa, townhouse, lot. The
reader maps the document's own names to these types.

- Per type, the reader records the min price with that unit's size, the max
  price with that unit's size, the size range, the number of priced units and
  the currency as printed.
- The per-type figures cover the units the list prices and does not mark as
  sold or reserved. When the list shows status only by colour, they cover every
  priced unit, and the record says so.
- Code computes the price per m² at both ends from those price/size pairs. The
  development's min/max is taken across its unit types.
- Some developments keep one list per tower, phase or building (aurora-towers'
  Torre Luna and Torre Sol, the-leaf's Towers A–D). The reader records what part
  of the development a list covers. "Newest list wins" applies within that part.
- The list price is the price (owner 2026-12-20). When a list prints a list
  price and an offer, the list price is served and the offer is recorded as a
  discount.
- A unit with a price but no area in its row is still read; its area is the one
  printed for its type elsewhere in the document, else null.
- The list's date is the date printed on it (quoted). If none is printed, it is
  the Drive file's modified time (owner 2026-12-19), then first appearance. A
  re-upload of the same content does not make it newer.
- A document's label does not decide. An availability map with priced units is
  a price source; statuses from a newer document override an older price
  source's unit statuses (owner 2026-12-19).
- A list older than 90 days keeps its amounts, with the notice "Prices as of
  <date>; may have changed" / "Precios a <fecha>; pueden haber cambiado".
- With no current list there is no price: "Price on request" / "Precio a
  consultar". A price never comes from an older or removed list, a brochure
  figure, a preference for USD lists, or a figure stored by an earlier run.
- Commercial units, parking, storage and land for condo use are not
  residential; the reader excludes them.
- **Each unit has its own currency and seller** (owner 2026-12-23, reader
  `2026-12-25`). A list can price some rows in another currency (residencia:
  "Reventa Mxn" rows in a "PRECIO USD" table). The reader gives each row the
  currency printed for it, and "unknown" when the list mixes currencies and
  nothing says which one a row is in. Code converts a row in another currency
  into the list's currency with `currency.convert` and keeps the printed figure
  (`printed_price`, `printed_currency`); an unknown or unconvertible row keeps
  its printed figure, has no price (`price_held`) and never feeds a range. The
  reader also marks a row "developer" or "resale" when the list says who sells
  it. Resale rows stay out of the list's price when the list also prices the
  developer's own units. When every priced row names the reader's currency,
  an older extraction of the same file cannot relabel the list (marina-aqua,
  2026-12-24: USD rows stored as MXN).

**D1 Currency is never a blocker** (owner 2026-12-22). The record keeps each
price in the currency its list prints; a currency the list does not print is
stored as inferred. A site shows its own currency, converted with the daily
rate from the `fx-rates` Cloudflare Worker (`data/exchange_rates.json`,
`mcp_server.currency.convert`), and records the rate date. Market comparisons
convert to USD first. Withholding stays only for `currency_contradicts_quote`.

**Availability.** Units are claimed as available only when the list states it
per unit. The reader records, with a quote, whether availability is stated,
shown by colour only, or not stated.

**Other facts.** For bedrooms, sizes, bathrooms, delivery, amenities, developer,
location and financing, the value comes from the newest current document that
states it, with its quote. When two current documents disagree, the newer one
wins and the disagreement lowers confidence. A fact with no reading is null.
Operator overrides with provenance win over readings.

**D2 Confidence, never a hold for a missing fact** (owner 2026-12-22). Every
listing carries `confidence` (high/medium/low, reasons in EN and ES, newest
source date), computed by code from source age, reads from images, recorded
disagreements and missing core facts. Both sites display it. A fact our sources
don't state is sent as null with its reason. A delivery is held only for a
cleared field with no missing reason, a validation error, a location downgrade
or a price contradiction.

**D4 Expired** (owner 2026-12-22, 2026-12-23). A listing is expired when its
Drive folder is unreachable after 3 consecutive scans
(`drive_scan_state.source_health='unreachable'`), when it left the BrokerCenter
crawl (`development_source_state='stale'`), when every stored document of a
file-imported development is refused by Drive (`refresh_document_presence.py`,
daily 05:50; one document served again lifts it), or when it has no dated
price list or brochure.

- Susi: price on request and the expired notice in both languages. A live row
  with no publication is written as a withdrawn row
  (`wix_service.withdrawn_row`): name, location, classification, the notice,
  price on request and confidence from the record. Like a stale listing it
  stays readable (owner, 2026-12-24): where the record is silent it keeps the
  live row's photos, specs, location and prose (`WITHDRAWN_KEEPS`), except
  prose that states a price, a year, availability, delivery or a yield, and
  never a price, availability or delivery. A create stays blocked.
- Atlas: price, inventory, availability, price history, price per m², sales
  progress and price position are null with reason `source_expired_not_shared`;
  confidence low, first reason "source no longer shared".
- Descriptive facts stay; the listing is not deleted. The first complete scan
  reverses the expiry by itself.

**Mapping.** A BrokerCenter link can be one development's folder, a
developer's folder holding several, a city folder or a mix. The folder
classifier (`structure_classifier`) reads the compact tree (names and counts,
never contents) with the BrokerCenter row and says which sub-folder belongs to
which development. Code only verifies that folder ids exist, each development
gets one folder, and no folder is claimed twice unless the AI split it. A
mapping is promoted automatically when exactly one folder matches (owner
2026-12-18); anything else goes on the review list. Check aliases before
creating a duplicate. A parent project and a unit stay separate.

**Photos** (owner 2026-12-21). Developer-supplied photos recorded as
`developer_shared` or `developer_public` may be used. Every new or changed
image is classified by vision within the drip budget, EN and ES alt and caption
from the same review; never substitute filename tags or an old reading. Only
confirmed real-estate images are sent (showroom, render, interior, exterior,
amenity), ranked by score; the cover is the highest-ranked showroom, render or
exterior, else (owner 2026-12-25) the highest-ranked interior or amenity; a
floor plan, logo or construction photo is never the cover. Floor plans stay typed and out of the gallery; construction photos go
only to `construction_updates[]` with an evidenced `captured_at`. A changed
image hash advances the listing revision.

## 6. Websites

### What a listing shows (owner, 2026-12-23)

This is the end of the pipeline. Every listing page on every site shows these
facts **when the record has them**. A fact the record doesn't have is not
shown, and its missing reason lowers confidence. Nothing is padded or guessed.

| Shown | From the record | Shown only when |
| --- | --- | --- |
| Price from / to | newest current list, per unit type (§5) | a current list; older than 90 days with the dated notice; else "Price on request" |
| Price per m² from / to | computed by code from the list's price/size pairs | the price is shown |
| Available units | units the newest list marks available, per type, with the list date | the list states status per unit (not colour only) |
| Sold percentage | `salesProgress`: share sold, units printed, as-of date | §6 "Market figures" thresholds |
| Description | per-site text from verified facts (`read_write_check`) | always; no price, date, availability or yield in it |
| Amenities | verified amenities, EN and ES, each with its quote | stated in a current document |
| Delivery date | planned `YYYY-MM` or "immediate" | stated in a current document |
| Developer | name, linked to its developer page (profile, track record) | the developer is proven from the documents or the BrokerCenter row |
| Also | unit types, bedrooms, bathrooms, sizes, location, photos, confidence | as stated |

An expired listing (D4) shows none of the price, per-m², availability or sold
figures; it shows the expired notice and keeps its descriptive facts.

**Where each site stands (2026-12-23; Susi columns added 2026-12-24, Phase 3b).** The Atlas projection already carries
all of them (`price`, `pricePerSqm`, `availability` and `unitInventory`,
`salesProgress`, `amenities`, `deliveryDate`, `developer`). Susi's `Listings`
collection carries price, description, delivery (65 rows), developer name (64)
and a text `availability` (43); it has **no column** for amenities, price per
m², available-unit counts or sold percentage, and no developer pages yet.
Phase 3b closes this.

**Listing pages are assembled from independent parts** (owner 2026-12-21),
each refreshed on its own schedule:

| Part | Source | Refresh | Shown where |
| --- | --- | --- | --- |
| Listing facts | the record (§5) | when a source document changes | listing |
| Listing position | computed by MCP, no model | when its price or the cohort changes | listing |
| Market narrative | weekly city report | weekly | town page only |
| Developer profile | developer research | monthly | developer page only |
| Listing text | written per site from the listing facts | when those facts change | listing |

1. Market intelligence is never repeated on listing pages.
2. The position is numbers, not prose.
3. A figure is shown only when its sample is large and current enough;
   otherwise the block is absent.
4. **Listing text never states prices, dates, availability or yields.** Those
   are fields. The overview describes configuration, location and verified
   amenities only; investment claims belong in the investment brief and the
   town page.
5. Text is per site (brief in `mcp/site_briefs/<site>.json`), checked against
   the verified facts (`read_write_check`) and frozen per listing and site.
6. Websites only read. MCP computes; no site computes its own facts.

**One projection feeds every site** (`ingestion_projection.project_listing`).
Atlas receives it as the ingestion item; Susi receives the same values on the
Headless `Listings` columns (`wix_service.build_listings_fields`).

| Record | Atlas | Susi `Listings` column |
| --- | --- | --- |
| name, `copy.*.title` | title | `title`, `titleEs` |
| — | — | `slug`: the URL, kept from the live row |
| `copy.*.summary` / `copy.*.brief` | Overview / In brief | `summary(Es)`, `description(Es)`, `metaDescription(Es)` |
| `facts.price` | price | `priceFrom`, `priceTo`, `priceShape`, `priceOnRequest`, `priceNote` (USD at the day's rate) |
| `copy.*.notices` | notices | `notice`, `noticeEs` |
| per-m² history | `pricePerSqm`, `priceHistory` | `priceHistory` |
| types, bedrooms, bathrooms | facts | `propertyTypes`, `bedsFrom`, `bedsTo`, `baths` |
| `lat`, `lng` when `exact` | location | `latitude`, `longitude`, `address` |
| `media`, `coverIndex` | media, cover | `heroImage`, `gallery` (media objects) |
| confidence | `facts.confidence` | `confidence`, `confidenceReasons(Es)` |

Susi keeps only `slug`, `published`, `featured`, `publishedAt`, `payloadId`,
`warning`, `warningEs` from the live row (`wix_service.SITE_OWNED_FIELDS`);
every other column is the record's on every write, and a column the record
does not state is removed (owner 2026-12-23). A new row is created hidden and
shown only after its readback passes `susi_validate.check_row`; then both live
pages must show its title, price and hero. Spanish is in row columns, never the
Translation Manager.

**Cadence.** Atlas: 5 recovery, 3 change, 20 new per day. Susi: 30 changes a
day until every linked row passes, then 5/3/2. Casamigo (Payload) delivery
stays off until the owner releases it. Rentals keep their separate Wix-only
workflow (`mcp/AGENTS.md`).

**Market figures** (`market_position.py`, numbers only). `salesProgress`:
sold share from whole-project lists that state status per unit; a change only
between lists at least 182 days apart with the same inventory (within 5%),
moving at least 3 units and 5 points; not sent when the newest list is over
180 days old. `position`: price/m² per unit type against the town median,
only with a cohort of at least 5 other developments, flagged indicative when
the data is over 90 days old. Sent once the Atlas contract field and the Susi
column exist. History is read for trends only: per list, per-type min/max and
sold/reserved/available counts with the cheapest model, dated by detection,
reused by content hash, never re-read at unit level, and never a current price.

## 7. The way forward

Each phase has a done-check. A failed check stops the phase; the cause is
fixed in the pipeline (rule 4.6) and the phase rerun.

**Phase 0 — Freeze the reader.** `scripts/backfill_price_sqm.py`
`_is_already_read` treats a document as read when its stored reading carries
any repaired-reader stamp for the same content hash, whatever the version.
`PRICE_READER_VERSION` stays a label, never a re-read trigger. The scanner's
per-file read (`sync.sync_development(changed_only=True)`) stays the only
steady-state path.
*Done when:* `backfill_price_sqm.py --all --estimate` lists only documents with
no repaired reading, and a test proves a version bump selects nothing.
*Status 2026-12-23:* done (`test_a_reader_version_bump_selects_nothing`,
`test_a_changed_file_is_read_again`).

**Phase 1 — The improvement drip (owner, 2026-12-23).** Replaces the one-off
bulk read. `scripts/improve_drip.py` (`mcp_server/improve_drip.py`) runs daily
within `IMPROVE_DAILY_BUDGET_USD` ($2) and reads the stored documents the
record still needs, highest value first:

1. listings linked to a site: the newest price list of each development, then
   brochures and specs, then older price lists;
2. the same order for every other active development.

Within a tier, the development whose documents changed most recently goes
first, so a document the scanner just detected moves its gaps forward.
*Price* work is a price list or availability map with no repaired reading for
its current content, read and stored through the backfill's own path. *Facts*
work is a brochure or spec whose reading predates the fact fields (no
`total_units` key) or that was never read, asked with the current
`extract_info` prompt, which asks every field at once (unit types, bedrooms,
bathrooms, total units, sizes, amenities, delivery, developer, financing).
Each content version is asked once: a stored reading is the record, a
document that answered nothing is in the ledger (`data/improve/ledger.json`)
with its md5, and only a provider failure is retried, on a later run, at most
3 times. The run holds `/tmp/price-reread.lock`, so it never overlaps a
backfill; each run writes `data/improve/reports/<day>-<time>.{json,md}`.
Backlog at the start: 1,155 documents, about $8 at the measured $0.01–0.024
per price list with page images and $0.002 per brochure (Susi-linked tiers
about $1.80, done on day 1; the rest in about four more days). The `backfill_price_sqm.py --all --max-cost 3` run
started 2026-12-23 07:14 covers part of the price tiers; the drip skips what
it stored.
*Done when:* the queue is empty or every remaining document has a recorded
outcome, and no day spent more than its budget.

**Phase 2 — Dry-run gate on every linked Susi row.** Build every linked row
from the record without writing, compare with the snapshot taken before the
whole-row write (`listings-snapshot-before-whole-row-20261223.json`). No row may
lose a price unless its list is gone or expired.
*Done when:* the owner has the table of price, text and photo changes per row
and has said go.

**Phase 3 — Restore Susi and restart the drip.** Rewrite the 17 rows that lost
their price, then the drip at 30 changes a day with readback and the EN/ES live
check, then the 10:40 cron back on at 5/3/2. Rerun the investment brief for
the-leaf, tankah-52 and tringulo.
*Done when:* every linked row's readback has no findings, and the daily report
lists every row sent and held.

**Phase 3b — Complete the Susi listing** (§6 "What a listing shows").
Add `Listings` columns `amenities`, `amenitiesEs`, `pricePerSqmFrom`,
`pricePerSqmTo`, `availableUnits` (per type, with the list date) and
`salesProgress`; `wix_service.build_listings_fields` fills them from the same
projection Atlas gets; `ListingDetailView.astro` renders each block only when
its value is present, in both languages. Developer pages follow with the
developer research (§7, after steady state); until then the developer name is
shown unlinked.
*Done when:* a test listing that has every fact shows all of them on both
language pages, a listing missing a fact shows no empty block, and the
readback check covers the new columns.
*Status (2026-12-24): built, rolling out.* MCP `b9c1785`, Susi `2cf9776`.
The row also carries `priceListDate` and `builtAreaFrom` (`builtArea` alone is
the largest unit). Amenities are the union of every brochure's, as fixed EN/ES
labels (`normalize.AMENITY_LABELS`). Available units count only lists that mark
every unit (Central Condo Living's leaves 7 unmarked, so it shows none). Price
per m², units, sold share and list date are absent without a shown price and
on a withdrawn row. The page no longer prints the price note when it repeats
the price. Verified live on Aurora Towers (all but sold share) and Central
Condo Living (sold share, no units), EN and ES, desktop and 390px. A live row
without the columns reads as a finding, so the Susi drip rewrites every linked
row at its change cadence; no backfill step.
*One home per fact (2026-12-24, MCP `1eb8164`, `4b3cac1`; Susi `e66cca9`,
`a922e15`).* Amenities live only in the `amenities` columns: the body no
longer ends with an Amenities list, and the page draws the chips as a chapter
of the story beside the photographs. The site brief (`2026-12-24.1`) says the
text describes what the place is and how it lives, never the figures or the
amenity list the page shows; `site_text` writes from the projection's facts
(current sources, as the chips) through the shared provider order. The
story's sticky photograph follows reading progress (five frames however short
the copy) and each desktop chapter holds a minimum height, so short text still
moves the photographs. All 111 linked rows rewritten the same day; rows held
for a paid publication keep their legacy text. On 2026-12-24 twelve of the
excluded rows were published with a fresh READ/WRITE/CHECK bundle, given new
site text and rolled out through the same row path; the-fives-downtown and
vibbe stay held on content blockers (price confirmation; images and price
review) and ten more are held with publication blockers. Open: the
Specifications section of the body still repeats beds and size from the facts
panel.

**Phase 4 — Clean up** (§8), one commit per item, full suite green.

**Steady state.** The scanner reads each new or changed document once; the
improvement drip asks what is still missing within its daily budget; the
record is rebuilt; each site's drip delivers changed listings at its cadence
with readback; the daily report shows sent, held with reason, confidence mix,
coverage and spend. Nothing is re-read, patched or pinned by hand.

**After the steady state holds for 7 days, on owner go:** BrokerCenter
discovery and the Pulse wire back on; price position on both sites; Casamigo
delivery; merge into `main` and push. Then, each as an ordinary revision into
slots that are null now: recurring costs (`extract_info` already reads
`operating_costs`), area split (interior, terrace, land), private vs shared
features, waterfront kind, finishes; a read-only change feed for consumers
from `ingestion_client.RevisionLedger` and `change_events` (Susi SEO lead,
2026-12-21); developer research with source, date and quote per finding
(`docs/developer-research-collector.md`), scored on 5 developers before a full
run.

## 8. What is to be removed

**Documents.**

| What | Why |
| --- | --- |
| `reaiupdate/docs/test_prices.py`, `zonna_table_preview.html`, `zonna_table_v2.html` | Scratch files of the legacy Qdrant pipeline, filed under docs |
| `reaiupdate/docs/architecture.md`, `architecture-v2.md`, `skills.md` | Legacy Qdrant pipeline analysis; `app-architecture.md` stays while pm2 `admin_app` runs it |
| `mcp/data/reports/recovery_batch*.md` | Reports of recovery steps this plan no longer has; history only |

`ARCHITECTURE.md` and `mcp/AGENTS.md` are updated with this plan (no Susi
cron, write-once identity, recovery wording).

**Code.**

| What | Why |
| --- | --- |
| `mcp_server/editorial_review.py`, `scripts/benchmark_editorial_review.py` (untracked) | Import the removed `listing_review`; not in the pipeline |
| Caller-side output budgets and their doubling retries: `price_sqm._call_llm_json` and `PRICE_DATA_MAX_TOKENS`, `extract_info._call_llm_json`, `read_write_check.MAX_OUTPUT_TOKENS` and the split write, `wix_writer` budget, `image_caption`, `wire`, `drip_vision`, `developer_cv`, `location_review`, `structure_classifier`, `generate_investment_brief.call_deepseek_text` | Dead since `llm_chain.chat` strips every cap (rule 4.2); the retries only cost money |
| Direct DeepSeek call in `reaiupdate/webflow/city_research_deepseek.py` | Bypasses the provider chain (rule 4.3); route it through `llm_chain.chat` |
| `PRICE_READER_VERSION` as a re-read trigger | Phase 0 (rule 4.1) |
| Bathrooms parsed by regex from description text in `wix_service.build_listings_fields` | Code interpreting a document (§9); bathrooms come from the record or are absent |
| One-off scripts nothing runs: `list_price_reread_affected.py`, `history_pilot.py`, `dry_run_read_write_check.py`, `audit_read_write_check.py`, `export_qdrant_snapshot.py`, `freeze_release_population.py`, `backfill_drip_vision.py`, `backfill_addresses.py` | Their runs are done; each is checked for a caller before removal |
| Local branches merged into `main` | After the merge |

**Kept, though it looks unused:** `dispute_corrections` (catalog, facts and
Wix content import it), `developer_reputation` (used by `developer_cv`), the
vision price fallback for image-only lists.

## 9. Working rules for the implementing AI

### The trap to stay out of (owner, 2026-12-20)

For weeks, every reading error was answered with another code rule around the
AI: quotes in pieces, keyword lists, "which row is the unit's" checks, per-field
verification. Each rule fixed one document and broke another. The documents are
a mess; code cannot sort them out. The AI can.

1. **The AI reads.** One document at a time, its own text and images only. It
   transcribes what is printed and says when something is unclear.
2. **Code checks one thing:** that each number the AI gives appears in that
   document. No keyword lists, no layout or row logic, no per-field quote
   grammar.
3. **Unclear is not an error to engineer away.** Store it as uncertain (null or
   "unknown", low confidence); a missing value beats a new rule.
4. **A reading error is fixed in the AI's instructions or the pipeline's
   plumbing,** never by a new verification rule, and never during a rollout
   (rule 4.6). If the fix doesn't hold, accept the measured error rate and mark
   the field low confidence. The fix applies to new documents (rule 4.1).
5. **The bar is the hand check on prices** (≥95%). Extra fields never block a
   run.
6. **Stop after two rounds.** If two rounds of fixes on the same kind of error
   don't move the hand-check number, stop and ask the owner.

### Rules

- Change the existing function; don't build a parallel one.
- Report listing outcomes (served, held with reason, on the site), not
  document or test counts.
- No live writes beyond the step being executed; verify every write by reading
  it back.
- No live model runs beyond the step's stated budget; tests never touch the
  live catalog or call a model.
- Never edit source documents. Never invent a fact, provenance, date or photo.
- Push only when asked.
- Subagents run on `open-design/deepseek-v4.1-flash` unless the owner names
  another model.
