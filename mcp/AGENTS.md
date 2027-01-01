# MCP operations

Follow [repository instructions](../AGENTS.md) and the
[listing contract](../docs/listing-pipeline-implementation.md).
Use the [trace guide](../docs/ARCHITECTURE.md) for implementation locations.

Follow the repository's production pause; this runbook grants no permission
to run jobs, spend or publish. For authorized sales work use Operations and
durable jobs. Inspect the candidate, mapping, ingest, extraction, preflight
and publication separately.
Force extraction can incur charges. Never force a job to clear a hold or
substitute a direct sync. Verify the consumer child and remote readback.

Rentals are Wix-only via `scripts/create_rental_listing_from_drive.py`. The
script can publish, so run it only with explicit Wix write authorization.
Require a current unique folder mapping, source-quoted monthly
rent with currency, verified map and photos. Check both URLs after an authorized
write. Never send rentals through sale publication, drip, briefs or Casamigo.
