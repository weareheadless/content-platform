# Price Table & JSON-LD Refactor — Implementation Guide

> Written 2026-07-24. Feed this to the coding sub-agent.  
> Corrected after codebase audit — all line numbers verified against source.
>
> **Scope:** This guide applies to the legacy `/REAIupdate` Qdrant-to-Webflow
> path. The new `/MCP` SQLite workflow has a separate staged Property Listings
> pipeline. See [`../PIPELINES.md`](../PIPELINES.md) before changing sync code.

---

## Problem

1. **Stale price table** — `residences_html` (the inventory accordion) is only generated during `seo_listings_sync.py` runs (line 3312). Manual price edits via `app.py` don't update it. The table shows old prices.
2. **Stale JSON-LD** — `json_ld_data` in Qdrant is only set during SEO generation (lines 3471-3472). Google sees stale `lowPrice`/`highPrice`.
3. **Inline CSS bloat** — ~40-50KB of inline `style="..."` per listing. 300 listings = 12-15MB of wasted payload per sync.

## What we already cleaned up

| File removed | Why |
|---|---|
| `seo/seo_prices_sync.py` | Dead code — only called by dead orchestrators |
| `orchestrators/lite_orchestrator.py` | Dead — no launch script, never executed |
| `orchestrators/master_updater.py` | Dead — no launch script, never executed |

The only file that writes `residences_html` is `seo/seo_listings_sync.py`. The only active orchestrators are `orchestrator.py` and `orchestrator_updater.py` — both call `seo_listings_sync.py`.

---

## Architecture: `lib/table_builder.py`

A pure-function module usable by both `seo/seo_listings_sync.py` (full SEO generation) and `orchestrators/app.py` (manual price edits). No AI calls, no subprocess — pure data transformation.

### Function 1: `build_inventory_table(processed_inventory, exchange_rate) -> str`

Replaces `create_inventory_html_table()` at lines 769-969 of `seo_listings_sync.py`.

**CRITICAL:** The existing table is a `<details>`/`<summary>` accordion, NOT a flat `<table>` element. The new version must preserve this structure:

```html
<div class="reai-table-wrapper">
  <details class="reai-typology" open>
    <summary class="reai-summary">
      <span class="reai-typology-name">1-Bedroom Condo</span>
      <span class="reai-price">From $180,000 USD</span>
      <span class="reai-availability">Available</span>
    </summary>
    <div class="reai-units">
      <!-- Sub-table for individual units in this typology -->
    </div>
  </details>
</div>
```

The old function (201 lines, lines 769-969) uses inline styles. The new version uses CSS classes:

| Old inline | New class |
|---|---|
| `style="padding:12px; text-align:left; border-bottom:1px solid #eee"` | `class="reai-td"` |
| `style="background:#f8f9fa; padding:15px; font-weight:600"` | `class="reai-th"` |
| `style="overflow-x:auto; border-radius:8px; box-shadow:..."` | `class="reai-table-wrapper"` |
| `style="background:#fcebe9"` (sold row) | `class="reai-sold"` |
| `style="background:#e6f4ea"` (available row) | `class="reai-available"` |
| All progress bar styles | `class="reai-progress"` / `reai-progress-fill` |

### Function 2: `build_json_ld(processed_inventory, payload, dev_name) -> dict`

Extracted from `_assemble_json_ld_data()` (ListingGenerator method, lines 2945-3085). Returns a Python dict (not a JSON string — the caller stringifies it).

**CRITICAL:** This function needs `processed_inventory` — NOT raw `unit_prices`. The inventory includes enriched data from `_enrich_units_with_inventory_map()` (images, floor plan URLs). Without enrichment, the JSON-LD will be missing images and offer details.

### Signatures

```python
# lib/table_builder.py

def build_inventory_table(processed_inventory: list[dict], exchange_rate: float) -> str:
    """Generate accordion inventory table HTML with CSS classes.
    Returns empty string if processed_inventory is empty."""

def build_json_ld(processed_inventory: list[dict], payload: dict, dev_name: str) -> dict:
    """Generate schema.org JSON-LD dict (ApartmentComplex/Product hybrid).
    Uses processed_inventory for offers, images, floor plans.
    Returns a dict — caller handles json.dumps()."""
```

### CSS block

A companion `<style>` block must exist in two places:
1. **Webflow site-wide `<head>`** — inject once via Webflow custom code settings. Reference at `templates/webflow_css.html`.
2. **Admin app iframe preview** — embed the same CSS in every iframe `srcdoc` when rendering Tab 2 previews.

---

## Implementation Steps

### Step 1: Create `lib/table_builder.py`

Read the source functions to replicate their logic exactly, then convert to class-based CSS:

| Read this | Lines | What to extract |
|---|---|---|
| `create_inventory_html_table()` | 769-969 | Accordion structure, color coding, progress bars, unit detail rows |
| `_assemble_json_ld_data()` | 2945-3085 | Schema types, AggregateOffer, per-typology Offer objects |

The new functions must produce IDENTICAL visual output — only the style mechanism changes from inline to classes.

### Step 2: Modify `seo/seo_listings_sync.py`

Three edits:

**Edit A — Replace table call (line ~3304):**
```python
from lib.table_builder import build_inventory_table
inventory_table = build_inventory_table(processed_inventory, mxn_rate)
```

**Edit B — Replace JSON-LD call (lines 3471-3472):**
```python
from lib.table_builder import build_json_ld
json_ld_dictionary = build_json_ld(processed_inventory, final_payload, dev_name)
```

**Edit C — Remove `create_inventory_html_table` (lines 769-969).** Keep `_assemble_json_ld_data` for now.

### Step 3: Modify `orchestrators/app.py` — rebuild table on price save

Add a helper that runs after Qdrant update but before light sync:

```python
def rebuild_inventory_on_price_change(qdrant_id: str, changes: list):
    """If any price field changed, rebuild inventory table + JSON-LD in Qdrant."""
    price_fields = {"q_price_usd_min", "q_price_usd_max", "q_price_mxn_min",
                    "q_price_mxn_max", "unit_prices"}
    if not any(c.field in price_fields for c in changes):
        return

    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points: return
    payload = points[0].payload
    unit_prices = payload.get("unit_prices", [])
    if not unit_prices: return

    # Group into typologies (same logic as seo_listings_sync)
    exchange_rate = get_exchange_rate()
    processed_inventory = group_inventory(unit_prices, exchange_rate)  # from table_builder

    from lib.table_builder import build_inventory_table, build_json_ld
    new_table = build_inventory_table(processed_inventory, exchange_rate)
    new_json_ld = build_json_ld(processed_inventory, payload, payload.get("development_name", ""))

    qc.set_payload(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
        payload={"residences_html": new_table, "json_ld_data": json.dumps(new_json_ld)},
        points=[qdrant_id],
    )
```

Wire into both `update_single_field` and `update_listing` handlers.

**Important:** Merge price + table + JSON-LD into ONE `qc.set_payload()` call.

### Step 4: Add inventory endpoint, fix Tab 3

The current `get_price_table` endpoint parses HTML with `soup.find("table")` — doesn't work on accordions. Replace with a new endpoint:

```python
@app.get("/api/listings/{qdrant_id}/inventory")
async def get_inventory(qdrant_id: str, _=Depends(require_auth)):
    """Return structured inventory from unit_prices."""
    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points: raise HTTPException(status_code=404, detail="Not found")
    return {"units": points[0].payload.get("unit_prices", [])}
```

Update `templates/index.html` Tab 3 to call `/api/listings/{id}/inventory`.

### Step 5: CSS — admin iframe preview + Webflow reference

In `templates/index.html`: embed the CSS block in a `<script type="text/css-template" id="reai-css">` tag. The `togglePreview()` function prepends it to iframe `srcdoc`.

Create `templates/webflow_css.html` as the reference CSS to copy-paste into Webflow site `<head>`.

---

## Files changed

| File | Action | What |
|---|---|---|
| `lib/table_builder.py` | **Create** | `build_inventory_table()`, `build_json_ld()`, `group_inventory()` |
| `seo/seo_listings_sync.py` | **Modify** | Replace inline table (L769-969) and JSON-LD (L2945-3085) calls |
| `orchestrators/app.py` | **Modify** | `rebuild_inventory_on_price_change()`, `GET /api/listings/{id}/inventory` |
| `templates/index.html` | **Modify** | CSS block, update Tab 3 to `/inventory` endpoint |
| `templates/webflow_css.html` | **Create** | Reference CSS for Webflow site head |

---

## Constraints

- ❌ Don't touch `orchestrator.py` or `orchestrator_updater.py`
- ❌ Don't change the accordion structure (`<details>`/`<summary>`)
- ❌ Don't use inline styles in the new table
- ❌ Don't skip `_enrich_units_with_inventory_map` for JSON-LD
- ❌ Don't make separate Qdrant writes — merge into one `set_payload`
- ❌ Don't create new directories
