#!/usr/bin/env bash
# Weekly Susi article through the editorial service.
#
# The research chain already refreshed the city packets before this runs; this
# step turns them into one brief, lets editorial write and verify it, and
# records the outcome where the health monitor expects it. Editorial holds a
# post instead of losing the week: a held post is reported as held, with the
# artifact still on disk for review.
set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
EDITORIAL_ROOT="${EDITORIAL_ROOT:-/home/admin/editorial}"
RUNS_DIR="${PROJECT_ROOT}/data/editorial"
REPORT="${PROJECT_ROOT}/data/weekly_market_article_report.json"
BRIEF="${RUNS_DIR}/weekly_brief.json"
OUTPUT="${RUNS_DIR}/weekly_run.json"
ERRORS="${RUNS_DIR}/weekly_run.err"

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
set +a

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
export EDITORIAL_WRITER="${EDITORIAL_WRITER:-openai}"
export EDITORIAL_ADAPTERS="${EDITORIAL_ADAPTERS:-filesystem,wix_blog}"
export EDITORIAL_IMAGES="${EDITORIAL_IMAGES:-unsplash}"
export EDITORIAL_VOICE_DIR="${EDITORIAL_VOICE_DIR:-${EDITORIAL_ROOT}/voices}"
# The service stores posts, jobs and receipts in one database; a relative path
# would land it in whatever directory cron happened to start from.
export EDITORIAL_DB="${EDITORIAL_DB:-${EDITORIAL_ROOT}/var/editorial.db}"
export EDITORIAL_ARTIFACT_DIR="${EDITORIAL_ARTIFACT_DIR:-${EDITORIAL_ROOT}/var/artifacts}"

# The site a visitor reads is the Headless project. The Editor project is
# legacy: the weekly article used to be written there and 404 on the live site.
export WIX_SITE_ID="${WIX_CMS_SITE_ID:-${WIX_SITE_ID:-}}"

# An explicitly pinned key still wins, so an operator can force one provider.
# With none set, the writer uses the shared chain above.
if [[ -z "${EDITORIAL_LLM_API_KEY:-}" ]]; then
    unset EDITORIAL_LLM_API_KEY EDITORIAL_LLM_BASE_URL EDITORIAL_LLM_MODEL
fi

if [[ -z "${WIX_API_KEY:-}" || -z "${WIX_SITE_ID:-}" ]]; then
    printf '{"completed_at":"%s","completion_status":"failed","mode":"publish","error":"WIX_API_KEY or WIX_SITE_ID is missing"}\n' \
        "$(date --iso-8601=seconds)" > "${REPORT}"
    exit 1
fi

"${PROJECT_ROOT}/reai-venv/bin/python" "${PROJECT_ROOT}/scripts/build_editorial_brief.py" \
    --data-dir "${PROJECT_ROOT}/data" --output "${BRIEF}" --site-id "${WIX_SITE_ID}" \
    >> "${RUNS_DIR}/brief.log" 2>&1

status=0
"${EDITORIAL_ROOT}/.venv/bin/editorial" run "${BRIEF}" > "${OUTPUT}" 2> "${ERRORS}" || status=$?

"${PROJECT_ROOT}/reai-venv/bin/python" - "${OUTPUT}" "${REPORT}" "${status}" <<'PY'
import json
import sys
from datetime import datetime, timezone

output, report, status = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    run = json.load(open(output, encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    run = {}
state = str(run.get("state") or "")
receipts = run.get("receipts") or []
published = state == "published" and len(receipts) > 0
error = ""
if not published:
    error = str(run.get("error") or "")
    if not error:
        events = run.get("events") or []
        failed = [event for event in events if str(event.get("type", "")).endswith("failed")]
        if failed:
            error = str(failed[-1].get("data", {}).get("error") or "")[:400]
if state == "held":
    error = error or "editorial held the post; review the artifact before publishing"
report_payload = {
    "completed_at": datetime.now(timezone.utc).isoformat(),
    "completion_status": "success" if published else ("held" if state == "held" else "failed"),
    "mode": "publish",
    "post_id": run.get("id"),
    "state": state or "unknown",
    "editorial_outcome": "published" if published else (state or "failed"),
    "receipts": receipts,
    "error": error or None,
}
if not published and status == 0:
    status = 1
json.dump(report_payload, open(report, "w", encoding="utf-8"), ensure_ascii=False,
          indent=2, default=str)
sys.exit(0 if published else status or 1)
PY
