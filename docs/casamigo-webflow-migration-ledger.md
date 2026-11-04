# Casamigo Webflow migration acceptance ledger

Status: **closer, still not ready for cutover.** Cancellation is now blocked by
content and verification gaps, not by the asset CDN. Evidence dated 2026-11-04;
each row names how to reproduce it.

Scope note: the tenant uses the explicit `github_static` presentation profile
(`docs/github-website-provisioning.md`), so the exported pages remain the
owner-visible presentation and Payload owns its collections. Converting those
pages into CMS sections would be a different, unapproved product decision.

## 1. Bilingual URL parity

| Requirement | Evidence | Status |
| --- | --- | --- |
| Original sitemap inventoried | `sitemap-urls.json`: 1,644 URLs | pass |
| Every retained URL served | Read-only GET of all 756 non-MCP URLs: 756 × 200 | pass |
| Declared routes match required routes | `ops/audit_casamigo_migration.py`: required 756, declared 756, missing 0, extra 0 | pass |
| `/mcp/*` retired in both locales | 888 MCP URLs (444 EN + 444 ES); English pages are gone, **444 Spanish pages are still declared, served and listed in the sitemap** | **fail** |
| Source inventory matches the checkout | 0 hash mismatches across 1,206 files | pass |

Remaining: remove `/es/mcp/*` from `public/`, the inventory and the sitemap.

## 2. CMS content and relationships

| Requirement | Evidence | Status |
| --- | --- | --- |
| Products imported | 468 published `products` | pass |
| Spanish product localizations | 385 published ES localizations; 83 English products have no Spanish source record | partial |
| Categories | 12 `productCategories`; EN + ES titles, slugs, descriptions published | pass |
| Category membership | 123 products linked (single-collection membership), verified in D1 and through the API | partial |
| Many-to-many membership | 299 membership pairs over 207 properties; 84 properties belong to 2+ collections, and the catalog models one `category` per product | **fail** |
| Localized product route | `xexen-xakah-tulum` (EN) / `xexen-y-xakah-tulum` (ES) joined by shared export id; both routes 200 | pass |
| Relationship writes | An idempotent category update now returns 200 instead of a false 409 (verified on the deployed tenant) | pass |
| Articles migrated | 19 EN + 18 ES static article pages exist; Payload `posts` holds 0 documents | **fail** |
| Other collections | prices (356), documentation (356), cities (14), reports (41), dashboards (12), widgets (12), listing types (3), bedrooms (10), property types (13), spotlight (1) are served only as exported HTML | **fail** |

Remaining: decide the many-to-many model (a `categories` relationship field is
the natural shape), import article bodies as canonical Payload posts, and decide
which remaining collections are content rather than presentation.

## 3. Media and assets

| Requirement | Evidence | Status |
| --- | --- | --- |
| Export complete | 3,699 asset URLs; 3,697 downloaded with matching SHA-256; 2 × HTTP 403 (Webflow's CMS placeholder, substituted) | pass |
| Assets independent of Webflow | 3,697 assets mirrored to `static.casamigo.net/assets/casamigo/webflow/`; 62,525 references rewritten across 1,200 files; **0 remaining references to `cdn.prod.website-files.com` or Webflow's runtime in served HTML** | pass |
| Runtime-injected assets | The news API and city packages still emitted Webflow URLs; the public projection now maps them to the mirror (verified: 0 in `/api/news/home-market-desk` and `/api/news/listing/*`) | pass |
| Pages load with Webflow blocked | Chromium with `cdn.prod.website-files.com` and the Webflow runtime resolved to 127.0.0.1: 12 pages × 2 viewports, 0 broken images, 0 CSP violations, 0 console errors | pass |
| Forms | 1,290 HubSpot form actions (external provider) | pass (external) |

## 4. Frontend interactions

| Requirement | Evidence | Status |
| --- | --- | --- |
| Desktop and mobile render | 1440×900 and 390×900, `prefers-reduced-motion: reduce` on the mobile pass: 24 page loads, all 200, no horizontal overflow | pass |
| No console errors | 0 page errors across all 24 loads (the Maps error is gone) | pass |
| No blocked required requests | 0 broken images; 2 residual failures are a pre-existing MCP document fetch (also fails on the live Webflow page) and an aborted hero video on mobile | pass |
| Generators visible on the page | Homepage shows the live ticker and the current pick in both locales (`Analyst Pick - Kauil` / `Selección del Analista - Kauil`); `/weekly-brief/` shows edition `…-2026-11-04` in both locales | pass |
| Filters, pagination, carousels, forms | Listing pages make no failed requests, but interactions were not driven | **fail** |
| Reduced motion behavior | Rendered under reduced motion; motion itself was not exercised | partial |
| Owner editing and exact draft review | Workspace API draft/publish verified; the authenticated admin UI was not exercised | partial |

## 5. The four scheduled generators

| Generator | Destination | Evidence | Status |
| --- | --- | --- | --- |
| Market ticker | `market-ticker.json` → homepage `.bz-container` | Real site-mode run: 112 KB, EN 53,230 / ES 53,494 bytes, served 200, bound live | pass |
| Daily pick | `daily-pick.json` → homepage `.alpha-wrapper` | Real site-mode run: winner Kauil, both locales, no Webflow call; bound live in both locales | pass |
| Weekly report | `weekly-report.json` → `/weekly-brief/` + `/es/weekly-brief/` | Real site-mode run: EN 25,267 / ES 27,351 bytes, both marked translated; edition bound live | pass |
| Dashboards | `daily-dashboard.json` | Catalog and wire inputs now come from SQL; the missing model wrapper was fixed and an empty run is refused. **No stable public route exists for a new dashboard**, and its math engine still needs Qdrant (currently failing TLS) | **fail** |

All four are Webflow-free in site mode: module-level Webflow environment
requirements, CMS reads and CMS writes are bypassed, and publication is an
atomic, locale-merged dataset write, so an English pass can no longer overwrite
the Spanish fragment. `PUBLISH_TARGET=site` selects it.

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

`static.casamigo.net` sits behind a Cloudflare rule that only allows
`casamigo.net` referers. Requests from the candidate `workers.dev` origin and
from HelloAda preview hosts receive `403 text/plain`, which the browser reports
as `ERR_BLOCKED_BY_ORB`. With a `www.casamigo.net` referer the same pages load
with zero broken images, so **public visitors after cutover are unaffected**,
but owner preview and candidate review show broken imagery until the platform
origins are added to the allowlist. This is an owner action on the Cloudflare
zone, not a code change.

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

## Reproduce the evidence

```bash
python3 ops/audit_casamigo_migration.py \
  --output /tmp/casamigo-migration-audit.json \
  --probe-origin https://helloada-casamigo.weareheadless.workers.dev
python3 ops/mirror_webflow_assets.py            # dry run: unresolved references
PYTHONPATH=/srv/content-platform:/srv/content-platform/reaiupdate PUBLISH_TARGET=site \
  /SOCIAL/site-agent/.venv/bin/python -m pytest -q ops/tests reaiupdate/tests
```
