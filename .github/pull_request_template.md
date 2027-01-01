Related issue:

Which listing outcome changes? Where did the trace first fail?

For listing changes, answer before review:

- What requires LLM interpretation? Which exact evidence checks or explicit policies belong in code?
- Why is this the smallest fix to the existing path? What complexity or superseded code did you remove or introduce?
- Which failing example and contrasting case show the fix works without semantic heuristics or repeat purchases?

Request changes if code guesses meaning, a second path duplicates an existing responsibility, or a replay buys an unchanged reading.

Before / after (include held and missing cases):

Isolated tests, unchanged replay cost and consumer readback (mark unverified or inapplicable):

Remaining risks, rollback and authorization boundaries:

Use sanitized evidence only. Update the contract if an owner decision changed.
