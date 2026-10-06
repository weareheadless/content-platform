#!/usr/bin/env bash
# Launch the Casamigo MCP server over streamable HTTP (public/registry hosting).
set -e
cd /MCP
export PYTHONPATH=/MCP
export GOOGLE_APPLICATION_CREDENTIALS=/REAIupdate/service-account.json
exec /REAIupdate/reai-venv/bin/python mcp_server/server.py --http --host 127.0.0.1 --port 8765 "$@"