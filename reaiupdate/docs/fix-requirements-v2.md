# REAI Admin App — Fix Requirements v2

> Written 2026-07-24. Feed this to the coding sub-agent.  
> **These are CORRECTIONS to the current implementation, not a fresh build.**
>
> **Scope:** These requirements apply to the legacy `/REAIupdate` Qdrant/admin
> path. They do not apply to the new `/MCP` SQLite workflow. See
> [`../PIPELINES.md`](../PIPELINES.md) for the boundary map.

---

## Issues Found

### 1. ❌ Email Alerts — MUST BE REMOVED

`lib/change_tracker.py` sends an email via Brevo for every field change. This is wrong:
- A single save with 15 changed fields sends 15 emails
- Emails were never required — the user only needs a UI log

### 2. ❌ Audit Log — One Line Per Field (wrong)

Currently `append_audit_log` writes one JSON line **per field** changed. A global save produces N log lines. Should be **one line per save** with all changed fields inside.

### 3. ❌ No Single-Field Save

The only save action is "Save & Sync" which sends the ENTIRE payload. Users need to be able to change just one field (like `delivery` date or `q_price_usd_min`) and save only that field.

### 4. ❌ No Spanish Locale Editing

Webflow has Spanish translations of all HTML fields. The app must let users view and edit the Spanish versions, then push them to Webflow's ES locale.

### 5. ❌ Full Payload Save Triggers "Changes" on Unchanged Fields

The current PUT handler compares old vs new payload, but the frontend sends every field in the payload — even unchanged ones. Any formatting difference (e.g., number as string vs int) triggers a false "change".

---

## Required Fixes

### Fix 1: `lib/change_tracker.py` — Remove Email, Consolidate Log Format

**Delete entirely:**
- `dispatch_email_alerts()` function — remove it completely
- The `from lib.send_email import send_email` import

**Rename and simplify:**
- `dispatch_alerts(changes)` → just call `append_audit_log(changes)`. No email.

**Change audit log format — one line per save:**

**Current (wrong):** One JSONL line per field changed:
```
{"field": "q_price_usd_min", "old_value": "...", "new_value": "...", "listing": "Akasha", "timestamp": "..."}
{"field": "delivery", "old_value": "...", "new_value": "...", "listing": "Akasha", "timestamp": "..."}
```

**New (correct):** One JSONL line per save, with all changes inside:
```
{"listing": "Akasha", "timestamp": "2026-07-24T10:00:00Z", "changes": [{"field": "q_price_usd_min", "old": ..., "new": ...}, {"field": "delivery", "old": ..., "new": ...}]}
```

**Changes to `append_audit_log`:**
```python
def append_audit_log(changes: list[ChangeEvent], log_path: str = "data/audit_log.jsonl"):
    """Write ONE line per save with all changes inside."""
    if not changes:
        return
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    record = {
        "listing": changes[0].listing,
        "timestamp": changes[0].timestamp,
        "changes": [{"field": c.field, "old": repr(c.old_value), "new": repr(c.new_value)} for c in changes]
    }
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
```

### Fix 2: `orchestrators/app.py` — New Single-Field Save Endpoint

Add a new route that saves just ONE field:

```python
@app.put("/api/listings/{qdrant_id}/field/{field_key}")
async def update_single_field(
    qdrant_id: str,
    field_key: str,
    request: Request,
    background_tasks: BackgroundTasks,
    _=Depends(require_auth),
):
    """Update a single field in Qdrant and sync to Webflow."""
    body = await request.json()
    new_value = body.get("value")

    # 1. Fetch old payload
    old_points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not old_points:
        raise HTTPException(status_code=404, detail="Not found")
    old_payload = old_points[0].payload

    # 2. Update only this field in Qdrant
    qc.set_payload(
        collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION,
        payload={field_key: new_value},
        points=[qdrant_id],
    )

    # 3. Build a minimal change payload for detection
    old_val = old_payload.get(field_key)
    dev_name = old_payload.get("development_name", "Unknown")
    
    # 4. Detect single change and log
    if str(old_val) != str(new_value):
        changes = detect_changes({field_key: old_val}, {field_key: new_value}, dev_name)
        append_audit_log(changes)

    # 5. Light sync or heavy sync depending on field type
    html_changed = field_key.endswith("_html") or field_key in HTML_FIELDS
    if html_changed:
        background_tasks.add_task(heavy_sync, dev_name)
    else:
        # Light sync for single field
        background_tasks.add_task(light_sync_single_field, qdrant_id, field_key, new_value)

    return {"status": "ok", "field": field_key, "html_sync_queued": html_changed}
```

Also add a helper:
```python
def light_sync_single_field(qdrant_id, field_key, new_value):
    """Light sync a single field to Webflow."""
    # Read the payload to get webflow_id
    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points: return
    webflow_id = points[0].payload.get("webflow_item_id")
    if not webflow_id: return

    if field_key in SKIP_LIGHT_SYNC:
        return  # Need heavy sync

    s = create_session_with_retries()
    s.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"
    locales = get_locales_automatically(s, WEBFLOW_COLLECTION_ID)
    schema = get_webflow_field_details_map(WEBFLOW_COLLECTION_ID, WEBFLOW_API_KEY)
    if not schema: return

    wf_slug = map_qdrant_key_to_webflow_slug(field_key, schema)
    if wf_slug:
        patch_item(s, WEBFLOW_COLLECTION_ID, webflow_id, {wf_slug: new_value}, locales)
```

### Fix 3: `orchestrators/app.py` — Fix Full-Save to Avoid False Changes

The current full-save PUT handler compares old vs new payloads correctly, but the frontend sends every field. The issue is that `detect_changes` uses `!=` comparison which can be inconsistent for different types.

Fix: In the PUT handler, before calling `detect_changes`, normalize both old and new payloads to only include fields that are actually in the update payload (not the full Qdrant payload):

```python
# In the PUT handler, after getting new_payload and old_payload:
# Only compare fields that are in the new update
comparison_old = {k: old_payload.get(k) for k in new_payload}
comparison_new = {k: new_payload.get(k) for k in new_payload}
changes = detect_changes(comparison_old, comparison_new, dev_name)
```

This ensures unchanged fields (which aren't in the update) don't trigger false changes.

### Fix 4: `templates/index.html` — Single-Field Save UI

Add an inline save button next to each field in the Basic Info tab:

```
┌────────────────────────────────────────────┐
│  Default Price Min: [$180,000] [Save]     │
│  Delivery Date:     [Q1 2026]    [Save]   │
└────────────────────────────────────────────┘
```

Implementation: each field gets a small "Save" button that calls:
```javascript
async function saveSingleField(qdrantId, fieldKey, value) {
    await fetch(`/api/listings/${qdrantId}/field/${fieldKey}`, {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({value: value})
    });
    showToast(`✅ ${fieldKey} saved`);
    loadData();
}
```

### Fix 5: `templates/index.html` — Spanish Locale Tab

Add a 4th tab "Español" to the edit modal that shows Spanish translations. The Spanish data comes from Webflow's ES locale, fetched via a new endpoint.

**New endpoint in app.py:**
```python
@app.get("/api/listings/{qdrant_id}/es")
async def get_spanish_locale(qdrant_id: str, _=Depends(require_auth)):
    """Fetch Spanish locale data from Webflow for this listing."""
    points = qc.retrieve(collection_name=SEO_OPTIMIZED_LISTINGS_COLLECTION, ids=[qdrant_id])
    if not points: raise HTTPException(status_code=404, detail="Not found")
    
    webflow_id = points[0].payload.get("webflow_item_id")
    if not webflow_id: raise HTTPException(status_code=404, detail="No Webflow ID")
    
    # Fetch Spanish locale from Webflow
    es_locale_id = "698ba3bd41a34267b5d685ad"  # from .env WEBFLOW_LOCALE_ID_ES
    
    s = create_session_with_retries()
    s.headers["authorization"] = f"Bearer {WEBFLOW_API_KEY}"
    
    # Get the item with Spanish locale
    from lib.webflow_client import get_item
    item = get_item(s, WEBFLOW_COLLECTION_ID, webflow_id)
    
    # Fetch Spanish-specific field data
    es_url = f"https://api.webflow.com/v2/collections/{WEBFLOW_COLLECTION_ID}/items/{webflow_id}"
    try:
        res = s.get(es_url, params={"cmsLocaleId": es_locale_id})
        res.raise_for_status()
        es_data = res.json().get("fieldData", {})
    except:
        es_data = {}
    
    return {"es_fields": es_data}
```

**In the template:** Tab 4 "Español" shows RichText fields with their Spanish translations in read-only mode (initially), fetched from the new endpoint. These can be edited and saved, then pushed to Webflow's ES locale.

### Fix 6: `templates/index.html` — Updated Alert Format

The alerts dropdown should show one entry per save (not per field). Example:

```
┌──────────────────────────────────────────┐
│ 🔔 Recent Alerts                        │
├──────────────────────────────────────────┤
│ Akasha Homes — 3 fields changed         │
│   q_price_usd_min, delivery, city       │
│   2 hours ago                           │
├──────────────────────────────────────────┤
│ Aflora — 1 field changed                │
│   delivery                              │
│   5 hours ago                           │
└──────────────────────────────────────────┘
```

The `loadAlerts()` JavaScript function needs to be updated to parse the new log format (`{listing, timestamp, changes: [...]}`).

---

## Summary of Files to Modify

| File | Changes |
|---|---|
| `lib/change_tracker.py` | Remove `dispatch_email_alerts`. Change `append_audit_log` to one-line-per-save. Remove Brevo import. |
| `orchestrators/app.py` | Add `PUT /api/listings/{id}/field/{key}`. Add `GET /api/listings/{id}/es`. Fix full-save comparison. Add `light_sync_single_field`. |
| `templates/index.html` | Add per-field save buttons. Add "Español" tab (4th tab). Update alerts dropdown format. |

## What NOT to Change
- ❌ Don't touch `webflow_sync.py`, `webflow_translation_sync.py`, `lite_orchestrator.py`
- ❌ Don't change `lib/webflow_client.py` (it's fine)
- ❌ Don't add new Python files or directories
- ❌ Don't add new npm/bower/frontend dependencies
