# Listing pipeline contract repair — implementation spec (2026-12-10)

This spec implements the recommendations in
[`listing-pipeline-progression-audit-2026-12-10.md`](listing-pipeline-progression-audit-2026-12-10.md).
It is the authority for the repair work; the R0–R6 plan remains the broader
roadmap. Where this spec and an earlier status note disagree, this spec wins.

Status vocabulary is mandatory: **code present**, **fixture verified**,
**snapshot verified**, **production authorized**. Nothing here authorizes a
customer publication or a catalogue-wide model run.

## 0. Non-negotiable invariants

Each invariant has a negative test. A green suite that does not contain the
negative case is not evidence.

| ID | Invariant |
| --- | --- |
| INV-1 | Comparison identity is explicit: subject/unit id, metric, area kind, currency/basis, applicable date, document identity. No filename or quote regex decides scope or unit identity. |
| INV-2 | Two development-scope measurements that disagree are `conflict`, never `range`. A proven multi-typology range is `range`. Unprovable scope is `scope_unknown`. |
| INV-3 | One resolved view supplies every projection: `structured` fields, top-level `size_m2_*`, typed facts, copy inputs. No second precedence rule. |
| INV-4 | Unresolved facts are withheld (`None` + reason). A range that inverts is unresolved, and no projection may publish it. |
| INV-5 | A fact reading is written only if its evidence snapshot is the one that was reviewed; a stale/absent snapshot is rejected, not repaired from current data. |
| INV-6 | Commit is one transaction over one candidate: stored review payload, applied readings and resolved values agree. A competing candidate is rejected, not last-writer-wins. |
| INV-7 | Replay never resurrects an older reading over a newer one, and replay repairs missing writes without a model call. |
| INV-8 | Operator overrides win, are marked as such, and are never silently replaced by an AI reading. |
| INV-9 | Publication creates durable delivery obligations in the same transaction as the revision. Replay ensures missing obligations exist. |
| INV-10 | A consumer delivery is pinned to the exact revision and reports the applied revision; no receipt is recorded without a successful remote readback. |

## 1. Slice S1 — one resolver (facts + catalog)

S1 status (2026-12-10, run LISTINGS-S1-2026-12-10-01): code present, fixture
verified. One explicit observation model and one resolver are implemented in
`facts` (`observation_scope`/`typologies_named` read only explicit `scope` or
`unit_types`; `resolve_facts` + `validate_resolved_set`; `currency_source`
provenance) and wired through `catalog._build_structured`, which now emits typed
size/bedroom/lot observations and computes the single resolved view once;
top-level `size_m2_*`, `structured` fields and copy read that view, with
`price_per_sqm` a projection only. Deleted from `facts`: `_TYPOLOGY_PATTERNS`,
`_MULTI_TYPE_RE`, `_TYPOLOGY_TOKEN_RE`, `_scope_from_token` and the
filename-derived `_unit_identity`. Deleted from `catalog`:
`_resolved_size_range`, `_reconcile_bedroom_bounds`, `_dimension_fact`, and the
sampled-range overlap/union, "publish the sampled range" and far-outside bedroom
branches. `operations_service.validate_mcp_payload` gates on the typed price
fact (`currency_unknown`/`unparsed`/`basis_unknown` block). Not done: S2 (commit
contract, `_reading_scope` unknown→no-write), S3 (durable delivery obligations),
S4 (independent validation); no live catalogue run, no model calls, no
publication. `_reading_scope` still honours a declared development scope rather
than refusing an unprovable one — that refusal is an S2 rule.
Correction (2026-12-10, run LISTINGS-S5-2026-12-10-01): a range field with a
single observation whose scope is unprovable now classifies `scope_unknown` and
withholds the value, instead of resolving it as `equivalent` (one rule shared by
`normalize_conflicts` and `resolve_facts`).

### 1.1 Observation shape

An observation is a plain dict (keep the payload JSON-able). Recognized keys:

```
field, value,
scope,            # development | inventory | studio | 1_bed..4_bed | penthouse | unit | typology | unknown
subject,          # optional explicit unit/typology id, e.g. "1-Bedroom-D", "A101"
unit_types,       # document's own unit-type list, when the source states it
area_kind, kind,  # interior | built | total | terrace | lot | parking | unspecified
currency, basis,  # money provenance
issued_at, date, observed_at, updated_at,
source_id, source_document, document_hash, source_quote, source_kind
```

Rules:

- `scope` and `subject` are only what the source/AI explicitly states. If
  unknown, omit them; the classifier reports `scope_unknown`.
- `catalog` derives an observation's scope from the document's extracted
  `unit_types` (content), never from its filename: exactly one typology → that
  typology; more than one → `development`; none → `unknown`.
- Delete the filename/quote typology regexes from `facts`
  (`_TYPOLOGY_PATTERNS`, `_MULTI_TYPE_RE`, `_TYPOLOGY_TOKEN_RE`,
  `_scope_from_token`) and any use of them for identity. `_document_identity`
  may still use the name for deduplication only.

### 1.2 Classification

`facts.normalize_conflicts(entries)` keeps its output shape
(`field, values, scopes, observations, status`, plus `min`/`max` for a numeric
`range`) and applies:

- dedupe translated/repeated revisions of one document first;
- `len(values) <= 1` → `equivalent`;
- non-range field with differing values → `conflict`;
- range field:
  - explicit different `area_kind` values → `conflict`;
  - any observation with no proven scope → `scope_unknown`;
  - group by `(subject or typology-scope, metric, kind, date, currency, basis)`;
    differing values inside a group → `conflict`;
  - otherwise → `range` (bounds only when all values are numeric).
- Development/inventory observations are one group for comparison: disagreement
  there is `conflict` (INV-2), not a skipped group.

### 1.3 Resolver

Add to `facts`:

```python
RESOLVED_FIELDS = READABLE_FIELDS  # size/lot/bedrooms/bathrooms/garage

def resolve_facts(structured, *, current_readings=None, overrides=None) -> dict:
    """One canonical view. Pure: no DB, no clock, no model.

    Returns {
      "values":     {field: number | None},
      "provenance": {field: {"kind": "operator"|"reading"|"extracted"|"range",
                             "source": str|None, "input_hash": str|None,
                             "status": str}},
      "unresolved": [{"field", "status", "reason", "observations": [...]}],
      "suppressed": [{"field", "reason"}],
    }
    """
```

Precedence, per field:

1. operator override with a value → `operator`;
2. otherwise a supplied *current* reading (caller filters freshness) →
   `reading`, with its `input_hash`;
3. otherwise classify the field's observations:
   - `equivalent` → the single value, `extracted`;
   - `range` → typed min/max across compatible observations, `range`;
   - `conflict` / `scope_unknown` / missing → `None`, listed in `unresolved`.

Pair handling (structural):

- Resolve `size_m2_min` + `size_m2_max` together, likewise `lot_area_*` and
  `bedrooms_*`. If either side is unresolved, both are `None`.
- After resolution, if `min > max`, both become `None` with
  `reason="inverted_range"`. Never emit a half-applied pair.
- Numbers must be finite and non-negative; booleans/NaN/inf are `unresolved`.

`facts.validate_resolved_set(values)` enforces the same pair/bound rules for
callers that already computed values (the commit path). It returns a list of
errors; empty means valid.

### 1.4 Catalog wiring

In `catalog._build_structured`:

- Stop deciding size authority with the overlap/tolerance union and the
  "publish the sampled range" branch. Always append typed observations:
  document range (scope from `unit_types`), sampled price/sqm range
  (`scope="development"`, `source_kind="price_sqm"`), operator overrides.
  The same applies to bedroom/bathroom/lot observations; keep the existing
  `dimension_conflicts` records only as evidence and provenance.
- Compute resolved values once, at the end of `_build_structured`, via a new
  `_apply_fact_readings` (same name is fine) that:
  - loads active readings and filters them with `db.fact_reading_is_current`;
  - calls `facts.resolve_facts` once;
  - writes `structured[field] = values[field]` for every resolved field;
  - records `structured["resolution"] = provenance`, `structured["unresolved"]`,
    `structured["suppressed_readings"]`, and keeps `applied_readings` as the
    subset written by readings (tests and copy use it).
- Delete `catalog._resolved_size_range` and its call sites. The top-level
  `size_m2_min/max` are the resolved values. `price_per_sqm` stays a projection
  of the per-unit rows and may not override the resolved range.
- Copy (`wix_content`) must keep deriving from the payload; do not add a
  copy-local size rule.

### 1.5 Currency/price provenance

`catalog` records how currency was determined, and `facts` stops treating a
parser default as explicit:

- `structured["currency_source"]` ∈ `stated_in_text | model | default | none`.
  - `stated_in_text` when `normalize.parse_price_range(text)["currency_explicit"]`;
  - `model` when the extracted currency came from the extraction payload;
  - `default` when only the legacy heuristic produced it;
  - `none` when absent.
- `facts.build_price_fact(..., currency_evidence=...)`:
  - `stated` when the text states a currency or the source is `model`;
  - `currency_unknown` for `default`/`none`;
  - the returned dict gains `currency_source`.
- `operations_service.validate_mcp_payload` decides the price gate from the
  typed price fact, not from `normalize.parse_price_range` again: `on_request`
  is a warning, `currency_unknown`/`unparsed`/`basis_unknown` is a blocker,
  `stated` proceeds to the implausibility check.

### 1.6 S1 acceptance

Negative tests, in `tests/test_facts.py` and `tests/test_catalog.py`:

- 70 and 31, both `development`, → `conflict`; resolved value `None`.
- two explicit `subject` ids with different areas → `range`.
- identical 1-bedroom documents that disagree → `conflict`.
- parking vs interior → `conflict`.
- unknown scope → `scope_unknown`, resolved `None`.
- resolved 150 min / 130 max → both `None`, `inverted_range`.
- operator override beats a reading; reading beats extraction.
- `$ 2,600,000` with `currency_source="default"` → `currency_unknown`.
- a payload whose structured size is 70–130 and sampled 31–59 has top-level
  `size_m2_min/max` equal to the resolved values, never the sampled ones, and
  `test_without_a_reading_price_sqm_still_wins` is replaced by the structural
  expectation.
- copy/cache: changing the resolved value changes the generated-copy hash.

## 2. Slice S2 — one commit contract (db + listing_review)

S2 status (2026-12-10, run LISTINGS-S2-2026-12-10-01): code present, fixture
verified. `db.commit_review` (with `save_review_with_readings` as a thin alias)
validates the whole proposed fact set with `facts.validate_resolved_set` before
any write, refuses a divergent payload for the same `(dev_slug, input_hash,
review_version)` with `db.ReviewConflict`, requires every review reading to
carry the committed `review_input_hash` and, when `source_documents` is given,
to match the reviewed snapshot's md5, and writes the decision and readings in
one `BEGIN IMMEDIATE`. `_save_fact_reading` requires `source_hash`,
`review_input_hash` and `evidence_as_of` for `method="review"` and rejects a
hash that is not the current document's md5 with no lookup fallback; manual
methods keep the old fallback. A row with the same `input_hash` already in the
history is returned, never rotated or reactivated (INV-7); an active reading
with a strictly newer `evidence_as_of` is kept and reported as
`superseded_by_newer`. Schema: additive `evidence_as_of TEXT` on `fact_readings`
(idempotent ALTER, rows preserved). `listing_review.review_listing` passes the
reviewed packet's `source_documents`/`resolved_values` and replays against the
snapshot stored in the decision; `readings_from_decision` adds `evidence_as_of`
and writes no reading when neither the decision nor the evidence proves a scope
(`_reading_scope` fallback removed). Not done: S3 (durable delivery
obligations), S4 (independent validation). Caveat: a commit that proposes only
one side of a size/lot/bedroom pair is rejected unless the reviewed packet's
resolved view supplies the companion; legacy readings without `evidence_as_of`
are never superseded by the newer-date rule (they have no date to compare) and
keep applying subject to the existing currentness checks.
Correction (2026-12-10, run LISTINGS-S5-2026-12-10-01): a correction now
requires a contiguous quote at both validation and the reading write (a locator
alone is rejected); numeric containment covers every numeric leaf of a typed
`areas` value; identity protection sees through `structured.`/`development.`/
`payload.` prefixes; and quote matching preserves digit punctuation (`.` `,` `-`
`/` `%` and currency symbols) so `70.5 m2` cannot match `70 5 m2`.

### 2.1 Reading write rules

`db._save_fact_reading`:

- `method="review"` requires `source_hash`, `review_input_hash` and
  `evidence_as_of`; a missing one is an error (no DB lookup fallback).
- The supplied `source_hash` must equal the current document `md5` for
  `source_id`; otherwise raise `ValueError("source document content changed")`.
  Do not silently look up and adopt a new hash.
- If a row with the same `input_hash` already exists (any status), return it;
  never rotate or reactivate it (INV-7).
- Additive columns: `evidence_as_of TEXT`.
- Do not supersede an active reading whose `evidence_as_of` is strictly newer
  than the incoming one; return the active row and report `superseded_by_newer`.
- Manual/operator readings (`method != "review"`) keep the old lookup fallback
  and need no review hash.

### 2.2 Commit

Replace `db.save_review_with_readings` body with `db.commit_review` (keep the
old name as an alias so existing callers keep working):

```python
def commit_review(record: dict, readings: list[dict], *,
                  source_documents: dict[str, dict] | None = None) -> dict:
```

In one `BEGIN IMMEDIATE`:

1. Validate the decision payload: `decision` and fields present; `input_hash`
   and `review_version` present.
2. If a decision exists for `(dev_slug, input_hash, review_version)`:
   - canonical-JSON equal payload → reuse it, continue;
   - otherwise raise `ReviewConflict` (never overwrite, never mix).
3. Every reading must carry `review_input_hash == record["input_hash"]`.
4. Every review reading's `source_id` must appear in `source_documents` with the
   same `md5` as `source_hash`; a missing entry is `ValueError`.
5. Validate the whole proposed set: `facts.validate_resolved_set(candidate)`
   where `candidate` is `record["resolved_values"]` if supplied, else the
   values implied by the readings plus the current resolved view. Reject on
   any error, before any write.
6. Insert the decision, rotate readings, commit. Any error rolls back all of it.

`listing_review.review_listing` passes `source_documents` from the packet
(`{document_id: {"md5": ...}}`) and `evidence_as_of=packet["as_of"]`; on replay
it passes the same snapshot it stores in the payload. `readings_from_decision`
adds `evidence_as_of`, and **stops inventing scope**: if the decision's scope
and the observation scope are both unknown, it returns no reading and records
the field as unresolved (`_reading_scope` fallback removed; unknown → no write).

### 2.3 S2 acceptance

- same input hash, divergent payload → `ReviewConflict`, no row, no reading.
- review reading with a hash that does not match the captured snapshot →
  rejected; the prior active reading is untouched.
- replay of a superseded reading does not reactivate it.
- valid pair update 70–130 → 150–200 commits and validates; a 150 min against a
  legacy 130 max is rejected before write, not after.
- a reading with `evidence_as_of` older than the active one does not supersede.
- simulated failure mid-commit leaves neither decision nor readings.
- two concurrent commits leave one active, validated pair.

## 3. Slice S3 — durable delivery obligations

S3 status (2026-12-10, run LISTINGS-S3-2026-12-10-01): code present, fixture
verified. `publication_deliveries` (spec columns plus state `superseded`) is
created idempotently; `db.create_publication_with_deliveries` (alias
`record_publication_with_deliveries`) writes the revision and one obligation per
target in one transaction and reuses an exact existing revision, so
`db.ensure_publication_deliveries` repairs a missing obligation on replay;
`db.get_publication_revision_by_id` and `db.mark_delivery` (attempts, state,
last_error, applied_revision, verified_at) are the read/write surface.
`complete_mcp_publication` creates the obligations and calls
`dispatch_deliveries`; `atlas` is always recorded `blocked` with
`no Atlas consumer adapter configured`. `dispatch_deliveries` queues one
`sync_wix_listing` job per pending/failed `wix` obligation with idempotency
`delivery:<revision_id>:wix` and progress
`mcp_publication_revision_id`/`confirmation`/`wix_item_id`/`trigger="delivery_obligation"`,
and supersedes (without enqueueing) an obligation whose revision is not the
latest approved one; `delivered` obligations are also re-dispatched, under a
distinct idempotency key `delivery:<revision_id>:wix:verify`, so a crash between
the write and its verification is repaired rather than stranded.
`_queue_wix_sync_after_mcp_publish` is retired; the automatic-sync idempotency
prefix is now `delivery:`. `scripts/run_catalog_jobs._run_wix_sync`
loads the pinned revision and passes `payload_override`/`payload_approved=True`
with the pinned item id; on a successful write it records `delivered` then
`verified` **only** when the adapter's own `sync_development` readback (it
re-reads the item and raises on a field mismatch) returned `status="succeeded"`
for the pinned item **and the item is live (`published is True`)** — a draft
readback is a `failed` obligation with `last_error="Wix item is a draft, not live
after sync"` and the job stays retryable, never `verified`; on failure it records
`failed` + `last_error` and re-raises; a non-current revision is marked
`superseded` and stops. Jobs without a revision id keep their old behaviour and
create no obligation. Not done: S4 (independent validation), no Atlas adapter
(deliberately absent). Caveat: the adapter's confirmation is its returned
`status`/`item_id`/`published` (it has no separate field-level receipt for the
obligation), and the verify-repair re-runs the pinned sync, which the adapter is
idempotent for by pinned item id.

### 3.1 Schema

```sql
CREATE TABLE IF NOT EXISTS publication_deliveries (
  id INTEGER PRIMARY KEY,
  dev_slug TEXT NOT NULL,
  revision_id INTEGER NOT NULL,
  target TEXT NOT NULL,              -- mcp | wix | atlas
  state TEXT NOT NULL,               -- pending | delivered | verified | failed | blocked
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  applied_revision INTEGER,
  verified_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(dev_slug, revision_id, target)
);
```

### 3.2 Creation and dispatch

- `db.record_publication_with_deliveries(dev_slug, target, *, payload, ...)`
  creates the revision and its obligations in one transaction. Replay ensures
  missing obligations exist (INV-9).
- `complete_mcp_publication` uses it, then calls
  `operations_service.dispatch_deliveries(dev_slug, revision_id)`, which
  enqueues one `sync_wix_listing` job per pending `wix` obligation with
  idempotency key `delivery:<revision_id>:wix`. No obligation → no job.
- Targets are derived, not configured per tenant: a live Wix listing link adds
  `wix`; `atlas` is added **only** when a real adapter exists. No Atlas adapter
  exists in this repository: record `atlas` as `blocked` with
  `no Atlas consumer adapter configured`, and never write a receipt for it.

### 3.3 Pinned delivery

- `db.get_publication_revision_by_id(revision_id)` returns the stored payload.
- `scripts/run_catalog_jobs._run_wix_sync` reads the obligation's revision,
  passes `payload_override=<revision payload>`, `payload_approved=True` and the
  pinned `expected_item_id`.
- On success it records `state=delivered`, `applied_revision=revision_id`,
  `attempts+1` and then `verified` only after the adapter's remote readback
  confirms the fields. On failure it records `failed` + `last_error` and the
  job remains retryable. A newer revision supersedes a pending older one.
- Readback compares the effective write (identity preservation, frozen price,
  deliberate clearing, locale) — do not add a second verifier.

### 3.4 S3 acceptance

- publication replay after a crash between revision and enqueue creates the
  missing obligation and job.
- two publications: the older obligation cannot overwrite the newer revision.
- a failed Wix write records `failed` with the error and does not mark
  `verified` or record a receipt.
- `atlas` is `blocked`, with a reason and no receipt.
- delivery of revision N passes exactly N's payload to the adapter.

## 4. Slice S4 — independent validation

S4 status (2026-12-10, run LISTINGS-S4-2026-12-10-01): validated independently;
see [`listing-pipeline-contract-validation-2026-12-10.md`](listing-pipeline-contract-validation-2026-12-10.md).
S1–S3 counterexamples fail closed and both suites are green (1259/0/0/0), but the
review-evidence surface is fail-open in three reproducible cases (invented visual
locator, unquoted `areas` value, `structured.` identity-prefix bypass) plus a
narrow quote-normalization collision, so the review contract is not fully closed
and "complete" is not claimed. Atlas remains a blocked gate; no live catalogue
run, live correction or catalogue-wide rerun was performed.

A separate agent, not the implementer, must:

1. Reproduce every audit counterexample against the new code; each must now
   fail closed as specified.
2. Run the focused suites and the full suite in isolated storage with outbound
   sockets denied; report exact counts.
3. Take a read-only SQLite online backup **outside the repository**, compute
   what the new resolver would change for every development (approve/withhold
   counts, per-field), and write a counts-only report. No private document text
   or credentials in the report.
4. Run one synthetic end-to-end proof: source change → review fixture →
   commit → delivery failure → replay → delivery verified, with no model call.
5. Attempt to break it: concurrent commits, stale snapshots, replayed older
   reviews, inverted pairs, unknown scope, operator override, injection-style
   evidence, missing mapping.

Report each invariant as pass/fail with the test name that proves it. Anything
not proven is listed as open. "Complete" may only be claimed when S1–S3's
negative tests and S4's end-to-end proof pass; Atlas remains a blocked gate.

## 5. Rules for the implementing agent

- Work in `/srv/content-platform` on the current branch; preserve all existing
  uncommitted work. No commit, push, worker restart or publication.
- No model/provider calls. Use fixtures and stubs.
- Isolated `MCP_DATA_DIR`/`MCP_STORAGE_DIR`/`MCP_LOGS_DIR` for tests; assert
  `config.CATALOG_DB` is under the temp root; deny sockets in the runner.
- Prefer deleting a competing rule over adding a guard around it. If a new
  special case is unavoidable, document why in the code and in this spec's
  status notes — that is the exception, not the default.
- Keep payload keys additive and backwards compatible where cheap; remove a
  key only when every caller and test is updated.
- Each handoff: slice, changed paths, the invariant tests added, commands and
  results, caveats, next slice. Update this file's status notes honestly.
