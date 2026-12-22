# -*- coding: utf-8 -*-
"""
MCP Catalog — SQLite database layer.

Tables:
  developments  — one row per development (metadata from BaseTotal + seeds)
  documents     — one row per downloaded/classified document
  leads         — captured emails (always stored)
  crawl_state   — per-development crawl progress (key/value)

The catalog is the single source of truth for the MCP server. It is written
only by the crawler / scanner / extractor scripts and read by the MCP server.
"""
import contextvars
import json
import hashlib
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

# sqlite3 is thread-safe per-connection; the MCP server may serve concurrent
# requests, so each thread gets its own connection.
_local = threading.local()
# Optional in-memory filter for a read-only recomputation of the catalogue
# before a set of reviewed repairs was applied. It never changes stored rows.
_fact_reading_filter = contextvars.ContextVar("mcp_fact_reading_filter", default=None)
_fact_reading_restore = contextvars.ContextVar("mcp_fact_reading_restore", default=None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


LIFECYCLE_STATES = {"candidate", "active", "quarantined", "archived"}
MAPPING_STATES = {
    "unmapped", "proposed", "verifying", "verified", "suspicious_shared_parent",
    "suspicious_identity", "suspicious_duplicate", "unreachable", "retired",
}
FOLDER_KINDS = {"development_root", "aggregate_parent", "content_folder", "archive_folder", "unknown"}
SOURCE_HEALTH_STATES = {"never_scanned", "healthy", "transient_error", "unreachable", "empty", "partial"}
DATA_STATES = {"absent", "current", "frozen"}
SEED_POLICIES = {"bootstrap", "protected", "suppressed"}
JOB_STATUSES = {"queued", "running", "succeeded", "failed", "review_required", "cancelled"}
JOB_TYPES = {
    "verify_mapping", "initial_ingest", "remap_and_reingest", "extract",
    "validate_ready", "publish_mcp", "publish_listing", "auto_update_listing",
    "sync_wix_listing", "archive_development",
    "full_drive_audit",
}
# Webflow was disengaged entirely by owner decision on 2026-12-06. Historical
# rows of these types stay readable; only new work is refused.
RETIRED_JOB_TYPES = frozenset({
    "sync_webflow_status", "publish_webflow", "property_listing_pipeline",
})
# `development_pipeline_state.webflow_state` is a retained NOT NULL column with
# no default. Webflow is retired (W3b) and no consumer state is persisted there;
# writes supply this inert marker and nothing reads the column back.
RETAINED_WEBFLOW_STATE_COLUMN_VALUE = "retired"
SCANNER_STATUSES = {"queued", "running", "succeeded", "failed", "cancelled"}
SCANNER_TRIGGERS = {"scheduled", "manual", "retry"}
SOURCE_MEMBERSHIP_STATUSES = {
    "observed", "new_upstream", "mapped", "changed", "absent", "ignored",
}
PUBLICATION_TARGETS = {"mcp", "webflow", "wix", "casamigo"}
PUBLICATION_DRAFT_STATUSES = {"draft", "ready", "stale", "published"}
# Delivery obligations exist for the three consumers this repository can name.
# `mcp` is the approved-facts revision itself; `wix` has an adapter; `atlas` has
# none and is recorded `blocked` rather than fabricated green.
DELIVERY_TARGETS = ("mcp", "wix", "atlas")
DELIVERY_STATES = (
    "pending", "delivered", "verified", "failed", "blocked", "superseded",
    "held",
)


@contextmanager
def transaction():
    """Run a group of catalog writes atomically on the current connection."""
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


class LockUnavailable(RuntimeError):
    """A short-lived catalog lock was not acquired within its bounded wait."""


class ReviewConflict(ValueError):
    """A commit proposed a different payload for an already-stored review input.

    It subclasses `ValueError` so existing callers that guard the divergent
    decision with `ValueError` keep working; new callers assert this type.
    """


@contextmanager
def media_folder_lock(site_id: str, folder_name: str, *,
                      wait_seconds: float = 60.0,
                      lease_seconds: float = 120.0):
    """Serialize the find-or-create of one Wix Media Manager folder.

    The lock is one row in `media_folder_locks`, written inside a
    ``BEGIN IMMEDIATE`` transaction so two processes cannot both create it. The
    transaction is committed immediately: the row, not a held SQLite
    transaction, is the lock, so the caller can make the Wix calls that the
    lock protects without blocking every other catalog writer. A row past
    ``expires_at`` is taken over, so a crashed process cannot wedge a folder
    forever.

    Raises :class:`LockUnavailable` when the bounded wait passes without the
    lock; the caller must then fail rather than create a second folder.
    """
    folder_name = str(folder_name or "").strip()
    if not folder_name:
        raise ValueError("a folder name is required to lock a Wix media folder")
    site_id = str(site_id or "")
    owner = f"{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex}"
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    delay = 0.05
    while True:
        conn = get_conn()
        if conn.in_transaction:
            raise LockUnavailable(
                "the catalog connection is inside an open transaction; the "
                "media-folder lock needs its own short transaction"
            )
        now = datetime.now(timezone.utc)
        acquired = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """DELETE FROM media_folder_locks
                   WHERE site_id=? AND folder_name=? AND expires_at<=?""",
                (site_id, folder_name, now.isoformat()),
            )
            cursor = conn.execute(
                """INSERT OR IGNORE INTO media_folder_locks
                   (site_id, folder_name, owner, acquired_at, expires_at)
                   VALUES (?,?,?,?,?)""",
                (site_id, folder_name, owner, now.isoformat(),
                 (now + timedelta(seconds=max(1.0, lease_seconds))).isoformat()),
            )
            acquired = cursor.rowcount == 1
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            acquired = False
        if acquired:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LockUnavailable(
                f"could not lock Wix media folder {folder_name!r} within "
                f"{wait_seconds:g}s; another sync is creating it"
            )
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.5)
    try:
        yield
    finally:
        try:
            conn = get_conn()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """DELETE FROM media_folder_locks
                   WHERE site_id=? AND folder_name=? AND owner=?""",
                (site_id, folder_name, owner),
            )
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            # The lease expires on its own; never mask the caller's error.
            log.warning("Could not release the Wix media-folder lock for %r", folder_name)


def _require(value: str, allowed: set[str], label: str) -> str:
    if value not in allowed:
        raise ValueError(f"invalid {label}: {value!r}")
    return value


_LIVE_CATALOG_DB = (
    Path(__file__).resolve().parent.parent / "data" / "mcp_catalog.db"
).resolve()


def _running_under_tests() -> bool:
    if os.environ.get("MCP_TEST_ISOLATION") == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if "unittest" in sys.modules:
        return True
    argv = getattr(sys, "orig_argv", None) or sys.argv
    for argument in argv:
        name = Path(str(argument)).name
        if name in {"unittest", "pytest"} or name.startswith("pytest"):
            return True
    return False


def _refuse_live_catalog_in_tests() -> None:
    """Fail closed if a test process reaches the live catalog by default."""
    target = Path(config.CATALOG_DB).resolve()
    if target == _LIVE_CATALOG_DB and _running_under_tests():
        raise RuntimeError(
            "Refusing to open the live MCP catalog during tests: "
            f"{_LIVE_CATALOG_DB}. Set MCP_DATA_DIR to a temporary directory "
            "before importing mcp_server.config, or run tests through "
            "tests/sitecustomize.py (PYTHONPATH includes /MCP/tests)."
        )


def get_conn() -> sqlite3.Connection:
    """Return a thread-local connection to the catalog DB."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        _refuse_live_catalog_in_tests()
        config.ensure_dirs()
        conn = sqlite3.connect(
            str(config.CATALOG_DB),
            check_same_thread=False,
            timeout=config.DB_BUSY_TIMEOUT_MS / 1000.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL synchronous: durable against process crash while keeping
        # cross-process write latency low. (FULL would fsync every txn; for a
        # catalog that tolerates losing the last fraction of a second on a hard
        # power loss this is fine and keeps the DB responsive under concurrency.)
        conn.execute("PRAGMA synchronous=NORMAL")
        # Serialize writers: a writer that would otherwise get SQLITE_BUSY when
        # another process (backfill/scanner) is mid-commit will instead WAIT up
        # to DB_BUSY_TIMEOUT_MS before raising 'database is locked'.
        conn.execute(f"PRAGMA busy_timeout={int(config.DB_BUSY_TIMEOUT_MS)}")
        # Bound WAL growth so autocheckpoint moves committed frames into the
        # main DB file regularly instead of letting the WAL balloon.
        conn.execute(f"PRAGMA wal_autocheckpoint={int(config.DB_WAL_AUTOCHECKPOINT_PAGES)}")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def wal_checkpoint(
    mode: str = "PASSIVE",
) -> tuple:
    """Force a WAL checkpoint on the calling thread's connection.

    Bounds WAL growth and (for TRUNCATE) ensures committed frames are written
    to the main DB file. Returns the (busy, log_frames, checkpointed_frames)
    triple from PRAGMA wal_checkpoint. Safe to call any time.
    """
    conn = get_conn()
    return tuple(conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone())


def close_conn() -> None:
    """Close this thread's connection (if any) and drop it from thread-local.

    Lets long-running daemons (scanner) release their persistent connection
    between cycles. All committed transactions are durable in WAL mode, so
    closing between cycles is safe and frees the WAL for other processes.
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None


def init_db() -> None:
    """Create tables if missing. Idempotent."""
    conn = get_conn()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS developments (
            slug            TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            location        TEXT,
            property_type   TEXT,
            delivery        TEXT,
            zone            TEXT,
            marketer        TEXT,
            drive_url       TEXT,
            drive_folder_id TEXT,
            summary         TEXT,
            price_range     TEXT,
            unit_configs    TEXT,
            status          TEXT,
            last_verified   TEXT,
            source          TEXT DEFAULT 'basetotal',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS site_texts (
            dev_slug TEXT NOT NULL,
            site_id TEXT NOT NULL,
            input_hash TEXT NOT NULL,
            writer_version TEXT NOT NULL,
            brief_version TEXT NOT NULL,
            copy_json TEXT NOT NULL,
            model TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY(dev_slug, site_id, input_hash)
        );
        -- Trend-only reads of historical price lists (plan, market-intelligence
        -- track): one row per document version, dated by detection.
        CREATE TABLE IF NOT EXISTS history_readings (
            md5 TEXT NOT NULL,
            dev_slug TEXT NOT NULL,
            detected TEXT,
            is_current INTEGER NOT NULL DEFAULT 0,
            reading_json TEXT NOT NULL,
            reader TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(dev_slug, md5)
        );

        CREATE TABLE IF NOT EXISTS documents (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            drive_file_id   TEXT NOT NULL,
            drive_name      TEXT,
            drive_path      TEXT,
            doc_type        TEXT NOT NULL,
            doc_type_override TEXT,
            mime_type       TEXT,
            size_bytes      INTEGER,
            md5             TEXT,
            modified_time   TEXT,
            local_path      TEXT,
            public_url      TEXT,
            text_path       TEXT,
            text_chars      INTEGER,
            ocr_engine      TEXT,
            extracted_at    TEXT,
            publicly_shareable INTEGER NOT NULL DEFAULT 1,
            created_at      TEXT NOT NULL,
            UNIQUE(dev_slug, drive_file_id)
        );
        CREATE INDEX IF NOT EXISTS idx_documents_dev ON documents(dev_slug);
        CREATE INDEX IF NOT EXISTS idx_documents_type ON documents(doc_type);

        CREATE TABLE IF NOT EXISTS leads (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            email       TEXT NOT NULL,
            dev_slug    TEXT,
            dev_name    TEXT,
            query_text  TEXT,
            notified    INTEGER DEFAULT 0,
            callback_requested INTEGER DEFAULT 0,
            callback_phone TEXT,
            callback_notes TEXT,
            preferred_contact TEXT,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);

        CREATE TABLE IF NOT EXISTS extracted (
            dev_slug        TEXT NOT NULL,
            drive_file_id   TEXT NOT NULL,
            doc_type        TEXT NOT NULL,
            data            TEXT NOT NULL,   -- JSON
            model           TEXT,
            created_at      TEXT NOT NULL,
            PRIMARY KEY (dev_slug, drive_file_id)
        );
        CREATE INDEX IF NOT EXISTS idx_extracted_dev ON extracted(dev_slug);

        -- Append-only evidence history (§3a 6.1). `extracted` above is the
        -- current view (one mutable row per document, overwritten on re-extract);
        -- every extraction is also appended here, keyed on content and extractor
        -- version, so a weaker later extraction cannot erase the evidence an
        -- approved revision used. Never pruned, including when a document is
        -- deleted.
        CREATE TABLE IF NOT EXISTS extraction_versions (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug         TEXT NOT NULL,
            drive_file_id    TEXT NOT NULL,
            doc_type         TEXT NOT NULL,
            document_hash    TEXT,
            data_json        TEXT NOT NULL,
            model            TEXT,
            extractor_version TEXT NOT NULL,
            created_at       TEXT NOT NULL,
            UNIQUE(dev_slug, drive_file_id, document_hash, extractor_version)
        );
        CREATE INDEX IF NOT EXISTS idx_extraction_versions_dev
            ON extraction_versions(dev_slug);
        CREATE INDEX IF NOT EXISTS idx_extraction_versions_doc
            ON extraction_versions(dev_slug, drive_file_id);

        CREATE TABLE IF NOT EXISTS development_fact_overrides (
            dev_slug       TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            field_name     TEXT NOT NULL,
            value_json     TEXT NOT NULL,
            source_label   TEXT NOT NULL,
            source_quote   TEXT NOT NULL,
            actor          TEXT,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            PRIMARY KEY (dev_slug, field_name)
        );
        CREATE INDEX IF NOT EXISTS idx_fact_overrides_dev
            ON development_fact_overrides(dev_slug);

        -- Canonical geography computed from an observed location/zone/region by
        -- mcp_server.places. It is recorded so a reviewer can see what the
        -- resolver decided and why, and so consumers read one stored answer
        -- instead of re-deriving it. `place_id` is NULL when the value could not
        -- be resolved; that is a finding, not an error.
        CREATE TABLE IF NOT EXISTS development_place_assignments (
            dev_slug            TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            place_type          TEXT NOT NULL,      -- city | community | neighbourhood | street
            raw_value           TEXT,
            place_id            TEXT,
            status              TEXT NOT NULL,
            method              TEXT,
            reason              TEXT,
            vocabulary_version  TEXT NOT NULL,
            evidence_json       TEXT,
            as_of               TEXT NOT NULL,
            PRIMARY KEY (dev_slug, place_type)
        );
        CREATE INDEX IF NOT EXISTS idx_place_assignments_place
            ON development_place_assignments(place_id);

        -- Append-only adjudications from the retired listing reviewer (historical). One row per
        -- (development, input fingerprint, review version): re-running the same
        -- input reuses the decision instead of asking the model again, and a
        -- source change produces a new fingerprint instead of overwriting the
        -- evidence behind an older decision.
        CREATE TABLE IF NOT EXISTS listing_review_decisions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            input_hash      TEXT NOT NULL,
            review_version  TEXT NOT NULL,
            decision        TEXT NOT NULL,
            payload_json    TEXT NOT NULL,
            model           TEXT,
            created_at      TEXT NOT NULL,
            UNIQUE(dev_slug, input_hash, review_version)
        );
        CREATE INDEX IF NOT EXISTS idx_listing_review_dev
            ON listing_review_decisions(dev_slug, created_at DESC);

        CREATE TABLE IF NOT EXISTS listing_disputes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            fingerprint TEXT NOT NULL,
            field TEXT NOT NULL,
            block TEXT,
            claim TEXT NOT NULL,
            status TEXT NOT NULL,
            outcome TEXT,
            supported_value_json TEXT,
            quote TEXT,
            evidence_json TEXT,
            reason TEXT,
            prose_action TEXT,
            input_hash TEXT,
            source_manifest_hash TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(dev_slug, fingerprint)
        );
        CREATE INDEX IF NOT EXISTS idx_listing_disputes_dev
            ON listing_disputes(dev_slug, status);

        -- Settled readings: one active, evidence-backed value per field and
        -- scope. A new reading supersedes the previous one instead of editing
        -- it, so the history of what the pipeline believed is preserved. The
        -- payload reads the active row; raw extraction is never overwritten.
        CREATE TABLE IF NOT EXISTS fact_readings (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            field_name      TEXT NOT NULL,
            scope           TEXT NOT NULL DEFAULT 'development',
            value_json      TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'active',  -- active | superseded | stale
            action          TEXT NOT NULL DEFAULT 'value',   -- value | withhold
            source_label    TEXT NOT NULL,
            source_id       TEXT,
            source_quote    TEXT,
            locator_json    TEXT,
            method          TEXT NOT NULL,                  -- review | operator | migration
            actor           TEXT,
            reading_version TEXT NOT NULL,
            input_hash      TEXT NOT NULL,
            source_hash     TEXT,                           -- source document md5 content hash
            locator_hash    TEXT,                           -- hash of the evidence locator
            mapping_revision INTEGER,
            review_input_hash TEXT,
            evidence_as_of  TEXT,                           -- date the reviewed snapshot is as of
            stale_reason    TEXT,
            invalidated_at  TEXT,
            created_at      TEXT NOT NULL,
            superseded_at   TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_fact_reading_active
            ON fact_readings(dev_slug, field_name, scope) WHERE status='active';
        CREATE INDEX IF NOT EXISTS idx_fact_readings_dev
            ON fact_readings(dev_slug, status, field_name);

        CREATE TABLE IF NOT EXISTS crawl_state (
            dev_slug    TEXT PRIMARY KEY,
            status      TEXT NOT NULL,          -- pending | scanning | done | failed
            files_found INTEGER DEFAULT 0,
            files_downloaded INTEGER DEFAULT 0,
            error       TEXT,
            started_at  TEXT,
            finished_at TEXT,
            updated_at  TEXT
        );

        CREATE TABLE IF NOT EXISTS review_queue (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            parent_slug TEXT NOT NULL,
            name        TEXT,
            folder_path TEXT,
            reason      TEXT,
            status      TEXT DEFAULT 'pending',  -- pending | reviewed | resolved
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS development_drive_mappings (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug            TEXT NOT NULL REFERENCES developments(slug),
            folder_id           TEXT NOT NULL,
            folder_url          TEXT NOT NULL,
            folder_name         TEXT,
            mapping_state       TEXT NOT NULL,
            folder_kind         TEXT,
            source              TEXT NOT NULL,
            confidence          REAL,
            evidence_json       TEXT,
            revision            INTEGER NOT NULL,
            is_current          INTEGER NOT NULL DEFAULT 0,
            verified_at         TEXT,
            verified_by         TEXT,
            retired_at          TEXT,
            created_at          TEXT NOT NULL,
            updated_at          TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mapping_current_dev
            ON development_drive_mappings(dev_slug) WHERE is_current = 1;
        CREATE INDEX IF NOT EXISTS idx_mapping_folder
            ON development_drive_mappings(folder_id);

        CREATE TABLE IF NOT EXISTS drive_scan_state (
            dev_slug                  TEXT PRIMARY KEY REFERENCES developments(slug),
            mapping_revision          INTEGER NOT NULL DEFAULT 0,
            source_health             TEXT NOT NULL DEFAULT 'never_scanned',
            consecutive_failures      INTEGER NOT NULL DEFAULT 0,
            consecutive_empty_scans   INTEGER NOT NULL DEFAULT 0,
            last_attempt_at           TEXT,
            last_success_at           TEXT,
            last_complete_file_count  INTEGER,
            last_error_code            TEXT,
            last_error                 TEXT,
             first_failure_at           TEXT,
             frozen_at                 TEXT,
             recovered_at              TEXT,
             last_structure_hash       TEXT,
             last_structure_plan       TEXT,
             updated_at                TEXT NOT NULL
         );

        CREATE TABLE IF NOT EXISTS drive_scan_attempts (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug            TEXT NOT NULL REFERENCES developments(slug),
            mapping_revision    INTEGER NOT NULL DEFAULT 0,
            snapshot_status     TEXT NOT NULL,
            file_count          INTEGER NOT NULL DEFAULT 0,
            error_code          TEXT,
            error               TEXT,
            attempted_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_scan_attempts_dev
            ON drive_scan_attempts(dev_slug, attempted_at);

        CREATE TABLE IF NOT EXISTS source_development_observations (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            source              TEXT NOT NULL,
            source_key          TEXT NOT NULL,
            observed_slug       TEXT NOT NULL,
            observed_name       TEXT,
            observed_folder_id  TEXT,
            payload_json        TEXT NOT NULL,
            payload_hash        TEXT NOT NULL,
            observed_at         TEXT NOT NULL,
            UNIQUE(source, source_key, payload_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_source_observations_key
            ON source_development_observations(source, source_key, observed_at);

        CREATE TABLE IF NOT EXISTS source_suppressions (
            source              TEXT NOT NULL,
            source_key          TEXT NOT NULL,
            reason              TEXT,
            created_at          TEXT NOT NULL,
            created_by          TEXT,
            PRIMARY KEY (source, source_key)
        );

        CREATE TABLE IF NOT EXISTS catalog_review_cases (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            case_type       TEXT NOT NULL,
            severity        TEXT NOT NULL,
            dev_slug        TEXT,
            mapping_id      INTEGER,
            status          TEXT NOT NULL DEFAULT 'open',
            summary         TEXT NOT NULL,
            evidence_json   TEXT,
            resolution_json TEXT,
            dedupe_key      TEXT NOT NULL UNIQUE,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            resolved_at     TEXT,
            resolved_by     TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_review_cases_status
            ON catalog_review_cases(status, updated_at);
        CREATE INDEX IF NOT EXISTS idx_review_cases_dev
            ON catalog_review_cases(dev_slug, status);

        CREATE TABLE IF NOT EXISTS development_replacements (
            archived_slug       TEXT NOT NULL REFERENCES developments(slug),
            replacement_slug    TEXT NOT NULL REFERENCES developments(slug),
            reason              TEXT,
            created_at          TEXT NOT NULL,
            PRIMARY KEY (archived_slug, replacement_slug)
        );

        CREATE TABLE IF NOT EXISTS webflow_development_links (
            dev_slug             TEXT NOT NULL REFERENCES developments(slug),
            collection_kind      TEXT NOT NULL,
            collection_id        TEXT NOT NULL,
            item_id              TEXT NOT NULL,
            link_state            TEXT NOT NULL,
            match_method          TEXT,
            verified_at           TEXT,
            verified_by           TEXT,
            last_sync_at         TEXT,
            last_sync_status     TEXT,
            last_error            TEXT,
            created_at           TEXT NOT NULL,
            updated_at           TEXT NOT NULL,
            PRIMARY KEY (dev_slug, collection_kind),
            UNIQUE(collection_id, item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_webflow_links_item
            ON webflow_development_links(collection_id, item_id);

        CREATE TABLE IF NOT EXISTS webflow_property_match_decisions (
            dev_slug             TEXT NOT NULL REFERENCES developments(slug),
            collection_id        TEXT NOT NULL,
            item_id              TEXT NOT NULL,
            decision             TEXT NOT NULL,
            reason               TEXT,
            decided_at           TEXT NOT NULL,
            decided_by           TEXT,
            PRIMARY KEY (dev_slug, collection_id, item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_webflow_match_decisions_dev
            ON webflow_property_match_decisions(dev_slug, decision);

        CREATE TABLE IF NOT EXISTS pipeline_jobs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug       TEXT,
            job_type       TEXT NOT NULL,
            status         TEXT NOT NULL,
            stage          TEXT,
            progress_json  TEXT,
            requested_by   TEXT,
            attempts       INTEGER NOT NULL DEFAULT 0,
            error          TEXT,
            created_at     TEXT NOT NULL,
            started_at     TEXT,
            finished_at    TEXT,
            updated_at     TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pipeline_jobs_status
            ON pipeline_jobs(status, created_at);
        CREATE INDEX IF NOT EXISTS idx_pipeline_jobs_dev
            ON pipeline_jobs(dev_slug, created_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_jobs_property_active
            ON pipeline_jobs(dev_slug, job_type)
            WHERE job_type = 'property_listing_pipeline'
              AND status IN ('queued', 'running');
        -- Covers only retired rows: property_listing_pipeline cannot be enqueued.
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_jobs_publish_listing_active
            ON pipeline_jobs(dev_slug, job_type)
            WHERE job_type = 'publish_listing'
              AND status IN ('queued', 'running');

        -- ── price/sqm: CURRENT state (latest extraction per price list) ──
        -- Stored separately from `extracted` because that table's PK is
        -- (dev_slug, drive_file_id) WITHOUT doc_type — so two extract types
        -- for the same file can't coexist there. A dedicated table gives the
        -- price/sqm pipeline its own home and enables clean history capture.
        -- Unit types are fixed columns (closed set) so SQL aggregation for
        -- charts (e.g. AVG 1-bed price/m2 in a zone over time) is trivial.
        CREATE TABLE IF NOT EXISTS price_sqm (
            dev_slug        TEXT NOT NULL,
            drive_file_id   TEXT NOT NULL,
            currency        TEXT,
            studio          REAL,
            price_1_bed     REAL,
            price_2_bed     REAL,
            price_3_bed     REAL,
            price_4_bed     REAL,
            penthouse       REAL,
            villa           REAL,
            size_m2_min     REAL,
            size_m2_max     REAL,
            notes           TEXT,
            source_md5      TEXT,
            type_ranges_json TEXT,
            units_json      TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            PRIMARY KEY (dev_slug, drive_file_id)
        );
        CREATE INDEX IF NOT EXISTS idx_psqm_updated ON price_sqm(updated_at);

        -- ── price/sqm HISTORY: append-only snapshots for quant analysis ──
        -- One row per captured state. Keyed to drive_file_id so we can see a
        -- single price list's evolution, and stamped with zone/location and
        -- captured_at so we can chart "avg 1-bed price/m2 in Playa del Carmen"
        -- over time. Dedupe by value is handled in code (only changed values
        -- get a new snapshot).
        CREATE TABLE IF NOT EXISTS price_sqm_history (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT NOT NULL,
            dev_name        TEXT,
            drive_file_id   TEXT NOT NULL,
            zone            TEXT,
            location        TEXT,
            currency        TEXT,
            studio          REAL,
            price_1_bed     REAL,
            price_2_bed     REAL,
            price_3_bed     REAL,
            price_4_bed     REAL,
            penthouse       REAL,
            villa           REAL,
            size_m2_min     REAL,
            size_m2_max     REAL,
            notes           TEXT,
            source_md5      TEXT,
            type_ranges_json TEXT,
            units_json      TEXT,
            captured_at     TEXT NOT NULL,
            expired_at      TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_psqmhist_dev ON price_sqm_history(dev_slug, captured_at);
        CREATE INDEX IF NOT EXISTS idx_psqmhist_zone ON price_sqm_history(zone, captured_at);
        CREATE INDEX IF NOT EXISTS idx_psqmhist_loc  ON price_sqm_history(location, captured_at);

        -- ── operations dashboard state ────────────────────────────────────
        -- Source memberships are keyed by the stable upstream identity rather
        -- than a display name. They may exist before an MCP development is
        -- intentionally created, so mapped_dev_slug is not a foreign key.
        CREATE TABLE IF NOT EXISTS source_memberships (
            source_kind       TEXT NOT NULL,
            source_key        TEXT NOT NULL,
            folder_id         TEXT,
            observed_name     TEXT,
            mapped_dev_slug   TEXT,
            payload_hash      TEXT,
            first_seen_at     TEXT NOT NULL,
            last_seen_at      TEXT NOT NULL,
            last_seen_run_id  INTEGER,
            absent_since_at   TEXT,
            status            TEXT NOT NULL,
            PRIMARY KEY (source_kind, source_key)
        );
        CREATE INDEX IF NOT EXISTS idx_source_memberships_status
            ON source_memberships(status, last_seen_at);
        CREATE INDEX IF NOT EXISTS idx_source_memberships_dev
            ON source_memberships(mapped_dev_slug, last_seen_at);

        CREATE TABLE IF NOT EXISTS scanner_runs (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger               TEXT NOT NULL,
            status                TEXT NOT NULL,
            stage                 TEXT,
            requested_by          TEXT,
            worker_id             TEXT,
            started_at            TEXT,
            heartbeat_at          TEXT,
            finished_at           TEXT,
            roots_total           INTEGER,
            roots_completed       INTEGER,
            developments_observed INTEGER,
            new_developments      INTEGER,
            files_observed        INTEGER,
            files_added           INTEGER,
            files_changed         INTEGER,
            files_removed         INTEGER,
            files_failed          INTEGER,
            error_code            TEXT,
            error                 TEXT,
            created_at            TEXT NOT NULL,
            updated_at            TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_scanner_runs_status
            ON scanner_runs(status, created_at);
        DROP INDEX IF EXISTS idx_scanner_runs_active;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_scanner_runs_active
            ON scanner_runs((1)) WHERE status IN ('queued', 'running');

        CREATE TABLE IF NOT EXISTS scanner_run_targets (
            run_id             INTEGER NOT NULL REFERENCES scanner_runs(id) ON DELETE CASCADE,
            dev_slug           TEXT,
            source_key         TEXT NOT NULL,
            mapping_revision   INTEGER,
            status             TEXT NOT NULL,
            stage              TEXT,
            files_observed     INTEGER,
            files_added        INTEGER,
            files_changed      INTEGER,
            files_removed      INTEGER,
            images_added       INTEGER,
            price_lists_added  INTEGER,
            price_lists_changed INTEGER,
            error_code         TEXT,
            error              TEXT,
            started_at         TEXT,
            heartbeat_at       TEXT,
            finished_at        TEXT,
            PRIMARY KEY (run_id, source_key)
        );
        CREATE INDEX IF NOT EXISTS idx_scanner_targets_run
            ON scanner_run_targets(run_id, status);

        CREATE TABLE IF NOT EXISTS change_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT,
            event_type      TEXT NOT NULL,
            severity        TEXT NOT NULL,
            source          TEXT NOT NULL,
            run_id          INTEGER,
            job_id          INTEGER,
            summary         TEXT NOT NULL,
            details_json    TEXT,
            dedupe_key      TEXT,
            occurred_at     TEXT NOT NULL,
            acknowledged_at TEXT,
            acknowledged_by TEXT,
            resolved_at     TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_change_events_cursor
            ON change_events(id);
        CREATE INDEX IF NOT EXISTS idx_change_events_dev
            ON change_events(dev_slug, occurred_at);
        CREATE INDEX IF NOT EXISTS idx_change_events_open
            ON change_events(resolved_at, acknowledged_at, occurred_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_change_events_dedupe
            ON change_events(dedupe_key) WHERE dedupe_key IS NOT NULL;

        CREATE TABLE IF NOT EXISTS pipeline_job_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        INTEGER NOT NULL REFERENCES pipeline_jobs(id) ON DELETE CASCADE,
            sequence      INTEGER NOT NULL,
            stage         TEXT NOT NULL,
            status        TEXT NOT NULL,
            progress_json TEXT,
            message       TEXT,
            error         TEXT,
            occurred_at   TEXT NOT NULL,
            UNIQUE(job_id, sequence)
        );
        CREATE INDEX IF NOT EXISTS idx_pipeline_job_events_job
            ON pipeline_job_events(job_id, sequence);

        CREATE TABLE IF NOT EXISTS publication_drafts (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug              TEXT NOT NULL REFERENCES developments(slug),
            target                TEXT NOT NULL,
            revision              INTEGER NOT NULL,
            base_revision         INTEGER,
            generated_payload_json TEXT NOT NULL,
            overrides_json        TEXT NOT NULL,
            effective_payload_json TEXT NOT NULL,
            validation_json       TEXT NOT NULL,
            content_hash          TEXT NOT NULL,
            status                TEXT NOT NULL,
            created_by            TEXT,
            updated_by            TEXT,
            created_at            TEXT NOT NULL,
            updated_at            TEXT NOT NULL,
            UNIQUE(dev_slug, target, revision)
        );
        CREATE INDEX IF NOT EXISTS idx_publication_drafts_current
            ON publication_drafts(dev_slug, target, revision DESC);

        CREATE TABLE IF NOT EXISTS publication_revisions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT NOT NULL REFERENCES developments(slug),
            target          TEXT NOT NULL,
            draft_id        INTEGER NOT NULL REFERENCES publication_drafts(id),
            draft_revision  INTEGER NOT NULL,
            content_hash    TEXT NOT NULL,
            payload_json    TEXT NOT NULL,
            status          TEXT NOT NULL,
            remote_item_id  TEXT,
            remote_revision TEXT,
            requested_by    TEXT,
            job_id          INTEGER,
            published_at    TEXT,
            error           TEXT,
            -- Which listing review authorized this revision (§3c S8). The MCP
            -- approval boundary records the review input fingerprint and the
            -- decision it acted on; an operator override that allowed an
            -- incomplete review is recorded with its reason.
            review_input_hash      TEXT,
            review_decision        TEXT,
            review_override_reason TEXT,
            -- The fields the review omitted and the publication therefore
            -- withheld (§3c S8). The revision's payload is the reviewed
            -- candidate minus these, so the row explains its own payload.
            review_omitted_fields  TEXT,
            -- The exact public content the revision was approved with: the
            -- description, title, SEO, notices and Spanish copy that a buyer
            -- reads. It is frozen here so a later delivery for this revision
            -- reads it back instead of generating something the reviewer never
            -- saw. NULL means "content not frozen" (an older revision, or one
            -- approved before the text was written).
            generated_content_json TEXT,
            generated_content_hash TEXT,
            created_at      TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_publication_revisions_dev
            ON publication_revisions(dev_slug, target, created_at DESC);

        -- One durable delivery obligation per publication revision and target.
        -- A revision is what was approved; an obligation is what must still be
        -- delivered from it. State is the delivery's lifecycle, not the
        -- revision's: `verified` is only ever set after a remote readback, and
        -- `superseded` records that a newer approved revision replaced it.
        CREATE TABLE IF NOT EXISTS publication_deliveries (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug          TEXT NOT NULL REFERENCES developments(slug),
            revision_id       INTEGER NOT NULL,
            target            TEXT NOT NULL,   -- mcp | wix | atlas
            state             TEXT NOT NULL,   -- pending | delivered | verified | failed | blocked | superseded
            attempts          INTEGER NOT NULL DEFAULT 0,
            last_error        TEXT,
            applied_revision  INTEGER,
            verified_at       TEXT,
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL,
            UNIQUE(dev_slug, revision_id, target)
        );
        CREATE INDEX IF NOT EXISTS idx_publication_deliveries_rev
            ON publication_deliveries(dev_slug, revision_id);
        CREATE INDEX IF NOT EXISTS idx_publication_deliveries_state
            ON publication_deliveries(target, state);

        CREATE TABLE IF NOT EXISTS delivery_holds (
            target      TEXT PRIMARY KEY,
            reason      TEXT,
            created_by  TEXT,
            created_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS development_pipeline_state (
            dev_slug                    TEXT PRIMARY KEY REFERENCES developments(slug),
            city                        TEXT,
            source_state                TEXT NOT NULL,
            source_last_seen_at         TEXT,
            source_last_success_at      TEXT,
            source_changes_count        INTEGER NOT NULL DEFAULT 0,
            usable_images_count         INTEGER NOT NULL DEFAULT 0,
            selected_images_count       INTEGER NOT NULL DEFAULT 0,
            discovered_images_count     INTEGER NOT NULL DEFAULT 0,
            mcp_blocker_count           INTEGER NOT NULL DEFAULT 0,
            mcp_warning_count           INTEGER NOT NULL DEFAULT 0,
            mcp_state                   TEXT NOT NULL,
            mcp_draft_revision          INTEGER,
            mcp_published_revision      INTEGER,
            webflow_blocker_count       INTEGER NOT NULL DEFAULT 0,
            /* Retained schema, not a state: Webflow is retired (W3b). The
               projection writes a constant so this NOT NULL column stays
               satisfiable; nothing reads it. Consumer state is computed on read
               from wix_links / webflow_development_links. */
            webflow_state               TEXT NOT NULL,
            webflow_draft_revision     INTEGER,
            webflow_published_revision INTEGER,
            active_job_id               INTEGER,
            publication_action          TEXT,
            publication_issue_count     INTEGER NOT NULL DEFAULT -1,
            last_significant_change_at  TEXT,
            updated_at                  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pipeline_state_city
            ON development_pipeline_state(city, dev_slug);
        CREATE INDEX IF NOT EXISTS idx_pipeline_state_mcp
            ON development_pipeline_state(mcp_state, dev_slug);
        CREATE INDEX IF NOT EXISTS idx_pipeline_state_webflow
            ON development_pipeline_state(webflow_state, dev_slug);

        -- MCP-native Pulse wire (development_events replacement). Items are
        -- either backfilled from the legacy Qdrant collection or generated by
        -- mcp_server.wire from catalog change_events.
        CREATE TABLE IF NOT EXISTS wire_items (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            source            TEXT NOT NULL,
            source_event_id   INTEGER,
            source_point_id   TEXT,
            dev_slug          TEXT,
            development_name  TEXT,
            city              TEXT,
            category          TEXT NOT NULL DEFAULT 'General',
            short_title       TEXT,
            twitter_summary   TEXT,
            html_body         TEXT,
            main_image        TEXT,
            image_alt         TEXT,
            gallery_json      TEXT,
            pdf_url           TEXT,
            property_url      TEXT,
            slug              TEXT,
            published_at      TEXT NOT NULL,
            created_at        TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_wire_items_event_category
            ON wire_items(source_event_id, category) WHERE source_event_id IS NOT NULL;
        DROP INDEX IF EXISTS idx_wire_items_event;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_wire_items_point
            ON wire_items(source_point_id) WHERE source_point_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_wire_items_published
            ON wire_items(published_at DESC, id DESC);
        CREATE TABLE IF NOT EXISTS wire_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        -- Per-event generation state lets the global cursor remain a contiguous
        -- completion watermark without making one transient event block every
        -- later development. `blocked` rows are retried; `processed` and
        -- `excluded` rows are terminal and retain their auditable reason.
        CREATE TABLE IF NOT EXISTS wire_event_outcomes (
            event_id                    INTEGER PRIMARY KEY REFERENCES change_events(id) ON DELETE CASCADE,
            dev_slug                    TEXT,
            status                      TEXT NOT NULL,
            reason                      TEXT,
            details_json                TEXT,
            attempts                    INTEGER NOT NULL DEFAULT 1,
            last_blocked_reason         TEXT,
            last_blocked_details_json   TEXT,
            created_at                  TEXT NOT NULL,
            updated_at                  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wire_event_outcomes_status
            ON wire_event_outcomes(status, event_id);

        -- Explicitly linked Wix items and imported media. Wix is a separate
        -- publication target from Webflow; these records never imply that an
        -- item was published or approved on either platform.
        CREATE TABLE IF NOT EXISTS wix_links (
            dev_slug          TEXT PRIMARY KEY REFERENCES developments(slug) ON DELETE CASCADE,
            site_id           TEXT NOT NULL,
            collection_id     TEXT NOT NULL,
            item_id           TEXT NOT NULL,
            link_state        TEXT NOT NULL DEFAULT 'linked',
            last_sync_status  TEXT,
            last_sync_error   TEXT,
            last_synced_at    TEXT,
            /* Identity and classification as the target decided them. Written
               once, when the item is created, and never recomputed from the
               catalog: the slug is the live URL and saleStatus/city decide where
               the item appears. Deriving them on every sync moved 9 URLs, 13
               categories and 28 cities on the first measured batch. */
            pinned_slug       TEXT,
            pinned_city       TEXT,
            pinned_sale_status TEXT,
            pinned_currency   TEXT,
            /* The source price range that produced the published price. The
               price is frozen while this matches, so an exchange-rate move
               cannot republish a listing; a changed sheet always writes. */
            pinned_price_source TEXT,
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_wix_links_remote_item
            ON wix_links(site_id, collection_id, item_id);
        CREATE TABLE IF NOT EXISTS wix_media_cache (
            site_id       TEXT NOT NULL,
            dev_slug      TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            source_key    TEXT NOT NULL,
            wix_image_uri TEXT NOT NULL,
            file_json     TEXT NOT NULL,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            PRIMARY KEY (site_id, dev_slug, source_key)
        );
        /* One short-lived advisory lock per (site, folder name) so two syncs
           cannot both find no project folder and both create one. The row is
           the lock; the writing transaction is committed immediately. */
        CREATE TABLE IF NOT EXISTS media_folder_locks (
            site_id     TEXT NOT NULL,
            folder_name TEXT NOT NULL,
            owner       TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            expires_at  TEXT NOT NULL,
            PRIMARY KEY (site_id, folder_name)
        );
        CREATE TABLE IF NOT EXISTS wix_content_cache (
            dev_slug        TEXT PRIMARY KEY REFERENCES developments(slug) ON DELETE CASCADE,
            source_hash     TEXT NOT NULL,
            content_json    TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS investment_analysis_cache (
            dev_slug        TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            source_hash     TEXT NOT NULL,
            status          TEXT NOT NULL,
            result_json     TEXT,
            error           TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            PRIMARY KEY (dev_slug, source_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_investment_analysis_cache_latest
            ON investment_analysis_cache(dev_slug, updated_at DESC);

        -- Market analytics formerly kept in Qdrant collections
        -- (city_investment_briefs / market_trends_history / listing market_stats).
        -- Payloads are stored verbatim so legacy consumers can switch sources
        -- without reshaping data.
        CREATE TABLE IF NOT EXISTS city_briefs (
            city_name    TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            updated_at   TEXT NOT NULL
        );
        /* How a development is being sold, read from its own documents.
           A fact with provenance, like any other: the class, the evidence it was
           read from and the prompt that read it, so a changed reader is visible
           rather than silently re-interpreting the catalogue. */
        /* Which developer builds a development, and the evidence for it.
           The attribution was recomputed on every `developer_entity.rebuild()`
           and then discarded, so a CV-proven developer never reached the listing
           payload. One row per development, provenance kept, so a wrong link is
           reviewable rather than invisible. */
        CREATE TABLE IF NOT EXISTS development_developer (
            dev_slug      TEXT PRIMARY KEY REFERENCES developments(slug) ON DELETE CASCADE,
            developer_slug TEXT NOT NULL,
            evidence_kind TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            as_of         TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS development_sale_class (
            dev_slug       TEXT PRIMARY KEY REFERENCES developments(slug) ON DELETE CASCADE,
            sale_class     TEXT NOT NULL,
            confidence     TEXT,
            reasoning      TEXT,
            evidence_json  TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            documents_json TEXT NOT NULL,
            as_of          TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );
        /* A developer is an entity derived from `developments.marketer`, not a
           second source of truth. The raw string stays on the development so a
           re-extraction never loses what the document actually said; this table
           is the normalised identity that lets one developer own many listings.

           `slug` is deliberately stable and derived from the name, because it
           becomes a public URL and a relation target. */
        CREATE TABLE IF NOT EXISTS developers (
            slug            TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            /* The identifying words of the name, sorted. Equality here is what
               merges "SIMCA" with "SIMCA Desarrollos" into one developer. */
            normalized_name TEXT NOT NULL,
            aliases_json    TEXT NOT NULL DEFAULT '[]',
            /* Which document first stated this name, and how. A wrong
               attribution must be traceable rather than silently applied. */
            evidence_json   TEXT,
            as_of           TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_developers_normalized
            ON developers(normalized_name);
        /* `developments.marketer` is the evidence; this is the link. A row exists
           only while the development's marketer still normalises to it, so a
           corrected spelling moves the development rather than duplicating the
           developer. */
        /* Whether a development's own source is still sharing it. Separate from
           `lifecycle_state` on purpose: a source going quiet is not an owner
           decision to retire the listing, and the two must never be conflated. */
        CREATE TABLE IF NOT EXISTS development_source_state (
            dev_slug         TEXT PRIMARY KEY REFERENCES developments(slug) ON DELETE CASCADE,
            state            TEXT NOT NULL,
            reason           TEXT,
            as_of            TEXT NOT NULL,
            canonical_source TEXT,
            updated_at       TEXT NOT NULL
        );
        /* A developer CV, read once per prompt version. Kept separate from
           `extracted` because a CV describes the company, not the development,
           and it is evidence for the developer entity rather than a listing fact. */
        CREATE TABLE IF NOT EXISTS developer_cv_reads (
            drive_file_id  TEXT PRIMARY KEY,
            dev_slug       TEXT NOT NULL,
            document_name  TEXT NOT NULL,
            payload_json   TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            read_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_developer_cv_reads_dev
            ON developer_cv_reads(dev_slug);
        /* What a source says about a developer. One row per source, never an
           aggregate: a finding with no single URL cannot be defended. The URL is
           part of the key so a re-run refreshes rather than duplicates, and an
           unpublished finding stays stored and invisible until the owner
           releases it. See docs/developer-reputation-evidence.md. */
        CREATE TABLE IF NOT EXISTS developer_findings (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            developer_slug TEXT NOT NULL REFERENCES developers(slug) ON DELETE CASCADE,
            category      TEXT NOT NULL,
            source_kind   TEXT NOT NULL,
            source_url    TEXT NOT NULL,
            source_title  TEXT NOT NULL,
            observed_at   TEXT NOT NULL,
            summary       TEXT NOT NULL,
            quote         TEXT,
            language      TEXT DEFAULT 'en',
            published     INTEGER NOT NULL DEFAULT 0,
            reviewed_by   TEXT,
            metadata_json TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            UNIQUE(developer_slug, source_url)
        );
        CREATE INDEX IF NOT EXISTS idx_developer_findings_dev
            ON developer_findings(developer_slug, published);
        CREATE TABLE IF NOT EXISTS market_trends (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            city_name     TEXT NOT NULL,
            snapshot_date TEXT,
            timestamp     INTEGER,
            payload_json  TEXT NOT NULL,
            created_at    TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_market_trends_city
            ON market_trends(city_name, timestamp DESC);
        CREATE TABLE IF NOT EXISTS development_market_stats (
            dev_slug        TEXT NOT NULL,
            captured_at     TEXT NOT NULL,
            price_pps       REAL,
            benchmark_pps   REAL,
            benchmark_scope TEXT,
            delta_pct       REAL,
            category        TEXT,
            created_at      TEXT NOT NULL,
            PRIMARY KEY (dev_slug, captured_at)
        );

        -- SOTA market data (2026-10-06). Long-format facts, historised by
        -- construction, chart-friendly: every row carries captured_at.
        CREATE TABLE IF NOT EXISTS unit_types (
            code     TEXT PRIMARY KEY,
            label    TEXT NOT NULL,
            bedrooms INTEGER,
            kind     TEXT NOT NULL DEFAULT 'residential'
        );
        CREATE TABLE IF NOT EXISTS price_observations (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug             TEXT NOT NULL REFERENCES developments(slug),
            unit_type            TEXT NOT NULL,
            currency             TEXT NOT NULL,
            price_per_m2         REAL,
            price_total          REAL,
            size_m2_min          REAL,
            size_m2_max          REAL,
            observed_at          TEXT,
            captured_at          TEXT NOT NULL,
            source_drive_file_id TEXT,
            confidence           TEXT,
            created_at           TEXT NOT NULL,
            UNIQUE(dev_slug, unit_type, source_drive_file_id, captured_at)
        );
        CREATE INDEX IF NOT EXISTS idx_price_obs_dev_type
            ON price_observations(dev_slug, unit_type, captured_at DESC);
        CREATE INDEX IF NOT EXISTS idx_price_obs_captured
            ON price_observations(captured_at);
        -- Price per m² by typology at each approved publication (see
        -- mcp_server/price_history.py). One row per approval, and only when a
        -- typology's price per m² moved in the developer's own currency: a range
        -- that moves with the unit mix, or a drifting exchange rate, is not a
        -- price change.
        CREATE TABLE IF NOT EXISTS listing_price_history (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug               TEXT NOT NULL REFERENCES developments(slug),
            approved_at            TEXT NOT NULL,
            revision_id            INTEGER,
            price_range            TEXT,
            currency               TEXT,
            price_min              REAL,
            price_max              REAL,
            price_min_usd          REAL,
            price_max_usd          REAL,
            exchange_rate          REAL,
            price_per_sqm          TEXT NOT NULL DEFAULT '{}',
            size_m2_min            REAL,
            size_m2_max            REAL,
            change_pct             REAL,
            change_pct_usd         REAL,
            compared_typologies    INTEGER NOT NULL DEFAULT 0,
            suspect_typologies     TEXT NOT NULL DEFAULT '[]',
            source_documents       TEXT NOT NULL DEFAULT '[]',
            -- How the point was obtained: `computed` from transcribed unit
            -- rows, or the legacy model `estimate`. An estimate and its
            -- recomputed sibling share dev_slug/approved_at/revision_id, so
            -- the uniqueness includes the method.
            method                 TEXT NOT NULL DEFAULT 'estimate',
            unit_counts            TEXT,
            -- The stated date of the one price list this point stands for: a
            -- point is dated by its sheet, not by the day it was approved.
            sheet_date             TEXT,
            created_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
            UNIQUE(dev_slug, approved_at, revision_id, method)
        );
        CREATE INDEX IF NOT EXISTS idx_listing_price_dev
            ON listing_price_history(dev_slug, approved_at);
        CREATE TABLE IF NOT EXISTS market_snapshots (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            scope        TEXT NOT NULL,
            scope_key    TEXT NOT NULL,
            unit_type    TEXT NOT NULL,
            currency     TEXT NOT NULL,
            captured_at  TEXT NOT NULL,
            median_pps   REAL,
            mean_pps     REAL,
            min_pps      REAL,
            max_pps      REAL,
            observations INTEGER NOT NULL DEFAULT 0,
            source       TEXT NOT NULL DEFAULT 'computed',
            created_at   TEXT NOT NULL,
            UNIQUE(scope, scope_key, unit_type, currency, captured_at)
        );
        CREATE INDEX IF NOT EXISTS idx_market_snapshots_lookup
            ON market_snapshots(scope, scope_key, unit_type, captured_at DESC);
        CREATE TABLE IF NOT EXISTS metric_definitions (
            metric_key  TEXT PRIMARY KEY,
            label       TEXT NOT NULL,
            unit        TEXT,
            description TEXT
        );
        CREATE TABLE IF NOT EXISTS market_signals (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type          TEXT NOT NULL,
            entity_key           TEXT NOT NULL,
            metric_key           TEXT NOT NULL,
            value_num            REAL,
            value_text           TEXT,
            currency             TEXT,
            observed_at          TEXT,
            captured_at          TEXT NOT NULL,
            source_drive_file_id TEXT,
            meta_json            TEXT,
            created_at           TEXT NOT NULL,
            UNIQUE(entity_type, entity_key, metric_key, captured_at)
        );
        CREATE INDEX IF NOT EXISTS idx_market_signals_entity
            ON market_signals(entity_type, entity_key, metric_key, captured_at DESC);
        CREATE TABLE IF NOT EXISTS model_calls (
            id                INTEGER PRIMARY KEY,
            called_at         TEXT NOT NULL,
            provider          TEXT,
            model             TEXT,
            purpose           TEXT,
            dev_slug          TEXT,
            ref               TEXT,
            prompt_tokens     INTEGER,
            completion_tokens INTEGER,
            list_cost         REAL,
            ok                INTEGER NOT NULL DEFAULT 1,
            error             TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_model_calls_called_at
            ON model_calls(called_at);
        """
    )
    conn.commit()

    # ── Market data migration (2026-10-06) ───────────────────────────────
    # development_market_stats was briefly created with a Qdrant-style payload
    # blob (never written). Replace it with the long, historised shape.
    dm_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(development_market_stats)").fetchall()}
    if dm_cols and "payload_json" in dm_cols:
        conn.execute("DROP TABLE development_market_stats")
        conn.execute(
            """CREATE TABLE development_market_stats (
                dev_slug        TEXT NOT NULL,
                captured_at     TEXT NOT NULL,
                price_pps       REAL,
                benchmark_pps   REAL,
                benchmark_scope TEXT,
                delta_pct       REAL,
                category        TEXT,
                created_at      TEXT NOT NULL,
                PRIMARY KEY (dev_slug, captured_at)
            )"""
        )
    conn.executemany(
        "INSERT OR IGNORE INTO unit_types(code, label, bedrooms, kind) VALUES(?,?,?,?)",
        [
            ("studio", "Studio", 0, "residential"),
            ("1_bed", "1 Bedroom", 1, "residential"),
            ("2_bed", "2 Bedrooms", 2, "residential"),
            ("3_bed", "3 Bedrooms", 3, "residential"),
            ("4_plus", "4+ Bedrooms", 4, "residential"),
            ("penthouse", "Penthouse", None, "residential"),
            ("villa", "Villa", None, "residential"),
            ("general", "General", None, "residential"),
            ("land", "Land / Lot", None, "land"),
            ("commercial", "Commercial", None, "commercial"),
        ],
    )
    conn.executemany(
        """INSERT OR IGNORE INTO metric_definitions
           (metric_key, label, unit, description) VALUES(?,?,?,?)""",
        [
            ("units_available", "Units available", "units",
             "Available unit count from an availability list"),
            ("absorption_pct", "Absorption", "%",
             "Share of released units sold/reserved"),
            ("promo_discount_pct", "Promo discount", "%",
             "Advertised discount vs list price"),
        ],
    )
    conn.execute(
        """CREATE VIEW IF NOT EXISTS current_prices AS
           SELECT * FROM (
               SELECT p.*, ROW_NUMBER() OVER (
                   PARTITION BY dev_slug, unit_type, currency
                   ORDER BY captured_at DESC, id DESC) AS rn
               FROM price_observations p
           ) WHERE rn = 1"""
    )
    conn.execute(
        """CREATE VIEW IF NOT EXISTS current_market_stats AS
           SELECT * FROM (
               SELECT s.*, ROW_NUMBER() OVER (
                   PARTITION BY dev_slug ORDER BY captured_at DESC) AS rn
               FROM development_market_stats s
           ) WHERE rn = 1"""
    )
    conn.execute(
        """CREATE VIEW IF NOT EXISTS current_market_snapshots AS
           SELECT * FROM (
               SELECT s.*, ROW_NUMBER() OVER (
                   PARTITION BY scope, scope_key, unit_type, currency
                   ORDER BY captured_at DESC, id DESC) AS rn
               FROM market_snapshots s
           ) WHERE rn = 1"""
    )
    conn.commit()

    # ── Migrations for existing DBs ──────────────────────────────────────
    scan_state_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(drive_scan_state)").fetchall()}
    if "last_structure_hash" not in scan_state_cols:
        conn.execute(
            "ALTER TABLE drive_scan_state ADD COLUMN last_structure_hash TEXT"
        )
    if "last_structure_plan" not in scan_state_cols:
        conn.execute(
            "ALTER TABLE drive_scan_state ADD COLUMN last_structure_plan TEXT"
        )

    dispute_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(listing_disputes)").fetchall()}
    if dispute_cols and "prose_action" not in dispute_cols:
        conn.execute("ALTER TABLE listing_disputes ADD COLUMN prose_action TEXT")

    # Evidence identity on a settled reading: the source content hash, locator
    # hash, mapping revision and the review input that produced it. A reading is
    # only applicable while its source content and mapping still match, so these
    # are additive on existing DBs; older rows keep NULL and the historical hash.
    reading_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(fact_readings)").fetchall()}
    for column, sql_type in (
        ("source_hash", "TEXT"),
        ("locator_hash", "TEXT"),
        ("mapping_revision", "INTEGER"),
        ("review_input_hash", "TEXT"),
        ("evidence_as_of", "TEXT"),
        ("stale_reason", "TEXT"),
        ("invalidated_at", "TEXT"),
        ("action", "TEXT NOT NULL DEFAULT 'value'"),
    ):
        if reading_cols and column not in reading_cols:
            conn.execute(f"ALTER TABLE fact_readings ADD COLUMN {column} {sql_type}")

    # Append-only evidence (§3a 6.1): the `extracted` current view is annotated
    # with the content hash and extractor version it was produced from, so a
    # candidate can tell whether the row still matches the current document.
    # Additive; a pre-S6 row keeps NULL and is treated as usable.
    extracted_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(extracted)").fetchall()}
    for column in ("document_hash", "extractor_version"):
        if extracted_cols and column not in extracted_cols:
            conn.execute(f"ALTER TABLE extracted ADD COLUMN {column} TEXT")

    # Which review authorized a revision (§3c S8). Additive: an older revision
    # keeps NULL, which reads as "no review recorded", not "approved".
    revision_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(publication_revisions)").fetchall()}
    for column in ("review_input_hash", "review_decision",
                   "review_override_reason", "review_omitted_fields"):
        if revision_cols and column not in revision_cols:
            conn.execute(
                f"ALTER TABLE publication_revisions ADD COLUMN {column} TEXT")

    # The public content a revision was approved with, frozen on the revision.
    # Additive: an older revision keeps NULL, which reads as "content not
    # frozen", not as empty content.
    for column in ("generated_content_json", "generated_content_hash"):
        if revision_cols and column not in revision_cols:
            conn.execute(
                f"ALTER TABLE publication_revisions ADD COLUMN {column} TEXT")

    # Identity/classification pins on the Wix link. An older database has the
    # link but not the pinned values, so a sync would otherwise start deriving
    # them again.
    wix_link_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(wix_links)").fetchall()}
    for column in ("pinned_slug", "pinned_city", "pinned_sale_status",
                   "pinned_currency", "pinned_price_source"):
        if wix_link_cols and column not in wix_link_cols:
            conn.execute(f"ALTER TABLE wix_links ADD COLUMN {column} TEXT")

    # Add callback columns to leads if missing (older DBs lack them).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
    if "callback_requested" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN callback_requested INTEGER DEFAULT 0")
    if "callback_phone" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN callback_phone TEXT")
    if "callback_notes" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN callback_notes TEXT")
    if "preferred_contact" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN preferred_contact TEXT")
    # Phase 3: callback_wants — JSON-encoded list of structured intent options
    # (see leads.WANTS_OPTIONS) so the broker's follow-up is actionable.
    if "callback_wants" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN callback_wants TEXT")

    # Phase 2: delivery_date / delivery_status on developments (recomputed
    # each scan from the raw `delivery` string via normalize.parse_delivery).
    dcols = {r[1] for r in conn.execute("PRAGMA table_info(developments)").fetchall()}
    if "drive_url" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN drive_url TEXT")
    if "drive_folder_id" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN drive_folder_id TEXT")
    if "updated_at" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN updated_at TEXT")
    if "source" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN source TEXT DEFAULT 'basetotal'")
    if "delivery_date" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN delivery_date TEXT")
    if "delivery_status" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN delivery_status TEXT")
    # Google Maps backfill (human-in-the-loop). Coords are stored once here
    # and reused by the lean Webflow sync; never auto-geocoded.
    if "gmaps_lat" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN gmaps_lat REAL")
    if "gmaps_lng" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN gmaps_lng REAL")
    if "gmaps_formatted_address" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN gmaps_formatted_address TEXT")
    if "gmaps_url" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN gmaps_url TEXT")
    if "gmaps_updated_at" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN gmaps_updated_at TEXT")

    # Catalog administration state. Existing rows are deliberately kept public
    # and protected during migration; the audit phase reports suspicious legacy
    # mappings instead of guessing at their identity.
    dcols = {r[1] for r in conn.execute("PRAGMA table_info(developments)").fetchall()}
    if "lifecycle_state" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'active'")
    if "archive_reason" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN archive_reason TEXT")
    if "archived_at" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN archived_at TEXT")
    if "seed_policy" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN seed_policy TEXT NOT NULL DEFAULT 'protected'")
    if "data_state" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN data_state TEXT NOT NULL DEFAULT 'absent'")
    if "canonical_source" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN canonical_source TEXT")

    # Conservatively mark already-crawled records as current. Rows without a
    # completed crawl remain absent and must not be presented as fresh data.
    conn.execute(
        "UPDATE developments SET canonical_source = COALESCE(canonical_source, source), "
        "lifecycle_state = COALESCE(lifecycle_state, 'active'), "
        "seed_policy = COALESCE(seed_policy, 'protected'), "
        "updated_at = COALESCE(updated_at, created_at)"
    )
    conn.execute(
        """UPDATE developments SET data_state = 'current'
           WHERE COALESCE(data_state, 'absent') = 'absent'
             AND EXISTS (SELECT 1 FROM documents x WHERE x.dev_slug = developments.slug)
             AND EXISTS (SELECT 1 FROM crawl_state c
                         WHERE c.dev_slug = developments.slug AND c.status = 'done')"""
    )

    # Transition legacy folder columns into revisioned mapping history. The
    # partial unique index permits one current mapping per development while
    # leaving duplicate folder IDs reportable until cluster cleanup is reviewed.
    conn.execute(
        """INSERT INTO development_drive_mappings
           (dev_slug, folder_id, folder_url, folder_name, mapping_state,
            folder_kind, source, confidence, evidence_json, revision,
            is_current, created_at, updated_at)
           SELECT d.slug, d.drive_folder_id,
                  COALESCE(d.drive_url,
                           'https://drive.google.com/drive/folders/' || d.drive_folder_id),
                  NULL, 'proposed', 'unknown', 'legacy', NULL, NULL, 1,
                  1, d.created_at, d.updated_at
             FROM developments d
            WHERE d.drive_folder_id IS NOT NULL AND d.drive_folder_id != ''
              AND NOT EXISTS (
                    SELECT 1 FROM development_drive_mappings m
                     WHERE m.dev_slug = d.slug AND m.is_current = 1
              )"""
    )
    conn.commit()

    # Phase 2: fresh_tag on documents (construction / showroom for images).
    doccols = {r[1] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
    if "modified_time" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN modified_time TEXT")
    if "drive_name" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN drive_name TEXT")
    if "fresh_tag" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN fresh_tag TEXT")
    # Image captioning: caption + category for gallery images (vision model).
    if "caption" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN caption TEXT")
    if "caption_category" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN caption_category TEXT")
    # Real-estate flag: whether a vision-classified image is actually a
    # property photo (vs. a person, logo, event, document). Non-real-estate
    # images are excluded from the gallery and trigger a fallback to find
    # better ones.
    if "is_real_estate" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN is_real_estate INTEGER DEFAULT 1")
    # Relevance flag from the document-relevance audit: whether a document
    # actually belongs to this development. Values: None (not audited yet),
    # "keep" (belongs), "mismatch" (corporate/portfolio/other-project doc that
    # doesn't belong), "review" (uncertain, needs a human).
    if "relevance" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN relevance TEXT")
    # Operator-selected document categories must survive future scanner runs.
    if "doc_type_override" not in doccols:
        conn.execute("ALTER TABLE documents ADD COLUMN doc_type_override TEXT")
    if "publicly_shareable" not in doccols:
        conn.execute(
            "ALTER TABLE documents ADD COLUMN publicly_shareable INTEGER NOT NULL DEFAULT 1"
        )

    # Phase 3: general column on price_sqm / price_sqm_history for unit
    # types without bedroom labels (e.g. unit codes like A-12, B-11).
    pscols = {r[1] for r in conn.execute("PRAGMA table_info(price_sqm)").fetchall()}
    if "general" not in pscols:
        conn.execute("ALTER TABLE price_sqm ADD COLUMN general REAL")
    pshcols = {r[1] for r in conn.execute("PRAGMA table_info(price_sqm_history)").fetchall()}
    if "general" not in pshcols:
        conn.execute("ALTER TABLE price_sqm_history ADD COLUMN general REAL")
    if "size_m2_min" not in pscols:
        conn.execute("ALTER TABLE price_sqm ADD COLUMN size_m2_min REAL")
    if "size_m2_max" not in pscols:
        conn.execute("ALTER TABLE price_sqm ADD COLUMN size_m2_max REAL")
    if "size_m2_min" not in pshcols:
        conn.execute("ALTER TABLE price_sqm_history ADD COLUMN size_m2_min REAL")
    if "size_m2_max" not in pshcols:
        conn.execute("ALTER TABLE price_sqm_history ADD COLUMN size_m2_max REAL")
    if "type_ranges_json" not in pscols:
        conn.execute("ALTER TABLE price_sqm ADD COLUMN type_ranges_json TEXT")
    if "units_json" not in pscols:
        conn.execute("ALTER TABLE price_sqm ADD COLUMN units_json TEXT")
    if "type_ranges_json" not in pshcols:
        conn.execute(
            "ALTER TABLE price_sqm_history ADD COLUMN type_ranges_json TEXT")
    if "units_json" not in pshcols:
        conn.execute(
            "ALTER TABLE price_sqm_history ADD COLUMN units_json TEXT")
    # Plan §3: a removed document's figures leave the record but history keeps
    # them. `expired_at` marks those rows (set by `remove_document`); readers
    # that serve or aggregate history skip them, nothing deletes them.
    if "expired_at" not in pshcols:
        conn.execute(
            "ALTER TABLE price_sqm_history ADD COLUMN expired_at TEXT")

    # Listing price history: whether a point was computed from transcribed
    # unit rows or estimated by the model. Rows written before this column
    # existed were estimates; the update is idempotent so a re-run leaves
    # computed rows untouched.
    lph_cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(listing_price_history)").fetchall()}
    if "method" not in lph_cols:
        conn.execute("ALTER TABLE listing_price_history ADD COLUMN method TEXT")
    if "unit_counts" not in lph_cols:
        conn.execute("ALTER TABLE listing_price_history ADD COLUMN unit_counts TEXT")
    if "sheet_date" not in lph_cols:
        conn.execute("ALTER TABLE listing_price_history ADD COLUMN sheet_date TEXT")
    conn.execute(
        "UPDATE listing_price_history SET method='estimate' WHERE method IS NULL")
    lph_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='listing_price_history'").fetchone()
    lph_sql = (lph_sql_row[0] if lph_sql_row else "") or ""
    if "revision_id, method" not in lph_sql:
        # An estimate point and its recomputed sibling share dev_slug,
        # approved_at and revision_id, so the old three-column uniqueness must
        # admit the method too. Rebuild only the constraint; every row is
        # copied unchanged and the estimate rows are never rewritten.
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "ALTER TABLE listing_price_history "
                "RENAME TO listing_price_history_old")
            conn.execute(
                """CREATE TABLE listing_price_history (
                    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                    dev_slug               TEXT NOT NULL REFERENCES developments(slug),
                    approved_at            TEXT NOT NULL,
                    revision_id            INTEGER,
                    price_range            TEXT,
                    currency               TEXT,
                    price_min              REAL,
                    price_max              REAL,
                    price_min_usd          REAL,
                    price_max_usd          REAL,
                    exchange_rate          REAL,
                    price_per_sqm          TEXT NOT NULL DEFAULT '{}',
                    size_m2_min            REAL,
                    size_m2_max            REAL,
                    change_pct             REAL,
                    change_pct_usd         REAL,
                    compared_typologies    INTEGER NOT NULL DEFAULT 0,
                    suspect_typologies     TEXT NOT NULL DEFAULT '[]',
                    source_documents       TEXT NOT NULL DEFAULT '[]',
                    method                 TEXT NOT NULL DEFAULT 'estimate',
                    unit_counts            TEXT,
                    sheet_date             TEXT,
                    created_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
                    UNIQUE(dev_slug, approved_at, revision_id, method)
                )"""
            )
            conn.execute(
                """INSERT INTO listing_price_history
                       (id, dev_slug, approved_at, revision_id, price_range,
                        currency, price_min, price_max, price_min_usd,
                        price_max_usd, exchange_rate, price_per_sqm,
                        size_m2_min, size_m2_max, change_pct, change_pct_usd,
                        compared_typologies, suspect_typologies,
                        source_documents, method, unit_counts, sheet_date, created_at)
                   SELECT id, dev_slug, approved_at, revision_id, price_range,
                        currency, price_min, price_max, price_min_usd,
                        price_max_usd, exchange_rate, price_per_sqm,
                        size_m2_min, size_m2_max, change_pct, change_pct_usd,
                        compared_typologies, suspect_typologies,
                        source_documents, method, unit_counts, sheet_date, created_at
                     FROM listing_price_history_old"""
            )
            conn.execute("DROP TABLE listing_price_history_old")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listing_price_dev "
                "ON listing_price_history(dev_slug, approved_at)")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # Operations dashboard job leases are additive so old workers can still
    # read the current projection while the new UI starts recording events.
    jobcols = {r[1] for r in conn.execute("PRAGMA table_info(pipeline_jobs)").fetchall()}
    for column, sql_type in (
        ("worker_id", "TEXT"),
        ("heartbeat_at", "TEXT"),
        ("lease_expires_at", "TEXT"),
        ("idempotency_key", "TEXT"),
        # A delayed retry (provider outage backoff) is claimable only after this
        # instant. NULL means immediately claimable.
        ("available_at", "TEXT"),
    ):
        if column not in jobcols:
            conn.execute(f"ALTER TABLE pipeline_jobs ADD COLUMN {column} {sql_type}")
    statecols = {r[1] for r in conn.execute(
        "PRAGMA table_info(development_pipeline_state)").fetchall()}
    if "publication_action" not in statecols:
        conn.execute(
            "ALTER TABLE development_pipeline_state ADD COLUMN publication_action TEXT"
        )
    if "publication_issue_count" not in statecols:
        # -1 marks existing rows that must be rebuilt before they can be
        # trusted by the quick-win ordering. Zero means unblocked.
        conn.execute(
            "ALTER TABLE development_pipeline_state "
            "ADD COLUMN publication_issue_count INTEGER NOT NULL DEFAULT -1"
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_jobs_publish_listing_active "
        "ON pipeline_jobs(dev_slug, job_type) "
        "WHERE job_type = 'publish_listing' AND status IN ('queued', 'running')"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pipeline_jobs_idempotency "
        "ON pipeline_jobs(idempotency_key, id DESC)"
    )

    # Listing subject identity (S11). What the row is selling — one unit or a
    # development — is listing identity, not configuration: additive nullable
    # columns, one value per row, never a flag or an environment setting.
    # Existing rows are derived once where that is provable; an operator value
    # is never overwritten. Down path: `clear_subject_identity(confirm=True)`
    # (or `UPDATE developments SET subject_kind=NULL, parent_slug=NULL,
    # unit_code=NULL` and, on SQLite >= 3.35, `ALTER TABLE developments DROP
    # COLUMN ...`); every consumer treats NULL as "not classified" and derives.
    for column in SUBJECT_IDENTITY_COLUMNS:
        if column not in dcols:
            conn.execute(f"ALTER TABLE developments ADD COLUMN {column} TEXT")
    backfill_subject_identity(conn=conn)
    conn.commit()


# ── Developments ───────────────────────────────────────────────────────────

# Listing subject identity: what a row is selling, and — for a unit — which one.
SUBJECT_IDENTITY_COLUMNS = ("subject_kind", "parent_slug", "unit_code")
SUBJECT_KINDS = ("development", "unit")

# A unit code is a letter+digit token (`G01`, `102G`). A bare number is not one:
# "Alux 33", "Torre 10" and "Mistq Temple 2" are developments and phases, not
# units, and reading an address or a phase as a unit is how a development would
# end up publishing one home's asking price.
_UNIT_CODE_RE = re.compile(r"^(?:[a-z]{1,3}\d{1,4}|\d{1,4}[a-z]{1,2})$", re.IGNORECASE)


def unit_code_from_slug(slug: str | None) -> tuple[str, str] | None:
    """The `(parent_slug, unit_code)` a slug proves, or None.

    `aak-g01` proves unit `G01` of `aak`; `torre-10` proves nothing (10 is a
    name, not a unit code), and the parent must exist as its own row for the
    relationship to be a fact rather than a guess.
    """
    parts = [part for part in str(slug or "").strip().split("-") if part]
    if len(parts) < 2:
        return None
    code = parts[-1]
    if not _UNIT_CODE_RE.match(code) or not any(ch.isdigit() for ch in code):
        return None
    return "-".join(parts[:-1]), code.upper()


def derive_subject_identity(slug: str | None, *,
                            conn: sqlite3.Connection | None = None) -> dict:
    """What the row provably sells: a unit of an existing parent, else a development.

    Provable means both a unit-code suffix and a parent row that exists. Anything
    else is a development, which is the safe default: a development may publish a
    project price, a misread unit would refuse every price it has.
    """
    derived = unit_code_from_slug(slug)
    if derived:
        parent_slug, unit_code = derived
        connection = conn if conn is not None else get_conn()
        row = connection.execute(
            "SELECT slug FROM developments WHERE slug = ?", (parent_slug,)
        ).fetchone()
        if row:
            return {"subject_kind": "unit", "parent_slug": parent_slug,
                    "unit_code": unit_code}
    return {"subject_kind": "development", "parent_slug": None, "unit_code": None}


def subject_identity(dev: dict | str | None) -> dict:
    """The listing subject of a development row (or slug).

    A stored value wins (it may be an operator's); a row that was never
    classified is derived, so a database that predates the migration still
    answers honestly.
    """
    row = dev if isinstance(dev, dict) else (get_development(dev) if dev else None)
    if not row:
        return {"subject_kind": "development", "parent_slug": None, "unit_code": None}
    kind = str(row.get("subject_kind") or "").strip().casefold()
    if kind in SUBJECT_KINDS:
        return {
            "subject_kind": kind,
            "parent_slug": row.get("parent_slug") or None,
            "unit_code": row.get("unit_code") or None,
        }
    return derive_subject_identity(row.get("slug"))


def set_development_subject(slug: str, *, subject_kind: str,
                            parent_slug: str | None = None,
                            unit_code: str | None = None) -> bool:
    """Record the operator's answer to "what is this listing selling?"."""
    kind = str(subject_kind or "").strip().casefold()
    if kind not in SUBJECT_KINDS:
        raise ValueError(f"unknown subject kind: {subject_kind!r}")
    if kind == "unit":
        if not parent_slug:
            raise ValueError("a unit subject needs its parent development slug")
        if not get_development(parent_slug):
            raise ValueError(f"unknown parent development: {parent_slug}")
    else:
        parent_slug = None
        unit_code = None
    unit_code = (unit_code or "").strip().upper() or None
    if kind == "unit" and not unit_code:
        # The slug usually states the code (`aak-g01` → G01); use it when it
        # belongs to the parent the operator named.
        derived = unit_code_from_slug(slug)
        if derived and derived[0] == parent_slug:
            unit_code = derived[1]
    cur = get_conn().execute(
        "UPDATE developments SET subject_kind = ?, parent_slug = ?, unit_code = ?, "
        "updated_at = ? WHERE slug = ?",
        (kind, parent_slug or None, unit_code, _now(), slug),
    )
    get_conn().commit()
    return cur.rowcount > 0


def backfill_subject_identity(*, conn: sqlite3.Connection | None = None) -> int:
    """Derive the subject identity of rows that have never been classified.

    Only NULL rows are written, so a stored (possibly operator) value is never
    replaced. Idempotent: a second run finds nothing to do.
    """
    connection = conn if conn is not None else get_conn()
    try:
        rows = connection.execute(
            "SELECT slug, name FROM developments WHERE subject_kind IS NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    updated = 0
    for row in rows:
        slug = row[0]
        derived = derive_subject_identity(slug, conn=connection)
        cur = connection.execute(
            "UPDATE developments SET subject_kind = ?, parent_slug = ?, unit_code = ? "
            "WHERE slug = ? AND subject_kind IS NULL",
            (derived["subject_kind"], derived["parent_slug"],
             derived["unit_code"], slug),
        )
        updated += cur.rowcount
    if conn is None:
        connection.commit()
    return updated


def subject_identity_census(*, conn: sqlite3.Connection | None = None) -> dict:
    """Verify the subject migration: counts, and what does not line up.

    Read-only. `units_without_parent` and `units_without_code` must be zero; a
    `code_without_unit` row is a slug that looks like a unit but has no parent
    row, which is reported (not guessed) so an operator can decide.
    """
    connection = conn if conn is not None else get_conn()
    rows = [dict(row) for row in connection.execute(
        "SELECT slug, name, subject_kind, parent_slug, unit_code FROM developments"
    ).fetchall()]
    counts = {kind: 0 for kind in SUBJECT_KINDS}
    counts["unclassified"] = 0
    units_without_parent: list[str] = []
    units_without_code: list[str] = []
    code_without_unit: list[str] = []
    for row in rows:
        kind = str(row.get("subject_kind") or "").strip().casefold()
        if kind not in SUBJECT_KINDS:
            counts["unclassified"] += 1
        else:
            counts[kind] += 1
        if kind == "unit" and not row.get("parent_slug"):
            units_without_parent.append(row["slug"])
        if kind == "unit" and not row.get("unit_code"):
            units_without_code.append(row["slug"])
        if kind != "unit" and unit_code_from_slug(row["slug"]):
            code_without_unit.append(row["slug"])
    return {
        "total": len(rows),
        "counts": counts,
        "units_without_parent": units_without_parent,
        "units_without_code": units_without_code,
        "code_without_unit": code_without_unit,
    }


def clear_subject_identity(*, confirm: bool = False) -> int:
    """Down path for the subject migration: unclassify every row.

    The columns stay (they are additive and nullable); only the derived values
    are removed, so readers fall back to derivation and an older build ignores
    them entirely. Refuses unless `confirm=True`.
    """
    if not confirm:
        raise ValueError("clear_subject_identity rewrites identity; pass confirm=True")
    cur = get_conn().execute(
        "UPDATE developments SET subject_kind = NULL, parent_slug = NULL, "
        "unit_code = NULL"
    )
    get_conn().commit()
    return cur.rowcount


def upsert_development(dev: dict) -> None:
    """Deprecated compatibility entry point that cannot overwrite canonicals.

    Source reconciliation must use :mod:`source_service`; this legacy helper
    now inserts a protected candidate and ignores existing canonical rows.
    """
    if get_development(dev["slug"]):
        return
    insert_development(
        dev, lifecycle_state="candidate", seed_policy="protected",
        canonical_source=dev.get("source", "legacy"),
    )


def get_development(slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM developments WHERE slug = ?", (slug,)
    ).fetchone()
    return dict(row) if row else None


def get_development_by_name(name: str, *, include_inactive: bool = True) -> dict | None:
    """Match by exact name, case-insensitive, then by slug.

    Administrative callers keep the legacy inclusive behavior explicitly;
    public callers should pass ``include_inactive=False`` or use the active
    helper below.
    """
    conn = get_conn()
    lifecycle_clause = "" if include_inactive else " AND lifecycle_state = 'active'"
    row = conn.execute(
        f"SELECT * FROM developments WHERE lower(name) = lower(?)"
        f"{lifecycle_clause}", (name,)
    ).fetchone()
    if row:
        return dict(row)
    row = conn.execute(
        f"SELECT * FROM developments WHERE slug = ?{lifecycle_clause}",
        (slugify(name),),
    ).fetchone()
    return dict(row) if row else None


def get_active_development(slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM developments WHERE slug = ? AND lifecycle_state = 'active'",
        (slug,),
    ).fetchone()
    return dict(row) if row else None


def get_public_development(slug: str) -> dict | None:
    """Resolve only a development eligible for public MCP/landing output."""
    return get_active_development(slug)


def get_active_development_by_name(name: str) -> dict | None:
    return get_development_by_name(name, include_inactive=False)


def insert_development(dev: dict, *, lifecycle_state: str = "candidate",
                       seed_policy: str = "protected",
                       canonical_source: str | None = None) -> bool:
    """Insert a development without mutating an existing canonical row."""
    conn = get_conn()
    now = _now()
    cur = conn.execute(
        """INSERT OR IGNORE INTO developments
           (slug, name, location, property_type, delivery, zone, marketer,
            drive_url, drive_folder_id, summary, price_range, unit_configs,
            status, last_verified, source, lifecycle_state, seed_policy,
            canonical_source, data_state, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            dev["slug"], dev["name"], dev.get("location"), dev.get("property_type"),
            dev.get("delivery"), dev.get("zone"), dev.get("marketer"),
            dev.get("drive_url"), dev.get("drive_folder_id"), dev.get("summary"),
            dev.get("price_range"), dev.get("unit_configs"), dev.get("status"),
            dev.get("last_verified"), dev.get("source", canonical_source or "manual"),
            lifecycle_state, seed_policy, canonical_source or dev.get("source"),
            dev.get("data_state", "absent"), now, now,
        ),
    )
    conn.commit()
    return cur.rowcount > 0


_CANONICAL_DEVELOPMENT_FIELDS = {
    "name", "location", "property_type", "delivery", "zone", "marketer",
    "summary", "price_range", "unit_configs", "status", "last_verified",
    # Listing subject identity (S11): identity a source may state, and an
    # operator may correct. Use `set_development_subject` to validate it.
    "subject_kind", "parent_slug", "unit_code",
    "delivery_date", "delivery_status", "gmaps_lat", "gmaps_lng",
    "gmaps_formatted_address", "gmaps_url", "gmaps_updated_at", "canonical_source",
    "data_state", "archive_reason", "archived_at", "lifecycle_state",
    "seed_policy",
}


def update_development_fields(slug: str, fields: dict,
                              *, allow_empty: bool = True) -> bool:
    """Update explicitly approved canonical fields.

    Source reconciliation should use ``allow_empty=False``. Management and
    reviewed edits may intentionally write nulls through this narrow helper.
    """
    updates = {k: v for k, v in fields.items() if k in _CANONICAL_DEVELOPMENT_FIELDS}
    if not allow_empty:
        updates = {k: v for k, v in updates.items() if v not in (None, "", [], {})}
    if not updates:
        return False
    updates["updated_at"] = _now()
    sets = ", ".join(f"{key} = ?" for key in updates)
    values = [updates[key] for key in updates]
    values.append(slug)
    cur = get_conn().execute(
        f"UPDATE developments SET {sets} WHERE slug = ?", values
    )
    get_conn().commit()
    return cur.rowcount > 0


def set_development_developer(dev_slug: str, *, developer_slug: str,
                              evidence_kind: str, evidence: dict | None = None,
                              as_of: str | None = None) -> dict:
    """Record which developer builds a development, with its provenance.

    Separate from `developers` on purpose: the entity is who the company is, this
    is which building it built. The attribution used to be recomputed by
    `developer_entity.rebuild()` and then dropped on the floor, so a developer
    proven from a CV never reached the listing payload that consumers read.
    """
    if not db_development_exists(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    if not evidence_kind:
        raise ValueError("evidence kind is required")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO development_developer
               (dev_slug, developer_slug, evidence_kind, evidence_json, as_of, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 developer_slug=excluded.developer_slug,
                 evidence_kind=excluded.evidence_kind,
                 evidence_json=excluded.evidence_json,
                 as_of=excluded.as_of, updated_at=excluded.updated_at""",
            (dev_slug, developer_slug, evidence_kind,
             json.dumps(evidence or {}, sort_keys=True, ensure_ascii=False),
             as_of or now, now),
        )
        row = conn.execute(
            "SELECT * FROM development_developer WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
    return dict(row)


def get_development_developer(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM development_developer WHERE dev_slug=?", (dev_slug,)
    ).fetchone()
    return dict(row) if row else None


def list_development_developers() -> list[dict]:
    rows = get_conn().execute("SELECT * FROM development_developer").fetchall()
    return [dict(row) for row in rows]


def clear_development_developer(dev_slug: str) -> bool:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM development_developer WHERE dev_slug=?", (dev_slug,))
    return cur.rowcount > 0


def upsert_developer_entity(*, key: str, slug: str, name: str, evidence: dict | None = None) -> dict:
    """Create or refresh one developer derived from a document.

    Keyed on the identifying words of the name, so a re-extraction that changes
    the spelling ("SIMCA" -> "SIMCA Desarrollos") updates the same entity instead
    of creating a second one. The first non-empty evidence is kept: it records
    which document first established the attribution.
    """
    if not key or not slug or not name:
        raise ValueError("a developer needs a key, a slug and a name")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO developers (slug, name, normalized_name, aliases_json, evidence_json, as_of, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(slug) DO UPDATE SET
                 name=excluded.name, normalized_name=excluded.normalized_name,
                 updated_at=excluded.updated_at""",
            (slug, name, key, json.dumps([], sort_keys=True),
             json.dumps(evidence, sort_keys=True) if evidence else None, now, now, now),
        )
    return get_developer(slug) or {}


def get_developer(slug: str) -> dict | None:
    row = get_conn().execute("SELECT * FROM developers WHERE slug=?", (slug,)).fetchone()
    if not row:
        return None
    result = dict(row)
    result["aliases"] = _decode_json(result.pop("aliases_json", None)) or []
    result["evidence"] = _decode_json(result.pop("evidence_json", None)) or {}
    return result


def delete_developers(slugs: list[str]) -> int:
    """Delete developer rows by slug. Findings and CV reads cascade with them."""
    if not slugs:
        return 0
    removed = 0
    with transaction() as conn:
        for slug in slugs:
            cur = conn.execute("DELETE FROM developers WHERE slug=?", (str(slug),))
            removed += cur.rowcount
    return removed


def fold_developer_entities(folds: list[dict]) -> int:
    """Point duplicate developer rows at the entity that keeps their key.

    The row is merged into the canonical one, not dropped: a fold moves any
    development link onto the surviving entity before deleting the duplicate.
    Assuming nothing referenced it was true before developer links existed and is
    false now — folding without this left 9 developments pointing at a developer
    slug that no longer existed, so their listings silently lost the developer.
    """
    if not folds:
        return 0
    folded = 0
    now = _now()
    with transaction() as conn:
        for fold in folds:
            duplicate = str(fold.get("duplicate") or "")
            keep_slug = str(fold.get("keep") or "")
            if not duplicate or not keep_slug or duplicate == keep_slug:
                continue
            keep = conn.execute("SELECT aliases_json FROM developers WHERE slug=?",
                                (keep_slug,)).fetchone()
            if not keep:
                continue
            aliases = _decode_json(keep["aliases_json"]) or []
            for name in fold.get("names") or []:
                if name and name not in aliases:
                    aliases.append(name)
            conn.execute("UPDATE developers SET aliases_json=?, updated_at=? WHERE slug=?",
                         (json.dumps(sorted(aliases), sort_keys=True), now, keep_slug))
            # Re-point before deleting, so a fold never orphans a development.
            conn.execute(
                """UPDATE OR REPLACE development_developer
                      SET developer_slug=?, updated_at=?
                    WHERE developer_slug=?""",
                (keep_slug, now, duplicate),
            )
            conn.execute("DELETE FROM developers WHERE slug=?", (duplicate,))
            folded += 1
    return folded


def get_developer_by_key(key: str) -> dict | None:
    row = get_conn().execute(
        "SELECT slug FROM developers WHERE normalized_name=?", (key,)
    ).fetchone()
    return get_developer(row["slug"]) if row else None


def list_developers() -> list[dict]:
    rows = get_conn().execute("SELECT * FROM developers ORDER BY name COLLATE NOCASE").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["aliases"] = _decode_json(item.pop("aliases_json", None)) or []
        item["evidence"] = _decode_json(item.pop("evidence_json", None)) or {}
        result.append(item)
    return result


def get_development_sale_class(slug: str) -> dict | None:
    """The document-read sale class for a development, or None if never read."""
    row = get_conn().execute(
        "SELECT * FROM development_sale_class WHERE dev_slug=?", (slug,)
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["evidence"] = _decode_json(result.pop("evidence_json", None)) or []
    result["documents"] = _decode_json(result.pop("documents_json", None)) or []
    return result


def save_development_sale_class(slug: str, *, sale_class: str, confidence: str | None,
                                reasoning: str | None, evidence: list | dict | None,
                                prompt_version: str, documents: list | None = None,
                                as_of: str | None = None) -> dict:
    """Record what the documents said. Re-running replaces the verdict and its date."""
    if not sale_class:
        raise ValueError("sale_class is required")
    if not db_development_exists(slug):
        raise ValueError(f"unknown development: {slug}")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO development_sale_class
               (dev_slug, sale_class, confidence, reasoning, evidence_json,
                prompt_version, documents_json, as_of, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 sale_class=excluded.sale_class, confidence=excluded.confidence,
                 reasoning=excluded.reasoning, evidence_json=excluded.evidence_json,
                 prompt_version=excluded.prompt_version,
                 documents_json=excluded.documents_json,
                 as_of=excluded.as_of, updated_at=excluded.updated_at""",
            (slug, sale_class, confidence, reasoning,
             json.dumps(evidence, sort_keys=True) if evidence is not None else "[]",
             prompt_version, json.dumps(documents or [], sort_keys=True),
             as_of or now, now),
        )
    return get_development_sale_class(slug) or {}


def get_development_fact_overrides(slug: str) -> dict:
    """Return explicit operator/owner fact overrides with their provenance."""
    rows = get_conn().execute(
        """SELECT field_name, value_json, source_label, source_quote, actor,
                  created_at, updated_at
           FROM development_fact_overrides WHERE dev_slug=?""",
        (slug,),
    ).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        try:
            item["value"] = json.loads(item.pop("value_json"))
        except (TypeError, ValueError):
            item["value"] = None
        result[item.pop("field_name")] = item
    return result


def save_development_fact_overrides(dev_slug: str, facts: dict, *,
                                    source_label: str, source_quote: str,
                                    actor: str | None = None) -> dict:
    """Persist explicitly reviewed source facts, preserving their provenance."""
    if not dev_slug or not get_development(dev_slug):
        raise ValueError("development does not exist")
    if not isinstance(facts, dict) or not facts:
        raise ValueError("at least one fact override is required")
    if not str(source_label or "").strip() or not str(source_quote or "").strip():
        raise ValueError("source label and exact source quote are required")
    allowed = {
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "bedrooms_min", "bedrooms_max", "bathrooms", "garage_spaces",
        "aliases",
    }
    unknown = set(facts) - allowed
    if unknown:
        raise ValueError(f"unsupported fact override(s): {', '.join(sorted(unknown))}")
    now = _now()
    with transaction() as conn:
        for field_name, value in facts.items():
            conn.execute(
                """INSERT INTO development_fact_overrides
                   (dev_slug, field_name, value_json, source_label, source_quote,
                    actor, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(dev_slug, field_name) DO UPDATE SET
                     value_json=excluded.value_json,
                     source_label=excluded.source_label,
                     source_quote=excluded.source_quote,
                     actor=excluded.actor,
                     updated_at=excluded.updated_at""",
                (dev_slug, field_name, json.dumps(value, ensure_ascii=False),
                 str(source_label).strip(), str(source_quote).strip(), actor, now, now),
            )
    return get_development_fact_overrides(dev_slug)


def get_development_place_assignments(slug: str) -> dict:
    """Return the stored canonical geography for one development.

    Keyed by `place_type` (city/community/neighbourhood/street), with the raw
    value, the resolved place, the resolver method and the vocabulary version.
    """
    rows = get_conn().execute(
        """SELECT place_type, raw_value, place_id, status, method, reason,
                  vocabulary_version, evidence_json, as_of
           FROM development_place_assignments WHERE dev_slug=?""",
        (slug,),
    ).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        item["evidence"] = _decode_json(item.pop("evidence_json", None)) or {}
        result[item.pop("place_type")] = item
    return result


def save_development_place_assignments(slug: str, assignments: dict) -> dict:
    """Store the canonical geography computed by `places.geography`.

    `assignments` is keyed by place type and carries `raw_value`, `place_id`,
    `status`, `method`, `reason` and `evidence`. The caller owns resolution;
    this only persists it, so the same vocabulary version always maps to the
    same stored answer.
    """
    if not slug or not get_development(slug):
        raise ValueError("development does not exist")
    if not isinstance(assignments, dict) or not assignments:
        raise ValueError("at least one place assignment is required")
    allowed = {"city", "community", "neighbourhood", "street"}
    unknown = set(assignments) - allowed
    if unknown:
        raise ValueError(f"unsupported place type(s): {', '.join(sorted(unknown))}")
    now = _now()
    with transaction() as conn:
        for place_type, item in assignments.items():
            if not isinstance(item, dict):
                raise ValueError(f"place assignment {place_type!r} must be a mapping")
            if not str(item.get("vocabulary_version") or "").strip():
                raise ValueError("a place assignment needs its vocabulary version")
            if not str(item.get("status") or "").strip():
                raise ValueError("a place assignment needs a status")
            conn.execute(
                """INSERT INTO development_place_assignments
                   (dev_slug, place_type, raw_value, place_id, status, method,
                    reason, vocabulary_version, evidence_json, as_of)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(dev_slug, place_type) DO UPDATE SET
                     raw_value=excluded.raw_value,
                     place_id=excluded.place_id,
                     status=excluded.status,
                     method=excluded.method,
                     reason=excluded.reason,
                     vocabulary_version=excluded.vocabulary_version,
                     evidence_json=excluded.evidence_json,
                     as_of=excluded.as_of""",
                (slug, place_type, item.get("raw_value"), item.get("place_id"),
                 str(item["status"]), item.get("method"), item.get("reason"),
                 str(item["vocabulary_version"]),
                 json.dumps(item.get("evidence") or {}, ensure_ascii=False, sort_keys=True),
                 item.get("as_of") or now),
            )
    return get_development_place_assignments(slug)


def save_listing_review_decision(record: dict) -> dict:
    """Store one validated listing review decision, idempotently.

    The key is (development, input fingerprint, review version). Re-saving the
    same decision returns the stored row; a different decision for the same key
    is a programming error, not a new adjudication.
    """
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = _save_listing_review_decision(conn, record)
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise


def _save_listing_review_decision(conn: sqlite3.Connection, record: dict) -> dict:
    """Insert one decision on an already-open write transaction (no commit)."""
    dev_slug = str(record.get("dev_slug") or "")
    if not dev_slug or not get_development(dev_slug):
        raise ValueError("development does not exist")
    input_hash = str(record.get("input_hash") or "")
    review_version = str(record.get("review_version") or "")
    decision = str(record.get("decision") or "")
    if not input_hash or not review_version or not decision:
        raise ValueError("a review decision needs dev_slug, input_hash, review_version and decision")
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("a review decision needs its validated payload")
    now = record.get("created_at") or _now()
    conn.execute(
        """INSERT INTO listing_review_decisions
           (dev_slug, input_hash, review_version, decision, payload_json,
            model, created_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(dev_slug, input_hash, review_version) DO NOTHING""",
        (dev_slug, input_hash, review_version, decision,
         json.dumps(payload, ensure_ascii=False, sort_keys=True),
         record.get("model"), now),
    )
    row = conn.execute(
        """SELECT * FROM listing_review_decisions
            WHERE dev_slug=? AND input_hash=? AND review_version=?""",
        (dev_slug, input_hash, review_version),
    ).fetchone()
    if row:
        stored_payload = _decode_json(row["payload_json"]) or {}
        if (row["decision"] != decision
                or _canonical_json(stored_payload) != _canonical_json(payload)):
            raise ReviewConflict(
                "a different review payload already exists for this review input")
    return _review_row(row) if row else {}


def commit_review(record: dict, readings: list[dict], *,
                  source_documents: dict | None = None,
                  expected_input_hash: str | None = None,
                  authorized_input_hash=None) -> dict:
    """Persist one review decision and its readings as one atomic candidate.

    The commit is the boundary: it validates the whole proposed fact set before
    any write, requires every review reading to be bound to the exact reviewed
    snapshot, and rejects a competing payload for the same review input instead
    of letting the last writer win. Any error rolls back decision and readings
    together, so a replay can repair missing writes without a model call.

    `source_documents` is `{document_id: {"md5": ...}}` for the reviewed packet;
    when supplied, every review reading's `source_id`/`source_hash` must match
    it. When omitted (the legacy `save_review_with_readings` alias), the review
    reading's own source hash is still checked against the current document.

    A decision that carries corrections authorizes the candidate those
    corrections produce, not the pre-correction one. Pass both
    `expected_input_hash` (the review input the decision was made under) and
    `authorized_input_hash` (a callable measuring the candidate's input hash)
    and this transaction:

    1. rebuilds the candidate before writing and requires it to still hash to
       `expected_input_hash`, so a candidate that moved after the review is
       never authorized by it;
    2. writes the readings, then measures the corrected candidate and stores the
       decision under that hash, recording `review_input_hash` (the reviewed
       candidate) and `authorized_input_hash` (the corrected one) in its payload.

    The callable runs inside the transaction, on the same connection, so it
    reads the readings this commit just wrote. It must use the same candidate
    and packet builders the publication boundary uses; it is not a second
    resolution path.
    """
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        stored = _commit_review(
            conn, record, readings or [],
            source_documents=source_documents,
            expected_input_hash=expected_input_hash,
            authorized_input_hash=authorized_input_hash,
        )
        conn.commit()
        return stored
    except Exception:
        conn.rollback()
        raise


def save_review_with_readings(record: dict, readings: list[dict]) -> dict:
    """Thin alias for `commit_review` (no reviewed snapshot available)."""
    return commit_review(record, readings)


def _commit_review(conn: sqlite3.Connection, record: dict, readings: list[dict], *,
                   source_documents: dict | None = None,
                   expected_input_hash: str | None = None,
                   authorized_input_hash=None) -> dict:
    """Validate and write one review candidate on an open transaction."""
    from . import facts  # local: the module is pure and this stays cheap

    dev_slug = str(record.get("dev_slug") or "")
    if not dev_slug or not get_development(dev_slug):
        raise ValueError("development does not exist")
    input_hash = str(record.get("input_hash") or "")
    review_version = str(record.get("review_version") or "")
    decision = str(record.get("decision") or "")
    payload = record.get("payload")
    if not input_hash or not review_version or not decision:
        raise ValueError(
            "a review commit needs dev_slug, input_hash, review_version and decision")
    if not isinstance(payload, dict):
        raise ValueError("a review commit needs its validated payload")

    expected = str(expected_input_hash or "")
    measure = authorized_input_hash
    if bool(expected) != callable(measure):
        raise ValueError(
            "authorizing the corrected candidate needs both the expected review "
            "input hash and a callable that measures the corrected one")

    # A competing candidate for the same (dev_slug, input_hash, review_version)
    # is refused, not merged: the stored payload is the reviewed one.
    existing = conn.execute(
        """SELECT * FROM listing_review_decisions
            WHERE dev_slug=? AND input_hash=? AND review_version=?""",
        (dev_slug, input_hash, review_version),
    ).fetchone()
    if existing is not None:
        stored_payload = _decode_json(existing["payload_json"]) or {}
        if (existing["decision"] != decision
                or _canonical_json(stored_payload) != _canonical_json(payload)):
            raise ReviewConflict(
                "a different review payload already exists for this review input")

    # The decision was made about one candidate. If that candidate is no longer
    # the current one, the corrections it asks for do not describe the candidate
    # a removal or a re-extraction produced, so the commit authorizes nothing.
    if expected:
        current = str(measure() or "")
        if current != expected:
            raise ReviewConflict(
                "the reviewed candidate changed before its corrections could be "
                "committed; review it again")

    snapshot = source_documents if isinstance(source_documents, dict) else None
    for reading in readings:
        if str(reading.get("method") or "review") != "review":
            continue
        if str(reading.get("review_input_hash") or "") != input_hash:
            raise ValueError(
                "a review reading must carry the review input hash it was made under")
        if snapshot is not None:
            source_id = str(reading.get("source_id") or "")
            source_hash = str(reading.get("source_hash") or "")
            entry = snapshot.get(source_id)
            if not isinstance(entry, dict) or str(entry.get("md5") or "") != source_hash:
                raise ValueError(
                    "a review reading does not match the reviewed source snapshot")

    candidate = record.get("resolved_values")
    if not isinstance(candidate, dict):
        candidate = _candidate_resolved_values(conn, dev_slug, readings, record)
    errors = facts.validate_resolved_set(candidate)
    if errors:
        raise ValueError(
            "the resolved fact set is not valid: " + "; ".join(errors))
    _require_fact_reading_action_column(conn, readings)

    pending = {
        (str(reading.get("field_name") or ""), str(reading.get("scope") or "development"))
        for reading in readings if reading.get("field_name")
    }
    # Readings first: the corrected candidate can only be measured from them.
    for reading in readings:
        _save_fact_reading(conn, reading, pending_bounds=pending)
    if measure is None:
        return _save_listing_review_decision(conn, record)

    authorized = str(measure() or "")
    if not authorized:
        raise ValueError("the corrected candidate has no review input hash")
    if authorized == input_hash:
        # The corrections do not change what a review compares: one identity.
        return _save_listing_review_decision(conn, record)
    corrected_record = {
        **record,
        "input_hash": authorized,
        "payload": {
            **payload,
            "review_input_hash": input_hash,
            "authorized_input_hash": authorized,
        },
    }
    try:
        return _save_listing_review_decision(conn, corrected_record)
    except ReviewConflict:
        # A different review payload for the same corrected candidate is never
        # merged or overwritten. If the stored decision is already an approval
        # of that exact candidate, the candidate this review produced is the
        # one it authorizes; reuse it (the readings written above stay, since
        # they are what produced the authorized candidate). Anything else is a
        # real conflict.
        existing = conn.execute(
            """SELECT * FROM listing_review_decisions
                WHERE dev_slug=? AND input_hash=? AND review_version=?""",
            (dev_slug, authorized, review_version),
        ).fetchone()
        if existing is not None:
            existing_payload = _decode_json(existing["payload_json"]) or {}
            existing_authorized = str(
                existing_payload.get("authorized_input_hash")
                or existing["input_hash"] or "")
            if (str(existing["decision"] or "") in {"approve", "approve_with_omissions"}
                    and existing_authorized == authorized):
                reused = _review_row(existing)
                reused["reused"] = True
                return reused
        raise


def _candidate_resolved_values(conn: sqlite3.Connection, dev_slug: str,
                               readings: list[dict], record: dict) -> dict:
    """The values a commit would resolve to: current readings + overrides + proposals.

    The current view is what the catalogue already believes for this development
    (active development-scope readings plus operator overrides); the proposed
    readings are overlaid on it. Validation of the whole set is what catches a
    new minimum that would invert a legacy maximum, before any write.
    """
    from . import facts

    values: dict = {}
    rows = conn.execute(
        """SELECT field_name, scope, value_json FROM fact_readings
            WHERE dev_slug=? AND status='active'""",
        (dev_slug,),
    ).fetchall()
    for row in rows:
        field = str(row["field_name"] or "")
        if field not in facts.RESOLVED_FIELDS:
            continue
        if str(row["scope"] or "development") != "development":
            continue
        values[field] = _decode_json(row["value_json"])
    for field, override in (get_development_fact_overrides(dev_slug) or {}).items():
        if isinstance(override, dict) and override.get("value") is not None:
            values[field] = override["value"]
    for reading in readings:
        field = str(reading.get("field_name") or "")
        if field:
            values[field] = reading.get("value")
    return values


def _canonical_json(value) -> str:
    """Canonical JSON for comparing a proposed review payload with the stored one."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _review_row(row) -> dict:
    item = dict(row)
    item["payload"] = _decode_json(item.pop("payload_json", None)) or {}
    return item


def get_listing_review_decision(dev_slug: str, input_hash: str | None = None,
                                review_version: str | None = None) -> dict | None:
    """Return one stored review decision: by fingerprint, or the latest."""
    sql = "SELECT * FROM listing_review_decisions WHERE dev_slug=?"
    params: list = [dev_slug]
    if input_hash:
        sql += " AND input_hash=?"
        params.append(input_hash)
    if review_version:
        sql += " AND review_version=?"
        params.append(review_version)
    sql += " ORDER BY created_at DESC, id DESC LIMIT 1"
    row = get_conn().execute(sql, tuple(params)).fetchone()
    return _review_row(row) if row else None


def get_listing_review_decision_by_id(decision_id: int) -> dict | None:
    """Return one stored review decision by its row id."""
    row = get_conn().execute(
        "SELECT * FROM listing_review_decisions WHERE id=?",
        (int(decision_id),),
    ).fetchone()
    return _review_row(row) if row else None


def list_listing_review_decisions(*, limit: int = 500) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM listing_review_decisions
            ORDER BY created_at DESC, id DESC LIMIT ?""",
        (int(limit),),
    ).fetchall()
    return [_review_row(row) for row in rows]


def _listing_dispute_row(row) -> dict:
    if not row:
        return None
    item = dict(row)
    item["supported_value"] = _decode_json(item.pop("supported_value_json", None))
    item["evidence"] = _decode_json(item.pop("evidence_json", None)) or {}
    return item


def record_listing_dispute(record: dict, *, count_attempt: bool = True) -> dict:
    """Upsert one durable dispute and increment its adjudication attempt count.

    `count_attempt=False` records the outcome of an adjudication that already
    counted its attempt (or a terminal status written after it), so writing a
    verdict does not consume the budget a second time.
    """
    now = record.get("updated_at") or _now()
    columns = (
        "dev_slug", "fingerprint", "field", "block", "claim", "status",
        "outcome", "supported_value_json", "quote", "evidence_json", "reason",
        "prose_action", "input_hash", "source_manifest_hash",
    )
    values = [record.get(key) for key in columns]
    values[columns.index("supported_value_json")] = (
        json.dumps(record["supported_value"], ensure_ascii=False, sort_keys=True)
        if record.get("supported_value") is not None else None
    )
    values[columns.index("evidence_json")] = (
        json.dumps(record.get("evidence") or {}, ensure_ascii=False, sort_keys=True)
    )
    with transaction() as conn:
        conn.execute(
            f"""INSERT INTO listing_disputes
                ({",".join(columns)}, attempts, created_at, updated_at)
                VALUES ({",".join("?" for _ in columns)},1,?,?)
                ON CONFLICT(dev_slug,fingerprint) DO UPDATE SET
                {", ".join(f"{key}=excluded.{key}" for key in columns
                           if key not in ("dev_slug", "fingerprint"))},
                attempts=CASE
                    WHEN listing_disputes.source_manifest_hash
                         IS NOT excluded.source_manifest_hash THEN 1
                    WHEN ? THEN listing_disputes.attempts+1
                    ELSE listing_disputes.attempts END,
                updated_at=excluded.updated_at""",
            (*values, record.get("created_at") or now, now, 1 if count_attempt else 0),
        )
        row = conn.execute(
            "SELECT * FROM listing_disputes WHERE dev_slug=? AND fingerprint=?",
            (record["dev_slug"], record["fingerprint"]),
        ).fetchone()
    return _listing_dispute_row(row)


def get_listing_dispute(dev_slug: str, fingerprint: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM listing_disputes WHERE dev_slug=? AND fingerprint=?
            ORDER BY updated_at DESC, id DESC LIMIT 1""",
        (dev_slug, fingerprint),
    ).fetchone()
    return _listing_dispute_row(row)


def list_listing_disputes(dev_slug: str, *, statuses=None) -> list[dict]:
    sql, params = "SELECT * FROM listing_disputes WHERE dev_slug=?", [dev_slug]
    if statuses:
        statuses = list(statuses)
        sql += f" AND status IN ({','.join('?' for _ in statuses)})"
        params.extend(statuses)
    sql += " ORDER BY created_at DESC, id DESC"
    return [_listing_dispute_row(row) for row in get_conn().execute(sql, params)]


def get_corrected_dispute(dev_slug: str, field: str,
                          source_manifest_hash: str) -> dict | None:
    """The latest evidence-backed correction of a structured field, if current.

    A correction applies only while the documents and mapping are the ones it
    was adjudicated against; a changed manifest returns None and reopens it.
    """
    if not source_manifest_hash:
        return None
    row = get_conn().execute(
        """SELECT * FROM listing_disputes
            WHERE dev_slug=? AND field=? AND status IN ('corrected','scope_split')
              AND source_manifest_hash=?
            ORDER BY updated_at DESC, id DESC LIMIT 1""",
        (dev_slug, field, source_manifest_hash),
    ).fetchone()
    return _listing_dispute_row(row)


def open_listing_dispute(dev_slug: str) -> dict | None:
    """A dispute that blocks delivery.

    `needs_evidence` and `resolved_unknown` mean the evidence cannot establish
    the fact: the field is withheld from the listing (published as N/A / N/D),
    never a reason to block the listing. `refused` and `unresolved` still block
    (identity and hard-gate fields keep reconciliation blocking).
    """
    row = get_conn().execute(
        """SELECT * FROM listing_disputes WHERE dev_slug=?
             AND status IN ('open','unresolved','refused')
             ORDER BY updated_at DESC, id DESC LIMIT 1""",
        (dev_slug,),
    ).fetchone()
    return _listing_dispute_row(row)


def clear_listing_dispute(dev_slug: str, fingerprint: str, status: str,
                          *, count_attempt: bool = True, **fields) -> dict:
    if status not in {"confirmed", "corrected", "scope_split", "unresolved",
                      "needs_evidence", "resolved_unknown", "refused",
                      "superseded"}:
        raise ValueError("dispute status must be a terminal adjudication outcome")
    current = get_listing_dispute(dev_slug, fingerprint) or {}
    current.update(fields)
    current.update({"dev_slug": dev_slug, "fingerprint": fingerprint,
                    "status": status})
    if not current.get("field") or not current.get("claim"):
        raise ValueError("a dispute needs field and claim")
    return record_listing_dispute(current, count_attempt=count_attempt)


def _fact_reading_row(row) -> dict:
    item = dict(row)
    item["value"] = _decode_json(item.pop("value_json", None))
    item["locator"] = _decode_json(item.pop("locator_json", None)) or {}
    item["action"] = item.get("action") or "value"
    return item


def _reading_source_hash(record: dict) -> str | None:
    """The source document's content hash, explicit or looked up by source id."""
    value = str(record.get("source_hash") or "").strip()
    if value:
        return value
    source_id = str(record.get("source_id") or "").strip()
    if not source_id:
        return None
    document = get_document_by_drive_id(str(record.get("dev_slug") or ""), source_id)
    md5 = document.get("md5") if document else None
    return str(md5) if md5 else None


def _current_mapping_revision(dev_slug: str) -> int | None:
    mapping = get_current_drive_mapping(dev_slug)
    if not mapping:
        return None
    try:
        return int(mapping.get("revision"))
    except (TypeError, ValueError):
        return None


def _locator_hash(locator) -> str | None:
    if not isinstance(locator, dict) or not any(locator.values()):
        return None
    encoded = json.dumps(locator, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _fact_reading_has_action_column(conn: sqlite3.Connection) -> bool:
    """Whether the additive fact_readings.action schema migration has run."""
    return any(
        row[1] == "action"
        for row in conn.execute("PRAGMA table_info(fact_readings)").fetchall()
    )


def _require_fact_reading_action_column(conn: sqlite3.Connection,
                                        records: list[dict]) -> None:
    """Fail before any write when a withholding needs the un-migrated column."""
    if not any(str(item.get("action") or "value").strip() == "withhold"
               for item in records):
        return
    if not _fact_reading_has_action_column(conn):
        raise ValueError(
            "withholding a fact reading requires the fact_readings.action "
            "column; run db.init_db() to migrate"
        )


def _save_fact_reading(conn: sqlite3.Connection, record: dict, *,
                       pending_bounds: set | None = None) -> dict:
    """Insert/rotate one reading on an already-open write transaction (no commit).

    `pending_bounds` is the set of `(field, scope)` being written in the same
    commit; a bound whose companion is in that set is not checked against the
    companion's *old* active value, because the whole set was validated before
    the write (S2 commit). A standalone save keeps the per-row companion guard.
    """
    from . import facts  # local: the module is pure and this stays cheap

    dev_slug = str(record.get("dev_slug") or "").strip()
    if not dev_slug or not get_development(dev_slug):
        raise ValueError("development does not exist")
    field_name = str(record.get("field_name") or "").strip()
    scope = str(record.get("scope") or "development").strip()
    action = str(record.get("action") or "value").strip()
    if action not in facts.READING_ACTIONS:
        raise ValueError(f"unsupported fact reading action: {action!r}")
    if action == "withhold" and not _fact_reading_has_action_column(conn):
        raise ValueError(
            "withholding a fact reading requires the fact_readings.action "
            "column; run db.init_db() to migrate"
        )
    value = record.get("value")
    source_quote = str(record.get("source_quote") or "").strip() or None
    locator = record.get("locator") if isinstance(record.get("locator"), dict) else None
    if action == "withhold":
        if value is not None:
            raise ValueError("a withheld fact cannot carry a value")
        if field_name not in facts.REVIEW_WITHHOLD_FIELDS:
            raise ValueError(
                f"field cannot be withheld from a fact reading: {field_name!r}"
            )
        if scope not in facts.READING_SCOPES:
            raise ValueError(f"unsupported reading scope: {scope!r}")
        if not (locator and any(locator.values())):
            raise ValueError("a withheld fact needs its evidence locator")
    else:
        if value is None:
            raise ValueError("a fact reading needs a value")
        reason = facts.reading_value_error(field_name, scope, value)
        if reason:
            raise ValueError(reason)
    source_label = str(record.get("source_label") or "").strip()
    if not source_label:
        raise ValueError("a fact reading needs its source label")
    if not source_quote and not (locator and any(locator.values())):
        raise ValueError("a fact reading needs a quote or a locator")
    reading_version = str(record.get("reading_version") or "").strip()
    if not reading_version:
        raise ValueError("a fact reading needs its reading version")
    method = str(record.get("method") or "review").strip()
    source_id = str(record.get("source_id") or "").strip() or None
    evidence_as_of = str(record.get("evidence_as_of") or "").strip() or None

    if method == "review":
        # A review reading is bound to the exact snapshot that was reviewed. A
        # value reading must carry the quote that proves it: a locator alone is
        # not evidence (this pipeline renders no artifact to look at). A
        # reviewed withholding has no value to quote; its binding is the review
        # input plus either a source document hash or the source manifest the
        # decision was made against.
        if not str(record.get("review_input_hash") or "").strip():
            raise ValueError("a review reading needs its review input hash")
        if not evidence_as_of:
            raise ValueError("a review reading needs its evidence date")
        if action == "withhold":
            if not source_quote and not (locator or {}).get("source_manifest_hash"):
                raise ValueError("a withheld reading needs its source binding")
            source_hash = str(record.get("source_hash") or "").strip() or None
            if source_hash:
                document = (get_document_by_drive_id(dev_slug, source_id)
                            if source_id else None)
                current_md5 = str((document or {}).get("md5") or "")
                if not source_id or not current_md5 or current_md5 != source_hash:
                    raise ValueError("source document content changed")
            elif not (locator or {}).get("source_manifest_hash"):
                raise ValueError("a withheld reading needs its source binding")
        else:
            if not source_quote:
                raise ValueError("a review reading needs its source quote")
            # The hash is required and must equal the current document, with no
            # lookup fallback: adopting whatever the document says now would let
            # a reading reviewed against old content become active after it changed.
            source_hash = str(record.get("source_hash") or "").strip()
            if not source_hash:
                raise ValueError("a review reading needs its source document hash")
            document = get_document_by_drive_id(dev_slug, source_id) if source_id else None
            current_md5 = str((document or {}).get("md5") or "")
            if not current_md5 or current_md5 != source_hash:
                raise ValueError("source document content changed")
        review_input_hash = str(record.get("review_input_hash") or "").strip()
    else:
        # Manual/operator readings keep the historical lookup fallback and need
        # no review hash.
        source_hash = _reading_source_hash({**record, "dev_slug": dev_slug})
        review_input_hash = record.get("review_input_hash") or None

    mapping_revision = record.get("mapping_revision")
    if mapping_revision is None:
        mapping_revision = _current_mapping_revision(dev_slug)
    locator_hash = record.get("locator_hash") or _locator_hash(locator)
    material = {
        "dev_slug": dev_slug,
        "field_name": field_name,
        "scope": scope,
        "value": value,
        "source_label": source_label,
        "source_id": source_id,
        "source_quote": source_quote,
        "reading_version": reading_version,
        "source_hash": source_hash,
        "locator_hash": locator_hash,
        "mapping_revision": mapping_revision,
        "review_input_hash": review_input_hash,
    }
    if action != "value":
        material["action"] = action
    input_hash = facts.reading_hash(material)
    supplied = str(record.get("input_hash") or "")
    if supplied and supplied != input_hash:
        # A caller may not assert an identity the reading does not have.
        raise ValueError("the supplied reading input hash does not match the reading")

    # A row with this exact input hash already exists in the history (any
    # status). Return it and never rotate or reactivate it (INV-7): replaying an
    # older reading must not resurrect it over a newer one.
    historical = conn.execute(
        """SELECT * FROM fact_readings
            WHERE dev_slug=? AND field_name=? AND scope=? AND input_hash=?""",
        (dev_slug, field_name, scope, input_hash),
    ).fetchone()
    if historical is not None:
        return _fact_reading_row(historical)

    # A single stored bound cannot invert the range its active companion fixes,
    # unless that companion is part of the same already-validated commit.
    companion = facts.BOUND_COMPANIONS.get(field_name)
    if action == "value" and companion and (companion, scope) not in (pending_bounds or set()):
        other = conn.execute(
            """SELECT value_json FROM fact_readings
                WHERE dev_slug=? AND field_name=? AND scope=? AND status='active'""",
            (dev_slug, companion, scope),
        ).fetchone()
        if other is not None:
            other_number = facts.reading_number(_decode_json(other["value_json"]))
            number = facts.reading_number(value)
            if other_number is not None and number is not None:
                inverted = (
                    (field_name.endswith("_min") and number > other_number)
                    or (field_name.endswith("_max") and number < other_number)
                )
                if inverted:
                    raise ValueError(
                        f"{field_name} would invert the active {companion}"
                    )

    active = conn.execute(
        """SELECT * FROM fact_readings
            WHERE dev_slug=? AND field_name=? AND scope=? AND status='active'""",
        (dev_slug, field_name, scope),
    ).fetchone()

    # An incoming reading older than the active one is not a correction to it.
    # Keep the newer active row and say so instead of replacing it.
    if active is not None and evidence_as_of and active["evidence_as_of"]:
        if str(active["evidence_as_of"]) > evidence_as_of:
            row = _fact_reading_row(active)
            row["superseded_by_newer"] = True
            return row

    now = _now()
    conn.execute(
        """UPDATE fact_readings SET status='superseded', superseded_at=?
            WHERE dev_slug=? AND field_name=? AND scope=? AND status='active'""",
        (now, dev_slug, field_name, scope),
    )
    if action == "withhold":
        cursor = conn.execute(
            """INSERT INTO fact_readings
               (dev_slug, field_name, scope, value_json, status, action, source_label,
                source_id, source_quote, locator_json, method, actor,
                reading_version, input_hash, source_hash, locator_hash,
                mapping_revision, review_input_hash, evidence_as_of, created_at)
               VALUES (?,?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, field_name, scope,
             json.dumps(value, ensure_ascii=False, sort_keys=True), action,
             source_label, source_id, source_quote,
             json.dumps(locator or {}, ensure_ascii=False, sort_keys=True),
             method, record.get("actor"), reading_version, input_hash,
             source_hash, locator_hash, mapping_revision, review_input_hash,
             evidence_as_of, now),
        )
    else:
        # Ordinary value readings work on the original schema too: the
        # migration supplies action='value' by default where the column exists.
        cursor = conn.execute(
            """INSERT INTO fact_readings
               (dev_slug, field_name, scope, value_json, status, source_label,
                source_id, source_quote, locator_json, method, actor,
                reading_version, input_hash, source_hash, locator_hash,
                mapping_revision, review_input_hash, evidence_as_of, created_at)
               VALUES (?,?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, field_name, scope,
             json.dumps(value, ensure_ascii=False, sort_keys=True),
             source_label, source_id, source_quote,
             json.dumps(locator or {}, ensure_ascii=False, sort_keys=True),
             method, record.get("actor"), reading_version, input_hash,
             source_hash, locator_hash, mapping_revision, review_input_hash,
             evidence_as_of, now),
        )
    row = conn.execute(
        "SELECT * FROM fact_readings WHERE id=?", (cursor.lastrowid,),
    ).fetchone()
    return _fact_reading_row(row)


def save_fact_reading(record: dict) -> dict:
    """Store one settled, evidence-backed value for a field and scope.

    The previous active reading is superseded, not edited, so the history of
    what the pipeline believed is preserved. Re-saving the same reading (same
    canonical input hash) is idempotent; a different value for the same
    field/scope becomes the new active reading. The whole insert/rotate runs in
    one `BEGIN IMMEDIATE` transaction so two concurrent applies cannot race the
    active-reading unique index.
    """
    conn = get_conn()
    _require_fact_reading_action_column(conn, [record])
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = _save_fact_reading(conn, record)
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise


def save_fact_readings(records: list[dict]) -> list[dict]:
    """Store a reviewed set of readings (values and/or withholdings) atomically."""
    records = list(records or [])
    if not records:
        return []
    conn = get_conn()
    _require_fact_reading_action_column(conn, records)
    try:
        conn.execute("BEGIN IMMEDIATE")
        pending = {
            (str(item.get("field_name") or ""), str(item.get("scope") or "development"))
            for item in records if item.get("field_name")
        }
        rows = [_save_fact_reading(conn, item, pending_bounds=pending)
                for item in records]
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise


def get_active_fact_readings(dev_slug: str) -> dict:
    """The active readings for one development, keyed `field:scope`."""
    rows = get_conn().execute(
        """SELECT * FROM fact_readings
            WHERE dev_slug=? AND status='active'
            ORDER BY field_name, scope""",
        (dev_slug,),
    ).fetchall()
    result = {
        f"{row['field_name']}:{row['scope']}": _fact_reading_row(row)
        for row in rows
    }
    predicate = _fact_reading_filter.get()
    if predicate is not None:
        result = {key: reading for key, reading in result.items()
                  if not predicate(reading)}
    restore = _fact_reading_restore.get()
    if restore:
        for key, reading in restore.items():
            result.setdefault(key, reading)
    return result


@contextmanager
def excluding_fact_readings(predicate, restore: dict | None = None):
    """Temporarily hide matching active readings from read-only composition.

    `restore` optionally re-supplies the exact historical readings those repairs
    superseded, so the pre-repair candidate can be composed in memory.
    """
    filter_token = _fact_reading_filter.set(predicate)
    restore_token = _fact_reading_restore.set(restore or {})
    try:
        yield
    finally:
        _fact_reading_filter.reset(filter_token)
        _fact_reading_restore.reset(restore_token)


def list_fact_readings(*, active_only: bool = True, limit: int = 5000) -> list[dict]:
    sql = "SELECT * FROM fact_readings"
    if active_only:
        sql += " WHERE status='active'"
    sql += " ORDER BY dev_slug, field_name, scope, created_at DESC LIMIT ?"
    rows = get_conn().execute(sql, (int(limit),)).fetchall()
    return [_fact_reading_row(row) for row in rows]


def fact_reading_is_current(reading: dict, *,
                            documents_by_id: dict | None = None,
                            mapping_revision: int | None = None,
                            source_manifest_hash: str | None = None
                            ) -> tuple[bool, str | None]:
    """Whether a reading's evidence still matches the catalogue.

    A reading recorded from a source document is only applicable while that
    document's content hash and the development's mapping revision are
    unchanged. A reading that predates evidence identity (no `source_hash`) is
    left to the backfill: it cannot be checked, so it is treated as current
    rather than silently dropped. A reviewed fact bound to a source manifest
    (for example a withholding) also stops applying when that manifest moves.
    """
    from . import facts

    status = reading.get("status")
    if status not in (None, "active"):
        return False, f"reading status is {status}"
    version = str(reading.get("reading_version") or "")
    if version and version != facts.READING_VERSION:
        return False, "reading interpretation version changed"
    source_hash = str(reading.get("source_hash") or "").strip()
    if source_hash:
        source_id = str(reading.get("source_id") or "")
        document = (documents_by_id or {}).get(source_id) if source_id else None
        if document is None:
            return False, "source document is no longer available"
        if str(document.get("md5") or "") != source_hash:
            return False, "source document content changed"
    locator = reading.get("locator")
    locator = locator if isinstance(locator, dict) else {}
    bound_manifest = str(locator.get("source_manifest_hash") or "").strip()
    stored_revision = reading.get("mapping_revision")
    if stored_revision is not None and mapping_revision is not None:
        try:
            if int(stored_revision) != int(mapping_revision):
                return False, "source mapping revision changed"
        except (TypeError, ValueError):
            return False, "source mapping revision is unreadable"
    if bound_manifest and source_manifest_hash is not None \
            and bound_manifest != str(source_manifest_hash):
        return False, "source manifest changed"
    return True, None


def invalidate_stale_fact_readings(dev_slug: str, *,
                                   documents: list[dict] | None = None
                                   ) -> list[dict]:
    """Mark active readings whose source content, mapping or version moved.

    Never deletes: a reading becomes `stale` with its reason, so the audit trail
    is preserved and the diff can report why a value stopped applying. Returns
    the readings that were invalidated.
    """
    if documents is None:
        documents = get_documents(dev_slug)
    documents_by_id = {
        str(document.get("drive_file_id")): document
        for document in documents if document.get("drive_file_id")
    }
    mapping_revision = _current_mapping_revision(dev_slug)
    manifest_hash = None
    try:
        from . import dispute_corrections
        manifest_hash = dispute_corrections.source_manifest_hash(dev_slug, documents)
    except Exception:  # noqa: BLE001 - optional cross-check; legacy rows lack it
        manifest_hash = None
    readings = get_active_fact_readings(dev_slug)
    now = _now()
    stale = []
    with transaction() as conn:
        for reading in readings.values():
            current, reason = fact_reading_is_current(
                reading, documents_by_id=documents_by_id,
                mapping_revision=mapping_revision,
                source_manifest_hash=manifest_hash,
            )
            if current:
                continue
            conn.execute(
                """UPDATE fact_readings
                      SET status='stale', stale_reason=?, invalidated_at=?
                    WHERE id=? AND status='active'""",
                (reason, now, reading["id"]),
            )
            stale.append({**reading, "status": "stale", "stale_reason": reason})
    return stale


def archive_development_record(slug: str, reason: str,
                               *, archived_by: str | None = None) -> bool:
    """Archive a development while retaining all catalog evidence."""
    if not reason:
        raise ValueError("archive reason is required")
    now = _now()
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE developments SET lifecycle_state='archived',
                      archive_reason=?, archived_at=?, seed_policy='suppressed',
                      updated_at=?
               WHERE slug=? AND lifecycle_state != 'archived'""",
            (reason, now, now, slug),
        )
        if cur.rowcount:
            conn.execute(
                """UPDATE development_drive_mappings
                      SET mapping_state='retired', is_current=0,
                          retired_at=?, updated_at=?
                    WHERE dev_slug=? AND is_current=1""",
                (now, now, slug),
            )
    return cur.rowcount > 0


def restore_development_record(slug: str) -> bool:
    """Restore an archived record only for an explicit administrative action."""
    with transaction() as conn:
        row = conn.execute(
            "SELECT lifecycle_state FROM developments WHERE slug = ?", (slug,)
        ).fetchone()
        if not row or row["lifecycle_state"] != "archived":
            return False
        cur = conn.execute(
            """UPDATE developments SET lifecycle_state='candidate',
                      archive_reason=NULL, archived_at=NULL,
                      seed_policy='protected', updated_at=? WHERE slug=?""",
            (_now(), slug),
        )
    return cur.rowcount > 0


def delete_development(slug: str) -> bool:
    """Hard deletion is intentionally disabled; archive records instead."""
    raise RuntimeError(
        f"Hard deletion is disabled for '{slug}'. Use development_service.archive_development()."
    )


def set_development_gmaps(slug: str, lat: float, lng: float,
                          formatted_address: str | None = None,
                          map_url: str | None = None) -> None:
    """Store human-confirmed Google Maps coordinates and optional pin URL.

    Coordinates live in the MCP catalog and are reused by Wix and Webflow.
    """
    conn = get_conn()
    conn.execute(
        """UPDATE developments SET
             gmaps_lat = ?, gmaps_lng = ?, gmaps_formatted_address = ?,
             gmaps_url = COALESCE(?, gmaps_url),
             gmaps_updated_at = ?, updated_at = ?
           WHERE slug = ?""",
        (lat, lng, formatted_address, map_url, _now(), _now(), slug),
    )
    conn.commit()


def clear_development_gmaps(slug: str) -> None:
    """Remove the backfilled Google Maps data for a development."""
    conn = get_conn()
    conn.execute(
        """UPDATE developments SET
             gmaps_lat = NULL, gmaps_lng = NULL, gmaps_formatted_address = NULL,
             gmaps_url = NULL, gmaps_updated_at = NULL, updated_at = ?
           WHERE slug = ?""",
        (_now(), slug),
    )
    conn.commit()


def list_developments(limit: int = 100, offset: int = 0, *,
                      include_inactive: bool = True) -> list[dict]:
    where = "" if include_inactive else " WHERE lifecycle_state = 'active'"
    rows = get_conn().execute(
        f"SELECT * FROM developments{where} ORDER BY name LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


def list_active_developments(limit: int = 100, offset: int = 0) -> list[dict]:
    return list_developments(limit, offset, include_inactive=False)


# ── Drive mappings ────────────────────────────────────────────────────────

def get_current_drive_mapping(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM development_drive_mappings
           WHERE dev_slug=? AND is_current=1 ORDER BY revision DESC LIMIT 1""",
        (dev_slug,),
    ).fetchone()
    return dict(row) if row else None


def get_drive_mapping(mapping_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM development_drive_mappings WHERE id = ?", (mapping_id,)
    ).fetchone()
    return dict(row) if row else None


def list_drive_mappings(dev_slug: str | None = None, *, current_only: bool = False,
                        limit: int = 1000) -> list[dict]:
    clauses = []
    values: list[object] = []
    if dev_slug is not None:
        clauses.append("dev_slug = ?")
        values.append(dev_slug)
    if current_only:
        clauses.append("is_current = 1")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_conn().execute(
        f"SELECT * FROM development_drive_mappings{where} ORDER BY dev_slug, revision DESC LIMIT ?",
        (*values, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def find_current_mapping_by_folder(folder_id: str, *, exclude_slug: str | None = None) -> list[dict]:
    clauses = ["folder_id = ?", "is_current = 1", "mapping_state = 'verified'"]
    values: list[object] = [folder_id]
    if exclude_slug is not None:
        clauses.append("dev_slug != ?")
        values.append(exclude_slug)
    rows = get_conn().execute(
        f"SELECT * FROM development_drive_mappings WHERE {' AND '.join(clauses)}",
        values,
    ).fetchall()
    return [dict(row) for row in rows]


def add_drive_mapping(dev_slug: str, folder_id: str, folder_url: str,
                      *, folder_name: str | None = None,
                      mapping_state: str = "proposed",
                      folder_kind: str = "unknown", source: str = "admin",
                      confidence: float | None = None,
                      evidence: dict | list | None = None,
                      is_current: bool = False,
                      verified_by: str | None = None) -> dict:
    _require(mapping_state, MAPPING_STATES, "mapping state")
    _require(folder_kind, FOLDER_KINDS, "folder kind")
    if not folder_id or not folder_url:
        raise ValueError("folder_id and folder_url are required")
    now = _now()
    evidence_json = json.dumps(evidence, sort_keys=True) if evidence is not None else None
    with transaction() as conn:
        dev = conn.execute(
            "SELECT slug FROM developments WHERE slug = ?", (dev_slug,)
        ).fetchone()
        if not dev:
            raise ValueError(f"unknown development: {dev_slug}")
        if is_current:
            conn.execute(
                "UPDATE development_drive_mappings SET is_current=0, updated_at=? WHERE dev_slug=?",
                (now, dev_slug),
            )
        next_revision = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 FROM development_drive_mappings WHERE dev_slug=?",
            (dev_slug,),
        ).fetchone()[0]
        cur = conn.execute(
            """INSERT INTO development_drive_mappings
               (dev_slug, folder_id, folder_url, folder_name, mapping_state,
                folder_kind, source, confidence, evidence_json, revision,
                is_current, verified_at, verified_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, folder_id, folder_url, folder_name, mapping_state,
             folder_kind, source, confidence, evidence_json, next_revision,
             1 if is_current else 0,
             now if mapping_state == "verified" else None, verified_by,
             now, now),
        )
        row = conn.execute(
            "SELECT * FROM development_drive_mappings WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    return dict(row)


def update_drive_mapping(mapping_id: int, *, mapping_state: str | None = None,
                         folder_kind: str | None = None,
                         folder_name: str | None = None,
                         confidence: float | None = None,
                         evidence: dict | list | None = None,
                         verified_by: str | None = None) -> bool:
    if mapping_state is not None:
        _require(mapping_state, MAPPING_STATES, "mapping state")
    if folder_kind is not None:
        _require(folder_kind, FOLDER_KINDS, "folder kind")
    updates: dict[str, object] = {"updated_at": _now()}
    if mapping_state is not None:
        updates["mapping_state"] = mapping_state
    if folder_kind is not None:
        updates["folder_kind"] = folder_kind
    if folder_name is not None:
        updates["folder_name"] = folder_name
    if confidence is not None:
        updates["confidence"] = confidence
    if evidence is not None:
        updates["evidence_json"] = json.dumps(evidence, sort_keys=True)
    if verified_by is not None:
        updates["verified_by"] = verified_by
        updates["verified_at"] = _now()
    if len(updates) == 1:
        return False
    values = [updates[key] for key in updates]
    values.append(mapping_id)
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE development_drive_mappings SET {', '.join(f'{key}=?' for key in updates)} WHERE id=?",
            values,
        )
    return cur.rowcount > 0


def promote_drive_mapping(mapping_id: int, *, verified_by: str,
                          folder_kind: str = "development_root") -> dict:
    _require(folder_kind, FOLDER_KINDS, "folder kind")
    if folder_kind != "development_root":
        raise ValueError("only development_root mappings can be promoted")
    now = _now()
    with transaction() as conn:
        mapping = conn.execute(
            "SELECT * FROM development_drive_mappings WHERE id = ?", (mapping_id,)
        ).fetchone()
        if not mapping:
            raise ValueError(f"unknown mapping: {mapping_id}")
        if mapping["mapping_state"] == "retired":
            raise ValueError("retired mappings cannot be promoted")
        duplicate = conn.execute(
            """SELECT dev_slug FROM development_drive_mappings
                 WHERE folder_id=? AND is_current=1 AND mapping_state='verified'
                   AND dev_slug != ? LIMIT 1""",
            (mapping["folder_id"], mapping["dev_slug"]),
        ).fetchone()
        if duplicate:
            raise ValueError(
                f"folder is already verified for development {duplicate['dev_slug']}"
            )
        conn.execute(
            """UPDATE development_drive_mappings
                  SET is_current=0, mapping_state='retired', retired_at=?, updated_at=?
                WHERE dev_slug=? AND is_current=1 AND id != ?""",
            (now, now, mapping["dev_slug"], mapping_id),
        )
        conn.execute(
            """UPDATE development_drive_mappings
                  SET is_current=1, mapping_state='verified', folder_kind=?,
                      verified_at=?, verified_by=?, updated_at=?
                WHERE id=?""",
            (folder_kind, now, verified_by, now, mapping_id),
        )
        conn.execute(
            """UPDATE developments
                  SET drive_url=?, drive_folder_id=?, lifecycle_state='active',
                      seed_policy='protected', updated_at=?
                WHERE slug=?""",
            (mapping["folder_url"], mapping["folder_id"], now, mapping["dev_slug"]),
        )
        conn.execute(
            """INSERT INTO drive_scan_state
               (dev_slug, mapping_revision, source_health, updated_at)
               VALUES (?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 mapping_revision=excluded.mapping_revision,
                 source_health='never_scanned', consecutive_failures=0,
                 consecutive_empty_scans=0, last_error_code=NULL, last_error=NULL,
                 frozen_at=NULL, updated_at=excluded.updated_at""",
            (mapping["dev_slug"], mapping["revision"], "never_scanned", now),
        )
        result = conn.execute(
            "SELECT * FROM development_drive_mappings WHERE id = ?", (mapping_id,)
        ).fetchone()
    return dict(result)


def retire_drive_mapping(mapping_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE development_drive_mappings
                  SET is_current=0, mapping_state='retired', retired_at=?, updated_at=?
                WHERE id=?""",
            (_now(), _now(), mapping_id),
        )
    return cur.rowcount > 0


# ── Drive scan health ─────────────────────────────────────────────────────

def get_drive_scan_state(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM drive_scan_state WHERE dev_slug = ?", (dev_slug,)
    ).fetchone()
    return dict(row) if row else None


def update_drive_structure_state(dev_slug: str, structure_hash: str,
                                 plan: dict) -> bool:
    """Persist the last folder-structure classification for a development."""
    cur = get_conn().execute(
        """UPDATE drive_scan_state
              SET last_structure_hash=?, last_structure_plan=?, updated_at=?
            WHERE dev_slug=?""",
        (structure_hash, json.dumps(plan, ensure_ascii=False, sort_keys=True),
         _now(), dev_slug),
    )
    get_conn().commit()
    return cur.rowcount > 0


def list_drive_scan_states(limit: int = 1000) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM drive_scan_state ORDER BY dev_slug LIMIT ?", (limit,)
    ).fetchall()
    return [dict(row) for row in rows]


def record_drive_scan_result(dev_slug: str, snapshot_status: str, file_count: int,
                             *, mapping_revision: int, error_code: str | None = None,
                             error: str | None = None, failure_threshold: int = 3,
                             empty_threshold: int = 2) -> dict:
    """Persist one per-development snapshot and apply the health state machine."""
    if snapshot_status not in {"complete", "partial", "unreachable", "failed"}:
        raise ValueError(f"invalid snapshot status: {snapshot_status!r}")
    if file_count < 0:
        raise ValueError("file_count cannot be negative")
    now = _now()
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM drive_scan_state WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
        previous_health = row["source_health"] if row else "never_scanned"
        failures = row["consecutive_failures"] if row else 0
        empties = row["consecutive_empty_scans"] if row else 0
        data_row = conn.execute(
            "SELECT data_state FROM developments WHERE slug=?", (dev_slug,)
        ).fetchone()
        if not data_row:
            raise ValueError(f"unknown development: {dev_slug}")
        data_state = data_row["data_state"] or "absent"
        recovered_at = None
        frozen_at = row["frozen_at"] if row else None

        if snapshot_status == "complete" and file_count > 0:
            health = "healthy"
            failures = 0
            empties = 0
            recovered_at = now if previous_health in {"transient_error", "unreachable", "empty", "partial"} else (row["recovered_at"] if row else None)
            frozen_at = None
            last_success_at = now
        elif snapshot_status == "complete":
            failures = 0
            empties += 1
            health = "empty" if empties >= empty_threshold else (
                previous_health if previous_health in {"transient_error", "unreachable", "partial"} else "healthy"
            )
            last_success_at = row["last_success_at"] if row else None
            if health == "empty" and data_state != "absent":
                data_state = "frozen"
                frozen_at = frozen_at or now
        elif snapshot_status == "partial":
            health = "partial"
            failures = failures
            empties = 0
            last_success_at = row["last_success_at"] if row else None
        else:
            failures += 1
            empties = 0
            health = "unreachable" if failures >= failure_threshold else "transient_error"
            last_success_at = row["last_success_at"] if row else None
            if health == "unreachable" and data_state != "absent":
                data_state = "frozen"
                frozen_at = frozen_at or now

        conn.execute(
            """INSERT INTO drive_scan_state
               (dev_slug, mapping_revision, source_health, consecutive_failures,
                consecutive_empty_scans, last_attempt_at, last_success_at,
                last_complete_file_count, last_error_code, last_error,
                first_failure_at, frozen_at, recovered_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 mapping_revision=excluded.mapping_revision,
                 source_health=excluded.source_health,
                 consecutive_failures=excluded.consecutive_failures,
                 consecutive_empty_scans=excluded.consecutive_empty_scans,
                 last_attempt_at=excluded.last_attempt_at,
                 last_success_at=excluded.last_success_at,
                 last_complete_file_count=excluded.last_complete_file_count,
                 last_error_code=excluded.last_error_code,
                 last_error=excluded.last_error,
                 first_failure_at=CASE
                   WHEN excluded.source_health IN ('transient_error','unreachable')
                    AND drive_scan_state.first_failure_at IS NOT NULL
                   THEN drive_scan_state.first_failure_at
                   ELSE CASE WHEN excluded.source_health IN ('transient_error','unreachable')
                             THEN excluded.last_attempt_at ELSE NULL END END,
                 frozen_at=excluded.frozen_at,
                 recovered_at=COALESCE(excluded.recovered_at, drive_scan_state.recovered_at),
                 updated_at=excluded.updated_at""",
            (dev_slug, mapping_revision, health, failures, empties, now,
             last_success_at, file_count if snapshot_status == "complete" else (row["last_complete_file_count"] if row else None),
             error_code if snapshot_status != "complete" else None,
             error if snapshot_status != "complete" else None,
             now if health in {"transient_error", "unreachable"} else None,
             frozen_at, recovered_at, now),
        )
        conn.execute(
            """INSERT INTO drive_scan_attempts
               (dev_slug, mapping_revision, snapshot_status, file_count,
                error_code, error, attempted_at)
               VALUES (?,?,?,?,?,?,?)""",
            (dev_slug, mapping_revision, snapshot_status, file_count,
             error_code, error, now),
        )
        if data_state != (data_row["data_state"] or "absent"):
            conn.execute(
                "UPDATE developments SET data_state=?, updated_at=? WHERE slug=?",
                (data_state, now, dev_slug),
            )
        result = conn.execute(
            "SELECT * FROM drive_scan_state WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
    return dict(result)


def backfill_drive_scan_success(dev_slug: str, *, mapping_revision: int,
                                file_count: int, observed_at: str) -> dict:
    """Restore source-health state from a previously completed crawl.

    This is intentionally idempotent and never overwrites a newer scan result.
    The crawl timestamp is retained so the dashboard distinguishes historical
    evidence from a scan that happened during reconciliation.
    """
    if file_count <= 0:
        raise ValueError("file_count must be positive")
    now = _now()
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM drive_scan_state WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
        if row and (row["last_success_at"] or row["source_health"] != "never_scanned"):
            return dict(row)
        conn.execute(
            """INSERT INTO drive_scan_state
               (dev_slug, mapping_revision, source_health, consecutive_failures,
                consecutive_empty_scans, last_attempt_at, last_success_at,
                last_complete_file_count, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 mapping_revision=excluded.mapping_revision,
                 source_health='healthy', consecutive_failures=0,
                 consecutive_empty_scans=0, last_attempt_at=excluded.last_attempt_at,
                 last_success_at=excluded.last_success_at,
                 last_complete_file_count=excluded.last_complete_file_count,
                 last_error_code=NULL, last_error=NULL, frozen_at=NULL,
                 updated_at=excluded.updated_at""",
            (dev_slug, mapping_revision, "healthy", 0, 0, observed_at,
             observed_at, file_count, now),
        )
        conn.execute(
            """INSERT INTO drive_scan_attempts
               (dev_slug, mapping_revision, snapshot_status, file_count, attempted_at)
               VALUES (?,?,?,?,?)""",
            (dev_slug, mapping_revision, "complete", file_count, observed_at),
        )
        result = conn.execute(
            "SELECT * FROM drive_scan_state WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
    return dict(result)


def mark_data_current(dev_slug: str) -> bool:
    with transaction() as conn:
        row = conn.execute(
            "SELECT source_health FROM drive_scan_state WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
        if not row or row["source_health"] != "healthy":
            return False
        if not conn.execute(
            "SELECT 1 FROM documents WHERE dev_slug=? LIMIT 1", (dev_slug,)
        ).fetchone():
            return False
        cur = conn.execute(
            "UPDATE developments SET data_state='current', updated_at=? WHERE slug=?",
            (_now(), dev_slug),
        )
    return cur.rowcount > 0


def get_drive_scan_attempts(dev_slug: str, limit: int = 100) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM drive_scan_attempts WHERE dev_slug=?
           ORDER BY attempted_at DESC, id DESC LIMIT ?""", (dev_slug, limit)
    ).fetchall()
    return [dict(row) for row in rows]


# ── Source observations and review cases ──────────────────────────────────

def record_source_observation(source: str, source_key: str, observed_slug: str,
                              payload: dict, *, observed_name: str | None = None,
                              observed_folder_id: str | None = None) -> dict:
    payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO source_development_observations
               (source, source_key, observed_slug, observed_name, observed_folder_id,
                payload_json, payload_hash, observed_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (source, source_key, observed_slug, observed_name, observed_folder_id,
             payload_json, payload_hash, now),
        )
        row = conn.execute(
            """SELECT * FROM source_development_observations
               WHERE source=? AND source_key=? AND payload_hash=?""",
            (source, source_key, payload_hash),
        ).fetchone()
    return dict(row)


def get_latest_source_observation(source: str, source_key: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM source_development_observations
           WHERE source=? AND source_key=? ORDER BY observed_at DESC, id DESC LIMIT 1""",
        (source, source_key),
    ).fetchone()
    return dict(row) if row else None


def is_source_suppressed(source: str, source_key: str) -> bool:
    return get_conn().execute(
        "SELECT 1 FROM source_suppressions WHERE source=? AND source_key=?",
        (source, source_key),
    ).fetchone() is not None


def set_source_suppression(source: str, source_key: str, reason: str | None = None,
                           *, created_by: str | None = None) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO source_suppressions (source, source_key, reason, created_at, created_by)
               VALUES (?,?,?,?,?)
               ON CONFLICT(source, source_key) DO UPDATE SET reason=excluded.reason,
                 created_by=excluded.created_by""",
            (source, source_key, reason, _now(), created_by),
        )


def open_review_case(case_type: str, severity: str, summary: str, *,
                     dev_slug: str | None = None, mapping_id: int | None = None,
                     evidence: dict | list | None = None,
                     dedupe_key: str | None = None) -> dict:
    if not case_type or not severity or not summary:
        raise ValueError("case_type, severity, and summary are required")
    dedupe_key = dedupe_key or ":".join(
        str(value) for value in (case_type, dev_slug or "", mapping_id or "", summary)
    )
    evidence_json = json.dumps(evidence, sort_keys=True) if evidence is not None else None
    now = _now()
    with transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM catalog_review_cases WHERE dedupe_key=?", (dedupe_key,)
        ).fetchone()
        if existing:
            if existing["status"] == "resolved":
                row = existing
            else:
                conn.execute(
                    """UPDATE catalog_review_cases SET severity=?, summary=?, evidence_json=?,
                              status='open', updated_at=? WHERE id=?""",
                    (severity, summary, evidence_json, now, existing["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM catalog_review_cases WHERE id=?", (existing["id"],)
                ).fetchone()
        else:
            cur = conn.execute(
                """INSERT INTO catalog_review_cases
                   (case_type, severity, dev_slug, mapping_id, status, summary,
                    evidence_json, dedupe_key, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (case_type, severity, dev_slug, mapping_id, "open", summary,
                 evidence_json, dedupe_key, now, now),
            )
            row = conn.execute(
                "SELECT * FROM catalog_review_cases WHERE id=?", (cur.lastrowid,)
            ).fetchone()
    return dict(row)


def list_review_cases(*, status: str | None = None, dev_slug: str | None = None,
                      limit: int = 100, offset: int = 0) -> list[dict]:
    clauses = []
    values: list[object] = []
    if status:
        clauses.append("status=?")
        values.append(status)
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_conn().execute(
        f"SELECT * FROM catalog_review_cases{where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
        (*values, limit, offset),
    ).fetchall()
    return [dict(row) for row in rows]


def resolve_review_case(case_id: int, resolution: dict | list | None = None,
                        *, resolved_by: str | None = None) -> bool:
    now = _now()
    resolution_json = json.dumps(resolution, sort_keys=True) if resolution is not None else None
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE catalog_review_cases SET status='resolved', resolution_json=?,
                      resolved_at=?, resolved_by=?, updated_at=? WHERE id=?""",
            (resolution_json, now, resolved_by, now, case_id),
        )
    return cur.rowcount > 0


def reopen_review_case(case_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE catalog_review_cases SET status='open', resolved_at=NULL,
                      resolved_by=NULL, updated_at=? WHERE id=?""",
            (_now(), case_id),
        )
    return cur.rowcount > 0


def add_development_replacement(archived_slug: str, replacement_slug: str,
                                reason: str | None = None) -> None:
    if archived_slug == replacement_slug:
        raise ValueError("a development cannot replace itself")
    with transaction() as conn:
        for slug in (archived_slug, replacement_slug):
            if not conn.execute("SELECT 1 FROM developments WHERE slug=?", (slug,)).fetchone():
                raise ValueError(f"unknown development: {slug}")
        conn.execute(
            """INSERT INTO development_replacements
               (archived_slug, replacement_slug, reason, created_at)
               VALUES (?,?,?,?) ON CONFLICT(archived_slug, replacement_slug)
               DO UPDATE SET reason=excluded.reason""",
            (archived_slug, replacement_slug, reason, _now()),
        )


def list_development_replacements(slug: str | None = None) -> list[dict]:
    if slug:
        rows = get_conn().execute(
            """SELECT * FROM development_replacements
               WHERE archived_slug=? OR replacement_slug=? ORDER BY created_at""",
            (slug, slug),
        ).fetchall()
    else:
        rows = get_conn().execute(
            "SELECT * FROM development_replacements ORDER BY created_at"
        ).fetchall()
    return [dict(row) for row in rows]


# ── Webflow links ─────────────────────────────────────────────────────────

def get_webflow_link(dev_slug: str, collection_kind: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM webflow_development_links
           WHERE dev_slug=? AND collection_kind=?""",
        (dev_slug, collection_kind),
    ).fetchone()
    return dict(row) if row else None


def list_webflow_links(*, dev_slug: str | None = None,
                       collection_kind: str | None = None,
                       limit: int = 1000) -> list[dict]:
    clauses = []
    values: list[object] = []
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    if collection_kind:
        clauses.append("collection_kind=?")
        values.append(collection_kind)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_conn().execute(
        f"SELECT * FROM webflow_development_links{where} ORDER BY dev_slug, collection_kind LIMIT ?",
        (*values, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def save_webflow_link(dev_slug: str, collection_kind: str, collection_id: str,
                      item_id: str, *, link_state: str = "verified",
                      match_method: str | None = None,
                      verified_by: str | None = None) -> dict:
    if not dev_slug or not collection_kind or not collection_id or not item_id:
        raise ValueError("development, collection, and item IDs are required")
    now = _now()
    with transaction() as conn:
        conflict = conn.execute(
            """SELECT dev_slug FROM webflow_development_links
               WHERE collection_id=? AND item_id=? AND dev_slug != ?
                 AND link_state NOT IN ('unlinked', 'archived')""",
            (collection_id, item_id, dev_slug),
        ).fetchone()
        if conflict:
            raise ValueError(
                f"Webflow item is already linked to development {conflict['dev_slug']}"
            )
        conn.execute(
            """INSERT INTO webflow_development_links
               (dev_slug, collection_kind, collection_id, item_id, link_state,
                match_method, verified_at, verified_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug, collection_kind) DO UPDATE SET
                 collection_id=excluded.collection_id, item_id=excluded.item_id,
                 link_state=excluded.link_state, match_method=excluded.match_method,
                 verified_at=excluded.verified_at, verified_by=excluded.verified_by,
                 last_sync_at=NULL, last_sync_status=NULL, last_error=NULL,
                 updated_at=excluded.updated_at""",
            (dev_slug, collection_kind, collection_id, item_id, link_state,
             match_method, now, verified_by, now, now),
        )
        row = conn.execute(
            """SELECT * FROM webflow_development_links
               WHERE dev_slug=? AND collection_kind=?""",
            (dev_slug, collection_kind),
        ).fetchone()
    return dict(row)


def reassign_webflow_link(dev_slug: str, collection_kind: str, collection_id: str,
                          item_id: str, *, replace_existing: bool = False,
                          match_method: str | None = None,
                          verified_by: str | None = None) -> dict:
    """Move an existing Webflow item mapping to a reviewed development.

    A target owned by another active mapping requires explicit replacement. The
    current link row is moved atomically so the unique item constraint cannot
    leave two developments pointing at the same Property Listing.
    """
    if not dev_slug or not collection_kind or not collection_id or not item_id:
        raise ValueError("development, collection, and item IDs are required")
    now = _now()
    with transaction() as conn:
        current = conn.execute(
            """SELECT * FROM webflow_development_links
               WHERE dev_slug=? AND collection_kind=?""",
            (dev_slug, collection_kind),
        ).fetchone()
        occupant = conn.execute(
            """SELECT * FROM webflow_development_links
               WHERE collection_id=? AND item_id=? AND dev_slug != ?""",
            (collection_id, item_id, dev_slug),
        ).fetchone()
        active_occupant = (
            occupant and occupant["link_state"] not in {"unlinked", "archived"}
        )
        if active_occupant and not replace_existing:
            raise ValueError(
                f"Webflow item is already linked to development {occupant['dev_slug']}"
            )

        if current and current["item_id"] != item_id:
            conn.execute(
                "DELETE FROM webflow_development_links WHERE dev_slug=? AND collection_kind=?",
                (dev_slug, collection_kind),
            )

        if occupant:
            if active_occupant:
                # The current link for dev_slug was removed above, so the
                # unique primary key and item constraint permit this move.
                conn.execute(
                    """UPDATE webflow_development_links
                          SET dev_slug=?, collection_kind=?, link_state='verified',
                              match_method=?, verified_at=?, verified_by=?,
                              last_sync_at=NULL, last_sync_status=NULL, last_error=NULL,
                              updated_at=?
                        WHERE dev_slug=? AND collection_kind=?""",
                    (dev_slug, collection_kind, match_method, now, verified_by, now,
                     occupant["dev_slug"], occupant["collection_kind"]),
                )
            else:
                conn.execute(
                    "DELETE FROM webflow_development_links WHERE dev_slug=? AND collection_kind=?",
                    (occupant["dev_slug"], occupant["collection_kind"]),
                )

        conn.execute(
            """INSERT INTO webflow_development_links
               (dev_slug, collection_kind, collection_id, item_id, link_state,
                match_method, verified_at, verified_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug, collection_kind) DO UPDATE SET
                 collection_id=excluded.collection_id, item_id=excluded.item_id,
                 link_state=excluded.link_state, match_method=excluded.match_method,
                 verified_at=excluded.verified_at, verified_by=excluded.verified_by,
                 last_sync_at=NULL, last_sync_status=NULL, last_error=NULL,
                 updated_at=excluded.updated_at""",
            (dev_slug, collection_kind, collection_id, item_id, "verified",
             match_method, now, verified_by, now, now),
        )
        row = conn.execute(
            """SELECT * FROM webflow_development_links
               WHERE dev_slug=? AND collection_kind=?""",
            (dev_slug, collection_kind),
        ).fetchone()
    return dict(row)


def list_webflow_property_match_decisions(*, dev_slug: str | None = None,
                                          collection_id: str | None = None,
                                          decision: str | None = None,
                                          limit: int = 1000) -> list[dict]:
    clauses = []
    values: list[object] = []
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    if collection_id:
        clauses.append("collection_id=?")
        values.append(collection_id)
    if decision:
        clauses.append("decision=?")
        values.append(decision)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_conn().execute(
        f"""SELECT * FROM webflow_property_match_decisions{where}
            ORDER BY decided_at DESC LIMIT ?""",
        (*values, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def save_webflow_property_match_decision(dev_slug: str, collection_id: str,
                                         item_id: str, decision: str, *,
                                         reason: str | None = None,
                                         decided_by: str | None = None) -> dict:
    if not dev_slug or not collection_id or not item_id or not decision:
        raise ValueError("development, collection, item, and decision are required")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO webflow_property_match_decisions
               (dev_slug, collection_id, item_id, decision, reason, decided_at, decided_by)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug, collection_id, item_id) DO UPDATE SET
                 decision=excluded.decision, reason=excluded.reason,
                 decided_at=excluded.decided_at, decided_by=excluded.decided_by""",
            (dev_slug, collection_id, item_id, decision, reason, now, decided_by),
        )
        row = conn.execute(
            """SELECT * FROM webflow_property_match_decisions
               WHERE dev_slug=? AND collection_id=? AND item_id=?""",
            (dev_slug, collection_id, item_id),
        ).fetchone()
    return dict(row)


def clear_webflow_property_match_decision(dev_slug: str, collection_id: str,
                                          item_id: str) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            """DELETE FROM webflow_property_match_decisions
               WHERE dev_slug=? AND collection_id=? AND item_id=?""",
            (dev_slug, collection_id, item_id),
        )
    return cur.rowcount > 0


def set_webflow_link_state(dev_slug: str, collection_kind: str,
                           link_state: str, *, last_sync_status: str | None = None,
                           last_error: str | None = None) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE webflow_development_links SET link_state=?,
                      last_sync_at=CASE WHEN ? IS NOT NULL THEN ? ELSE last_sync_at END,
                      last_sync_status=COALESCE(?, last_sync_status),
                      last_error=?, updated_at=?
                    WHERE dev_slug=? AND collection_kind=?""",
            (link_state, last_sync_status, _now() if last_sync_status is not None else None,
             last_sync_status, last_error, _now(), dev_slug, collection_kind),
        )
    return cur.rowcount > 0


def unlink_webflow_link(dev_slug: str, collection_kind: str) -> bool:
    return set_webflow_link_state(dev_slug, collection_kind, "unlinked")


# ── Wix publication links ──────────────────────────────────────────────────

def get_wix_link(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM wix_links WHERE dev_slug=?", (dev_slug,)
    ).fetchone()
    return dict(row) if row else None


def save_wix_link(dev_slug: str, *, site_id: str, collection_id: str,
                  item_id: str, link_state: str = "linked",
                  last_sync_status: str | None = None,
                  last_sync_error: str | None = None,
                  last_synced_at: str | None = None,
                  pinned: dict | None = None) -> dict:
    if not all((dev_slug, site_id, collection_id, item_id)):
        raise ValueError("development, Wix site, collection, and item IDs are required")
    now = _now()
    pinned = pinned or {}
    with transaction() as conn:
        conn.execute(
            """INSERT INTO wix_links
               (dev_slug, site_id, collection_id, item_id, link_state,
                last_sync_status, last_sync_error, last_synced_at,
                pinned_slug, pinned_city, pinned_sale_status, pinned_currency,
                pinned_price_source, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 site_id=excluded.site_id, collection_id=excluded.collection_id,
                 item_id=excluded.item_id, link_state=excluded.link_state,
                 last_sync_status=excluded.last_sync_status,
                 last_sync_error=excluded.last_sync_error,
                 last_synced_at=excluded.last_synced_at,
                 /* A pin is written once. COALESCE keeps the first value even if
                    a later call passes a different one, so a changed catalog
                    cannot silently move a live URL. */
                 pinned_slug=COALESCE(wix_links.pinned_slug, excluded.pinned_slug),
                 pinned_city=COALESCE(wix_links.pinned_city, excluded.pinned_city),
                 pinned_sale_status=COALESCE(
                     wix_links.pinned_sale_status, excluded.pinned_sale_status),
                 pinned_currency=COALESCE(
                     wix_links.pinned_currency, excluded.pinned_currency),
                 pinned_price_source=COALESCE(
                     wix_links.pinned_price_source, excluded.pinned_price_source),
                 updated_at=excluded.updated_at""",
            (dev_slug, site_id, collection_id, item_id, link_state,
             last_sync_status, last_sync_error, last_synced_at,
             pinned.get("slug"), pinned.get("city"),
             pinned.get("sale_status"), pinned.get("currency"),
             pinned.get("price_source"), now, now),
        )
        row = conn.execute(
            "SELECT * FROM wix_links WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
    return dict(row)


def clear_wix_link_pins(dev_slug: str) -> None:
    """Drop the pinned identity so the next sync re-reads it from the target.

    Only for an operator who has deliberately changed the live item's slug or
    category; the sync never clears a pin on its own.
    """
    with transaction() as conn:
        conn.execute(
            """UPDATE wix_links SET pinned_slug=NULL, pinned_city=NULL,
                      pinned_sale_status=NULL, pinned_currency=NULL,
                      pinned_price_source=NULL, updated_at=?
               WHERE dev_slug=?""",
            (_now(), dev_slug),
        )


def get_wix_media_cache(dev_slug: str, source_key: str, *, site_id: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM wix_media_cache
           WHERE site_id=? AND dev_slug=? AND source_key=?""",
        (site_id, dev_slug, source_key),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    try:
        result["file"] = json.loads(result.pop("file_json"))
    except (TypeError, ValueError):
        result["file"] = {}
    return result


def list_wix_media_cache(dev_slug: str, *, site_id: str) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM wix_media_cache
           WHERE site_id=? AND dev_slug=? ORDER BY source_key""",
        (site_id, dev_slug),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["file"] = json.loads(item.pop("file_json"))
        except (TypeError, ValueError):
            item["file"] = {}
        result.append(item)
    return result


def save_wix_media_cache(dev_slug: str, source_key: str, *, site_id: str,
                         wix_image_uri: str, file_data: dict) -> dict:
    if not all((dev_slug, source_key, site_id, wix_image_uri)):
        raise ValueError("development, source, site, and Wix media URI are required")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO wix_media_cache
               (site_id, dev_slug, source_key, wix_image_uri, file_json, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(site_id, dev_slug, source_key) DO UPDATE SET
                 wix_image_uri=excluded.wix_image_uri, file_json=excluded.file_json,
                 updated_at=excluded.updated_at""",
            (site_id, dev_slug, source_key, wix_image_uri,
             json.dumps(file_data, sort_keys=True), now, now),
        )
        row = conn.execute(
            """SELECT * FROM wix_media_cache
               WHERE site_id=? AND dev_slug=? AND source_key=?""",
            (site_id, dev_slug, source_key),
        ).fetchone()
    result = dict(row)
    result["file"] = json.loads(result.pop("file_json"))
    return result


def get_wix_content_cache(dev_slug: str, source_hash: str) -> dict | None:
    row = get_conn().execute(
        "SELECT content_json FROM wix_content_cache WHERE dev_slug=? AND source_hash=?",
        (dev_slug, source_hash),
    ).fetchone()
    if not row:
        return None
    try:
        value = json.loads(row["content_json"])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def save_wix_content_cache(dev_slug: str, source_hash: str, content: dict) -> None:
    if not dev_slug or not source_hash or not isinstance(content, dict):
        raise ValueError("development, source hash, and generated Wix content are required")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO wix_content_cache
               (dev_slug, source_hash, content_json, created_at, updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 source_hash=excluded.source_hash,
                 content_json=excluded.content_json,
                 updated_at=excluded.updated_at""",
            (dev_slug, source_hash, json.dumps(content, sort_keys=True), now, now),
        )


def get_investment_analysis_cache(dev_slug: str, source_hash: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM investment_analysis_cache
           WHERE dev_slug=? AND source_hash=?""",
        (dev_slug, source_hash),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    try:
        result["result"] = json.loads(result.pop("result_json")) \
            if result.get("result_json") else None
    except (TypeError, ValueError):
        result["result"] = None
        result.pop("result_json", None)
    return result


def get_latest_investment_analysis_cache(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM investment_analysis_cache
           WHERE dev_slug=? ORDER BY updated_at DESC LIMIT 1""",
        (dev_slug,),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    try:
        result["result"] = json.loads(result.pop("result_json")) \
            if result.get("result_json") else None
    except (TypeError, ValueError):
        result["result"] = None
        result.pop("result_json", None)
    return result


def save_investment_analysis_cache(dev_slug: str, source_hash: str, *,
                                   status: str, result: dict | None = None,
                                   error: str | None = None) -> dict:
    if not dev_slug or not source_hash:
        raise ValueError("development and source hash are required")
    if status not in {"succeeded", "failed"}:
        raise ValueError("investment analysis status must be succeeded or failed")
    if status == "succeeded" and not isinstance(result, dict):
        raise ValueError("successful investment analysis requires a result")
    now = _now()
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True) \
        if result is not None else None
    with transaction() as conn:
        conn.execute(
            """INSERT INTO investment_analysis_cache
                   (dev_slug, source_hash, status, result_json, error, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(dev_slug, source_hash) DO UPDATE SET
                   status=excluded.status, result_json=excluded.result_json,
                   error=excluded.error, updated_at=excluded.updated_at""",
            (dev_slug, source_hash, status, encoded, (error or "")[:1000] or None,
             now, now),
        )
    return get_investment_analysis_cache(dev_slug, source_hash) or {}


# ── Pipeline jobs ─────────────────────────────────────────────────────────

def enqueue_job(job_type: str, dev_slug: str | None = None, *,
                requested_by: str | None = None,
                progress: dict | None = None,
                idempotency_key: str | None = None) -> dict:
    if job_type in RETIRED_JOB_TYPES:
        raise ValueError(f"{job_type} is retired: Webflow is disengaged")
    _require(job_type, JOB_TYPES, "job type")
    now = _now()
    progress_json = json.dumps(progress, sort_keys=True) if progress is not None else None
    with transaction() as conn:
        if job_type in {"publish_listing", "auto_update_listing", "sync_wix_listing"} and dev_slug:
            existing = conn.execute(
                """SELECT * FROM pipeline_jobs
                   WHERE dev_slug=? AND job_type=?
                     AND status IN ('queued', 'running')
                   ORDER BY id DESC LIMIT 1""",
                (dev_slug, job_type),
            ).fetchone()
            if existing:
                return dict(existing)
        if idempotency_key:
            existing = conn.execute(
                """SELECT * FROM pipeline_jobs
                   WHERE idempotency_key=? AND status IN ('queued', 'running')
                   ORDER BY id DESC LIMIT 1""",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return dict(existing)
        cur = conn.execute(
            """INSERT INTO pipeline_jobs
               (dev_slug, job_type, status, stage, progress_json, requested_by,
                idempotency_key, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (dev_slug, job_type, "queued", "queued", progress_json, requested_by,
             idempotency_key, now, now),
        )
        row = conn.execute(
            "SELECT * FROM pipeline_jobs WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        _append_pipeline_job_event(
            conn, row["id"], row["stage"] or "queued", row["status"],
            progress=progress, message="Job queued",
        )
    return dict(row)


def get_active_job(job_type: str, dev_slug: str) -> dict | None:
    """Return the current queued/running job for one development, if any."""
    row = get_conn().execute(
        """SELECT * FROM pipeline_jobs
           WHERE dev_slug=? AND job_type=?
             AND status IN ('queued', 'running')
           ORDER BY id DESC LIMIT 1""",
        (dev_slug, job_type),
    ).fetchone()
    return dict(row) if row else None


def get_job(job_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM pipeline_jobs WHERE id=?", (job_id,)
    ).fetchone()
    return dict(row) if row else None


def get_job_by_idempotency_key(idempotency_key: str) -> dict | None:
    """Return the latest job for a durable idempotency key, regardless of status."""
    row = get_conn().execute(
        "SELECT * FROM pipeline_jobs WHERE idempotency_key=? ORDER BY id DESC LIMIT 1",
        (idempotency_key,),
    ).fetchone()
    return dict(row) if row else None


def list_jobs(*, status: str | None = None, dev_slug: str | None = None,
              limit: int = 100, offset: int = 0) -> list[dict]:
    clauses = []
    values: list[object] = []
    if status:
        clauses.append("status=?")
        values.append(status)
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_conn().execute(
        f"SELECT * FROM pipeline_jobs{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (*values, limit, offset),
    ).fetchall()
    return [dict(row) for row in rows]


# Automatic Wix updates are queued from a publication delivery obligation
# (idempotency key `delivery:<revision>:wix`). Operator-triggered syncs use
# other keys, so this one predicate separates paced work from the rest.
_AUTOMATIC_WIX_JOB_SQL = (
    "job_type='sync_wix_listing' "
    "AND COALESCE(idempotency_key,'') LIKE 'delivery:%'"
)


def automatic_wix_pacing() -> dict:
    """Automatic Wix updates started in the last 24h and how many are waiting.

    `waiting` is the number of automatic updates still queued behind the cap;
    operator syncs are not paced and are not counted. Read-only: the worker's
    decision lives in :func:`claim_job`.
    """
    cap = config.WIX_AUTOMATIC_UPDATES_PER_DAY
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    conn = get_conn()
    started = conn.execute(
        f"""SELECT COUNT(*) FROM pipeline_jobs
             WHERE started_at >= ? AND {_AUTOMATIC_WIX_JOB_SQL}""",
        (cutoff,),
    ).fetchone()[0]
    waiting = conn.execute(
        f"""SELECT COUNT(*) FROM pipeline_jobs
             WHERE status='queued' AND {_AUTOMATIC_WIX_JOB_SQL}"""
    ).fetchone()[0]
    return {"cap": cap, "started_last_24h": int(started), "waiting": int(waiting)}


def claim_job() -> dict | None:
    conn = get_conn()
    now = _now()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Pace automatic Wix updates: a publication can queue a sync for every
        # listing it touched, and rewriting dozens of live pages in one day is
        # a bulk change nobody reviewed. Count the automatic updates started in
        # the last 24h (rolling window; ISO timestamps compare as text) and, at
        # the cap, take the oldest queued job that is not one of them. Skipped
        # updates stay queued for the next window — paced, never dropped.
        # cap <= 0 disables pacing.
        cap = config.WIX_AUTOMATIC_UPDATES_PER_DAY
        skip_automatic_wix = False
        if cap > 0:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            started = conn.execute(
                f"""SELECT COUNT(*) FROM pipeline_jobs
                     WHERE started_at >= ? AND {_AUTOMATIC_WIX_JOB_SQL}""",
                (cutoff,),
            ).fetchone()[0]
            skip_automatic_wix = started >= cap
        where = "status='queued' AND (available_at IS NULL OR available_at <= ?)"
        params: list[object] = [now]
        if skip_automatic_wix:
            where += f" AND NOT ({_AUTOMATIC_WIX_JOB_SQL})"
        row = conn.execute(
            f"SELECT * FROM pipeline_jobs WHERE {where} ORDER BY id LIMIT 1",
            params,
        ).fetchone()
        if not row:
            conn.commit()
            return None
        conn.execute(
            """UPDATE pipeline_jobs SET status='running', stage='started',
                      attempts=attempts+1, started_at=COALESCE(started_at,?),
                      heartbeat_at=?, lease_expires_at=?, updated_at=?
                  WHERE id=? AND status='queued'""",
            (now, now, (datetime.now(timezone.utc) + timedelta(seconds=1800)).isoformat(),
             now, row["id"]),
        )
        _append_pipeline_job_event(
            conn, row["id"], "started", "running", message="Job claimed by worker",
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM pipeline_jobs WHERE id=?", (row["id"],)).fetchone())
    except Exception:
        conn.rollback()
        raise


def requeue_stale_jobs(stale_after_seconds: int = 1800) -> int:
    """Return abandoned worker jobs to the queue after a lease expires."""
    if stale_after_seconds < 1:
        raise ValueError("stale_after_seconds must be positive")
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)).isoformat()
    with transaction() as conn:
        stale_rows = conn.execute(
            "SELECT id FROM pipeline_jobs WHERE status='running' AND updated_at < ?",
            (cutoff,),
        ).fetchall()
        cur = conn.execute(
            """UPDATE pipeline_jobs
                  SET status='queued', stage='stale_requeued',
                      error='worker lease expired', heartbeat_at=NULL,
                      lease_expires_at=NULL, available_at=NULL, updated_at=?
                WHERE status='running' AND updated_at < ?""",
            (_now(), cutoff),
        )
        for row in stale_rows:
            _append_pipeline_job_event(
                conn, row["id"], "stale_requeued", "queued",
                message="Worker lease expired; job returned to queue",
                error="worker lease expired",
            )
    return cur.rowcount


def update_job(job_id: int, *, stage: str | None = None,
               progress: dict | None = None, error: str | None = None,
               status: str | None = None, worker_id: str | None = None,
               message: str | None = None) -> bool:
    if status is not None:
        _require(status, JOB_STATUSES, "job status")
    now = _now()
    updates: dict[str, object] = {"updated_at": now}
    if stage is not None:
        updates["stage"] = stage
    if progress is not None:
        updates["progress_json"] = json.dumps(progress, sort_keys=True)
    if error is not None:
        updates["error"] = error
    if status is not None:
        updates["status"] = status
        if status == "running":
            updates["heartbeat_at"] = now
            updates["lease_expires_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=1800)
            ).isoformat()
        if status in {"succeeded", "failed", "review_required", "cancelled"}:
            updates["finished_at"] = now
            updates["heartbeat_at"] = now
            updates["lease_expires_at"] = None
    elif stage is not None or progress is not None:
        # A worker update is also a heartbeat. Keep the lease alive without
        # requiring every existing caller to learn a new API first.
        updates["heartbeat_at"] = now
        updates["lease_expires_at"] = (
            datetime.now(timezone.utc) + timedelta(seconds=1800)
        ).isoformat()
    if worker_id is not None:
        updates["worker_id"] = worker_id
    sets = ", ".join(f"{key}=?" for key in updates)
    values = [updates[key] for key in updates]
    values.append(job_id)
    with transaction() as conn:
        cur = conn.execute(f"UPDATE pipeline_jobs SET {sets} WHERE id=?", values)
        if cur.rowcount:
            current = conn.execute(
                "SELECT * FROM pipeline_jobs WHERE id=?", (job_id,)
            ).fetchone()
            event_progress = progress
            if event_progress is None:
                event_progress = _decode_json(current["progress_json"])
            _append_pipeline_job_event(
                conn, job_id, current["stage"] or stage or "updated",
                current["status"], progress=event_progress, message=message,
                error=error,
            )
    return cur.rowcount > 0


def retry_job(job_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE pipeline_jobs SET status='queued', stage='retry_queued',
                      error=NULL, finished_at=NULL, heartbeat_at=NULL,
                      lease_expires_at=NULL, available_at=NULL, updated_at=?
                    WHERE id=? AND status='failed'""",
            (_now(), job_id),
        )
        if cur.rowcount:
            _append_pipeline_job_event(
                conn, job_id, "retry_queued", "queued", message="Job retry queued",
            )
    return cur.rowcount > 0


def defer_job(job_id: int, *, delay_seconds: int, progress: dict | None = None,
              error: str | None = None, stage: str = "provider_unavailable",
              message: str | None = None) -> dict | None:
    """Return a running job to the queue, not claimable until the delay elapses.

    Used for transient provider outages: the same row keeps its idempotency key
    and active-job uniqueness, so a deferred retry cannot create a second job
    or be claimed early. Operators can still retry/resume past the delay through
    the normal paths, which clear `available_at`.
    """
    delay_seconds = int(delay_seconds)
    if delay_seconds < 0:
        raise ValueError("delay_seconds must not be negative")
    now = _now()
    available_at = (
        datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
    ).isoformat()
    progress_json = json.dumps(progress, sort_keys=True) if progress is not None else None
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE pipeline_jobs SET status='queued', stage=?,
                      progress_json=COALESCE(?, progress_json), error=?,
                      available_at=?, finished_at=NULL, heartbeat_at=NULL,
                      lease_expires_at=NULL, updated_at=?
                    WHERE id=? AND status='running'""",
            (stage, progress_json, (error or "")[:1000] or None, available_at,
             now, job_id),
        )
        if not cur.rowcount:
            return None
        row = conn.execute(
            "SELECT * FROM pipeline_jobs WHERE id=?", (job_id,)
        ).fetchone()
        event_progress = progress if progress is not None else _decode_json(
            row["progress_json"])
        _append_pipeline_job_event(
            conn, job_id, stage, "queued", progress=event_progress,
            message=message or "Job deferred for provider backoff",
            error=(error or "")[:1000] or None,
        )
    return dict(row)


def resume_review_job(job_id: int, *, progress: dict | None = None,
                      message: str = "Review resolved; job requeued") -> bool:
    """Requeue a job paused for operator review without creating a duplicate."""
    progress_json = json.dumps(progress, sort_keys=True) if progress is not None else None
    now = _now()
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE pipeline_jobs SET status='queued', stage='review_resolved',
                      progress_json=COALESCE(?, progress_json), error=NULL,
                      finished_at=NULL, heartbeat_at=NULL, lease_expires_at=NULL,
                      available_at=NULL, updated_at=?
                    WHERE id=? AND status='review_required'""",
            (progress_json, now, job_id),
        )
        if cur.rowcount:
            row = conn.execute(
                "SELECT * FROM pipeline_jobs WHERE id=?", (job_id,)
            ).fetchone()
            event_progress = progress
            if event_progress is None:
                event_progress = _decode_json(row["progress_json"])
            _append_pipeline_job_event(
                conn, job_id, "review_resolved", "queued",
                progress=event_progress, message=message,
            )
    return cur.rowcount > 0


def list_crawl_targets(limit: int = 20) -> list[dict]:
    """Select the next batch of developments to crawl.

    Returns developments that:
      - have a Drive folder, AND
      - have NOT been completed yet (not in crawl_state as 'done').

    A dev is a target if it is either:
      - brand new (not in crawl_state at all), OR
      - was interrupted / failed (in crawl_state with status 'scanning' or
        'failed') — so a crawl stopped mid-way resumes where it left off,
        even if it already has partial documents (the per-file md5-skip
        logic finishes the rest).

    Excluding devs marked 'done' in `crawl_state` is what stops empty folders
    (a-nah-hunab, acanto, adora, ...) from reappearing in every batch — they
    were attempted, found empty, and marked done, so they must not be
    re-selected. Only genuinely new or incomplete devs are returned.
    """
    # limit=0 means "all" (no cap). SQL `LIMIT 0` would return nothing, so
    # omit the LIMIT clause entirely when 0.
    if limit and limit > 0:
        rows = get_conn().execute(
            """SELECT d.* FROM developments d
               WHERE d.lifecycle_state = 'active'
                 AND d.drive_folder_id IS NOT NULL AND d.drive_folder_id != ''
                 AND d.slug NOT IN (
                     SELECT dev_slug FROM crawl_state WHERE status = 'done'
                 )
               ORDER BY d.slug LIMIT ?""",
            (limit,),
        ).fetchall()
    else:
        rows = get_conn().execute(
            """SELECT d.* FROM developments d
               WHERE d.lifecycle_state = 'active'
                 AND d.drive_folder_id IS NOT NULL AND d.drive_folder_id != ''
                 AND d.slug NOT IN (
                     SELECT dev_slug FROM crawl_state WHERE status = 'done'
                 )
               ORDER BY d.slug""",
        ).fetchall()
    return [dict(r) for r in rows]

def count_developments() -> int:
    return get_conn().execute("SELECT COUNT(*) FROM developments").fetchone()[0]


def update_development_drive(slug: str, drive_url: str,
                             drive_folder_id: str) -> None:
    """Re-point a development to its correct Drive folder (cluster fix).

    Used by scripts/fix_cluster_folders.py to fix developments whose BaseTotal
    seed pointed at a shared parent (city/developer root) instead of their own
    sub-folder.
    """
    conn = get_conn()
    conn.execute(
        "UPDATE developments SET drive_url = ?, drive_folder_id = ?, updated_at = ? "
        "WHERE slug = ?",
        (drive_url, drive_folder_id, _now(), slug),
    )
    conn.commit()


def update_development_delivery(slug: str, delivery_date: str | None,
                                delivery_status: str | None) -> None:
    """Store the derived delivery_date / delivery_status on a development.

    Called each scan cycle after recomputing from the raw `delivery` string
    (see normalize.parse_delivery). Idempotent.
    """
    conn = get_conn()
    conn.execute(
        "UPDATE developments SET delivery_date = ?, delivery_status = ?, updated_at = ? WHERE slug = ?",
        (delivery_date, delivery_status, _now(), slug),
    )
    conn.commit()


def set_development_delivery_raw(slug: str, raw: str) -> None:
    """Persist the RAW delivery string on the developments row.

    The derived delivery_date/delivery_status are computed via
    normalize.parse_delivery by the caller (sync._apply_delivery) or
    recomputed each scan cycle by the scanner. Idempotent.
    """
    conn = get_conn()
    conn.execute(
        "UPDATE developments SET delivery = ?, updated_at = ? WHERE slug = ?",
        (raw, _now(), slug),
    )
    conn.commit()


# ── Documents ──────────────────────────────────────────────────────────────

def upsert_document(doc: dict) -> None:
    conn = get_conn()
    now = _now()
    conn.execute(
        """INSERT INTO documents
           (dev_slug, drive_file_id, drive_name, drive_path, doc_type, mime_type,
            size_bytes, md5, modified_time, local_path, public_url, text_path,
            text_chars, ocr_engine, extracted_at, fresh_tag, caption,
            caption_category, is_real_estate, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(dev_slug, drive_file_id) DO UPDATE SET
             drive_name=excluded.drive_name, drive_path=excluded.drive_path,
              doc_type=COALESCE(documents.doc_type_override, excluded.doc_type),
              mime_type=excluded.mime_type,
             size_bytes=excluded.size_bytes, md5=excluded.md5,
             modified_time=excluded.modified_time, local_path=excluded.local_path,
             public_url=excluded.public_url, text_path=excluded.text_path,
             text_chars=excluded.text_chars, ocr_engine=excluded.ocr_engine,
             extracted_at=excluded.extracted_at, fresh_tag=excluded.fresh_tag,
             caption=excluded.caption, caption_category=excluded.caption_category,
             is_real_estate=excluded.is_real_estate""",
        (
            doc["dev_slug"], doc["drive_file_id"], doc.get("drive_name"),
            doc.get("drive_path"), doc["doc_type"], doc.get("mime_type"),
            doc.get("size_bytes"), doc.get("md5"), doc.get("modified_time"),
            doc.get("local_path"), doc.get("public_url"), doc.get("text_path"),
            doc.get("text_chars"), doc.get("ocr_engine"), doc.get("extracted_at"),
            doc.get("fresh_tag"), doc.get("caption"), doc.get("caption_category"),
            doc.get("is_real_estate", 1), now,
        ),
    )
    conn.commit()


def get_documents(dev_slug: str) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM documents WHERE dev_slug = ? ORDER BY doc_type, drive_name",
        (dev_slug,),
    ).fetchall()
    return [dict(r) for r in rows]


def find_mappings_by_folder(folder_id: str, *, exclude_slug: str | None = None,
                           include_retired: bool = False) -> list[dict]:
    """Find proposed/verified ownership claims before creating a manual intake."""
    clauses = ["folder_id = ?"]
    values: list[object] = [folder_id]
    if not include_retired:
        clauses.append("mapping_state != 'retired'")
    if exclude_slug is not None:
        clauses.append("dev_slug != ?")
        values.append(exclude_slug)
    rows = get_conn().execute(
        f"""SELECT * FROM development_drive_mappings
            WHERE {' AND '.join(clauses)} ORDER BY revision DESC, id DESC""",
        values,
    ).fetchall()
    return [dict(row) for row in rows]


def find_developments_by_drive_folder(folder_id: str, *,
                                      exclude_slug: str | None = None) -> list[dict]:
    clauses = ["drive_folder_id = ?"]
    values: list[object] = [folder_id]
    if exclude_slug is not None:
        clauses.append("slug != ?")
        values.append(exclude_slug)
    rows = get_conn().execute(
        f"SELECT slug, name, lifecycle_state FROM developments WHERE {' AND '.join(clauses)}",
        values,
    ).fetchall()
    return [dict(row) for row in rows]


def get_document_by_drive_id(dev_slug: str, drive_file_id: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM documents WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    ).fetchone()
    return dict(row) if row else None


def update_document_type(dev_slug: str, drive_file_id: str, doc_type: str) -> bool:
    """Persist a post-extraction refinement of a document's classification."""
    cur = get_conn().execute(
        """UPDATE documents
              SET doc_type = COALESCE(doc_type_override, ?)
            WHERE dev_slug = ? AND drive_file_id = ?""",
        (doc_type, dev_slug, drive_file_id),
    )
    get_conn().commit()
    return cur.rowcount > 0


def set_document_public_visibility(dev_slug: str, drive_file_id: str,
                                   publicly_shareable: bool) -> bool:
    """Hide or restore one source file in public MCP/listing projections."""
    if not isinstance(publicly_shareable, bool):
        raise ValueError("publicly_shareable must be a boolean")
    cur = get_conn().execute(
        "UPDATE documents SET publicly_shareable=? WHERE dev_slug=? AND drive_file_id=?",
        (1 if publicly_shareable else 0, dev_slug, drive_file_id),
    )
    get_conn().commit()
    return cur.rowcount > 0


def update_extraction_type(dev_slug: str, drive_file_id: str, doc_type: str) -> bool:
    """Keep an extraction's source type aligned with its document row."""
    cur = get_conn().execute(
        "UPDATE extracted SET doc_type = ? WHERE dev_slug = ? AND drive_file_id = ?",
        (doc_type, dev_slug, drive_file_id),
    )
    get_conn().commit()
    return cur.rowcount > 0


def set_document_type_overrides(dev_slug: str, updates: list[dict]) -> list[dict]:
    """Apply reviewed document categories and align any stored extraction."""
    if not isinstance(updates, list) or not updates:
        raise ValueError("at least one document category is required")

    normalized = []
    seen = set()
    allowed = set(config.DOC_TYPES)
    for update in updates:
        if not isinstance(update, dict):
            raise ValueError("each document category must be an object")
        drive_file_id = str(update.get("drive_file_id") or "").strip()
        doc_type = str(update.get("doc_type") or "").strip()
        if not drive_file_id:
            raise ValueError("document id is required")
        if drive_file_id in seen:
            raise ValueError(f"duplicate document: {drive_file_id}")
        if doc_type not in allowed:
            raise ValueError(f"invalid document type: {doc_type!r}")
        seen.add(drive_file_id)
        normalized.append((drive_file_id, doc_type))

    with transaction() as conn:
        for drive_file_id, doc_type in normalized:
            current = conn.execute(
                """SELECT 1 FROM documents
                   WHERE dev_slug=? AND drive_file_id=?""",
                (dev_slug, drive_file_id),
            ).fetchone()
            if not current:
                raise ValueError(f"document not found: {drive_file_id}")
            conn.execute(
                """UPDATE documents
                      SET doc_type=?, doc_type_override=?
                    WHERE dev_slug=? AND drive_file_id=?""",
                (doc_type, doc_type, dev_slug, drive_file_id),
            )
            conn.execute(
                """UPDATE extracted SET doc_type=?
                    WHERE dev_slug=? AND drive_file_id=?""",
                (doc_type, dev_slug, drive_file_id),
            )
        rows = [
            conn.execute(
                """SELECT * FROM documents
                    WHERE dev_slug=? AND drive_file_id=?""",
                (dev_slug, drive_file_id),
            ).fetchone()
            for drive_file_id, _ in normalized
        ]
    return [dict(row) for row in rows]


def update_document_caption(dev_slug: str, drive_file_id: str,
                            category: str | None, caption: str | None) -> None:
    """Store the vision-model caption + category for an image document."""
    conn = get_conn()
    conn.execute(
        "UPDATE documents SET caption = ?, caption_category = ? WHERE dev_slug = ? AND drive_file_id = ?",
        (caption, category, dev_slug, drive_file_id),
    )
    conn.commit()


def update_document_real_estate(dev_slug: str, drive_file_id: str,
                                is_real_estate: bool) -> None:
    """Mark whether a vision-classified image is actually a property photo.

    Non-real-estate images (person, logo, event, document) are excluded from
    the gallery and trigger a fallback to find better ones.
    """
    conn = get_conn()
    conn.execute(
        "UPDATE documents SET is_real_estate = ? WHERE dev_slug = ? AND drive_file_id = ?",
        (1 if is_real_estate else 0, dev_slug, drive_file_id),
    )
    conn.commit()


def update_document_relevance(dev_slug: str, drive_file_id: str,
                              relevance: str | None) -> None:
    """Mark whether a document belongs to its development.

    relevance values: None (not audited), "keep" (belongs), "mismatch"
    (corporate/portfolio/other-project doc that doesn't belong), "review"
    (uncertain, needs a human).
    """
    conn = get_conn()
    conn.execute(
        "UPDATE documents SET relevance = ? WHERE dev_slug = ? AND drive_file_id = ?",
        (relevance, dev_slug, drive_file_id),
    )
    conn.commit()


def remove_document(dev_slug: str, drive_file_id: str) -> None:
    """Remove a document and everything it still says about the development.

    Used when a Drive file is deleted, so stale documents (e.g. old price
    lists) don't linger and get picked as the primary price. That includes the
    document's *current* `price_sqm` row: a removed price list must never be
    served as the development's price (plan §3), and deleting the row here is
    what makes the guarantee hold for consumers that read the table directly.

    `price_sqm_history` is deliberately kept (like the append-only
    `extraction_versions`, §3a 6.1): what the sheet said while it existed is
    history, not a current price. Its rows for the document are marked with
    `expired_at` (first removal time wins) and never deleted; history readers
    skip expired rows unless asked for them.
    """
    conn = get_conn()
    conn.execute(
        "DELETE FROM documents WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    )
    conn.execute(
        "DELETE FROM extracted WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    )
    conn.execute(
        "DELETE FROM price_sqm WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    )
    conn.execute(
        "UPDATE price_sqm_history SET expired_at = ? "
        "WHERE dev_slug = ? AND drive_file_id = ? AND expired_at IS NULL",
        (datetime.now(timezone.utc).isoformat(), dev_slug, drive_file_id),
    )
    conn.commit()


def count_documents() -> int:
    return get_conn().execute("SELECT COUNT(*) FROM documents").fetchone()[0]


# ── Append-only extraction versions (§3a 6.1) ──────────────────────────────

def _extraction_version_row(row) -> dict:
    result = dict(row)
    result["data"] = _decode_json(result.pop("data_json", None))
    return result


def get_extraction_versions(dev_slug: str,
                            drive_file_id: str | None = None) -> list[dict]:
    """Every recorded extraction for a development, oldest first.

    Append-only and never pruned, including after the document row itself is
    deleted. Pass `drive_file_id` to read one document's history.
    """
    if drive_file_id:
        rows = get_conn().execute(
            """SELECT * FROM extraction_versions
                WHERE dev_slug=? AND drive_file_id=?
                ORDER BY created_at, id""",
            (dev_slug, drive_file_id),
        ).fetchall()
    else:
        rows = get_conn().execute(
            """SELECT * FROM extraction_versions
                WHERE dev_slug=?
                ORDER BY created_at, id""",
            (dev_slug,),
        ).fetchall()
    return [_extraction_version_row(row) for row in rows]


def latest_extraction_version(dev_slug: str,
                              drive_file_id: str) -> dict | None:
    """The most recent recorded extraction for one document, or None."""
    row = get_conn().execute(
        """SELECT * FROM extraction_versions
            WHERE dev_slug=? AND drive_file_id=?
            ORDER BY created_at DESC, id DESC LIMIT 1""",
        (dev_slug, drive_file_id),
    ).fetchone()
    return _extraction_version_row(row) if row else None


def record_extraction_version(conn: sqlite3.Connection, *, dev_slug: str,
                              drive_file_id: str, doc_type: str,
                              document_hash: str | None, data: dict,
                              model: str | None, extractor_version: str,
                              now: str) -> None:
    """Append one version row on an open transaction, idempotently.

    `INSERT OR IGNORE` on the `(dev_slug, drive_file_id, document_hash,
    extractor_version)` unique key means re-saving the same extraction appends
    nothing; only changed content or a new extractor version adds a row.
    """
    conn.execute(
        """INSERT OR IGNORE INTO extraction_versions
           (dev_slug, drive_file_id, doc_type, document_hash, data_json, model,
            extractor_version, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (dev_slug, drive_file_id, doc_type, document_hash,
         json.dumps(data, ensure_ascii=False, sort_keys=True), model,
         extractor_version, now),
    )


# ── Model call log ─────────────────────────────────────────────────────────

def record_model_call(*, called_at: str | None = None, provider: str | None = None,
                      model: str | None = None, purpose: str | None = None,
                      dev_slug: str | None = None, ref: str | None = None,
                      prompt_tokens: int | None = None,
                      completion_tokens: int | None = None,
                      list_cost: float | None = None, ok: int = 1,
                      error: str | None = None) -> int:
    """Append one model-call row (success or failure) to ``model_calls``."""
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO model_calls
           (called_at, provider, model, purpose, dev_slug, ref,
            prompt_tokens, completion_tokens, list_cost, ok, error)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (called_at or _now(), provider, model, purpose, dev_slug, ref,
         prompt_tokens, completion_tokens, list_cost, 1 if ok else 0, error),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def model_spend(since_iso: str) -> dict:
    """Summarize `model_calls` at or after ``since_iso`` (UTC ISO timestamp)."""
    conn = get_conn()
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_calls'"
    ).fetchone()
    empty = {
        "since": since_iso, "available": bool(exists),
        "list_cost": 0.0, "total_list_cost": 0.0,
        "calls": 0, "call_count": 0,
        "by_purpose": {}, "by_model": {}, "rows": [],
    }
    if not exists:
        return empty
    rows = conn.execute(
        """SELECT purpose, model, COUNT(*) AS calls,
                  COALESCE(SUM(list_cost), 0.0) AS list_cost
             FROM model_calls
            WHERE called_at >= ?
            GROUP BY purpose, model
            ORDER BY list_cost DESC, calls DESC, purpose, model""",
        (since_iso,),
    ).fetchall()
    by_purpose: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    flat: list[dict] = []
    total_cost = 0.0
    total_calls = 0
    for row in rows:
        purpose = row["purpose"] if isinstance(row, sqlite3.Row) else row[0]
        model = row["model"] if isinstance(row, sqlite3.Row) else row[1]
        calls = row["calls"] if isinstance(row, sqlite3.Row) else row[2]
        cost = row["list_cost"] if isinstance(row, sqlite3.Row) else row[3]
        calls = int(calls or 0)
        cost = float(cost or 0.0)
        flat.append({"purpose": purpose, "model": model,
                     "calls": calls, "list_cost": cost})
        total_cost += cost
        total_calls += calls
        for bucket, key in ((by_purpose, purpose), (by_model, model)):
            label = key if key is not None else "(none)"
            item = bucket.setdefault(label, {"calls": 0, "list_cost": 0.0})
            item["calls"] += calls
            item["list_cost"] += cost
    total_cost = round(total_cost, 8)
    return {
        "since": since_iso, "available": True,
        "list_cost": total_cost, "total_list_cost": total_cost,
        "calls": total_calls, "call_count": total_calls,
        "by_purpose": by_purpose, "by_model": by_model, "rows": flat,
    }


# ── Leads ──────────────────────────────────────────────────────────────────

def add_lead(email: str, dev_slug: str | None, dev_name: str | None,
             query_text: str | None) -> int:
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO leads (email, dev_slug, dev_name, query_text, created_at) VALUES (?,?,?,?,?)",
        (email, dev_slug, dev_name, query_text, _now()),
    )
    conn.commit()
    return cur.lastrowid


def recent_lead(email: str, dev_slug: str | None, days: int) -> bool:
    """True if this email+dev was captured within the last N days."""
    conn = get_conn()
    row = conn.execute(
        """SELECT 1 FROM leads
           WHERE lower(email) = lower(?) AND dev_slug = ?
             AND created_at >= datetime('now', ?) LIMIT 1""",
        (email, dev_slug, f"-{days} days"),
    ).fetchone()
    return row is not None


def mark_lead_notified(lead_id: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE leads SET notified = 1 WHERE id = ?", (lead_id,))
    conn.commit()


# ── Crawl state ────────────────────────────────────────────────────────────

def set_crawl_state(slug: str, status: str, **fields) -> None:
    conn = get_conn()
    now = _now()
    existing = conn.execute(
        "SELECT * FROM crawl_state WHERE dev_slug = ?", (slug,)
    ).fetchone()
    if existing is None:
        conn.execute(
            """INSERT INTO crawl_state (dev_slug, status, started_at, updated_at)
               VALUES (?,?,?,?)""",
            (slug, status, now, now),
        )
    else:
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(
                f"UPDATE crawl_state SET status=?, {sets}, updated_at=? WHERE dev_slug=?",
                (status, *fields.values(), now, slug),
            )
        else:
            conn.execute(
                "UPDATE crawl_state SET status=?, updated_at=? WHERE dev_slug=?",
                (status, now, slug),
            )
    conn.commit()


def get_crawl_state(slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM crawl_state WHERE dev_slug = ?", (slug,)
    ).fetchone()
    return dict(row) if row else None


def list_crawl_state() -> list[dict]:
    rows = get_conn().execute("SELECT * FROM crawl_state ORDER BY dev_slug").fetchall()
    return [dict(r) for r in rows]


# ── Review queue ───────────────────────────────────────────────────────────

def add_review_item(parent_slug: str, name: str | None, folder_path: str | None,
                    reason: str) -> int:
    """Add a sub-development to the review queue (held until human review)."""
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO review_queue (parent_slug, name, folder_path, reason, created_at)
           VALUES (?,?,?,?,?)""",
        (parent_slug, name, folder_path, reason, _now()),
    )
    conn.commit()
    return cur.lastrowid


def list_review_queue(status: str | None = None) -> list[dict]:
    conn = get_conn()
    if status:
        rows = conn.execute(
            "SELECT * FROM review_queue WHERE status = ? ORDER BY created_at", (status,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM review_queue ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def mark_review_resolved(review_id: int, status: str = "resolved") -> None:
    conn = get_conn()
    conn.execute("UPDATE review_queue SET status = ? WHERE id = ?", (status, review_id))
    conn.commit()


# ── price/sqm (current state + history) ────────────────────────────────────

# Column name for each unit type in the price_sqm / price_sqm_history tables.
# Fixed closed set — the schema uses these exact columns.
PRICE_SQM_COLUMNS = [
    "studio", "price_1_bed", "price_2_bed", "price_3_bed", "price_4_bed",
    "penthouse", "villa", "general",
]

# Map the canonical unit-type key (as used in the LLM JSON: studio, 1_bed,
# 2_bed, ...) to the DB column name.
UNIT_TYPE_TO_COL = {
    "studio": "studio", "1_bed": "price_1_bed", "2_bed": "price_2_bed",
    "3_bed": "price_3_bed", "4_bed": "price_4_bed",
    "penthouse": "penthouse", "villa": "villa", "general": "general",
}


def _psqm_row(values: dict) -> list:
    """Map a unit-type-keyed values dict to the fixed column order."""
    return [values.get(k) for k in UNIT_TYPE_TO_COL]


def upsert_price_sqm(dev_slug: str, drive_file_id: str, currency: str | None,
                     values: dict, notes: str | None = None,
                     source_md5: str | None = None,
                     size_m2_min: float | None = None,
                     size_m2_max: float | None = None,
                     type_ranges_json: str | None = None,
                     units_json: str | None = None) -> None:
    """Upsert the CURRENT price/sqm state for a price list.

    `values` maps unit-type keys (studio, 1_bed, 2_bed, 3_bed, 4_bed,
    penthouse, villa) to a price/sqm number or None. Surface values are
    optional and stored as a normalized min/max unit range. `type_ranges_json`
    and `units_json` hold the per-type min/max price/size envelope and the
    transcribed unit rows. This is the "latest" row the MCP serves.
    """
    conn = get_conn()
    now = _now()
    if size_m2_min is None:
        size_m2_min = size_m2_max
    if size_m2_max is None:
        size_m2_max = size_m2_min
    cols = ["dev_slug", "drive_file_id", "currency", "notes", "source_md5",
            "created_at", "updated_at"] + PRICE_SQM_COLUMNS + [
                "size_m2_min", "size_m2_max",
                "type_ranges_json", "units_json"]
    # Build values from the canonical unit-type keys.
    row = [dev_slug, drive_file_id, currency, notes, source_md5, now, now]
    row += _psqm_row(values)
    row += [size_m2_min, size_m2_max, type_ranges_json, units_json]
    placeholders = ",".join("?" for _ in cols)
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in
                        ("dev_slug", "drive_file_id", "created_at",
                         "size_m2_min", "size_m2_max"))
    updates += ", size_m2_min=COALESCE(excluded.size_m2_min, price_sqm.size_m2_min), " \
               "size_m2_max=COALESCE(excluded.size_m2_max, price_sqm.size_m2_max)"
    conn.execute(
        f"""INSERT INTO price_sqm ({','.join(cols)}) VALUES ({placeholders})
            ON CONFLICT(dev_slug, drive_file_id) DO UPDATE SET
              {updates}""",
        row,
    )
    conn.commit()


def get_price_sqm(dev_slug: str, drive_file_id: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM price_sqm WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    ).fetchone()
    return dict(row) if row else None


def get_price_sqm_for_dev(dev_slug: str) -> list[dict]:
    """Raw current rows for a development, including rows of removed documents.

    This is the storage accessor, not the record: a row survives the removal of
    its document (`remove_document` deletes it, but older databases still carry
    such rows). Anything that *serves* a price must go through
    `price_sqm.current_prices`, which requires the document to still exist.
    """
    rows = get_conn().execute(
        """SELECT p.*, d.modified_time AS source_modified_time,
                  d.relevance AS source_relevance
             FROM price_sqm p
             LEFT JOIN documents d
               ON d.dev_slug = p.dev_slug AND d.drive_file_id = p.drive_file_id
            WHERE p.dev_slug = ?
            ORDER BY p.updated_at""",
        (dev_slug,),
    ).fetchall()
    return [dict(r) for r in rows]


def price_sqm_candidates(dev_slug: str, conn=None) -> list[dict]:
    """Price/sqm rows whose document is still in the folder.

    The projection (`price_sqm.current_prices`) turns these into the served
    price: it applies the effective document type (a manual override wins, so
    it cannot be filtered in SQL without repeating that rule) and drops audited
    mismatches. The inner join is the rule from the plan's §3 "current documents
    only": a row whose `documents` row is gone is not evidence, so it can never
    be served.

    The document supplies the first-appearance date (`documents.created_at`,
    which does not move on a re-upload), the source timestamps and the audit
    `relevance` flag.
    """
    cursor = (conn or get_conn()).execute(
        """SELECT p.*,
                  d.drive_name      AS source_drive_name,
                  d.doc_type        AS source_doc_type,
                  d.doc_type_override AS source_doc_type_override,
                  d.created_at      AS source_created_at,
                  d.modified_time   AS source_modified_time,
                  d.relevance       AS source_relevance
             FROM price_sqm p
             JOIN documents d
               ON d.dev_slug = p.dev_slug AND d.drive_file_id = p.drive_file_id
            WHERE p.dev_slug = ?
            ORDER BY p.updated_at""",
        (dev_slug,),
    )
    # A caller's own connection may not set `row_factory = sqlite3.Row`.
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def history_live_clause(conn, alias: str = "") -> str:
    """SQL condition that skips history rows of removed documents.

    ``expired_at`` arrives with the migration in `init_db`; a catalog the
    migration has not run on yet has no such column, so the condition is then
    empty rather than an error.
    """
    columns = {r[1] for r in conn.execute(
        "PRAGMA table_info(price_sqm_history)").fetchall()}
    if "expired_at" not in columns:
        return "1=1"
    return f"{alias + '.' if alias else ''}expired_at IS NULL"


def capture_price_sqm_history(dev_slug: str, dev_name: str | None,
                              drive_file_id: str, zone: str | None,
                              location: str | None, currency: str | None,
                              values: dict, notes: str | None = None,
                              source_md5: str | None = None,
                              captured_at: str | None = None,
                              size_m2_min: float | None = None,
                              size_m2_max: float | None = None,
                              type_ranges_json: str | None = None,
                              units_json: str | None = None) -> None:
    """Append a price/sqm snapshot to history (for charts / quant analysis).

    Callers decide whether a snapshot is warranted (e.g. only when the value
    changed). Each row is timestamped and stamped with the dev's zone/location
    so we can aggregate "avg 1-bed price/m2 in Playa del Carmen" over time.
    """
    conn = get_conn()
    now = captured_at or _now()
    if size_m2_min is None:
        size_m2_min = size_m2_max
    if size_m2_max is None:
        size_m2_max = size_m2_min
    cols = ["dev_slug", "dev_name", "drive_file_id", "zone", "location",
            "currency", "notes", "source_md5", "captured_at"] + PRICE_SQM_COLUMNS + [
                "size_m2_min", "size_m2_max",
                "type_ranges_json", "units_json"]
    row = [dev_slug, dev_name, drive_file_id, zone, location, currency, notes,
           source_md5, now]
    row += _psqm_row(values)
    row += [size_m2_min, size_m2_max, type_ranges_json, units_json]
    placeholders = ",".join("?" for _ in cols)
    conn.execute(
        f"INSERT INTO price_sqm_history ({','.join(cols)}) VALUES ({placeholders})",
        row,
    )
    conn.commit()


def get_price_sqm_history(dev_slug: str | None = None,
                          drive_file_id: str | None = None,
                          zone: str | None = None,
                          location: str | None = None,
                          unit_type: str | None = None,
                          limit: int = 1000,
                          include_expired: bool = False) -> list[dict]:
    """Query price/sqm history for charts.

    Filters: dev_slug, drive_file_id, zone, location (substring match on
    location), unit_type (studio|1_bed|2_bed|3_bed|4_bed|penthouse|villa|general).
    Returns rows ordered by captured_at with the requested unit_type column
    aliased to `value` for easy plotting.
    """
    col = UNIT_TYPE_TO_COL.get(unit_type or "")
    conn = get_conn()
    sql = "SELECT * FROM price_sqm_history WHERE 1=1"
    args = []
    if not include_expired:
        sql += " AND " + history_live_clause(conn)
    if dev_slug:
        sql += " AND dev_slug = ?"
        args.append(dev_slug)
    if drive_file_id:
        sql += " AND drive_file_id = ?"
        args.append(drive_file_id)
    if zone:
        sql += " AND zone = ?"
        args.append(zone)
    if location:
        sql += " AND lower(location) LIKE ?"
        args.append(f"%{location.lower()}%")
    sql += " ORDER BY captured_at DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if col:
            d["value"] = d.get(col)
            d["unit_type"] = unit_type
        out.append(d)
    return out


# ── Operations dashboard persistence ───────────────────────────────────────

def _decode_json(value):
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _append_pipeline_job_event(conn: sqlite3.Connection, job_id: int,
                               stage: str, status: str, *,
                               progress: dict | list | None = None,
                               message: str | None = None,
                               error: str | None = None) -> dict:
    sequence = conn.execute(
        "SELECT COALESCE(MAX(sequence), 0) + 1 FROM pipeline_job_events WHERE job_id=?",
        (job_id,),
    ).fetchone()[0]
    cur = conn.execute(
        """INSERT INTO pipeline_job_events
           (job_id, sequence, stage, status, progress_json, message, error, occurred_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (job_id, sequence, stage or "updated", status,
         json.dumps(progress, sort_keys=True) if progress is not None else None,
         message, error, _now()),
    )
    return dict(conn.execute(
        "SELECT * FROM pipeline_job_events WHERE id=?", (cur.lastrowid,)
    ).fetchone())


def get_job_events(job_id: int, *, after_event_id: int = 0,
                   limit: int = 100) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM pipeline_job_events
           WHERE job_id=? AND id>?
           ORDER BY id LIMIT ?""",
        (job_id, max(0, int(after_event_id)), max(1, min(int(limit), 500))),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["progress"] = _decode_json(item.pop("progress_json", None))
        result.append(item)
    return result


def recover_stale_scanner_runs(stale_after_seconds: int = 7200) -> int:
    """Fail running scanner runs whose worker stopped heartbeating."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(1, int(stale_after_seconds)))).isoformat()
    now = _now()
    with transaction() as conn:
        rows = conn.execute(
            """SELECT id FROM scanner_runs
               WHERE status='running'
                 AND COALESCE(heartbeat_at, updated_at, created_at) < ?""",
            (cutoff,),
        ).fetchall()
        if rows:
            conn.execute(
                """UPDATE scanner_runs
                   SET status='failed', stage='stale_recovery',
                       error_code='stale_heartbeat',
                       error='scanner worker heartbeat expired',
                       finished_at=?, heartbeat_at=?, updated_at=?
                   WHERE status='running'
                     AND COALESCE(heartbeat_at, updated_at, created_at) < ?""",
                (now, now, now, cutoff),
            )
            run_ids = tuple(row["id"] for row in rows)
            placeholders = ",".join("?" for _ in run_ids)
            conn.execute(
                f"""UPDATE scanner_run_targets
                    SET status='failed', stage='stale_recovery',
                        error_code='stale_scanner_run',
                        error='scanner run heartbeat expired',
                        finished_at=?, heartbeat_at=?
                    WHERE run_id IN ({placeholders})
                      AND status IN ('queued', 'running')""",
                (now, now, *run_ids),
            )
    for row in rows:
        record_change_event(
            "scanner_stale_recovered", "error", "scanner",
            f"Recovered stale scanner run #{row['id']}", run_id=row["id"],
            details={"cutoff": cutoff},
            dedupe_key=f"scanner_stale_recovered:{row['id']}",
        )
    return len(rows)


def create_scanner_run(trigger: str, *, requested_by: str | None = None) -> dict:
    _require(trigger, SCANNER_TRIGGERS, "scanner trigger")
    recover_stale_scanner_runs()
    now = _now()
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            """SELECT * FROM scanner_runs
               WHERE status IN ('queued', 'running')
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        if active:
            conn.commit()
            result = dict(active)
            result["already_active"] = True
            return result
        cur = conn.execute(
            """INSERT INTO scanner_runs
               (trigger, status, stage, requested_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?)""",
            (trigger, "queued", "queued", requested_by, now, now),
        )
        row = conn.execute(
            "SELECT * FROM scanner_runs WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        conn.commit()
        return dict(row)
    except sqlite3.IntegrityError:
        conn.rollback()
        active = conn.execute(
            """SELECT * FROM scanner_runs
               WHERE status IN ('queued', 'running')
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        if active:
            result = dict(active)
            result["already_active"] = True
            return result
        raise
    except Exception:
        conn.rollback()
        raise


def get_scanner_run(run_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM scanner_runs WHERE id=?", (run_id,)
    ).fetchone()
    return dict(row) if row else None


def get_active_scanner_run() -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM scanner_runs
           WHERE status IN ('queued', 'running')
           ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    return dict(row) if row else None


def claim_scanner_run(run_id: int, worker_id: str) -> bool:
    """Atomically claim a queued scanner run for one dedicated worker."""
    if not worker_id:
        raise ValueError("worker_id is required")
    now = _now()
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE scanner_runs
               SET status='running', stage='drive_preflight', worker_id=?,
                   started_at=?, heartbeat_at=?, updated_at=?
               WHERE id=? AND status='queued'""",
            (worker_id, now, now, now, run_id),
        )
    return cur.rowcount > 0


def list_scanner_runs(*, limit: int = 50, offset: int = 0) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM scanner_runs ORDER BY id DESC LIMIT ? OFFSET ?",
        (max(1, min(int(limit), 500)), max(0, int(offset))),
    ).fetchall()
    return [dict(row) for row in rows]


_SCANNER_RUN_FIELDS = {
    "stage", "requested_by", "worker_id", "roots_total", "roots_completed",
    "developments_observed", "new_developments", "files_observed", "files_added",
    "files_changed", "files_removed", "files_failed", "error_code", "error",
}


def update_scanner_run(run_id: int, *, status: str | None = None,
                       stage: str | None = None, **fields) -> bool:
    if status is not None:
        _require(status, SCANNER_STATUSES, "scanner status")
    unknown = set(fields) - _SCANNER_RUN_FIELDS
    if unknown:
        raise ValueError(f"unsupported scanner fields: {', '.join(sorted(unknown))}")
    now = _now()
    updates: dict[str, object] = {"updated_at": now}
    if status is not None:
        updates["status"] = status
    if stage is not None:
        updates["stage"] = stage
    updates.update(fields)
    if status == "running":
        updates["started_at"] = now
        updates["heartbeat_at"] = now
    elif status in {"succeeded", "failed", "cancelled"}:
        updates["finished_at"] = now
        updates["heartbeat_at"] = now
    elif status is None and (stage is not None or fields):
        updates["heartbeat_at"] = now
    values = [updates[key] for key in updates]
    values.append(run_id)
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE scanner_runs SET {', '.join(f'{key}=?' for key in updates)} WHERE id=?",
            values,
        )
    return cur.rowcount > 0


def heartbeat_scanner_run(run_id: int, *, stage: str | None = None,
                          worker_id: str | None = None, **counters) -> bool:
    fields = dict(counters)
    if worker_id is not None:
        fields["worker_id"] = worker_id
    return update_scanner_run(run_id, stage=stage, **fields)


def upsert_scanner_target(run_id: int, source_key: str, *,
                          dev_slug: str | None = None,
                          mapping_revision: int | None = None,
                          status: str = "queued", stage: str | None = None,
                          **fields) -> dict:
    if not source_key:
        raise ValueError("source_key is required")
    allowed = {
        "files_observed", "files_added", "files_changed", "files_removed",
        "images_added", "price_lists_added", "price_lists_changed", "error_code",
        "error", "started_at", "heartbeat_at", "finished_at",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unsupported scanner target fields: {', '.join(sorted(unknown))}")
    _require(status, SCANNER_STATUSES, "scanner target status")
    now = _now()
    values = {
        "dev_slug": dev_slug,
        "mapping_revision": mapping_revision,
        "status": status,
        "stage": stage,
        **fields,
    }
    if status == "running":
        values.setdefault("started_at", now)
        values["heartbeat_at"] = now
    elif status in {"succeeded", "failed", "cancelled"}:
        values.setdefault("finished_at", now)
    columns = ["run_id", "source_key", *values]
    params = [run_id, source_key, *(values[column] for column in values)]
    with transaction() as conn:
        conn.execute(
            f"""INSERT INTO scanner_run_targets ({', '.join(columns)})
                VALUES ({','.join('?' for _ in columns)})
                ON CONFLICT(run_id, source_key) DO UPDATE SET
                  {', '.join(f'{column}=excluded.{column}' for column in values)}""",
            params,
        )
        row = conn.execute(
            "SELECT * FROM scanner_run_targets WHERE run_id=? AND source_key=?",
            (run_id, source_key),
        ).fetchone()
    return dict(row)


def list_scanner_targets(run_id: int, *, limit: int = 1000) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM scanner_run_targets WHERE run_id=? ORDER BY source_key LIMIT ?",
        (run_id, max(1, min(int(limit), 10000))),
    ).fetchall()
    return [dict(row) for row in rows]


def upsert_source_membership(source_kind: str, source_key: str, *,
                             folder_id: str | None = None,
                             observed_name: str | None = None,
                             mapped_dev_slug: str | None = None,
                             payload_hash: str | None = None,
                             status: str = "observed", run_id: int | None = None,
                             observed_at: str | None = None) -> dict:
    if not source_kind or not source_key:
        raise ValueError("source_kind and source_key are required")
    _require(status, SOURCE_MEMBERSHIP_STATUSES, "source membership status")
    now = observed_at or _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO source_memberships
               (source_kind, source_key, folder_id, observed_name, mapped_dev_slug,
                payload_hash, first_seen_at, last_seen_at, last_seen_run_id,
                absent_since_at, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(source_kind, source_key) DO UPDATE SET
                 folder_id=COALESCE(excluded.folder_id, source_memberships.folder_id),
                 observed_name=COALESCE(excluded.observed_name, source_memberships.observed_name),
                 mapped_dev_slug=COALESCE(excluded.mapped_dev_slug, source_memberships.mapped_dev_slug),
                 payload_hash=COALESCE(excluded.payload_hash, source_memberships.payload_hash),
                 last_seen_at=excluded.last_seen_at, last_seen_run_id=excluded.last_seen_run_id,
                 absent_since_at=NULL, status=excluded.status""",
            (source_kind, source_key, folder_id, observed_name, mapped_dev_slug,
             payload_hash, now, now, run_id, None, status),
        )
        row = conn.execute(
            "SELECT * FROM source_memberships WHERE source_kind=? AND source_key=?",
            (source_kind, source_key),
        ).fetchone()
    return dict(row)


def mark_source_memberships_absent(source_kind: str, seen_keys: set[str], *,
                                   run_id: int | None = None,
                                   observed_at: str | None = None) -> int:
    now = observed_at or _now()
    with transaction() as conn:
        rows = conn.execute(
            "SELECT source_key FROM source_memberships WHERE source_kind=? AND status != 'ignored'",
            (source_kind,),
        ).fetchall()
        absent = [row["source_key"] for row in rows if row["source_key"] not in seen_keys]
        for source_key in absent:
            conn.execute(
                """UPDATE source_memberships
                   SET status='absent', absent_since_at=COALESCE(absent_since_at,?),
                       last_seen_run_id=COALESCE(?, last_seen_run_id)
                   WHERE source_kind=? AND source_key=? AND status != 'ignored'""",
                (now, run_id, source_kind, source_key),
            )
    return len(absent)


def list_source_memberships(*, source_kind: str | None = None,
                            status: str | None = None, limit: int = 1000) -> list[dict]:
    clauses, values = [], []
    if source_kind:
        clauses.append("source_kind=?")
        values.append(source_kind)
    if status:
        _require(status, SOURCE_MEMBERSHIP_STATUSES, "source membership status")
        clauses.append("status=?")
        values.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = get_conn().execute(
        f"SELECT * FROM source_memberships{where} ORDER BY last_seen_at DESC LIMIT ?",
        (*values, max(1, min(int(limit), 10000))),
    ).fetchall()
    return [dict(row) for row in rows]


def record_change_event(event_type: str, severity: str, source: str,
                        summary: str, *, dev_slug: str | None = None,
                        run_id: int | None = None, job_id: int | None = None,
                        details: dict | list | None = None,
                        dedupe_key: str | None = None,
                        occurred_at: str | None = None) -> dict:
    if not event_type or not severity or not source or not summary:
        raise ValueError("event_type, severity, source, and summary are required")
    now = occurred_at or _now()
    with transaction() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO change_events
               (dev_slug, event_type, severity, source, run_id, job_id, summary,
                details_json, dedupe_key, occurred_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, event_type, severity, source, run_id, job_id, summary,
             json.dumps(details, sort_keys=True) if details is not None else None,
             dedupe_key, now),
        )
        if cur.rowcount == 0 and dedupe_key:
            row = conn.execute(
                "SELECT * FROM change_events WHERE dedupe_key=?", (dedupe_key,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM change_events WHERE id=?", (cur.lastrowid,)
            ).fetchone()
    return dict(row)


def list_change_events(*, after_id: int = 0, dev_slug: str | None = None,
                       limit: int = 100) -> list[dict]:
    clauses = ["id > ?"]
    values: list[object] = [max(0, int(after_id))]
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    rows = get_conn().execute(
        f"SELECT * FROM change_events WHERE {' AND '.join(clauses)} ORDER BY id LIMIT ?",
        (*values, max(1, min(int(limit), 500))),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["details"] = _decode_json(item.pop("details_json", None))
        result.append(item)
    return result


def get_latest_change_event(*, dev_slug: str | None = None) -> dict | None:
    clauses, values = [], []
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    row = get_conn().execute(
        f"SELECT * FROM change_events{where} ORDER BY id DESC LIMIT 1", values
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["details"] = _decode_json(result.pop("details_json", None))
    return result


def count_change_events(*, dev_slug: str | None = None,
                        event_types: set[str] | None = None) -> int:
    clauses, values = [], []
    if dev_slug:
        clauses.append("dev_slug=?")
        values.append(dev_slug)
    if event_types:
        placeholders = ",".join("?" for _ in event_types)
        clauses.append(f"event_type IN ({placeholders})")
        values.extend(sorted(event_types))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return get_conn().execute(
        f"SELECT COUNT(*) FROM change_events{where}", values
    ).fetchone()[0]


def acknowledge_change_event(event_id: int, *, actor: str | None = None,
                             resolved: bool = False) -> bool:
    now = _now()
    with transaction() as conn:
        cur = conn.execute(
            f"""UPDATE change_events SET acknowledged_at=?, acknowledged_by=?
                {', resolved_at=?' if resolved else ''} WHERE id=?""",
            (now, actor, now, event_id) if resolved else (now, actor, event_id),
        )
    return cur.rowcount > 0


# ── Pulse wire storage ─────────────────────────────────────────────────────

def get_wire_state(key: str, default: str | None = None) -> str | None:
    row = get_conn().execute(
        "SELECT value FROM wire_state WHERE key=?", (key,)
    ).fetchone()
    return row["value"] if row else default


def set_wire_state(key: str, value: str) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO wire_state(key, value) VALUES(?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, str(value)),
        )


WIRE_EVENT_TERMINAL_STATUSES = {"processed", "excluded"}
WIRE_EVENT_OUTCOME_STATUSES = WIRE_EVENT_TERMINAL_STATUSES | {"blocked"}


def set_wire_event_outcome(event_id: int, dev_slug: str | None, status: str, *,
                           reason: str | None = None,
                           details: dict | None = None) -> None:
    """Persist the latest per-event result while retaining the last block reason."""
    if status not in WIRE_EVENT_OUTCOME_STATUSES:
        raise ValueError(f"invalid wire event outcome status: {status!r}")
    now = _now()
    encoded = json.dumps(details, ensure_ascii=False, sort_keys=True) if details is not None else None
    with transaction() as conn:
        conn.execute(
            """INSERT INTO wire_event_outcomes
                   (event_id, dev_slug, status, reason, details_json, attempts,
                    last_blocked_reason, last_blocked_details_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 1,
                       CASE WHEN ?='blocked' THEN ? ELSE NULL END,
                       CASE WHEN ?='blocked' THEN ? ELSE NULL END, ?, ?)
               ON CONFLICT(event_id) DO UPDATE SET
                   dev_slug=excluded.dev_slug,
                   status=excluded.status,
                   reason=excluded.reason,
                   details_json=excluded.details_json,
                   attempts=wire_event_outcomes.attempts + 1,
                   last_blocked_reason=CASE WHEN excluded.status='blocked'
                       THEN excluded.reason ELSE wire_event_outcomes.last_blocked_reason END,
                   last_blocked_details_json=CASE WHEN excluded.status='blocked'
                       THEN excluded.details_json ELSE wire_event_outcomes.last_blocked_details_json END,
                   updated_at=excluded.updated_at""",
            (int(event_id), dev_slug, status, reason, encoded,
             status, reason, status, encoded, now, now),
        )


def get_wire_event_outcome(event_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM wire_event_outcomes WHERE event_id=?", (int(event_id),)
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["details"] = _decode_json(result.pop("details_json", None))
    result["last_blocked_details"] = _decode_json(
        result.pop("last_blocked_details_json", None)
    )
    return result


def list_pending_wire_events(*, after_id: int = 0,
                             dev_slug: str | None = None,
                             limit: int = 500) -> list[dict]:
    """List unhandled events plus retryable blocks; fresh work comes first."""
    clauses = [
        "e.id > ?",
        "(o.event_id IS NULL OR o.status NOT IN ('processed', 'excluded'))",
    ]
    values: list[object] = [max(0, int(after_id))]
    if dev_slug:
        clauses.append("e.dev_slug=?")
        values.append(dev_slug)
    rows = get_conn().execute(
        f"""SELECT e.*, o.status AS wire_outcome_status
            FROM change_events AS e
            LEFT JOIN wire_event_outcomes AS o ON o.event_id=e.id
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE WHEN o.event_id IS NULL THEN 0 ELSE 1 END, e.id
            LIMIT ?""",
        (*values, max(1, min(int(limit), 500))),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["details"] = _decode_json(item.pop("details_json", None))
        result.append(item)
    return result


def advance_wire_event_cursor(current: int = 0) -> int:
    """Return the highest contiguous event ID with a terminal outcome.

    The wire cursor remains a global completion watermark. A later event may
    already have a terminal per-event outcome while an earlier event is
    blocked; the cursor only crosses that gap once the earlier event resolves.
    """
    cursor = max(0, int(current))
    conn = get_conn()
    first_pending = conn.execute(
        """SELECT MIN(e.id)
             FROM change_events AS e
             LEFT JOIN wire_event_outcomes AS o ON o.event_id=e.id
            WHERE e.id > ?
              AND (o.event_id IS NULL OR o.status NOT IN ('processed', 'excluded'))""",
        (cursor,),
    ).fetchone()[0]
    if first_pending is not None:
        return max(cursor, int(first_pending) - 1)
    latest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM change_events").fetchone()[0]
    return max(cursor, int(latest or 0))


def insert_wire_item(item: dict) -> bool:
    """Insert one wire item; returns False when the source identity exists."""
    required = ("source", "published_at", "category")
    missing = [k for k in required if not item.get(k)]
    if missing:
        raise ValueError(f"wire item missing required fields: {', '.join(missing)}")
    gallery = item.get("gallery")
    with transaction() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO wire_items
               (source, source_event_id, source_point_id, dev_slug,
                development_name, city, category, short_title, twitter_summary,
                html_body, main_image, image_alt, gallery_json, pdf_url,
                property_url, slug, published_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["source"],
                item.get("source_event_id"),
                item.get("source_point_id"),
                item.get("dev_slug"),
                item.get("development_name"),
                item.get("city"),
                item.get("category") or "General",
                item.get("short_title"),
                item.get("twitter_summary"),
                item.get("html_body"),
                item.get("main_image"),
                item.get("image_alt"),
                json.dumps(gallery, ensure_ascii=False) if gallery else None,
                item.get("pdf_url"),
                item.get("property_url"),
                item.get("slug"),
                item["published_at"],
                item.get("created_at") or _now(),
            ),
        )
    return cur.rowcount > 0


def list_wire_items(*, days: int = 30, limit: int = 50,
                    category: str | None = None,
                    after_id: int = 0) -> list[dict]:
    """Newest-first wire items inside the window (published_at is ISO-8601)."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))
              ).isoformat()
    clauses = ["published_at >= ?", "id > ?"]
    values: list[object] = [cutoff, max(0, int(after_id))]
    if category:
        clauses.append("LOWER(category)=LOWER(?)")
        values.append(category)
    rows = get_conn().execute(
        f"""SELECT * FROM wire_items WHERE {' AND '.join(clauses)}
            ORDER BY published_at DESC, id DESC LIMIT ?""",
        (*values, max(1, min(int(limit), 500))),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["gallery"] = _decode_json(item.pop("gallery_json", None)) or []
        result.append(item)
    return result


def count_wire_items() -> int:
    return get_conn().execute("SELECT COUNT(*) FROM wire_items").fetchone()[0]


def wire_items_missing_pdf(*, source: str = "mcp_generator",
                           limit: int = 500) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM wire_items
           WHERE source=? AND (pdf_url IS NULL OR pdf_url='')
           ORDER BY id DESC LIMIT ?""",
        (source, max(1, min(int(limit), 1000))),
    ).fetchall()
    return [dict(row) for row in rows]


def wire_items_missing_gallery(*, source: str = "mcp_generator",
                               limit: int = 500) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM wire_items
           WHERE source=? AND (gallery_json IS NULL OR gallery_json='' OR gallery_json='[]')
           ORDER BY id DESC LIMIT ?""",
        (source, max(1, min(int(limit), 1000))),
    ).fetchall()
    return [dict(row) for row in rows]


def update_wire_item_gallery(item_id: int, gallery: list[dict], *,
                             main_image: str | None = None,
                             image_alt: str | None = None) -> bool:
    encoded = json.dumps(gallery, ensure_ascii=False) if gallery else None
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE wire_items SET gallery_json=?,
                      main_image=COALESCE(?, main_image),
                      image_alt=COALESCE(?, image_alt)
               WHERE id=?""",
            (encoded, main_image, image_alt, item_id),
        )
    return cur.rowcount > 0


def update_wire_item_pdf(item_id: int, pdf_url: str) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE wire_items SET pdf_url=? WHERE id=?", (pdf_url, item_id))
    return cur.rowcount > 0


def wire_items_missing_property_url(*, source: str = "mcp_generator",
                                    limit: int = 500) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM wire_items
           WHERE source=? AND (property_url IS NULL OR property_url='')
           ORDER BY id DESC LIMIT ?""",
        (source, max(1, min(int(limit), 1000))),
    ).fetchall()
    return [dict(row) for row in rows]


def update_wire_item_property_url(item_id: int, property_url: str) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE wire_items SET property_url=? WHERE id=?",
            (property_url, item_id))
    return cur.rowcount > 0


# ── Market analytics storage (Qdrant replacements) ─────────────────────────

def upsert_city_brief(city_name: str, payload: dict) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO city_briefs(city_name, payload_json, updated_at)
               VALUES(?,?,?)
               ON CONFLICT(city_name) DO UPDATE SET
                 payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
            (city_name, json.dumps(payload, ensure_ascii=False, sort_keys=True), _now()),
        )


def get_city_brief(city_name: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM city_briefs WHERE city_name=?", (city_name,)
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    return result


def list_city_briefs(*, limit: int = 200) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM city_briefs ORDER BY updated_at DESC LIMIT ?",
        (max(1, min(int(limit), 1000)),),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["payload"] = _decode_json(item.pop("payload_json", None))
        out.append(item)
    return out


def insert_market_trend(city_name: str, payload: dict, *,
                        timestamp: int | None = None,
                        snapshot_date: str | None = None) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO market_trends
               (city_name, snapshot_date, timestamp, payload_json, created_at)
               VALUES(?,?,?,?,?)""",
            (city_name, snapshot_date, timestamp,
             json.dumps(payload, ensure_ascii=False, sort_keys=True), _now()),
        )


def latest_market_trend(city_name: str, *, within_seconds: int | None = None,
                        now_ts: int | None = None) -> dict | None:
    clauses = ["city_name=?"]
    values: list[object] = [city_name]
    if within_seconds is not None:
        clauses.append("timestamp IS NOT NULL AND timestamp >= ?")
        values.append((now_ts or int(time.time())) - int(within_seconds))
    row = get_conn().execute(
        f"""SELECT * FROM market_trends WHERE {' AND '.join(clauses)}
            ORDER BY timestamp DESC, id DESC LIMIT 1""",
        values,
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    return result


def set_development_market_stats(dev_slug: str, payload: dict) -> None:
    """Deprecated blob setter: writes the long-format row instead."""
    record_development_market_stats(
        dev_slug,
        payload.get("captured_at") or _now(),
        price_pps=payload.get("price_pps") or payload.get("calculated_pps"),
        benchmark_pps=payload.get("benchmark_pps"),
        benchmark_scope=payload.get("benchmark_scope") or payload.get("benchmark_used"),
        delta_pct=payload.get("delta_pct"),
        category=payload.get("category") or payload.get("primary_category"),
    )


def get_development_market_stats(dev_slug: str) -> dict | None:
    """Back-compat alias for the latest long-format market stats row."""
    return latest_development_market_stats(dev_slug)


# ── SOTA market data helpers ───────────────────────────────────────────────

def insert_price_observation(item: dict) -> bool:
    required = ("dev_slug", "unit_type", "currency", "captured_at")
    missing = [key for key in required if not item.get(key)]
    if missing:
        raise ValueError(f"price observation missing fields: {', '.join(missing)}")
    with transaction() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO price_observations
               (dev_slug, unit_type, currency, price_per_m2, price_total,
                size_m2_min, size_m2_max, observed_at, captured_at,
                source_drive_file_id, confidence, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["dev_slug"], item["unit_type"], item["currency"],
                item.get("price_per_m2"), item.get("price_total"),
                item.get("size_m2_min"), item.get("size_m2_max"),
                item.get("observed_at"), item["captured_at"],
                item.get("source_drive_file_id"), item.get("confidence"),
                item.get("created_at") or _now(),
            ),
        )
    return cur.rowcount > 0


def price_observations_for(dev_slug: str, unit_type: str | None = None,
                           limit: int = 500) -> list[dict]:
    clauses = ["dev_slug=?"]
    values: list[object] = [dev_slug]
    if unit_type:
        clauses.append("unit_type=?")
        values.append(unit_type)
    rows = get_conn().execute(
        f"""SELECT * FROM price_observations WHERE {' AND '.join(clauses)}
            ORDER BY captured_at DESC, id DESC LIMIT ?""",
        (*values, max(1, min(int(limit), 2000))),
    ).fetchall()
    return [dict(row) for row in rows]


def insert_market_snapshot(item: dict) -> bool:
    required = ("scope", "scope_key", "unit_type", "currency", "captured_at")
    missing = [key for key in required if not item.get(key)]
    if missing:
        raise ValueError(f"market snapshot missing fields: {', '.join(missing)}")
    with transaction() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO market_snapshots
               (scope, scope_key, unit_type, currency, captured_at,
                median_pps, mean_pps, min_pps, max_pps, observations,
                source, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["scope"], item["scope_key"], item["unit_type"],
                item["currency"], item["captured_at"], item.get("median_pps"),
                item.get("mean_pps"), item.get("min_pps"), item.get("max_pps"),
                int(item.get("observations") or 0),
                item.get("source") or "computed",
                item.get("created_at") or _now(),
            ),
        )
    return cur.rowcount > 0


def record_development_market_stats(dev_slug: str, captured_at: str, *,
                                    price_pps: float | None = None,
                                    benchmark_pps: float | None = None,
                                    benchmark_scope: str | None = None,
                                    delta_pct: float | None = None,
                                    category: str | None = None) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO development_market_stats
               (dev_slug, captured_at, price_pps, benchmark_pps,
                benchmark_scope, delta_pct, category, created_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug, captured_at) DO UPDATE SET
                 price_pps=COALESCE(excluded.price_pps, development_market_stats.price_pps),
                 benchmark_pps=COALESCE(excluded.benchmark_pps, development_market_stats.benchmark_pps),
                 benchmark_scope=COALESCE(excluded.benchmark_scope, development_market_stats.benchmark_scope),
                 delta_pct=COALESCE(excluded.delta_pct, development_market_stats.delta_pct),
                 category=COALESCE(excluded.category, development_market_stats.category)""",
            (dev_slug, captured_at, price_pps, benchmark_pps,
             benchmark_scope, delta_pct, category, _now()),
        )


def latest_development_market_stats(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        """SELECT * FROM development_market_stats WHERE dev_slug=?
           ORDER BY captured_at DESC LIMIT 1""",
        (dev_slug,),
    ).fetchone()
    return dict(row) if row else None


def record_market_signal(item: dict) -> bool:
    required = ("entity_type", "entity_key", "metric_key", "captured_at")
    missing = [key for key in required if not item.get(key)]
    if missing:
        raise ValueError(f"market signal missing fields: {', '.join(missing)}")
    with transaction() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO market_signals
               (entity_type, entity_key, metric_key, value_num, value_text,
                currency, observed_at, captured_at, source_drive_file_id,
                meta_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["entity_type"], item["entity_key"], item["metric_key"],
                item.get("value_num"), item.get("value_text"),
                item.get("currency"), item.get("observed_at"),
                item["captured_at"], item.get("source_drive_file_id"),
                json.dumps(item["meta"], sort_keys=True) if item.get("meta") else None,
                item.get("created_at") or _now(),
            ),
        )
    return cur.rowcount > 0


def backfill_developer_columns() -> None:
    """Add the developer columns to a table created before they existed.

    `CREATE TABLE IF NOT EXISTS` in `init_db` cannot add a column, so a shape
    change on an existing database needs its own pass. Kept separate and
    idempotent so it is safe to call on every start.
    """
    conn = get_conn()
    existing = {row[1] for row in conn.execute("PRAGMA table_info(developers)")}
    if not existing:
        return
    for column, definition in (("evidence_json", "TEXT"), ("as_of", "TEXT")):
        if column not in existing:
            conn.execute(f"ALTER TABLE developers ADD COLUMN {column} {definition}")
    conn.commit()


def save_developer_cv_read(*, dev_slug: str, drive_file_id: str, document_name: str,
                           payload: dict, prompt_version: str) -> dict:
    """Record one CV read, replacing a previous read of the same document."""
    if not drive_file_id:
        raise ValueError("a CV read needs the document it came from")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO developer_cv_reads
               (drive_file_id, dev_slug, document_name, payload_json, prompt_version, read_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(drive_file_id) DO UPDATE SET
                 dev_slug=excluded.dev_slug, document_name=excluded.document_name,
                 payload_json=excluded.payload_json,
                 prompt_version=excluded.prompt_version, read_at=excluded.read_at""",
            (drive_file_id, dev_slug, document_name,
             json.dumps(payload, sort_keys=True), prompt_version, now),
        )
    return {"drive_file_id": drive_file_id, "dev_slug": dev_slug}


def list_developer_cv_reads(*, prompt_version: str | None = None) -> list[dict]:
    sql = "SELECT * FROM developer_cv_reads"
    params: tuple = ()
    if prompt_version:
        sql += " WHERE prompt_version=?"
        params = (prompt_version,)
    result = []
    for row in get_conn().execute(sql + " ORDER BY read_at DESC", params):
        item = dict(row)
        item["payload"] = _decode_json(item.pop("payload_json", None)) or {}
        result.append(item)
    return result


def save_developer_finding(record: dict) -> dict:
    """Store one validated finding. Refuses a developer that does not exist.

    The validation itself lives in `developer_reputation.validate`, so the rules
    are in one place; this only persists a record that already passed them.
    """
    slug = str(record.get("developer_slug") or "")
    if not get_developer(slug):
        raise ValueError(f"unknown developer: {slug}")
    url = str(record.get("source_url") or "")
    if not url:
        raise ValueError("a finding needs a source_url")
    now = _now()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO developer_findings
               (developer_slug, category, source_kind, source_url, source_title,
                observed_at, summary, quote, language, published, reviewed_by,
                metadata_json, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(developer_slug, source_url) DO UPDATE SET
                 category=excluded.category, source_kind=excluded.source_kind,
                 source_title=excluded.source_title, observed_at=excluded.observed_at,
                 summary=excluded.summary, quote=excluded.quote,
                 language=excluded.language, metadata_json=excluded.metadata_json,
                 updated_at=excluded.updated_at""",
            (slug, record["category"], record["source_kind"], url,
             record["source_title"], record["observed_at"], record["summary"],
             record.get("quote") or None, record.get("language") or "en",
             1 if record.get("published") else 0, record.get("reviewed_by"),
             json.dumps(record.get("metadata") or {}, sort_keys=True), now, now),
        )
    return get_developer_finding(slug, url) or {}


def get_developer_finding(slug: str, url: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM developer_findings WHERE developer_slug=? AND source_url=?",
        (slug, url)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["metadata"] = _decode_json(item.pop("metadata_json", None)) or {}
    item["published"] = bool(item.get("published"))
    return item


def list_developer_findings(slug: str, *, published_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM developer_findings WHERE developer_slug=?"
    if published_only:
        sql += " AND published=1"
    sql += " ORDER BY observed_at DESC"
    result = []
    for row in get_conn().execute(sql, (slug,)):
        item = dict(row)
        item["metadata"] = _decode_json(item.pop("metadata_json", None)) or {}
        item["published"] = bool(item.get("published"))
        result.append(item)
    return result


def release_developer_finding(slug: str, url: str, *, reviewer: str) -> dict:
    """Mark one finding publishable. The reviewer is recorded, never inferred."""
    if not str(reviewer or "").strip():
        raise ValueError("releasing a finding requires the reviewer's identity")
    conn = get_conn()
    cur = conn.execute(
        "UPDATE developer_findings SET published=1, reviewed_by=?, updated_at=?"
        " WHERE developer_slug=? AND source_url=?",
        (str(reviewer).strip(), _now(), slug, url))
    conn.commit()
    if not cur.rowcount:
        raise ValueError(f"no finding for {slug} at {url}")
    return get_developer_finding(slug, url) or {}


def mark_development_source_stale(slug: str, *, reason: str, as_of: str | None,
                                  canonical_source: str) -> dict:
    """Record that a development's source stopped sharing. Never removes it.

    `data_state` becomes `frozen`, which is what the freshness gate reads to say
    "current information is not available". `lifecycle_state`, `seed_policy` and
    the drive mapping are deliberately untouched: the listing stays published and
    can recover the moment the source shares again.
    """
    now = _now()
    with transaction() as conn:
        row = conn.execute(
            "SELECT data_state, lifecycle_state FROM developments WHERE slug=?", (slug,)
        ).fetchone()
        if not row:
            raise ValueError(f"unknown development: {slug}")
        # Never resurrect an archived row: archival is an owner decision, and a
        # sync that flipped it back to active would undo one silently.
        if (row["lifecycle_state"] or "active") == "archived":
            return {"changed": False, "data_state": row["data_state"],
                    "reason": "archived by an owner; a source sync has no opinion"}
        conn.execute(
            """UPDATE developments SET data_state='frozen', updated_at=?
               WHERE slug=? AND COALESCE(data_state,'') != 'frozen'""",
            (now, slug),
        )
        conn.execute(
            """INSERT INTO development_source_state
               (dev_slug, state, reason, as_of, canonical_source, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 state=excluded.state, reason=excluded.reason, as_of=excluded.as_of,
                 canonical_source=excluded.canonical_source, updated_at=excluded.updated_at""",
            (slug, "stale", reason, as_of or now, canonical_source, now),
        )
    return {"changed": True, "data_state": "frozen", "reason": reason}


def mark_development_source_present(slug: str) -> dict:
    """Record that a development's source is sharing again, and unfreeze it."""
    now = _now()
    with transaction() as conn:
        row = conn.execute(
            "SELECT data_state FROM developments WHERE slug=?", (slug,)
        ).fetchone()
        if not row:
            raise ValueError(f"unknown development: {slug}")
        previous = str(row["data_state"] or "")
        if previous == "frozen":
            conn.execute(
                "UPDATE developments SET data_state='current', updated_at=? WHERE slug=?",
                (now, slug))
        conn.execute(
            """INSERT INTO development_source_state
               (dev_slug, state, reason, as_of, canonical_source, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(dev_slug) DO UPDATE SET
                 state=excluded.state, reason=excluded.reason, as_of=excluded.as_of,
                 updated_at=excluded.updated_at""",
            (slug, "present", "shared again in the latest crawl", now,
             str(conn.execute("SELECT COALESCE(canonical_source, source, '') FROM developments WHERE slug=?",
                              (slug,)).fetchone()[0] or ""), now),
        )
    return {"changed": previous == "frozen", "data_state": "current" if previous == "frozen" else previous}


def get_development_source_state(slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM development_source_state WHERE dev_slug=?", (slug,)).fetchone()
    return dict(row) if row else None


def db_development_exists(dev_slug: str) -> bool:
    return get_conn().execute(
        "SELECT 1 FROM developments WHERE slug=?", (dev_slug,)
    ).fetchone() is not None


def get_pipeline_state(dev_slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM development_pipeline_state WHERE dev_slug=?", (dev_slug,)
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    # Retained NOT NULL schema column, not a state: Webflow is retired (W3b).
    # Consumer state is computed on read from wix_links /
    # webflow_development_links, so this is never returned to a caller.
    result.pop("webflow_state", None)
    result["publication_action"] = _decode_json(result.get("publication_action"))
    return result


def upsert_pipeline_state(dev_slug: str, values: dict) -> dict:
    if not db_development_exists(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    allowed = {
        "city", "source_state", "source_last_seen_at", "source_last_success_at",
        "source_changes_count", "usable_images_count", "selected_images_count",
        "discovered_images_count", "mcp_blocker_count", "mcp_warning_count",
        "mcp_state", "mcp_draft_revision", "mcp_published_revision",
        "webflow_blocker_count", "webflow_draft_revision",
        "webflow_published_revision", "active_job_id", "publication_action",
        "publication_issue_count",
        "last_significant_change_at",
    }
    unknown = set(values) - allowed
    if unknown:
        raise ValueError(f"unsupported pipeline state fields: {', '.join(sorted(unknown))}")
    current = get_pipeline_state(dev_slug) or {}
    merged = {key: current.get(key) for key in allowed}
    merged.update(values)
    merged["source_state"] = merged.get("source_state") or "not_observed"
    merged["mcp_state"] = merged.get("mcp_state") or "blocked"
    # `development_pipeline_state.webflow_state` is a retained NOT NULL column
    # with no default. Webflow is retired and no consumer state is persisted
    # (W3b), so the write supplies an inert marker rather than a state, and
    # nothing reads it back (`get_pipeline_state` drops it, `list_pipeline_states`
    # does not select it).
    merged["webflow_state"] = RETAINED_WEBFLOW_STATE_COLUMN_VALUE
    for key in (
        "source_changes_count", "usable_images_count", "selected_images_count",
        "discovered_images_count", "mcp_blocker_count", "mcp_warning_count",
        "webflow_blocker_count", "publication_issue_count",
    ):
        merged[key] = merged.get(key) or 0
    if merged.get("publication_action") is not None:
        merged["publication_action"] = json.dumps(
            merged["publication_action"], sort_keys=True,
        ) if isinstance(merged["publication_action"], (dict, list)) else str(
            merged["publication_action"]
        )
    merged["updated_at"] = _now()
    columns = ["dev_slug", *merged]
    with transaction() as conn:
        conn.execute(
            f"""INSERT INTO development_pipeline_state ({', '.join(columns)})
                VALUES ({','.join('?' for _ in columns)})
                ON CONFLICT(dev_slug) DO UPDATE SET
                {', '.join(f'{key}=excluded.{key}' for key in merged)}""",
            [dev_slug, *(merged[column] for column in merged)],
        )
        conn.execute(
            "SELECT * FROM development_pipeline_state WHERE dev_slug=?", (dev_slug,)
        ).fetchone()
    return get_pipeline_state(dev_slug) or {}


def list_pipeline_states(*, q: str | None = None, city: str | None = None,
                         status: str | None = None, missing_field: str | None = None,
                         recent_change: bool | None = None,
                         source_state: str | None = None, mcp_state: str | None = None,
                         sort: str = "name",
                         direction: str = "asc", page: int = 1,
                         page_size: int = 50) -> dict:
    sort_map = {
        "name": "d.name", "city": "s.city", "last_change": "s.last_significant_change_at",
        "updated": "s.updated_at", "source": "s.source_state", "mcp": "s.mcp_state",
        "quick_wins": None,
    }
    if sort not in sort_map:
        raise ValueError(f"unsupported pipeline sort: {sort}")
    if direction.lower() not in {"asc", "desc"}:
        raise ValueError("direction must be asc or desc")
    clauses, values = [], []
    if q:
        clauses.append("(lower(d.name) LIKE ? OR lower(d.slug) LIKE ?)")
        values.extend([f"%{q.lower()}%", f"%{q.lower()}%"])
    if city:
        clauses.append("lower(COALESCE(s.city, d.location, d.zone, '')) = ?")
        values.append(city.lower())
    if status:
        if status in LIFECYCLE_STATES:
            clauses.append("COALESCE(d.lifecycle_state, 'active')=?")
            values.append(status)
        elif status == "source_changes":
            clauses.append("s.source_state='changes_available'")
        elif status == "ready_to_publish":
            clauses.append("json_extract(s.publication_action, '$.state') = 'ready'")
        elif status == "first_publish":
            clauses.append(
                "json_extract(s.publication_action, '$.automatic') IS NOT 1 "
                "AND json_extract(s.publication_action, '$.state') IN "
                "('ready', 'review_required', 'failed')"
            )
        elif status == "quick_fix":
            # These records have a single persisted publication blocker. They
            # are deliberately separate from the broad blocked queue so the
            # operator can clear easy work before opening complex reviews.
            clauses.append(
                "json_extract(s.publication_action, '$.state') = 'review_required' "
                "AND json_extract(s.publication_action, '$.automatic') IS NOT 1 "
                "AND COALESCE(s.publication_issue_count, -1) = 1"
            )
        elif status == "needs_attention":
            clauses.append(
                "(json_extract(s.publication_action, '$.state') = 'auto_blocked' "
                "OR (json_extract(s.publication_action, '$.state') = 'review_required' "
                "AND json_extract(s.publication_action, '$.automatic') IS NOT 1 "
                "AND COALESCE(s.publication_issue_count, -1) > 1))"
            )
        else:
            clauses.append("s.mcp_state=?")
            values.append(status)
    if missing_field:
        clauses.append("s.mcp_blocker_count > 0")
    if recent_change:
        clauses.append("s.last_significant_change_at IS NOT NULL")
    for field, value in (("s.source_state", source_state), ("s.mcp_state", mcp_state)):
        if value:
            clauses.append(f"{field}=?")
            values.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = get_conn()
    total = conn.execute(
        f"SELECT COUNT(*) FROM developments d LEFT JOIN development_pipeline_state s ON s.dev_slug=d.slug{where}",
        values,
    ).fetchone()[0]
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 100))
    state_columns = (
        "city", "source_state", "source_last_seen_at", "source_last_success_at",
        "source_changes_count", "usable_images_count", "selected_images_count",
        "discovered_images_count", "mcp_blocker_count", "mcp_warning_count",
        "mcp_state", "mcp_draft_revision", "mcp_published_revision",
        "webflow_blocker_count", "webflow_draft_revision",
        "webflow_published_revision", "active_job_id", "publication_action",
        "publication_issue_count",
        "last_significant_change_at",
        "updated_at",
    )
    select_state = ", ".join(f"s.{column} AS pipeline_{column}" for column in state_columns)
    if sort == "quick_wins":
        # Keep fully publishing-ready work at the top, then order review work
        # by distinct human fixes. This avoids favoring an MCP-ready record
        # whose Webflow action is still blocked over a true one-field fix.
        order_by = """
            CASE
              WHEN json_extract(s.publication_action, '$.state') = 'ready' THEN 0
              WHEN json_extract(s.publication_action, '$.state') = 'review_required' THEN 1
              WHEN json_extract(s.publication_action, '$.state') = 'failed'
                   AND json_extract(s.publication_action, '$.automatic') IS NOT 1 THEN 2
              WHEN json_extract(s.publication_action, '$.state') = 'auto_blocked' THEN 3
              WHEN json_extract(s.publication_action, '$.state') = 'publishing' THEN 4
              WHEN json_extract(s.publication_action, '$.state') = 'failed' THEN 5
              WHEN json_extract(s.publication_action, '$.state') IN ('auto_sync', 'published') THEN 6
              ELSE 7
            END ASC,
            COALESCE(s.publication_issue_count, 999) ASC,
            CASE WHEN s.active_job_id IS NULL THEN 0 ELSE 1 END ASC,
            s.last_significant_change_at DESC,
            lower(d.name) ASC,
            d.slug ASC
        """
    else:
        order_by = f"{sort_map[sort]} {direction.upper()}, d.slug ASC"
    rows = conn.execute(
        f"""SELECT d.*, {select_state} FROM developments d
            LEFT JOIN development_pipeline_state s ON s.dev_slug=d.slug{where}
            ORDER BY {order_by}
            LIMIT ? OFFSET ?""",
        (*values, page_size, (page - 1) * page_size),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["dev_slug"] = item["slug"]
        for column in state_columns:
            item[column] = item.pop(f"pipeline_{column}")
        item["publication_action"] = _decode_json(item.get("publication_action"))
        result.append(item)
    return {"total": total, "page": page, "page_size": page_size, "rows": result}


class RevisionConflict(RuntimeError):
    def __init__(self, current_revision: int):
        self.current_revision = current_revision
        super().__init__(f"draft revision conflict; current revision is {current_revision}")


def get_publication_draft(dev_slug: str, target: str, *,
                          draft_id: int | None = None) -> dict | None:
    _require(target, PUBLICATION_TARGETS, "publication target")
    if draft_id is not None:
        row = get_conn().execute(
            "SELECT * FROM publication_drafts WHERE id=? AND dev_slug=? AND target=?",
            (draft_id, dev_slug, target),
        ).fetchone()
    else:
        row = get_conn().execute(
            """SELECT * FROM publication_drafts
               WHERE dev_slug=? AND target=? ORDER BY revision DESC LIMIT 1""",
            (dev_slug, target),
        ).fetchone()
    if not row:
        return None
    result = dict(row)
    for column in ("generated_payload_json", "overrides_json", "effective_payload_json", "validation_json"):
        result[column[:-5]] = _decode_json(result.pop(column))
    return result


def save_publication_draft(dev_slug: str, target: str, *,
                           generated_payload: dict, overrides: dict,
                           effective_payload: dict, validation_result: dict,
                           content_hash: str, status: str = "draft",
                           expected_revision: int | None = None,
                           base_revision: int | None = None,
                           actor: str | None = None) -> dict:
    _require(target, PUBLICATION_TARGETS, "publication target")
    _require(status, PUBLICATION_DRAFT_STATUSES, "publication draft status")
    if not db_development_exists(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    if not content_hash:
        raise ValueError("content_hash is required")
    now = _now()
    with transaction() as conn:
        latest = conn.execute(
            """SELECT revision FROM publication_drafts
               WHERE dev_slug=? AND target=? ORDER BY revision DESC LIMIT 1""",
            (dev_slug, target),
        ).fetchone()
        current_revision = latest["revision"] if latest else 0
        if expected_revision is not None and int(expected_revision) != current_revision:
            raise RevisionConflict(current_revision)
        revision = current_revision + 1
        cur = conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, base_revision, generated_payload_json,
                overrides_json, effective_payload_json, validation_json, content_hash,
                status, created_by, updated_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, target, revision, base_revision,
             json.dumps(generated_payload, sort_keys=True),
             json.dumps(overrides, sort_keys=True),
             json.dumps(effective_payload, sort_keys=True),
             json.dumps(validation_result, sort_keys=True), content_hash, status,
             actor, actor, now, now),
        )
        row = conn.execute(
            "SELECT * FROM publication_drafts WHERE id=?", (cur.lastrowid,)
        ).fetchone()
    return get_publication_draft(dev_slug, target, draft_id=row["id"]) or {}


def update_publication_draft_status(draft_id: int, status: str) -> bool:
    _require(status, PUBLICATION_DRAFT_STATUSES, "publication draft status")
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE publication_drafts SET status=?, updated_at=? WHERE id=?",
            (status, _now(), draft_id),
        )
    return cur.rowcount > 0


def create_publication_revision(dev_slug: str, target: str, *, draft_id: int,
                                draft_revision: int, content_hash: str,
                                payload: dict, status: str = "queued",
                                remote_item_id: str | None = None,
                                remote_revision: str | None = None,
                                requested_by: str | None = None,
                                job_id: int | None = None,
                                error: str | None = None) -> dict:
    _require(target, PUBLICATION_TARGETS, "publication target")
    now = _now()
    with transaction() as conn:
        draft = conn.execute(
            """SELECT id, revision, content_hash FROM publication_drafts
               WHERE id=? AND dev_slug=? AND target=?""",
            (draft_id, dev_slug, target),
        ).fetchone()
        if not draft:
            raise ValueError("publication draft not found")
        if draft["revision"] != draft_revision or draft["content_hash"] != content_hash:
            raise RevisionConflict(draft["revision"])
        cur = conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
                status, remote_item_id, remote_revision, requested_by, job_id, error, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, target, draft_id, draft_revision, content_hash,
             json.dumps(payload, sort_keys=True), status, remote_item_id,
             remote_revision, requested_by, job_id, error, now),
        )
        row = conn.execute(
            "SELECT * FROM publication_revisions WHERE id=?", (cur.lastrowid,)
        ).fetchone()
    return _revision_generated_content(dict(row))


def _freeze_generated_content(
        generated_content: dict | None) -> tuple[str | None, str | None]:
    """Canonical JSON for the frozen public content, and its sha256.

    The hash is over exactly the bytes stored, so two equal dicts always produce
    the same hash regardless of insertion order, and a changed value always
    produces a different one. Omitted content stays NULL: "not frozen" is a
    different statement from "frozen, and empty".
    """
    if generated_content is None:
        return None, None
    if not isinstance(generated_content, dict):
        raise TypeError("generated_content must be a dict or None")
    body = json.dumps(generated_content, sort_keys=True, ensure_ascii=False)
    return body, hashlib.sha256(body.encode("utf-8")).hexdigest()


def _revision_generated_content(result: dict) -> dict:
    """Decode the frozen-content column on a revision dict, in place.

    The frozen bundle also carries the content flow's code-computed confidence
    and flow name; surfacing them as revision fields lets dashboards and the
    confidence report read a revision without re-parsing the bundle.
    """
    content = _decode_json(result.pop("generated_content_json", None))
    result["generated_content"] = content
    if isinstance(content, dict):
        result["confidence"] = content.get("confidence")
        result["flow"] = content.get("flow")
    else:
        result.setdefault("confidence", None)
        result.setdefault("flow", None)
    return result


def get_publication_revision(dev_slug: str, target: str, *, draft_id: int,
                             draft_revision: int, content_hash: str,
                             status: str = "succeeded") -> dict | None:
    """Return an existing publication for an exact immutable draft snapshot."""
    _require(target, PUBLICATION_TARGETS, "publication target")
    row = get_conn().execute(
        """SELECT * FROM publication_revisions
           WHERE dev_slug=? AND target=? AND draft_id=? AND draft_revision=?
             AND content_hash=? AND status=?
           ORDER BY id DESC LIMIT 1""",
        (dev_slug, target, draft_id, draft_revision, content_hash, status),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    result["review_omitted_fields"] = _decode_json(
        result.get("review_omitted_fields")) or []
    return _revision_generated_content(result)


def record_publication(dev_slug: str, target: str, *, payload: dict,
                       content_hash: str, remote_item_id: str | None = None,
                       remote_revision: str | None = None,
                       status: str = "succeeded",
                       requested_by: str | None = None,
                       job_id: int | None = None,
                       error: str | None = None) -> dict:
    """Record a completed publish for a target that has no editable draft.

    Adapters publish a computed field map straight to the target; they never
    produce a reviewable draft the way MCP and Webflow do. Their receipt still
    has to answer the two questions `docs/ARCHITECTURE.md` §5.1 asks: what was sent
    (`content_hash` + `payload`) and where it landed (`remote_item_id`).

    `publication_revisions.draft_id` is a non-null foreign key to a draft, so the
    receipt carries the immutable record it was built from: a single-row draft that
    is the field map itself. That keeps the schema honest — every revision points
    at exactly what was published — instead of inventing a sentinel id.
    """
    _require(target, PUBLICATION_TARGETS, "publication target")
    if not content_hash:
        raise ValueError("content_hash is required")
    if not db_development_exists(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    now = _now()
    with transaction() as conn:
        latest = conn.execute(
            """SELECT revision FROM publication_drafts
               WHERE dev_slug=? AND target=? ORDER BY revision DESC LIMIT 1""",
            (dev_slug, target),
        ).fetchone()
        revision = (latest["revision"] if latest else 0) + 1
        cur = conn.execute(
            """INSERT INTO publication_drafts
               (dev_slug, target, revision, base_revision, generated_payload_json,
                overrides_json, effective_payload_json, validation_json, content_hash,
                status, created_by, updated_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, target, revision, None,
             json.dumps(payload, sort_keys=True), json.dumps({}, sort_keys=True),
             json.dumps(payload, sort_keys=True),
             json.dumps({"valid": status == "succeeded", "adapter": target}, sort_keys=True),
             content_hash, "published", requested_by, requested_by, now, now),
        )
        draft_id = cur.lastrowid
        cur = conn.execute(
            """INSERT INTO publication_revisions
               (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
                status, remote_item_id, remote_revision, requested_by, job_id,
                error, published_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dev_slug, target, draft_id, revision, content_hash,
             json.dumps(payload, sort_keys=True), status, remote_item_id,
             remote_revision, requested_by, job_id, error,
             now if status == "succeeded" else None, now),
        )
        row = conn.execute(
            "SELECT * FROM publication_revisions WHERE id=?", (cur.lastrowid,)
        ).fetchone()
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    return _revision_generated_content(result)


def get_latest_publication_for_target(dev_slug: str, target: str) -> dict | None:
    """The most recent succeeded receipt for an adapter target, or None."""
    _require(target, PUBLICATION_TARGETS, "publication target")
    row = get_conn().execute(
        """SELECT * FROM publication_revisions
           WHERE dev_slug=? AND target=? AND status='succeeded'
           ORDER BY id DESC LIMIT 1""",
        (dev_slug, target),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    return result


def update_publication_revision(revision_id: int, *, status: str,
                                remote_item_id: str | None = None,
                                remote_revision: str | None = None,
                                job_id: int | None = None,
                                error: str | None = None) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE publication_revisions SET status=?, remote_item_id=COALESCE(?, remote_item_id),
                remote_revision=COALESCE(?, remote_revision), job_id=COALESCE(?, job_id),
                error=?, published_at=CASE WHEN ?='succeeded' THEN ? ELSE published_at END
                WHERE id=?""",
            (status, remote_item_id, remote_revision, job_id, error,
             status, _now(), revision_id),
        )
    return cur.rowcount > 0


def update_revision_generated_content(dev_slug: str, revision_id: int,
                                      generated_content: dict) -> bool:
    """Freeze the public content on a revision that already exists.

    Approved facts can be recorded before the description, title, SEO, notices
    and Spanish copy are written; this fills those in once they are approved.
    The revision is addressed by (development, id), so a caller holding one
    development's slug can never write another development's revision.
    """
    body, body_hash = _freeze_generated_content(generated_content)
    if body is None:
        raise ValueError("generated_content is required")
    with transaction() as conn:
        cur = conn.execute(
            """UPDATE publication_revisions
                  SET generated_content_json=?, generated_content_hash=?
                WHERE dev_slug=? AND id=?""",
            (body, body_hash, dev_slug, revision_id),
        )
        if cur.rowcount == 0:
            raise ValueError("publication revision not found for development")
    return True


def get_latest_publication_revision(dev_slug: str, target: str, *,
                                    status: str = "succeeded") -> dict | None:
    _require(target, PUBLICATION_TARGETS, "publication target")
    row = get_conn().execute(
        """SELECT * FROM publication_revisions
           WHERE dev_slug=? AND target=? AND status=?
           ORDER BY draft_revision DESC, id DESC LIMIT 1""",
        (dev_slug, target, status),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    result["review_omitted_fields"] = _decode_json(
        result.get("review_omitted_fields")) or []
    return _revision_generated_content(result)


# ── Durable delivery obligations (§3) ──────────────────────────────────────
#
# A publication revision is what was approved; a delivery obligation is what
# must still be delivered from it. They are created together (or repaired on
# replay), so "published" cannot mean "nothing was queued".

def get_publication_revision_by_id(revision_id: int) -> dict | None:
    """Return one stored publication revision, payload included."""
    row = get_conn().execute(
        "SELECT * FROM publication_revisions WHERE id=?", (revision_id,),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    result["review_omitted_fields"] = _decode_json(
        result.get("review_omitted_fields")) or []
    return _revision_generated_content(result)


def _insert_publication_revision(conn: sqlite3.Connection, dev_slug: str,
                                 target: str, payload: dict, content_hash: str, *,
                                 draft_id: int | None, draft_revision: int,
                                 status: str, remote_item_id: str | None,
                                 remote_revision: str | None,
                                 requested_by: str | None, job_id: int | None,
                                 error: str | None, now: str,
                                 review_input_hash: str | None = None,
                                 review_decision: str | None = None,
                                 review_override_reason: str | None = None,
                                 review_omitted_fields: list | None = None,
                                 generated_content: dict | None = None,
                                 ) -> sqlite3.Row:
    """Insert one revision on an open transaction, reusing an exact one.

    A replay of the same draft/revision/content hash reuses the stored row. If
    that row predates the frozen public content and the replay supplies it, the
    content is filled in on the existing row (first freeze wins) rather than
    creating a second row for the same approved facts.
    """
    body, body_hash = _freeze_generated_content(generated_content)
    existing = conn.execute(
        """SELECT * FROM publication_revisions
            WHERE dev_slug=? AND target=? AND draft_id=? AND draft_revision=?
              AND content_hash=?
            ORDER BY id DESC LIMIT 1""",
        (dev_slug, target, draft_id, draft_revision, content_hash),
    ).fetchone()
    if existing is not None:
        if existing["generated_content_json"] is None and body is not None:
            conn.execute(
                """UPDATE publication_revisions
                      SET generated_content_json=?, generated_content_hash=?
                    WHERE id=?""",
                (body, body_hash, existing["id"]),
            )
            existing = conn.execute(
                "SELECT * FROM publication_revisions WHERE id=?",
                (existing["id"],),
            ).fetchone()
        return existing
    cur = conn.execute(
        """INSERT INTO publication_revisions
           (dev_slug, target, draft_id, draft_revision, content_hash, payload_json,
            status, remote_item_id, remote_revision, requested_by, job_id,
            error, published_at, created_at,
            review_input_hash, review_decision, review_override_reason,
            review_omitted_fields, generated_content_json, generated_content_hash)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (dev_slug, target, draft_id, draft_revision, content_hash,
         json.dumps(payload, sort_keys=True), status, remote_item_id,
         remote_revision, requested_by, job_id, error,
         now if status == "succeeded" else None, now,
         review_input_hash, review_decision, review_override_reason,
         json.dumps(list(review_omitted_fields or [])), body, body_hash),
    )
    return conn.execute(
        "SELECT * FROM publication_revisions WHERE id=?", (cur.lastrowid,),
    ).fetchone()


def create_publication_with_deliveries(dev_slug: str, target: str, *,
                                       payload: dict, content_hash: str,
                                       delivery_targets,
                                       delivery_states: dict | None = None,
                                       delivery_errors: dict | None = None,
                                       draft_id: int | None = None,
                                       draft_revision: int | None = None,
                                       status: str = "succeeded",
                                       remote_item_id: str | None = None,
                                       remote_revision: str | None = None,
                                       requested_by: str | None = None,
                                       job_id: int | None = None,
                                       error: str | None = None,
                                       review_input_hash: str | None = None,
                                       review_decision: str | None = None,
                                       review_override_reason: str | None = None,
                                       review_omitted_fields: list | None = None,
                                       generated_content: dict | None = None,
                                       ) -> dict:
    """Create a revision and one delivery obligation per target, atomically.

    With `draft_id` the revision is bound to the approved draft (its revision and
    content hash are verified); without one a single-row draft is created for an
    adapter receipt, exactly as `record_publication` does. An exact existing
    revision is reused rather than duplicated, and obligations are written with
    `INSERT OR IGNORE`, so a replay after a crash between the revision and its
    obligations repairs the missing ones.

    `generated_content` is the exact public content the revision is approved
    with (description, title, SEO, notices, Spanish copy). It is frozen on the
    row as canonical JSON plus the sha256 of those bytes, so a delivery reads
    back what was approved instead of generating something new. Omitted, the
    revision stores NULL and behaves exactly as before.
    """
    _require(target, PUBLICATION_TARGETS, "publication target")
    if not content_hash:
        raise ValueError("content_hash is required")
    if not db_development_exists(dev_slug):
        raise ValueError(f"unknown development: {dev_slug}")
    states = delivery_states if isinstance(delivery_states, dict) else {}
    errors = delivery_errors if isinstance(delivery_errors, dict) else {}
    now = _now()
    with transaction() as conn:
        if draft_id is not None:
            draft = conn.execute(
                """SELECT id, revision, content_hash FROM publication_drafts
                   WHERE id=? AND dev_slug=? AND target=?""",
                (draft_id, dev_slug, target),
            ).fetchone()
            if not draft:
                raise ValueError("publication draft not found")
            if (int(draft["revision"]) != int(draft_revision)
                    or draft["content_hash"] != content_hash):
                raise RevisionConflict(draft["revision"])
            row = _insert_publication_revision(
                conn, dev_slug, target, payload, content_hash,
                draft_id=draft_id, draft_revision=int(draft["revision"]),
                status=status, remote_item_id=remote_item_id,
                remote_revision=remote_revision, requested_by=requested_by,
                job_id=job_id, error=error, now=now,
                review_input_hash=review_input_hash,
                review_decision=review_decision,
                review_override_reason=review_override_reason,
                review_omitted_fields=review_omitted_fields,
                generated_content=generated_content,
            )
        else:
            latest = conn.execute(
                """SELECT revision FROM publication_drafts
                   WHERE dev_slug=? AND target=? ORDER BY revision DESC LIMIT 1""",
                (dev_slug, target),
            ).fetchone()
            revision = (latest["revision"] if latest else 0) + 1
            cur = conn.execute(
                """INSERT INTO publication_drafts
                   (dev_slug, target, revision, base_revision, generated_payload_json,
                    overrides_json, effective_payload_json, validation_json,
                    content_hash, status, created_by, updated_by, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (dev_slug, target, revision, None,
                 json.dumps(payload, sort_keys=True), json.dumps({}, sort_keys=True),
                 json.dumps(payload, sort_keys=True),
                 json.dumps({"valid": status == "succeeded", "adapter": target},
                            sort_keys=True),
                 content_hash, "published", requested_by, requested_by, now, now),
            )
            row = _insert_publication_revision(
                conn, dev_slug, target, payload, content_hash,
                draft_id=cur.lastrowid, draft_revision=revision,
                status=status, remote_item_id=remote_item_id,
                remote_revision=remote_revision, requested_by=requested_by,
                job_id=job_id, error=error, now=now,
                review_input_hash=review_input_hash,
                review_decision=review_decision,
                review_override_reason=review_override_reason,
                review_omitted_fields=review_omitted_fields,
                generated_content=generated_content,
            )
        _insert_deliveries(conn, dev_slug, row["id"], delivery_targets,
                           states=states, errors=errors, now=now)
        deliveries = _deliveries_for(conn, dev_slug, row["id"])
    result = dict(row)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    return {"revision": _revision_generated_content(result),
            "deliveries": deliveries}


# The spec names this call `record_publication_with_deliveries`; the task names
# it `create_publication_with_deliveries`. One implementation, both names.
record_publication_with_deliveries = create_publication_with_deliveries


def _unique_delivery_targets(delivery_targets) -> list[str]:
    targets: list[str] = []
    for target in delivery_targets or []:
        name = str(target or "").strip()
        if name and name not in targets:
            targets.append(name)
    return targets


def _insert_deliveries(conn: sqlite3.Connection, dev_slug: str, revision_id: int,
                       delivery_targets, *, states: dict, errors: dict,
                       now: str) -> None:
    for target in _unique_delivery_targets(delivery_targets):
        _require(target, DELIVERY_TARGETS, "delivery target")
        state = str(states.get(target, "pending"))
        _require(state, DELIVERY_STATES, "delivery state")
        conn.execute(
            """INSERT OR IGNORE INTO publication_deliveries
               (dev_slug, revision_id, target, state, attempts, last_error,
                applied_revision, verified_at, created_at, updated_at)
               VALUES (?,?,?,?,0,?,?,?,?,?)""",
            (dev_slug, revision_id, target, state,
             errors.get(target), None, None, now, now),
        )


def _deliveries_for(conn: sqlite3.Connection, dev_slug: str,
                    revision_id: int | None = None) -> list[dict]:
    if revision_id is None:
        rows = conn.execute(
            """SELECT * FROM publication_deliveries
                WHERE dev_slug=? ORDER BY revision_id DESC, target""",
            (dev_slug,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM publication_deliveries
                WHERE dev_slug=? AND revision_id=? ORDER BY target""",
            (dev_slug, revision_id),
        ).fetchall()
    return [dict(row) for row in rows]


def ensure_publication_deliveries(dev_slug: str, revision_id: int,
                                  delivery_targets,
                                  delivery_states: dict | None = None,
                                  delivery_errors: dict | None = None) -> dict:
    """Repair/replay: make every needed obligation exist, without touching rows.

    `INSERT OR IGNORE` keyed on `(dev_slug, revision_id, target)` means an
    existing obligation keeps its state and attempts; only a missing one is
    created. Returns the revision row and its obligations.
    """
    states = delivery_states if isinstance(delivery_states, dict) else {}
    errors = delivery_errors if isinstance(delivery_errors, dict) else {}
    now = _now()
    with transaction() as conn:
        revision = conn.execute(
            "SELECT * FROM publication_revisions WHERE id=? AND dev_slug=?",
            (revision_id, dev_slug),
        ).fetchone()
        if revision is None:
            raise ValueError(f"unknown publication revision: {revision_id}")
        _insert_deliveries(conn, dev_slug, revision_id, delivery_targets,
                           states=states, errors=errors, now=now)
        deliveries = _deliveries_for(conn, dev_slug, revision_id)
    result = dict(revision)
    result["payload"] = _decode_json(result.pop("payload_json", None))
    return {"revision": result, "deliveries": deliveries}


def list_publication_deliveries(dev_slug: str,
                                revision_id: int | None = None) -> list[dict]:
    return _deliveries_for(get_conn(), dev_slug, revision_id)


def get_publication_delivery(dev_slug: str, revision_id: int,
                             target: str) -> dict | None:
    _require(target, DELIVERY_TARGETS, "delivery target")
    row = get_conn().execute(
        """SELECT * FROM publication_deliveries
            WHERE dev_slug=? AND revision_id=? AND target=?""",
        (dev_slug, revision_id, target),
    ).fetchone()
    return dict(row) if row else None


def get_delivery_hold(target: str) -> dict | None:
    """The active release hold for one consumer, if any."""
    row = get_conn().execute(
        "SELECT * FROM delivery_holds WHERE target=?", (target,)).fetchone()
    return dict(row) if row else None


def set_delivery_hold(target: str, *, reason: str | None = None,
                      actor: str | None = None) -> dict:
    """Hold a consumer: revisions still record what is owed, nothing dispatches.

    This is a release state, not a per-revision flag: it survives new
    publications, so an operator can publish approved facts while the consumer
    is deliberately not being written.
    """
    _require(target, DELIVERY_TARGETS, "delivery target")
    now = _now()
    reason_text = "held: " + str(reason or "release hold")
    with transaction() as conn:
        conn.execute(
            """INSERT INTO delivery_holds(target, reason, created_by, created_at)
                VALUES (?,?,?,?)
                ON CONFLICT(target) DO UPDATE SET
                    reason=excluded.reason, created_by=excluded.created_by,
                    created_at=excluded.created_at""",
            (target, reason, actor, now),
        )
        # Obligations written before the hold are owed too. Park every outstanding
        # one in `held` here, so the state on disk is the state of the release
        # (not only what the next dispatch would notice) and a release finds what
        # it must dispatch. `delivered` is included: that write landed, but its
        # verification would write again, and a release re-verifies it.
        # The original failure stays readable: parking is a release decision, not
        # a reason to forget why a delivery had failed.
        conn.execute(
            """UPDATE publication_deliveries
                  SET state='held',
                      last_error=CASE
                          WHEN last_error IS NULL OR last_error='' THEN ?
                          ELSE last_error || ' | ' || ?
                      END,
                      updated_at=?
                WHERE target=? AND state IN ('pending', 'failed', 'delivered')""",
            (reason_text, reason_text, now, target),
        )
    return get_delivery_hold(target) or {}


def clear_delivery_hold(target: str) -> bool:
    with transaction() as conn:
        cursor = conn.execute("DELETE FROM delivery_holds WHERE target=?", (target,))
    return bool(cursor.rowcount)


def list_delivery_holds() -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM delivery_holds ORDER BY target").fetchall()
    return [dict(row) for row in rows]


def held_deliveries(target: str) -> list[dict]:
    rows = get_conn().execute(
        """SELECT * FROM publication_deliveries
            WHERE target=? AND state='held' ORDER BY dev_slug, revision_id""",
        (target,)).fetchall()
    return [dict(row) for row in rows]


def mark_delivery(dev_slug: str, revision_id: int, target: str, *,
                  state: str | None = None, last_error: str | None = None,
                  applied_revision: int | None = None,
                  verified_at: str | None = None,
                  attempt: bool = False, clear_error: bool = False) -> dict | None:
    """Record an attempt and/or a state transition on one delivery obligation."""
    _require(target, DELIVERY_TARGETS, "delivery target")
    if state is not None:
        _require(state, DELIVERY_STATES, "delivery state")
    sets = ["updated_at=?"]
    params: list = [_now()]
    if state is not None:
        sets.append("state=?")
        params.append(state)
    if last_error is not None:
        sets.append("last_error=?")
        params.append(str(last_error)[:1000])
    if clear_error:
        sets.append("last_error=NULL")
    if applied_revision is not None:
        sets.append("applied_revision=?")
        params.append(int(applied_revision))
    if verified_at is not None:
        sets.append("verified_at=?")
        params.append(verified_at)
    if attempt:
        sets.append("attempts=attempts+1")
    params.extend([dev_slug, revision_id, target])
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE publication_deliveries SET {', '.join(sets)} "
            "WHERE dev_slug=? AND revision_id=? AND target=?",
            tuple(params),
        )
        row = conn.execute(
            """SELECT * FROM publication_deliveries
                WHERE dev_slug=? AND revision_id=? AND target=?""",
            (dev_slug, revision_id, target),
        ).fetchone()
    if cur.rowcount == 0:
        return None
    return dict(row) if row else None


# ── Helpers ────────────────────────────────────────────────────────────────

def slugify(name: str) -> str:
    """'404 Tulum' -> '404-tulum'; 'A-Nah Hunab' -> 'a-nah-hunab'."""
    import re
    s = re.sub(r"[^a-z0-9\s-]", "", name.lower())
    s = re.sub(r"[\s-]+", "-", s).strip("-")
    return s or "unknown"


def load_json(path: Path) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
