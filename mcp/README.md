# MCP package

The catalog, scanner, readers, MCP server, publication and delivery. How it
runs is in [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md); the rules and
owner decisions are in
[`../docs/listing-pipeline-implementation.md`](../docs/listing-pipeline-implementation.md);
the operator runbook is [`AGENTS.md`](AGENTS.md).

## Layout

```
mcp_server/
  db.py                      SQLite catalog, jobs, publication revisions
  drive.py, scanner_service.py, scan_service.py   Drive listing and the hourly scan
  sync.py                    the single extraction/update path
  price_sqm.py, extract_info.py, drip_vision.py   readers (price lists, documents, images)
  catalog.py, facts.py, freshness.py              resolved record
  operations_service.py      drafts, publication, delivery obligations
  read_write_check.py        listing text: read, write, check
  ingestion_projection.py, ingestion_client.py, drip_job.py   Costa Atlas drip
  wix_service.py, wix_content.py, susi_preview.py  Susi (Wix Headless Listings)
  payload_listing.py         Casamigo (Payload)
  rental_listing.py          rental workflow
  market_position.py, history_trend.py            market figures
  server.py                  MCP server
scripts/                     job worker, scanner, drip, operator CLIs (see scripts/README.md)
web/                         admin (Operations) and landing apps
site_briefs/                 per-site text briefs (configuration)
bin/                         launchers
tests/                       unit and integration tests
```

## Tests

```bash
cd /MCP
PYTHONPATH=/MCP:/MCP/tests /REAIupdate/reai-venv/bin/python -m unittest discover -s tests
```
