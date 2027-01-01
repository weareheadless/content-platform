# Listing pipeline: implementation and acceptance contract

**Success means a buyer sees the complete, correct property in English and
Spanish, and an unchanged rerun buys no document readings.** MCP owns one
record per property. Every consumer receives an approved projection of it.

## 1. Follow one property from source to screen

| Step | Required result | Stop when |
| --- | --- | --- |
| 1. Read once | Identify original content and reuse its saved reading or reserve one new read. | Identity, mapping or prior charge is uncertain. |
| 2. Save evidence | Each observation keeps its source version, exact quote, page when known, scope and qualifiers. | A required source is missing, unreadable or unverified. |
| 3. Resolve one record | Consolidate current public facts, units, location, prices, media and missing reasons. | A material conflict or ambiguous scope remains. |
| 4. Write both languages | Describe the same complete property in natural English and Spanish from that record. | Either language loses detail or adds claims. |
| 5. Review independently | Check both drafts against saved evidence, then freeze the approved revision. | Review is incomplete, evidence changed or a concern remains. |
| 6. Deliver and verify | Send the approved fields and compare the remote record and both rendered pages to them. | Any receipt, field, image or locale is missing or differs. |

A stop holds the affected work with a reason. Preserve evidence and the last
safe publication. Expiry still requires the limited withdrawal in §5. A fact
absent from a successfully read source is different from an unread source.

## 2. Prove the baseline first

Follow [#25](https://github.com/weareheadless/content-platform/issues/25).
Capture the input versions, existing record, prior copy, prices, ordered media,
cost and consumer state. Trace one representative sale through all six steps
and repeat unchanged before scaling. Keep the original denominator, including
failed, missing and withdrawn cases. Separate observed behavior from targets.

## 3. Read once, including after failures

Verify original bytes against the source hash before compression or OCR. For
native Workspace files require the same Drive ID and exact modification time.
Never infer identity from export time. A rename, duplicate ID, prompt, model,
reader upgrade, reclassification or missing field cannot justify repurchase.
Share reservations across all entry points. Reuse facts only for compatible
property, role and version. Unversioned history protects against duplicate
spend but cannot prove a fact. Preserve history when a file disappears.

Commit a unique reservation before sending. Choose text or images once. Save
the answer and actual accounting; replay locally after interruption. Hold
uncertain charges, malformed or empty results and rate limits for reconciliation.
Never retry a potentially billed request blindly. Explicit rereads require
named owner scope, budget decision and stable request ID. The Susi recovery
exception applies only to that authorized pass; ordinary improvement remains
limited to $2/day and cannot repurchase unchanged readings. Use `llm_chain`
with required headers, native reasoning, no caller retries or output caps.

## 4. Preserve meaning through review

**Mandatory decision rule:** If the answer depends on what a document or
sentence means, the LLM decides from evidence or reports uncertainty. If the
answer follows mechanically from verified fields and an explicit rule, use code.

| Decision | Responsible component |
| --- | --- |
| Which figure is the asking price? Which unit, currency, seller and conditions does it cover? | LLM reader, one document at a time |
| Do two statements describe different layouts or genuinely disagree? Does Spanish preserve “optional”? | Independent LLM reviewer using saved evidence |
| Is this version public and current? Does the quote occur there? Do the numbers match? | Code checks identity, access, excerpts, numbers and types |
| Which approved override takes precedence? What is the range or converted price? | Code applies documented policy and arithmetic to verified fields |
| Has this content been read or delivered? Did the remote fields match? | Code handles reservations, caching, accounting and readback |

For example, a table prints a list price and a discounted price. The reader
identifies and quotes each amount with its role. Code checks the figures and
applies §5's list-price policy. Choosing the larger amount or the left column
would silently invent a role. If the role is unclear, preserve the evidence,
mark it unknown and hold the affected claim.

### Fix the first failure

1. Reproduce the failure with a sanitized fixture. Compare the input the
   reader received, its saved answer, the record and the delivered fields.
2. If input was lost, repair extraction or context assembly. If meaning was
   misread, improve the existing prompt, context or authorized model choice
   for future reads. If a correct answer was lost, fix storage or projection.
3. Reject semantic regexes, keyword dictionaries, filename or layout guesses,
   prose mining and document-specific exceptions, even inside a validator.
   A check may reject unsupported evidence; it must never invent a replacement.
4. Use one implementation per responsibility. Remove superseded paths and
   update their callers together. No speculative fallbacks, extra model passes
   or automatic rereads. The bounded review below and §3 still apply.
5. Show the before/after result and a contrasting case. Distinguish fixture
   checks from measured model accuracy. After two unsuccessful rounds on the
   same reading error, stop and report the measured limit to the owner.

### Evidence and approval

Keep originals, mapping revision, public eligibility, locator, review inputs
and exact excerpts seen, including page boundaries where available. Unknown
pages stay unknown. Exclude private, irrelevant, removed and incompatible
sources. Account for every eligible property document; a price quote alone
cannot establish descriptive coverage. Revalidate on commit and before use.
Commit related facts atomically. Reuse unchanged evidence when only whitespace
changes, while verifying the new identity and access policy independently.

Write from verified facts only. Cover configuration, physical dimensions,
finishes, equipment, access, services, location, amenities and restrictions.
Preserve optional, shared, planned and unit-specific qualifiers. No filler,
prices, dates, availability, returns or investment claims in descriptive copy.
Keep research separate; use grounded city sources and verified developer
evidence. Cache briefs by approved inputs; unpriced ratings require
`Insufficient evidence`. Never fabricate comparable units or completion dates.

An independent reviewer compares both languages with all saved excerpts and
prior useful facts. Check omissions, contradictions, unsupported claims and
parity. Allow one targeted correction from saved evidence and a full recheck.
Keep unresolved human findings open. Freeze facts, media, copy, provenance
and review together per revision and site. Refresh volatile fields separately;
never mutate the frozen revision or let a consumer rewrite it.

## 5. Resolve current facts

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
  sold or reserved. Hold unresolved colour-dependent statuses; never infer availability.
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
- Without current development pricing show “Price on request” / “Precio a
  consultar”. Keep the listing visible and exclude it from numeric ranges.
  An individual resale may use a current version-matched brochure quoting
  that exact home or a verified operator ask with provenance. Never substitute
  a project range. Exact asks omit “From” and “Desde”.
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

**D1 Currency.** Preserve the stated currency. Mark inference explicitly.
Convert for display with the daily rate and record its date. Hold contradictory
or unconvertible amounts without blocking unrelated facts.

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
don't state is null with a reason.
Incomplete evidence or delivery failures still block approval under §1.

**D4 Expired** (owner 2026-12-22, 2026-12-23). A listing is expired when its
Drive folder is unreachable after 3 consecutive scans
(`drive_scan_state.source_health='unreachable'`), when it left the BrokerCenter
crawl (`development_source_state='stale'`), when every stored document of a
file-imported development is refused by Drive (`refresh_document_presence.py`; one document served again lifts it), or when it has no dated
price list or brochure.
Apply withdrawal to existing rows whether published, pinned or unpublished,
even when media is inaccessible. Distinguish `undated_source` from loss of sharing.

- Susi: price on request and the expired notice in both languages. Any existing live row is written as a withdrawn row
  (`wix_service.withdrawn_row`): name, location, classification, the notice,
  price on request and confidence from the record. Like a stale listing it
  stays readable (owner, 2026-12-24): where the record is silent it keeps the
  live row's photos, specs, location and prose (`WITHDRAWN_KEEPS`), except
  prose that states a price, a year, availability, delivery or a yield, and
  never a price, availability or delivery. A create stays blocked.
- Atlas: price, inventory, availability, price history, price per m², sales
  progress and price position are null with low confidence.
  Use `source_expired_not_shared` for lost access and `undated_source` for missing dates.
- Descriptive facts stay; the listing is not deleted. Reverse expiry after a complete scan confirms recovery.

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


## 6. Deliver only approved changes

Block ordinary writes without a matching publication, complete frozen copy,
verified media and a safe field comparison. Explain every removal. A clean
preview alone cannot authorize a write. Keep drafts separate from proposals.

**Target: one projection feeds every site** (`ingestion_projection.project_listing`).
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

For ordinary approved updates Susi keeps only `slug`, `published`, `featured`, `publishedAt`, `payloadId`,
`warning`, `warningEs` from the live row (`wix_service.SITE_OWNED_FIELDS`);
every other column is the record's on every write, and a column the record
does not state is removed (owner 2026-12-23). A new row is created hidden and
shown only after its readback passes `susi_validate.check_row`; then both live
pages must show its title, price and hero. Spanish is in row columns, never the
Translation Manager.

Susi uses one row for both languages. Split the introduction at the 600-character
limit and retain all remaining text in the body without duplication. Verify
ordered media IDs and actual publish state. Rentals use the separate Wix-only
workflow. Casamigo delivery requires separate release.

Atlas requires price, coordinates and cover for normal adoption. Retain the
`field_cleared_on_adopt` warning; alone it permits adoption. After release,
Atlas runs four times daily; its lead controls the hourly cap, initially 50
rows and 100 after two successful live batches. Reconcile final receipts.

**Market figures** (`market_position.py`, numbers only). `salesProgress`:
sold share from whole-project lists that state status per unit; a change only
between lists at least 182 days apart with the same inventory (within 5%),
moving at least 3 units and 5 points; not sent when the newest list is over
180 days old. `position`: price/m² per unit type against the town median,
only with a cohort of at least 5 other developments, flagged indicative when
the data is over 90 days old. History supports trends only.

## 7. Release evidence

1. Run the full isolated test matrix. Exercise discovery, remaps, replacement,
   deletion, expiry and restoration, concurrent workers, crashes, provider
   failures, budget exhaustion, malformed evidence and changes during review.
2. Compare meaning and detail against all 73 pinned December revisions
   (1769–1841) and five negative controls. Report omissions and unsupported
   claims by language. Require correct holds on controls and at least 95%
   exact price ranges on the fixed hand check. Never drop hard cases.
3. Prove unattended discovery through disposable consumer readback. Exercise
   create, update, withdrawal, partial writes, duplicate events, retry and
   rollback. Verify both languages, prices, attributes, notices and photos.
4. Complete a 72-hour soak. Report served, held by reason, verified, failed,
   missing receipts, spend and duplicate purchases. Require zero duplicate
   purchases and no unexplained losses or mismatches. Record rollback and
   obtain explicit owner release before restarting production.
