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

## Orchestrate multi-step work

The lead agent owns the issue, traces the failure, sets the acceptance check,
and delegates bounded work to subagents. Keep diagnosis of unknown failures,
architecture decisions, integration and the final acceptance decision with
the lead. Handle small one-step changes directly.

**Trace → implement → independently verify → integrate.** Start with one
implementation worker. Reuse a separate read-only verifier when the change
needs independent review. Start a worker only when its first assignment is
ready. Run independent work in parallel only when workers have disjoint
write scopes. Dependent work waits for the previous stage's evidence.

- **Reuse the worker.** Keep the returned session ID for each active role.
  Send follow-ups to that ID, including corrections and the next related
  task. Send only what changed and point to files, commits or prior results.
  Start a new session only for independent review without an existing
  verifier, genuinely separate parallel work, an unavailable session, or
  escalation under the configured effort rules. Don't rotate workers by ticket.
- **Give each assignment a boundary.** Include the issue, checked-out revision,
  allowed files, expected outcome, one acceptance check and actions requiring
  lead approval. Workers report the diff, verification evidence and blockers.
  Workers leave commits, pushes and production actions to the lead unless
  explicitly assigned. Use the configured model and the lowest suitable effort.
- **Keep the handoff short.** After each stage the lead records the current
  issue, revision, verified result, remaining blocker and next action.
  Keep session IDs in the coordinator's working context; post only sanitized
  progress and evidence to GitHub. If a session can't resume, seed its
  replacement from this handoff rather than repeating the investigation.
- **The lead signs off.** Review the integrated diff and run the acceptance
  check through the normal entry point. A worker's passing test is evidence,
  not acceptance. Delegation carries the same permissions and spend limits
  as the original task.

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
