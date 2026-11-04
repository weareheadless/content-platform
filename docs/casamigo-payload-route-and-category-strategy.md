# Casamigo Payload route and category strategy

Implementation analysis, not release or publication authorization.

## Article route boundary

The retained presentation uses `/post/<slug>` and `/es/post/<localized-slug>`;
`/weekly-brief/` is the current edition surface. The shared core already has
configurable `postsIndex` and `postDetail` in
`packages/helloada-payload-core/src/routes.ts`. However, the managed tenant
AGENTS.md explicitly fixes `/blog` and forbids `/post` handlers and redirect
aliases. The static Worker handler also only passes `/blog` (not `/post`) to
Next. Configuration alone therefore cannot deliver the required migration.

Recommended reviewed contract change: permit a registered existing-site import
to declare its preserved article bases using that existing resolver, with
`/blog` unchanged for ordinary tenants. Do not add a second resolver, redirects,
tenant-local schema, or a fallback reader. This must be an explicit shared
contract amendment before implementation, not a tenant exception hidden in JSX.

Once reviewed:

1. Declare the preserved article bases once in tenant configuration; expose
   those same declarations to the existing static/Next dispatch boundary.
   Explicitly delegate those routes to Payload before static lookup. Unknown
   routes still fail; missing Payload documents must not serve an old HTML copy.
2. Build tenant-owned React composition matching the approved article layout,
   using the shared Payload reader and route resolver. Localized slugs, cards,
   canonical URLs, sitemap and exact signed preview all use the same identity.
3. Convert exported article HTML into supported Lexical nodes/blocks offline.
   Retain headings, links, tables and media; unsupported embeds must be reported,
   not dropped or reduced to plain text. Import media using the canonical media
   service/R2 contract, join EN/ES records by shared export ID, stage exact drafts
   and record hashes. Do not publish or add a second HTML data store.
4. Reuse the existing exact owner review/publication service. The weekly job
   prepares a Payload post draft and review item. It does not mark writing
   `weekly-report.json` as article publication. The current-edition surface must
   resolve an explicitly selected published post, not independent article HTML.
5. Remove article snapshots from the active source inventory only after the
   local Payload route, presentation and signed revision preview are proven.

## Categories: all twelve, not just category records

The canonical `products` collection currently has scalar `category` and draft
versions. `productCategories` has localized title, slug and description but no
draft lifecycle. Both facts affect migration and owner review.

Recommended additive contract:

- Add `products.categories`, a nonlocalized `hasMany` relationship to the
  existing `productCategories` collection. Do not create a join collection or
  duplicate category store. Payload owns its relationship table.
- Keep legacy `category` during the controlled transition; never choose one
  new category arbitrarily. A committed migration preserves each legacy value
  in the multi-category set in both current products and their draft versions.
  Preserve IDs, localization and unrelated fields. Runtime readers must not
  merge competing old/new sources as a fallback.
- Generate the exact D1 migration with the pinned Payload toolchain in an
  isolated local database, review its SQL and ledger identity, and test it
  against populated fixtures twice. Register the new shared schema/package
  identity and migration chain. Existing tenants need an explicitly approved
  schema-migration release, never an ordinary Worker release or guessed SQL.
- Add category draft/version support through the same reviewed schema change
  if category editing is to satisfy exact draft review. The current API updates
  category records live immediately; do not use it to pretend to stage drafts.
- Category detail/listing pages must query canonical published Payload
  relationships and retain `/collections/<localized-slug>/`. Add their route
  declaration to the shared routing contract rather than duplicating taxonomy
  resolution in a customer reader. Category edits must be previewable on that
  exact route and revision before publication.

## Membership evidence before importing

The exported category fields include `city`, `region`, `type-2`, `price-min`,
`price-2`, and `delivery-2`. Earlier matching omitted region/delivery and treated
the upper bound as `price-max`; that matching must not be used. The collection
name is not a reliable rule (e.g. “studios” can have several selected types).

### Verified membership predicate (12/12 rendered grids)

Captured from the live rendered collection pages (browser, after filtering) and
reconciled with the export: the predicate below reproduces **all twelve** grids
exactly, with zero missing and zero extra products.

```
published  (not archived, not draft)
city       == collection.city
region     == collection.region          when set
delivery   == collection.delivery-2      when set, case-insensitive
price-min <= product.default-price-min
product.default-price-min < price-2      upper bound is exclusive
property type is NOT a filter
```

Two earlier assumptions were wrong and are withdrawn: `type-2` does not filter
the grid, and the price ceiling is exclusive (a product priced exactly at
`price-2` is excluded). The evidence and the reconciliation tool are
`ops/verify_category_membership.py` with the live capture it consumes.

Because membership is exactly reproducible from criteria, the canonical model is
**criteria on the category plus a shared resolver**; a stored many-to-many
relationship is not required and the existing single-category links are a
non-canonical, partial projection of the same predicate.

### Earlier measured finding: the source stores criteria, not membership

Each exported collection item contains only `city`, `region`, `type-2`,
`price-min`, `price-2`, `delivery-2`, `description`, `image`, `name` and `slug`.
There is no property reference field, and the page grid is a Finsweet-filtered
list over property cards. Membership is therefore computed, not stored.

A criteria predicate (city, region, type intersection, delivery, price within
`price-min`..`price-2`) reproduces some pages exactly and fails others:

| collection | displayed | predicted | displayed but not predicted | predicted but not displayed |
| --- | --- | --- | --- | --- |
| Cozumel | 9 | 9 | 0 | 0 |
| Puerto Morelos | 11 | 13 | 0 | 2 |
| Puerto Aventuras | 3 | 5 | 0 | 2 |
| Colosio | 11 | 13 | 0 | 2 |
| La Veleta | 19 | 32 | 0 | 13 |
| Aldea Zama | 34 | 48 | 0 | 14 |
| Region 15 | 39 | 65 | 0 | 26 |
| Luxury villas Tulum | 12 | 64 | 1 | 53 |
| Tulum pre-construction | 49 | 102 | 1 | 54 |
| Playa condos under 200k | 69 | 89 | 2 | 22 |
| Playa studios under 150k | 40 | 60 | 2 | 22 |
| Tulum turnkey under 200k | 3 | 0 | 3 | 0 |

Two conclusions follow. The pages are truncated or carry additional filter
semantics not present in the export, and at least one collection (turnkey) is
not explained by the visible criteria at all. No stored relationship and no
inferred predicate is therefore trustworthy source truth.

Consequences:

- Do not add a many-to-many field that asserts imported membership, and do not
  keep the 123 previously assigned single-category links as canonical: they were
  derived from displayed links under the same invalid assumption. Their state
  must be reviewed before any further category write.
- With the predicate verified at 12/12, the model is settled by evidence:
  **criteria membership**. Categories need the criteria fields (city, region,
  delivery status, price floor/ceiling) in the shared schema, and a shared,
  tested resolver used by the category pages. No editorial many-to-many store is
  invented.
- The 123 existing single-category links must be reconciled against the
  predicate: keep them only as an explicit denormalized cache, or clear them.
  They are not the authority.

## Article media: platform capability gap

The workspace media gateway (`/api/workspace/media`) exposes read and metadata
update only; it refuses creation. Article bodies contain 99 images that must
become Payload media documents before the rich text can reference them. Importing
article media therefore needs an explicit platform capability (a service-scoped
media create path) rather than a customer-local upload route or an ad-hoc admin
session. Article text can be imported as drafts; images must not be silently
dropped, so their absence is recorded per article until that capability exists.

Before staging any write:

1. Inspect the actual page's filter implementation, field bindings and
   pagination. Establish exact inclusion/exclusion, missing-price, type, region,
   delivery and active/draft semantics from source—not guessed comparisons.
2. Build a dry-run matrix for all twelve collections containing source record
   IDs, localized slugs, conditions, every observed page and candidate membership.
   Mark unresolved semantics as unresolved; do not silently assign products.
3. Reconcile complete rendered results, including pagination, with that matrix.
   Review the existing 123 assignments too: a first-page-only observation does
   not establish that a product belongs to only one collection.
4. Only after schema readiness and reviewed evidence, stage all verified
   relationships using exact hashes. Do not overwrite existing owner edits.
5. Verify category counts, pagination, localized URLs, product cards and owner
   revision preview against Payload, with no static category snapshot fallback.

## Shared category reader (source, not yet released)

`packages/helloada-payload-core/src/catalog/reader.ts`, exported as
`@weareheadless/helloada-payload-core/catalog`, is now the one resolver for
category membership:

- `categoryCriteriaWhere(criteria)` narrows in SQL on `published`, `_status`,
  `location.city`, `location.region`, inclusive `priceMinMinor` and exclusive
  `priceMaxMinor`. `availability` is localized, so it is never a SQL filter.
- `readCategoryMembers(payload, { criteria, locale, page, limit })` applies the
  canonical `matchesCategoryCriteria` predicate to the narrowed set and returns
  `{ total, page, pages, documents }`.
- `categoryRoute(document, basePath)` builds the localized category URL and
  refuses a missing slug or a relative base.

Ordering contract, verified against the live grids rather than assumed: all
twelve rendered collections are alphabetical by the **localized product slug**
(12/12 exact). Sorting by the display name does not reproduce Aldea Zama, Region
15 or Tulum pre-construction. Every source slug is lowercase `[a-z0-9-]`, so a
plain database sort matches without client-side reordering.

The module is inert until the package is published: the pinned artifact is
`0.6.3`, whose `schema` entry does not export the predicate and which has no
`./catalog` subpath. Shipping the reader therefore requires publishing
`0.6.4` with that entry, then the category draft lifecycle migration, then a
tenant release — each an explicit approval.

## Required approval and evidence

Source preparation and local fixtures grant no permission to publish content,
apply migrations, change Cloudflare rules, restart services, deploy a candidate,
change DNS or cancel Webflow. Release, DNS cutover and cancellation approvals
are separate. Candidate asset access and browser acceptance must use real
headers in the actual review surface; spoofed Referer passes are diagnostic only.
