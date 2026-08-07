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
        conn = sqlite3.connect(str(config.CATALOG_DB), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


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
      - have NO documents yet, AND
      - have NOT been attempted yet (not in crawl_state).

    Excluding devs already in `crawl_state` is what stops empty folders
    (a-nah-hunab, acanto, adora, ...) from reappearing in every batch — they
    were attempted, found empty, and marked done, so they must not be
    re-selected. Only genuinely new devs are returned.
    """
    rows = get_conn().execute(
        """SELECT d.* FROM developments d
           WHERE d.drive_folder_id IS NOT NULL AND d.drive_folder_id != ''
             AND d.slug NOT IN (SELECT DISTINCT dev_slug FROM documents)
             AND d.slug NOT IN (SELECT DISTINCT dev_slug FROM crawl_state)
           ORDER BY d.slug LIMIT ?""",
        (limit,),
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


# ── Documents ──────────────────────────────────────────────────────────────

def upsert_document(doc: dict) -> None:
    conn = get_conn()
    now = _now()
    conn.execute(
        """INSERT INTO documents
           (dev_slug, drive_file_id, drive_name, drive_path, doc_type, mime_type,
            size_bytes, md5, modified_time, local_path, public_url, text_path,
            text_chars, ocr_engine, extracted_at, fresh_tag, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(dev_slug, drive_file_id) DO UPDATE SET
             drive_name=excluded.drive_name, drive_path=excluded.drive_path,
             doc_type=excluded.doc_type, mime_type=excluded.mime_type,
             size_bytes=excluded.size_bytes, md5=excluded.md5,
             modified_time=excluded.modified_time, local_path=excluded.local_path,
             public_url=excluded.public_url, text_path=excluded.text_path,
             text_chars=excluded.text_chars, ocr_engine=excluded.ocr_engine,
             extracted_at=excluded.extracted_at, fresh_tag=excluded.fresh_tag""",
        (
            doc["dev_slug"], doc["drive_file_id"], doc.get("drive_name"),
            doc.get("drive_path"), doc["doc_type"], doc.get("mime_type"),
            doc.get("size_bytes"), doc.get("md5"), doc.get("modified_time"),
            doc.get("local_path"), doc.get("public_url"), doc.get("text_path"),
            doc.get("text_chars"), doc.get("ocr_engine"), doc.get("extracted_at"),
            doc.get("fresh_tag"), now,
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