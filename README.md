# Content platform

Turn a property's source documents into one accurate record and complete English
and Spanish listings. Verify what people actually see. Repeating an unchanged
run must cost zero in document reads.

**The LLM interprets sources and reviews meaning. Code verifies evidence,
applies explicit policy and delivers the result.**

Start with the [two-stage architecture](docs/ARCHITECTURE.md).
Follow [acceptance tracker #25](https://github.com/weareheadless/content-platform/issues/25)
for work in order, measured results and blockers. The architecture describes the
target; a checkout can lag behind it. Production requires explicit authorization.

| Where | Responsibility |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Instructions for every contributor and agent |
| [Listing rules](docs/listing-rules.md) | Evidence, pricing, delivery and release reference |
| [mcp](mcp/README.md) | Catalog, operations, checks, consumer adapters and tests |
| [ops](ops/) | Operational tools and consumer previews |
| [reaiupdate](reaiupdate/) | Market research, investment briefs, editorial jobs and legacy applications |
| [Casamigo](docs/casamigo/README.md) | Destination-specific reference |

Use Git history for retired plans. Historical exports, generated reports,
market theses and migration analyses have no authority over listing behavior.
