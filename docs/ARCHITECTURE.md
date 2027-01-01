# Listings: MCP first, websites second

**Source documents → verified MCP record → generated listing → website**

## 1. Get the MCP database right

MCP owns the property record: identity, location, units, physical details,
price, availability and media. Read each document version once. The LLM
interprets it; code verifies evidence, saves the result and applies explicit
rules. Keep quotes with their source version and page when known. Hold unknown
or conflicting claims instead of guessing.

**Done:** Compare one representative property's stored record to its original
sources. Explain omissions, verify the price and photos, and replay unchanged
with zero new document charges. Then measure the fixed cohort. No website
write is needed to prove this stage. This proves the record and establishes
coverage. Track outstanding correctness checks separately in the
[implementation plan](listing-pipeline-implementation.md) before Stage 2.

## 2. Generate and connect

Generate English and Spanish from the approved MCP record. Independently check
both versions against saved evidence and freeze them with the record revision.
The connector maps and sends the approved output. It has no document reader,
pricing logic or copywriter of its own.

**Done:** On a disposable website, compare the remote record and both rendered
pages to the approved output. Verify updates, withdrawal and replay. Expand
only after readback works. Production stays paused until the release checks
pass and the owner authorizes restart.

[Listing rules and release checks](listing-rules.md) ·
[Work and evidence on GitHub #25](https://github.com/weareheadless/content-platform/issues/25)
