# Listing pipeline contract validation — independent (S4) — 2026-12-10

Run: `LISTINGS-S4-2026-12-10-01`. Validator: an independent agent (DeepSeek V4.1
Flash), working on branch `p4-city-guides-editorial`, tree
`/srv/content-platform`, cwd `/srv/content-platform/mcp`.

This report validates the repair specified in
[`listing-pipeline-contract-repair.md`](listing-pipeline-contract-repair.md) against
[`listing-pipeline-progression-audit-2026-12-10.md`](listing-pipeline-progression-audit-2026-12-10.md).
It is a source-code + synthetic-fixture validation in isolated temporary SQLite
databases. No live catalogue was written, no model/provider was called (the
reviewer's `complete` was stubbed), no worker was restarted, nothing was
committed, pushed or published. The live catalogue was read once through an
out-of-repo SQLite online backup (Part C).

## Verdict

> **Post-S5 update (S4B, see §10–§16): all defects D1–D5 are closed and no new
> defect was found; the full suite is 1270/0/0/0. The paragraphs below are the
> original S4 verdict and are kept for the record. The current verdict is in
> §10: "complete (S1–S3 + S5)" is honest for the code contract; Atlas and a
> catalogue-wide rerun are still not authorized.**

**S1–S3 pass their audit counterexamples and both test suites; the delivery
chain (INV-9/INV-10) is proven end-to-end. The review-evidence surface is
fail-open in three places and one narrow normalization case, so the review
contract is NOT fully closed and "complete" may not be claimed.**

Concretely:

- All 18 supplied counterexamples (A1–A18) now fail closed as specified.
- Full suite in isolated storage with outbound sockets denied: **1259 run, 0
  failures, 0 errors, 0 skipped**.
- Focused suites: `test_facts` 46, `test_catalog` 17, `test_fact_readings` 36,
  `test_listing_review` 51, `test_publication_deliveries` 10 — all green.
- One synthetic end-to-end proof (source → review fixture → commit → publish →
  forced Wix failure → replay → verified) passes with the obligation at
  `verified` and `applied_revision` equal to the pinned revision, and the
  adapter receiving exactly that revision's payload.
- **Defects D1–D3 (fail-open) below are real and reproducible**: an invented
  visual locator is accepted and written as a settled reading; an `areas`
  correction whose value is not in its quote is accepted and written; and the
  identity-field guard is bypassable with a `structured.` prefix. These do not
  break the ten numbered invariants' happy paths, but they leave the
  "a correction proves itself with a quote/locator" claim **unproven** and
  weaken INV-1's evidence binding.
- **Not authorized / not done:** no Atlas adapter (INV: `atlas` stays `blocked`),
  no live catalogue run, no live correction applied. See the last section.

## 1. Invariant results

| ID | Result | Proof (test or validation script) |
| --- | --- | --- |
| INV-1 comparison identity explicit; no filename/quote regex decides scope | **Pass, with unenforced evidence sub-cases** | `test_facts.ComparisonTest.test_an_unprovable_scope_is_unresolved_not_a_range`, `test_parking_and_interior_are_not_one_area_range`; `test_facts.ResolverTest`; script A2/A3/A5/A10, E-i. **Gaps:** D1 (invented locator), D3 (`structured.` prefix bypass) |
| INV-2 development-scope disagreement → conflict; proven range → range; unprovable → scope_unknown | **Pass** | `test_facts.ComparisonTest.test_size_observations_are_a_range_not_a_conflict`, `test_an_unprovable_scope_is_unresolved_not_a_range`; `test_facts.ResolverTest.test_two_development_measurements_that_disagree_are_unresolved`; script A1–A5 |
| INV-3 one resolved view supplies every projection | **Pass** | `test_catalog.ResolvedSizeProjectionTest.test_top_level_size_is_the_resolved_view_never_the_sampled_range`; `test_fact_readings.ApplyTest.test_a_development_reading_overrides_the_composed_field`; script A8, A9 |
| INV-4 unresolved withheld; inverted range withheld | **Pass** | `test_facts.ResolverTest.test_an_inverted_range_withholds_both_bounds`, `test_two_development_measurements_that_disagree_are_unresolved`; script A6 |
| INV-5 reading written only if its evidence snapshot was reviewed; stale/absent rejected | **Pass** | `test_fact_readings.ReviewCommitTest.test_a_review_hash_must_match_the_current_document`, `test_a_review_reading_needs_its_snapshot_identity`; script A10, E-vi |
| INV-6 one transaction over one candidate; competing candidate rejected | **Pass** | `test_fact_readings.ReviewCommitTest.test_same_input_hash_with_a_divergent_payload_is_a_review_conflict`, `test_concurrent_commits_leave_one_active_validated_pair`; script A12, E-v |
| INV-7 replay never resurrects an older reading; replay repairs without a model call | **Pass** | `test_fact_readings.ReviewCommitTest.test_a_replay_of_a_superseded_reading_does_not_reactivate_it`; `test_listing_review.ApplyReadingsTest.test_replay_repairs_missing_readings_without_a_model_call`; script A11, A14, E2E |
| INV-8 operator overrides win, are marked, never silently replaced | **Pass** | `test_facts.ResolverTest.test_operator_beats_reading_beats_extraction`; `test_fact_readings.ReadingCurrencyTest.test_an_operator_override_beats_an_ai_reading`; script A9 |
| INV-9 publication creates durable delivery obligations in the same transaction; replay ensures missing ones | **Pass** | `test_publication_deliveries.ObligationCreationTest.test_a_revision_and_its_obligations_are_one_transaction`, `test_replay_repairs_a_missing_obligation_and_job`; script A14, A15, E2E |
| INV-10 delivery pinned to the exact revision; applied revision reported; no receipt without a successful remote readback | **Pass** | `test_publication_deliveries.PinnedDeliveryTest.test_the_adapter_receives_exactly_the_pinned_revision_payload`, `test_a_delivery_marks_verified_only_after_the_adapter_readback`, `test_a_draft_item_is_failed_not_verified`; `FailedDeliveryTest`; script A16, A17, E2E |

Caveat carried from the spec and confirmed in code: the adapter's "receipt" is
its own `status`/`item_id`/`published` result (it re-reads the item and raises on
a field mismatch). There is no separate field-level receipt object; this is
documented in the spec §3.3, not a hidden second verifier.

## 2. Part A — counterexample reproduction

Script: `/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/repro_a.py`
(isolated temp DB per DB case; sockets denied; no model call). Result:
**18/18 fail closed as expected.**

| # | Case | Observed |
| --- | --- | --- |
| A1 | two development-scope sizes 70 and 31 | `conflict`, resolved `None` (never a range) |
| A2 | two explicit distinct subjects | `range`, resolved min/max 31/95 |
| A3 | same 1-bedroom plan, contradictory areas | `conflict`, resolved `None` |
| A4 | parking vs interior | `conflict`, resolved `None` |
| A5 | unknown scope (two docs) | `scope_unknown`, resolved `None` |
| A6 | 150 min / 130 max | both `None`, reason `inverted_range`; `validate_resolved_set` errors |
| A7 | `$ 2,600,000` currency provenance | `default` → `currency_unknown`; `stated_in_text` → `stated` |
| A8 | doc 70–130 + sampled 31–59 | top-level size = resolved view = `(None, None)`, never 31 |
| A9 | override → reading → extraction | 55 (operator), 60 (reading), 70 (extracted) |
| A10 | reviewed against hash `old`, document `new` | rejected `source document content changed`; prior active 20 survives; no decision |
| A11 | replay a superseded review | returns the old row (`superseded`); active stays 21 |
| A12 | same input hash, divergent payload | `ReviewConflict`; stored payload unchanged; no readings |
| A13 | older `evidence_as_of` | `superseded_by_newer`; active stays 20; one row |
| A14 | publication replay repairs a missing obligation | obligation recreated `pending`; one job `delivery:1:wix` |
| A15 | older revision's obligation | `superseded`; zero jobs enqueued |
| A16 | failed / draft Wix write | `failed`, never `verified`; draft has `applied_revision` set but no `verified_at`; no receipt |
| A17 | adapter payload | `payload_override` == revision payload (`marker=revision-N`), `payload_approved=True`, pinned item |
| A18 | `atlas` | `blocked`, reason `no Atlas consumer adapter configured`, no `applied_revision`, no receipt row |

## 3. Part B — test suites (isolated, sockets denied)

The CWD `tests/` has no `__init__.py`, and `tests/conftest.py` is a pytest
fixture file, so `unittest` does not load it. The harness reproduces the
isolation it provides: it sets `MCP_DATA_DIR`/`MCP_STORAGE_DIR`/`MCP_LOGS_DIR`
to a fresh temp root **before** importing `mcp_server.config`, asserts
`config.CATALOG_DB` is under that root, denies non-loopback sockets, calls
`db.init_db()`, then discovers.

Full suite:

```
cd /home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635
/REAIupdate/reai-venv/bin/python runner_full.py
```

Observed: `Ran 1259 tests`, `[iso] RUN=1259 FAIL=0 ERROR=0 SKIP=0` → `OK`.
(assert printed: `config.CATALOG_DB … (under temp root: OK)`.)

Focused:

```
/REAIupdate/reai-venv/bin/python runner_focused.py test_facts
/REAIupdate/reai-venv/bin/python runner_focused.py test_catalog
/REAIupdate/reai-venv/bin/python runner_focused.py test_fact_readings
/REAIupdate/reai-venv/bin/python runner_focused.py test_listing_review
/REAIupdate/reai-venv/bin/python runner_focused.py test_publication_deliveries
```

| module | RUN | FAIL | ERROR | SKIP |
| --- | --- | --- | --- | --- |
| test_facts | 46 | 0 | 0 | 0 |
| test_catalog | 17 | 0 | 0 | 0 |
| test_fact_readings | 36 | 0 | 0 | 0 |
| test_listing_review | 51 | 0 | 0 | 0 |
| test_publication_deliveries | 10 | 0 | 0 | 0 |

## 4. Part C — read-only catalogue census

Script: `/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/census.py`,
backup directory `/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/census/`.

Method: a SQLite online backup of the live catalog was taken to
`pristine-mcp_catalog.db` (outside the repo), checksummed, then copied to
`working-mcp_catalog.db`; all reads ran against the working copy with
`config.CATALOG_DB` pointed there. For every development with a succeeded `mcp`
publication revision, the published `structured` values were compared with what
`catalog.build_payload(dev, include_published=False)` now produces from the
development's live observations (its `structured` is the resolver's output).
Aggregate counts only; no slugs, document text or private values.

- Developments with an approved MCP publication: **300** (processed 300, errors 0).
- Pristine backup sha256: `77ffa1d14fc4c9f81e3f90a7867fc26ab8fe85942fcad9b8152e951dba8b3a37`
  (size 494,784,512 bytes).
- **Caveat:** the live catalog is an actively written WAL database. Two backups
  taken minutes apart differed in checksum, so this is a point-in-time snapshot.
  The "change/withhold" deltas also conflate the new resolver with ordinary
  source drift since each listing was published; they are not purely the
  resolver's effect.

Per-field (each development counted once; `keep_none` = absent both then and now):

| field | keep | change | withhold (now None) | newly available | keep_none |
| --- | --- | --- | --- | --- | --- |
| size_m2_min | 130 | 15 | 82 | 49 | 24 |
| size_m2_max | 134 | 11 | 82 | 49 | 24 |
| lot_area_m2_min | 27 | 1 | 15 | 7 | 250 |
| lot_area_m2_max | 28 | 0 | 15 | 7 | 250 |
| bedrooms_min | 99 | 8 | 146 | 15 | 32 |
| bedrooms_max | 97 | 10 | 146 | 15 | 32 |
| bathrooms | 74 | 4 | 26 | 12 | 184 |
| garage_spaces | 5 | 0 | 1 | 2 | 292 |

Unresolved classification (resolver output):

| metric | count |
| --- | --- |
| developments with ≥1 `conflict` | 124 |
| developments with ≥1 `scope_unknown` | 81 |
| developments with ≥1 non-`no_observation` unresolved | 190 |
| `conflict` unresolved instances | 234 |
| `scope_unknown` unresolved instances | 175 |
| `unresolved` (`no_observation`) instances | 1272 |

Currency provenance (now computed): `model` 281, `none` 15, `default` 4,
`stated_in_text` 0, absent 0.

Reading: the resolver would **withhold size for ~82 of 300 published listings
and bedrooms for ~146**, while also surfacing size for 49 that currently publish
none and changing 11–15 sizes/bedrooms. That is a large consumer-visible delta
and is the main reason a catalogue-wide rerun must not proceed without
authorization and a per-listing review (see §8).

## 5. Part D — synthetic end-to-end proof

Script: `/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/e2e.py`.
Real DB state (development, verified mapping, healthy scan, brochure with a real
quote, 6 gallery images, extraction, live Wix link); the reviewer's model was
stubbed; no network.

State at each step (observed):

```
[D1] state built: gallery=6, size=(100.0,100.0), gates=[location_optional], hard=[]
[D2] review: decision=approve, reused=False, input_hash=f4323cddc2ff
[D3] committed readings: {'size_m2_max:development': 118, 'size_m2_min:development': 118}
[D4] published revision=1, wix_delivery=pending, wix_dispatch=queued, wix_job_id=1, atlas=blocked
[D5] delivery failed as forced: WixSyncError: forced e2e failure
[D6] obligation after failure: state=failed, applied=None, verified_at=None, error=forced e2e failure
[D7] replay: already_published=True, wix_status=queued, new_job_id=2
[D8] obligation after replay delivery: state=verified, applied_revision=1, verified_at=True
[D9] adapter got marker='revision-N', payload_approved=True, expected_item=item-1
[D] end-to-end verified with applied_revision=1: PASS
```

The extraction claimed 100 m²; the reviewed reading (quote "built area of 118
m2") corrected it to 118 and the published revision reflects the resolved 118.

## 6. Part E — adversarial probes

Script: `/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/adversarial.py`.

| probe | result |
| --- | --- |
| (i) quote from document B named as document A | **rejected** — "the quote does not occur in the named document" |
| (ii.a) a wrong number in the quote | **rejected** |
| (ii.b) `"70.5 m2"` matched against a document that says `"70 5 m2"` | **accepted (gap D4)** — punctuation-insensitive normalization equates a decimal point with a space |
| (iii) invented visual locator `{page: 99, crop_hash: "deadbeef"}` with no rendered artifact | **accepted (defect D1)** — no artifact check; 2 readings written |
| (iv) `structured.currency` with action `correct` | **accepted as `correct` (defect D3)**; plain `currency` correctly rejected; no reading written |
| (v) two concurrent commits, different values | **one valid active pair** (150/200); no errors |
| (vi) commit whose reading snapshot is stale | **rejected** — "source document content changed"; prior active survives |
| (vii) `areas` correction value 99 quoted "the unit is 50 m2" | **accepted (defect D2)** — 2 readings written with the wrong value |

## 7. Defects found (minimal reproduction + file/line)

### D1 — An invented visual locator is accepted and written as a settled reading

- Where: `mcp_server/listing_review.py:507-509`
  (`_validate_evidence`: a locator only has to be non-empty; nothing checks that
  a rendered artifact/page/crop exists).
- Repro: Part E probe (iii). `areas` correction with
  `evidence={"document":"img-1","locator":{"page":99,"crop_hash":"deadbeef"}}`
  and no quote validates; `readings_from_decision` then writes
  `size_m2_min`/`size_m2_max`.
- Effect: a fabricated locator becomes the evidence for a committed reading.
  The module docstring promises "a visual locator (page/crop hash) for an
  image-only fact"; that fact is not verified. Should be reported as **fail** for
  the review-evidence claim and a follow-up defect.

### D2 — An `areas` correction's value need not appear in its own quote

- Where: `mcp_server/listing_review.py:571-587`. The containment check
  (`the quote does not contain the corrected value`) runs only when the value is
  an `int`/`float` (line 576); the `areas` form is a dict and skips it.
- Repro: Part E probe (vii). `areas` value `{min:99, max:99}` with quote
  `"the unit is 50 m2"` validates and writes two readings of 99.
- Effect: the numeric proof that scalar corrections get is bypassed by using the
  `areas` shape. The correction can commit a value the quote does not support.

### D3 — The identity-field guard is bypassable with a `structured.` prefix

- Where: `mcp_server/listing_review.py:566-570` checks
  `name in IDENTITY_FIELDS` on the raw name, but
  `listing_review.py:885-886` strips a `structured.` prefix later.
- Repro: Part E probe (iv). `{"name":"structured.currency","action":"correct",
  ...}` is accepted; plain `{"name":"currency","action":"correct"}` is rejected.
- Effect: a `correct` action on an identity field (`structured.currency`,
  `structured.city`, …) is recorded instead of the required
  `propose_correction`. No reading is written today (the stripped name is not a
  readable field), so no published value changes through this path, but the guard
  is inconsistent and the stored decision carries a rule-violating action.

### D4 — Quote normalization equates a decimal point with a space (narrow)

- Where: `mcp_server/listing_review.py:435-445` (`_normalize_quote` reduces any
  non-alphanumeric run to a single space).
- Repro: Part E probe (ii.b). Quote `"70.5 m2"` matches a document containing
  `"70 5 m2"`.
- Effect: a quote that is not literally in the document can be accepted when the
  document happens to contain the split form. Narrow (the document must contain
  the two tokens separated), but it is a false-acceptance path for the
  quote-is-evidence rule. Low severity.

### D5 — A lone un-scoped observation resolves as `equivalent`

- Where: `mcp_server/facts.py:714-719` (`_classify_conflict` returns `equivalent`
  when `len(values) <= 1`, before scope is considered).
- Repro: `facts.resolve_facts({"fact_evidence":[{"field":"size_m2_min","value":70,
  "source_document":"brochure.pdf"},{"field":"size_m2_max","value":70,
  "source_document":"brochure.pdf"}]})` resolves 70/70 with provenance kind
  `extracted`, i.e. no proven scope.
- Effect: by design there is nothing to compare for a single value, so this may
  be intended, but it is a documented deviation from a strict reading of
  "unknown scope → `scope_unknown`, resolved None". The two-observation case
  (A5) is correct.

Note: the validator's own harness initially tripped on `normalize_conflicts`
argument shape and on duplicate keyword arguments; those were harness bugs and
are not defects in production code.

## 8. Not done / needs authorization

- **Atlas delivery.** No Atlas consumer adapter exists. `atlas` is created
  `blocked` with reason `no Atlas consumer adapter configured` and never gets a
  receipt (A18). Implementing one is out of scope and needs authorization.
- **Live corrections.** No live catalogue correction was applied; no review
  decision was committed to the live DB; the live DB was only read (backup).
- **Catalogue-wide rerun / republish.** Not performed. The census (§4) shows the
  resolver would withhold sizable currently-published facts; a catalogue-wide
  rerun must be authorized separately and gated on a per-listing review, not run
  off this validation.
- **Live Wix delivery.** No Wix write was made; the end-to-end delivery used a
  mocked `sync_development`.
- **Defects D1–D3 (and D4/D5) are unfixed** by design: the validator does not
  edit production code or tests. They are handed back to the implementer.

## 9. Exact commands

```
# isolate + full suite
cd /home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635
/REAIupdate/reai-venv/bin/python runner_full.py

# focused suites
/REAIupdate/reai-venv/bin/python runner_focused.py test_facts
/REAIupdate/reai-venv/bin/python runner_focused.py test_catalog
/REAIupdate/reai-venv/bin/python runner_focused.py test_fact_readings
/REAIupdate/reai-venv/bin/python runner_focused.py test_listing_review
/REAIupdate/reai-venv/bin/python runner_focused.py test_publication_deliveries

# parts
/REAIupdate/reai-venv/bin/python repro_a.py
/REAIupdate/reai-venv/bin/python adversarial.py
/REAIupdate/reai-venv/bin/python e2e.py
CENSUS_DIR=/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/census \
  /REAIupdate/reai-venv/bin/python census.py

# live DB read only (backup is inside census.py)
ls -la /srv/content-platform/mcp/data/mcp_catalog.db
```

Artifacts: `repro_a.py`, `adversarial.py`, `e2e.py`, `census.py`,
`runner_full.py`, `runner_focused.py`, `census/census.json`,
`census/pristine-mcp_catalog.db`, `census/working-mcp_catalog.db` — all under
`/home/admin/.cache/opencode-tmp/opencode/validation-20261210-113635/`, outside
the repository.

---

# Post-S5 re-validation (S4B), 2026-12-10

Run `LISTINGS-S4B-2026-12-10-01`. Re-validation against the S5 fix commit on
branch `p4-city-guides-editorial`, same hard rules (no production/test edits, no
model calls, no live catalogue writes, no commit/push). All artifacts in
`/home/admin/.cache/opencode-tmp/opencode/validation-s4b-20261210-115126/`.

## 10. Verdict after S5

**All four fail-open defects (D1–D4) and the D5 design deviation are closed, and
I found no new defect. S1–S3 plus S5 are now independently re-validated. Atlas
remains a blocked gate and no live correction or catalogue-wide rerun has been
done, so "complete (S1–S3 + S5)" is an honest claim for the code contract, but
NOT a green light to publish the catalogue.**

## 11. Post-S5 invariant table

| ID | Result (post-S5) | Proof |
| --- | --- | --- |
| INV-1 identity explicit, evidence-bound | **Pass** (D1/D3/D4 closed) | `test_listing_review` identity/evidence tests; S4B probes (i)(iii)(iv), cross-doc |
| INV-2 dev-scope conflict / proven range / unprovable scope_unknown | **Pass** (D5 closed) | `test_facts`; S4B probe (v); A1–A5 |
| INV-3 one resolved view | **Pass** | `test_catalog.ResolvedSizeProjectionTest`; S4B A8/A9 |
| INV-4 unresolved withheld; inverted withheld | **Pass** | S4B A6; S4B probe (v) |
| INV-5 snapshot-bound reading; stale rejected | **Pass** | S4B A10, (vi) |
| INV-6 one transaction / competing rejected | **Pass** | S4B A12, E-v |
| INV-7 replay no resurrection; repairs without model | **Pass** | S4B A11, D |
| INV-8 operator override wins/marked | **Pass** | S4B A9 |
| INV-9 durable obligations in-txn; replay repairs | **Pass** | S4B A14/A15, D |
| INV-10 pinned revision, applied revision, no receipt without live readback | **Pass** | S4B A16/A17, D |

No invariant regressed.

## 12. D1–D5 outcomes (S4B probes, exact)

Script `adversarial_s4b.py` — **8/8 pass**:

| finding | S4 outcome | S5B outcome | where fixed |
| --- | --- | --- | --- |
| D1 invented locator `{page:99,crop_hash:"deadbeef"}`, no quote | accepted, 2 readings written | **rejected** — "a visual locator needs a rendered artifact, which this pipeline does not produce" | `listing_review.py` `_validate_evidence` |
| D2 `areas` value 99 quoted "the unit is 50 m2" | accepted, 2 readings written | **rejected** — "the quote does not contain the corrected value"; a fully supported value (50 in quote 50) **accepted** | `_numeric_leaves` + containment check |
| D3 `structured.currency` as `correct` | accepted (identity guard bypassed) | **rejected**; `propose_correction` **accepted**; `development.city` also rejected | `_canonical_field_name` in the identity check |
| D4 `"70.5 m2"` vs a document only saying `"70 5 m2"` | accepted | **rejected**; case/whitespace variant and accent variant **accepted** | `_normalize_quote` now preserves punctuation, collapses whitespace only |
| D5 lone un-scoped observation on a range field | resolved as `equivalent` | **`scope_unknown`, withheld**; explicit development-scope single value resolved; two proven typologies `range` | `facts._classify_conflict` |
| (vi) `method="review"` reading with a locator but no quote | (new requirement) | **rejected** at `db._save_fact_reading` — "a review reading needs its source quote"; with a quote accepted | `db.py` review-reading branch |
| cross-document quote still rejected | rejected | **rejected** | unchanged |

Extra sweep (no new defect): `development.city` `correct` rejected; an `areas`
list checks every bound against the quote (a list with a bound absent from the
quote is rejected); a quote differing from the document only by punctuation
(e.g. a trailing `.`) is now rejected — a deliberate, fail-closed tightening
(the reviewer can omit or re-quote; it does not silently accept a
non-substring).

## 13. Re-run suites and proofs (S4B)

- Full isolated suite (`runner_full.py`, temp dirs set before config import,
  `config.CATALOG_DB` asserted under the temp root, non-loopback sockets denied,
  `db.init_db()`, `unittest discover`): **RUN=1270 FAIL=0 ERROR=0 SKIP=0**. This
  matches the implementer's claimed 1270.
- Focused:
  - `test_facts` **49** (was 46)
  - `test_catalog` **17** (unchanged)
  - `test_fact_readings` **37** (was 36)
  - `test_listing_review` **58** (was 51)
  - `test_publication_deliveries` **10** (unchanged)
  - all 0/0/0.
- Counterexamples `repro_a.py`: **18/18 pass**, no regression.
- Synthetic end-to-end `e2e.py`: **PASS** — revision 1 delivered `failed`, replay
  re-dispatched, obligation reached `verified` with `applied_revision=1`, adapter
  received `marker=revision-N` with `payload_approved=True` and pinned `item-1`.

## 14. Census delta vs S4 (same preserved pristine backup)

Same preserved pristine backup reused (sha256
`77ffa1d14fc4c9f81e3f90a7867fc26ab8fe85942fcad9b8152e951dba8b3a37`), same 300
developments, same read-only method, new code. Pristine was **not** re-snapshotted,
so the comparison is like-for-like. `census_s4b.json` holds the full result.

Post-S5 aggregates (each development once; `keep_none` = absent both then and now):

| field | keep | change | withhold | newly available | keep_none |
| --- | --- | --- | --- | --- | --- |
| size_m2_min | 128 | 15 | 84 | 49 | 24 |
| size_m2_max | 132 | 11 | 84 | 49 | 24 |
| lot_area_m2_min | 12 | 1 | 30 | 7 | 250 |
| lot_area_m2_max | 13 | 0 | 30 | 7 | 250 |
| bedrooms_min | 93 | 8 | 152 | 15 | 32 |
| bedrooms_max | 92 | 9 | 152 | 15 | 32 |
| bathrooms | 64 | 3 | 37 | 12 | 184 |
| garage_spaces | 5 | 0 | 1 | 2 | 292 |

Statuses: 124 developments with ≥1 `conflict`; 93 with ≥1 `scope_unknown`; 198
with ≥1 non-`no_observation` unresolved; instances: `conflict` 234,
`scope_unknown` 231, `unresolved` (`no_observation`) 1274.

Currency provenance: `model` 281, `none` 15, `default` 4, `stated_in_text` 0.

Delta S4B − S4:

| field | keep | change | withhold | newly available |
| --- | --- | --- | --- | --- |
| size_m2_min / size_m2_max | −2 / −2 | 0 / 0 | +2 / +2 | 0 / 0 |
| lot_area_m2_min / lot_area_m2_max | −15 / −15 | 0 / 0 | +15 / +15 | 0 / 0 |
| bedrooms_min / bedrooms_max | −6 / −5 | 0 / −1 | +6 / +6 | 0 / 0 |
| bathrooms | −10 | −1 | +11 | 0 |
| garage_spaces | 0 | 0 | 0 | 0 |

Status delta: `conflict` 0 (instances and devs), `scope_unknown` **+56 instances /
+12 devs**, `unresolved` +2, `devs_with_real_unresolved` +8. Currency source
unchanged.

Attribution: the delta is entirely the D5 fix. Fields whose only observation was
un-scoped (a lone document observation with no `unit_types`) move from
"resolved (`equivalent`)" to "`scope_unknown`, withheld": **+15 lot, +11
bathrooms, +6 bedrooms, +2 size per field**. This is the intended fail-closed
behaviour, and it is **the reason a catalogue-wide rerun must not be authorized
off this validation alone** — ~57 currently-published field values would be
withheld pending a re-review. No other field category moved, and no
resolved→conflict change appeared.

Caveat (unchanged from S4): `build_payload(include_published=False)` is compared
against the published snapshot, so the numbers also include ordinary source
drift since each listing was published; the D5-attributable part is the clean
per-field delta above.

## 15. Post-S5 — not done / needs authorization

- **Atlas adapter**: still absent; `atlas` stays `blocked` with no receipt. Out
  of scope; needs authorization.
- **Live corrections**: none applied; the live DB was read only through the
  preserved backup.
- **Catalogue-wide rerun / republish**: not performed. The D5 delta (+57 withheld
  field values) means a rerun would change consumer-visible facts for many live
  listings and must be authorized separately and gated by a per-listing review.
- **Re-review counts**: not computed. How many live listings would need a fresh
  model review under the tightened evidence rules (punctuation-preserving quotes,
  locator refused) is unquantified and is the next thing to measure before any
  rewrite; the S5 census measures what the resolver would change, not what a
  reviewer would need to re-adjudicate.
- **No new defect found**: the S5 changes are fail-closed and introduce no
  regression in the 18 counterexamples, the end-to-end proof, the 8 adversarial
  probes, or the 1270-test suite. The stricter quote matching is a deliberate
  behaviour change, not a defect.

## 16. Post-S5 exact commands

```
cd /home/admin/.cache/opencode-tmp/opencode/validation-s4b-20261210-115126
/REAIupdate/reai-venv/bin/python runner_full.py
/REAIupdate/reai-venv/bin/python runner_focused.py test_facts
/REAIupdate/reai-venv/bin/python runner_focused.py test_catalog
/REAIupdate/reai-venv/bin/python runner_focused.py test_fact_readings
/REAIupdate/reai-venv/bin/python runner_focused.py test_listing_review
/REAIupdate/reai-venv/bin/python runner_focused.py test_publication_deliveries
/REAIupdate/reai-venv/bin/python repro_a.py
/REAIupdate/reai-venv/bin/python adversarial_s4b.py
/REAIupdate/reai-venv/bin/python e2e.py
OUT_DIR=/home/admin/.cache/opencode-tmp/opencode/validation-s4b-20261210-115126/census \
  /REAIupdate/reai-venv/bin/python census_s4b.py
```

Post-S5 artifacts: `runner_full.py`, `runner_focused.py`, `repro_a.py`,
`adversarial_s4b.py`, `e2e.py`, `census_s4b.py`,
`census/{pristine-mcp_catalog.db,working-mcp_catalog.db,census_s4b.json}` under
`/home/admin/.cache/opencode-tmp/opencode/validation-s4b-20261210-115126/`,
outside the repository.
