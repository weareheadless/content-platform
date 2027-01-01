# Field vocabulary

Use `mcp_server/normalize.py` for canonical labels and the
[contract](../docs/listing-pipeline-implementation.md) for evidence and pricing.
Keep source wording and qualifiers alongside normalized values. Unknown labels
remain evidence. Never infer a currency, location or delivery date from a default.

## Unit types

- Capture the unit configurations as written: `"1 Bedroom"`, `"Studio, 1 & 2 Bed"`,
  `"4-Bed Villas"`.
- Keep the string; bedroom-count filtering parses it (see `catalog._matches_bedrooms`).

**A range is scope, not conflict.** `size_m2_min/max` and `bedrooms_min/max`
describe a development range across unit types and layouts. A studio's 20 m² and
a one-bedroom's 38 m² are both true; never call that a conflict and never
collapse it to one unit's value. Each observation carries its unit type where the
source names one (`studio`, `1_bed`, `2_bed`, `penthouse`, `inventory`,
`development`), and `facts.normalize_conflicts` reports a `range` with its
scopes.

A difference across *proven* unit types is a compatible range. Two values for
the same unit, metric and date are a real conflict, even for sizes or bedrooms.
An unprovable scope is `scope_unknown` and is withheld, never guessed from a
filename. Do not majority-vote two brochures into one value.
