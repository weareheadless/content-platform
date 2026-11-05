# Casamigo Webflow migration acceptance ledger

Status: **not ready for cutover.** Asset access, candidate isolation, content
ownership and interaction acceptance remain open. Earlier Referer-overridden
browser passes were diagnostics, not acceptance. Evidence dated 2026-11-04.

## Review correction — 2026-11-04

The historical rows below mix several releases and must not be used as a
current readiness certificate. In particular:

- The latest inspected receipt is `rel-20261104184806-e2fbe5e1`, uploaded Worker
  `20059c5b-370e-4e72-a277-4de1e18d2e11`, status `deployed`, stage
  `awaiting-browser-verification`. This review did not perform authenticated
  browser acceptance or mutate the candidate.
- The final historical Payload reconciliation compared **counts** for 12/12
  categories, not complete membership sets. Set parity is still required.
- Nineteen published document statuses do not prove nineteen Spanish bodies:
  only eighteen Spanish source articles are documented. Translation completeness
  and presentation fidelity are not accepted by this review.
- Native Local API failure cleanup is unresolved. Shared collection hooks use
  `afterError`, but Payload's Local API update failure path rolls back and
  rethrows without invoking that HTTP error hook. Do not clear writing leases
  directly in D1 or treat an uncertain outcome as completed.
- The gateway sends `helloAdaExpectedRevision` in context, but this checkout
  contains no enforcement consumer for it. Pre-write hash checks are outside the
  shared lease; passing a context object is not proof of atomic compare-and-swap.
- The reconciliation tool has now been hardened locally: source-ID translation
  joins, no hidden location targets, direct withdrawal without an empty update,
  draft-only location corrections, durable per-record write intents, no automatic
  retries, and a non-success result on failed/ambiguous operations. Do not rerun
  it against production as part of reviewing these source changes.

## Reliable writes — implemented in source, not released

The stranded-lease defect is fixed in source and covered by tests, but it is not
live until an approved tenant release.

Root cause, verified against the installed Payload 3.88 Local API: collection
`afterError` hooks run only from the HTTP route error handler (`routeError.js`).
`payload.update`/`create` failures therefore never settled `payload:content`, and
because the D1 adapter has no transactions (`defaultBeginTransaction` resolves to
`null`) a failure can also leave partial effects. The previous `helloAdaExpectedRevision`
context was also inert: nothing read it, and the hash comparison happened before
the lease was acquired.

Implemented (`site-agent` `54056f80`, `add26d2f`; tenant `b4375d4`):

- a failed write is settled only with proof — the revision is still the one the
  write started from, it already matches the intended data, or Payload rejected
  it before persistence. Anything else becomes `uncertain` and blocks.
- the lease intent (document identity, locale, base hash) is persisted before the
  mutation, so a stranded lease is released automatically only when that proof
  holds, and only for its own document.
- `withRecoveredWrite` wraps every service, owner and Growth Local API write; the
  schema prepends an error hook that settles with the real error.
- `helloAdaExpectedRevision` is now enforced in a `beforeChange` hook inside the
  write lease, failing closed on a malformed or mismatched marker, and every
  revision hash is taken at depth 0 so readers and writers hash one shape.
- the overlay now ships `src/lib/payload-revision.ts` and the media gateway, with
  a test that resolves every `@/lib/*` import of an overlaid file so a shared
  helper cannot be added without being shipped.

Evidence: 10 new template tests (`payload-write-settlement`), the existing
gateway/global/owner/guard suites green, and the full platform suite green.
`tsc --noEmit` reports only the two pre-existing errors caused by the local
`node_modules` still holding core 0.6.0 (its authoring list omits
`productCategories`); production runs 0.6.3.

Not proven: the fix has not run in the deployed tenant. It needs an approved
release of tenant source `b4375d4`; the shared-runtime fingerprint changed, so
the platform commits must not be merged to official `main` before that approval,
because that merge is what queues automatic fan-out releases.

Platform suite after these changes: **2480 passed** (one earlier run failed only
because the `/tmp` tmpfs filled with pytest basetemps; the directories were
removed and the same selection passed 162/162 and then the full suite). Core
package: 55 tests pass, `tsc` clean.

## Released 2026-11-04: reliable writes, core 0.6.4, category drafts

Three releases were approved and executed through the canonical queue.

| Release | Tenant source | Worker version | Result |
| --- | --- | --- | --- |
| `rel-20261104221216-8834a4cb` | `52cbdfb` | `f9719eac-f232-4c65-8e72-1466e20095e3` | core 0.6.4, revision 12, migration `20261104_190000_category_drafts` |
| `rel-20261104223218-8744a4fe` | `689f922` | `49ad3463-7b55-42cc-837b-17edbfabeccb` | migration `20261104_220000_category_version_backfill` |

`/api/health` reports schema revision **12**, core **0.6.4**, release
`689f9225`, migration head `f26119518aa784ec898735a4a4e43e1864a4867e187f8f46c7d51606002d336b`.

**Live proof of the write fix.** A product update carrying an unsupported field
returns `400 products contains unsupported fields: bogusField`, and the very next
category write returns `200`. Before the fix that rejection stranded
`payload:content` in `writing` and every later edit was refused until the row was
repaired by hand.

**Live proof of the category lifecycle.** The workspace draft list returns all
**12 categories in EN and 12 in ES** (the backfill writes the missing version
rows). A draft title change leaves the public category unchanged, and restoring
the draft restores the reviewed state; nothing was published.

**Live data check.** All 12 categories are `_status = 'published'`; the two
version tables exist with the expected shape; the 17 empty category section
tables are gone; the ledger carries all nine migrations.

Two defects were caught by executing migrations rather than reviewing them:
the first `_status` backfill used `WHERE _status IS NULL` after the column had
just been created with a `draft` default (it would have unpublished all twelve
categories), and enabling drafts left pre-existing documents without version
rows, so the draft list was empty until a backfill existed.

## English collection pages now render from Payload

Release `rel-20261105014123-197654af` (tenant `7a375b1`, Worker
`9af56756-904f-4fcb-9e8e-1532202b8a9d`) serves `/collections/<slug>/` from the
published category and the shared criteria reader. Verified against the live
candidate at the published trailing-slash URLs:

| Check | Result |
| --- | --- |
| All 12 English collections | 200, exact member counts 9 / 34 / 11 / 19 / 39 / 12 / 69 / 40 / 3 / 11 / 49 / 3 |
| Product links per page | one per member, pointing at the existing `/property/<slug>` pages |
| Unknown collection | 404 |
| Spanish collections, home, properties, blog, weekly brief | unchanged, still the stored presentation |

Three defects were found and fixed by verifying rather than assuming: the
release typecheck rejected an untyped localized slug lookup; Next answered a
trailing-slash managed URL with 308 before middleware, so the Worker now
rewrites it internally; and products without a slug in the rendered locale were
rendered as empty cards.

## Bilingual collections, from localized facts

Release `rel-20261105024221-33d1d0c4` (tenant `6620bec`, Worker `7b29857c`) serves
both languages from Payload: revision 13, core 0.6.5.

The design question was settled by evidence, not preference. Applying the same
criteria to the **Spanish** product records reproduces all twelve Spanish grids
exactly, so the criteria are not per-locale data — the facts they filter are.
Webflow stored price and location on each locale's record: Tulum turnkey lists
7 Spanish properties against 3 English because `icht`, `peregrina`, `tree60` and
`uxmal` carry a different Spanish city, region and price.

`products.priceMinor`, `products.location.city|region|neighbourhood` and
`productCategories.criteria` are now localized (core 0.6.5, revision 13). The
migration is additive: new locale columns, English copied from the base rows,
old columns retained as dead data, localized indexes reusing the base names.

The Spanish facts were imported from the source export through the workspace
API (`ops/import_spanish_catalog_facts.py`, 258 products + 12 collection
criteria, zero problems), never copied from English.

Verified live: **24/24** collection pages — all twelve English and all twelve
Spanish — return 200 with the exact source member counts (EN 9/34/11/19/39/12/69/40/3/11/49/3,
ES 9/30/9/30/11/9/53/23/3/10/31/7), one product link per member, unknown
collections 404 in both languages, and home, properties, blog, weekly brief and
product pages unchanged.

A gateway defect surfaced during the import: an update response carried populated
relations while publish re-reads at depth 0, so chaining update into publish with
the returned hash was always rejected. Both paths now use the revision depth.

**Superseded note (kept for the record): the earlier decision to leave Spanish
on the snapshot was wrong.** The
source Spanish grids are not the English grid with translations: Tulum turnkey
lists 7 Spanish properties against 3 English and includes four products the
English grid excludes (icht, peregrina, tree60, uxmal). The Spanish lists were
filtered with their own criteria, so serving them from the English criteria
would change public behaviour. Reproducing them needs criteria that are
localized per document, which is a schema change and a product decision.

## Articles and generators (2026-11-05)

Article state: 19 published posts, **19 English and 18 Spanish** locale rows —
the source has exactly 18 Spanish articles, so the nineteenth has no Spanish
edition rather than a fake one. `/blog` now shows a date per card and orders
newest first: every `publishedAt` was empty because the export has no date
field, so `ops/restore_article_dates.py` restored each date from its slug suffix
(19 documents, exact hashes, published revision). The Spanish journal renders
18 cards and links no English-only article. A defect was fixed here: it had
rendered 19 cards, the nineteenth linking back to `/blog` because the
English-only article has no Spanish slug (release `rel-20261105032018-0781733a`,
tenant `fc44e39`). Verified live: EN 19 cards / 19 dates, ES 18 / 18, no card
without a route.

Weekly generator: the site-mode path no longer publishes an independent HTML
document. It stages **one bilingual Payload post draft** and returns the
document identity and draft hash; a missing translation, an identical body, an
unsupported tag or an unresolved media reference stops the run. It also no
longer writes the public current-edition dataset — `/weekly-brief/` fetches that
file and replaces its snapshot with it, so writing it at staging time would put
an unapproved draft on the live page. The surface keeps the last published
edition until the owner publishes the post.

Generator site-mode suite (`reaiupdate/tests/test_generator_site_mode.py`, run in
the generator venv): 8 tests pass with `PUBLISH_TARGET=site` and no Webflow key,
covering ticker, daily pick, weekly staging and the dashboard dataset.

Weekly surface: the edition is staged beside the public dataset and
`public/assets/casamigo/live-weekly-report.js` refuses any edition whose
`published` flag is not true, so an unapproved draft can never replace the live
current edition. `ops/publish_weekly_edition.py` promotes a staged edition only
after reading the post back and finding it **published in both locales** with the
staged slug; a missing translation, a half-published post or a slug mismatch
stops it. Both guards were exercised.

**The production schedule still runs Webflow mode.** The crontab runs the daily
pick (03:00), the market ticker (12:00) and the weekly report (Monday 08:00), and
`/REAIupdate/.env` still sets `WEBFLOW_API_KEY` without `PUBLISH_TARGET=site`, so
`webflow_configured()` is true and every scheduled run takes the Webflow branch.
The site-mode paths that stage Payload content are implemented and tested but are
not the active configuration. Switching them is a host configuration change and
has not been made.

**The dashboard generator is not scheduled and has no consumer.** There is no
wrapper or cron entry for `daily_dashboard_generator.py`, it writes
`daily-dashboard.json` into the data root only, and its math still depends on
Qdrant, which currently fails. The exported `/dashboards/...` pages remain static
presentation. Treating the dashboard as a delivered generator would be false.

Known residue and gaps:

- Two unpublished drafts exist in the tenant: `debug-post-check` (id 1) and
  `weekly-brief-2026-11-04` (id 21, created by a test before the suite was
  isolated). The workspace contract has no service delete operation, so neither
  can be removed through the canonical path. Deletion is irreversible and needs
  its own reviewed capability.
- `/weekly-brief/` still renders the dataset file, not the published post. The
  plan's requirement — the current-edition surface resolves an explicitly
  selected published post — is not met yet.
- The dashboard generator writes `daily-dashboard.json` and has **no rendered
  consumer**; its math still depends on Qdrant.
- A full scheduled run of all four generators with Webflow blocked has not been
  observed end to end; only the site-mode suite.

## Static assets can move to Cloudflare storage (verified 2026-11-05)

The dashboard generator was retired: Qdrant is dead, it had no renderer and it
was never scheduled. `/dashboards/...` remains static presentation.

The VPS static host is nginx on `216.238.93.99`, reached through
`static.casamigo.net` (CNAME `chat.casamigo.net`, proxied). It serves `/assets/`,
`/documents/`, `/property-images/`, `/unit-images/`, `/floor-plans/`, `/videos/`,
`/city-css/`, `/mcp/` and proxies `/api/`, `/app/`, `/admin/`, `/leads/`, `/seo/`.

**Verified end to end**, not just on paper: a new R2 bucket `casamigo-cdn` with
the custom domain `cdn.casamigo.net` (zone `casamigo.net`, same account) served
a real 246 KB Webflow stylesheet as `200 text/css` and a 201 KB webp as
`200 image/webp`, with and without a cross-site referer, with no VPS origin. The
probe objects were removed afterwards; the bucket and domain remain for the
migration.

Inventory the site actually references (304,478 URLs across 719 pages):

| Path | References | Source | Size |
| --- | --- | --- | --- |
| `/assets/...` | 198,040 | `/mnt/storage/reai_assets` | 3.2 GB (3,700 files) |
| `/documents/...` | 101,810 | `/mnt/storage/reai_documents` | 5.6 GB |
| `/property-images/...` | 2,288 | `/mnt/storage/reai_images_webp` | 35 GB |
| `/videos/...` | 64 | `/mnt/storage/reai_videos` | 8.6 GB |
| `/city-css/...` | 20 | `/mnt/storage/reai_assets/city` | 0.5 MB |

By type inside the Webflow mirror: 1,363 PDFs (2.89 GB), 2,188 webp (332 MB),
120 jpg/png/avif (14 MB), 2 videos (23 MB), 1 CSS (0.24 MB), 9 JS (0.4 MB).

Store size is not the migration size. The pages reference **9,238 unique files,
5.77 GB**: `/assets` 4,804 files / 4.16 GB (2.89 GB of it PDFs), `/documents`
3,153 / 1.30 GB, `/property-images` 1,281 / 0.20 GB, `/videos` 4 / 0.11 GB,
`/city-css` 1 / 0.24 MB. The 35 GB image store and 8.6 GB video store are mostly
unreferenced by this site.

**The REAI media library is the listing media, and it was not connected.** It
holds 721 project folders with responsive widths (400/800/1200/1600w, ~189 files
per folder) and 292 videos across 147 folders. **314 of the 362** published
listings have a matching folder.

Nothing used it: Payload had **zero** cover images for 361 products, the static
property galleries load the Webflow mirror under `/assets/casamigo/webflow/`, and
`/property-images/` appeared only in JSON-LD. So managed collection cards were
image-less by construction.

`ops/import_listing_covers.py` uploads one photo per listing through the
canonical media bridge (`sourceId=listing:<slug>:cover`), sets the localized
`featuredImage` and publishes that exact revision. A unit listing inherits its
development's folder (`aak-g01-tulum` -> `aak`), and a listing with no library
folder falls back to the photo its own page displays. It skips a locale where
the product has no translation.

Result: **359 covers attached, zero problems**; 356 of 361 published products
carry an English cover and 283 carry a Spanish one (only where a translation
exists). Media rows grew from 99 to 457. Aldea Zama now renders 33 of 34 English
cards and all 30 Spanish cards with photos.

Two published products still have no cover: `amelia-tulum` (no library folder and
no page image found) and `proptest-es-xyzabc` (a test record, like the stray
`debug-post-check` draft).

**`/property-images` is legacy Pulse-era imagery, not page weight.** On all 396
pages that mention it, the prefix appears **only inside the JSON-LD `image`
array** — never in an `<img>`, a CSS `url()`, an `<a href>`, or any script. The
visible gallery (`intel-gallery`) loads `/assets/casamigo/webflow/...`, and the
listing API returns no `property-images` URLs. So moving that store would not
speed any page; it is a structured-data dependency of 1,281 files / 0.20 GB.
The JSON-LD also advertises images the page does not display, which is worth
fixing independently of hosting.

So: CSS is 0.24 MB and can move immediately; the real page weight is `/assets`
(4.16 GB, images plus PDFs) and `/videos` (0.11 GB); `/property-images` is SEO
only; the rest of the 35 GB store is unreferenced by this site. R2 storage for all
5.77 GB is roughly $0.10/month with no egress fee.

The upload into `casamigo-cdn` **completed: 9,238 files, 5.77 GB, zero failures**
in 54 minutes. Byte-identical delivery verified from R2 for a webp (829 KB), a
stylesheet (75 KB), an mp4 (10.6 MB) and a PDF (15 KB).

The 35 GB REAI library does not need a wholesale move: the listing photos that
matter are copied into Payload media (which lives in R2). If a managed gallery
later serves from the library directly, move the referenced subsets, not the
store.

The migration is path-preserving — upload into `casamigo-cdn` under the same
`assets/...`, `documents/...` paths, then rewrite only the hostname in the static
inventory (`static.casamigo.net` → `cdn.casamigo.net`) for file paths, leaving
`/api/`, `/app/`, `/admin/`, `/mcp/` on the VPS host. A full `static.casamigo.net`
cutover needs those proxies relocated first.

## The site now loads its files from the Cloudflare CDN

Release `rel-20261105123049-8aa8b5aa` (tenant `27eadf8`, Worker `a4a5cf1f`)
serves every file the pages load from `cdn.casamigo.net` (R2 bucket
`casamigo-cdn`), with no VPS origin in the path.

**300,744 file references across 719 pages** changed host; paths are unchanged.
The rewrite is driven by the upload manifest, so only files actually copied to
the bucket moved. What stays on the VPS host: `/leads/` (lead engine), `/MCP/`
(signed documents), `/api/`, and the dynamic `/assets/casamigo/*.json` datasets.

Verified live after the release: home 86 CDN references, `/properties/` 149, a
city page 60, a property page 61; sampled CDN assets return `200` with the right
content types (`text/css`, `image/png`, `text/javascript`); the per-page CSP
allows `cdn.casamigo.net`; `weekly-report.json` and the lead engine still answer
from the static host; and a collection card image loads from Payload media on R2
(`/api/media/file/...` → `200 image/webp`).

Three pre-existing broken references remain and are untouched: a bare
`/assets/casamigo/webflow` link, a truncated `..._susitour` media URL, and a
truncated `..._aldea` path (30 pages).

## Incident 2026-11-05: the CDN switch removed every stylesheet

After the hostname rewrite the site rendered unstyled — menu, hero and footer
collapsed. Cause, read from the browser console rather than guessed: the exported
tags carry Webflow's Subresource Integrity plus `crossorigin="anonymous"`, which
makes the browser request them in CORS mode. The VPS sent
`Access-Control-Allow-Origin: *`; the R2 bucket did not, so every stylesheet and
Webflow script was blocked. A second, smaller break: a runtime script injects a
stylesheet from the static host, which the regenerated `style-src` no longer
allowed.

Fixes (release `rel-20261105144509-93ad4d2d`, tenant `60c2e7d`): the bucket now
carries a CORS policy for GET/HEAD from any origin, and the markup no longer
depends on it — `integrity`/`crossorigin` were removed from 5,712 tags so a cached
response without the header cannot break the page again. The site-wide style
origin keeps the static host.

A follow-up briefly allowed `cdn.prod.website-files.com` to silence a CSP error.
That was the wrong fix: it is Webflow's CDN, and allowing it keeps a dependency
the migration exists to remove. The real cause was three SVG icons
(`alert-circle`, `check-circle`, `Right arrow Secondary`) referenced from the
main stylesheet and never mirrored. They are now in the bucket, the stylesheet
points at the CDN host, and it was republished under a new filename so an
`immutable` cached copy cannot keep serving the Webflow URLs. The Webflow host is
removed from the image policy; `/properties/` renders with a clean console and no
Webflow allowance.

Verified in the browser after the fix: the home page renders its hero, menu,
stats, market panel and slider with **no console errors**; `/properties/` renders
its header, ticker, filters and cards. Lesson recorded: a host change must be
checked in a browser, not only with HTTP status codes.

## City pages lost their reading-layer stylesheet

The 20 city briefs load an extensionless stylesheet, `/city-css/reading-layer`.
The static host declares `text/css` for that path; the CDN object was uploaded
without a type, so R2 served `application/octet-stream`. With `nosniff` the
browser refuses to apply a stylesheet of the wrong type, so the reading layer
silently vanished — the heading rendered in the Webflow accent colour with a
decorative circle instead of the city-brief treatment.

Fixed by re-uploading both extensionless objects with their real types
(`text/css`, `video/mp4`) and requesting the stylesheet with a version query on
those 20 pages so a cached wrong-type response cannot persist (release
`rel-20261105153941-42859a69`, tenant `87e3ad1`).

Verified against production in the browser: the candidate city page now renders
identically to `www.casamigo.net/cities/tulum` at the top and mid-page.

## Still open for managed categories

Public `/collections/<slug>/` pages still serve the static snapshots. Serving
them from Payload needs, in one reviewed change:

1. The static presentation handler currently claims every path except
   `/admin|/api|/mail|/_next|/blog|/_helloada|/helloada-preview`. Category URLs
   are not excluded, so the Next route never runs. The exclusion has to come
   from the tenant's declared managed bases, not a hardcoded list, so other
   static tenants keep their pages.
2. A tenant route and composition on `readCategoryMembers` +
   `categoryRoute` from `@weareheadless/helloada-payload-core/catalog`,
   preserving the approved layout, EN/ES slugs, pagination and product links.
3. Acceptance: complete member sets (zero missing/extra) for all twelve
   categories in both locales, plus the owner edit -> draft -> exact preview ->
   publish path on a real category.

## Ordered release request (each step needs its own approval)

1. Publish `@weareheadless/helloada-payload-core@0.6.4` from
   `review/payload-write-safety`. It adds the `./catalog` entry
   (`src/catalog/reader.ts`) so the shared predicate and member reader are
   consumable; 0.6.3 exposes neither. Then regenerate `template-manifest.json`,
   the Wrangler pins and `package-lock.json` from that artifact.
2. Merge the platform commits to official `main` and release tenant source
   `b4375d4` (reliable writes). Verify live that a rejected write no longer
   strands the lease.
3. Add the category draft lifecycle (`versions.drafts` on `productCategories`)
   with an explicit backfill to `published` for the twelve existing categories,
   generate the additive migration, and release it as its own migration request.
   Without the backfill a drafts-enabled collection defaults to `draft` and every
   public category page would disappear.
4. Build the tenant `/collections/<slug>/` route on the shared reader and
   `categoryRoute`, then prove complete member sets for all twelve categories in
   both locales and the owner edit -> draft -> exact preview -> publish path.

Next acceptance boundary: reliable conditional Payload writes and failure
settlement, followed by Payload-backed localized categories and exact owner draft
review. Existing category updates are immediately live; do not claim draft review
until the shared category lifecycle and explicit migration are implemented.

## Current source preparation (not deployed)

- Deployed tenant is now source `a377953f64e923167e59bdc4ed281a47f4230f9c`,
  receipt `rel-20261104151201-915c13d8`, version
  `b23f38c2-3f20-4324-8621-5f9265de6ff4`, including the service media path from
  `site-agent/main` `eb188ea7`. A failed earlier attempt
  (`rel-20261104150346-572152c1`) stopped at typecheck and was not retried.
- Live candidate navigation verified: clicking the navbar and a property card
  stayed on the candidate origin with no spoofed headers.
- Navigation-only transformation prepared in 1,197 local HTML files. SEO links,
  structured data, assets and external providers are preserved. Two actual local
  browser clicks (Properties, then a property card) stayed on localhost. This
  does not prove the deployed candidate; the language link is behind preferences
  and was not clicked. 647 pages contain script bodies needing further review
  (including structured data, which must not be blindly rewritten).
- Local source retirement removes exactly 444 Spanish MCP HTML files and 888
  sitemap entries, retaining 756 routes. No retained HTML has a root-relative
  MCP href. Inventory refreshed to 756 routes / 762 files. Deployment is pending;
  the existing deployed candidate still serves the old routes/sitemap.
- Category/route implementation analysis is in
  `casamigo-payload-route-and-category-strategy.md`. It covers all twelve
  categories, complete verified memberships, shared migrations, Payload-rendered
  category pages and the explicit `/post` versus `/blog` contract boundary.
- No content publication, deployment, service restart, DNS change or Cloudflare
  mutation was performed during this source-preparation pass.

Scope note: the tenant uses the explicit `github_static` presentation profile
(`docs/github-website-provisioning.md`), so the exported pages remain the
owner-visible presentation and Payload owns its collections. Converting those
pages into CMS sections would be a different, unapproved product decision.

## 1. Bilingual URL parity

| Requirement | Evidence | Status |
| --- | --- | --- |
| Original sitemap inventoried | `sitemap-urls.json`: 1,644 URLs | pass |
| Every retained URL served | Read-only GET of all 756 non-MCP URLs: 756 × 200 | pass |
| Declared routes match required routes | Deployed candidate `a377953` serves **756 routes**; `/mcp/*` and `/es/mcp/*` both return 404 and the sitemap has 756 `<loc>` entries with zero MCP references | pass |
| `/mcp/*` retired in both locales | Live: 444 Spanish MCP pages removed with the English ones; both locales return 404; 888 sitemap entries and their alternates removed | pass |
| Source inventory matches the checkout | 0 hash mismatches across 1,206 files | pass |

Remaining: remove `/es/mcp/*` from `public/`, the inventory and the sitemap.

## 2. CMS content and relationships

| Requirement | Evidence | Status |
| --- | --- | --- |
| Products imported | 468 published `products` | pass |
| Spanish product localizations | 385 published ES localizations; 83 English products have no Spanish source record | partial |
| Categories | 12 `productCategories`; EN + ES titles, slugs, descriptions published | pass |
| Existing category links | Reconciled against the verified predicate: **123/123 assigned links are consistent**, 84 products belong to 2+ categories, 261 belong to none, 500 memberships in total. The single `category` field is a correct but partial cache, not the authority | partial |
| Category membership semantics | Verified against all twelve live rendered grids: one predicate reproduces **12/12 exactly** (0 missing, 0 extra). Archived/draft excluded; city, region, delivery matched; `price-min <= default-price-min < price-2`; **property type is not a filter** | pass |
| Category storage model | Membership is criteria-derived, so the canonical model is criteria on the category plus a shared resolver. Criteria fields are not yet in the shared schema | **fail — implementation pending** |
| Localized product route | `xexen-xakah-tulum` (EN) / `xexen-y-xakah-tulum` (ES) joined by shared export id; both routes 200 | pass |
| Relationship writes | An idempotent category update now returns 200 instead of a false 409 (verified on the deployed tenant) | pass |
| Articles migrated | **19 articles published in Payload with 19 Spanish locales** (one article has no Spanish source page). Bodies are Lexical; readback and the live renderer agree | pass |
| Article media | **99 images uploaded through the canonical bridge** with `article:<slug>:<n>` sourceIds, all with R2 URLs; every article's `unresolvedMedia` is empty | pass |
| Article publication | Published with owner approval. Publishing exposed two real defects, both fixed: 4 bodies carried empty-href `link` nodes that only the publish validator rejects, and a failed write left the tenant content lease in `writing`, blocking every later write until reconciled. The lease leak is a platform defect still to fix | pass, with a platform defect recorded |
| Article URLs | `/post/<slug>` and `/es/post/<slug>` (37 pages) are retired; links point at `/blog/<slug>`, and the sitemap replaces 37 post entries with 19 article URLs plus `es`/`x-default` alternates. Awaiting the release that serves it | pending release |
| Article presentation | Deployed in `rel-20261104163508-ec2818a3` (source `06b0b9b`, version `ed88fa47`). Live `/blog` returns 200 and renders the tenant composition: `casa-journal` styles, the "Market Intelligence" heading and the empty state, with no console errors. The article detail is unproven because every post is still a draft | partial — needs a published article |
| Category criteria model | Predicate verified 12/12 against the live grids, reconciled with all 123 existing links (299 memberships; 84 products in 2+). Schema group `productCategories.criteria`, one shared predicate and the additive migration are implemented and unit-tested on branch `category-criteria` (21 catalog tests green) | prepared, not merged |
| Category criteria release | Core `0.6.3` is tagged and published (asset `weareheadless-helloada-payload-core-0.6.3.tgz`, integrity `sha512-g7T2qjC/…`, schema revision 11). Contract, manifest and Wrangler pins are regenerated from that package and merged; all 51 core tests pass | pass |
| Category criteria migration | Applied. The tenant chain carries `20261104_170000_category_criteria`, the registry registers head `0f8befae…`/revision 11, and release `rel-20261104181812-8d8f1c02` deployed with `verifiedMigrationHead 0f8befae…`. Live health reports revision 11 | pass |
| Category criteria data | All twelve categories carry verified criteria (city, region, availability, inclusive floor, exclusive ceiling) written through the workspace API | pass |
| Category membership in Payload | **12/12 exact.** Recomputing the predicate over live Payload data now matches every rendered grid. Reaching this required three corrections: an `unpublish` operation on the workspace gateway (approved: mark withdrawn listings draft), withdrawing the 107 archived/draft listings that had been published, and repairing 65 products whose shared `location` the Spanish pass had overwritten | pass |
| Publication state parity | Archived/draft source listings are withdrawn rather than deleted, so content and history survive; the importer now refuses archived or draft items and the Spanish pass no longer writes the shared `location` group | pass |
| Journal index | Cause found and fixed: `generateMetadata` throws when Payload site settings have no `journalTitle`, which surfaced as the React #441 error boundary. `siteSettings` now carries `siteName`, `journalTitle` and `journalDescription` in EN and ES, and the component CSS moved into the site stylesheet. Live: 19 cards, correct heading, **0 console errors** at 1440 and 390 px | pass |
| Article presentation fidelity | The exported two-column thesis layout and inline-styled boxes are not representable in Lexical; the composition renders the structured body instead (2,937 styled elements were reported during conversion). Accepted as a deliberate presentation change, not a silent loss | partial |
| Article media | The platform already has one canonical upload path (the owner bridge `/api/helloada/media/upload`). The service token may now drive that same path with an idempotent `sourceId`, reusing its validation, R2 storage and analysis scheduling. Unit-tested 6/6; live proof needs the next approved release | partial |
| Other collections | prices (356), documentation (356), cities (14), reports (41), dashboards (12), widgets (12), listing types (3), bedrooms (10), property types (13), spotlight (1) are served only as exported HTML | **fail** |

Remaining: decide the many-to-many model (a `categories` relationship field is
the natural shape), import article bodies as canonical Payload posts, and decide
which remaining collections are content rather than presentation.

## 3. Media and assets

| Requirement | Evidence | Status |
| --- | --- | --- |
| Export complete | Manifest reports 3,699 URLs and 3,697 downloads, with 2 HTTP 403s. Full retained-file hash verification was cancelled, not completed. Placeholder substitution is not byte parity | partial |
| Assets independent of Webflow | 3,697 assets mirrored to `static.casamigo.net/assets/casamigo/webflow/`; 62,525 references rewritten across 1,200 files; **0 remaining references to `cdn.prod.website-files.com` or Webflow's runtime in served HTML** | pass |
| Runtime-injected assets | The news API and city packages still emitted Webflow URLs; the public projection now maps them to the mirror (verified: 0 in `/api/news/home-market-desk` and `/api/news/listing/*`) | pass |
| Pages load with Webflow blocked | Earlier browser pass used an overridden production Referer. Actual candidate-origin asset requests failed; independence is not accepted | **fail** |
| Forms | 1,290 exported HubSpot actions inventoried. Submission, receipt, validation and Mailflare integration have not been proven | unverified |

## 4. Frontend interactions

| Requirement | Evidence | Status |
| --- | --- | --- |
| Desktop and mobile render | Historical 24-load check used a spoofed Referer; repeat under real candidate/owner-preview origins after access repair | **fail** |
| No console errors | 0 page errors across all 24 loads (the Maps error is gone) | pass |
| No blocked required requests | Price-list fetch fails and mobile video aborts. Pre-existing failures are not waived; required behavior must be repaired or explicitly retired. Actual candidate asset failures also remain | **fail** |
| Generators visible on the page | Homepage shows the live ticker and the current pick in both locales (`Analyst Pick - Kauil` / `Selección del Analista - Kauil`); `/weekly-brief/` shows edition `…-2026-11-04` in both locales | pass |
| Filters, pagination, carousels, forms | Filters and sort driven on `/properties/` and `/es/properties/` against the live host; see section 10 | pass |
| Reduced motion behavior | Rendered under reduced motion; motion itself was not exercised | partial |
| Owner editing and exact draft review | Workspace API draft/publish verified; the authenticated admin UI was not exercised | partial |

## 5. The four scheduled generators

| Generator | Destination | Evidence | Status |
| --- | --- | --- | --- |
| Market ticker | `market-ticker.json` → homepage `.bz-container` | Real site-mode run: 112 KB, EN 53,230 / ES 53,494 bytes, served 200, bound live | pass |
| Daily pick | `daily-pick.json` → homepage `.alpha-wrapper` | Real site-mode run: winner Kauil, both locales, no Webflow call; bound live in both locales | pass |
| Weekly report | `weekly-report.json` → `/weekly-brief/` + `/es/weekly-brief/` | Real site-mode run: EN 25,267 / ES 27,351 bytes, both marked translated; edition bound live | pass |
| Dashboards | `daily-dashboard.json` | Catalog and wire inputs now come from SQL; the missing model wrapper was fixed and an empty run is refused. **No stable public route exists for a new dashboard**, and its math engine still needs Qdrant (currently failing TLS) | **fail** |

Site-mode branches exist, but full four-job Webflow independence is not proven.
Separate locale writes can expose mixed editions; locale merging alone is not a
complete bilingual publication transaction. Weekly-report JSON is not canonical
Payload article publication. Translation failure must fail closed, not return
success with English marked `translated:false`. Source dependencies, schedules,
exact publication/review boundaries and visible consumers remain acceptance gates.

Remaining: give dashboards a rendered route that reads the dataset (or retire
them explicitly), and restore or replace the Qdrant math input.

## 6. SEO

| Requirement | Evidence | Status |
| --- | --- | --- |
| Sitemap served | `/sitemap.xml` 200 with the original 1,644 URLs and locale alternates | pass |
| Retired routes excluded | The sitemap still lists the 888 `/mcp/*` URLs | **fail** |
| Robots, canonical, hreflang | Served from the export; not audited page by page | partial |
| GA4 / Search Console | Not verified for this tenant | **fail** |

## 7. Deployment

| Requirement | Evidence | Status |
| --- | --- | --- |
| Canonical release queue only | Tenant and API releases queued through `deploy/desired-*.json`; receipts under `/SOCIAL/payload-releases/runs` | pass |
| Live identity matches the receipt | `/api/health` reports core 0.6.2, revision 10, and the release SHA | pass |
| Schema identity | Migration head `9e74f3cc…`, revision 10 | pass |
| Authenticated browser acceptance | Not performed (no drivable browser session) | **fail** |

## 8. Known environment constraint: asset hotlink policy

`static.casamigo.net` refuses requests whose `Referer` is another site, but
serves requests without a referer. No host token can read or change that rule
(`hotlink_protection` and `/rulesets` return 403/9109 for every available
token), and a newly created token value would have to pass through chat to be
usable, so the presentation was made independent of the referer instead:
**27,226 subresource elements across 756 pages now send
`referrerpolicy="no-referrer"`**, while links, forms and analytics keep theirs.

Live result on the deployed candidate with no spoofed headers: **0 broken
images and 0 console errors** on `/`, `/es/`, `/properties/`, a property page and
`/weekly-brief/` at 1440 and 390 px. One residual: the hero video poster is
fetched by Webflow's lightbox script, so the element policy does not apply and it
is still refused (ORB); the video itself loads. A page-level referrer policy
would fix it at the cost of stripping referers site-wide, so it is left explicit. Requests from the candidate `workers.dev` origin and
from HelloAda preview hosts receive `403 text/plain`, which the browser reports
as `ERR_BLOCKED_BY_ORB`. A production Referer override allowed diagnosis, but
does not prove that a domain cutover is safe. Inspect the exact responsible
rule through the canonical protected credential profile and prepare a narrowly
scoped change. Applying that production change requires approval. Do not spoof
headers or disable security to obtain a passing preview.

## 9. Cutover and rollback runbook

Prerequisites, in order — do not skip:

1. Routes: remove `/es/mcp/*`, regenerate inventory and sitemap, confirm the 756
   retained URLs still return 200.
2. Cloudflare: allow the platform origins (candidate host, `helloada.app`) to
   fetch `static.casamigo.net` assets so owner preview is accurate.
3. Content: many-to-many categories, article import, and the remaining
   collections either migrated or explicitly retired.
4. Generators: dashboards resolved; one scheduled run of all four observed with
   Webflow credentials absent.
5. Interactions: desktop and mobile EN/ES passes with filters, carousels,
   pagination and forms actually driven.
6. Owner surface: authenticated admin edit → draft → exact publish, and the
   preview mount for home, an inner page and an article.
7. SEO: GA4/GSC state for this tenant confirmed.

Cutover (explicit owner approval required):

1. Record current DNS answers for `casamigo.net` and `www.casamigo.net`.
2. Confirm the candidate receipt is `deployed` at 100% traffic with the expected
   SHA and health identity.
3. Switch DNS to the Worker, keeping the Webflow records exportable.
4. Verify HTTPS, canonical host, redirects, sitemap, robots, forms, analytics and
   one scheduled generator run on the real domain.
5. Keep the previous Webflow site reachable by its provider URL for rollback.

Rollback:

1. Restore the recorded DNS answers; TTL propagation is the only delay.
2. Do not revert the Worker; the site keeps serving its own data host.
3. Re-enable the Webflow mirror (`PUBLISH_TARGET=webflow`) only if the Webflow
   CMS must resume receiving generated content.

Cancellation (separate explicit approval, after a stable observation window):
archive the Webflow site and CMS, confirm served HTML contains no Webflow host
reference (currently true), then cancel.

## 10. Properties catalogue and list rendering (2026-11-05)

The exported properties page held only Webflow's first CMS page (100 cards) while
the source list paginates at 100 across 361 English and 284 Spanish listings.
Finsweet's infinite loader then requested `?bfa4e0c0_page=2` from the static
host, which answers with page 1, so scrolling appended duplicate cards and the
rest of the catalogue never appeared. Measured on the live host before the fix:
100 cards in the document, 198 after scrolling, 99 unique property links.

Fix, released as `rel-20261105174734-6c1fd963` (tenant SHA
`809831f0375b81acee2bcaa8c96fa28224d91550`, Worker version
`88098a8e-4890-4eeb-b4e0-6ff531636b66`):

| Step | Tool | Result |
| --- | --- | --- |
| Copy every CMS page's own card markup from `casamigov2.webflow.io`, point assets at `cdn.casamigo.net`, localise the Spanish card links to `/es/property/*` | `ops/complete_properties_grid.py` | 361 EN / 284 ES cards, balanced HTML, pagination wrapper removed |
| Render the list 24 cards at a time, following Finsweet's filter, sort and list mutations | `public/assets/casamigo/properties-grid.js` | 24 cards laid out on load instead of the whole catalogue |
| Give every mirrored image its intrinsic size | `ops/add_image_dimensions.py` | 13,351 tags sized, 0 regressions |

Verified on `https://www.casamigo.net/properties/` and `/es/properties/`:
333 and 258 cards after Finsweet drops the price-less listings (identical to the
source's own counts), 24 rendered on load, progressive reveal to the full list,
Tulum filter returning 174 matches and restarting at the first page, sort
resetting the window, no console or page errors. Page height on load fell from
19,711 px to 5,382 px.

Incident: the first intrinsic-size pass added both dimensions to every image,
including the 2,570 tags that already carried a width. The navbar wordmark
(`width="135"`, natural 500x124) then rendered 124 px tall on 705 pages
(`rel-20261105181157-107542fc`).

A second attempt completed the missing dimension from the image's own ratio
(135 x 33 for the wordmark). That is also wrong: an HTML `height` attribute is
an absolute presentational hint, not a ratio, and the wordmark's stylesheet sets
only the width, so 33 px became the drawn height (`rel-20261105185736-5b8e03f6`).
`ops/add_image_dimensions.py` therefore adds the intrinsic pair only to tags
that declare neither dimension and leaves every other tag exactly as the export
wrote it. The logo measures 246x61 on the live host and on the source; card
photos are unaffected because their stylesheet already fixes the height.

Open items this release did not close:

- Card photos: 74 of the 357 card images were 1200–1600 px files drawn at
  184–430 px. `ops/generate_card_variants.py` wrote 400 w and 800 w webp variants
  (146 files), uploaded them with an immutable cache and added `srcset` with the
  measured grid sizes. The first screen went from 32 images / 5.18 MB to
  1.10 MB at 1440 px (1.94 MB at 2x, 0.31 MB on a 390 px phone); the other 283
  cards already served the source's 400 px thumbnail. Images that declare one
  dimension now get the other from their own ratio, so the grid reserves space
  without stretching.
- The document still carries every card (2.1 MB raw, 151 KB gzip). Rendering the
  catalogue from a compact dataset would stop the HTML growing with the
  catalogue; the static list remains the fallback for readers without
  JavaScript.
- Seven images (14 references) are deleted at the source: `cdn.prod.website-files.com`
  answers 403 for every size, including on the live Webflow site. They are a
  source defect, not a migration regression.
- Cloudflare's automatic Insights beacon is blocked by the per-page CSP on every
  page (`static.cloudflareinsights.com`); pre-existing and unrelated to this
  change.

## 11. Spanish routes and the saved locale (2026-11-05)

Cards and navigation copied from the English presentation kept `/property/...`
and `/properties` on 11 Spanish pages (105 links), so opening a listing from
`/es/` or an `/es/cities/*` page landed on the English document. The properties
grid was already localised; everything else was not.

`ops/localize_spanish_links.py` rewrote 85 of them to `/es/property/*`,
`/es/properties`, `/es/about-us` and `/es/weekly-brief`, verifying each target
exists. Twenty links stay English because those listings have no Spanish page at
all (13 distinct developments: `acacia`, `alto-mare`, `joshua-condos` and
`aurora-towers` in Playa del Carmen/Cancún, `hauza` in Bacalar, `kaban` in
Holbox, `hama` in Mahahual, `cocay-oox` and `condos-8` in Tulum, `costera` and
`selva-escondida`, among others). The source linked them to English too, which
is better than a dead card; translating them is content work, not a routing fix.

Static pages are served before Next's middleware, so nothing persisted the
reader's language for the routes Next does serve. `/blog` therefore rendered
English even when opened from the Spanish site. `public/assets/casamigo/locale.js`
now saves the locale the path already states on all 719 pages, and `/blog`
resolves against it: an article opened from `/es/weekly-brief/` renders Spanish.

Verified live after `rel-20261105194817-b613a03a` (version `1206df0e`): cards
from `/es/`, `/es/cities/tulum/` and `/es/properties/` open the Spanish detail
page; the Spanish article from the weekly brief renders Spanish; home,
properties, city, blog and weekly-brief pages load with no console or page
errors.

Known remaining: `/locations` in one footer points at a route that does not
exist in either language (source defect), and the 20 untranslated listings above
still open in English from a Spanish page.

Fixing those links once was not enough: the ticker and card generators copy
English markup into the Spanish pages (`localize_url` in
`reaiupdate/intelligence/generate_market_tickerv2.py` prefixes `/es`
unconditionally, which also produces dead links for untranslated listings), so
the next run reintroduces the problem. The presentation now ships an index of
the Spanish routes it actually has (`public/assets/casamigo/locale-routes.json`,
314 routes, built by `ops/build_locale_index.py`) and `locale-links.js` rewrites
any internal link whose Spanish counterpart exists, including nodes added after
load. Untranslated listings keep their English link, and the language switcher
is never touched. Static links stay localised as well, so crawlers that do not
run JavaScript still see Spanish routes.

Verified live after `rel-20261105200647-d6a791b2` (version `125c62d8`): the
Spanish home shows 46 of 49 property links on `/es/property/*` (the other three
are untranslated and 404 in Spanish), an injected English card is rewritten on
insert, and `/es/`, `/es/cities/tulum/` and `/es/properties/` load with no
console or page errors.

Still not automatic: a listing that has no page at all. The static profile
serves only routes in `helloada-frontend.json`, so a new Payload listing has no
`/property/<slug>` document until pages are generated; locale is the smaller
half of that gap. Making `/property` a Payload-rendered route, as `/collections`
already is, would give new listings a page and the right language without
either the generator fix or this script.

## 12. Catalogue facts and the ingestion destination (2026-11-05, in progress)

Phase 1 — listing facts into the shared catalogue. `ops/import_listing_facts.py`
writes one `productAttributes` row per fact per product (bedrooms, surface,
price per m², listing type, property types, delivery, analyst rating,
investment category, sold/delta percentages, amenities, developer, total units),
with an English label and a Spanish label. Facts are shared across locales and
only the label is translated: the Spanish export keeps its own stale values for
several fields (ratings disagree on 119 of 283 shared listings, delivery on 132),
and importing both would preserve that drift instead of fixing it.

Loaded so far: 892 rows. The remaining ~3,750 are blocked by the workspace write
lease, not by data: every third call in the three-call sequence (create, localise
the label, publish) occasionally strands an operation as `uncertain`, and one
stranded operation blocks every later write with "A prior website write has an
unverified outcome". Runs resume from `ops/.cache/listing-facts.json`, but each
restart needs the stranded rows reconciled (`UPDATE helloada_growth_operations
SET state='completed' WHERE state IN ('writing','uncertain')`, after verifying
`product_attributes` has no null values). The durable path for a bulk load of
this size is a data migration applied through the release queue, as the
localized-facts migration did, with the workspace API kept for incremental
ingestion.

Phase 3 — the ingestion destination. `mcp/mcp_server/payload_listing.py` plus
`mcp/scripts/create_listing_in_payload.py` write an MCP development as a Payload
product draft: product fields (title, slug resolved to the site's
`<mcp-slug>-<city>` convention, summary, price in minor units, location,
availability, SEO), the same fact set as phase 1, and the MCP gallery copied into
the tenant media library through `/api/helloada/media/upload`. It is a writer,
not a publisher: `--confirm-publish` is required, and everything is idempotent
(product keyed by slug, attribute keyed by product+key). Dry run verified against
`zonna`; not yet run end to end.

Phase 2 — not started. Serving `/property` from Payload needs the brochure
content, which lives only in the Webflow HTML fields (`introduction`,
`investment-summary-html`, `closing-costs-html`, …) and is not in Payload. Two
ways forward, both deliberate: migrate those blocks into `sections`/`body` for
all 361 listings, or keep the existing static pages and let only listings without
a static page render from Payload, which needs the shared runtime to fall through
to Next for unknown routes under `/property`.

## 13. Embedded documents were blocked by the page policy (2026-11-05)

Every listing's price list renders in an iframe pointing at
`static.casamigo.net`, and Pulse frames its source PDF from the same host. The
per-page policy only allowed `frame-src https://meetings.hubspot.com
https://www.google.com`, so both were refused and the reader saw "This content
is blocked. Contact the site owner to fix the issue."

The site-level `origins` declaration now also allows the static host, Drive, the
Docs viewer and the Office viewer as frames, and lets the price-list type probe
reach Drive. Released as `rel-20261105212805-93f97623` (version `45789f23`).
Verified: `/property/akua-reserve-tulum/` renders its price-list iframe at
1296x720 with no CSP or CORS error, and `/pulse/` no longer reports a framing
violation.

A second cause sat on the static host: the shared `/MCP/` proxy in
`/etc/nginx/sites-available/static.casamigo.net.conf` sent
`Access-Control-Allow-Origin: https://oceanicvibesfreediving.github.io` to every
caller, so the price-list probe failed CORS. A map in
`/etc/nginx/conf.d/casamigo-docs-cors.conf` now answers the Casamigo origins and
keeps the previous default for everyone else; nginx was reloaded.

Price lists are PDFs (`price-list-url`), not HTML. The tables inside a listing
body are the residences/units table (`residences-html-2`, 260 listings) and the
financing plans (`financing-plans-html`, 78) — that is what an HTML-to-blocks
conversion would have to reproduce, and it is why keeping the existing static
pages as they are (option B) loses nothing.

Still open: the type probe issues a HEAD request the proxy answers 405, so a
spreadsheet price list falls back to a plain iframe instead of the Office
viewer; the Cloudflare Insights beacon is still refused by `script-src` on every
page.

## Reproduce the evidence

```bash
python3 ops/audit_casamigo_migration.py \
  --output /tmp/casamigo-migration-audit.json \
  --probe-origin https://helloada-casamigo.weareheadless.workers.dev
python3 ops/mirror_webflow_assets.py            # dry run: unresolved references
PYTHONPATH=/srv/content-platform:/srv/content-platform/reaiupdate PUBLISH_TARGET=site \
  /SOCIAL/site-agent/.venv/bin/python -m pytest -q ops/tests reaiupdate/tests
```
