#!/usr/bin/env bash
# Cron/PM2-safe wrapper for the all-city fresh-research brochure refresh.
# Generates fresh City pages and stages full EN/ES html-content in both locale variants;
# it never publishes a CMS item or the production site.

set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
LOG_DIR="${PROJECT_ROOT}/data/logs"
LOG_FILE="${LOG_DIR}/city_brochures_weekly.log"
LOCK_FILE="${LOG_DIR}/city_brochures_weekly.lock"

mkdir -p "${LOG_DIR}"
exec 9>"${LOCK_FILE}"

if ! /usr/bin/flock -n 9; then
    printf '%s - city brochure refresh already running; skipping\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
    exit 0
fi

cd "${PROJECT_ROOT}"
set -a
if [[ -f .env ]]; then
    # shellcheck disable=SC1091
    . ./.env
fi
set +a

export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

status=0
{
    printf '\n%s - starting all-city fresh research refresh\n' "$(date --iso-8601=seconds)"
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/refresh_city_brochures_weekly.py --all-defined-cities --stage-locales || status=$?
    printf '%s - all-city refresh finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
