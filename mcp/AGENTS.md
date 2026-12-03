# MCP pipeline runbook

This is the canonical operator/agent runbook for the MCP development catalog.
Choose the workflow by listing type. Sale/presale listings use the durable
Operations pipeline below. Rentals use the distinct Wix-only rental workflow
described under **Rental listings**; do not send rentals through the sale
investment-thesis or Webflow publication flow. Do not improvise by writing CMS
fields, choosing media, or calling low-level publication scripts directly.

## Add a development or unit

The catalog is development-level. Keep a parent project (for example, AAK)
separate from an individual unit (for example, AAK G01) when they have different
Drive folders or locations. Verify the exact Drive folder and map before
promotion; a unit must not overwrite or repurpose its parent listing.

Use `development_service.create_candidate`, not the deprecated
`db.upsert_development`. It queues `verify_mapping`. Promote only after that job
confirms a complete, unique `development_root`, then queue `initial_ingest` and
wait for success before extracting:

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

For a requested full extraction, use MCP Operations **Source documents → Force
extraction**. This calls `operations_service.queue_extraction(slug)` and queues a
durable `extract` job with `force_full` and `force_price`. The job worker runs
`sync.sync_development`; it refreshes catalog extraction and the MCP draft, but
does not publish anything. Before the `extract` job can succeed, it also runs
the existing research-backed investment brief generator through the
`complete_listing_from_mcp.py --analysis-only` stage and caches the result for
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

## Publish to Webflow and Wix

For a standard operator request to publish, use MCP Operations **Publish listing**
or the equivalent service call below. The durable `publish_listing` job validates
and publishes the MCP snapshot, runs `webflow_service.run_property_listing_pipeline`,
publishes and verifies the Webflow item, and then queues the downstream
`sync_wix_listing` job. Before any Webflow CMS write, the Webflow pipeline checks
the matching researched investment brief; it regenerates only if the cache is
missing or does not match the current source. A missing/empty brief or the
source-only fallback is not publishable analysis; failure stops the pipeline
before Webflow staging/publication. The remaining Webflow stages are
`create_listing_from_mcp.py`, `sync_webflow_price_docs.py`, and
`complete_listing_from_mcp.py`. That Wix job runs automated Wix copy and media
mapping.

```python
from mcp_server import db, operations_service

slug = "<slug>"
preflight = operations_service.listing_publication_preflight(slug)
if not preflight["ready"]:
    raise RuntimeError(preflight["blockers"])

result = operations_service.publish_listing(
    slug,
    confirmation=f"publish-listing:{slug}",
    actor="operator",
)
publication_job_id = result["job"]["id"]
# Wait for the parent job and its sync_wix_listing child to finish.
# Verify both job results and the remote Webflow/Wix publish states.
```

For an explicitly requested complete rebuild of all rich sections, use
`full_republish=True` with confirmation `full-republish:<slug>`. Do not use this
as a shortcut around source validation.

For an explicitly requested Overview-only correction on an existing sale or
presale listing, use the durable `publish_listing` workflow with
`refresh_overview=True`, confirmation `refresh-overview:<slug>`, and
`sync_wix=False` when Wix must not be updated. This runs the source-grounded
Overview stage only, then publishes and verifies the Webflow item; it does not
regenerate the investment brief, other rich sections, or gallery, and it does
not enqueue a Wix child job. Do not use `full_republish=True` for this narrow
correction.

For an explicitly requested neighborhood/POI correction, use the durable
`publish_listing` workflow with `refresh_neighborhood=True`, confirmation
`refresh-neighborhood:<slug>`, and `sync_wix=False` when Wix must not be
updated. It regenerates only the Webflow neighborhood section. Neighborhood
lookups intentionally use one Google Text Search per phase (doorstep and wider
neighborhood) plus one Distance Matrix call per phase, with a shared 90-day
cache at `/REAIupdate/data/geospatial_api_cache.json`. Do not replace this with
per-keyword fan-out without accounting for catalog-wide API cost.

For an explicitly requested brochure-style presentation refresh, use the
durable `publish_listing` workflow with `refresh_brochure=True`, confirmation
`refresh-brochure:<slug>`, and `sync_wix=False` when Wix must not be updated.
It reformats the existing Overview, Vision, amenities, and neighborhood HTML
with the shared `mcp_server.brochure_html` templates; it does not regenerate
copy, media, pricing, or investment analysis.

Copy, CMS fields, and gallery/media are generated and selected by the pipeline.
Do not hand-write or patch listing copy, pick replacement photos, or call
`mcpctl webflow create`, `complete_listing_from_mcp.py`, or
`wix_service.sync_development()` in place of the integrated flow. If generated
content or media is wrong, correct its source data or generator, invalidate its
cache as appropriate, then republish through this pipeline.

The listing **Overview** describes the specific property's source-backed
configuration, location, and verified amenities. It may add brief, neutral,
neighborhood-level facts, but not citywide market, pricing, rental-demand, yield,
appreciation, or buyer/investment claims; those belong in the researched
investment brief and dedicated neighborhood section.

Always verify the Wix child job: a successful Webflow parent does not by itself
prove Wix ran. If the parent succeeds without a Wix child, treat it as an
orchestration failure. Check parent progress and worker freshness; do not patch
Wix directly. The persistent `mcp_jobs` worker runs `scripts/run_catalog_jobs.py`
and should not be duplicated. After worker-code changes, restart the existing
worker (`pm2 restart mcp_jobs`) when no job is active so it loads the current
implementation.

For sale listings, propagate `Resale`/`Presale` when the source supports it. A
listing with no presale/resale/rental category is treated as a `Presale` by
house convention (`MCP_DEFAULT_LISTING_TYPE`, resolved by
`extract_info.resolve_listing_type`), so Wix copy and the CMS `type` field are
never blocked on a missing label; this matches the Webflow listing pipeline,
which already falls back to `Presale` for an unclassified sale. If Wix
copy-generation prompts or mappings change, bump the `writer_version` used in
`wix_content._source_hash`, then restart `mcp_jobs` before running publication so
cached copy is regenerated. If the researched investment brief generator or
its prompt changes, bump `investment_analysis_service.WRITER_VERSION` so the
source-fingerprinted brief is regenerated.

Wix gallery mapping keeps the final three selected photos in
`mediaGalleryBottom` and sends all preceding selected photos to `mediagallery`
only on the **Editor** target. The Headless `Listings` collection instead holds one
`heroImage` (the first curated photo) and one `gallery`, both as media objects —
`_media_descriptor` builds them from the imported file, and bare URL strings make
every gallery entry resolve to nothing on the site. Wix may remain a draft; its CMS
publish status must be verified from Wix readback rather than inferred from a
successful sync response. Media assets are stored in the Wix Media Manager
folder for the verified parent project (AAK G01 uses `AAK`); existing cached
files are moved there through Wix's media-file update API. Gallery image titles
must be an empty string (not `null`, which breaks manual gallery editing in
Wix), while source-backed description/alt metadata and the listing's SEO meta
description are preserved.

The Wix site is bilingual: English is the primary locale and Spanish is served
under `/es`. Every Wix sync also writes `es` translation content for the same
CMS item through `mcp_server.wix_translation` (schema `Recipes`, locale `es`),
regenerating the copy from the same MCP source the English copy uses rather than
translating the English HTML. Spanish is generated before the CMS write so a
writer failure aborts the sync instead of leaving an English-only item live; a
translation-content write failure is reported on the sync result instead of
failing an otherwise complete English publish. Do not hand-write Spanish copy or
create a second CMS item per locale — Wix resolves `es` pages from translation
content, and untranslated fields fall back to English. Existing listings without
Spanish are backfilled with
`scripts/backfill_wix_spanish.py` (`--dry-run`, `--dev`, `--limit`, `--force`);
items with no MCP source are reported as unmapped and left untouched. Bump
`wix_translation.WRITER_VERSION` when the Spanish prompts change.

**Measured blocker (2026-12-02):** Spanish does not reach the Headless collection,
for two independent reasons.

1. Wix reports *"The Listings collection is not in the Wix Translation Manager"*.
   That is a site setting: register the collection under CMS → Manage translations.
2. `wix_translation.translation_fields()` still maps to **Editor** field names
   (`title1`, `introduction2`, `shortDescription`, `priceRange`). Called with a
   Headless field map it produces those keys and silently drops the values the
   typed schema actually has. Registering the collection alone would therefore
   write nothing usable. The map must be repointed at the `Listings` fields —
   including `warningEs`, which the site reads straight off the collection rather
   than from translation content — before Spanish is considered working.

The schema lookup itself is already correct: `listings_schema_id()` queries the
Headless site.

### What the Wix target actually is (measured 2026-12-02)

The runbook above describes the Webflow-triggered path. Two facts supersede it;
`docs/listing-content-architecture.md` §5.6 is the authority.

- **The listing target is the Headless project's typed `Listings` collection,**
  not the Editor project's `Recipes`. `wix_service.listing_field_map()` chooses it
  from config; `build_fields` keeps the Editor map only for its tests. A listing
  written to `Recipes` is published into a page nothing renders.
- **The sync has a catalog-driven trigger.** `scripts/sync_wix_catalog.py`
  enqueues `sync_wix_listing` directly, so it no longer waits for a Webflow
  publication (that stopped 2026-09-07). Eligibility is
  `wix_service.sync_blockers`, shared with the job.

**Four fields an update must never write:** `slug`, `city`, `saleStatus`,
`currency`. Deriving them from the catalog produced 9 duplicate pages, 13 flipped
categories, 28 blanked cities and 128 moved prices across the 214 live items
(`docs/listing-content-architecture.md` §5.6). They are written once on create and
read from the remote item on update. `priceFrom` is frozen until the source price
range moves; a re-converted USD figure tracks the exchange rate, not the sheet.

Do not run a batch over the catalogue until the read-only validation report exists
and its defects are zero. `wix_service.sync_development()` writes; nothing
currently checks what it would change.

## Rental listings: separate Wix-only pipeline

Rentals are not sale/presale listings. Use the dedicated Drive-to-Wix rental
workflow, not `publish_listing` and not the Casamigo Webflow Property Listing
pipeline. The workflow is implemented by
`scripts/create_rental_listing_from_drive.py`:

```bash
cd /MCP
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python \
  scripts/create_rental_listing_from_drive.py \
  "https://drive.google.com/drive/folders/<rental-folder-id>"
# Optional, if the verified rental pin is not already in MCP:
PYTHONPATH=/MCP /REAIupdate/reai-venv/bin/python \
  scripts/create_rental_listing_from_drive.py \
  "https://drive.google.com/drive/folders/<rental-folder-id>" \
  --google-maps-url "<verified-google-maps-url>"
```

The Drive folder name supplies the listing identity. The rental workflow
verifies/maps the folder, ingests and extracts source documents, deduplicates
and captions rental photos, requires one unambiguous source-quoted monthly rent
with explicit currency, and uses rental-specific Wix content that excludes sale
price and investment/ROI copy. It synchronizes to Wix only: it deliberately
does not run the scanner, publish a Casamigo MCP/Webflow listing, create
Casamigo document references, or generate a sale investment thesis. Verify the
returned Wix item ID and read the remote CMS publish status; a successful sync
response alone does not prove that the item is live.

**Operations UI/orchestration limitation:** the rental importer is currently a
standalone workflow, not a durable top-level Operations job or Operations UI
action. It internally queues/waits for initial ingestion, then runs its rental
extraction and Wix-specific completion. Do not describe it as the sale
`publish_listing` parent/child orchestrator. If a rental must be run from the
Operations UI, stop and add a dedicated rental Operations action/job first;
do not simulate one by manually calling `wix_service.sync_development()`.

## GitHub updates

This environment authenticates to GitHub over SSH; the `gh` executable is not
required. Use the repository's configured SSH remote (`git@github.com:...`) with
Git. Before a commit/push, inspect status, the full intended diff, and recent
history; stage only the requested files and never include `.env`, credentials,
catalog databases, or generated data. If `git remote -v` is empty, do not guess a
repository or push to a neighboring project. Ask for the canonical MCP SSH URL
or have the operator configure it, then push the intended branch and verify the
remote commit.

## Repository layout

The repository is `weareheadless/content-platform` (renamed from `casamigo` on
2026-10-30 — "Casamigo" is the Webflow destination, not the repo). It holds the
systems that publish to two destinations: Casamigo (Webflow) and Wix.

`main` uses the monorepo layout (`mcp/`, `ops/`, `reaiupdate/`) and **is what
runs on the host**: `/MCP` and `/REAIupdate` are symlinks into the checkout at
`/srv/content-platform` (issue #19). Commit and push from `/srv/content-platform`;
`git status` inside `/MCP` reports the whole repository.

The old flat branch `feat/wix-rental-drive-import` has the MCP files at the
repository root and **must never be merged into `main`** — it would move every
MCP file. Nothing tracks it any more.

`reaiupdate/` is imported as the package `reaiupdate` (renamed from the old
`REAIupdate` import name, which only worked because the directory was
`/REAIupdate`). Its tests run with the repository root on the path:

```bash
cd /srv/content-platform
PYTHONPATH=/srv/content-platform /REAIupdate/reai-venv/bin/python -m unittest \
  reaiupdate.webflow.test_city_brochure_weekly reaiupdate.tests.test_city_brochures_monitor
```

The MCP tests are unchanged: `cd /MCP && PYTHONPATH=/MCP:/MCP/tests python -m unittest discover -s tests`.

Check the repository history before moving files between `mcp/` and
`reaiupdate/`; the 2026-10-30 layout record is in git history.

## Rental listing repopulation from Google Drive

- One-input rental workflow: `python3 scripts/create_rental_listing_from_drive.py '<drive-folder-url>' [--google-maps-url '<maps-url>']`.
- The Drive folder must already have a current `development_drive_mappings` row for the rental slug. Resolve it from `developments.drive_url` / `drive_folder_id`, never guess a folder ID.
- Default text provider may fail with `Invalid model name passed in model=deepseek-ai/DeepSeek-V4-Flash`. For this site use:
  ```bash
  export MCP_TEXT_PROVIDER=openrouter
  export MCP_LLM_TEXT_MODEL=google/gemini-3.1-flash-lite
  ```
- The script writes the Wix listing through `wix_service.sync_development`, including galleries, address/map pin, units and copy. It may publish the Wix item.
- The Drive source is authoritative for monthly rent. If the approved public price differs from the source document, update the Drive source or add a verified override before rerunning; otherwise a later run will overwrite the manual correction.
- After running, verify the Wix item's routing fields, gallery, address, and both English/Spanish detail URLs. Do not use partial `PUT` for corrections.

