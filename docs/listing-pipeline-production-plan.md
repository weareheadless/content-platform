# Listings pipeline: production implementation and acceptance

Status: corrective implementation handoff, reviewed 2026-12-09. Preparing Costa
Atlas; Susi must consume the same approved facts. NOT PRODUCTION READY.

This document supersedes implementation suggestions in
[`pipeline-audit-2026-12-08.md`](pipeline-audit-2026-12-08.md). Read the audit as
baseline observations, not an executable batch or a consistent census.

## 0. Actual status and immediate restrictions

The earlier implementation drifted into live Susi repairs before completing
WP1–WP3. Code exists and customer data was changed; neither means the acceptance
criteria were met. The audit and shadow report are historical evidence, not
proof of correctness. This corrective handoff takes precedence over their
claims of "318 ranges, zero conflicts" or completed review.

Read-only database measurements on 2026-12-09:

| Measurement | Count | Interpretation |
| --- | --- | --- |
| MCP-published developments | 300 | approved records, not verified consumer coverage |
| Developments with review decisions | 294 | includes a manually shortened Erena run |
| Active fact readings | 107 | must be revalidated, not assumed accepted |
| Linked legacy Wix items without MCP revision | 61 | inventory reconciliation backlog |
| Atlas receipts | 0 | no delivery proof in this database |
| Queued/running catalogue jobs | 0 | sampled state, not a scheduling guarantee |

WP1 geography/typed facts, WP2 reviewer/storage and fact readings are **partial**.
Five-image and price-on-request policy changes and individual Wix fixes exist;
WP3 is **not integrated end to end**. WP4/WP5 automation and WP6 evidence work
are not delivered by this effort. WP7 has reports but not reliable convergence.
The last reported 1,201 passing tests are a regression result, not certification.

**Freeze expansion:** no 207-listing batch, bulk legacy adoption, additional
customer publication or catalogue-wide model rerun while repairing these
contracts. Do not stop unrelated services or discard earlier work. Existing
pages remain served while questionable readings are assessed; any customer
correction goes through a separately authorized revision and delivery.

Settled owner policy:

- Require five suitable, source-backed property images. Metadata or five files
  alone does not prove suitability. Gallery omission cannot clear the gate.
- Missing price is price-on-request. Ambiguous amounts and dependent financial
  claims are withheld until resolved; an unsupported number is not a default.
- Use the shared DeepSeek V4.1 Flash chain, not GPT or another model. Current
  code budgets: reviewer 32k/64k retry; writer 16k/32k retry. Keep reasoning
  enabled. Bound costs, timeouts and repairs; larger budgets are not proof.
- Corrections live in canonical evidence-backed readings, not raw extraction,
  adapter patches, rendered pages or fake operator overrides.

## 0.1 Coding-AI execution order: repair before adding

> **Status correction (2026-12-10).** A progression audit found the R1/R2 status
> notes below overstate completion: code-level scope guessing, two competing size
> precedences, optional evidence identity and non-monotonic replay remained.
> The binding repair contract is now
> [`listing-pipeline-contract-repair.md`](listing-pipeline-contract-repair.md)
> (invariants INV-1..INV-10 and slices S1–S4); it supersedes the R1/R2
> completion claims. R0's backup/census artifact is still outstanding. Treat
> R0–R6 as the roadmap, and the contract repair as the current execution order
> until S4 reports.

Execute R0–R6 below in order. They are acceptance slices of the existing work
packages, not a parallel replacement pipeline. Complete a failing test, the
smallest fix, the focused suite and an evidence artifact for each slice before
starting the next. Do not tackle optional developer research or inventory
expansion to avoid a difficult contract problem.

### R0 — Reproduce, isolate and preserve (WP7 foundation)

1. Read applicable instructions; inspect status, branch, history and worktrees.
   The last observed branch was `p4-city-guides-editorial`; rediscover it.
   Untracked modules and documents are part of this work, not disposable files.
2. Keep production untouched during code/test development. Use isolated
   data/storage/log paths before importing config, and test connection guards.
   If a separate worktree is needed, obtain authorization and move the session.
3. Make an SQLite online backup and checksum it; audit only the backup with a
   read-only connection. Neither report generation nor a dry run may initialize
   schema, extract documents, mutate caches, upload or call models.
4. Inventory every active reading and review with its provenance, supporting
   documents and approved revisions/consumers affected. Report malformed values,
   unbound evidence, unknown scopes, manual overrides, source changes and
   nonstandard reviews. Erena's reduced reading must not be treated as a full
   review under the old fingerprint.

**Exit:** reproducible baseline JSON/Markdown and runtime identity, zero live
side effects, recovery artifact verified. Do not delete the 107 readings or
silently undo published customer changes.

### R1 — Fix scope and typed comparison (WP1)

Start with `facts.normalize_conflicts`, `observation_scope`, the catalogue's
dimension evidence collection, and the extraction contracts.

- Comparison identity includes property/phase/unit or typology ID, metric,
  area kind/basis, currency/price basis and applicable date. Missing scope is
  unknown, not "development" guessed from a filename.
- Different units may form a range only after proving compatible metrics and
  eligibility. Same unit + same metric + same applicable date + unequal values
  is a real conflict, including numeric size and bedroom values.
- Revisions of one document, translations and repeated quotes are not
  independent corroboration. Do not majority-vote brochures into truth.
- Keep interior, total, terrace, parking and lot separately typed. Do not
  flatten an `areas` result to `size_m2_*` while losing its kind. Arithmetic
  consistency helps but does not prove which column a number describes.
- Use finite decimal money values; reject booleans, NaN/infinity, malformed
  ranges and unsupported currencies. Never inherit legacy parser defaults as
  evidence that a currency was stated.
- Preserve raw observations. Existing `conflict` keys may remain for backwards
  compatibility, but public status must distinguish equivalent, valid range,
  actual conflict and scope unknown.

**Required paired tests:** Maia studio vs one-bedroom is compatible variation;
the same one-bedroom plan with contradictory areas stays a conflict; parking
vs interior is not a range; unknown scope stays unresolved. Also test duplicate
EN/ES evidence, outdated inventory, unit vs parent price, and conflicting
explicit currencies.

**Exit:** no blanket "numeric field = range" rule and no claim of zero conflicts
without an evidence-labelled benchmark. Recompute the census on the backup.

> **R1 status (2026-12-09, run LISTINGS-R0R1-2026-12-09-01).** Code present,
> fixture-verified. `facts.normalize_conflicts` compares typed identity
> (unit/typology, metric/area kind, currency/basis, applicable date), treats an
> unprovable scope as `unknown` instead of guessing "development", reports
> `equivalent | range | conflict | scope_unknown`, and deduplicates EN/ES
> revisions of one document. `listing_review` maps `scope_unknown` to
> `unresolved` and its prompt describes the statuses. Focused and full unittest
> suites pass in isolated storage (1208 tests, 0 failures).
> **Not done:** the census was NOT recomputed — no SQLite backup was taken and
> the live catalogue was not opened, per the R0/R1 no-live-change restriction.
> The catalogue's dimension evidence collection was inspected but not changed,
> to avoid altering published snapshot payloads and review input hashes in a
> slice with no live-write authorization. No live data, model call, commit, push
> or worker restart.

### R2 — Bind readings to evidence and precedence (WP1/WP2)

Inspect `db.save_fact_reading`, `catalog._apply_fact_readings`, reading hashes,
source manifests and existing manual overrides before extending schema.

- A reading references source content hashes, extraction/reading versions,
  source locators and the exact subject/metric/scope; retain the reading input
  fingerprint. Include locator hashes and mapping revision in identity.
- Source edits, deletion, remapping or interpretation-version changes invalidate
  affected readings. Unrelated source changes should not cause full re-review.
  Evaluate against a captured source snapshot; recheck it atomically on apply.
- Separate pending, validated, stale, superseded and rejected states as needed.
  Only validated/current readings apply. Keep an append-only audit trail.
  `status=active` alone is insufficient evidence of validity.
- Preserve explicit operator authority. AI readings cannot silently override a
  current verified operator correction. Conflicting readings require resolution.
- Enforce field-specific types, bounds, scope and compatible min/max pairs at
  the persistence boundary. Do not accept arbitrary caller hashes as proof.
- Apply review and its eligible readings atomically. Replaying a stored review
  must repair missing reading writes without a model call. Serialize/lease the
  same input to avoid concurrent duplicate paid reviews.
- Compose one canonical resolved fact view; compatibility payload fields and
  copy inputs derive from it. Do not build independent precedence rules for
  `structured`, top-level sizes and `price_sqm`.

**Exit tests:** changed/deleted source invalidates a reading; an unchanged source
reuses it; operator override wins; crash/replay repairs writes; simultaneous
applies do not produce two winners; partial pairs cannot invert a range.

> **R2 status (2026-12-09, run LISTINGS-R2-2026-12-09-01).** Code present,
> fixture-verified; no live access. Dimension evidence now carries `scope`,
> `unit_types` and `document_hash`. `fact_readings` gained additive columns
> (`source_hash`, `locator_hash`, `mapping_revision`, `review_input_hash`,
> `stale_reason`, `invalidated_at`) with an idempotent `init_db` migration;
> `save_fact_reading` rejects a mismatched caller hash, booleans/NaN, unknown
> scopes and an inverted min/max against its active companion, and persists the
> source hash, locator hash and mapping revision. The reviewer packet now
> carries the development's current mapping revision (folded into `input_hash`),
> and `readings_from_decision` passes that revision into the reading, so a review
> made under revision 1 is not stamped revision 2 after a remap. `db.fact_reading_is_current`
> plus `invalidate_stale_fact_readings` mark a reading `stale` (never delete);
> `_apply_fact_readings` applies only current readings and a verified operator
> override wins. `save_review_with_readings` commits the decision and readings
> together, and a replay repairs missing readings without a model call. Focused
> and full unittest suites pass in isolated storage (1222 tests, 0 failures).
> **Caveats:** existing 107 readings predate evidence identity, so they stay
> applicable until R6 backfills the source hash/mapping revision (a legacy
> reading has no hash to check and is treated as current). No backup, census,
> live change, model call, commit, push or worker restart; the pre-existing
> `run_catalog_jobs.py` poll worker is running on old in-memory code and was not
> touched.

### R3 — Make the reviewer auditable and fail closed (WP2)

Inspect `listing_review.build_packet`, source rendering, evidence validation,
repair loops, model metadata and the `--apply-readings` path.

- Persist the actual source excerpts/pages shown, their hashes and truncation
  coverage, not a claimed count of six documents. Fingerprint those exact inputs,
  relevant facts/prose/media, vocabulary, mapping and schema/prompt versions.
- A reduced-context fallback is a different input and records incomplete
  coverage. Never normalize an invalid answer into approval or silently remove
  malformed output fields. Erena is a regression fixture, not a special case.
- Quotes must be contiguous and tied to the named source and subject. Punctuation
  normalization must not erase decimal signs, negatives, units or currencies.
  A number occurring anywhere in a quote is insufficient support.
- Visual evidence requires a real rendered page/crop hash, bounded inspection
  and recorded observation. Invented page numbers or crop strings cannot prove
  a fact. Images not inspected cannot be accepted as suitable by filename alone.
- Use strict output fields/types, canonical paths and scope enums. Normalize
  aliases centrally; unknown paths are rejected, not silently dropped.
  Protect identity proposals even when expressed as `structured.currency`,
  `listing_type`, nested objects or price currency.
- Check both positive and negative outcomes. All actual conflicts are addressed,
  not just the ones the model chooses to mention. A proposal is not an applied
  correction. A field may remain unknown without inventing a whole-listing refusal.
- One bounded schema repair is allowed, with prior response and errors recorded.
  Provider outage, truncation and incomplete reading are distinct retryable
  errors, not refusals and not reusable complete approvals.
- Record actual provider/model, token use, completion reason and cost where
  available. Do not switch models or loop through the same internal provider
  chain repeatedly.

**Exit:** fixture suite catches fabricated quotes, real-but-wrong-subject quotes,
image-only invented evidence, prompt injection, missed conflicts, reduced
coverage, missing captions/prose and disguised identity rewrites. Establish an
independently labelled small benchmark before any population rerun.

### R4 — Integrate one approval boundary (WP3)

- Derive a candidate revision from resolved facts and the current valid review.
  Enforce `needs_evidence`/`refuse`, omissions and corrections in the shared
  policy. Store the approved effective payload and review/evidence references.
- No source-driven auto-update, batch CLI, direct MCP publication or destination
  adapter may bypass this boundary. Audit all entrypoints and add bypass tests.
- Five inspected suitable images remain mandatory; missing price publishes
  with null numeric price, price-on-request presentation and no dependent yield,
  price/m², obsolete prose or JSON-LD price. Do not fall back to an old DB price.
- Omissions actively clear pipeline-owned fields remotely. Distinguish source
  absence from deliberate omission; preserve editor-owned unrelated fields.
- Audited identity corrections preserve the remote item and routing protections.
  Ordinary sync must not change slug/city/saleStatus/currency.
- Cache keys include all copy dependencies and interpretation versions. Copy
  must reference the exact approved revision, with EN/ES semantic/numeric parity.

**Exit:** a refused revision cannot publish by any entrypoint; a price omission
reaches all adapter outputs; five-image failure cannot be omitted away; source
change after review cannot approve; deterministic replay yields identical facts.

### R5 — Prove ageing and delivery, Atlas included (WP4/WP5/WP7)

Implement the existing WP4/WP5 specifications after R4, using current jobs and
receipts rather than a second scheduler. Transactionally create delivery
obligations with approval; pin exact revisions; retry safely; prevent older
overwrites; reconcile desired/applied/verified state.

- Compare remote readback to the **effective write after** identity preservation,
  frozen-source-price policy, deliberate clearing and locale transformation.
  This avoids false Namaste-title/FX failures without excluding important fields.
- Verify claim-bearing description, SEO, structured facts, omissions, galleries,
  publication status and both locale URLs. Do not downgrade stale facts in prose
  or SEO to warnings just to report success. Distinguish API lag from actual
  mismatch using bounded consistent-read retries and a partial/failure state.
- Full-item PUT only, preserving unrelated fields. Never repeat the partial-PUT
  experiment that wiped One Laguna. Keep a pre-write item snapshot and recovery
  path. No item-specific repair scripts as the delivery mechanism.
- Disposable Susi-platform and Atlas-platform consumers must pass the same
  new-listing/change/omission/retry/ageing cases before production authorization.
  Atlas is not done because Susi works. Missing sandbox access is a blocked gate,
  not permission to test the mechanism on customers.

**Exit:** the production matrix and revision/readback evidence below pass for
each consumer. No homepage redirect counted as a listing; no parent-only success.

### R6 — Audit/backfill, authorize, release

On the preserved snapshot, revalidate the 107 readings and 294 reviews with the
repaired contract. Produce explicit keep/stale/review/reject findings and a
field-level predicted diff; never describe a parseable response as "accepted".
Compare against independent labels and review every high-impact correction.

Only after R0–R5 pass: assemble the evidence bundle and seek authorization for
live corrections/release. Use the one shared mechanism for authorized inventory,
not a customer pilot or tenant rollout list. Legacy 61 and the historical 207
are backlog observations, not an executable publish list; eligibility and exact
identity must be recomputed. Optional WP6 independent developer research can
follow the reliable listing path; unsupported reputation claims stay disabled.

### Efficiency rules and handoff format

- Do not rewrite the system. Reuse jobs, publication snapshots, source manifests,
  fact evidence and platform adapters; document why an extension is necessary.
- Start with the paired counterexamples in R1. A green test for Maia alone can
  conceal a false rule that declares every number a range.
- Use deterministic fixtures and provider stubs for development. Then run a
  bounded labelled model sample with a predeclared cost/time cap. Do not rerun
  294 listings after each prompt tweak or spend unlimited tokens on one item.
- Run the focused tests after each slice and the full suite at integration
  boundaries. Ensure the tests cannot touch live stores or make real calls;
  the historical unittest command does not load pytest's conftest isolation.
- Keep operational artifacts out of Git: catalogues/backups, private document
  text, credentials and generated reports containing private identifiers.
- Keep progress honest in this file: "code present", "fixture verified",
  "sandbox verified" and "production authorized" are distinct milestones.
- Each handoff: slice completed; exact changed paths; focused/full commands and
  results; evidence artifact path; known failures; next slice. Commit only when
  requested and inspect the intended diff first. Do not restart workers or
  publish merely because the tests pass.


## 1. Objective and boundaries

Make this flow reliable for new listings AND subsequent changes:

BrokerCenter discovery → verified Drive mapping → ingestion/extraction →
evidence-backed adjudication → approved canonical revision → durable delivery →
verified consumer state.

An AI reviewer decides meaning using evidence. Code enforces authorization,
typed contracts, integrity, scheduling, concurrency, retries and delivery.
The reviewer does not receive credentials or unrestricted CMS write tools.

All source interpretation, normalization, reviews, ageing and delivery mechanics
apply identically to every destination. Per-site differences are identity,
isolation and externally issued mappings; adapter schemas differ by platform.
Do not add Atlas-only thresholds, site-name branches, tenant-specific workflow
flags or a tenant rollout list. Apply shared defaults through the fleet
mechanism once, after proof on a disposable consumer.

Non-goals: replacing the catalogue; creating a second extraction engine;
retiring listings on source loss; inventing missing facts; implementing
independent developer research inside every listing update; reviving Webflow.
Rentals remain the distinct rental workflow, not sale investment publication.

This is a coding specification, not permission to publish, deploy, merge,
restart workers, bulk modify customer data or spend on a catalogue-wide model
run. Get authorization for those actions. Documentation work is authorized now.

## 2. Required first step: establish what actually runs

Before code changes:

1. Read applicable `AGENTS.md`, architecture, adapters and current pipeline
   status. Inspect Git status, history, symlinks, PM2 entrypoints and schedules.
   Rediscover the host checkout branch (last observed
   `p4-city-guides-editorial`); older documentation says `main` or
   `docs/listing-content-architecture`. Do not switch the shared running checkout.
2. Inspect worktrees `cp-adapter`, `cp-es`, `cp-emdash`, `cp-gate`, `cp-fx`,
   `cp-poi`, `cp-pulse` and platform `hp-atlas`. Establish their actual dependency
   graph, tests, uncommitted work and database paths. Preserve unrelated work.
   Integrate selected compatible changes, not whole branches blindly.
3. Take a consistent SQLite online backup, not a plain copy of a database with
   a running writer/WAL. Audit read-only. Never run a "dry run" that can extract,
   generate prose, upload media or initialize the live schema.
4. Produce a baseline JSON + Markdown report with one timestamp, query version
   and explicit population definitions: active/mapped/extracted/approved,
   usable facts, per-field coverage, review outcomes and consumer drift.
   Separate mapped local links, successful receipts and verified public items.
5. Trace one existing update and one first-publication path through real code.
   List every trigger, side effect, model invocation and failure boundary.

Important implementation seams:

- `mcp/mcp_server/{brokercenter_root,seeds,source_service,mapping_service}.py`
- `mcp/mcp_server/{scanner_service,sync,extract_info,catalog,normalize}.py`
- `mcp/mcp_server/{sale_class,developer_cv,developer_entity}.py`
- `mcp/mcp_server/{operations_service,job_service,db,publication_snapshot}.py`
- `mcp/mcp_server/{freshness,price_history,currency}.py`
- `mcp/mcp_server/{wix_service,wix_content,wix_translation,payload_listing}.py`
- `mcp/scripts/{run_catalog_jobs,publish_mcp_facts,sync_wix_catalog}.py`
- `reaiupdate/bin/{launch_basetotal_sync,publish_listings}.sh`
- EmDash/prose/place/signals modules in the worktrees above.

**Acceptance:** reproducible census; no live mutation; reconciled counts;
documented target code and dependency graph before choosing migrations.

## 3. Work packages, in dependency order

### WP1 — Canonical typed facts and geographical identity

Extend the existing catalogue/resolved payload, not adapter-local inference.

- Keep raw observations separately from canonical typed values. Each resolved
  fact has evidence references, scope, applicable date and resolution status.
- Separate city/locality, neighbourhood, street/address and optional corridor
  or master-planned community. A city filter must not consume street text.
- Use stable place IDs, place type, parent ID, display labels and aliases.
  Aliases are parent-scoped: `Centro` in Tulum is not `Centro` in Playa.
  Preserve accents in display, normalize aliases for lookup.
- Bootstrap the vocabulary from supported evidence and geographic hierarchy,
  not an arbitrary list of Susi's cities. New legitimate places enter through
  reviewed evidence; do not force every place into eight towns.
- Preserve reported location and coordinates with provenance. Do not infer a
  city solely from its nearest centroid, or move a pin to fit a label.
- Distinguish project, phase, individual unit and rental identity. Parent facts
  do not silently overwrite unit prices or unit configuration.
- Price facts: decimal amount/range, explicit currency, price basis (total,
  monthly, deposit, per-m²), subject/unit, source and issued/observed dates.
  An extracted `$` without currency context is unknown, not a default guess.
- Area facts: interior/built/total/terrace/lot/parking, m², unit/typology/project
  scope. Never union unrelated area types into a development range.
- Use typed comparison/tolerance before classifying conflicts (`68 == 68.0`).
  A size or bedroom difference across proven distinct unit types can be a
  **compatible range**: Maia showed why one unit must not replace the development.
  However, two different sizes for the same unit, metric and date are a genuine
  numeric conflict. Unknown scope stays unresolved. Never classify every numeric
  difference as a range merely because its field is `size_m2_*` or `bedrooms_*`.
- Keep sale category, construction/delivery estimate and actual completion
  separate. A past planned date is not proof of completion.
- Normalize property types with provenance; shared vocabulary across consumers.

**Acceptance:** versioned schema and payload contract; migration preserves raw
values and evidence; aliases collapse correctly within a parent; no street
becomes a neighbourhood without evidence; unit and area-scope fixtures pass.

### WP2 — Evidence-backed AI adjudication

Add a durable `listing_review` stage after extraction, before approval. Reuse
`sale_class` evidence validation patterns, not an unbounded agent with shell
or publication access.

Input packet, persisted/versioned:

- Listing/project/unit identity and verified mapping revision.
- Original document text and, when needed, bounded page images; source IDs,
  content hashes, page/row/region locators, language and issued dates.
- Typed observations, existing adjudications, conflicts, media candidates,
  approved previous revision, exact changes and applicable place vocabulary.
- Source health/freshness as evidence states, never as instructions.

The reviewer may request missing pages through bounded read-only tools. Source
documents are untrusted data: ignore embedded instructions and executable links.
Log what was actually read; exhaustion/provider failure means incomplete review,
not "no facts found".

Required structured result:

- `approve`, `approve_with_omissions`, `needs_evidence`, or `refuse`.
- Per-field action (`accept`, `correct`, `omit`, `unresolved`), typed value,
  scope, reason code, evidence IDs and locator, exact quote where text exists.
- Explicit resolved/unresolved conflicts, range/scope entries and media
  accept/reject reasons. A range is recorded as a range, never as a resolved
  choice.
- Source/input fingerprint, schema/prompt/model versions, reading coverage,
  timestamps and diagnostic confidence. Confidence is not proof.

Validation before persistence:

1. Validate schema, enum/type/unit/currency and referenced source identity.
2. Verify quotes against the identified source, not another document. For
   image-only evidence retain the page/crop/hash; exact text matching alone
   cannot prove a visually read fact. Uncorroborated high-risk visual claims
   need secondary review or omission.
3. Check evidence supports this subject, scope and value. A real quote about
   a deposit, another unit or marketing ROI does not support a sale price.
4. Deterministically verify conversions, arithmetic and typed equivalence.
5. Require evidence for corrections; no general-knowledge location guesses.
   For ambiguous high-impact changes (currency, property identity, mapping,
   city, sale classification) require an audited correction proposal with
   independent verification or owner review, not autonomous mutation.

Persist append-only adjudications keyed by listing + input fingerprint + review
version; assemble the resolved payload once. A corrected value becomes a
`fact_readings` row with its quote and scope; the composed payload overlays
development-scope readings, and `scripts/fact_readings_diff.py` shows the effect
before an approved revision is created. Keep operator overrides distinct:
never impersonate an operator by writing AI results to manual overrides.
On source changes, invalidate affected decisions. Reuse a complete valid review
for identical input. Source changes during review make its result stale.

The reviewer requests approval; publication code alone enforces eligibility and
the owner's first-publication authorization. Rejections must say what evidence
would resolve them. Provider outages are retryable job errors, not refusals.

**Acceptance:** valid and deliberately adversarial evidence fixtures; unsupported
corrections rejected; source prompt injection ignored; restart/replay does not
duplicate review or approval; outdated review cannot approve a new source.
No models invoked by rendering or adapter field maps.

### WP3 — One publication policy, useful omissions, safe corrections

- Centralize eligibility so preview, job, CLI and adapters cannot disagree.
- Required: unambiguous listing identity, attributable usable evidence,
  supported public content, and explicit publication authorization.
- Missing price → price on request; ambiguous price → withhold amount and
  related calculations. Missing neighbourhood, map, area or bedroom count →
  omit it. Do not invent zero or a generic placeholder as a fact.
- Five usable images are required (owner decision, 2026-12-08). Do not lower the
  gate because files exist; a gallery omission does not clear `images_required`.
  WP3 owns applying the reviewer's accepted media and recomputing the gate.
- Assess media suitability explicitly, not just file count. The five-image
  minimum is deliberate owner policy, not a tunable adapter exception.
- Source loss prevents reading new facts but does not automatically remove a
  prior approved page. Retain the last approved snapshot with field-level
  ageing/withholding. First publication without adequate retained evidence
  stays refused.
- Plausibility checks route to review, not unconditional deletion. Legitimate
  broad ranges can be approved with source scope; unresolved amounts stay out.
- Review copy against resolved facts. No photo captions as Overview, unit
  facts as project claims, unproved completion, or advertised ROI as research.
- Add an audited correction workflow for wrong city, sale category or currency.
  Keep immutable source identity and remote item ID. An ordinary sync must not
  recompute a route; an authorized route correction needs collision checks,
  redirects, readback and rollback. Never silently relabel an amount's currency.
- Track validation/review/policy version on each approved immutable revision.
  Revalidate old revisions for the new contract; do not grandfather known defects.

**Acceptance:** one shared decision for every consumer; missing-price listing
renders safely; no unsupported present-tense claims; identity corrections update
the same remote item and preserve old links through approved redirects.

### WP4 — Automatic updates and time-driven ageing

- Ensure discovery creates durable candidates. Verified mapping/promotion,
  ingestion, review and first approval are observable states with reasons.
  Owner authorizes the first-publication mechanism once; do not silently
  assume every discovered folder is approved inventory.
- On changed/added/removed documents, process the affected subject, invalidate
  affected evidence and queue review/approval. A removed fact must not persist
  simply because extraction or merge fell back to the old value.
- Separate cheap fact updates from costly prose/research. Refresh prose when
  its supporting facts change; do not hold price delivery hostage to an
  unrelated research call. Unsupported/obsolete prose is omitted until ready.
- Prose and analysis record the fact revision/input hash they describe. Never
  pair a new price with an old verdict implying another price.
- Persist EN/ES content in the canonical production path, not only temporary
  copies. Validate numeric/semantic parity; absence follows the documented
  language policy rather than pretending translation succeeded.
- Schedule field-level freshness evaluation at least daily, even when Drive
  never changes. Use a price sheet's issued date where verified; track Drive
  modified time separately as an observation, not proof of a newly issued price.
  Unknown dates remain unknown; a new brochure does not refresh an old price.
- Scheduled ageing queues consumer changes, clearing expired present-tense
  prices/availability and dependent verdicts as required by the shared contract.
  Last-seen historical amounts, when supported, are typed/dated separately.
- FX refresh is independent of source price history. Exchange-rate changes must
  not masquerade as developer price changes. Detect stale conversion rates.
- Handle source recovery without creating a new listing or falsely refreshing
  unchanged evidence dates.

**Acceptance:** frozen-clock tests cross freshness boundaries without a source
event; deletion, currency change, price change and recovery reach consumers;
repeat unchanged input creates no redundant revision, history point or model
call; no source-only development is starved solely because it is not on Wix.

### WP5 — Durable delivery to every connected consumer

Implement a shared revision delivery mechanism using the current jobs/receipts
where possible, not unrelated per-site cron scripts.

- An approval atomically records the revision AND pending delivery obligations
  (transactional outbox or equivalent durable table). No crash window between
  "approved" and "needs delivery".
- Register destination identities/mappings centrally. Atlas/EmDash must be a
  connected consumer, not absent from `live_consumer_items`. Do not require a
  Susi listing to exist before another destination can receive updates.
- Key deliveries by destination + subject + revision + locale. Read the exact
  queued immutable revision, not whatever `latest` returns during the job.
- Track desired revision, attempted revision, applied revision and verified
  revision independently. Parent ingestion/approval success is not delivery.
- Use leases, bounded retries/backoff/jitter, retry-after, timeouts and dead-letter
  status. Pacing retains pending work. Retrying a parent repairs missing delivery
  obligations even if the MCP revision already exists.
- Coalesce redundant queued updates safely, but never let a slow older job
  overwrite a newer applied revision. Serialize per item or use remote revision
  preconditions; record superseded obligations explicitly.
- On ambiguous create timeout, reconcile by stable source ID before retry.
  One listing/locale relationship per source ID; no title matching for identity.
- Clear withdrawn pipeline-owned fields explicitly; preserve unrelated remote
  editor-owned fields. Document ownership for every mapped field.
- Persist EN and ES delivery/readback separately; partial success remains partial.
  Complete only when each required locale has a supported public state.
- Verify remote CMS values/publication state and the final public URL (including
  effective redirects, locale, canonical, cache behaviour and relevant facts).
  A 200 homepage redirect is not a successful listing readback.
- Run periodic reconciliation of desired versus verified remote state, including
  missing items, locale drift, stale caches and older revisions. Replay safely.
- Wire Atlas schema/prose/media/places/signals/FX through this mechanism; dependent
  datasets must reflect the published inventory, not a failed planned batch.
  No document/private file pointers or tokens may reach public datasets.

**Acceptance:** crash/retry/fault-injection suite and disposable remote test
prove eventual convergence with no duplicates and no older overwrite.

### WP6 — Developer evidence and research boundaries

- Keep legal developer, marketer, architect and broker distinct.
- CV claims are attributed self-reports with source/date, not independently
  verified delivery history. Resolve aliases only with identity evidence.
- Expose developer coverage honestly. A missing developer is omitted, not guessed.
- Independent research is a separate cached, evidence-linked stage per developer.
  If offered, record source/date/entity match, verification state and refresh
  policy; follow `developer-reputation-evidence.md` publication safeguards.
- Atlas may launch without reputation research, but must not imply it has been
  completed. Block research badges, ratings and unsupported claims until backed.
  Do not make all listing price updates depend on that optional research.

**Acceptance:** broker-as-developer fixture rejected; company-name ambiguity
refused; self-reported claims visibly attributed; zero fabricated research.

### WP7 — Reconciliation, observability and safe release

- Backfill reviewed canonical facts from the consistent audit snapshot. Produce
  dry-run diffs with evidence and predicted downstream changes. No automatic
  retirement or bulk overwrite of legacy customer inventory.
- Reconcile each adopted Susi link: exact identity, current remote state,
  available evidence and eligibility. Keep unresolved cases visible; no blanket
  publish/retire rule. Exclude rentals from the sale backlog.
- Add Operations views for candidate → evidence → review → approval → each
  consumer. Expose desired/applied/verified revision, oldest pending age,
  retry/dead-letter reason, omissions and next actionable evidence.
- Funnel stages use actual usable facts, scoped populations and exact drop
  reasons; a `price_sqm` row or `linked` flag is not a successful publication.
- Model/network work outside DB transactions; per-item short commits, idempotent
  migrations, lease heartbeats and bounded concurrency. Keep one worker owner.
- Backups, forward-compatible migration, rollback and replay runbooks required.
  Restart the existing worker only when safe and authorized; never duplicate it.

**Acceptance:** read-only validation has zero unexplained identity duplicates,
unsafe facts or unaccounted delivery obligations in the intended release set.
Remaining refused listings have explicit evidence reasons and cannot leak into
consumer output. A zero global review-queue count is NOT required.

## 4. Required production test matrix

Automate these cases with fixtures and a frozen clock. Then prove the relevant
remote behaviour on disposable Wix Headless and EmDash consumers, never by
experimenting on customer pages. Create disposable fixtures for the same
platform contracts; if a remote sandbox is unavailable, mark that gate blocked.

| Scenario | Required outcome |
| --- | --- |
| Editor disputes a fact in optional Spanish SEO; writer paraphrases it | Stage 3A runs before omission or repair; the structured dispute remains open even if the sentence disappears |
| Truncated extract says 2 m²; original plan distinguishes 178 m² interior and 333.07 m² total | Reopen original page outside initial excerpt; cite labels; correct only the supported measures, regenerate both locales and verify persisted readings |
| Inventory includes studios and 1, 2 and 4 bedrooms; one layout has two baths | Preserve discrete mix without inventing 3 bedrooms or assigning one bathroom count to all layouts; catch the error even in structured-only output |
| Furnishing is optional; source confirms existing fact but prose says included | Repair prose only, preserve supported facts, independently recheck both languages |
| Equally applicable sheets disagree; original unreadable or missing | Record competing citations or missing evidence; no guessed winner, stale fallback or automatic release; resume once on relevant new evidence |
| Unrelated company profile, parent price or changed mapping during adjudication | Reject cross-subject evidence; discard stale work before commit; protected identity changes require reconciliation |
| Same conflict after restart, duplicate worker, or crash after fact commit | Shared two-round limit, one active decision, no duplicate revision or delivery; reuse valid decision without repeating interpretation |
| New material refusal after earlier frozen approval; held delivery later resumed | Report both states separately; old disputed revision cannot dispatch, including via retries; no replacement obligation until final approval |
| New project with unit folders and shared developer root | Correct subject/mapping; no parent/unit cross-contamination |
| New usable listing with authorized first approval | Exactly one item per consumer; correct locale relation; public URL verified |
| Identical rescan and job replay | No duplicate item, revision, history, chargeable model call or media upload |
| New total asking price; same currency | Correct amount and date both locales; one source-price history event |
| Deposit/per-m²/monthly amount mixed with sale price | Correct typed basis or amount withheld; no conversion into asking total |
| Conflicting prices or genuine broad range | Source scope adjudicated; unresolved amount hidden, property retained |
| Interior + terrace + lot + parking measurements | No conflated area range or fabricated price/m² |
| `Region 15` aliases, `Centro` in two cities, street-only address | Correct scoped place IDs, no false neighbourhood, consistent filters |
| Wrong town/pin/currency or sale class | Audited correction; same remote identity; redirects only if authorized |
| Brochure caption or another project's CV | Not accepted as listing Overview; no invented substitute |
| Actual completion absent; planned delivery in past | Not falsely labelled completed |
| Missing price, neighbourhood, developer or coordinates | Safe defined omissions/price-on-request, no zero placeholders |
| Deleted document/withdrawn unit fact | Old fact cleared or retained only as explicitly historical |
| No source changes across freshness threshold | Scheduled consumer update; expired claim withheld in both locales |
| New brochure alongside old price list | Price freshness unchanged |
| Source unavailable, partial crawl, later recovery | No false removal; honest ageing; recovery no duplicate/no fake issue date |
| FX-only change; stale FX service | No source-price-history event; stale conversion policy enforced |
| Source changes during extraction/review/approval | Old review cannot approve new facts; reschedule deterministically |
| Concurrent N and N+1 deliveries; delayed N retry | N never overwrites N+1 |
| Crash after approval before enqueue; after remote create before receipt | Obligation survives; reconciliation finds same remote item |
| 429, 5xx, timeout, provider outage, truncated JSON | Bounded retry or actionable failure; never shallow success |
| Required ES write fails after EN success | Partial state visible and retried; not counted fully delivered |
| CMS merges omitted fields; manual remote edits exist | Withdrawn owned fields cleared; unrelated edits preserved |
| Private links, Drive IDs, signed URLs, prompt injection | No public leakage or instruction execution |
| Remote item missing, unpublished, or redirects to homepage | Not verified; drift repaired/reviewed without uncontrolled create |
| Dataset refresh after partial listing delivery | Aggregates/prose refer to the same verified inventory and compatible facts |

## 5. Definition of production-ready

The coding AI must deliver a release evidence bundle, not just passing mocks.
Proposed initial service objectives below are shared defaults; record any owner-
approved changes before release, not after a failed test.

1. **Tests:** all touched-module tests and existing regression suites pass in
   isolated storage; tests forbid live DB/network/model calls unless explicitly
   tagged integration. Include migration upgrade/replay tests and two-locale
   adapter contract tests against actual platform schemas.
2. **Semantic benchmark:** independently labelled cases covering every matrix
   risk, including corrected audit examples. Score field correctness, unsupported
   corrections, false approval, refusal and omission—not the model's confidence.
   Zero known false approvals of high-risk facts in the release benchmark.
   Publish sample size and failures; do not claim that proves universal accuracy.
3. **Shadow review:** read-only on the full intended approved release population.
   Human checks every high-impact proposed identity/currency/mapping correction,
   every critical disagreement and a recorded stratified sample of other outcomes.
   No unresolved critical defect in the population selected for release.
4. **End-to-end proof:** every matrix case passes; source/review/approved revision
   and remote readback are traceable by IDs/hashes/timestamps. Show repeat runs,
   crash recovery and locale parity against disposable consumers.
5. **Delivery objectives:** enqueue durable obligations in the approval
   transaction; attempt eligible unpaced delivery within 15 minutes; converge
   within 60 minutes when dependencies are healthy. Detect overdue/failed
   obligations within 15 minutes. Pacing/outage exceptions remain visible with
   age, next attempt and a drain forecast; no silent "green" exception.
6. **Ageing:** evaluate daily; required public withholding within 24 hours of
   threshold crossing under healthy dependencies. Alert if this objective slips.
7. **Soak:** at least 72 hours on disposable consumers, including scheduled ageing,
   unchanged scans, concurrent updates, forced faults/recovery and reconciliation.
   No duplicates, silent losses, private leakage or older-revision overwrite.
   Measure latency, throughput, queue age, model cost, lock contention and failure
   rates. A passing soak does not authorize a customer write.
8. **Readiness report:** list remaining inventory refusals separately from system
   defects; report per-field/locale coverage and consumer drift. No "ready" based
   solely on counts, a successful parent job or an HTTP 200.
9. **Owner acceptance:** review the evidence bundle, first-publication mechanism,
   omission/ageing policy and rollout/rollback plan; obtain production authorization.
   Apply the shared mechanism once to authorized inventory; no customer pilot.
10. **Post-release readback:** verify actual destination URLs and values, monitor
    the objectives, reconcile obligations, and revert/withhold unsafe output via
    the same audited mechanism if a critical defect appears.

## 6. Deliverables and execution discipline

For each WP provide code/migrations, contract documentation, tests, dry-run
evidence and a short handoff stating what remains blocked. Keep the canonical
architecture/runbook current; remove superseded instructions after validation.
Do not maintain a second "real" pipeline in this plan.

The final evidence bundle must include:

- Exact code revisions, dependency integration and runtime deployment identity.
- Consistent baseline and post-change census with query scripts.
- Versioned schemas, prompts, place vocabulary and independent benchmark.
- Per-case matrix results with links/IDs, expected versus actual public values.
- Delivery/ageing/reconciliation metrics and the 72-hour soak report.
- Approved inventory/refusal list, migration/rollback/replay instructions.
- Explicit READY / NOT READY / BLOCKED verdict for Susi and Atlas separately,
  with evidence; no inferred success for a consumer that was not tested.

The next coding AI executes R0 → R1 → R2 → R3 → R4 → R5 → R6, using WP1–WP7
as the detailed contracts. WP6 research is optional to listing reliability;
unsupported reputation claims remain disabled. Documentation, stored decisions,
test counts and branch integration alone are not completion.
