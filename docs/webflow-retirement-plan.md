# Webflow retirement plan

Status: **done 2026-12-06** (W1a–W3c). Owner decision: Webflow is disengaged
entirely. The two consumers are **Susi** (Wix Headless `Listings`) and
**Casamigo** (Payload, migrated from Webflow; its public `/property/<slug>` slugs
are the old Webflow slugs). Nothing in this repository may call the Webflow API
after phase W3.

## Why phased

Webflow is not beside the publication path, it is inside it:

- `operations_service.complete_listing_publication` (job types `publish_listing`,
  `auto_update_listing`; 447 runs, live) approves the MCP facts **and then** runs
  `webflow_service.run_property_listing_pipeline`, which writes Webflow.
- That pipeline is also the only automatic refresh of
  `investment_analysis_cache`, which Casamigo's product pages read
  (`ops/push_listing_preview.py::researched_analysis`).
- The hourly scanner and `sync.py` call `webflow_service.patch_linked_content`
  (61 Webflow writes since 2026-11-20, into a CMS nobody reads).
- `wire.py` builds Casamigo URLs by asking the Webflow API for a slug.
- Admin buttons still enqueue `property_listing_pipeline`, `publish_webflow`,
  `sync_webflow_status`.
- Whether the scanner auto-updates a development is decided by whether it has a
  live **Webflow** Property Listing (`_property_listing_has_been_published`).

## Phases

### W1a — stop every Webflow write and read on the live paths (behaviour) — **done**
1. `complete_listing_publication`: after the `mcp_publish` checkpoint, replace the
   Property Listing pipeline, supporting-document publication and Webflow draft
   steps with `webflow_service.run_investment_analysis_stage(dev_slug,
   mcp_payload=..., force=False)`. An analysis failure is recorded in the job
   progress and opens no review; it does not fail a publication that is already
   recorded. Casamigo keeps the last good analysis.
2. Remove the `patch_linked_content` calls from `scanner_service.py` and `sync.py`.
3. `wire.py`: resolve the Casamigo slug from the migrated export snapshot
   (`/mnt/storage/casamigo-export/latest/cms/property.items.json`, `id` → `slug`),
   never from the Webflow API. Same URL shape as today.
4. Gating of automatic updates stays as is (W3).

**Done** — 95973ea (1), a4fc523 (2), be09eab (3); 4 was left to W3a.

### W1b — retire the job types and their buttons — **done**
`publish_webflow`, `property_listing_pipeline`, `sync_webflow_status` move to
`RETIRED_JOB_TYPES`: historical rows stay readable, enqueue refuses them, the
worker fails a leftover queued row with a clear "retired" reason. Remove the admin
routes/buttons that enqueue them. The Operations Webflow state reports `retired`
until W3 replaces it.

**Done** — 6e32525 (job types and enqueue paths), 885cf85 (admin routes and
buttons), 1cf6a38 (the dead `mcpctl webflow sync-prices` command and its two
scripts).

### W2 — move the keepers out of Webflow-named modules — **done**
`run_investment_analysis_stage` and `scripts/complete_listing_from_mcp.py`'s
analysis-only path (plus `reuse_components.py` if still needed), and whatever
`payload_listing.py` imports, move to neutral modules. Behaviour unchanged.

**Done** — 2249482 (`scripts/refresh_investment_analysis.py` plus
`investment_analysis_inputs`), b24fb77 (`investment_analysis_service.run_stage`
replaces `webflow_service.run_investment_analysis_stage`).

### W3 — consumers instead of Webflow in Operations, then delete — **done**
- **W3a — automatic-update gating:** a development auto-updates when it has a live
  consumer item (Wix `Listings` link or Casamigo product), not a Webflow listing.
  **Done** — f9e0fc1.
- **W3b — Operations:** `wf_state`/`webflow` columns become per-consumer (`wix`,
  `casamigo`) states. **Done** — 8621567 (per-consumer states), 3f6c458 (Webflow
  draft, match-review and diff surfaces removed).
- **W3c — delete:** `webflow.py`, `webflow_service.py`, the Webflow scripts and
  their tests, `mcpctl webflow` subcommands. `webflow_development_links` stays as
  historical identity (it maps Casamigo's migrated slugs to developments).
  **Done** — c2d0ed5 (listing scripts and `mcpctl` commands), 4d2d6d1 (client,
  service and `WEBFLOW_*` settings).

### After W3 (separate plan) — **open, next**
Casamigo update hook (existing products only, never create), per-run update cap,
then the weekly new-listing drip with the hold-only reviewer.

## Invariants for every phase
- No consumer item is ever created automatically.
- An MCP approval already recorded is never undone by a downstream failure.
- Every phase leaves the suite green and is verified against both consumers:
  `push_listing_preview.py` dry run (Casamigo) and the Wix sync preview (Susi).
