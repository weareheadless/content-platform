# MCP pipeline runbook

Start with the [catalog pipeline plan](../docs/listing-pipeline-implementation.md).
It states the goal, the rules for the record, the owner decisions (including the
2026-12-22 execution plan, D1–D4), the cost limits and the execution order, and
it wins wherever this runbook differs. How the system runs (processes, cron,
delivery) is in [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md).

**Before changing any reader:** read the plan's §9 "The trap to stay out of".
The AI reads documents; code only checks that its numbers appear in the
document. Never answer a reading error with a new code rule.

Choose the workflow by listing type. Sale/presale listings use the durable
Operations pipeline below. Rentals use the separate Wix-only rental workflow
(**Rental listings**); never send a rental through the sale publication, the
drip or the investment brief. Do not improvise by writing CMS fields, choosing
media, or calling low-level publication scripts directly.

## Add a development or unit

The catalog is development-level. Keep a parent project (for example, AAK)
separate from an individual unit (for example, AAK G01) when they have different
Drive folders or locations. Verify the exact Drive folder and map before
promotion; a unit must not overwrite or repurpose its parent listing.

Use `development_service.create_candidate`, not the deprecated
`db.upsert_development`. It queues `verify_mapping`; when that job confirms a
complete, unique `development_root` the worker promotes the mapping, queues
`initial_ingest`, and after a successful ingest queues `extract`, with no
operator step. Daily BrokerCenter discovery does the same for new rows. The
manual equivalent, for reference:

```python
from mcp_server import development_service, job_service, mapping_service

candidate = development_service.create_candidate(
    name="Example G01",
    drive_url="https://drive.google.com/drive/folders/<folder-id>",
    source="manual",
    metadata={
        "location": "Tulum",
        "zone": "Region 15",
        "property_type": "Condo",
        "price_range": "MXN 2,600,000",
        "summary": "Unit-specific asking price provided by the operator; provenance recorded.",
    },
    actor="operator",
)

# Wait for candidate["job"]["id"] (verify_mapping) to succeed and review its mapping.
slug = candidate["development"]["slug"]
mapping_id = candidate["mapping"]["id"]
mapping_service.promote_mapping(mapping_id, actor="operator")
ingest = job_service.enqueue(
    "initial_ingest", slug, requested_by="operator",
    idempotency_key=f"manual-initial-ingest:{slug}:{mapping_id}",
)
# Wait for ingest["id"] to succeed before extraction.
```

Initial ingest keeps enough source images for the listing gallery (30 images
plus a document allowance by default). For an explicit legacy backfill whose
folder exceeds that budget, pass `progress={"max_files":120,"max_images":60}`
through `job_service.enqueue` with a new idempotency key. The gallery curation
then selects up to 30 source-backed images; it excludes construction and
non-property images.

Keep an operator-provided unit price and its provenance separate from a
project-wide extracted “from” price. Never substitute one for the other without
evidence that they describe the same unit.

## Run extraction

Documents are read once per content version (plan §4.1): the scanner reads a
new or changed file by itself, and a reader change never re-reads stored
documents. Force extraction re-reads a development's documents and is paid
work; use it only when the owner asks for that development.

For a requested full extraction, use MCP Operations **Source documents → Force
extraction**. This calls `operations_service.queue_extraction(slug)` and queues a
durable `extract` job with `force_full` and `force_price`. The job worker runs
`sync.sync_development`; it refreshes catalog extraction and the MCP draft, but
does not publish anything. Before the `extract` job can succeed, it also runs
the existing research-backed investment brief generator through
`investment_analysis_service.run_stage` (which runs
`scripts/refresh_investment_analysis.py`) and caches the result for
the exact extracted source fingerprint. A missing research brief, empty output,
or the source-only fallback fails the extraction job; fix the research/model
failure and rerun it rather than treating a source summary as a thesis.

```python
from mcp_server import db, operations_service

result = operations_service.queue_extraction("<slug>", actor="operator")
job_id = result["job"]["id"]
# Poll db.get_job(job_id) until status is succeeded; inspect its extraction result.
```

Do not use `mcpctl extract` as a substitute for this requested full durable job;
that CLI dispatches the separate gap-only sweep. Save document-category changes
before forcing extraction. If the job fails or readiness remains blocked, repair
the source/category or the pipeline gate and rerun—do not skip the gate.

## Publish a sale listing

Use MCP Operations **Publish listing** or the equivalent service call. The
durable `publish_listing` job verifies the MCP snapshot and records the
publication (`complete_listing_publication` → `complete_mcp_publication`), then
refreshes the researched investment brief through
`investment_analysis_service.run_stage`. Recording the revision queues the Wix
update (`sync_wix_listing`, reported as the parent's `wix_sync` child) for a
development already linked to the live Headless `Listings` collection.

```python
from mcp_server import operations_service

slug = "<slug>"
preflight = operations_service.listing_publication_preflight(slug)
if not preflight["ready"]:
    raise RuntimeError(preflight["blockers"])

result = operations_service.publish_listing(
    slug, confirmation=f"publish-listing:{slug}", actor="operator",
)
# Wait for the parent job and its sync_wix_listing child; verify both results
# and read the remote Wix item back.
```

Automatic updates are gated by `operations_service.live_consumer_items`: a
source change updates a development that has a live Susi `Listings` link; a
non-rental development with no live consumer item goes through the publication
job; a rental is refused with `first_publish_required`.

**Listing text** comes from `read_write_check.run(slug)` (owner decision
2026-12-18): READ extracts a fact sheet and verifies every value against
verbatim source quotes; WRITE drafts English and Spanish from verified facts,
identity and the displayed price only; CHECK reviews the prose, runs at most
one targeted rewrite and removes any sentence still flagged. The worker freezes
the bundle with `verified_facts`, `spec_rows`, `confidence`, `audit`,
`removed_sentences` and `flow: "read_write_check"` on the revision, and reuses
it for the same source fingerprint and flow version without a model call.
Fact-owned payload fields come from verified facts (null when unverified).
Bump `operations_service.READ_WRITE_CHECK_FLOW_VERSION` when the prompts or the
verification change. A provider outage defers the job with backoff; a failed
flow (invalid output twice, no readable sources, rental) fails the job with no
revision.

**Price** comes only from the newest verified price list (plan §5, D1): no
current list publishes "Price on request" / "Precio a consultar" and never
blocks; a list older than 90 days keeps its amount with a dated notice and caps
confidence at medium; an expired source (D4) withdraws the price. Confidence is
computed by code; `operations_service.listing_confidence_report()` and
`scripts/confidence_report.py --level low` report it read-only.

**Overview** text describes the property's source-backed configuration,
location and verified amenities, with at most brief neutral neighbourhood facts.
No market, pricing, rental-demand, yield, appreciation or investment claims:
those belong in the investment brief and the town page.

Copy, CMS fields and media are produced by the pipeline. Do not hand-write or
patch copy, pick photos, or call `wix_service.sync_development()` in place of
the integrated flow. If content or media is wrong, fix its source or generator,
invalidate its cache, and republish.

Always verify the Wix child job: a successful MCP publication does not prove
Wix ran. A parent that succeeds without a Wix child is an orchestration failure;
check parent progress and worker freshness. Run one `mcp_jobs` worker and
restart it (`pm2 restart mcp_jobs`) after worker-code changes when no job is
active.

A sale listing with no presale/resale/rental category is a `Presale` by house
convention (`MCP_DEFAULT_LISTING_TYPE`, `extract_info.resolve_listing_type`).
Bump `investment_analysis_service.WRITER_VERSION` when the brief generator or
its prompt changes, and the `writer_version` in `wix_content._source_hash` when
the legacy Wix copy prompts change.

## The Wix target (Susi)

The rules are in `../docs/ARCHITECTURE.md` §5.3. The operator-facing points:

- The target is the Headless project's typed `Listings` collection
  (`wix_service.listing_field_map()`), never the Editor project's `Recipes`.
- **A row is written whole from the record** (owner, 2026-12-23): only `slug`
  (the URL), `published`, `featured`, `publishedAt`, `payloadId` and
  `warning`/`warningEs` are kept from the live row
  (`wix_service.SITE_OWNED_FIELDS`). Every other field is the record's, and a
  field the record does not state is removed. A wrong value on the site is
  fixed in the record, never pinned.
- Spanish is written to row columns (`titleEs`, `summaryEs`, `descriptionEs`,
  `metaDescriptionEs`, `noticeEs`, `warningEs`) from the frozen bundle; the
  Translation Manager is not used. Do not create a second CMS item per locale.
- Media: `heroImage` (first curated photo) and `gallery`, both media objects
  from `_media_descriptor`; bare URL strings render nothing. Image titles are an
  empty string, never `null`. Files go in the Media Manager folder of the
  verified parent project.
- The sync's own trigger is `scripts/sync_wix_catalog.py` (eligibility:
  `wix_service.sync_blockers`). The drip's Susi lane (`drip_job`) writes facts
  with the frozen per-site text, after `scripts/susi_preview.py` shows zero
  defects.
- Wix may keep an item as a draft; verify the publish state by reading the item
  back.

## Rental listings: separate Wix-only workflow

Rentals are not sale/presale listings: no `publish_listing`, no drip, no
Casamigo product, no investment thesis. Use
`scripts/create_rental_listing_from_drive.py`:

```bash
cd /MCP
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python \
  scripts/create_rental_listing_from_drive.py \
  "https://drive.google.com/drive/folders/<rental-folder-id>" \
  [--google-maps-url "<verified-google-maps-url>"]
```

- The Drive folder name supplies the listing identity. The folder must already
  have a current `development_drive_mappings` row; resolve it from
  `developments.drive_url` / `drive_folder_id`, never guess a folder id.
- The workflow verifies and maps the folder, ingests and extracts the
  documents, deduplicates and captions photos, requires one unambiguous
  source-quoted monthly rent with explicit currency, and writes rental-specific
  Wix content (no sale price, no investment/ROI copy) through
  `wix_service.sync_development`, including gallery, address/map pin, units
  and copy. It may publish the Wix item.
- The Drive source is authoritative for the monthly rent. If the approved public
  price differs, update the Drive source or add a verified override before
  rerunning; a later run overwrites a manual correction.
- If the default text model fails (`Invalid model name ... DeepSeek-V4-Flash`),
  set `MCP_TEXT_PROVIDER=openrouter` and
  `MCP_LLM_TEXT_MODEL=google/gemini-3.1-flash-lite`.
- Verify the returned Wix item id, routing fields, gallery, address, and both
  English and Spanish detail URLs by reading the item back. Do not use partial
  `PUT` for corrections.
- The rental importer is a standalone workflow, not an Operations job. If a
  rental must run from the Operations UI, add a dedicated rental job first; do
  not simulate one by calling `wix_service.sync_development()`.

## GitHub updates

This environment authenticates to GitHub over SSH; `gh` is not required. Before
a commit or push, inspect status, the full diff and recent history; stage only
the intended files and never include `.env`, credentials, catalog databases or
generated data. If `git remote -v` is empty, do not guess a repository; ask for
the canonical SSH URL.

## Repository layout

The repository is `weareheadless/content-platform`. `main` uses the monorepo
layout (`mcp/`, `ops/`, `reaiupdate/`) and is what runs on the host: `/MCP` and
`/REAIupdate` are symlinks into `/srv/content-platform`. Commit from there.
The old flat branch `feat/wix-rental-drive-import` must never be merged into
`main`.

`reaiupdate/` is imported as the package `reaiupdate`. Tests:

```bash
cd /srv/content-platform
PYTHONPATH=/srv/content-platform /REAIupdate/reai-venv/bin/python -m unittest \
  reaiupdate.webflow.test_city_brochure_weekly reaiupdate.tests.test_city_brochures_monitor

cd /MCP && PYTHONPATH=/MCP:/MCP/tests /REAIupdate/reai-venv/bin/python -m unittest discover -s tests
```
