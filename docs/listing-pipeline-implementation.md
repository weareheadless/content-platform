# Catalog pipeline — implementation plan

Rewritten 2026-12-18 on the owner's instruction. It replaces the listing-pipeline
contract of 2026-12-13/14 (kept in git history at `8a07252`). Where the runbook
(`mcp/AGENTS.md`), `listing-pipeline-production-plan.md`,
`listing-pipeline-contract-repair.md` or `pipeline-contract.md` disagree with this
plan, this plan wins.

## 1. The goal

An accurate database of real-estate developments that stays current by itself.
BrokerCenter lists the developments and their Google Drive folders. The pipeline
reads the documents in those folders and updates the database whenever a
document is added, renewed or removed. Websites (Susi on Wix, Costa Atlas,
Casamigo) are fed from this database later. They are out of scope until the
database is right.

Done means these five checks hold on live data, every day. Passing test suites
doesn't count. Whether each document was read correctly is measured on a
reference set with hand-checked answers and by hand checks of random samples
(§6). The bookkeeping parts of the checks run in `scripts/catalog_checks.py`.

1. **Coverage.** Every development on BrokerCenter is in the database with its
   verified Drive folder, or is on a review list with the reason.
2. **Current sources only.** Every fact in a development's record comes from a
   document that is in its Drive folder now. Nothing is served from a removed or
   replaced document.
3. **Follows the documents.** An added, renewed or removed document changes the
   record within one scan cycle. Re-uploading identical content changes nothing
   and costs nothing.
4. **Prices.** Prices come from the newest price list, per unit type. A list
   older than 90 days carries a dated notice. No current list means no price.
5. **Nothing invented.** Whatever the current documents don't state stays empty
   (shown as N/A / N/D). It is never guessed or carried over from an older
   document.

**Repair, don't replace.** The pipeline mostly works. BrokerCenter crawl, Drive
scanner, per-document reading and the per-unit price transcription all exist.
What failed is specific:

- price-list text is thrown away;
- the units that are read are not kept;
- figures from removed lists are still served;
- the projection picks the wrong list.

On top of that, a week went into review and copy layers instead of these
defects. This plan fixes the defects in the existing code. It does not add a new
reader, resolver or service.

## 2. The pipeline

The pipeline has four steps that run in one direction. Nothing else runs
automatically.

| Step | What it does | Model | Built on |
| --- | --- | --- | --- |
| **Discover** | Crawl BrokerCenter's basetotal page. A new row becomes a development with a Drive folder to verify. A row that disappears marks the development stale; it is kept, never deleted. | No | `sync_basetotal.py`, `reconcile_brokercenter.py`, `brokercenter_root`, `development_service.create_candidate`, `verify_mapping` |
| **Watch** | List every verified folder (metadata only) and compare it with `documents`: added, changed, removed. Download added and changed files and extract their text. A removed file's readings leave the record. | No | `scanner_service.run_cycle`, `drive.list_folder_snapshot`, `scan_mcp_updates.process_new_files`, `remove_stale_documents` |
| **Read** | One model call per new or changed document. Price lists: every priced unit with type, price, size and status, checked against the text by code. Other documents: their facts. Stored per document and content. | Once per content | `price_sqm.extract_price_data`, `extract_info.extract_document_info`, `extracted`, `price_sqm` (repaired in step 2) |
| **Resolve** | Build each development's record from the readings of its current documents, using the rules in §3. This is plain code: free, deterministic, and it can be re-run any time. | No | `catalog._build_structured`, `price_sqm` merge, `facts`, `freshness` (repaired in step 4) |

These stay out of the automatic path until the checks pass:

- listing copy (`read_write_check` WRITE/CHECK);
- `listing_review`;
- publication jobs;
- the investment brief;
- Wix, Atlas and Casamigo delivery.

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
  decision 2026-12-19). A re-upload of the same content does not make it newer.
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

These are hard limits, not preferences.

1. A model is called only for a document whose content hash has no reading at
   the current reader version. An identical re-upload costs nothing.
2. Nothing re-reads a whole development. Resolving, checks and rebuilds are code.
3. A reader change never re-reads the catalogue by itself. It comes with the
   number of affected documents and a cost estimate. It runs only after owner
   approval, and only on the document types it affects.
4. Text and images go to DeepSeek V4.1 Flash through the Cloudflare AI Gateway
   chain (commandcode, open-design, openrouter, opencode). DeepSeek on open-design
   scored as well as Qwen on the image documents (2026-12-19). Gemini Argon, Astra
   and OpenAI are never used in the pipeline.
5. Every model call is logged: time, document, purpose, model, tokens and list
   cost. The checks report the daily total. A daily cap stops further reads and
   raises an alert instead of overspending.

For scale, from the unit benchmark (list price per price-list page):

| Model | Input | Cost per page |
| --- | --- | --- |
| DeepSeek V4.1 Flash | text | $0.003–0.02 |
| Qwen 3.8 Flash | image | $0.001–0.007 |
| Gemini Argon | image | $0.03–0.36 |

## 5. Where it stands (measured 2026-12-18)

| Area | State |
| --- | --- |
| Discover | The weekly crawl (Mondays 06:00) works. BrokerCenter has 597 rows: 564 matched, 3 gone, and 30 new rows never added (the oldest since 21 September). 421 Drive folders are verified; 320 are stuck at "proposed", 80 of them already with documents. The same cron also publishes listings; this plan removes that step. |
| Watch | The scanner runs about every 3 hours and detects added, changed and removed files: 100 documents were added in the last 7 days, across 31 developments. It reads changed documents inline, and one of today's runs died on a long read. On every change it also queues a republish of the whole listing, which re-reads all of the development's documents and refreshes the investment brief. In 14 days that came to 88 automatic updates, 42 publications, 152 listing reviews and 98 Wix syncs. This is where the money went. |
| Read | There are 3,626 relevant documents (images and videos excluded); 2,852 have text and 2,664 have a reading. The readings come from the old, unversioned extractor and carry no quotes. Readings of removed documents are deleted correctly. |
| Prices | 442 developments have a price list. The per-type min/max price this plan needs is stored nowhere: there is one median price/m² per type and one range string per development. 501 price rows come from lists no longer in Drive and are still served. The development price prefers USD lists, and ties go to the oldest. woha's range (5.91–10.5M MXN) is a misread of its current image-only list, which actually says 10.65–24.19M. Of the newest list per development, 118 are image-only. By Drive date, 327 are older than 90 days and 166 older than a year. |
| Document text | `extractor.extract_text` deliberately discards the PDF text layer of every price list and sends the list to OCR instead. When OCR returns nothing, the list has no text and falls to the vision path. That is how woha's list, which has its prices as plain text, was misread. 82 price PDFs have a text layer the pipeline never stored. The genuinely image-only price documents are 88 image files and 30 scanned PDFs. |
| Price readers | Three readers read the same lists: `extract_info` (range), `price_sqm` (a 3-question call with a vision fallback) and `read_write_check` (availability snapshot). |
| Listings | The old review loop is out of the live path but still in the code. The new `read_write_check` flow is live. 311 of the 319 published listings came from the old flow. This is website work, parked by this plan. |
| Code | 190 commits on `p4-city-guides-editorial`, not merged or pushed. |

## 5b. Progress (2026-12-19)

| Step | State |
| --- | --- |
| 0 Stop the spend | Done. Check passed: no automatic listing, publication, review or Wix job since 2026-12-18 20:00 UTC. |
| 1 Reference set | Done: 36 hand-checked documents (16 orchestrator, 20 Sonnet). |
| 2 Price reader | Repaired: whole layout text, units and per-type figures kept, printed date, scope, currency quote, discounts, status-only rows, unknown type. Score: 34/34 on the first 16; ~59/60 on the 27-document minimal set (only 4 re-run after the last fixes). Not done: two-model agreement on image documents; `recover_price_text.py --apply` (stored text for the scanner path). |
| 3 Re-read | Partial and stopped: 242 of 791 price/availability documents read before every provider ran out of credit. Hand check of 20 (before the fixes): 91.9%, below 95%. 91 read documents are affected by the fixes. woha, xacte, zenit-cancun and aurora-towers not yet read. |
| 4 Projection | Core done (`current_prices`); 150 developments served from repaired reads. Not done: direct SQL readers in `reaiupdate/`; history rows of removed documents not marked expired; `catalog_checks.py` C4 still measures the old storage (reports 0/442). |
| 5 Keep current | Not started. `mcp_scanner` and `mcp_jobs` still run code from before the reader repair. |
| 6 Other documents | Not started. Descriptions, amenities, delivery, financing and developer exist in the record from the old extractor, unscored. |
| 7 Remove layers | Not started. |

## 6. Work, in order

Reading the documents correctly is the core of this plan. Reading needs a model.
Whether a reading is right can only be judged against answers that someone has
checked by reading the document. So accuracy is measured on a reference set of
documents with hand-checked answers (step 1). Every reader, and every later
change to a reader, is scored on that set before it touches the catalogue.

`catalog_checks.py` (see "Bookkeeping checks" below) runs alongside. It only
checks what needs no reading, and it does not measure accuracy:

- the document behind a figure is still in Drive;
- the current version of the document has been read;
- a number the reader returned appears in the document's text;
- the age notice is there.

Each step ends with a check. A step isn't done until its check passes.

### Step 0 — Stop the spend (in place 2026-12-18, `429278f`)

- Stop the scanner from queuing automatic listing updates.
- Remove the publication step from the weekly BrokerCenter cron.
- Cancel queued `auto_update_listing`, `publish_listing`, `listing_review` and
  `sync_wix_listing` jobs, and let running ones finish.
- The scanner keeps scanning and reading new documents.

**Check:** 24 hours with no new job of those four types, and the scanner runs
succeed.

### Step 1 — Reference set (no model spend)

- Pick 30 price documents from the catalogue that cover the hard cases:
  - text and image-only;
  - multi-page;
  - colour-coded availability;
  - towers in separate lists;
  - USD and MXN;
  - commercial units mixed in;
  - a list with no printed date.

  woha and aurora-towers are among them.
- For each document, write the correct answer by reading it:
  - per unit type, the min and max price with their unit sizes;
  - the size range;
  - the currency;
  - the printed date;
  - the availability basis.
- Store the answers with each document's id and content hash under
  `tests/reference/price_lists/`. The documents stay in Drive.

**Check:** every answer has been read from its document, not from a stored
reading. The owner may spot-check any of them.

### Step 2 — Repair the price reader and score it on the reference set

The existing reader, `price_sqm.extract_price_data`, already transcribes every
priced unit with its type, price, size and status, and code already checks each
row against the text (`_units_substantiated_by_text`). Repair it; don't replace
it.

- **Give it the text.** `extractor.extract_text` keeps the PDF text layer for
  price lists, extracted with its layout, and uses OCR or vision only when there
  is no layer. Re-extract the text of the 82 price PDFs that lost it. This is
  free and uses no model.
- **Keep what it reads.** Store per unit type the min and max price with that
  unit's size, the size range and the unit count, computed by code from the
  transcribed units. Today only the median price/m² is kept and the units are
  discarded. Sold and reserved units are excluded, as now.
- **Add the printed date.** Add one field to the existing prompt: the date
  printed on the list, with its quote.
- **Score it on the reference set:** DeepSeek on text documents, and the cheap
  vision models (qwen3.8-flash, glm-5.3-flash, minimax-m3.1-flash) on image
  documents. Change the prompt only where the set shows an error, then re-score.
- **The page image is used when the text isn't enough.**
  - When the text reader finds no prices, the page images go to the vision
    reader. Some PDFs have text but their price table is a picture (manik).
  - Strike-through and colour are visible only in the image. The reference set
    shows how often that matters, and whether price lists should always include
    the page image.
- **Image documents are read by two of those models.** A figure they disagree on
  is withheld and flagged, because code has no text to check an image against.

**Check:** a score table on the reference set (accuracy, cost, time), with
per-type min/max within 1% on at least 95% of types and no wrong figure that
passes the code checks. The budget is under $2.

### Step 3 — Re-read the newest list of every development

- Units were never stored, so every newest list needs one read with the repaired
  reader: 442 documents. 369 have text (55 of them only after recovery) and 73
  need images (39 image files, 34 scanned PDFs).
- The expected cost is about $5–8 at list price. That is above the daily cap, so
  the exact estimate is shown first, and it runs only after approval.

**Check:**

- 20 random lists outside the reference set are checked by hand, with at least
  95% of figures right.
- woha and aurora-towers match their current lists exactly.
- The `catalog_checks.py` price numbers are recorded.

### Bookkeeping checks (alongside, from now on)

`scripts/catalog_checks.py` and the model-call log are in place (`8866976`).
They check only what needs no reading: coverage, figures from removed documents,
unread current versions, price figures absent from their document's text, and
list age. The log covers calls made through `llm_chain`. Readers that call a model
directly are moved onto it in step 2.

### Step 4 — Repair what the record shows

The projection exists: `catalog._build_structured`, `db.get_price_sqm_for_dev`
and `price_sqm._ordered_rows` / `merge_rows`. Fix it to apply §3:

- Use the newest current list, by printed date, then first appearance.
- Remove the preference for USD lists, the ranking that lets the oldest
  observation win, and the column-by-column mix of several lists.
- Remove the price fallback to brochures and availability maps.
- When a document is removed, delete its current `price_sqm` row; history keeps
  it, marked expired.
- Add the 90-day notice. With no current list there is no price.
- Point the direct SQL readers at the same function:
  `reaiupdate/webflow/city_intelligence_mcp.py`, `reaiupdate/lib/sql_source.py`,
  `pulse`, `price_trends` and `market_data`.

**Check:**

- Zero figures are served from removed documents.
- Every development with a current list has per-type prices from its newest list.
- Every list older than 90 days carries the notice.
- Developments without a list have no price.

### Step 5 — Keep it current

The scanner already reads each added or changed document once (its per-document
extraction), skips unchanged content, and removes the readings of removed
documents. Keep it.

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
  - Run this once for the 30 new rows and the 320 proposed mappings. Some new
    rows, such as Musa del Puerto and The Village, already exist under another
    name, so matching needs a look.

**Check:**

- The next real renewals the scanner sees (about 100 documents a week) each
  change the record within one cycle.
- Identical re-uploads make no model call.
- The coverage check accounts for every BrokerCenter row.

### Step 6 — Other documents: measure, then repair

- Brochures, specs, finishes, financing and developer documents are read by the
  existing per-document extractor (`extract_info.extract_document_info`).
- Build a small reference set for them, the same way as in step 1.
- Score the extractor on it and repair what it gets wrong.
- Re-read a document type only if the score shows it is needed, with the count
  and cost estimate, for approval.

**Check:** the score is recorded, and checks 2 and 5 hold.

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
4. **Spend cap.** $2 a day at list price. A one-time backfill above that runs only
   with its own approval (§4, rule 3). The price re-read was approved at $3, then
   $4.90 with the availability maps (2026-12-18/19).
5. **Labels don't decide** (2026-12-19): availability maps are read like price
   lists; the newest document wins on conflicting data.
6. **Exchange rates** (2026-12-19): exchangerate-api, fetched daily by the
   `fx-rates` Cloudflare Worker; secrets in the Cloudflare Secrets Store.
7. **Live model use** (2026-12-19): only minimal tests until the owner approves
   the next re-read.

## 8. After this, not now

Next on the same documents, once prices are proven:

- discounts and promotions;
- per-unit prices;
- amenities;
- payment plans.

The reader already sees the units and the text these come from.

**Susi regional collections ask (2026-12-19), compared with this plan.** Already
covered: per-type unit vs development pricing (§3, step 4), per-unit prices and
payment plans (above; `financing_plan` is already extracted), amenities including
a shared rooftop (step 6, §8), land area (`lot_area_m2_*`), provenance and
freshness (quotes, list date, 90-day notice, confidence). Genuinely missing, to be
added to step 6's reader and reference set when it starts, not before:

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

Websites:

- Websites read the record and never compute their own facts or prices.
- Listing copy is written from the record, not by re-reading documents.
- Wix, Atlas and Casamigo deliveries resume once the checks have held for 7 days
  and the owner releases them.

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
- Report progress with the numbers from `catalog_checks.py`, not test counts.
- No live writes beyond the step being executed.
- No live model runs beyond the step's stated budget.
- Never edit source documents.
- Push only when asked.
- Rentals keep their separate workflow.
