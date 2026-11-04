"""Persistence for newsletter drafts and content reuse.

Two small tables in the existing catalog database:

``hubspot_newsletter_drafts``
    One row per newsletter_id. The unique key is what stops two workers from
    cloning the same issue twice, and what lets a crashed run adopt the draft it
    already created instead of making another one.

``hubspot_newsletter_usage``
    Which listing and article IDs went into which issue, so the next issue
    prefers fresh content.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Iterable

from .. import config as mcp_config

log = logging.getLogger(__name__)

STATUS_PENDING = "PENDING"
STATUS_CLONING = "CLONING"
STATUS_CLONED = "CLONED"
STATUS_POPULATING = "POPULATING"
STATUS_VERIFIED = "VERIFIED"
STATUS_FAILED = "FAILED"
STATUS_DISCARDED = "DISCARDED"

SCHEMA = """
CREATE TABLE IF NOT EXISTS hubspot_newsletter_drafts (
    newsletter_id    TEXT PRIMARY KEY,
    hubspot_email_id TEXT,
    master_email_id  TEXT NOT NULL,
    content_hash     TEXT NOT NULL,
    status           TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 1,
    last_error       TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hubspot_newsletter_usage (
    newsletter_id TEXT NOT NULL,
    kind          TEXT NOT NULL,
    item_id       TEXT NOT NULL,
    used_at       TEXT NOT NULL,
    PRIMARY KEY (newsletter_id, kind, item_id)
);
CREATE INDEX IF NOT EXISTS idx_hubspot_usage_item
    ON hubspot_newsletter_usage(kind, item_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path=None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or mcp_config.CATALOG_DB), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def get_draft(newsletter_id: str, *, db_path=None) -> dict | None:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM hubspot_newsletter_drafts WHERE newsletter_id = ?",
            (newsletter_id,),
        ).fetchone()
    return dict(row) if row else None


def claim(newsletter_id: str, *, master_email_id: str, content_hash: str,
          db_path=None) -> bool:
    """Insert a PENDING row. False means another run already owns this issue."""
    now = _now()
    with connect(db_path) as conn:
        try:
            conn.execute(
                "INSERT INTO hubspot_newsletter_drafts "
                "(newsletter_id, master_email_id, content_hash, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (newsletter_id, master_email_id, content_hash, STATUS_PENDING, now, now),
            )
        except sqlite3.IntegrityError:
            return False
    return True


def update(newsletter_id: str, *, status: str | None = None, email_id: str | None = None,
           error: str | None = None, bump_attempts: bool = False, db_path=None) -> None:
    sets = ["updated_at = ?"]
    params: list = [_now()]
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if email_id is not None:
        sets.append("hubspot_email_id = ?")
        params.append(str(email_id))
    if error is not None:
        sets.append("last_error = ?")
        params.append(error[:2000])
    if bump_attempts:
        sets.append("attempts = attempts + 1")
    params.append(newsletter_id)
    with connect(db_path) as conn:
        conn.execute(
            f"UPDATE hubspot_newsletter_drafts SET {', '.join(sets)} WHERE newsletter_id = ?",
            params,
        )


def record_usage(newsletter_id: str, kind: str, item_ids: Iterable[str], *,
                 db_path=None) -> None:
    now = _now()
    rows = [(newsletter_id, kind, str(i), now) for i in item_ids if i]
    if not rows:
        return
    with connect(db_path) as conn:
        # A repopulated issue replaces its previous picks rather than adding to
        # them, otherwise a rerun would mark both sets as used.
        conn.execute(
            "DELETE FROM hubspot_newsletter_usage WHERE newsletter_id = ? AND kind = ?",
            (newsletter_id, kind),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO hubspot_newsletter_usage "
            "(newsletter_id, kind, item_id, used_at) VALUES (?, ?, ?, ?)",
            rows,
        )


def release_usage(newsletter_id: str, *, db_path=None) -> int:
    """Free the picks of an issue that was never sent, so they can be reused."""
    with connect(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM hubspot_newsletter_usage WHERE newsletter_id = ?",
            (newsletter_id,),
        )
        return cursor.rowcount


def unsent_issues(*, older_than_days: float, db_path=None) -> list[dict]:
    """Verified issues old enough that a human has either sent or abandoned them."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM hubspot_newsletter_drafts "
            "WHERE status = ? AND hubspot_email_id IS NOT NULL AND created_at < ? "
            "ORDER BY created_at",
            (STATUS_VERIFIED, cutoff),
        ).fetchall()
    return [dict(row) for row in rows]


def recently_used(kind: str, *, window_issues: int = 0, db_path=None) -> set[str]:
    """All used IDs by default; a positive window is an explicit reuse policy."""
    with connect(db_path) as conn:
        if window_issues <= 0:
            return {r[0] for r in conn.execute(
                "SELECT item_id FROM hubspot_newsletter_usage WHERE kind = ?", (kind,))}
        rows = conn.execute(
            "SELECT item_id FROM hubspot_newsletter_usage WHERE kind = ? AND newsletter_id IN ("
            "  SELECT newsletter_id FROM hubspot_newsletter_drafts "
            "  ORDER BY created_at DESC LIMIT ?)",
            (kind, max(1, window_issues)),
        ).fetchall()
    return {r["item_id"] for r in rows}
