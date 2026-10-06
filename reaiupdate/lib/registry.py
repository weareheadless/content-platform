"""
lib/registry.py — Development registry: maps development name → Google Drive URL.

This is the replacement for index.txt. Every development discovered by BaseTotal
sync gets an entry here BEFORE ingestion. Pipeline scripts read from here to
find the drive URL instead of parsing a flat file.

Usage:
    from lib.registry import set_registry, get_registry, list_registry

    set_registry("Soho Town", "https://drive.google.com/drive/folders/...")
    entry = get_registry("Soho Town")   # -> {"drive_url": "...", "status": "pending", ...}
    all   = list_registry()              # -> list of all entries
"""

import logging
import os
import sqlite3
import re
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DB_PATH = os.getenv("TASKS_DB_PATH", "data/tasks.db")


def _get_db() -> sqlite3.Connection:
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_db() -> None:
    conn = _get_db()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS registry (
                listing_slug TEXT PRIMARY KEY,
                listing_name TEXT NOT NULL,
                drive_url    TEXT NOT NULL,
                status       TEXT NOT NULL DEFAULT 'pending'
                              CHECK(status IN ('pending','dev_data_ready','ingested','error','dismissed')),
                created_at   TEXT NOT NULL,
                updated_at   TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_registry_status ON registry(status);
        """)
        conn.commit()
    except Exception:
        logger.exception("Failed to initialize registry table")
        raise
    finally:
        conn.close()


def _slug(name: str) -> str:
    """Normalize a development name into a lowercase slug (spaces, not underscores)."""
    return re.sub(r'\s+', ' ', name.strip().lower())


def set_registry(listing_name: str, drive_url: str, status: str = "pending") -> None:
    """Upsert a development into the registry."""
    slug = _slug(listing_name)
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_db()
    try:
        existing = conn.execute(
            "SELECT listing_slug FROM registry WHERE listing_slug = ?", (slug,)
        ).fetchone()

        if existing:
            conn.execute(
                """UPDATE registry SET drive_url = ?, status = ?, updated_at = ?
                   WHERE listing_slug = ?""",
                (drive_url, status, now, slug),
            )
        else:
            conn.execute(
                """INSERT INTO registry (listing_slug, listing_name, drive_url, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (slug, listing_name.strip(), drive_url, status, now, now),
            )
        conn.commit()
    except Exception:
        logger.exception("Failed to upsert registry entry for '%s'", listing_name)
        raise
    finally:
        conn.close()


def get_registry(listing_name: str) -> dict | None:
    """Look up a development by name. Returns None if not found.

    Returns a dict with keys: listing_slug, listing_name, drive_url, status, created_at, updated_at
    """
    slug = _slug(listing_name)
    conn = _get_db()
    try:
        row = conn.execute(
            "SELECT * FROM registry WHERE listing_slug = ?", (slug,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_registry(status: str | None = None) -> list[dict]:
    """Return all registry entries, optionally filtered by status."""
    conn = _get_db()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM registry WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM registry ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# Initialize the table on import
_init_db()
