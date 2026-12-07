#!/usr/bin/env bash
# Re-run one weekly brief as a NEW post, with the same environment the cron
# script uses. The weekly idempotency key already belongs to the held post, so
# this writes a second one rather than reporting the held one back.
#
# Usage: rerun_weekly_article.sh <idempotency-key-suffix>
#   e.g. rerun_weekly_article.sh r2
set -Eeuo pipefail

PROJECT_ROOT="/REAIupdate"
EDITORIAL_ROOT="${EDITORIAL_ROOT:-/home/admin/editorial}"
RUNS_DIR="${PROJECT_ROOT}/data/editorial"
SUFFIX="${1:?suffix required, e.g. r2}"
BRIEF_SRC="${RUNS_DIR}/weekly_brief.json"
BRIEF="${RUNS_DIR}/weekly_brief_${SUFFIX}.json"
OUTPUT="${RUNS_DIR}/weekly_run_${SUFFIX}.json"
ERRORS="${RUNS_DIR}/weekly_run_${SUFFIX}.err"

python3 - "${BRIEF_SRC}" "${BRIEF}" "${SUFFIX}" <<'PY'
import json, sys
src, dst, suffix = sys.argv[1], sys.argv[2], sys.argv[3]
brief = json.load(open(src, encoding="utf-8"))
brief["idempotency_key"] = f"{brief['idempotency_key']}-{suffix}"
json.dump(brief, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("brief:", dst, "| key:", brief["idempotency_key"])
PY

set -a
[[ -f "${PROJECT_ROOT}/.env" ]] && . "${PROJECT_ROOT}/.env"
[[ -f /MCP/.env ]] && . /MCP/.env
[[ -f /SOCIAL/configs/llm.env ]] && . /SOCIAL/configs/llm.env
set +a

export EDITORIAL_WRITER="${EDITORIAL_WRITER:-openai}"
export EDITORIAL_ADAPTERS="${EDITORIAL_ADAPTERS:-filesystem,wix_blog}"
export EDITORIAL_IMAGES="${EDITORIAL_IMAGES:-unsplash}"
export EDITORIAL_VOICE_DIR="${EDITORIAL_VOICE_DIR:-${EDITORIAL_ROOT}/voices}"
export EDITORIAL_DB="${EDITORIAL_DB:-${EDITORIAL_ROOT}/var/editorial.db}"
export EDITORIAL_ARTIFACT_DIR="${EDITORIAL_ARTIFACT_DIR:-${EDITORIAL_ROOT}/var/artifacts}"
export WIX_SITE_ID="${WIX_CMS_SITE_ID:-${WIX_SITE_ID:-}}"
if [[ -z "${EDITORIAL_LLM_API_KEY:-}" ]]; then
    unset EDITORIAL_LLM_API_KEY EDITORIAL_LLM_BASE_URL EDITORIAL_LLM_MODEL
fi

status=0
"${EDITORIAL_ROOT}/.venv/bin/editorial" run "${BRIEF}" > "${OUTPUT}" 2> "${ERRORS}" || status=$?

python3 - "${OUTPUT}" "${status}" <<'PY'
import json, sys
out, status = sys.argv[1], int(sys.argv[2])
try:
    run = json.load(open(out, encoding="utf-8"))
except Exception:
    run = {}
print("state:", run.get("state"), "| exit:", status)
print("post:", run.get("id"))
print("error:", run.get("error"))
for r in run.get("receipts") or []:
    print("receipt:", r.get("locale"), r.get("url"), "verified:", r.get("verified"))
for loc, art in (run.get("artifacts") or {}).items():
    hold = ((art or {}).get("editorial") or {}).get("hold")
    print("locale:", loc, "| status:", (art or {}).get("status"), "| hold:", json.dumps(hold, ensure_ascii=False)[:300])
PY
exit "${status}"
