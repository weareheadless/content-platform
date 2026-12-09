# City guides written by the editorial service

The weekly City Guides are the second lane moved onto the shared editorial
service (plan stage P4). Round `p4-city-guides-editorial` makes the Wix adapter a
renderer and deliverer: the service writes the guide, and
`webflow/wix_city_guides.py` only resolves the citations, renders the sections
it was handed, writes one item and reads it back.

```
research refreshes the city packets          (unchanged, runs before this)
        │
        ▼
POST /v1/manifests at the evidence provider  one pinned manifest per city
        │  purpose: guide; scope.city = the city; languages EN (+ ES)
        ▼
POST /v1/generations  →  poll                 one `guide` generation
        │
        ├── with --spanish: POST /v1/generations again
        │      deliverable: translation, parent_artifact_hash: the guide's
        ▼
GET /v1/posts/{id}                            the typed documents *and* their sources
        │
        ▼
WixCityGuideSync.sync_editorial               validate, render, one item, readback
```

The default is still the in-repo writer. `--editorial` is the explicit flag.
`bin/launch_city_brochures_weekly.sh` and
`sync_wix_city_guide.py --all-cities --apply --spanish` are unchanged.

## Why the in-repo writer stays the default

A cutover needs host configuration that does not exist yet: an `EDITORIAL_TOKEN`
for this tenant, a running service with the `guide` deliverable and the `susi`
voice, the provider credential the service itself uses, and a disposable proof
run with both locales. Flipping the default before that would stop Monday's
guides on a missing variable, and a stale guide is worse than a guide written by
the writer that has been producing them.

The editorial path is therefore opt-in, and the two paths share everything that
is not authoring: `--apply`, `--spanish`, `--publish-site`, the dry run and the
`--report` JSON. The monitor reads one shape whichever path ran.

## What the adapter does on this path

`WixCityGuideSync.sync_editorial(city, guide, *, sources, translation=None,
dry_run, effective_date)`:

1. discover the collection schema (`_validate_schema`);
2. match the city's item, or create the identity (`_resolve_item`);
3. resolve and validate the document (`_render_editorial`, which calls
   `_validate_editorial` unchanged);
4. render the rich text from the given sections;
5. write one item — English and, on the Headless collection, Spanish in the same
   PUT — and read it back.

It never calls `build_city_guide_content*`, `_writer`, `_reviewer`,
`_review_and_repair`, `localize_and_validate`, `_sync_headless_bilingual`,
`_sync_spanish` or `_translate_spanish`. A test patches every one of them to
raise and the path still delivers.

A held or `needs_input` artifact never reaches the adapter: the caller reports
the city as `held` and writes nothing, so the live English/Spanish pair is left
exactly as it was.

## Citations: one namespace, `passageId` → the quoted URL

The frozen `guide` schema says a paragraph's `source_ids` are **manifest passage
ids**. The renderer needs a URL, and the only place a URL may come from is the
artifact's own `sources`. So the mapping is:

```
manifest passageId  →  {url, title, source_id}
```

* `url` is the passage's `url` (the page the manifest published as the
  citation), falling back to `final_url` only when `url` is empty.
* Only an absolute HTTPS URL with a hostname, no credentials and no control
  characters is linkable — the same standard the in-repo renderer applies to a
  registered source.
* A source `id` is **not** an alias. Accepting it would let a paragraph claim
  support at a coarser granularity than the manifest supplied.
* A paragraph naming a passage the artifact's sources do not carry is refused
  with the passage id in the error. A passage carried without a linkable URL is
  refused too, rather than rendered as unlinked prose.

`_citation_index` builds the map and keeps unlinkable passages separately so the
error names the real reason. The rendered label stays the URL's hostname
(`Source: example.org`), as it already did.

## Known differences from the in-repo rendering

* The frozen guide document has no market-context note and no date. The
  editorial path renders no `.strategix-guide-context` block, and the page's
  update heading uses the manifest's `createdAt`, which the caller passes as
  `effective_date`. Without one, no date heading is invented.
* On an Editor-shaped collection (no `translation` field) the Spanish still goes
  through Wix Multilingual translation content, a second write. The Headless
  collection the live site reads keeps both locales in one item.
* `generation_diagnostics` / `generation_attempts` are absent from the city
  result on this path: those are the in-repo writer's attempt records. The
  monitor does not read them, and the editorial provenance travels under
  `editorial`.

## What the host must provide

| Name | Where | Why |
|---|---|---|
| `EVIDENCE_PROVIDER_URL` | `sync_wix_city_guide.py` default: `https://evidence.weareheadless.com` | the manifest's origin |
| `EVIDENCE_PROVIDER_TOKEN` | `/SOCIAL/configs/evidence.env` (as `PROVIDER_TOKEN`) | one app-to-app credential for every tenant; the tenant travels in the request |
| `EDITORIAL_URL` | default `http://127.0.0.1:8790` | the service |
| `EDITORIAL_TOKEN` | the lane's environment | a `write` bearer for this tenant's guides; publishing is not requested |
| `CRAWLSEO_PROJECT_ID` | the lane's `.env`, or `--project` | the tenant's CrawlSEO project (an externally issued mapping) |
| the service's own `EVIDENCE_PROVIDER_URL/TOKEN`, writer keys, and a `susi` voice | the service's environment | it reads the manifest and writes the guide |

Tenant and project are request parameters (`--tenant`, `--project`); there is no
per-tenant code, flag or credential in this repository.

## The report the monitor reads

`data/wix_city_guides_weekly_run.json` keeps every key it had:
`completed_at`, `completion_status`, `mode`, `required_cities`, `city_count`,
`updated`, `unchanged`, `skipped`, `failed`, `spanish_*`, `results` (each with
`city`, `status`, `verified`, `spanish`, `error`, `research_path`,
`brief_status`) and `site_publish`. It adds `editorial` (bool) and `held`, and
each editorial row carries an `editorial` block: the manifest id/hash/pins/gaps,
the post ids, the artifact hashes and the artifact's `evidence`.

A held city is `status: "held"` and makes `completion_status: "failed"`; the
monitor names the city and the reason. A service failure is `status: "failed"`
with the code in `error` (and `code`), never a fallback to the old writer.

## Cost, before the cron is cut over

An editorial run is paid: one guide generation per city and, with `--spanish`,
one translation generation per city. A dry run on this path also pays, because
the copy exists only in the service — the dry run only prevents the Wix write.
The free preview is the loopback stub used by the tests. Cutting the cron over
is an operator decision after a disposable run, and it should start with one
city, not nine.

## Recorded: the stub proof

`tests/test_city_guide_editorial.py` runs the caller against a real HTTP server
bound to 127.0.0.1 and the adapter against a fake Wix session, so the whole path
is proved without a network, a model call or a Wix write. One `Tulum` run with
both locales showed:

| | |
|---|---|
| manifest | `purpose: guide`, `scope.city: Tulum`, `languages: [en, es]` |
| generations | `guide` (EN), then `translation` (ES) naming the guide's `sha256:` hash |
| item writes | one PUT; `cityGuideContent` and `translation` in the same item |
| English citations | `https://example.org/tulum-prices`, `https://reporte.example.mx/beach-fee` |
| Spanish citations | the same two URLs, copied from the parent |
| prose generators | `build_city_guide_content*`, `_writer`, `_reviewer`, `_review_and_repair`, `localize_and_validate`, `_sync_headless_bilingual`, `_sync_spanish`, `_translate_spanish` all patched to raise; delivery still succeeded |
| dry run | `planned_update`, Spanish `planned`, zero item writes |
| held (`needs_input`) | city `held`, report `failed`, zero item writes |
| service down | city `failed`, `provider_unreachable`, zero item writes, no writer call |

The same file also runs the plain path through the real in-repo `sync()` — with
only the writer and the translation lane stubbed — and asserts one item with
both locales, `generation_mode: llm_authored_grounded` and the existing
`GENERATOR_VERSION`, so the default path's item shape is unchanged.

## What this lane does not do yet

* The weekly wrapper is unchanged; the cutover is a separate change after the
  host configuration above and a disposable proof.
* `--all-cities --editorial` would request 9–18 paid generations in one run.
  Nothing rate-limits or budgets that yet; the cron should not be pointed at it
  until one city has been proved.
* The adapter does not check the manifest's `expiresAt`; the caller records it
  in the `editorial` block and the policy for a stale composition belongs with
  the caller.
* If Wix's schema read or item match would fail, the generation has already been
  paid for. A cheap pre-read before composing would avoid that; it is not done
  yet because the in-repo path reads the item before writing too.
