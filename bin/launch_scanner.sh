#!/usr/bin/env bash
# Launch the incremental MCP catalog scanner (daemon).
set -e
cd /MCP
export PYTHONPATH=/MCP
export GOOGLE_APPLICATION_CREDENTIALS=/REAIupdate/service-account.json
exec /REAIupdate/reai-venv/bin/python scripts/scan_mcp_updates.py "$@"