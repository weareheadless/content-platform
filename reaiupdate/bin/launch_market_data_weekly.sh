#!/usr/bin/env bash
# Weekly wrapper for the full market benchmark / Delta Webflow sync.
# This runs after the Monday BaseTotal sync and is safe to overlap-proof.

set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
LOG_FILE="${PROJECT_ROOT}/data/logs/process_market_data.log"
LOCK_FILE="${PROJECT_ROOT}/data/logs/process_market_data.lock"

mkdir -p "${PROJECT_ROOT}/data/logs"
exec 9>"${LOCK_FILE}"

if ! /usr/bin/flock -n 9; then
    printf '%s - market data pipeline already running; skipping\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
    exit 0
fi

cd "${PROJECT_ROOT}"

# Cron does not load the project environment, so export the project values
# from .env before starting the pipeline.
set -a
if [[ -f .env ]]; then
    # shellcheck disable=SC1091
    . ./.env
fi
set +a

export MCP_MARKET_SOURCE_ENABLED="${MCP_MARKET_SOURCE_ENABLED:-true}"
export MCP_MARKET_DEVELOPMENTS="${MCP_MARKET_DEVELOPMENTS:-*}"
export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

status=0
{
    printf '\n%s - starting weekly market data pipeline\n' "$(date --iso-8601=seconds)"
    "${PROJECT_ROOT}/reai-venv/bin/python" -m intelligence.process_market_data || status=$?
    printf '%s - market benchmark finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"

    # Investor toolbar on property pages ("Properties Market Intelligence").
    # Reads the city briefs the benchmark just wrote; not part of the old
    # schedule, which is why the widget went stale before.
    monitor_status=0
    "${PROJECT_ROOT}/reai-venv/bin/python" intelligence/generate_market_monitor.py || monitor_status=$?
    printf '%s - investor toolbar refresh finished with status %s\n' "$(date --iso-8601=seconds)" "${monitor_status}"
    if [[ "${monitor_status}" -ne 0 ]]; then
        status="${monitor_status}"
    fi

    printf '%s - weekly market data pipeline finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
