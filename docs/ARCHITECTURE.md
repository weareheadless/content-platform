# Trace a listing

Use the [contract](listing-pipeline-implementation.md) for required behavior.
This map identifies where to investigate. Verify the checked-out revision:
some modules exist only on the implementation branch. Check actual process
and scheduler state read-only; this page does not describe live schedules.

## 1. Intake

In `mcp/mcp_server`, follow `development_service.create_candidate` through
`mapping_service` and durable jobs in `job_service`. Verify folder, aliases,
scope and map location before promotion. `scanner_service` and `sync` handle
changes. Compare original identity before inspecting compressed derivatives.

## 2. Evidence

Trace `drive`, `extractor`, `classifier`, `extract_info` and `price_sqm`.
Compare the stored version and role with the active mapping. Check reservations,
model accounting and cached answers before diagnosing missing evidence.

## 3. Record

Trace `db`, `normalize`, `facts` and `catalog.build_payload`. Compare a unit
with its own sources. Keep the project's price range separate. `reaiupdate`
supplies shared research; `investment_analysis_service` owns brief reuse.

## 4. Publication

### 4.1 Reads never extract

Read the stored projection without spending. Follow `operations_service`
preflight, review inputs, decisions and frozen revision. Compare the revision
with the draft and the consumer separately.

### 4.2 Freshness

Check source health, removal, dates and scope against contract §5. Verify
withdrawal even when a previous publication exists.

### 4.3 Locations

Keep the supplied address, normalized town and pin precision distinct.
Hold ambiguous mappings and location downgrades.

## 5. Delivery

### 5.1 Adapter contract

Map the frozen revision deterministically by stable identity. Record target,
revision, content hash, remote ID, final status and readback. Reconcile partial
writes before replay. A queued job or accepted batch is intermediate evidence.

### 5.2 Costa Atlas

Trace the projection, batch, per-item receipt and rendered pages separately.

### 5.3 Susi

Compare preview, `wix_service` mapping, child job, Headless `Listings` item,
publish state and both URLs. Check contract §6 for field ownership and §5 for
withdrawal. `Recipes` and Translation Manager are outside this path.

### 5.4 Casamigo

Trace `payload_listing` and `ops/push_listing_preview.py`. Verify product,
localized attributes and media independently. Keep delivery disabled.
