#!/usr/bin/env bash
# Cron/PM2-safe weekly dependency chain: REAI market briefs → fresh REAI/MCP
# city research → Wix City Guide sync → Susi Wix Blog article.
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
SUSI_REPO_ROOT="${SUSI_WIX_BLOG_REPO_ROOT:-/home/admin/susimacdonald-rentals}"

# Monday's 07:00 market benchmark writes current city briefs. Wait for its lock
# to clear before regenerating the city research packets used by the Blog step.
if ! /usr/bin/flock -w "${MARKET_DATA_WAIT_SECONDS:-10800}" "${MARKET_DATA_LOCK_FILE}" -c true; then
    printf '%s - city refresh skipped: market-data dependency did not finish in time\n' "$(date --iso-8601=seconds)" >> "${LOG_FILE}"
    exit 1
fi

export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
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
    # Spanish is refreshed from the same grounded research as English, then the
    # site is published: Wix serves dynamic pages from the published snapshot, so
    # CMS and translation writes are not visible on the live pages until then.
    "${PROJECT_ROOT}/reai-venv/bin/python" scripts/sync_wix_city_guide.py --all-cities --apply --spanish --publish-site --report "${PROJECT_ROOT}/data/wix_city_guides_weekly_run.json" || guide_status=$?
    if [[ "${guide_status}" -ne 0 ]]; then
        status="${guide_status}"
    fi

    # Susi Wix Blog: research the week's topic, verify the evidence facts
    # against their cited sources, write the English edition from what survived,
    # write the Spanish edition from the same evidence, and publish both. A
    # claim the fact-checker rejects is removed from the analysis before the
    # article is written; anything it still flags afterwards is deleted from the
    # draft rather than blocking the week.
    article_status=0
    if [[ "${research_status}" -ne 0 ]]; then
        article_status="${research_status}"
        printf '%s - Wix Blog skipped because fresh city research failed\n' "$(date --iso-8601=seconds)"
    elif [[ ! -f "${SUSI_REPO_ROOT}/scripts/reai_wix_blog.py" ]]; then
        article_status=1
        printf '%s - Wix Blog skipped: workflow not found at %s\n' "$(date --iso-8601=seconds)" "${SUSI_REPO_ROOT}"
    else
        blog_report="${PROJECT_ROOT}/data/weekly_market_article_report.json"
        blog_attempt=1
        while :; do
            # A 6k-token draft regularly outlives the upstream's default read
            # timeout. Give it room and let the client retry the request once
            # before failing the whole week.
            rm -f "${blog_report}"
            article_status=0
            REAI_ROOT="${PROJECT_ROOT}" \
            REAI_ARTICLE_ATTEMPTS="${REAI_ARTICLE_ATTEMPTS:-3}" \
            REAI_ARTICLE_CORRECTION_ROUNDS="${REAI_ARTICLE_CORRECTION_ROUNDS:-4}" \
            REAI_CORRECTION_ATTEMPTS="${REAI_CORRECTION_ATTEMPTS:-3}" \
            REAI_TEXT_TIMEOUT_SECONDS="${REAI_TEXT_TIMEOUT_SECONDS:-600}" \
            REAI_TEXT_MAX_RETRIES="${REAI_TEXT_MAX_RETRIES:-2}" \
                "${PROJECT_ROOT}/reai-venv/bin/python" "${SUSI_REPO_ROOT}/scripts/reai_wix_blog.py" \
                --reai-root "${PROJECT_ROOT}" \
                --publish \
                --data-dir "${PROJECT_ROOT}/data" \
                --report "${blog_report}" \
                --keyword-timeout-seconds 90 || article_status=$?
            printf '%s - weekly Wix Blog article attempt %s finished with status %s\n' \
                "$(date --iso-8601=seconds)" "${blog_attempt}" "${article_status}"
            if [[ "${article_status}" -eq 0 ]] || [[ "${blog_attempt}" -ge 2 ]]; then
                break
            fi
            # Retry once, only for a transient provider/network failure or a
            # model that missed an exact JSON contract on its own resamples. A
            # content or credential failure would fail again.
            if ! grep -qiE 'timeout|timed out|connection|502|503|504|overloaded|rate.?limit|unexpected schema|unexpected JSON schema' \
                    "${blog_report}" 2>/dev/null; then
                break
            fi
            blog_attempt=$((blog_attempt + 1))
            printf '%s - retrying Wix Blog after a transient failure\n' "$(date --iso-8601=seconds)"
            sleep 60
        done
        if [[ "${article_status}" -ne 0 ]]; then
            status="${article_status}"
        fi
    fi
    printf '%s - all-city refresh finished with status %s\n' "$(date --iso-8601=seconds)" "${status}"
} >> "${LOG_FILE}" 2>&1

exit "${status}"
