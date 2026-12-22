# Content platform

The real-estate data layer for the Riviera Maya. This repository is not a
website. The MCP catalog owns the facts about developments; Costa Atlas, Susi
(Wix) and Casamigo (Payload) receive projections of them, and the MCP server
exposes the same facts to LLMs.

## Documents

| Document | What it is |
|---|---|
| [`docs/listing-pipeline-implementation.md`](docs/listing-pipeline-implementation.md) | The plan: goal, rules for the record, owner decisions, execution order, working rules for an AI. It wins where documents disagree |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | How the system runs now: processes, schedules, data flow, publication, delivery and the adapter contract |
| [`mcp/AGENTS.md`](mcp/AGENTS.md) | Operator runbook: add a development, extract, publish, rentals, Git |
| [`mcp/NORMALIZATION.md`](mcp/NORMALIZATION.md) | Field normalization vocabulary |
| [`mcp/scripts/README.md`](mcp/scripts/README.md) | `mcpctl.py` and the operator scripts |
| [`docs/developer-research-collector.md`](docs/developer-research-collector.md), [`docs/developer-reputation-evidence.md`](docs/developer-reputation-evidence.md) | Developer research (plan step 6b) |

## Layout

```
mcp/          catalog, scanner, extraction, MCP server, delivery, job worker, admin UI
reaiupdate/   market intelligence and generated site content; legacy admin app
ops/          migration-era tools
docs/         plan and architecture
```

## Tests

```bash
cd /srv/content-platform/mcp
PYTHONPATH=$PWD/tests:$PWD /REAIupdate/reai-venv/bin/python -m unittest discover -s tests

cd /srv/content-platform
PYTHONPATH=$PWD /REAIupdate/reai-venv/bin/python -m unittest \
  reaiupdate.webflow.test_city_brochure_weekly reaiupdate.tests.test_city_brochures_monitor
```

Tests run against a temporary catalog (`mcp/tests/sitecustomize.py`) and make
no model calls.

## Host checkouts

```
/srv/content-platform/   git checkout of main (what the host runs)
/MCP         -> /srv/content-platform/mcp
/REAIupdate  -> /srv/content-platform/reaiupdate
```

Commit from `/srv/content-platform`. Runtime state that is not in git
(`data/`, `reai-venv/`, `.env`, credentials) is ignored by `.gitignore`.

The old flat branch `feat/wix-rental-drive-import` has the MCP files at the
repository root; never merge it into `main`.
