# REAI Architecture v2 — Legacy Qdrant Pipeline & Human-in-the-Loop

> **Date:** 2026-07-25
> **Scope:** Complete data pipeline from sourcing to publishing
> **Principle:** app.py is the human-in-the-loop command center for both initial ingestion and ongoing updates. Every important event lands in a task queue that the human reviews, approves, or dismisses.
>
> **Pipeline boundary:** This is the legacy `/REAIupdate` Qdrant design. It does
> not describe the new `/MCP` SQLite pipeline. See
> [`../../docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md) for the current workspace map.

---

## Table of Contents

1. [Overview](#1-overview)
2. [The Complete Pipeline](#2-the-complete-pipeline)
3. [Component Deep Dives](#3-component-deep-dives)
   - [3.1 basetotal Scraper (`scripts/sync_basetotal.py`)](#31-basetotal-scraper-scriptssync_basetotalpy)
   - [3.2 Task Queue (`lib/task_queue.py`)](#32-task-queue-libtask_queuepy)
   - [3.3 Orchestrator (`orchestrators/orchestrator.py`)](#33-orchestrator-orchestratorsorchestratorpy)
   - [3.4 Pipeline Scripts (ingestion)](#34-pipeline-scripts-ingestion)
   - [3.5 news_processor (ongoing updates)](#35-news_processor-ongoing-updates)
   - [3.6 app.py (human-in-the-loop)](#36-apppy-human-in-the-loop)
   - [3.7 Webflow Sync (publishing)](#37-webflow-sync-publishing)
4. [Data Model: Task Queue Schema](#4-data-model-task-queue-schema)
5. [Data Model: dev_data JSON Schema](#5-data-model-dev_data-json-schema)
6. [New app.py Routes](#6-new-apppy-routes)
7. [UI Changes](#7-ui-changes)
8. [Comparison: Current vs Proposed](#8-comparison-current-vs-proposed)
9. [Implementation Roadmap](#9-implementation-roadmap)
10. [Files to Create / Modify](#10-files-to-create--modify)

**Appendices:**
- [A: Task Queue vs Audit Log](#appendix-a-task-queue-vs-audit-log--separation-of-concerns)
- [B: Cron Scheduling](#appendix-b-cron-scheduling)
- [C: Glossary](#appendix-c-glossary)
- [D: Task Retention & Cleanup](#appendix-d-task-retention--cleanup-policy)
- [E: news_alerts.jsonl Migration](#appendix-e-news_alertsjsonl--task-queue-migration)
- [F: basetotal Snapshot Format](#appendix-f-basetotal-snapshot-format)
- [G: UI Polling Strategy](#appendix-g-ui-polling-strategy)

---

## 1. Overview

```
                         SOURCE OF TRUTH
                    ┌──────────────────────┐
                    │   brokercenter.net    │
                    │      /basetotal/      │
                    │  (canonical registry) │
                    └──────────┬───────────┘
                               │ scrape
                               ▼
                    ┌──────────────────────┐
                    │  sync_basetotal.py   │
                    │  (discovery step)    │
                    └──────────┬───────────┘
                               │ diff against:
                               │  • dev_data/*.json
                               │  • Qdrant records
                               │  • existing tasks
                               ▼
                    ┌──────────────────────┐
                    │    TASK QUEUE         │◄──────────────────────┐
                    │  (SQLite: tasks.db)   │                       │
                    │                       │                       │
                    │  Pending tasks:       │                       │
                    │  🆕 New development   │                       │
                    │  🔄 Outdated info     │                       │
                    │  📰 News alert        │                       │
                    │  ✅ Ingestion complete│                       │
                    └──────────┬───────────┘                       │
                               │ human reviews in app.py           │
                               ▼                                   │
                    ┌──────────────────────┐                       │
                    │  app.py (FastAPI)    │                       │
                    │  Human-in-the-loop   │                       │
                    │                      │                       │
                    │  Actions:            │                       │
                    │  • Create dev_data   │                       │
                    │  • Run orchestrator  │                       │
                    │  • Review & fix      │                       │
                    │  • Approve & publish │                       │
                    │  • Dismiss task      │                       │
                    └──┬───────┬───────┬───┘                       │
                       │       │       │                           │
              ┌────────┘       │       └────────┐                  │
              ▼                ▼                  ▼                 │
    ┌─────────────────┐ ┌──────────────┐ ┌──────────────┐          │
    │  Orchestrator   │ │ news_processor│ │ Manual edit  │          │
    │  (initial ingest)│ │ (ongoing upd)│ │ (app.py UI)  │          │
    └────────┬────────┘ └──────┬───────┘ └──────┬───────┘          │
             │                 │                 │                  │
             │    ┌────────────┘                 │                  │
             │    │                              │                  │
             ▼    ▼                              ▼                  │
    ┌─────────────────────────────────────────────────┐            │
    │              Qdrant + Webflow CMS               │            │
    │  (seo_optimized_listings + development_events)  │            │
    └─────────────────────────────────────────────────┘            │
                                                                   │
    All pipeline scripts report completion/failure back ───────────┘
    to the task queue so the human knows what needs attention.
```

### Key Principles

1. **Task queue is the nervous system** — every important event (new development found, ingestion complete, price change detected, news alert) creates a task. Nothing gets lost.
2. **Human always in the loop** — no automatic publishing of ingestion results. The pipeline produces, the human reviews and approves.
3. **app.py is the single control panel** — all workflows (sourcing, ingesting, updating, reviewing) are accessible from one UI.
4. **basetotal is the canonical source** — it's the registry of what developments exist. Everything else derives from it.
5. **dev_data/*.json is the editable bridge** — between the raw basetotal listing and the automated pipeline. Humans edit these to add Google Drive file URLs before running the orchestrator.
6. **Name slugs are the matching key** — basetotal names, dev_data filenames, and Qdrant `development_name` all use slightly different formats (spaces vs underscores, "Torre Luna" vs "Torre_Luna"). All comparisons use a normalized slug: lowercase, underscores → spaces, trim whitespace.

---

## 2. The Complete Pipeline

### Stage 1: Discovery (NEW — `scripts/sync_basetotal.py`)

```
Frequency: Weekly (cron, Monday 6 AM) or on-demand from app.py

1. Scrape https://brokercenter.net/basetotal/
   → The page is a basic WordPress site with a public DataTable. Weekly scraping
     is well within safe limits — no auth wall, no rate limiting concerns.
   → Extract all table rows: {location, type, name, delivery, zone, marketer, drive_url}
   → The key fields for our pipeline are drive_url (gateway to all enrichment data)
     and delivery (used for content freshness diffing against the previous scrape).

2. For each development, normalize the name into a slug for comparison:
     slug(name) = lowercase, replace underscores → spaces, trim whitespace
     This bridges the gap between basetotal "Aldea Kalan", dev_data "Aldea_Kalan.json",
     and Qdrant "Aldea Kalan".

3. Classify by comparing slug(name) across all sources:
     ┌────────────────────────────────────────────────────────────┐
     │ Condition                          │ Classification        │
     ├────────────────────────────────────────────────────────────┤
     │ In basetotal, NOT in dev_data/*.json, NOT in Qdrant       │ 🆕 Missing    │
     │ In basetotal, IN dev_data/*.json, NOT in Qdrant           │ ⏳ Pending    │
     │ In basetotal, IN dev_data/*.json, IN Qdrant               │ ✅ Current    │
     │ Delivery date/zone changed vs previous basetotal scrape   │ 🔄 Outdated   │
     │ IN dev_data/*.json, NOT in basetotal                      │ ⚠️  Removed?  │
     │ NOT in basetotal, IN Qdrant (has webflow_id)              │ 🏗 Live only  │
     └────────────────────────────────────────────────────────────┘

   Note: "In Qdrant" means present in seo_optimized_listings (the enriched/public
   collection), not rivieramaya-reai (the raw ingestion collection). We check
   seo_optimized_listings because that's where webflow_item_id lives — the signal
   that a development has completed ingestion and is live.

4. Preserve the previous scrape result to diff delivery dates:
     → Store the last scrape snapshot as data/basetotal_snapshot.json
     → Compare current delivery vs previous delivery to detect 🔄 Outdated
     → This is the canonical freshness signal — if delivery changed, the
       Google Drive likely has new brochures/prices to re-ingest.

5. Create or update tasks with deduplication:
     → Task uniqueness key: (source="basetotal", task_type, listing_slug)
     → If a pending task already exists for this slug+type, UPDATE its details
       (don't create a duplicate). This is safe because sync may run before
       the human reviews all pending tasks.
     → 🆕 Missing: task type = "new_development", status = "pending"
     → 🔄 Outdated: task type = "update_development", status = "pending"
     → ⏳ Pending: no task needed. The UI queries GET /api/dev-data filtered
       to files without a Qdrant entry — the filesystem is the source of truth
       for "ready to ingest," not the task queue.
     → ✅ Current: no task needed

6. Results → Task Queue → app.py notification bell
```

### Stage 2: Human Review & dev_data Creation (app.py)

```
User sees in app.py:
  ┌─────────────────────────────────────────────────────┐
  │ 🔔 12 pending tasks                                 │
  │                                                     │
  │ 🆕 Santamar — Condo in Akumal, delivery Inmediata   │
  │    Drive: https://drive.google.com/drive/folders/…  │
  │    [Create dev_data] [Skip]                          │
  │                                                     │
  │ 🔄 Aldea Kalan — delivery changed: jun-2027 (was    │
  │    dic-2026)                                        │
  │    [Update dev_data] [Dismiss]                       │
  │                                                     │
  │ ⏳ Akasha — dev_data ready, not yet ingested         │
  │    [Run Orchestrator]                                │
  └─────────────────────────────────────────────────────┘

User clicks "Create dev_data":
  → Modal with form pre-filled from basetotal row
  → User edits: adds brochure_url, price_list_url, etc.
  → Saves → creates dev_data/Santamar.json
  → Task updated: status = "completed", notes = "dev_data created"
  → New task created: "Santamar — dev_data ready for ingestion"
```

### Stage 3: Run Orchestrator (app.py → subprocess)

```
User clicks "Run Orchestrator" for a development:
  → app.py calls POST /api/orchestrator/run {dev_name: "Santamar"}
  → Concurrency check: query tasks for (listing_slug, status="in_progress").
    If one exists, return 409 Conflict — only one run per development at a time.
  → Create a task with status="in_progress" BEFORE spawning:
      create_task(source="orchestrator", task_type="ingestion_complete",
                  listing="Santamar", summary="Santamar: ingestion in progress…",
                  status="in_progress")
  → Pass the task_id as an env var (REAI_TASK_ID) to the subprocess
  → Background: subprocess orchestrator.py --development Santamar
  → Pipeline runs (matches the actual PIPELINE_SCRIPTS in orchestrator.py):
      dev_processor.py → price_updater.py → floorplan_mapper.py →
      standalone_enricher.py → image_processor.py →
      seo_listings_sync.py → generate_investment_brief.py →
      webflow_sync.py → process_market_data.py → wix_update.py →
      webflow_translation_sync.py → webflow_seo_fix.py
  → On completion: orchestrator calls update_task_status(task_id, "completed",
       notes="Santamar: ingestion complete — review before publishing")
  → On failure: orchestrator calls update_task_status(task_id, "pending",
       notes="Santamar: ingestion failed at step X — check logs")

  The task serves double duty: run tracker (in_progress → completed/failed)
  AND notification (appears in the UI when done). No separate run-tracking file.
```

### Stage 4: Review & Publish (app.py)

```
User sees:
  ✅ Santamar: ingestion complete — review before publishing
    [Open Listing] [Approve & Publish] [Re-run]

User clicks "Open Listing":
  → Opens edit modal showing all fields extracted by pipeline
  → Can fix OCR errors, adjust prices, edit HTML
  → Manual save → change_tracker logs diff → light sync to Webflow

User clicks "Approve & Publish":
  → Marks task as "completed" with notes = "approved and published"
  → If webflow_sync.py hasn't run (unusual, since it's the last pipeline step),
    triggers it now
  → Listing is confirmed live on Webflow

IMPORTANT DESIGN NOTE — The Review Gate:
  The orchestrator pipeline ends with webflow_sync.py, which means the listing
  is technically live on Webflow the moment ingestion finishes. The "review gate"
  is therefore a post-publish review, not a pre-publish gate. This is intentional:
  the pipeline output is generally correct, and the human reviews to catch edge
  cases (OCR errors, mis-categorized units). If a stricter pre-publish gate is
  desired in the future, split webflow_sync.py out of the orchestrator pipeline
  and make it a separate human-triggered "Publish" step.
```

### Stage 5: Ongoing Updates (news_processor → task queue)

```
news_processor.py (30-min cycle):
  → Scans Google Drive folders
  → Finds new PDFs/images
  → If newsworthy:
      → Store in Qdrant development_events
      → Create task: source="news_processor", task_type="news_alert"
  → Task appears in app.py notification bell
  → Human reviews, decides whether to publish to Pulse page

Additionally:
  → price_updater.py (when re-run) detects price changes → creates task
  → standalone_enricher.py detects new data → creates task
```

---

## 3. Component Deep Dives

### 3.1 basetotal Scraper (`scripts/sync_basetotal.py`)

**Purpose:** Synchronize our local registry with the canonical source of truth.

**Input:** `https://brokercenter.net/basetotal/` (HTML table)
**Output:** List of `BasetotalRow` objects → compared against local state → tasks created

```python
# Pseudocode
@dataclass
class BasetotalRow:
    location: str       # e.g. "Cancun"
    property_type: str  # e.g. "Condo"
    name: str           # e.g. "Santamar"
    delivery: str       # e.g. "Inmediata", "dic-2025"
    zone: str           # e.g. "Akumal"
    marketer: str       # e.g. "TAO"
    drive_url: str      # e.g. "https://drive.google.com/drive/folders/..."

def scrape_basetotal() -> list[BasetotalRow]:
    """Fetch and parse the basetotal table. Returns all rows."""
    ...

def classify_developments(
    basetotal_rows: list[BasetotalRow],
    existing_dev_data: list[str],     # filenames in dev_data/*.json
    qdrant_dev_names: set[str],       # development_name in Qdrant
    existing_tasks: list[dict],       # pending tasks in task queue
) -> list[ClassificationResult]:
    """Compare and classify each development."""
    ...

def sync():
    rows = scrape_basetotal()
    results = classify_developments(rows, ...)
    for r in results:
        if r.action in ("new", "update"):
            create_task(...)
```

**Scraping approach:** Use Playwright (already available) to load the page, read the table rows. The page is a basic WordPress site with a jQuery DataTable — scrape once a week, well within any reasonable rate limit. The public "Preventas Light" view shows all the columns we need: Ubicación, Tipo, Desarrollo, Entrega, Zona, Comercializador, and Drive URL. No authentication required.

**Key data extracted:** The `drive_url` is the critical field — it's the gateway to all enrichment (brochures, price lists, images). The `delivery` date is used for freshness diffing: if it changed since the last scrape, the Drive folder likely has updated content worth re-ingesting.

**Name normalization:** Before comparison, all names are converted to a slug:
```python
def slug(name: str) -> str:
    return name.strip().lower().replace("_", " ")
```
This normalizes "Aldea_Kalan" (dev_data filename) → "aldea kalan", matching "Aldea Kalan" (basetotal and Qdrant).

**Scheduling:** Weekly via cron (Monday 6 AM). Also triggerable from app.py ("Sync Now" button).

---

### 3.2 Task Queue (`lib/task_queue.py`)

**Purpose:** Central nervous system — every event that needs human attention lives here.

**Storage:** SQLite (`data/tasks.db`). Chosen over Qdrant because we need mutable status fields (UPDATE) and simple SQL queries.

```python
# Schema
CREATE TABLE tasks (
    id              TEXT PRIMARY KEY,       -- UUID
    source          TEXT NOT NULL,           -- 'basetotal' | 'orchestrator' | 'news_processor' | 'price_updater' | 'manual'
    source_id       TEXT,                    -- optional: URL, script run ID, etc.
    task_type       TEXT NOT NULL,           -- see enum below
    listing         TEXT NOT NULL,           -- development_name (display form)
    listing_slug    TEXT NOT NULL,           -- normalized slug for dedup (lowercase, underscores→spaces)
    summary         TEXT NOT NULL,           -- human-readable one-liner
    details         TEXT,                    -- optional JSON blob with extra context
    status          TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'in_progress' | 'completed' | 'dismissed'
    priority        INTEGER DEFAULT 0,       -- higher = more urgent
    created_at      TEXT NOT NULL,           -- ISO 8601
    updated_at      TEXT,                    -- ISO 8601
    completed_at    TEXT,                    -- ISO 8601
    notes           TEXT                     -- human notes added during review
);

CREATE INDEX idx_tasks_status ON tasks(status);
CREATE INDEX idx_tasks_listing ON tasks(listing_slug);
CREATE INDEX idx_tasks_created ON tasks(created_at);
-- Dedup enforcer: only one pending task per source+type+slug
CREATE UNIQUE INDEX idx_tasks_dedup ON tasks(source, task_type, listing_slug)
    WHERE status = 'pending';

-- Enums (not enforced by SQLite, documented here):
-- source:   'basetotal' | 'orchestrator' | 'news_processor' | 'price_updater' | 'manual'
-- task_type: 'new_development' | 'update_development' | 'ingestion_complete'
--          | 'ingestion_failed' | 'news_alert' | 'price_change'
--          | 'data_check' | 'manual_review'
-- status:   'pending' | 'in_progress' | 'completed' | 'dismissed'
```

**Task uniqueness & dedup:** The `CREATE UNIQUE INDEX ... WHERE status = 'pending'` enforces that there can be only one pending task per `(source, task_type, listing_slug)`. This means re-running `sync_basetotal.py` before the human reviews tasks will UPDATE existing pending tasks (via upsert logic in `create_task()`) rather than creating duplicates.

**API (Python):**

```python
def create_task(
    source: str,
    task_type: str,
    listing: str,
    summary: str,
    details: dict | None = None,
    priority: int = 0,
) -> str:  # returns task ID
    """
    Creates a new task. If a pending task with the same
    (source, task_type, listing_slug) already exists, UPDATEs
    its details and summary instead of creating a duplicate.
    Returns the task ID (existing or new).
    """
    ...

def list_tasks(
    status: str | None = "pending",
    source: str | None = None,
    task_type: str | None = None,
    listing: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    ...

def update_task_status(
    task_id: str,
    status: str,
    notes: str | None = None,
) -> bool:
    ...

def get_task_stats() -> dict:
    """Returns counts by status and source for the notification bell."""
    ...

def cleanup_old_tasks(retention_days: int = 90) -> int:
    """
    Delete completed/dismissed tasks older than retention_days.
    Called weekly by sync_basetotal.py as a maintenance step.
    Returns count of deleted tasks.
    """
    ...
```

**Integration points:**

| Caller | When | Task type |
|---|---|---|
| `sync_basetotal.py` | New development found on basetotal | `new_development` |
| `sync_basetotal.py` | Delivery/zone changed on basetotal | `update_development` |
| `orchestrator.py` | Pipeline completes successfully | `ingestion_complete` |
| `orchestrator.py` | Pipeline fails | `ingestion_failed` |
| `news_processor.py` | Newsworthy content detected | `news_alert` |
| `price_updater.py` | Price shift detected (re-run) | `price_change` |
| `app.py` | User manually creates task | `manual_review` |

---

### 3.3 Orchestrator (`orchestrators/orchestrator.py`)

**Purpose:** Run the full ingestion pipeline for a single development. Triggered by app.py, not by cron.

**Current behavior:** Picks oldest unprocessed development from Qdrant and runs the pipeline.

**Proposed change:** Add a `--development` flag (already partially supported) that allows running for a specific development. When triggered from app.py:

1. `POST /api/orchestrator/run` creates a task with `status="in_progress"` and spawns the subprocess with `REAI_TASK_ID` in its environment
2. The orchestrator runs all `PIPELINE_SCRIPTS` in sequence for the given development
3. Log output to `reai_orchestrator_logs/`
4. On completion → `update_task_status(task_id, "completed", notes="...")`
5. On failure → `update_task_status(task_id, "pending", notes="failed at step X")` for retry

**New capability in app.py:** `POST /api/orchestrator/run` creates an `in_progress` task, spawns the orchestrator as a background subprocess, and returns the task ID immediately. The UI polls `GET /api/tasks?id={task_id}` to track progress. Run history is `GET /api/tasks?source=orchestrator`. No separate status or history endpoints needed.

**Concurrency control:** Reuses the task queue — no separate file. Before spawning, check for an existing task with `(listing_slug, status="in_progress")`. If found → 409 Conflict. Otherwise create the task as `in_progress`, spawn the subprocess with `REAI_TASK_ID` in its environment, and return the task ID. The orchestrator updates that same task to `completed` or `pending` (for retry) on exit. This means `GET /api/tasks?id={task_id}` serves as both run status and completion notification — one endpoint, one concept.

---

### 3.4 Pipeline Scripts (ingestion)

These are the existing scripts, unchanged in logic. The orchestrator runs them in this exact order (matching `PIPELINE_SCRIPTS` in `orchestrators/orchestrator.py`):

| # | Script | Input | Output | Qdrant Collection |
|---|---|---|---|---|
| 1 | `dev_processor.py` | `dev_data/*.json`, Google Drive files | Extracted dev data | `rivieramaya-reai` |
| 2 | `price_updater.py` | PDFs from Google Drive | Unit prices | `rivieramaya-reai` |
| 3 | `floorplan_mapper.py` | Floorplan images | Floorplan data | `rivieramaya-reai` |
| 4 | `standalone_enricher.py` | Qdrant data | Enriched fields | `rivieramaya-reai` |
| 5 | `image_processor.py` | Images | Processed images | `rivieramaya-reai` |
| 6 | `seo_listings_sync.py` | Qdrant data | SEO HTML fields | `seo_optimized_listings` |
| 7 | `generate_investment_brief.py` | Qdrant data | Investment brief HTML | `seo_optimized_listings` |
| 8 | `webflow_sync.py` | Qdrant data | Webflow CMS items | → Webflow |
| 9 | `process_market_data.py` | Qdrant data | Market benchmarks, `Delta Perc`, investment tags | Qdrant + Webflow |
| 10 | `wix_update.py` | Qdrant data | Wix CMS sync | → Wix |
| 11 | `webflow_translation_sync.py` | Qdrant data | ES locale HTML | → Webflow ES |
| 12 | `webflow_seo_fix.py` | Webflow data | SEO field fixes | → Webflow |

**Two Qdrant collections:**
- `rivieramaya-reai` — raw extracted data, written by steps 1-5, read by the orchestrator
- `seo_optimized_listings` — enriched, SEO-ready data, written by steps 6-7, read by app.py and synced to Webflow. Contains `webflow_item_id`.

The basetotal classifier checks `seo_optimized_listings` (not `rivieramaya-reai`) because `webflow_item_id` is the signal that a development has completed full ingestion and is live.

Only the orchestrator itself creates the main "ingestion_complete" / "ingestion_failed" tasks. Individual script-level tasks are not created — they'd add noise without actionable value.

---

### 3.5 news_processor (ongoing updates)

**Purpose:** Scan Google Drive folders for new PDFs and images that indicate changes to existing developments.

**Current behavior:**
1. Reads Google Drive folder URLs from Qdrant payloads
2. Downloads new/modified files since last scan
3. Analyzes with Gemini Vision
4. If newsworthy: stores in Qdrant + writes to `data/news_alerts.jsonl`

**Proposed change (minimal):**
- Replace `append_news_alert()` with `create_task(source="news_processor", task_type="news_alert", ...)`
- Add `details` with links to the Qdrant event ID and the development page in app.py
- Keep the Qdrant write (that's the public-facing data store, the task queue is for human attention)

**No changes needed to:**
- The Google Drive scanning logic
- The Gemini analysis
- The Qdrant `store_news()` calls
- The Webflow Pulse page feed

---

### 3.6 app.py (human-in-the-loop)

**Purpose:** Single control panel for the entire system.

**Current capabilities:**
- View sync status (Qdrant vs Webflow)
- Edit listings (manual save → diff → sync)
- View news alerts (from JSONL file)
- View edit log
- Delete listings

**New capabilities (this architecture):**

| Feature | Implementation |
|---|---|
| **Task queue view** | New tab/main section showing tasks with filters |
| **Mark tasks complete/dismiss** | PATCH `/api/tasks/{id}` |
| **Create dev_data from basetotal** | Form pre-filled from task details → POST `/api/dev-data` |
| **Run orchestrator** | POST `/api/orchestrator/run` → creates in_progress task, spawns subprocess, returns task_id. Poll `GET /api/tasks?id=` for status. |
| **Orchestrator status** | Built into task queue — `GET /api/tasks?id={task_id}` shows current status (in_progress/completed/pending). No separate endpoint. |
| **Sync basetotal** | POST `/api/basetotal/sync` → triggers sync_basetotal.py |
| **Approve & publish** | PATCH `/api/tasks/{id}` + ensures webflow_sync ran → listing live |
| **Add listing from scratch** | Full dev_data form (not from basetotal) → save → optionally run |

---

### 3.7 Webflow Sync (publishing)

**No changes.** The existing two-tier sync strategy already works:

```
Save in app.py
    │
    ├── Light sync (PATCH changed fields directly to Webflow API)
    │   → For non-HTML fields (price, delivery, text)
    │   → Instant, no subprocess
    │
    └── Heavy sync (full webflow_sync.py subprocess)
        → For HTML fields changed
        → ~30s, includes image processing, ES translation
```

The task queue doesn't change this — it just adds a "review before publish" gate for new ingestions.

---

## 4. Data Model: Task Queue Schema

```sql
-- SQLite: data/tasks.db

CREATE TABLE tasks (
    id              TEXT PRIMARY KEY,       -- UUID v4
    source          TEXT NOT NULL,           -- see enum below
    source_id       TEXT,                    -- optional reference (URL, script run ID)
    task_type       TEXT NOT NULL,           -- see enum below
    listing         TEXT NOT NULL,           -- development_name
    summary         TEXT NOT NULL,           -- one-liner for the UI
    details         TEXT,                    -- JSON blob: {url, fields_changed, log_file, ...}
    status          TEXT NOT NULL DEFAULT 'pending'
                          CHECK(status IN ('pending','in_progress','completed','dismissed')),
    priority        INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT,
    completed_at    TEXT,
    notes           TEXT
);

-- Enums (not enforced by SQLite, documented here):
-- source:   'basetotal' | 'orchestrator' | 'news_processor' | 'price_updater' | 'manual'
-- task_type: 'new_development' | 'update_development' | 'ingestion_complete'
--          | 'ingestion_failed' | 'news_alert' | 'price_change' | 'data_check' | 'manual_review'
-- status:   'pending' | 'in_progress' | 'completed' | 'dismissed'
```

### Task `details` JSON Blob Examples

```json
// source: basetotal, task_type: new_development
{
  "basetotal_row": {
    "location": "Cancun",
    "type": "Condo",
    "name": "Santamar",
    "delivery": "Inmediata",
    "zone": "Akumal",
    "marketer": "TAO"
  },
  "drive_url": "https://drive.google.com/drive/folders/1SrAX...",
  "existing_dev_data": false,
  "in_qdrant": false
}

// source: basetotal, task_type: update_development
{
  "changes": {
    "delivery": { "old": "dic-2026", "new": "jun-2027" },
    "zone": { "old": "Centro", "new": "Akumal" }
  },
  "drive_url": "https://drive.google.com/drive/folders/17t9CP...",
  "dev_data_file": "dev_data/Aldea_Kalan.json"
}

// source: orchestrator, task_type: ingestion_complete
{
  "log_dir": "reai_orchestrator_logs/",
  "scripts_run": ["dev_processor.py", "price_updater.py", "..."],
  "qdrant_id": "abc-123-def",
  "webflow_id": "wf-item-id"
}

// source: orchestrator, task_type: ingestion_failed
{
  "failed_step": "price_updater.py",
  "exit_code": 1,
  "log_file": "reai_orchestrator_logs/price_updater_Santamar_20260725_120000.log"
}

// source: news_processor, task_type: news_alert
{
  "category": "Construction",
  "files_processed": 5,
  "qdrant_event_ids": ["evt-uuid-1", "evt-uuid-2"],
  "drive_folder": "https://drive.google.com/drive/folders/..."
}
```

---

## 5. Data Model: dev_data JSON Schema

The current `dev_data/*.json` files are already in use. No schema change needed, but documenting the expected shape for the UI form:

```json
{
  "development_name": "Santamar",
  "city": "Cancun",
  "region": "Akumal",
  "property_type": "Condo",
  "brochure_url": "https://drive.google.com/file/d/.../view",
  "price_list_url": "https://drive.google.com/file/d/.../view",
  "availability_map_url": "",
  "financing_plan_url": "",
  "developer_profile_url": "",
  "technical_specs_url": "",
  "finishes_list_url": "",
  "master_plan_url": "",
  "video_tour_url": "",
  "gmaps_url": "",
  "delivery_date": "Inmediata",
  "marketer": "TAO"
}
```

When creating from a basetotal row, the form is pre-filled with:
- `development_name` ← basetotal name
- `city` ← basetotal location
- `region` ← basetotal zone
- `property_type` ← basetotal type
- `drive_url` ← stored in task details (not in dev_data, but used to find individual file URLs)

The user then fills in the individual Google Drive file URLs manually (brochure, price list, etc.). These cannot be automated because the folder structure varies per development.

---

## 6. New app.py Routes

### Task Queue (4 routes)

| Method | Route | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/tasks` | ✅ | List tasks with filters: `?status=pending&source=basetotal&id={id}&limit=50&offset=0`. Include `?id=` to fetch a single task. |
| `PATCH` | `/api/tasks/{id}` | ✅ | Update status: `{"status": "completed", "notes": "..."}` |
| `POST` | `/api/tasks` | ✅ | Create a task (for manual entries; pipeline scripts use `lib/task_queue.py` directly) |
| `GET` | `/api/tasks/stats` | ✅ | Counts by status for the notification bell |

### Orchestrator Management (1 route)

| Method | Route | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/orchestrator/run` | ✅ | Trigger pipeline: `{"dev_name": "Santamar"}` → creates in_progress task, spawns subprocess, returns `{task_id}`. Check run status via `GET /api/tasks?id={task_id}`. Run history is `GET /api/tasks?source=orchestrator`. |

### dev_data Management (4 routes)

| Method | Route | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/dev-data` | ✅ | List existing dev_data JSON files. `?name=` to preview a single one. `?uningested=true` to filter to files without a Qdrant entry (for the "Ready for Ingestion" UI section). |
| `POST` | `/api/dev-data` | ✅ | Create new dev_data JSON from form data |
| `PUT` | `/api/dev-data/{name}` | ✅ | Update existing dev_data JSON |
| `DELETE` | `/api/dev-data/{name}` | ✅ | Delete a dev_data JSON file |

### basetotal Sync (1 route)

| Method | Route | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/basetotal/sync` | ✅ | Run sync_basetotal.py now. Last sync time is read from `data/basetotal_snapshot.json` mtime on the frontend — no separate status endpoint needed. |

---

## 7. UI Changes

The `templates/index.html` dashboard gets:

### 7.1 Unified Notification Bell

Replace the separate "News Alerts" and "Edit Log" buttons with a single bell showing total pending tasks count. Dropdown shows recent tasks grouped by source.

### 7.2 Task Queue Tab (new main section)

A new view (tab or separate page) showing the full task queue as a table:

```
┌─────────────────────────────────────────────────────────────────┐
│ 🔔 Tasks (12 pending)                    [All] [Pending] [Done] │
├──────┬──────────┬──────────────┬──────────────────┬──────┬──────┤
│ Type │ Listing  │ Summary      │ Source           │ Time │ Act  │
├──────┼──────────┼──────────────┼──────────────────┼──────┼──────┤
│ 🆕   │ Santamar │ New on base- │ basetotal (sync) │ 2h   │[Go]  │
│      │          │ total        │                  │ ago  │      │
│ 🔄   │ Aldea    │ Delivery     │ basetotal (sync) │ 2h   │[Go]  │
│      │ Kalan    │ changed      │                  │ ago  │      │
│ ✅   │ Akasha   │ Ingestion    │ orchestrator     │ 5h   │[View]│
│      │          │ complete     │                  │ ago  │      │
│ 📰   │ Maia     │ New constru- │ news_processor   │ 1h   │[View]│
│      │          │ ction photos │                  │ ago  │      │
└──────┴──────────┴──────────────┴──────────────────┴──────┴──────┘
```

Clicking "[Go]" or "[View]" opens the relevant action:
- 🆕 → Open create dev_data form (pre-filled from basetotal row)
- 🔄 → Open edit dev_data form
- ✅ → Open the listing in edit modal for review
- 📰 → Open the development page showing the news event

### 7.3 Create dev_data Modal

Form with fields matching the dev_data JSON schema. Pre-filled when coming from a basetotal task. Has a "Save & Close" button that creates the JSON file and updates the task.

### 7.4 Run Orchestrator Button

Appears on:
- The task queue (for "pending" dev_data tasks)
- The edit modal (a "Re-run Pipeline" button)
- A standalone "Run Pipeline" page

Shows status while running: `⏳ Running dev_processor.py...` with live log tail.

### 7.5 Sync basetotal Button

In the header area: `🔄 Sync basetotal` button. Shows "Last sync: 2h ago" and "12 new, 3 updated" on hover.

---

## 8. Comparison: Current vs Proposed

| Aspect | Current (v1) | Proposed (v2) |
|---|---|---|
| **Development discovery** | Manual — someone finds a Google Drive URL and creates a JSON file | Automated — `sync_basetotal.py` scrapes the canonical registry and creates tasks |
| **What's new/outdated?** | No way to know — have to manually compare | `sync_basetotal.py` diffs against dev_data + Qdrant, highlights missing/changed |
| **News alerts** | `data/news_alerts.jsonl` — append-only, no status | Task queue — status tracked, can mark reviewed/dismissed |
| **Ingestion completion** | No notification — orchestrator logs to files only | Task created: "Santamar: ingestion complete — review before publishing" |
| **Error reporting** | Check log files manually | Task created: "Santamar: ingestion failed at price_updater.py" with link to log |
| **Human workflow** | Scattered: CLI for orchestrator, app.py for edits, no review gate | Unified: app.py is the single control panel with task queue driving the workflow |
| **Data consistency** | Relies on memory and manual tracking | Task queue ensures nothing is forgotten |
| **Accountability** | None — who reviewed what, when? | Status history + notes field per task |

---

## 9. Implementation Roadmap

Each phase is independently shippable and testable — you can stop after any phase and have something useful.

```
Phase 1 ──→ Phase 2 ──→ Phase 4
    │                    ↑
    └──→ Phase 3 ───────┘

Phase 3 only needs Phase 1 (task queue exists to store basetotal tasks).
It doesn't need Phase 2. But Phase 4 needs both pipeline awareness AND
discovery working. In practice, just go 1→2→3→4 sequentially.
```

### Phase 1: Foundation — Tasks Exist (Day 1)

**What you can do at the end:** Open app.py, see a task queue tab, create/dismiss tasks manually. Nothing automated yet.

| Step | Files | What | Test |
|---|---|---|---|
| 1.1 | `lib/task_queue.py` | SQLite schema + `create_task`, `list_tasks`, `update_task_status`, `get_task_stats` | `python -c "from lib.task_queue import ..."` |
| 1.2 | `orchestrators/app.py` | 4 task routes: `GET /api/tasks`, `POST /api/tasks`, `PATCH /api/tasks/{id}`, `GET /api/tasks/stats` | `curl -X POST /api/tasks` → 200 |
| 1.3 | `templates/index.html` | Task queue table (filterable) + notification bell (polls `/api/tasks/stats` every 30s) | Create task via curl → appears in UI → dismiss → count drops |

**Done when:** Tasks can be created (via API or `lib/task_queue.py` directly), viewed in UI, and status updated.

### Phase 2: Pipeline Awareness — Machines Report (Days 2-3)

**What you can do at the end:** news_processor alerts appear as tasks in the UI. Click "Run Orchestrator" for a listing and watch its task go from `in_progress` → `completed`.

| Step | Files | What | Test |
|---|---|---|---|
| 2.1 | `pipeline/news_processor.py` | Dual-write to `news_alerts.jsonl` + `tasks.db` (see Appendix E) | Wait for next news_processor cycle → see news task in UI |
| 2.2 | `orchestrators/orchestrator.py` | Read `REAI_TASK_ID` env var; call `update_task_status()` on completion (status=`completed`) or failure (status=`pending` for retry) | Run with `REAI_TASK_ID=test-123` → task transitions |
| 2.3 | `orchestrators/app.py` | `POST /api/orchestrator/run` — concurrency check (query `in_progress` tasks for listing_slug) → create `in_progress` task → spawn subprocess with `REAI_TASK_ID` → return `{task_id}` | Trigger → 200 with task_id → poll `GET /api/tasks?id=` → see status change |
| 2.4 | `templates/index.html` | "Run Orchestrator" button + status indicator (polls `GET /api/tasks?id={task_id}` every 5s while active) | Click button → see spinner → see "completed" |
| 2.5 | `orchestrators/app.py` | Merge `/api/news` to read from both JSONL + tasks.db | News feed still works, includes new task-based alerts |

**Done when:** Pipeline scripts report into task queue. Orchestrator can be triggered from UI with live status tracking. News alerts flow through both systems.

### Phase 3: Discovery — basetotal Integration (Days 3-4)

**What you can do at the end:** Click "Sync basetotal" → new/outdated developments appear as tasks → click "Create dev_data" → form pre-fills from basetotal row → save → file appears in `dev_data/` → click "Run Orchestrator" (from Phase 2).

| Step | Files | What | Test |
|---|---|---|---|
| 3.1 | `scripts/sync_basetotal.py` | Playwright scraper + `slug()` normalizer + classifier (scrape, diff against snapshot + dev_data + Qdrant, create/update tasks with dedup) | Run manually → check `data/basetotal_snapshot.json` → check tasks appear |
| 3.2 | `orchestrators/app.py` | `POST /api/basetotal/sync` | Click button in UI → sync runs → tasks appear |
| 3.3 | `orchestrators/app.py` | 4 dev_data routes: `GET` (with `?name=` and `?uningested=`), `POST`, `PUT`, `DELETE` | `curl -X POST /api/dev-data` with sample JSON → file created |
| 3.4 | `templates/index.html` | "Create dev_data" modal (pre-filled from task `details.basetotal_row`) + "Sync basetotal" button + "Ready for Ingestion" section (queries `GET /api/dev-data?uningested=true`) | Click 🆕 task → modal opens with pre-filled fields → save → file appears |
| 3.5 | `bin/launch_basetotal_sync.sh` | Cron wrapper: `source reai-venv/bin/activate && python scripts/sync_basetotal.py` | `bash bin/launch_basetotal_sync.sh` works; add to crontab |

**Done when:** Running sync creates tasks for new/outdated developments. User can create dev_data from UI and trigger orchestrator. Full sourcing loop works.

### Phase 4: Review & Close — Full Workflow (Day 5)

**What you can do at the end:** After ingestion completes, open the listing, review, fix OCR errors, approve & publish. Full loop: basetotal → task → dev_data → orchestrator → review → publish.

| Step | Files | What | Test |
|---|---|---|---|
| 4.1 | `templates/index.html` | "Approve & Publish" button on `ingestion_complete` tasks → marks task completed + confirms webflow_sync ran | Click approve → task status changes → listing confirmed live |
| 4.2 | `templates/index.html` | Diff view when opening a freshly ingested listing (highlight changed fields vs pre-ingestion state) | Open listing after ingestion → see what the pipeline changed |
| 4.3 | `pipeline/news_processor.py` | After 2 weeks stable: remove `append_news_alert()` JSONL writes, keep reader for backward compat | News still works from tasks.db only |

**Done when:** Full end-to-end: sync basetotal → create dev_data for a test development → run orchestrator → review results → approve. Everything traceable through the task queue.

---

## 10. Files to Create / Modify

### New Files

| File | Purpose | Phase |
|---|---|---|
| `lib/task_queue.py` | SQLite-backed task queue | 1 |
| `scripts/sync_basetotal.py` | basetotal scraper + classifier | 3 |
| `bin/launch_basetotal_sync.sh` | Cron wrapper for sync_basetotal.py | 3 |
| `docs/architecture-v2.md` | This document | - |

### Modified Files

| File | Changes | Phase |
|---|---|---|
| `orchestrators/app.py` | +10 new routes (tasks, orchestrator, dev-data, basetotal) | 1-4 |
| `templates/index.html` | Task queue view, modals, buttons, status indicators | 1-4 |
| `pipeline/news_processor.py` | Replace `append_news_alert()` → `create_task()` | 2 |
| `orchestrators/orchestrator.py` | Add `create_task()` on completion/failure | 2 |
| `requirements.txt` | Add playwright if not already (for basetotal scraping) | 3 |

### Unchanged Files

| File | Reason |
|---|---|
| `lib/news_store.py` | Public data store — not related to human workflow |
| `pipeline/dev_processor.py` | Logic unchanged — just reports to task queue via orchestrator |
| `pipeline/price_updater.py` | Same |
| `pipeline/*.py` | All pipeline scripts unchanged in logic |
| `webflow/*.py` | Sync logic unchanged |
| `core/*.py` | Core services unchanged |
| `lib/change_tracker.py` | Edit log is a different concern from task queue |
| `lib/webflow_client.py` | Webflow API wrapper unchanged |
| `lib/send_email.py` | Email alerts unchanged |
| `data/audit_log.jsonl` | Still used for field-level edit history |

---

## Appendix A: Task Queue vs Audit Log — Separation of Concerns

These two systems serve different purposes and both should exist:

| Dimension | Task Queue (`tasks.db`) | Audit Log (`audit_log.jsonl`) |
|---|---|---|
| **Purpose** | "What needs my attention?" | "What changed and when?" |
| **Written by** | Pipeline scripts, app.py actions | `change_tracker.py` on every save |
| **Read by** | Human in app.py UI | Human in edit history view |
| **Mutable?** | Yes — status changes from pending → completed | No — append-only |
| **Retention** | Until dismissed/completed | Forever (historical record) |
| **Scope** | High-level events (dev found, pipeline done, news) | Field-level diffs (price: 180K → 195K) |

## Appendix B: Cron Scheduling

```
# Weekly on Monday at 6 AM — sync basetotal and create tasks for new/outdated developments
0 6 * * 1 /REAIupdate/reai-venv/bin/python /REAIupdate/scripts/sync_basetotal.py >> /REAIupdate/data/logs/basetotal_sync.log 2>&1

# Every 30 minutes — news_processor (already exists via ecosystem.config.js / pm2)
```

## Appendix C: Glossary

| Term | Definition |
|---|---|
| **basetotal** | `https://brokercenter.net/basetotal/` — the canonical registry of all real estate developments in the Riviera Maya area, with Google Drive folder links |
| **dev_data** | `dev_data/*.json` files — human-curated JSON files that bridge basetotal listings to the pipeline. Contains specific Google Drive file URLs for brochures, price lists, etc. |
| **Task Queue** | SQLite-backed (`data/tasks.db`) list of things needing human attention. The nervous system of the architecture. |
| **Orchestrator** | `orchestrators/orchestrator.py` — runs the full ingestion pipeline (dev_processor → ... → webflow_sync) for a single development |
| **news_processor** | `pipeline/news_processor.py` — scans Google Drives on a 30-min cycle for new PDFs/images, analyzes with Gemini, stores news in Qdrant |
| **app.py** | `orchestrators/app.py` — FastAPI dashboard that is the human-in-the-loop command center |
| **Light sync** | PATCH changed fields directly to Webflow API (instant, for non-HTML fields) |
| **Heavy sync** | Full `webflow_sync.py` subprocess (~30s, for HTML/image changes) |
| **listing_slug** | Normalized development name: lowercase, underscores → spaces, trimmed. Used as the matching key across basetotal, dev_data filenames, and Qdrant. |

## Appendix D: Task Retention & Cleanup Policy

Tasks in `tasks.db` will accumulate indefinitely if not cleaned up. The cleanup strategy:

```python
def cleanup_old_tasks(retention_days: int = 90) -> int:
    """Delete completed/dismissed tasks older than retention_days."""
```

- Runs weekly as part of `sync_basetotal.py` (piggybacks on the cron schedule)
- Deletes tasks where `status IN ('completed', 'dismissed') AND completed_at < date('now', f'-{retention_days} days')`
- Pending and in_progress tasks are never auto-deleted
- 90-day retention gives enough history for quarterly reviews

## Appendix E: news_alerts.jsonl → Task Queue Migration

During Phase 2, `news_processor.py` writes to both `news_alerts.jsonl` (existing) and `tasks.db` (new). `GET /api/news` merges both sources. After 2 weeks of stable dual-write, remove `append_news_alert()` and the JSONL reader. No multi-phase plan needed — one migration, one switchover.

## Appendix F: basetotal Snapshot Format

To diff delivery dates between scrapes, the last scrape result is stored as `data/basetotal_snapshot.json`:

```json
{
  "scraped_at": "2026-07-28T06:00:00Z",
  "total_rows": 487,
  "developments": {
    "aldea kalan": {
      "name": "Aldea Kalan",
      "location": "Bacalar",
      "type": "Condo",
      "delivery": "jun-2027",
      "zone": "Bacalar",
      "marketer": "SELECT REALTY",
      "drive_url": "https://drive.google.com/drive/folders/17t9CP..."
    },
    "santamar": {
      "name": "Santamar",
      "location": "Akumal",
      "type": "Condo",
      "delivery": "Inmediata",
      "zone": "Akumal",
      "marketer": "TAO",
      "drive_url": "https://drive.google.com/drive/folders/1SrAX..."
    }
  }
}
```

Keys are `listing_slug` for O(1) lookup during diff. The `delivery` field is compared against the current scrape to detect 🔄 Outdated classifications.

## Appendix G: UI Polling Strategy

The notification bell and task queue UI need to know about new tasks. Since this is a single-user admin panel:

- **Polling interval:** 30 seconds (`GET /api/tasks/stats` for the bell count, `GET /api/tasks?status=pending` for the task list)
- **No WebSocket/SSE** — unnecessary complexity for a single admin user
- While an orchestrator run is active, poll `GET /api/tasks?id={task_id}` every 5 seconds to check if status changed from `in_progress` to `completed`/`pending` (failed). The task itself is the run tracker — no separate status endpoint.

---

## Appendix H: Implementation Status (2026-07-25)

All four phases of the v2 architecture have been implemented. Below is the current state of every component.

### Phase 1 — Foundation: Task Queue (Complete)

| File | Status | Notes |
|---|---|---|
| `lib/task_queue.py` | ✅ Created | SQLite-backed, `create_task` with dedup, `list_tasks`, `get_task`, `update_task_status`, `get_task_stats`, `cleanup_old_tasks`, `make_slug` |
| `orchestrators/app.py` | ✅ Modified | 4 task routes: `GET /api/tasks`, `POST /api/tasks`, `PATCH /api/tasks/{id}`, `GET /api/tasks/stats` |
| `templates/index.html` | ✅ Modified | Task queue table (filterable) + notification bell + pagination |

### Phase 2 — Pipeline Awareness: Machines Report (Complete)

| File | Status | Notes |
|---|---|---|
| `pipeline/news_processor.py` | ✅ Modified | `append_news_alert()` dual-writes to JSONL + `tasks.db` |
| `orchestrators/orchestrator.py` | ✅ Modified | Reads `REAI_TASK_ID` env var; reports step-by-step progress; calls `update_task_status("completed"/"pending")` on finish/failure |
| `orchestrators/app.py` | ✅ Modified | `POST /api/orchestrator/run` with concurrency check (409); merged `/api/news` reads from JSONL + tasks.db |
| `templates/index.html` | ✅ Modified | "▶ Run Pipeline" button; 5s polling for in_progress tasks; 📄 log viewer modal |

### Phase 3 — Discovery: basetotal Integration (Complete)

| File | Status | Notes |
|---|---|---|
| `scripts/sync_basetotal.py` | ✅ Created | `requests`+`BeautifulSoup` scraper; classifies 640+ rows; `delivery_priority()` for sorting; first-seen detection + priority boost; snapshot diff |
| `bin/launch_basetotal_sync.sh` | ✅ Created | Cron wrapper for weekly sync |
| `orchestrators/app.py` | ✅ Modified | `POST /api/basetotal/sync`; 4 dev_data CRUD routes (`GET/POST/PUT/DELETE /api/dev-data` with `?uningested=true`) |
| `templates/index.html` | ✅ Modified | "🔄 Sync basetotal" button; "📝 Create dev_data" modal pre-filled from task; delivery date column; task search + pagination + source filter |

### Phase 4 — Review & Close: Full Workflow (Complete)

| File | Status | Notes |
|---|---|---|
| `orchestrators/app.py` | ✅ Modified | `GET /api/listings/{qdrant_id}/changes` for audit log history; `GET /api/orchestrator/logs` for pipeline log viewer |
| `templates/index.html` | ✅ Modified | 3-tab dashboard (📋 Management / 📌 Tasks / 📰 News); 🔍 Approve & Publish; Changes tab in edit modal; Archived tab with ↩ restore; ❌ Failed badge; Running status with step tracking |

### Additional Components

| File | Status | Notes |
|---|---|---|
| `scripts/check_locked_drives.py` | ✅ Created | Background checker for locked Google Drive folders; auto-archives inaccessible drives; daily cron + manual button |
| `bin/launch_check_locked.sh` | ✅ Created | Cron wrapper for daily locked drive check |
| `bin/launch_basetotal_sync.sh` | ✅ Created | Cron wrapper for weekly basetotal sync |
| `.gitignore` | ✅ Updated | Added `data/tasks.db`, `data/basetotal_snapshot.json` |

### Crontab

```
0 6 * * 1  cd /REAIupdate && /REAIupdate/bin/launch_basetotal_sync.sh    # Weekly Mon 6 AM
0 2 * * *  cd /REAIupdate && /REAIupdate/bin/launch_check_locked.sh      # Daily 2 AM
```
