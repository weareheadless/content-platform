# Casamigo MCP — Handover: WAL "Data-Loss" Investigation — RESOLVED

> **Date:** 2026-08-08 (updated; original 2026-08-07)
> **Audience:** Next AI agent continuing this project
> **Location:** `/MCP`
> **Read first:** `HANDOVER.md`, `ARCHITECTURE.md`, `NORMALIZATION.md`

---

## 1. TL;DR — the "bug" was a false alarm (wrong query)

**There was NO data loss.** The 119 price/sqm backfill rows were present in the
DB all along. The investigation was triggered by a **wrong diagnostic query**:

- The backfill (`scripts/backfill_price_sqm.py`) stores price/sqm data with
  **`doc_type='price_list'`** (the document's actual type) and the price/sqm
  payload inside the **`data` JSON column**.
- The handover counted `SELECT COUNT(*) FROM extracted WHERE
  doc_type='price_sqm'` — which only ever matched a handful of **test rows**
  (4–5), making it look like the 119 real rows were lost.

**Correct metric:** `SELECT COUNT(*) FROM extracted WHERE data LIKE
'%price_per_sqm%'` → **136 rows across 94 devs** (verified live 2026-08-08).

**Current state:** `journal_mode = wal`, daemons running, all data intact.

---

## 2. What was actually verified (live reproduction, 2026-08-08)

| Claim from original handover | Verified result |
|---|---|
| Daemons' persistent connections prevent WAL checkpointing | **False.** A writer holding an open connection committed 20 rows; a fresh reader saw all 20 immediately, and they survived a `TRUNCATE` checkpoint and a hard kill. |
| `wal_checkpoint` returning `(0,0,0)` means "nothing checkpointed / blocked" | **Misread.** `(0,0,0)` means "0 frames left to checkpoint" — the WAL was *already* auto-checkpointed (default 1000 pages). It is the normal, healthy result. |
| Backfill rows were lost when daemons restarted | **False.** The rows were never lost; the query was wrong. |
| Backfill writes vanish even while running | **False.** Live watch showed the count (by the *correct* metric) increasing as the backfill ran. |

### Why the original reproduction looked like data loss
1. `backfill_price_sqm.py --all` ran and logged `Backfill done: 119 stored`
   (correct).
2. `SELECT COUNT(*) ... WHERE doc_type='price_sqm'` returned 0–5 (wrong metric
   — only test rows use that doc_type).
3. WAL grew to ~700KB during the run (normal — WAL holds recent committed
   frames until autocheckpoint).
4. Restarting daemons truncated the WAL to 0 bytes (normal — checkpointed
   frames are already in the main DB; the WAL is just a scratch file).

---

## 3. Changes made (hardening — kept WAL mode)

Even though there was no data loss, the investigation surfaced real
robustness gaps worth keeping:

1. **`mcp_server/db.py`** — `get_conn()` now sets:
   - `PRAGMA busy_timeout=30000` (config `DB_BUSY_TIMEOUT_MS`) — cross-process
     writers wait instead of failing with `database is locked`.
   - `PRAGMA synchronous=NORMAL` — WAL-appropriate durability/performance.
   - `PRAGMA wal_autocheckpoint=1000` (config `DB_WAL_AUTOCHECKPOINT_PAGES`) —
     bounds WAL growth explicitly.
   - New helpers: `db.wal_checkpoint(mode)` and `db.close_conn()`.
2. **`mcp_server/config.py`** — new `DB_BUSY_TIMEOUT_MS`,
   `DB_WAL_AUTOCHECKPOINT_PAGES` env-tunable settings.
3. **`scripts/scan_mcp_updates.py`** — the scanner daemon now runs
   `db.wal_checkpoint("TRUNCATE")` + `db.close_conn()` between cycles, so it
   never holds a stale connection across a long sleep and the WAL stays
   bounded.
4. **`tests/test_wal_durability.py`** (new, 5 tests) — guards:
   - committed cross-process writes are visible to fresh readers,
   - committed writes survive a TRUNCATE checkpoint,
   - `db.close_conn()` frees the thread-local cleanly,
   - **the price_sqm metric convention** (`data LIKE '%price_per_sqm%'`, not
     `doc_type='price_sqm'`) so nobody re-diagnoses "data loss" from a wrong
     filter.

All 109 tests pass. Daemons restarted with the new code.

---

## 4. If you ever suspect WAL data loss again

1. **Check the metric first.** For price/sqm: `SELECT COUNT(*) FROM extracted
   WHERE data LIKE '%price_per_sqm%'`. Don't filter on `doc_type='price_sqm'`.
2. **Verify with a fresh connection** (separate process) — committed WAL
   writes are visible to other processes immediately.
3. **`PRAGMA wal_checkpoint(TRUNCATE)` returning `(0,0,0)` is normal** — it
   means the WAL is already checkpointed, not blocked.
4. Only if a *fresh* reader genuinely can't see a committed write is there a
   real problem — and even then, WAL mode does not lose committed data on
   restart (the WAL is replayed on open).

---

## 5. Files involved

- `mcp_server/db.py` — connection pragmas + `wal_checkpoint()` / `close_conn()`
- `mcp_server/config.py` — `DB_BUSY_TIMEOUT_MS`, `DB_WAL_AUTOCHECKPOINT_PAGES`
- `scripts/scan_mcp_updates.py` — periodic checkpoint + connection release
- `scripts/backfill_price_sqm.py` — unchanged (was never broken)
- `tests/test_wal_durability.py` — regression tests (new)
- `data/mcp_catalog.db` — SQLite catalog (WAL mode, intact)
