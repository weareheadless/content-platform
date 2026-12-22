#!/bin/bash
# Daily LIVE drip for one ingestion site (owner execution plan 2026-12-22, step 5).
#
# Selects the day's recovery/change/new items (5/3/20), writes missing per-site
# text, dry-runs the batch, and sends only the items whose second dry run is
# byte-identical and clean (IngestionClient.submit_reviewed_replace). Report:
# data/reports/drip-<site>-<date>.{json,md}. flock keeps runs from overlapping.

SITE="${1:-costa-atlas-824e}"
cd /MCP || exit 1
mkdir -p logs
LOG="logs/drip-live-$(date +%Y%m%d).log"
LIVE_VAR="DRIP_LIVE_$(echo "$SITE" | tr -c 'A-Za-z0-9\n' '_' | tr 'a-z' 'A-Z')"
exec /usr/bin/flock -n "/tmp/drip-${SITE}.lock" \
  /usr/bin/timeout 5400 env PYTHONPATH=/MCP "${LIVE_VAR}=1" \
  /REAIupdate/reai-venv/bin/python scripts/drip.py --site "$SITE" --live \
  --limit-recovery 5 --limit-change 3 --limit-new 20 >> "$LOG" 2>&1
