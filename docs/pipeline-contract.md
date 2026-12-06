# The pipeline contract

One page, measured. What enters, what the record holds, what each consumer
receives, and where the model ends. Everything here was run against the live
catalog on 2026-12-04; nothing is aspirational.

Read with [`listing-content-architecture.md`](listing-content-architecture.md)
(the decisions) and [`ADAPTERS.md`](ADAPTERS.md) (how to add one).

## 1. The four stages, and the one thing each owns

```
BrokerCenter ──▶ INGESTION ──▶ THE CATALOG ──▶ ADAPTERS ──▶ CONSUMERS
 (the source)     (the worker)   (the record)   (field maps)   (the sites)
```

| Stage | Owns | Must never |
| --- | --- | --- |
| Ingestion | Producing facts from documents | Decide what a listing says |
| Catalog | Holding facts, revisions, evidence | Extract while a consumer reads |
| Adapter | Mapping facts to one schema | Query the store, call a model, re-derive a fact |
| Consumer | Rendering, identity, its own copy | Be the place a fact is decided |

The two rules that keep this honest, both enforceable by grep:

- **An adapter uses the store only for identity lookups.** Wix reads documents
  for rental naming and link identity; that is a read of *known* facts, not
  extraction. It never calls `catalog.build_payload(dev)` on an unapproved
  development — `sync_development` raises if no MCP publication exists.
- **A missing fact is omitted, never guessed.** Both maps drop `None`, `""` and
  empty lists. A thin listing renders an empty state.

## 2. What the catalog holds

`mcp/data/mcp_catalog.db`, 50 tables. The ones a consumer read touches:

| Table | Holds |
| --- | --- |
| `developments` | Identity, location, lifecycle, `data_state`, coordinates |
| `documents` | 15,816 rows: Drive file, type, path, `modified_time` |
| `extracted` | 2,574 rows: text and structured data per document |
| `price_sqm` | 1,108 rows: sampled price per m² per unit type |
| `development_source_state` | Whether the source still shares it, and when we looked |
| `publication_revisions` | The approved fact set per target, with a content hash |
| `wix_links` | Susi's remote identity (the Headless `Listings` item), write-once |
| `webflow_development_links` | Casamigo's migrated identity: the old Webflow item id per development. Kept as identity, not as an integration |

`webflow_development_links` outlives Webflow: it holds the migrated Webflow item
id per development, which `wire.py` maps to the Casamigo product slug through the
migrated export snapshot. It is Casamigo identity, not an integration — the Wix
adapter no longer reads it to inherit the listing type.

The canonical payload is `catalog.build_payload(dev, require_published=True)`.
Its keys are fixed: `development`, `structured`, `price_per_sqm`, `gallery`,
`videos`, `construction_updates`, `documents`, `size_m2_*`, `lot_area_m2_*`,
`stats`, `basic_info`.

**`require_published=True` is the consumer read.** It returns the last approved
revision or raises `DevelopmentNotPublished`. It never falls through to
extraction. Both consumer entry points use it:

- `scripts/create_listing_in_payload.py` (Casamigo) — exits with the exact
  command to publish first.
- `wix_service.sync_development` (Wix) — raises before the read, because the read
  is what extracts.

## 3. Where a listing's facts come from

| Fact | Source | Fallback |
| --- | --- | --- |
| Name | `developments.name` | never |
| Slug | `developments.slug` | never |
| Location | `developments.location` | `development.location` |
| Zone | `developments.zone` | `development.zone` |
| Coordinates | `developments.gmaps_lat/lng` | omitted |
| Address | `developments.gmaps_formatted_address` | omitted |
| Price | `structured.price_range`, converted to USD minor | `priceOnRequest` |
| Size | `structured.size_m2_min/max` | `payload.size_m2_*` |
| Bedrooms | `structured.bedrooms_*` | parsed from `unit_types`, then description |
| Bathrooms | `structured.bathrooms` | `developments.bathrooms`, then description |
| Sale class | `sale_class` (read from documents, quoted) | default `presale` |
| Developer | `development_developer` (a read CV, name verified against its text) | `structured.developer_name`, then omitted |
| Price history | `listing_price_history` (price/m² per typology per issued price list, EN+ES neutral) | not published to Wix or Casamigo yet |
| Freshness | `freshness.state_for(slug)` | — |
| Description | `structured.description` | `development.summary` |

**Sale class is the one fact that is read, not inferred.** Three values:
`presale` (default), `completed`/`ForSale`, `resale`. Wix renders them as
`presale`, `for-sale`, `resale`; Casamigo as `listing-type` facts. A resale is the
exception and must be stated in a document to exist.

## 4. The final model at Casamigo

`products` in `@weareheadless/helloada-payload-core` — the shared schema, not a
tenant-local one. The adapter emits a subset:

| Adapter key | Payload field | Type | Notes |
| --- | --- | --- | --- |
| `title` | `products.title` | text, localized | required |
| `slug` | `products.slug` | text, localized, unique | identity |
| `summary` | `products.summary` | textarea, localized | 1,000 chars |
| `body` | `products.body` | richtext, localized | Lexical, one para per block |
| `priceMinor` | `products.priceMinor` | number, localized | **minor units** |
| `currency` | `products.currency` | text | `USD` |
| `availability` | `products.availability` | text, localized | delivery + freshness |
| `location` | `products.location` (group) | group | address, city, region, countryCode, **latitude, longitude** |
| `canonicalUrl` | `products.canonicalUrl` | text | |
| `seo` | `seoFields()` | group | title, description |

Numeric facts go to `productAttributes` rows, not to fields on the product:

`bedrooms-min`, `bedrooms-max`, `size-m2-min`, `size-m2-max`, `price-per-sqm`,
`delivery-status`, `listing-type`, `property-types`, `total-units`,
`developer`.

`productAttributes` cannot be filtered through the gateway (500/400 on every
shape), so a re-publish attempts create and treats `409` as already present.

**Developer.** Casamigo carries it as the `developer` attribute; the payload's
resolved developer outranks `structured.developer_name`, because 124 developments
are attributed from a read CV rather than from an extraction field.

**Known gaps, named rather than hidden:**

- **Brochure relation.** `products` has no field relating to `media`, so the
  brochure lead magnet is currently Wix-only. Real schema gap, not a defect.
- **Developer as an entity on the product.** The *name* is a `productAttributes`
  row and is published. The developer *entity* (history, CV, reputation) lives in
  the catalog (`developers`), deliberately not in the shared Payload schema, so a
  product cannot yet link to a developer page.
- **Amenities as chips.** They arrive inside `body` HTML; the schema has no
  amenity field.

## 5. The final model at Wix Headless

The `Listings` collection in the Headless project — **not** `Recipes`, which is
the retired Editor collection and renders nothing.

| Adapter key | Type | Notes |
| --- | --- | --- |
| `title` | text | canonical name |
| `slug` | text | `name---city`, write-once |
| `city`, `neighbourhood` | text | city slug |
| `published` | boolean | always `true` |
| `priceFrom`, `priceTo` | number | USD major, not minor |
| `currency`, `pricePeriod` | text | `USD`, `total` or `month` |
| `priceOnRequest` | boolean | true when freshness expired |
| `developer` | text | the developer's name (added 2026-12-04) |
| `developerSlug` | text | the catalogue identity, for a future developer page |
| `priceNote` | text | display price + date, or the expired notice |
| `saleStatus` | text | `presale` \| `for-sale` \| `resale` \| `for-rent` |
| `propertyTypes` | text[] | from `property_type` |
| `bedsFrom`, `bedsTo`, `baths`, `builtArea` | number | |
| `summary`, `description`, `metaDescription` | text/html | generated copy |
| `videoUrl` | text | first video |
| `latitude`, `longitude`, `address` | number/text | geocoded |
| `heroImage`, `gallery` | media objects | `{src, description}`, not URLs |

**Identity is matched by slug, never title.** A changed slug creates a second
item and orphans the first, so the slug is written once and read back on update
(`wix_links.pinned_*`).

## 6. Freshness, and why it is in the adapter

A price is a present-tense claim. The gate is one predicate over the newest
dated document, using `modified_time` — *not* `extracted_at`, because when we
read a file says nothing about how old its contents are.

| State | Age | Effect |
| --- | --- | --- |
| `fresh` | < 90 days | price stands |
| `stale` | 3–12 months | price stands, carries its date |
| `expired` | > 1 year, or no dated sheet | **price withheld**, notice shown |
| `stale` source | folder not shared | treated as expired |

Measured today: **123 fresh, 187 stale, 465 expired.** 84% of the catalogue
cannot support a present-tense claim.

The notice states what we know — "current information is not being shared" — and
never why. A test refuses `bankrupt`, `closed`, `abandoned`, `quiebra`.

A development whose source stops sharing is **never removed or archived**. It
keeps its listing, its `lifecycle_state` stays `active`, and only `data_state`
becomes `frozen`. Archival is an explicit owner action with a confirmation and a
reason. `source_presence.refresh_from_root` refuses to act on a partial crawl
unless `dry_run=True`, because a crawl that did not look is not evidence that a
source stopped sharing.

## 7. The funnel, as of today

The measurement that says where work stops. `/api/ops/summary` returns it.

```
Known                775
Active               730
Drive mapped         669
Folder scanned       626
Documents            515
Extracted            463
Facts                412
  ├ MCP published    284 / 412
  ├ Wix listing       84 / 412
  └ Casamigo product   2 / 412
```

Every drop names a reason and the reasons sum to the drop. The one structural
fact it exposes:

- **Publication runs weekly, not continuously.** The Monday BrokerCenter wrapper
  (`/REAIupdate/bin/launch_basetotal_sync.sh`) runs
  `/REAIupdate/bin/publish_listings.sh`, which is `publish_mcp_facts.py --apply`.
  Recording an MCP revision queues the Wix update directly, and only for a
  listing that already exists — first publication stays an operator action.

"Facts" (412) is the real ceiling the consumers can project from. A development
below it lacks a price or a size, and no adapter can invent one.

## 8. What is dead, and must not be mistaken for live

| Thing | State | Evidence |
| --- | --- | --- |
| Webflow publishing | **deleted 2026-12-06** | the client, service and scripts are deleted and the job types are retired; last `publish_webflow` job 2026-09-07, 529 revisions, none since |
| `Recipes` Wix collection | **retired** | 15 links, Editor-era; Headless renders `Listings` |
| `price_updater` | **disabled 2026-10-06** | one crontab comment is the only record |
| `POST_FIELDS` static reasons | legacy | superseded by adapter blockers |
| `pipeline_jobs` of type `publish_webflow` | historical | 2 rows, both September |

The Wix adapter no longer reads `webflow_development_links` to inherit the listing
type; the table stays because it is Casamigo's migrated identity (§2).

## 9. The three things that must be true before a batch

1. **Facts are published.** `scripts/publish_mcp_facts.py --apply`. A consumer
   that reads an unapproved development refuses by design.
2. **The evidence is dated.** A listing whose newest document is over a year old
   publishes with a withheld price, not a stale one.
3. **The remote identity exists.** Wix by slug, Casamigo by product slug. A
   second publish updates; it never creates a duplicate.

## 10. Where the model ends

This document stops at the consumer's schema. It does not describe pages,
sections, design or routes: those are the design pipeline
(`listing-content-architecture.md` §15) and read *this* model as input.

Anything a consumer cannot receive is listed in §4 as a named gap. A gap is an
issue, not something an adapter improvises.

## Price evolution

`mcp_server/price_history.py` records price per m² by typology at each approved
publication, in the developer's currency and in USD with the rate used, and only
when a new price list was issued and a typology's figure moved. It is exposed as
`development.price_history` in the payload. Displaying it is open item 3 in
`pipeline-status-2026-12-06.md`; computing the figure from per-unit prices is
item 2, and comes first.
