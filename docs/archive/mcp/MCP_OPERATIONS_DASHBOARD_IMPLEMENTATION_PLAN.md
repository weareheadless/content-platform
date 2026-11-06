# MCP Operations Dashboard Implementation Plan

> Audience: coding AI implementing this plan in `/MCP`
>
> Status: implementation in progress; dashboard foundations and the initial
> composite listing-publication path are wired, with rollout hardening remaining
> below.
>
> Scope: BaseTotal Drive discovery, local MCP ingestion/readiness/publication,
> Webflow enrichment/readiness/publication, live jobs, previews, and editing
>
> Companion documents: `ARCHITECTURE.md`,
> `CATALOG_ADMIN_IMPLEMENTATION_PLAN.md`, and `HANDOVER_WEBFLOW.md`

## 1. Product Definition

MCP is the organizational and publishing layer over an external collection of
Google Drives informally called **BaseTotal**.

BaseTotal is not a separate business database. It is the collection of Drive
folders containing raw development material. We do not own BaseTotal or its
files. MCP reads it, discovers additions and changes, downloads selected data,
classifies it, extracts structured values, allows operator review, and makes the
result available through MCP and optionally Webflow.

The operational flow is:

```text
[External BaseTotal Google Drives]
              |
              | read-only discovery and incremental scan
              v
[Local MCP files + SQLite catalog]
              |
              | validation, preview, optional manual edits
              v
[MCP draft] -- explicit publish --> [MCP API/public catalog]
              |
              | additional enrichment and Webflow-specific composition
              v
[Webflow draft] -- explicit publish --> [Live Webflow Property Listing]
```

The dashboard is middleware, not a generic CMS. Its single job is to make the
state and movement of information across this flow understandable and
manageable.

## 2. Required Operator Outcomes

An operator must be able to:

- See whether BaseTotal Drive is reachable and when it was last scanned.
- See BaseTotal developments or files that MCP does not have yet.
- Trigger one safe, single-flight scanner run and watch its progress.
- See which developments received new or changed images, price lists, brochures,
  or other files.
- See whether a local development is absent, partial, MCP-ready, MCP-published,
  Webflow-processing, Webflow-ready, or Webflow-published.
- See exact blockers rather than a generic incomplete label.
- Search developments by name.
- Filter and sort developments by city and status.
- Open a development and preview the exact MCP payload before publication.
- Edit the MCP draft without changing BaseTotal or destroying extracted
  provenance.
- Publish an approved MCP draft explicitly.
- Preview the exact Webflow payload and rendered content before publication.
- Edit the Webflow draft, including generated rich-text fields and image
  selection/order, without overwriting the MCP source data.
- Publish an approved Webflow draft explicitly.
- See active, queued, completed, and failed jobs without manually refreshing.
- See job stages, progress, elapsed time, retries, and actionable errors.
- Review a chronological development timeline covering source changes,
  extraction, edits, validation, and publications.

## 3. Locked Terminology

Use these terms consistently in code and UI.

### 3.1 BaseTotal

The external read-only Google Drive collection and its observed folder/file
inventory.

Do not describe `/REAIupdate/data/basetotal_snapshot.json` as BaseTotal itself.
That file may be used as an index/bootstrap artifact, but the upstream source is
Drive.

### 3.2 Source gap

BaseTotal contains a development folder, file, or file version that the local MCP
catalog has not observed or ingested.

### 3.3 MCP draft

The reviewed local payload that would be exposed by MCP if published. It is built
from extracted values plus explicit MCP-scoped operator overrides.

### 3.4 MCP published

The approved MCP draft is available through public/default MCP catalog queries.
Publishing MCP must not modify Google Drive.

### 3.5 Webflow draft

The exact field payload proposed for the Property Listings workflow, built from
the MCP draft plus Webflow-specific generated content and Webflow-scoped operator
overrides.

### 3.6 Webflow published

The reviewed Webflow draft has been written to the intended Webflow item and the
item publication operation has succeeded.

Do not treat linked, staged, synchronized, and published as synonyms.

## 4. Non-Negotiable Safety Rules

1. Google Drive remains strictly read-only.
2. Never create, rename, move, delete, or change permissions on BaseTotal files.
3. A partial, failed, empty, or unreachable Drive scan must never prove that a
   local file was removed.
4. Stale reconciliation may remove current-state references only after a complete
   snapshot for the same source root and mapping revision.
5. Preserve the last known good local MCP data during source outages.
6. Scanner ingestion must not automatically publish MCP or Webflow.
7. MCP publication and Webflow publication are separate explicit actions.
8. The exact payload shown in preview must be the payload consumed by the
   corresponding publication job.
9. Manual edits must be stored as overrides/revisions. Do not rewrite raw source
   observations or silently mutate extracted evidence.
10. Empty generated values must not erase non-empty historical Webflow content.
11. Ambiguous development identity or Webflow matching must stop for review.
12. All long Drive, OCR, LLM, and Webflow operations run in workers, never inside
    an HTTP request.
13. No hard delete is exposed in the first version.
14. Every publication stores an immutable payload snapshot and audit metadata.

## 5. Readiness Model

Readiness is a projection of evidence. Keep source state, MCP state, and Webflow
state separate.

### 5.1 Source state

Use these projected labels:

- `not_observed`: no successful BaseTotal observation exists.
- `new_upstream`: observed in BaseTotal but no local MCP development is mapped.
- `changes_available`: mapped development has new or changed source files.
- `up_to_date`: latest complete observation has been ingested.
- `unavailable`: the source is not fully usable, whether the mapped Drive is
  empty, unreachable, partially readable, or otherwise unavailable. The
  scanner may retain a more specific internal health/error record, but the
  Operations source projection does not distinguish causes.

### 5.2 MCP readiness

An MCP draft is **ready** only when all blocking checks pass.

Required blockers:

- City is present.
- Region is present.
- A meaningful price or price range is present with currency/provenance.
- A meaningful description is present.
- At least **5 usable marketing images** are selected.
- A current local source snapshot exists for the development.
- The mapped Drive source is verified and is not currently partial/unavailable.
- No unresolved fatal ingestion or extraction error affects a required field.

Useful but non-blocking fields:

- Bedrooms/unit types.
- Square meters or unit surface ranges.
- Amenities.
- Delivery date/status.
- Financing terms.
- Price per square meter.

These optional fields should produce warnings, not block MCP publication.

### 5.3 Usable marketing image

Count an image toward the minimum only when all of the following are true:

- It exists locally and can be served.
- It is classified as real-estate/project imagery.
- It is not tagged `construction`.
- It is not a logo, floor plan, document page, QR code, unrelated event photo, or
  rejected image.
- It is selected for the MCP marketing gallery.

The UI must show `selected / usable / discovered` counts, for example `5 / 12 /
31`, so the operator can distinguish missing source images from an incomplete
selection.

### 5.4 Webflow readiness

Webflow readiness requires the MCP draft to be ready. Webflow preview generation
may happen before MCP publication, but Webflow publication should require MCP to
be published unless the operator uses a separately designed exceptional flow in
the future.

Required Webflow enrichment includes at least:

- Investment thesis.
- Neighborhood content.
- Related properties.
- The existing required Property Listing fields used by the current scripts.
- At least 5 selected usable marketing images.
- A reviewed existing-item link or an explicit create-new decision.
- A current Webflow preview built from the current MCP draft revision.
- No unresolved Webflow field/schema blocker.

Do not hardcode only the three named enrichment fields. Create one explicit
Webflow field manifest from the current Property Listing scripts/schema and mark
each field as required, optional, derived, or preserved-historical.

## 6. Dashboard Information Architecture

Retain FastAPI, Jinja, and focused vanilla JavaScript. Do not introduce a SPA for
this work.

### 6.1 Global operations header

Show five compact source-to-destination states:

```text
BaseTotal Drive | Scanner | Local MCP | Jobs | Webflow
```

Each state shows:

- Current health.
- Last successful action.
- Active error, if any.
- Age/freshness.
- Direct action where appropriate, such as `Run scanner now`.

### 6.2 Work queues

Show counts that link to filtered views:

- New in BaseTotal.
- Source changes available.
- Needs MCP data.
- MCP ready to publish.
- Needs Webflow enrichment.
- Webflow ready to publish.
- Active jobs.
- Failed jobs.

### 6.3 Development table

The default table is paginated to 50 rows and supports server-side:

- Name search.
- City filter.
- City sort.
- Status filter.
- Last-change sort.
- Name sort.
- Source state filter.
- MCP state filter.
- Webflow state filter.
- Missing-required-field filter.
- New image filter.
- New price-list filter.

Recommended columns:

```text
Development | City | BaseTotal | Local data | MCP | Webflow | Updated | Action
```

Use one compact pipeline rail inside each row:

```text
Source -> Downloaded -> MCP Ready -> MCP Published -> WF Ready -> WF Published
```

Each node can be healthy, warning, blocked, running, changed, or unavailable.
Only animate the currently running node, and respect reduced-motion settings.

### 6.4 Jobs tray

Provide a persistent collapsible tray visible on dashboard and development pages.

Each active job shows:

- Development.
- Job type.
- Current stage.
- Determinate counts where a denominator exists.
- Indeterminate progress where it does not.
- Elapsed time.
- Latest heartbeat.
- Cancel only if the job type can cancel safely.

Completed jobs disappear from the active tray after the affected row refreshes
but remain in job history.

### 6.5 Development detail

Use four primary tabs or sections:

1. `Source`
2. `MCP preview`
3. `Webflow preview`
4. `Activity and jobs`

The header always shows development name, city, source state, MCP state, Webflow
state, and latest significant change.

## 7. Preview and Editing Contract

Preview/edit/publish is a core requirement, not a secondary enhancement.

### 7.1 Shared rules

- Preview must use the same payload builder as publication.
- Never duplicate payload composition in templates or JavaScript.
- Display field provenance: source document, generated value, manual override,
  preserved Webflow value, or derived value.
- Display source/extraction freshness next to important fields.
- Use optimistic concurrency through a draft revision number.
- Reject a stale save with HTTP 409 and return the current revision.
- Warn before navigating away with unsaved changes.
- Autosave is not required in version one; explicit `Save draft` is safer.
- Operators can restore a field to its generated value by removing its override.
- Record actor, timestamp, old value, and new value for every override.
- Sanitize rich HTML server-side before persistence and preview.
- Never allow arbitrary script/style injection through rich-text editors.

### 7.2 MCP preview

The MCP preview must show the exact public development representation, including:

- Identity and location.
- City and region.
- Price/range and currency.
- Description.
- Selected image gallery, captions, and ordering.
- Optional fields such as unit types, square meters, amenities, delivery, and
  financing.
- Source freshness and honest missing-data warnings.
- Document provenance without exposing private document links in public preview.

Provide two visual modes:

- `Structured`: editable fields and validation messages.
- `Public response`: read-only rendering of what MCP consumers will receive.

Editable MCP values must be stored as MCP-scoped overrides. Do not write them
back into `extracted` or source-observation rows.

MCP image editing must allow:

- Include/exclude.
- Reorder.
- Select primary image.
- Edit public caption.
- See why an image was rejected.

The `Publish to MCP` button is enabled only for the current saved draft revision
and only when MCP blockers are zero. Publication queues a job and immediately
appears in the jobs tray.

### 7.3 Webflow preview

The Webflow preview must be built from a specific MCP draft revision plus
Webflow-specific generated fields and overrides.

Provide:

- `Fields` mode showing the exact Webflow field names and proposed values.
- `Rendered` mode showing safe rendered sections for rich-text content.
- `Diff` mode comparing the proposal with the currently linked Webflow item.

The editor must support:

- Investment thesis.
- Neighborhood content.
- Related-property selection and ordering.
- Webflow title/slug where safely editable.
- Image selection/order and primary image.
- Other fields identified by the Webflow field manifest.

Show preserved historical Webflow fields explicitly. An omitted local value
must appear as `Preserve current Webflow value`, not as an empty proposed patch.

Provide distinct actions:

- `Generate/rebuild Webflow draft`
- `Save Webflow draft`
- `Sync staged draft` where applicable
- `Publish to Webflow`

`Publish to Webflow` must show a final diff/confirmation, enqueue a durable job,
and be disabled when the preview is stale relative to the MCP draft.

## 8. Persistence Changes

Implement additive, idempotent SQLite migrations in `mcp_server/db.py`. Inspect
the current schema before adding anything; several foundations from the older
catalog plan may already exist.

### 8.1 BaseTotal source memberships

Add `source_memberships` or the equivalent:

```text
source_kind          TEXT NOT NULL       -- basetotal_drive
source_key           TEXT NOT NULL       -- stable folder/project identity
folder_id            TEXT
observed_name        TEXT
mapped_dev_slug      TEXT
payload_hash         TEXT
first_seen_at        TEXT NOT NULL
last_seen_at         TEXT NOT NULL
last_seen_run_id     INTEGER
absent_since_at      TEXT
status               TEXT NOT NULL
PRIMARY KEY (source_kind, source_key)
```

This table answers whether BaseTotal contains a development MCP has not added.
Do not use development-name comparison alone when a stable folder ID is
available.

### 8.2 Scanner runs

Add `scanner_runs`:

```text
id                    INTEGER PRIMARY KEY
trigger               TEXT NOT NULL       -- scheduled | manual | retry
status                TEXT NOT NULL
stage                 TEXT
requested_by          TEXT
worker_id             TEXT
started_at            TEXT
heartbeat_at          TEXT
finished_at           TEXT
roots_total           INTEGER
roots_completed       INTEGER
developments_observed INTEGER
new_developments      INTEGER
files_observed        INTEGER
files_added           INTEGER
files_changed         INTEGER
files_removed         INTEGER
files_failed          INTEGER
error_code            TEXT
error                 TEXT
created_at            TEXT NOT NULL
updated_at            TEXT NOT NULL
```

Add `scanner_run_targets`:

```text
run_id                INTEGER NOT NULL
dev_slug              TEXT
source_key             TEXT
mapping_revision       INTEGER
status                 TEXT NOT NULL
stage                  TEXT
files_observed         INTEGER
files_added            INTEGER
files_changed          INTEGER
files_removed          INTEGER
images_added           INTEGER
price_lists_added      INTEGER
price_lists_changed    INTEGER
error_code             TEXT
error                  TEXT
started_at             TEXT
heartbeat_at           TEXT
finished_at            TEXT
PRIMARY KEY (run_id, source_key)
```

### 8.3 Change events

Add append-only `change_events`:

```text
id              INTEGER PRIMARY KEY
dev_slug        TEXT
event_type      TEXT NOT NULL
severity        TEXT NOT NULL
source          TEXT NOT NULL
run_id          INTEGER
job_id          INTEGER
summary         TEXT NOT NULL
details_json    TEXT
dedupe_key      TEXT
occurred_at     TEXT NOT NULL
acknowledged_at TEXT
acknowledged_by TEXT
resolved_at     TEXT
```

Initial event types:

- `source_development_discovered`
- `source_changes_available`
- `drive_unavailable`
- `drive_recovered`
- `file_added`
- `file_changed`
- `file_removed`
- `images_added`
- `price_list_added`
- `price_list_changed`
- `required_field_missing`
- `required_field_resolved`
- `mcp_draft_saved`
- `mcp_published`
- `webflow_draft_generated`
- `webflow_draft_saved`
- `webflow_out_of_sync`
- `webflow_published`
- `job_failed`

### 8.4 Job events and leases

Extend `pipeline_jobs` where fields are absent:

```text
worker_id         TEXT
heartbeat_at      TEXT
lease_expires_at  TEXT
idempotency_key   TEXT
```

Add append-only `pipeline_job_events`:

```text
id            INTEGER PRIMARY KEY
job_id        INTEGER NOT NULL
sequence      INTEGER NOT NULL
stage         TEXT NOT NULL
status        TEXT NOT NULL
progress_json TEXT
message       TEXT
error         TEXT
occurred_at   TEXT NOT NULL
UNIQUE(job_id, sequence)
```

The existing `pipeline_jobs` row remains the current projection. Events provide
history and live progress.

### 8.5 Drafts and overrides

Add `publication_drafts`:

```text
id                    INTEGER PRIMARY KEY
dev_slug              TEXT NOT NULL
target                TEXT NOT NULL       -- mcp | webflow
revision              INTEGER NOT NULL
base_revision          INTEGER
generated_payload_json TEXT NOT NULL
overrides_json         TEXT NOT NULL
effective_payload_json TEXT NOT NULL
validation_json        TEXT NOT NULL
content_hash           TEXT NOT NULL
status                TEXT NOT NULL       -- draft | ready | stale | published
created_by             TEXT
updated_by             TEXT
created_at             TEXT NOT NULL
updated_at             TEXT NOT NULL
UNIQUE(dev_slug, target, revision)
```

Keep generated payload and overrides separate even if an effective snapshot is
also stored. This permits `restore generated value` and clear provenance.

Add `publication_revisions` for immutable publication audit:

```text
id              INTEGER PRIMARY KEY
dev_slug        TEXT NOT NULL
target          TEXT NOT NULL
draft_id        INTEGER NOT NULL
draft_revision  INTEGER NOT NULL
content_hash    TEXT NOT NULL
payload_json    TEXT NOT NULL
status          TEXT NOT NULL
remote_item_id  TEXT
remote_revision TEXT
requested_by    TEXT
job_id          INTEGER
published_at    TEXT
error           TEXT
created_at      TEXT NOT NULL
```

### 8.6 Current pipeline projection

Add a compact `development_pipeline_state` table or an equivalent bounded batch
query projection. It must provide the dashboard with one row per development:

```text
dev_slug
city
source_state
source_last_seen_at
source_last_success_at
source_changes_count
usable_images_count
selected_images_count
mcp_blocker_count
mcp_warning_count
mcp_state
mcp_draft_revision
mcp_published_revision
webflow_blocker_count
webflow_state
webflow_draft_revision
webflow_published_revision
active_job_id
last_significant_change_at
updated_at
```

Update this projection after scans, extraction, draft saves, validations, and
publications. Provide a rebuild command for migration/recovery.

## 9. Scanner Integration

Refactor `scripts/scan_mcp_updates.py` so its cycle can be invoked as a reusable
service while keeping the script as a thin daemon/CLI wrapper.

### 9.1 Discovery order

The cycle order must be:

1. Create/claim one `scanner_runs` row.
2. Record heartbeat and stage.
3. Attempt global Drive preflight.
4. Observe configured BaseTotal root/project memberships when Drive is
   available.
5. Compare observed memberships with `source_memberships` and current MCP
   mappings.
6. Record new upstream development candidates.
7. Scan mapped development roots incrementally.
8. Compare Drive file ID plus md5/modified time with local document state.
9. Download/classify new and changed selected files.
10. Reconcile stale files only from complete matching snapshots.
11. Queue or run extraction through the existing shared sync core.
12. Recompute readiness projection and emit change events.
13. Complete the scanner run with aggregate counters.

The coding AI must inspect the existing BaseTotal root/index configuration and
reuse real configured source IDs. Never invent Drive IDs.

### 9.2 New development intake

When BaseTotal contains a project identity not mapped locally:

- Create/update a source membership.
- Emit `source_development_discovered`.
- Show it in a `New in BaseTotal` queue.
- Suggest possible existing MCP matches conservatively.
- Allow `Add to MCP`, `Map to existing`, or `Ignore with reason`.
- Do not automatically create an active/published MCP record from name matching.

### 9.3 Manual scan

`Run scanner now` must:

- Return immediately after enqueue/request creation.
- Enforce one scanner run at a time.
- Be claimed by the dedicated scanner process, not the serial catalog-job worker.
- Surface queue/running state immediately in the browser.
- Re-enable the button only after terminal state.

Keep the dedicated scanner separate so a full source scan cannot block MCP or
Webflow publication jobs.

## 10. Job Progress and Browser Refresh

### 10.1 Worker instrumentation

Instrument every job at meaningful boundaries.

Examples:

```text
initial_ingest:
  snapshot -> select -> download -> classify -> OCR -> complete

extract:
  select_documents -> extract_prices -> extract_content -> caption_images -> validate

publish_mcp:
  validate_revision -> snapshot_payload -> publish_projection -> verify -> complete

webflow_pipeline:
  generate -> validate -> resolve_item -> patch_draft -> verify_draft -> publish -> verify

The composite `publish_listing` job uses these durable checkpoints:

```text
mcp_preflight -> mcp_publish -> webflow_identity -> property_listing_stage
  -> webflow_draft -> webflow_write -> remote_verification -> complete
```

An ambiguous identity or readiness condition finishes the job as
`review_required`, with an open review case and the last safe checkpoint
preserved for a later explicit retry.
```

Use percentages only when a denominator is known. Otherwise display the named
stage and an indeterminate indicator.

Every long stage must heartbeat often enough that lease recovery cannot claim an
actively running job.

### 10.2 Polling contract

Use focused polling for version one:

- Active jobs: every 2-3 seconds.
- Scanner run: every 2-3 seconds while active.
- Change events: every 10 seconds using `after_id`.
- Provider/global summary: every 30 seconds.
- Pause polling when `document.hidden`.
- Use exponential backoff after failures.
- Resume immediately when the tab becomes visible.

Do not poll the existing full `/api/dashboard` response.

When a job reaches terminal state:

- Update the jobs tray immediately.
- Fetch the affected development row/state only.
- Refresh preview metadata if its underlying revision changed.
- Announce the result through an `aria-live` region.

SSE/WebSockets are not required unless focused polling proves insufficient.

## 11. API Plan

Prefer additive `/api/ops` endpoints and retain current routes during migration.

### 11.1 Dashboard and activity

```text
GET /api/ops/summary
GET /api/ops/developments
GET /api/ops/developments/{slug}/state
GET /api/ops/developments/{slug}/timeline
GET /api/ops/events?after_id=&limit=
```

`GET /api/ops/developments` accepts:

```text
q
city
status
source_state
mcp_state
webflow_state
missing_field
recent_change
sort
direction
page
page_size
```

Restrict sort values to a server-side allowlist.

### 11.2 Scanner

```text
GET  /api/ops/scanner
GET  /api/ops/scanner/runs
GET  /api/ops/scanner/runs/{id}
POST /api/ops/scanner/run
GET  /api/ops/basetotal/inbox
POST /api/ops/basetotal/{source_key}/add
POST /api/ops/basetotal/{source_key}/map
POST /api/ops/basetotal/{source_key}/ignore
```

### 11.3 Jobs

```text
GET  /api/ops/jobs?status=&dev_slug=&after_event_id=
GET  /api/ops/jobs/{id}
GET  /api/ops/jobs/{id}/events
POST /api/ops/jobs/{id}/retry
```

Only add cancellation after each job type has a tested safe cancellation point.

### 11.4 Drafts and publication

```text
GET  /api/ops/developments/{slug}/drafts/mcp
POST /api/ops/developments/{slug}/drafts/mcp/generate
PATCH /api/ops/developments/{slug}/drafts/mcp
POST /api/ops/developments/{slug}/drafts/mcp/publish

GET  /api/ops/developments/{slug}/drafts/webflow
POST /api/ops/developments/{slug}/drafts/webflow/generate
PATCH /api/ops/developments/{slug}/drafts/webflow
GET  /api/ops/developments/{slug}/drafts/webflow/diff
POST /api/ops/developments/{slug}/drafts/webflow/publish
POST /api/ops/developments/{slug}/publish-listing
```

PATCH bodies include `revision`. Publication bodies include `draft_id`,
`revision`, and `content_hash`. Reject stale publication requests.

Every JSON response includes `schema_version` and `as_of`.

`publish-listing` requires the exact confirmation token
`publish-listing:{slug}`. It enqueues the composite MCP-to-Webflow workflow and
returns immediately; duplicate active requests return the existing job.

Location review is an explicit operator action and uses the existing search and
map parsing services:

```text
GET   /api/ops/developments/{slug}/location
PATCH /api/ops/developments/{slug}/location
```

## 12. Payload Builders

Create one reusable builder per target. Do not let the Admin UI invent payloads.

Suggested boundaries:

```python
build_mcp_generated_payload(dev_slug) -> dict
apply_mcp_overrides(generated, overrides) -> dict
validate_mcp_payload(payload, context) -> ValidationResult

build_webflow_generated_payload(dev_slug, mcp_draft) -> dict
apply_webflow_overrides(generated, overrides) -> dict
validate_webflow_payload(payload, remote_schema) -> ValidationResult
diff_webflow_payload(effective, remote_item) -> dict
```

Publication jobs load the stored effective payload by draft ID/revision and
content hash. They must not silently regenerate it after approval.

MCP public catalog reads should use the published MCP revision/projection, not an
unsaved or merely generated draft.

## 13. Performance Plan

Current measured baseline from the existing dashboard:

- Approximately 725 developments.
- Approximately 8,700 SQLite SELECT statements per full dashboard build.
- Approximately 1.25 MB rendered HTML without full Webflow candidate content.
- More than 2,700 interactive controls.
- Full Webflow collection fetch can happen on every request.

Required changes:

1. Run `config.ensure_dirs()` and `db.init_db()` once during FastAPI startup, not
   on every request.
2. Query `development_pipeline_state` or batch-load source documents,
   extractions, links, and jobs.
3. Apply filters before expensive row hydration.
4. Paginate at 50 rows.
5. Cache the Webflow item index for 30-300 seconds with stale-on-error behavior.
6. Resolve duplicate candidates on demand rather than for every row.
7. Query only active/latest jobs for the dashboard.
8. Add GZip middleware for HTML/JSON.
9. Add database indexes for the allowed filters and event cursors.

Performance acceptance targets:

- Warm dashboard server response under 500 ms on the current host.
- Fewer than 50 SQLite queries for a standard development page.
- Initial dashboard payload under 250 KB.
- No synchronous Drive call during dashboard GET.
- No mandatory synchronous Webflow call during dashboard GET.
- Job activation endpoint responds promptly after durable enqueue.

## 14. Implementation Phases

Implement one phase at a time. Do not attempt the entire plan in one patch.

### Phase 0: Baseline and publication truth

- Add isolated admin/database fixtures; never run Admin tests against the live
  configured catalog.
- Capture current MCP public payload and Webflow payload behavior in tests.
- Document/repair the current distinction between Webflow staged draft,
  Property Listing publication, Prices item publication, and site publication.
- Define the exact current Webflow field manifest.
- Add regression tests for read-only Drive and non-destructive Webflow behavior.

Exit criteria:

- Tests describe truthful publication states.
- No UI can label an item published solely because it is linked or staged.
- Required Webflow fields are explicitly classified.

### Phase 1: Fast dashboard foundation

- Move DB initialization to application startup.
- Add paginated, filtered batch dashboard queries.
- Add short Webflow index caching with stale-on-error.
- Add `development_pipeline_state` and a rebuild function/command.
- Keep current UI functioning against the new query layer.

Exit criteria:

- Dashboard meets initial query/payload targets.
- Name search, city sort/filter, and state filtering are server-side.
- Existing Admin actions continue to pass regression tests.

### Phase 2: Job events and live refresh

- Add job leases/heartbeats and append-only job events.
- Instrument meaningful stages in current job types.
- Preserve latest progress when a job fails.
- Add focused job APIs.
- Add the live jobs tray and browser polling.
- Disable duplicate/single-flight actions while equivalent work is active.

Exit criteria:

- A queued job appears without manual reload.
- Progress changes appear within three seconds.
- Terminal state refreshes only the affected state.
- Worker restart does not duplicate active publication.

### Phase 3: Scanner observability and BaseTotal gap detection

- Add scanner runs, target progress, memberships, and change events.
- Extract a reusable scanner-cycle service.
- Add single-flight manual scanner activation.
- Keep scanner execution in the dedicated scanner process.
- Detect new upstream developments and new/changed mapped files.
- Re-enable/supervise the PM2 scanner only after tracking and safety tests pass.

Exit criteria:

- UI shows last successful scan, current stage, counters, and next schedule.
- New BaseTotal project folders appear in the intake queue.
- New/changed price lists and images appear as development events.
- Global Drive outage is visible and does not delete/freeze individual data
  incorrectly.

### Phase 4: Readiness and blockers

- Implement versioned MCP/Webflow validation rule manifests.
- Enforce 5 selected usable marketing images.
- Distinguish blockers from optional warnings.
- Update projected state after every relevant operation.
- Add filters for every required blocker/change category.

Exit criteria:

- City, region, price, description, or fewer than 5 images blocks MCP publish.
- Missing bedrooms/square meters does not block MCP publish.
- Every blocked development displays exact remediation.

### Phase 5: MCP preview, editor, and publication

- Add MCP payload builder, validation, drafts, overrides, and immutable revisions.
- Add structured and public-response previews.
- Add field provenance and freshness.
- Add image include/order/primary/caption editing.
- Add optimistic concurrency and audit history.
- Add explicit `publish_mcp` job and published projection.

Exit criteria:

- Operator can preview and edit the exact MCP payload.
- Preview and publisher consume the same stored payload revision.
- Publish is blocked by readiness failures or unsaved/stale changes.
- Public MCP results expose only the approved revision.

### Phase 6: Webflow preview, editor, diff, and publication

- Build Webflow draft from a specific MCP draft revision.
- Add generation jobs for investment thesis, neighborhood, related properties,
  and the rest of the required field manifest.
- Add Fields, Rendered, and Diff previews.
- Add Webflow-scoped overrides and image/related-property editing.
- Persist remote draft/published state and last check.
- Add explicit publication with final confirmation and immutable payload audit.

Exit criteria:

- Operator sees exactly what will change and what will be preserved.
- Missing local data never clears historical Webflow values.
- A stale Webflow preview cannot publish.
- Successful publication is verified remotely before status becomes published.

### Phase 7: Operations UI completion and rollout

- Replace the oversized queue with overview, development table, activity, jobs,
  and detail views.
- Add responsive behavior, keyboard operation, visible focus, `aria-live`, and
  reduced-motion support.
- Add audit/history affordances and empty/error guidance.
- Canary with publication disabled, then enable MCP publication, then Webflow.

Exit criteria:

- An operator can understand and manage the entire information flow without
  reading SQLite, logs, or JSON reports.
- All high-impact actions have preview, validation, confirmation, and audit.

## 15. Testing Plan

### 15.1 Scanner and source safety

- Global Drive preflight failure creates a global event and preserves all local
  data.
- Partial descendant listing performs zero stale deletion.
- Complete matching snapshot can reconcile confirmed stale files.
- New BaseTotal folder creates one intake item, not an active duplicate.
- Existing folder with a new image emits `images_added`.
- Existing price list with changed md5 emits `price_list_changed`.
- Recovery emits `drive_recovered` and resolves the active outage state.
- Manual scan is single-flight.

### 15.2 Readiness

- Missing city blocks MCP.
- Missing region blocks MCP.
- Missing price blocks MCP.
- Missing description blocks MCP.
- Four usable selected images block MCP.
- Five usable selected images pass the image rule.
- Construction, logo, and floor-plan images do not count.
- Missing bedrooms or square meters produces warnings only.
- Webflow generation from a stale MCP revision is marked stale.

### 15.3 Draft editing

- Generated values remain separate from overrides.
- Removing an override restores the generated value.
- Concurrent stale PATCH receives HTTP 409.
- Invalid rich HTML is sanitized/rejected.
- Image selection/order persists deterministically.
- Saving a draft records actor and old/new values.
- Preview payload equals publication payload byte-for-byte after canonical JSON
  serialization.

### 15.4 Publication

- MCP publish refuses a stale revision or content hash.
- MCP publish refuses blocker failures.
- MCP public queries return published revision, not latest draft.
- Webflow diff omits empty local values that preserve remote content.
- Webflow publish refuses an ambiguous link.
- Webflow publish refuses stale MCP/Webflow drafts.
- Remote verification is required before marking published.
- Retry is idempotent and does not create duplicate items.
- One-click listing publication pins one MCP draft snapshot, records every
  checkpoint, stops as `review_required` for ambiguous matching, and never runs
  long work inside the HTTP request.

### 15.5 Live UI

- Job activation updates the tray without full page reload.
- Job progress polling stops when no jobs are active.
- Polling pauses in a hidden tab and resumes on visibility.
- Network failure backs off and displays stale/offline state.
- Terminal job refreshes the affected development state.
- Search, city sorting, pagination, and status filters preserve URL state.
- All form controls have accessible names and keyboard focus.

### 15.6 Performance

- Dashboard query count remains bounded as fixture development count grows.
- Warm Webflow cache causes zero Webflow HTTP calls.
- Stale cache is served quickly during Webflow outage.
- Page size and response-time targets are asserted in a representative fixture.
- Dashboard reads remain responsive while the worker updates job progress.

Run the full suite after every phase:

```bash
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests -q
```

Also run for changed Python files:

```bash
/REAIupdate/reai-venv/bin/python -m py_compile <changed-python-files>
git diff --check
```

## 16. Expected Files

Core files likely to change:

- `mcp_server/db.py`
- `mcp_server/catalog.py`
- `mcp_server/validation.py`
- `mcp_server/job_service.py`
- `mcp_server/scan_service.py`
- `mcp_server/source_service.py`
- `mcp_server/webflow_service.py`
- `scripts/scan_mcp_updates.py`
- `scripts/run_catalog_jobs.py`
- `scripts/create_listing_from_mcp.py`
- `scripts/complete_listing_from_mcp.py`
- `web/admin.py`
- `web/templates/admin/dashboard.html`
- `web/templates/admin/development.html`
- `web/templates/admin/admin.js`
- `web/templates/admin/admin.css`
- `ecosystem.config.js`

Prefer one new reusable operations module rather than several tiny modules:

- `mcp_server/operations_service.py`

It may own dashboard batch projections, readiness manifests, drafts, effective
payload composition, and event reads until a concrete need justifies splitting
those responsibilities.

Likely focused tests:

- `tests/test_admin.py`
- `tests/test_catalog_services.py`
- `tests/test_scanner.py`
- `tests/test_operations_service.py`
- `tests/test_listing_pipeline_scripts.py`

## 17. Coding AI Instructions

1. Inspect current code and tests before each phase. This repository has extensive
   uncommitted work; never revert or overwrite unrelated changes.
2. Treat this document as the focused dashboard/publication contract. Preserve
   stricter safety requirements from `CATALOG_ADMIN_IMPLEMENTATION_PLAN.md`.
3. Implement one phase at a time and run focused plus full tests before continuing.
4. Use additive/idempotent migrations and back up the live SQLite database before
   applying them.
5. Do not run migration/admin tests against `/MCP/data/mcp_catalog.db`.
6. Never modify Google Drive.
7. Never infer source deletion from a partial/failed/unreachable scan.
8. Never publish MCP or Webflow as a side effect of scanning/extraction.
9. Never regenerate an approved payload inside a publication job.
10. Never overwrite raw extraction evidence with operator edits.
11. Never clear non-empty historical Webflow fields with absent local values.
12. Keep browser requests short; enqueue long work.
13. Prefer focused polling over a new frontend framework.
14. Keep status labels truthful and independently represent source, local MCP,
    and Webflow state.
15. Stop and create a review case instead of guessing when identity, source
    mapping, or Webflow matching is ambiguous.

## 18. Definition of Done

The implementation is complete when:

- BaseTotal Drive additions and changes are detected incrementally and visibly.
- Scanner availability, progress, failures, and recovery are visible in the UI.
- No source outage can erase last known good local data.
- The dashboard is fast, paginated, searchable by name, and sortable/filterable
  by city and status.
- Every development shows exact source, local, MCP, and Webflow state.
- MCP readiness requires city, region, a confirmed map location, price,
  description, and 5 usable selected marketing images.
- Bedrooms and square meters remain optional warnings.
- Operators can preview and edit exact MCP and Webflow payloads before publishing.
- Manual edits are versioned overrides with provenance and audit history.
- Jobs update automatically with meaningful progress and errors.
- MCP and Webflow each require their own explicit publish action.
- Published status is based on a verified publication outcome, never an inferred
  link or staged draft.
- The operator can monitor and manage the complete BaseTotal-to-MCP-to-Webflow
  information flow without using command-line tools or inspecting the database.
