# -*- coding: utf-8 -*-
"""Shared test isolation for pytest and ``unittest discover``.

``mcp_server.config`` derives its storage paths from ``MCP_DATA_DIR`` once, at
import time.  Both test entry points therefore have to redirect that variable
*before* any test module imports ``mcp_server``:

* pytest imports :mod:`tests.conftest` first;
* ``python -m unittest discover -s tests`` does not load a conftest at all, so
  ``tests/sitecustomize.py`` activates this module before unittest discovers
  and imports any test module.

The guard around ``sqlite3.connect`` is a second, fail-closed boundary: even if
something slips past the redirect, a test process may never open the live
catalog.  ``mcp_server.db.get_conn`` carries the same fail-closed check for the
normal connection path.
"""
from __future__ import annotations

import atexit
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
MCP_ROOT = _TESTS_DIR.parent
LIVE_DATA_DIR = MCP_ROOT / "data"
LIVE_CATALOG_DB = (LIVE_DATA_DIR / "mcp_catalog.db").resolve()

_REAL_SQLITE_CONNECT = sqlite3.connect
_ACTIVATED = False
_SCHEMA_READY = False
_SESSION_TMP: tempfile.TemporaryDirectory | None = None


class LiveCatalogAccessError(AssertionError):
    """Raised when a test opens the production catalog database."""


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
    if resolved is not None and resolved == LIVE_CATALOG_DB:
        current = (
            os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("UNITTEST_CURRENT_TEST")
            or "test process"
        )
        raise LiveCatalogAccessError(
            f"{current} tried to open the live MCP catalog at "
            f"{LIVE_CATALOG_DB}. Tests must use an isolated temporary catalog "
            "(set MCP_DATA_DIR before importing mcp_server.config)."
        )
    return _REAL_SQLITE_CONNECT(database, *args, **kwargs)


_guarded_sqlite_connect._mcp_live_catalog_guard = True


def _ensure_sys_path() -> None:
    for folder in (_TESTS_DIR, MCP_ROOT):
        value = str(folder)
        if value not in sys.path:
            sys.path.insert(0, value)


def _temp_root() -> Path:
    global _SESSION_TMP
    if _SESSION_TMP is None:
        # The root filesystem is nearly full; /tmp is a separate, roomy volume.
        directory = "/tmp" if os.path.isdir("/tmp") else None
        _SESSION_TMP = tempfile.TemporaryDirectory(
            prefix="mcp-tests-", dir=directory)
    return Path(_SESSION_TMP.name)


def _reject_live_data_dir(data_dir: str) -> None:
    candidate = (Path(data_dir).expanduser().resolve() / "mcp_catalog.db")
    if candidate == LIVE_CATALOG_DB:
        raise RuntimeError(
            "test isolation refuses MCP_DATA_DIR pointing at the live catalog "
            f"({LIVE_CATALOG_DB}); use a temporary directory"
        )


def activate(*, create_schema: bool = False) -> None:
    """Redirect the catalog/storage/log paths and install the sqlite guard.

    Idempotent.  An already-configured non-live ``MCP_DATA_DIR`` is respected,
    while a live one is refused.  When unset, a session temporary directory is
    created so the documented ``unittest discover`` command works safely with
    no manual environment setup.
    """
    global _ACTIVATED
    _ensure_sys_path()

    config_module = sys.modules.get("mcp_server.config")
    if config_module is not None:
        configured = Path(config_module.CATALOG_DB).resolve()
        if configured == LIVE_CATALOG_DB:
            raise RuntimeError(
                "mcp_test_isolation must be activated before mcp_server.config "
                "is imported; MCP_DATA_DIR was set too late to isolate the catalog"
            )

    if _ACTIVATED:
        if create_schema:
            ensure_schema()
        return

    data_dir = os.environ.get("MCP_DATA_DIR", "").strip()
    if data_dir:
        _reject_live_data_dir(data_dir)
    else:
        os.environ["MCP_DATA_DIR"] = str(_temp_root() / "data")

    for variable, subdir in (
        ("MCP_STORAGE_DIR", "storage"),
        ("MCP_LOGS_DIR", "logs"),
    ):
        if not os.environ.get(variable, "").strip():
            os.environ[variable] = str(_temp_root() / subdir)

    os.environ["MCP_TEST_ISOLATION"] = "1"
    if not getattr(sqlite3.connect, "_mcp_live_catalog_guard", False):
        sqlite3.connect = _guarded_sqlite_connect

    _ACTIVATED = True
    atexit.register(cleanup)

    if create_schema:
        ensure_schema()


def ensure_schema() -> None:
    """Create the isolated session schema once (safe to call repeatedly)."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    from mcp_server import db

    db.init_db()
    db.close_conn()
    _SCHEMA_READY = True


def cleanup() -> None:
    """Restore sqlite3.connect and remove the session temporary directory."""
    global _SESSION_TMP
    sqlite3.connect = _REAL_SQLITE_CONNECT
    tmp = _SESSION_TMP
    _SESSION_TMP = None
    if tmp is not None:
        try:
            tmp.cleanup()
        except OSError:  # pragma: no cover - best effort on a shared host
            pass
