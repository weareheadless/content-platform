# Listing pipeline implementation and acceptance

Start with [MCP first, websites second](ARCHITECTURE.md).
The [listing rules reference](listing-rules.md) contains pricing, evidence,
delivery and release details. Track implementation in
[GitHub #25](https://github.com/weareheadless/content-platform/issues/25).

## Stage 1: build a verified MCP record

Resume from evidence on #26–28. Check the branch, local changes and latest
issue results first. Work in the existing scanner, sync, recovery and catalog
paths. Use a private database copy for replay and fake providers for tests.
Keep the live catalog read-only. This plan authorizes no purchases, live jobs,
schema changes, consumer writes, publication, restart or merge. Wix stays held.

### Whole-path verification

On a private catalog, enable `MCP_STAGE1_OAUTH=1` to exercise the normal
scanner's text document readers through the existing Codex ChatGPT login.
The validation route has no API-key fallback, does not infer OAuth costs,
and holds unsupported inputs. Keep production routing and jobs untouched.

January 2: a new disposable development passed the scanner, receipt,
generated/effective preflight and private materialization flow. Two Luna
OAuth calls covered a new brochure and price PDF; both receipts applied.
Two bilingual details and the MXN 2,400,000 list, 2,100,000 cash promotion and
2,300,000 financing total survived. Preflight had no blockers. Unchanged
replay made no calls, changed no receipts and wrote no publication revisions.
This proves the fresh path with controlled originals, not the price benchmark.

The separate real-source Magia proof passed twice through the same scanner
entry and private preflight, using the protected existing brochure reading:
USD 319,000, 13 bilingual details, and 30 photos reproduced exactly from
the Drive originals. No new request. Both 78-record cohorts retained 833
original-page citations and matched their effective materializations. These
checks establish pipeline behavior.

**Stage 1 sign-off (owner, January 2):** Judge the pipeline on correct
handling of current evidence: serve only supported facts with provenance
and qualifiers, hold unsupported claims, report confidence and its reasons,
and never buy another read of the same unchanged bytes. Accept the isolated
whole-path and current-source proof on this basis and open Stage 2 validation.
Keep the fixed 75-case price benchmark, the former 72/75 target and the
64/75 stored and 67/75 corrected results for historical comparison. Do not
treat benchmark disagreement as a release blocker by itself or use sign-off
to clear known bad readings, holds, or any production restriction.

### Saved-evidence recovery — #27

January 1 floor-plan check: all 293 rows matched 288 distinct original
checksums. Local OCR returned text for every row, including three resized
retries. The four Costa Celeste results lacked usable paired labels.
Excluding unverified image summaries removed 950 unquoted
observations from 210 plans and changed five draft ranges. Retain the
readings for charge protection. Isolated OCR review and two sync replays
recovered scoped details for three plans without changing accounting.
One other plan names different units in the drawing and title block; keep
it held. Continue checking printed labels against originals before applying
any dimensions. The 345 ordinary recovery inputs showed no conflicting
duplicate detail readings. Recovery now holds disagreement before purchase.

Of 39 disputed rows, 37 originals matched and two remained inaccessible.
Seven simulated listing verdicts across three properties cleared their
relevance blockers in isolation. Five scoped details survived draft replay.
Keep all other cases open for identity, role or access evidence. No live
verdict or publication changed. Compare gallery paths and metadata on replay:
signed URL query strings expire independently of the source.

Scanner checks now move explicit verdicts to review when a replacement
fails to download or loses its hash. Retry must preserve the hold. Mismatch
removal rechecks the entire public document and mapping under a write lock.
Disputed images also skip photo review on ingestion, unchanged scans and
backfill. Detail recovery ignores vision-only donor payloads. None of the
5,396 such current readings in the replay database contained saved details.

Independent review confirmed a printed penthouse total of 297.05 m²,
including 134.30 m² rooftop. Four scoped plan readings survived two isolated
replays with unchanged accounting. Keep the conflicting unit drawing held:
67.57 m² is interior and 71.19 m² total, with different unit IDs in the
plan and title block. Do not use partial plan samples as inventory bounds.
Two simulated source verdicts for another property left its relevance hold
and price unchanged. A storage map cannot establish apartment availability.

January 1 follow-up: 59f8e07 protects remaps, price donor selection and
interrupted improvement receipts. A subsequent isolated replay of all 54
candidates preserved 932 verified quotes over two passes without a reader,
provider or accounting change. With one local cache deliberately removed,
all 78 preflights completed: 54/73 pinned properties and 3/5 controls passed
basic checks. Disputed core documents held 17 properties. For the unrelated
control, two verified sheets supplied as simulated mismatch verdicts changed
ready to `review_required` on both passes. The live flags remain unchanged.
Basic checks alone cannot establish semantic approval.

The standalone relevance audit previews scope by default. Its explicit
`--paid-audit` mode reserves the whole batch before sending; a previous
reading holds the batch and a relevance purchase prevents automatic full
extraction. Keep it off during recovery. Use saved source evidence first.

1. The 51 pinned candidates and three control candidates have been replayed
   twice in isolation through normal sync. In this candidate-only replay,
   pinned properties with quoted bilingual details went from 1/73 to 32/73,
   and controls went from 0/5 to 2/5. No reader or provider calls and no
   accounting changes. This is a narrower replay than the cohort measurement
   below. Inspect saved artifacts offline; `recover()` can request paid
   completions.
2. Keep the same verification for new candidates: exercise the failure in
   isolation, fix the shared path and replay twice with identical facts,
   quotes, known pages and source identity. Test changed bytes, private and
   retired sources, and removal after a complete scan of a new mapping.
   Record the reason for each valid hold.
3. Match original bytes before OCR or compression; native Workspace needs
   the same Drive ID and exact modification time. Verify public role, mapping
   revision, scope and quote support. The LLM interprets meaning; code verifies
   evidence and applies policy. Never infer claims from filenames or add
   property branches, a second reader or a separate recovery service.
4. After one proof, reconcile every candidate and every omitted document across
   73 pinned revisions and five controls. Report applied, already present and
   held counts with reasons and the evidence needed to clear each hold.
   Compare excerpts, verified details and complete inputs separately. January 1
   pinned baseline: 34/73, 1/73, 2/73; isolated replay: 54/73, 38/73, 5/73.
   Controls: 3/5 with details, 0/5 complete after replay. Check expected holds
   individually. A difference inventory alone cannot establish semantic accuracy.
5. Of 938 cohort and control sources without indexed text, 632 have bound
   visual reviews (photos, renders or construction), 293 are reviewed floor
   plans without verified text, and 13 are PDFs whose verified original text
   was recovered offline across nine properties. Use those excerpts for
   future review; a readable original without a scoped interpretation does
   not establish an approved fact. Keep the floor-plan and interpretation
   gaps visible.

### January 1 handoff

- **Subject checks (#27).** The 932 verified quotes measure text
  support only. The original Mirador Tulum lot brochure contributed
  14 details to ICHT, and two unrelated sheets contributed 39 to Baay.
  Simulated mismatch verdicts removed those details and held both drafts
  on two preflights without changing accounting. After these exclusions,
  candidate-only coverage is 31/73 pins (877 details) and 1/5 controls
  (six details). This is an upper bound pending further subject review.
  The live verdicts have not changed.
- **Photo review (#26).** `088a987`, `af8ce22` and `d232f65` recheck
  source state under a writer lock before attaching captions or exposing
  media. A second connection corrected a caption during a simulated read.
  The first attachment and a retry with the refreshed document both
  preserved the correction. The saved review prevented a second call.
- **Technical evidence (#27).** All five technical PDFs matched their
  original checksums. Two simulated sync and draft passes preserved the
  metric totals for Paravian A101 (43.04 m²), Namaste A101 (161.1 m²)
  and Sole Blu B512 (121.86 m²) without changing accounting. Keep the
  disputed conversions and Namaste's 7.77 m² component gap unresolved.
  Aurora's two PDFs support individual layouts only. Villas Iich page 10
  and the two separate drawings disagree on the upper floor. Simulating
  acceptance of those drawings cleared preflight despite the conflict;
  keep both held. Distrito Zen page 3 identifies Zen Gardens as the larger
  development. Check scope before attributing any amenities to the project.
- **Photo charges (#26).** `9787793` counts classifier attempts, including
  timeouts, against the same development limit across primary and fallback
  photos. On a private database copy, initialization protected 34,494
  distinct original hashes from 38,283 existing captions. All 213
  uncaptioned copies sharing those hashes were covered. A second initialization
  preserved the count. These are precautionary holds, not evidence of spend.
  No production migration ran. All 54 recovery candidates still replayed
  twice with unchanged accounting.
- **Plan review (#27).** The paired Aurora drawings print 231.13 m² for
  Type E and 233.38 m² for Type G. One OCR result misread 231.13 as 234.13.
  Simulated transcriptions replayed twice with a single detail per type.
  Nine originals across Costa Celeste, Gobernador 28 and Studio34 yielded
  no reliable area or bedroom labels. Keep missing bounds open.

- **#26:** `9a3b4cb` applies saved maintenance receipts after a local store
  failure even when the local source cache is gone. In isolation, one
  simulated read produced a receipt and retry applied it with no second
  read. The read-only ledger check found 221 identifiable source hashes
  with reservation markers and no repeated successful recovery request
  references. Keep uncertain historic charges held; the provider usage
  credential lacks `api.usage.read` and production has not received the
  receipt schema.
- **#27:** The same commit restores the source's own narrative archive and
  holds conflicting alternate donors. Magia replay preserved the exact
  ask, 13 details and gallery order. Drive originals verified all 31 distinct
  images across the current and frozen galleries. The five pinned control
  outcomes are unchanged. In the current draft path, two controls still
  block on unknown currency; their checksum-matched price lists have no
  explicit currency. Two other controls now have originals explicitly
  stating MXN; that resolves the historic price evidence gap in one, while
  the other still needs evidence for both bedroom bounds. The unrelated-
  source control has no numeric ask but its basic preflight is ready at
  price on request. Treat that as a subject-evidence hold; basic preflight
  cannot establish that its property record is correct. Do not promote
  any draft on this evidence alone.
- **Acceptance:** 321 focused tests passed. The clean committed tree ran
  1,949 tests with one pre-existing import error for `editorial_review`.
  The 73 pins and five controls verified unchanged. The source/semantic
  gaps above and the fixed 67/75 pricing result leave Stage 1 open.

### Independent checks to continue while any case is held

- **January 1 follow-up.** `28cdd8f` caps address and relevance maintenance
  batches; a clean 524-test matrix passed. An offline Magia replay again
  preserved the exact ask, 13 details, ordered gallery and both accounting
  tables. The pinned-identity verifier (local reconstruction tool) matched all
  73 original revisions and five controls; latest-revision movement is not
  pinned-row drift. Grupo Miraro's developer portfolio describes a later
  Selva Escondida phase on page 16; a simulated developer verdict removed seven
  details. A controlled replay also reproduced developer-role area and price
  leakage. The catalog now retains only version-matched, text-backed company
  fields from those sources. Price replay and storage reject the developer
  verdict; a reserved result arriving after the verdict change is saved, not
  applied. A later listing verdict can replay it without another read.
  A clean 527-test matrix passed; the Selva draft stayed held and its company
  name, price and accounting stayed unchanged on two isolated passes.
- **Interrupted reading follow-up (#26).** A second SQLite connection
  reproduced loss of a reader's answer when relevance changed mid-read.
  Retain the reserved answer for matching public bytes and role while held;
  keep projection blocked until a listing verdict returns. Isolated sync,
  price backfill and improvement runs now replay the receipt without another
  provider call, even with no local source cache. Backfill can continue past
  a held receipt, a zero limit selects nothing, and a negative limit fails
  before selection. The clean 254-test receipt/scanner matrix passed.
- **Additional source identity checks.** The original Selva Escondida II
  brochure matches the disputed lock (p.17), gym (p.33), and basketball
  court (p.37, a different edit of the image). Simulated listing verdicts
  changed evidence gaps only, not price, gallery, accounting or the hold.
  Two Sole Blu sheets support rooftop units 601 (88.80 m²) and 604
  (62.12 m²), not inventory bounds. Both DK-42 technical sheets name the
  project; the Paravian amenities sheet explicitly scopes amenities by
  building. Five simulated verdicts left both drafts and accounting stable.
- **January 1 cohort replay.** After twelve simulated verdicts, 54/73 pins
  and 2/5 controls passed basic preflight. Seventeen pins and the unrelated
  Baay control remained held on relevance. Projected quoted coverage was
  31/73 pins (870 details), and 1/5 controls (six details). These are not
  semantic acceptance counts. Two checksum-matched NEEA plans print
  168.44 m² for first-level apartment D-101 and 87.83 m² for rooftop D-202.
  These are scoped plan labels, not whole-inventory bounds or evidence of
  a standalone house. Two isolated corrected-reading replays preserved
  both quotes and all accounting. Costa Caribe's English and Spanish finish
  sheets use identical illustrations on p.3; the Spanish names marble
  while the English says tile. Do not claim a separately corroborated
  material specification from these two translations.
- **Company and listing scope (#27).** Fresh drafts keep company brochures
  as secondary developer profiles, not listing evidence. Listing media and
  Wire galleries exclude company and held images. Same-byte narrative replay
  requires matching current company/listing scope for alternate IDs; the
  exact-source archive and charge protection stay intact. Amira District's
  original p.8 places the 16 developments in the developer's track record;
  the p.13 sold-out labels apply to the two displayed Swimup plans. Neither
  establishes current inventory. The checked sources do not support the
  95%-payment delivery claim. Correcting a mislabeled ground-floor plan in
  two isolated replays preserved the current price and accounting.
- **Delivery projection (#27).** Apply a saved or fresh result only while
  the version, role and root revision still match, under the writer lock.
  A changed verdict, pending remap or concurrent operator value holds the
  write. Never clear a stored delivery value without provenance. All 78
  cohort raw values are populated; six have exact text matches in current
  extractions and none of those match only a company or disputed source.
  This does not establish attribution or semantic accuracy for the 78.
  A clean 560-test matrix passed. A separate read-only run on the isolated
  snapshot, without adding verdicts, repeated all 78 preflights: 54/73
  pins and 2/5 controls passed basic checks.
- **Held original checks (#27).** Both structural sheets filed under
  Adhonai name Agua Santa 4 on p.1, not Adhonai. Casa de Piedra's entrance
  rendering carries its branding but is not a brochure or unit source.
  The remaining three renders lack independently verified subject identity.
  Three simulated source dispositions left Adhonai and Casa de Piedra
  held, with unchanged drafts, galleries and accounting on two passes.
  Three checksum-matched Adhonai brochures did not corroborate Agua Santa 4
  as an alternate name. Marina Aqua's undated Building A inventory is
  genuine, but its pages show bare `$` amounts; keep the archived USD
  interpretation and current availability held. Sole Blu's 2026 sheet is
  an approximate rental ROI projection with a separate Porto Blu comparator,
  not a financing plan. Selva Escondida II's dated map covers storage units,
  and its Crédito Miraro sheet lists application requirements rather than
  a buyer's loan terms. The independent brochure still corroborates the
  lock, gym and court on pp.17, 33 and 37. Simulated role/verdict changes
  made all three developments pass basic preflight without changing their
  price or financing fields. Do not treat that change as semantic approval.
  Six checksum-matched ICHT plan illustrations lack branded subject, unit,
  or phase labels; keep their attribution held. The held Paravian rooftop
  render has no visible identity either. Distrito Zen's own brochure p.3
  places it within Zen Gardens, and p.11 prints 43 apartments and five
  levels. Two isolated replays kept those design facts at p.11 without an
  accounting change; the draft stayed held. The parent brochure's claims
  cannot establish child-project features or unit availability.
  Three checksum-matched Origin technical sheets have no printed area totals
  or project branding. The 401 and 808 filenames do not make the adjoining
  402 and 809 boundary labels their subject. The companion level-7 diagram
  identifies 808 and 814, but does not establish project attribution, area,
  price or availability.
  Alux 33's checksum-matched brochure p.10 uses a cropped pool render from
  the held original. That corroborates the depicted design, not construction
  or availability. In isolation a listing verdict alone restored two
  unquoted legacy image amenities (`pool`, `terrace`). A second diagnostic
  classified the old reading as vision-only, not the asset itself: two
  passes excluded the unquoted amenities without changing price, gallery
  order or accounting. Separately, two exact brochure replays restored only
  the scoped pool design detail with its p.10 label, leaving the hold intact.
  The unbranded Central Condo Living coworking render remains held.
- **Legacy vision provenance (#27).** A listing-type refresh could erase
  the vision-only marker without replacing the underlying narrative. Keep
  that marker on refresh, and exclude an older scrubbed projection only
  when its exact source and reader archive match the narrative after
  normalizing listing metadata and generated absence flags. The offline
  check identified 23 such readings, five in the pins; none is in the
  75-reference price benchmark. Across two draft passes, four pinned
  drafts changed and the five controls did not. Bojo lost the unquoted
  pool claim; Selva fell back to its separately supported developer name.
  Prices, ordered galleries and accounting stayed unchanged, as did basic
  preflight (54/73 pins, 2/5 controls). A simulated Alux listing verdict
  no longer reintroduces the unquoted pool and terrace from the image.
  Seven other archive/current pairs differ in narrative content and cannot
  establish this lineage by equality; keep them open for evidence review.
  Both focused regressions failed on baseline and passed in the clean
  346-test matrix. No live verdicts changed or semantic approvals were inferred.
- **Unmatched image sources (#27).** The derivative WebPs failed checksum
  verification; a read-only Drive retrieval recovered all seven originals.
  These sources affect eight properties outside the fixed cohort. IIK's
  standalone render depicts one bed but has no printed room label or unit ID.
  Its separate brochure labels typologies on pp.15–19, not this image.
  Mirea's flyer repeats Lot 8 and 10 planning figures from the exact Aldea
  Premium plans (each p.1), which neither name Mirea nor show inventory.
  Akasha and Humana's images depict pools but do not independently establish
  project or phase attribution; Erena's staged room is not a furnished-sale
  promise. Manik's rooftop drawing does not label a jacuzzi; Terra's branded
  flyer places it in Playa del Carmen near Fifth Avenue and the sea without
  identifying a rooftop amenity or terrace specification. On two passes
  with 11 simulated review rows, the normal reader declined all calls and
  four previously ready drafts became held; eight drafts preserved price,
  gallery order/metadata and both accounting tables.
- **Alba, pinned revision 1774 (#27).** The checksum-matched September 1,
  2025 price sheet (p.1) lists unit 108 with 159.00 m² interior, 8.30 m²
  terrace, 56.10 m² roof garden and 223.40 m² habitable. The active reading
  misused 8.30 m² as the development minimum. Simulated reviewed
  withholdings revealed that candidate composition revived the old
  approved range. The shared draft builder now honors explicit reviewed
  omissions and preserves the pending-review fallback for ordinary missing
  evidence. Two normal-reader/draft replays left both general area bounds
  unset, preserving price, gallery, accounting and the historical revision.
  This neither corrects a live record nor establishes an available size range.
- **Maia, pinned revision 1809 (#27).** The exact brochure’s p.12
  advertises an unspecified 36–144 m² typology span; p.15 labels the
  20 m² figure as the hotel suite’s interior and total. The exact
  penthouse type 02 plan (p.1) prints 148.04 m² interior, 40.12 m²
  terrace and 188.16 m² total. Those scoped figures do not substantiate
  the draft’s fused 20–148.04 m² range. Two isolated replays withheld
  it without changing price, gallery, history or accounting.
- **Corazón de Playa and Beh Keech, pins 1791 and 1782 (#27).**
  Corazón’s exact plan p.1 prints 16.90 m² total for commercial spaces
  01/02, while p.4 prints 83.71 m² total for apartment D07 (72.89 m²
  interior; 10.82 m² terrace). Two isolated replays withheld the mixed
  generic range without changing price, gallery, history or accounting.
  Beh Keech’s exact sheet p.1 corroborates 59.47–80.50 m² as the
  interior range of its listed sample, not as current availability.
  The adjacent total and promotional price columns are separate.
- **Petrus and Costera, pins 1824 and 1793 (#27).** Petrus’s exact list
  gives 43.65 m² total for unit 205 (36.65 m² interior, p.3)
  and 136.00 m² total for the sold penthouse (120.00 m² interior, p.8).
  Costera’s exact sheet p.2 gives 25.83 m² interior for studio 104
  and 66.92 m² total for apartment 106 (61.24 m² interior).
  Costera’s legacy readings lack their own source hash; the sheet
  independently matches the frozen manifest. Both mixed or mis-scoped
  ranges stayed omitted on two isolated replays. Price, media, published
  history and both ledgers were unchanged.
- **Acacia and Alux 33, pins 1770 and 1776 (#27).** Both originals
  match the frozen manifest independently of the hashless legacy readings.
  Acacia’s sheet prints July 21, 2025 despite its filename. On p.2,
  Finch 303 and Oriol Plus 230 have 70 and 130 m² total but 62 and
  119 m² interior; p.3 lists a 143 m² interior / 260 m² total penthouse.
  Alux’s brochure p.6 prints 48.48 m² beside 53.54 for Fuego and Agua;
  pp.7–8 print 107.08 m² for two- and three-bedroom models. The brochure
  does not label these as interior areas or establish current availability.
  Two isolated reader/preflight passes omitted each unsupported interior
  range without changing prices, galleries, blockers, history or ledgers.
- **Ixuh, pin 1803 (#27).** Exact inventory map p.1 gives suite 105
  41.07 m² interior and 46.62 m² total. P.2 gives sold lock-off suite
  103 80.58 m² interior and 95.64 m² total. The advertised-for-sale
  sample instead tops out at 80.75 m² interior and 91.66 m² total
  (suite 106); that is not proof of current inventory or full project
  bounds. Two isolated reader/preflight passes omitted the conflated
  range with price, gallery, blockers, history and ledgers unchanged.
- **Price samples are not listing dimensions (#27).** Removed the catalog
  branch that promoted total-area price denominators to development interior
  bounds. Price and price-per-m² retain the original typed measurements.
  The regression failed on the old branch; 217 focused tests passed after
  removal. Lua 3030 pin 1807 still has legacy readings for the same totals:
  exact November 2026 sheet p.1 prints 35.20 m² interior / 38.20 m² total
  for studio 302 and 74.40 m² interior / 82.00 m² total for penthouse 604.
  Two isolated passes withheld just the unsupported interior pair, keeping
  the distinct lot fact, price, media, blockers, Magia control and ledgers.
  Bakabá’s saved local derivative does not match the pinned brochure and
  Drive returned 404. Do not verify the area from the derivative.
  The next implementation is to eliminate semantic fallback authority from
  document regex results: the narrative extractor still fills missing values
  and overwrites listing type, and the catalog independently reads text for
  dimensions. Keep exact quotes, version/mapping checks and operator precedence;
  migrate demonstrated facts through existing readings, never another parser.
- **Amenity interpretation (#27).** Removed keyword-generated amenities
  from both empty and failed narrative reader responses. A match can still
  surface an excerpt for the LLM or check its answer, not add a claim.
  A regression based on Bojo’s quoted rental-program phrase produced a
  swimming pool on both old paths; neither now does. The 158-test isolated
  extractor/catalog/sync matrix passed. Existing saved readings were not
  repurchased or rewritten.
- **Narrative price abstention (#27, #28).** Removed the duplicate price
  authority in the narrative reader: neither table position nor scanning
  every dollar amount can replace the model’s missing price. The new
  regression previously turned a $100,000 deposit into “from 100,000 MXN”;
  it now preserves the unknown price and currency without a second call.
  The typed pricing path and benchmark are unchanged; 244 focused tests
  passed in isolation.
- **Scoped reader output (#27, #28).** Removed the narrative and catalog
  raw-text fact fallbacks, the sync regex sale-class pass, and scope inference
  from typology strings. Use the existing sale-class reading and canonical
  status; do not rewrite a stored status or approved history. Reader dimensions
  require an explicit subject scope and a matching number in a contiguous
  source quote; catalog rechecks the current document version and role before
  using it. Previously reviewed decisions and operator facts still win. The
  typed price reader also stopped filling a missing surface range from table
  position or unscoped text; calculations from transcribed unit rows are
  unchanged.
- **Cohort impact (#27).** Compared the previous and new code on private
  read-only-source copies through normal draft generation and preflight.
  Across 73 pins and five controls, fresh dimensions changed on 31 listings
  and draft dimensions on 15; three fresh classes changed and no draft class
  changed. Prices, ordered galleries, saved details and preflight blockers
  were identical between trees. Magia's six scalar values lack the new scope
  envelope in the legacy extraction, but its saved model reading still
  carries the exact quoted values, including two assigned spaces. A private
  restore into the existing typed reading store was correctly not returned as
  a development fact: Magia's canonical subject is still `development`. Do
  not relabel these unit quotes as development evidence. The draft preserves
  Magia's approved area, bedrooms and bathrooms pending review; the parking
  count remains in the bilingual detail rather than a draft scalar. Ikebana's
  unversioned ask remains unset.
  Baay still passes basic preflight on the older approved fallback; it is
  not semantically accepted. Its matching source verdicts have only been
  tested in isolation. Two runs on each tree were identical after reusing
  Magia's reading through sync; request, call and publication-revision rows
  were unchanged. Three regressions failed against the baseline as expected
  and 428 focused tests passed against the change. This measures fallback
  removal, not semantic acceptance.
- **Subject and sale-class replay (#27).** Reproduced a unit taking its
  development's bathroom count and a changed sheet overriding a frozen class.
  Unit readings require the reviewed parent, code, role, source hash and
  mapping; project holds still win. Sale-class quotes must occur on one page
  in the named excerpt shown to the reader. Both fresh and pinned overlays
  check source ID, version, effective role, relevance and verified mapping.
  None of the 435 historical verdicts stores a source hash. Keep them as
  history, not a reason to reread. Against 89507d8, the 78 fixed entries plus
  Ikebana lost 55 fresh Presale and 19 fresh ForSale labels. Draft classes,
  dimensions, prices, details, gallery paths and blocker lists did not change.
  Two private replays were stable with unchanged accounting and revisions;
  437 isolated tests passed. The latest saved review packets match current
  ID/hash/role on 30/121 Baay, 31/188 Beh Keech, 43/44 Magia and 17/39 Ikebana
  documents. They do not establish complete current coverage. Baay requests
  evidence; Beh Keech omits both size bounds.
  **Standalone resale:** a parent relationship is optional, not a prerequisite
  for identifying the home. Use the existing reader's exact-home ask and
  current verified brochure on a resale listing. Bind legacy field quotes and
  reviewed unit facts to that same source, not to a guessed parent or unit
  suffix. Verify the page, value, version and mapping for reviewed facts.
  Do not ask the operator to repeat documented information. Replay Magia
  through the normal fresh record and preflight without injected readings.
  Recover only separately versioned class decisions, not inherited packet
  labels, and verify the remaining omissions against current originals.
- **Currency reuse (#28).** Currency fallback now ignores both marked
  vision-only narratives and exact archive matches that lost the marker.
  Independently printed or converted typed prices keep their currency.
  None of the three matching vision rows with a currency is in the fixed
  benchmark. One has a separate typed MXN result, but its original bytes
  are unavailable in the local cache. Regression reproduced before the
  fix; 215 isolated pricing and reader tests passed afterward.
- **Representative proof (#27).** Preserve Magia 102G's 13 verified details,
  exact USD 319,000 ask, location and photo provenance. Explain omitted facts
  and frozen versus current media selection. Recheck after relevant changes.
  Keep Ikebana's unversioned ask held pending a matching typed reading or
  verified exact-unit operator evidence.
- **Charge safety (#26).** Trace reservations, receipts and spend across
  scanner, jobs, maintenance and recovery. Test alternate IDs, role, prompt
  and model changes, missing fields, crashes, concurrency and rate limits.
  Simulate one purchase for new bytes and zero on replay. Unknown charges
  and legacy NULL hashes prevent automatic repurchase; they cannot prove
  current facts. Preserve holds and accounting across retries.
  Clean focused runs covered 102 reader/sync and 25 mocked outage/transport
  checks, including receipt apply failure, no-cache recovery, uncertain
  billing without provider fallback, and distinct quota-exhaustion handling.
- **Pricing (#28).** Reproduce Casa Chaak and Woha corrections through the
  version-checked store in isolation. Test unit status, extras, precision and
  inferred currency. Check the eight resale asks, four removals and two
  additions for exact scope, provenance, dated notices and expiry.
  Report source correctness separately from the unchanged historical score.
  Preserve every printed full price with its terms and source. A current
  promotion is a price; struck-through amounts are historical, not active.
  Stored baseline 64/75; isolated corrections 67/75; historical target 72/75.
  The latest isolated check matched 69/75 sizes, 69/75 priced-unit counts
  and 263/313 extras with zero provider calls. Of eight resale asks,
  only Magia 102G and AAK G01 had verified exact asks in that check.
  A separate fake-reader replay against checksum-matched originals scored
  68/75, not automated acceptance. Xacté prints four plans and limits the
  promotion to one more sale. Its three reference minima use only 20/80.
  Cocay Óox page 2 prints PREVENTA 2,999,000–3,399,000; the reference uses
  3,199,000–3,599,000. Currency is inferred, not printed. With three withdrawn
  Sonni cases these are seven misses. Keep all 75 references and the former
  target in reporting. Continue #28 for known bad stored readings; never
  select a plan to match the historical reference.

#### Current-source check, separate from the historical score

Classified the eight misses in the corrected **stored** 67/75 run:

| Ranges | Current-source verdict |
| --- | --- |
| Sonni studio, one- and two-bedroom | Correct hold of the withdrawn benchmark sheet. Its historical rows are expired, the local PDF does not match their checksum, and the current draft cites a different sheet. The historical values remain unverified. |
| Cocay Óox one- and three-bedroom | The stored one-bedroom range is not the p.1 PREVENTA range (2,599,000–2,999,000); the p.3 PREVENTA range (5,099,000–5,799,000) is missing. Both are visible in the matching original. The effective draft correctly blocks the inferred currency. On p.2 the historical reference agrees with `PRECIO`, not `PREVENTA`; retain both labels and all printed payment options. |
| Xacté one-, two- and three-bedroom | The stored legacy reading serves struck-out amounts as active. The matching p.1 original prints four payment options and limits the promotion to one additional sale. The 20/80 reference is a real offer, not the only offer. The private reviewed hold removes incorrect amounts without deleting the old answer or authorizing another read. The live catalog was not changed. |

Do not read the 67 matching historical ranges as 67 independent source checks.
The prior controlled replay verifies the corrected price-option structure,
not a recovered semantic reading for these protected PDFs. A current,
source-bound answer is still needed to replace the incorrect stored figures;
until then the Xacté hold is the verified safe draft behavior in isolation.

### Verification and handoff

At each checkpoint record the next executable check for #26, #27 and #28
on #25, with its owner or specific missing dependency. Start the next ready
check before reporting a milestone. A final handoff must account for all
three issues: evidence of acceptance or an external dependency for every
remaining check, unless the user paused work. Count generated, effective
and materialized drafts separately; compare the latter two in isolation,
preserving overrides. A generated record alone does not prove preflight.

From `mcp/` with the project virtual environment active, run focused tests
with isolated storage and the two read-only
measurements below. Add tests for each changed path. Repeat scoring against
the private replay database and label the two results separately.

```bash
MCP_DATA_DIR="$(mktemp -d)" PYTHONPATH=tests:. python -m unittest test_document_reads test_sync test_stage_susi_details
python scripts/freeze_release_population.py --verify data/reports/release-population-20261213-reconstructed.json --db "$PWD/data/mcp_catalog.db"
python scripts/score_price_reader.py --dry-run --db "$PWD/data/mcp_catalog.db"
```

Independently verify the diff and reproduce the result through the normal
entry point. Push only intended changes. Post sanitized counts, calls, costs,
holds, commit and next action on the relevant issue. Continue until every
authorized check has evidence or a specific unmet dependency. Ask only for
missing authority, inaccessible evidence or a policy decision that still
prevents progress. Never declare a failed gate passed.

## Stage 2 and release

With Stage 1 accepted, verify #30 and #29 for Susi in isolation before
comparing a reprocess with the current consumer records. Generate both
languages from approved records, independently review and freeze each revision,
and verify delivery, updates, withdrawals and replay on a disposable consumer.
Release additionally requires the full isolated suite, semantic comparison
across the pinned cohort and controls, failure tests, remote and rendered
readback, a 72-hour soak and explicit owner authorization. See the listing rules.

<a id="4-preserve-meaning-through-review"></a>
[What the LLM does and what code checks](listing-rules.md#preserve-meaning-through-review)
