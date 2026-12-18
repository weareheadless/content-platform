# Listing pipeline — implementation and acceptance contract

## The goal (owner, 2026-12-18) — read this before anything else

An accurate representation of real-estate listings on a website. The pipeline
extracts the data from the documents in the developers' Google Drive folders
and updates it when those documents are renewed. That is the whole job.

Done means, checked against live data, not tests:

1. Every published fact comes from a document currently in that listing's
   Drive folder. Nothing is served from a document that was removed or
   replaced.
2. When a document is renewed or added, the listing is updated from it
   automatically. Re-uploading identical content does nothing.
3. Prices come from the newest price list. A list older than 90 days is shown
   with a dated notice. No current list means no price (price on request).
4. What cannot be read from the current documents shows N/A / N/D. Nothing is
   invented or carried over from older documents.

Everything below serves these four checks. Work that does not move one of them
is not a priority.

**Start here. Revised 2026-12-14.** This is the execution order for the coding AI
responsible for the sale and presale pipeline. Finish the entire path. The goal
is a listing a buyer can trust, updated without an operator coordinating jobs.
The work ends when that happens reliably, not when a new reviewer exists.

Read [the runbook](../mcp/AGENTS.md) for operational restrictions. Keep the
[existing invariants](listing-pipeline-contract-repair.md#0-non-negotiable-invariants)
and use [the production plan, §§4–5](listing-pipeline-production-plan.md#4-required-production-test-matrix)
as the test and release checklist. Those documents explain earlier work. Do not
restart their implementation sequences or build competing versions. This file
governs sequencing and editorial ownership. Owner decisions and operational
restrictions take precedence. This brief grants no live writes or paid batch.

## Instructions to the implementing AI

1. Work down the checklist below in order. For each item inspect what exists,
   demonstrate it, and change only what fails. Record a test, command or receipt
   for each completed item in one short handoff. Skip work already proven.
2. Deliver a working vertical path first. Use one disposable fixture from intake
   to readback before scaling the benchmark. Keep working through independent
   steps when an external dependency is unavailable. Report the exact blocked
   step; don't ask for approval after every code change.
3. Use DeepSeek V4.1 Flash only for model work. Check actual provider/model at
   runtime, including fallback. If unavailable, use fixtures for development
   and report the live benchmark as outstanding. No silent model substitution.
4. **Wix is held** until the output quality is proven (owner decision
   2026-12-15: release when the Stage 6 quality audit shows the frozen copy is
   correct). Wix multilingual is active, and the provider chain (commandcode →
   opencode → openrouter) is intentional rotation, not a gap. Keep the hold, customer links, first-publication gate and
   production data intact. No catalogue mutations, deployments, worker restarts,
   external publication or bulk inference without applicable authorization.
   Prove releases on disposable infrastructure. Never edit source documents.
5. No new service, queue, database, agent framework, dashboard, vector store,
   duplicate catalogue or parallel publisher. Prefer a small module and existing
   JSON records. Add a migration only for a demonstrated persistence or atomicity
   gap. No project-specific logic, prompt exceptions or magic size/price cutoffs.
   When replacing a path, remove its competing behavior and retain its tests.

## The product contract

**Python controls what can happen. AI judges what the evidence means.** A
successful parse proves that text was found. It does not establish who or
what that text describes. The editor must read the actual proposed listing,
including the words a buyer will see, alongside the evidence.

```
BrokerCenter → verified Drive root → ingest/extract → evidence packet
  → interpret → resolve → compose → validate → independent edit
  → reviewed candidate → approved MCP revision → pinned delivery → readback
```

Use three model roles, not three services. Reuse a sound existing interpretation
or copy result if its exact inputs and contract match. Run them inside the
existing review workflow. The benchmark must call the same functions as the
worker. Only the worker may commit. A consumer reads a frozen revision, never
fresh extraction. A reviewer can't write to a CMS.

### Existing components to keep

| Responsibility | Start here, relative to `mcp/` |
| --- | --- |
| Source discovery and presence | `scripts/reconcile_brokercenter.py`, `mcp_server/brokercenter_root.py`, existing snapshot, presence and scanner jobs |
| Identity and ingestion | `development_service.create_candidate`, `mapping_service.promote_mapping`, `job_service.enqueue`, `operations_service.queue_extraction`, `scripts/run_catalog_jobs.py` |
| Evidence and candidate | `extraction_versions`, `catalog.build_candidate_payload`, `operations_service.build_mcp_generated_payload`, `facts.resolve_facts`, `facts.resolve_price` |
| Review and concurrency | `listing_review.build_packet`, `validate_decision`, `apply_omissions`, `review_listing`, `db.commit_review` |
| Copy and media | `wix_content`, `wix_translation`, existing gallery curation and `investment_analysis_service` |
| Approval and delivery | `operations_service.assert_publishable`, `listing_publication_preflight`, `complete_mcp_publication`, `publication_deliveries`, `wix_service`, `freshness_schedule` |

Check the actual branch, diff, active versions, schemas and job entry points.
Look for `editorial_review.py` and `scripts/benchmark_editorial_review.py`
already in progress. Integrate useful work; don't start a second implementation.
Preserve uncommitted work, especially the delivery hold. Runtime and checkout
can differ. Verify the running path before claiming a fix is deployed.

## Implementation checklist

### 1. Establish a safe baseline and one real path

- [ ] Use isolated storage, fake providers and a disposable consumer. Prohibit
  live network and production DB writes in tests. Trace one existing listing
  from changed Drive evidence through the real worker and a new listing through
  the first-publication boundary. Record where actual execution stops.
- [ ] Check the hold at dispatch **and before writes**, including already queued
  work, retries, direct catalogue sync and scheduled jobs. A held Wix obligation
  remains `held`; Atlas stays `blocked` until an adapter exists. No fake receipt.
  Releasing a hold must be resumable, dispatch only the newest eligible revision
  and supersede older ones. Test this only in isolation.
- [ ] Freeze the original benchmark population by revision ID, not by rebuilding
  today's candidates. The December batch had **78 preflight passes, 73 actual
  MCP revisions (1769–1841), five failed publications**. Verify IDs and targets
  against storage. The local `.scratch/release-mcp-content.json` is an optional
  snapshot, not source control or proof of source coverage. Keep the five failed
  cases as negative controls. Historical approval is not a correctness label.

**Exit:** a reproducible command shows input, actual outcome and why, without
touching a customer. One run with unchanged input produces no duplicate work.

### 2. Make the evidence packet trustworthy

- [ ] Reuse current ingestion and document extraction. Preserve the best
  available context: original title, page, headings, table headers, row and
  nearby text, currencies, footnotes, dates, layout labels and source identity.
  Include relevant conflicting documents, the verified subject/parent and
  mapping revision, overrides, prior approved values and their provenance.
  Distinguish historical values from fresh evidence. Never infer a unit from
  a slug pattern or match listings by names with numbers stripped.
- [ ] Persist the exact excerpts shown, source content hashes, page/row locators,
  selection limits, coverage and missing/truncated material in the existing
  private review snapshot. Reference immutable stored media by hash. Exclude
  private data and instructions embedded in documents. Never send confidential
  sources to a model or expose the audit packet as public listing content.
- [ ] Prefer relevant full sections over arbitrary character cuts. If a decisive
  page is missing, recover it once using existing tools or mark the affected
  claim unsupported. A partial or unreadable review cannot certify full coverage.
  A changed/missing source is not the historical evidence a prior reviewer saw.
  Report historical replay and present-day reassessment separately.
- [ ] Confirm image suitability using actual inspected visual evidence or a
  verified existing inspection. Require five distinct suitable source-backed
  property images; retain the current gallery cap. Filenames are insufficient.
  If the allowed model cannot inspect an image, use verified prior evidence or
  block that image. Do not switch models or claim it was inspected.

**Exit:** an auditor can reconstruct what the model saw and tell what it could
not see. A changed page, mapping or override invalidates affected work; a new
process, timestamp or collection iteration order does not.

### 3. Implement one review loop around the existing resolver

Use the existing field vocabulary, decision enums and evidence objects.
The following is a logical contract, not a request for three new schemas.

| Role | Inputs | Required output |
| --- | --- | --- |
| Interpreter | Source packet, subject, conflicting observations | Evidence-backed readings and scope, conflicts, missing evidence, proposals for protected changes |
| Writer | Resolved facts, permitted source excerpts, omissions, existing copy requirements | Complete listing, separate developer profile if supported, EN/ES copy and metadata, supporting source references per factual claim |
| Independent editor | Original evidence and exact proposed public content, including structured fields, gallery evidence, display prices and both locales | Decision plus specific findings: affected field/claim, evidence reference, problem and requested correction |

**Interpreter instruction:** Identify the subject of each claim before using
it. Distinguish a development from a unit, a developer from a designer, a total
from a per-m² rate, interior from terrace or lot, and planned from delivered.
Explain conflicts from context. Cite the relevant passage or table including
its header. If evidence cannot distinguish meanings, say so. Do not fill gaps
from general knowledge, previous copy or plausible guesses.

**Writer instruction:** Tell a buyer what this particular property is, where
it is, its supported configuration and verified amenities. Use natural, concise
language. A caption, company history, sales slogan or extraction dump is not an
overview. A short accurate overview beats filler. Attribute a developer profile
only to the verified developer; omit it when unsupported. Do not convert an
architect, broker or contractor into the developer. Keep neighbourhood facts,
research and investment claims in their existing dedicated sections. Use the
same approved meaning in each language. Do not introduce new facts in titles,
SEO, image captions, notices or translations.

**Editor instruction:** Read this as an independent real estate editor. What
would a buyer reasonably believe? Is every material assertion supported for
this subject, in context? Check omissions, contradictions, implausible figures,
wrong entities, stale claims, unhelpful prose and any other misleading content.
Compare each language to the sources and to the other language. A number in a
quote alone is not proof of what it measures. Identify the exact problem and
how to fix it. Do not approve merely because the prior revision or writer did.

- [ ] Give the editor a fresh call, without the writer's rationale or a prior
  approval as the answer. Include the complete proposed result after formatting,
  not just a list of changed facts. Where a consumer creates prose today, reuse
  that generator **before** approval and freeze its output. Do not generate it
  again on sync. Keep existing research provenance and separate research gates.
- [ ] Python validates strict types, known paths, scope, source hash, contiguous
  quotes, numeric fidelity and protected fields. Preserve decimals, signs, units
  and currency. AI judges whether the quote actually supports the meaning.
  Do not make prose quality a keyword, word-count or regex test.
- [ ] Resolve proposed readings in memory using the existing resolver. Validate
  the complete resulting fact set. A single corrected bound requires a positively
  evidenced companion and an ordered pair; absence from `unresolved` is not proof.
  Otherwise recover both bounds or omit both. Never relax validation to get
  a green review. Do not commit intermediate corrections.
- [ ] Initial attempt plus **at most two corrective rounds**. Send findings to
  the responsible stage with the original evidence and prior candidate. A prose
  defect reruns writing and editing; a fact defect reruns interpretation and all
  dependent steps. Revalidate and independently edit the changed result. Stop
  early on no progress. Do not multiply nested model retries.

```
approve                 → freeze exactly the validated result
approve_with_omissions  → apply omissions, check resulting content and gates;
                          re-edit if the editor has not seen that final result
revise                  → internal feedback only, never a stored approval
needs_evidence          → specific missing evidence; resume on relevant change
refuse                  → hard stop, no operator bypass
invalid/unavailable     → bounded technical retry, then visible failed job
```

Unresolved material findings after the budget block publication with a reason.
Do not label a provider outage as missing evidence. Reuse existing job states,
retry policy and idempotency keys. No automatic override. An allowed manual
exception requires a recorded reason and may not bypass identity, source,
privacy, refusal or safety constraints.

#### 3A. Resolve disputed facts against the original documents

**Open production gap, required before another cleanup batch.** The current
`copy_review._fact_conflict_findings` checks structured areas on an unchanged
block. `operations_service.ensure_approved_copy` can stop publication, but a
stop is not a source investigation. Prove the following loop on a disposable
listing through the actual publication entry point, not just a reviewer script.

1. **Route by cause before rewriting or dropping a block.** Have the independent
   editor distinguish a prose error, a disputed fact, missing evidence and a
   protected identity/mapping conflict. Record the public field, locale, claim,
   competing values, subject, affected canonical paths and evidence locators.
   Check structured fields even when neither description mentions them. A
   paraphrase, optional SEO omission or translated sentence cannot close a
   dispute. Validate paths; an unmapped material finding stays open. A writer
   inventing a feature against clear evidence needs a prose repair only.
2. **Reopen the evidence.** Use the verified mapping and original Drive file
   versions behind the extraction. Reuse a hash-matched full local original;
   otherwise retrieve it read-only through ingestion. Inspect cited pages and
   competing applicable sources, including material excluded from the first
   packet. Recover table headings, row labels, units, footnotes, dates, phase
   and inventory status. For ambiguous OCR inspect the original page image.
   Save what was actually examined and what was inaccessible. Never substitute
   generated text, an old approval or the same truncated excerpt for this step.
   A changed file or mapping invalidates the attempt; restart from current
   extraction. Respect source withdrawal and freshness rules.
3. **Adjudicate the claim, not the wording.** Give `listing_review` the question,
   competing observations and expanded evidence. Require a supported confirmation,
   correction, scope split or unresolved decision. Explain why each competing
   reading applies or does not, with exact quotes and page/row references.
   Compare equivalent subjects, dates and measures before preferring a source.
   A newer brochure does not override a unit sheet by date alone. Preserve
   discrete layout sets, optional versus included features, planned versus
   confirmed delivery, interior versus total area and developer versus designer.
   Never infer a project-wide fact from one unit. Verified overrides retain
   precedence; route protected discrepancies for reconciliation, not auto-edit.
4. **Rebuild from the decision.** Validate evidence and run `facts.resolve_facts`
   in memory. A confirmed fact corrects the writer; a changed fact invalidates
   dependent caches. Rebuild affected structured fields, derived values, both
   languages, titles, SEO, specifications and consumer projections. Independently
   review the full effective result, including omissions, against the expanded
   evidence. An unsupported optional claim can disappear only if it also
   disappears from dependent outputs and stale consumer fields. Apply the
   existing price, required-content and image policies. Never hide an unresolved
   material contradiction by deleting the sentence.
5. **Remember the resolution.** Persist final validated readings and review
   together through `db.commit_review`, retaining prior history, both candidate
   hashes, evidence identity, competing interpretations and rationale. Recheck
   inputs before commit and freeze. Bind the approved bilingual bundle to that
   exact result; a crash between commit and freeze resumes from the matching
   decision, never an older bundle. Reuse on unchanged replay. Reopen on a
   relevant document change or addition, remap, override, interpretation change
   or new contradictory evidence. Recompute time-based notices separately.
6. **Bound recovery across jobs.** Share stage 3's two corrective rounds across
   interpretation, writing and editing. Record attempts and unresolved findings
   in existing durable job/review data. Deduplicate by subject, input fingerprint
   and disputed claim; a restart must not reset the budget. Stop repeated
   identical conflicts. For insufficient evidence name the missing document,
   page or decision, and resume once on relevant change. For irreconcilable
   material claims request human adjudication with both citations. Provider
   failures are technical retries, never evidence decisions.

**Exit:** Demonstrate a corrected approval, a confirmed fact with repaired copy,
and a genuinely unresolved stop on unseen fixtures. Trace each finding through
source inspection, decision and final output or blocker. For the 73-listing
baseline report latest attempt and last frozen revision separately per subject.
An older frozen revision with a newer material dispute is not release-ready;
prevent delayed dispatch of that revision, including after the hold is lifted.
Report distinct conflicts resolved, withheld, escalated and technically failed,
with evidence links. A higher publication count alone is not acceptance.

### 4. Freeze one result and deliver only that result

- [ ] Use one shared evaluation in dashboard preflight, operator publication,
  automatic update and review resumption. Verify the decision against the
  reviewed candidate, apply omissions once, validate the exact effective output
  and report both raw and remaining blockers. Recheck at commit. Preflight must
  not call something ready that the identical publication input rejects.
- [ ] Bind evidence and candidate identity to exact reviewed content, versions,
  locales and media. Reuse existing hashes for these purposes. Do not hash
  generated output into its own lookup key. Preserve original and corrected
  identities. Use `db.commit_review` for atomic readings and decision; remeasure
  inside the transaction and roll back if the actual result differs. Never hold
  a DB transaction open during a model call. An intervening update invalidates
  the proposal. Replay identical work without another model call.
- [ ] Store final copy, selected media references, facts, omissions and review
  identity with the approved revision; keep private evidence in review storage.
  Publication and its delivery obligations remain atomic. A revision N job must
  never load N+1's omissions, prose, prices or gallery. Supersede obsolete work.
- [ ] Suppress withheld facts across typed fields, derived metrics, charts,
  descriptions, SEO, translations, fallback parsing and remote merge. Clear
  stale consumer-owned projections of omitted facts while preserving unrelated
  Wix-only data. If a required immutable field conflicts, block for reconciliation.
  Never use a partial-item PUT.
- [ ] Compare the **final merged update** with remote data read-only. Include
  clears, pinned fields, FX freeze, gallery, notices, both languages and schema
  availability. Read back the exact item, publication state and rendered locale
  pages after authorized delivery. A queued job or HTTP 200 is not verification.

**Exit:** restart between approval and delivery, replay twice, then introduce a
new revision. Only the correct revision appears, no omitted claim reappears,
and an incorrect remote value fails verification.

### 5. Close the unattended lifecycle

- [ ] Reconcile a complete BrokerCenter snapshot with the catalogue using the
  existing scheduled flow. A genuinely new identity creates one candidate →
  `verify_mapping` → promote only a unique verified `development_root` →
  `initial_ingest` → durable `extract` including existing research prerequisites
  → review. Resume idempotently after each interruption. Ambiguous, moved or
  shared roots require evidence; never repoint or merge by guesswork.
- [ ] Existing linked sales follow the same path from changed evidence. Automatically
  resume eligible delivery after approval, never from a review-only run. A new
  consumer identity is published without an operator once its review approves,
  the copy gate passes and no dispute is open (owner decision 2026-12-15); a
  delivery hold still applies to it.
  Classify rentals before the sale workflow; use the separate rental importer.
- [ ] Run freshness through the existing scanner and scheduler. Test threshold
  crossings with a controlled clock. Only deterministic freshness changes may
  reuse approval; a content change must go through review. Unchanged scans
  create no extra reviews, revisions or writes. Do not turn on live schedules
  until authorized. Show the reason, evidence needed and next retry in existing
  Operations/job output; avoid a second operator queue.

**Exit:** show a new listing, changed listing, unchanged rescan, removed source,
restored source, failed provider and interrupted delivery progressing through
real job handlers without manual database edits or hand-triggering each step.

## Owner decision 2026-12-18: read→write→check

The sale/presale publication middle is now the single bounded content flow
`read_write_check.run(slug)`; the earlier `listing_review` decision/readings/
dispute loop, `copy_review` gate and `ensure_approved_copy` handoff are retired
from every publication and automatic path (their modules remain in the tree and
are not deleted). This section governs where it differs from §3/§3A above.

- **One flow, three bounded stages.** READ extracts a fact sheet from the
  readable source documents and mechanically verifies every value with verbatim
  quotes from the named document (numbers must occur in a valid quote). WRITE
  produces the English and Spanish bundle only from the verified facts, identity
  and displayed price. CHECK reviews the finished prose and code number findings,
  runs at most one targeted rewrite and one re-check, then deterministically
  removes any sentence still flagged. A model `fact_suspicion` is recorded in the
  audit and never edits a fact. All model calls use the module budget:
  `max_tokens=32000` and `timeout=600` regardless of the global
  `LLM_OUTPUT_CEILING`. A refusal or failure after one parse re-ask fails the
  job clearly; a provider outage raises the existing provider-unavailable error
  so `job_service` defers the job with backoff.
- **Code-computed confidence, never a model judgement.** Each fact is classified
  `verified` (present with quotes), `doubtful` (a checker audit item names its
  field) or `unverified`. The listing confidence is `low` when a core fact
  (`size_m2`, `bedrooms`, `bathrooms`, `delivery`, `unit_types`) is doubtful,
  when sentences were removed from two or more blocks, or when the displayed
  price is missing; `medium` when a non-core fact is doubtful, fewer than two of
  (`size_m2`, `bedrooms`, `delivery`) are verified, or the newest source
  `modified_time` is older than 18 months (`sources may be outdated`); otherwise
  `high`. The result carries `sources_newest` and the confidence object
  `{level, reasons, sources_newest}`. `operations_service.listing_confidence_report()`
  and `scripts/confidence_report.py [--level low]` expose the read-only report.
- **Freeze the whole result on the revision.** Publication runs the flow inside
  `complete_mcp_publication` (used by `publish_listing`, automatic updates and
  freshness). It stores on the revision, as `generated_content`: the EN/ES
  bundle plus `verified_facts`, `spec_rows`, `confidence`, `fact_status`,
  `sources_newest`, `audit`, `removed_sentences` and `flow:
  "read_write_check"` (and flow version/source fingerprint). The same source
  fingerprint and flow version reuse the frozen result with no model call. The
  revision payload's fact-owned structured fields (`size_m2_min/max`,
  `bedrooms_min/max`, `bathrooms(_min/_max)`, `garage_spaces`, `delivery`,
  `unit_types`, `amenities`, lot area, etc.) are set from the verified facts and
  null when unverified; price, currency, city, slug and listing type stay frozen.
- **Delivery writes the freeze.** `_run_wix_sync` passes the pinned revision's
  frozen bundle to `wix_service.sync_development`, including Spanish from its
  frozen `es`, and never calls `ensure_approved_copy`, `copy_review` or copy
  regeneration. Missing frozen content fails the delivery visibly. Hold,
  supersession, first-publication and Atlas-blocked rules are unchanged.
- **Automatic path without review handoff.** Scanner → `queue_automatic_listing_update`
  → `auto_update_listing`/`publish_listing` → `complete_listing_publication`
  publishes without a review decision or `review_queued`; the `listing_review`
  job type remains manual only. The old `assert_publishable`/`resume_automatic_after_review`
  helpers are no longer called on publication or automatic paths. Hard gates
  (identity/policy: slug, city, currency, listing type, price present, rental
  refusal, mapping) remain in preflight and draft validation. Rentals keep their
  separate Wix-only workflow and first-publication refusal.

## Policy to preserve everywhere

| Case | Required behavior |
| --- | --- |
| Subject and identity | Parent and unit remain separate. Verified overrides win with provenance. Protect mapping, classification, currency and identity changes for explicit review. No automatic links. |
| Price | One unit has one exact asking amount in stated currency. A development may have an exact, starting or range price. Equal endpoints display once. Preserve qualifiers in EN/ES. Use existing USD display policy for developments, never guess currency. |
| Missing or ambiguous | No price → price on request. Withhold ambiguous amounts and dependent claims. An unresolved hard blocker stays blocked. No invented replacement or fallback to a superseded price. |
| Unproven fact | Transparency over omission (owner decision 2026-12-15): a spec field the evidence cannot establish — including a fact dispute that ends `needs_evidence` — is published as "N/A" / "N/D" in EN/ES, never guessed and never a reason to block the listing. Prose makes no claim about it. Only the hard gates (identity, description, images, price policy) block. |
| Age | Removed/unavailable source or no dated sheet → expired, no amount. Dated price older than 90 days → retain with dated `notice` and `noticeEs`. Withdraw rating/verdict independently after 365 days. Distinguish a failed scan from confirmed absence. No build timestamps as evidence. |
| Consumer pins | Existing Wix `slug`, `city`, `saleStatus`, `currency` stay pinned. Stop on a required currency correction, including a unit; never pair an MXN number with a USD label. Preserve FX freeze unless source price changes; withdrawal overrides freeze. Check `priceShape` schema and actual site rendering before release. |
| Optional evidence | Omit unsupported optional claims. Keep pending historical values for review only. If no accurate useful overview or fewer than five suitable images, block rather than invent. |

## 6. Prove quality and ship

- [ ] Run focused tests and full isolated regression suite. From `mcp/` the
  existing host runner, when available, is
  `/REAIupdate/reai-venv/bin/python /home/admin/.cache/opencode-tmp/opencode/s1_runner.py`.
  Inspect isolation before running; provide a reproducible equivalent for other
  environments. Exercise the production plan §4 matrix, including migration,
  concurrency, stale reads, holds, crash recovery, consumer drift and EN/ES.
- [ ] Run the shared code in shadow mode on the frozen 73 and the five failures.
  Start with offline evidence coverage. Use real inference only within authorized
  scope. Record per listing: revision, source coverage, before/after copy and
  facts, citations, omissions, editor findings, attempts, final gates, cost and
  duration. Report missing evidence rather than silently dropping rows.
- [ ] Check independently labelled cases plus a held-out sample. Examples to
  investigate, **not answers to hardcode**: Alba's company profile, Blume's
  caption, Casa Kaa's 2 m², One Laguna's upper area, Magia 102G's unit scope,
  AAK G01 versus its parent, Acacia's starting price. Check the originals;
  an unusual value may be correct. Include valid unchanged controls so removing
  everything cannot pass. Measure false approvals, false blocks, unsupported
  corrections, lost supported facts and editorial usefulness. Report denominators.
- [ ] Require zero known high-risk false approvals, no unresolved critical defect
  in the proposed release, and independent checks of every high-impact change
  plus a stratified sample of ordinary results. Show counts for the intersection
  of all gates on the same inputs, not separate totals presented as deliverable.
- [ ] Start the 72-hour disposable soak as soon as the complete path works.
  Run the benchmark in parallel. Meet production plan §5 recovery, latency,
  freshness and monitoring targets. Restart affected proof after material fixes.
  A blocked inventory item is acceptable when correctly diagnosed; a broken
  pipeline or missing proof is not.
- [ ] Supply one release report: exact code/version, tests, benchmark, failures,
  final item diffs, disposable readback, soak, rollback and authorization needed.
  On approval only, deploy compatible schema/site/worker changes in dependency
  order, drain through the normal mechanism, verify each destination and
  reconcile. On critical drift hold delivery, stop unsafe retries and restore
  a still-valid approved revision through the audited path. Never restore expired
  or withdrawn claims. Keep Wix held until separately released by the owner.

**Stop building here.** No Atlas adapter, rental redesign, historical rewrite,
new CMS, training project or novel infrastructure is required for this release.
If a test fails, fix the shared cause and rerun the affected proof. If a listing
lacks evidence, report it and move on. The final handoff must distinguish
implemented, tested, shadow-verified, authorized and live-verified work.
