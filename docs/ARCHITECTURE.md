# Architecture

Status: current (2026-11-06). Supersedes the 2026-08-01 design (removed;
see git history).

## 1. What this repository is

`content-platform` is the canonical real-estate data layer for the Riviera
Maya. It is not a website.

The MCP catalog owns the facts. Tenant sites are projections of those facts in
their own format. The MCP server exposes the same facts to LLMs.

```
Developer Drive folders
        │ scan + extract
        ▼
MCP catalog (SQLite) ──────────────► MCP server ──► LLMs
        │
        ▼
MCP publication (immutable revision)
        │
        ├──► Payload adapter ──► Casamigo
        ├──► Wix adapter     ──► Susi Macdonald / rentals
        └──► Webflow adapter ──► legacy Casamigo (transitional)
```

The important boundary: **facts live once, in MCP**. An adapter may change the
shape, language and emphasis of a listing, but it must not invent or re-derive
a fact.

## 2. Layers

### 2.1 Sources

Each development has a Drive folder mapped to its slug. The folder holds the
developer's documents: brochures, price lists, availability maps, financing
plans, technical specs, photos and construction updates.

`mapping_service.py` verifies that a folder is a complete, unique development
root. `sync.py` downloads and classifies new or changed files. A file is
re-processed only when its `md5` or `modifiedTime` changes.

### 2.2 Catalog

The catalog is SQLite (`mcp/data/mcp_catalog.db`). The tables that matter for
publishing:

| Table | Owns |
|---|---|
| `developments` | Identity: name, slug, location, zone, delivery, status |
| `documents` | Source files, doc type, hash, modified time, public/private |
| `extracted` | One AI extraction per document (`data` JSON) |
| `price_sqm` | Sampled price per m² and observed unit surface range |
| `publication_drafts` | Mutable draft per target (`mcp`, `webflow`, ...) |
| `publication_revisions` | Immutable published snapshot per target |
| `investment_analysis_cache` | Research-backed brief keyed by source fingerprint |
| `jobs` / `change_events` / `review_cases` | Durable work, audit trail, exceptions |

`documents` is the source of truth for what was extracted. `extracted` is the
source of truth for what the AI read. `structured` (below) is the resolved view
that adapters consume. Never publish directly from `documents` or `extracted`.

### 2.3 Extraction

`sync.sync_development(dev)` is the single extraction path. It fills gaps and
re-extracts changed documents:

1. **Prices** — one bounded call per price list: `price_range`, currency, unit
   types, observed surface range. The same call writes `price_sqm` samples.
2. **Full document** — one call per brochure/price list: description, unit
   types, amenities, delivery, developer.
3. **Delivery** — written back to `developments.delivery` and normalized into a
   status class.
4. **Images** — classified as marketing, construction or non-property.

Every trigger script (`scan_mcp_updates.py`, `smart_re_extract.py`,
`extract_price_data.py`) is a thin CLI over `sync.py`. Do not add a second
extraction path.

### 2.4 Fact resolution

`catalog._build_structured(slug, documents)` merges the per-document
extractions into one `structured` dict. This is the contract adapters read.

Key fields:

| Field | Meaning |
|---|---|
| `price_range` | Source-stated range or starting price, with currency |
| `currency` | Currency of the unit prices |
| `size_m2_min` / `size_m2_max` | Development surface range |
| `bedrooms_min` / `bedrooms_max` | Documented unit configurations |
| `unit_types` | Source wording for the mix |
| `amenities` | Canonical amenity vocabulary |
| `developer_name` | Explicit source identity |
| `fact_evidence` | Observations: field, value, source, quote |
| `fact_conflicts` | Observations that disagree |
| `manual_fact_overrides` | Operator-provided values with a source label |

Rules:

- **Price range is source-stated.** It comes from the most recently modified
  priced price list, then an availability map, then a brochure. Never infer it.
- **Price/m² is sampled.** `price_sqm` estimates a representative rate from a
  few units. It is a market signal, not a unit price. Never multiply it by a
  surface to produce a listing price.
- **Size range is the development range.** A single unit's surface is not a
  range. If only one unit is known, keep it as a single-unit fact and do not
  present it as the development range.
- **Conflicts are recorded, not guessed.** A field with unresolved conflict is
  omitted from publication. The page uses its designed empty state.
- **Manual overrides are explicit.** They carry a source label and survive
  re-extraction. They are not a silent correction of a source fact.

Delivery is read from `development.delivery` and normalized into
`development.delivery_status`; it is not duplicated in `structured`.

`price_per_sqm` is published separately from `structured.price_range`. Adapters
must not merge them into one number.

### 2.5 Publication

The MCP publication is the canonical snapshot that adapters consume.

1. `build_mcp_generated_payload(dev_slug)` calls
   `catalog.build_payload(include_published=False)` and appends
   `_source_manifest` (document hashes and modified times).
2. `generate_mcp_draft` merges generated values with the draft's operator
   overrides, validates the result and saves a `publication_drafts` row with a
   content hash and revision.
3. `publish_mcp` writes an immutable `publication_revisions` row. The payload
   in that row is what downstream adapters should read.
4. A tenant draft records `base_revision`: the MCP revision it was built from.
   If the MCP revision changes, the tenant draft is stale.

`publication_drafts` and `publication_revisions` are the tenant-copy model. A
tenant copy is disposable: it can always be rebuilt from the MCP revision plus
its own overrides.

### 2.6 Adapters

An adapter maps the MCP payload to one destination. It is deterministic: no
LLM, no extraction, no fact invention.

| Adapter | Module | Destination | State |
|---|---|---|---|
| Payload | `payload_listing.py` | Casamigo (Payload/Cloudflare) | Current |
| Wix | `wix_content.py`, `wix_service.py` | Susi Macdonald, rentals | Current |
| Webflow | `webflow_service.py` | Legacy Casamigo | Transitional |

The Wix rental extraction/publishing workflow is a supported path for Susi's
rentals. Do not treat it as legacy or remove it with the Webflow adapter.

The full adapter contract is in [`ADAPTERS.md`](ADAPTERS.md).

### 2.6.1 Weekly city research

The weekly city brief is backend work, not an adapter. It has the same
provider/consumer boundary as the rest of the platform:

- **Provider:** `reaiupdate/scripts/refresh_city_brochures_weekly.py` reads only
  the MCP catalog — `reaiupdate/mcp_city_source.py` for the tracked cities and
  the publishable listings, `webflow/city_intelligence_mcp.py` for market
  context — and writes a research packet plus a city package.
- **Consumers:** Wix city guides and the Susi blog read
  `<city>_city_research.json`; Casamigo's market desk reads
  `<city>_city_brochure_package.json`.

The research never reads a tenant (no Webflow CMS, no Payload API, no Wix). A
consumer that needs different data changes the artifact or its own adapter, not
the provider read. The city package's shortlist is built from MCP developments
with a public route, image and price; an empty shortlist is a valid "no current
inventory" result, not a source failure.

### 2.6.2 Generated site datasets

Scheduled generators publish to the site's own data host, not to a CMS:
`reaiupdate/lib/site_publish.py` writes `/var/www/reai_assets/casamigo/<name>.json`,
served as `https://static.casamigo.net/assets/casamigo/<name>.json`. The market
ticker, daily pick, weekly report, market monitor and listing signals follow
this contract. The exported pages keep their snapshot and swap in the current
dataset at runtime; a failed request leaves the snapshot untouched.
`PUBLISH_TARGET=site` selects this destination and `webflow_configured()` gates
the legacy Webflow write.

### 2.7 Tenants

A tenant is a destination plus a format. The facts are shared; the format is
not.

| Tenant | Format | Facts it shows |
|---|---|---|
| Casamigo | Investment listing | Price range, sampled price/m², memo, price list, map, timeline, calculator |
| Susi Macdonald | Buyer advisory | Price range, unit mix, location, gallery, consultation CTA |
| Future | Whatever the adapter maps | The subset its business needs |

Tenant overrides (copy, gallery order, branding, contact flow) live with the
tenant copy. Canonical facts are read-only.

### 2.8 LLM access

The MCP server (`mcp_server/server.py`) is the LLM-facing interface. It reads
the canonical catalog, not a tenant copy.

- An LLM answer should be traceable to a development, a document and a date.
- A tenant copy is a publishing cache; it is not the source of truth.
- The investment brief is a content generator that consumes resolved facts. It
  is not an extractor and must not be used to fill fact gaps.

## 3. Update policy

The target policy separates cheap fact updates from expensive analysis.

**Facts update themselves.** A new or changed price list, delivery date or
document updates the resolved facts and the tenant copies. No analysis
regeneration is required.

**Analysis is capped.** The research-backed brief is the expensive artifact.
It regenerates at most once per 30 days per tenant-listing, and only when the
analysis input hash changed. The input hash covers the facts that can change
the thesis:

- listing type
- price range and sampled price/m²
- unit mix and surface range
- amenities
- developer identity
- delivery **class** (`presale` / `under_construction` / `ready`), not the
  exact delivery date
- city research version
- writer/prompt version

A delivery date change updates the fact; it does not invalidate the analysis.
A delivery class change does.

**Thin facts get a verified-facts summary.** When there is not enough evidence
for a researched brief, publish a short template built from the verified facts
("From $X · 1–3 bedrooms · 65–120 m² · presale · Tulum. Full underwriting
pending."). Do not publish a negative verdict built from missing data.

**Materiality.** Price/m² moves above 10%, a delivery class change, a unit-mix
change or a developer identity change mark the analysis stale. Everything else
is a fact update.

## 4. Current state and known gaps

The architecture above is the target. These are the current exceptions; they
are migration work, not reasons to add a parallel design.

| Gap | Where | Effect |
|---|---|---|
| `PUBLICATION_TARGETS` is `{mcp, webflow}` | `db.py` | Payload and Wix are direct adapters, not revision-backed targets |
| `build_payload` prefers the last published MCP revision | `catalog.py` | A new document can leave the MCP snapshot stale until republished |
| Casamigo preview push reads the Webflow export | `ops/push_listing_preview.py` | It bypasses the Payload adapter and can synthesize a price |
| `source_hash` includes `dev` and `documents` | `investment_analysis_service.py` | A delivery date or photo change invalidates the analysis |
| `size_m2_min/max` can be a single unit | `catalog.py` | Jade shows 91.91 m² instead of the 41.94–77.2 m² range |
| `validation.py` checks completeness, not coherence | `validation.py` | Price range vs price/m², sale vs rental and size vs unit mix are not gated |
| Analysis input uses the exact delivery date | `reuse_components.py` | Every date change can force an expensive regeneration |
| No monthly analysis cap yet | `investment_analysis_service.py` | A changed input can regenerate immediately; the 30-day cap is target policy |
| No verified-facts template yet | `reuse_components.py` | Thin listings fall back to a researched brief or nothing |

Do not solve these by adding another fact store, a second extraction path or a
tenant-specific schema. Fix the canonical layer and let the adapters follow.

## 5. Design rules

1. **One fact store.** MCP owns the facts. Tenant copies are projections.
2. **No synthetic unit prices.** A source-stated range and a sampled price/m²
   are different facts.
3. **No adapter re-derivation.** If two adapters need the same value, resolve
   it once in `structured`.
4. **No LLM in adapters.** Context-sensitive judgment belongs in extraction and
   analysis, not in field mapping.
5. **Omit, don't guess.** A conflicted field is hidden; the page has an empty
   state for it.
6. **Fail closed.** Missing tenant identity, source, schema or binding is an
   error, not a fallback.
7. **LLMs read MCP.** A tenant copy is not the source of truth for an answer.

## 6. Glossary

- **Development** — one property project (not a developer).
- **Document** — one source file in a development's Drive folder.
- **Extraction** — the AI reading of one document.
- **Structured** — the resolved fact view for a development.
- **Price range** — the source-stated unit price range.
- **Price/m²** — a sampled estimate from a few units, separate from the range.
- **MCP revision** — an immutable published snapshot of the structured facts.
- **Tenant copy** — a destination-specific projection of an MCP revision.
- **Adapter** — the deterministic mapping from MCP facts to a tenant format.
