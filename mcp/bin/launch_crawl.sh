#!/usr/bin/env bash
# One-shot crawl of BaseTotal Drive folders into the MCP catalog.
# Validation mode by default (MCP_CRAWL_LIMIT=5). Set MCP_CRAWL_LIMIT=0 for all.
set -e
cd /MCP
export MCP_CRAWL_LIMIT=0
export PYTHONPATH=/MCP
export GOOGLE_APPLICATION_CREDENTIALS=/REAIupdate/service-account.json
exec /REAIupdate/reai-venv/bin/python scripts/crawl_basetotal_pdfs.py "$@"
