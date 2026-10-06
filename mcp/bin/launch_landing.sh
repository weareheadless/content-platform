#!/usr/bin/env bash
# Launch the dynamic development listing pages (iframe-embeddable).
# Webflow embeds <iframe src="http://127.0.0.1:8766/dev/{slug}"> behind nginx.
set -e
cd /MCP
export PYTHONPATH=/MCP
exec /REAIupdate/reai-venv/bin/python web/landing.py "$@"
