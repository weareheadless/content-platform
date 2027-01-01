# Working in this repository

For listing work, read the [two-stage architecture](docs/ARCHITECTURE.md)
and execute the [implementation plan](docs/listing-pipeline-implementation.md).
Resume at the first unverified check. A failed acceptance check stays open;
continue independent implementation and verification in the authorized stage.
Do not wait for approval between fixes or repeat an unchanged audit as progress.
Track recovery in [#25](https://github.com/weareheadless/content-platform/issues/25).

## Fix the existing path

Reproduce the first failure on one representative listing, fix it in place,
and verify the result through the normal entry point before scaling. Use the
existing LLM to interpret meaning; use code to verify evidence and apply
explicit policy. Remove paths you replace. Keep tests isolated from live
data, models and consumers.

## Delegate without losing context

When the user delegates a stage, the lead owns it through acceptance.
Keep two or three independent implementation lanes active while there is
enough disjoint work. Give each worker a failing case, a file boundary and
a check to pass. Workers return their evidence to the lead and do not
delegate further. The lead works on diagnosis, integration and independent
verification in parallel.

After each worker result, test run, commit or context restore, check the
remaining acceptance criteria. Review and integrate completed work, send
back failures, and assign the next ready fix without waiting for a user
message. Keep the current assignments, blocked checks and next runnable
work in the stage tracker so a replacement can resume.

Before ending a turn, check whether any authorized work can advance. If
yes, do it. If only running workers remain, let their completion messages
resume the lead. Use progress updates for milestones. Give a final handoff
only on acceptance, an explicit user pause, or when every remaining path
has a concrete external dependency. Identify the smallest decision or
access needed then. A blocked metric, green tests or a pushed commit alone
never ends the stage. Preserve all production and spending boundaries.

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
