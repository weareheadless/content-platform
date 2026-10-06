# Casamigo MCP — Implementation Phases

> **Status:** Active (2026-08-01)
> **Process:** Architect/PM defines phases → coding sub-agent implements → architect
> audits & reviews → next phase triggered. Each phase is committed separately and
> documented for easy review.
>
> **Design source:** [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`NORMALIZATION.md`](NORMALIZATION.md)
> **Pipeline boundary:** This phase plan covers the new `/MCP` SQLite pipeline;
> the legacy Qdrant path and Webflow publication rules are in
> `/REAIupdate/PIPELINES.md`.

---

## Phase plan

| Phase | Scope | Depends on | Status |
|---|---|---|---|
| **0** | Git init, `.gitignore`, baseline commit | — | ✅ |
| **1** | Normalization module (`normalize.py`) — amenities vocab, currency, delivery, location_raw | 0 | ✅ |
| **2** | Incremental refresh scanner (md5 + modifiedTime) | 1 | ✅ |
| **3** | Structured callback intent (`request_callback` wants[]) | 0 | ✅ |
| **4** | `compare_developments` tool | 1 | ✅ |
| **5** | Search on basic fields + no-data handling | 1 | ✅ |
| **6** | Final audit, docs, full commit | all | ✅ |

---

## Phase 1 — Normalization module

**Goal:** centralize all field normalization per `NORMALIZATION.md`.

**Deliverables:**
- `mcp_server/normalize.py` with:
  - `canonical_amenity(text) -> str | None` (EN/ES → canonical vocab)
  - `normalize_amenities(list[str]) -> list[str]`
  - `parse_delivery(raw) -> (iso_date, delivery_status)` (ready/under_construction/pre_sale)
  - `normalize_price(amount, currency) -> (amount_orig, currency_orig)` (MXN default, USD fallback)
  - `extract_location_raw(text) -> str | None`
- Unit tests in `tests/test_normalize.py`
- Wire into `extract_info.py` where applicable (amenities canonicalization).

**Acceptance criteria:**
- Amenity synonyms map correctly (EN + ES).
- Delivery `Inmediata` → `ready`; `may-2026` → ISO + status.
- Currency default MXN, fallback USD.
- Tests pass.

---

## Phase 2 — Incremental refresh scanner

**Goal:** only reprocess new/changed files (md5 + modifiedTime), adapted from
`news_processor`.

**Deliverables:**
- Extend `scripts/scan_mcp_updates.py`:
  - Track per-file `md5` + `modified_time` (already in `documents`).
  - Only process files that are new or whose md5 changed.
  - Re-run extraction when a `price_list`/`brochure` changes.
  - Recompute `delivery_status` on each scan.
  - Tag new construction/showroom images as fresh.
- Tests for the "skip unchanged" logic.

**Acceptance criteria:**
- Unchanged files are skipped (no re-download, no re-extract).
- Changed price_list triggers re-extraction → price range updates.
- Delivery status recomputed.

---

## Phase 3 — Structured callback intent

**Goal:** `request_callback` captures structured `wants[]`.

**Deliverables:**
- Add `wants` (JSON) to `leads` table (migration in `db.py`).
- Add `wants` param to `request_callback` tool.
- Store + surface in lead record.

**Acceptance criteria:**
- Callback records structured intent.
- Migration is idempotent.

---

## Phase 4 — compare_developments tool

**Goal:** side-by-side comparison table.

**Deliverables:**
- `catalog.compare_developments(names)` → table data.
- `server.py` tool `compare_developments(names, currency)`.
- Public comparison shows holes ("price on request") and points to the
  email-gated document flow for exact availability.

**Acceptance criteria:**
- Renders price, delivery, unit types, amenities, docs.
- Handles missing data gracefully.

---

## Phase 5 — Search on basic fields + no-data handling

**Goal:** search works across whole catalog; no-data devs handled gracefully.

**Deliverables:**
- `search_by_criteria` filters on basic fields (location, property_type, delivery, zone).
- `get_development_data` returns basic row + "not digitized" + callback for no-doc devs.

**Acceptance criteria:**
- Search returns results for devs without extraction.
- No-data devs never dead-end.

---

## Phase 6 — Final audit & docs

**Goal:** verify everything, update docs, final commit.

**Deliverables:**
- Run all tests.
- Update `PROJECT_STATUS.md` / `README.md`.
- Final commit + tag.

---

## Audit log

| Phase | Committed | Reviewed by | Notes |
|---|---|---|---|
| 0 | ✅ | architect | baseline + gitignore |
| 1 | ✅ | architect | normalize.py + 20 tests pass; wired into extract_info |
| 2 | ✅ | architect | scanner re-extract + delivery recompute + fresh_tag; 31 tests pass |
| 3 | ✅ | architect | callback_wants + normalize_wants; 41 tests pass |
| 4 | ✅ | architect | compare_developments table + holes; 48 tests pass |
| 5 | ✅ | architect | search on basic fields + no-data handling; 58 tests pass |
| 6 | ✅ | architect | full audit: 58 tests, server builds; docs updated |
| 2 | ⬜ | | |
| 3 | ⬜ | | |
| 4 | ⬜ | | |
| 5 | ⬜ | | |
| 6 | ⬜ | | |
