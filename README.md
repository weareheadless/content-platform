# Content platform

Turn a property's source documents into one accurate record and complete English
and Spanish listings. Verify what people actually see. Repeating an unchanged
run must cost zero in document reads.

**The LLM interprets sources and reviews meaning. Code verifies evidence,
applies explicit policy and delivers the result.** See the
[decision rule and example](docs/listing-pipeline-implementation.md#4-preserve-meaning-through-review).

Start with the [listing contract](docs/listing-pipeline-implementation.md).
Follow [acceptance tracker #25](https://github.com/weareheadless/content-platform/issues/25)
for work in order, measured results and blockers. The contract describes the
target; a checkout can lag behind it. Production requires explicit authorization.

| Where | Responsibility |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Instructions for every contributor and agent |
| [Architecture](docs/ARCHITECTURE.md) | Where to trace a listing and its delivery |
| [mcp](mcp/README.md) | Catalog, operations, checks, consumer adapters and tests |
| [ops](ops/) | Operational tools and consumer previews |
| [reaiupdate](reaiupdate/) | Market research, investment briefs, editorial jobs and legacy applications |
| [Casamigo](docs/casamigo/README.md) | Destination-specific reference |

Use Git history for retired plans. Historical exports, generated reports,
market theses and migration analyses have no authority over listing behavior.
