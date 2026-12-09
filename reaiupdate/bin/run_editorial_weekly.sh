#!/usr/bin/env bash
# Weekly Susi article through the editorial service.
#
# The research chain already refreshed the city packets before this runs; this
# step turns them into one brief, composes the evidence manifest the article is
# written from, and asks the service for a generation. Delivery is the service's
# job: its `wix_blog` adapter writes and reads the post back, and records a
# receipt against the artifact hash. This script writes no content anywhere.
#
# Cutover (P3) is not done: the new path is reachable with --service, and the
# local CLI remains what the cron runs until one successful disposable run and
# the host configuration it needs (CRAWLSEO_PROJECT_ID, an EDITORIAL_TOKEN that
# may publish, the service's wix_blog adapter) are in place. Flipping the
# default before that would stop the week's article on a missing variable; see
# docs/editorial-weekly-lane.md.
#
#   run_editorial_weekly.sh                 the previous local-CLI invocation
#   run_editorial_weekly.sh --service       compose + generate + publish
#   run_editorial_weekly.sh --preflight     compose only; prints hash, pins, gaps
#
# Editorial holds a post instead of losing the week: a held post is reported as
# held, with the artifact still readable for review.
set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
EDITORIAL_ROOT="${EDITORIAL_ROOT:-/home/admin/editorial}"
RUNS_DIR="${PROJECT_ROOT}/data/editorial"
REPORT="${PROJECT_ROOT}/data/weekly_market_article_report.json"
BRIEF="${RUNS_DIR}/weekly_brief.json"
OUTPUT="${RUNS_DIR}/weekly_run.json"
ERRORS="${RUNS_DIR}/weekly_run.err"

MODE="legacy"
PREFLIGHT=0
EXTRA=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --service) MODE="generation"; shift ;;
        --preflight) MODE="generation"; PREFLIGHT=1; shift ;;
        # A tenant and a project are request parameters, not configuration: this
        # is how a disposable run is addressed without a second lane.
        --tenant) EXTRA+=(--tenant "$2"); shift 2 ;;
        --project) EXTRA+=(--project "$2"); shift 2 ;;
        # A sandbox destination for a disposable run: the service writes the
        # artifact to its own directory and nothing reaches Wix.
        --destination-adapter) EXTRA+=(--destination-adapter "$2"); shift 2 ;;
        *)
            if [[ "$1" == "--legacy-cli" ]]; then
                # Still accepted: an operator script written before the cutover
                # asked for the old path by name, and it is now the default.
                MODE="legacy"; shift
            else
                printf 'unknown argument: %s\n' "$1" >&2; exit 2
            fi
            ;;
    esac
done

if [[ "${MODE}" == "legacy" && ${#EXTRA[@]} -gt 0 ]]; then
    printf '%s\n' "--tenant/--project/--destination-adapter address the service; add --service" >&2
    exit 2
fi

mkdir -p "${RUNS_DIR}"

set -a
if [[ -f "${PROJECT_ROOT}/.env" ]]; then
    # shellcheck disable=SC1091
    . "${PROJECT_ROOT}/.env"
fi
if [[ -f /MCP/.env ]]; then
    # shellcheck disable=SC1091
    . /MCP/.env
fi
# The evidence provider's one app-to-app credential. It is not per tenant: the
# tenant travels in the request body, and a customer is never given a token.
if [[ -f /SOCIAL/configs/evidence.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . /SOCIAL/configs/evidence.env
    set +a
fi

export EVIDENCE_PROVIDER_URL="${EVIDENCE_PROVIDER_URL:-https://evidence.weareheadless.com}"
# The host file names the provider's own token; the lane reads it under the name
# the service uses, so one credential has one spelling.
export EVIDENCE_PROVIDER_TOKEN="${EVIDENCE_PROVIDER_TOKEN:-${PROVIDER_TOKEN:-}}"
export EDITORIAL_URL="${EDITORIAL_URL:-http://127.0.0.1:8790}"

# The writer is the same upstream the previous pipeline used, named in the
# service's own configuration rather than inside a script.
#
# It no longer names one account. The three keys live in the host file
# /SOCIAL/configs/llm.env and the writer walks them in order, so a key reaching
# zero no longer skips the week — which is exactly what happened on 2026-11-30,
# when Entrim answered 402 and the article was never written.
if [[ -f /SOCIAL/configs/llm.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . /SOCIAL/configs/llm.env
    set +a
fi

# The site a visitor reads is the Headless project. The Editor project is
# legacy: the weekly article used to be written there and 404 on the live site.
export WIX_SITE_ID="${WIX_CMS_SITE_ID:-${WIX_SITE_ID:-}}"

if [[ "${MODE}" == "legacy" ]]; then
    # Everything below only the local CLI needs. The service is told the
    # destination through the brief and holds its own Wix credential.
    export EDITORIAL_WRITER="${EDITORIAL_WRITER:-openai}"
    export EDITORIAL_ADAPTERS="${EDITORIAL_ADAPTERS:-filesystem,wix_blog}"
    export EDITORIAL_IMAGES="${EDITORIAL_IMAGES:-unsplash}"
    export EDITORIAL_VOICE_DIR="${EDITORIAL_VOICE_DIR:-${EDITORIAL_ROOT}/voices}"
    # The service stores posts, jobs and receipts in one database; a relative path
    # would land it in whatever directory cron happened to start from.
    export EDITORIAL_DB="${EDITORIAL_DB:-${EDITORIAL_ROOT}/var/editorial.db}"
    export EDITORIAL_ARTIFACT_DIR="${EDITORIAL_ARTIFACT_DIR:-${EDITORIAL_ROOT}/var/artifacts}"

    # An explicitly pinned key still wins, so an operator can force one provider.
    # With none set, the writer uses the shared chain above.
    if [[ -z "${EDITORIAL_LLM_API_KEY:-}" ]]; then
        unset EDITORIAL_LLM_API_KEY EDITORIAL_LLM_BASE_URL EDITORIAL_LLM_MODEL
    fi
fi

report_failure() {
    printf '{"completed_at":"%s","completion_status":"failed","mode":"publish","error":"%s"}\n' \
        "$(date --iso-8601=seconds)" "$1" > "${REPORT}"
    printf '%s\n' "$1" >&2
    exit 1
}

if [[ -z "${WIX_SITE_ID:-}" ]]; then
    report_failure "WIX_SITE_ID is missing"
fi

"${PROJECT_ROOT}/reai-venv/bin/python" "${PROJECT_ROOT}/scripts/build_editorial_brief.py" \
    --data-dir "${PROJECT_ROOT}/data" --output "${BRIEF}" --site-id "${WIX_SITE_ID}" \
    >> "${RUNS_DIR}/brief.log" 2>&1

if [[ "${MODE}" == "legacy" ]]; then
    if [[ -z "${WIX_API_KEY:-}" ]]; then
        report_failure "WIX_API_KEY is missing"
    fi
    status=0
    "${EDITORIAL_ROOT}/.venv/bin/editorial" run "${BRIEF}" > "${OUTPUT}" 2> "${ERRORS}" || status=$?
    "${PROJECT_ROOT}/reai-venv/bin/python" "${PROJECT_ROOT}/scripts/weekly_article_report.py" \
        --cli "${OUTPUT}" --status "${status}" --report "${REPORT}"
    exit $?
fi

if [[ "${PREFLIGHT}" -eq 1 ]]; then
    # Composes the manifest, writes the brief it would send, prints the digest,
    # the pins and the gap list, and stops before POST /v1/generations. This is
    # how the cutover is proven: no paid generation and nothing published.
    "${PROJECT_ROOT}/reai-venv/bin/python" "${PROJECT_ROOT}/scripts/run_editorial_generation.py" \
        --brief "${BRIEF}" --preflight "${EXTRA[@]}"
    exit $?
fi

status=0
"${PROJECT_ROOT}/reai-venv/bin/python" "${PROJECT_ROOT}/scripts/run_editorial_generation.py" \
    --brief "${BRIEF}" --output "${OUTPUT}" "${EXTRA[@]}" \
    > "${RUNS_DIR}/weekly_generation.log" 2> "${ERRORS}" || status=$?

"${PROJECT_ROOT}/reai-venv/bin/python" "${PROJECT_ROOT}/scripts/weekly_article_report.py" \
    --envelope "${OUTPUT}" --status "${status}" --report "${REPORT}"
exit $?
