#!/usr/bin/env bash
# Cron/PM2-safe weekly dependency chain: REAI market briefs → fresh REAI/MCP
# city research → Wix City Guide sync → Susi Wix Blog editorial preview.
# Generates fresh City pages and publishes validated full EN/ES html-content to
# each existing City item; the Blog step is preview-only and never publishes.

set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
LOG_DIR="${PROJECT_ROOT}/data/logs"
LOG_FILE="${LOG_DIR}/city_brochures_weekly.log"
LOCK_FILE="${LOG_DIR}/city_brochures_weekly.lock"
MARKET_DATA_LOCK_FILE="${LOG_DIR}/process_market_data.lock"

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
SUSI_REPO_ROOT="${SUSI_WIX_BLOG_REPO_ROOT:-/home/admin/susimacdonald-rentals}"

# Monday's 07:00 market benchmark writes current city briefs. Wait for its lock
# to clear before regenerating the city research packets used by the Blog step.
if ! /usr/bin/flock -w "${MARKET_DATA_WAIT_SECONDS:-10800}" "${MARKET_DATA_LOCK_FILE}" -c true; then
    printf '%s - city refresh skipped: market-data dependency did not finish in time\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
    exit 1
fi

export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

status=0
{
    printf '\n%s - starting all-city fresh research refresh\n' "$(date --iso-8601=seconds)"
    research_status=0
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/refresh_city_brochures_weekly.py \
        --city Akumal --city Bacalar --city Cozumel --city "Puerto Aventuras" \
        --city "Puerto Morelos" --city Tulum --city "Playa del Carmen" \
        --city "Cancún" --stage-locales || research_status=$?
    if [[ "${research_status}" -ne 0 ]]; then
        status="${research_status}"
        printf '%s - fresh city research failed with status %s\n' "$(date --iso-8601=seconds)" "${research_status}"
    fi

    # Independent of brochure listing/publication gates: guides use current
    # grounded research, including a labelled Riviera Maya regional packet.
    guide_status=0
    # Spanish is refreshed from the same grounded research as English, then the
    # site is published: Wix serves dynamic pages from the published snapshot, so
    # CMS and translation writes are not visible on the live pages until then.
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/sync_wix_city_guide.py --all-cities --apply --spanish --publish-site --report "${PROJECT_ROOT}/data/wix_city_guides_weekly_run.json" || guide_status=$?
    if [[ "${guide_status}" -ne 0 ]]; then
        status="${guide_status}"
    fi

    # Only after fresh research succeeds, run the Susi-repo Wix Blog workflow.
    # It stores the full preview in REAI data for relevance review; it never
    # saves a Wix draft or publishes. Live writes remain manual and explicit.
    article_status=0
    if [[ "${research_status}" -ne 0 ]]; then
        article_status="${research_status}"
        printf '%s - Wix Blog preview skipped because fresh city research failed\n' "$(date --iso-8601=seconds)"
    elif [[ ! -x "${SUSI_REPO_ROOT}/scripts/run_weekly_wix_blog_preview.sh" ]]; then
        article_status=1
        printf '%s - Wix Blog preview skipped: Susi workflow not found at %s\n' "$(date --iso-8601=seconds)" "${SUSI_REPO_ROOT}"
    else
        REAI_ROOT="${PROJECT_ROOT}" "${SUSI_REPO_ROOT}/scripts/run_weekly_wix_blog_preview.sh" || article_status=$?
    fi
    printf '%s - weekly Wix Blog article finished with status %s\n' "$(date --iso-8601=seconds)" "${article_status}"
    if [[ "${article_status}" -ne 0 ]]; then
        status="${article_status}"
    fi
    printf '%s - all-city refresh finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
