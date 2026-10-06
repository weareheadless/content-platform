# Catalog Administration, Drive Health, and Webflow Synchronization Plan

> Audience: coding AI implementing this design in `/MCP`
>
> Status: implementation plan
>
> Primary goal: make MCP the authoritative organizational layer over read-only
> Google Drive sources while preserving independently valuable historical
> Webflow content.

## 1. Outcome

Build a clear local administration system where an operator can:

- See every development's MCP lifecycle, Drive mapping health, catalog data
  state, scan history, extraction state, location status, and Webflow status.
- Find and resolve shared parents, duplicate mappings, mismatched folders,
  unreachable folders, empty folders, and unmapped developments.
- Create a development from an existing read-only Drive folder.
- Replace an incorrect BaseTotal mapping with a verified folder mapping.
- Add developments discovered through manual sources without requiring them to
  exist in BaseTotal.
- Archive incorrect or obsolete catalog records without deleting Drive data or
  historical catalog evidence.
- Start and monitor initial crawl, extraction, validation, and Webflow readiness
  jobs.
- Explicitly approve Webflow publication. Automated ingestion must stop at
  `ready`; it must not automatically publish a new Property Listing.

The final active-catalog invariant is:

> Every active MCP development represents one specific development and has one
> current, verified, unique Drive project-root mapping.

Aggregate city/developer folders are evidence and navigation containers. They
are never active developments.

## 2. Non-Negotiable Rules

### 2.1 Google Drive is strictly read-only

- Never create, move, rename, delete, archive, or change permissions on Drive
  files or folders.
- All organization happens in MCP by classifying folders and mapping catalog
  records to existing Drive folder IDs.
- Keep the existing read-only Drive OAuth scope.
- A UI action named `Create development` creates an MCP record mapped to an
  existing Drive URL/ID. It does not create a Drive folder.

### 2.2 Preserve historical Webflow content

Webflow may contain valuable content predating MCP. Therefore:

- MCP absence must never clear existing Webflow fields.
- Empty MCP structured data must never overwrite non-empty Webflow values.
- An unreachable or empty Drive must never clear existing Webflow content.
- A newly created MCP record with no ingested documents must not create a
  Webflow item.
- If an existing Webflow listing is linked to an MCP record that has no current
  MCP data, patch source-health warning fields only.
- Content synchronization must be non-destructive and field-whitelisted.
- Never send null, empty string, empty list, placeholder, or unknown values over
  a non-empty historical Webflow value unless an operator performs an explicit
  reviewed clear action. The first version should not provide such a clear
  action.

### 2.3 Source health is not business status

Drive inaccessibility does not prove that a development is sold out, cancelled,
or frozen. Keep these concepts separate:

- Development lifecycle: whether MCP should serve and process the record.
- Drive source health: whether the mapped source can currently be verified.
- Catalog data state: whether MCP has no data, current data, or a frozen last
  known good snapshot.
- Business/delivery/availability status: facts documented by source material or
  explicitly set by an operator.

Do not reuse `developments.status` or `delivery_status` for source health.

### 2.4 BaseTotal is an observation source, not canonical authority

- BaseTotal and `dev_data` remain read-only input sources.
- Their recurring sync may discover candidates and record proposed changes.
- They must not overwrite organized MCP identity, mappings, lifecycle,
  coordinates, structured data, or manually curated values.
- Archived/suppressed source entries must not be recreated or reactivated.
- Existing curated records must remain stable when BaseTotal becomes stale or
  wrong.

### 2.5 Archive first; no hard delete in version one

- Archive is reversible and preserves documents, extracted data, price history,
  leads, mappings, scan history, and review decisions.
- Archiving an MCP development archives/unpublishes its linked Webflow Property
  Listing after explicit confirmation.
- Archive never changes Drive.
- Do not expose permanent deletion in the first management UI.

## 3. Current-System Risks to Fix First

The implementation must address these existing behaviors before adding broad
management actions:

1. `mcp_server/drive.py:list_folder_files()` catches listing errors and returns
   an empty or partial list. Callers cannot distinguish success from failure.
2. `scripts/scan_mcp_updates.py:remove_stale_documents()` can treat that empty or
   partial result as authoritative and delete valid catalog documents.
3. The scanner lists the same folder independently for ingestion and stale
   deletion, allowing inconsistent snapshots inside one scan cycle.
4. BaseTotal reseeding protects non-empty folder IDs but still overwrites other
   canonical development metadata through `db.upsert_development()`.
5. `developments.status` is not a lifecycle control; public search, scanner,
   extraction, and Webflow paths do not filter archived records.
6. Mapping repair overwrites folder IDs without a durable mapping history or
   complete per-development reset.
7. `db.delete_development()` does not clean every derived table or local storage
   and deleted seeded records can be recreated.
8. Drive audit reports are JSON files with no durable review/resolution state;
   scoped runs overwrite the apparent global report.
9. Existing sub-development discovery can create document-bearing developments
   without their own `drive_folder_id`.
10. Existing Webflow matching is repeated heuristically instead of storing a
    durable reviewed link to a Webflow item ID.

Do not build destructive UI controls on top of these behaviors without first
adding the state and safety boundaries described below.

## 4. State Model

Use independent controlled states. Do not overload one column.

### 4.1 Development lifecycle

`lifecycle_state` values:

- `candidate`: discovered or manually created; not public and not yet approved.
- `active`: public MCP development eligible for periodic scans and normal sync.
- `quarantined`: hidden from public MCP results because identity/mapping is
  suspicious; scanning is paused except explicit verification jobs.
- `archived`: retained historically, hidden from public MCP, excluded from
  scanner and extraction.

Archive reasons are separate values, for example:

- `aggregate_container`
- `duplicate`
- `replaced`
- `operator_archived`
- `source_retired`

Do not add `sold_out` as an archive reason unless it is explicitly confirmed as
a business fact.

### 4.2 Mapping state

`mapping_state` values:

- `unmapped`
- `proposed`
- `verifying`
- `verified`
- `suspicious_shared_parent`
- `suspicious_identity`
- `suspicious_duplicate`
- `unreachable`
- `retired`

### 4.3 Drive source health

`source_health` values:

- `never_scanned`
- `healthy`
- `transient_error`
- `unreachable`
- `empty`
- `partial`

Recovery is an event/timestamp, not a permanent state. A recovered source
returns to `healthy` and records `recovered_at`.

### 4.4 Catalog data state

`data_state` values:

- `absent`: MCP has never completed a valid ingestion for the current mapping.
- `current`: current MCP data is backed by the latest complete healthy snapshot.
- `frozen`: retain the last known good MCP snapshot while source verification is
  unavailable or the source is confirmed empty.

### 4.5 Seed policy

`seed_policy` values:

- `bootstrap`: source observations may fill fields that are currently empty,
  but may not overwrite non-empty canonical fields.
- `protected`: recurring source observations never mutate the canonical record;
  differences become review suggestions.
- `suppressed`: source observations are recorded but must never create,
  reactivate, or mutate a canonical development.

All manually created developments are `protected`. Once a candidate is verified
or manually edited, transition it to `protected`.

## 5. Persistence Design

Implement idempotent SQLite migrations in `mcp_server/db.py`. Preserve existing
columns during migration; do not remove `developments.drive_folder_id` until all
callers have migrated.

### 5.1 Add canonical lifecycle columns

Add to `developments`:

```text
lifecycle_state       TEXT NOT NULL DEFAULT 'active'
archive_reason        TEXT
archived_at            TEXT
seed_policy            TEXT NOT NULL DEFAULT 'protected'
data_state             TEXT NOT NULL DEFAULT 'absent'
canonical_source       TEXT
```

Migration policy:

- Existing rows default to `active` to avoid silently disappearing records.
- Existing rows default to `protected` so the migration immediately stops
  BaseTotal from overwriting curated state.
- Backfill `data_state='current'` for rows with documents and a previously
  successful crawl; otherwise `absent`.
- Audit then quarantines violations rather than the migration guessing.

### 5.2 Development Drive mappings

Create `development_drive_mappings`:

```text
id                    INTEGER PRIMARY KEY
dev_slug              TEXT NOT NULL
folder_id             TEXT NOT NULL
folder_url            TEXT NOT NULL
folder_name           TEXT
mapping_state         TEXT NOT NULL
folder_kind           TEXT
source                TEXT NOT NULL
confidence            REAL
evidence_json         TEXT
revision              INTEGER NOT NULL
is_current            INTEGER NOT NULL DEFAULT 0
verified_at           TEXT
verified_by           TEXT
retired_at            TEXT
created_at            TEXT NOT NULL
updated_at            TEXT NOT NULL
```

`folder_kind` values:

- `development_root`
- `aggregate_parent`
- `content_folder`
- `archive_folder`
- `unknown`

During transition:

- Backfill one current mapping from each non-empty
  `developments.drive_folder_id`.
- Mark backfilled mappings `proposed` or audit-derived, not automatically
  `verified` solely because they are non-empty.
- Dual-write the current mapping to legacy `developments.drive_url` and
  `drive_folder_id` while older scripts remain.
- Centralize all mapping writes in a service. No route or script should run
  direct mapping SQL.
- Add a unique current mapping per development immediately.
- Add unique current verified `folder_id` only after existing duplicate clusters
  are resolved. Until then enforce it in the service and report legacy
  violations.

### 5.3 Drive scan state

Create `drive_scan_state`:

```text
dev_slug                  TEXT PRIMARY KEY
mapping_revision          INTEGER NOT NULL
source_health             TEXT NOT NULL
consecutive_failures      INTEGER NOT NULL DEFAULT 0
consecutive_empty_scans   INTEGER NOT NULL DEFAULT 0
last_attempt_at           TEXT
last_success_at           TEXT
last_complete_file_count  INTEGER
last_error_code           TEXT
last_error                TEXT
first_failure_at          TEXT
frozen_at                 TEXT
recovered_at              TEXT
updated_at                TEXT NOT NULL
```

Keep existing `crawl_state` for crawl-job progress initially. Source health and
crawl progress are different concerns.

### 5.4 Source observations

Create `source_development_observations`:

```text
id                  INTEGER PRIMARY KEY
source              TEXT NOT NULL
source_key          TEXT NOT NULL
observed_slug       TEXT NOT NULL
observed_name       TEXT
observed_folder_id  TEXT
payload_json        TEXT NOT NULL
payload_hash        TEXT NOT NULL
observed_at         TEXT NOT NULL
UNIQUE(source, source_key, payload_hash)
```

Optionally add a compact current-observation index/table later. The initial
implementation can query the newest observation per source key.

### 5.5 Review cases

Replace transient mapping JSON reports as the source of truth with
`catalog_review_cases`:

```text
id              INTEGER PRIMARY KEY
case_type       TEXT NOT NULL
severity        TEXT NOT NULL
dev_slug        TEXT
mapping_id      INTEGER
status          TEXT NOT NULL DEFAULT 'open'
summary         TEXT NOT NULL
evidence_json   TEXT
resolution_json TEXT
dedupe_key      TEXT NOT NULL UNIQUE
created_at      TEXT NOT NULL
updated_at      TEXT NOT NULL
resolved_at     TEXT
resolved_by     TEXT
```

Case types include:

- `shared_parent`
- `duplicate_root`
- `identity_mismatch`
- `unreachable_source`
- `empty_source`
- `seed_difference`
- `unmapped_development`
- `duplicate_webflow_link`
- `pipeline_failure`

Continue exporting JSON reports if useful, but they become views/exports of
durable state and must include run scope and timestamp.

### 5.6 Development replacements

Create `development_replacements` because one aggregate may resolve to multiple
developments:

```text
archived_slug     TEXT NOT NULL
replacement_slug  TEXT NOT NULL
reason            TEXT
created_at        TEXT NOT NULL
PRIMARY KEY (archived_slug, replacement_slug)
```

### 5.7 Webflow links and sync state

Create `webflow_development_links`:

```text
dev_slug             TEXT NOT NULL
collection_kind      TEXT NOT NULL
collection_id        TEXT NOT NULL
item_id              TEXT NOT NULL
link_state           TEXT NOT NULL
match_method         TEXT
verified_at          TEXT
verified_by          TEXT
last_sync_at         TEXT
last_sync_status     TEXT
last_error           TEXT
created_at           TEXT NOT NULL
updated_at           TEXT NOT NULL
PRIMARY KEY (dev_slug, collection_kind)
UNIQUE(collection_id, item_id)
```

`collection_kind` distinguishes MCP Developments CMS from live Property
Listings. Store reviewed item IDs so recurring synchronization does not repeat
fuzzy matching.

### 5.8 Pipeline jobs

Create `pipeline_jobs`:

```text
id             INTEGER PRIMARY KEY
dev_slug       TEXT
job_type       TEXT NOT NULL
status         TEXT NOT NULL
stage          TEXT
progress_json  TEXT
requested_by   TEXT
attempts       INTEGER NOT NULL DEFAULT 0
error          TEXT
created_at     TEXT NOT NULL
started_at     TEXT
finished_at    TEXT
updated_at     TEXT NOT NULL
```

Job types:

- `verify_mapping`
- `initial_ingest`
- `remap_and_reingest`
- `extract`
- `validate_ready`
- `sync_webflow_status`
- `publish_webflow`
- `archive_development`
- `full_drive_audit`

Use a dedicated worker process or a clear claim/execute loop. Do not execute
large Drive crawls, OCR, LLM extraction, or Webflow publication inside a
FastAPI request.

## 6. Drive API Result Contract

Refactor `mcp_server/drive.py` so recursive listing returns an explicit snapshot
instead of a bare list:

```python
@dataclass
class DriveSnapshot:
    status: str  # complete | partial | unreachable | failed
    folder_id: str
    folder_name: str | None
    files: list[dict]
    subfolders: list[dict]
    error_code: str | None
    error: str | None
```

Requirements:

- `complete` means every paginated folder listing completed successfully.
- Any descendant listing failure makes the result `partial`; preserve collected
  files for evidence but never use them for stale deletion.
- A root 404/permission denial becomes `unreachable`.
- Credential/global API failures become `failed` and must not be translated into
  per-development unreachability.
- Include the immediate parent folder ID or folder ID lineage on every file.
- Preserve the child folder ID that corresponds to each top-level path so
  sub-developments can receive their own actual root mapping.
- Keep a compatibility wrapper temporarily if necessary, but migrate scanner,
  crawler, audit, and repair code to the explicit result.

Add a global Drive-health preflight at the start of each scanner cycle. If it
fails, record a cycle-level error and do not increment per-development failure
counters.

## 7. Scanner State Machine

Refactor scanner behavior into reusable service functions. Keep
`scripts/scan_mcp_updates.py` as a thin daemon/CLI trigger.

### 7.1 Developments scanned periodically

Scan:

- `active` developments with current mappings.
- `active` developments whose source is `unreachable` or `empty`, so they can
  recover.
- `candidate` developments only when an explicit initial-ingest job is queued.

Do not scan:

- `archived` developments.
- `quarantined` developments except an explicit verification job.
- Mappings classified as aggregate/content/archive folders.

### 7.2 Complete non-empty snapshot

On `DriveSnapshot.status == 'complete'` with files:

1. Set `source_health='healthy'`.
2. Reset failure and empty counters.
3. Record `last_success_at`, file count, and recovery timestamp when applicable.
4. Process new/changed files using the one snapshot.
5. Remove stale documents only from this same complete snapshot and only for the
   current mapping revision.
6. Run unified extraction for changes.
7. Set `data_state='current'` after successful ingestion/validation.
8. Re-fetch the development row before Webflow reconciliation.
9. Clear Webflow source warnings after recovery.

### 7.3 Transient failure

On the first per-folder access failure while global Drive health is good:

- Set `source_health='transient_error'`.
- Increment failure count and record error details.
- Preserve every document, extraction, price row, image, coordinate, and local
  file.
- Do not run stale deletion.
- Do not patch Webflow yet.

### 7.4 Persistent unreachable source

Recommended threshold: three consecutive per-folder failed scans while global
Drive health is healthy. Make the threshold configurable.

After threshold:

- Set `source_health='unreachable'`.
- Set `data_state='frozen'` when last known MCP data exists; otherwise keep
  `absent`.
- Open/update an idempotent `unreachable_source` review case.
- Keep the development in the scanner recovery set.
- Do not remove or mutate content data.
- If linked to an existing Webflow listing, patch source-status fields only.

### 7.5 Reachable but empty source

Require two consecutive `complete` empty snapshots before setting `empty`.

- Never infer empty from `partial`, `failed`, or `unreachable`.
- If last known MCP data exists, set `data_state='frozen'` and preserve it.
- If no MCP data has ever existed, keep `data_state='absent'`.
- Continue scanning for recovery.
- Open/update an `empty_source` review case.
- Do not archive automatically.
- Existing linked Webflow listings receive warning fields only.
- No Webflow item is created for an absent MCP record.

### 7.6 Recovery

One complete non-empty snapshot recovers `transient_error`, `unreachable`, or
`empty`:

- Return source health to `healthy`.
- Record `recovered_at`.
- Resolve or mark recovered on the open source-health review case.
- Ingest changes and validate.
- Clear Webflow warning fields only after the scan and required sync complete.

## 8. Webflow Synchronization Contract

This plan covers the new `/MCP` SQLite pipeline. The workspace-wide side-by-side
boundary map is `/REAIupdate/PIPELINES.md`; do not use the legacy Qdrant sync for
MCP-sourced data.

There are two Webflow surfaces in this repository:

1. MCP Developments CMS in `mcp_server/webflow.py`.
2. Property Listings workflow in scripts such as `sync_webflow_lean.py`,
   `create_listing_from_mcp.py`, and `complete_listing_from_mcp.py`.

Do not conflate them. Record links separately.

The legacy `/REAIupdate/webflow/webflow_sync.py` is a separate Qdrant-backed
publishing path and is outside this plan's worker and job boundaries.

### 8.1 Add dedicated source-health fields

Inspect the live schema and create/configure fields deliberately. Suggested
field slugs:

- `mcp-source-health`
- `mcp-data-state`
- `mcp-last-source-verified`
- `mcp-source-warning`

Visitor-facing messages:

- Previously healthy Drive now persistently unreachable or empty:
  `Temporarily unavailable`
- Existing historical Webflow listing linked to an MCP record with no verified
  MCP snapshot:
  `Current source status is unknown. Information shown may be historical.`

The internal reason remains `unreachable`, `empty`, or `never_scanned`; do not
publish guessed business reasons.

### 8.2 Field ownership and merge policy

Define an explicit MCP-owned whitelist for normal content synchronization.

For every target field:

- Only include it in a patch when MCP has a meaningful, validated value.
- Omit missing/unknown values entirely.
- Never patch historical Webflow content with placeholders such as `unknown`,
  `n/a`, `information being updated`, empty strings, or empty lists.
- Preserve non-empty Webflow values when MCP has no value.
- Log which fields MCP owns and changed.

Source-health synchronization is a separate narrow operation that patches only
the four source-health fields. It must work even when `data_state='absent'`.

### 8.3 Required behavior matrix

| MCP/Drive state | Existing Webflow listing | Required action |
|---|---|---|
| MCP absent, no Webflow item | No | Do nothing; keep scanning |
| MCP absent, historical Webflow item linked | Yes | Preserve all content; set source status unknown/warning only |
| MCP current + healthy | Yes | Non-destructive owned-field sync; clear warning |
| MCP current + healthy | No | Stop at `ready`; require explicit publish approval |
| MCP frozen + unreachable | Yes | Preserve all content; patch `Temporarily unavailable` + last verified only |
| MCP frozen + empty | Yes | Preserve all content; patch `Temporarily unavailable` + last verified only |
| MCP frozen, no Webflow item | No | Do not create automatically |
| MCP archived | Yes | Explicit reviewed archive/unpublish workflow |
| MCP archived | No | No action |

### 8.4 Linking safety

- Store reviewed Webflow item IDs in `webflow_development_links`.
- Initial suggestions may use current conservative match scoring.
- Ambiguous matches must create review cases and must not patch Webflow.
- Never link one Webflow item to two active MCP developments.
- Admin must show the live Webflow URL/item ID and allow reviewed link/unlink.

### 8.5 Publishing safety

- Initial ingest ends at `ready`.
- A separate explicit `publish_webflow` job creates/publishes a new Property
  Listing.
- Show a diff before publication.
- Archive Webflow only through the explicit archive workflow.
- Routine scanner synchronization must never set `isArchived=False` for an
  archived MCP development or silently resurrect a manually archived listing.

## 9. BaseTotal and Manual Source Reconciliation

Refactor `mcp_server/seeds.py` into observation plus controlled reconciliation.

### 9.1 Observation phase

- Read BaseTotal and `dev_data` exactly as today.
- Persist raw normalized observations and payload hashes.
- Do not directly call generic canonical upsert for existing records.
- Record folder and metadata differences as review cases.

### 9.2 Reconciliation phase

For each observed slug:

- No canonical record and no suppression tombstone: create `candidate` with
  `seed_policy='bootstrap'`; do not make it active or publish it.
- Canonical `bootstrap`: fill only empty canonical fields.
- Canonical `protected`: do not mutate; show proposed differences in Admin.
- Canonical `suppressed`: record observation only; never recreate/reactivate.
- Archived canonical record: never reactivate automatically regardless of seed
  policy.

### 9.3 Canonical updates

Create explicit service methods for reviewed promotion of source values. Avoid a
general-purpose source upsert that can overwrite mappings or lifecycle.

Manual development creation:

- Starts `candidate`, `protected`, and `canonical_source='manual'`.
- Requires name and an existing Drive URL/ID.
- Validates unique slug and folder conflicts.
- Queues mapping verification and initial ingestion.

### 9.4 Source suppression

Suppression must be durable in canonical MCP state. Do not edit the external
BaseTotal snapshot to achieve it.

`seed_index.json` should either:

- become an export of reconciled canonical MCP state; or
- be clearly renamed/documented as a raw-source observation artifact.

It must not be treated as canonical while it disagrees with verified DB
mappings.

## 10. Service Boundaries

Add reusable application services rather than putting orchestration in routes
or scripts. Suggested modules:

- `mcp_server/development_service.py`
  - create candidate
  - change lifecycle
  - archive/unarchive
  - record replacements
  - protect/suppress seed behavior
- `mcp_server/mapping_service.py`
  - validate proposed folder
  - create/retire mappings
  - verify uniqueness and folder kind
  - promote current mapping
  - manage mapping revisions
- `mcp_server/scan_service.py`
  - obtain one Drive snapshot
  - source-health transitions
  - ingestion and safe stale reconciliation
- `mcp_server/webflow_service.py`
  - durable link management
  - status-only patches
  - owned-field merge/diff
  - explicit publish/archive jobs
- `mcp_server/job_service.py`
  - enqueue, claim, run, retry, and report jobs
- `mcp_server/source_service.py`
  - source observations and reviewed promotion

Existing scripts should become thin CLI wrappers over these services. Keep CLI
compatibility where practical.

Multi-step operations must use transactions for DB state changes. External
Drive/Webflow calls cannot be in the transaction; represent them as resumable
job stages with idempotency.

## 11. Admin UI

Evolve `web/admin.py` from a coordinate editor into a Catalog Admin while
retaining the existing location workflow.

### 11.1 Dashboard

Show summary cards and filters for:

- Active, candidate, quarantined, archived
- Healthy, transient, unreachable, empty
- Current, frozen, absent data
- Verified, unmapped, shared-parent, duplicate, mismatched mapping
- Waiting for source content
- Location missing
- Webflow linked, unlinked, warning, ready, published, sync failed
- Open review cases
- Running/failed jobs

Each row should show:

- Development name/slug
- Lifecycle badge
- Drive mapping badge and folder name
- Source-health badge and last success
- MCP document/extraction completeness
- Data-state badge
- Location badge
- Webflow badge
- Open-case count
- Current job/stage

### 11.2 Development detail

Sections:

1. Identity and lifecycle
2. Current Drive root and mapping history
3. Folder evidence and suspicious children/projects
4. Scan health and attempt history
5. Documents/extractions/data freshness
6. Location editor
7. BaseTotal/manual source observations versus canonical values
8. Webflow link, historical-field preservation status, last sync, and diff
9. Review cases and resolution history
10. Pipeline jobs and retry controls
11. Replacement relationships

### 11.3 Create development wizard

Step 1: identity

- Name
- Optional explicit slug
- Source label (`manual`, broker, spreadsheet, etc.)
- Optional location metadata

Step 2: existing Drive mapping

- Paste folder URL or ID
- Verify accessibility and folder MIME type
- Display folder name, direct children, relevant-file count, and likely project
  identities
- Block or require review for shared parent, duplicate root, or mismatch

Step 3: create candidate

- Create MCP candidate and protected source policy
- Save proposed mapping
- Queue `verify_mapping`

Step 4: pipeline

- Verify mapping
- Crawl/index
- Extract/populate
- Validate required evidence
- Await/confirm location
- End at `ready`

Step 5: Webflow review

- Suggest existing historical Webflow matches
- Allow reviewed link
- Show non-destructive diff
- Explicit publish/create action

### 11.4 Remap workflow

Never overwrite a root immediately.

1. Save candidate mapping.
2. Verify reachability, uniqueness, folder kind, and project identity.
3. Shadow/target crawl against the candidate revision.
4. Validate candidate data without deleting the current snapshot.
5. Show old/new comparison.
6. Promote candidate mapping atomically after approval.
7. Retire old mapping and retain audit history.
8. Reconcile Webflow non-destructively.

### 11.5 Archive workflow

Require explicit confirmation and show impact:

- Hide from MCP public search/recommendations/direct discovery.
- Stop periodic scanning and extraction.
- Set seed policy to `suppressed` when the source record is known wrong.
- Preserve MCP data/history/leads/storage.
- Archive/unpublish linked Webflow listing.
- Record one or more replacements.
- Never touch Drive.

No hard-delete button in version one.

### 11.6 Security

The app currently relies on localhost binding. Before exposing it through any
proxy or non-local interface:

- Add authentication/authorization.
- Add CSRF protection for state-changing requests.
- Add server-side confirmation for archive, mapping promotion, and Webflow
  publication.
- Add audit actor fields.

Even while local-only, use POST for writes and require confirmation tokens for
high-impact actions.

## 12. Public MCP Behavior

Update catalog queries so lifecycle is enforced centrally:

- Public search, recommendations, compare, and default exact resolution include
  `active` only.
- Candidate/quarantined/archived records remain visible in Admin and explicit
  internal inspection.
- Archived aggregate names may return a controlled replacement explanation when
  explicitly requested, but must not appear as an available property.
- Source health and last verified timestamp should be included in development
  summaries.
- Frozen data may still be returned with an honest freshness warning.
- Absent data continues to use the current no-data/callback behavior.

Avoid scattering raw SQL lifecycle filters. Add active-only DB/query helpers and
use explicit `include_inactive=True` in administrative code.

## 13. Distrito Morelos Migration

Apply only after lifecycle, suppression, replacement, and Webflow archive/link
support exist.

Known evidence:

- `distrito-morelos` points to aggregate folder
  `1e90LgJzapQQyVHOe1XQlTXTsFXI-OopC` named `3.- PUERTO MORELOS`.
- Aggregate root contains one root map and three project children:
  - Thea: `1u1c7jHF7Kp2kS2ArkGVVjlW9cqYNGD9J`
  - Musa del Puerto: `1RnVEP2zTAlI9HiBnd8B6gptXDryxk64i`
  - Distrito Puerto: `1EW2I8wQWUc_arzTcyqD-zpWwSrEt5V8U`
- Musa del Puerto and Distrito Puerto already exist with child-root mappings.
- Thea exists with a separate apparent root and needs duplicate-hierarchy review
  before selecting a canonical root.

Workflow:

1. Classify the parent folder as `aggregate_parent`.
2. Archive `distrito-morelos` with reason `aggregate_container`.
3. Set `seed_policy='suppressed'`.
4. Preserve its current MCP record and map document historically.
5. Archive/unpublish a linked Webflow listing if one exists.
6. Add replacement rows for `distrito-puerto`, `musa-del-puerto`, and `thea`.
7. Verify the first two child roots.
8. Open a duplicate-root review for Thea and select one verified current root.
9. Do not create duplicate development rows.
10. Do not modify Drive.

## 14. Cluster Elimination

After scanner safety and durable mapping state are implemented:

1. Run a full content-aware Drive audit with explicit run scope.
2. Quarantine active singleton aggregate parents and identity mismatches.
3. Resolve all duplicate folder-ID clusters.
4. Recover actual child folder IDs for document-bearing sub-developments that
   currently have no root mapping.
5. Review file IDs currently attached to multiple developments.
6. Verify one current project root per active development.
7. Add unique current verified root enforcement.
8. Prevent future sub-development creation without capturing its actual folder
   ID.

Do not automatically repoint ambiguous mappings.

## 15. Implementation Phases

Implement and review each phase separately. Keep changes small and testable.

### Phase 0: Baseline and safety tests

- Add regression tests capturing current Webflow historical-data preservation.
- Add scanner tests proving failed/partial Drive listings cannot remove docs.
- Add BaseTotal tests proving protected fields are not overwritten.
- Document current schema and migration fixture.

Exit criteria:

- Tests fail against unsafe current behavior and precisely express the target.

### Phase 1: Explicit Drive snapshots and scanner safety

- Add `DriveSnapshot` result contract.
- Migrate scanner to one snapshot per development per cycle.
- Block stale deletion for non-complete snapshots.
- Add global Drive-health preflight.
- Preserve existing ingestion behavior for complete snapshots.

Exit criteria:

- Transient/global Drive failures cause zero document deletion.
- Partial listings cause zero stale deletion.
- Complete listings still ingest and remove confirmed stale documents.

### Phase 2: Lifecycle, mapping, scan-health, and review schema

- Add idempotent migrations.
- Backfill lifecycle/data/seed defaults conservatively.
- Backfill mapping revisions.
- Add service-layer writes and compatibility dual-write.
- Add durable review cases.

Exit criteria:

- Existing public behavior remains intact immediately after migration.
- No direct mapping SQL remains in newly migrated paths.
- Current duplicate roots are reported, not silently rejected during migration.

### Phase 3: Scanner health state machine

- Implement failure/empty thresholds and recovery.
- Freeze last known data without mutation.
- Keep unreachable/empty developments in recovery scans.
- Skip archived/quarantined records.
- Add source-health events/cases.

Exit criteria:

- Healthy -> transient -> unreachable -> recovered is deterministic and tested.
- Healthy -> confirmed empty -> recovered is deterministic and tested.
- Existing MCP content survives all failure/empty transitions.

### Phase 4: BaseTotal observation isolation

- Persist source observations.
- Stop recurring source upserts from mutating protected canonical rows.
- Create new observations as candidates only.
- Add protected/bootstrap/suppressed reconciliation.
- Stop audit tooling from mutating external BaseTotal snapshots.

Exit criteria:

- BaseTotal cannot overwrite verified mappings, lifecycle, coordinates, or
  curated metadata.
- Suppressed rows remain archived/suppressed across scanner cycles.
- Source differences are visible as review cases.

### Phase 5: Webflow links and non-destructive status sync

- Add durable Webflow links.
- Add/source-check Webflow status fields.
- Implement status-only patches.
- Implement owned-field non-empty merge policy.
- Remove silent unarchive behavior from routine sync.
- Add explicit publish and archive operations.

Exit criteria:

- Existing historical Webflow content is byte-for-byte unchanged when MCP is
  absent, empty, frozen, or unreachable, except approved source-health fields.
- A source warning clears after verified recovery.
- A new MCP item with no docs never creates a Webflow item.
- Ambiguous Webflow matches never receive writes.

### Phase 6: Job worker and orchestration

- Add durable jobs and worker.
- Implement initial-ingest, remap, extraction, readiness, publish, and archive
  jobs as idempotent stages.
- Add retries and resumable external-call boundaries.

Exit criteria:

- Browser requests enqueue and return quickly.
- Jobs expose progress and actionable failures.
- Restarting the worker does not duplicate destructive actions.

### Phase 7: Admin dashboard and workflows

- Extend the existing location admin.
- Add dashboard filters/statuses.
- Add create, remap, review, archive, Webflow link, diff, and publish workflows.
- Retain and integrate location management.

Exit criteria:

- Operator can understand any development's state without reading SQLite or
  JSON reports.
- High-impact actions have previews and confirmations.
- No hard deletion exists.

### Phase 8: Distrito Morelos and cluster cleanup

- Archive/suppress Distrito Morelos and record replacements.
- Resolve Thea root review.
- Resolve remaining clusters and rootless sub-developments.
- Add final uniqueness constraint after cleanup.

Exit criteria:

- No active development points at an aggregate parent.
- No two active developments use the same verified project root.
- Every active development has one verified project root.

## 16. Test Plan

Add unit, integration, and migration tests for at least the following.

### Drive/scanner

- Root 404 after prior success freezes data and increments failures.
- Global credential failure changes no per-development health.
- Partial descendant failure never deletes documents.
- First failure does not patch Webflow.
- Configured persistent threshold marks unreachable.
- Two complete empty snapshots mark empty.
- One complete non-empty snapshot recovers source.
- Frozen records remain in scanner recovery set.
- Archived records are excluded.
- The same complete snapshot drives ingest and stale reconciliation.

### BaseTotal

- Protected canonical mapping survives conflicting seed mapping.
- Protected metadata survives conflicting seed metadata.
- Suppressed source record is not recreated or reactivated.
- New source slug creates candidate, not active record.
- Bootstrap fills empty fields only.
- Source differences create deduplicated review cases.

### MCP lifecycle/public catalog

- Archived/quarantined/candidate records are absent from public searches.
- Admin listing includes inactive records.
- Frozen active record can still be returned with freshness warning.
- Archived aggregate explicit lookup exposes replacements without presenting it
  as an available development.

### Mapping

- Shared-parent candidate cannot be promoted as project root.
- Duplicate current verified root is blocked.
- Ambiguous folder identity requires review.
- Remap failure leaves old current mapping/data intact.
- Successful remap retires old revision and promotes new revision.
- Sub-development receives actual child folder ID.

### Webflow

- Existing historical Webflow fields survive absent MCP data.
- Existing historical fields survive unreachable/empty MCP source.
- Status-only patch changes only source-health fields.
- Unknown MCP source publishes historical-data warning only.
- Recovery clears warning without clearing content.
- No MCP docs + no Webflow item performs no write.
- New healthy/current candidate stops at ready until explicit publish.
- Ambiguous match performs no write.
- Routine sync cannot unarchive an archived MCP record.
- Archive workflow archives linked Webflow item and preserves MCP history.

### Admin/jobs

- Create validates slug and existing Drive folder.
- Create blocks known aggregate/duplicate mappings.
- Browser request enqueues, not executes, long jobs.
- Job retry is idempotent.
- Archive requires confirmation and records replacements/suppression.
- Existing location editing continues to pass its regression tests.

### Migration

- Migration is idempotent on a copy of the current DB schema.
- Existing records remain visible immediately after lifecycle backfill.
- Existing docs, extractions, price rows, leads, and locations survive.
- Legacy mapping fields remain synchronized during compatibility period.

Run the full suite after every phase:

```bash
/REAIupdate/reai-venv/bin/python -m unittest discover -s tests -v
```

Also run:

```bash
/REAIupdate/reai-venv/bin/python -m py_compile <changed-python-files>
git diff --check
```

## 17. Rollout and Operational Safety

1. Back up `/MCP/data/mcp_catalog.db` before schema migration.
2. Run migrations and audits with scanner stopped.
3. Start with Webflow status synchronization in dry-run/report mode.
4. Verify exact item links before enabling writes.
5. Keep content-field sync disabled for frozen/absent records.
6. Enable scanner health transitions before archive/remap UI actions.
7. Resolve existing open violations before adding unique root constraints.
8. Keep a rollback path for every mapping promotion and lifecycle transition.
9. Log every Webflow patch with item ID and changed field names.
10. Never log credentials or full sensitive payloads.

## 18. Files Expected to Change

Likely core files:

- `mcp_server/db.py`
- `mcp_server/drive.py`
- `mcp_server/seeds.py`
- `mcp_server/catalog.py`
- `mcp_server/server.py`
- `mcp_server/sync.py`
- `mcp_server/webflow.py`
- `scripts/scan_mcp_updates.py`
- `scripts/crawl_basetotal_pdfs.py`
- `scripts/audit_drive_folders.py`
- `scripts/fix_cluster_folders.py`
- `scripts/sync_webflow_lean.py`
- `scripts/create_listing_from_mcp.py`
- `scripts/complete_listing_from_mcp.py`
- `scripts/mcpctl.py`
- `web/admin.py`
- `web/templates/admin/index.html`
- `web/templates/admin/development.html`
- `web/templates/admin/admin.js`
- `web/templates/admin/admin.css`
- `ecosystem.config.js` if adding a worker process

Likely new modules:

- `mcp_server/development_service.py`
- `mcp_server/mapping_service.py`
- `mcp_server/scan_service.py`
- `mcp_server/webflow_service.py`
- `mcp_server/job_service.py`
- `mcp_server/source_service.py`
- `scripts/run_catalog_jobs.py`

Add focused tests rather than one monolithic test file.

## 19. Coding-Agent Instructions

- Inspect the current implementation and tests before each phase; this repository
  has active uncommitted work. Do not revert or overwrite unrelated changes.
- Implement one phase at a time. Do not attempt the entire plan in one patch.
- Preserve backward compatibility for current CLI commands while migrating them
  to service functions.
- Prefer additive migrations and dual-read/dual-write transition over immediate
  destructive schema replacement.
- Never modify Google Drive.
- Never mutate `/REAIupdate` source snapshots as part of audit or reconciliation.
- Never clear historical Webflow fields because MCP lacks data.
- Never infer sold-out/cancelled status from Drive health.
- Never publish a new Property Listing without explicit operator approval.
- Never expose hard delete in version one.
- Stop and surface a review case instead of guessing when identity, mapping, or
  Webflow linking is ambiguous.

The system is complete when operators can understand and manage catalog state
from the Admin UI, the scanner safely preserves last known good data through
source outages, Webflow retains independent historical value, BaseTotal cannot
undo curated MCP organization, and every active development maps uniquely to a
verified project-root folder.
