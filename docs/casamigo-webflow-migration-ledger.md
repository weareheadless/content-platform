# Casamigo Webflow migration acceptance ledger

Status: **not ready for cutover**. This ledger records what is proven, what is
not, and what blocks cancellation. Evidence is dated 2026-11-04 and is
reproducible with the commands named in each row.

Scope note: the tenant uses the explicit `github_static` presentation profile
(`docs/github-website-provisioning.md`), so the exported pages remain the
owner-visible presentation and Payload owns its collections. Converting those
pages into CMS sections would be a different, unapproved product decision.

## 1. Bilingual URL parity

| Requirement | Evidence | Status |
| --- | --- | --- |
| Original sitemap inventoried | `sitemap-urls.json` from the export: 1,644 URLs | pass |
| Every retained URL served | Read-only GET of all 756 non-MCP URLs against the candidate: 756 × HTTP 200 | pass |
| Declared routes match required routes | `ops/audit_casamigo_migration.py`: required 756, declared 756, missing 0, extra 0 | pass |
| `/mcp/*` retired in both locales | 888 original MCP URLs (444 EN + 444 ES). English pages are no longer imported, **444 Spanish pages are still declared and served** | **fail** |
| Source inventory matches the checkout | 0 hash mismatches across 1,206 files | pass |

Remaining work: remove `/es/mcp/*` from `public/` and the inventory, and stop
declaring retired routes in the generated `sitemap.xml`.

## 2. CMS content and relationships

| Requirement | Evidence | Status |
| --- | --- | --- |
| Products imported | 468 published `products`, all `_status=published` in D1 | pass |
| Spanish product localizations | 385 published ES localizations (83 English products have no Spanish source record) | partial |
| Categories | 12 `productCategories`, EN + ES titles, slugs and descriptions published | pass |
| Category membership | 123 products linked (single-collection membership), verified in D1 and through the API | partial |
| Many-to-many membership | 299 membership pairs over 207 properties; 84 properties belong to 2+ collections. The catalog models one `category` per product | **fail** |
| Localized product route | `xexen-xakah-tulum` (EN) / `xexen-y-xakah-tulum` (ES) resolved by shared export id; both routes return 200 | pass |
| Articles migrated | 19 EN + 18 ES static article pages exist; Payload `posts` holds 0 documents | **fail** |
| Other collections | prices (356), documentation (356), cities (14), reports (41), dashboards (12), widgets (12), listing types (3), bedrooms (10), property types (13), spotlight (1) are served only as exported HTML | **fail** |

Remaining work: decide the many-to-many model (a `categories` relationship
field is the natural shape), import article bodies as canonical Payload posts,
and decide which remaining collections are content rather than presentation.

## 3. Media and assets

| Requirement | Evidence | Status |
| --- | --- | --- |
| Export complete | 3,699 asset URLs; 3,697 downloaded with matching SHA-256; 2 × HTTP 403 (a Webflow placeholder) | partial |
| Assets independent of Webflow | Exported HTML still references `cdn.prod.website-files.com` 61,323 times and Webflow's hosted runtime 1,200 times | **fail** |
| Own data host | `static.casamigo.net` serves ticker, daily pick and weekly report datasets (HTTP 200) | pass |
| Forms | 1,290 HubSpot form actions; one `action="#"` placeholder | pass (external provider) |

This is the largest cancellation risk: the exported pages depend on Webflow's
CDN for almost every image, font and script. Rewriting the asset URLs to the
site's own storage must happen before Webflow is cancelled.

## 4. Frontend interactions

| Requirement | Evidence | Status |
| --- | --- | --- |
| Pages render on desktop and mobile | Headless Chromium at 1440×900 and 390×900 for `/`, `/es/`, `/properties/`, `/es/properties/`, one property page: no horizontal overflow, HTTP 200 | pass |
| No console errors | Property page raised `The Google Maps JavaScript API could not load.` | **fail** |
| No blocked required requests | Home: 60 CSP-blocked `static.casamigo.net` images per locale. Property page: 33 blocked images plus the Maps script | **fail** |
| Reduced motion | Rendered with `prefers-reduced-motion: reduce`; motion behavior itself was not exercised | partial |
| Filters, pagination, carousels, forms | Listing pages made no failed requests; interactions were not driven | **fail** |
| Owner editing and exact draft review | Workspace API draft/publish verified; the authenticated admin UI was not exercised | partial |

This release declares the origins those runtime requests use (wire images, map
tiles, booking iframe) and re-verifies the same pages. Interaction parity still
needs real driving, not page loads.

## 5. The four scheduled generators

| Generator | Destination | Evidence | Status |
| --- | --- | --- | --- |
| Market ticker (`generate_market_tickerv2`) | `market-ticker.json` → homepage `.bz-container` | Real site-mode run: 112 KB, EN 53,230 / ES 53,494 bytes; served 200; homepage swaps it | pass |
| Daily pick (`generate_daily_pickv2`) | `daily-pick.json` → homepage `.alpha-wrapper` | Real site-mode run: winner Kauil, both locales written, no Webflow call; served 200 | pass |
| Weekly report (`weekly_report_generator`) | `weekly-report.json` → `/weekly-brief/` and `/es/weekly-brief/` | Site-mode run writes both locales, marks an untranslated edition `translated:false`; binding added | pass (see run log) |
| Dashboards (`daily_dashboard_generator`) | `daily-dashboard.json` | Catalog and wire inputs come from SQL; **no stable public route exists for a new dashboard**, and its math engine still needs Qdrant | **fail** |

All four are Webflow-free in site mode: module-level Webflow environment
requirements, Webflow reads and Webflow writes are bypassed, and publication is
an atomic, locale-merged dataset write. `PUBLISH_TARGET=site` selects it.

Remaining work: dashboards need either a rendered route that reads the dataset
or an explicit retirement decision. The existing `/daily-dashboards/<slug>/`
pages are per-run snapshots, so a new run cannot appear at a stable URL.

## 6. SEO

| Requirement | Evidence | Status |
| --- | --- | --- |
| Sitemap served | `/sitemap.xml` 200 with the original 1,644 URLs and locale alternates | pass |
| Retired routes excluded | Sitemap still lists the 888 `/mcp/*` URLs | **fail** |
| Robots, canonical, hreflang | Served from the export; not audited page by page | partial |
| GA4 / Search Console | Not verified for this tenant | **fail** |

## 7. Deployment

| Requirement | Evidence | Status |
| --- | --- | --- |
| Canonical release queue only | Tenant and API releases queued through `deploy/desired-*.json`; receipts in `/SOCIAL/payload-releases/runs` | pass |
| Live identity matches the receipt | `/api/health` reports core 0.6.2, schema revision 10, release SHA of the deployed version | pass |
| Schema identity | Migration head `9e74f3cc…`, revision 10 | pass |
| Authenticated browser acceptance | Not performed this cycle (no drivable browser session) | **fail** |

## 8. Cutover and rollback runbook

Prerequisites, in order — do not skip:

1. Assets: mirror every referenced Webflow asset to the site's own storage and
   rewrite the HTML; then load the pages with `cdn.prod.website-files.com`
   blocked and require zero failed requests.
2. Routes: remove `/es/mcp/*`, regenerate the inventory and sitemap, and confirm
   the 756 retained URLs still return 200.
3. Content: many-to-many categories, article import, and the remaining
   collections either migrated or explicitly retired.
4. Generators: dashboards resolved; a scheduled run of all four observed with
   Webflow credentials absent.
5. Interactions: desktop and mobile EN/ES passes with zero console errors and
   zero failed required requests, including filters, carousels and forms.
6. Owner surface: authenticated admin edit → draft → exact publish, and the
   preview mount for home, an inner page and an article.

Cutover (requires explicit owner approval):

1. Record the current DNS answers for `casamigo.net` and `www.casamigo.net`.
2. Confirm the candidate release receipt is `deployed` at 100% traffic with the
   expected SHA and health identity.
3. Switch DNS to the Worker, keeping the Webflow records exportable.
4. Verify HTTPS, canonical host, redirects, sitemap, robots, forms, analytics
   and one scheduled generator run on the real domain.
5. Keep the previous Webflow site reachable by its provider URL for rollback.

Rollback:

1. Restore the recorded DNS answers; TTL propagation is the only delay.
2. Do not revert the Worker; the site continues to serve its own data host.
3. Re-enable the Webflow mirror (`unset PUBLISH_TARGET` or `PUBLISH_TARGET=webflow`)
   only if the Webflow CMS must resume receiving generated content.

Cancellation (separate explicit approval, after a stable observation window):
export a final archive of the Webflow site and CMS, confirm no remaining
reference to `website-files.com` or Webflow's runtime in served HTML, then cancel.

## Reproduce the evidence

```bash
python3 ops/audit_casamigo_migration.py \
  --output /tmp/casamigo-migration-audit.json \
  --probe-origin https://helloada-casamigo.weareheadless.workers.dev
PYTHONPATH=/srv/content-platform/reaiupdate PUBLISH_TARGET=site \
  /SOCIAL/site-agent/.venv/bin/python -m pytest -q \
  /srv/content-platform/reaiupdate/tests/test_site_publish.py \
  /srv/content-platform/ops/tests
```
