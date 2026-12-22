#!/bin/bash
# Daily drip DRY RUN for one ingestion site (default costa-atlas-824e).
#
# Selects the day's recovery/change/new items, writes missing per-site text,
# dry-runs them against the ingestion API and writes
# data/reports/drip-<site>-<date>.{json,md}. It never sends live: --live is not
# passed and DRIP_LIVE_* is cleared. flock keeps two runs from overlapping.

SITE="${1:-costa-atlas-824e}"
cd /MCP || exit 1
mkdir -p logs
LOG="logs/drip-dry-$(date +%Y%m%d).log"
unset DRIP_LIVE_COSTA_ATLAS_824E
exec /usr/bin/flock -n "/tmp/drip-dry-${SITE}.lock" \
  /usr/bin/timeout 5400 env PYTHONPATH=/MCP \
  /REAIupdate/reai-venv/bin/python scripts/drip.py --site "$SITE" >> "$LOG" 2>&1
