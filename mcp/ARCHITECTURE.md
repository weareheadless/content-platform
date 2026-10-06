# Casamigo MCP — Architecture

> **Status:** Design (locked 2026-08-01)
> **Companion to:** `PROJECT_STATUS.md` (current state) · `NORMALIZATION.md` (field specs)
> **Guiding principle:** A **self-contained, self-refreshing, coverage-first** catalog.
> Trade granularity for coverage. Use every data gap as a qualified callback.
>
> **Pipeline boundary:** The workspace also contains a separate legacy Qdrant
> pipeline under `/REAIupdate`. See [`../REAIupdate/PIPELINES.md`](../REAIupdate/PIPELINES.md)
> for the side-by-side map.

---

## 1. Design philosophy

The MCP is a **thin, standalone layer** that answers "what developments exist in
the Riviera Maya, and what do their official brochures say?" for an LLM — without
depending on the heavy `/REAIupdate` pipeline.

Three non-negotiable principles:

1. **Self-contained.** The MCP gathers, classifies, extracts, and refreshes its own
   data. It never *requires* Qdrant, Webflow, or the heavy pipeline to function.
   `/REAIupdate` is a **read-only seed source for the MCP core** (BaseTotal
   snapshot, `dev_data/*.json`, `exchange_rates.json`); MCP Webflow adapters
   may write Webflow content but never write Qdrant.
2. **Coverage over depth.** We want info on **all** developments, even if less
   accurate. Granularity (unit-level prices, geocoding, HOA) is *not* the MCP's job —
   that's the heavy pipeline's. The MCP's job is breadth + freshness.
3. **Gap = conversion.** Every missing or imprecise data point is an opportunity to
   propose a **callback** from a broker. The lack of granularity is a *feature*, not a
   bug.

> **Qdrant is optional, never a dependency.** If enriched data exists for a
> development, it may be surfaced — but the MCP must work identically without it.
> Enrichment is a *separate, optional* product, not a coupling.

### 1.1 Pipeline boundary

There are two top-level pipelines in the workspace:

- **Legacy `/REAIupdate` pipeline:** Qdrant-backed ingestion, enrichment, SEO,
  and `/REAIupdate/webflow/webflow_sync.py`. Its Webflow synchronizer includes
  publication and must not be used for new SQLite MCP data.
- **New `/MCP` pipeline:** Drive-to-SQLite catalog ingestion and extraction,
  exposed through MCP tools and optional Webflow adapters. Its routine linked
  sync patches reviewed items only; its full Property Listings workflow stages
  changes and keeps publication explicit. The compatibility helper
  `mcp_server/webflow.py::upsert_development_item` can create/publish MCPs
  items, but is not used by routine ingestion.

The rest of this document describes the new `/MCP` pipeline. The two systems can
target the same Webflow site, so `WEBFLOW` in a command name is not enough to
identify which pipeline will run.

---

## 2.5 Sub-development handling (properties, not developers)

**We list properties, not developers.** A Drive folder may belong to a developer
and contain sub-folders for multiple properties. Each sub-folder that is a
*complete development* (brochure + price list + pictures) is a valid property and
must be processed as its own development — never lumped into the parent.

**Rules:**
1. A sub-folder that is a complete development → process it as its own entry.
2. If that sub-development **already exists** in the catalog (has its own Drive
   folder) → **skip it** (don't duplicate; its own folder is the source of truth).
3. If it's **new** → create a new development entry and crawl it with the budget.
4. If one development has **2+ different valid folder hierarchies** (surprising
   edge case) → **process the 1st, flag the 2nd for human review** — do NOT crawl
   the 2nd until reviewed.
5. **Root-level files** → belong to the parent development itself.

**Detection:** an LLM structure classifier reads a **compact folder tree** (folder
names + file counts + root files — never the full file list) plus the known
development names, and identifies which sub-folders are complete developments vs.
doc-type organization. The regex classifier remains the fallback.

**Review queue:** flagged sub-developments are stored in a `review_queue` table
(dev name, folder path, reason) and held until a human reviews them.

---

## 2. Two-tier data model

| Tier | Source | Depth | Freshness | Role |
|---|---|---|---|---|
| **Basic** | Drive folders + brochure/price-list extraction | General info, price range, amenities, unit types, delivery, location | Incremental (md5 + modifiedTime) | Default. Powers search/compare for all devs. |
| **Enriched** (optional) | Legacy heavy `/REAIupdate` pipeline (Qdrant) | Unit-level prices, geocoding, HOA estimates, rental projection | Heavy, slow, costly | Surfaced *if present*; never required. |

The MCP tracks a per-development **`data_tier`** (`basic` / `enriched`) and a
**freshness date**, so the LLM can be honest about what it's looking at and when it
was last updated.

---

## 3. Data flow

```
[Drive folders] ──scanner──▶ [classify by filename] ──▶ [download + compress]
      │  (incremental: md5 + modifiedTime — only new/changed files)
      ▼
[extract: price(orig currency), amenities(canonical), unit_types,
          delivery, location_raw, description]  ──▶ SQLite catalog
      │
      ▼
[MCP tools: public search/browse/recommend/compare,
             get_development_summary, gated get_development_data,
             request_callback]
      │
      ▼
[LLM: owns general knowledge (zones, beach vs centro);
      converts currency at query time; surfaces freshness]
```

---

## 4. Incremental refresh (the "easy to update" promise)

Adapted from `/REAIupdate/pipeline/news_processor.py`. The MCP scanner is a
**self-contained daemon** that keeps data fresh without the heavy pipeline.

**Contract:**
- Track per-file state: **`md5_hash` + `modifiedTime`** (already in `documents`).
- Only reprocess files that are **new or whose md5 changed**.
- Re-run extraction when a `price_list` / `brochure` changes →
  **price range updates automatically** (e.g. cheap units sell out).
- Recompute **`delivery_status`** against "today" on each scan.
- Scan images for **new construction pictures / showroom** and tag them as fresh.

**What triggers re-extraction:**
- New file in a Drive folder.
- Existing file with a changed `md5` (content changed).
- Delivery date drift (recomputed, not re-extracted).

**What does NOT trigger it:** unchanged files, the heavy pipeline, manual intervention.

---

## 4.5 Unified sync core (`mcp_server/sync.py`)

All "is this development complete, and if not, fill it" logic lives in **one
module** (`mcp_server/sync.py`) so the update paths can't drift. Every trigger
script is a thin CLI over it:

| Script | Role |
|---|---|
| `scripts/scan_mcp_updates.py` | **Event-driven** — a Drive change triggers a full `sync.sync_development(dev)` after ingest. |
| `scripts/smart_re_extract.py` | **Gap-driven** — `sync.sync_catalog([--dev] [--dry-run])` fills missing fields. |
| `scripts/extract_price_data.py` | **Bulk** — `sync.sync_development(dev, force_price=True)` re-extracts prices even when present. |
| `scripts/backfill_price_sqm.py`, `scripts/crawl_basetotal_pdfs.py` | Historical one-offs over the shared `price_sqm` price path (inherit fixes automatically). |

`sync_development(dev)` checks every field and fills only gaps:

1. **Prices** — one 3-question LLM call per price list → `extracted.price_range` and unit surface range
   + `price_sqm` (+ `price_sqm_history` snapshot **only when values changed**).
2. **Full doc** — one LLM call per brochure/price list → amenities, description,
   unit_types, and **delivery** (new).
3. **Delivery** — written back to `developments.delivery` (raw) +
   `delivery_date` / `delivery_status` via `normalize.parse_delivery`.
   Conservative: never clobbers an existing real delivery value (year or
   immediacy/pre-sale keyword); empty/junk values are filled from docs.
4. **Captions** — `caption_development_images`, capped at `IMAGE_CAPTION_MAX`.

Hard rules enforced in the core (do NOT regress):
- `NO_PRICE_SIZE_DATA` is only set when the source genuinely lacks price/size
  data — a transient LLM failure on a data-bearing doc is a **retryable
  failure**, never a permanent skip.
- Weak vision estimates are re-extracted; existing good values are never
  clobbered; currency always via `resolve_currency`; history only on change.

---

## 5. Normalization (central spec)

All field normalization lives in **one documented module** — see `NORMALIZATION.md`.
High-level rules:

- **Amenities:** map free-text (EN/ES) → a small **canonical vocabulary**
  (`pool, gym, spa, rooftop, beach club, parking, security, elevator, jacuzzi,
  yoga, restaurant`). Comparison/filtering only works on canonical values.
- **Currency:** **store the price in its ORIGINAL currency + amount. Convert at
  query time** using the current rate. Never store a static converted price.
- **Delivery:** parse messy values (`may-2026`, `Inmediata`, `dic-2025`) → ISO date
  + derived `delivery_status` (`ready` / `under_construction` / `pre_sale`).
- **Location:** capture the **`location_raw` string as written in the brochure**
  ("Tulum, Region 10", "Playa del Carmen, Centro"). The LLM interprets it with its
  own knowledge — no geocoding, no knowledge base.

---

## 6. Currency policy (locked)

- **MXN is the default currency** for stored prices.
- **USD becomes the default only when no MXN price list is available.**
- Prices are stored in their **original currency + amount**.
- Conversion to the user's preferred currency happens **at query/compare time**
  using the **current** `exchange_rates.json`.
- `exchange_rates.json` must be **refreshed regularly** (small, cheap fetch) so
  conversions are never stale.
- Display both when useful: `2,000,000 MXN (~$105k USD)`.

---

## 7. Tool surface

| Tool | Purpose | Notes |
|---|---|---|
| `search_developments(query)` | Public name/location lookup | No email required. |
| `search_by_criteria(...)` | Public filtered/faceted browsing | Supports pagination, sorting, and facet counts. No email required. |
| `get_development_summary(name)` | Public single-development summary | No email and no document URLs. |
| `recommend_developments(...)` | Public explainable recommendations | Deterministic fit score plus reasons, tradeoffs, and missing data. |
| `get_development_data(name, email)` | Metadata + signed PDF links | Email gatekeeper. Surfaces freshness + data_tier. |
| `compare_developments(names, currency)` | Public side-by-side table | No email required; official documents remain gated. |
| `request_callback(email, ...)` | Arrange broker callback | **Structured intent** (see §8). |

---

## 8. Structured callback intent

The "gap → callback" loop is the business model. Make the gap explicit so the
broker's follow-up is actionable.

`request_callback` captures **structured intent**:
`wants = [unit_prices, hoa_estimate, site_visit, financing, floor_plans,
rental_projection, ...]`

This turns a vague note into a **qualified lead** ("they want the full price list
for AAK").

---

## 9. Honesty contract

The LLM must never overstate what it knows:

- **Freshness:** surface the document's `modified_time` — *"price from brochure,
  updated 2026-07-20"*.
- **data_tier:** *"from official brochure"* vs *"from our enriched database"*.
- **Confidence:** keep the existing `confidence` (0-1) banner; below 0.7 → partial
  quality warning.
- **No-data handling:** for devs with no docs, return the **basic row** (name,
  region, marketer, delivery, property type) + honest "not digitized yet" + callback
  offer — never a dead end.

---

## 10. What the MCP deliberately does NOT do

- **Unit-level price extraction** — heavy, costly, unreliable for non-standard docs.
  The legacy Qdrant pipeline owns that enrichment; the new MCP catalog does not
  require it.
- **Geocoding** — needs human-in-the-loop; defer to Qdrant. Brochure `location_raw`
  + LLM knowledge covers it.
- **HOA extraction** — presales rarely state it. Expose the **estimate method** from
  `/REAIupdate` as a *broker-side* tool, delivered via callback.
- **Rental projection** — route to callback, don't build extraction.
- **A general real-estate knowledge base** — the LLM already knows La Veleta, beach
  vs centro, etc. We only provide brochure-specific data.

---

## 11. Dependencies (kept minimal)

- Python 3.10 (`/REAIupdate/reai-venv`)
- `mcp` SDK 2.0.0 (`MCPServer`, no `FastMCP`)
- `google-api-python-client`, `PyMuPDF`, `Pillow`, `openai`, `requests`, `python-dotenv`
- System: `ghostscript`, `poppler-utils`
- nginx `secure_link` (signed, expiring links)
- **Read-only seeds:** BaseTotal snapshot, `dev_data/*.json`, `exchange_rates.json`
- **Refreshed:** `exchange_rates.json` (currency), Drive file states (incremental scan)

---

## 12. Open questions / next steps

1. **Enrichment seam** — if we ever surface Qdrant data, define the sync mechanism
   (periodic copy into SQLite vs live query). Currently **deferred** — MCP is
   standalone by default.
2. **`compare_developments`** — build after normalization (§5) is in place so the
   table is reliable.
3. **Lead email enablement** — `MCP_LEAD_EMAIL_ENABLED` is off; the loop is silent
   today. Enable when ready.
4. **Full crawl + extraction** — the data layer is intentionally empty until the
   architecture is locked; this doc is that lock.
