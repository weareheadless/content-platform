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

The 299 links/207 properties observed in exported collection pages are evidence
of displayed memberships, not proof of the full relationship set. Before
staging any write:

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

## Required approval and evidence

Source preparation and local fixtures grant no permission to publish content,
apply migrations, change Cloudflare rules, restart services, deploy a candidate,
change DNS or cancel Webflow. Release, DNS cutover and cancellation approvals
are separate. Candidate asset access and browser acceptance must use real
headers in the actual review surface; spoofed Referer passes are diagnostic only.
