# -*- coding: utf-8 -*-
"""The one served price, for the SQL readers in reaiupdate (plan §3, step 4).

A development's price is decided in one place, ``mcp_server.price_sqm`` (the
newest current list, repaired reads only, 90-day notice, never a removed list).
The readers here used to select raw ``price_sqm`` rows and mix them column by
column; they now ask the MCP code for the served figures through the connection
they already hold. The MCP code directory is found the same way the other
reaiupdate tools find it: already on ``sys.path``, ``MCP_CODE_DIR``, then the
canonical checkout locations.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_CANDIDATE_DIRS = (
    os.getenv("MCP_CODE_DIR") or "",
    "/srv/content-platform/mcp",
    "/MCP",
)


def price_sqm_module():
    try:
        from mcp_server import price_sqm
        return price_sqm
    except ImportError:
        for directory in _CANDIDATE_DIRS:
            if directory and (Path(directory) / "mcp_server").is_dir():
                if directory not in sys.path:
                    sys.path.insert(0, directory)
                break
        from mcp_server import price_sqm
        return price_sqm


def served_row(conn, dev_slug: str, today=None):
    """The development's served price as a flat legacy-shaped row, or None."""
    return price_sqm_module().served_flat_row(dev_slug, today=today, conn=conn)


def served_rows(conn, today=None) -> dict:
    """Served flat row per development that has a current priced list."""
    return price_sqm_module().served_flat_rows(conn, today=today)
