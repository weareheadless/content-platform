# Start here in every directory

For listing work, read the [listing contract](docs/listing-pipeline-implementation.md)
first. It is the sole listing specification. For pipeline recovery, follow
[#25](https://github.com/weareheadless/content-platform/issues/25) in order.
Check the branch and actual implementation before assuming a feature exists.
Trace one property through both languages, fix the first failing step, then
repeat the trace and expand to the fixed cohort.

## Before writing listing code

**Does the decision require understanding what a source says?** If yes, use
the existing LLM reader or reviewer. Code may verify evidence and apply
explicit policy to structured facts. Reject any change that guesses meaning
with regexes, keyword lists, table positions or fallback parsers. See
[the decision rule](docs/listing-pipeline-implementation.md#4-preserve-meaning-through-review).

Show the failure on a sanitized example. Fix the first failing step in place.
Explain why a simpler change would fail and remove any path the fix replaces.
Use the independent content review and bounded correction already defined in
the contract. Do not add model passes or repurchase a document reading as a
debugging shortcut.

## Orchestrate multi-step work

The lead agent owns the issue, traces the failure, sets the acceptance check,
and delegates bounded work to subagents. Keep diagnosis of unknown failures,
architecture decisions, integration and the final acceptance decision with
the lead. Handle small one-step changes directly.

**Trace → implement → verify → integrate.** Use one implementation worker
at a time for related work. When a change warrants a separate code review,
reuse a read-only verifier who did not implement it. This is separate from
the pipeline's mandatory independent review of listing content. Start a
worker only when its first assignment is ready. Run independent work in
parallel only with disjoint write scopes and no dependency on unverified work.

- **Reuse the worker.** Keep the returned session ID for each active role.
  Send follow-ups to that ID, including corrections and the next related
  task within the worker's role and effort level. Send only what changed and
  point to files, commits or prior results. If a worker's result is wrong or
  incomplete, follow the configured effort escalation rules; don't repeat
  the same failed assignment at the same effort. Start a new session only
  when no suitable session can take the assignment. Don't rotate workers by ticket.
- **Give each assignment a boundary.** Include the issue, checked-out revision,
  allowed files, expected outcome, one acceptance check and actions requiring
  lead approval. Workers report the diff, verification evidence and blockers.
  The lead owns commits and pushes unless explicitly delegated. Use the
  configured model and the lowest suitable effort. A lead assignment cannot
  grant production or spending authority beyond the user's authorization.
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

- Keep production ingestion, automatic publication and consumer writes paused
  until explicit owner release. Recovery is draft-only. A ticket, scheduled
  command, budget or passing test grants no permission to spend, restart or
  publish. An explicitly authorized disposable test does not lift the pause.
- Verify existing behavior before changing it. Reuse existing functions and
  storage. No new services, databases, dashboards, agent frameworks, parallel
  pipelines, listing-specific rules, source edits or manual CMS fixes.
- Continue within the original authorization. On a blocked step record the
  reason and proceed with independent checks. Stop at any unmet evidence
  gate or authorization boundary.
- Use isolated test storage, fixtures and fake providers. Never test against
  live catalog data, models or websites. Authorized disposable acceptance runs
  are separate. Keep private evidence, logs, credentials and data out of Git
  and public issues.
- Update the relevant issue with dated evidence and next action. For listing
  changes include before/after counts, holds, costs, replay and readback.
  Link the commit and PR.
- Inspect status, diff and history; stage only intended files. Push immediately
  after each commit. Merge and production release require separate authority.
- Put owner-approved listing behavior and acceptance rules in the contract.
  Keep contributor workflow here. Remove conflicting instructions in the same
  change. Keep progress in GitHub.
