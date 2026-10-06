"""
lib/task_queue.py — SQLite-backed task queue for the REAI pipeline.

Central nervous system of the v2 architecture. Every event that needs human
attention (new developments, ingestion results, price changes, news alerts)
lands here. Pipeline scripts create tasks; app.py displays and manages them.

Usage:
    from lib.task_queue import create_task, list_tasks, update_task_status, get_task_stats

    # Pipeline scripts (standalone, no FastAPI dependency):
    task_id = create_task("basetotal", "new_development", "Santamar",
                          "New development on basetotal",
                          details={"drive_url": "https://..."})
    update_task_status(task_id, "in_progress")
    update_task_status(task_id, "completed", notes="Ingestion complete")
"""

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# Configurable via env var — default to data/tasks.db next to the app
DB_PATH = os.getenv("TASKS_DB_PATH", "data/tasks.db")

# ── Internal helpers ──────────────────────────────────────────────────────


def _get_db() -> sqlite3.Connection:
    """Open a connection to the task queue database.

    Ensures the parent directory exists, sets WAL mode for concurrent reads,
    and uses ``sqlite3.Row`` so results can be accessed by column name.
    """
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _init_db() -> None:
    """Create the ``tasks`` table and its indexes if they don't exist.

    Safe to call multiple times — uses ``CREATE TABLE IF NOT EXISTS``.
    Called once at module import time to ensure the schema is ready.
    """
    conn = _get_db()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id              TEXT PRIMARY KEY,       -- UUID v4
                source          TEXT NOT NULL,           -- basetotal | orchestrator | news_processor | price_updater | manual
                source_id       TEXT,                    -- optional reference (URL, script run ID)
                task_type       TEXT NOT NULL,           -- see enum in architecture doc
                listing         TEXT NOT NULL,           -- development_name (display form)
                listing_slug    TEXT NOT NULL,           -- normalized for dedup (lowercase, underscores → spaces)
                summary         TEXT NOT NULL,           -- one-liner for the UI
                details         TEXT,                    -- JSON blob with extra context
                status          TEXT NOT NULL DEFAULT 'pending'
                                      CHECK(status IN ('pending','in_progress','completed','dismissed')),
                priority        INTEGER DEFAULT 0,
                created_at      TEXT NOT NULL,           -- ISO 8601
                updated_at      TEXT,                    -- ISO 8601
                completed_at    TEXT,                    -- ISO 8601
                notes           TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_status  ON tasks(status);
            CREATE INDEX IF NOT EXISTS idx_tasks_listing ON tasks(listing_slug);
            CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);

            -- Enforce at most one pending task per (source, task_type, listing_slug)
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_dedup
                ON tasks(source, task_type, listing_slug)
                WHERE status = 'pending';
        """)
        conn.commit()
    except Exception:
        logger.exception("Failed to initialize task queue database")
        raise
    finally:
        conn.close()


# ── Public API ────────────────────────────────────────────────────────────


def make_slug(name: str) -> str:
    """Normalize a development name into a lowercase slug with spaces.

    This bridges the gap between basetotal "Aldea Kalan", dev_data filename
    ``Aldea_Kalan.json``, and Qdrant ``development_name`` "Aldea Kalan".
    """
    return name.strip().lower().replace("_", " ")


def create_task(
    source: str,
    task_type: str,
    listing: str,
    summary: str,
    details: dict | str | None = None,
    priority: int = 0,
) -> str:
    """Create a task, or update an existing pending one with the same dedup key.

    Dedup key: ``(source, task_type, listing_slug)`` where ``status = 'pending'``.
    If a matching pending task exists, its ``summary``, ``details``, ``priority``
    and ``listing`` are updated (the slug ties them together across name formats).

    Returns the task ID (new or existing).

    Parameters
    ----------
    source : str
        One of ``basetotal``, ``orchestrator``, ``news_processor``,
        ``price_updater``, ``manual``.
    task_type : str
        One of ``new_development``, ``update_development``,
        ``ingestion_complete``, ``ingestion_failed``, ``news_alert``,
        ``price_change``, ``data_check``, ``manual_review``.
    listing : str
        The development display name (e.g. "Aldea Kalan").
    summary : str
        Human-readable one-liner shown in the UI.
    details : dict or str or None
        Optional JSON-serialisable blob with extra context. If a dict is
        passed it is serialised automatically. A raw JSON string is stored
        as-is.
    priority : int
        Higher values = more urgent. Default 0.
    """
    listing_slug = make_slug(listing)
    details_json: str | None = (
        json.dumps(details) if isinstance(details, dict)
        else (details if isinstance(details, str) else None)
    )
    now = datetime.now(timezone.utc).isoformat()

    conn = _get_db()
    try:
        # ── Dedup: find existing pending task ──────────────────────────
        existing = conn.execute(
            """SELECT id FROM tasks
               WHERE source = ? AND task_type = ? AND listing_slug = ?
               AND status = 'pending'""",
            (source, task_type, listing_slug),
        ).fetchone()

        if existing is not None:
            task_id = existing["id"]
            conn.execute(
                """UPDATE tasks
                   SET summary = ?, details = ?, priority = ?,
                       updated_at = ?, listing = ?
                   WHERE id = ?""",
                (summary, details_json, priority, now, listing, task_id),
            )
            conn.commit()
            logger.info(
                "Updated existing task %s for '%s' (source=%s, type=%s)",
                task_id, listing, source, task_type,
            )
            return task_id

        # ── Insert new task ───────────────────────────────────────────
        task_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO tasks
               (id, source, source_id, task_type, listing, listing_slug,
                summary, details, status, priority, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
            (task_id, source, None, task_type, listing, listing_slug,
             summary, details_json, priority, now),
        )
        conn.commit()
        logger.info(
            "Created task %s for '%s' (source=%s, type=%s)",
            task_id, listing, source, task_type,
        )
        return task_id

    except Exception:
        logger.exception("create_task failed for '%s' (%s/%s)", listing, source, task_type)
        raise
    finally:
        conn.close()


def task_exists(source: str, task_type: str, listing: str) -> bool:
    """Check if a task exists for this source+type+listing in ANY status.

    Unlike the dedup in create_task() (which only checks *pending* tasks),
    this checks all statuses including completed, dismissed, etc.
    Useful to prevent re-creating tasks for already-processed developments.
    """
    slug = make_slug(listing)
    conn = _get_db()
    try:
        row = conn.execute(
            "SELECT 1 FROM tasks WHERE source = ? AND task_type = ? AND listing_slug = ?",
            (source, task_type, slug),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def list_tasks(
    status: str | None = None,
    source: str | None = None,
    task_type: str | None = None,
    listing: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """List tasks with optional filters. Returns ``(tasks, total)`` tuple
    ordered by ``priority DESC, created_at DESC``.
    """
    conn = _get_db()
    try:
        where_clauses: list[str] = []
        params: list = []

        if status is not None:
            where_clauses.append("status = ?")
            params.append(status)
        if source is not None:
            where_clauses.append("source = ?")
            params.append(source)
        if task_type is not None:
            where_clauses.append("task_type = ?")
            params.append(task_type)
        if listing is not None:
            where_clauses.append("listing LIKE ?")
            params.append(f"%{listing}%")

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        # Fetch page + count in a single query with window function
        rows = conn.execute(
            f"""SELECT *, COUNT(*) OVER() AS total
                FROM tasks {where_sql}
                ORDER BY priority DESC, created_at DESC
                LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()

        total = rows[0]["total"] if rows else 0
        tasks = [_row_to_dict(r) for r in rows]
        return tasks, total

    except Exception:
        logger.exception("list_tasks failed")
        raise
    finally:
        conn.close()


def get_task(task_id: str) -> dict | None:
    """Fetch a single task by its ID. Returns the task dict or ``None``."""
    conn = _get_db()
    try:
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return _row_to_dict(row) if row is not None else None
    except Exception:
        logger.exception("get_task failed for id=%s", task_id)
        raise
    finally:
        conn.close()


def update_task_status(
    task_id: str,
    status: str,
    notes: str | None = None,
) -> bool:
    """Update a task's status and optionally append notes.

    Automatically sets:
    - ``updated_at`` to the current timestamp.
    - ``completed_at`` when the new status is ``completed`` or ``dismissed``.

    Returns ``True`` if a task was updated, ``False`` if the task ID was not found.
    """
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_db()
    try:
        # Build SET clause dynamically so we only update what changed
        set_fields = ["status = ?", "updated_at = ?"]
        set_params: list = [status, now]

        if notes is not None:
            set_fields.append("notes = ?")
            set_params.append(notes)

        if status in ("completed", "dismissed"):
            set_fields.append("completed_at = ?")
            set_params.append(now)

        set_params.append(task_id)

        cursor = conn.execute(
            f"UPDATE tasks SET {', '.join(set_fields)} WHERE id = ?",
            set_params,
        )
        conn.commit()
        updated = cursor.rowcount > 0
        if updated:
            logger.info("Task %s \u2192 status=%s", task_id, status)
        else:
            logger.warning("Task %s not found for status update", task_id)
        return updated

    except Exception:
        logger.exception("update_task_status failed for id=%s", task_id)
        raise
    finally:
        conn.close()


def get_task_stats() -> dict:
    """Return counts grouped by status for the notification bell.

    Returns
    -------
    dict
        ``{"pending": N, "in_progress": N, "completed": N, "dismissed": N}``
    """
    conn = _get_db()
    try:
        rows = conn.execute(
            """SELECT status, COUNT(*) AS cnt
               FROM tasks
               GROUP BY status""",
        ).fetchall()

        stats: dict[str, int] = {
            "pending": 0,
            "in_progress": 0,
            "completed": 0,
            "dismissed": 0,
        }
        for row in rows:
            s = row["status"]
            if s in stats:
                stats[s] = row["cnt"]
        return stats

    except Exception:
        logger.exception("get_task_stats failed")
        raise
    finally:
        conn.close()


def cleanup_old_tasks(retention_days: int = 90) -> int:
    """Delete completed / dismissed tasks older than ``retention_days``.

    Uses the latest of ``completed_at``, ``updated_at``, or ``created_at`` to
    determine age. Designed to be called periodically (e.g. weekly by the
    basetotal sync script).

    Returns the number of deleted rows.
    """
    conn = _get_db()
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()

        cursor = conn.execute(
            """DELETE FROM tasks
               WHERE status IN ('completed', 'dismissed')
               AND COALESCE(completed_at, updated_at, created_at) < ?""",
            (cutoff,),
        )
        conn.commit()
        deleted = cursor.rowcount
        if deleted:
            logger.info("Cleaned up %d old task(s) (retention=%d days)", deleted, retention_days)
        return deleted

    except Exception:
        logger.exception("cleanup_old_tasks failed")
        raise
    finally:
        conn.close()


# ── Internal helpers ──────────────────────────────────────────────────────


def _row_to_dict(row: sqlite3.Row) -> dict:
    """Convert a ``sqlite3.Row`` to a plain dict, parsing the ``details`` JSON column."""
    d: dict = dict(row)
    # Parse details JSON back to a dict/list for convenient access on the client
    if d.get("details") and isinstance(d["details"], str):
        try:
            d["details"] = json.loads(d["details"])
        except (json.JSONDecodeError, TypeError):
            pass  # leave as raw string
    return d


# ── Bootstrap ─────────────────────────────────────────────────────────────

_init_db()
