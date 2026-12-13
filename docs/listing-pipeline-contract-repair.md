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
   (§3f amends the order for a decision that carries corrections: the readings
   are written first so the corrected candidate can be measured, and the
   decision is then inserted under that candidate's hash, still inside this one
   transaction.)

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

## 3a. Slice S6 — evidence retention and no-loss candidates

Live preview (2026-12-10, 86 linked+approved listings) proved that republishing
from the current mutable extraction loses approved facts: `extracted` is one row
per document (`ON CONFLICT ... DO UPDATE`), so a later, weaker extraction
overwrites the evidence the approved revision used. 74/86 would change; several
are losses (price dropped, MXN→USD, bathrooms gone). S6 makes evidence
append-only and makes a candidate start from the approved revision.

S6 status (2026-12-10, run LISTINGS-S6-2026-12-10-01): code present, fixture
verified. `extraction_versions` (the 6.1 columns) is created idempotently with
`(dev_slug)` and `(dev_slug, drive_file_id)` indexes; `extracted` gains
`document_hash`/`extractor_version` by idempotent ALTER;
`extract_info.EXTRACTOR_VERSION = "extract-1"`; `extract_info.store_extraction`
writes the current `extracted` row and appends one version in one transaction,
idempotent on `(dev_slug, drive_file_id, document_hash, extractor_version)` (a
re-save of the same content+version appends nothing; a changed document or a
bumped version appends). `db.get_extraction_versions` /
`db.latest_extraction_version` read the history, which survives document deletion
(`remove_document` still deletes the current row; no FK cascade onto versions).
`catalog._build_structured` records `structured["evidence_gaps"]` with
`gap ∈ {no_text, no_extraction, stale_extraction}` and excludes a *stale*
extraction (its recorded `document_hash` differs from the document's current
md5; a NULL hash is a pre-S6 row and stays usable) from composition.
`catalog.build_candidate_payload(dev_slug)` composes the fresh payload, then for
each fact-owned field (`size_m2_*`, `lot_area_*`, `bedrooms_*`, `bathrooms`,
`garage_spaces`, `price_range`, `currency`, `listing_type`) keeps the approved
revision's value when the fresh value is withheld, marked `pending_review`, and
records `structured["candidate_basis"] = {revision_id, kept_pending_review,
changed, withheld}`; a fresh value wins (a change), an approved omission is never
resurrected, and with no approved revision the candidate is the ordinary fresh
payload. `currency` and `listing_type` are review-gated the way
`listing_review.IDENTITY_FIELDS` protects identity: a fresh value that *differs*
from the approved revision is kept from the approved revision and recorded
`identity_change_requires_review` (currency) / `classification_change_requires_review`
(listing_type), not auto-applied (Wix pins them, and §5.6 records that deriving
them from the catalogue moved 128 prices); a held `currency` also holds
`price_range` (`currency_change_pending_review`) so a converted amount is never
written against the pinned currency. A fresh value equal to the approved one is
unchanged, and with no approved value a fresh value resolves normally. This is
the only change the candidate withholds for review; there is no general
"changes need review" rule.
`operations_service.build_mcp_generated_payload` now calls it, so draft
generation, `publish_listing` (preflight materialization) and
`queue_automatic_listing_update` all use the candidate, while
`catalog.build_payload(include_published=True)` / `require_published` (consumer
reads) are unchanged. Focused RUN=189 and full RUN=1290 pass in isolated
storage; the read-only preview (fresh sqlite backup of the live DB, MCP_DATA_DIR
on the working copy) over the 86 linked+approved listings reports 74/86
candidates differ from the approved revision (the same 74 the pre-S6 preview
found), of which **67 keep at least one fact-owned field `pending_review`**
instead of letting it drop. No approved fact-owned value is dropped: a
fresh-withheld field is either kept pending or has no approved value either. Per
field (changed / kept / dropped / unchanged): `size_m2_min` 5/35/2/44,
`size_m2_max` 5/35/2/44, `lot_area_m2_min` 1/13/69/3, `lot_area_m2_max`
1/13/69/3, `bedrooms_min` 5/47/3/31, `bedrooms_max` 8/47/3/28, `bathrooms`
2/13/48/23, `garage_spaces` 0/1/84/1, `price_range` 2/5/7/72, `currency` 0/5/7/74,
`listing_type` 17/0/2/67. `price_range`/`currency` are kept in 5 listings each —
`aldea-muk`, `bakaba`, `casa-kaa` (fresh withheld; `no_observation`) and
`adhonai`, `galia` (**identity change**: fresh resolves USD, so `currency` is
kept `identity_change_requires_review` and `price_range` is held
`currency_change_pending_review`, leaving the approved MXN amount in place rather
than writing the converted USD figure); `bathrooms` is kept in 13 (`alba`,
`aldea-muk`, `alux-33`, `atia`, `canopia-villa`, `galia`, `kokoon-bohemio`,
`mya-diamond-64st`, `one-laguna`, `selva-escondida`, `serenata`, `sole-blu`,
`tree60`). `listing_type` has 0 kept because in all 17 changed listings the
approved revision carried no `listing_type` at all, so a fresh value resolves
normally; the gate fires only when a fresh value would overwrite an approved one.
Counts only; no private text.

### 6.1 Append-only extraction versions

New table (additive, `CREATE IF NOT EXISTS`):

```sql
CREATE TABLE IF NOT EXISTS extraction_versions (
  id INTEGER PRIMARY KEY,
  dev_slug TEXT NOT NULL,
  drive_file_id TEXT NOT NULL,
  doc_type TEXT NOT NULL,
  document_hash TEXT,
  data_json TEXT NOT NULL,
  model TEXT,
  extractor_version TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(dev_slug, drive_file_id, document_hash, extractor_version)
);
```

- `extract_info._save_extraction` keeps updating `extracted` (the current view,
  for backwards compatibility) **and** appends one version row. Re-saving the
  same document hash + extractor version is idempotent.
- Add `document_hash` and `extractor_version` to `extracted` (additive ALTER),
  written on save, so a candidate can tell whether the row matches the current
  document.
- `extract_info.EXTRACTOR_VERSION = "extract-1"` (bump when the extraction
  prompt/schema changes). The model remains recorded.
- Deleting a document keeps its extraction versions (history); the current row
  is removed as today. Never delete version history in this slice.
- `db.get_extraction_versions(dev_slug, drive_file_id=None)` and
  `db.latest_extraction_version(dev_slug, drive_file_id)`.

### 6.2 Evidence gaps are explicit

`catalog` records `structured["evidence_gaps"]`, a list of
`{document_id, name, gap, detail}` for:

- a document with no text (cannot be read),
- a current extraction whose `document_hash` differs from the document's
  current `md5` (stale; do not use it),
- a document with no extraction at all.

A stale extraction is **not** used to compose facts. A gap never blocks
publication by itself in this slice; it is reported and counted.

### 6.3 Candidate = approved base + evidence-backed deltas

Add `catalog.build_candidate_payload(dev_slug)` (name may vary; one function)
used by draft generation and automatic updates. It composes the current payload
as today, then, for each fact-owned field
(`size_m2_*`, `lot_area_*`, `bedrooms_*`, `bathrooms`, `garage_spaces`,
`price_range`, `currency`, `listing_type`):

- fresh resolved value exists → use it (normal change);
- fresh is withheld (`conflict`, `scope_unknown`, `no_observation`, pair
  incomplete) **and** the approved revision has a value → keep the approved
  value, mark the field `pending_review` with the reason;
- fresh is withheld and the approved revision has no value → `None`;
- an approved field that an approved review explicitly omitted must not come
  back (the approved payload is the base; no separate omission lookup).

Record `structured["candidate_basis"] = {"revision_id", "kept_pending_review":
[{"field","reason"}], "changed": [field], "withheld": [field]}`. The approved
value is not silently presented as current: it is `pending_review` until a
review reading replaces it or the source is proven to have withdrawn it.

Consumer reads (`include_published=True`) and `require_published` are unchanged.
Only draft generation and automatic update use the candidate base.

### 6.4 Acceptance

- Re-extracting a document with fewer fields does not remove the approved value
  from a candidate; it is listed in `kept_pending_review`.
- A document hash change makes its extraction stale: it is not used, an
  `evidence_gaps` entry is recorded, and any approved value is kept pending.
- An extraction version is appended once per (document, hash, version); history
  survives document deletion.
- A candidate with a new evidence-backed reading replaces the approved value and
  reports `changed`.
- A candidate for a listing whose approved review omitted a field does not
  resurrect it.
- Draft generation, `publish_listing` and `queue_automatic_listing_update` all
  use the candidate builder; a direct `catalog.build_payload` consumer path does
  not.
- The focused and full suites pass in isolated storage; a read-only snapshot
  preview (outside the repo) shows candidate vs approved counts and the
  `pending_review` set, with no live write.

### 3b. Slice S7 — scheduled freshness and delivery

Freshness is already deterministic (`freshness.state_for`) and the price policy is
settled (dated price kept as last-seen; only unavailable/undated evidence
withdraws it). What is missing is the scheduler: a listing silently crosses
90/365 days, or its Drive source disappears, and nothing republishes the notice
until a person acts. S7 makes that automatic through the existing job mechanism.

Rules:

1. **Reuse the existing scan/scheduler.** One pass over developments with a live
   consumer link and an approved MCP revision. No second scheduler.
2. **Classify the diff before writing.** Build the S6 candidate and compare it
   with the approved revision. Ignore provenance keys (`candidate_basis`,
   `resolution`, `unresolved`, `evidence_gaps`, `fact_evidence`,
   `fact_conflicts`, `suppressed_readings`, `applied_readings`, `fact_readings`).
   A difference confined to freshness-derived fields (`notice`, `noticeEs`,
   `priceOnRequest`, `priceFrom`, `priceTo`, `priceNote`, `priceHistory`) is a
   **freshness delta**. Any other difference is a semantic change and is
   **never** auto-published: report it as `pending_review`.
3. **Freshness delta → one new approved revision and one delivery**, through the
   same `publication_deliveries` obligation. Mark the trigger
   `freshness_ageing`; pin the exact revision; never overwrite a newer one.
4. **No delta → no revision, no job, no write.**
5. **Review boundary.** A stored `refuse` decision for the same input blocks the
   update and is reported. `needs_evidence` does not block a freshness-only
   update (it asserts no new fact), but it must not add any field.
6. **Blast-radius control.** A per-run cap (global shell setting, not per
   tenant), a deterministic idempotency key per (slug, revision, freshness
   state), and a **dry-run mode that is the default** until explicitly enabled.
   The dry run reports counts and per-listing reasons without writing.
7. **Tests:** fresh→stale republishes the notice once and keeps the price;
   stale→expired (source removed) withdraws the price; unchanged listing is a
   no-op; a semantic change is skipped as `pending_review`; a refused review is
   skipped; replay does not duplicate a revision or job; an older revision cannot
   overwrite a newer one.

**Exit:** a read-only dry-run census (counts only) on the preserved backup, and a
fixture-verified scheduler path that only writes freshness deltas with delivery
verification. Enabling it on production is a separate authorization.

### S7 status (2026-12-10, run LISTINGS-S7-2026-12-10-01)

Code present, fixture-verified, **disabled by default** (dry run). No live
catalogue write, no commit, no worker restart, no publication. The pass is wired
into the existing hourly scanner (`scanner_service.run_cycle`), so there is no
second scheduler, no second verifier and no parallel store; it reuses
`publication_revisions`/`publication_deliveries`, `job_service.enqueue` and
`operations_service.complete_listing_publication` unchanged.

**Changed paths**

- `mcp_server/freshness_schedule.py` (new): the diff classifier, the eligible-set
  read, the bounded pass and the counts-only `census()`.
- `mcp_server/config.py`: two global shell settings —
  `MCP_FRESHNESS_SCHEDULE_ENABLED` (default `false`) and
  `MCP_FRESHNESS_SCHEDULE_CAP` (default `25`). Not per tenant.
- `mcp_server/operations_service.py`: `queue_freshness_update()` — queues the
  existing `auto_update_listing` workflow with a deterministic key and the
  approved payload unchanged.
- `mcp_server/scanner_service.py`: the pass runs after each scanner cycle,
  wrapped so a failure never fails the source scan.
- `scripts/run_catalog_jobs.py`: `_run_auto_update_listing` refuses a
  `freshness_ageing` job whose source revision is no longer the latest.
- `tests/test_freshness_schedule.py` (new): the seven S7.7 cases plus dry-run,
  disabled no-op, cap, model-free and delivery-obligation tests (16 tests).
- this note.

**Exact rules**

- *Diff classifier.* Candidate =
  `operations_service.build_mcp_generated_payload` (the S6 candidate); approved =
  `db.get_latest_publication_revision(slug, "mcp")`. A **semantic** difference is
  any of: a `CANDIDATE_FACT_FIELDS` value that differs, a field the candidate
  holds `kept_pending_review`, or a Wix `Listings` delivery field outside the
  freshness set that a write would change. Provenance keys (`candidate_basis`,
  `resolution`, `unresolved`, `evidence_gaps`, `fact_evidence`, `fact_conflicts`,
  `suppressed_readings`, `applied_readings`, `fact_readings`) are ignored. A
  **freshness delta** is a difference confined to `notice`, `noticeEs`,
  `priceOnRequest`, `priceFrom`, `priceTo`, `priceNote`, `priceHistory`.
- *Freshness source.* The freshness fields are not in the MCP payload, so the
  comparison is between the candidate's derived `Listings` fields (current
  freshness) and the last succeeded `wix` publication **receipt** — the field map
  the live item actually shows. Without a readable `Listings` receipt the pass
  reports no delta (conservative). This is the one interpretation a reviewer
  should check: comparing two MCP payloads under the same (deterministic)
  freshness state can never see an age change.
- *Pass.* Per eligible development (active, live `Listings` link, approved MCP
  revision): no delta → nothing; semantic → `pending_review`; a stored `refuse`
  decision for the same `listing_review` input hash → `refused`;
  freshness-only → one `auto_update_listing` job (`trigger: freshness_ageing`)
  whose `complete_listing_publication` creates one approved revision and one
  `wix` delivery obligation. `needs_evidence` does not block.
- *Disabled is a no-op, not a dry run.* With `MCP_FRESHNESS_SCHEDULE_ENABLED`
  false and no explicit `dry_run`, `run_pass()` returns
  `{"skipped": "disabled", ...}` **before** building any candidate or delivery
  field, so the hourly scanner pays nothing for a feature nobody enabled. An
  explicit `dry_run=True` (the operator census) still runs the full
  classification and writes nothing.
- *Bounded.* When enabled, the pass queues at most
  `MCP_FRESHNESS_SCHEDULE_CAP` updates (one global number). A newer approved
  revision wins (`queue_freshness_update` and the worker both refuse a superseded
  source revision). The idempotency key is
  `freshness:{slug}:{source_revision}:{freshness_state}`; replay returns the same
  job, and the revision carries the approved payload unchanged so the Wix copy
  cache key and the investment-brief fingerprint do not move.
- *Read-only and model-free.* `classify` composes the candidate through
  `build_mcp_generated_payload` (pure: DB reads and composition) and derives
  fields through `build_listings_fields` **without** `generated_content`, so the
  Wix copy writer is never invoked; no `get_or_generate`, no investment-brief
  run, no provider call.

**Tests.** Documented runner (`/REAIupdate/reai-venv` `unittest discover -s
tests`, session schema pre-created because `tests/conftest.py` is pytest-only):
full suite **1311 tests, `OK`**; focused, sockets denied, seven modules
(`test_freshness`, `test_catalog`, `test_operations_service`,
`test_publication_deliveries`, `test_extraction_versions`, `test_scanner`,
`test_freshness_schedule`) **156 `OK`**; the four modules this correction asked
for **107 `OK`**. The system `pytest` also runs the repo with `conftest.py`
(session schema + live-catalog guard): focused four **107 passed**; full suite
**1309 passed, 2 skipped** once three pre-existing modules are ignored —
`test_compare`, `test_discovery_tools`, `test_search` fail *collection* under the
system python with `ModuleNotFoundError: No module named 'mcp.server.mcpserver'`
(a different MCP-SDK version in that interpreter, unrelated to S7; the venv runs
them inside the 1311). 16 of the tests are new. No hubspot test failed; the
hubspot files in this tree use URLs as data, not the network. `test_scanner`
covers the legacy scanner module, not `run_cycle`, so the scanner wiring itself
has no automated test.

**Read-only preview** (fresh `sqlite3` online backup of the live catalogue
outside the repo, `MCP_DATA_DIR` on the copy; counts only, no slug list). Of the
86 linked + approved listings: **no change 3, freshness-only 8, pending_review
75, refused 0, errors 0**; eligible by current state fresh 53 / stale 33. Among
the 8 freshness-only: **1 would gain a price, 0 would lose a price, 5 would
change a notice** (a notice differs on 31 of the 86 compared, but all but 8 of
those also carry a semantic difference and are never auto-published). The 75
pending-review listings are consistent with the S6 preview — 74/86 candidates
differ from the approved revision in fact-owned fields — so S7 acts only on the
listings that are quiet.

**Caveats / not done**

- The pass is **not enabled**; production activation is a separate
  authorization.
- The freshness revision reuses the approved payload, so the job runs the
  existing `complete_listing_publication`, including its investment-brief refresh
  (a cache hit for unchanged facts, but a model call if the brief was never
  cached). Materializing that draft replaces the current MCP draft, as any
  publication does.
- A `wix` delivery that fails after a succeeded freshness job is not retried by
  the pass; it relies on the existing `dispatch_deliveries` replay path.
- Casamigo-only listings are out of scope: eligibility requires a live `Listings`
  link, the only target with a delivery adapter.
- The scanner pass classifies all eligible listings every hour even in dry run
  (~1–2 minutes on the live backup). If that cost matters, gate the call on a
  separate cadence later.

### 3c. Slice S8 — one approval boundary

S8 status (2026-12-10, run LISTINGS-S8-2026-12-10-01): code present, fixture
verified. `operations_service.assert_publishable(dev_slug, payload, *, actor,
allow_incomplete_review=False, override_reason=None)` rebuilds the review input
identity with `listing_review.build_packet` and reads the exact decision by
`(dev_slug, input_hash, REVIEW_VERSION)`. `refuse` always raises
`PublicationReviewBlocked` (a `ValueError` subclass carrying `decision`,
`reason`, `input_hash`); `needs_evidence` and "no decision" block every automatic
path and are allowed only by an operator with `allow_incomplete_review=True` and
a non-empty `override_reason`; `approve`/`approve_with_omissions` are allowed and
return the **effective payload** — the reviewed candidate minus the fields the
decision omitted, produced by `listing_review.apply_omissions` — so an omission
is applied, not treated as a veto the candidate can never satisfy. Every path
that creates an approved revision or queues a consumer passes through it:
`publish_listing` and
`publish_mcp` (which accept the override fields and carry them into the job),
`queue_automatic_listing_update` and `queue_freshness_update` (which never
override and return `review_blocked`), and the workers
`complete_listing_publication`/`complete_mcp_publication` immediately before the
revision is created (re-checking, so a review changed after queueing cannot slip
through). `publication_revisions` gains additive `review_input_hash` /
`review_decision` / `review_override_reason` / `review_omitted_fields`
(idempotent ALTER), recorded on every revision the boundary authorizes; the last
one names the fields the publication withheld, so the stored revision explains
its own payload. The only other `publication_revisions` writers
are receipt-only adapter calls (`wix_service.sync_development` and
`payload_listing` call `db.record_publication` for the `wix`/`casamigo` target
after a consumer write); they create no `mcp` approval, are invoked only from an
already-approved revision or an explicit operator sync, and are left as receipts.
`db.create_publication_revision` has no caller. Focused RUN=235, full RUN=1331.

Census (read-only sqlite backup of the live DB, `MCP_DATA_DIR` on the copy; counts
only): of the 86 linked+approved listings, **85 have no review decision for the
current input** and are now blocked for automatic publication; 1 has a stored
`approve_with_omissions` decision for its payload and is allowed. The freshness
dry pass has 86 eligible and **8 freshness-only/actionable listings, of which 0
would queue** — all 8 are blocked by the boundary as `no_review`. The "61 legacy
listings" figure was not reproduced; the measured number without an approving
decision for the current input is 85 of 86. No rule was weakened.

Every path that creates an approved revision or queues a consumer must pass the
same check. Before S8, `publish_listing`, `publish_mcp`, `auto_update_listing`
and the freshness pass each reached `create_publication_with_deliveries` on their
own; a refused or `needs_evidence` review, or an omission the candidate
resurrected, could therefore still publish.

Rules:

1. One function, `operations_service.assert_publishable(dev_slug, payload, *,
   actor, allow_incomplete_review=False, override_reason=None)`, is the boundary.
   It rebuilds the current review input identity (`listing_review.build_packet`)
   and looks up the exact stored decision.
2. `refuse` → always blocked (`PublicationReviewBlocked`); no override.
3. `needs_evidence` → blocked; allowed only by an operator with
   `allow_incomplete_review=True` and a non-empty `override_reason`, recorded.
4. No decision for this input → blocked for every automatic path; an operator
   may proceed only with the same explicit override and reason.
5. `approve` / `approve_with_omissions` → allowed. The published payload is the
   reviewed candidate **minus** the fields the decision omits
   (`listing_review.apply_omissions`, §3f); the boundary no longer refuses
   because an omitted field is present. It refuses when the decision names a
   field it cannot locate in the payload (a review instruction it would
   silently ignore).
6. Every created revision records `review_input_hash`, `review_decision`, any
   `review_override_reason`, and `review_omitted_fields` — the fields the
   publication withheld, beside the review identity (additive columns on
   `publication_revisions`).
7. The worker re-checks the boundary immediately before creating the revision, so
   a review changed after queueing cannot slip through.
8. No adapter or script may create an approved revision another way. Audit every
   caller of `create_publication_with_deliveries` / `record_publication` for a
   consumer target and route it through the boundary.

**Tests:** each entrypoint with `refuse` and `needs_evidence`; override requires
and records a reason; no review blocks automatic; an approved omission cannot be
resurrected; a rejected publish leaves no revision, no delivery and no job
success. The freshness path, which asserts no new fact, still passes only when
its decision is `approve`/`approve_with_omissions` or the same explicit operator
override applies.

**Omission application (measured 2026-12-12).** An `omit` is part of the
authorisation, not a veto: the reviewer said "this value is not supported, do not
publish it", and the candidate keeps that value from the approved revision
(`candidate_basis.kept_pending_review`), so a boundary that refused while the field was
present could never be satisfied. Read-only census before the change: of 119 live
linked listings with documents, 42 passed, **37 were `approve_with_omissions`
blocked by exactly this check** (`bedrooms_*`, `size_m2_*`, `price_range`,
`currency`), 34 `needs_evidence`, 6 no decision. Rules:

1. One function owns the transformation:
   `listing_review.apply_omissions(payload, decision_payload) -> (effective,
   removed)`. Pure (deep-copies its input) and idempotent on the payload; a
   payload with no omissions is returned untouched.
2. It removes only the fields the decision names with `action: "omit"`, after
   `_canonical_field_name` (`structured.price_range` and `price_range` are one
   field), from `structured`, the payload's top level and `development`. Naming
   either bound of `bedrooms`, `size_m2` or `lot_area_m2` withholds both: a half
   range is never published. `price` and `price_range` are one fact, and a price
   whose `currency` is withheld has no denomination to publish, so the amount
   goes with it.
3. Absence propagates: `typed_facts` and `geography` are recomposed from the
   reduced payload with the same `facts.typed_facts` / `places.geography`
   builders the payload was composed with, and a derived key the recomposition
   would restore (`typed_facts.price`, `geography.neighbourhood`) is dropped. An
   omitted price therefore delivers as price-on-request with no amount; an
   omitted size pair leaves no sizes. Nothing is invented.
4. `assert_publishable` keeps its identity check against the **unmodified**
   candidate (the hash the decision is stored under), returns
   `effective_payload` and `omitted_fields`, and lets the caller write the
   effective payload. It still refuses `refuse`, an unoverridden
   `needs_evidence`, a missing decision, and a decision that names a field it
   cannot locate (unless the reviewed packet itself showed that field, e.g. a
   gate field the payload does not carry).
5. Every publication path writes the effective payload: `publish_listing` and
   the automatic chain through `complete_mcp_publication`, and the freshness
   path, which republishes an approved revision and passes the revision's own
   `review_input_hash` as the identity (`decision_input_hash`), requiring that
   the payload it holds carries nothing further the decision omits. The revision
   records `review_input_hash` and `review_omitted_fields` together.
6. `refuse` and `needs_evidence` semantics are unchanged: neither is an omission
   and neither is applied.

Measured after the change (same rebuild, read-only): **79 publishable** (the 42
unchanged, with identical hashes, plus all 37 that were blocked), 34
`needs_evidence`, 6 no decision. What a human should look at: four of the 37
withhold the price but still carry `price_per_sqm` (and `sonni` a price-history
chart), and `delivery` is withheld from the payload for 19 of them, which removes
the Delivery bullet the Wix writer builds from `development.delivery`.

**Exit:** no entrypoint can publish a refused or unapproved revision, and the
revision records which review authorized it and what the review withheld.

### 3d. Slice S9 — review the candidate that will be published

S9 status (2026-12-10, run LISTINGS-S9-2026-12-10-01): implemented; fixture and
read-only census verified. `listing_review.review_listing` builds the publishable
candidate first — `operations_service.build_mcp_generated_payload(dev_slug)`,
imported lazily inside the function to avoid the import cycle — and calls
`build_packet(dev_slug, payload=candidate)`, storing the decision under that
candidate's `input_hash`. `assert_publishable` rebuilds exactly that packet from
the payload it is asked to publish, so one review authorizes one payload. If the
candidate cannot be built the review raises `ReviewError` and writes nothing: it
fails closed and never reviews a fallback composition. The packet now carries
`candidate_basis` (`kept_pending_review`, `withheld`) and `unresolved`, and
`_render_candidate_review` renders a HELD FROM THE APPROVED REVISION section in
the prompt, so the reviewer adjudicates the values the candidate kept from the
approved revision instead of an invisible alternative. `PROMPT_VERSION` is
`listing-review-prompt-3`; `REVIEW_VERSION` stays `listing-review-1` because the
decision contract did not change.

The review worker (`scripts/run_catalog_jobs._run_listing_review`) calls
`review_listing(slug, apply_readings=True)`, so the decision and its eligible
readings commit together through `db.commit_review`; a failed reading insert
leaves neither, and a replay of a stored decision still repairs the readings with
no model call. The two remaining readers that built a packet from the fresh
composition were repointed at the same candidate: `freshness_schedule.
_review_refused` (so a stored refusal is matched against the payload that would
be published, and the pass's `refused` label agrees with the boundary) and the
`scripts/review_listing.py` preview. `review_state` still reports the latest
stored decision.

Identity rule: the decision key is `(dev_slug, input_hash, REVIEW_VERSION)`, with
`input_hash` computed over the candidate packet. Both `review_listing` and
`assert_publishable` now derive it from `build_mcp_generated_payload(dev_slug)`;
any change to the candidate — a new extraction, a corrected reading, or an
operator override that changes a fact the packet covers — changes the hash and
invalidates the decision, so publication blocks until the listing is reviewed
again. **Amended by §3f (S11):** a decision taken with `apply_readings=True` is
keyed by the candidate its *own* corrections produce, so a corrected review
authorizes the corrected candidate; a correction the review did not make still
moves the hash and blocks. A copy-only override (for example `description`) does not change the
packet and stays authorized; a draft override that changes a typed fact
(`price_range`) makes the draft's effective payload a different identity from the
candidate, so the candidate's review does not authorize it and only the audited
operator override on `publish_listing`/`publish_mcp` gets it through. That is
fail-closed and consistent with "a decision authorizes the payload it reviewed",
but it means an overridden draft cannot be authorized by a review at all while
the reviewer builds from the candidate; whether the reviewer should instead build
from the draft's effective payload is an open question for the next slice, not
something this slice decided silently.

Census (read-only sqlite backup of the live DB, `MCP_DATA_DIR` on the copy;
counts only, no model call): of the 86 linked+approved listings the candidate
built for **86/86 with 0 failures**, the review-side and boundary-side packet
hashes agreed for **86/86**, and repeated builds gave the same hash (0
mismatches). `assert_publishable` over the candidates is now `no_review` for
**86/86**. That includes the single `approve_with_omissions` decision S8 measured
as allowed: the packet now carries `candidate_basis`/`unresolved` and a new
`prompt_version`, so every decision taken before S9 is invalid for the current
identity. The blocked count moved 85→86 because the identity moved, not because
the rule changed.

S8 exposed a broken loop: the review packet is built from a *fresh* composition,
but the publishable payload is the S6 candidate (which keeps approved values for
withheld facts). Their input hashes differ, so no review can ever authorize a
candidate — measured 85 of 86 live listings blocked with `no_review`.

Rules:

1. `listing_review.review_listing` builds the candidate with
   `operations_service.build_mcp_generated_payload(dev_slug)` and passes it to
   `build_packet(dev_slug, payload=candidate)`. The decision is stored under that
   candidate's input hash, which is exactly what `assert_publishable` rebuilds.
2. If the candidate cannot be built, the review fails closed with a clear error;
   it does not fall back to a different composition.
3. The packet exposes what the candidate withheld/kept (`candidate_basis`) and the
   unresolved fields, and the prompt renders them, so the reviewer adjudicates
   the actual publishable facts rather than an invisible alternative.
4. The review worker applies the decision **and its readings atomically**
   (`apply_readings=True`), so a correction becomes part of the next candidate.
5. Bump `PROMPT_VERSION` for the packet/prompt change; do not bump
   `REVIEW_VERSION` unless the decision contract changes.
6. Tests: a candidate review's input hash equals the one `assert_publishable`
   checks; an `approve` authorizes publication of that candidate; a `refuse`
   blocks it; changing the candidate after the review changes the hash and
   blocks; a `kept_pending_review` field is visible in the packet/prompt; the
   worker applies readings atomically.

**Exit:** the review and the publication boundary speak about the same payload.
The 86 blocked listings are now reviewable; they stay blocked until reviewed or
explicitly overridden, which is the operational work that follows. This slice
reviewed none of them — that needs a model call per listing, which this run did
not make — so nothing became publishable here; what changed is that a review can
now authorize the payload a listing actually publishes.

### 3e. Slice S10 — the price a single unit states

The first live review batch failed `aak-g01` with "hard gate price_required is
not addressed by an omission of price_range". The reviewer was right: AAK G01 is
one resale unit, so it has a price, not a range, and `price_range` is genuinely
absent. Three separate defects met on that one listing:

1. **The operator's price never reaches the payload.** `developments.price_range`
   holds `MXN 2,600,000` with the provenance in `summary` ("current G01 unit sale
   price … supersedes the general 'from MXN 3,400,000' figure extracted from the
   technical-spec PDF"), and `source='manual'`. Composition only reads extracted
   price lists, so the listing publishes as price-on-request while the row states
   a price. A model cannot review a price the payload does not carry.
2. **A currency written in the text was not treated as evidence.**
   `facts._currency_source` returns the caller's `none`/`default` even when
   `parse_price_range` reports `currency_explicit` (the price string itself says
   `MXN`). `MXN 2,600,000` therefore types `currency_unknown`, and the gate turns
   that into `price_required`.
Rules:

1. `facts._currency_source`: an explicit currency token in the price text is
   `stated_in_text` evidence and is not downgraded by a caller's `none`/`default`.
   A caller's `model` or `stated_in_text` still wins. A parser default (no token)
   stays untrusted.
2. Operator price: when a development row is operator-authored (`source='manual'`)
   and carries a non-empty `price_range`, and no extracted price exists, that
   price is the listing's asking price. It is composed into
   `structured.price_range` with `currency_source='operator'` (a new
   evidence-backed source) and a `fact_evidence` entry with
   `source_kind='operator'`, `source_id=<slug>` and the row's `summary` as quote.
   An extracted price always wins; a non-manual row never contributes a price
   this way. A project-wide "from" figure is never presented as a unit range.

**Tests:** `MXN 2,600,000` with `currency_source='none'` types `stated`/MXN; a
number with no token and no evidence stays `currency_unknown`; a manual row's
price fills an otherwise empty payload with operator provenance; an extracted
price wins over the row; a non-manual row's price is ignored; an operator price
string without a currency token is not evidence; a fixture shaped like AAK G01
produces no `price_required` gate and a priced payload. **Exit:** a single-unit
resale reviews and publishes the price its operator recorded. The reviewer's
omission is no longer needed because the payload carries the price; an omission
that tries to clear a hard-gated value still blocks.

S10 status (2026-12-12, run LISTINGS-S10-2026-12-12-02): implemented and
verified. `facts._currency_source` treats an explicit token in the price text as
`stated_in_text` unless the caller supplies `model`/`stated_in_text`/`operator`;
`operator` is a new evidence-backed source. Composition uses a manual row's own
`price_range` only when no extracted price exists, records `currency_source` as
`operator` only when the string states its currency, and appends an operator
`fact_evidence` entry (quote is the row summary). AAK G01's candidate carries
`MXN 2,600,000` / `operator` and `validate_mcp_payload` returns no
`price_required`. Tests: 4 catalog cases, 2 price-typing cases, 1 operations
fixture; full isolated suite green. `aak-g01` is retried after the batch.

### 3f. Slice S11 — an approval authorizes its own corrections

S9 made the review and the boundary build the same packet, but the review then
*wrote* the corrections it had just approved. `review_listing(apply_readings=True)`
inserts the settled readings through `db.commit_review`, and the next
`build_mcp_generated_payload` composes them. The decision stayed keyed to the
pre-correction packet, so the payload the boundary asserted afterwards had a
different `input_hash`: approving a listing with a correction could never
authorize the payload that correction produced. Census (read-only, counts only):
of 112 linked+approved listings, 98 completed reviews had no decision row for the
rebuilt candidate (64 `approve_with_omissions`, 34 `needs_evidence`, 2 `approve`)
and 5 passed.

**Cause, field by field.** `listing_review.build_packet` fingerprints
`unresolved`, `typed_facts`, `candidate_basis`, `gates` and the settled readings
that entered the candidate (`applied_readings`), all derived from the resolved
facts (`_apply_fact_readings` → `facts.resolve_facts`). A correction to a
readable field removes that field from `unresolved` (measured: correcting
`bathrooms` to 3 removed `bathrooms` from the packet's unresolved list and moved
the hash); a size or lot correction also changes `typed_facts.areas`, and either
can change `candidate_basis.changed`/`kept_pending_review` and the gates.
Reproduced in `test_a_correction_moves_the_identity_and_the_review_authorizes_it`
(red before this slice: `assert_publishable` raised "no listing review decision
exists for the current input").

`applied_readings` is new in this slice and is load-bearing: `bathrooms`,
`bedrooms` and `garage_spaces` are readable fields but not typed facts, so once a
review settles one it disappears from `unresolved` and nothing else in the packet
names the value. Measured with the value left out: an operator reading that
changed the candidate's `bathrooms` from 3 to 9 kept the same `input_hash` and
`assert_publishable` allowed it — the approval would have authorized a value no
review verified. `PROMPT_VERSION` is `listing-review-prompt-4` for the packet
change; `REVIEW_VERSION` stays `listing-review-1` because the decision contract
did not change. Decisions taken against the prompt-3 packet are invalid for the
new identity and must be reviewed again.

Rules:

1. The decision an `apply_readings` commit stores is keyed by the candidate its
   own corrections produce. `db.commit_review(record, readings, *,
   source_documents=None, expected_input_hash=None, authorized_input_hash=None)`:
   with both supplied it writes the readings, then calls `authorized_input_hash()`
   **inside the same transaction** and stores the decision under the hash it
   returns. `listing_review._corrected_candidate_hash` supplies it and measures
   the corrected candidate with `operations_service.build_mcp_generated_payload`
   plus `listing_review.build_packet` — the same candidate builder, packet and
   single `facts.resolve_facts` the review and the boundary already use. There is
   no second resolution path and no simulated composition.
2. Before the readings are written, the commit rebuilds the candidate and
   requires it to still hash to `expected_input_hash`; a candidate that moved
   after the review is refused with `db.ReviewConflict` and nothing is stored
   (decision or reading). An approval therefore never authorizes a candidate it
   did not review plus its own corrections.
3. The stored payload records both identities: `review_input_hash` (the candidate
   the model read, also the packet's own `input_hash`) and `authorized_input_hash`
   (the corrected candidate). When the corrections do not change the packet — a
   typology-scope reading, or a correction equal to the current value — the two
   hashes are equal and the S9 identity is stored unchanged.
4. The boundary identity is unchanged. `assert_publishable` still rebuilds the
   packet for the **unmodified** candidate and looks up `(dev_slug, input_hash,
   REVIEW_VERSION)` exactly. No slug-only match, no "latest decision", no skipped
   hash check, no new override. A later extraction, a changed source document, a
   different review version, a later reading for a field the review settled, or
   any other unreviewed change still moves the hash and blocks.
   What changed is what the approval *authorises*: the review authorises a
   payload, and an omission is applied to it. `assert_publishable` returns the
   effective payload (`listing_review.apply_omissions`, §3c rule 5) and every
   publication path writes that, so an `omit` is never a veto the candidate can
   fail to satisfy. The revision records `review_omitted_fields` beside
   `review_input_hash`, and the freshness path re-checks the approved payload
   under the revision's recorded identity rather than a fresh hash of the
   reduced payload.
5. The packet carries `applied_readings` — the settled readings that entered the
   candidate (field, value, source, quote, reading version). It is the only part
   of the identity that covers a readable count, so removing it reopens the case
   above.
6. The packet is evidence only (§3g-bis). No value in it may be stamped, defaulted
   or ordered by the build clock or by the process's hash seed: two builds of the
   same evidence, in any process, must produce one hash. A stored decision
   authorizes its listing only because of that.

**Tests:** `CorrectionAuthorizationTest` in `tests/test_listing_review.py`
(census case; the corrected value is inside the identity; a non-moving correction
keeps one identity; replay reuses the decision with no model call and one
reading; an unreviewed field change, a later reading for the corrected field, a
changed source document, a different review version, a refusal and an
unoverridden `needs_evidence` still block; a candidate that moves during the
review is refused with nothing written) and in
`tests/test_publication_review_boundary.py` (a corrected listing publishes and
records the corrected hash; an unreviewed change afterwards blocks the operator
publish and creates no revision).

**Exit:** approving review N authorizes the candidate review N's corrections
produce, and nothing else. A review is no longer required twice for one
correction.

### 3g. Slice S11b — price is a typed fact about a named subject

The pipeline could not answer *whose* price it was publishing. Read-only audit of
the 147 linked listings (2026-12-12): 97 carried a price — 24 with a `from`
qualifier, 71 ranges, 2 exact — and **none** carried the shape as data. Every
layer re-parsed the display string and each lost a different part.

Measured consequences on live items:

- `acacia`: resolved `from 3,626,405 MXN`; the item held `priceFrom 182960`, no
  `priceTo`, and the page printed `$182,960 USD` — a starting price presented as
  an exact asking price. Same for the other 23.
- `aak-g01`: one resale unit with an operator-confirmed `MXN 2,600,000`; the item
  held `priceFrom 148800 / currency USD` while its Spanish copy quoted
  `MXN 2,600,000` — one page, two currencies.
- The catalogue had no field stating whether a row sells a development or a
  single unit, so a unit could inherit its project's "from" price and a
  development could inherit a unit's exact one.

Cause: `_build_structured` chose a price by document type (`price_list` →
`availability_map` → brochure → operator) with no notion of subject, and every
consumer (`wix_service`, `wix_content`, `wix_translation`, the site) re-derived
shape and currency from the string.

Rules:

1. One typed fact per listing: `structured.price` is
   `{amount_min, amount_max, currency, shape, subject_kind, observed_at,
   evidence}`. `structured.price_range` is its rendering (`facts.price_display`)
   and is never computed independently; `facts.structured_price` types a legacy
   payload once, through the same builder.
2. `shape` ∈ `exact | from | range | on_request | unknown` is derived once, in
   `facts.price_shape`, from the amount text and the number of distinct amounts.
   Consumers never re-parse the string to learn it.
3. Listing subject identity is a row fact: `subject_kind`
   (`development | unit`), `parent_slug`, `unit_code`, derived where provable and
   operator-overridable. It is identity, not configuration: no env var, flag or
   tenant key.
4. Admissibility precedes precedence. A price observation whose `scope` cannot
   describe the subject is rejected with `subject_scope_mismatch`; source rank
   only orders *admissible* facts (`price_list` < `availability_map` < brochure <
   `technical_specs` < operator). An operator price on a unit row is evidence
   about that unit and is not overridden by a project-level figure.
5. A unit whose source states only a project price resolves `on_request` with the
   reason "the source publishes the project price and no price for this unit" —
   a fact about the source, not a pipeline warning.
6. Delivery is a projection of the fact: `exact` → `priceFrom`; `from` →
   `priceFrom` + a qualifier in both languages; `range` → `priceFrom`+`priceTo`;
   `on_request` → no amount + reason. `priceShape` carries the shape to the
   consumer. `priceNote` is generated from the delivered amounts, so it cannot
   disagree with them.
7. A unit keeps its stated currency (`MXN 2,600,000` stays MXN); a development
   keeps the house USD convention. Prose follows the delivered currency for both
   — `wix_content.listed_price_display` and `wix_translation._currency_mentions`
   replace the unconditional MXN→USD rewrite for a unit.
8. Freshness ages the typed fact. Expired withdraws amount and shape together;
   stale keeps the amount with the dated notice.

Migration: three nullable columns on `developments` plus a NULL-only backfill
(`db.backfill_subject_identity`); live census `development 775 / unit 1`. Verify
with `db.subject_identity_census()`; down with `db.clear_subject_identity`.

**Tests:** `TypedPriceSubjectTest` (`test_catalog`), shape/scope and
`resolve_price` cases in `test_facts`, delivery shapes in
`test_wix_listings_fields`, identity in `test_subject_identity`, prose currency in
`test_wix_content` / `test_wix_translation`; `tests/test_ensure_wix_listing_fields`
covers the `priceShape` field provisioning.

**Exit:** the page for `aak-g01` states `MXN 2,600,000`, exact, unit, with the
project price recorded as rejected; `acacia` states `From …` in both languages;
no consumer infers a shape.

### 3g-bis. Amendment (2026-12-13) — a fact never carries build time; the review identity is evidence only

§3f made an approval authorize its own corrections, and §3g made the price a
typed fact. Both depend on one property neither had: **the packet must be a
function of the evidence alone.** It was not. Measured on the live catalogue:

- `adhonai` and `casa-kaa` produced a different `typed_facts.price.observed_at` —
  microseconds apart — on two consecutive builds of unchanged evidence, and
  therefore a different `listing_review.build_packet(...)["input_hash"]`.
  `db.commit_review(..., expected_input_hash=...)` refused with `ReviewConflict:
  the reviewed candidate changed before its corrections could be committed`,
  forever. Six live listings were blocked this way: `adhonai`, `aldea-muk`,
  `bakaba`, `casa-kaa`, `galia`, `sonni`.
- `aak-g01` produced five distinct review hashes across `PYTHONHASHSEED` 0–25 for
  the same evidence; its stored prompt-4 decision reproduced under three seeds
  and not under the others. A stored approval therefore authorized its listing
  only by luck of the seed of the process that later asserted the boundary.

Four separate paths put a non-evidence value into the identity:

1. **The fact constructors stamped the clock.** `facts.PriceFact` and
   `facts.AreaFact` defaulted `observed_at` to `_now()`, and
   `build_price_fact`, `build_area_fact`, `typed_facts` and `delivery_fact`
   defaulted to `now()`/`today()` when no evidence date was supplied.
2. **The candidate re-typed a held price with the clock.** When
   `catalog.build_candidate_payload` keeps the approved revision's `price_range`
   (a currency held for review, or a fresh composition that lost the price), it
   also keeps the typed fact. A legacy approved revision has no `structured.price`
   to keep, so the retained string was re-typed through `facts.structured_price`
   with no date — a fresh stamp on every build — and `_build_structured`'s
   `price_range` display then differed from its typed fact on the next read.
3. **A set made the output order hash-seeded.** `facts.RESOLVED_FIELDS` was a
   `set`. `facts.resolve_facts` emits `unresolved` and `applied_readings` in its
   iteration order, so both lists reordered per process.
4. **An operator price was dated by the row's write time.** Its
   `fact_evidence.observed_at` was `developments.updated_at`, which any job that
   touches the row refreshes.

Rules:

1. **A fact's date is evidence, never build time.** No fact constructor, typed
   view or delivery projection defaults a date to `now()`. `observed_at` stays
   optional; a fact with no evidence date carries none, and `as_dict()` keeps
   carrying it when it is known. `delivery_fact` only calls a plan past against
   the payload's evidence date — with none, it makes no claim.
2. **A retained value is typed from its evidence date.** The candidate builder
   dates the kept `price_range` by the approved revision's evidence date (else
   the composing payload's), through the same `facts.structured_price` builder.
   A legacy approved revision with no `structured.price` therefore produces the
   same typed fact on every build.
3. **Order is fixed, not seeded.** `RESOLVED_FIELDS` is an ordered tuple and
   `READABLE_FIELDS` a frozenset of it. The sequence is the one the catalogue's
   approved prompt-4 decisions were taken under, so enforcing determinism did not
   re-key them; it has no other meaning, and *reordering it re-keys every stored
   decision* (append, never reorder).
4. **A row's write time is not evidence.** An operator price observation is
   dated by `last_verified`, else `created_at`, never `updated_at`.
5. **Backstop, not substitute.** Nothing in `listing_review.input_hash` filters a
   field to keep the check passing: the values above were removed at their source,
   and an operator override enters the packet as evidence only (value, source
   label, quote, actor — never its row's write times). The packet still carries no
   build timestamp, and a real change — document content hash, extraction,
   reading, override, gate, `PROMPT_VERSION`, place vocabulary — still moves the
   hash. `db.commit_review`'s `expected_input_hash` check, `assert_publishable` and
   the refusal semantics are unchanged.

Measured effect: 111 prompt-4 decisions; rebuilding every candidate and calling
`operations_service.assert_publishable` finds the stored decision for 107 of them
(4 identities moved: three — `waye`, `polo-5ta`, `singular-dream` — were taken
under a different hash seed and cannot be reproduced by any single fixed order,
and `ikebana-boulevard-luxury-villa` carried the row's `updated_at`; all four need
one re-review). Before the change, the same rebuild matched between 0 and 6 of 111
depending on the process's hash seed — 0 in this one, 6 in the one that happened
to share the review's seed. Of the 107 that now match, 42 pass the whole boundary;
the other 65 are stopped by their own decision content (`needs_evidence`, or an
`approve_with_omissions` field the payload still carries), not by identity. The
six blocked listings were re-reviewed and committed; their decisions are now found
by identity, and what still stops them is that same omission check — the reviewer
omitted a field the candidate keeps from the approved revision (`price_range`,
`size_m2_min/max`, `bedrooms_*`), a §3a/§3f content question that identity was
masking.

**Tests:** `tests/test_facts.py` (`FactDateTest`: a price/area/typed view with no
evidence date carries none; a payload's own date is used when present;
`ResolutionOrderTest`: the field order is fixed and two hash seeds produce the
same lists), `tests/test_listing_review.py` (`HeldPriceIdentityTest`: three
builds of a held price with no typed fact give one hash; the held price is dated
by the document; a changed document md5, reading, override and prompt version each
move the hash), `tests/test_extraction_versions.py` (the candidate re-types a
legacy held price from evidence and is reproducible) and `tests/test_catalog.py`
(an operator price is dated by the row's verification/creation, not its write
time). All red before the change.

**Exit:** a stored decision authorizes the same evidence in any process, and a
listing whose price is held for review can be reviewed and commit.

### 3h. Slice S12 — the chain closes itself

S9 and S11 make a decision authorize the right candidate, but nothing connected
the stages: `queue_automatic_listing_update` caught a missing decision, logged a
warning and stopped; a completed `listing_review` job recorded its decision and
returned. A source change therefore could not reach the website without two
operator steps, which is the conditional behaviour the owner rejects.

Rules:

1. A missing decision is a missing pipeline step: the automatic update queues the
   durable `listing_review` job and returns `review_queued`. One review per
   review input hash (`automatic-listing-review:<dev>:<input_hash>`); a
   queued/running job for the development wins.
2. An approving review (`approve`, `approve_with_omissions`) re-drives the
   automatic update for a development that already has a live consumer item, and
   the resulting revision dispatches the delivery job. `needs_evidence` and
   `refuse` never publish: they record a durable block carrying the reviewer's
   reason and the exact fields at issue, and are never overridden.
3. First publication is unchanged: `first_publish_required` for a development
   with no live item. A source change never creates one.
4. If a review already ran for this candidate and the update is still blocked,
   the second attempt records the block (`repeated=True`) instead of queueing
   another review. No loop.
5. Atlas obligations stay `blocked` (no adapter); a successful review does not
   mark them delivered.

**Tests:** `tests/test_automatic_chain.py` (13 cases: queue-once, active job wins,
repeat block, approval re-drives delivery, corrected candidate delivers its own
result, first-publication gate, needs_evidence/refuse recorded and not
overridden, Atlas blocked).

**Exit:** a source change reaches a reviewed revision and a verified consumer
write with no operator action unless the source evidence itself is insufficient.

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
