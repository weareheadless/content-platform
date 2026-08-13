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
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config

# sqlite3 is thread-safe per-connection; the MCP server may serve concurrent
# requests, so each thread gets its own connection.
_local = threading.local()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    """Return a thread-local connection to the catalog DB."""
    conn = getattr(_local, "conn", None)
    if conn is None:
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

        CREATE TABLE IF NOT EXISTS documents (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            dev_slug        TEXT NOT NULL REFERENCES developments(slug) ON DELETE CASCADE,
            drive_file_id   TEXT NOT NULL,
            drive_name      TEXT,
            drive_path      TEXT,
            doc_type        TEXT NOT NULL,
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
            notes           TEXT,
            source_md5      TEXT,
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
            notes           TEXT,
            source_md5      TEXT,
            captured_at     TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_psqmhist_dev ON price_sqm_history(dev_slug, captured_at);
        CREATE INDEX IF NOT EXISTS idx_psqmhist_zone ON price_sqm_history(zone, captured_at);
        CREATE INDEX IF NOT EXISTS idx_psqmhist_loc  ON price_sqm_history(location, captured_at);
        """
    )
    conn.commit()

    # ── Migrations for existing DBs ──────────────────────────────────────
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
    if "delivery_date" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN delivery_date TEXT")
    if "delivery_status" not in dcols:
        conn.execute("ALTER TABLE developments ADD COLUMN delivery_status TEXT")

    # Phase 2: fresh_tag on documents (construction / showroom for images).
    doccols = {r[1] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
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

    # Phase 3: general column on price_sqm / price_sqm_history for unit
    # types without bedroom labels (e.g. unit codes like A-12, B-11).
    pscols = {r[1] for r in conn.execute("PRAGMA table_info(price_sqm)").fetchall()}
    if "general" not in pscols:
        conn.execute("ALTER TABLE price_sqm ADD COLUMN general REAL")
    pshcols = {r[1] for r in conn.execute("PRAGMA table_info(price_sqm_history)").fetchall()}
    if "general" not in pshcols:
        conn.execute("ALTER TABLE price_sqm_history ADD COLUMN general REAL")
    conn.commit()


# ── Developments ───────────────────────────────────────────────────────────

def upsert_development(dev: dict) -> None:
    conn = get_conn()
    now = _now()
    conn.execute(
        """INSERT INTO developments
           (slug, name, location, property_type, delivery, zone, marketer,
            drive_url, drive_folder_id, summary, price_range, unit_configs,
            status, last_verified, source, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(slug) DO UPDATE SET
             name=excluded.name, location=excluded.location,
             property_type=excluded.property_type, delivery=excluded.delivery,
             zone=excluded.zone, marketer=excluded.marketer,
             drive_url=excluded.drive_url, drive_folder_id=excluded.drive_folder_id,
             summary=excluded.summary, price_range=excluded.price_range,
             unit_configs=excluded.unit_configs, status=excluded.status,
             last_verified=excluded.last_verified, updated_at=excluded.updated_at""",
        (
            dev["slug"], dev["name"], dev.get("location"), dev.get("property_type"),
            dev.get("delivery"), dev.get("zone"), dev.get("marketer"),
            dev.get("drive_url"), dev.get("drive_folder_id"), dev.get("summary"),
            dev.get("price_range"), dev.get("unit_configs"), dev.get("status"),
            dev.get("last_verified"), dev.get("source", "basetotal"), now, now,
        ),
    )
    conn.commit()


def get_development(slug: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM developments WHERE slug = ?", (slug,)
    ).fetchone()
    return dict(row) if row else None


def get_development_by_name(name: str) -> dict | None:
    """Match by exact name, case-insensitive, then by slug."""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM developments WHERE lower(name) = lower(?)", (name,)
    ).fetchone()
    if row:
        return dict(row)
    row = conn.execute(
        "SELECT * FROM developments WHERE slug = ?", (slugify(name),)
    ).fetchone()
    return dict(row) if row else None


def list_developments(limit: int = 100, offset: int = 0) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM developments ORDER BY name LIMIT ? OFFSET ?", (limit, offset)
    ).fetchall()
    return [dict(r) for r in rows]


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
               WHERE d.drive_folder_id IS NOT NULL AND d.drive_folder_id != ''
                 AND d.slug NOT IN (
                     SELECT dev_slug FROM crawl_state WHERE status = 'done'
                 )
               ORDER BY d.slug LIMIT ?""",
            (limit,),
        ).fetchall()
    else:
        rows = get_conn().execute(
            """SELECT d.* FROM developments d
               WHERE d.drive_folder_id IS NOT NULL AND d.drive_folder_id != ''
                 AND d.slug NOT IN (
                     SELECT dev_slug FROM crawl_state WHERE status = 'done'
                 )
               ORDER BY d.slug""",
        ).fetchall()
    return [dict(r) for r in rows]

def count_developments() -> int:
    return get_conn().execute("SELECT COUNT(*) FROM developments").fetchone()[0]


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
             doc_type=excluded.doc_type, mime_type=excluded.mime_type,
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


def get_document_by_drive_id(dev_slug: str, drive_file_id: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM documents WHERE dev_slug = ? AND drive_file_id = ?",
        (dev_slug, drive_file_id),
    ).fetchone()
    return dict(row) if row else None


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


def remove_document(dev_slug: str, drive_file_id: str) -> None:
    """Remove a document (and its extraction) from the catalog.

    Used when a Drive file is deleted, so stale documents (e.g. old price
    lists) don't linger and get picked as the primary price.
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
    conn.commit()


def count_documents() -> int:
    return get_conn().execute("SELECT COUNT(*) FROM documents").fetchone()[0]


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
                     source_md5: str | None = None) -> None:
    """Upsert the CURRENT price/sqm state for a price list.

    `values` maps unit-type keys (studio, 1_bed, 2_bed, 3_bed, 4_bed,
    penthouse, villa) to a price/sqm number or None. Only the fixed columns
    are written. This is the "latest" row the MCP serves.
    """
    conn = get_conn()
    now = _now()
    cols = ["dev_slug", "drive_file_id", "currency", "notes", "source_md5",
            "created_at", "updated_at"] + PRICE_SQM_COLUMNS
    # Build values from the canonical unit-type keys.
    row = [dev_slug, drive_file_id, currency, notes, source_md5, now, now]
    row += _psqm_row(values)
    placeholders = ",".join("?" for _ in cols)
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in
                        ("dev_slug", "drive_file_id", "created_at"))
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
    rows = get_conn().execute(
        "SELECT * FROM price_sqm WHERE dev_slug = ? ORDER BY updated_at",
        (dev_slug,),
    ).fetchall()
    return [dict(r) for r in rows]


def capture_price_sqm_history(dev_slug: str, dev_name: str | None,
                              drive_file_id: str, zone: str | None,
                              location: str | None, currency: str | None,
                              values: dict, notes: str | None = None,
                              source_md5: str | None = None,
                              captured_at: str | None = None) -> None:
    """Append a price/sqm snapshot to history (for charts / quant analysis).

    Callers decide whether a snapshot is warranted (e.g. only when the value
    changed). Each row is timestamped and stamped with the dev's zone/location
    so we can aggregate "avg 1-bed price/m2 in Playa del Carmen" over time.
    """
    conn = get_conn()
    now = captured_at or _now()
    cols = ["dev_slug", "dev_name", "drive_file_id", "zone", "location",
            "currency", "notes", "source_md5", "captured_at"] + PRICE_SQM_COLUMNS
    row = [dev_slug, dev_name, drive_file_id, zone, location, currency, notes,
           source_md5, now]
    row += _psqm_row(values)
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
                          limit: int = 1000) -> list[dict]:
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