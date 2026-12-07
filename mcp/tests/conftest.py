# -*- coding: utf-8 -*-
"""Test isolation from the live MCP catalog.

`mcp_server.config` derives every runtime path from `MCP_DATA_DIR` (and
`MCP_ROOT`) once, at import time, and `db.get_conn()` caches one connection per
thread in `db._local.conn`. Without this file a test that merely imports the
admin app runs its startup hook (`operations_service.initialize()` ->
`db.init_db()`) against the production catalog, and every later test that
patches `config.CATALOG_DB` to a temp file keeps using the cached live
connection.

This conftest does three things, in this order:

1. Redirects `MCP_DATA_DIR`, `MCP_STORAGE_DIR` and `MCP_LOGS_DIR` to a
   session-scoped temporary directory *at import time*, before any
   `mcp_server` module is imported (config reads them once).
2. Creates the catalog schema once in the isolated database (so files that do
   not build their own temp DB still run standalone) and resets the per-thread
   catalog connection before and after every test, so a test that points
   `config.CATALOG_DB` somewhere else really gets a new connection.
3. Installs a guard around `sqlite3.connect` that fails the run if anything
   still tries to open the live catalog file.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

MCP_ROOT = Path(__file__).resolve().parent.parent
LIVE_DATA_DIR = MCP_ROOT / "data"
LIVE_CATALOG_DB = LIVE_DATA_DIR / "mcp_catalog.db"

if str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

# ── 1. Redirect the live stores before mcp_server is imported ───────────────
_SESSION_TMP = tempfile.TemporaryDirectory(prefix="mcp-tests-")
_TMP_ROOT = Path(_SESSION_TMP.name)
os.environ["MCP_DATA_DIR"] = str(_TMP_ROOT / "data")
os.environ["MCP_STORAGE_DIR"] = str(_TMP_ROOT / "storage")
os.environ["MCP_LOGS_DIR"] = str(_TMP_ROOT / "logs")

if "mcp_server.config" in sys.modules:  # pragma: no cover - import-order guard
    raise RuntimeError(
        "mcp/tests/conftest.py must be imported before mcp_server.config; "
        "MCP_DATA_DIR was set too late to isolate the catalog"
    )


# ── 2. Session schema + per-test cached-connection reset ────────────────────
@pytest.fixture(scope="session", autouse=True)
def _isolated_catalog_schema():
    """Create the schema once in the isolated catalog.

    Several tests exercise catalog code without patching `db.get_conn`; they
    used to rely on the live catalog already having the schema. Creating it in
    the session temp database keeps every file runnable on its own and in any
    order.
    """
    from mcp_server import db

    db.init_db()
    db.close_conn()
    yield


def _drop_catalog_connection() -> None:
    """Close and clear the thread-local catalog connection, if any."""
    from mcp_server import db

    db.close_conn()


@pytest.fixture(autouse=True)
def _isolated_catalog_connection():
    """No test may inherit the previous test's cached catalog connection."""
    _drop_catalog_connection()
    yield
    _drop_catalog_connection()


# ── 3. Fail the run if anything opens the live catalog ──────────────────────
class LiveCatalogAccessError(AssertionError):
    """Raised when a test opens the production catalog database."""


_REAL_SQLITE_CONNECT = sqlite3.connect
_LIVE_CATALOG_RESOLVED = LIVE_CATALOG_DB.resolve()


def _resolve_sqlite_target(database):
    if isinstance(database, bytes):
        try:
            database = database.decode()
        except UnicodeDecodeError:
            return None
    if not isinstance(database, (str, os.PathLike)):
        return None
    raw = os.fspath(database)
    if raw.startswith("file:"):
        raw = raw[len("file:"):].split("?", 1)[0].split("#", 1)[0]
    try:
        return Path(raw).resolve()
    except OSError:  # pragma: no cover - unusual paths only
        return None


def _guarded_sqlite_connect(database, *args, **kwargs):
    resolved = _resolve_sqlite_target(database)
    if resolved is not None and resolved == _LIVE_CATALOG_RESOLVED:
        current = os.environ.get("PYTEST_CURRENT_TEST") or "test collection"
        raise LiveCatalogAccessError(
            f"{current} tried to open the live MCP catalog at "
            f"{_LIVE_CATALOG_RESOLVED}. Tests must use the isolated catalog "
            "from tests/conftest.py (MCP_DATA_DIR), or patch "
            "config.CATALOG_DB / db.get_conn to a temporary database."
        )
    return _REAL_SQLITE_CONNECT(database, *args, **kwargs)


sqlite3.connect = _guarded_sqlite_connect


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Restore sqlite3.connect and remove the session temp directory."""
    sqlite3.connect = _REAL_SQLITE_CONNECT
    try:
        _SESSION_TMP.cleanup()
    except OSError:  # pragma: no cover - best effort on a shared host
        pass
