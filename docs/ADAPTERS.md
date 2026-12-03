# Building an adapter

An adapter maps the canonical MCP payload to one destination. It does not
extract, analyze or invent facts. If an adapter needs a value that is not in
the payload, the fix belongs in `catalog._build_structured`, not in the adapter.

Read [`ARCHITECTURE.md`](ARCHITECTURE.md) first.

## 1. The contract

**Input:** a published MCP revision (`publication_revisions.payload`) or, during
migration, the equivalent `catalog.build_payload(dev)` dict.

**Output:** target records plus a `publication_revisions` row with:

- `target` — the destination name (`payload:casamigo`, `wix:susi`, ...)
- `base_revision` — the MCP revision this copy was built from
- `content_hash` — hash of the exact payload sent
- `remote_item_id` — the target record id
- `status` — `succeeded` / `failed`

**Rules:**

1. **Deterministic.** No LLM call, no extraction, no free-text generation.
2. **No fact re-derivation.** Read `structured.price_range`,
   `structured.size_m2_min/max`, `structured.bedrooms_min/max` and
   `price_per_sqm` as given. Do not recompute them from documents or from each
   other.
3. **No synthetic prices.** `price_range` is source-stated. `price_per_sqm` is
   a sampled estimate. Never multiply them to make a unit price.
4. **Stable identity.** Upsert by a stable `sourceId` or slug, never by title.
5. **Fail closed.** A missing required field is an error or an omitted field
   with a designed empty state. It is never a guessed value.
6. **Identity and classification are write-once.** A field that decides the
   record's URL, its place in the target's navigation, or its category is written
   once on create and never recomputed on update. On update it is read from the
   remote record. These are values the target decided; a sync reconciles facts, it
   does not re-decide identity. Anything derived on every run (a currency
   conversion, a slug built from a mutable address) drifts without a source
   change, which is indistinguishable from a bug to a reader.
7. **Tenant overrides stay separate.** Copy, gallery order and branding belong
   to the tenant copy; canonical facts are read-only.
7. **Record a receipt.** Every publication writes a revision with the MCP
   `base_revision` and the remote id.

## 2. The MCP payload

`catalog.build_payload(dev, include_published=False)` returns:

| Key | Contents |
|---|---|
| `development` | Name, slug, location, zone, delivery, status, summary |
| `structured` | Resolved facts: price range, currency, size, bedrooms, amenities, developer, `fact_evidence`, `fact_conflicts`, `manual_fact_overrides` |
| `price_per_sqm` | `{currency, values: {Studio, 1 Bedroom, ...}}` — sampled |
| `gallery` | Marketing images with `url`, `caption`, `category` |
| `videos` | Video tour entries |
| `construction_updates` | Dated construction photos |
| `documents` | `primary`, `secondary`, `other` document lists |
| `size_m2_min/max`, `lot_area_m2_min/max` | Resolved dimensions |
| `stats`, `basic_info` | Convenience summaries |

Delivery lives on `development.delivery` / `development.delivery_status`, not
in `structured`.

`build_mcp_generated_payload` adds `_source_manifest`: the document hashes and
modified times that produced this payload. Use it to detect staleness; do not
publish a payload whose source manifest is older than the catalog.

## 3. Add an adapter

### 3.1 Choose the target

Use a stable, namespaced name: `payload:casamigo`, `wix:susi`, `webflow:legacy`.
The target is the tenant copy identity; it is not the tenant's brand name.

### 3.2 Define the field map

Write down the logical MCP field → target field mapping before coding. Example:

| MCP | Casamigo (Payload) | Susi (Wix) |
|---|---|---|
| `structured.price_range` | `price` / `priceMinor` | `price` display |
| `price_per_sqm` | `price-per-sqm-by-typology` attribute | not shown |
| `structured.size_m2_min/max` | `size-m2-min/max` attributes | `surface` |
| `structured.bedrooms_min/max` | `bedrooms-min/max` attributes | `bedrooms` |
| `gallery` | `gallery` media | `gallery` media |
| `documents.primary` | price-list viewer | price-list link |
| `construction_updates` | change log | optional |

If a field is missing from the payload, do not derive it in the adapter. Add it
to `structured` with evidence and a conflict status.

### 3.3 Build the target payload

Keep this pure: input MCP payload → output dict. No network, no database.

```python
def build_listing(payload: dict) -> dict:
    structured = payload.get("structured") or {}
    return {
        "title": payload["development"]["name"],
        "price": structured.get("price_range"),
        "currency": structured.get("currency"),
        "size_min": structured.get("size_m2_min"),
        "size_max": structured.get("size_m2_max"),
        # ...
    }
```

### 3.4 Validate

Validate before publishing:

- required target fields are present;
- the price has a currency;
- the size range is coherent (`min <= max`);
- no unsafe HTML;
- media count meets the target's minimum;
- the payload's `_source_manifest` is current.

Return blockers and warnings. A material blocker stops the publication; a
missing optional field is a warning and renders as an empty state.

### 3.5 Publish

Upsert the target record with a stable id. Then write the revision:

```python
db.create_publication_revision(
    dev_slug, target,
    draft_id=draft_id, draft_revision=revision,
    content_hash=hash, payload=effective_payload,
    status="succeeded", remote_item_id=remote_id,
)
```

If the target does not yet support `publication_revisions`, follow the Payload
adapter's pattern (`payload_listing.write_listing`) and record the same fields
in the adapter's receipt until it is migrated. Do not invent a second revision
store.

### 3.6 Test

Use a fixture MCP payload and assert the exact target fields. Test:

- full facts;
- missing price;
- missing size;
- a conflicted field (must be omitted);
- a price/m² value (must not become a unit price);
- a re-publish with the same source (must be idempotent).

## 4. Existing adapters

### Payload — Casamigo

`mcp/mcp_server/payload_listing.py`

| Function | Role |
|---|---|
| `usd_price(structured, dev)` | Parse the source-stated range; convert to USD; never infer |
| `build_product(dev, payload, price_minor, slug)` | Product fields |
| `build_facts(dev, payload, price_minor)` | `productAttributes` |
| `listing_slug(dev, bearer)` | `<mcp-slug>-<city>` |
| `write_listing(dev, payload, images, bearer, publish=False)` | Create/update the product and facts |

**Measured 2026-12-03.** This adapter is the cleanest of the three — its import
closure is one module, with no extraction in it — and it now conforms:

- `casamigo` is in `PUBLICATION_TARGETS` and every publish writes a
  `publication_revisions` row with `content_hash` and `remote_item_id`;
- `listing_slug` is pure without a bearer, so the field map does no I/O; the probe
  for an existing product happens at publish time;
- the CLI reads approved facts only (`build_payload(require_published=True)`);
- a second publish **updates** the product instead of failing on the site's route
  conflict, and re-signs gallery URLs so an expired payload does not 410.

One limitation worth knowing: **`productAttributes` cannot be queried on the
gateway.** Listing the collection returns 500, `where[...]` and `slug=` are
rejected, and a duplicate create returns 409 with no id. So attribute writes are
create-or-already-exists: the fact is correct the first time and is not updated
afterwards. Fixing that needs a gateway query, not an adapter change — reported
here so the next person does not read 409 as a bug.

`ops/push_listing_preview.py` bypasses the adapter and reads the Webflow export.
That path is migration-only and must be retired, not mirrored.

### Wix — Susi Macdonald and rentals

`mcp/mcp_server/wix_content.py`, `mcp/mcp_server/wix_service.py`

| Function | Role |
|---|---|
| `usd_price_display(structured)` | Convert the source range for display |
| `build_listings_fields(dev, payload, generated_content=...)` | Field map for the Headless `Listings` collection |
| `build_fields(...)` | The retired Editor `Recipes` map, kept for its tests |
| `listing_field_map()` | Which of the two the configured target uses |
| `sync_development(dev_slug, confirmation=...)` | Publish the Wix listing |
| `sync_blockers(dev_slug)` | The eligibility predicate the trigger and the job share |

Wix is a downstream integration: a Wix failure does not roll back a Webflow
publication that already passed its live gate.

**Four fields an update must not write** (§5.6 of the architecture doc, measured):
`slug`, `city`, `saleStatus` and `currency`. They are identity and classification,
which the catalog does not hold reliably: deriving them produced 9 duplicate pages,
13 flipped categories, 28 blanked cities and 128 moved prices against the 214 live
items. On update the adapter copies them from the remote item; on create it writes
them once and they become immutable. `priceFrom` is likewise frozen until the source
range moves — a re-computed USD figure follows the exchange rate, not the sheet.

### Webflow — legacy Casamigo

`mcp/mcp_server/webflow_service.py`

| Function | Role |
|---|---|
| `property_listing_fields(dev, structured=..., psqm_rows=..., mcp_payload=...)` | Map to Property Listing fields |
| `property_field_manifest(field_map)` | Required/optional field manifest |
| `publish_webflow(...)` | Publish a validated draft |

Current exception: this adapter prefers `price_sqm.latest_size_range()` over
`structured.size_m2_min/max`, while the Payload adapter uses the structured
value. That is why the same development can show two different sizes. Resolve
the size once in `structured`; both adapters should read it.

Webflow is transitional. Do not add new features to this adapter.

## 5. Tenant formats

The adapter chooses what to show. The facts do not change.

**Casamigo (investment)**

- Hero: source-stated price range.
- Metric: sampled price/m², labelled indicative.
- Investment: analyst summary, brief, memo.
- Documents: price-list viewer.
- Location: map and POIs.
- Timeline: construction updates.
- Calculator: closing costs.

**Susi Macdonald (advisory)**

- Hero: price range and location.
- Facts: bedrooms, surface, delivery.
- Gallery and neighbourhood.
- Consultation CTA.
- No investment memo or closing calculator.

If a tenant needs a new fact, add it to `structured` once. Do not fork the
catalog.

## 6. Anti-patterns

- Reading the Webflow export instead of the MCP payload.
- Computing a price as `price_per_sqm × size`.
- Re-extracting documents inside an adapter.
- Writing CMS fields outside the publication/revision path.
- Using a tenant copy as the LLM source of truth.
- Adding a tenant-local schema or a second content store.
- Treating a single unit's surface as the development range.
- Recomputing identity (`slug`, city, category, currency) on every update, so a
  live URL or category moves with no change to the source.
- Letting an exchange rate trigger a write; the source axis is the sheet, not the
  currency market.

## 7. Checklist

- [ ] Target name is namespaced and stable.
- [ ] Field map is written down.
- [ ] Adapter reads `structured` and `price_per_sqm` as separate facts.
- [ ] Missing/conflicted fields are omitted, not guessed.
- [ ] Identity and classification are write-once; an update reads them from the
      remote record.
- [ ] Publication writes a revision with `base_revision`.
- [ ] Re-publish is idempotent.
- [ ] Fixture tests cover full, thin and conflicted data.
- [ ] The target is added to `PUBLICATION_TARGETS` or has a documented migration receipt.
