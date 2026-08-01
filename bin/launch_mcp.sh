#!/usr/bin/env bash
# Launch the Casamigo MCP server (stdio transport).
# Used by Claude Desktop / Claude Code / Cursor via MCP config.
set -e
cd /MCP
export PYTHONPATH=/MCP
export GOOGLE_APPLICATION_CREDENTIALS=/REAIupdate/service-account.json
exec /REAIupdate/reai-venv/bin/python mcp_server/server.py "$@"