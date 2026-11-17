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
# Copy model for the letter. Kept out of the code so it can change without a
# deploy; the brief in voice.py does the rest.
export HUBSPOT_NEWSLETTER_COPY_PROVIDER="${HUBSPOT_NEWSLETTER_COPY_PROVIDER:-openrouter}"
export HUBSPOT_NEWSLETTER_COPY_MODEL="${HUBSPOT_NEWSLETTER_COPY_MODEL:-z-ai/glm-5.3-flash}"
# GLM-5.3-flash mandates reasoning: it needs 11k-20k completion tokens for
# thinking before it writes anything, and a capped attempt returns empty
# content, so leave headroom and report the reason instead of guessing.
export HUBSPOT_NEWSLETTER_COPY_MAX_TOKENS="${HUBSPOT_NEWSLETTER_COPY_MAX_TOKENS:-32000}"

echo "=== $(date --iso-8601=seconds) weekly newsletter: two options"
"$VENV" -m mcp_server.hubspot_newsletter create --options 2

echo "=== drafts are in HubSpot, unsent. Review both, send one, archive the other."
