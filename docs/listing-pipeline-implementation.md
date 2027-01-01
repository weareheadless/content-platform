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

**The LLM interprets; code verifies and applies explicit rules.** The reader
identifies and quotes the list price and discount. Code checks the evidence
and applies §5's list-price rule. An unclear price stays unknown; column
position, amount, keywords and filenames cannot establish what it means.

Trace errors through the input, saved answer, record and delivered fields.
Fix lost context or facts in the existing path. Fix misinterpretation in the
reader's instructions or context for future reads. Show a failing and a
contrasting case. After two unsuccessful rounds, report the measured limit
to the owner. No extra model passes or automatic rereads.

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
- Apply “newest list wins” within the verified tower, phase or building.
  Serve the list price; record a separate offer as a discount.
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
- Keep each row's printed amount, currency and seller. Mark any currency
  inference explicitly; hold unknown, contradictory or unconvertible amounts
  out of ranges. Convert compatible rows into the list's currency and use the
  dated daily rate for display. Exclude resale rows from developer ranges.
  An older extraction cannot override the currency printed on current rows.

**Availability.** Units are claimed as available only when the list states it
per unit. The reader records, with a quote, whether availability is stated,
shown by colour only, or not stated.

**Other facts.** For bedrooms, sizes, bathrooms, delivery, amenities, developer,
location and financing, the value comes from the newest current document that
states it, with its quote. A newer document wins only when scope and
supersession are clear; record the disagreement and lower confidence. Hold
unresolved material conflicts. Operator overrides with provenance take precedence.

**D2 Confidence, never a hold for a missing fact** (owner 2026-12-22). Every
listing carries `confidence` (high/medium/low, reasons in EN and ES, newest
source date), computed by code from source age, reads from images, recorded
disagreements and missing core facts. Both sites display it. A fact our sources
don't state is null with a reason.
Incomplete evidence or delivery failures still block approval under §1.

**D4 Expired.** Expire after three consecutive unreachable folder scans,
removal from BrokerCenter, loss of access to every file for a file-imported
development, or no dated price list or brochure. Distinguish lost sharing
(`source_expired_not_shared`) from missing dates (`undated_source`). Reverse
expiry when a complete check confirms recovery.

Apply withdrawal to existing rows, including pinned or unpublished rows and
rows with inaccessible media. Keep the listing, verified descriptions and
photos. Remove price, availability, inventory, history, per-m² figures, sales
progress and price position. Atlas reports low confidence and the reason.
Susi shows price on request and a bilingual notice; it retains clean live
prose and specs where the record is silent, excluding delivery fields and
prose containing prices, years, availability, delivery or yields. Do not
create an expired listing.

**Mapping.** The LLM matches the BrokerCenter row to a compact folder tree of
names and counts. Code verifies folder IDs and exclusive scope, except for
explicitly resolved splits. Promote only a unique match; hold ambiguity.
Check aliases first and keep parent projects separate from individual units.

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

Use one approved projection for every site. See the
[adapter map](ARCHITECTURE.md#55-consumer-field-map) for destination fields.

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
