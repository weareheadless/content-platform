# Start here in every directory

Read the [listing contract](docs/listing-pipeline-implementation.md) first.
It is the sole listing specification. Follow [#25](https://github.com/weareheadless/content-platform/issues/25)
in order. Check the branch and actual implementation before assuming a feature
exists. Trace one property through both languages, fix the first failing step,
then repeat the trace and expand to the fixed cohort.

## Before writing listing code

**Does the decision require understanding what a source says?** If yes, use
the existing LLM reader or reviewer. Code may verify evidence and apply
explicit policy to structured facts. Reject any change that guesses meaning
with regexes, keyword lists, table positions or fallback parsers. See
[the decision rule](docs/listing-pipeline-implementation.md#4-preserve-meaning-through-review).

Show the failure on a sanitized example. Fix the first failing step in place.
Explain why a simpler change would fail and remove any path the fix replaces.
Never add a model pass or buy another reading to work around a bad result.

## Operating constraints

- Keep general ingestion, automatic publication and consumer writes paused until
  explicit owner release. Recovery is draft-only. A ticket, scheduled command,
  budget or passing test grants no permission to spend, restart or publish.
- Verify existing behavior before changing it. Reuse existing functions and
  storage. No new services, databases, dashboards, agent frameworks, parallel
  pipelines, listing-specific rules, source edits or manual CMS fixes.
- Continue through authorized work without intermediate approvals. On a blocked
  step record the reason and proceed with independent checks. Never skip a gate.
- Use isolated test storage, fixtures and fake providers. Never test against
  live catalog data, models or websites. Authorized disposable acceptance runs
  are separate. Keep private evidence, logs, credentials and data out of Git
  and public issues.
- Update the relevant issue with dated before/after listing counts, holds,
  costs, replay and readback evidence, commit and next action. Link the PR.
  Inspect status, diff and history; stage only intended files. Push immediately
  after each commit. Merge and production release require separate authority.
- Change policy here only by updating the contract with an owner decision.
  Remove conflicting instructions in the same change. Keep progress in GitHub.
