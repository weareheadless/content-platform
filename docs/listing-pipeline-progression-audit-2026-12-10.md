# Listings pipeline progression audit — 2026-12-10

## Verdict

The objective and broad architecture are right, but R1/R2 are not accepted as
complete. Preserve their useful primitives; repair the canonical resolution and
commit contracts before starting R3 as an independent feature slice.

This was a source-code audit with synthetic reproductions in isolated temporary
SQLite databases. No live catalogue, source documents, model calls, worker
restarts or consumer writes were used. Historical inventory counts were not
remeasured. This report does not certify current customer data.

## What is worth retaining

- Source/mapping fingerprints and additive history are necessary, not excess.
- SQLite transactions correctly roll back a failed review/reading group.
- Current-source filtering can suppress a reading with a changed document hash.
- Operator precedence and preserving remote routing identity are sensible.
- Approved publication snapshots and existing durable jobs are the right reuse
  points. No replacement pipeline or per-tenant policy system is needed.

## Blocking findings

### 1. R1 still makes semantic guesses in code

`mcp/mcp_server/facts.py:496–520,625–694` derives scope and unit identity from
regular expressions over filenames/quotes. Explicit `unit_id` is not used.
Development/inventory observations skip same-subject contradiction checks and
fall through to `range`.

Synthetic results:

- Two disagreeing development-level size minima, 70 and 31, classify `range`.
- Two explicit distinct units (`unit_id=A101`, `unit_id=B202`, `scope=unit`)
  with areas 70 and 100 classify `conflict`.
- `listing_review._reading_scope("development", evidence)` returns `development`
  when the evidence's actual inferred scope is unknown
  (`mcp/mcp_server/listing_review.py:829–845`).

This is not the promised proven-subject comparison. Unknown scope must not
become settled scope on the write path. AI should interpret subject/metric from
evidence; deterministic code should compare that explicit identity, not grow a
filename ontology.

### 2. There is still no single resolved fact view

`mcp/mcp_server/catalog.py:1621–1797` still selects/merges dimensions using source
type priority, sampled price/sqm ranges, overlap tolerances and bedroom-distance
rules. `_resolved_size_range` at line 1047 adds another precedence exception:
only an applied AI reading makes structured size beat price/sqm.

Synthetic result: structured 70–130 and sampled 31–59 still produce a top-level
31–59 range without an AI reading. The existing
`test_without_a_reading_price_sqm_still_wins` explicitly expects this split.
Operator authority can therefore be preserved in structured fields without
controlling the top-level projection.

Area kind is also discarded: `listing_review.py:891–929` maps interior, built
and total into the same scalar size fields, and `facts.py:767–773` labels that
size unspecified again. Adding typed wrappers has not resolved the underlying
metric ambiguity.

### 3. Evidence identity is optional and not rechecked on commit

`mcp/mcp_server/db.py:2151–2161,2181–2285` can obtain a missing source hash from
the current document, rather than requiring the reviewed snapshot. It does not
reject a supplied obsolete source hash before activating/superseding a reading.

Synthetic result: a reading reviewed against hash `old` is stored `active` when
the actual document hash is already `new`. A subsequent currentness check
rejects it, but it has already superseded the prior active reading.

`fact_reading_is_current` at line 2332 treats unbound readings as current and
does not fail when a stored mapping revision exists but the current mapping is
missing. These are fail-open paths, not verified compatibility.

Legacy history can be retained without calling it validated/current. Do not
change published customer snapshots silently while correcting this contract.

### 4. Atomic writes do not ensure one authoritative result

`db._save_listing_review_decision` at line 2060 compares an existing decision's
label, not its full payload. `save_review_with_readings` at line 2094 then applies
the caller's readings even if another payload for the same input was stored.

Synthetic result: the stored review retains value 70 while the accompanying
active reading becomes 90. Both calls have the same input hash and `approve`
label. A transaction makes this inconsistency atomic; it does not prevent it.

Likewise, replaying an older reading after a newer one supersedes the newer one.
The thread test in `test_fact_readings.py:325–351` accepts either winner for two
different values. It proves serialization, not correct authority or ordering.

### 5. Range validation checks rows, not the resulting fact

`db.py:2234–2253` checks each bound against its existing active companion.

Synthetic results:

- Updating valid 70–130 to valid 150–200 in one atomic group is rejected because
  the first new minimum is compared with the old maximum.
- With only a minimum reading of 150, applying it to extracted 70–130 produces
  resolved 150–130. No active reading companion exists to trigger the guard.

Validate the complete proposed resolved range once, including applicable
operator values and extracted values, before committing the replacement.

### 6. Typed pricing can still bless parser defaults

`catalog.py:1600–1610` retains the legacy heuristic currency fallback;
`facts.py:304–321` treats a supplied structured currency as explicit evidence.
Synthetic result: `$ 2,600,000` plus structured `currency=MXN` becomes `stated`,
even though this interface cannot establish whether MXN was evidence-backed or
inherited from the parser default.

The provenance of currency and price basis must survive resolution. The
operations validation path still uses the legacy parser rather than treating
the typed fact as authoritative (`operations_service.py:1023–1045`).

### 7. DB-to-consumer convergence is still unfinished

This was already deferred in the plan; it is not an R2 regression.

- The durable review worker stores a decision without applying readings
  (`scripts/run_catalog_jobs.py:280–301`). Publication validation does not
  consume this review contract.
- MCP publication and child enqueue are separate writes. The existing-revision
  return precedes the child enqueue (`operations_service.py:2161–2198`), so
  replay after a crash between them does not repair the delivery obligation.
- The Wix job carries a publication revision ID, but `_run_wix_sync` does not
  pass its payload to the adapter (`scripts/run_catalog_jobs.py:313–343`);
  the adapter reads the latest publication instead. Revision-level delivery
  receipts cannot be trusted without an explicit pinning/supersession contract.

Do not add more tenant-specific triggers. Use one approved revision and the
existing job mechanism, recording a durable delivery obligation per destination
and verifying which revision was actually applied.

## Verification and status correction

All 127 existing focused tests passed again in isolated storage with outbound
socket connections denied. Synthetic counterexamples above also reproduced.
Passing the current suite does not establish the missing invariants; several
tests deliberately encode compatibility behavior that conflicts with the goal.

R0's backup, baseline inventory and evidence artifact were never completed.
R1 is partial; R2 provides useful primitives but does not meet its claimed
freshness, canonical-view, replay or conflict-resolution guarantees.
R3–R6 remain unaccepted. No live count or tenant delivery was verified here.

## Recommended next work

Do not continue adding features in numerical slice order without repairing the
shared contract. Reframe the next bounded change around one vertical path:

1. Source observations retain explicit subject, metric, date and provenance.
   AI adjudicates uncertain meaning; code does not invent it from filenames.
2. One resolver produces the effective canonical values. Operator authority,
   current evidence-backed readings and unresolved fields are handled there;
   top-level fields, typed facts and copy are projections, not other resolvers.
3. One commit accepts that exact candidate against its captured input version,
   validates the whole fact set and stores matching review/readings/revision.
   A competing candidate is rejected/retried, not silently made the last winner.
4. Existing jobs deliver that revision to every intended destination, with
   durable obligations and revision-aware readback/retry.

Add the counterexamples above before changing code. Keep source files and
published snapshots intact. Prove one synthetic listing through source change,
adjudication, DB approval, delivery failure and replay before broader model runs.
Then evaluate a small independently labelled evidence sample and use disposable
consumers. No catalogue-wide rerun, customer pilot, new parallel store, per-tenant
flag, or additional filename exception is justified by this audit.
