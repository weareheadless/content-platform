# Working in this repository

For listing work, start with the [listing contract](docs/listing-pipeline-implementation.md).
Track recovery in [#25](https://github.com/weareheadless/content-platform/issues/25).
The contract owns listing behavior and acceptance; this file owns how agents work.

## Fix the existing path

Reproduce the first failure on one representative listing, fix it in place,
and verify the result through the normal entry point before scaling. Use the
existing LLM to interpret meaning; use code to verify evidence and apply
explicit policy. Remove paths you replace. Keep tests isolated from live
data, models and consumers.

## Delegate without losing context

For multi-step work, the lead diagnoses, sets the acceptance check and
delegates bounded implementation. Keep architecture, integration and sign-off
with the lead. Do small tasks directly.

Reuse the same worker session for related work. Send the issue, edit scope,
acceptance check and only the new context. Reuse a separate read-only verifier
when code review warrants it. Parallelize only independent work with disjoint
write scopes. Follow configured effort escalation if a worker fails. Record
the result, blocker and next action so a replacement can resume.

## Authority and handoff

Production stays paused and recovery is draft-only. Delegation, tickets and
runbooks grant no authority to spend, publish or restart. Continue independent
work within scope when a gate is blocked.

Record sanitized evidence and the next action in GitHub. The lead reviews the
diff, stages only intended files and pushes after each commit. Merge and
production release require separate authorization.
