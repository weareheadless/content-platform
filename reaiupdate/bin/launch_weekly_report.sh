#!/usr/bin/env bash
# Cron-safe wrapper for the weekly institutional Blog Post generator.
# The generator publishes the new Blog Post and refreshes both production domains
# when the Webflow credentials are configured in /REAIupdate/.env.

set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
LOG_DIR="${PROJECT_ROOT}/data/logs"
LOG_FILE="${LOG_DIR}/weekly_report.log"
LOCK_FILE="${LOG_DIR}/weekly_report.lock"

mkdir -p "${LOG_DIR}"
exec 9>"${LOCK_FILE}"

if ! /usr/bin/flock -n 9; then
    printf '%s - weekly report pipeline already running; skipping\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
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
    printf '\n%s - starting weekly institutional report pipeline\n' "$(date --iso-8601=seconds)"
    snapshot_status=0
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/publish_blog_live_data.py --days 7 --limit 8 || snapshot_status=$?
    printf '%s - live market snapshot finished with status %s\n' "$(date --iso-8601=seconds)" "${snapshot_status}"
    if [[ "${snapshot_status}" -ne 0 ]]; then
        status="${snapshot_status}"
    fi

    report_status=0
    "${PROJECT_ROOT}/reai-venv/bin/python" intelligence/weekly_report_generator.py || report_status=$?
    printf '%s - weekly institutional report finished with status %s\n' "$(date --iso-8601=seconds)" "${report_status}"
    if [[ "${report_status}" -ne 0 ]]; then
        status="${report_status}"
    fi
    printf '%s - weekly pipeline finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
