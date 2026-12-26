#!/bin/bash
# Daily LIVE drip for one ingestion site (owner execution plan 2026-12-22, step 5).
#
# Selects the day's recovery/change/new items (5/3/20 by default; a site's cron
# line sets DRIP_LIMIT_RECOVERY/CHANGE/NEW, e.g. Susi's catch-up, owner
# 2026-12-23: 30 changes and 2 new a day), writes missing per-site
# text, dry-runs the batch, and sends only the items whose second dry run is
# byte-identical and clean (IngestionClient.submit_reviewed_replace). Report:
# data/reports/drip-<site>-<date>.{json,md}. flock keeps runs from overlapping.

SITE="${1:-costa-atlas-824e}"
cd /MCP || exit 1
mkdir -p logs
LOG="logs/drip-live-$(date +%Y%m%d).log"
LIVE_VAR="DRIP_LIVE_$(echo "$SITE" | tr -c 'A-Za-z0-9\n' '_' | tr 'a-z' 'A-Z')"
exec /usr/bin/flock -n "/tmp/drip-${SITE}.lock" \
  /usr/bin/timeout 5400 env PYTHONUNBUFFERED=1 PYTHONPATH=/MCP "${LIVE_VAR}=1" \
  /REAIupdate/reai-venv/bin/python scripts/drip.py --site "$SITE" --live \
  --limit-recovery "${DRIP_LIMIT_RECOVERY:-5}" \
  --limit-change "${DRIP_LIMIT_CHANGE:-3}" \
  --limit-new "${DRIP_LIMIT_NEW:-20}" >> "$LOG" 2>&1
