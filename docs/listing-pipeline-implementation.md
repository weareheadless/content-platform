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

### Next implementation task — #27

1. Start with the 51 saved recovery candidates identified on January 1.
   Reconcile the current count against the pinned population. Trace one
   unapplied answer saved by `scripts/stage_susi_details.py` against the
   normal `mcp_server/sync.py` and catalog eligibility checks. Inspect saved
   artifacts offline; `recover()` can request paid completions.
   A candidate may already be replayed or legitimately held.
2. For an eligible answer lost in transit, write a failing isolated regression,
   fix the shared path and run it twice. Require identical projected facts,
   quotes, known pages and source identity, zero reader/provider calls and
   no new charge. Test a remap, changed bytes and private or retired evidence:
   none may supply current facts. If the hold is correct, record its reason
   and move to the next candidate. Never loosen a check to increase coverage.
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

### Independent checks to continue while any case is held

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
- **Pricing (#28).** Reproduce Casa Chaak and Woha corrections through the
  version-checked store in isolation. Test unit status, extras, precision and
  inferred currency. Check the eight resale asks, four removals and two
  additions for exact scope, provenance, dated notices and expiry.
  Report source correctness separately from the unchanged historical score.
  Serve verified list prices, including struck list prices; keep offers separate.
  Stored baseline 64/75; isolated corrections 67/75; required 72/75.
  Three withdrawn Sonni cases and five Cocay Óox/Xacté promotional references
  remain misses. Keep all 75, references and threshold fixed. Leave #28 open
  and continue #26/#27. Revisit misses on new evidence or explicit policy
  direction. Never substitute an offer to pass the benchmark.

### Verification and handoff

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

Keep #30, #29 and #31 gated on Stage 1 acceptance. Then generate both
languages from approved records, independently review and freeze each revision,
and verify delivery, updates, withdrawals and replay on a disposable consumer.
Release additionally requires the full isolated suite, semantic comparison
across the pinned cohort and controls, failure tests, remote and rendered
readback, a 72-hour soak and explicit owner authorization. See the listing rules.

<a id="4-preserve-meaning-through-review"></a>
[What the LLM does and what code checks](listing-rules.md#preserve-meaning-through-review)
