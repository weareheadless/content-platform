#!/usr/bin/env bash
# Cron/PM2-safe wrapper for the reviewed Playa del Carmen city-page refresh.

set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
LOG_DIR="${PROJECT_ROOT}/data/logs"
LOG_FILE="${LOG_DIR}/playa_city_weekly.log"
LOCK_FILE="${LOG_DIR}/playa_city_weekly.lock"

mkdir -p "${LOG_DIR}"
exec 9>"${LOCK_FILE}"

if ! /usr/bin/flock -n 9; then
    printf '%s - Playa city refresh already running; skipping\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
    exit 0
fi

cd "${PROJECT_ROOT}"

# Cron does not load the project environment. Keep the refresh compatible with
# the same environment used by the rest of the REAIupdate jobs.
set -a
if [[ -f .env ]]; then
    # shellcheck disable=SC1091
    . ./.env
fi
set +a

export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

status=0
{
    printf '\n%s - starting Playa del Carmen city refresh\n' "$(date --iso-8601=seconds)"
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/refresh_playa_city_weekly.py || status=$?
    printf '%s - Playa city refresh finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
