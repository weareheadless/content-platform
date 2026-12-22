# -*- coding: utf-8 -*-
"""Activate test isolation before ``unittest discover`` imports any test.

The documented runner puts ``/MCP/tests`` on ``PYTHONPATH``, so Python imports
this module during interpreter startup, before test modules can import
``mcp_server.config`` and capture the live data directory.
"""
from __future__ import annotations

import mcp_test_isolation

mcp_test_isolation.activate(create_schema=True)
