# -*- coding: utf-8 -*-
"""Test isolation from the live MCP catalog (pytest adapter).

The shared implementation lives in ``tests/mcp_test_isolation.py`` so pytest
and ``unittest discover`` (via ``tests/sitecustomize.py``) use the same
pre-import redirect, sqlite guard and temporary catalog schema.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from mcp_test_isolation import (  # noqa: E402
    LiveCatalogAccessError,
    activate,
    cleanup,
)

activate()


@pytest.fixture(scope="session", autouse=True)
def _isolated_catalog_schema():
    """Create the schema once in the isolated catalog."""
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


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Restore sqlite3.connect and remove the session temp directory."""
    cleanup()


__all__ = ["LiveCatalogAccessError"]
