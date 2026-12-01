#!/usr/bin/env bash
# Weekly Susi newsletter: compose two options and leave them as HubSpot drafts.
#
# Nothing here sends or schedules. A human opens both drafts, picks one, and
# sends it from HubSpot. The other is archived by hand.
#
# Install (Mondays 09:00):
#   0 9 * * 1 /srv/content-platform/mcp/scripts/weekly_newsletter.sh >> /home/admin/.local/share/susi-newsletter.log 2>&1
set -euo pipefail

MCP_ROOT="${MCP_ROOT:-/MCP}"
REPO_ROOT="${REPO_ROOT:-/srv/content-platform}"
VENV="${VENV:-/REAIupdate/reai-venv/bin/python}"

cd "$MCP_ROOT"

# The research adapter lives in the monorepo, so both roots must be importable.
export PYTHONPATH="$REPO_ROOT:$MCP_ROOT"

# The three model keys are host configuration, shared by every job on this box.
# Reading them here is what lets a single exhausted account fail over to the
# next instead of silently skipping the week's letter.
if [[ -f /SOCIAL/configs/llm.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . /SOCIAL/configs/llm.env
    set +a
fi

# The site a reader opens is the Headless project; the Editor project is legacy.
export WIX_SITE_ID="${WIX_CMS_SITE_ID:-${WIX_SITE_ID:-}}"

# Copy model for the letter. Kept out of the code so it can change without a
# deploy; the brief in voice.py does the rest. The provider list itself is in
# mcp_server/llm_chain.py, which walks the keys above in order.
export HUBSPOT_NEWSLETTER_COPY_PROVIDER="${HUBSPOT_NEWSLETTER_COPY_PROVIDER:-openrouter}"
export HUBSPOT_NEWSLETTER_COPY_MODEL="${HUBSPOT_NEWSLETTER_COPY_MODEL:-deepseek/deepseek-v4.1-flash}"
# GLM-5.3-flash mandated reasoning and needed 11k-20k completion tokens for
# thinking before it wrote anything; DeepSeek-V4.1-Flash does not, but leave
# headroom and report the reason instead of guessing.
export HUBSPOT_NEWSLETTER_COPY_MAX_TOKENS="${HUBSPOT_NEWSLETTER_COPY_MAX_TOKENS:-16000}"

echo "=== $(date --iso-8601=seconds) weekly newsletter: two options"
"$VENV" -m mcp_server.hubspot_newsletter create --options 2

echo "=== drafts are in HubSpot, unsent. Review both, send one, archive the other."
