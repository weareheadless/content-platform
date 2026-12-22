# REAI Admin App — Legacy Qdrant Requirements, Architecture & Implementation

> Written 2026-07-23. This document is the design source of truth for the legacy
> admin app.
> **Principle: simplest solution, no over-engineering, reuse everything that works.**
>
> **Scope:** This app and its bidirectional sync target the legacy `/REAIupdate`
> Qdrant pipeline. The new `/MCP` SQLite workflow has separate Webflow adapters;
> see [`../../docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md) before changing sync behavior.

---

## Part A: Requirements

### A1. Full-Field Editing with Bidirectional Sync

All fields stored in Qdrant (`seo_optimized_listings`) must be editable through the app. Changes must sync to Webflow CMS so both systems stay in sync. Currently the app triggers the full `webflow_sync.py` subprocess on every save, which is ~30s of image processing, sub-collection sync, and Gemini enrichment — even for a 1-field typo fix.

### A2. HTML Field Rendering

The following fields contain generated HTML and are currently shown as raw monospace `<textarea>` elements — they are nearly impossible to visually review or edit:

```
introduction_html, vision_and_concept_html, social_and_entertainment_html,
investment_thesis_html, neighborhood_html, financing_plans_html,
investment_summary_html, services_and_comfort_html, wellness_and_recreation_html,
residences_html, developer_details_html, closing_costs_html,
hoa_estimation_html, investment_calculator_html, description, location_description
```

These must be: (a) rendered as formatted previews, (b) toggleable to source-edit mode.

### A3. Price Table as Editable Grid

The HTML price table (inside `residences_html` or similar field) must be parsed and rendered as an editable data grid — rows and columns the user can add/edit/delete. Changes are converted back to HTML on save.

### A4. News Processor / Alert System

When any field changes — whether manually in the app OR automatically by pipeline scripts (`price_updater.py`, `standalone_enricher.py`, etc.) — the system must:

- Detect the change (which field, old value, new value, which listing)
- Log it to an audit trail (`data/audit_log.jsonl`)
- Send email alerts via the existing Brevo integration (`lib/send_email.py`)

Example alerts: *"Price update on Akasha Homes: $180K → $195K"*, *"Delivery date updated on Aflora: Q1 2026 → Q3 2026"*.

**Key distinction:** The orchestrator (`lite_orchestrator.py`) triggers the ingestion pipeline automatically. Updates coming from the pipeline are automatic — the alert system notifies us so we can manually review and trigger any needed follow-up via the app.

### A5. Spanish Locale Sync

Webflow has two locales: English (primary) and Spanish (secondary). Every edit must push to both:

- **Non-HTML fields** (price, delivery, plain text): auto-inherited by Webflow's locale system — a single PATCH updates both.
- **HTML fields** (`*_html`, `description`): require Spanish translation via Gemini. When HTML fields change, trigger the existing `webflow_translation_sync.py`.

The Qdrant source of truth stores English only.

### A6. Authentication

Simple user/password authentication via HTTP Basic Auth. Credentials stored in `.env`. Applied to all routes except the login page.

### A7. Nginx Virtual Host & Firewall

New subdomain (e.g., `admin.casamigo.net`) proxying to uvicorn on `127.0.0.1:8000`. Firewall must block direct external access to port 8000.

### A8. Search, Filter & Audit Trail

- Search by development name on the dashboard
- Filter by sync status (Active, Orphaned, Archived, Draft, Broken Link)
- Minimal audit trail: append-only JSONL file logging every change

### A9. Out of Scope (for now)

- Image management (thumbnail, slider, amenity images) — these stay on the heavy sync path
- WYSIWYG rich text editor — preview toggle is simpler and sufficient
- No changes to how the orchestrator triggers the pipeline

---

## Part B: Current System

### B1. System Data Flow

```
Google Drive PDFs
      │
      ▼
dev_processor.py ──────► Qdrant "rivieramaya-reai" (raw extracted data)
      │
      ▼
lite_orchestrator.py ──► price_updater.py        ──┐  ┌── orchestrator_updater.py
                         standalone_enricher.py    ├──┤   (runs seo_listings_sync.py
                         image_processor.py        │  │    + webflow_sync.py for ALL
                         seo_prices_sync.py        │  │    listings with webflow_id)
                         webflow_sync.py          ─┘  │
                              │                       │
                              ▼                       ▼
                         Qdrant "seo_optimized_listings" (enriched, SEO-ready)
                              │
                              ▼
                         Webflow CMS (EN + ES locales)
```

### B2. Qdrant Collections

| Collection | Purpose | Key Fields |
|---|---|---|
| `rivieramaya-reai` | Raw extraction data | `development_name`, `units`, `last_processed_timestamp` |
| `seo_optimized_listings` | Enriched + SEO content | `development_name`, `webflow_item_id`, all `*_html` fields, `q_price_usd_min/max`, `delivery`, etc. |

### B3. Current `app.py` Routes

| Route | Method | Purpose |
|---|---|---|
| `/` | GET | Dashboard HTML (Jinja2 template) |
| `/api/schema` | GET | Webflow field schema via `get_webflow_field_details_map()` |
| `/api/status` | GET | Merge Qdrant points + Webflow items → sync status table |
| `/api/listings/{qdrant_id}` | GET | Fetch single Qdrant payload |
| `/api/listings/{qdrant_id}` | PUT | Update Qdrant → triggers **full** `webflow_sync.py` subprocess |
| `/api/heal/{qdrant_id}` | PUT | Repair broken Qdrant↔Webflow link by saving `webflow_item_id` |
| `/api/listings/{qdrant_id}` | DELETE | Delete point from Qdrant |
| `/api/webflow/{webflow_id}` | DELETE | Delete item from Webflow |

### B4. Problems

| Problem | Impact |
|---|---|
| **Save = full subprocess** | Images, sub-collections, Gemini all run for a typo fix. ~30s/save. |
| **HTML fields are raw textareas** | Cannot visually review or edit generated HTML. |
| **No change detection** | When `price_updater.py` changes a price, nobody knows. |
| **No auth** | Delete buttons, edit controls — open to the internet. |
| **No search/filter** | 1000+ listings, no way to find one. |
| **Raw `requests` calls in app.py** | Duplicated Webflow API logic instead of sharing `webflow_sync.py` code. |

---

## Part C: New Architecture

### C1. File Structure (what changes — 3 new, 2 modified, 1 rewritten)

```
/REAIupdate/
├── orchestrators/
│   ├── app.py                    # ← MODIFIED
│   └── lite_orchestrator.py      # ← UNTOUCHED
│
├── lib/
│   ├── webflow_client.py         # ← NEW: shared Webflow API wrapper
│   ├── change_tracker.py         # ← NEW: diff engine + alert dispatch + audit log
│   ├── send_email.py             # ← EXISTS, UNTOUCHED (reused)
│   └── ... (all other lib/* untouched)
│
├── webflow/
│   ├── webflow_sync.py           # ← UNTOUCHED (still called for heavy sync)
│   ├── webflow_translation_sync.py # ← UNTOUCHED (still called for ES translation)
│   └── ... (all other webflow/* untouched)
│
├── templates/
│   ├── index.html                # ← REWRITTEN
│   └── login.html                # ← NEW
│
├── data/
│   └── audit_log.jsonl           # ← NEW: append-only change log
│
├── bin/
│   └── launch_app.sh             # ← NEW: uvicorn launcher
│
└── .env                          # ← MODIFIED: add ADMIN_USER, ADMIN_PASS
```

### C2. Two-Tier Sync Strategy (the core architectural decision)

```
User clicks "Save" or pipeline script finishes
        │
        ▼
  ┌─────────────────┐
  │ 1. Update Qdrant  │  ← instant
  └────────┬────────┘
           │
           ▼
  ┌─────────────────┐
  │ 2. Detect changes │  ← compare old vs new payload
  └────────┬────────┘
           │
           ▼
  ┌─────────────────┐
  │ 3. Dispatch alerts│  ← log to audit_log.jsonl + email via Brevo
  └────────┬────────┘
           │
     ┌─────┴─────┐
     │           │
  HTML         Non-HTML
  fields       fields only
  changed?     changed?
     │           │
     ▼           ▼
┌─────────┐  ┌──────────┐
│ HEAVY    │  │ LIGHT    │
│ SYNC     │  │ SYNC     │
├─────────┤  ├──────────┤
│ Full     │  │ PATCH    │
│ webflow_ │  │ changed  │
│ sync.py  │  │ fields   │
│ + ES     │  │ only to  │
│ transl.  │  │ Webflow  │
│ subprocess│ │ API      │
├─────────┤  ├──────────┤
│ ~30s     │  │ ~1s      │
│ images,  │  │ no img,  │
│ prices,  │  │ no subs, │
│ docs,    │  │ no AI    │
│ Gemini   │  │          │
└─────────┘  └──────────┘
     │           │
     └─────┬─────┘
           ▼
     Both locales updated
```

**Light sync** = Direct `PATCH` to Webflow API with only changed fields. Both locales handled by Webflow's auto-inheritance. No images, no sub-collections, no Gemini.

**Heavy sync** = Full `webflow_sync.py` subprocess. Only triggered when HTML fields changed (requires ES translation via `webflow_translation_sync.py`).

### C3. `lib/webflow_client.py` — Shared Webflow API Wrapper

Extract ALL Webflow HTTP interactions into one module. `app.py` must never make raw `requests` calls to Webflow.

```python
# Re-exported from webflow_sync.py (DO NOT REWRITE — import them):
from webflow.webflow_sync import (
    create_session_with_retries,
    get_locales_automatically,
    get_webflow_field_details_map,
)

# NEW functions to implement:

def get_all_items(session, collection_id: str) -> dict[str, dict]:
    """Paginate through all items. Returns {item_id: item}. 
    Moves the inline loop currently in app.py's get_all_webflow_items()."""

def get_item(session, collection_id: str, item_id: str) -> dict:
    """Fetch a single Webflow item by ID."""

def patch_item(session, collection_id: str, item_id: str, 
               field_data: dict, cms_locale_ids: list = None) -> dict:
    """PATCH field_data to a Webflow item. 
    If cms_locale_ids provided, loops and patches each locale.
    This IS the light sync — no images, no sub-collections, no Gemini."""

def delete_item(session, collection_id: str, item_id: str) -> bool:
    """Delete/archive an item in Webflow."""

def map_qdrant_key_to_webflow_slug(qdrant_key: str, schema: dict) -> str | None:
    """Given a Qdrant key like 'q_price_usd_min', return the Webflow slug.
    Handles all overrides (e.g., 'q_price_usd_min' -> 'default-price-min')."""
```

### C4. `lib/change_tracker.py` — Diff Engine + Alert Dispatch

```python
from dataclasses import dataclass
from datetime import datetime, timezone

@dataclass
class ChangeEvent:
    field: str
    old_value: any
    new_value: any
    listing: str
    timestamp: str

def detect_changes(old: dict, new: dict, dev_name: str) -> list[ChangeEvent]:
    """Compare old and new payloads. Return ChangeEvent for every differing field.
    Skip 'last_processed_timestamp', 'processing_status', and other internal keys."""

def append_audit_log(changes: list[ChangeEvent], 
                     log_path: str = "data/audit_log.jsonl"):
    """Append one JSON line per change to the audit log file."""

def dispatch_email_alerts(changes: list[ChangeEvent]):
    """For each change, send email via lib.send_email.send_email().
    Subject: '[REAI Alert] {field} update on {listing}'"""

def dispatch_alerts(changes: list[ChangeEvent]):
    """Single entry point: calls append_audit_log + dispatch_email_alerts."""

def get_recent_alerts(log_path: str = "data/audit_log.jsonl", 
                      limit: int = 50) -> list[dict]:
    """Read last N lines from audit log, return as list of dicts."""
```

**Email format (reusing existing `lib/send_email.py`):**
```
Subject: [REAI Alert] q_price_usd_min update on Akasha Homes
Body:
  Field: q_price_usd_min
  Old: $180,000
  New: $195,000
  Listing: Akasha Homes
  Time: 2026-07-23 14:30 UTC
```

### C5. Auth Middleware (in `app.py`)

```python
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi import Depends, HTTPException, status

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS")

security = HTTPBasic()

def require_auth(credentials: HTTPBasicCredentials = Depends(security)):
    if credentials.username != ADMIN_USER or credentials.password != ADMIN_PASS:
        raise HTTPException(status_code=401, 
                          detail="Invalid credentials",
                          headers={"WWW-Authenticate": "Basic"})
    return credentials.username
```

Apply `dependencies=[Depends(require_auth)]` to the FastAPI app or a router that covers all `/api/*` routes. New `.env` entries:

```
ADMIN_USER=admin
ADMIN_PASS=<strong-password-here>
```

---

## Part D: Final API Routes

### D1. Dashboard & Auth

| Route | Method | Auth | Purpose |
|---|---|---|---|
| `/` | GET | Yes | Dashboard HTML. Returns 401 if not authed (browser shows native login prompt) |
| `/login` | GET | No | Fallback login page (optional — HTTP Basic works natively) |

### D2. Schema & Status

| Route | Method | Auth | Query Params | Purpose |
|---|---|---|---|---|
| `/api/schema` | GET | Yes | — | Webflow field schema (cached in frontend) |
| `/api/status` | GET | Yes | `?search=`, `?status=`, `?limit=`, `?offset=` | Qdrant↔Webflow merge with server-side search/filter/pagination |

### D3. CRUD

| Route | Method | Auth | Purpose |
|---|---|---|---|
| `/api/listings/{qdrant_id}` | GET | Yes | Fetch single Qdrant payload |
| `/api/listings/{qdrant_id}` | **PUT** | Yes | **New save logic (see D4)** |
| `/api/listings/{qdrant_id}/price-table` | GET | Yes | Parse HTML table → JSON grid for Tab 3 |
| `/api/heal/{qdrant_id}` | PUT | Yes | Repair broken Qdrant↔Webflow link (unchanged) |
| `/api/listings/{qdrant_id}` | DELETE | Yes | Delete from Qdrant |
| `/api/webflow/{webflow_id}` | DELETE | Yes | Delete from Webflow |

### D4. New PUT Handler Logic (pseudocode)

```python
async def update_listing(qdrant_id, request, background_tasks):
    new_payload = await request.json()
    
    # 1. Fetch old BEFORE update (for diff)
    old = qc.retrieve(ids=[qdrant_id])[0].payload
    
    # 2. Update Qdrant
    qc.set_payload(payload=new_payload, points=[qdrant_id])
    
    # 3. Detect & dispatch changes
    dev_name = new_payload.get("development_name") or old.get("development_name")
    changes = detect_changes(old, new_payload, dev_name)
    if changes:
        dispatch_alerts(changes)
    
    # 4. Classify: HTML changed or not?
    HTML_FIELDS = {"description", "location_description"} | {
        f for f in new_payload if f.endswith("_html")
    }
    html_changed = any(c.field in HTML_FIELDS for c in changes)
    
    # 5. Always run light sync (skips image/reference fields)
    background_tasks.add_task(light_sync, qdrant_id, new_payload, changes)
    
    # 6. Heavy sync only if HTML fields changed
    if html_changed:
        background_tasks.add_task(heavy_sync, dev_name)
    
    return {
        "status": "ok",
        "changes_detected": len(changes),
        "html_sync_queued": html_changed,
    }
```

### D5. Light Sync Background Task

```python
# Fields that CANNOT be light-synced (require heavy sync):
SKIP_LIGHT_SYNC = {
    "images", "thumbnail_url", "slider_images", 
    "square_image_1", "square_image_2", "square_image_3", 
    "square_image_4", "square_image_5", "amenity_showcase_images",
    "video_tour_url", "related_properties",
    "city", "property_type", "bedrooms", "listing_type",
    "available_property_types",
}

def light_sync(qdrant_id, payload, changes):
    webflow_id = payload.get("webflow_item_id")
    if not webflow_id: return
    
    session = create_session_with_retries()
    session.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"
    locales = get_locales_automatically(session, WEBFLOW_COLLECTION_ID)
    schema = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    
    field_data = {}
    for change in changes:
        if change.field in SKIP_LIGHT_SYNC: continue
        wf_slug = map_qdrant_key_to_webflow_slug(change.field, schema)
        if wf_slug:
            field_data[wf_slug] = change.new_value
    
    if field_data:
        patch_item(session, WEBFLOW_COLLECTION_ID, webflow_id, field_data, locales)
```

### D6. Alerts Endpoint

| Route | Method | Auth | Purpose |
|---|---|---|---|
| `/api/alerts` | GET | Yes | Returns last 50 audit log entries as JSON array |

---

## Part E: UI Design — `templates/index.html`

### E1. Dashboard

```
┌──────────────────────────────────────────────────────────┐
│  🔍 [Search by name...]   📊 [All Statuses ▼]           │
│  🔔 Alerts (12)  │  Showing 487 listings                │
├──────────────────────────────────────────────────────────┤
│  Name          │ Qdrant │ Webflow Status │ Price  │ Act  │
│  Akasha Homes  │  ✓     │ Active Sync   │ $180K  │ Edit │
│  Aflora        │  ✓     │ Draft         │ $250K  │ Edit │
│  ...                                                    │
└──────────────────────────────────────────────────────────┘
```

- Search: client-side filter with debounce, OR server-side via `?search=` (preferred for 1000+ listings).
- Filter dropdown: All / Active Sync / Orphaned in Qdrant / Orphaned in Webflow / Draft / Archived / Broken Link.
- Alerts bell: click opens dropdown with last 10 alerts. "View All" opens full alert history modal.

### E2. Edit Modal — 3 Tabs (was 2)

```
┌── Tab 1: Basic Info ──┬── Tab 2: Rich Text ────┬── Tab 3: Price Table ──┐
│                        │                         │                        │
│  text/select/switch    │  Per _html field:       │  Parsed <table> from   │
│  (same as current,     │  ┌────────────────────┐ │  residences_html:      │
│  ported from existing  │  │ [Rendered Preview] │ │  ┌──────────────────┐  │
│  dynamic generation)   │  │                    │ │  │Type  │Beds│Price │  │
│                        │  │  iframe srcdoc     │ │  │Condo │2   │$180K │  │
│                        │  └────────────────────┘ │  │Condo │3   │$250K │  │
│                        │  [Edit Source] toggle    │  │[+ Add Row]       │  │
│                        │                          │  └──────────────────┘  │
│                        │                          │                        │
│                        │                          │  Save regenerates      │
│                        │                          │  <table> HTML client-  │
│                        │                          │  side, sends in PUT    │
└────────────────────────┴──────────────────────────┴────────────────────────┘
```

### E3. Tab 2 — Rich Text (Pure client-side, no extra endpoint)

For each field with `info.type === 'RichText'`:
1. **Default: Preview** — render HTML in a sandboxed `<iframe srcdoc="...">`. Strip `<script>` tags for safety.
2. **Toggle: Edit Source** — iframe hides, `<textarea>` with raw HTML shows.
3. **Toggle back: Preview** — textarea hides, iframe re-renders with current textarea content.
4. The textarea IS the `dynamic-input` — its value gets sent on save like any other field.

### E4. Tab 3 — Price Table

**Endpoint: `GET /api/listings/{qdrant_id}/price-table`**

```python
@app.get("/api/listings/{qdrant_id}/price-table")
async def get_price_table(qdrant_id: str):
    points = qc.retrieve(collection_name=..., ids=[qdrant_id])
    payload = points[0].payload
    
    # Try common field names that contain price tables
    for field_key in ["residences_html", "price_table_html", "inventory_html"]:
        html = payload.get(field_key, "")
        if "<table" in html:
            soup = BeautifulSoup(html, "html.parser")
            table = soup.find("table")
            if table:
                headers = [th.get_text(strip=True) for th in table.find_all("th")]
                rows = [[td.get_text(strip=True) for td in tr.find_all("td")]
                        for tr in table.find_all("tr") if tr.find("td")]
                return {"field_key": field_key, "headers": headers, "rows": rows}
    return {"field_key": None, "headers": [], "rows": []}
```

**Client-side:** Renders editable `<table>` with contenteditable cells. Add Row / Delete Row buttons. On save, regenerates HTML via:

```javascript
function gridToHtml(headers, rows) {
    let h = '<table><thead><tr>';
    headers.forEach(c => h += `<th>${c}</th>`);
    h += '</tr></thead><tbody>';
    rows.forEach(row => {
        h += '<tr>';
        row.forEach(cell => h += `<td>${cell}</td>`);
        h += '</tr>';
    });
    h += '</tbody></table>';
    return h;
}
```

The regenerated HTML string is placed into the textarea for the source field (e.g., `residences_html`) and included in the normal PUT payload — no extra endpoint needed.

### E5. Alerts Dropdown

Fetches from `/api/alerts`, renders clickable dropdown with last 10 entries.

---

## Part F: Deployment

### F1. `bin/launch_app.sh`

```bash
#!/usr/bin/env bash
set -e
cd /REAIupdate
source reai-venv/bin/activate
export GOOGLE_APPLICATION_CREDENTIALS="/REAIupdate/service-account.json"
exec uvicorn orchestrators.app:app --host 127.0.0.1 --port 8000 --workers 2
```

### F2. Nginx — `/etc/nginx/sites-available/reai-admin`

```nginx
server {
    listen 443 ssl;
    server_name admin.casamigo.net;

    ssl_certificate     /etc/ssl/casamigo/fullchain.pem;
    ssl_certificate_key /etc/ssl/casamigo/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Enable: `ln -s /etc/nginx/sites-available/reai-admin /etc/nginx/sites-enabled/ && nginx -t && systemctl reload nginx`

### F3. Firewall

```bash
ufw allow 443/tcp
ufw allow 80/tcp
ufw deny 8000/tcp        # block direct uvicorn access
ufw reload
```

---

## Part G: Implementation Plan

| # | Task | Files | Effort | Depends On |
|---|---|---|---|---|
| 1 | Create `lib/webflow_client.py` — shared Webflow API wrapper | New | M | — |
| 2 | Create `lib/change_tracker.py` — diff, audit, email | New | S | — |
| 3 | Add auth middleware to `app.py` | Modify | S | — |
| 4 | Refactor `app.py` to use `webflow_client` (remove inline `requests`) | Modify | S | 1 |
| 5 | Implement new PUT handler with light/heavy sync split | Modify | M | 1, 2 |
| 6 | Add `/api/price-table` endpoint | Modify | S | — |
| 7 | Add `/api/alerts` endpoint | Modify | S | 2 |
| 8 | Add search/filter query params to `/api/status` | Modify | S | — |
| 9 | Rewrite `templates/index.html` — 3-tab, preview, price grid, alerts, search | Rewrite | L | 5, 6, 7, 8 |
| 10 | Create `templates/login.html` (optional fallback) | New | S | 3 |
| 11 | Create `bin/launch_app.sh` | New | S | — |
| 12 | Nginx config + firewall | New | S | — |
| 13 | Add `ADMIN_USER` / `ADMIN_PASS` to `.env` | Modify | S | 3 |

---

## Part H: Constraints & Anti-Patterns

### Must Do
- ✅ Reuse `webflow.webflow_sync` functions — import, don't rewrite
- ✅ Reuse `lib.send_email.send_email` — call from `change_tracker.py`
- ✅ Keep `webflow_sync.py`, `webflow_translation_sync.py`, `lite_orchestrator.py` untouched
- ✅ Keep all new Python in `lib/` — no new directories
- ✅ Bootstrap 5 + vanilla JS — no new frontend dependencies

### Must NOT Do
- ❌ No new Python package or directory
- ❌ No WYSIWYG editor (TinyMCE, Quill) — preview toggle is simpler
- ❌ No new Qdrant collection — `data/audit_log.jsonl` is sufficient
- ❌ No message queues, workers, or cron jobs for alerts
- ❌ No image editing in this iteration
- ❌ No modifications to pipeline scripts
- ❌ No changes to orchestrator pipeline logic

---

## Part I: Reuse Map

| Existing Code | Reused In | How |
|---|---|---|
| `webflow.webflow_sync.create_session_with_retries` | `lib/webflow_client.py` | Import |
| `webflow.webflow_sync.get_locales_automatically` | `lib/webflow_client.py` | Import |
| `webflow.webflow_sync.get_webflow_field_details_map` | `app.py` `/api/schema` | Already imported |
| `webflow.webflow_sync` (entire script) | `app.py` heavy sync | `subprocess.run` |
| `webflow.webflow_translation_sync` | `app.py` ES translation | `subprocess.run` |
| `lib.send_email.send_email` | `lib/change_tracker.py` | Function call |
| `qdrant_client.QdrantClient` | `app.py` | Already configured |
| Bootstrap 5 (CDN) | `templates/index.html` | Already loaded |
