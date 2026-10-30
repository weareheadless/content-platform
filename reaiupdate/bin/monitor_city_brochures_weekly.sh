#!/usr/bin/env bash
# Daily check for missed, incomplete, or stale city-brochure refreshes.

set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
LOG_DIR="${PROJECT_ROOT}/data/logs"
LOG_FILE="${LOG_DIR}/city_brochures_health.log"

mkdir -p "${LOG_DIR}"
cd "${PROJECT_ROOT}"
set -a
if [[ -f .env ]]; then
    # shellcheck disable=SC1091
    . ./.env
fi
set +a

export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
exec "${PROJECT_ROOT}/reai-venv/bin/python" scripts/monitor_city_brochures_weekly.py >> "${LOG_FILE}" 2>&1
