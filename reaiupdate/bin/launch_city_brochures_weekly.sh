#!/usr/bin/env bash
# Cron/PM2-safe weekly dependency chain: REAI market briefs → fresh REAI/MCP
# city research → Wix City Guide sync → editorial (Wix Blog article).
# The research step no longer stages bilingual City HTML into the Casamigo
# Webflow CMS: that mirror is retired and Casamigo city pages read the live
# market desk instead. Staging required a Webflow Spanish locale, so removing it
# keeps the research, the Wix guides and the Blog alive without Webflow writes.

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

# Monday's 07:00 market benchmark writes current city briefs. Wait for its lock
# to clear before regenerating the city research packets used by the Blog step.
if ! /usr/bin/flock -w "${MARKET_DATA_WAIT_SECONDS:-10800}" "${MARKET_DATA_LOCK_FILE}" -c true; then
    printf '%s - city refresh skipped: market-data dependency did not finish in time\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
    exit 1
fi

export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
# The three model keys are host configuration, shared by every job on this box.
# Without this the guide writer had one account, and the week its balance ran
# out every city was skipped with `APIStatusError`.
if [[ -f /SOCIAL/configs/llm.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . /SOCIAL/configs/llm.env
    set +a
fi
# Grounded research provider for the weekly refresh. DeepSeek returns canonical
# source URLs and does not fail on Gemini capacity spikes (503), which skipped
# this chain twice in October.
export CITY_RESEARCH_PROVIDER="${CITY_RESEARCH_PROVIDER:-deepseek}"

status=0
{
    printf '\n%s - starting all-city fresh research refresh\n' "$(date --iso-8601=seconds)"
    research_status=0
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/refresh_city_brochures_weekly.py \
        --city Akumal --city Bacalar --city Cozumel --city "Puerto Aventuras" \
        --city "Puerto Morelos" --city Tulum --city "Playa del Carmen" \
        --city "Cancún" || research_status=$?
    if [[ "${research_status}" -ne 0 ]]; then
        status="${research_status}"
        printf '%s - fresh city research failed with status %s\n' "$(date --iso-8601=seconds)" "${research_status}"
    fi

    # Refresh the Spanish projection of the public home market desk. The
    # endpoint's refresh flag bypasses its 60-second cache so the translation
    # matches the briefs that were just written.
    translation_status=0
    if [[ "${research_status}" -eq 0 ]]; then
        "${PROJECT_ROOT}/reai-venv/bin/python" scripts/translate_home_market_desk.py \
            || translation_status=$?
        if [[ "${translation_status}" -ne 0 ]]; then
            status="${translation_status}"
            printf '%s - Spanish home market desk translation failed with status %s\n' \
                "$(date --iso-8601=seconds)" "${translation_status}"
        fi
    fi

    # Independent of brochure listing/publication gates: guides use current
    # grounded research, including a labelled Riviera Maya regional packet.
    guide_status=0
    # Spanish is refreshed from the same grounded research as English. The guides
    # live in the headless Wix project (WIX_CMS_SITE_ID), which the site reads at
    # request time, so no publish step: --publish-site would publish the retired
    # Editor site (WIX_SITE_ID), which serves no page.
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/sync_wix_city_guide.py --all-cities --apply --spanish --report "${PROJECT_ROOT}/data/wix_city_guides_weekly_run.json" || guide_status=$?
    if [[ "${guide_status}" -ne 0 ]]; then
        status="${guide_status}"
    fi

    # Susi Wix Blog: the editorial service writes, verifies and publishes the
    # week's EN + ES article. A hold is an editorial outcome, not a crash: the
    # artifact stays on disk, the monitor reports it, and nobody retries a
    # judgement call until a human has read it.
    article_status=0
    if [[ "${research_status}" -ne 0 ]]; then
        article_status="${research_status}"
        printf '%s - editorial article skipped because fresh city research failed\n' "$(date --iso-8601=seconds)"
    else
        "${PROJECT_ROOT}/bin/run_editorial_weekly.sh" || article_status=$?
        printf '%s - weekly editorial article finished with status %s\n' \
            "$(date --iso-8601=seconds)" "${article_status}"
        if [[ "${article_status}" -ne 0 ]]; then
            status="${article_status}"
        fi
    fi
    printf '%s - all-city refresh finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
